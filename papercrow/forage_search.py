"""Local-only candidate gathering. Never parse, render, or contact a provider here."""

import json
import re
import sqlite3
from collections import defaultdict
from contextlib import ExitStack, closing
from itertools import zip_longest

from . import figure_index
from .index import path_for
from .intent import concepts, matches, norm, relevance, terms
from .lexicon import CONCEPTS
from .locate import sentences
from .reader import anonymous
from .recall import TEXT_LIMIT, bibliography, doi_key, excerpt, lookup, metadata_hits, text_words
from .source import Problem

LIBRARY = "users/0"
FIGURES = re.compile(
    r"图|画法|绘制|构图|可视化|\b(?:figures?|figs?|plots?|charts?|heat\s*maps?|graphs?|tables?)\b", re.I
)
FIG_LIMIT = 400
SHORT = 20
# PDF extraction can leave several references in a single block with a page heading.
BIB_ENTRY = re.compile(
    r"(?:^|\s)(?:\(\d{1,4}\)|\[\d{1,4}\]|\d{1,4}\.)\s+"
    r"(?:[A-Z][\w'’-]+,\s+[A-Z]\.|[A-Z]\.\s+[A-Z][\w'’-]+[;,])"
)
# Short qualifiers can be the only distinction between two experiments.
PROBES = (
    ("低压", "low pressure", "low stack pressure", "低堆压", "低运行压力"),
    ("零下", "subzero", "below zero", "sub zero"),
    ("黏弹性", "viscoelasticity", "viscoelastic", "creep", "stress relaxation", "粘弹性"),
)


def search_terms(query):
    """Keep isotope and dimensional labels intact, including two-character labels."""
    weights = terms(query, CONCEPTS + PROBES)
    normalized = norm(query)
    labels = re.findall(r"\b\d+[a-z][a-z0-9]*\b", normalized, re.ASCII)
    for label in labels:
        weights[label] = 10
        number = re.match(r"\d+", label)[0]
        if not matches(number, normalized):
            weights.pop(number, None)
    return weights


def anchors(queries):
    # Recover methods buried in long model queries, and short phrases naming the phenomenon.
    # Probe whole words before adjacent pairs. Don't create a route for a bare number.
    methods = re.findall(r"\b[A-Z][A-Z0-9]{2,11}\b", " ".join(queries), re.ASCII)
    phrases = []
    for query in queries:
        words = norm(query).split()
        if len(words) <= 3:
            phrases.append(" ".join(words))
        phrases.extend(a + " " + b for a, b in zip(words, words[1:]) if len(a) > 1 and len(b) > 1)
    found = {norm(method): method for method in methods}
    for phrase in phrases:
        if re.fullmatch(r"[a-z0-9 ]{3,60}", phrase) and re.search("[a-z]", phrase):
            found.setdefault(phrase, phrase)
    return list(found.values())[:24]


def narrow_hits(db, queries, coverage):
    """Only promote short routes. Count papers, not repeated mentions within a paper."""
    for anchor in anchors(queries):
        word = norm(anchor)
        # A trailing superscript reference can turn the last word into e.g. 'junctions99'.
        literal = word.removesuffix("s") if " " in word and word.endswith("s") else word
        expr = f'"{literal}"*' if " " in word else f'"{literal}"'
        parents = db.execute(
            """SELECT DISTINCT parent FROM blocks WHERE blocks MATCH ? AND eid IS NOT NULL
               AND role IN ('main','supplement','candidate') LIMIT ?""",
            (expr, SHORT + 1),
        ).fetchall()
        if not 0 < len(parents) <= SHORT:
            continue
        pattern = re.compile(r"\b" + re.escape(literal) + r"s?\d*\b")
        best = {}
        for i, (parent, eid, role, place, raw) in enumerate(
            db.execute(
                """SELECT parent,eid,role,place,raw FROM blocks WHERE blocks MATCH ?
               AND eid IS NOT NULL AND role IN ('main','supplement','candidate')
               ORDER BY rank LIMIT ?""",
                (expr, TEXT_LIMIT + 1),
            )
        ):
            if i == TEXT_LIMIT:
                coverage["text_block_limit"] = TEXT_LIMIT
                break
            if BIB_ENTRY.search(raw) or re.search(r"^(references|bibliography|参考文献)\b", place, re.I):
                continue
            match = pattern.search(norm(raw))
            if not match:
                continue
            cue = centered(raw, match[0], 260)
            # Prefer a reported observation to a keyword list or heading.
            quality = (
                role != "candidate",
                bool(
                    re.search(
                        r"\b(observed|detected|measured|found|revealed|showed|compared|without)\b",
                        cue,
                        re.I,
                    )
                ),
                bool(re.search(r"\d\s*(?:[a-zA-Z%]|°)", cue)),
                len(cue) >= 100,
            )
            if parent not in best or quality > best[parent][0]:
                row = passage(parent, eid, role, place, cue)
                row["via"] = anchor
                best[parent] = quality, row
        if best:
            yield [r for _, r in sorted(best.values(), key=lambda pair: pair[0], reverse=True)]


