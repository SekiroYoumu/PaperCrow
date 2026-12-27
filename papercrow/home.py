"""One Zotero-owned writer per profile. Only the plugin can change grants and share notes."""

import asyncio
import json
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
import tomllib
from contextlib import closing
from multiprocessing.connection import Listener, answer_challenge, deliver_challenge
from pathlib import Path

from pydantic import StrictBool

from . import attachment_roles, library, pairing, see
from .credentials import stored
from .desk import Desk, read_conflicts
from .evidence import Document, unpack
from .handoff import Handoffs
from .index import path_for, sync_metadata
from .mineru_queue import upload_guard
from .model import ChatReader
from .nest import Nest, fingerprint
from .notes import Notes, cited_ids
from .pairing import save_json
from .providers import DEEPSEEK, compatible_target, loopback, service
from .reader import DEFAULT_CHARS, MAX_CHARS, Reading, compact, is_overview
from .server import create_server
from .shelf import LIB, Catalog, Shelf, outdated_excerpt, same_sources
from .source import KEY, MinerU, Problem
from .work_queue import CardWindow, take_jobs


def load(path, default=None):
    try:
        return json.loads(path.read_text("utf8"))
    except FileNotFoundError:
        return default


def context(root):
    return load(root / "context.json", {})


def expired(root):
    return time.time() - (root / "context.json").stat().st_mtime > 30


def project(root, uid):
    if not pairing.ID.fullmatch(uid):
        raise Problem("invalid_project")
    return root / "projects" / (uid + ".sqlite")


def limits(options):
    chars = options.get("max_chars", DEFAULT_CHARS)
    timeout = options.get("timeout", 60)
    if not (
        type(chars) is int
        and 2000 <= chars <= MAX_CHARS
        and type(timeout) is int
        and 15 <= timeout <= 300
    ):
        raise Problem("invalid_limits")
    return dict(max_chars=chars, timeout=timeout)


