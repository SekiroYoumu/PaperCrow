"""The nest owns its cache and SQLite state. Zotero always owns attachment membership."""

import hashlib
import json
import os
import shutil
import sqlite3
import threading
from contextlib import closing
from dataclasses import replace
from functools import lru_cache
from pathlib import Path
from tempfile import TemporaryDirectory

from . import cards, parsers
from .desk import range_error
from .intent import doi_key, norm
from .reader import compact, prepare
from .source import KEY, Problem, check_item, classify


def digest(data):
    return hashlib.sha256(data).hexdigest()


def versions(docs):
    return {
        d.item.key: dict(
            version=d.version, sha256=fingerprint(d.item) if d.item.pdf or d.item.docx else None
        )
        for d in docs
    }


def fingerprint(item):
    if item.pdf or item.docx:
        path = item.pdf or item.docx
        kind = "pdf" if item.pdf else "docx"
        if not path.is_file() or path.suffix.lower() != "." + kind:
            raise Problem(kind + "_unavailable")
        with path.open("rb") as f:
            return hashlib.file_digest(f, "sha256").hexdigest()
    if item.state != "ready":
        raise Problem(item.state)
    return digest(item.text.encode())


class Folder:
    """Isolated drop folder for reproducible cold starts. No paths via MCP."""

    def __init__(self, root):
        self.root = Path(root).expanduser().resolve()

    def fetch(self, library, parent, keys=None):
        check_item("users/0" if library == "local/0" else library, parent, keys)
        base = self.root / library / parent
        out = []
        for pdf in sorted(base.glob("*.pdf")):
            key = pdf.stem.split("-")[0]
            if not KEY.fullmatch(key) or not pdf.resolve().is_relative_to(self.root):
                continue
            out.append(replace(classify(dict(key=key, filename=pdf.name)), pdf=pdf, state="pending"))
        if len({i.key for i in out}) != len(out):
            raise Problem("ambiguous_children")
        return out


