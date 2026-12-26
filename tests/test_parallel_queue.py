"""Exercise the Zotero dispatch loop without keys, user data or external services."""

import asyncio
import json
import threading
import time
from contextlib import closing, contextmanager
from unittest.mock import patch

import pytest
from reportlab.pdfgen.canvas import Canvas

from papercrow import mineru_queue
from papercrow.home import Home
from papercrow.nest import fingerprint
from papercrow.pairing import save_json
from papercrow.reader import MockReader
from papercrow.source import Problem
from papercrow.work_queue import CardWindow

OPTIONS = dict(parser="embedded", reader=True, existing="cards", incoming="demand", max_chars=12000)


def wait_until(f):
    end = time.monotonic() + 10
    while not f():
        assert time.monotonic() < end
        time.sleep(0.02)


def tick(h):
    with patch.object(h.stop, "wait", side_effect=[False, True]):
        h.work()


@pytest.fixture
def lab(tmp_path, monkeypatch):
    save_json(tmp_path / "context.json", dict(session="lab", data=str(tmp_path), library=1))
    monkeypatch.setattr("papercrow.home.stored", lambda _: "test")

    async def forbid(*args, **kwargs):
        raise AssertionError("Unexpected HTTP call")

    monkeypatch.setattr("httpx.AsyncClient.send", forbid)
    return Home(tmp_path)


