"""Local numbered references and conservative public metadata matching."""

import json
import re
import sqlite3
from contextlib import closing
from urllib.parse import quote

import httpx

from .evidence import Document, unpack
from .index import path_for
from .intent import norm
from .source import Problem

DOI = re.compile(r"10\.\d{4,9}/[-._;()/:a-zA-Z0-9]+", re.I)
# Require a reference boundary and a name, not arbitrary page and volume numbers.
NUMBER = re.compile(
    r"(?:^|(?<=\n)|(?<=\.\s)(?!\s*[\[(]?(?:19|20)\d{2}\b))\s*"
    r"(?:\[(S?\d{1,4})\]|\((S?\d{1,4})\)|(S?\d{1,4})[.)]?)\s*"
    r"(?=(?:a\)\s*)?[A-ZÀ-Ž][a-zÀ-ž.-])"
)
REFERENCE = re.compile(r"(?:references|bibliography|参考文献|literature cited)", re.I)


def canon(value):
    return norm(re.sub(r"<[^>]+>", "", value))


def doi_in(text):
    found = DOI.search(text)
    return found[0].rstrip(".,;)").lower() if found else ""


def mentioned(text, number):
    for s in re.findall(r"\[([S\d,–\s\-]+)\]|<sup>([S\d,–\s\-]+)</sup>", text):
        for group in "".join(s).split(","):
            a, *b = re.split("[-–]", group.strip())
            if number == a or (
                b
                and all(x.isdecimal() for x in (a, b[0], number))
                and int(a) <= int(number) <= int(b[0])
            ):
                return True
    return bool(re.search(r"(?<!\d)[.,;]" + number + r"(?!\d)", text))


def references(doc, number):
    sections = {}
    pdf_references = None
    for b in doc.blocks:
        # Embedded extraction uses the PDF page as the Markdown heading.
        # The bibliography title itself is an ordinary block, often several
        # pages before the requested entry. Keep the original evidence offsets.
        if re.fullmatch(r"PDF \d+", b.heading):
            title, _, rest = b.text.strip().partition("\n")
            title = title.strip().rstrip(":：")
            if REFERENCE.fullmatch(title) or title.casefold() == "reference":
                pdf_references = ("pdf", b.start)
                if not rest:
                    continue
            if re.fullmatch(
                r"acknowledge?ments|author contributions|appendix|supporting information|supplementary (?:information|materials?)",
                title,
                re.I,
            ):
                pdf_references = None
        else:
            pdf_references = None
        if pdf_references:
            sections.setdefault(pdf_references, []).append(b)
        elif REFERENCE.search(b.heading):
            sections.setdefault(b.section, []).append(b)
        elif re.match(r"^\s*(?:\[\d+\]|\(\d+\))\s+(?:a\)\s*)?[A-Z]", b.text) and re.search(
            r"(?:19|20)\d\d", b.text
        ):
            sections.setdefault("unheaded", []).append(b)
    if not sections:
        # Some PDFs omit the heading. Look for a run of adjacent, numbered
        # bibliography entries, rather than accepting arbitrary numbered prose.
        markers = list(NUMBER.finditer(doc.item.text))
        for i in range(len(markers) - 2):
            run = markers[i : i + 3]
            if not all(str(n) in marker.groups() for n, marker in enumerate(run, 1)):
                continue
            if all(
                re.search(r"\b(?:19|20)\d\d\b", doc.item.text[left.end() : right.start()])
                for left, right in zip(run, run[1:])
            ):
                sections["unheaded"] = [b for b in doc.blocks if b.end > run[0].end()]
                break
    for blocks in sections.values():
        if not blocks:
            continue
        start, end = blocks[0].start, blocks[-1].end
        raw = doc.item.text[start:end]
        markers = list(NUMBER.finditer(raw))
        for i, m in enumerate(markers):
            if number not in m.groups():
                continue
            pos = start + m.end()
            block = next((b for b in blocks if b.start <= pos < b.end), None)
            if not block:
                continue
            stop = markers[i + 1].start() if i + 1 < len(markers) else len(raw)
            text = raw[m.start() : stop].strip()
            if len(text) > 2000:
                continue
            yield dict(
                attachment=doc.item.key,
                role=doc.item.role,
                id=block.eid,
                reference=text,
                ids=[b.eid for b in blocks if b.start < start + stop and b.end > pos],
            )


def metadata(data):
    return dict(
        doi=data.get("DOI", "").lower(),
        title=(data.get("title") or [""])[0],
        authors=[c.get("family", "") for c in data.get("author", [])][:12],
        year=str(data.get("published", {}).get("date-parts", [[""]])[0][0]),
        page=data.get("page", ""),
        volume=data.get("volume", ""),
        type=data.get("type", ""),
    )


def crossref(doi="", query="", transport=None, *, full=False):
    with httpx.Client(
        base_url="https://api.crossref.org/", timeout=14, trust_env=False, transport=transport
    ) as api:
        try:
            if doi:
                if not DOI.fullmatch(doi):
                    raise Problem("invalid_doi")
                r = api.get("works/" + quote(doi, safe="/"))
            else:
                r = api.get("works", params={"query.bibliographic": query[:480], "rows": 5})
            if r.status_code == 429:
                raise Problem("rate_limited")
            r.raise_for_status()
            data = r.json()["message"]
            if full and doi:
                return data
            return [metadata(item) for item in ([data] if doi else data["items"])]
        except (ValueError, KeyError, TypeError, IndexError, httpx.HTTPError):
            raise Problem("metadata_unavailable") from None