class Nest:
    def __init__(self, source, settings, plugin=None):
        self.source = source
        self.settings = settings
        self.plugin = plugin if settings.get("plugin", True) else None
        self.root = Path(settings["root"]).expanduser().resolve()
        self.objects = self.root / "objects"
        self.objects.mkdir(parents=True, exist_ok=True)
        self.db = self.root / "nest.sqlite"
        # Shared by this profile's workers. Parsing, hashing and network calls
        # happen outside the lock. Each thread still owns its SQLite connections.
        self.write_lock = threading.RLock()
        # Concurrent full-table reads compete while SQLite rows become Python objects.
        # Queue readers before BEGIN, independently of writers and other profiles.
        self.bibliography_lock = threading.Lock()
        # Cache pure field transformations only. A sweep of short author names and
        # tags must not evict the more expensive abstracts before the next search.
        self._short_norm = lru_cache(maxsize=8192)(norm)
        self._long_norm = lru_cache(maxsize=8192)(norm)
        self._doi_norm = lru_cache(maxsize=8192)(doi_key)
        # Only this process can resume a forage. Never persist searches or model rankings.
        self.forage_pages = {}
        with self.write_lock, closing(self.connect()) as db, db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS files(
               library TEXT, parent TEXT, key TEXT, sha TEXT, object TEXT, backend TEXT,
               PRIMARY KEY(library,parent,key));
            CREATE TABLE IF NOT EXISTS cards(
               library TEXT, parent TEXT, signature TEXT, payload TEXT,
               PRIMARY KEY(library,parent));
            CREATE TABLE IF NOT EXISTS imported_stamps(
               library TEXT,parent TEXT,key TEXT,object TEXT,stamp TEXT,
               PRIMARY KEY(library,parent,key));
            CREATE TABLE IF NOT EXISTS attempts(
               library TEXT,parent TEXT,state TEXT,details TEXT,
               PRIMARY KEY(library,parent));
            """)

    def normalize_metadata(self, text):
        # Long fields are still searched in full, without retaining them in memory.
        if len(text) > 2048:
            return norm(text)
        return self._short_norm(text) if len(text) <= 256 else self._long_norm(text)

    def normalize_doi(self, text):
        return self._doi_norm(text) if len(text) <= 512 else doi_key(text)

    def connect(self):
        db = sqlite3.connect(self.db, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    def members(self, lib, parent, keys=None):
        if lib == "local/0":
            items = Folder(self.root / "staged").fetch(lib, parent, keys)
            # Edition comes from the verified acquisition, not a temporary filename.
            ledger = self.root / "acquisition.sqlite"
            if not ledger.is_file():
                return []
            with closing(sqlite3.connect(ledger.as_uri() + "?mode=ro", uri=True)) as db:
                records = [
                    json.loads(r[0])
                    for r in db.execute(
                        "SELECT result FROM requests WHERE sha IS NOT NULL AND json_extract(result,'$.parent')=?",
                        (parent,),
                    )
                ]
            from .wiley import staged

            roles = {r["attachment"]: r["part"] for r in records if r.get("format") != "docx"}
            return [staged(self.root, r) for r in records if r.get("format") == "docx"] + [
                replace(i, role=roles[i.key], why="已核对的暂存版本") for i in items if i.key in roles
            ]
        rows = self.source.fetch(lib, parent, keys)
        overrides = self.settings.get("roles", {})
        result = []
        for item in rows:
            role = overrides.get(f"{lib}/{parent}/{item.key}")
            if role in {"main", "supplement", "translation"}:
                item = replace(item, role=role, why="本机明确指定")
            result.append(item)
        return result

    def one(self, sql, params):
        with closing(self.connect()) as db:
            return db.execute(sql, params).fetchone()

    def row(self, lib, parent, key):
        return self.one("SELECT * FROM files WHERE library=? AND parent=? AND key=?", (lib, parent, key))

    def load(self, item, row):
        if not row:
            raise Problem("not_synced")
        if row["backend"] == "plugin" and not self.plugin:
            raise Problem("adapter_disabled")
        folder = self.objects / row["object"]
        try:
            raw = (folder / "full.md").read_bytes()
            manifest = (folder / "manifest.json").read_bytes()
            if digest(row["sha"].encode() + raw + b"\0" + manifest) != row["object"]:
                raise Problem("cache_changed")
            direct = (
                self.one(
                    "SELECT stamp FROM imported_stamps WHERE library=? AND parent=? AND key=? AND object=?",
                    (row["library"], row["parent"], row["key"], row["object"]),
                )
                if row["backend"] == "plugin"
                else None
            )
            return replace(
                item,
                text=raw.decode(),
                manifest=json.loads(manifest),
                folder=folder,
                stamp=row["sha"],
                previous_stamp=direct[0] if direct else "",
                state="ready",
            )
        except (OSError, ValueError):
            raise Problem("cache_missing") from None

    def originals(self, library, parent, keys=None):
        """Also used for explicitly delegated, interactive reading of unsynced files."""
        items = self.fetch(library, parent, keys)
        if not self.plugin or self.settings.get("independent"):
            return items
        for i, item in enumerate(items):
            if item.state == "not_synced" and item.pdf:
                try:
                    items[i] = replace(self.plugin.load(library, item, item.pdf), state="ready")
                except Problem as exc:
                    items[i] = replace(item, state=str(exc))
                except OSError:
                    items[i] = replace(item, state="file_unavailable")
        return items

    def fetch(self, library, parent, keys=None):
        out = []
        for item in self.members(library, parent, keys):
            if keys and item.key not in keys:
                out.append(replace(item, state="unselected"))
                continue
            try:
                if item.docx:
                    if fingerprint(item) != item.stamp:
                        raise Problem("evidence_changed")
                    out.append(item)
                    continue
                row = self.row(library, parent, item.key)
                if row and fingerprint(item) != row["sha"]:
                    raise Problem("evidence_changed")
                out.append(self.load(item, row))
            except Problem as e:
                out.append(replace(item, state=str(e)))
            except OSError:
                out.append(replace(item, state="file_unavailable"))
        return out

    def ingest(self, lib, parent, item, *, cloud_sha=None):
        sha = fingerprint(item)
        old = self.row(lib, parent, item.key)
        ident = f"{lib}/{parent}/{item.key}"
        unchanged = old and sha == old["sha"]
        if cloud_sha is not None and (cloud_sha != sha or self.settings.get("parser") != "mineru"):
            raise Problem("evidence_changed")
        if unchanged and cloud_sha is None:
            try:
                self.load(item, old)
                if old["backend"] != "plugin" or self.settings.get("independent"):
                    return "reused"
            except Problem:
                pass
        with TemporaryDirectory(dir=self.objects) as tmp:
            work = Path(tmp)
            imported = None
            if (
                cloud_sha is None
                and not self.settings.get("independent")
                and lib != "local/0"
                and self.plugin
                and (not old or unchanged)
            ):
                try:
                    imported = self.plugin.load(lib, item, item.pdf)
                except Problem as e:
                    if unchanged and str(e) in (
                        "index_missing",
                        "index_unavailable",
                        "not_indexed",
                        "cache_missing",
                        "stale_pdf",
                    ):
                        self.load(item, old)
                        return "reused"
                    if self.settings.get("parser", "off") == "off":
                        raise
            if cloud_sha is not None:
                # Send a verified snapshot of only the confirmed PDF. Never persist an allowlist.
                snapshot = work / "input.pdf"
                shutil.copyfile(item.pdf, snapshot)
                if fingerprint(replace(item, pdf=snapshot)) != cloud_sha:
                    raise Problem("evidence_changed")
                backend = "cloud"
                text, meta = parsers.parse(
                    snapshot, work, ident, dict(parser="cloud", cloud_allow=[ident], managed=True)
                )
                snapshot.unlink()
                (work / "output.zip").unlink(missing_ok=True)
            elif imported or not item.pdf:
                source = imported or item
                backend = "plugin" if imported else "fixture"
                text, meta = source.text, source.manifest or {}
            else:
                backend = self.settings.get("parser", "off")
                options = self.settings
                if backend == "mineru":
                    # Until an explicit upload, even automatic indexing stays local.
                    backend = "embedded"
                    options = dict(options, parser=backend)
                text, meta = parsers.parse(item.pdf, work, ident, options)
            if fingerprint(item) != sha:
                raise Problem("source_changed_during_sync")
            raw, manifest = text.encode(), compact(meta).encode()
            obj = digest(sha.encode() + raw + b"\0" + manifest)
            dest = self.objects / obj
            if unchanged and obj == old["object"] and backend == old["backend"]:
                try:
                    self.load(item, old)
                    return "reused"
                except Problem:
                    pass
            (work / "full.md").write_bytes(raw)
            (work / "manifest.json").write_bytes(manifest)
            if imported and (imported.folder / "images").is_dir():
                for path in (imported.folder / "images").iterdir():
                    if path.is_file() and path.resolve().is_relative_to(imported.folder.resolve()):
                        (work / "images").mkdir(exist_ok=True)
                        shutil.copyfile(path, work / "images" / path.name)
            # Identical PDFs in different papers can finish together. A valid
            # object is immutable and may already be open in another reader.
            repair = []
            if dest.exists():
                for name, expected in (("full.md", raw), ("manifest.json", manifest)):
                    path = dest / name
                    if not path.is_file() or path.read_bytes() != expected:
                        repair.append(name)
            with self.write_lock, closing(self.connect()) as db, db:
                if not dest.exists():
                    os.replace(work, dest)
                else:
                    for name in repair:
                        os.replace(work / name, dest / name)
                db.execute(
                    "INSERT OR REPLACE INTO files VALUES (?,?,?,?,?,?)",
                    (lib, parent, item.key, sha, obj, backend),
                )
                if imported:
                    db.execute(
                        "INSERT OR REPLACE INTO imported_stamps VALUES(?,?,?,?,?)",
                        (lib, parent, item.key, obj, imported.stamp),
                    )
            return backend

    def signature(self, lib, parent, keys, *, verified=None):
        items = self.members(lib, parent) if verified is None else verified.values()
        parts = []
        for item in sorted(items, key=lambda i: i.key):
            row = self.row(lib, parent, item.key) if item.key in keys else None
            if row:
                if row["backend"] == "plugin" and not self.plugin:
                    raise Problem("adapter_disabled")
                if verified is None:
                    if fingerprint(item) != row["sha"]:
                        raise Problem("card_stale")
                    self.load(item, row)
                elif (
                    item.state != "ready"
                    or item.stamp != row["sha"]
                    or item.folder != self.objects / row["object"]
                ):
                    # fetch() validated both the PDF and the cached object.
                    # Reject a failed check or a concurrent replacement.
                    raise Problem("card_stale")
            parts.append((item.key, item.role, row["object"] if row else None))
        return digest(compact([cards.VERSION, parts]).encode())

    def card(self, lib, parent, snapshot=False, *, verified=None):
        check_item(lib, parent, None)
        row = self.one("SELECT * FROM cards WHERE library=? AND parent=?", (lib, parent))
        if not row:
            raise Problem("card_missing")
        card = json.loads(row["payload"])
        if snapshot:
            last = self.one("SELECT state FROM attempts WHERE library=? AND parent=?", (lib, parent))
            if last and last["state"] == "failed":
                raise Problem("last_sync_failed")
            return card
        if self.signature(lib, parent, card["versions"], verified=verified) != row["signature"]:
            raise Problem("card_stale")
        return card

    def card_fallback(self, library, parent, snapshot):
        # Never turn a missing card into an implicit PDF read. Catalog.fetch can
        # open several PDFs just to resolve roles, so consult metadata only.
        hint = dict(next_step="inspect 核对附件，locate 查原文，gallery 看图。")
        if snapshot or library != "users/0" or not hasattr(self.source, "record"):
            return hint
        try:
            record = self.source.record(parent)
        except Problem:
            return hint
        if record.get("deleted"):
            return dict(next_step="请核对 Zotero 中的条目是否已移除。")
        files = record.get("files", [])
        local = [f["key"] for f in files if f.get("path")]
        if not local:
            return dict(next_step="请先同步 PDF 到本机。" if files else "条目未附 PDF。")
        hint["attachments"] = local[:12]
        return hint

    def browse(
        self,
        library,
        parents=None,
        collection=None,
        offset=0,
        limit=30,
        full=False,
        snapshot=False,
        saved=False,
    ):
        if sum(map(bool, (parents, collection, saved))) != 1:
            retry = dict(saved=True)
            if parents or collection:
                retry = dict(saved=False, collection=None) if parents else dict(saved=False)
            return dict(
                status="error",
                error="invalid_scope",
                parameter="scope",
                next_step="请只选一种范围。parents 传条目编号列表，collection 传分类编号，saved=true 浏览全部已有卡片。",
                retry_with=retry,
            )
        if error := range_error("offset", offset, 0) or range_error("limit", limit, 1, 50):
            return error
        if saved:
            with closing(self.connect()) as db:
                parents = [
                    row[0]
                    for row in db.execute(
                        "SELECT parent FROM cards WHERE library=? ORDER BY parent", (library,)
                    )
                ]
        if collection:
            if not hasattr(self.source, "parents"):
                raise Problem("collection_unavailable")
            parents = self.source.parents(library, collection)
        if full and len(parents) > 1:
            return dict(
                status="error",
                error="one_card_only",
                parameter="full",
                next_step="一次只能展开一张完整卡片。可先浏览摘要，再用 parents 指定一篇。",
                retry_with=dict(full=False),
            )
        result = []
        for p in parents[offset : offset + limit]:
            try:
                card = self.card(library, p, snapshot)
                result.append(dict(parent=p, **(card if full else cards.brief(card))))
            except Problem as e:
                entry = dict(parent=p, error=str(e))
                if str(e) == "card_missing":
                    entry.update(self.card_fallback(library, p, snapshot))
                result.append(entry)
        out = dict(items=result, next=offset + limit if offset + limit < len(parents) else None)
        if snapshot:
            out["freshness"] = "last_sync_unchecked"
        return out

    async def sync(self, lib, parent, reader, keys=None, refresh=False):
        check_item(lib, parent, keys)
        stats = dict(parent=parent, files={}, calls=0)
        try:
            children = self.members(lib, parent)
            if keys is None:
                if (
                    any(i.role == "candidate" for i in children)
                    or sum(i.role == "main" for i in children) != 1
                ):
                    raise Problem("choose_attachments")
                keys = [i.key for i in children if i.role in ("main", "supplement")]
            check_item(lib, parent, keys)
            if not set(keys) <= {i.key for i in children}:
                raise Problem("attachment_not_in_item")
            for item in children:
                if item.key not in keys:
                    continue
                try:
                    stats["files"][item.key] = self.ingest(lib, parent, item)
                except Problem as e:
                    stats["files"][item.key] = "error/" + str(e)
            if any(v.startswith("error/") for v in stats["files"].values()):
                raise Problem("attachment_failed")
            sig = self.signature(lib, parent, keys)
            previous = self.one("SELECT * FROM cards WHERE library=? AND parent=?", (lib, parent))
            if previous and sig == previous["signature"] and not refresh:
                stats.update(state="ready", reused=True)
            else:
                reader.authorize(lib, parent, keys)
                docs, gaps = prepare(self, lib, parent, keys)
                if len(docs) != len(keys):
                    raise Problem("incomplete_source")
                stats["calls"] = 1
                card = await cards.build(docs, gaps, reader)
                if sig != self.signature(lib, parent, keys):
                    raise Problem("source_changed_during_sync")
                with self.write_lock, closing(self.connect()) as db, db:
                    db.execute(
                        "INSERT OR REPLACE INTO cards VALUES(?,?,?,?)", (lib, parent, sig, compact(card))
                    )
                stats.update(state="ready", reused=False, usage=card["usage"])
        except Problem as e:
            stats.update(state="failed", error=str(e))
        except TimeoutError:
            stats.update(state="failed", error="timeout")
        except (OSError, ValueError, sqlite3.Error):
            stats.update(state="failed", error="storage_failure")
        with self.write_lock, closing(self.connect()) as db, db:
            db.execute(
                "INSERT OR REPLACE INTO attempts VALUES(?,?,?,?)",
                (lib, parent, stats["state"], compact(stats)),
            )
        return stats
