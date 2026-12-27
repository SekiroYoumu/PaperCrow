"""Compact, verbatim evidence. A miss describes this search only."""

import re

from .desk import range_error
from .evidence import IMAGE, REFERENCE_ENTRY, Document
from .intent import norm, relevance, terms
from .lexicon import CONCEPTS
from .reader import compact
from .source import Problem

END = re.compile(r"(?<=[。！？])|(?:(?<=[.!?])|(?<=[a-z]\.\d)|(?<=[a-z]\.\d\d))\s+(?=[A-Z0-9(\[])")
ABBR = re.compile(r"(?:\bFig|\bEq|\bRef|\bvs|et al|e\.g|i\.e|\b[A-Z])\.$")
CONTEXT = re.compile(
    r"^(?:this|these|they|it|its|their|that|such|the latter|respectively)\b|^(?:上述|此时|这|其)", re.I
)
NUMBER = re.compile(r"\d\s*(?:\\?%|[a-zA-Z°μµ]|兆|秒)")
PRESSURE = re.compile(r"\d+(?:\.\d+)?\s*(?:[kMG]?Pa|兆帕)", re.I)


def sentences(text):
    start = 0
    for split in END.finditer(text):
        part = text[start : split.start()].strip()
        # MinerU often emits a space-separated decimal inside TeX.
        if (
            not part
            or ABBR.search(part)
            or (
                part.endswith(".")
                and text[split.end() : split.end() + 1].isdigit()
                and re.search(r"\d\s*\.$", part)
            )
            or (
                part.endswith(".")
                and len(re.findall(r"(?<!\\)\$", part)) % 2
                and re.search(r"(?<!\\)\$", text[split.end() :])
            )
        ):
            continue
        yield part
        start = split.end()
    tail = text[start:].strip()
    if tail:
        yield tail


def html_rows(raw):
    """Project a simple HTML table only when the column mapping is unambiguous."""
    rows = list(re.finditer(r"<tr\b[^>]*>.*?</tr>", raw, re.I | re.S))
    if (
        len(rows) < 3
        or re.search(r"rowspan|<tfoot", raw, re.I)
        or len(re.findall("<table", raw, re.I)) != 1
        or "</table>" not in raw.lower()
    ):
        yield raw, raw
        return
    # Preserve the leading header rows, including any merged unit labels.
    head = 1
    while head < len(rows) and re.search(r"<th\b|colspan", rows[head].group(), re.I):
        head += 1
    body = rows[head:]
    if not body or any(re.search(r"colspan|<th\b", r.group(), re.I) for r in body):
        yield raw, raw
        return
    header = raw[: rows[head - 1].end()]
    footer = raw[rows[-1].end() :]
    for r in body:
        yield (
            header + "\n" + r.group() + "\n" + footer,
            re.sub(r"<[^>]+>", " ", r.group()),
        )


def fragments(doc, b):
    """(verbatim selection, text for ranking). Never clip to fit a budget."""
    raw = b.text.strip()
    before = b.number > 1 and doc.blocks[b.number - 2].end == b.start
    after = b.number < len(doc.blocks) and doc.blocks[b.number].start == b.end
    if "<table" in raw.lower() or "<tr" in raw.lower() or re.search(r"(?m)^\s*\|", raw):
        if before or after:
            return
        if "<table" in raw.lower():
            yield from html_rows(raw)
            return
        lines = raw.splitlines()
        rows = [i for i, line in enumerate(lines) if line.strip().startswith("|")]
        if len(rows) >= 3 and re.fullmatch(r"[\s|:\-]+", lines[rows[1]]):
            header = lines[: rows[1] + 1]
            notes = lines[rows[-1] + 1 :]
            for i in rows[2:]:
                yield "\n".join([*header, lines[i], *notes]), lines[i] + " " + lines[rows[0]]
        else:
            # Preserve spans, footnotes and multilevel headers as a unit.
            yield raw, raw
        return
    image = IMAGE.match(raw)
    if image:
        raw = raw[image.end() :].strip()
    bits = list(sentences(raw))
    cursor = 0
    starts = []
    for i, part in enumerate(bits):
        starts.append(raw.index(part, cursor))
        cursor = starts[-1] + len(part)
        if (before and i == 0) or (after and i == len(bits) - 1):
            continue
        start = i
        if i and (CONTEXT.match(part) or re.search(r"respectively|分别", part, re.I)):
            start -= 1
        if b.name and i == 1 and len(bits[0]) < 80:
            start = 0
        if before and not start:
            continue
        # Preserve exact separators and qualifiers between adjacent sentences.
        yield raw[starts[start] : cursor], part


