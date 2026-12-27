"""Task-specific retrieval policies. Domain vocabulary stays outside the scorer."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from functools import lru_cache
from urllib.parse import unquote

from .source import Problem


@dataclass(frozen=True)
class Policy:
    budget: int
    fraction: float
    radius: int
    emphasis: str
    instruction: str


POLICIES = {
    "explore": Policy(
        150,
        0.45,
        0,
        r"discussion|limitation|conclusion|control|对照|结论",
        "根据提问选择一条方法、跨领域联系、异常或值得重审的假设。给出原文触发点和适用边界。联想标 inference。",
    ),
    "understand": Policy(
        260,
        0.70,
        1,
        r"mechanism|discussion|results|because|attribute|explain|解释|机理",
        "还原作者的论证顺序，区分观察和解释，指出因果链中缺少直接测量的环节。",
    ),
    "extract": Policy(
        190,
        0.80,
        1,
        r"table|method|experimental|表|实验|参数",
        "按对象列原值、单位、发生阶段和条件。不要混淆不同实验状态，不作额外因果推断。",
    ),
    "verify": Policy(
        300,
        2 / 3,
        2,
        r"method|imaging|measur|in situ|operando|experiment|control|测量|原位",
        "先明确待核论断的对象和可推翻它的条件。核查方法、结果、混杂和反例。只报告与该论断相关的测量条件，未知则说明。若方法、数字和条件分散，须同时引用，不只引图注。",
    ),
}
ROUTES = (
    ("verify", r"足以|能否证明|证实|直接测|核[实证]|是否支持|反驳|prove|verify|demonstrate"),
    ("explore", r"启发|下一组|换作|灵感|思路|建议|对照怎么|借鉴|联想|反常|重审|explore|idea|brainstorm"),
    ("extract", r"多少|多大|多久|几[次圈克]|数值|参数|提取|how (?:much|many|long)|extract"),
)


def resolve(intent, question):
    if intent == "auto":
        return next((name for name, pat in ROUTES if re.search(pat, question, re.I)), "understand")
    if intent not in POLICIES:
        raise Problem("invalid_intent")
    return intent


def doi_key(text):
    """Normalize a DOI or resolver URL without dropping balanced suffix parentheses."""
    value = unicodedata.normalize("NFKC", text).strip()
    value = re.sub(r"(?i)^doi\s*:\s*", "", value)
    url = re.match(r"(?i)^(?:https?://)?(?:dx\.)?doi\.org/", value)
    if url:
        value = re.split(r"[?#]", value[url.end() :], maxsplit=1)[0]
    value = unquote(value).casefold().rstrip(".,;。")
    while value.endswith(")") and value.count(")") > value.count("("):
        value = value[:-1]
    return value if re.fullmatch(r"10\.\d{4,9}/\S+", value) else ""


def norm(text):
    return re.sub(r"[\W_]+", " ", unicodedata.normalize("NFKC", text).casefold()).strip()


@lru_cache(maxsize=4096)
def spelling(word):
    return norm(word)


def matches(word, text):
    if word.isascii():
        return re.search(r"(?<![a-z0-9])" + re.escape(word) + r"(?![a-z0-9])", text) is not None
    return word in text


def concepts(question, aliases):
    q = norm(question)
    for group in aliases:
        if any(spelling(t) and matches(spelling(t), q) for t in group):
            yield group


def terms(question, aliases, keywords=()):
    q = norm(question)
    literal = set(re.findall(r"[a-z0-9]{3,}", q))
    literal -= set("the and for are how what which were was with does this from that".split())
    literal.update(re.findall(r"(?<!\d)\d+(?: \d+)?(?!\d)", q))
    literal.update(re.findall(r"(?=([\u4e00-\u9fff]{2}))", q))
    # First alias is the canonical English term, then alternatives and units.
    expanded = {}
    focus = re.search(
        r"(?:哪(?:一)?[种个位类项段]|何种|(?:which|what)\s+)([^，。？！,?.!]{1,32})", question, re.I
    )
    for group in concepts(question, aliases):
        # Give the requested quantity priority over a method named as background.
        target = focus and any(norm(focus[1]).startswith(spelling(t)) for t in group if spelling(t))
        for i, t in enumerate(group):
            word = spelling(t)
            if word:
                expanded[word] = max(expanded.get(word, 0), (12 if i == 1 else 5) + (9 if target else 0))
    if len(keywords) > 8 or any(not norm(t) or len(t) > 80 for t in keywords):
        raise Problem("invalid_keywords")
    return {
        **{t: 10 if t.isascii() else 2 for t in literal},
        **expanded,
        **{norm(t): 20 for t in keywords},
    }


def relevance(text, weights):
    return sum(
        v
        for term, v in weights.items()
        if (matches(term, text) if len(term) < 4 or term[0].isdigit() else term in text)
    )


COUNTER = re.compile(
    r"\b(?:however|despite|whereas|unlike|cannot|failed|limitation|in contrast|uncertain|not)\b|然而|未能|局限|相反",
    re.I,
)


CONTROL = re.compile(
    r"\bas (?:an? )?(?:additional )?control\b|control (?:sample|group|experiment)|uncoated|对照组|对照样",
    re.I,
)
EXCEPTION = re.compile(
    r"\b(?:a few|minority|except for|exceptions?|in some cases|only when|restricted to)\b|仅在|少数|例外",
    re.I,
)
CHANGE_RESULT = re.compile(
    r"reduc\w* to|increas\w* to|decreas\w* to|times (?:higher|lower)|fold (?:higher|lower)|降至|增至",
    re.I,
)
REFERENCES = re.compile(r"^(references|bibliography|参考文献)\b", re.I)


def evidence_priority(ranked, weights):
    """Give an explicit control and a rare exception a chance before repetitive summaries."""
    pool = [b for b in ranked if not REFERENCES.search(b.heading) and relevance(norm(b.text), weights)]
    if not pool:
        return []
    ordered = [pool[0]]
    for pattern in (CONTROL, EXCEPTION, CHANGE_RESULT):
        hit = next((b for b in pool if pattern.search(b.text) and re.search(r"\d", b.text)), None)
        if hit:
            ordered.append(hit)
    # Preserve direct comparisons (sample labels, headers, units) in a small referenced table.
    for b in list(ordered):
        match = re.search(r"\bTable\s+(S?\d+)\b", b.text, re.I)
        if match:
            rows = [t for t in ranked if t.name == "Table " + match[1].upper() and len(t.text) <= 1400]
            if len(rows) == 1:
                ordered.append(rows[0])
                break
    return ordered


def block_limit(chars):
    # Scale the fragment guard along with the source budget for short PDF lines.
    return max(48, chars // 250)


def numeric_context(doc, ranked, question):
    """Prioritize requested measurements and adjoining conditions over repeated general terms."""
    numbers = list(dict.fromkeys(re.findall(r"(?<![\d.])(?:\d+\.\d+|\d{2,})(?![\d.])", question)))[:4]
    if not numbers:
        return []
    anchors = []
    context = []
    for value in numbers:
        pattern = re.compile(r"(?<![\d.])" + re.escape(value) + r"(?!\d|\.\d)")
        hits = [b for b in ranked if not REFERENCES.search(b.heading) and pattern.search(b.text)]
        if not hits:
            continue
        # Keep both the paper's summary and a test-specific occurrence where possible.
        hit = max(hits, key=lambda b: len(re.findall(r"\d+(?:\.\d+)?\s*(?:[a-zA-Zµμ°%])", b.text)))
        anchors.append(hit)
        for n in (hit.number - 2, hit.number):
            if 0 <= n < len(doc.blocks) and doc.blocks[n].heading == hit.heading:
                context.append(doc.blocks[n])
        context.extend(hits[:1])
    return anchors + context[:6]


def select(
    docs, question, limit, intent="understand", hints=(), aliases=(), *, focused=False, keywords=()
):
    from .lexicon import CONCEPTS

    direct = terms(question, CONCEPTS, keywords)
    weights = terms(question, (*CONCEPTS, *aliases), keywords) if aliases else direct
    policy = POLICIES[intent]

    def score(block, assisted):
        heading = norm(block.heading + " " + block.name)
        body = norm(block.text)
        words = weights if assisted else direct
        value = relevance(body, words) + 0.35 * relevance(heading, words)
        value += 2 * bool(re.search(policy.emphasis, heading + " " + body, re.I))
        value += (3 if intent == "extract" else 1) * bool(block.name)
        if intent == "extract" and re.search(r"\d\s*(?:[°%a-zμ]|兆|秒)", body):
            value += 1
        if assisted and block.eid in hints:
            value += 4
        return value

    queues = []
    seen_text = set()
    for doc in docs:
        if doc.item.text in seen_text:
            continue
        seen_text.add(doc.item.text)
        raw = sorted(doc.blocks, key=lambda b: -score(b, False))
        assisted = sorted(doc.blocks, key=lambda b: -score(b, True)) if hints or aliases else raw
        # Give every attachment an unassisted first choice. A counterexample
        # competes before additional card hints, including in supplements.
        priority = raw[:1]
        if focused and intent in ("verify", "extract", "understand"):
            priority = evidence_priority(raw, direct) or priority
            assisted = [b for b in assisted if not REFERENCES.search(b.heading)]
        if intent == "verify":
            priority += [b for b in raw if COUNTER.search(b.text) and relevance(norm(b.text), direct)][
                :1
            ]
        if focused and intent in ("verify", "extract"):
            priority = numeric_context(doc, raw, question) + priority
        queue = {b.eid: b for b in [*priority, *assisted]}
        queues.append(list(queue.values()))
    chosen = []
    maximum = block_limit(limit)
    # Round-robin across files, stable original order for ties.
    for row in range(max(map(len, queues))):
        for queue in queues:
            if len(chosen) >= maximum:
                return chosen
            if row < len(queue) and len(queue[row].text) <= limit:
                chosen.append(queue[row])
                limit -= len(queue[row].text)
    return chosen
