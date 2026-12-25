import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
import pytest

from papercrow import parsers
from papercrow.credentials import chat_key
from papercrow.desk import Desk
from papercrow.nest import Folder, Nest
from papercrow.reader import Reading, compact
from papercrow.source import Problem, Zotero
from papercrow.sync import poll

L, P = "users/0", "COLD0001"
M, S = "TEST0001", "TEST0002"
ALLOWED = [f"{L}/{P}/{key}" for key in (M, S)]


class Fake:
    mode = "test"
    model = "synthetic"

    def __init__(self):
        self.calls = 0
        self.bad = False

    async def complete(self, msg):
        self.calls += 1
        assert "COLD0001" not in str(msg) and "TEST0001" not in str(msg)
        data = json.loads(msg[1]["content"])
        if isinstance(data, list):
            point = dict(text="界面研究", refs=["fake" if self.bad else data[0]["id"]])
            return compact(
                dict(
                    summary=point,
                    methods=[point],
                    findings=[point],
                    limits=[],
                    keywords=[["形变", "strain"]],
                )
            ), {}
        first = data["materials"][0]
        return compact(
            dict(
                answer="仅核到原句",
                findings=[dict(text="原句", kind="observation", evidence_ids=[first["id"]])],
            )
        ), {}


@pytest.fixture
def setup(monkeypatch):
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        inbox = root / "drop" / L / P
        inbox.mkdir(parents=True)
        pdf = inbox / f"{M}-main.pdf"
        pdf.write_text("A test paragraph with 22 MPa.\n\nFigure 1. Another test")
        calls = []

        def parse(pdf, work, identity, settings):
            calls.append(pdf)
            if pdf.read_bytes() == b"FAIL":
                raise Problem("parser_failed")
            return pdf.read_text(), {}

        monkeypatch.setattr(parsers, "parse", parse)
        model = Fake()

        def open_desk():
            source = Nest(Folder(root / "drop"), dict(root=root / "nest", parser="local", plugin=False))
            return Desk(source, Reading(source, model, allowed=ALLOWED))

        yield open_desk, model, calls, pdf


def test_restart_relocate_si_replace(setup):
    op, model, calls, pdf = setup
    desk = op()

    def sync():
        return asyncio.run(desk.source.sync(L, P, desk.reader))

    assert sync()["state"] == "ready"
    assert len(calls) == model.calls == 1
    old = desk.read(parent=P, attachment=M, at="b1")
    desk = op()
    pdf.rename(pdf.with_name(M + "-main-moved.pdf"))
    assert sync()["reused"]
    assert desk.read(old["evidence_id"]) == old
    assert desk.source.browse(L, [P]) == op().source.browse(L, [P])
    assert len(calls) == model.calls == 1
    note = asyncio.run(desk.reader.ask(L, P, [M], "一句话概览", intent="explore"))
    assert note["basis"] == "card" and model.calls == 1
    assert asyncio.run(desk.reader.ask(L, P, [M], "取数值", intent="extract"))["basis"] == "card+text"
    assert model.calls == 2
    si = pdf.with_name(S + "-supplement.pdf")
    si.write_text("Table S2. Pressure is different.")
    assert desk.source.browse(L, [P])["items"][0]["error"] == "card_stale"
    assert sync()["files"] == {M: "reused", S: "local"}
    assert model.calls == 3 and len(calls) == 2
    assert set(desk.source.card(L, P)["versions"]) == {M, S}
    active = calls[0].with_name(M + "-main-moved.pdf")
    active.write_bytes(active.read_bytes().replace(b"22", b"33"))
    with pytest.raises(Problem, match="evidence_changed"):
        desk.read(old["evidence_id"])
    assert sync()["files"] == {M: "local", S: "reused"}
    with pytest.raises(Problem, match="evidence_changed"):
        desk.read(old["evidence_id"])
    si.unlink()
    assert desk.source.browse(L, [P])["items"][0]["error"] == "card_stale"
    assert sync()["state"] == "ready" and model.calls == 5
    assert len(calls) == 3


