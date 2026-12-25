"""Daily MCP notes use synthetic texts and an in-process HTTP transport only."""

import asyncio
import json
import sys
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import Implementation

from papercrow.desk import Desk
from papercrow.evidence import Document
from papercrow.grouping import group_check
from papercrow.model import ChatReader
from papercrow.nest import Nest
from papercrow.notes import Notes, Paper, describe
from papercrow.reader import Reading, anonymous, compact
from papercrow.server import configure
from papercrow.source import Attachment, Problem, Zotero

L, P, M, S = "users/0", "PARENT01", "MAIN0001", "SUPP0001"
CONTROL = """We tested B@A as a control, which lacks the active group (Table 1).

Table 1. Measurements

<table><tr><td>Sample</td><td>FRI</td></tr><tr><td>A</td><td>2.51</td></tr><tr><td>B@A</td><td>4.32</td></tr></table>"""
EXCEPTION = "Most particles remained intact, but a few fragmented particles were observed (Supplementary Fig. S14)."
STRESS = "After rubbing at 13.2 GPa, friction was reduced to 0.0022, onesixth of the initial value. Friction below 0.01 was seen at 11.6 GPa."


class Library(Zotero):
    def __init__(self, items):
        self.items = items

    def fetch(self, library, parent, keys=None):
        return self.items


@pytest.fixture
def setup():
    with TemporaryDirectory() as folder:
        calls = []
        pending = set()
        peak = []

        async def handler(req):
            obj = json.loads(req.content)
            payload = json.loads(obj["messages"][1]["content"])
            calls.append(payload)
            pending.add(id(req))
            peak.append(len(pending))
            await asyncio.sleep(0.04)
            pending.remove(id(req))
            raw = dict(
                answer="需要回看",
                findings=[dict(kind="observation", text="观察到差异", evidence_ids=["e1"])],
            )
            return httpx.Response(200, json=dict(choices=[dict(message=dict(content=compact(raw)))]))

        model = ChatReader(
            "https://api.deepseek.com", "deepseek-flash", "fixture", httpx.MockTransport(handler)
        )
        pdf = Path(folder) / "main.pdf"
        pdf.write_bytes(b"v1")
        lib = Library([Attachment(M, "main", "", text=STRESS, pdf=pdf)])
        nest = Nest(lib, dict(root=folder))
        nest.originals = lib.fetch
        desk = Desk(nest, Reading(nest, model, selected_personal=True))
        yield desk, calls, peak, lib.items


def run(desk, papers=None, selected=True, question="验证", use_card=False):
    return asyncio.run(
        Notes(desk).run(
            L, papers or [Paper(parent=P, attachments=[M])], question, "auto", 240, use_card, selected
        )
    )


def test_default_and_client_consent():
    async def check(config, expected):
        params = StdioServerParameters(
            command=sys.executable,
            args=["-I", "-m", "papercrow.server"],
            env={"PAPERCROW_CONFIG": str(config), "PYTHONUTF8": "1"},
        )
        async with (
            stdio_client(params) as io,
            ClientSession(*io, client_info=Implementation(name="reader-test", version="1")) as client,
        ):
            init = await client.initialize()
            assert "reader_status" in init.instructions
            resp = await client.call_tool("reader_status", {})
            s = json.loads(resp.content[0].text)
            if not expected:
                assert s["status"] == "consent_required" and s["client"] == "reader-test"
                for name in ("recall", "ask", "read", "open_note"):
                    r = await client.call_tool(name, {})
                    assert json.loads(r.content[0].text)["access"] == "none"
            else:
                assert s["state"] == "off" and s["allowed"] == []
                resp = await client.call_tool(
                    "ask", dict(parent=P, attachments=[M], question="验证", user_selected=True)
                )
                assert json.loads(resp.content[0].text)["notes"][0]["error"] == "model_unavailable"

    with TemporaryDirectory() as tmp:
        path = Path(tmp) / "desk.toml"
        for names in ([], ["another-install"], ["reader-test"]):
            path.write_text(
                f"""source="zotero"
[nest]
root='{tmp}'
[zotero]
approved_clients={json.dumps(names)}
""",
                encoding="utf8",
            )
            asyncio.run(check(path, "reader-test" in names))
        with pytest.raises(Problem, match="invalid_clients"):
            configure({"source": "zotero", "zotero": {"approved_clients": "*"}})


