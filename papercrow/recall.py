"""Search a local snapshot, independent of cards and reading history."""

import json
import random
import re
import sqlite3
import unicodedata
from collections import defaultdict
from contextlib import closing
from html import unescape
from itertools import islice
from urllib.parse import unquote

from .desk import range_error
from .index import card_kind, path_for
from .intent import concepts, matches, norm, relevance, terms
from .lexicon import ANGLES, CONCEPTS
from .locate import action_score, sentences
from .reader import compact
from .source import Problem

TEXT_LIMIT = 320


def rotation(papers, seed):
    """Visit direct collections round-robin, new shelves first. One parent, one draw."""
    rng = random.Random(seed)
    known = {g for p in papers if p["card"] for g in json.loads(p["groups"])}
    buckets = defaultdict(list)
    for p in papers:
        for group in json.loads(p["groups"]) or [None]:
            buckets[group].append(p)
    order = list(buckets)
    rng.shuffle(order)
    order.sort(key=lambda g: g in known)
    for bucket in buckets.values():
        rng.shuffle(bucket)
    seen = set()
    while order:
        keep = []
        for g in order:
            bucket = buckets[g]
            while bucket and bucket[-1]["parent"] in seen:
                bucket.pop()
            if bucket:
                paper = bucket.pop()
                seen.add(paper["parent"])
                yield paper
                keep.append(g)
        order = keep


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


def plain_title(text):
    return unescape(re.sub(r"(?i)</?(?:sub|sup|i|b|em|strong)>", "", text))


def title_key(text):
    return norm(plain_title(text))


def bibliography(db, nest, library, weights):
    """One snapshot row per parent. Older snapshots may lack some metadata tables."""
    papers = {p["parent"]: dict(p) for p in db.execute("SELECT * FROM papers ORDER BY parent")}
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master")}
    for table in ("metadata", "shelf_info", "publications"):
        if table in tables:
            for row in db.execute(f"SELECT * FROM {table}"):
                if row["parent"] in papers:
                    papers[row["parent"]].update(row)
    hints = defaultdict(list)
    with closing(nest.connect()) as cards:
        for key, raw in cards.execute("SELECT parent,payload FROM cards WHERE library=?", (library,)):
            if key not in papers or not papers[key]["card"]:
                continue
            card = json.loads(raw)
            papers[key].setdefault("kind", card_kind(card.get("model")))
            if not weights or not papers[key]["kind"]:
                continue
            if any(relevance(norm(" ".join(group)), weights) >= 5 for group in card.get("keywords", [])):
                hints[key].append("card")
            for name in ["specific", "transferable"]:
                if card.get(name) and relevance(norm(card[name]["text"]), weights) >= 5:
                    hints[key].append(name)
    return papers, hints


def metadata_hits(papers, query, weights, hints):
    """Search every bibliography record independently of the full-text candidate window."""
    doi = doi_key(query)
    phrase = title_key(query)
    for key, p in papers.items():
        if doi:
            if doi_key(p.get("doi") or "") == doi:
                yield float("inf"), key, None, "doi", "", ""
            continue
        title = title_key(p["title"])
        if phrase and title == phrase:
            yield float("inf"), key, None, "title", "", ""
            continue
        score, field = relevance(title, weights), "title"
        for name in ("abstract", "authors", "tags", "imported", "folders", "published", "keywords"):
            raw = p.get(name)
            if not raw or raw == "[]":
                continue
            value = norm(raw)
            points = relevance(value, weights)
            # Short names such as Li and Wu are omitted by the default term tokenizer.
            if not points and len(phrase) >= 2 and matches(phrase, value):
                points = 10
            if points:
                hints[key].append(name)
                if points > score:
                    score, field = points, name
        if score:
            cue = p["abstract"] if field == "abstract" else ""
            yield score * 0.65, key, None, "title" if field == "title" else "metadata_only", field, cue
        elif hints.get(key):
            yield 0, key, None, "metadata_only", "", ""


