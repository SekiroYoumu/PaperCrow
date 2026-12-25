"""Explicit, replaceable local text snapshot. No parsing, cards or model calls."""

import argparse
import json
import os
import re
import sqlite3
import tomllib
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

from .evidence import Document
from .intent import norm
from .nest import Nest
from .source import Problem, Zotero, check_item


def enrich(nest, library, db, parents, *, only=None):
    """Only local hints. Imported tags are not necessarily author keywords."""
    db.execute(
        "CREATE TABLE IF NOT EXISTS metadata(parent PRIMARY KEY,doi,authors,tags,imported,keywords)"
    )
    if only is None:
        db.execute("DELETE FROM metadata")
    else:
        db.execute("DELETE FROM metadata WHERE parent=?", (only,))
    authored = {}
    for key, raw in db.execute(
        "SELECT parent,raw FROM blocks WHERE eid IS NOT NULL AND (raw LIKE '%keywords%' OR raw LIKE '%关键词%')"
        + (" AND parent=?" if only else ""),
        (only,) if only else (),
    ):
        match = re.search(r"(?im)^\s*(?:key\s*words?|关键词)\s*[:：|]\s*(.{4,240})", raw)
        if match and key not in authored:
            authored[key] = match[1].strip()
    for key, p in parents.items():
        db.execute(
            "INSERT INTO metadata VALUES(?,?,?,?,?,?)",
            (
                key,
                p.get("doi", ""),
                *[
                    json.dumps(p.get(field, []), ensure_ascii=False)
                    for field in ("authors", "tags", "imported")
                ],
                authored.get(key, ""),
            ),
        )
    db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS vocabulary USING fts5vocab(blocks,'row')")
    db.execute("CREATE INDEX IF NOT EXISTS by_doi ON metadata(doi)")


def tokens(value):
    text = norm(value)
    # FTS unicode61 treats an entire Chinese run as a word.
    return text + " " + " ".join(re.findall(r"(?=([\u4e00-\u9fff]{2}))", text))


def path_for(nest, library):
    check_item("users/0" if library == "local/0" else library, "AAAAAAAA", None)
    return nest.root / ("shelf-" + library.replace("/", "-") + ".sqlite")


def index_parent(nest, library, db, key, p, cards, stats):
    expected = {item.key for item in p["files"]}
    try:
        items = {i.key: i for i in nest.originals(library, key) if i.key in expected}
    except Problem as exc:
        if str(exc) == "zotero_unavailable":
            raise
        items = {}
    states = {}
    for k in sorted(expected):
        try:
            if k not in items:
                raise Problem("membership_changed")
            item = items[k]
            if item.role == "duplicate":
                states[k] = "duplicate"
                continue
            doc = Document(library, key, item)
        except Problem as exc:
            states[k] = str(exc)
            continue
        states[k] = "ready"
        db.executemany(
            "INSERT INTO blocks VALUES(?,?,?,?,?,?)",
            ((tokens(b.text), key, b.eid, item.role, b.name or b.heading, b.text) for b in doc.blocks),
        )
    stats.update(states.values())
    title = p["title"]
    db.execute(
        "INSERT INTO papers VALUES(?,?,?,?,?,?)",
        (
            key,
            title,
            json.dumps(sorted(p["collections"])),
            p["date"],
            key in cards,
            json.dumps(states),
        ),
    )
    db.execute(
        "INSERT INTO blocks VALUES(?,?,?,?,?,?)",
        (tokens(title), key, None, "title", "", title),
    )


def update_one(nest, key, record, library="users/0"):
    """Replace just the changed entry. Keep old snapshots readable during updates."""
    check_item(library, key, None)
    with closing(sqlite3.connect(path_for(nest, library), timeout=15)) as db, db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS papers(parent PRIMARY KEY,title,groups,published,card,files);
        CREATE TABLE IF NOT EXISTS snapshot(created, adapter);
        CREATE VIRTUAL TABLE IF NOT EXISTS blocks USING fts5(words, parent UNINDEXED, eid UNINDEXED,
            role UNINDEXED, place UNINDEXED, raw UNINDEXED, tokenize='porter unicode61');
        """)
        db.execute("DELETE FROM snapshot")
        db.execute(
            "INSERT INTO snapshot VALUES(?,?)",
            (datetime.now(timezone.utc).isoformat(), bool(nest.plugin)),
        )
        db.execute("DELETE FROM papers WHERE parent=?", (key,))
        db.execute("DELETE FROM blocks WHERE parent=?", (key,))
        if record:
            card = nest.one("SELECT 1 FROM cards WHERE parent=? AND library=?", (key, library))
            index_parent(nest, library, db, key, record, {key} if card else set(), Counter())
        enrich(nest, library, db, {key: record} if record else {}, only=key)


def build(nest, library="users/0"):
    if not isinstance(nest, Nest) or not isinstance(nest.source, Zotero):
        raise Problem("zotero_nest_required")
    parents = nest.source.inventory(library)
    with closing(nest.connect()) as saved:
        cards = {r[0] for r in saved.execute("SELECT parent FROM cards WHERE library=?", (library,))}
    stats = Counter()
    dest = path_for(nest, library)
    with TemporaryDirectory(dir=nest.root) as tmp:
        pending = Path(tmp) / dest.name
        with closing(sqlite3.connect(pending)) as db, db:
            db.executescript("""
            CREATE TABLE papers(parent PRIMARY KEY,title,groups,published,card,files);
            CREATE TABLE snapshot(created, adapter);
            CREATE VIRTUAL TABLE blocks USING fts5(words, parent UNINDEXED, eid UNINDEXED,
                role UNINDEXED, place UNINDEXED, raw UNINDEXED, tokenize='porter unicode61');
            """)
            db.execute(
                "INSERT INTO snapshot VALUES(?,?)",
                (datetime.now(timezone.utc).isoformat(), bool(nest.plugin)),
            )
            for key, p in sorted(parents.items()):
                index_parent(nest, library, db, key, p, cards, stats)
            enrich(nest, library, db, parents)
            if parents and not stats["ready"] and dest.exists():
                raise Problem("empty_refresh")
            if not parents:
                raise Problem("no_papers")
        os.replace(pending, dest)
    return dict(parents=len(parents), files=dict(stats))


def main():
    from .server import configure

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--library", default="users/0")
    parser.add_argument("--clues", action="store_true", help="Refresh metadata and keywords only")
    args = parser.parse_args()
    try:
        config = tomllib.loads(Path(os.environ["PAPERCROW_CONFIG"]).read_text("utf-8-sig"))
        config["reader"] = {"mode": "off"}
        nest = configure(config).source
        if args.clues:
            if (
                not isinstance(nest, Nest)
                or not isinstance(nest.source, Zotero)
                or not path_for(nest, args.library).is_file()
            ):
                raise Problem("index_required")
            parents = nest.source.inventory(args.library)
            with closing(sqlite3.connect(path_for(nest, args.library))) as db, db:
                enrich(nest, args.library, db, parents)
            print(json.dumps({"metadata": len(parents)}))
        else:
            print(json.dumps(build(nest, args.library)))
    except Problem as exc:
        raise SystemExit(str(exc)) from None
    except (OSError, KeyError, ValueError, TypeError, httpx.HTTPError, sqlite3.Error):
        raise SystemExit("Index failed. Check local Zotero, configuration and cache.") from None


if __name__ == "__main__":
    main()