def test_explicit_selection_is_not_a_sync_or_group_grant(setup):
    desk, calls, _, items = setup
    reader = desk.reader
    assert Notes(desk).status(L, P)["attachments"][0]["access"] == "requires_user_selection"
    assert run(desk, selected=False)["notes"][0]["error"] == "model_scope_denied"
    with pytest.raises(Problem, match="model_scope_denied"):
        reader.authorize(L, P, [M])
    with pytest.raises(Problem, match="model_scope_denied"):
        asyncio.run(reader.ask("groups/5", P, [M], "读", user_selected=True))
    reader.selected_personal = False
    assert run(desk)["notes"][0]["error"] == "model_scope_denied"
    reader.selected_personal = True
    reader.model.url = "https://alternate.example/chat/completions"
    assert not reader.can_select(L)
    reader.model.url = "https://api.deepseek.com/chat/completions"
    reader.model.model = "another-model"
    assert not reader.can_select(L)
    reader.model.model = "deepseek-flash"
    reader.max_chars = 12001
    assert not reader.can_select(L)
    reader.max_chars = 12000
    p = Paper(parent=P, attachments=[M], confirmed_roles={M: "main"})
    items[0] = replace(items[0], role="translation")
    assert run(desk, [p])["notes"][0]["error"] == "confirm_attachment_role"
    items[0] = replace(items[0], role="candidate")
    assert run(desk)["notes"][0]["error"] == "confirm_attachment_role"
    assert not calls
    items.append(Attachment(S, "supplement", "", text="private unselected"))
    result = run(desk, [p])
    assert "SI未读" in result["notes"][0]["via"]
    assert len(calls) == 1 and "private" not in compact(calls)
    result = run(desk, [Paper(parent=P, attachments=[M, S], confirmed_roles={M: "main"})])
    assert "含SI" in result["notes"][0]["via"] and "private" in compact(calls[-1])


def test_inline_image_and_local_path_redaction():
    text = 'Caption\n<img src="data:image/png;base64,private">\nfile:///D:/private/paper\n' + ("a" * 500)
    cleaned = anonymous({"text": text, "id": "private"}, [])["text"]
    assert "Caption" in cleaned and "private" not in cleaned and "a" * 180 not in cleaned


def test_replaced_during_read_retains_usage(setup):
    desk, calls, _, items = setup
    complete = desk.reader.model.complete

    async def replace_pdf(messages):
        reply = await complete(messages)
        items[0].pdf.write_bytes(b"v2")
        return reply

    desk.reader.model.complete = replace_pdf
    result = run(desk)
    row = result["notes"][0]
    assert row["error"] == "evidence_changed" and len(calls) == 1 and "text" not in row
    full = Notes(desk).open(result["batch"], view="detail")
    assert full["note"]["usage"]["calls"] == 1 and "docs" not in full["audit"]


def test_concurrency_redaction_and_version_bound_reopen(setup):
    desk, calls, peak, items = setup
    items[0] = replace(
        items[0], text=STRESS + "\n\n" + r"MAIN0001 ![local](images/x.jpg) D:\private\here.pdf"
    )
    papers = [Paper(parent=f"PARENT{i:02}", attachments=[M], keywords=["localonly"]) for i in range(10)]
    result = run(desk, papers, question=r"核对 MAIN0001 \\server\private\docs")
    assert len(calls) == 10 and max(peak) == 3
    for secret in ("PARENT", "MAIN0001", "private", "x.jpg", "localonly", "fixture"):
        assert secret not in compact(calls)
    for hidden in ("evidence_ids", "usage", "selected", "identities", "PARENT01.MAIN"):
        assert hidden not in compact(result)
    assert [r["n"] for r in result["notes"]] == list(range(1, 11))
    batch = result["batch"]
    reopened = Notes(desk)
    assert reopened.open(batch, view="batch")["notes"] == result["notes"]
    detail = reopened.open(batch, 2, "detail")
    assert detail["parent"] == "PARENT01" and detail["note"]["usage"]["calls"] == 1
    evidence = reopened.open(batch, 2)
    assert evidence["evidence"][0]["id"] in detail["audit"]["selected"]
    assert len(calls) == 10
    with pytest.raises(Problem, match="note_not_found"):
        reopened.open("badbatch")
    with pytest.raises(Problem, match="invalid_batch"):
        run(desk, papers + [papers[0]])
    with pytest.raises(Problem, match="invalid_batch"):
        run(desk, [papers[0], papers[0]])
    items[0].pdf.write_bytes(b"v2")
    assert reopened.open(batch, view="batch")["notes"][0]["error"] == "evidence_changed"
    with pytest.raises(Problem, match="evidence_changed"):
        reopened.open(batch, 2)
    items[0].pdf.write_bytes(b"v1")
    items[0] = replace(items[0], text="changed")
    with pytest.raises(Problem, match="evidence_changed"):
        reopened.open(batch, 2, "detail")