def matches(raw, m):
    text = canon(raw)
    authors = m.get("authors") or []
    if not authors or not authors[0] or not m.get("year") or not m.get("title"):
        return False
    if canon(authors[0]) not in text.split() or not re.search(
        r"\b" + re.escape(m["year"]) + r"\b", text
    ):
        return False
    doi = doi_in(raw)
    title = canon(m["title"])
    if doi and doi != m["doi"]:
        return False
    if len(title) > 20 and title in text:
        return True
    if re.search(r'[“"][^"”]{20,}', raw):
        return False
    page = re.split(r"[-–]", m.get("page", ""))[0]
    volume = m.get("volume", "")
    return bool(
        page
        and volume
        and len(authors) > 1
        and canon(authors[1]) in text.split()
        and page in text.split()
        and volume in text.split()
        and not re.search(r'[“"][^"”]{20,}', raw)
    )


def local_candidates(nest, library, raw, doi=""):
    path = path_for(nest, library)
    if not path.is_file():
        return []
    hits = []
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='metadata'").fetchone():
            return []
        for key, title, pub, identifier, authors in db.execute(
            "SELECT parent,title,published,doi,authors FROM papers JOIN metadata USING(parent)"
        ):
            name = canon(title)
            if not ((doi and identifier.lower() == doi) or (len(name) > 20 and name in canon(raw))):
                continue
            year = re.search(r"(19|20)\d\d", pub)
            m = dict(
                parent=key,
                title=title,
                doi=identifier.lower(),
                authors=json.loads(authors),
                year=year[0] if year else "",
            )
            m["matched"] = matches(raw, m) and (not doi or identifier.lower() == doi)
            hits.append(m)
    return hits


def resolve(desk, library, raw, online, doi):
    known = doi_in(raw)
    if doi and known and doi.lower() != known:
        return dict(status="doi_conflict")
    requested = (doi or known).lower()
    local = local_candidates(desk.source, library, raw, requested)
    if len(local) == 1 and local[0]["matched"]:
        target = local[0]
        current = desk.originals(library, target["parent"])
        return dict(
            status="in_library",
            target=target,
            files=[dict(key=f.key, role=f.role, state=f.state) for f in current],
        )
    if local:
        return dict(status="check_identity", candidates=local[:6])
    if not online:
        return dict(status="metadata_needed", doi=requested)
    try:
        # Never send paragraph text or private locators as a fallback query.
        if not requested and (
            len(raw) > 480
            or not re.search(r"\b(?:19|20)\d\d\b", raw)
            or re.search(r"(?i)(?:file|zotero):|[a-z]:\\|@", raw)
        ):
            return dict(status="public_identifier_needed")
        records = crossref(requested, raw)
    except Problem as exc:
        return dict(status=str(exc), doi=requested)
    good = [r for r in records if (not requested or r["doi"] == requested) and matches(raw, r)]
    if len(good) != 1:
        return dict(status="check_identity", candidates=records[:4])
    if not requested and good[0]["doi"]:
        linked = local_candidates(desk.source, library, raw, good[0]["doi"])
        if linked:
            if len(linked) != 1 or canon(linked[0]["title"]) != canon(good[0]["title"]):
                return dict(status="check_identity", candidates=linked[:6])
            key = linked[0]["parent"]
            return dict(
                status="in_library",
                target=dict(good[0], parent=key),
                files=[
                    dict(key=f.key, role=f.role, state=f.state) for f in desk.originals(library, key)
                ],
            )
    return dict(status="metadata_match", target=good[0], basis="bibliographic_only")


def trace(
    desk,
    ref,
    library="users/0",
    parent=None,
    attachment=None,
    evidence_id=None,
    online=False,
    doi="",
    question="",
    reference_id=None,
):
    number = str(ref).upper().strip()
    if (
        not re.fullmatch(r"S?[1-9]\d{0,3}", number)
        or len(question) > 600
        or (doi and not DOI.fullmatch(doi))
    ):
        raise Problem("invalid_reference")
    if evidence_id:
        lib, p, k, *_ = unpack(evidence_id)
        if (parent and p != parent) or (attachment and k != attachment):
            raise Problem("conflicting_location")
        library, parent, attachment = lib, p, k
    if reference_id:
        lib, p, k, *_ = unpack(reference_id)
        if (
            (parent and p != parent)
            or (attachment and k != attachment)
            or (evidence_id and library != lib)
        ):
            raise Problem("conflicting_location")
        library, parent, attachment = lib, p, k
    if not parent:
        raise Problem("location_required")
    items = desk.originals(library, parent, [attachment] if attachment else None)
    refs = []
    gaps = []
    for item in items:
        if attachment and attachment != item.key:
            continue
        try:
            doc = Document(library, parent, item)
        except Problem as exc:
            gaps.append(str(exc))
            continue
        if evidence_id and not mentioned(doc.resolve(evidence_id).text, number):
            return dict(status="marker_not_confirmed", ref=number)
        if reference_id:
            doc.resolve(reference_id)
        refs.extend(r for r in references(doc, number) if not reference_id or r["id"] == reference_id)
    origin = dict(
        library=library,
        parent=parent,
        attachment=attachment,
        ref=number,
        id=evidence_id,
        question=question,
    )
    if len(refs) != 1 or (not attachment and gaps):
        return dict(
            status="choose_reference" if refs else "reference_not_located",
            origin=origin,
            choices=refs[:8],
            gaps=gaps,
        )
    row = refs[0]
    # One number may contain several papers. Return the full passage without
    # assigning the first DOI or an arbitrary metadata match to the group.
    if re.match(r"[\[(]?S?\d+[\]).]?\s*a\)", row["reference"]):
        return dict(origin=origin, **row, status="grouped_reference")
    return dict(origin=origin, **row, **resolve(desk, library, row["reference"], online, doi))
