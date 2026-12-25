import asyncio
from dataclasses import replace

import pytest

from papercrow.evidence import Document
from papercrow.examples import QUESTIONS
from papercrow.intent import select
from papercrow.server import configure
from papercrow.source import Fixtures, Problem


def test_auto_and_compound_evidence():
    desk = configure({})
    for intent, q in QUESTIONS.items():
        result = asyncio.run(desk.reader.ask("users/0", "POSITIVE", ["MAIN0002", "SUPP0002"], q))
        assert result["intent"] == intent and result["findings"]
        if intent == "explore":
            assert result["findings"][-1]["kind"] == "inference"
        if intent == "extract":
            assert "60 s" in result["findings"][0]["text"]
    ids = [e for f in result["findings"] for e in f["evidence_ids"]]
    pieces = desk.read(evidence_ids=ids)["evidence"]
    assert len(pieces) == 4 and "Tomograms" in pieces[0]["text"] and "350" in pieces[-1]["text"]
    other = desk.read(parent="NEGATIVE", attachment="MAIN0001", at="b1")
    with pytest.raises(Problem, match="mixed_items"):
        desk.read(evidence_ids=[ids[0], other["evidence_id"]])
    note = asyncio.run(desk.reader.ask("users/0", "NOSI0001", ["MAIN0003"], QUESTIONS["verify"]))
    assert note["status"] == "partial" and "SI/absent" in note["coverage"]["missing"]


def test_bilingual():
    item = Fixtures().items["NEGATIVE"][0]
    text = "Figure 3. A misleading caption.\n\nThe areal capacity was 4 mAh per square centimeter."
    doc = Document("users/0", "NEGATIVE", replace(item, text=text))
    assert select([doc], "面容量是多少？", 60, "extract")[0].number == 2
