"""Client-level regressions for reading several original passages and their conditions."""

import asyncio
import json
from dataclasses import replace

import pytest

from papercrow.desk import Desk
from papercrow.evidence import Document
from papercrow.locate import locate
from papercrow.reader import compact
from papercrow.server import create_server
from papercrow.source import Fixtures, Problem

P = "POSITIVE"
L = "users/0"


def paper(*texts):
    source = Fixtures()
    source.items[P] = [
        replace(original, text=text, stamp="b" * 64) for original, text in zip(source.items[P], texts)
    ]
    return Desk(source), [Document(L, P, item) for item in source.items[P]]


def call(server, tool="read", **kw):
    return json.loads(asyncio.run(server.call_tool(tool, kw))[0].text)


def test_batch_context_separate_files_order_dedup_and_budget():
    desk, (main, si) = paper(
        *["\n\n".join(f'{title}{n} "+" 🐦' * 15 for n in range(6)) for title in "MS"]
    )
    ids = [main.blocks[1].eid, main.blocks[2].eid, si.blocks[1].eid, main.blocks[1].eid]
    req = dict(evidence_ids=ids, context=1, budget=300)
    seen = []
    for _ in range(20):
        out = desk.read(**req)
        assert len(compact(out)) <= req["budget"]
        if out.get("status") == "needs_budget":
            assert out["minimum_budget"] > req["budget"]
        seen.extend(out.get("evidence", []))
        if "retry_with" not in out:
            break
        req.update(out["retry_with"])
    assert [r["id"] for r in seen] == [b.eid for b in main.blocks[:4] + si.blocks[:3]]
    assert [x["id"] for x in seen if x["anchor"]] == ids[:3]
    assert desk.read(evidence_ids=ids) == {
        "evidence": [b.material() for b in [main.blocks[1], main.blocks[2], si.blocks[1]]]
    }
    desk.source.items[P][1] = replace(si.item, text="other")
    with pytest.raises(Problem, match="evidence_changed"):
        desk.read(**req)


def test_batch_limits_and_conflicts_give_complete_replacement_calls():
    desk = Desk(Fixtures())
    server = create_server(desk)
    ids = [
        doc.blocks[0].eid for doc in [Document(L, k, desk.source.items[k][0]) for k in (P, "NEGATIVE")]
    ]
    out = call(server, evidence_id=ids[0], parent=P, at="b1", evidence_ids=ids, budget=10, context=4)
    assert set(out["conflicts"]) == {"evidence_id", "parent", "at"}
    assert set(out["invalid"]) == {"budget", "context"}
    assert call(server, **out["read"])["text"]
    assert len(out["batches"]) == 2
    assert all(call(server, **batch)["evidence"] for batch in out["batches"])
    assert call(server, evidence_ids=ids)["batches"] == out["batches"]
    assert call(server, parent=P, at="b2")["missing"] == ["attachment"]
    assert "inspect" in call(server, parent=P, attachment="main", at="b1")["next_step"]
    assert call(server, evidence_id=ids[0], budget=12, context=3)["retry_with"] == dict(
        budget=300, context=2
    )
    assert call(server, evidence_ids=[])["error"] == "invalid_bundle"
    assert call(server, evidence_ids=[ids[0]] * 25)["error"] == "invalid_bundle"
    assert call(server, evidence_ids=[ids[0]], offset=8)["retry_with"] == {"offset": 0}