def centered(raw, word, size):
    """Keep the anchor and some consequence, even when it falls at the end of a window."""
    text = " ".join(raw.split())
    if len(text) <= size:
        return text
    pos = norm(text).find(word)
    start = min(len(text) - size, max(0, pos - size // 3))
    end = start + size
    if word not in norm(text[start:end]):
        return excerpt(text, {word: 20}, size)
    return ("…" if start else "") + text[start:end] + ("…" if end < len(text) else "")


def passage(parent, eid, role, place, cue):
    row = dict(parent=parent, basis="text", id=eid, role=role, cue=cue)
    if not re.fullmatch(r"(?:Fig|Table) S?\d+[a-z]?", place):
        row["at"] = place[:65]
    return row


def interleave(*streams):
    for group in zip_longest(*streams):
        yield from (item for item in group if item)


def card_text(card):
    # Exclude user annotations, private notes, references and attachment names.
    for field in ("summary", "methods", "findings", "limits", "specific", "transferable"):
        entries = card.get(field, [])
        for entry in entries if isinstance(entries, list) else [entries]:
            if isinstance(entry, dict) and entry.get("text"):
                yield entry["text"]
    for group in card.get("keywords", []):
        yield " ".join(group)


def local_cards(nest, papers):
    with closing(nest.connect()) as db:
        for key, raw in db.execute("SELECT parent,payload FROM cards WHERE library=?", (LIBRARY,)):
            if key in papers and papers[key]["card"]:
                card = json.loads(raw)
                keywords = {" ".join(group) for group in card.get("keywords", [])}
                yield key, [(norm(line), line, line in keywords) for line in card_text(card)]


def paper_hits(db, papers, cards, query, weights, coverage, hints, normalize):
    titles, others = [], []
    for score, key, _, field, _, cue in metadata_hits(papers, query, weights, hints, normalize):
        if not score:
            continue
        direct = field in ("title", "doi") and (
            field == "doi" or matches(norm(query), norm(papers[key]["title"]))
        )
        row = dict(parent=key, basis="metadata")
        if cue:
            row["cue"] = excerpt(cue, weights)
        (titles if direct else others).append((score, row))

    # Card summaries are a separate route. A paper without a card can win in any other route.
    summaries = []
    for key, lines in cards.items():
        score, claim, cue = max(
            ((relevance(t, weights), not keyword, s) for t, s, keyword in lines), default=(0, False, "")
        )
        if score >= 5:
            row = dict(parent=key, basis="card", cue=excerpt(cue, weights))
            if not claim:
                row["keyword_only"] = True
            summaries.append((score, row))

    originals = []
    for score, key, eid, role, place, cue in lookup(
        db, weights, None, query, hints, coverage, passage=True
    ):
        if key not in papers or role not in ("main", "supplement", "candidate") or BIB_ENTRY.search(cue):
            continue
        originals.append((score, passage(key, eid, role, place, excerpt(cue, weights, 270))))

    def ordered(rows):
        return (r for _, r in sorted(rows, key=lambda item: -item[0]))

    # Preserve the top original snippets in the planning round, even on very broad topics.
    # On tied terms prefer an earlier detailed passage to a short late recap.
    originals.sort(
        key=lambda hit: (len(hit[1]["cue"]) < 80, int(hit[1]["id"].rsplit(".", 1)[1].split("-")[0]))
    )
    streams = [ordered(rows) for rows in (originals, others, summaries)]
    yield from ordered(titles)
    yield from interleave(*streams)


def figure_hits(db, weights, coverage):
    # Break ties before truncating, independently of the process hash seed.
    words = text_words(weights)[:36]
    if not words:
        return
    expr = " OR ".join(f'"{w}"' for w in words)
    rows = db.execute(
        """SELECT parent, eid, role, tag, caption, discussion FROM figure_index
        WHERE figure_index MATCH ? AND role IN ('main','supplement','candidate') ORDER BY rank LIMIT ?""",
        (expr, FIG_LIMIT + 1),
    )
    results = []
    for i, (parent, eid, role, tag, caption, refs) in enumerate(rows):
        if i == FIG_LIMIT:
            coverage["figure_candidate_limit"] = FIG_LIMIT
            break
        primary = relevance(norm(caption), weights)
        score, ref, text = max(
            ((relevance(norm(t), weights), k, t) for k, t in json.loads(refs)), default=(0, "", "")
        )
        if not (primary or score):
            continue
        row = dict(
            parent=parent,
            basis="caption",
            id=eid,
            role=role,
            at=tag,
            attachment=eid.split(".")[2],
            cue=excerpt(caption, weights, 160),
        )
        if score:
            row["discussion"] = dict(id=ref, cue=excerpt(text, weights, 155))
        results.append((primary + score, row))
    yield from (row for _, row in sorted(results, key=lambda pair: -pair[0]))


def unique(rows):
    best = {}
    priority = {"metadata": 0, "card": 1, "text": 2, "caption": 2}

    def quality(row):
        return priority[row["basis"]], not row.get("keyword_only"), row.get("role") != "candidate"

    for row in rows:
        key = (
            row["parent"],
            row.get("attachment"),
            row.get("at") if row["basis"] == "caption" else None,
        )
        # Keep the first rank, but prefer an actual passage to an indirect match.
        if key not in best or quality(row) > quality(best[key]):
            best[key] = row
    yield from best.values()


def title_probes(leads, queries):
    """Keep strong title matches from each probe visible even in a small model packet."""
    titles = [set(norm(row["title"]).split()) for row in leads]
    streams = []
    for query in queries:
        words = {w for w in norm(query).split() if len(w) >= 3 and not w.isdigit()}
        if not words:
            continue
        hits = []
        for i, title in enumerate(titles):
            overlap = sum(w in title or w + "s" in title for w in words)
            if overlap >= min(2, len(words)):
                hits.append((overlap, i))
        hits.sort(key=lambda pair: -pair[0])
        streams.append([leads[i] for _, i in hits[:2]])
    return list(unique([*leads[:5], *interleave(*streams), *leads[5:]]))


def combine(routes, focused):
    """Retain the original rank, but decide which passage to show before dropping duplicates."""
    first = {r["parent"]: r for r in routes[0] if r["basis"] == "text"}
    # Rank distinct methods ahead of incidental word pairs. Within each kind, the
    # smaller set is more informative. Use the other match as context if useful.
    focused = sorted(focused, key=lambda s: (not s[0]["via"].isupper(), len(s)))
    specific = defaultdict(list)
    for stream in focused:
        for row in stream:
            specific[row["parent"]].append(row)
    short = [s for s in routes[1:] if 0 < len(s) <= SHORT]
    methods = [s for s in focused if s[0]["via"].isupper()]
    phrases = [s for s in focused if not s[0]["via"].isupper()]
    merged = unique(
        [
            *routes[0][:5],
            *interleave(*methods),
            *interleave(*phrases),
            *interleave(*short),
            *interleave(*routes),
        ]
    )
    for row in merged:
        key = row["parent"]
        if row["basis"] != "text" or key not in specific:
            yield row
            continue
        choices = [r for r in specific[key] if r["role"] != "candidate"]
        if not choices:
            yield row
            continue
        hit = choices[0]
        for other in [*choices[1:], first.get(key, row)]:
            if (
                other["role"] == "candidate"
                or hit["id"] == other["id"]
                or (
                    hit.get("at")
                    and hit["at"] == other.get("at")
                    and hit["id"].rsplit(".", 1)[0] == other["id"].rsplit(".", 1)[0]
                )
                or len(other["cue"]) < 80
                or norm(hit["via"]) in norm(other["cue"])
                or norm(other["cue"]) == norm(hit["title"])
                or (other.get("via") and norm(other["via"]) in norm(hit["cue"]))
            ):
                continue
            extra = {k: other[k] for k in ("id", "role", "at") if k in other}
            extra["cue"] = centered(other["cue"], norm(other.get("via", "")), 175)
            hit = dict(hit, support=extra)
            break
        yield hit


OBSERVATION = re.compile(
    r"\b(?:measur\w+|observ\w+|detect\w+|found|showed|demonstrated|reached|exhibited|obtained|"
    r"retai\w+|recover\w+|increas\w+|decreas\w+|after|compared|cycles?|versus)\b|"
    r"测得|观察|检测|高于|低于|达到|保持|恢复|循环",
    re.I,
)
QUANTITY = re.compile(r"\d\s*(?:[%°◦℃μµ]|[a-zA-Z]{1,5}\b|小时|分钟|圈)")
MEASUREMENT = re.compile(r"\d\s*(?:%|[°◦]\s*C|℃|[kMG]?Pa|cycles?\b|[μnm]?A[h]?\b|[μm]?S\b|圈)")
BACKGROUND = re.compile(r"\bet al\.|\b(?:for instance|previous work|review)\b|\[\d+[–,\d -]*\]", re.I)


def add_observations(db, leads, queries, coverage):
    """Use one extra bounded FTS pass to find conditions and results in shortlisted papers."""
    candidates = {r["parent"]: r for r in leads[:90] if r.get("role") != "candidate"}
    if not candidates:
        return
    # Search exact probes, including qualifiers from the original question the planner missed.
    words = dict.fromkeys(w for group in concepts(queries[0], PROBES) for w in group if w.isascii())
    words.update(dict.fromkeys(norm(q) for q in queries[1:]))
    words.update(dict.fromkeys(anchors(queries[1:])))
    weights = {norm(w): 1 for w in words if re.fullmatch(r"[a-zA-Z0-9 ]{3,60}", w)}
    # A reported condition may appear only as a measurement with units.
    if "pressure" in " ".join(weights):
        weights.update(pressure=1, mpa=1)
    if not weights:
        return
    expr = " OR ".join(f'"{w}"' for w in weights)
    best = {}

    def quality(cue):
        value = relevance(norm(cue), weights)
        if not value:
            return 0
        count = min(2, len(QUANTITY.findall(cue)))
        measured = min(3, len(MEASUREMENT.findall(cue)))
        return (
            min(3, value)
            + count
            + 2 * measured
            + 3 * bool(OBSERVATION.search(cue))
            - 5 * bool(BACKGROUND.search(cue))
        )

    limit = 4 * TEXT_LIMIT
    rows = db.execute(
        f"""SELECT parent,eid,role,place,raw FROM blocks WHERE blocks MATCH ?
           AND eid IS NOT NULL AND role IN ('main','supplement')
           AND parent IN ({",".join("?" for _ in candidates)}) ORDER BY rank LIMIT ?""",
        (expr, *candidates, limit + 1),
    )
    for i, (key, eid, role, place, raw) in enumerate(rows):
        if i == limit:
            coverage["observation_block_limit"] = limit
            break
        if len(raw) < 60 or re.search(r"^(references|bibliography|参考文献)\b", place, re.I):
            continue
        if BIB_ENTRY.search(raw):
            continue
        # Adjacent sentences often report different cells. Keep the condition and
        # the outcome in one sentence, still addressable by the original block ID.
        for text in sentences(" ".join(raw.split())):
            for start in [*range(0, len(text) - 200, 100), max(0, len(text) - 200)]:
                window = text[start : start + 200]
                score = quality(window)
                if score < 6 or score <= best.get(key, (0,))[0]:
                    continue
                cue = ("…" if start else "") + window + ("…" if start + 200 < len(text) else "")
                best[key] = score, passage(key, eid, role, place, cue)
    for key, (score, hit) in best.items():
        row = candidates[key]
        if score <= max(quality(row.get("cue", "")), quality(row.get("support", {}).get("cue", ""))):
            continue
        if hit["id"] == row.get("id") or (
            row["basis"] == "text" and row.get("via") and norm(row["via"]) in norm(hit["cue"])
        ):
            row.pop("at", None)
            row.update(hit)
            if row.get("support", {}).get("id") == hit["id"]:
                row.pop("support")
        else:
            row["support"] = {k: hit[k] for k in ("role", "id", "at", "cue") if k in hit}


def add_comparisons(db, leads, weights):
    """Give indirect hits one concrete comparison from an already indexed caption, if available."""
    weak = {r["parent"]: r for r in leads[:90] if r["basis"] == "metadata" or r.get("keyword_only")}
    if not weak or not db.execute("SELECT 1 FROM sqlite_master WHERE name='figure_index'").fetchone():
        return
    best = {}
    for key, eid, role, tag, caption in db.execute(
        "SELECT parent,eid,role,tag,caption FROM figure_index WHERE role IN ('main','supplement') "
        "AND parent IN (" + ",".join("?" * len(weak)) + ")",
        tuple(weak),
    ):
        cue = caption[:210]
        if not re.search(
            r"\b(?:as a function of|versus|compared|different|with and without)\b|对比|不同", cue, re.I
        ):
            continue
        words = norm(cue)
        overlap = set(norm(weak[key]["title"]).split()) & set(words.split())
        topic = relevance(words, weights)
        shared = sum(len(w) >= 4 for w in overlap)
        if not topic and shared < 2:
            continue
        score = (topic, shared)
        if key not in best or score > best[key]:
            best[key] = score
            weak[key]["support"] = dict(id=eid, at=tag, role=role, cue=cue)


def neighboring_figures(db, papers, keys):
    """A caption may name symbols alone. Let the planner skim a few promising directories."""
    for parent in keys:
        if parent not in papers:
            continue
        catalog = list(
            db.execute(
                """SELECT eid,role,tag,caption FROM figure_index WHERE parent=?
               AND role IN ('main','supplement','candidate') ORDER BY rowid""",
                (parent,),
            )
        )
        # Long papers often define the setup first and report outcomes at the end.
        # Alternate ends so a character budget does not always remove the last figures.
        for eid, role, tag, text in interleave(
            catalog[: (len(catalog) + 1) // 2], reversed(catalog[(len(catalog) + 1) // 2 :])
        ):
            yield dict(
                parent=parent,
                title=papers[parent]["title"],
                basis="caption",
                id=eid,
                role=role,
                at=tag,
                attachment=eid.split(".")[2],
                cue=text[:205],
                via="gallery",
            )


def pool(nest, queries, figures=False, open_keys=()):
    """Return independent routes from one SQLite snapshot. Never hold it across a model call."""
    path = path_for(nest, LIBRARY)
    if not path.is_file():
        raise Problem("index_required")
    coverage = {}
    if figures and not figure_index.backfill(nest, path):
        coverage["figure_refresh"] = "retry"
    weights = search_terms(queries[0])
    with ExitStack() as stack:
        with nest.bibliography_lock:
            db = stack.enter_context(
                closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2))
            )
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            stamp = db.execute("SELECT created,adapter FROM snapshot").fetchone()
            if not stamp or stamp["adapter"] and not nest.plugin:
                raise Problem("index_required")
            papers, hints = bibliography(db, nest, LIBRARY, weights)
        coverage.update(
            metadata=len(papers),
            fulltext=sum("ready" in json.loads(p["files"]).values() for p in papers.values()),
        )
        cards = dict(local_cards(nest, papers))
        if figures and db.execute("SELECT 1 FROM sqlite_master WHERE name='figure_index'").fetchone():
            coverage["captions"] = db.execute("SELECT count(*) FROM figure_index").fetchone()[0]
        routes = []
        common = {}
        topics = {}
        for query in queries:
            weights = search_terms(query)
            if doi := doi_key(query):
                weights = {norm(doi): 10}
            elif query != queries[0] and norm(query):
                # Keep common background words in the exact phrase, not as independent hits.
                for word in list(weights):
                    if not re.fullmatch("[a-z0-9 ]+", word):
                        continue
                    if word not in common:
                        threshold = max(SHORT, len(papers) // 2)
                        common[word] = (
                            len(
                                db.execute(
                                    """SELECT DISTINCT parent FROM blocks WHERE blocks MATCH ?
                               AND eid IS NOT NULL LIMIT ?""",
                                    (f'"{word}"', threshold + 1),
                                ).fetchall()
                            )
                            > threshold
                        )
                    if common[word]:
                        del weights[word]
                weights[norm(query)] = 20
                topics.update(weights)
            sources = hints if query == queries[0] else defaultdict(list)
            hits = paper_hits(
                db, papers, cards, query, weights, coverage, sources, nest.normalize_metadata
            )
            rows = list(unique(hits))
            if coverage.get("captions"):
                plates = list(figure_hits(db, weights, coverage))
                rows = [*plates, *rows]
            for row in rows:
                row.update(title=papers[row["parent"]]["title"])
                if query != queries[0]:
                    row["via"] = query
            routes.append(rows)
        focused = list(narrow_hits(db, queries[1:], coverage))
        for stream in focused:
            for row in stream:
                row.update(title=papers[row["parent"]]["title"])
        leads = list(combine(routes, focused))
        if coverage.get("captions") and open_keys:
            # Share the second pass with cross-library hits, even when a paper has many figures.
            related = list(interleave(*(neighboring_figures(db, papers, [k]) for k in open_keys)))
            leads = list(unique([*interleave(leads[:18], related[:32]), *leads[18:]]))
        # Give previously uncarded work a chance even when only a short packet fits.
        uncarded = [row for row in leads if not papers[row["parent"]]["card"]]
        if uncarded:
            leads = list(unique([*leads[:6], *uncarded[:2], *leads[6:]]))
        if topics and not figures:
            leads = title_probes(leads, queries[1:])
            add_comparisons(db, leads, topics)
            add_observations(db, leads, queries, coverage)
        coverage["candidates"] = len(leads)
        return leads, coverage, stamp["created"]


def prompt_row(row):
    # Never send Zotero keys, evidence IDs, file names, folder paths or a project ID.
    title = "" if re.search(r"(?i)\.(?:pdf|docx?)\b", row["title"]) else row["title"]
    if row.get("role") == "candidate":
        # A local hit in an unclassified PDF is not permission to transmit its text.
        return anonymous(dict(title=title, basis="metadata"), {row["parent"], row["id"].split(".")[2]})
    fields = dict(title=title, basis=row["basis"])
    if row.get("via") == "gallery":
        fields["title"] = title[:35]
    if row["basis"] != "metadata" and row.get("cue"):
        fields["cue"] = row["cue"]
    if row.get("discussion"):
        fields["discussion"] = row["discussion"]["cue"]
    if row.get("role") in ("main", "supplement"):
        fields["role"] = row["role"]
        if re.fullmatch(r"PDF \d+|(?:Fig|Table) S?\d+[a-z]?", row.get("at", "")):
            fields["at"] = row["at"]
    keys = {row["parent"]}
    if row.get("id"):
        keys.add(row["id"].split(".")[2])
    if (extra := row.get("support")) and extra["role"] in ("main", "supplement"):
        keys.add(extra["id"].split(".")[2])
        label = extra.get("at", "")
        page = label if re.fullmatch(r"PDF \d+|(?:Fig|Table) S?\d+[a-z]?", label) else ""
        fields["support"] = f"{extra['role']} {page} {extra['cue']}".strip()
    return anonymous(fields, keys)
