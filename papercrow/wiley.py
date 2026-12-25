"""Advanced Energy Materials SI: follow a publisher link and read embedded PNGs, never run Word."""

import json
import re
import sqlite3
from contextlib import closing
from html.parser import HTMLParser
from urllib.parse import parse_qs, urljoin, urlsplit
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile

import httpx

from .library import MAX, copy_download
from .scout import canon
from .source import Attachment, Problem

HOST = "https://advanced.onlinelibrary.wiley.com"
AEM = re.compile(r"10\.1002/aenm\.\d+")
REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}embed"


def page(doi):
    if not AEM.fullmatch(doi):
        raise Problem("unsupported_publisher")
    return HOST + "/doi/full/" + doi


def file_name(doi, url):
    parts = urlsplit(url)
    query = parse_qs(parts.query, keep_blank_values=True)
    names = query.get("file", [])
    if (
        not url.startswith(HOST + "/action/downloadSupplement?")
        or parts.fragment
        or query.get("doi") != [doi]
        or set(query) != {"doi", "file"}
        or len(names) != 1
        or not re.fullmatch(r"aenm[\w-]{1,130}\.docx", names[0], re.I | re.ASCII)
    ):
        raise Problem("supplement_link_mismatch")
    return names[0]


class Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.dois = set()
        self.files = set()

    def handle_starttag(self, tag, attrs):
        props = dict(attrs)
        if tag == "meta" and props.get("name") == "citation_doi":
            self.dois.add((props.get("content") or "").strip().lower())
        if tag == "a" and props.get("href"):
            self.files.add(urljoin(HOST, props["href"]))


def discover(api, doi):
    r = api.get(page(doi))
    if r.status_code == 429:
        raise Problem("rate_limited")
    if r.status_code != 200:
        raise Problem("publisher_browser_required")
    links = Links()
    links.feed(r.text)
    if links.dois != {doi}:
        raise Problem("publisher_page_unverified")
    found = []
    for url in links.files:
        try:
            file_name(doi, url)
        except Problem:
            continue
        found.append(url)
    if len(found) != 1:
        raise Problem("choose_publisher_file" if found else "no_docx_link")
    return found[0]


def obtain(settings, doi, work, url="", download_id=""):
    """Accept only a completed T3 download under the configured private root, or public HTTPS."""
    dest = work / "supplement.docx"
    if download_id:
        name = file_name(doi, url)
        copy_download(settings, download_id, dest)
    else:
        with httpx.Client(trust_env=False, timeout=40, follow_redirects=False) as api:
            url = discover(api, doi)
            name = file_name(doi, url)
            with api.stream("GET", url) as r:
                if r.status_code == 429:
                    raise Problem("rate_limited")
                if r.status_code != 200 or "text/html" in r.headers.get("content-type", ""):
                    raise Problem("publisher_browser_required")
                with dest.open("wb") as out:
                    for data in r.iter_bytes():
                        out.write(data)
                        if out.tell() > MAX:
                            raise Problem("unsafe_download")
    return dest, dict(
        format="docx",
        page=page(doi),
        source=url,
        filename=name,
        channel="browser" if download_id else "publisher",
    )


def xml(z, name):
    if z.getinfo(name).file_size > 4_000_000:
        raise Problem("unsafe_docx")
    data = z.read(name)
    if b"<!DOCTYPE" in data.upper() or b"\0" in data:
        raise Problem("unsafe_docx")
    return ET.fromstring(data)


