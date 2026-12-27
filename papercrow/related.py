"""Local reading aids. A match is a reason to open a passage, never a claim of equivalence."""

import re
import unicodedata
from collections import Counter, defaultdict

from .captions import mentions
from .desk import MAX_READ, bundle
from .evidence import REFERENCE_ENTRY, Document
from .intent import REFERENCES
from .reader import compact
from .source import Problem

# Use names, numbers and links in the source, without inferring the experimental group.
ALIAS = re.compile(
    r"\b(?:denoted|designated|abbreviated|referred to|labelled|labeled|named|hereafter)\b|记为|简称|命名",
    re.I,
)
DEFINITION = re.compile(
    r"\b(?:pristine|baseline|control sample|reference sample|mass ratio|weight ratio)\b|"
    r"(?<![\d./])\d+(?:\.\d+)?\s*([:/])\s*\d+(?:\.\d+)?\s*\1\s*\d+(?![\d/])|对照组|质量比|配比",
    re.I,
)
CONDITION = re.compile(
    r"\d\s*(?:°\s*C|[kMG]?Pa\b|K\b|%?\s*RH\b|[mk]?Hz\b|ms\b|[umμ]?m\b|mA\b|"
    r"m[gG]\s*(?:/|\s)cm|兆帕|摄氏度)|room temperature|室温|相对湿度",
    re.I,
)
METHOD = re.compile(
    r"\b(?:under|applied|measured|performed|maintained|tested|prepared|using|conducted|"
    r"pressure|temperature|humidity|compression|mixture|mixed)\b|施加|制备|测定|测试|混合",
    re.I,
)
WORDS = re.compile(r"[A-Za-z][a-zA-Z0-9]{2,}|[\u4e00-\u9fff]{2}")
STOP = set(
    "and are has have was were this that the for with from its these those which their into between using also can shown fig figure table supplementary results sample obtained under".split()
)


def words(text):
    return {s.lower() for s in WORDS.findall(unicodedata.normalize("NFKC", text))} - STOP


def material(doc, block, library, parent, *, anchor=False):
    row = dict(block.material(), attachment=doc.item.key, role=doc.item.role)
    if page := re.fullmatch(r"PDF ([1-9]\d*)", block.heading):
        row["page"] = int(page[1])
    if block.name or (anchor and "page" in row and doc.item.pdf):
        call = dict(parent=parent, attachment=doc.item.key)
        if block.name:
            call["at"] = block.name
        else:
            call["page"] = row["page"]
        if library != "users/0":
            call["library"] = library
        if re.fullmatch(r"[0-9a-f]{64}", doc.item.stamp):
            call["version"] = doc.item.stamp
        row["figure"] = call
    if not block.name and (cited := mentions(block.text)):
        row["mentions"] = cited[:10]
    return row


def fragments(doc, block):
    """Only follow apparent sentence breaks, never across a page or a new label."""
    for i in (block.number - 2, block.number - 1):
        if not 0 <= i < len(doc.blocks) - 1:
            continue
        left, right = doc.blocks[i : i + 2]
        if left.section != right.section or left.name or right.name:
            continue
        if not re.search(r"[.!?。！？]\s*$", left.text) and re.match(r"^[a-z0-9,.(%°μ]", right.text):
            yield right if left is block else left


