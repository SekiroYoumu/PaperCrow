"""Explicit DOI acquisition to an isolated local/0 library. Never writes to Zotero."""

import hashlib
import json
import os
import re
import sqlite3
import subprocess
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

from . import library, wiley
from . import pdf as native
from .evidence import Document
from .index import path_for, tokens
from .nest import fingerprint
from .scout import DOI, canon, crossref
from .source import Problem

LIB = "local/0"


def check_pdf_file(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > library.MAX:
        raise Problem("unsafe_download")


def inspect_pdf(path, record, part):
    check_pdf_file(path)
    with path.open("rb") as stream:
        if stream.read(5) != b"%PDF-":
            raise Problem("not_pdf")
    try:
        with native.document(path) as doc:
            first = "\n".join(native.text(p) for p in (doc[i] for i in range(min(2, len(doc)))))
    except (RuntimeError, ValueError, Problem) as exc:
        if str(exc) == "locked_or_empty":
            raise
        raise Problem("not_pdf") from None
    title = canon(record["title"])
    if len(title) < 16 or title not in canon(first):
        raise Problem("title_mismatch")
    if (
        not record.get("authors")
        or not canon(record["authors"][0])
        or not re.search(r"(?<!\w)" + re.escape(canon(record["authors"][0])) + r"(?!\w)", canon(first))
    ):
        raise Problem("author_unconfirmed")
    if re.search(r"(?i)translation|translated by|译文|双语", first[:600]):
        raise Problem("translation_review")
    is_si = bool(
        re.search(
            r"(?i)supporting information|supplementary (?:material|information|data)|electronic supplementary",
            first[:450],
        )
    )
    is_pre = bool(
        re.search(r"pre.?print|arxiv:|pre.peer reviewed|accepted manuscript", first[:700], re.I)
    )
    if part == "supplement":
        if not is_si:
            raise Problem("si_unconfirmed")
    elif is_si or is_pre != (part == "preprint"):
        raise Problem("edition_mismatch")
    # Require an independent identifier even for two works sharing a title.
    if not re.search(re.escape(record["doi"].lower()) + r"(?![a-z\d_/-]|\.[a-z\d])", first.lower()):
        raise Problem("doi_unconfirmed")
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def scan(settings, identifier, work):
    interpreter = Path(settings.get("python", ""))
    if not interpreter.is_absolute() or not interpreter.is_file():
        raise Problem("provider_not_configured")
    allowed = (
        "SYSTEMROOT",
        "PATH",
        "USERPROFILE",
        "TEMP",
        "TMP",
        "LOCALAPPDATA",
        "APPDATA",
        "WINDIR",
        "HOME",
    )
    env = {k: v for k, v in os.environ.items() if k.upper() in allowed}
    profile = Path(settings["profile"]).resolve()
    profile.mkdir(parents=True, exist_ok=True)
    env.update(SCANSCI_PDF_DATA_DIR=str(profile), SCANSCI_PDF_PROFILE="qoder", PYTHONUTF8="1")
    try:
        result = subprocess.run(
            [
                str(interpreter),
                str(Path(__file__).with_name("scansci_worker.py")),
                identifier,
                "institution" if settings.get("institution") else "oa",
            ],
            cwd=work,
            env=env,
            timeout=150,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        code = json.loads(result.stdout)["state"]
    except subprocess.TimeoutExpired:
        raise Problem("provider_timeout") from None
    except (ValueError, KeyError, OSError):
        raise Problem("provider_unavailable") from None
    if code != "received":
        raise Problem(
            code
            if code
            in (
                "login_required",
                "access_denied",
                "no_authorized_copy",
                "rate_limited",
                "provider_timeout",
                "compliance_unverified",
            )
            else "provider_unavailable"
        )
    files = sorted(work.glob("*.pdf"))
    if not files:
        raise Problem("ambiguous_download")
    # Parallel providers can leave several copies of the very same PDF.
    # Distinct files still require review, even when their metadata matches.
    if len(files) > 1:
        hashes = set()
        for path in files:
            check_pdf_file(path)
            with path.open("rb") as stream:
                hashes.add(hashlib.file_digest(stream, "sha256").digest())
            if len(hashes) > 1:
                raise Problem("ambiguous_download")
    return files[0]


def local(desk, record, part):
    """Search live top items too, including papers without any PDF."""
    source = desk.source.source
    found = {}
    try:
        with httpx.Client(
            base_url=source.base, transport=source.transport, timeout=10, trust_env=False
        ) as api:
            for q in (record["doi"], record.get("title")):
                if not q:
                    continue
                response = api.get("users/0/items/top", params={"q": q, "limit": 100})
                response.raise_for_status()
                for row in response.json():
                    d = row["data"]
                    if d.get("deleted") or d.get("itemType") in ("note", "attachment", "annotation"):
                        continue
                    if (d.get("DOI") or "").lower() == record["doi"] or (
                        record.get("title") and canon(d.get("title", "")) == canon(record["title"])
                    ):
                        found[d["key"]] = d
    except (httpx.HTTPError, KeyError, ValueError):
        raise Problem("zotero_unavailable") from None
    if not found:
        return None
    key = next(iter(found))
    if (
        len(found) > 1
        or (found[key].get("DOI") or "").lower() != record["doi"]
        or (record.get("title") and canon(record["title"]) != canon(found[key].get("title", "")))
    ):
        return dict(status="check_identity", parents=list(found))
    if part == "preprint" and found[key].get("itemType") != "preprint":
        return None
    if part != "preprint" and found[key].get("itemType") == "preprint":
        return dict(status="check_edition", parent=key)
    items = desk.originals("users/0", key)
    existing = [dict(attachment=i.key, role=i.role, state=i.state) for i in items]
    if any(i.role == part or (part == "preprint" and i.role == "main") for i in items):
        return dict(status="in_library", parent=key, files=existing)
    if any(i.role == "candidate" for i in items):
        return dict(status="check_roles", parent=key, files=existing)
    return None


def index_one(nest, record, parent, item):
    """Update only this verified attachment; no full-library scan or card generation."""
    doc = Document(LIB, parent, item)
    with closing(sqlite3.connect(path_for(nest, LIB))) as db, db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS papers(parent PRIMARY KEY,title,groups,published,card,files);
        CREATE TABLE IF NOT EXISTS snapshot(created,adapter);
        CREATE VIRTUAL TABLE IF NOT EXISTS blocks USING fts5(words,parent UNINDEXED,eid UNINDEXED,
          role UNINDEXED,place UNINDEXED,raw UNINDEXED,tokenize='porter unicode61');
        """)
        db.execute("DELETE FROM snapshot")
        db.execute("INSERT INTO snapshot VALUES(datetime('now'),0)")
        previous = db.execute("SELECT files FROM papers WHERE parent=?", (parent,)).fetchone()
        files = json.loads(previous[0]) if previous else {}
        files[item.key] = "ready"
        db.execute(
            "INSERT OR REPLACE INTO papers VALUES(?,?,?,?,?,?)",
            (parent, record["title"], "[]", record["year"], 0, json.dumps(files)),
        )
        db.execute(
            "DELETE FROM blocks WHERE parent=? AND (eid LIKE ? OR eid IS NULL)",
            (parent, f"l0.{parent}.{item.key}.%"),
        )
        db.executemany(
            "INSERT INTO blocks VALUES(?,?,?,?,?,?)",
            [
                (tokens(b.text), parent, b.eid, item.role, b.name or b.heading, b.text)
                for b in doc.blocks
            ],
        )
        db.execute(
            "INSERT INTO blocks VALUES(?,?,?,?,?,?)",
            (tokens(record["title"]), parent, None, "title", "", record["title"]),
        )
    return len(doc.blocks)


def resume(nest, saved, fresh=False):
    parent, key = saved["parent"], saved["attachment"]
    item = next((i for i in nest.members(LIB, parent, [key]) if i.key == key), None)
    if not item or fingerprint(item) != saved["sha256"]:
        raise Problem("staged_file_changed")
    if item.docx:
        result = dict(saved)
        result["labels"] = list(result.pop("figures"))
        if fresh or not path_for(nest, LIB).is_file():
            index_one(nest, saved["metadata"], parent, item)
        return dict(
            result, status="ready", parse="docx" if fresh else "reused", coverage="paired_figures_only"
        )
    if nest.settings.get("parser") not in ("local", "embedded"):
        return dict(saved, status="staged", next="local_parser_required")
    step = nest.ingest(LIB, parent, item)
    loaded = nest.load(item, nest.row(LIB, parent, key))
    count = index_one(nest, saved["metadata"], parent, loaded)
    return dict(saved, status="ready", parse=step, blocks=count)


def request(
    desk, ledger, doi, part, arxiv, si_doi, retry, provider, publisher_url, download_id, via_library
):
    nest = desk.source
    req = doi + "|" + part
    last = ledger.execute("SELECT result FROM requests WHERE id=?", (req,)).fetchone()
    if last:
        saved = json.loads(last[0])
        if "attachment" in saved:
            if (
                (publisher_url and publisher_url != saved["source"])
                or (arxiv and not saved["source"].endswith("/" + arxiv))
                or (si_doi and saved["source"] != si_doi)
            ):
                return dict(status="edition_conflict", source=saved["source"])
            return resume(nest, saved)
    existing = local(desk, dict(doi=doi), part)
    if existing:
        return existing
    if via_library and not download_id and not desk.scout.get("browser_worker"):
        raise Problem("library_worker_not_configured")
    if last and not retry and not download_id and not via_library:
        return saved
    record = crossref(doi)[0]
    if record["doi"] != doi:
        raise Problem("doi_mismatch")
    existing = local(desk, record, part)
    if existing:
        return existing
    identifier = doi
    docx = part == "supplement" and not si_doi and wiley.AEM.fullmatch(doi)
    if part == "preprint":
        identifier = "https://arxiv.org/abs/" + arxiv
    elif part == "supplement" and not docx:
        if not si_doi:
            return dict(status="si_identifier_required", doi=doi)
        identifier = si_doi
    parent = (
        hashlib.sha256((doi + ("|preprint" if part == "preprint" else "")).encode())
        .hexdigest()[:8]
        .upper()
    )
    with TemporaryDirectory(dir=nest.root) as tmp:
        work = Path(tmp)
        extra = {}
        if via_library:
            if download_id:
                file = work / "article.pdf"
                library.copy_download(desk.scout, download_id, file)
            else:
                file = library.obtain(desk.scout, nest.root, doi, work, retry)
            extra.update(
                channel="library_browser" if download_id else "openurl",
                staged_at=datetime.now(timezone.utc).isoformat(),
            )
        elif docx:
            try:
                file, extra = wiley.obtain(desk.scout, doi, work, publisher_url, download_id)
            except httpx.HTTPError:
                raise Problem("publisher_unavailable") from None
            identifier = extra.pop("source")
            extra.update(
                figures=wiley.figures(file, record), staged_at=datetime.now(timezone.utc).isoformat()
            )
            with file.open("rb") as f:
                sha = hashlib.file_digest(f, "sha256").hexdigest()
        else:
            file = provider(desk.scout, identifier, work)
        if file.resolve().parent != work.resolve():
            raise Problem("unsafe_download")
        if not docx:
            sha = inspect_pdf(file, record, part)
        previous = ledger.execute("SELECT result FROM requests WHERE sha=?", (sha,)).fetchone()
        if previous:
            raise Problem("fingerprint_conflict")
        with closing(nest.connect()) as db:
            if db.execute("SELECT 1 FROM files WHERE sha=?", (sha,)).fetchone():
                raise Problem("fingerprint_in_nest")
        key = sha[:8].upper()
        folder = nest.root / "staged" / LIB / parent
        folder.mkdir(parents=True, exist_ok=True)
        suffix = "-si.docx" if docx else ("-si.pdf" if part == "supplement" else "-main.pdf")
        target = folder / (key + suffix)
        if target.exists() or any(folder.glob(key + "-*")):
            raise Problem("stage_collision")
        os.replace(file, target)
    saved = dict(
        status="staged",
        parent=parent,
        attachment=key,
        library=LIB,
        part=part,
        metadata=record,
        sha256=sha,
        source=identifier,
        **extra,
    )
    ledger.execute("INSERT OR REPLACE INTO requests VALUES(?,?,?)", (req, sha, json.dumps(saved)))
    ledger.commit()
    if via_library and not download_id:
        library.finish(nest.root, doi)
    ledger.execute("BEGIN IMMEDIATE")
    return resume(nest, saved, fresh=True)


def fetch(
    desk,
    doi,
    part="main",
    arxiv="",
    si_doi="",
    retry=False,
    provider=scan,
    publisher_url="",
    download_id="",
    via_library=False,
):
    doi, si_doi = doi.lower(), si_doi.lower()
    if (
        not DOI.fullmatch(doi)
        or len(doi) > 160
        or ".." in doi
        or part not in ("main", "preprint", "supplement")
        or (
            si_doi
            and (not DOI.fullmatch(si_doi) or si_doi == doi or ".." in si_doi or len(si_doi) > 160)
        )
        or (part == "preprint" and not re.fullmatch(r"\d{4}\.\d{4,5}(?:v\d+)?", arxiv))
    ):
        raise Problem("invalid_identifier")
    if (arxiv and part != "preprint") or (si_doi and part != "supplement"):
        raise Problem("invalid_identifier")
    if via_library:
        if part != "main" or publisher_url:
            raise Problem("invalid_identifier")
        library.resolver(desk.scout)
        if download_id and not library.DOWNLOAD.fullmatch(download_id):
            raise Problem("invalid_download_id")
    elif publisher_url or download_id:
        if not (
            download_id
            and publisher_url
            and part == "supplement"
            and not si_doi
            and wiley.AEM.fullmatch(doi)
        ):
            raise Problem("invalid_identifier")
        wiley.file_name(doi, publisher_url)
    if not desk.scout.get("enabled"):
        raise Problem("provider_disabled")
    if (
        part == "main"
        and not via_library
        and desk.scout.get("browser_worker")
        and library.state_at(library.spool(desk.source.root, doi)) in library.ACTIVE | {"received"}
    ):
        via_library = True
    try:
        with (
            closing(sqlite3.connect(desk.source.root / "acquisition.sqlite", timeout=2)) as ledger,
            ledger,
        ):
            ledger.execute("CREATE TABLE IF NOT EXISTS requests(id PRIMARY KEY,sha UNIQUE,result)")
            ledger.execute("BEGIN IMMEDIATE")
            try:
                result = request(
                    desk,
                    ledger,
                    doi,
                    part,
                    arxiv,
                    si_doi,
                    retry,
                    provider,
                    publisher_url,
                    download_id,
                    via_library,
                )
            except Problem as exc:
                state = dict(status=str(exc), doi=doi, part=part, resume="retry")
                if via_library:
                    if str(exc) == "login_required":
                        state["next"] = (
                            "请本人在 PaperCrow 窗口中完成身份验证。插件会继续取全文，按原 DOI 重取结果即可。"
                        )
                    return dict(state, resume="via_library")
                key = doi + "|" + part
                ledger.execute(
                    "INSERT INTO requests VALUES(?,NULL,?) ON CONFLICT(id) DO UPDATE SET result=excluded.result WHERE sha IS NULL",
                    (key, json.dumps(state)),
                )
                result = state
            if (
                not via_library
                and part == "main"
                and desk.scout.get("openurl")
                and result.get("status") in library.FALLBACK
            ):
                ledger.commit()
                follow = fetch(desk, doi, via_library=True, retry=retry)
                return dict(follow, previous=result["status"])
            # Older cached publisher errors included a manual T3 download recipe.
            if "download_id" in result.get("next", ""):
                result.pop("next")
                result.pop("page", None)
            return result
    except sqlite3.OperationalError:
        raise Problem("acquisition_busy_or_unavailable") from None
