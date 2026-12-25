"""Personal Zotero filing via the local Connector. No Web API writes, no library DB edits."""

import json
import sqlite3
import uuid
from contextlib import closing
from urllib.parse import quote

import httpx

from .acquire import LIB, inspect_pdf
from .adopt import PERSONAL, adopt
from .nest import fingerprint
from .scout import canon, crossref
from .source import KEY, Problem


def bibliographic(record):
    data = crossref(record["doi"], full=True)
    title = data.get("title", [""])[0]
    authors = data.get("author", [])
    if (
        data.get("DOI", "").lower() != record["doi"]
        or canon(title) != canon(record["title"])
        or not authors
        or canon(authors[0].get("family", "")) != canon(record["authors"][0])
        or data.get("type") != "journal-article"
    ):
        raise Problem("metadata_mismatch")
    creators = [
        dict(
            creatorType="author", firstName=a.get("given", ""), lastName=a.get("family") or a.get("name")
        )
        for a in authors
        if a.get("family") or a.get("name")
    ]
    return dict(
        id="paper",
        itemType="journalArticle",
        title=title,
        creators=creators,
        publicationTitle=(data.get("container-title") or [""])[0],
        volume=data.get("volume", ""),
        issue=data.get("issue", ""),
        pages=data.get("page", ""),
        date="-".join(map(str, data.get("published", {}).get("date-parts", [[record["year"]]])[0])),
        DOI=record["doi"],
        url="https://doi.org/" + quote(record["doi"], safe="/"),
        tags=[],
        notes=[],
        attachments=[],
    )


def existing(api, record):
    rows = {}
    for query in (record["doi"], record["title"]):
        response = api.get("/api/users/0/items/top", params=dict(q=query, limit=100))
        response.raise_for_status()
        if int(response.headers.get("Total-Results", 0)) > 100:
            raise Problem("check_identity")
        for row in response.json():
            item = row["data"]
            doi = (item.get("DOI") or "").lower()
            same = canon(item.get("title", "")) == canon(record["title"])
            if not item.get("deleted") and (doi == record["doi"] or same):
                if doi != record["doi"] or not same or item.get("itemType") != "journalArticle":
                    raise Problem("check_identity")
                rows[item["key"]] = item
    if len(rows) > 1:
        raise Problem("duplicate_parent")
    return next(iter(rows.values()), None)


def target(api, destination, personal):
    selection = api.post("/connector/getSelectedCollection", json={"switchToReadableLibrary": False})
    selection.raise_for_status()
    info = selection.json()
    if (
        info.get("libraryID") != personal
        or not info.get("libraryEditable")
        or not info.get("filesEditable")
    ):
        raise Problem("personal_library_not_selected")
    if destination == "users/0":
        return "L" + str(personal)
    if not KEY.fullmatch(destination):
        raise Problem("invalid_collection")
    response = api.get("/api/users/0/collections/" + destination)
    if response.status_code != 200:
        raise Problem("unknown_collection")
    name = response.json()["data"]["name"]
    library = None
    matches = []
    for t in info["targets"]:
        if t["id"].startswith("L"):
            library = t["id"]
        elif library == "L" + str(personal) and t["name"] == name and t["id"].startswith("C"):
            matches.append(t["id"])
    if len(matches) != 1:
        raise Problem("ambiguous_collection")
    return matches[0]


def attach(api, session, pdf, doi):
    meta = dict(
        sessionID=session, parentItemID="paper", title="Full Text PDF", url="https://doi.org/" + doi
    )
    with pdf.open("rb") as f:
        r = api.post(
            "/connector/saveAttachment",
            headers={
                "Content-Type": "application/pdf",
                "X-Metadata": json.dumps(meta, ensure_ascii=True),
                "Content-Length": str(pdf.stat().st_size),
            },
            content=f,
        )
    if r.status_code != 201:
        raise Problem("attachment_not_saved")


