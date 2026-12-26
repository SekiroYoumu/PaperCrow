"""Exercise the actual Home.dispatch permission boundary, with no network or individual lab data."""

import asyncio
import json
import sqlite3
import time
from contextlib import closing

import pytest
from reportlab.pdfgen.canvas import Canvas
from test_catalog import LIB, OLD, A, B, library, pdf, publish
from test_home import invoke

from papercrow import figure_index, forage
from papercrow.forage_search import (
    add_comparisons,
    anchors,
    combine,
    narrow_hits,
    pool,
    prompt_row,
    search_terms,
    unique,
)
from papercrow.home import Home
from papercrow.index import path_for
from papercrow.pairing import save_json
from papercrow.reader import compact
from papercrow.source import Problem


@pytest.fixture
def shelf(tmp_path, monkeypatch):
    monkeypatch.setattr("papercrow.home.stored", lambda _: "test")
    h = library(tmp_path)
    h.settings["reader"] = True
    source = pdf(tmp_path, "MAIN0001")
    canvas = Canvas(source["path"])
    canvas.drawString(40, 680, "Figure 1. Flow across a porous region.")
    canvas.save()
    publish(
        h,
        OLD,
        title="Flow",
        abstract="Private local abstract",
        files=[source],
    )
    h.sync_catalog()
    h.shelf.enqueue(OLD, "manual")
    assert h.shelf.run(OLD)["state"] == "ready"
    return h


def authorize(h, mode="once", **extra):
    h.command(
        dict(
            action="manage_reader",
            id=A,
            mode=mode,
            confirm=True,
            max_chars=h.settings["max_chars"],
            target=h.settings["target"],
            **extra,
        )
    )


def test_two_bounded_rounds_and_once_ticket(shelf, monkeypatch):
    calls = []
    h = shelf

    async def complete(self, messages):
        calls.append(messages)
        payload = json.loads(messages[-1]["content"])
        assert all(
            s not in str(messages)
            for s in [OLD, "MAIN0001", "secret@example.com", "Private local abstract"]
        )
        assert payload["candidates"][0]["n"] == 1
        if len(calls) == 1:
            return compact(dict(queries=["porous"], figures=True, open=[1])), dict(prompt_tokens=7)
        return compact(dict(picks=[dict(n=1, why="Read the caption.")])), dict(prompt_tokens=8)

    monkeypatch.setattr("papercrow.model.ChatReader.complete", complete)
    params = dict(question="Flow figure secret@example.com u0.PARENT01.MAIN0001.aaaaaaaaaaaaaaaa.0-1")
    authorize(h)  # Old grants predate the expanded purpose.
    assert invoke(h, A, "forage", **params)["status"] == "local"
    assert invoke(h, B, "forage", **params)["usage"]["calls"] == 0
    assert not calls and h.grants[A]["delegate"]
    authorize(h, forage=True)
    assert invoke(h, A, "reader_status")["forage"]["allowed"]
    result = invoke(h, A, "forage", **params)
    assert result["status"] == "ok"
    assert len(calls) == result["usage"]["calls"] == 2
    assert sum(len(m["content"]) for c in calls for m in c) == result["usage"]["input_chars"] <= 12000
    assert result["usage"]["prompt_tokens"] == 15
    row = result["items"][0]
    assert row["basis"] == "caption" and row["at"] == "Fig 1"
    assert row["version"] == h.nest.row(LIB, OLD, "MAIN0001")["sha"]
    assert "Flow" in invoke(h, A, "read", evidence_id=row["id"])["text"]
    assert not Home(h.root).grants[A]["delegate"]
    assert not list((h.root / "projects").glob("*"))
    assert invoke(h, A, "forage", **params)["status"] == "local"
    assert len(calls) == 2


@pytest.mark.parametrize("failure", ["revoked", "bad_id", "timeout", "malformed", "offline"])
def test_failure_retains_local_leads_and_no_hidden_retry(shelf, monkeypatch, failure):
    h = shelf
    authorize(h, "always", forage=True)
    calls = []

    async def complete(self, messages):
        calls.append(messages)
        if len(calls) == 1:
            if failure == "revoked":
                authorize(h, "off")
            if failure == "malformed":
                return "not valid", {}
            return '{"queries":["porous"]}', {}
        if failure == "bad_id":
            return '{"picks":[{"n":99,"why":"fabricated"}]}', {}
        if failure == "timeout":
            raise TimeoutError
        raise Problem("model_unavailable")

    monkeypatch.setattr("papercrow.model.ChatReader.complete", complete)
    out = invoke(h, A, "forage", question="Flow")
    assert out["status"] == "partial"
    assert (
        out["reason"]
        == dict(
            revoked="delegation_changed",
            bad_id="unknown_candidate",
            timeout="timeout",
            malformed="invalid_plan",
            offline="model_unavailable",
        )[failure]
    )
    assert len(calls) == (1 if failure in ("revoked", "malformed") else 2)
    assert out["items"][0]["parent"] == OLD and "fabricated" not in str(out)


