"""Search a local snapshot, independent of cards and reading history."""

import json
import random
import re
import sqlite3
from collections import defaultdict
from contextlib import closing

from .index import path_for
from .intent import concepts, norm, relevance, terms
from .lexicon import ANGLES, CONCEPTS
from .locate import action_score, sentences
from .reader import compact
from .source import Problem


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


def clues(db, nest, library, weights):
    """Source-labelled routing hints, not synonyms and not quotations."""
    hints = defaultdict(list)
    exists = db.execute("SELECT 1 FROM sqlite_master WHERE name='metadata'").fetchone()
    if exists:
        for row in db.execute("SELECT parent,tags,imported,keywords FROM metadata"):
            for field in ("tags", "imported", "keywords"):
                if relevance(norm(row[field]), weights) >= 5:
                    hints[row["parent"]].append(field)
    with closing(nest.connect()) as cards:
        for key, raw in cards.execute("SELECT parent,payload FROM cards WHERE library=?", (library,)):
            card = json.loads(raw)
            if any(relevance(norm(" ".join(group)), weights) >= 5 for group in card["keywords"]):
                hints[key].append("card")
            for name in ["specific", "transferable"]:
                if card.get(name) and relevance(norm(card[name]["text"]), weights) >= 5:
                    hints[key].append(name)
    return hints


def lookup(db, weights, role_filter, query="", hints=None):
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
        WHERE blocks MATCH ? AND (? IS NULL OR role=?) ORDER BY rank LIMIT 320""",
        (expr, role_filter, role_filter),
    )
    ranked = []
    for parent, eid, role, place, raw in found:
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
        # Prefer evidence over a matching title, de-duplicate at the parent level.
        if not eid:
            value *= 0.65
        ranked.append((value, parent, eid, role, place, cue))
    yield from sorted(ranked, key=lambda r: -r[0])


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


def search(db, papers, query, associate, keywords, role, angles, hints, challenge):
    weights = terms(query, CONCEPTS, keywords)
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
    streams = [
        (name, words, limit, lookup(db, words, role, query if not i else "", hints if not i else None))
        for i, (name, words, limit) in enumerate(routes)
    ]
    while streams:
        remaining = []
        for name, words, limit, stream in streams:
            for _, key, eid, role, place, cue in stream:
                if key in seen or (associate and not eid):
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
                item = dict(parent=key, title=excerpt(papers[key]["title"], words, 92), role=role)
                if eid:
                    item.update(id=eid, at=place[:65], cue=excerpt(cue, words))
                if associate:
                    item.update(
                        via="待核对照" if challenge and len(seen) > 1 else name,
                        check=limit,
                        basis=evidence_type(cue),
                    )
                if hints.get(key):
                    item["hints"] = hints[key]
                yield item
                remaining.append((name, words, limit, stream))
                break
        streams = remaining
    if not associate and not role:
        for key in hints:
            if key in papers and key not in seen:
                yield dict(
                    parent=key, title=papers[key]["title"][:92], role="metadata_only", hints=hints[key]
                )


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
):
    if challenge:
        limit = 2
        if offset or angles:
            raise Problem("invalid_angles")
    if ((angles or challenge) and mode != "associate") or (
        angles
        and (
            len(angles) > 6
            or any(
                not name.strip() or len(name) > 60 or not words or len(words) > 8
                for name, words in angles.items()
            )
        )
    ):
        raise Problem("invalid_angles")
    if (
        mode not in ("recall", "associate", "discover")
        or not 1 <= limit <= 30
        or offset < 0
        or not 300 <= budget <= 12000
        or len(query) > 600
        or (mode == "discover") == bool(query.strip())
        or role
        not in (
            None,
            "candidate",
            "supplement",
            "translation",
            "duplicate",
            "alternate",
            "main",
            "preprint",
        )
        or (mode == "discover" and (keywords or role))
    ):
        raise Problem("invalid_request")
    path = path_for(nest, library)
    if not path.is_file():
        raise Problem("index_required")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        stamp, adapter = db.execute("SELECT created,adapter FROM snapshot").fetchone()
        if adapter and not nest.plugin:
            raise Problem("adapter_disabled")
        papers = {p["parent"]: p for p in db.execute("SELECT * FROM papers ORDER BY parent")}
        out = dict(snapshot_unchecked=stamp, items=[], next=None)
        if mode == "discover":
            rows = (
                dict(
                    parent=p["parent"],
                    title=p["title"][:150],
                    card=bool(p["card"]),
                    readable="ready" in json.loads(p["files"]).values(),
                )
                for p in rotation(papers.values(), seed)
            )
        else:
            hints = clues(db, nest, library, terms(query, CONCEPTS, keywords))
            rows = search(
                db, papers, query, mode == "associate", keywords, role, angles, hints, challenge
            )
        for i, row in enumerate(rows):
            if i < offset:
                continue
            if (
                len(out["items"]) >= limit
                or len(compact(dict(out, items=[*out["items"], row], next=i + 1))) > budget
            ):
                out["next"] = i
                if i == offset:
                    raise Problem("needs_budget")
                break
            out["items"].append(row)
        if challenge:
            out["next"] = None
        return out
