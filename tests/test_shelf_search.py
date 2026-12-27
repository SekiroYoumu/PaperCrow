"""Fictional records from before installation, with and without indexed text."""

import sqlite3
from contextlib import closing

import pytest

from papercrow.index import path_for, sync_metadata, update_one
from papercrow.nest import Nest
from papercrow.reader import compact
from papercrow.recall import recall
from papercrow.shelf import Catalog
from papercrow.source import Attachment


@pytest.fixture
def nest(tmp_path):
    return Nest(Catalog(tmp_path / "catalog"), {"root": tmp_path / "nest"})


def put(nest, key, title, text="", **extra):
    record = dict(title=title, date="2017", collections=[], files=[], **extra)
    if not text:
        sync_metadata(nest, {key: record})
        return
    files = [Attachment("MAIN0001", "main", "", text=text)]
    nest.originals = lambda library, parent: files
    update_one(nest, key, dict(record, files=files))


def test_warm_metadata_keeps_word_boundaries_and_follows_edits(nest):
    key = "EDIT0001"
    put(nest, key, "Li<sub>3</sub>X", authors=["Wu"], abstract="岸边的鸣禽")
    put(nest, "EDIT0002", "Other", authors=["Wunder"], abstract="x" * 4096 + " tailword")
    for _ in range(2):
        for query in ("Wu", "鸣禽", "Li₃X"):
            assert [r["parent"] for r in recall(nest, query)["items"]] == [key]
        assert recall(nest, "tailword")["items"][0]["parent"] == "EDIT0002"
    put(nest, key, "New title", authors=["Lin"], abstract="Wetlands")
    for query in ("Wu", "鸣禽", "Li₃X"):
        assert not recall(nest, query)["items"]
    assert recall(nest, "Wetlands")["items"][0]["parent"] == key
    sync_metadata(nest, {key: dict(deleted=True)})
    assert not recall(nest, "Wetlands")["items"]


def test_exact_keys_keep_coverage_aliases_and_fulltext_references(nest, monkeypatch):
    from papercrow import recall as search

    doi = "10.9999/fog.2"
    put(nest, "FOG00001", "First", doi="https://doi.org/10.9999/FOG%2E2?x=1")
    put(nest, "FOG00002", "Second", doi="DOI: 10.9999/Fog.2.")
    put(nest, "OTHER001", "Independent", "A study of the coast.")
    scan = dict(done=3, total=3, complete=True)
    (nest.source.folder.parent / "scan.json").write_text(compact(scan), "utf8")
    loaded = []
    original = search.bibliography

    def observe(*args):
        papers, hints = original(*args)
        loaded.append(list(papers))
        return papers, hints

    monkeypatch.setattr(search, "bibliography", observe)
    first = recall(nest, doi, limit=1)
    assert loaded[-1] == ["FOG00001", "FOG00002"]
    assert first["coverage"] == dict(metadata=3, fulltext=1, scan=scan)
    assert first["items"][0]["parent"] == "FOG00001"
    assert recall(nest, doi, offset=first["next"])["items"][0]["parent"] == "FOG00002"
    citation = recall(nest, " FOG00001 ", detail="citation")
    assert loaded[-1] == ["FOG00001"] and citation["coverage"] == first["coverage"]
    assert not recall(nest, "10.9999/absent")["items"] and loaded[-1] == []
    put(nest, "FOG00001", "Changed", doi="10.9999/new")
    sync_metadata(nest, {"FOG00002": dict(deleted=True)})
    assert not recall(nest, doi)["items"]
    put(nest, "OTHER001", "Independent", "Follow-up to DOI 10.9999/fog.2 in this study.")
    hit = recall(nest, doi)["items"][0]
    assert hit["parent"] == "OTHER001" and hit["id"]
    assert recall(nest, "10.9999/new")["items"][0]["parent"] == "FOG00001"