def lookup(db, weights, role_filter, query, hints, coverage, *, passage=False):
    # Quote every term. No user-supplied FTS expression, column selector or SQL.
    words = [
        w
        for w in sorted(weights, key=lambda x: (-weights[x], x))
        if re.fullmatch(r"[a-z0-9 ]+|[\u4e00-\u9fff]{2,}", w)
    ]
    if not words:
        return
    expr = " OR ".join('"' + w + '"' for w in words[:48])
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='vocabulary'").fetchone():
        counts = dict(
            db.execute(
                "SELECT term,doc FROM vocabulary WHERE term IN ("
                + ",".join("?" * len(words[:48]))
                + ")",
                words[:48],
            )
        )
        weights = {k: v / (1 + counts.get(k, 0) / 2500) for k, v in weights.items()}
    found = db.execute(
        """SELECT parent,eid,role,place,raw FROM blocks
        WHERE blocks MATCH ? AND eid IS NOT NULL AND (? IS NULL OR role=?) ORDER BY rank LIMIT ?""",
        (expr, role_filter, role_filter, TEXT_LIMIT + 1),
    )
    for i, (parent, eid, role, place, raw) in enumerate(found):
        if i == TEXT_LIMIT:
            coverage["text_block_limit"] = TEXT_LIMIT
            break
        if re.search(r"^(references|bibliography|参考文献)\b", place, re.I) or re.match(
            r"^\s*(?:\[\d+\]|\d+\.)\s+[A-Z][\w-]+,", raw
        ):
            continue
        chunks = [
            s
            for s in sentences(raw)
            if not re.match(r"^\[?\d+[\].]\s", s)
            and not re.match(r"^(?:\[\d+\]\s*)?[\w-]+,\s+[A-Z]\.", s)
        ]
        if not chunks:
            continue

        def score(s):
            literal = relevance(norm(s), weights)
            return literal + action_score(query, s) if literal else 0

        cue = max(chunks, key=score)
        value = score(cue)
        if value <= 0:
            continue
        if hints and hints.get(parent):
            value += min(4, len(hints[parent]) * 2)
        yield value, parent, eid, role, place, raw if passage else cue


def excerpt(cue, weights, size=165):
    cue = " ".join(cue.split())
    if len(cue) <= size:
        return cue
    # These KWICs are recognition cues only. Open read before interpreting them.
    windows = [*range(0, len(cue) - size, 40), len(cue) - size]
    i = max(windows, key=lambda i: relevance(norm(cue[i : i + size]), weights))
    return ("…" if i else "") + cue[i : i + size] + ("…" if i + size < len(cue) else "")


def evidence_type(text):
    if re.search(r"previous (?:work|studies)|et al\.|recent studies|review|据报道|等人", text, re.I):
        return "secondary_possible"
    if re.search(r"simulat|model(?:led|ed)|theoretical|计算|模拟", text, re.I):
        return "model_possible"
    return "verify_in_context"


def candidates(db, papers, words, role, query, hints, challenge, coverage):
    ranked = []
    if not role and not challenge:
        ranked.extend(metadata_hits(papers, query, words, hints))
    ranked.extend(lookup(db, words, role, query, hints, coverage))
    # Parent keys give equal-scoring records a stable order across offset requests.
    yield from sorted(ranked, key=lambda hit: (-hit[0], hit[1], not hit[2]))


def search(
    db, papers, query, associate, weights, role, angles, hints, challenge, coverage, *, preview=True
):
    routes = [("原词与近义词", weights, "核对研究对象与实验条件")]
    if associate and angles:
        for angle, keys in angles.items():
            routes.append((angle, terms(angle, CONCEPTS, keys), "类比线索，核对对象、尺度和测量方法"))
    elif associate and not challenge:
        active = {group[0] for group in concepts(query, CONCEPTS)}
        for triggers, angles in ANGLES:
            if active.intersection(triggers):
                routes.extend((name, {w: 10 for w in keys}, limit) for name, keys, limit in angles)
    seen = set()
    streams = []
    for i, (name, words, limit) in enumerate(routes):
        sources = hints if not i else defaultdict(list)
        stream = candidates(
            db, papers, words, role, query if not i else "", sources, challenge, coverage
        )
        streams.append((name, words, limit, stream, sources))
    while streams:
        remaining = []
        for name, words, limit, stream, sources in streams:
            for _, key, eid, role, place, cue in stream:
                if key in seen:
                    continue
                if challenge and seen:
                    # A negative alone is insufficient. Require an explicit comparison or control.
                    if (
                        evidence_type(cue) == "secondary_possible"
                        or not re.search(
                            r"\b(?:compared (?:to|with)|whereas|unlike|in contrast|no significant (?:influence|effect|difference)|control (?:group|sample)|at (?:fixed|constant))\b|对照组|相比|无显著",
                            cue,
                            re.I,
                        )
                        or not re.search(
                            r"\d|effect|influence|difference|increase|decrease|lower|higher|显著",
                            cue,
                            re.I,
                        )
                    ):
                        continue
                seen.add(key)
                remaining.append((name, words, limit, stream, sources))
                if not preview:
                    # Keep the exact ranking without formatting paragraph excerpts for a title list.
                    yield dict(parent=key)
                    break
                item = dict(parent=key, title=excerpt(papers[key]["title"], words, 92), role=role)
                if eid:
                    item.update(id=eid, at=place[:65], cue=excerpt(cue, words))
                elif cue:
                    item["abstract"] = excerpt(cue, words)
                if associate:
                    item.update(
                        via="待核对照" if challenge and len(seen) > 1 else name,
                        check=limit,
                        basis=evidence_type(cue) if eid else "metadata_only",
                    )
                if sources.get(key):
                    item["hints"] = sources[key]
                yield item
                break
        streams = remaining