def figures(path, record):
    """Match a simple Word drawing to its immediately following caption by relationship ID."""
    try:
        with ZipFile(path) as z:
            files = z.infolist()
            if (
                len(files) > 600
                or len(set(z.namelist())) != len(files)
                or sum(f.file_size for f in files) > 250_000_000
            ):
                raise Problem("unsafe_docx")
            body = xml(z, "word/document.xml").find("{*}body")
            refs = xml(z, "word/_rels/document.xml.rels")
            rel = {}
            for r in refs:
                if r.get("Id") in rel:
                    raise Problem("ambiguous_drawing")
                if r.get("Type", "").endswith("/image") and not r.get("TargetMode"):
                    rel[r.get("Id")] = r.get("Target", "")
            if body is None:
                raise Problem("invalid_docx")
            ps = list(body)
            texts = ["".join(t.text or "" for t in p.findall(".//{*}t")).strip() for p in ps]
            head = [canon(t) for t in texts[:10] if t]
            title = canon(record["title"])
            if (
                len(head) < 3
                or head[0] != "supporting information"
                or len(title) < 16
                or head[1] != title
            ):
                raise Problem("si_title_mismatch")
            if not record.get("authors") or canon(record["authors"][0]) not in head[2].split():
                raise Problem("author_unconfirmed")
            found = {}
            for i, (p, line) in enumerate(zip(ps, texts)):
                m = re.match(r"^Fig(?:ure)?\.?\s*S\s*(\d+)\s*[.:]", line, re.I)
                if not m or not i or not p.tag.endswith("}p"):
                    continue
                tag = "Fig S" + m[1]
                if tag in found:
                    raise Problem("ambiguous_label")
                prev = ps[i - 1]
                pics = prev.findall(".//{*}blip")
                if (
                    len(pics) != 1
                    or texts[i - 1]
                    or not prev.tag.endswith("}p")
                    or prev.findall(".//{*}srcRect")
                    or any(t.attrib for t in prev.findall(".//{*}xfrm"))
                ):
                    continue
                rid = pics[0].get(REL)
                target = rel.get(rid, "")
                if not re.fullmatch(r"media/[\w-]+\.png", target, re.ASCII | re.I):
                    continue
                member = "word/" + target
                if z.getinfo(member).file_size > 32_000_000:
                    raise Problem("unsafe_docx")
                with z.open(member) as f:
                    data = f.read(24)
                if (
                    not data.startswith(b"\x89PNG\r\n\x1a\n")
                    or len(data) != 24
                    or int.from_bytes(data[16:20], "big") * int.from_bytes(data[20:24], "big")
                    > 40_000_000
                ):
                    raise Problem("invalid_png")
                found[tag] = dict(caption=line, member=member, relationship=rid, body_index=i - 1)
            if not found:
                raise Problem("no_paired_figures")
            return found
    except (ET.ParseError, BadZipFile, KeyError, RuntimeError):
        raise Problem("invalid_docx") from None


def staged(root, record):
    parent, key = record["parent"], record["attachment"]
    path = root / "staged" / "local" / "0" / parent / (key + "-si.docx")
    meta = {k: record[k] for k in ("page", "source", "filename", "figures")}
    text = "\n\n".join(pic["caption"] for pic in meta["figures"].values())
    return Attachment(
        key,
        "supplement",
        "Wiley DOCX 图注与原图，未提取其他段落",
        text=text,
        stamp=record["sha256"],
        manifest=meta,
        docx=path,
    )


def related(nest, library, parent):
    """Only advertise a separate local edition. Never change Zotero membership."""
    if library != "users/0" or not hasattr(nest, "root"):
        return []
    db = nest.root / "acquisition.sqlite"
    shelf = nest.root / "shelf-users-0.sqlite"
    if not db.is_file() or not shelf.is_file():
        return []
    try:
        with closing(sqlite3.connect(shelf.as_uri() + "?mode=ro", uri=True)) as index:
            paper = index.execute(
                "SELECT doi,title FROM metadata JOIN papers USING(parent) WHERE parent=?", (parent,)
            ).fetchone()
        if not paper or not AEM.fullmatch(paper[0].lower()):
            return []
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as ledger:
            hit = ledger.execute(
                "SELECT result FROM requests WHERE id=? AND sha IS NOT NULL",
                (paper[0].lower() + "|supplement",),
            ).fetchone()
        if hit:
            rec = json.loads(hit[0])
            if rec.get("format") == "docx" and canon(paper[1]) == canon(rec["metadata"]["title"]):
                return [
                    dict(
                        library="local/0",
                        parent=rec["parent"],
                        attachment=rec["attachment"],
                        role="supplement",
                        doi=paper[0],
                        version=rec["sha256"],
                        labels=list(rec["figures"]),
                    )
                ]
    except sqlite3.Error:
        pass
    return []