def candidates(docs, anchors, spans):
    terms = set()
    targets = defaultdict(set)
    positions = defaultdict(list)
    neighbors = set()
    for doc, block in anchors:
        positions[doc.item.key].append(block.number)
        terms.update(words(block.text))
        refs = set(mentions(block.text))
        for other in fragments(doc, block):
            neighbors.add(other.eid)
            # Avoid borrowing a figure number from the start of a long preceding paragraph.
            tail = other.text[-90:] if other.number < block.number else other.text[:90]
            refs.update(mentions(tail))
        for tag in refs:
            targets[tag].add(doc.item.key)
    counts = Counter()
    rows = []
    for doc in docs.values():
        if doc.item.role not in ("main", "supplement"):
            continue
        for b in doc.blocks:
            if (
                REFERENCES.match(b.heading)
                or REFERENCE_ENTRY.match(b.text)
                or "Downloaded from https:" in b.text
            ):
                continue
            overlap = words(b.text) & terms
            counts.update(overlap)
            rows.append((doc, b, overlap))

    ranked = defaultdict(list)
    for doc, b, overlap in rows:
        key = doc.item.key
        distance = min((abs(b.number - p) for p in positions[key]), default=1000)
        score = sum(1 / counts[t] ** 0.5 for t in sorted(overlap)) + 1 / (1 + distance)
        tag = b.name.rstrip("abcdefghijklmnopqrstuvwxyz")
        # Never equate Fig 1 in a different file. Allow explicit supplementary links.
        linked = tag in targets and (
            key in targets[tag] or (" S" in tag and doc.item.role == "supplement")
        )
        if linked:
            ranked["caption"].append((score, doc, b))
            # Keep split caption lines separately addressable. Do not relabel nearby prose.
            for after in doc.blocks[b.number : b.number + 3]:
                if (
                    after.name
                    or after.section != b.section
                    or not re.match(r"^[a-z0-9(%°μ]", after.text)
                ):
                    break
                ranked["near_caption"].append((score + bool(words(after.text) & terms), doc, after))
        if b.eid in spans or b.name:
            continue
        if b.eid in neighbors:
            ranked["neighbor"].append((score, doc, b))
        if not overlap and distance > 2:
            continue
        aliases = len(ALIAS.findall(b.text))
        if aliases or DEFINITION.search(b.text):
            ranked["definition"].append((score + 3 * min(2, aliases), doc, b))
        if CONDITION.search(b.text):
            ranked["condition"].append(
                (score + bool(METHOD.search(b.text)) + 6 * (distance == 1), doc, b)
            )
    # First offer different kinds of context before repeating one kind.
    seen = set(spans)
    for values in ranked.values():
        values.sort(key=lambda t: -t[0])
    for _ in range(2):
        for kind in ("caption", "near_caption", "neighbor", "definition", "condition"):
            for _, doc, b in ranked[kind]:
                if b.eid not in seen:
                    seen.add(b.eid)
                    yield kind, doc, b
                    break


def expand(desk, library, parent, items, docs, anchors, spans, budget, offset):
    """Validate the requested spans first. Optional siblings cannot invalidate the anchors."""
    info = dict(
        library=library,
        parent=parent,
        check="相关段落仅供核对。确认同一样品、对照和测试条件。图注、关键单位和上下标请看原图或 PDF 原页。",
    )
    catalog = getattr(desk.source, "source", None)
    if library == "users/0" and hasattr(catalog, "record"):
        record = catalog.record(parent)
        if record.get("doi"):
            info["doi"] = record["doi"][:256]
    ids = {b.eid for _, b in anchors}
    rows = []
    for doc, block in spans.values():
        anchor = block.eid in ids
        rows.append(dict(material(doc, block, library, parent, anchor=anchor), anchor=anchor))
    # Budget a continuation before filling the response, even if only the anchor fits.
    notice = dict(stop="budget", retry_with=dict(budget=MAX_READ))
    out = bundle(rows, budget, offset, info | notice)
    if "evidence" not in out or "offset" in out.get("retry_with", {}):
        return out
    del out["stop"], out["retry_with"]
    # Read only indexed main/SI siblings after validating the requested IDs. Never parse a
    # sibling or follow a translation/ambiguous attachment just to find more context.
    siblings = [i for i in items if i.key not in docs and i.role in ("main", "supplement")]
    pending = [i.key for i in siblings if i.state == "unselected"]
    others = {i.key: i for i in siblings}
    gaps = []
    for start in range(0, len(pending), 12):
        keys = pending[start : start + 12]
        try:
            others.update({i.key: i for i in desk.source.fetch(library, parent, keys) if i.key in keys})
        except Problem as exc:
            for key in keys:
                gaps.append(dict(attachment=key, reason=str(exc)))
                others.pop(key)
    for item in others.values():
        if item.key not in docs and item.role in ("main", "supplement"):
            try:
                docs[item.key] = Document(library, parent, item)
            except Problem as exc:
                gaps.append(dict(attachment=item.key, role=item.role, reason=str(exc)))
    extra = {}
    if gaps:
        extra["gaps"] = gaps
    rows = []
    for kind, doc, b in candidates(docs, anchors, spans):
        rows.append(dict(material(doc, b, library, parent), relation=kind))
    if rows:
        extra["related"] = rows
    if len(compact(out | extra)) <= budget:
        return out | extra
    # Reserve the truncation notice before choosing what to show.
    out.update(notice)
    if budget == MAX_READ:
        del out["retry_with"]
    if gaps:
        if len(compact(dict(out, gaps=gaps))) <= budget:
            out["gaps"] = gaps
        elif len(compact(dict(out, missing_attachments=len(gaps)))) <= budget:
            out["missing_attachments"] = len(gaps)
    for row in rows:
        extended = dict(out, related=out.get("related", []) + [row])
        if len(compact(extended)) <= budget:
            out = extended
    return out
