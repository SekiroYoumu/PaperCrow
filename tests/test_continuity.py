"""Follow a short local hit into nearby, versioned original text."""

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from papercrow.desk import Desk
from papercrow.locate import locate
from papercrow.nest import Nest
from papercrow.reader import MockReader, Reading, compact
from papercrow.server import create_server
from papercrow.shelf import Catalog
from papercrow.source import Fixtures, Problem

LIB, PARENT, MAIN = "users/0", "NEGATIVE", "MAIN0001"
AT = dict(parent=PARENT, attachment=MAIN, at="b1")


@pytest.fixture
def folder():
    with TemporaryDirectory() as directory:
        yield Path(directory)


def paper(paragraphs):
    source = Fixtures()
    source.items[PARENT] = [replace(source.items[PARENT][0], text="\n\n".join(paragraphs))]
    return Desk(source)


def test_ordered_pages_from_hit_are_lossless_and_do_not_repeat_context():
    paragraphs = ["Start", "Before", "We measured EXSY.", "Cross-peaks were observed."]
    paragraphs += [f"{i} 测试 🐦" * 22 for i in range(12)]
    desk = paper(paragraphs)
    hit = locate(desk, LIB, PARENT, "EXSY")["hits"][0]
    args = dict(evidence_id=hit["id"], context=1, budget=800)
    rows = []
    for _ in paragraphs:
        out = desk.read(**args)
        assert len(compact(out)) <= args["budget"]
        if not rows:
            assert [r["relative"] for r in out["evidence"]][:3] == [-1, 0, 1]
            assert out["evidence"][1]["id"] == hit["id"]
        else:
            assert out["evidence"][0]["id"] == args["evidence_id"]
            assert out["evidence"][0]["relative"] == 0
        rows.extend(out["evidence"])
        if "resume" not in out:
            break
        assert out["stop"] == "budget"
        args = out["resume"]
    assert [row["text"] for row in rows] == paragraphs[1:]
    assert all(desk.read(row["id"])["text"] == row["text"] for row in rows)


def test_budget_retries_keep_complete_blocks_and_validate_version():
    long = ('μm "value" ' * 120).strip()
    desk = paper(["Before", long, "After", "Tail"])
    tiny = locate(desk, LIB, PARENT, "value", detail="passage", budget=200)
    assert tiny["status"] == "needs_budget" and len(compact(tiny)) <= 200
    assert desk.read(**tiny["read"])["text"] == long
    retry = desk.read(**tiny["read"], context=1, budget=300)
    assert retry["status"] == "needs_budget" and len(compact(retry)) <= 300
    out = desk.read(**retry["resume"])
    assert len(compact(out)) == retry["minimum_budget"] == retry["resume"]["budget"]
    assert [r["text"] for r in out["evidence"]] == ["Before", long]
    before = desk.source.items[PARENT][0]
    desk.source.items[PARENT][0] = replace(before, text=before.text + " changed")
    with pytest.raises(Problem, match="evidence_changed"):
        desk.read(**out["resume"])


def test_large_escaped_context_falls_back_to_a_single_complete_anchor():
    long = "\x01" * 1750
    desk = paper([long, long, "Anchor"])
    retry = desk.read(**(AT | dict(at="b3")), context=2, budget=12000)
    assert retry["status"] == "needs_budget" and retry["minimum_budget"] > 12000
    assert desk.read(**retry["resume"])["text"] == "Anchor"


def test_browse_scope_and_page_errors_give_retryable_parameters(folder):
    nest = Nest(Fixtures(), dict(root=folder))
    for args in [{}, dict(saved=True, parents=[PARENT]), dict(parents=[PARENT], collection="FOLDER01")]:
        error = nest.browse(LIB, **args)
        assert error["error"] == "invalid_scope" and "saved" in error["next_step"]
        assert "items" in nest.browse(LIB, **(args | error["retry_with"]))
    for field, value, correct in [("limit", 51, 50), ("limit", 0, 1), ("offset", -1, 0)]:
        error = nest.browse(LIB, saved=True, **{field: value})
        assert error["parameter"] == field and error["retry_with"] == {field: correct}
    assert nest.browse(LIB, parents=[PARENT, "POSITIVE"], full=True)["retry_with"] == {"full": False}
    desk = Desk(nest)
    assert desk.inspect(LIB, PARENT, limit=31)["retry_with"] == {"limit": 30}
    assert locate(desk, LIB, PARENT, "x", detail="all")["retry_with"] == {"detail": "context"}
    assert desk.read(**AT, budget=0)["retry_with"] == {"budget": 300}
    assert desk.read(**AT, context=3)["retry_with"] == {"context": 2}
    assert desk.read(evidence_ids=[], budget=800)["error"] == "invalid_bundle"


def test_missing_card_suggests_local_files_without_opening_them(folder, monkeypatch):
    catalog = Catalog(folder / "catalog")
    nest = Nest(catalog, dict(root=folder / "nest"))
    monkeypatch.setattr(catalog, "fetch", lambda *_: pytest.fail("card hint opened PDFs"))
    record = catalog.folder / (PARENT + ".json")
    private = str(folder / "private.pdf")
    files = [dict(key=MAIN, path=private), dict(key="SUPP0001", path="")]
    record.write_text(compact(dict(files=files)), "utf8")
    missing = nest.browse(LIB, [PARENT])["items"][0]
    assert missing["error"] == "card_missing" and missing["attachments"] == [MAIN]
    assert "gallery" in missing["next_step"] and "locate" in missing["next_step"]
    assert "private.pdf" not in compact(missing)
    record.write_text(compact(dict(files=files[1:])), "utf8")
    assert "同步" in nest.browse(LIB, [PARENT])["items"][0]["next_step"]
    record.write_text(compact(dict(files=[])), "utf8")
    assert "未附" in nest.browse(LIB, [PARENT])["items"][0]["next_step"]
    monkeypatch.setattr(catalog, "record", lambda *_: pytest.fail("snapshot touched catalog"))
    assert nest.browse(LIB, [PARENT], snapshot=True)["items"][0]["error"] == "card_missing"


def test_server_exposes_retry_paths_and_continuation(folder):
    source = Fixtures()
    nest = Nest(source, dict(root=folder))
    for item in source.items[PARENT]:
        nest.ingest(LIB, PARENT, item)
    server = create_server(Desk(nest, Reading(nest, MockReader())))

    def call(tool, **args):
        return json.loads(asyncio.run(server.call_tool(tool, args))[0].text)

    assert call("browse")["retry_with"] == {"saved": True}
    assert call("browse", saved=True, limit=55)["retry_with"] == {"limit": 50}
    out = call("read", **AT, budget=700)
    if out.get("status") == "needs_budget":
        out = call("read", **out["resume"])
    assert out["evidence"][0]["relative"] == 0
    assert call("read", **out["resume"])["evidence"][0]["id"] == out["resume"]["evidence_id"]