def test_expansion_marks_unverified_links_and_keeps_source_boundaries():
    desk, (main, si) = paper(
        "## PDF 1\n\nThe reference disc was denoted as AB45.\n\n"
        "## PDF 2\n\nFigure 2. Compression of AB45 at 23 °C\n\n"
        "and relaxation of AB45 under 12 MPa at 75 °C.\n\n"
        "## PDF 3\n\nAB45 shows slow relaxation (Fig. 2b; Supplementary Fig. 4).",
        "## PDF 6\n\nFig. 2. A different observation on an unrelated specimen.\n\n"
        "Fig. S4. AB45 stress and relaxation versus time.",
    )
    hit = locate(desk, L, P, "relaxation", limit=6)["hits"]
    anchor = next(row for row in hit if row["at"] == "PDF 3")
    normal = desk.read(**anchor["read"])
    assert "related" not in normal and normal["text"] == main.blocks[-1].text
    out = call(create_server(desk), **anchor["read"], detail="evidence")
    assert out["evidence"][0]["id"] == anchor["id"]
    assert out["parent"] == P and "核对" in out["check"]
    rows = out["related"]
    assert set(x["id"] for x in rows) == {b.eid for b in [*main.blocks[:-1], si.blocks[1]]}
    assert next(x for x in rows if "75 °C" in x["text"])["relation"] == "near_caption"
    for r in rows:
        assert desk.read(r["id"])["text"] == r["text"]
        if r["label"]:
            assert r["figure"] == dict(
                parent=P, attachment=r["attachment"], at=r["label"], version="b" * 64
            )
        if r["role"] == "supplement":
            assert r["page"] == 6
    assert len(compact(out)) <= 6000


def test_expansion_ignores_translation_and_reports_missing_si():
    desk, (main, si) = paper(
        "Observed signal (Fig. S4).\n\nFig. 1. Observed signal at 80 °C.", "Fig. S4. Data at 900 °C."
    )
    for role, state in [("translation", "ready"), ("supplement", "not_synced")]:
        desk.source.items[P][1] = replace(si.item, role=role, state=state)
        out = desk.read(evidence_id=main.blocks[0].eid, detail="evidence")
        assert "900" not in compact(out) and "related" not in out
        assert list(out["evidence"][0]["mentions"]) == ["Fig S4"]
        if role == "supplement":
            assert out["gaps"][0]["reason"] == "not_synced"


def test_expanded_context_is_budgeted_and_keeps_the_anchor():
    desk, (main,) = paper(
        "Sample AA45 was denoted as powder.\n\n"
        + "sample " * 170
        + "\n\nSample result observed in repeated measurements of the original powder (Fig. 2a).\n\nFig. 2. Sample at 20 °C."
    )
    args = dict(evidence_id=main.blocks[2].eid, detail="evidence", budget=300)
    tiny = desk.read(**args)
    assert tiny["status"] == "needs_budget" and len(compact(tiny)) <= 300
    args.update(tiny["retry_with"])
    small = desk.read(**args)
    assert len(compact(small)) <= args["budget"]
    assert small["evidence"][0]["text"] == main.blocks[2].text
    out = desk.read(**(args | dict(context=1, budget=6000)))
    rows = out["evidence"] + out["related"]
    assert len(set(row["id"] for row in rows)) == len(rows) == 4


def test_numbered_bibliography_entries_do_not_supply_experimental_conditions():
    desk, (main,) = paper(
        "## PDF 5\n\n(1) Measure the conductivity of sample AB45.\n\n"
        "## PDF 17\n\n(22) Wang, J. Conductivity of sample AB45 at 450 °C."
    )
    hits = locate(desk, L, P, "conductivity", limit=5)["hits"]
    assert [h["id"] for h in hits] == [main.blocks[0].eid]
    assert "450" not in compact(desk.read(**hits[0]["read"], detail="evidence"))
    assert "450" in desk.read(main.blocks[1].eid)["text"]


def test_anchor_links_to_the_exact_pdf_page_without_rewriting_units(tmp_path):
    desk, (main,) = paper("## PDF 2\n\nThe powder size was extracted as 0.88 mm (Fig. S2).")
    desk.source.items[P][0] = replace(main.item, pdf=tmp_path / "sample.pdf")
    row = desk.read(main.blocks[0].eid, detail="evidence")["evidence"][0]
    assert row["text"] == main.blocks[0].text and row["mentions"] == ("Fig S2",)
    assert row["figure"] == dict(parent=P, attachment=main.item.key, page=2, version="b" * 64)
