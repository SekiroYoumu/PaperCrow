"""Synchronize concurrent preparation and publication without a live Zotero client."""

import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier, Event

import pytest

from papercrow import forage_search, index, parsers, recall
from papercrow.nest import Nest
from papercrow.pairing import save_json
from papercrow.shelf import LIB, Catalog
from papercrow.source import Attachment, Problem


@pytest.fixture
def nest(tmp_path):
    return Nest(Catalog(tmp_path / "catalog"), dict(root=tmp_path / "nest", parser="embedded"))


def test_queued_searches_start_fresh_snapshots_without_blocking_publication(nest, monkeypatch):
    key = "PARENT01"
    index.sync_metadata(nest, {key: dict(title="Before", files=[])})
    waiting = Barrier(3, timeout=10)
    release = Event()

    class Gate:
        def __enter__(self):
            waiting.wait()
            assert release.wait(10)

        def __exit__(self, *exc):
            pass

    monkeypatch.setattr(nest, "bibliography_lock", Gate())
    with ThreadPoolExecutor(3) as pool:
        direct = pool.submit(recall.recall, nest, "After")
        local = pool.submit(forage_search.pool, nest, ["After"])
        try:
            waiting.wait()
            updated = {key: dict(title="After", files=[])}
            pool.submit(index.sync_metadata, nest, updated).result(timeout=5)
        finally:
            release.set()
        assert direct.result()["items"][0]["title"] == "After"
        assert local.result()[0][0]["title"] == "After"


def test_search_releases_gate_before_scoring_and_after_failure(nest, monkeypatch):
    index.sync_metadata(nest, {"PARENT01": dict(title="Wetlands", files=[])})
    original = recall.bibliography

    def fail(*args):
        assert nest.bibliography_lock.locked()
        raise sqlite3.OperationalError("interrupted")

    monkeypatch.setattr(recall, "bibliography", fail)
    with pytest.raises(sqlite3.OperationalError, match="interrupted"):
        recall.recall(nest, "Wetlands")
    assert not nest.bibliography_lock.locked()
    monkeypatch.setattr(recall, "bibliography", original)
    normalize = nest.normalize_metadata

    def score(text):
        assert not nest.bibliography_lock.locked()
        return normalize(text)

    monkeypatch.setattr(nest, "normalize_metadata", score)
    assert recall.recall(nest, "Wetlands")["items"]
    assert forage_search.pool(nest, ["Wetlands"])[0]


def test_concurrent_identical_pdfs_publish_one_object_and_repair_corruption(nest, tmp_path, monkeypatch):
    pdf = tmp_path / "shared.pdf"
    pdf.write_bytes(b"same input")
    item = Attachment("MAIN0001", "main", "", pdf=pdf)
    parents = [f"P{i:07}" for i in range(8)]
    started = Barrier(len(parents), timeout=10)
    moves = []
    replace = os.replace

    def track(source, destination):
        moves.append(destination)
        replace(source, destination)

    def parse(*args):
        started.wait()  # Extraction must not hold the shared writer lock.
        return "Identical text", {}

    monkeypatch.setattr(parsers, "parse", parse)
    monkeypatch.setattr(os, "replace", track)
    with ThreadPoolExecutor(len(parents)) as pool:
        assert list(pool.map(lambda key: nest.ingest(LIB, key, item), parents)) == ["embedded"] * 8
    (obj,) = nest.objects.iterdir()
    assert moves == [obj]
    for key in parents:
        row = nest.row(LIB, key, item.key)
        assert row["object"] == obj.name and nest.load(item, row).text == "Identical text"

    # Reuse keeps valid files untouched but cannot mask a damaged object.
    (obj / "full.md").write_bytes(b"damaged")
    monkeypatch.setattr(parsers, "parse", lambda *args: ("Identical text", {}))
    assert nest.ingest(LIB, parents[0], item) == "embedded"
    assert moves == [obj, obj / "full.md"]
    assert nest.load(item, row).text == "Identical text"


def test_parallel_papers_publish_all_text_and_keywords(nest, monkeypatch):
    parents = [f"P{i:07}" for i in range(16)]
    started = Barrier(len(parents), timeout=10)
    item = Attachment("MAIN0001", "main", "", text="Keywords: nocturnal birds\n\nText on owls.")

    def originals(*args):
        started.wait()
        return [item]

    monkeypatch.setattr(nest, "originals", originals)

    def index_paper(key):
        record = dict(title=key, date="2010", collections=[], files=[item])
        index.update_one(nest, key, record)

    with ThreadPoolExecutor(len(parents)) as pool:
        list(pool.map(index_paper, parents))
    with closing(sqlite3.connect(index.path_for(nest, LIB))) as db:
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert set(db.execute("SELECT parent,keywords FROM metadata")) == {
            (key, "nocturnal birds") for key in parents
        }
        matches = db.execute("SELECT parent FROM blocks WHERE blocks MATCH 'owls'").fetchall()
        assert sorted(key for (key,) in matches) == parents


@pytest.mark.parametrize("change", ["remove_field", "delete", "replace_pdf"])
def test_catalog_edit_wins_during_tokenization(nest, monkeypatch, change):
    parent = "PARENT01"
    path = nest.source.folder / (parent + ".json")
    item = Attachment("MAIN0001", "main", "", text="Outdated excerpt.")
    files = [dict(key=item.key, path="sample.pdf", stamp=[1, 2])]
    initial = dict(title="First", date="2015", collections=[], tags=["Wetlands"], files=files)
    save_json(path, initial)
    index.sync_metadata(nest, {parent: initial})
    record = dict(initial, membership=files, files=[item], card_valid=False)
    updated = dict(initial)
    if change == "remove_field":
        del updated["tags"]
    elif change == "delete":
        updated = dict(deleted=True)
    else:
        updated["files"] = [dict(files[0], stamp=[42, 43])]
    tokenizing, resume = Event(), Event()
    tokens = index.tokens

    def hold(text):
        if text == item.text:
            tokenizing.set()
            assert resume.wait(10)
        return tokens(text)

    monkeypatch.setattr(index, "tokens", hold)
    monkeypatch.setattr(nest, "originals", lambda *args: [item])
    with ThreadPoolExecutor(2) as pool:
        old = pool.submit(index.update_one, nest, parent, record)
        try:
            assert tokenizing.wait(10)
            save_json(path, updated)
            pool.submit(index.sync_metadata, nest, {parent: updated}).result(timeout=5)
        finally:
            resume.set()
        with pytest.raises(Problem, match="source_changed_during_sync"):
            old.result(timeout=5)
    with closing(sqlite3.connect(index.path_for(nest, LIB))) as db:
        assert not db.execute("SELECT 1 FROM blocks WHERE eid IS NOT NULL").fetchone()
        assert (
            db.execute("SELECT tags FROM metadata").fetchall()
            == {
                "remove_field": [("[]",)],
                "delete": [],
                "replace_pdf": [('["Wetlands"]',)],
            }[change]
        )
