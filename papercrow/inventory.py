"""Read-only processing history for the personal-library preferences pane."""

import json
import sqlite3
from contextlib import closing

from .index import path_for
from .shelf import LIB


def issue(details):
    codes = set(details.get("errors", {}).values()) | {details.get("error")}
    if "reader_failed" in codes:
        if "card_unconfirmed" in details.get("failures", {}).values():
            return "unconfirmed"
        if "invalid_card" in details.get("failures", {}).values():
            return "invalid_card"
        return "reader"
    if "pdf_unavailable" in codes:
        return "missing"
    if "mineru_failed" in codes:
        return "parser"
    if codes & {"choose_attachments", "role_unknown"}:
        return "roles"
    return "other"


def card_progress(nest):
    """Read the same lightweight snapshot as recall. Never inspect PDF bytes or note text."""
    path = path_for(nest, LIB)
    stats = dict(fulltext=0, ai=0, excerpt=0, failed=0, review=0)
    excerpts = set()
    if path.is_file():
        try:
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.1)) as db:
                for key, readable, kind in db.execute("""
                    SELECT parent, EXISTS(SELECT 1 FROM json_each(files) WHERE value='ready'), kind
                    FROM papers LEFT JOIN shelf_info USING(parent)"""):
                    stats["fulltext"] += readable
                    stats["ai"] += kind == "ai"
                    if kind == "excerpt":
                        excerpts.add(key)
        except sqlite3.OperationalError:
            # A pre-upgrade snapshot may still be awaiting its first publication.
            return {}, {}
    stats["excerpt"] = len(excerpts)
    gaps = {}
    with closing(nest.connect()) as db:
        for key, state, raw in db.execute("""
                SELECT parent, state, details FROM jobs JOIN catalog_state USING(parent)
                WHERE policy='cards' AND state IN ('ready','retry')"""):
            result = json.loads(raw)
            if state == "retry":
                reason = issue(result)
            elif result.get("skipped"):
                reason = next(iter(result["skipped"].values()))
            elif key in excerpts:
                # In 0.7.0, a skipped unlabelled PDF was stored as a ready excerpt.
                reason = "candidate"
            else:
                continue
            gaps[key] = reason
            stats["failed" if reason in ("reader", "invalid_card", "unconfirmed") else "review"] += 1
    return stats, gaps


def inventory(nest, note_paths):
    papers = {}

    def paper(parent):
        return papers.setdefault(parent, {"files": {}, "flags": []})

    def mark(parent, key, status):
        flags = paper(parent)["files"].setdefault(key, [])
        if status not in flags:
            flags.append(status)

    # Only collect keys and flags. No material, prompts, project names or note text
    # cross into the directory. A retry can coexist with a successful earlier read.
    with closing(nest.connect()) as db:
        db.execute("BEGIN")
        for parent, key, backend in db.execute(
            "SELECT parent,key,backend FROM files WHERE library=?", (LIB,)
        ):
            mark(parent, key, "mineru" if backend in ("cloud", "plugin", "mineru") else "local")
        for parent, key, role, model in db.execute(
            """SELECT parent,key,role,json_extract(payload,'$.model') FROM leaves
            WHERE json_valid(payload)"""
        ):
            if role in ("main", "supplement"):
                paper(parent).setdefault("roles", {})[key] = role
            if model and model not in ("local_excerpt", "off"):
                mark(parent, key, "ai")
        for (parent,) in db.execute(
            """SELECT parent FROM cards WHERE library=? AND json_valid(payload)
            AND json_extract(payload,'$.model') NOT IN ('local_excerpt','off','')
            AND NOT EXISTS (SELECT 1 FROM leaves WHERE leaves.parent=cards.parent)""",
            (LIB,),
        ):
            paper(parent)["flags"].append("ai")
        for parent, state, details in db.execute(
            "SELECT parent,state,details FROM jobs WHERE state IN ('pending','running','retry')"
        ):
            paper(parent)["flags"].append("attention" if state == "retry" else "busy")
            if state == "retry":
                info = json.loads(details)
                paper(parent)["issue"] = issue(info)
                for key in info.get("errors", {}):
                    if len(key) == 8:
                        mark(parent, key, "attention")

    _, gaps = card_progress(nest)
    for key, reason in gaps.items():
        row = paper(key)
        row["issue"] = reason
        if "attention" not in row["flags"]:
            row["flags"].append("attention")

    incomplete = False
    for path in note_paths:
        if not path.is_file():
            continue
        try:
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.3)) as db:
                for (parent,) in db.execute(
                    """SELECT DISTINCT json_extract(payload,'$.parent') FROM notes
                    WHERE json_valid(payload) AND json_extract(payload,'$.library')=?
                    AND json_extract(payload,'$.note.usage.reader')='chat'
                    AND json_extract(payload,'$.note.usage.calls')>0
                    AND json_extract(payload,'$.note.status')!='error'
                    AND json_extract(payload,'$.note.error') IS NULL""",
                    (LIB,),
                ):
                    if parent and "ai" not in paper(parent)["flags"]:
                        paper(parent)["flags"].append("ai")
        except sqlite3.Error:
            incomplete = True
    return dict(papers=papers, incomplete=incomplete)