def file_once(desk, stage, destination, confirmed=False):
    if confirmed is not True:
        raise Problem("filing_requires_confirmation")
    if destination != PERSONAL and not KEY.fullmatch(destination):
        raise Problem("invalid_collection")
    if stage.get("part") != "main" or stage.get("library") != LIB or stage.get("status") != "ready":
        raise Problem("verified_main_required")
    nest = desk.source
    record = stage["metadata"]
    doi = record["doi"]
    with closing(sqlite3.connect(nest.root / "acquisition.sqlite", timeout=5)) as db, db:
        saved = db.execute(
            "SELECT result FROM requests WHERE id=? AND sha=?", (doi + "|main", stage["sha256"])
        ).fetchone()
        if not saved or any(
            json.loads(saved[0])[k] != stage[k] for k in ("metadata", "parent", "attachment", "part")
        ):
            raise Problem("unverified_stage")
        pdf = next(
            (a.pdf for a in nest.members(LIB, stage["parent"]) if a.key == stage["attachment"]), None
        )
        if not pdf or inspect_pdf(pdf, record, "main") != stage["sha256"]:
            raise Problem("staged_file_changed")
        db.execute("""CREATE TABLE IF NOT EXISTS filing(
            doi PRIMARY KEY, destination, session, parent, attachment)""")
        db.execute("BEGIN IMMEDIATE")
        job = db.execute(
            "SELECT destination,session,parent,attachment FROM filing WHERE doi=?", (doi,)
        ).fetchone()
        if job and job[0] != destination:
            raise Problem("destination_conflict")
        with httpx.Client(
            base_url=nest.source.base.removesuffix("/api/"),
            trust_env=False,
            headers={"X-Zotero-Connector-API-Version": "3"},
            timeout=45,
            transport=nest.source.transport,
        ) as api:
            entry = existing(api, record)
            if not entry and job:
                raise Problem("check_prior_save")
            if not entry:
                book = bibliographic(record)
                target(api, destination, desk.personal_library)
                session = str(uuid.uuid4())
                db.execute("INSERT INTO filing VALUES(?,?,?,NULL,NULL)", (doi, destination, session))
                db.commit()
                r = api.post(
                    "/connector/saveItems", json=dict(sessionID=session, items=[book], uri=book["url"])
                )
                if r.status_code != 201:
                    raise Problem("check_prior_save")
                entry = existing(api, record)
                if not entry:
                    raise Problem("check_prior_save")
                db.execute("UPDATE filing SET parent=? WHERE doi=?", (entry["key"], doi))
                # Connector already created this parent. Keep its session even if
                # filing the PDF fails, and serialize any retry of that step.
                db.commit()
                db.execute("BEGIN IMMEDIATE")
                job = db.execute(
                    "SELECT destination,session,parent,attachment FROM filing WHERE doi=?", (doi,)
                ).fetchone()
            parent = entry["key"]
            owned = bool(job and job[2] == parent)
            if job and not owned:
                raise Problem("check_prior_save")
            wanted = [] if destination == PERSONAL else [destination]
            if owned and not job[3] and set(entry.get("collections", [])) != set(wanted):
                to = target(api, destination, desk.personal_library)
                r = api.post("/connector/updateSession", json=dict(sessionID=job[1], target=to, tags=[]))
                if r.status_code != 200:
                    raise Problem("check_destination")
                entry = existing(api, record)
            if (
                not entry
                or entry["key"] != parent
                or (wanted and destination not in entry.get("collections", []))
                or (owned and not job[3] and set(entry.get("collections", [])) != set(wanted))
            ):
                raise Problem("check_destination")
            items = nest.members(PERSONAL, parent)
            if not items and owned and not job[3]:
                target(api, destination, desk.personal_library)
                attach(api, job[1], pdf, doi)
                items = nest.members(PERSONAL, parent)
            matched = [a for a in items if a.pdf and fingerprint(a) == stage["sha256"]]
            if len(matched) != 1:
                raise Problem("existing_parent_review" if not owned else "verify_attachment")
            attachment = matched[0].key
            if owned:
                db.execute("UPDATE filing SET attachment=? WHERE doi=?", (attachment, doi))
                db.commit()
    result = adopt(nest, doi, "main", parent, attachment)
    return dict(result, library=PERSONAL, destination=destination)
