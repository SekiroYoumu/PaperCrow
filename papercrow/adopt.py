"""Verify a user-filed Zotero attachment and reuse an isolated parse. No Zotero writes."""

import argparse
import json
import os
import sqlite3
import tomllib
from collections import Counter
from contextlib import closing
from pathlib import Path

import httpx

from . import figure_index
from .acquire import LIB, inspect_pdf
from .index import build, enrich, index_parent, path_for
from .nest import fingerprint
from .scout import canon
from .source import Problem, check_item

PERSONAL = "users/0"


def adopt(nest, doi, part, parent, attachment):
    check_item(PERSONAL, parent, [attachment])
    ledger = nest.root / "acquisition.sqlite"
    if not ledger.is_file():
        raise Problem("staging_and_index_required")
    with closing(sqlite3.connect(ledger.as_uri() + "?mode=ro", uri=True)) as db:
        row = db.execute(
            "SELECT result FROM requests WHERE id=? AND sha IS NOT NULL", (doi.lower() + "|" + part,)
        ).fetchone()
    if not row:
        raise Problem("verified_download_required")
    saved = json.loads(row[0])
    # An arXiv file and a published item have distinct identities.
    if part not in ("main", "supplement") or saved["part"] != part:
        raise Problem("edition_review")
    meta = saved["metadata"]
    parents = nest.source.inventory(PERSONAL)
    p = parents.get(parent)
    if (
        not p
        or p["doi"].lower() != meta["doi"]
        or canon(p["title"]) != canon(meta["title"])
        or not p["authors"]
        or canon(p["authors"][0]) != canon(meta["authors"][0])
        or not any(i.key == attachment for i in p["files"])
    ):
        raise Problem("parent_mismatch")
    if sum(d["doi"].lower() == meta["doi"] for d in parents.values()) != 1:
        raise Problem("duplicate_parent")
    target = next((i for i in nest.members(PERSONAL, parent, [attachment]) if i.key == attachment), None)
    if (
        not target
        or not target.pdf
        or target.role not in ("candidate", part)
        or (part == "supplement" and target.role != part)
    ):
        raise Problem("check_roles")
    if fingerprint(target) != saved["sha256"] or inspect_pdf(target.pdf, meta, part) != saved["sha256"]:
        raise Problem("file_changed")
    staged = nest.row(LIB, saved["parent"], saved["attachment"])
    if not staged or staged["sha"] != saved["sha256"] or staged["backend"] != "local":
        raise Problem("local_parse_required")
    nest.load(target, staged)
    with closing(nest.connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        old = db.execute(
            "SELECT sha FROM files WHERE library=? AND parent=? AND key=?",
            (PERSONAL, parent, attachment),
        ).fetchone()
        if old and old["sha"] != staged["sha"]:
            raise Problem("replacement_review")
        db.execute(
            "INSERT OR IGNORE INTO files VALUES (?,?,?,?,?,?)",
            (PERSONAL, parent, attachment, staged["sha"], staged["object"], staged["backend"]),
        )
        cards = {
            r[0]
            for r in db.execute(
                "SELECT parent FROM cards WHERE library=? AND parent=?", (PERSONAL, parent)
            )
        }
    if not path_for(nest, PERSONAL).is_file():
        build(nest, PERSONAL)
    with closing(sqlite3.connect(path_for(nest, PERSONAL))) as db, db:
        figure_index.prepare(db)
        figure_index.invalidate(db, parent)
        db.execute("DELETE FROM blocks WHERE parent=?", (parent,))
        db.execute("DELETE FROM papers WHERE parent=?", (parent,))
        index_parent(nest, PERSONAL, db, parent, p, cards, Counter())
        states = json.loads(
            db.execute("SELECT files FROM papers WHERE parent=?", (parent,)).fetchone()[0]
        )
        if states.get(attachment) != "ready":
            raise Problem("recheck_failed")
        enrich(nest, PERSONAL, db, parents)
    return dict(status="verified", parent=parent, attachment=attachment, parse="reused")


def main():
    from .server import configure

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--doi", required=True)
    parser.add_argument("--part", choices=["main", "supplement"], default="main")
    parser.add_argument("--parent", required=True)
    parser.add_argument("--attachment", required=True)
    try:
        config = tomllib.loads(Path(os.environ["PAPERCROW_CONFIG"]).read_text("utf-8-sig"))
        config["reader"] = {"mode": "off"}
        nest = configure(config).source
        print(json.dumps(adopt(nest, **vars(parser.parse_args()))))
    except Problem as exc:
        raise SystemExit(str(exc)) from None
    except (OSError, KeyError, ValueError, AttributeError, httpx.HTTPError, sqlite3.Error):
        raise SystemExit("Check Zotero, staging, personal index and configuration.") from None


if __name__ == "__main__":
    main()