class Home:
    def __init__(self, root):
        self.root = root
        for d in ["projects", "commands", "drafts"]:
            (root / d).mkdir(exist_ok=True)
        self.settings = load(
            root / "settings.json", dict(parser="embedded", reader=False, auto=False, openurl="")
        )
        self.settings.update(limits(self.settings))
        self.settings.setdefault("target", DEEPSEEK)
        # The old checkbox only authorized future additions.
        self.settings.setdefault("existing", "demand")
        self.settings.setdefault("incoming", "cards" if self.settings["auto"] else "demand")
        self.settings.setdefault("inferred_incoming", False)
        self.settings.setdefault("inferred_existing", False)
        self.settings.setdefault("paused", False)
        self.baseline = set(self.settings.get("baseline", ()))
        self.settings.setdefault("profiles", [])
        self.settings.setdefault("manual_cards", False)
        self.settings.setdefault("mineru_upload", False)
        self.grant_lock = threading.RLock()
        self.active = {}
        self.window = CardWindow()
        self.preauthorized = {}
        self.grants = load(root / "grants.json", {})
        self.retired = load(root / "retired.json", {})
        initial = context(root)
        self.session = initial.get("session")
        self.catalog = Catalog(root / "catalog", initial.get("port", 23119))
        self.status = ""
        self.receipts = {}
        self.manual = {}
        self.manual_limits = {}
        self.manual_targets = {}
        self.retry_si = {}
        self.uploads = {}
        self.identifications = {}
        self.queue_lock = threading.Lock()
        self.visits = {}
        self.handoffs = Handoffs()
        self.revision = {}
        self.priority = {}
        self.stop = threading.Event()
        self.changed = threading.Event()
        self.setup()

    def setup(self):
        info = context(self.root)
        self.lib = info["library"]
        self.nest = Nest(
            self.catalog,
            dict(
                root=self.settings.get("nest", str(self.root / "shelf")),
                parser=self.settings["parser"],
                independent=self.settings["parser"] == "mineru",
            ),
            MinerU(Path(info["data"]), {LIB: self.lib}),
        )
        self.shelf = Shelf(self.nest)
        with closing(self.nest.connect()) as db, db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='catalog_state'").fetchone():
                # No provenance exists for pre-upgrade implicit background jobs.
                db.execute("DELETE FROM jobs WHERE state IN ('pending','running')")
            db.execute("""CREATE TABLE IF NOT EXISTS catalog_state(
                parent PRIMARY KEY, revision, membership, policy, cohort)""")
            if path_for(self.nest, LIB).is_file():
                self.revision = {
                    k: int(r) for k, r in db.execute("SELECT parent, revision FROM catalog_state")
                }

    def reader(self, allowed, ceiling=None, *, target=None, automatic=False):
        settings = self.settings
        current = settings["target"]
        if automatic:
            allowed = settings["auto"]
        elif target is not None and current != target:
            allowed = False
        mode = "chat" if allowed and settings["reader"] else "off"
        model = None
        if mode == "chat":
            key = stored(service(current))
            if key or loopback(current["base_url"]):
                model = ChatReader(current["base_url"], current["model"], key)
        budget = settings["max_chars"] if ceiling is None else min(ceiling, settings["max_chars"])
        return Reading(
            self.nest,
            model,
            max_chars=budget,
            timeout=settings["timeout"],
            selected_personal=bool(model),
            consent_chars=budget,
            consent_target=(current["base_url"] + "/chat/completions", current["model"]),
            mode=mode,
        )

    def desk(self, uid):
        grant = self.grants[uid]
        # Increasing the global limit never expands an existing delegation.
        desk = Desk(
            self.nest,
            self.reader(
                grant["delegate"],
                grant.get("max_chars", DEFAULT_CHARS),
                target=grant.get("target", DEEPSEEK),
            ),
        )
        self.bind_reader(desk.reader, uid, grant)
        desk.project_notes = project(self.root, uid)
        desk.personal_library = self.lib
        desk.scout = dict(
            enabled=grant["online"],
            openurl=self.settings.get("openurl", ""),
            browser_worker=str(self.root / "app" / "PaperCrowLibrary.exe"),
        )
        if self.settings.get("profile"):
            desk.scout.update({k: self.settings[k] for k in ("python", "profile")})
        return desk

    def bind_reader(self, reader, uid, grant):
        mode = grant.get("delegation", "explicit") if grant["delegate"] else "off"
        if not self.settings["reader"]:
            reason, hint = "reader_disabled", "请先在 Zotero 设置 → PaperCrow → 解析与阅读中启用模型。"
        elif not grant["delegate"]:
            reason, hint = (
                "connection_local_only",
                "Zotero 已启用阅读模型，此连接仅可查阅。请在 PaperCrow → Agent 连接 → 管理中允许委托阅读。",
            )
        elif grant.get("target", DEEPSEEK) != self.settings["target"]:
            reason, hint = "target_changed", "阅读模型已变更。请在 Agent 连接 → 管理中核对并重新授权。"
        elif not reader.model:
            reason, hint = "key_required", "请在解析与阅读中检查当前模型的密钥。"
        else:
            reason, hint = None, None
        reader.delegation = dict(delegation=mode, reason=reason, next_step=hint)
        # Prior grants only mentioned selected papers. Do not silently widen their scope.
        reader.delegation["forage"] = dict(
            allowed=bool(not reason and mode in ("once", "always") and grant.get("forage") is True),
            sends="问题、候选题名、卡片短摘和个人库正文或 SI 选段，使用临时编号。按账户计费。",
            max_calls=2,
            total_chars=reader.max_chars,
            timeout_seconds=min(reader.timeout, 60),
        )
        if not reason and not reader.delegation["forage"]["allowed"]:
            reader.delegation["forage"]["next_step"] = (
                "原授权不含觅食。可在 Agent 连接 → 管理中核对并重新授权。"
            )
        if not reason and mode in ("once", "always"):
            reader.delegation.update(scope="agent_selected_personal_main_or_SI")
        if reason:
            reader.delegation["delegation"] = "paused" if grant["delegate"] else "off"
            return
        # A tool server is created per request. All papers and retries of this batch
        # share the same ticket. An old-card hit never enters this function.
        consumed = None

        def before_call():
            nonlocal consumed
            with self.grant_lock:
                current = self.grants.get(uid)
                if (
                    current is not (consumed or grant)
                    or not self.settings["reader"]
                    or self.settings["target"] != grant.get("target", DEEPSEEK)
                    or self.settings["max_chars"] < reader.max_chars
                ):
                    raise Problem("delegation_changed")
                if mode == "once" and consumed is None:
                    updated = dict(grant, delegate=False, delegation="off")
                    self.replace_grant(uid, updated)
                    consumed = updated

        reader.before_call = before_call

    def replace_grant(self, uid, updated):
        grants = {**self.grants, uid: updated}
        save_json(self.root / "grants.json", grants)
        self.grants = grants

    def selected(self, bookmark=None, *, originals=None):
        current = context(self.root) if bookmark is None else bookmark
        parent = current.get("parent")
        if not parent:
            return dict(status="select_one_personal_item")
        p = self.catalog.record(parent)
        if p.get("deleted") or (
            current.get("attachment")
            and bookmark is not None
            and not any(f["key"] == current["attachment"] for f in p["files"])
        ):
            return dict(status="item_unavailable")
        job = self.nest.one("SELECT state,details FROM jobs WHERE parent=?", (parent,))
        if not job:
            # Even the item that was selected when Zotero started is metadata-only.
            return dict(
                status="selected",
                library=LIB,
                parent=parent,
                title=p["title"],
                attachment=current.get("attachment", ""),
                job="catalog",
                files=[
                    dict(
                        key=f["key"],
                        filename=f["filename"],
                        available=bool(f.get("path")),
                        role="candidate",
                        why="尚未检查附件",
                        state="not_synced",
                        stamp="",
                    )
                    for f in p["files"]
                ],
            )
        items = self.nest.originals(LIB, parent)
        if originals is not None:
            originals.update((item.key, item) for item in items)
        details = json.loads(job[1]) if job else {}
        files = [
            dict(
                key=i.key,
                role=i.role,
                why=i.why,
                available=bool(i.pdf),
                state=i.state,
                stamp=(i.stamp if i.state == "ready" else fingerprint(i)) if i.pdf else "",
                backend=row["backend"] if (row := self.nest.row(LIB, parent, i.key)) else "",
                filename=next(f["filename"] for f in p["files"] if f["key"] == i.key),
            )
            for i in items
        ]
        return dict(
            status="selected",
            library=LIB,
            parent=parent,
            title=p["title"],
            files=files,
            role_conflict=any(i.why == attachment_roles.CONFLICT for i in items),
            attachment=current.get("attachment", ""),
            job=job[0] if job else "catalog",
            trouble=details.get("errors", {}),
            reader_errors=details.get("failures", {}),
            failure=details.get("error"),
        )

    def tools(self, uid, bookmark=None, channel=None, *, requested_tool=None):
        grant = self.grants[uid]
        desk = self.desk(uid)
        server = create_server(desk, requested_tool=requested_tool)

        @server.tool(structured_output=False)
        def current(delivered: bool = False) -> str:
            """Live Zotero selection. For the paper explicitly sent via right-click use delivered=true,
            even if the selection has since changed. A missing delivery never falls back to selection."""
            if delivered and not bookmark:
                return compact(dict(status="no_delivery"))
            return compact(
                dict(
                    self.selected(bookmark if delivered else None),
                    delivery=bookmark,
                    connection=channel[:5] if channel else None,
                    project=grant["project"],
                    reader=desk.reader.status(),
                    online=grant["online"],
                    write=grant["write"],
                    cards="browse(parents=[parent],full=true)",
                )
            )

        @server.tool(structured_output=False)
        def first_page(delivered: bool = False):
            """Show page 1 of the selected PDF, or the right-click delivery with delivered=true."""
            if delivered and not bookmark:
                return compact(dict(status="no_delivery"))
            choice = bookmark if delivered else context(self.root)
            parent = choice.get("parent")
            if not parent:
                return compact(dict(status="select_one_personal_item"))
            key = choice.get("attachment")
            if not key:
                return see.deliver(see.figure, desk, library=LIB, parent=parent, page=1)
            # Read just the requested PDF, without loading text caches for siblings.
            items = self.nest.members(LIB, parent)
            candidates = [i for i in items if (i.key == key if key else i.role == "main")]
            if len(candidates) != 1:
                return compact(dict(status="select_pdf_in_zotero", selection=self.selected(choice)))
            if not candidates[0].pdf:
                return compact(dict(status="sync_attachment_then_retry"))
            return see.deliver(
                see.first_page,
                desk,
                parent=parent,
                item=candidates[0],
            )

        @server.tool(structured_output=False)
        def remember(
            parent: str, question: str, text: str, evidence_ids: list[str], confirmed: StrictBool = False
        ) -> str:
            """讨论有了新判断、关键对照或想追的问题，收尾时可提议留一句。普通查阅略过。用户明确同意才设 confirmed=true。
            question 写短题，text 用讨论原话凝练一两句，分清作者观察与我们的想法。附同篇 1–6 个原文编号。仅存本配对。"""
            if not confirmed:
                return compact(dict(error="confirmation_required"))
            try:
                return compact(Notes(desk).remember(parent, question, text, evidence_ids))
            except Problem as exc:
                return compact(dict(error=str(exc)))

        if grant["write"]:

            @server.tool(structured_output=False)
            def propose_note(parent: str, text: str) -> str:
                """Propose a research note. Only a human confirmation in Zotero will create it."""
                if (
                    not KEY.fullmatch(parent)
                    or parent != context(self.root).get("parent")
                    or not 1 <= len(text.strip()) <= 3000
                ):
                    return compact(dict(status="select_item_and_review"))
                save_json(
                    self.root / "drafts" / (secrets.token_hex(12) + ".json"),
                    dict(parent=parent, text=text, owner=uid),
                )
                return compact(dict(status="awaiting_human_confirmation"))

        return server

    async def prepare_text(self, key, attachments):
        """Coalesce foreground requests. Wait only for this paper, never for the backfill."""
        if not isinstance(key, str) or not KEY.fullmatch(key):
            return
        try:
            paper = self.catalog.record(key)
        except Problem:
            return
        files = {f["key"] for f in paper.get("files", []) if f.get("path")}
        if attachments is not None:
            if not isinstance(attachments, list) or not all(isinstance(k, str) for k in attachments):
                return
            files.intersection_update(attachments)
        if not files or self.settings["parser"] == "off":
            return
        try:
            stamp = str((self.catalog.folder / (key + ".json")).stat().st_mtime_ns)
            # Explicit side-panel actions and pre-upgrade cards may have a different
            # revision scheme. Reuse matching text after validating current bytes.
            prior = self.nest.one("SELECT state,revision FROM jobs WHERE parent=?", (key,))
            if prior and prior[0] == "ready" and prior[1] != stamp:
                ready = {i.key for i in self.nest.fetch(LIB, key) if i.state == "ready"}
                if files <= ready:
                    return
        except (Problem, OSError):
            return
        with self.queue_lock:
            job = self.nest.one("SELECT state,revision,details FROM jobs WHERE parent=?", (key,))
            if job and job[1] == stamp:
                if job[0] == "ready":
                    return
                if job[0] == "retry":
                    completed = json.loads(job[2]).get("files", {})
                    if files <= completed.keys():
                        return
            if not job or job[0] not in ("pending", "running"):
                self.shelf.enqueue(key, stamp, True, local_on_restart=True)
            self.priority[key] = True
        for _ in range(100):
            job = self.nest.one("SELECT state FROM jobs WHERE parent=?", (key,))
            if not job or job[0] not in ("pending", "running"):
                return
            await asyncio.sleep(0.1)
        return dict(status="indexing", parent=key, retry=True, retry_after_seconds=2)

    async def dispatch(self, uid, packet):
        grant = self.grants.get(uid)
        if not grant:
            return dict(error="revoked")
        channel = packet.get("channel")
        bookmark = None
        if channel:
            if not isinstance(channel, str) or not pairing.ID.fullmatch(channel):
                return dict(error="invalid_session")
            if packet.get("op") == "close":
                self.handoffs.close(uid, channel)
                return {}
            bookmark = self.handoffs.touch(
                uid, channel, used=packet.get("op") == "call", notified=packet.get("notified")
            )
            if packet.get("op") == "pulse":
                return dict(delivery=bookmark)
        self.visits[uid] = int(time.time())
        if packet.get("op") == "list":
            server = self.tools(uid, bookmark, channel)
            return dict(
                tools=[t.model_dump(mode="json", exclude_none=True) for t in await server.list_tools()]
            )
        name, args = packet["name"], packet["arguments"]
        if name != "acquire":
            # Bind the original grant and delivery before any asynchronous preparation.
            server = self.tools(uid, bookmark, channel, requested_tool=name)
        if args.get("library", LIB) not in (LIB, "local/0"):
            return dict(error="personal_only")
        evidence_ids = args.get("evidence_ids")
        if evidence_ids is not None and not isinstance(evidence_ids, list):
            return dict(
                error="invalid_evidence_ids", next_step="请传同篇证据编号数组，单条可用 evidence_id。"
            )
        if not grant["online"] and (
            args.get("library") == "local/0"
            or any(
                isinstance(v, str) and v.startswith("l0.")
                for v in [args.get("evidence_id"), *(evidence_ids or [])]
            )
        ):
            return dict(error="staging_not_authorized")
        if args.get("library", LIB) == LIB and (
            name == "locate" or name == "read" and args.get("at") and not read_conflicts(args)
        ):
            files = [args["attachment"]] if args.get("attachment") else args.get("attachments")
            pending = await self.prepare_text(args.get("parent"), files)
            if pending:
                return pending
        if name == "browse":
            targets = (args.get("parents") or [])[:10]
            deadline = time.monotonic() + 10
            for key in targets:
                if not key or not KEY.fullmatch(key):
                    continue
                while True:
                    job = self.nest.one("SELECT state FROM jobs WHERE parent=?", (key,))
                    if job and job[0] in ("pending", "running"):
                        if self.settings["paused"] or time.monotonic() > deadline:
                            return dict(
                                status="card_pending",
                                parent=key,
                                retry=True,
                                paused=self.settings["paused"],
                            )
                        await asyncio.sleep(0.1)
                    else:
                        break
        if uid not in self.grants:
            return dict(error="revoked")
        if not grant["online"] and (
            name == "acquire" or name == "trace" and args.get("online") not in (None, False)
        ):
            return dict(error="online_not_authorized")
        if (
            name == "acquire"
            and not grant["write"]
            and (args.get("file_to") or args.get("confirm_file"))
        ):
            return dict(error="write_not_authorized")
        if name == "browse" and args.get("snapshot"):
            return dict(error="check_current_version")
        if (
            name in ("ask", "ask_many")
            and grant["delegate"]
            and grant.get("delegation", "explicit") == "explicit"
            and self.settings["reader"]
            and grant.get("target", DEEPSEEK) == self.settings["target"]
        ):
            if args.get("user_selected") is not True:
                return dict(
                    error="explicit_selection_required",
                    next_step="原授权仅限用户指定的论文。确认后传 user_selected=true，或在 Agent 连接 → 管理中授权按任务选文。",
                )
        if name in ("ask", "ask_many") and args.get("library", LIB) == LIB:
            papers = args.get("papers", [args])
            if len(papers) <= 10 and (
                grant["delegate"]
                or (is_overview(args.get("question", "")) and args.get("use_card", True))
            ):
                jobs = [
                    self.prepare_text(p.get("parent"), p.get("attachments"))
                    for p in papers
                    if p.get("attachments")
                ]
                for pending in await asyncio.gather(*jobs):
                    if pending:
                        return pending
        if name == "acquire":
            # The Connector verifies live membership, including items outside the watched catalog.
            from .source import Zotero

            desk = self.desk(uid)
            desk.source = Nest(
                Zotero(None, port=context(self.root)["port"]), self.nest.settings, self.nest.plugin
            )
            desk.originals = desk.source.originals
            server = create_server(desk, requested_tool=name)
        contents = await server.call_tool(name, args)
        if name in ("ask", "ask_many", "propose_note", "remember"):
            self.changed.set()
        if uid not in self.grants:
            return dict(error="revoked")
        return dict(contents=[c.model_dump(mode="json", exclude_none=True) for c in contents])

    def connection(self, conn):
        with conn:
            try:
                uid = conn.recv_bytes(32).decode("ascii")
                if uid not in self.grants:
                    return
                key = pairing.secret(uid)
                deliver_challenge(conn, key)
                answer_challenge(conn, key)
                data = json.loads(conn.recv_bytes(128000))
                result = asyncio.run(self.dispatch(uid, data))
            except Exception:
                result = dict(error="check_selection_and_permissions")
            try:
                conn.send_bytes(compact(result).encode())
            except OSError:
                pass

    def listen(self):
        with Listener(pairing.pipe_name(self.root), family="AF_PIPE") as endpoint:
            while not self.stop.is_set():
                try:
                    conn = endpoint.accept()
                except OSError:
                    continue
                threading.Thread(target=self.connection, args=(conn,), daemon=True).start()

    def notes(self, uid):
        return Notes(self.desk(uid))

    def record_action(self, c):
        origin = c["owner"]
        if origin != "legacy" and origin not in self.grants and origin not in self.retired:
            raise Problem("revoked")
        path = project(self.root, origin) if origin != "legacy" else self.nest.root / "notes.sqlite"
        args = (c["batch"], int(c["number"]))
        with closing(sqlite3.connect(path)) as db, db:
            if c["action"] == "forget":
                db.execute("DELETE FROM notes WHERE batch=? AND number=?", args)
                return "已清理这张短笺"
            dest = c["target"]
            if dest == origin or dest not in self.grants:
                raise Problem("invalid_target")
            row = db.execute("SELECT payload FROM notes WHERE batch=? AND number=?", args).fetchone()
            if not row:
                raise Problem("note_not_found")
            record = json.loads(row[0])
            recipient = self.notes(dest)
            recipient.checked(record)
            record["short"]["n"] = 1
            result = recipient.save([record])
            return "仅分享了这张短笺，新批号 " + result["batch"] + " · 1"

    def command(self, c):
        if c["action"] in (
            "pair",
            "approve_limit",
            "manage_reader",
            "authorize_cards",
            "revoke",
            "settings",
            "pause",
            "advanced",
        ):
            with self.grant_lock:
                return self._command(c)
        return self._command(c)

    def _command(self, c):
        action = c["action"]
        current = self.settings["target"]
        if action == "deliver":
            selection = context(self.root)
            parent = c.get("parent")
            attachment = c.get("attachment", "")
            if (
                not parent
                or parent != selection.get("parent")
                or attachment != selection.get("attachment", "")
            ):
                raise Problem("select_again")
            paper = self.catalog.record(parent)
            if paper.get("deleted") or (
                attachment and not any(f["key"] == attachment for f in paper["files"])
            ):
                raise Problem("select_again")
            grant = self.grants.get(c["id"])
            if not grant:
                raise Problem("agent_offline")
            ticket = c.get("ticket")
            if ticket is not None and not re.fullmatch("[a-zA-Z0-9]{16}", ticket):
                raise Problem("select_again")
            self.handoffs.send(c["id"], c["channel"], parent, attachment, ticket)
            return "已放入 " + grant["client"] + " · " + grant["project"] + " 的收件栏。"
        if action == "inventory":
            from .inventory import inventory

            paths = [self.nest.root / "notes.sqlite"]
            paths.extend(project(self.root, uid) for uid in {*self.grants, *self.retired})
            save_json(
                self.root / "inventory.json",
                dict(session=c.get("session"), library=self.lib, **inventory(self.nest, paths)),
            )
            return "已刷新本地记录。"
        if action in ("make_card", "identify", "approve_limit") or (
            action == "pair"
            and c.get("delegate")
            or action == "advanced"
            and (c.get("confirm_auto") or c.get("confirm_cards"))
        ):
            if c.get("target", DEEPSEEK) != current:
                raise Problem("check_target")
        if action == "advanced":
            options = limits(c["options"])
            if "openurl" in c["options"]:
                address = c["options"]["openurl"].strip()
                options["openurl"] = library.resolver({"openurl": address}) if address else ""
            if (
                self.settings["auto"]
                and options["max_chars"] > self.settings["max_chars"]
                and c.get("confirm_auto") is not True
            ):
                raise Problem("confirm_auto")
            if (
                options["max_chars"] > self.settings["max_chars"]
                and self.settings["manual_cards"]
                and c.get("confirm_cards") is not True
            ):
                raise Problem("check_budget")
            updated = dict(self.settings, **options)
            save_json(self.root / "settings.json", updated)
            self.settings = updated
            return "高级设置已保存。已有连接的授权不会自动扩大。"
        if action == "authorize_cards":
            if c.get("target") != current:
                raise Problem("check_target")
            if (
                c.get("confirm") is not True
                or c.get("max_chars") != self.settings["max_chars"]
                or not self.settings["reader"]
            ):
                raise Problem("check_budget")
            updated = dict(self.settings, manual_cards=True)
            save_json(self.root / "settings.json", updated)
            self.settings = updated
            return "已允许手动建卡。"
        if action == "manage_reader":
            grant = self.grants.get(c["id"])
            mode = c.get("mode")
            if not grant or mode not in ("off", "once", "always") or c.get("confirm") is not True:
                raise Problem("check_budget")
            if mode != "off":
                if c.get("target") != current:
                    raise Problem("check_target")
                if c.get("max_chars") != self.settings["max_chars"]:
                    raise Problem("check_budget")
                if not self.reader(True).model:
                    raise Problem("key_required")
            self.replace_grant(
                c["id"],
                dict(
                    grant,
                    delegate=mode != "off",
                    delegation=mode,
                    forage=mode != "off" and c.get("forage") is True,
                    target=current,
                    max_chars=self.settings["max_chars"],
                ),
            )
            return "此连接的委托阅读设置已更新。"
        if action == "approve_limit":
            grant = self.grants.get(c["id"])
            if (
                not grant
                or not grant["delegate"]
                or c.get("confirm") is not True
                or c.get("max_chars") != self.settings["max_chars"]
            ):
                raise Problem("check_budget")
            grants = {**self.grants, c["id"]: dict(grant, max_chars=c["max_chars"], target=current)}
            save_json(self.root / "grants.json", grants)
            self.grants = grants
            return "已更新此连接的阅读模型和上限。"
        if action == "pair":
            url = c.get("openurl") if c.get("online") is True else None
            if url:
                library.resolver({"openurl": url})
            uid = secrets.token_hex(16)
            label = c["project"].strip()
            manual = c["client"] == pairing.CUSTOM
            client = c.get("agent", "").strip() if manual else c["client"]
            if (
                not 1 <= len(label) <= 60
                or c.get("local") is not True
                or not 1 <= len(client) <= 60
                or not client.isprintable()
                or (not manual and client not in pairing.paths())
            ):
                raise Problem("local_consent_required")
            budget = c.get("max_chars", DEFAULT_CHARS)
            if c.get("delegate") is True and budget != self.settings["max_chars"]:
                raise Problem("check_budget")
            grant = dict(
                id=uid,
                client=client,
                project=label,
                max_chars=self.settings["max_chars"],
                switch_legacy=c.get("switch_legacy") is True,
                **{k: c.get(k) is True for k in ("write", "online", "delegate")},
            )
            if manual:
                grant.update(manual=True, code=secrets.token_hex(8))
            if grant["delegate"]:
                if not self.reader(True).model:
                    raise Problem("key_required")
                grant["target"] = current
                if c.get("delegation") == "always":
                    grant["delegation"] = "always"
                    grant["forage"] = c.get("forage") is True
            if any(
                g["client"] == client
                and bool(g.get("manual")) == manual
                and (not manual or g["project"] == label)
                for g in self.grants.values()
            ):
                raise Problem("already_paired")
            pairing.secret(uid, "new")
            try:
                pairing.registration(self.root, grant)
                try:
                    save_json(self.root / "grants.json", {**self.grants, uid: grant})
                except Exception:
                    pairing.registration(self.root, grant, True)
                    raise
            except Exception:
                pairing.secret(uid, "delete")
                raise
            self.grants[uid] = grant
            if url is not None:
                self.settings["openurl"] = url
                save_json(self.root / "settings.json", self.settings)
            if manual:
                return "已授权。复制连接提示词，交给这台电脑上的 Agent。"
            return "已写入并核对配置。请重新打开客户端或刷新 MCP。"
        if action == "revoke":
            grant = self.grants.pop(c["id"])
            self.handoffs.close(c["id"])
            save_json(self.root / "grants.json", self.grants)
            self.retired[grant["id"]] = grant["project"]
            save_json(self.root / "retired.json", self.retired)
            try:
                pairing.secret(grant["id"], "delete")
                pairing.registration(self.root, grant, True)
            except Exception:
                return "授权已撤销。客户端可能仍显示失效的连接。"
            if grant.get("manual"):
                return "已撤销。可在对方客户端删除失效的 MCP 配置。"
            return "已撤销，其他项目不受影响"
        if action == "evidence":
            owner = c["owner"]
            if owner == "legacy":
                notes = Notes(Desk(self.nest))
            elif owner in self.retired:
                notes = Notes(Desk(self.nest))
                notes.file = project(self.root, owner)
            else:
                notes = self.notes(owner)
            opened = notes.open(c["batch"], int(c["number"]))
            return (
                "\n\n".join(v["text"][:600] for v in opened.get("evidence", [])[:3])
                or "这张短笺没有可回查的原句"
            )
        if action in ("share", "forget"):
            return self.record_action(c)
        if action == "pause":
            updated = dict(self.settings, paused=c.get("paused") is True)
            save_json(self.root / "settings.json", updated)
            self.settings = updated
            if not updated["paused"]:
                with closing(self.nest.connect()) as db:
                    for (key,) in db.execute("SELECT parent FROM catalog_state WHERE revision='0'"):
                        self.revision.pop(key, None)
            self.changed.set()
            return "已暂停后台整理。" if updated["paused"] else "已继续后台整理。"
        if action == "estimate":
            return compact(self.card_estimate(c["files"]))
        if action == "settings":
            options = c["options"]
            existing = options.get("existing", "demand")
            incoming = options.get("incoming", "cards" if options.get("auto") else "demand")
            if any(v not in ("demand", "index", "cards") for v in (existing, incoming)):
                raise Problem("invalid_policy")
            automatic = "cards" in (existing, incoming)
            if automatic and options["reader"] is not True:
                raise Problem("key_required")
            if automatic and options.get("max_chars", DEFAULT_CHARS) != self.settings["max_chars"]:
                raise Problem("check_budget")
            if options["parser"] not in ("embedded", "off", "mineru"):
                raise Problem("invalid_parser")
            if options["parser"] == "mineru" and not stored("mineru"):
                raise Problem("mineru_key_required")
            target = current
            profiles = self.settings["profiles"]
            if options["reader"] is True:
                target = options.get("target", DEEPSEEK)
                if target != DEEPSEEK:
                    try:
                        checked = compatible_target(target["base_url"], target["model"])
                    except (KeyError, TypeError, ValueError):
                        raise Problem("model_config_invalid") from None
                    if checked != target:
                        raise Problem("model_config_invalid")
                    profiles = [checked] + [p for p in profiles if p != checked][:19]
                if not loopback(target["base_url"]) and not stored(service(target)):
                    raise Problem("key_required")
                if (
                    incoming == "cards"
                    and (target != current or self.settings["incoming"] != "cards")
                    and c.get("confirm_auto") is not True
                ):
                    raise Problem("confirm_auto")
            approved = {}
            bulk = existing == "cards" and c.get("confirm_existing") is True
            if existing == "cards":
                approved = self.settings.get("approved_files", {})
                if bulk:
                    if not isinstance(c.get("files"), dict):
                        raise Problem("confirm_auto")
                    # The preview excludes existing AI leaves. Do not give the worker
                    # permission to bill those versions even if a role changes later.
                    approved = self.missing_cards(c["files"])
                elif target != current or self.settings["existing"] != "cards":
                    raise Problem("confirm_auto")

            # Old confirmations covered labelled attachments only. A plain settings
            # save, restarting or upgrading must never widen either permission.
            def inferred(cohort, enabled, confirmed):
                if not enabled:
                    return False
                if confirmed:
                    return c.get("confirm_inferred") is True
                return self.settings.get("inferred_" + cohort, False)

            updated = dict(
                self.settings,
                manual_cards=options["reader"] is True
                and options.get("manual_cards") is True
                and options.get("max_chars") == self.settings["max_chars"],
                target=target,
                profiles=profiles,
                parser=options["parser"],
                mineru_upload=options["parser"] == "mineru" and options.get("mineru_upload") is True,
                reader=options["reader"] is True,
                auto=automatic,
                existing=existing,
                incoming=incoming,
                inferred_existing=inferred("existing", existing == "cards", bulk),
                inferred_incoming=inferred(
                    "incoming", incoming == "cards", c.get("confirm_auto") is True
                ),
                approved_files=approved,
                baseline=c.get("baseline", self.settings.get("baseline", [])),
            )
            save_json(self.root / "settings.json", updated)
            if bulk or any(
                updated.get(k) != self.settings.get(k)
                for k in ("existing", "incoming", "approved_files", "parser", "baseline")
            ):
                self.baseline = set(updated["baseline"])
                self.revision.clear()
                with closing(self.nest.connect()) as db, db:
                    db.execute("UPDATE catalog_state SET revision='0'")
                    if bulk:
                        # A deliberate refill must retry failed and local-only leaves
                        # even when policy, file stamps and model have not changed.
                        db.executemany(
                            """DELETE FROM card_sends WHERE parent=? AND key IN (?, '*') AND NOT EXISTS
                            (SELECT 1 FROM jobs WHERE jobs.parent=card_sends.parent
                            AND state IN ('pending','running'))""",
                            ((parent, key) for parent, files in approved.items() for key in files),
                        )
                        db.executemany(
                            """UPDATE catalog_state SET policy='' WHERE parent=? AND NOT EXISTS
                            (SELECT 1 FROM jobs WHERE jobs.parent=catalog_state.parent
                            AND state IN ('pending','running'))""",
                            ((key,) for key in approved),
                        )
            self.settings = updated
            self.nest.settings["parser"] = self.settings["parser"]
            self.nest.settings["independent"] = self.settings["parser"] == "mineru"
            return "已保存。"
        if action == "identify":
            parent = c["parent"]
            if context(self.root).get("parent") != parent or c.get("confirm") is not True:
                raise Problem("select_again")
            if not self.reader(True).model:
                raise Problem("key_required")
            items = self.nest.members(LIB, parent)
            targets = attachment_roles.candidates(items)
            if (
                not attachment_roles.needs_choice(items)
                or not 2 <= len(targets) <= 6
                or any(not f.pdf for f in targets)
                or {f.key: fingerprint(f) for f in targets} != c.get("scope")
            ):
                raise Problem("select_again")
            with self.queue_lock:
                job = self.nest.one("SELECT state,revision FROM jobs WHERE parent=?", (parent,))
                if not job or job[0] not in ("ready", "retry"):
                    raise Problem("card_pending")
                self.shelf.enqueue(parent, job[1], True)
                self.identifications[parent] = c["scope"]
                self.manual_targets[parent] = current
            return "正在辨认附件"
        if action == "parse_pdf":
            if c.get("preauthorized") and not self.settings["mineru_upload"]:
                raise Problem("select_again")
            parent = c["parent"]
            if context(self.root).get("parent") != parent or c.get("confirm") is not True:
                raise Problem("select_again")
            if self.settings["parser"] != "mineru" or not stored("mineru"):
                raise Problem("mineru_key_required")
            item = next((i for i in self.nest.members(LIB, parent) if i.key == c["file"]), None)
            if (
                not item
                or not item.pdf
                or item.role not in ("main", "supplement")
                or item.role != c.get("role")
                or fingerprint(item) != c.get("stamp")
            ):
                raise Problem("select_again")
            with self.queue_lock:
                job = self.nest.one("SELECT state,revision FROM jobs WHERE parent=?", (parent,))
                if not job or job[0] not in ("ready", "retry"):
                    raise Problem("card_pending")
                self.shelf.enqueue(parent, job[1], True)
                self.uploads[parent] = {item.key: c["stamp"]}
                self.preauthorized[parent] = bool(c.get("preauthorized"))
            return "已提交这份附件的解析请求"
        if action == "make_card":
            if c.get("preauthorized") and not self.settings["manual_cards"]:
                raise Problem("check_budget")
            # One click covers exactly these versions, never later attachments or a restart.
            parent = c["parent"]
            if context(self.root).get("parent") != parent or c.get("confirm") is not True:
                raise Problem("select_again")
            if not self.reader(True).model:
                raise Problem("key_required")
            budget = c.get("max_chars", DEFAULT_CHARS)
            if budget != self.settings["max_chars"]:
                raise Problem("check_budget")
            items = self.nest.members(LIB, parent)
            resolve = c.get("resolve") is True
            targets = attachment_roles.candidates(items)
            if resolve:
                if (
                    not attachment_roles.needs_choice(items)
                    or not 2 <= len(targets) <= 6
                    or any(not i.pdf for i in targets)
                ):
                    raise Problem("select_again")
            elif len(targets) != 1 or targets[0].role != "main" or not targets[0].pdf:
                raise Problem("select_again")
            scope = attachment_roles.card_scope(items)
            if c.get("scope") != {k: list(v) for k, v in scope.items()}:
                raise Problem("select_again")
            with self.queue_lock:
                job = self.nest.one("SELECT state,revision,details FROM jobs WHERE parent=?", (parent,))
                if (
                    not job
                    or job[0] not in ("ready", "retry")
                    or parent in self.manual
                    or parent in self.uploads
                    or parent in self.identifications
                ):
                    raise Problem("card_pending")
                if "retry_si" in c:
                    errors = json.loads(job[2]).get("errors", {})
                    failed = {
                        key
                        for key, (role, _) in scope.items()
                        if role == "supplement" and errors.get(key) == "reader_failed"
                    }
                    if resolve or not failed or sorted(failed) != c["retry_si"]:
                        raise Problem("select_again")
                    if self.nest.card(LIB, parent)["model"] == "local_excerpt":
                        raise Problem("select_again")
                self.shelf.enqueue(parent, job[1], True, local_on_restart=True)
                self.manual[parent] = scope
                self.preauthorized[parent] = bool(c.get("preauthorized"))
                self.manual_limits[parent] = budget
                self.manual_targets[parent] = current
                if "retry_si" in c:
                    self.retry_si[parent] = failed
                if resolve:
                    self.identifications[parent] = {i.key: scope[i.key][1] for i in targets}
            return "正在生成卡片"
        if action == "retry":
            parent = c["parent"]
            if context(self.root).get("parent") != parent:
                raise Problem("select_again")
            with self.queue_lock:
                job = self.nest.one("SELECT state,revision FROM jobs WHERE parent=?", (parent,))
                if job and job[0] in ("running", "pending"):
                    raise Problem("card_pending")
                self.shelf.enqueue(
                    parent,
                    str((self.catalog.folder / (parent + ".json")).stat().st_mtime_ns),
                    True,
                    local_on_restart=True,
                )
                self.priority[parent] = True
            return "已重新排队"
        if action == "legacy":
            return self.legacy(Path(c["path"]))
        raise Problem("unknown_action")

    def legacy(self, path):
        cfg = tomllib.loads(path.read_text("utf-8-sig"))
        settings = cfg["nest"]
        old = Path(settings["root"]).expanduser().resolve()
        if (
            not (old / "nest.sqlite").is_file()
            or Path(cfg["zotero"]["data_dir"]).expanduser().resolve()
            != Path(context(self.root)["data"]).resolve()
        ):
            raise Problem("different_library")
        self.settings["nest"] = str(old)
        scout = cfg.get("scout", {})
        if scout.get("openurl"):
            self.settings["openurl"] = library.resolver(scout)
        if scout.get("python") and scout.get("profile"):
            self.settings.update(python=scout["python"], profile=scout["profile"])
        save_json(self.root / "settings.json", self.settings)
        return "已关联旧书架，请重启 Zotero。旧授权不会导入。"

    def panel(self):
        # Share checked files only within this rendering, never across selections.
        originals = {}
        p = self.selected(originals=originals)
        if not p.get("parent"):
            return p
        parent = p["parent"]
        try:
            if p["job"] == "catalog":
                raise Problem("card_missing")
            card = self.nest.card(LIB, parent, verified=originals)
            if outdated_excerpt(card) and self.shelf.refresh_excerpt(parent):
                p["job"] = "pending"
            points = [("summary", card["summary"])]
            for kind in ("methods", "findings", "limits"):
                points.extend((kind, point) for point in card[kind])
            points.extend(("supplement", s["summary"]) for s in card.get("supplements", []))
            docs = {}
            rows = []
            for kind, point in points:
                refs = []
                for eid in dict.fromkeys(point["refs"]):
                    lib, owner, key, *_ = unpack(eid)
                    if (lib, owner) != (LIB, parent) or key not in originals:
                        raise Problem("card_stale")
                    if key not in docs:
                        docs[key] = Document(LIB, parent, originals[key])
                    block = docs[key].resolve(eid)
                    page = re.fullmatch(r"PDF (\d+)", block.heading)
                    refs.append(
                        dict(
                            file=key,
                            at=f"b{block.number}",
                            page=int(page[1]) if page else None,
                        )
                    )
                rows.append(
                    dict(
                        kind=kind,
                        text=point["text"],
                        refs=refs,
                        review=point["text"] in card.get("check_conditions", []),
                    )
                )
            p.update(points=rows, model=card["model"], coverage=card["coverage"])
        except Problem as exc:
            p["card_error"] = str(exc)
            if str(exc) == "card_stale" and len(p["files"]) > 1 and self.shelf.recheck_old_card(parent):
                p["job"] = "pending"
        p["records"] = []
        verified = {}
        for owner in ["legacy", *self.grants, *self.retired]:
            path = self.nest.root / "notes.sqlite" if owner == "legacy" else project(self.root, owner)
            if not path.is_file():
                continue
            with closing(sqlite3.connect(path)) as db:
                for batch, num, created, raw in db.execute(
                    """SELECT batch,number,created,payload FROM notes
                    WHERE json_extract(payload,'$.parent')=?
                    AND json_extract(payload,'$.note.error') IS NULL
                    AND coalesce(json_extract(payload,'$.note.status'),'')!='error'
                    ORDER BY json_extract(payload,'$.note.basis')='conversation' DESC, created DESC LIMIT 25""",
                    (parent,),
                ):
                    record = json.loads(raw)
                    note = record["note"]
                    refs = []
                    links = {}
                    stale = False
                    if record.get("identities"):
                        try:
                            versions = compact(record["identities"])
                            if versions not in verified:
                                verified[versions] = Notes(Desk(self.nest)).checked(record)
                            checked = verified[versions]
                            by_key = {d.item.key: d for d in checked}
                            for eid in cited_ids(record):
                                key = unpack(eid)[2]
                                doc = by_key[key]
                                block = doc.resolve(eid)
                                page = re.fullmatch(r"PDF (\d+)", block.heading)
                                ref = dict(
                                    file=key, page=int(page[1]) if page else None, role=doc.item.role
                                )
                                links[eid] = ref
                                if ref not in refs:
                                    refs.append(ref)
                        except (Problem, KeyError):
                            stale = True
                            refs = []
                    flagged = {w["index"] for w in record.get("review", []) if "index" in w}
                    detail = []
                    for n, point in enumerate(note.get("findings", [])):
                        sources = []
                        for eid in point.get("evidence_ids", []):
                            if not stale and eid in links and links[eid] not in sources:
                                sources.append(links[eid])
                        detail.append(dict(text=point["text"], review=n in flagged, refs=sources))
                    p["records"].append(
                        dict(
                            owner=owner,
                            archived=self.retired.get(owner),
                            batch=batch,
                            number=num,
                            created=created,
                            question=record.get("question")
                            or record.get("audit", {}).get("question")
                            or "早期记录 · 未保存问题",
                            basis=note.get("basis"),
                            text=record["short"].get("text", ""),
                            detail=detail,
                            via=record["short"].get("via", ""),
                            refs=refs,
                            stale=stale,
                            eids=cited_ids(record),
                        )
                    )
        p["records"].sort(key=lambda r: (r["basis"] == "conversation", r["created"]), reverse=True)
        p["drafts"] = []
        for file in (self.root / "drafts").glob("*.json"):
            draft = load(file)
            if draft["parent"] == parent and draft["owner"] in self.grants:
                p["drafts"].append(dict(draft, id=file.stem))
        return p

    def missing_cards(self, files):
        """Use the same version checks for preview, confirmation and refill."""
        missing = {p: dict(keys) for p, keys in files.items() if keys}
        with closing(self.nest.connect()) as db:
            rows = db.execute("""SELECT parent,key,stamp FROM leaves JOIN leaf_stamps USING(parent,key)
                WHERE json_extract(payload,'$.model') NOT IN ('local_excerpt','off','')""")
            for parent, key, stamp in rows:
                if (
                    stamp
                    and key in missing.get(parent, {})
                    and missing[parent][key] == json.loads(stamp)
                ):
                    del missing[parent][key]
                    if not missing[parent]:
                        del missing[parent]
        return missing

    def card_estimate(self, files):
        """Conservative call bound, one request per unhandled local attachment."""
        missing = self.missing_cards(files)
        return dict(skip=len(files) - len(missing), calls=sum(map(len, missing.values())))

    def queue_status(self):
        from .inventory import card_progress

        with self.queue_lock:
            active = min(
                self.active.values(),
                key=lambda job: job.lane not in ("foreground", "upload"),
                default=None,
            )
            running = len(self.active)
            pending = set(self.manual) | set(self.identifications)
        with closing(self.nest.connect()) as db:
            waiting, automatic = db.execute("""SELECT count(*),count(CASE WHEN
                json_extract(details,'$.policy')='cards' THEN 1 END) FROM jobs WHERE state='pending'""").fetchone()
            indexed = db.execute(
                "SELECT count(*) FROM catalog_state WHERE cohort!='deleted'"
            ).fetchone()[0]
        title = ""
        if active:
            try:
                title = self.catalog.record(active.key).get("title", "")
            except Problem:
                pass
        stats, _ = card_progress(self.nest)
        return dict(
            **stats,
            title=title,
            mode=active.mode if active else "",
            running=running,
            manual=len(pending),
            automatic=automatic,
            waiting=waiting,
            indexed=indexed,
            scan=load(self.root / "scan.json", {}),
        )

    def work(self):
        # Admit only jobs that can start now. Never leave hundreds of authorized
        # requests waiting inside an executor after a policy or session change.
        threads = set()
        try:
            while not self.stop.wait(0.2):
                try:
                    current = context(self.root)
                    if (
                        current.get("closed")
                        or current.get("session") != self.session
                        or expired(self.root)
                    ):
                        continue
                    threads = {t for t in threads if t.is_alive()}
                    with self.queue_lock:
                        for job in take_jobs(self, current.get("parent", "")):
                            self.active[job.key] = job
                            thread = threading.Thread(target=self.run_job, args=(job,), daemon=True)
                            thread.start()
                            threads.add(thread)
                except (OSError, sqlite3.OperationalError, Problem):
                    self.stop.wait(1)
        finally:
            # Keep shutdown inside the six-second deadline for a successor.
            deadline = time.monotonic() + 2
            for thread in threads:
                thread.join(max(0, deadline - time.monotonic()))

    def run_job(self, job):
        try:
            self.process_job(job)
        except (OSError, sqlite3.OperationalError, Problem):
            with closing(self.nest.connect()) as db, db:
                db.execute(
                    """UPDATE jobs SET state='retry',details=? WHERE parent=?
                    AND state IN ('pending','running') AND revision=? AND details=?""",
                    (compact(dict(error="processing_failed")), job.key, *job.expected),
                )
        finally:
            with self.queue_lock:
                self.active.pop(job.key, None)
            self.changed.set()

    def process_job(self, job):
        key = job.key
        settings = job.settings
        details = json.loads(job.expected[1])
        cohort = details.get("cohort")
        automatic = job.mode == "auto"
        record = self.catalog.record(key)
        if details.get("policy"):
            if (
                self.cohort(key, record) != cohort
                or self.settings.get(cohort) != details["policy"]
                or settings.get(cohort) != details["policy"]
            ):
                self.revision.pop(key, None)
                return
            if self.settings["paused"] and not settings["paused"]:
                return
            if not automatic and details["policy"] == "cards":
                self.defer_policy(key)

        def check_session():
            ctx = context(self.root)
            if (
                self.stop.is_set()
                or ctx.get("closed")
                or ctx.get("session") != self.session
                or expired(self.root)
            ):
                raise Problem("background_paused" if automatic else "delegation_changed")
            if not same_sources(self.catalog.record(key), record) or not self.nest.one(
                "SELECT 1 FROM jobs WHERE parent=? AND revision=? AND details=? AND state='running'",
                (key, *job.expected),
            ):
                raise Problem("delegation_changed")

        def check_upload():
            check_session()
            now = self.settings
            if now["parser"] != "mineru" or job.preauthorized and not now.get("mineru_upload"):
                raise Problem("delegation_changed")
            for item in self.nest.members(LIB, key):
                if (
                    item.key in job.upload
                    and item.pdf
                    and item.role in ("main", "supplement")
                    and fingerprint(item) == job.upload[item.key]
                ):
                    return
            raise Problem("evidence_changed")

        reader = None
        if job.manual or job.identify or automatic:
            target = settings["target"] if automatic else job.target
            reader = self.reader(True, job.ceiling, target=target)

            def guard():
                check_session()
                now = self.settings
                if not now["reader"] or now["target"] != target or now["max_chars"] < reader.max_chars:
                    raise Problem("delegation_changed")
                if not automatic:
                    if job.preauthorized and not now.get("manual_cards"):
                        raise Problem("delegation_changed")
                    return
                if now["paused"]:
                    raise Problem("background_paused")
                if (
                    self.cohort(key, record) != cohort
                    or now.get(cohort) != "cards"
                    or now.get("inferred_" + cohort) != settings.get("inferred_" + cohort)
                    or reader.max_chars > settings["max_chars"]
                ):
                    raise Problem("delegation_changed")

            reader.before_call = guard
            if automatic:
                if target == DEEPSEEK:
                    reader.card_window = self.window
                reader.allow_inferred = settings.get("inferred_" + cohort) is True
                if cohort == "existing":
                    reader.approved_files = settings.get("approved_files", {}).get(key, {})
                    reader.current_files = lambda: self.settings.get("approved_files", {}).get(key, {})

        with upload_guard(check_upload if job.upload else None, stop=self.stop):
            result = self.shelf.run(
                key,
                reader if reader and reader.model else None,
                confirmed=job.manual,
                retry_si=job.retry_si,
                upload=job.upload if self.settings["parser"] == "mineru" else None,
                identify=job.identify,
                expected=job.expected,
            )
        if details.get("policy") and result and result.get("error") == "source_changed_during_sync":
            # Edits during FTS publication roll back the snapshot. Rebuild it
            # from the saved leaves, even when the attachment stamps are unchanged.
            self.defer_policy(key)

    def cohort(self, key, record):
        if record.get("deleted"):
            return "deleted"
        if (
            record.get("cohort") != "incoming"
            or key in self.baseline
            or any(f["key"] in self.baseline for f in record.get("files", []))
        ):
            return "existing"
        return "incoming"

    def defer_policy(self, key):
        # Foreground text can finish before the policy runs, including during a pause.
        with closing(self.nest.connect()) as db, db:
            db.execute("UPDATE catalog_state SET revision='0',policy='' WHERE parent=?", (key,))
        if not self.settings["paused"]:
            self.revision.pop(key, None)

    def sync_catalog(self):
        # The durable cursor is committed only after publishing the searchable batch.
        changes, records = {}, {}
        with os.scandir(self.catalog.folder) as entries:
            for entry in entries:
                key, ext = os.path.splitext(entry.name)
                if ext != ".json" or not KEY.fullmatch(key):
                    continue
                try:
                    stamp = entry.stat().st_mtime_ns
                    if self.revision.get(key) == stamp:
                        continue
                    records[key] = self.catalog.record(key)
                except (FileNotFoundError, Problem):
                    continue
                changes[key] = stamp
                if len(changes) >= 96:
                    break
        if not changes:
            return
        sync_metadata(self.nest, records)
        deferred = set()
        with self.queue_lock, closing(self.nest.connect()) as db, db:
            for key, record in records.items():
                revision = str(changes[key])
                if key in self.active:
                    # Preserve the old claim until its last checkpoint. Reconcile the
                    # changed membership (including deletions) on the next scan.
                    deferred.add(key)
                    continue
                cohort = self.cohort(key, record)
                policy = self.settings.get(cohort, "demand")
                files = record.get("files", [])
                membership = compact(
                    sorted((f["key"], f.get("stamp"), bool(f.get("path"))) for f in files)
                )
                prior = db.execute(
                    "SELECT membership,policy,cohort FROM catalog_state WHERE parent=?", (key,)
                ).fetchone()
                db.execute(
                    "INSERT OR REPLACE INTO catalog_state VALUES(?,?,?,?,?)",
                    (key, revision, membership, policy, cohort),
                )
                job = db.execute("SELECT state,details FROM jobs WHERE parent=?", (key,)).fetchone()
                if not files:
                    db.execute("DELETE FROM jobs WHERE parent=?", (key,))
                    continue
                if prior and tuple(prior) == (membership, policy, cohort):
                    db.execute(
                        "UPDATE jobs SET revision=? WHERE parent=? AND state NOT IN ('pending','running')",
                        (revision, key),
                    )
                    continue
                if job and job[0] in ("pending", "running") and not json.loads(job[1]).get("policy"):
                    if policy != "demand":
                        db.execute(
                            "UPDATE catalog_state SET revision='0',policy='' WHERE parent=?", (key,)
                        )
                        deferred.add(key)
                    continue
                if policy != "demand" and any(f.get("path") for f in files):
                    db.execute(
                        "INSERT OR REPLACE INTO jobs VALUES(?,?,'pending',?)",
                        (key, revision, compact(dict(cohort=cohort, policy=policy))),
                    )
                elif job and (job[0] == "pending" or prior and prior[0] != membership):
                    db.execute("DELETE FROM jobs WHERE parent=?", (key,))
        self.revision.update(changes)
        for key in deferred:
            self.revision.pop(key, None)
        self.changed.set()

    def watch(self, session=None):
        from .pdf_workers import PDFWorkers

        self.session = context(self.root).get("session") if session is None else session
        pool = PDFWorkers()
        self.nest.settings["pdf_workers"] = pool
        self.dispatcher = None
        try:
            self._watch()
        finally:
            self.stop.set()
            pool.close()
            if self.dispatcher:
                self.dispatcher.join(2.5)

    def _watch(self):
        threading.Thread(target=self.listen, daemon=True).start()
        self.dispatcher = threading.Thread(target=self.work, daemon=True)
        self.dispatcher.start()
        last = None
        stale_since = None
        last_touch = 0
        view_path = self.root / "view.json"
        context_path = self.root / "context.json"
        selection = None
        panel = {}
        while not self.stop.is_set():
            # Snapshot before reading, so a selection arriving during panel
            # construction also wakes the next pass.
            stamp = context_path.stat().st_mtime_ns
            current = context(self.root)
            if current.get("closed") or current.get("session") != self.session:
                return
            if expired(self.root):
                # A resume can wake the worker before Zotero's first timer tick.
                if stale_since is None:
                    stale_since = time.monotonic()
                if time.monotonic() - stale_since > 6:
                    return
                self.stop.wait(0.5)
                continue
            stale_since = None
            for file in sorted((self.root / "commands").glob("*.json")):
                self.changed.set()
                ok = False
                try:
                    request = load(file)
                    if (
                        request.get("session") != self.session
                        and context(self.root).get("session") != self.session
                    ):
                        return  # Leave a successor's queue untouched during handoff.
                    if (
                        not request.get("session")
                        or request["session"] != current.get("session")
                        or request.get("expires", 0) < time.time()
                    ):
                        raise Problem("expired")
                    self.status = self.command(request)
                    ok = True
                except Problem as e:
                    self.status = {
                        "already_paired": "该客户端已接入。重开客户端或先撤销旧授权。",
                        "agent_offline": "这个 Agent 已断开连接，请刷新 MCP 后重试。",
                        "local_consent_required": "请填写 Agent 和项目名称，勾选本地查阅范围。",
                        "invalid_limits": "字符上限应为 2,000–60,000，等待时间应为 15–300 秒。",
                        "check_budget": "阅读上限或授权已变化，请重新核对后再操作。",
                        "confirm_auto": "请核对建卡范围、模型和选段上限后重新确认。",
                        "invalid_policy": "请选择已有文献与以后新增文献的阅读方式。",
                        "check_target": "阅读模型已改变，请重新核对后再操作。",
                        "model_config_invalid": "请核对兼容接口地址和模型名称。",
                        "existing_registration": "客户端已有同名连接，未覆盖。请检查客户端的 MCP 设置。",
                        "expired": "上次请求已过期，请重新操作。",
                        "config_in_use": "客户端配置发生变化，请关闭客户端再核对配置。",
                        "select_again": "附件或选择已改变，请核对正文和补充材料后重试。",
                        "key_required": "请在「解析与阅读」中选择阅读模型并填写对应密钥。",
                        "mineru_key_required": "请先在插件设置中选择 MinerU 并填写密钥。",
                        "card_pending": "正在处理这篇论文，请稍候。",
                        "different_library": "这份设置不属于当前 Zotero 资料库，请核对数据目录。",
                        "invalid_resolver": "请填写有效的 HTTPS OpenURL，或留空。",
                        "credential_cancelled": "已取消，密钥没有改变。",
                        "evidence_changed": "原文已变，请先重新核查。",
                    }.get(str(e), str(e))
                except Exception:
                    self.status = "操作未完成，请检查客户端配置或权限后重试"
                self.receipts[file.stem] = dict(ok=ok, message=self.status)
                if len(self.receipts) > 16:
                    del self.receipts[next(iter(self.receipts))]
                file.unlink(missing_ok=True)
            # Publish the first snapshot before inspecting any PDF. On later
            # passes update jobs first so the panel reflects new attachments.
            initial = last is None
            if not initial:
                try:
                    self.sync_catalog()
                except (OSError, sqlite3.OperationalError):
                    # A busy file or database is retried on the next scan.
                    pass
            selected = (
                current.get("parent"),
                current.get("attachment"),
                (self.root / "drafts").stat().st_mtime_ns,
            )
            if not initial and (selection != selected or self.changed.is_set()):
                self.changed.clear()
                selection = selected
                try:
                    panel = self.panel()
                except (Problem, OSError, sqlite3.Error):
                    panel = dict(status="waiting")
                    self.changed.set()
            view = dict(
                session=self.session,
                pid=os.getpid(),
                receipts=self.receipts,
                panel=panel,
                grants=self.grants,
                visits=self.visits,
                active=self.handoffs.active(),
                queue=self.queue_status(),
                settings={
                    k: self.settings[k]
                    for k in (
                        "parser",
                        "auto",
                        "existing",
                        "incoming",
                        "inferred_incoming",
                        "paused",
                        "manual_cards",
                        "mineru_upload",
                        "reader",
                        "openurl",
                        "max_chars",
                        "timeout",
                        "target",
                        "profiles",
                    )
                },
                message=self.status,
            )
            serial = compact(view)
            if last != serial or time.monotonic() - last_touch >= 4:
                try:
                    if last != serial:
                        save_json(view_path, view)
                    else:
                        # An idle shelf is healthy. Signal liveness without rewriting its content.
                        os.utime(view_path)
                except (FileNotFoundError, PermissionError):
                    # A temporarily locked snapshot must not lose command receipts.
                    last = None
                    self.stop.wait(0.5)
                    continue
                last_touch = time.monotonic()
            last = serial
            if not initial:
                # Only stat one small file while idle. Keep full scans and
                # queue accounting on the usual ~800 ms cadence.
                for _ in range(16):
                    if self.stop.wait(0.05) or context_path.stat().st_mtime_ns != stamp:
                        break


def main():
    import msvcrt

    root = Path(sys.argv[1]).resolve()
    session = sys.argv[2] if len(sys.argv) > 2 else context(root).get("session")
    deadline = time.monotonic() + 6
    with (root / "home.lock").open("a+b") as lock:
        while True:
            current = context(root)
            if current.get("closed") or current.get("session") != session:
                return
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    save_json(root / "fault.json", dict(session=session, error="service_busy"))
                    return
                time.sleep(0.15)
        try:
            Home(root).watch(session)
        except Exception as exc:
            save_json(root / "fault.json", dict(session=session, error=type(exc).__name__))
            raise


if __name__ == "__main__":
    main()