def scan_progress(nest, library):
    folder = getattr(nest.source, "folder", None)
    if library != "users/0" or folder is None:
        return None
    try:
        scan = json.loads((folder.parent / "scan.json").read_text("utf8"))
        return {name: scan[name] for name in ("done", "total", "complete")}
    except (OSError, ValueError, KeyError, TypeError):
        return None


def year_of(p):
    match = re.search(r"(?<!\d)\d{4}(?!\d)", str(p["published"]))
    return match[0] if match else None


def describe(p):
    files = json.loads(p["files"])
    pdf = "unknown" if files else "none"
    if p.get("attachments"):
        entries = json.loads(p["attachments"])
        if entries:
            pdf = "local" if any(f["local"] for f in entries.values()) else "unavailable"
    kind = p.get("kind", "")
    info = dict(pdf=pdf, readable="ready" in files.values(), card=bool(kind), card_kind=kind)
    if p.get("doi"):
        info["doi"] = p["doi"]
    if year := year_of(p):
        info["year"] = year
    return info


def bibliographic_row(p, detail):
    title = " ".join(plain_title(p["title"]).split())
    row = dict(parent=p["parent"], title=title)
    if year := year_of(p):
        row["year"] = year
    if detail == "titles":
        if len(title) > 48:
            row["title"] = title[:47].rstrip() + "…"
        return row
    authors = json.loads(p.get("authors") or "[]")
    if authors:
        row["authors"] = authors[:3]
        if len(authors) > 3:
            row["author_count"] = len(authors)
    for field in ("journal", "doi"):
        if p.get(field):
            row[field] = p[field]
    return row


def page(stamp, coverage, rows, limit, budget, offset, challenge):
    """Budget the complete wire response, including the real continuation fields."""
    count = min(limit, len(rows))
    retry = None
    while True:
        out = dict(snapshot_unchecked=stamp, coverage=coverage, items=rows[:count], next=None)
        if count < len(rows):
            out["stop"] = "limit" if count == limit else "budget"
            if challenge:
                # The paired control cannot be continued with an offset.
                out["retry_with"] = retry
            else:
                out["next"] = offset + count
                out["retry_with"] = dict(offset=out["next"])
        elif coverage.get("text_block_limit"):
            out.update(
                stop="text_block_limit",
                hint="全文候选已达上限。请换用更具体的检索词，从 offset=0 重查。",
            )
        size = len(compact(out))
        if size <= budget:
            return out
        if not challenge or retry is None:
            retry = dict(budget=size) if size <= 12000 else dict(detail="titles", budget=1900)
        if count <= 1:
            return dict(status="error", error="needs_budget", parameter="budget", retry_with=retry)
        count -= 1


def invalid(parameter, reason, **retry):
    result = dict(status="error", error="invalid_" + parameter, parameter=parameter, reason=reason)
    if retry:
        result["retry_with"] = retry
    return result


