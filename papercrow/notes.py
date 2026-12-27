"""Fold before MCP serialization. One durable local reference per paper in a batch."""

import asyncio
import json
import re
import secrets
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .evidence import Document, unpack
from .grouping import group_check
from .index import path_for
from .intent import EXCEPTION
from .locate import sentences
from .nest import versions
from .reader import anonymous, compact
from .source import Problem, check_item


class Paper(BaseModel):
    model_config = ConfigDict(extra="forbid")
    parent: str
    attachments: list[str] = Field(min_length=1, max_length=12)
    confirmed_roles: dict[str, Literal["main", "supplement"]] = Field(default_factory=dict)
    keywords: list[str] = Field(default_factory=list, max_length=8)


def short_name(nest, library, key):
    path = path_for(nest, library)
    if path.is_file():
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            try:
                entry = db.execute("SELECT authors FROM metadata WHERE parent=?", (key,)).fetchone()
                if entry and (names := json.loads(entry[0])) and names[0]:
                    return names[0][:36]
            except (sqlite3.Error, ValueError):
                pass
            try:
                row = db.execute("SELECT title FROM papers WHERE parent=?", (key,)).fetchone()
                if row and row[0]:
                    return row[0][:42]
            except sqlite3.Error:
                pass
    return key


CONTROL_SENTENCE = re.compile(r"\bas (?:an? )?(?:additional )?control\b|作为.{0,6}对照", re.I)
OBSERVED = re.compile(r"\b(?:observed|detected|found|measured|recorded)\b|观察到|检测到|发现", re.I)


def overlooked(index, selected, cited):
    """An exact sentence, separate from the model's interpretation. Never scan unread blocks."""
    for eid in selected:
        if eid in cited:
            continue
        b = index[eid]
        if b.name:
            continue
        for line in sentences(b.text):
            if len(line) > 280 or re.search(r"[<>$]|!\[|://", line):
                continue
            if CONTROL_SENTENCE.search(line) and re.search(r"\bTable\s+S?\d+|表\s*S?\d+", line, re.I):
                return "对照原句", line, eid
            if EXCEPTION.search(line) and OBSERVED.search(line):
                return "例外原句", line, eid
    return None


def related_table(index, ids):
    for eid in ids:
        for number in re.findall(r"\bTable\s+(S?\d+)\b", index[eid].text, re.I):
            tables = [
                v.eid
                for v in index.values()
                if v.name == "Table " + number.upper()
                and v.eid.split(".")[2] == eid.split(".")[2]
                and len(v.text) <= 1400
            ]
            if len(tables) == 1 and tables[0] not in ids:
                return tables
    return []


