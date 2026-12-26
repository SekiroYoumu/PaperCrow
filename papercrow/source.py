"""Local sources. Only Zotero determines membership. No path supplied by a tool caller."""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import url2pathname

import httpx

KEY = re.compile(r"[A-Z0-9]{8}")
LIBRARY = re.compile(r"users/0|groups/[1-9][0-9]{0,14}")
SAMPLES = Path(__file__).with_name("samples")
QUESTION = "作者直接测过循环后的颗粒接触吗？请把压片后的测量和循环后的测量分开。"


class Problem(Exception):
    """Only fixed public error codes go across the MCP boundary."""


@dataclass(frozen=True)
class Attachment:
    key: str
    role: str
    why: str
    state: str = "ready"
    text: str = ""
    manifest: dict | None = None
    folder: Path | None = None
    stamp: str = ""
    pdf: Path | None = None
    docx: Path | None = None
    previous_stamp: str = ""


def classify(data: dict) -> Attachment:
    # Zotero often names both PDFs after the article. "Dual-phase" and "Si
    # anodes" are scientific terms, not instructions about the attachment.
    fields = [re.sub(r"(?i)\.pdf$", "", data.get(k, "").strip()) for k in ("title", "filename")]
    name = re.sub(r"[_\-.]+", " ", " ".join(fields)).lower()
    if re.search(r"\btranslat(?:ed|ion)\b|双语|译文|翻译|中文|中英", name) or any(
        re.search(
            r"(?i)(?:^|[._\s-])(?:zh(?:-cn)?|dual|mono|cn|deepseek-(?:crop-)?compare)(?:[ _-]\d+)?$", s
        )
        for s in fields
    ):
        role, why = "translation", "标题或文件名含译文标记"
    elif re.search(
        r"\bsupplement|\bsupporting (?:info|material|data|file)|补充|附件材料|\b((?:mo)?esm\d*|suppl?|mmc\d+|s\d{3})\b",
        name,
    ) or any(re.search(r"(?:^|[._\s-])(?:SI|si)(?:[ _.-]?\d+)?$", s) for s in fields):
        role, why = "supplement", "标题或文件名含补充材料标记"
    elif re.search(r"全文|正文|\b(full\s*text|main|article|published version)\b", name):
        role, why = "main", "标题或文件名含正文标记"
    else:
        role, why = "candidate", "PDF 缺少明确角色标记"
    return Attachment(data["key"], role, why)


def check_item(library: str, parent: str, keys: list[str] | None):
    if not LIBRARY.fullmatch(library) or not KEY.fullmatch(parent):
        raise Problem("invalid_item")
    if keys is not None and (
        not 1 <= len(keys) <= 12
        or len(set(keys)) != len(keys)
        or not all(KEY.fullmatch(k) for k in keys)
    ):
        raise Problem("invalid_scope")


class Fixtures:
    """Only bundled fiction. No endpoints or secrets are needed."""

    def __init__(self):
        def load(name):
            return (SAMPLES / (name + ".md")).read_text(encoding="utf-8")

        main = Attachment("MAIN0001", "main", "标题含正文标记", text=load("main"))
        si = Attachment("SUPP0001", "supplement", "标题含 SI 标记", text=load("si"))
        translated = Attachment("TRANS000", "translation", "文件名含译文标记", text=load("translation"))
        self.items = {
            "NEGATIVE": [main, si],
            "POSITIVE": [
                replace(main, key="MAIN0002"),
                replace(si, key="SUPP0002", text=si.text + "\n" + load("extra")),
            ],
            "NOSI0001": [replace(main, key="MAIN0003")],
            "TRANS001": [translated, replace(main, key="MAIN0004"), replace(si, key="SUPP0004")],
            "REPLACE1": [replace(main, key="MAIN0005"), replace(si, key="SUPP0005")],
        }

    def fetch(self, library, parent, keys=None):
        check_item(library, parent, keys)
        if library != "users/0" or parent not in self.items:
            raise Problem("item_unavailable")
        return self.items[parent]