def recall(
    nest,
    query="",
    library="users/0",
    mode="recall",
    limit=4,
    budget=1900,
    seed=0,
    offset=0,
    keywords=(),
    role=None,
    angles=None,
    challenge=False,
    detail="preview",
):
    bounds = (
        range_error("limit", limit, 1, 30)
        or range_error("budget", budget, 300, 12000)
        or range_error("offset", offset, 0)
    )
    if bounds:
        return bounds
    if detail not in ("preview", "titles", "citation"):
        return invalid("detail", "请选择 preview、titles 或 citation。", detail="preview")
    if mode not in ("recall", "associate", "discover"):
        return invalid("mode", "请选择 recall、associate 或 discover。")
    if len(query) > 600:
        return invalid("query", "查询最长 600 字符。")
    if mode == "discover":
        if query.strip():
            return invalid("mode", "带查询词请用 recall 或 associate。", mode="recall")
        if keywords or role:
            return invalid("mode", "discover 不接受 keywords 或 role。", keywords=None, role=None)
    elif not query.strip():
        return invalid("query", "请提供查询词，随机浏览可用 mode=discover。")
    if role not in (
        None,
        "candidate",
        "supplement",
        "translation",
        "duplicate",
        "alternate",
        "main",
        "preprint",
    ):
        return invalid(
            "role", "可选 main、supplement、candidate、translation、duplicate、alternate、preprint。"
        )
    if (angles or challenge) and mode != "associate":
        return invalid("mode", "angles 和 challenge 仅用于 associate。", mode="associate")
    if challenge:
        limit = 2
        if offset or angles:
            return invalid(
                "challenge", "对照检索仅返回一组，不能指定 offset 或 angles。", offset=0, angles=None
            )
    if angles and (
        len(angles) > 6
        or any(
            not name.strip()
            or len(name) > 60
            or not words
            or len(words) > 8
            or any(not norm(word) or len(word) > 80 for word in words)
            for name, words in angles.items()
        )
    ):
        return invalid(
            "angles", "至多 6 个方向，方向名 1–60 字符，每个方向 1–8 个关键词，每词 1–80 字符。"
        )
    try:
        weights = terms(query, CONCEPTS, keywords)
    except Problem as exc:
        if str(exc) != "invalid_keywords":
            raise
        return invalid("keywords", "至多 8 个关键词，每词 1–80 字符。")
    if doi := doi_key(query):
        # A DOI is a single identifier. Its component numbers alone are not matches.
        weights = {norm(doi): 10}
    path = path_for(nest, library)
    scan = scan_progress(nest, library)

    def empty():
        if scan:
            coverage = dict(metadata=0, fulltext=0, scan=scan)
            return dict(snapshot_unchecked=None, coverage=coverage, items=[], next=None)
        raise Problem("index_required")

    if not path.is_file():
        return empty()
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        db.row_factory = sqlite3.Row
        # During the very first transaction, SQLite may exist before its first snapshot.
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='snapshot'").fetchone():
            return empty()
        snapshot = db.execute("SELECT created,adapter FROM snapshot").fetchone()
        if not snapshot:
            return empty()
        stamp, adapter = snapshot
        if adapter and not nest.plugin:
            raise Problem("adapter_disabled")
        papers, hints = bibliography(db, nest, library, weights)
        coverage = dict(
            metadata=len(papers),
            fulltext=sum("ready" in json.loads(p["files"]).values() for p in papers.values()),
        )
        if role:
            coverage["role_fulltext"] = db.execute(
                "SELECT COUNT(DISTINCT parent) FROM blocks WHERE eid IS NOT NULL AND role=?", (role,)
            ).fetchone()[0]
        if scan:
            # Publication may lead the SQLite writer by a batch.
            coverage["scan"] = dict(scan, complete=scan["complete"] and len(papers) == scan["total"])
        if mode == "recall" and detail != "preview" and not role and query.strip() in papers:
            # Follow an exact key returned by titles without replaying an earlier ranking.
            rows = iter([dict(parent=query.strip())])
        elif mode == "discover":
            rows = (
                dict(parent=p["parent"], title=p["title"][:150]) for p in rotation(papers.values(), seed)
            )
        else:
            rows = search(
                db,
                papers,
                query,
                mode == "associate",
                weights,
                role,
                angles,
                hints,
                challenge,
                coverage,
                preview=detail == "preview",
            )
        # Search can hit the text candidate cap on any association route. Read one
        # extra parent before sizing the response so we know whether a next page exists.
        start = min(offset, len(papers))
        batch = list(islice(rows, start, start + limit + (0 if challenge else 1)))
        for i, row in enumerate(batch):
            paper = papers[row["parent"]]
            if detail == "preview":
                row.update(describe(paper))
            else:
                batch[i] = bibliographic_row(paper, detail)
        return page(stamp, coverage, batch, limit, budget, offset, challenge)