@pytest.mark.parametrize("extra", ["e6", "not_seen"])
def test_method_with_many_sources_checks_even_the_last_id(setup, extra):
    op, model, _, pdf = setup
    pdf.write_text("\n\n".join(f"Methods on material A with treatment {n}." for n in range(8)))

    async def complete(messages):
        point = dict(text="实验条件", refs=["e1", "e2", "e3", "e4", "e5", "e1", extra])
        return compact(
            dict(
                summary=dict(text="概览", refs=["e1"]),
                methods=[point],
                findings=[],
                limits=[],
                keywords=[["材料", "material"]],
            )
        ), {}

    model.complete = complete
    desk = op()
    result = asyncio.run(desk.source.sync(L, P, desk.reader))
    if extra == "not_seen":
        assert result["error"] == "unseen_evidence"
    else:
        refs = desk.source.card(L, P)["methods"][0]["refs"]
        assert len(refs) == len(set(refs)) == 6
        assert all(desk.read(evidence_id=ref)["text"] for ref in refs)


def test_retry_and_invalid_card(setup):
    op, model, calls, pdf = setup
    desk = op()

    def sync():
        return asyncio.run(desk.source.sync(L, P, desk.reader))

    pdf.write_bytes(b"FAIL")
    assert sync()["files"][M] == "error/parser_failed"
    pdf.write_bytes(b"successful second parse")
    model.bad = True
    assert sync()["error"] == "unseen_evidence"
    assert desk.source.browse(L, [P])["items"][0]["error"] == "card_missing"
    model.bad = False
    assert sync()["reused"] is False
    assert model.calls == 2 and len(calls) == 2
    row = desk.source.row(L, P, M)
    (desk.source.objects / row["object"] / "full.md").write_text("tampered")
    with pytest.raises(Problem, match="cache_changed"):
        desk.read(parent=P, attachment=M, at="b1")
    assert sync()["state"] == "ready" and len(calls) == 3


def test_polling_and_collection(setup):
    op, model, calls, pdf = setup
    desk = op()
    desk.source.source.parents = lambda lib, col: [P]
    events = []

    async def run():
        done = asyncio.Event()

        def emit(s, **kwargs):
            events.append(json.loads(s))
            if len(events) == 1:
                pdf.with_name(S + "-supplement.pdf").write_text("Table S2. More")
            else:
                done.set()

        worker = asyncio.create_task(poll(desk, L, None, "GROUP001", 0.01, emit=emit))
        await asyncio.wait_for(done.wait(), 2)
        worker.cancel()
        with pytest.raises(asyncio.CancelledError):
            await worker

    asyncio.run(run())
    assert events[1]["files"] == {M: "reused", S: "local"}
    assert desk.source.browse(L, collection="GROUP001")["items"][0]["summary"] == "界面研究"

    def respond(req):
        assert req.method == "GET" and req.url.path.endswith("/collections/GROUP001/items/top")
        return httpx.Response(200, json=[dict(key=P, data=dict(itemType="journalArticle"))])

    assert Zotero(None, transport=httpx.MockTransport(respond)).parents(L, "GROUP001") == [P]


def test_credentials_and_cloud_boundary(monkeypatch):
    monkeypatch.delenv("PAPERCROW_API_KEY", raising=False)
    monkeypatch.setattr("papercrow.credentials.stored", lambda service: "test")
    assert chat_key("https://api.deepseek.com") == "test"
    assert not chat_key("https://api.deepseek.com.example")
    assert not chat_key("http://localhost")
    with pytest.raises(Problem, match="cloud_scope_denied"):
        parsers.parse(None, None, ALLOWED[0], dict(parser="cloud"))


def test_closed_model_scope(setup):
    op, model, calls, pdf = setup
    desk = op()
    desk.reader.allowed.clear()
    assert asyncio.run(desk.source.sync(L, P, desk.reader))["error"] == "model_scope_denied"
    assert not model.calls
    assert desk.read(parent=P, attachment=M, at="b1")["text"]
