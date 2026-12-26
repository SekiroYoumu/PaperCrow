"""A derived, local directory of captions and their in-document references."""

import json
import re
import sqlite3
from collections import defaultdict
from contextlib import closing

from .captions import entries, mentions
from .intent import norm

# A text snapshot from before the directory existed is upgraded on first figure search.
# Updated papers enter it atomically alongside their other text blocks.
MARKER = re.compile(r"(?i)fig|table|[图表]")
SCHEMA = """CREATE VIRTUAL TABLE IF NOT EXISTS figure_index USING fts5(
    words, parent UNINDEXED, eid UNINDEXED, role UNINDEXED, tag UNINDEXED,
    caption UNINDEXED, discussion UNINDEXED, tokenize='porter unicode61')"""


def prepare(db):
    db.execute(SCHEMA)
    db.execute("CREATE TABLE IF NOT EXISTS figure_done(parent PRIMARY KEY)")


def invalidate(db, parent):
    db.execute("DELETE FROM figure_index WHERE parent=?", (parent,))
    db.execute("DELETE FROM figure_done WHERE parent=?", (parent,))


def directory(blocks):
    captions, citations = [], defaultdict(list)
    previous = {}
    for parent, eid, role, raw in blocks:
        if not eid:
            continue
        version, span = eid.rsplit(".", 1)
        start, end = map(int, span.split("-"))
        last, tail = previous.get(version, (-100, ""))
        previous[version] = (end, raw[-90:])
        if not MARKER.search(raw):
            continue
        # Never join the same label across attachments, versions or papers.
        found = list(entries(raw, tail if 0 <= start - last <= 5 else ""))
        for tag, caption, _ in found:
            captions.append((parent, eid, role, tag, " ".join(caption.split())[:750]))
        if not found:
            for tag in mentions(raw):
                refs = citations[version, tag]
                if len(refs) < 12:
                    refs.append((eid, " ".join(raw.split())[:500]))
    for parent, eid, role, tag, caption in captions:
        refs = citations[eid.rsplit(".", 1)[0], tag.rstrip("abcdefghijklmnopqrstuvwxyz")]
        words = norm(" ".join([caption, *(text for _, text in refs)]))
        yield words, parent, eid, role, tag, caption, json.dumps(refs, ensure_ascii=False)


def store(db, parents, rows):
    db.executemany("INSERT INTO figure_index VALUES(?,?,?,?,?,?,?)", rows)
    db.executemany("INSERT INTO figure_done VALUES(?)", ((p,) for p in parents))


def backfill(nest, path):
    """Read cached text only, outside the writer lock. Skip publishing a stale scan."""
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        stamp = db.execute("SELECT created FROM snapshot").fetchone()
        has = db.execute("SELECT 1 FROM sqlite_master WHERE name='figure_done'").fetchone()
        pending = "SELECT parent FROM papers WHERE files LIKE '%ready%'"
        if has:
            pending += " EXCEPT SELECT parent FROM figure_done"
        parents = [r[0] for r in db.execute(pending)]
        if not parents:
            return True
        blocks = db.execute(
            f"""SELECT parent,eid,role,raw FROM blocks WHERE parent IN ({pending}) AND eid IS NOT NULL
                ORDER BY rowid"""
        )
        rows = list(directory(blocks))
    with nest.write_lock, closing(sqlite3.connect(path, timeout=2)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT created FROM snapshot").fetchone() != stamp:
            return False
        prepare(db)
        # Another simultaneous query may have published this same snapshot already.
        if not db.execute("SELECT 1 FROM figure_done WHERE parent=?", (parents[0],)).fetchone():
            store(db, parents, rows)
    return True
