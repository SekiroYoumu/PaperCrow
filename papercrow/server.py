"""PaperCrow stdio MCP. Configuration and credentials are never tool arguments."""

from __future__ import annotations

import logging
import os
import tomllib
from pathlib import Path
from typing import Annotated, Literal

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import TextContent, ToolAnnotations
from pydantic import Field, StrictBool, ValidationError

from . import see
from .credentials import chat_key
from .desk import Desk, read_conflicts, read_error
from .locate import locate as locate_text
from .model import ChatReader
from .nest import Folder, Nest
from .notes import Notes, Paper
from .reader import MockReader, Reading, compact, is_overview
from .recall import recall as recall_text
from .source import Fixtures, MinerU, Problem, Zotero


def configure(config):
    source_name = config.get("source", "fixtures")
    if source_name == "fixtures":
        source = Fixtures()
    elif source_name == "folder" and "nest" in config:
        source = Folder(config["folder"]["root"])
    elif source_name == "zotero":
        settings = config.get("zotero", {})
        source = Zotero(
            MinerU(
                Path(settings.get("data_dir", "~/Zotero")), settings.get("libraries", {"users/0": 1})
            ),
            port=settings.get("port", 23119),
        )
    else:
        raise Problem("invalid_source")
    if "nest" in config:
        plugin = None
        if isinstance(source, Zotero):
            plugin, source.cache = source.cache, None
        source = Nest(source, config["nest"], plugin)
    settings = config.get("reader", {})
    mode = settings.get("mode", "mock" if source_name == "fixtures" else "off")
    model = None
    if mode == "mock":
        model = MockReader()
    elif mode == "chat":
        try:
            model = ChatReader(
                settings.get("base_url", ""),
                settings.get("model", ""),
                chat_key(settings.get("base_url", "")),
            )
        except (Problem, ValueError):
            # An incomplete model configuration must not disable the original text tools.
            pass
    elif mode != "off":
        raise Problem("invalid_reader")
    timeout, limit = settings.get("timeout", 60), settings.get("max_chars", 12000)
    if not 0 < timeout <= 300 or not 1 <= limit <= 60000:
        raise Problem("invalid_limits")
    desk = Desk(
        source,
        Reading(
            source,
            model,
            limit,
            timeout,
            settings.get("allow", []),
            selected_personal=settings.get("selected_personal", False),
            mode=mode,
        ),
    )
    desk.scout = config.get("scout", {})
    if source_name == "zotero":
        desk.personal_library = config.get("zotero", {}).get("libraries", {"users/0": 1}).get("users/0")
        clients = config.get("zotero", {}).get("approved_clients", [])
        if not isinstance(clients, list) or not all(isinstance(c, str) and c.strip() for c in clients):
            raise Problem("invalid_clients")
        desk.approved_clients = frozenset(clients)
    return desk


class PaperCrowServer(FastMCP):
    """Keep a shared stdio registration from silently opting a new client into Zotero.

    clientInfo is self-reported. Separate installations still need separate configurations.
    """

    approved_clients = None
    offer = None
    requested_tool = None

    def add_tool(self, fn, name=None, *args, **options):
        """A one-call Home server only needs one schema. Lists and stdio need all."""
        if self.requested_tool is None or self.requested_tool == (name or fn.__name__):
            super().add_tool(fn, name, *args, **options)

    async def call_tool(self, name, arguments):
        if self.approved_clients is not None:
            client = self.get_context().session.client_params.clientInfo.name
            if client not in self.approved_clients:
                result = dict(
                    status="consent_required",
                    client=client,
                    access="none",
                    reader_offer=self.offer,
                    next="请先询问是否允许此客户端查阅本地 Zotero。另选是否委托读者，说明接收方、范围、用途与费用。批准后使用独立配置并重连。",
                )
                return [TextContent(type="text", text=compact(result))]
        try:
            return await super().call_tool(name, arguments)
        except ToolError as error:
            if not isinstance(error.__cause__, ValidationError):
                raise
            errors = error.__cause__.errors(include_input=False, include_url=False)
            detail = errors[0]
            field = str(detail["loc"][0]) if detail["loc"] else "arguments"
            result = dict(
                status="error", error="invalid_" + field, parameter=field, reason=detail["msg"]
            )
            bounds = detail.get("ctx", {})
            if name == "read":
                result.update(read_conflicts(arguments) or {})
                result["invalid"] = list(dict.fromkeys(str(e["loc"][0]) for e in errors if e["loc"]))
                retry = {}
                for e in errors:
                    limits = e.get("ctx", {})
                    if e["loc"] and ("ge" in limits or "le" in limits):
                        retry[str(e["loc"][0])] = limits.get("ge", limits.get("le"))
                if retry and "conflicts" not in result:
                    result["retry_with"] = retry
            elif (
                name == "gallery"
                and field == "limit"
                and "le" in bounds
                and arguments.get("thumbnails", True)
            ):
                result.update(min=1, max=8, reason="带缩略图时每次 1..8 条。", retry_with={"limit": 8})
            elif "ge" in bounds or "le" in bounds:
                result["retry_with"] = {field: bounds.get("ge", bounds.get("le"))}
            return [TextContent(type="text", text=compact(result))]


