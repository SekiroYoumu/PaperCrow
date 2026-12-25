"""Controlled replies for the synthetic intent exercise only."""

from .source import Problem

QUESTIONS = {
    "explore": "换作是你，下一组对照会怎么做？",
    "understand": "作者怎么从颗粒重排讲到循环性能的？",
    "extract": "两组各用多大压力？保压多久？",
    "verify": "这足以证明摩擦降低改善了循环中的接触吗？",
}


def sample_reply(question, materials):
    purpose = next((k for k, v in QUESTIONS.items() if question == v), None)
    if not purpose:
        raise Problem("mock_question_only")
    facts = []

    def add(text, kind, *phrases):
        ids = [next((m["id"] for m in materials if term in m["text"]), None) for term in phrases]
        if all(ids):
            facts.append(dict(text=text, kind=kind, evidence_ids=ids))

    table = "| 处理组 | 350 |"
    method = "Tomograms were collected"
    initial = "68% for treated"
    later = "after cycle 100"
    if purpose == "explore":
        add("表 S2 两组成型压力相差 100 MPa。", "observation", table)
        add("用同一成型压力比较两组，同时记录初始孔隙率。", "inference", table)
        answer = "先把成型压力固定下来。"
    elif purpose == "extract":
        add("成型阶段保压 60 s，对照组 250 MPa，处理组 350 MPa。", "observation", table)
        add("循环夹具堆压为 5 MPa。", "observation", "5 MPa.")
        answer = "成型与循环分开列。"
    elif purpose == "understand":
        add("作者把初始接触差异归于处理后颗粒更易重排。", "interpretation", method, initial)
        add("100 圈容量保持率为处理组 91%、对照组 83%。", "observation", "91% for treated")
        add("卸压后测量无法证明循环中持续保持接触。", "inference", later)
        answer = "重排是作者解释，接触和容量之间仍缺直接的过程证据。"
    else:
        add("压片后断层成像测得处理组 68%、对照组 52%。", "observation", method, initial)
        add("第 100 圈后卸压成像为 54% 和 47%，并非循环中原位测量。", "observation", later)
        add("两组成型压力不同，不能单独归因于摩擦。", "inference", table, initial)
        answer = "已读范围不足以证明摩擦降低改善了循环中的接触。"
    return dict(answer=answer if facts else "", findings=facts, lead=None)