def describe(note, docs, selected=(), *, replay=False):
    """Select one intact finding, retain any warning, never promote the general answer."""
    usage = note.get("usage", {})
    card = note.get("basis") == "card"
    mode = usage.get("reader")
    kind = (
        "回放"
        if replay
        else "旧卡"
        if card
        else "模拟"
        if mode == "mock"
        else "卡辅新读"
        if note.get("basis") == "card+text"
        else "新读"
    )
    if note.get("error"):
        return dict(via="读取失败" if usage.get("calls") else "未送读", error=note["error"]), [], []
    scope = note.get("coverage", {})
    missing = scope.get("missing", [])
    flags = [kind, "选段" if any(v.endswith("/unread") for v in missing) else "解析文本"]
    roles = {i.item.key: i.item.role for i in docs}
    if "SI/absent" in missing:
        flags.append("缺SI")
    elif "SI/unknown" in missing:
        flags.append("SI未确认")
    elif any(
        roles.get(k) == "supplement" and not seen.startswith("-/")
        for k, seen in scope.get("read", {}).items()
    ):
        flags.append("含SI")
    else:
        flags.append("SI未读")
    if any(v.endswith("/role_unknown") for v in missing):
        flags.append("待辨附件")
    if any(v.split("/")[-1] not in ("unread", "absent", "unknown", "role_unknown") for v in missing):
        flags.append("部分附件未读")
    if docs and not any(d.item.role == "main" for d in docs):
        flags.append("未确认正文")
    index = {b.eid: b for d in docs for b in d.blocks}
    points = note.get("findings", []) + ([note["lead"]] if note.get("lead") else [])
    if card:
        points = [dict(text=note["answer"], evidence_ids=note["evidence_ids"], kind="card")]
    ranked = []
    warnings = []
    for i, point in enumerate(points):
        blocks = [index[e] for e in point["evidence_ids"]]
        if not group_check(point["text"], blocks):
            warnings.append(dict(index=i, reason="numeric_group_unconfirmed"))
            continue
        if (
            re.search(
                r"(?:全文|作者|本文|该文)?未(?:涉及|测|讨论|报告|研究|考察)|没有(?:测|报告|研究|讨论)",
                point["text"],
            )
            and missing
        ):
            warnings.append(dict(index=i, reason="absence_requires_review"))
            continue
        evidence = " ".join(b.text for b in blocks)
        score = 3 if re.search(r"对照|例外|相比|少数|仅在|反而|相反|尽管", point["text"]) else 0
        if re.search(r"\bas (?:an? )?control\b|\ba few\b|对照组", evidence, re.I):
            score += 3
        if point["kind"] == "observation":
            score += 1
        if any(b.name.startswith("Fig") for b in blocks):
            score -= 1
        ranked.append((score, -i, point))
    if any(w["reason"] == "numeric_group_unconfirmed" for w in warnings):
        flags.append("有数值待核")
    if note.get("warning"):
        flags.append("摘要有冲突")
    text = "本次选段未找到可引用的答案"
    ids = []
    if ranked:
        _, _, point = max(ranked)
        ids = point["evidence_ids"]
        prefix = {"inference": "推断·", "interpretation": "作者解释·"}.get(point["kind"], "")
        text = prefix + point["text"]
    elif points:
        text = "回查原段，暂不采信概括"
        ids = points[0]["evidence_ids"]
    if ids and all(index[e].name.startswith("Fig") for e in ids):
        flags.append("仅图注")
    elif any(index[e].name.startswith("Fig") for e in ids):
        flags.append("含图注")
    short = dict(via="·".join(flags), text=text)
    if note.get("intent") in ("verify", "understand", "extract"):
        cue = overlooked(index, selected, ids if ranked else [])
        if cue:
            kind, quote, eid = cue
            if ranked:
                short["look"] = kind + "·" + quote
                ids = [eid, *ids]
            else:
                short["text"] = kind + "·" + quote
                ids = [eid]
    return short, [*ids, *related_table(index, ids)], warnings


def cited_ids(record):
    # The short answer ranks one finding. Opening a note must also reach
    # the sources of the other findings, including notes saved by older builds.
    ids = list(record.get("open_ids", ()))
    for point in record["note"].get("findings", ()):
        ids.extend(point.get("evidence_ids", ()))
    return list(dict.fromkeys(ids))


def verify_documents(desk, library, parent, keys):
    items = desk.originals(library, parent, keys)
    by_key = {i.key: i for i in items}
    if not set(keys) <= by_key.keys():
        raise Problem("attachment_not_in_item")
    if any(by_key[k].state in ("stale_pdf", "cache_changed") for k in keys):
        raise Problem("evidence_changed")
    return [Document(library, parent, by_key[k]) for k in keys]


def fold(desk, library, paper, number, note, audit, *, replay=False):
    docs = audit.pop("docs", [])
    if note.get("basis") == "card":
        docs = verify_documents(desk, library, paper.parent, paper.attachments)
    if not note.get("error") and {d.item.key: d.version for d in docs} != audit["versions"]:
        raise Problem("evidence_changed")
    current = versions(docs)
    if "identities" in audit and current != audit.pop("identities"):
        raise Problem("evidence_changed")
    brief, ids, warnings = describe(note, docs, audit.get("selected", ()), replay=replay)
    row = dict(n=number, paper=short_name(desk.source, library, paper.parent), **brief)
    entry = dict(
        library=library,
        parent=paper.parent,
        attachments=paper.attachments,
        identities=current,
        audit=audit,
        short=row,
        open_ids=ids,
        review=warnings,
        note=note,
    )
    return entry


