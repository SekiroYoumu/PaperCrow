"""Zotero publishes the catalog. Only one worker may process a given paper at a time."""

import asyncio
import json
import re
from contextlib import closing, nullcontext
from copy import copy
from dataclasses import replace
from pathlib import Path

from . import attachment_roles, cards
from .evidence import Document
from .index import sync_metadata, update_one
from .nest import fingerprint
from .reader import compact, coverage
from .source import Problem, Zotero, check_item, classify

LIB = "users/0"
EXCERPT_VERSION = 2


class Catalog(Zotero):
    """Local API is optional for reading. Never derive a file path from an MCP request."""

    def __init__(self, folder, port=23119):
        super().__init__(None, port=port)
        self.folder = folder
        folder.mkdir(exist_ok=True, parents=True)

    def record(self, parent):
        check_item(LIB, parent, None)
        try:
            return json.loads((self.folder / (parent + ".json")).read_text("utf8"))
        except (ValueError, OSError):
            raise Problem("item_unavailable") from None

    def role_path(self, parent):
        check_item(LIB, parent, None)
        return self.folder.parent / "attachment-roles" / (parent + ".json")

    def fetch(self, library, parent, keys=None):
        check_item(library, parent, keys)
        if library != LIB:
            raise Problem("personal_only")
        p = self.record(parent)
        if p.get("deleted"):
            raise Problem("item_unavailable")
        files = []
        for f in p["files"]:
            item = classify(f)
            path = Path(f["path"]) if f.get("path") else None
            if not path or not path.is_absolute() or path.suffix.lower() != ".pdf" or not path.is_file():
                path = None
            files.append(replace(item, pdf=path, state="pending" if path else "pdf_unavailable"))
        files = attachment_roles.local(files, p.get("doi"))
        candidates = [n for n, f in enumerate(files) if f.pdf and f.role in ("main", "candidate")]
        if (
            len(candidates) == 1
            and files[candidates[0]].role == "candidate"
            and files[candidates[0]].why != attachment_roles.CONFLICT
        ):
            idx = candidates[0]
            files[idx] = replace(files[idx], role="main", why="唯一候选，暂作正文")
        return attachment_roles.apply(files, self.role_path(parent))

    def inventory(self, library):
        if library != LIB:
            raise Problem("personal_only")
        result = {}
        for file in self.folder.glob("????????.json"):
            p = self.record(file.stem)
            if not p.get("deleted"):
                result[file.stem] = dict(p, files=[classify(f) for f in p["files"]])
        return result

    def parents(self, library, collection):
        check_item(library, collection, None)
        return [k for k, p in self.inventory(library).items() if collection in p["collections"]]


def outdated_excerpt(card):
    return card.get("model") == "local_excerpt" and card.get("excerpt_version", 1) < EXCERPT_VERSION


def same_sources(current, original):
    # The display title and collections are not part of a reading authorization.
    return all(current.get(k) == original.get(k) for k in ("deleted", "doi", "cohort", "files"))


