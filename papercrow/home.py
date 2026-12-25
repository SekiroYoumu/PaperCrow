"""One Zotero-owned writer per profile. Only the plugin can change grants and share notes."""

import asyncio
import json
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
from .desk import Desk
from .evidence import Document, unpack
from .handoff import Handoffs
from .model import ChatReader
from .nest import Nest, fingerprint
from .notes import Notes, cited_ids
from .pairing import save_json
from .providers import DEEPSEEK, compatible_target, loopback, service
from .reader import DEFAULT_CHARS, MAX_CHARS, Reading, compact, is_overview
from .server import create_server
from .shelf import LIB, Catalog, Shelf, outdated_excerpt
from .source import KEY, MinerU, Problem


def load(path, default=None):
    try:
        return json.loads(path.read_text("utf8"))
    except FileNotFoundError:
        return default


def context(root):
    return load(root / "context.json", {})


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
        self.settings.setdefault("profiles", [])
        self.settings.setdefault("manual_cards", False)
        self.settings.setdefault("mineru_upload", False)
        self.grant_lock = threading.RLock()
        self.working = None
        self.grants = load(root / "grants.json", {})
        self.retired = load(root / "retired.json", {})
        self.catalog = Catalog(root / "catalog", context(root).get("port", 23119))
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

    def selected(self, bookmark=None):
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
        items = self.nest.originals(LIB, parent)
        job = self.nest.one("SELECT state,details FROM jobs WHERE parent=?", (parent,))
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
            job=job[0] if job else "pending",
            trouble=details.get("errors", {}),
            reader_errors=details.get("failures", {}),
            failure=details.get("error"),
        )

    def tools(self, uid, bookmark=None, channel=None):
        grant = self.grants[uid]
        desk = self.desk(uid)
        server = create_server(desk)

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
            """When the user asks to keep a conclusion or question, save their wording in this project's
            local history, with 1..6 checked evidence ids. Set confirmed=true only on explicit instruction.
            Does not write Zotero notes or invoke a model."""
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
        server = self.tools(uid, bookmark, channel)
        if packet.get("op") == "list":
            return dict(
                tools=[t.model_dump(mode="json", exclude_none=True) for t in await server.list_tools()]
            )
        name, args = packet["name"], packet["arguments"]
        if args.get("library", LIB) not in (LIB, "local/0"):
            return dict(error="personal_only")
        if not grant["online"] and (
            args.get("library") == "local/0"
            or any(
                isinstance(v, str) and v.startswith("l0.")
                for v in [args.get("evidence_id"), *(args.get("evidence_ids") or [])]
            )
        ):
            return dict(error="staging_not_authorized")
        if name in ("browse", "ask", "ask_many"):
            targets = args.get("parents", []) if name == "browse" else []
            if name != "browse" and is_overview(args.get("question", "")) and args.get("use_card", True):
                targets = [p.get("parent") for p in args.get("papers", [args])]
            for key in (targets or [])[:10]:
                if not key or not KEY.fullmatch(key):
                    continue
                for _ in range(100):
                    job = self.nest.one("SELECT state FROM jobs WHERE parent=?", (key,))
                    if job and job[0] in ("pending", "running"):
                        await asyncio.sleep(0.1)
                    else:
                        break
                else:
                    return dict(status="card_pending", parent=key, retry=True)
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
        if name == "acquire":
            # The Connector verifies live membership, including items outside the watched catalog.
            from .source import Zotero

            desk = self.desk(uid)
            desk.source = Nest(
                Zotero(None, port=context(self.root)["port"]), self.nest.settings, self.nest.plugin
            )
            desk.originals = desk.source.originals
            server = create_server(desk)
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
        if action == "settings":
            options = c["options"]
            if (
                options.get("auto")
                and options.get("max_chars", DEFAULT_CHARS) != self.settings["max_chars"]
            ):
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
                if options["auto"] and target != current and c.get("confirm_auto") is not True:
                    raise Problem("confirm_auto")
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
                auto=options["auto"] is True and options["reader"] is True,
            )
            save_json(self.root / "settings.json", updated)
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
                self.shelf.enqueue(parent, job[1] if job else c["revision"], True)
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
        p = self.selected()
        if not p.get("parent"):
            return p
        parent = p["parent"]
        try:
            card = self.nest.card(LIB, parent)
            if outdated_excerpt(card) and self.shelf.refresh_excerpt(parent):
                p["job"] = "pending"
            points = [("summary", card["summary"])]
            for kind in ("methods", "findings", "limits"):
                points.extend((kind, point) for point in card[kind])
            points.extend(("supplement", s["summary"]) for s in card.get("supplements", []))
            originals = {i.key: i for i in self.nest.originals(LIB, parent)}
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

    def queue_status(self):
        with self.queue_lock:
            active = self.working
            pending = set(self.manual) | set(self.identifications)
        with closing(self.nest.connect()) as db:
            waiting = [
                r[0]
                for r in db.execute("""SELECT parent FROM jobs WHERE state='pending'
                AND coalesce(json_extract(details,'$.local_recheck'),0)=0""")
            ]
        title = ""
        if active:
            try:
                title = self.catalog.record(active[0]).get("title", "")
            except Problem:
                pass
        return dict(
            title=title,
            mode=active[1] if active else "",
            manual=len(pending),
            automatic=len(set(waiting) - pending - {active[0] if active else None})
            if self.settings["auto"]
            else 0,
        )

    def work(self):
        while not self.stop.wait(0.35):
            try:
                current = context(self.root)
                if (
                    current.get("closed")
                    or time.time() - (self.root / "context.json").stat().st_mtime > 30
                ):
                    return
                with self.queue_lock:
                    key = self.shelf.next(current.get("parent", ""))
                    manual = self.manual.pop(key, None)
                    ceiling = self.manual_limits.pop(key, None)
                    target = self.manual_targets.pop(key, DEEPSEEK)
                    retry_si = self.retry_si.pop(key, None)
                    upload = self.uploads.pop(key, None)
                    identify = self.identifications.pop(key, None)
                    if key:
                        self.working = (
                            key,
                            "manual"
                            if manual or identify
                            else "auto"
                            if self.settings["auto"]
                            else "local",
                        )
                if key:
                    reader = self.reader(
                        True, ceiling, target=target, automatic=not (manual or identify)
                    )
                    if self.settings["parser"] != "mineru":
                        upload = None
                    self.shelf.run(
                        key,
                        reader if reader.model else None,
                        confirmed=manual,
                        retry_si=retry_si,
                        upload=upload,
                        identify=identify,
                    )
                    self.changed.set()
            except (OSError, sqlite3.OperationalError):
                self.stop.wait(1)
            finally:
                self.working = None

    def watch(self):
        threading.Thread(target=self.listen, daemon=True).start()
        threading.Thread(target=self.work, daemon=True).start()
        last = None
        selection = None
        panel = {}
        while True:
            current = context(self.root)
            if current.get("closed") or time.time() - (self.root / "context.json").stat().st_mtime > 30:
                self.stop.set()
                return
            for file in sorted((self.root / "commands").glob("*.json")):
                self.changed.set()
                ok = False
                try:
                    request = load(file)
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
                        "confirm_auto": "更改自动预读模型或调高上限需要重新确认。",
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
            for file in self.catalog.folder.glob("????????.json"):
                change = file.stat().st_mtime_ns
                if self.revision.get(file.stem) != change:
                    self.shelf.enqueue(file.stem, str(change))
                    self.revision[file.stem] = change
                    self.changed.set()
            selected = (
                current.get("parent"),
                current.get("attachment"),
                (self.root / "drafts").stat().st_mtime_ns,
            )
            if selection != selected or self.changed.is_set():
                self.changed.clear()
                selection = selected
                try:
                    panel = self.panel()
                except (Problem, OSError, sqlite3.Error):
                    panel = dict(status="waiting")
                    self.changed.set()
            view = dict(
                session=current.get("session"),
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
            if last != serial:
                save_json(self.root / "view.json", view)
                last = serial
            time.sleep(0.8)


def main():
    import msvcrt

    root = Path(sys.argv[1]).resolve()
    with (root / "home.lock").open("a+b") as lock:
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            return
        try:
            Home(root).watch()
        except Exception as exc:
            save_json(root / "fault.json", dict(error=type(exc).__name__))
            raise


if __name__ == "__main__":
    main()