class Notes:
    def __init__(self, desk):
        self.desk = desk
        self.file = getattr(desk, "project_notes", desk.source.root / "notes.sqlite")
        self.slots = asyncio.Semaphore(3)

    def status(self, library, parent=None, offset=0):
        reader = self.desk.reader
        result = reader.status(library, parent, offset)
        if parent:

            def access(key, role):
                if not reader.model:
                    return "unavailable"
                if f"{library}/{parent}/{key}" in reader.allowed:
                    return "fixed"
                if reader.can_select(library):
                    if role in ("main", "supplement"):
                        if result.get("delegation") in ("once", "always"):
                            return "permitted"
                        return "requires_user_selection"
                    if role == "candidate":
                        return "requires_user_selection_and_role"
                return "not_permitted"

            rows = self.desk.inspect(library, parent)["attachments"]
            result["attachments"] = [
                dict(key=i["key"], role=i["role"], cache=i["cache"], access=access(i["key"], i["role"]))
                for i in rows
            ]
        return result

    def with_keeps(self, result, budget=None):
        """Decorate a finished page only. Never feed notes back into search or a model."""
        items = result.get("items", [])
        if not items or not hasattr(self.desk, "project_notes") or not self.file.is_file():
            return result
        parents = {r["parent"] for r in items}
        hints = {}
        try:
            # Project databases also contain delegated reports. Read just the short question
            # of the newest human keep for each matching paper, without opening any PDF.
            with closing(
                sqlite3.connect(self.file.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.1)
            ) as db:
                for parent, question, batch in db.execute(
                    f"""SELECT json_extract(payload,'$.parent'), json_extract(payload,'$.question'), batch
                    FROM notes WHERE json_valid(payload) AND number=1
                    AND json_extract(payload,'$.audit.origin')='user'
                    AND json_extract(payload,'$.note.basis')='conversation'
                    AND json_extract(payload,'$.library')='users/0'
                    AND json_extract(payload,'$.parent') IN ({",".join("?" for _ in parents)})
                    ORDER BY created DESC, rowid DESC""",
                    tuple(parents),
                ):
                    if parent not in hints and isinstance(question, str) and question.strip():
                        title = " ".join(question.split())
                        hints[parent] = dict(
                            question=title if len(title) <= 48 else title[:47] + "…",
                            open_note=dict(batch=batch),
                        )
        except (OSError, sqlite3.Error):
            return result
        if not hints:
            return result
        # Do not displace results, change pagination, or annotate cached candidates in place.
        page = dict(result, items=list(items))
        for i, item in enumerate(items):
            if hint := hints.pop(item["parent"], None):
                page["items"][i] = dict(item, keep=hint)
                if budget is not None and len(compact(page)) > budget:
                    page["items"][i] = item
        return page

    def remember(self, parent, question, text, evidence_ids):
        if (
            not question.strip()
            or len(question) > 1200
            or not text.strip()
            or len(text) > 3000
            or not 1 <= len(evidence_ids) <= 6
        ):
            raise Problem("invalid_request")
        ids = list(dict.fromkeys(evidence_ids))
        keys = []
        for eid in ids:
            lib, owner, key, *_ = unpack(eid)
            if lib != "users/0" or owner != parent:
                raise Problem("invalid_evidence")
            if key not in keys:
                keys.append(key)
        docs = verify_documents(self.desk, "users/0", parent, keys)
        by_key = {d.item.key: d for d in docs}
        for eid in ids:
            by_key[unpack(eid)[2]].resolve(eid)
        record = dict(
            library="users/0",
            parent=parent,
            attachments=keys,
            identities=versions(docs),
            question=question.strip(),
            open_ids=ids,
            review=[],
            audit=dict(origin="user"),
            short=dict(n=1, paper=parent, via="共同留记", text=text.strip()),
            note=dict(status="saved", basis="conversation", answer=text.strip(), usage=dict(calls=0)),
        )
        return self.save([record])

    def connect(self):
        db = sqlite3.connect(self.file, timeout=10)
        db.execute("""CREATE TABLE IF NOT EXISTS notes(
            batch TEXT,number INTEGER,created TEXT,payload TEXT,PRIMARY KEY(batch,number))""")
        return db

    def save(self, records):
        batch = secrets.token_hex(6)
        stamp = datetime.now(timezone.utc).isoformat()
        with closing(self.connect()) as db, db:
            db.executemany(
                "INSERT INTO notes VALUES(?,?,?,?)",
                ((batch, r["short"]["n"], stamp, compact(r)) for r in records),
            )
        response = dict(batch=batch, notes=[r["short"] for r in records])
        if any(r["note"].get("usage", {}).get("calls") for r in records):
            response["reader"] = records[0]["audit"].get("model") or self.desk.reader.status()["model"]
        return response

    async def run(
        self, library, papers, question, intent, budget, use_card, user_selected, *, full=False
    ):
        if not 1 <= len(papers) <= 10 or len(set(p.parent for p in papers)) != len(papers):
            raise Problem("invalid_batch")
        for p in papers:
            check_item(library, p.parent, p.attachments)
            if any(not w.strip() or len(w) > 80 for w in p.keywords):
                raise Problem("invalid_keywords")
        # Fail before incurring charges if the local store cannot even be opened.
        with closing(self.connect()):
            pass

        async def one(n, p):
            status = self.desk.reader.status(library)
            audit = dict(
                model=status["model"], recipient=status["recipient"], selection_requested=user_selected
            )
            async with self.slots:
                note = {}
                try:
                    note = await self.desk.reader.ask(
                        library,
                        p.parent,
                        p.attachments,
                        question,
                        budget,
                        intent,
                        use_card,
                        user_selected=user_selected,
                        confirmed_roles=p.confirmed_roles,
                        keywords=p.keywords,
                        audit=audit,
                    )
                    return await asyncio.to_thread(fold, self.desk, library, p, n, note, audit)
                except Problem as e:
                    code = str(e)
                except Exception:
                    code = "source_unavailable"
                audit.pop("docs", None)
                usage = note.get("usage", {})
                return dict(
                    library=library,
                    parent=p.parent,
                    attachments=p.attachments,
                    audit=audit,
                    note=dict(status="error", error=code, usage=usage),
                    short=dict(
                        n=n,
                        paper=p.parent,
                        via="已调用·未完成" if usage.get("calls") else "未送读",
                        error=code,
                    ),
                )

        records = await asyncio.gather(*(one(i, p) for i, p in enumerate(papers, 1)))
        for row in records:
            row["question"] = anonymous({"text": question}, [row["parent"], *row["attachments"]])["text"]
            if row["note"].get("error"):
                policy = getattr(self.desk.reader, "delegation", None) or {}
                if row["note"]["error"] == "model_unavailable" and policy.get("reason"):
                    for data in [row["note"], row["short"]]:
                        data.update(reason=policy["reason"], next_step=policy["next_step"])
                elif row["note"]["error"] == "delegation_changed":
                    row["short"]["next_step"] = "委托授权或上限已变化，请重新查询 reader_status。"
        if full:
            row = records[0]
            result = dict(row["note"], review=row.get("review", []))
            if hasattr(self.desk, "project_notes"):
                result["batch"] = self.save(records)["batch"]
            return result
        return self.save(records)

    def checked(self, record):
        docs = verify_documents(
            self.desk, record["library"], record["parent"], list(record["identities"])
        )
        current = versions(docs)
        for doc in docs:
            saved = record["identities"][doc.item.key]
            if (
                saved["version"] not in doc.accepted_versions
                or saved["sha256"] != current[doc.item.key]["sha256"]
            ):
                raise Problem("evidence_changed")
        return docs

    def batch(self, batch):
        with closing(self.connect()) as db:
            records = [
                json.loads(r[0])
                for r in db.execute("SELECT payload FROM notes WHERE batch=? ORDER BY number", (batch,))
            ]
        if not records:
            raise Problem("note_not_found")
        rows = []
        for record in records:
            row = record["short"]
            if not record["note"].get("error"):
                try:
                    self.checked(record)
                except Problem as error:
                    row = dict(n=row["n"], paper=row["paper"], via="回查失败", error=str(error))
            rows.append(row)
        return dict(batch=batch, notes=rows)

    def open(self, batch, number=1, view="evidence"):
        if view == "batch":
            return self.batch(batch)
        if view not in ("detail", "evidence") or not 1 <= number <= 10:
            raise Problem("invalid_request")
        with closing(self.connect()) as db:
            row = db.execute(
                "SELECT created,payload FROM notes WHERE batch=? AND number=?", (batch, number)
            ).fetchone()
        if not row:
            raise Problem("note_not_found")
        record = json.loads(row[1])
        if record["note"].get("error"):
            return dict(created=row[0], **record) if view == "detail" else record["short"]
        docs = self.checked(record)
        if view == "detail":
            return dict(created=row[0], **record)
        by_key = {d.item.key: d for d in docs}
        ids = cited_ids(record)
        if not ids:
            return dict(status="no_cited_passage", short=record["short"])
        result = dict(
            via="原文回查", evidence=[by_key[k.split(".")[2]].resolve(k).material() for k in ids]
        )
        if record.get("audit", {}).get("origin") == "user":
            result.update(
                via="共同留记", created=row[0], question=record["question"], text=record["short"]["text"]
            )
        return result
