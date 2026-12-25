import asyncio
import json
from dataclasses import replace

import httpx
import pytest

from papercrow.desk import Desk
from papercrow.model import ChatReader
from papercrow.reader import MockReader, Reading, compact
from papercrow.server import configure
from papercrow.source import QUESTION, Fixtures, Problem

MAIN, SI = "MAIN0001", "SUPP0001"


def test_anonymous_material():
    from papercrow.reader import anonymous

    body = "![x](images/x.png)\nFig 2.\nfile:///C:/private/data\nNEGATIVE MAIN0001"
    stripped = anonymous(dict(id="private", text=body), ["NEGATIVE", "MAIN0001"])
    assert "id" not in stripped and "Fig 2" in stripped["text"]
    assert all(s not in stripped["text"] for s in ("images/", "private", "NEGATIVE", "MAIN0001"))


@pytest.mark.parametrize("limit", [2000, 12000, 24000, 60000])
def test_card_budget_covers_short_lines_and_headings(limit):
    from papercrow import cards
    from papercrow.evidence import Document

    src = Fixtures()
    text = "# Section title\n\n" + "\n\n".join(
        f"Study {i} " + "Measured under pressure. " * 9 for i in range(300)
    )
    doc = Document("users/0", "NEGATIVE", replace(src.items["NEGATIVE"][0], text=text))

    class Counter(MockReader):
        async def complete(self, messages):
            items = json.loads(messages[-1]["content"])
            count = sum(len(item["text"]) for item in items)
            count += sum(map(len, {item["section"] for item in items}))
            assert 0.85 * limit < count <= limit
            return await super().complete(messages)

    asyncio.run(cards.build([doc], [], Reading(src, Counter(), max_chars=limit)))


def ask(reader, **overrides):
    args = dict(library="users/0", parent="NEGATIVE", attachments=[MAIN, SI], question=QUESTION)
    return asyncio.run(reader.ask(**(args | overrides)))


@pytest.mark.parametrize("parent", ["POSITIVE", "NEGATIVE", "TRANS001", "NOSI0001"])
def test_question(parent):
    desk = configure({})
    keys = desk.inspect("users/0", parent)["suggested_scope"]
    result = ask(desk.reader, parent=parent, attachments=keys)
    assert result["status"] == ("partial" if parent == "NOSI0001" else "complete")
    assert ("有，" in result["answer"]) == (parent == "POSITIVE")
    refs = [desk.read(row["evidence_ids"][0]) for row in result["findings"]]
    assert "before cycling" in refs[0]["text"] and "capacity retention" in refs[1]["text"]
    if parent == "POSITIVE":
        assert "after cycle 100" in refs[-1]["text"] and "54%" in refs[-1]["text"]
    if parent != "NOSI0001":
        table = desk.read(result["lead"]["evidence_ids"][0])
        assert "| 对照组 | 250 |" in table["text"] and "| 处理组 | 350 |" in table["text"]
    else:
        assert result["lead"] is None and "SI/absent" in result["coverage"]["missing"]


def test_missing_cache_and_unread():
    src = Fixtures()
    src.items["NEGATIVE"][1] = replace(src.items["NEGATIVE"][1], state="cache_missing")
    result = ask(Reading(src, MockReader()))
    assert result["coverage"]["missing"] == ["SUPP0001/cache_missing"]
    assert not result["lead"]
    result = ask(Reading(Fixtures(), MockReader(), max_chars=850))
    assert result["status"] == "partial" and "MAIN0001/unread" in result["coverage"]["missing"]
    assert ask(Reading(src, MockReader()), budget=60)["error"] == "report_budget_exceeded"


def response(content):
    return httpx.Response(
        200,
        json={
            "choices": [{"message": {"content": compact(content)}}],
            "usage": {"prompt_tokens": 9, "completion_tokens": 2},
        },
    )


def model(handler):
    return ChatReader("http://127.0.0.1:1234/v1", "fake", transport=httpx.MockTransport(handler))


@pytest.mark.parametrize(
    "mode,code",
    [
        ("made_up", "unseen_evidence"),
        ("other", "unseen_evidence"),
        ("lead", "unseen_evidence"),
        ("bad_type", "invalid_note"),
        ("many", "invalid_note"),
        ("timeout", "model_timeout"),
        ("offline", "model_unavailable"),
        ("bad_near", "unseen_evidence"),
    ],
)
def test_reject(mode, code):
    desk = Desk(Fixtures())
    other = desk.read(parent="POSITIVE", attachment="SUPP0002", at="Fig S8")["evidence_id"]

    async def handler(req):
        if mode == "timeout":
            await asyncio.sleep(0.5)
        if mode == "offline":
            raise httpx.ConnectError("never forward transport internals")
        if mode == "bad_near":
            return response({"near": [other]})
        material = json.loads(json.loads(req.content)["messages"][1]["content"])["materials"]
        cite = {"text": "test", "kind": "observation", "evidence_ids": [material[0]["id"]]}
        fake = dict(cite, evidence_ids=[other if mode == "other" else "fake"])
        field = dict(cite, kind="guess") if mode == "bad_type" else fake
        findings = [cite] * 4 if mode == "many" else [cite] if mode == "lead" else [field]
        return response(dict(answer="ok", findings=findings, lead=fake if mode == "lead" else None))

    result = ask(Reading(desk.source, model(handler), timeout=0.1))
    assert result["error"] == code and "answer" not in result
    assert desk.read(result["available_ids"][0])["text"]


def test_neighbor_and_isolation():
    calls = []

    def handler(req):
        msgs = json.loads(req.content)["messages"]
        assert [m["role"] for m in msgs] == ["system", "user"]
        data = json.loads(msgs[1]["content"])
        assert set(data) == {"materials", "budget", "allow_near", "coverage", "question"}
        assert all(m["role"] == "main" for m in data["materials"])
        calls.append(data)
        if len(calls) == 1:
            return response({"near": [data["materials"][0]["id"]]})
        return response({"answer": "", "findings": []})

    res = ask(Reading(Fixtures(), model(handler), max_chars=1000), attachments=[MAIN])
    assert len(calls) == 2 and len(calls[-1]["materials"]) > len(calls[0]["materials"])
    assert sum(len(m["text"]) for m in calls[-1]["materials"]) <= 1000
    assert res["usage"]["prompt_tokens"] == 18 and res["usage"]["retries"] == 0
    assert res["status"] == "partial" and res["findings"] == []


def test_remote_gate():
    cfg = dict(source="zotero", reader=dict(mode="chat", base_url="http://localhost:9000/v1", model="x"))
    with pytest.raises(Problem, match="model_scope_denied"):
        ask(configure(cfg).reader)
    with pytest.raises(Problem, match="model_unavailable"):
        ask(configure({"source": "zotero"}).reader)
    with pytest.raises(Problem, match="mock_fixtures_only"):
        ask(configure({"source": "zotero", "reader": {"mode": "mock"}}).reader)