def test_preview_separates_metadata_matches_from_attachment_roles(nest):
    put(nest, "META0001", "Powder flow study", doi="10.9999/meta.1", abstract="A porous medium.")
    put(nest, "TEXT0001", "Other", "Mixing was carried out at 220 rpm.")
    for query, kind in [
        ("Powder flow study", "title"),
        ("10.9999/meta.1", "doi"),
        ("porous medium", "metadata_only"),
    ]:
        for mode in ("recall", "associate"):
            hit = recall(nest, query, mode=mode)["items"][0]
            assert hit["match"] == kind and "role" not in hit and "id" not in hit
    hit = recall(nest, "220 rpm")["items"][0]
    assert hit["role"] == "main" and hit["id"] and "match" not in hit


def test_known_articles_keep_first_rank_after_reading(nest):
    titles = [
        "Homing in the fog",
        "Sodium–rich ponds",
        "Li₃X at dusk",
        "鸟巢中的湿度",
        "Wind and feathers",
    ]
    for parsed in (False, True):
        for i, title in enumerate(titles):
            put(
                nest,
                f"KNOWN00{i}",
                title,
                "Observations without a title." if parsed else "",
                doi=f"10.9999/Test-Case({i})",
            )
        if parsed:
            # More competing blocks than the entire full-text candidate window.
            put(nest, "CROWDED1", "Unrelated title", "\n\n".join([". ".join(titles)] * 400))
            assert recall(nest, titles[0])["coverage"]["text_block_limit"] == 320
        for i, title in enumerate(titles):
            for query in (
                title.replace("–", "-").replace("₃", "3").upper(),
                f"https://doi.org/10.9999/test-case({i})",
                f"DOI: 10.9999/TEST-CASE({i}).",
            ):
                result = recall(nest, query)
                assert result["items"][0]["parent"] == f"KNOWN00{i}"
                assert result["coverage"]["metadata"] == (6 if parsed else 5)
                assert result["coverage"]["fulltext"] == (6 if parsed else 0)
        assert not recall(nest, "10.9999/test-case(99)")["items"]


def test_merge_once_across_pages_and_respect_role(nest):
    put(nest, "TITLE001", "The shorebirds", doi="10.9999/fog")
    put(nest, "TITLE002", "The shorebirds", "The shorebirds appeared at dawn.")
    put(nest, "TITLE003", "Notes", "The shorebirds disappeared.")
    put(nest, "TITLE004", "Another record", tags=["shorebirds"])
    keys = []
    offset = 0
    while offset is not None:
        result = recall(nest, "The shorebirds", offset=offset, limit=1, budget=640)
        assert len(compact(result)) <= 640
        keys.append(result["items"][0]["parent"])
        offset = result["next"]
        assert offset in (None, len(keys))
    assert keys == ["TITLE001", "TITLE002", "TITLE003", "TITLE004"]
    for detail in ("titles", "citation"):
        directory = recall(nest, "The shorebirds", detail=detail)
        assert [row["parent"] for row in directory["items"]] == keys
    main = recall(nest, "The shorebirds", role="main")
    assert {row["parent"] for row in main["items"]} == {"TITLE002", "TITLE003"}
    assert all(row["id"] for row in main["items"])
    assert not recall(nest, "10.9999/fog", role="main")["items"]