def automatic_blocker(reader, items, item):
    """Local classification alone is not approval to share a PDF's text."""
    if (
        any(i.why == attachment_roles.CONFLICT for i in items)
        or attachment_roles.needs_choice(items)
        or not any(i.role == "main" and i.pdf for i in items)
    ):
        return "roles"
    if item.why.startswith("模型识别"):
        return "roles"
    if item.why.startswith(("唯一候选", "本机识别")) and not getattr(reader, "allow_inferred", False):
        return "candidate"
    scope = getattr(reader, "approved_files", None)
    if scope is not None:
        info = item.pdf.stat()
        if scope.get(item.key) != [info.st_size, info.st_mtime_ns // 1_000_000]:
            return "changed"
    return None


def abstract_block(doc, blocks):
    # PDF extraction often puts a short heading (and sometimes a line
    # number) in its own block. Look before filtering out short blocks.
    heading = re.compile(r"(?:abstract\b|摘要|summary\b)", re.I)
    after_heading = False
    for b in doc.blocks[:90]:
        text = b.text.strip()
        match = heading.match(text)
        if match and re.fullmatch(r"[\s.:：\d]*", text[match.end() :]):
            after_heading = True
            continue
        if len(text) > 25:
            if after_heading or match or heading.fullmatch(b.heading.strip()):
                return b
            after_heading = False
    return next(
        (
            b
            for b in blocks[:45]
            if len(b.text) > 300
            and not re.search(r"©|https?://|@|university|downloaded from|doi\.org", b.text, re.I)
        ),
        blocks[0],
    )


def local_card(doc):
    """An extractive bookmark. No invented summary or claim of full reading."""
    blocks = [b for b in doc.blocks if len(b.text) > 25] or doc.blocks
    lead = abstract_block(doc, blocks)
    unit = re.compile(r"\d\s*(?:rpm|[GMk]?Pa|°C|wt%|mAh?|mm|[µμ]m|K|s−1)(?![a-z])", re.I)
    condition = next((b for b in blocks if b != lead and unit.search(b.text)), None)
    chosen = [lead] + ([condition] if condition else [])
    points = []
    for b in chosen:
        text = " ".join(b.text.split())
        start = max(0, unit.search(text).start() - 88) if b is condition else 0
        if start:
            start = text.rfind(" ", 0, start) + 1
        end = start + 210
        excerpt = ("…" if start else "") + text[start:end] + ("…" if end < len(text) else "")
        points.append(dict(text=excerpt, refs=[b.eid]))
    return dict(
        summary=points[0],
        methods=points[1:],
        findings=[],
        limits=[],
        specific=None,
        transferable=None,
        keywords=[],
        navigation=[
            dict(
                id=b.eid,
                at=b.name or b.heading,
                preview=b.text[:100],
                role=doc.item.role,
                attachment=doc.item.key,
                source="text",
            )
            for b in chosen
        ],
        versions={doc.item.key: doc.version},
        model="local_excerpt",
        excerpt_version=EXCERPT_VERSION,
        card_version=cards.VERSION,
        coverage=coverage([doc], {b.eid for b in chosen}, []),
        usage=dict(calls=0),
    )


class Shelf:
    """Incremental, per-attachment work. An interrupted item remains in the queue."""

    def __init__(self, nest):
        self.nest = nest
        with closing(nest.connect()) as db, db:
            legacy = not db.execute("SELECT 1 FROM sqlite_master WHERE name='card_sends'").fetchone()
            db.executescript("""
            CREATE TABLE IF NOT EXISTS jobs(parent PRIMARY KEY, revision, state, details);
            CREATE TABLE IF NOT EXISTS leaf_stamps(parent,key,stamp,PRIMARY KEY(parent,key));
            CREATE TABLE IF NOT EXISTS leaves(parent,key,version,role,payload,PRIMARY KEY(parent,key));
            BEGIN IMMEDIATE;
            CREATE TABLE IF NOT EXISTS card_sends(parent,key,version,PRIMARY KEY(parent,key));
            """)
            if legacy:
                # Pre-checkpoint releases cannot tell us which attachment was sent.
                # Preserve that uncertainty even when a subsequent edit adds an SI.
                db.execute("""INSERT INTO card_sends SELECT parent,'*','' FROM jobs
                              WHERE state='running' AND json_extract(details,'$.policy')='cards'""")
                unknown = dict(errors=dict(main="reader_failed"), failures=dict(main="card_unconfirmed"))
                db.execute(
                    """UPDATE jobs SET state='retry',details=? WHERE parent IN
                    (SELECT parent FROM card_sends WHERE key='*')""",
                    (compact(unknown),),
                )
            db.execute("UPDATE jobs SET state='pending' WHERE state='running'")
            # Revisit only unresolved older records. A software update must not initiate
            # paid reads, nor enqueue the entire shelf of a user with automatic reading.
            db.execute("""UPDATE jobs SET state='pending',details=json_set(details,'$.local_recheck',1)
                          WHERE state='retry' AND coalesce(json_extract(details,'$.roles_checked'),0)<2
                          AND (json_extract(details,'$.errors.main')='choose_attachments'
                               OR instr(details,'"role_unknown"')>0)""")

    def enqueue(self, parent, revision, force=False, *, local_on_restart=False):
        self.enqueue_many([(parent, revision)], force, local_on_restart=local_on_restart)

    def enqueue_many(self, revisions, force=False, *, local_on_restart=False):
        details = compact(dict(local_recheck=True)) if local_on_restart else "{}"

        def rows():
            for parent, revision in revisions:
                check_item(LIB, parent, None)
                yield parent, str(revision), details, force

        with closing(self.nest.connect()) as db, db:
            db.executemany(
                """INSERT INTO jobs VALUES(?,?,'pending',?) ON CONFLICT(parent)
                DO UPDATE SET revision=excluded.revision,state='pending',details=excluded.details
                WHERE jobs.revision!=excluded.revision OR ?""",
                rows(),
            )

    def next(self, selected):
        row = self.nest.one(
            "SELECT parent FROM jobs WHERE state='pending' ORDER BY parent=? DESC,rowid LIMIT 1",
            (selected,),
        )
        return row[0] if row else None

    def recheck_old_card(self, parent):
        # A previously "ready" card can have silently omitted a mislabelled
        # attachment. Repair only a stale card that the user actually opens.
        with closing(self.nest.connect()) as db, db:
            return db.execute(
                """UPDATE jobs SET state='pending',details=json_set(details,'$.local_recheck',1)
                   WHERE parent=? AND state='ready' AND coalesce(json_extract(details,'$.roles_checked'),0)<2""",
                (parent,),
            ).rowcount

    def refresh_excerpt(self, parent):
        # On first open only. Keep failed jobs and imported cards untouched.
        with closing(self.nest.connect()) as db, db:
            return db.execute(
                """UPDATE jobs SET state='pending',details=json_set(details,'$.local_recheck',1)
                   WHERE parent=? AND state='ready'
                   AND EXISTS (SELECT 1 FROM leaves WHERE parent=jobs.parent AND role='main')""",
                (parent,),
            ).rowcount

    def run(
        self,
        parent,
        reader=None,
        *,
        confirmed=None,
        upload=None,
        identify=None,
        retry_si=None,
        expected=None,
    ):
        nest = self.nest
        with nest.write_lock, closing(nest.connect()) as db, db:
            row = db.execute(
                """UPDATE jobs SET state='running' WHERE parent=? AND state='pending'
                AND (? IS NULL OR (revision=? AND details=?)) RETURNING revision,details""",
                (parent, expected and expected[0], *(expected or (None, None))),
            ).fetchone()
        if not row:
            return
        try:
            if json.loads(row[1]).get("local_recheck") and not confirmed:
                reader = None
            if identify is not None:
                if confirmed and attachment_roles.card_scope(nest.members(LIB, parent)) != confirmed:
                    raise Problem("select_again")
                roles = asyncio.run(attachment_roles.identify(nest.source, parent, identify, reader))
                if confirmed:
                    # The model may narrow the user's selection, never add a file
                    # or authorize new bytes. Reserve its preview in the same budget.
                    confirmed = {
                        key: (roles.get(key, role), stamp)
                        for key, (role, stamp) in confirmed.items()
                        if roles.get(key, role) in ("main", "supplement")
                    }
                    reader = copy(reader)
                    reader.max_chars -= attachment_roles.PREVIEW_CHARS
                else:
                    reader = None
            info = self.process(parent, reader, confirmed, upload, retry_si)
        except Problem as exc:
            if str(exc) == "background_paused":
                # Keep the original scope. Completed attachments are already durable.
                info = dict(json.loads(row[1]), state="pending")
            else:
                info = dict(state="retry", error=str(exc))
        except Exception:
            info = dict(state="retry", error="processing_failed")
        info["roles_checked"] = 2
        with nest.write_lock, closing(nest.connect()) as db, db:
            db.execute(
                """UPDATE jobs SET state=?,details=? WHERE parent=? AND revision=?
                AND state='running' AND details=?""",
                (info["state"], row[1] if info["state"] == "pending" else compact(info), parent, *row),
            )
        return info

    def build_leaf(self, parent, data, doc, reader, manual):
        """A crash after dispatch must not silently purchase the same reading twice."""
        nest, item = self.nest, doc.item
        request = copy(reader)
        window = getattr(reader, "card_window", None)

        def before_send():
            if not same_sources(nest.source.record(parent), data) or fingerprint(item) != item.stamp:
                raise Problem("evidence_changed")
            with nest.write_lock, closing(nest.connect()) as db, db:
                if reader.before_call:
                    reader.before_call()
                if getattr(reader, "current_files", None):
                    if reader.current_files().get(item.key) != reader.approved_files.get(item.key):
                        raise Problem("delegation_changed")
                if (
                    not manual
                    and db.execute(
                        """SELECT 1 FROM card_sends WHERE parent=?
                        AND (key='*' OR (key=? AND version=?))""",
                        (parent, item.key, doc.version),
                    ).fetchone()
                ):
                    raise Problem("card_unconfirmed")
                db.execute(
                    "INSERT OR REPLACE INTO card_sends VALUES(?,?,?)", (parent, item.key, doc.version)
                )

        request.before_call = before_send
        with window.slot(reader.before_call) if window else nullcontext():
            leaf = asyncio.run(cards.build([doc], [], request))
        if fingerprint(item) != item.stamp:
            raise Problem("evidence_changed")
        stamp = next(f.get("stamp") for f in data["files"] if f["key"] == item.key)
        with nest.write_lock, closing(nest.connect()) as db, db:
            db.execute(
                "INSERT OR REPLACE INTO leaves VALUES(?,?,?,?,?)",
                (parent, item.key, doc.version, item.role, compact(leaf)),
            )
            db.execute(
                "INSERT OR REPLACE INTO leaf_stamps VALUES(?,?,?)", (parent, item.key, compact(stamp))
            )
            db.execute("DELETE FROM card_sends WHERE parent=? AND key=?", (parent, item.key))
        return leaf

    def process(self, parent, reader, confirmed=None, upload=None, retry_si=None):
        nest = self.nest
        data = nest.source.record(parent)
        if data.get("deleted") or not data["files"]:
            sync_metadata(nest, {parent: data})
            return dict(state="empty")
        items = nest.members(LIB, parent)
        if retry_si is not None and (
            not confirmed
            or not retry_si
            or not retry_si <= {i.key for i in items if i.role == "supplement"}
        ):
            raise Problem("select_again")
        if confirmed:
            actual = attachment_roles.card_scope(items)
            if actual != confirmed:
                return dict(
                    state="retry",
                    errors={
                        key: "evidence_changed"
                        for key in actual.keys() | confirmed.keys()
                        if actual.get(key) != confirmed.get(key)
                    },
                )
        # A verified v0.5 overview may combine several sources. Preserve it
        # verbatim, never assign the joint conclusions to a single attachment.
        previous = nest.one("SELECT payload FROM cards WHERE library=? AND parent=?", (LIB, parent))
        if (
            not upload
            and not confirmed
            and previous
            and not nest.one("SELECT 1 FROM leaves WHERE parent=?", (parent,))
        ):
            try:
                nest.card(LIB, parent)
            except Problem:
                pass
            else:
                update_one(nest, parent, dict(data, files=items, membership=data["files"]))
                return dict(state="ready", legacy=True)
        stats, parts, errors, failures, skipped = {}, {}, {}, {}, {}
        leaves = []
        for i in sorted(items, key=lambda item: item.role != "main"):
            if not i.pdf:
                errors[i.key] = "pdf_unavailable"
                continue
            if i.role in ("translation", "duplicate", "alternate"):
                continue
            try:
                cloud_sha = (upload or {}).get(i.key)
                if cloud_sha and (
                    i.role not in ("main", "supplement")
                    or not same_sources(nest.source.record(parent), data)
                ):
                    raise Problem("evidence_changed")
                stats[i.key] = nest.ingest(LIB, parent, i, cloud_sha=cloud_sha)
                doc = Document(LIB, parent, nest.load(i, nest.row(LIB, parent, i.key)))
                if i.role not in ("main", "supplement"):
                    errors[i.key] = "role_unknown"
                    continue
                prior = nest.one("SELECT * FROM leaves WHERE parent=? AND key=?", (parent, i.key))
                leaf = None
                if prior and prior["version"] == doc.version and prior["role"] == i.role:
                    leaf = json.loads(prior["payload"])
                    if outdated_excerpt(leaf):
                        leaf = None
                # Pin the entire attachment set, but never bill the main again on an SI retry.
                manual = (
                    confirmed is not None
                    and i.key in confirmed
                    and (retry_si is None or i.key in retry_si)
                )
                if retry_si and i.role == "main" and (not leaf or leaf["model"] == "local_excerpt"):
                    raise Problem("evidence_changed")
                auto = False
                if confirmed is None and reader and (not leaf or leaf["model"] == "local_excerpt"):
                    blocker = automatic_blocker(reader, items, i)
                    if blocker:
                        skipped[i.key] = blocker
                    elif (
                        not same_sources(nest.source.record(parent), data)
                        or fingerprint(i) != doc.item.stamp
                    ):
                        raise Problem("evidence_changed")
                    else:
                        auto = True
                if manual and (
                    confirmed[i.key] != (i.role, doc.item.stamp)
                    or fingerprint(i) != doc.item.stamp
                    or not same_sources(nest.source.record(parent), data)
                ):
                    raise Problem("evidence_changed")
                if manual and not (reader and reader.model):
                    errors[i.key] = "reader_failed"
                    return dict(state="retry", errors=errors)
                elif manual or auto:
                    try:
                        leaf = self.build_leaf(parent, data, doc, reader, manual)
                    except (Problem, TimeoutError, ValueError) as exc:
                        if str(exc) == "background_paused":
                            raise
                        errors[i.key] = "reader_failed"
                        # Keep only a fixed error code, never a response or excerpt.
                        failures[i.key] = str(exc) if isinstance(exc, Problem) else type(exc).__name__
                        if manual and i.role == "main":
                            return dict(state="retry", errors=errors, failures=failures)
                        # A failed SI read must not discard a successful main.
                        # Reuse its previous verified leaf or fall back to a local excerpt.
                if not leaf:
                    leaf = local_card(doc)
                if fingerprint(i) != nest.row(LIB, parent, i.key)["sha"]:
                    raise Problem("evidence_changed")
                leaves.append((parent, i.key, doc.version, i.role, compact(leaf)))
                parts[i.key] = leaf
            except Problem as exc:
                if str(exc) == "background_paused":
                    raise
                errors[i.key] = str(exc)
                if confirmed and i.key in confirmed:
                    return dict(state="retry", errors=errors)
                if upload and i.key in upload:
                    return dict(state="retry", errors=errors, error="mineru_failed")
        # Catalog edits often happen while the reader is waiting for a response.
        # Refresh display metadata without discarding a verified leaf. A changed
        # DOI, cohort or attachment set still needs a new membership check.
        current = nest.source.record(parent)
        if not same_sources(current, data):
            raise Problem("source_changed_during_sync")
        data = current
        mains = [i.key for i in items if i.role == "main" and i.pdf]
        if len(mains) == 1 and mains[0] in parts:
            main = parts[mains[0]]
            card = dict(
                main, versions={}, navigation=[], coverage=dict(read={}, missing=[]), supplements=[]
            )
            for key, part in parts.items():
                card["versions"].update(part["versions"])
                card["coverage"]["read"].update(part["coverage"]["read"])
                card["coverage"]["missing"].extend(part["coverage"]["missing"])
                card["navigation"].extend(part["navigation"])
                if key != mains[0]:
                    if part.get("check_conditions"):
                        card["check_conditions"] = [
                            *card.get("check_conditions", []),
                            *part["check_conditions"],
                        ]
                    card["supplements"].append(
                        dict(attachment=key, summary=part["summary"], model=part["model"])
                    )
            card["coverage"]["missing"].extend(k + "/" + v for k, v in errors.items())
            if not any(i.role == "supplement" for i in items):
                card["coverage"]["missing"].append("SI/absent")
            if nest.source.record(parent) != data:
                raise Problem("source_changed_during_sync")
            sig = nest.signature(LIB, parent, parts)
            with nest.write_lock, closing(nest.connect()) as db, db:
                db.executemany("INSERT OR REPLACE INTO leaves VALUES(?,?,?,?,?)", leaves)
                stamps = {f["key"]: f.get("stamp") for f in data["files"]}
                db.executemany(
                    "INSERT OR REPLACE INTO leaf_stamps VALUES(?,?,?)",
                    ((parent, k, compact(stamps[k])) for k in parts),
                )
                db.execute(
                    "INSERT OR REPLACE INTO cards VALUES(?,?,?,?)", (LIB, parent, sig, compact(card))
                )
        else:
            errors.setdefault("main", "choose_attachments")
        if nest.source.record(parent) != data:
            raise Problem("source_changed_during_sync")
        update_one(
            nest,
            parent,
            dict(
                data,
                files=items,
                membership=data["files"],
                card_valid=len(mains) == 1 and mains[0] in parts,
            ),
        )
        result = dict(
            state="retry" if errors else "ready", files=stats, errors=errors, failures=failures
        )
        if skipped:
            result["skipped"] = skipped
        return result