class MinerU:
    """Read the plugin index in SQLite read-only mode; never consult its cached parent."""

    def __init__(self, root: Path, libraries: dict[str, int]):
        self.root = root.expanduser().resolve()
        self.libraries = libraries

    def load(self, library: str, item: Attachment, pdf: Path) -> Attachment:
        if library not in self.libraries:
            raise Problem("unmapped_library")
        index = self.root / "llm-for-zotero-index.sqlite"
        if not index.is_file():
            raise Problem("index_missing")
        try:
            with closing(sqlite3.connect(index.as_uri() + "?mode=ro", uri=True, timeout=0.5)) as db:
                rows = db.execute(
                    "SELECT attachment_id,source_size,source_mtime FROM documents "
                    "WHERE library_id=? AND attachment_key=? AND source_type='mineru' LIMIT 2",
                    (self.libraries[library], item.key),
                ).fetchall()
        except sqlite3.Error:
            raise Problem("index_unavailable") from None
        if not rows:
            raise Problem("not_indexed")
        if len(rows) != 1:
            raise Problem("ambiguous_index")
        aid, size, mtime = rows[0]
        if type(aid) is not int or aid <= 0:
            raise Problem("invalid_index")
        if not pdf.is_absolute() or pdf.suffix.lower() != ".pdf" or not pdf.is_file():
            raise Problem("pdf_unavailable")
        stat = pdf.stat()
        if (stat.st_size, stat.st_mtime_ns // 1_000_000) != (size, mtime):
            raise Problem("stale_pdf")
        root = self.root / "llm-for-zotero-mineru"
        folder = root / str(aid)
        md, meta = folder / "full.md", folder / "manifest.json"
        for path in (md, meta):
            if not path.is_file():
                raise Problem("cache_missing")
            if path.resolve().parent != folder.resolve() or folder.resolve().parent != root.resolve():
                raise Problem("unsafe_cache")
            if path.stat().st_size > 32_000_000:
                raise Problem("oversized_cache")
        try:
            # Preserve CRLF. MinerU uses JS string lengths, not Python code points.
            text = md.read_bytes().decode("utf-8")
            manifest = json.loads(meta.read_bytes())
            if not isinstance(manifest, dict) or not text.strip():
                raise Problem("invalid_cache")
            length = manifest.get("totalChars")
            if type(length) is not int or len(text.encode("utf-16-le")) != length * 2:
                raise Problem("length_mismatch")
            if any(
                not isinstance(manifest.get(key, []), list)
                or any(not isinstance(entry, dict) for entry in manifest[key])
                for key in ("allTables", "allFigures", "sections")
                if key in manifest
            ):
                raise Problem("invalid_cache")
        except (ValueError, UnicodeError):
            raise Problem("invalid_cache") from None
        return replace(item, text=text, manifest=manifest, folder=folder, stamp=f"{aid}/{size}/{mtime}")


class Zotero:
    def __init__(self, cache: MinerU, port=23119, transport=None):
        self.cache = cache
        self.base = f"http://127.0.0.1:{int(port)}/api/"
        self.transport = transport

    def parents(self, library, collection):
        check_item(library, collection, None)
        with httpx.Client(
            base_url=self.base, trust_env=False, timeout=10, transport=self.transport
        ) as api:
            result = []
            for start in range(0, 100000, 100):
                r = api.get(
                    f"{library}/collections/{collection}/items/top",
                    params={"limit": 100, "start": start},
                )
                r.raise_for_status()
                page = r.json()
                result.extend(
                    row["key"]
                    for row in page
                    if row["data"]["itemType"] not in ("note", "attachment", "annotation")
                )
                if len(page) < 100:
                    break
            return list(dict.fromkeys(result))

    def inventory(self, library):
        """Bulk metadata only. Exclude notes, annotations and web links."""
        check_item(library, "AAAAAAAA", None)
        with httpx.Client(
            base_url=self.base, trust_env=False, timeout=30, transport=self.transport
        ) as api:
            version = None

            def pages(endpoint, **filters):
                nonlocal version
                for start in range(0, 100000, 100):
                    r = api.get(f"{library}/{endpoint}", params=dict(limit=100, start=start, **filters))
                    r.raise_for_status()
                    current = r.headers.get("Last-Modified-Version")
                    if version and current != version:
                        raise Problem("library_changed")
                    version = current
                    page = r.json()
                    for row in page:
                        d = row["data"]
                        if not d.get("deleted") and KEY.fullmatch(d["key"]):
                            yield d
                    if len(page) < 100 and start + len(page) >= int(r.headers.get("Total-Results", 0)):
                        return
                raise Problem("library_too_large")

            parents = {
                d["key"]: dict(
                    title=d.get("title", ""),
                    collections=d.get("collections", []),
                    date=d.get("date", ""),
                    doi=d.get("DOI", ""),
                    journal=d.get("publicationTitle", ""),
                    authors=[
                        c.get("lastName", c.get("name", ""))
                        for c in d.get("creators", [])
                        if c.get("creatorType") == "author"
                    ],
                    tags=[t["tag"] for t in d.get("tags", []) if t.get("tag") and not t.get("type")],
                    imported=[t["tag"] for t in d.get("tags", []) if t.get("tag") and t.get("type")],
                    files=[],
                )
                for d in pages("items/top")
                if d["itemType"] not in ("attachment", "note", "annotation")
            }
            for d in pages("items", itemType="attachment"):
                p = parents.get(d.get("parentItem"))
                if p is None or d["itemType"] != "attachment" or d.get("linkMode") == "linked_url":
                    continue
                if d.get("contentType") == "application/pdf" or d.get("filename", "").lower().endswith(
                    ".pdf"
                ):
                    p["files"].append(classify(d))
        return {k: p for k, p in parents.items() if p["files"]}

    def fetch(self, library, parent, keys=None):
        check_item(library, parent, keys)
        with httpx.Client(
            base_url=self.base, trust_env=False, timeout=5, transport=self.transport
        ) as api:
            try:
                items = self._children(api, library, parent)
            except (ValueError, httpx.HTTPError, KeyError, TypeError, AttributeError):
                raise Problem("zotero_unavailable") from None
            out = []
            for item in items:
                if keys is not None and item.key not in keys:
                    out.append(replace(item, state="unselected"))
                    continue
                try:
                    r = api.get(f"{library}/items/{item.key}/file/view/url")
                    r.raise_for_status()
                    uri = urlsplit(r.text.strip())
                    if uri.scheme != "file" or uri.netloc or uri.path.startswith("//"):
                        raise Problem("invalid_file_url")
                    path = Path(url2pathname(uri.path))
                    # Linked attachments may not carry a filename in the API metadata.
                    file_role = classify({"key": item.key, "filename": path.name})
                    if item.role == "candidate" or (
                        item.role == "main" and file_role.role == "supplement"
                    ):
                        item = file_role
                    if file_role.role == "translation":
                        item = file_role
                    item = replace(item, pdf=path)
                    out.append(
                        self.cache.load(library, item, path)
                        if self.cache
                        else replace(item, state="pending")
                    )
                except Problem as e:
                    out.append(replace(item, state=str(e)))
                except (ValueError, OSError, httpx.HTTPError):
                    out.append(replace(item, state="file_unavailable"))
            return out

    @staticmethod
    def _children(api, library, parent):
        items = []
        for start in range(0, 1000, 100):
            r = api.get(
                f"{library}/items/{parent}/children",
                params={"itemType": "attachment", "limit": 100, "start": start},
            )
            if r.status_code == 404:
                raise Problem("item_unavailable")
            r.raise_for_status()
            page = r.json()
            for child in page:
                d = child["data"]
                if (
                    d["itemType"] != "attachment"
                    or d.get("parentItem") != parent
                    or d.get("deleted")
                    or not KEY.fullmatch(d["key"])
                ):
                    continue
                if d.get("contentType") == "application/pdf" or d.get("filename", "").lower().endswith(
                    ".pdf"
                ):
                    items.append(classify(d))
            if len(page) < 100 and start + len(page) >= int(r.headers.get("Total-Results", "0")):
                break
        else:
            raise Problem("too_many_children")
        if len({x.key for x in items}) != len(items):
            raise Problem("ambiguous_children")
        return items