def test_unopened_records_partial_coverage_and_association(nest):
    scan = dict(done=3, total=7, complete=False)
    (nest.source.folder.parent / "scan.json").write_text(compact(scan), "utf8")
    assert recall(nest, "ornithology")["coverage"]["metadata"] == 0
    sync_metadata(
        nest,
        {
            "OLDITEM1": dict(
                title="Marshes at sunset",
                doi="https://dx.doi.org/10.9999/ABC%2F27?download=1",
                authors=["Wu", "Sanchez"],
                abstract="Soundscape monitoring in a saline wetland.",
                tags=["鸣禽"],
                imported=["overwintering"],
                date="5 January 2016",
                folders=["生态 / 观鸟"],
                files=[],
            ),
            "OLDITEM2": dict(title="Seasons", files=[dict(key="MISS0001")]),
            "OLDITEM3": dict(title="Aviaries", files=[dict(key="FILE0001", path="private.pdf")]),
        },
    )
    for query in ("Wu", "Sanchez", "10.9999/abc/27", "鸣禽", "overwintering", "2016", "观鸟"):
        hit = recall(nest, query)["items"][0]
        assert hit["parent"] == "OLDITEM1" and hit["pdf"] == "none" and hit["year"] == "2016"
        assert not hit["card"] and not hit["readable"] and "id" not in hit
    assert recall(nest, "Seasons")["items"][0]["pdf"] == "unavailable"
    assert recall(nest, "Aviaries")["items"][0]["pdf"] == "local"
    result = recall(nest, "soundscape", mode="associate")
    assert result["coverage"]["metadata"] == 3 and result["coverage"]["fulltext"] == 0
    assert result["coverage"]["scan"] == scan and "private.pdf" not in compact(result)
    lead = result["items"][0]
    assert lead["basis"] == "metadata_only" and "Soundscape" in lead["abstract"] and "id" not in lead
    assert not recall(nest, "soundscape", mode="associate", challenge=True)["items"]
    assert recall(nest, "unobtainium")["coverage"]["scan"] == scan


def test_legacy_snapshot_and_invalidated_card_do_not_leak_stale_hints(nest):
    for key, model in (("LOCAL001", "local_excerpt"), ("MODEL001", "test-model")):
        payload = compact(dict(model=model, keywords=[["migratory"]]))
        with closing(nest.connect()) as db, db:
            db.execute("INSERT INTO cards VALUES('users/0',?,'',?)", (key, payload))
        put(nest, key, "Greenfinches", "A brief dawn chorus.")
    with closing(sqlite3.connect(path_for(nest, "users/0"))) as db, db:
        db.execute("DROP TABLE shelf_info")
    result = recall(nest, "migratory")
    assert {i["card_kind"] for i in result["items"]} == {"excerpt", "ai"}
    assert all(i["card"] and i["readable"] for i in result["items"])
    sync_metadata(nest, {"MODEL001": dict(title="Updated", files=[])})
    assert [i["parent"] for i in recall(nest, "migratory")["items"]] == ["LOCAL001"]
    hit = recall(nest, "Updated")["items"][0]
    assert not hit["readable"] and not hit["card"]


def test_title_list_and_follow_up_citation(nest):
    scan = dict(done=17, total=17, complete=True)
    (nest.source.folder.parent / "scan.json").write_text(compact(scan), "utf8")
    authors = ["A Finch", "B Raven", "C Wren", "D Crow"]
    records = {
        f"LIST{i:04d}": dict(
            title=f"Long survey of coastal birds around the harbour in winter, volume {i}",
            date="3 April 2021",
            authors=authors,
            journal="Journal of Birds",
            doi=f"10.9999/wings.{i}",
            tags=["shorebirds"],
            files=[],
        )
        for i in range(17)
    }
    sync_metadata(nest, records)
    result = recall(nest, "shorebirds", detail="titles", limit=30)
    assert len(compact(result)) <= 1900
    assert result["next"] is None and len(result["items"]) == 17
    assert all(
        set(r) == {"parent", "year", "title"} and r["title"].endswith("…") for r in result["items"]
    )
    key = result["items"][-1]["parent"]
    citation = recall(nest, key, detail="citation")["items"]
    assert citation == [
        dict(
            parent=key,
            year="2021",
            title=records[key]["title"],
            authors=authors[:3],
            author_count=4,
            journal="Journal of Birds",
            doi=records[key]["doi"],
        )
    ]
    assert recall(nest, records[key]["doi"], detail="citation")["items"] == citation