def test_old_card_even_when_off_and_partial_failures(setup):
    desk, calls, _, items = setup
    partial = run(
        desk, [Paper(parent=P, attachments=[M]), Paper(parent="PARENT02", attachments=["OTHER001"])]
    )
    assert len(calls) == 1 and partial["notes"][1]["error"] == "attachment_not_in_item"
    assert "新读" in partial["notes"][0]["via"]
    doc = Document(L, P, items[0])
    desk.source.card = lambda *_: dict(
        model="older",
        versions={M: doc.version},
        summary=dict(text="旧卡内容", refs=[doc.blocks[0].eid]),
        coverage=dict(missing=["SI/absent"], read={M: "1/1"}),
    )
    desk.reader = Reading(desk.source, None)
    res = run(desk, question="一句话概览", use_card=True, selected=False)
    assert "旧卡" in res["notes"][0]["via"] and "reader" not in res
    assert Notes(desk).open(res["batch"], view="detail")["note"]["usage"]["calls"] == 0
    assert run(desk)["notes"][0]["error"] == "model_unavailable"
    assert STRESS in desk.read(parent=P, attachment=M, at="b1")["text"] and len(calls) == 1


def test_numeric_co_location_and_units():
    doc = Document(L, P, Attachment(M, "main", "", text=STRESS + "\n\n" + CONTROL))
    assert group_check("预擦13.2 GPa降至0.0022，为原来的六分之一（Fig. 1i）", doc.blocks)
    assert not group_check("11.6 GPa后降至1/6", doc.blocks)
    assert not group_check("11.6 GPa后降至六分之一", doc.blocks)
    assert not group_check("13.2 MPa后降至1/6", doc.blocks)
    ocr = replace(doc.blocks[0], text=r"$3 7 5 \ \mathrm { \bf ~ M P a }$ and $1 . 7 \%$")
    assert group_check("375 MPa下为1.7%", [ocr])
    assert not group_check("375 GPa下为1.7%", [ocr])
    assert group_check("B@A 的 FRI 为4.32", doc.blocks)
    assert not group_check("B@A 的 FRI 为2.51", doc.blocks)
    assert not group_check("两组分别为2.51和4.32", doc.blocks)
    assert group_check("13.2 GPa降至1/6", [replace(doc.blocks[0], text="1 3 . 2 GPa, one-sixth")])
    assert not group_check(
        "11.6 GPa后降至1/6",
        [replace(doc.blocks[0], text="13.2 GPa fell to one-sixth, whereas 11.6 GPa did not.")],
    )


def test_restore_overlooked_control_and_exception_from_read_text_only():
    doc = Document(L, P, Attachment(M, "main", "", text=STRESS + "\n\n" + CONTROL + "\n\n" + EXCEPTION))
    ids = [b.eid for b in doc.blocks]
    note = dict(
        intent="verify",
        findings=[dict(text="11.6 GPa降至1/6", kind="observation", evidence_ids=[ids[0]])],
        coverage=dict(missing=[M + "/unread", "SI/absent"]),
    )
    row, opening, warnings = describe(note, [doc], ids[:1])
    assert warnings and "有数值待核" in row["via"] and "1/6" not in row["text"] and opening == ids[:1]
    row, opening, _ = describe(note, [doc], ids[:2])
    assert "B@A" in row["text"] and opening == ids[1:3] and "缺SI" in row["via"]
    row, opening, _ = describe(note, [doc], ids[-1:])
    assert EXCEPTION in row["text"] and opening == ids[-1:] and "选段" in row["via"]
    note["findings"][0]["text"] = "作者未测颗粒破碎"
    assert "作者未测" not in describe(note, [doc], [])[0]["text"]
    cap = Document(L, P, Attachment(M, "main", "", text="Fig. 1. A result"))
    note["findings"] = [dict(text="有差异", kind="observation", evidence_ids=[cap.blocks[0].eid])]
    assert "仅图注" in describe(note, [cap])[0]["via"]