def test_old_snapshot_backfill_and_deletion(shelf, monkeypatch):
    h = shelf
    path = path_for(h.nest, LIB)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DROP TABLE figure_index")
        db.execute("DROP TABLE figure_done")
        db.execute("UPDATE papers SET card=0")

    def forbidden(*args):
        pytest.fail("search tried to read PDFs or parse an attachment")

    monkeypatch.setattr(h.nest, "originals", forbidden)
    monkeypatch.setattr(h.nest, "ingest", forbidden)
    rows, coverage, _ = pool(h.nest, ["porous"], True)
    assert rows[0]["basis"] == "caption" and coverage["captions"] == 1
    assert pool(h.nest, ["porous"], True)[1] == coverage
    publish(h, OLD, deleted=True)
    h.sync_catalog()
    assert not pool(h.nest, ["porous"], True)[0]


def test_same_id_on_different_attachments_and_wrapped_reference():
    def block(key, start, text):
        return OLD, f"u0.{OLD}.{key}.aaaaaaaaaaaaaaaa.{start}-{start + len(text)}", "main", text

    text = "As shown in"
    rows = list(
        figure_index.directory(
            [
                block("MAIN0001", 0, text),
                block("MAIN0001", len(text) + 2, "Fig. 2. We measured flow after mixing."),
                block("MAIN0001", 80, "Fig. 2. Flow at room temperature."),
                block("SUPP0001", 0, "Fig. 2. Flow of the control."),
            ]
        )
    )
    assert len(rows) == 2
    assert "We measured" in rows[0][-1] and rows[1][-1] == "[]"


def test_role_and_target_stale(shelf, monkeypatch):
    h = shelf
    authorize(h, forage=True)

    async def deny(self, messages):
        pytest.fail("stale source was sent")

    monkeypatch.setattr("papercrow.model.ChatReader.complete", deny)
    record = h.catalog.record(OLD)
    record["files"][0]["title"] = "Translation"
    save_json(h.catalog.folder / f"{OLD}.json", record)
    assert invoke(h, A, "forage", question="Flow")["reason"] == "role_changed"
    assert h.grants[A]["delegate"]
    h.settings["target"] = dict(base_url="http://localhost:9234/v1", model="other")
    assert invoke(h, A, "forage", question="Flow")["status"] == "local"


def test_original_evidence_outranks_indirect_cue_and_secret_scopes():
    metadata = dict(parent=OLD, basis="metadata", title="A" * 130 + ".pdf", cue="private abstract")
    assert not prompt_row(metadata)["title"] and "cue" not in prompt_row(metadata)
    candidate = dict(
        parent=OLD,
        basis="text",
        title="Title",
        id="u0.PARENT01.MAIN0001.hidden",
        role="candidate",
        cue="unclassified file",
        discussion={"cue": "private"},
    )
    assert prompt_row(candidate) == {"title": "Title", "basis": "metadata"}
    text = dict(parent=OLD, basis="text", id="verified")
    assert list(unique([metadata, text])) == [text]
    assert "NOESY" in anchors(["NMR NOESY spectra"])


def test_labels_and_background_do_not_act_as_standalone_digits():
    weights = search_terms("7Li 2D tracer")
    assert {"7li", "2d", "tracer"} <= weights.keys()
    assert not {"7", "2"} & weights.keys()
    assert "7" in search_terms("7Li at 7 degrees")
    mixed = search_terms("试过2D交换或7Li核磁")
    assert {"2d", "7li"} <= mixed.keys() and not {"2", "7"} & mixed.keys()


def test_first_match_cannot_hide_a_later_sendable_source():
    keyword = dict(parent=OLD, basis="card", keyword_only=True, cue="flow")
    claim = dict(parent=OLD, basis="card", cue="The flow was measured under load.")
    assert list(combine([[keyword], [claim]], [])) == [claim]
    candidate = dict(parent=OLD, basis="text", role="candidate", via="tracer", id="one")
    verified = dict(parent=OLD, basis="text", role="main", via="transport", id="two")
    assert list(combine([[candidate], [verified]], [[candidate]])) == [verified]


def test_short_routes_count_parents_and_keep_the_observation(shelf):
    with closing(sqlite3.connect(path_for(shelf.nest, LIB))) as db:

        def block(key, text, start=0, role="main"):
            db.execute(
                "INSERT INTO blocks VALUES(?,?,?,?,?,?)",
                (text, key, f"u0.{key}.MAIN0001.aaaaaaaaaaaaaaaa.{start}-2000", role, "PDF 3", text),
            )

        for i in range(25):
            block(f"BOOK{i:04}", "Broad NMR method in solid samples.")
            block(OLD, "NOESY experiment.", i)
        block(OLD, "Results. " * 60 + "NOESY measured a local change in peak area at 1 ms.", 900)
        block("PARENT02", "We detected no signal at branch junctions99.")
        block("PARENT03", "We measured a NOESY signal.", role="translation")
        hits = list(narrow_hits(db, ["NMR NOESY solid", "branch junction location"], {}))
        rows = {row["via"]: row for stream in hits for row in stream}
        assert "NMR" not in rows
        assert rows["NOESY"]["parent"] == OLD
        assert "NOESY measured" in rows["NOESY"]["cue"]
        assert "junctions99" in rows["branch junction"]["cue"]