def test_citation_upgrade_and_deletion(nest):
    key = "LIST0001"
    put(nest, key, "Tidal pools", journal="Yesterday")
    with closing(sqlite3.connect(path_for(nest, "users/0"))) as db, db:
        db.execute("DROP TABLE publications")
        assert len(db.execute("PRAGMA table_info(metadata)").fetchall()) == 6
    assert recall(nest, key, detail="citation")["items"] == [
        dict(parent=key, title="Tidal pools", year="2017")
    ]
    put(nest, key, "Tidal pools", "Wetlands", journal="Today")
    assert recall(nest, "Wetlands", detail="citation")["items"][0]["journal"] == "Today"
    put(nest, key, "Tidal pools")
    assert "journal" not in recall(nest, key, detail="citation")["items"][0]
    put(nest, key, "Tidal pools", journal="Today")
    sync_metadata(nest, {key: dict(deleted=True)})
    with closing(sqlite3.connect(path_for(nest, "users/0"))) as db:
        assert not db.execute("SELECT * FROM publications").fetchall()


def test_stop_and_resume_without_repeating_or_skipping(nest):
    for i in range(4):
        put(nest, f"CLUE000{i}", "A short title", "Marshland observations " + "word " * 30)
    short = recall(nest, "Marshland", budget=300)
    assert short["error"] == "needs_budget" and short["parameter"] == "budget"
    first = recall(nest, "Marshland", **short["retry_with"])
    assert len(compact(first)) <= short["retry_with"]["budget"]
    assert first["stop"] == "budget" and first["retry_with"] == dict(offset=1)
    second = recall(nest, "Marshland", limit=1, **first["retry_with"])
    assert second["stop"] == "limit" and second["next"] == 2
    last = recall(nest, "Marshland", **second["retry_with"])
    assert last["next"] is None and "stop" not in last
    assert [r["parent"] for r in first["items"] + second["items"] + last["items"]] == [
        f"CLUE000{i}" for i in range(4)
    ]


def test_candidate_cap_is_not_a_page_count(nest, monkeypatch):
    monkeypatch.setattr("papercrow.recall.TEXT_LIMIT", 2)
    put(nest, "SHORE001", "Birds", "Wading at dusk.\n\nWading at dawn.\n\nWading at noon.")
    result = recall(nest, "Wading")
    assert result["coverage"]["text_block_limit"] == 2
    assert result["stop"] == "text_block_limit" and result["next"] is None
    assert "offset=0" in result["hint"]


def test_challenge_retry_preserves_pair(nest):
    put(nest, "ROOST001", "Dawn", "Shorebirds increased by 3 compared with last year.")
    put(nest, "ROOST002", "Dusk", "Shorebirds decreased by 7 compared with last year.")
    args = dict(query="shorebirds", mode="associate", challenge=True)
    pair = recall(nest, **args)
    assert len(pair["items"]) == 2
    partial = recall(nest, **args, budget=len(compact(pair)) - 1)
    assert partial["stop"] == "budget" and partial["next"] is None
    assert len(partial["items"]) == 1
    assert recall(nest, **args, **partial["retry_with"]) == pair


def test_nonpaging_errors_name_the_bad_argument(nest):
    for args, field in [
        (dict(), "query"),
        (dict(query="Shorebirds", mode="discover"), "mode"),
        (dict(query="Shorebirds", role="none"), "role"),
        (dict(query="Shorebirds", keywords=[""]), "keywords"),
        (dict(query="Shorebirds", mode="associate", angles={"Wing": []}), "angles"),
    ]:
        failure = recall(nest, **args)
        assert failure["parameter"] == field and failure["reason"]


@pytest.mark.parametrize(
    "parameter,invalid,valid",
    [("limit", 31, 30), ("offset", -1, 0), ("budget", 13000, 12000), ("detail", "none", "preview")],
)
def test_parameter_retry(nest, parameter, invalid, valid):
    result = recall(nest, "Shorebirds", **{parameter: invalid})
    assert result["status"] == "error" and result["parameter"] == parameter
    assert result["retry_with"] == {parameter: valid}