ACTION = re.compile(
    r"\bre[- ]?press(?:ing|ed|uri[sz]\w*)|\breappl\w*|\breload\w*|(?:复|又|再(?:次)?|重新)加?压|再加载|压回",
    re.I,
)
COMPARE = re.compile(
    ACTION.pattern + r"|恢复|前后|再加|重新|变化|回升|降低|降下来|recover|before and after", re.I
)
CHANGE = re.compile(
    r"increas|decreas|reduc|recover|restor|higher|lower|larger|smaller|unchanged|declin|变化|增大|减小|升高|降低|恢复",
    re.I,
)
CAUTION = re.compile(
    r"however|although|uncertain|not possible|cannot|in contrast|nevertheless|overlap|仍然|无法|但是|然而",
    re.I,
)
RESISTANCE = re.compile(r"impedance|\bEIS\b|resistance|ohm|Ω|\\Omega|阻抗|电阻", re.I)


def action_score(query, part):
    if not COMPARE.search(query):
        return 0
    desired = bool(ACTION.search(query) or re.search("加回|重新加压", query))
    measurement = bool(RESISTANCE.search(query))
    action = desired and ACTION.search(part)
    quantity = measurement and RESISTANCE.search(part)
    score = (16 if action else 0) + (12 if quantity else 0)
    if action and quantity:
        score += 28
    if CHANGE.search(part) and (quantity or action):
        score += 14
    if measurement and not quantity:
        score -= 15
    if re.search(r"\b(?:mhz|khz|hz|mv)\b|amplitude|frequency range", part, re.I):
        score -= 24
    return score


def supporting(doc, anchor, query):
    """Pick independently addressable states in source order, not an adjacent window."""
    block = doc.resolve(anchor["id"])
    rows = []
    for b in doc.blocks[max(0, block.number - 4) : block.number + 1]:
        if b.section != block.section and not b.name:
            continue
        for part in sentences(b.text):
            if part in anchor["text"] or len(part) > 600:
                continue
            if RESISTANCE.search(query) and not (
                RESISTANCE.search(part) or CAUTION.search(part) or ACTION.search(part)
            ):
                continue
            rows.append((b, part))
    rules = [
        ("before", lambda s: CHANGE.search(s) and re.search(r"\d", s) and not ACTION.search(s)),
        ("initial", lambda s: re.search(r"\bfrom\b.{0,30}\d.{0,24}\bto\b|initially|初始", s, re.I)),
        ("condition", lambda s: ACTION.search(s) and re.search(r"P\s*a|压力", s)),
        (
            "limit",
            lambda s: CAUTION.search(s) and re.search(r"overlap|cannot|not possible|无法", s, re.I),
        ),
        ("qualification", lambda s: CAUTION.search(s) and CHANGE.search(s)),
    ]
    used = set()
    for kind, match in rules:
        for b, part in reversed(rows):
            if part not in used and match(part):
                used.add(part)
                yield kind, dict(id=b.eid, text=part)
                break


def candidates(docs, query, keywords=()):
    weights = terms(query, CONCEPTS, keywords)
    for doc in docs:
        for b in doc.blocks:
            if REFERENCE_ENTRY.match(b.text) or re.search(
                r"^(references|bibliography|参考文献)\b", b.heading, re.I
            ):
                continue
            if not relevance(norm(b.text), weights):
                continue
            for quote, part in fragments(doc, b):
                if REFERENCE_ENTRY.match(part):
                    continue
                score = relevance(norm(part), weights)
                if "<table" in quote.lower() and quote != part:
                    # A caption may name several variables; score the actual row first.
                    score += 0.25 * relevance(norm(quote), weights)
                if not score:
                    continue
                score += min(2, len(NUMBER.findall(part))) + action_score(query, part)
                if score <= 0:
                    continue
                if b.name.startswith("Table"):
                    score += 1
                if re.match(r"^(?:\[\d+\]|\d+\.\s+[A-Z][a-z]+,)", part):
                    score *= 0.2
                hit = dict(id=b.eid, role=doc.item.role, at=b.name or b.heading, text=quote)
                if quote != b.text and ("<table" in quote.lower() or re.search(r"(?m)^\s*\|", quote)):
                    pattern = r"(?i)<tr\b" if "<table" in quote.lower() else r"(?m)^[ \t]*\|"
                    omitted = len(re.findall(pattern, b.text)) - len(re.findall(pattern, quote))
                    if omitted > 0:
                        hit.update(omitted_rows=omitted, full_table="read(evidence_id=id)")
                yield score, hit