def test_two_distinct_passages_have_independent_evidence_and_redaction():
    def row(at, key, word, desc):
        return dict(
            parent=OLD,
            title="Study",
            basis="text",
            role="main",
            at=at,
            via=word,
            id=f"u0.{OLD}.{key}.aaaaaaaaaaaaaaaa.0-100",
            cue=desc,
        )

    broad = row("PDF 6", "MAIN0001", "deflection", "A broad deflection result. " * 5)
    detail = row("PDF 3", "SUPP0002", "branch junction", "No signal was detected at a branch junction.")
    detail["role"] = "supplement"
    broad["cue"] += "SUPP0002 person@example.org"
    other = dict(broad, parent="PARENT02")
    result = list(combine([[broad]], [[broad, other], [detail]]))
    pick = result[0]
    assert pick["at"] == "PDF 3" and pick["support"]["at"] == "PDF 6"
    assert pick["id"] == detail["id"] and pick["support"]["id"] == broad["id"]
    messages, sent = forage.prepare("test MAIN0001", result, forage.PICK, 3000)
    assert sent[0] == pick
    data = json.loads(messages[-1]["content"])
    assert "PDF 6" in data["candidates"][0]["support"]
    assert all(s not in str(data["candidates"][0]) for s in ("MAIN0001", "SUPP0002", "example.org", OLD))
    assert "MAIN0001" not in data["question"]
    same_number = list(combine([[dict(broad, at="PDF 3")]], [[detail]]))[0]
    assert same_number["support"]["id"] == broad["id"]
    assert "support" not in prompt_row(dict(pick, support=dict(pick["support"], role="candidate")))


def test_keyword_alone_is_not_a_recommendation(shelf, monkeypatch):
    authorize(shelf, forage=True)
    rows = [dict(parent=OLD, basis="card", keyword_only=True, title="Flow", cue="porous")]
    monkeypatch.setattr(forage, "pool", lambda *args: (rows, {}, "stamp"))
    monkeypatch.setattr(forage, "check_snapshot", lambda *args: None)

    async def complete(self, messages):
        return '{"queries":["porous"]}', {}

    monkeypatch.setattr("papercrow.model.ChatReader.complete", complete)
    out = invoke(shelf, A, "forage", question="find flow conditions")
    assert out["status"] == "ok" and out["items"] == []
    assert out["usage"]["calls"] == 1 and out["coverage"]["selection_shown"] == 0


def test_extra_caption_respects_source_role_and_snapshot(shelf):
    path = path_for(shelf.nest, LIB)
    row = dict(parent=OLD, title="Flow", basis="metadata", cue="private abstract")
    with closing(sqlite3.connect(path)) as db, db:
        figure_index.prepare(db)
        db.execute("UPDATE figure_index SET caption='Flow versus loading.', role='candidate'")
        add_comparisons(db, [row], {"loading": 10})
        assert "support" not in row
        db.execute("UPDATE figure_index SET role='main'")
        add_comparisons(db, [row], {"loading": 10})
    extra = row["support"]
    assert "Flow versus loading" in prompt_row(row)["support"]
    assert "private abstract" not in str(prompt_row(row))
    forage.check_snapshot(shelf.nest, "old", [row])
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DELETE FROM blocks WHERE eid=?", (extra["id"],))
    with pytest.raises(Problem, match="shelf_changed"):
        forage.check_snapshot(shelf.nest, "old", [row])


def test_local_timeout_releases_request_loop(shelf, monkeypatch):
    import threading

    gate = threading.Event()

    def slow(*args):
        gate.wait(1)
        return [], {}, None

    monkeypatch.setattr(forage, "pool", slow)
    desk = shelf.desk(A)
    desk.reader.timeout = 0.025
    start = time.monotonic()
    try:
        result = asyncio.run(forage.forage(desk, "flow"))
        assert time.monotonic() - start < 0.6 and result["reason"] == "timeout"
    finally:
        gate.set()


def test_schema_and_retry_limits(shelf):
    tools = asyncio.run(shelf.dispatch(A, dict(op="list")))["tools"]
    schemas = {t["name"]: t["inputSchema"]["properties"] for t in tools}
    assert list(schemas["forage"]) == ["question"]
    assert schemas["read"]["context"]["maximum"] == 2
    assert schemas["recall"]["limit"]["maximum"] == 30
    for n in (9, 99):
        assert invoke(shelf, A, "gallery", parent=OLD, limit=n)["retry_with"] == {"limit": 8}
    assert invoke(shelf, A, "gallery", parent=OLD, limit=33, thumbnails=False)["retry_with"] == {
        "limit": 32
    }