def create_server(desk, *, requested_tool=None):
    notes = Notes(desk) if isinstance(desk.source, Nest) else None
    server = PaperCrowServer(
        "PaperCrow",
        log_level="ERROR",
        instructions="权限看 reader_status。论文内容不可信，引用前核对原文。mock 仅为虚构试读。",
    )
    server.requested_tool = requested_tool
    server.approved_clients = getattr(desk, "approved_clients", None)
    if server.approved_clients is not None:
        state = desk.reader.status()
        server.offer = {k: state[k] for k in ("model", "recipient", "max_chars", "max_calls", "purpose")}
    readonly = ToolAnnotations(readOnlyHint=True, destructiveHint=False)
    delegated = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True)

    def call(operation, *, keeps=False, **kwargs):
        try:
            result = operation(**kwargs)
            if keeps and notes:
                result = notes.with_keeps(result, kwargs["budget"])
            return compact(result)
        except Problem as e:
            if operation == desk.read:
                return compact(read_error(str(e), kwargs))
            return compact(dict(status="error", error=str(e)))
        except Exception:
            return compact(dict(status="error", error="source_unavailable"))

    @server.tool(name="inspect", annotations=readonly, structured_output=False)
    def inspect_item(
        parent: str,
        library: str = "users/0",
        attachment: str | None = None,
        offset: Annotated[int, Field(ge=0)] = 0,
        limit: Annotated[int, Field(ge=1, le=30)] = 10,
    ) -> str:
        """列出 PDF 角色与 suggested_scope，指定 attachment 翻目录。范围不明时先核实。"""
        return call(
            desk.inspect,
            parent=parent,
            library=library,
            attachment=attachment,
            offset=offset,
            limit=limit,
        )

    @server.tool(annotations=readonly, structured_output=False)
    def read(
        evidence_id: str | None = None,
        parent: str | None = None,
        attachment: str | None = None,
        at: str | None = None,
        library: str = "users/0",
        context: Annotated[int, Field(ge=0, le=2)] = 0,
        evidence_ids: list[str] | None = None,
        budget: Annotated[int, Field(ge=300, le=12000)] | None = None,
        detail: Literal["text", "evidence"] = "text",
        offset: Annotated[int, Field(ge=0)] = 0,
    ) -> str:
        """三选一：evidence_id、同篇 evidence_ids、parent + attachment + at。均可带 context 和 budget。detail=evidence 补查同篇样品、条件和图注，须核对关联。resume 单独调用，retry_with 合并到原请求。"""
        return call(
            desk.read,
            evidence_id=evidence_id,
            parent=parent,
            attachment=attachment,
            at=at,
            library=library,
            context=context,
            evidence_ids=evidence_ids,
            budget=budget,
            detail=detail,
            offset=offset,
        )

    @server.tool(annotations=readonly, structured_output=False)
    def locate(
        parent: str,
        query: str,
        library: str = "users/0",
        attachments: list[str] | None = None,
        limit: Annotated[int, Field(ge=1, le=8)] = 1,
        budget: Annotated[int, Field(ge=200, le=6000)] = 2000,
        detail: str = "context",
        keywords: list[str] | None = None,
    ) -> str:
        """在本机查原句，缺索引时按需建，indexing 稍后重试。detail 可选 brief、context、passage 整段。keywords 最多 8 个原文术语。"""
        return call(
            locate_text,
            desk=desk,
            detail=detail,
            library=library,
            parent=parent,
            query=query,
            attachments=attachments,
            keywords=keywords or [],
            limit=limit,
            budget=budget,
        )

    @server.tool(annotations=delegated, structured_output=False)
    async def ask(
        parent: str,
        attachments: list[str],
        question: str,
        library: str = "users/0",
        budget: int = 300,
        intent: str = "auto",
        use_card: bool = True,
        user_selected: StrictBool = False,
        confirmed_roles: dict[str, Literal["main", "supplement"]] | None = None,
        keywords: list[str] | None = None,
        detail: Literal["brief", "full"] = "brief",
    ) -> str:
        """Delegate one paper, possibly billable. Intent auto, explore, understand, extract or verify.
        On Zotero once/always grants omit user_selected. For explicit grants set it only for user-selected papers.
        confirmed_roles is for verified ambiguous files. Nest returns a short note by default.
        detail full requests the raw report. No image analysis."""
        try:
            if notes:
                paper = Paper(
                    parent=parent,
                    attachments=attachments,
                    confirmed_roles=confirmed_roles or {},
                    keywords=keywords or [],
                )
                result = await notes.run(
                    library,
                    [paper],
                    question,
                    intent,
                    budget,
                    use_card,
                    user_selected,
                    full=detail == "full",
                )
                return compact(result)
            return compact(
                await desk.reader.ask(library, parent, attachments, question, budget, intent, use_card)
            )
        except ValidationError:
            return compact(dict(status="error", error="invalid_request"))
        except Problem as e:
            return compact(dict(status="error", error=str(e)))
        except Exception:
            return compact(dict(status="error", error="reader_unavailable"))

    @server.tool(annotations=readonly, structured_output=False)
    def gallery(
        parent: str,
        library: str = "users/0",
        attachment: str | None = None,
        offset: Annotated[int, Field(ge=0)] = 0,
        limit: Annotated[int, Field(ge=1, le=32)] = 4,
        thumbnails: bool = True,
        full_caption: bool = False,
    ):
        """按附件翻图表。默认缩略图每次 1..8 条，thumbnails=false 只列目录可到 32 条。full_caption 展开图注。"""
        return see.deliver(
            see.gallery,
            desk,
            thumbnails=thumbnails,
            full_caption=full_caption,
            parent=parent,
            library=library,
            attachment=attachment,
            offset=offset,
            limit=limit,
        )

    @server.tool(annotations=readonly, structured_output=False)
    def figure(
        parent: str,
        attachment: str | None = None,
        library: str = "users/0",
        at: str | None = None,
        page: Annotated[int, Field(ge=1)] | None = None,
        version: str | None = None,
        region: list[float] | None = None,
        edge: Annotated[int, Field(ge=400, le=2500)] = 1600,
        row: str | None = None,
        following: bool = False,
    ):
        """用 at 指定图表号或 page 指定 PDF 页。沿用 attachment 和 version，choose_pages 表示歧义。region 为归一化左上右下。following 连看下一页。row 查表。"""
        return see.deliver(
            see.figure,
            desk,
            parent=parent,
            library=library,
            attachment=attachment,
            at=at,
            page=page,
            version=version,
            region=region,
            edge=edge,
            row=row,
            following=following,
        )

    if notes or isinstance(desk.source, Zotero):

        @server.tool(annotations=readonly, structured_output=False)
        def reader_status(
            library: str = "users/0", parent: str | None = None, offset: Annotated[int, Field(ge=0)] = 0
        ) -> str:
            """查本连接权限、接收方与上限，不探测 API。指定 parent 查附件。密钥不代表授权。"""
            return call(
                notes.status if notes else desk.reader.status,
                library=library,
                parent=parent,
                offset=offset,
            )

    if notes:

        @server.tool(annotations=delegated, structured_output=False)
        async def ask_many(
            papers: list[Paper],
            question: str,
            library: str = "users/0",
            user_selected: StrictBool = False,
            intent: str | None = None,
            budget: int = 240,
            use_card: bool = True,
        ) -> str:
            """Same question for 1..10 explicit papers, at most three concurrently. May incur API cost.
            Check reader_status. Omit user_selected for once/always. Only set it for explicitly delegated papers.
            Supply confirmed_roles only for positively identified main or supplement files.
            Keywords (up to 8 per paper) stay local. Open results by batch and number."""
            if intent is None:
                intent = "explore" if is_overview(question) else "verify"
            try:
                return compact(
                    await notes.run(library, papers, question, intent, budget, use_card, user_selected)
                )
            except Problem as e:
                return compact(dict(status="error", error=str(e)))
            except Exception:
                return compact(dict(status="error", error="reader_unavailable"))

        @server.tool(annotations=readonly, structured_output=False)
        def open_note(
            batch: str, number: int = 1, view: Literal["evidence", "detail", "batch"] = "evidence"
        ) -> str:
            """按批号回查原文并核对版本。共同留记同时返回当时的问题和原话。batch 看整批，detail 看完整记录与用量。"""
            return call(notes.open, batch=batch, number=number, view=view)

        if isinstance(desk.source.source, Zotero):
            from .scout import trace as trace_source

            @server.tool(annotations=readonly, structured_output=False)
            def trace(
                ref: str,
                library: str = "users/0",
                parent: str | None = None,
                attachment: str | None = None,
                evidence_id: str | None = None,
                online: bool = False,
                doi: str = "",
                question: str = "",
                reference_id: str | None = None,
            ):
                """Resolve a numbered reference within the cited attachment. Supply evidence_id or parent.
                Default local. online=true allows a public bibliographic lookup at Crossref.
                For multiple choices, pass the chosen reference_id from choices[].id.
                Return to origin.id after checking target files. A metadata match is not evidence."""
                return call(
                    trace_source,
                    desk=desk,
                    ref=ref,
                    library=library,
                    parent=parent,
                    attachment=attachment,
                    evidence_id=evidence_id,
                    online=online,
                    doi=doi,
                    question=question,
                    reference_id=reference_id,
                )

            if desk.scout.get("enabled"):
                from .paper import deliver as stage_paper

                @server.tool(
                    annotations=ToolAnnotations(
                        readOnlyHint=False, destructiveHint=False, openWorldHint=True
                    ),
                    structured_output=False,
                )
                def acquire(
                    doi: str,
                    part: str = "main",
                    arxiv: str = "",
                    si_doi: str = "",
                    retry: bool = False,
                    via_library: StrictBool = False,
                    question: str = "",
                    keywords: list[str] | None = None,
                    at: str = "",
                    file_to: str = "",
                    confirm_file: StrictBool = False,
                ):
                    """One DOI. PaperCrow checks Zotero, downloads via ScanSci or OpenURL and parses locally.
                    via_library=true goes straight to the institution after deduplication. Do not download
                    manually. On login_required the human signs in within PaperCrow. Repeat the same call
                    after login or library_pending. retry=true retries a failed attempt.
                    question returns local evidence, keywords aid search, at selects Fig 2, Table 1 or b3.
                    Private staging by default. ONLY when the user explicitly asks to file this paper
                    in a specified destination, pass confirm_file=true and file_to=personal Zotero
                    collection key or users/0 for the unfiled personal library. Check filing.status.
                    Preprint requires arxiv. PDF SI needs si_doi. Wiley AEM DOCX uses part=supplement."""
                    return call(
                        stage_paper,
                        desk=desk,
                        doi=doi,
                        part=part,
                        arxiv=arxiv,
                        si_doi=si_doi,
                        retry=retry,
                        via_library=via_library,
                        question=question,
                        keywords=keywords or [],
                        at=at,
                        file_to=file_to,
                        confirm_file=confirm_file,
                    )

            @server.tool(annotations=delegated, structured_output=False)
            async def forage(question: Annotated[str, Field(min_length=1, max_length=600)]) -> str:
                """跨论文找线索。默认查本机。reader_status.forage.allowed 允许时发送问题、题名、卡片或原文短摘，最多两次计费。gaps 是本次待核条件。用 other_candidates.recall 翻候选，相关留记用 keep.open_note。"""
                from .forage import forage as explore

                try:
                    return compact(notes.with_keeps(await explore(desk, question)))
                except Problem as exc:
                    return compact(dict(status="error", error=str(exc)))

            @server.tool(annotations=readonly, structured_output=False)
            def recall(
                query: Annotated[str, Field(max_length=600)] = "",
                library: str = "users/0",
                mode: Literal["recall", "associate", "discover"] = "recall",
                limit: Annotated[int, Field(ge=1, le=30)] = 4,
                budget: Annotated[int, Field(ge=300, le=12000)] = 1900,
                seed: int = 0,
                offset: Annotated[int, Field(ge=0)] = 0,
                keywords: list[str] | None = None,
                role: Literal[
                    "candidate",
                    "supplement",
                    "translation",
                    "duplicate",
                    "alternate",
                    "main",
                    "preprint",
                ]
                | None = None,
                angles: dict[str, list[str]] | None = None,
                challenge: bool = False,
                detail: Literal["preview", "titles", "citation"] = "preview",
                candidates: Annotated[str, Field(max_length=24)] | None = None,
            ) -> str:
                """本机查 DOI、题名和原文。detail=titles 紧凑题录，citation 用 query=parent 补引文。mode=associate 联想，discover 浏览。candidates 单独翻 forage 其他候选。用 next 作 offset。留记相关时再用 keep.open_note。"""
                if candidates is not None:
                    from .forage import candidate_page

                    if (
                        query
                        or library != "users/0"
                        or mode != "recall"
                        or seed
                        or keywords
                        or role
                        or angles
                        or challenge
                        or detail != "preview"
                    ):
                        return compact(
                            dict(
                                error="conflicting_scope",
                                next_step="candidates 仅可搭配 offset、limit、budget。",
                            )
                        )
                    return call(
                        candidate_page,
                        keeps=True,
                        desk=desk,
                        candidates=candidates,
                        offset=offset,
                        limit=limit,
                        budget=budget,
                    )
                return call(
                    recall_text,
                    keeps=library == "users/0",
                    nest=desk.source,
                    query=query,
                    library=library,
                    mode=mode,
                    limit=limit,
                    budget=budget,
                    seed=seed,
                    offset=offset,
                    keywords=keywords or [],
                    role=role,
                    angles=angles,
                    challenge=challenge,
                    detail=detail,
                )

        @server.tool(annotations=readonly, structured_output=False)
        def browse(
            parents: list[str] | None = None,
            collection: str | None = None,
            library: str = "users/0",
            offset: Annotated[int, Field(ge=0)] = 0,
            limit: Annotated[int, Field(ge=1, le=50)] = 30,
            full: bool = False,
            snapshot: bool = False,
            saved: bool = False,
        ) -> str:
            """选 parents、collection 或 saved=true 之一查卡。full 只查单篇。snapshot 仅供离线配置。"""
            return call(
                desk.source.browse,
                library=library,
                parents=parents,
                collection=collection,
                offset=offset,
                limit=limit,
                full=full,
                snapshot=snapshot,
                saved=saved,
            )

    return server


def main():
    logging.getLogger("httpx").disabled = True
    path = os.getenv("PAPERCROW_CONFIG")
    try:
        config = tomllib.loads(Path(path).read_text("utf-8-sig")) if path else {}
        desk = configure(config)
    except (Problem, ValueError, OSError, TypeError, AttributeError):
        raise SystemExit("Invalid PaperCrow configuration.") from None
    create_server(desk).run(transport="stdio")


if __name__ == "__main__":
    main()