def prepare(h, size, *, si=False):
    files = {}
    for n in range(size):
        key = f"P{n:07}"
        rows = []
        for prefix in ("M", "S") if si else ("M",):
            item = f"{prefix}{n:07}"
            path = h.root / (item + ".pdf")
            c = Canvas(str(path))
            c.drawString(72, 670, f"Study {n} reported a rotation speed of 220 rpm.")
            c.save()
            stamp = [path.stat().st_size, path.stat().st_mtime_ns // 1000000]
            rows.append(
                dict(
                    key=item,
                    title="PDF" if prefix == "M" else "Supporting information",
                    filename=path.name,
                    path=str(path),
                    stamp=stamp,
                )
            )
            files.setdefault(key, {})[item] = stamp
        save_json(
            h.catalog.folder / (key + ".json"),
            dict(title=f"Study {n}", collections=[], date="2019", cohort="existing", files=rows),
        )
    h.sync_catalog()
    command = dict(
        action="settings", options=OPTIONS, confirm_existing=True, confirm_inferred=True, files=files
    )
    h.command(command)
    h.sync_catalog()
    return command


@contextmanager
def dispatch(h):
    worker = threading.Thread(target=h.work, daemon=True)
    worker.start()
    try:
        yield
    finally:
        h.stop.set()
        worker.join(4)
        assert not worker.is_alive()


@pytest.mark.parametrize("paused", [False, True])
def test_eight_parallel_reads_reserve_foreground_and_pause(lab, monkeypatch, paused):
    grant = prepare(lab, 11)
    entered = []
    gate = threading.Event()

    async def read(self, messages):
        entered.append(json.loads(messages[1]["content"])[0]["text"])
        assert gate.wait(10)
        return await MockReader().complete(messages)

    monkeypatch.setattr("papercrow.home.ChatReader.complete", read)
    with dispatch(lab):
        try:
            wait_until(lambda: len(entered) == 8)
            q = lab.queue_status()
            assert q["running"] == 8 and q["waiting"] == 3
            # A foreground request can read a different paper during saturation.
            if paused:
                lab.command(dict(action="pause", paused=True))
            with closing(lab.nest.connect()) as db:
                key = db.execute("SELECT parent FROM jobs WHERE state='pending' LIMIT 1").fetchone()[0]
            assert asyncio.run(lab.prepare_text(key, None)) is None
            assert lab.queue_status()["excerpt"] == 1
            assert len(entered) == 8
            lab.command(dict(action="pause", paused=True))
        finally:
            gate.set()
        wait_until(lambda: not lab.active)
        assert lab.queue_status()["ai"] == 8
        lab.command(dict(action="pause", paused=False))
        lab.sync_catalog()
        wait_until(lambda: lab.queue_status()["ai"] == 11 and not lab.active)
        assert len(entered) == len(set(entered)) == 11
        assert lab.card_estimate(grant["files"]) == dict(skip=11, calls=0)


def test_pause_between_main_and_si_then_restart(lab, monkeypatch):
    prepare(lab, 1, si=True)
    calls = []

    async def read(self, messages):
        role = json.loads(messages[1]["content"])[0]["role"]
        calls.append(role)
        if role == "main":
            lab.command(dict(action="pause", paused=True))
        return await MockReader().complete(messages)

    monkeypatch.setattr("papercrow.home.ChatReader.complete", read)
    tick(lab)
    assert calls == ["main"]
    assert lab.queue_status()["waiting"] == 1
    assert lab.nest.one("SELECT count(*) FROM leaves", ())[0] == 1
    restarted = Home(lab.root)
    tick(restarted)
    assert calls == ["main"]
    restarted.command(dict(action="pause", paused=False))
    tick(restarted)
    assert calls == ["main", "supplement"]
    assert restarted.queue_status()["ai"] == 1


def test_lost_reply_requires_explicit_refill_but_other_leaves_survive(lab, monkeypatch):
    grant = prepare(lab, 1, si=True)
    calls = []

    async def read(self, messages):
        calls.append(json.loads(messages[1]["content"])[0]["role"])
        if len(calls) == 2:
            raise TimeoutError
        return await MockReader().complete(messages)

    monkeypatch.setattr("papercrow.home.ChatReader.complete", read)
    tick(lab)
    assert calls == ["main", "supplement"]
    # Simulate loss of the host after sending SI but before saving the result.
    with closing(lab.nest.connect()) as db, db:
        db.execute(
            "UPDATE jobs SET state='running',details=?",
            (json.dumps(dict(cohort="existing", policy="cards")),),
        )
        db.execute("DELETE FROM cards")
    h = Home(lab.root)
    tick(h)
    assert calls == ["main", "supplement"]
    assert "card_unconfirmed" in h.nest.one("SELECT details FROM jobs", ())[0]
    assert h.card_estimate(grant["files"]) == dict(skip=0, calls=1)
    h.command(grant)
    h.sync_catalog()
    tick(h)
    assert calls == ["main", "supplement", "supplement"]
    assert h.queue_status()["failed"] == 0
    assert h.nest.one("SELECT count(*) FROM card_sends", ())[0] == 0


def test_overload_halves_the_shared_window_once_per_burst(monkeypatch):
    now = [100.0]
    monkeypatch.setattr("papercrow.work_queue.time", type("Clock", (), {"monotonic": lambda: now[0]}))
    w = CardWindow()
    assert w.capacity() == 8
    for _ in range(200):
        with w.slot(lambda: None):
            pass
    assert w.capacity() == 16
    with pytest.raises(Problem), w.slot(lambda: None):
        raise Problem("model_rate_limited")
    assert w.capacity() == 0
    w.report("model_busy", 0.5)
    now[0] += 2
    assert w.capacity() == 8
    w.report("model_timeout", 60)
    now[0] += 4
    assert w.capacity() == 4
    for _ in range(4):
        w.report("", 4)
    assert w.capacity() == 5


def test_cancelled_policy_after_claim_does_not_send(lab, monkeypatch):
    prepare(lab, 4)
    calls = []
    original = lab.shelf.build_leaf

    def cancel(*args):
        lab.command(dict(action="settings", options=dict(OPTIONS, existing="demand")))
        return original(*args)

    async def read(self, messages):
        calls.append(1)
        return await MockReader().complete(messages)

    monkeypatch.setattr(lab.shelf, "build_leaf", cancel)
    monkeypatch.setattr("papercrow.home.ChatReader.complete", read)
    tick(lab)
    assert not calls
    assert lab.nest.one("SELECT count(*) FROM card_sends", ())[0] == 0


def test_rate_limited_request_is_not_replayed(lab, monkeypatch):
    prepare(lab, 1)
    calls = []

    async def reject(self, messages):
        calls.append(1)
        raise Problem("model_rate_limited")

    monkeypatch.setattr("papercrow.home.ChatReader.complete", reject)
    tick(lab)
    assert lab.window.limit == 4 and lab.queue_status()["failed"] == 1
    tick(lab)
    assert calls == [1]


def test_upgrade_holds_only_the_legacy_paper_with_no_receipt(lab, monkeypatch):
    grant = prepare(lab, 2)
    with closing(lab.nest.connect()) as db, db:
        db.execute("DROP TABLE card_sends")
        db.execute("UPDATE jobs SET state='running' WHERE parent='P0000000'")
    h = Home(lab.root)
    calls = []

    async def read(self, messages):
        calls.append(json.loads(messages[1]["content"])[0]["text"])
        return await MockReader().complete(messages)

    monkeypatch.setattr("papercrow.home.ChatReader.complete", read)
    tick(h)
    assert len(calls) == 1 and "Study 1" in calls[0]
    assert h.queue_status()["failed"] == 1
    # A new attachment cannot clear the migrated paper's unknown delivery status.
    data = h.catalog.record("P0000000")
    si = dict(data["files"][0], key="SUPP0001", title="Supporting information")
    data["files"].append(si)
    save_json(h.catalog.folder / "P0000000.json", data)
    h.sync_catalog()
    tick(h)
    assert len(calls) == 1
    h.command(grant)
    h.sync_catalog()
    tick(h)
    assert len(calls) == 2 and "Study 0" in calls[1]
    assert h.queue_status()["ai"] == 2


def test_mineru_upload_lane_is_bounded_and_checks_each_approved_file(lab, monkeypatch):
    grant = prepare(lab, 5)
    uploads = []
    proceed = threading.Event()

    def cloud(pdf, work, timeout, *, managed):
        assert managed
        mineru_queue.confirm()
        uploads.append(pdf.read_bytes())
        assert proceed.wait(10)
        mineru_queue.confirm()
        (work / "full.md").write_text("A cloud text snapshot.", encoding="utf8")

    monkeypatch.setattr("papercrow.parsers.cloud", cloud)
    opts = dict(OPTIONS, parser="mineru", existing="index", reader=False)
    lab.command(dict(action="settings", options=opts))
    lab.sync_catalog()
    for _ in range(3):
        tick(lab)
    assert not uploads and lab.queue_status()["fulltext"] == 5
    for parent in grant["files"]:
        save_json(
            lab.root / "context.json", dict(session="lab", data=str(lab.root), library=1, parent=parent)
        )
        item = lab.nest.members("users/0", parent)[0]
        lab.command(
            dict(
                action="parse_pdf",
                parent=parent,
                confirm=True,
                file=item.key,
                role=item.role,
                stamp=fingerprint(item),
            )
        )
    with dispatch(lab):
        try:
            wait_until(lambda: len(uploads) == 4)
            assert lab.queue_status()["running"] == 4 and lab.queue_status()["waiting"] == 1
        finally:
            proceed.set()
        wait_until(lambda: not lab.active and not lab.queue_status()["waiting"])
    assert len(set(uploads)) == 5
    assert lab.nest.one("SELECT count(*) FROM files WHERE backend='cloud'", ())[0] == 5


def test_metadata_edit_cannot_launch_duplicate_during_read(lab, monkeypatch):
    prepare(lab, 1, si=True)
    calls = []

    async def update(self, messages):
        calls.append(json.loads(messages[1]["content"])[0]["role"])
        data = lab.catalog.record("P0000000")
        save_json(lab.catalog.folder / "P0000000.json", dict(data, title="A corrected title"))
        lab.sync_catalog()
        assert lab.queue_status()["waiting"] == 0
        return await MockReader().complete(messages)

    monkeypatch.setattr("papercrow.home.ChatReader.complete", update)
    tick(lab)
    lab.sync_catalog()
    tick(lab)
    assert calls == ["main", "supplement"]
    assert lab.nest.one("SELECT count(*) FROM card_sends", ())[0] == 0
    assert lab.queue_status()["ai"] == 1


@pytest.mark.parametrize("keep_si", [True, False])
def test_refill_during_si_checks_only_the_attachment_about_to_be_sent(lab, monkeypatch, keep_si):
    grant = prepare(lab, 1, si=True)
    build = lab.shelf.build_leaf
    calls = []

    async def read(self, messages):
        calls.append(json.loads(messages[1]["content"])[0]["role"])
        return await MockReader().complete(messages)

    def refill(parent, data, doc, reader, manual):
        if doc.item.role == "supplement":
            if not keep_si:
                grant["files"][parent].pop(doc.item.key)
            lab.command(grant)
            assert "M0000000" not in lab.settings["approved_files"].get(parent, {})
        return build(parent, data, doc, reader, manual)

    monkeypatch.setattr("papercrow.home.ChatReader.complete", read)
    monkeypatch.setattr(lab.shelf, "build_leaf", refill)
    tick(lab)
    assert calls == (["main", "supplement"] if keep_si else ["main"])
    assert lab.queue_status()["ai"] == 1