def locate(
    desk, library, parent, query, attachments=None, limit=1, budget=2000, keywords=(), detail="context"
):
    if detail not in ("brief", "context", "passage"):
        return dict(
            status="error",
            error="invalid_detail",
            parameter="detail",
            allowed=["brief", "context", "passage"],
            retry_with=dict(detail="context"),
        )
    if error := range_error("limit", limit, 1, 8) or range_error("budget", budget, 200, 6000):
        return error
    if not query.strip() or len(query) > 1200:
        return dict(status="error", error="invalid_query", parameter="query", min=1, max=1200)
    items = desk.originals(library, parent, attachments)
    if attachments and not set(attachments).issubset({i.key for i in items}):
        raise Problem("attachment_not_in_item")
    docs, missing = [], []
    for item in items:
        if attachments and item.key not in attachments:
            continue
        try:
            docs.append(Document(library, parent, item))
        except Problem as exc:
            missing.append(str(exc))
    if not docs:
        return dict(status="no_readable_material", gaps=sorted(set(missing)))
    unique = {}
    duplicates = {}
    for doc in docs:
        key = unique.setdefault(doc.item.text, doc).item.key
        if key != doc.item.key:
            duplicates.setdefault(key, []).append(doc.item.key)
    by_key = {d.item.key: d for d in unique.values()}
    ranked = sorted(candidates(unique.values(), query, keywords), key=lambda pair: -pair[0])
    out = dict(hits=[], more=False)
    if duplicates:
        out["duplicates"] = duplicates
    if missing:
        out["gaps"] = sorted(set(missing))
    seen = set()
    if limit == 1 and ranked and re.search("压力|堆压|pressure|MPa", query, re.I):
        first = set(PRESSURE.findall(ranked[0][1]["text"]))
        if first:
            for i, (_, hit) in enumerate(ranked[1:], 1):
                if set(PRESSURE.findall(hit["text"])) - first:
                    ranked.insert(1, ranked.pop(i))
                    limit = 2
                    break
    for _, hit in ranked:
        if detail == "passage":
            hit["text"] = by_key[hit["id"].split(".")[2]].resolve(hit["id"]).text
            hit.pop("omitted_rows", None)
            hit.pop("full_table", None)
        key = " ".join(hit["text"].split())
        if key in seen:
            continue
        seen.add(key)
        hits = out["hits"]
        if len(hits) >= limit:
            out["more"] = True
            break
        if len(compact(dict(out, hits=[*hits, hit]))) > budget:
            out["more"] = True
            # No silent substitution of a weaker, shorter sentence.
            out["status"] = "needs_budget"
            if not hits:
                out["read"] = dict(evidence_id=hit["id"])
            break
        hits.append(hit)
    if not ranked:
        out["status"] = "no_match_in_search"
    if out["hits"] and re.search("压力|堆压|pressure|MPa", query, re.I):
        top = set(PRESSURE.findall(out["hits"][0]["text"]))
        if top and any(set(PRESSURE.findall(h["text"])) - top for _, h in ranked[1:]):
            out["check"] = "multiple_pressures"
    if detail == "context" and out["hits"] and COMPARE.search(query):
        anchor = out["hits"][0]
        doc = by_key[anchor["id"].split(".")[2]]
        context = []
        for kind, extra in supporting(doc, anchor, query):
            if any(extra["id"] == item["id"] and extra["text"] in item["text"] for item in out["hits"]):
                continue
            candidate = dict(out, also=[*context, extra], omissions=True)
            if len(compact(candidate)) <= budget - 45:
                context.append(extra)
        if context:
            out.update(also=context, omissions=True)
        shown = [x["text"] for x in out["hits"] + context]
        if not any(
            re.search(r"\bfrom\b.*\bto\b", s, re.I)
            or (CHANGE.search(s) and re.search(r"\d", s) and not ACTION.search(s))
            for s in shown
        ):
            out["missing"] = "baseline_not_located"
        if (ACTION.search(query) or "加回" in query or "重新加压" in query) and not any(
            ACTION.search(s) and CHANGE.search(s) for s in shown
        ):
            out["missing"] = "post_action_not_located"
    if len(compact(out)) > budget:
        result = dict(status="needs_budget", hits=[], more=True)
        if ranked:
            result["read"] = dict(evidence_id=ranked[0][1]["id"])
        return result
    # A convenience call must never displace a hit or change what fits.
    for hit in out["hits"] + out.get("also", []):
        hit["read"] = dict(evidence_id=hit["id"])
        if len(compact(out)) > budget:
            del hit["read"]
            break
    return out
