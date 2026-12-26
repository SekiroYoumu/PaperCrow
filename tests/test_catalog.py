import asyncio
import json
import time
from threading import Thread

import pytest
from reportlab.pdfgen.canvas import Canvas

from papercrow import attachment_roles, cards, parsers
from papercrow.home import Home
from papercrow.pairing import save_json
from papercrow.recall import recall
from papercrow.shelf import LIB

OLD, NEW, EMPTY = "PARENT01", "PARENT02", "PARENT03"
A, B = "a" * 32, "b" * 32


def library(root):
    save_json(root / "context.json", dict(data=str(root), library=1, session="lab", parent=OLD))
    h = Home(root)
    for uid in (A, B):
        h.grants[uid] = dict(
            id=uid, client="test", project="test", delegate=False, write=False, online=False
        )
    return h


def pdf(root, key, text="Powder flow at 220 rpm under fixed torque."):
    path = root / (key + ".pdf")
    c = Canvas(str(path))
    c.drawString(40, 680, "Abstract. " + text)
    c.save()
    return dict(
        key=key,
        filename=path.name,
        title="Main article",
        path=str(path),
        stamp=[path.stat().st_size, path.stat().st_mtime_ns // 1000000],
    )


def publish(h, key, **kw):
    data = dict(
        title="An old article",
        doi="10.9999/" + key,
        collections=[],
        date="2017",
        files=[],
        cohort="incoming" if key == NEW else "existing",
    )
    save_json(h.catalog.folder / (key + ".json"), data | kw)


def test_catalog_has_no_pdf_or_reader_path(tmp_path, monkeypatch):
    h = library(tmp_path)
    publish(h, OLD, files=[pdf(tmp_path, "MAIN0001")])
    publish(h, EMPTY)
    publish(h, NEW, files=[dict(key="LOST0001", filename="missing.pdf", path="")])

    def forbidden(*args, **kwargs):
        pytest.fail("metadata opened a PDF or requested a reader")

    for obj, name in (
        (attachment_roles, "local"),
        (attachment_roles, "read_front"),
        (parsers, "parse"),
        (h.nest, "ingest"),
        (h.nest.plugin, "load"),
        (cards, "build"),
        (h, "reader"),
        (h.catalog, "fetch"),
        (h.nest, "originals"),
    ):
        monkeypatch.setattr(obj, name, forbidden)
    h.sync_catalog()
    assert h.shelf.next(OLD) is None
    assert h.panel()["job"] == "catalog"
    assert len(h.catalog.inventory(LIB)) == 3
    assert recall(h.nest, "10.9999/PARENT01")["coverage"] == dict(metadata=3, fulltext=0)
    assert recall(h.nest, "10.9999/PARENT02")["items"][0]["pdf"] == "unavailable"
    assert recall(h.nest, "10.9999/PARENT03")["items"][0]["pdf"] == "none"
    assert not list(h.nest.objects.iterdir())


def test_metadata_retains_only_live_blocks_and_cards(tmp_path, monkeypatch):
    h = library(tmp_path)
    main = pdf(tmp_path, "MAIN0001")
    publish(h, OLD, files=[main])
    h.sync_catalog()
    h.shelf.enqueue(OLD, "manual")
    assert h.shelf.run(OLD)["state"] == "ready"

    def forbidden(*args):
        pytest.fail("metadata refreshed text")

    monkeypatch.setattr(h.nest, "originals", forbidden)
    monkeypatch.setattr(attachment_roles, "local", forbidden)
    publish(h, OLD, files=[main], title="New title", tags=["capillary"])
    h.sync_catalog()
    hit = recall(h.nest, "New title")["items"][0]
    assert hit["card_kind"] == "excerpt" and hit["readable"]
    assert recall(h.nest, "torque")["items"][0]["id"]
    assert h.shelf.next("") is None
    publish(h, OLD, files=[main, dict(key="SUPP0001", path="", filename="si.pdf")])
    h.sync_catalog()
    assert recall(h.nest, "torque")["items"][0]["id"]
    publish(h, OLD, files=[main | dict(stamp=[1, 2])])
    h.sync_catalog()
    assert not recall(h.nest, "torque")["items"]
    publish(h, OLD)
    h.sync_catalog()
    assert recall(h.nest, mode="discover")["coverage"]["metadata"] == 1
    publish(h, OLD, deleted=True)
    h.sync_catalog()
    assert not recall(h.nest, mode="discover")["items"]


def test_concurrent_foreground(tmp_path, monkeypatch):
    h = library(tmp_path)
    publish(h, OLD, files=[pdf(tmp_path, "MAIN0001")])
    h.sync_catalog()
    count = []
    parse = parsers.parse

    def wrapped(*args, **kw):
        count.append(1)
        time.sleep(0.15)
        return parse(*args, **kw)

    monkeypatch.setattr(parsers, "parse", wrapped)
    worker = Thread(target=h.work, daemon=True)
    worker.start()

    async def query(uid):
        packet = dict(op="call", name="locate", arguments=dict(parent=OLD, query="torque"))
        result = await h.dispatch(uid, packet)
        return json.loads(result["contents"][0]["text"])["hits"][0]

    async def both():
        x, y = await asyncio.gather(query(A), query(B))
        assert x == y == await query(B)

    try:
        asyncio.run(both())
        assert count == [1]
    finally:
        h.stop.set()
        worker.join(5)
