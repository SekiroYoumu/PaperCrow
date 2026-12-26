"""A single model response must be enough. Only selected excerpts may be cited."""

import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest

from papercrow import cards
from papercrow.evidence import Document
from papercrow.reader import MockReader, Reading, compact
from papercrow.source import Fixtures, Problem


def overview(**changes):
    return (
        dict(
            summary={"text": "颗粒接触研究", "refs": ["e1"]},
            methods=[],
            findings=[],
            limits=[],
            keywords=[["接触", "contact"]],
        )
        | changes
    )


def generate(reply, *, supplement=False):
    src = Fixtures()
    item = src.items["NEGATIVE"][1 if supplement else 0]
    doc = Document("users/0", "NEGATIVE", item)
    reader = Reading(src, MockReader())
    reader.before_call = Mock()
    reader.model.complete = AsyncMock(return_value=(compact(reply), {}))
    try:
        result = asyncio.run(cards.build([doc], [], reader))
    finally:
        reader.before_call.assert_called_once_with()
        reader.model.complete.assert_awaited_once()
    assert result["usage"]["calls"] == 1 and result["usage"]["retries"] == 0
    return result


def test_main_prompt_shows_cited_questions():
    example, _ = json.JSONDecoder().raw_decode(cards.PROMPT[cards.PROMPT.index("{") :])
    parsed = cards.Overview.model_validate(example)
    assert parsed.specific.refs == parsed.transferable.refs == ["e1"]


def test_equivalent_card_shapes_keep_all_evidence():
    point = {"text": "压片后观察颗粒", "refs": "e2, e1，e2"}
    result = generate(
        overview(
            summary={"text": "颗粒接触研究", "refs": "e1"},
            methods=point,
            findings=None,
            limits=None,
            specific=[{"text": "如何观察颗粒？", "refs": "e2"}],
            transferable="怎样定义接触？ [e1,e2]",
        )
    )
    a, b = result["summary"]["refs"][0], result["specific"]["refs"][0]
    assert a != b and a.startswith("u0.NEGATIVE.MAIN0001.") and b.startswith("u0.NEGATIVE.MAIN0001.")
    assert result["methods"] == [{"text": point["text"], "refs": [b, a]}]
    assert result["findings"] == result["limits"] == []
    assert result["transferable"] == {"text": "怎样定义接触？", "refs": [a, b]}


def test_uncited_optional_question_never_inherits_summary_evidence():
    result = generate(overview(specific="无依据的检索提示？", transferable=[]))
    assert result["specific"] is result["transferable"] is None
    assert "无依据的检索提示" not in compact(result)
    assert result["summary"]["refs"]


def test_supplement_remains_a_cited_summary():
    result = generate({"summary": {"text": "补充对照", "refs": "e1"}}, supplement=True)
    assert result["summary"]["refs"][0].startswith("u0.NEGATIVE.SUPP0001.")
    with pytest.raises(Problem, match="unseen_evidence"):
        generate({"summary": {"text": "补充对照", "refs": "e1,e999"}}, supplement=True)


@pytest.mark.parametrize("count", [6, 9])
def test_extra_findings_preserve_all_references_and_check_the_tail(count):
    points = [{"text": f"对照试验 {i}", "refs": ["e1"]} for i in range(count)]
    points[-1]["refs"] = ["e2"]
    result = generate(overview(findings=points))
    assert len(result["findings"]) == count
    assert result["findings"][-1]["refs"] != result["summary"]["refs"]
    points[-1]["refs"].append("e999")
    with pytest.raises(Problem, match="unseen_evidence"):
        generate(overview(findings=points))


@pytest.mark.parametrize(
    ("changes", "error"),
    [
        (dict(summary="无依据"), "invalid_card"),
        (dict(summary={"text": "无依据", "refs": []}), "invalid_card"),
        (dict(findings=["无依据"]), "invalid_card"),
        (dict(methods={"text": "无依据"}), "invalid_card"),
        (dict(limits={"text": "无依据", "refs": None}), "invalid_card"),
        (dict(limits=[{"text": "长" * 221, "refs": "e1"}]), "invalid_card"),
        (dict(unrequested="private reply"), "invalid_card"),
        (dict(keywords=None), "invalid_card"),
        (dict(summary={"text": "伪造", "refs": "e1, e999"}), "unseen_evidence"),
        (dict(specific="伪造？ [e1,e999]"), "unseen_evidence"),
        (dict(transferable=[{"text": "伪造", "refs": "forged"}]), "unseen_evidence"),
        (dict(transferable="伪造？ [e999] [e1]"), "invalid_card"),
        (dict(specific="伪造e999？ [e1]"), "invalid_card"),
    ],
)
def test_bad_claims_fail_closed_without_a_second_call(changes, error):
    with pytest.raises(Problem) as failure:
        generate(overview(**changes))
    assert str(failure.value) == error
