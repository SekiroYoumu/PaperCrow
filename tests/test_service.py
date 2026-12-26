"""The service must outlive short heartbeat gaps, but not its Zotero session."""

import json
import os
import subprocess
import sys
import time
from contextlib import closing
from threading import Thread
from types import SimpleNamespace

import pytest

from papercrow import home
from papercrow.pairing import save_json


def beat(root, session, closed=False):
    save_json(root / "context.json", dict(data=str(root), library=1, session=session, closed=closed))


def wait_for_file(path, owner_alive):
    deadline = time.monotonic() + 10
    while not path.exists():
        assert owner_alive(), f"Service exited before writing {path.name}"
        assert time.monotonic() < deadline, f"Timed out waiting for {path.name}"
        time.sleep(0.025)


def test_old_watch_cannot_claim_the_next_session(tmp_path, monkeypatch):
    beat(tmp_path, "first")
    service = home.Home(tmp_path)
    monkeypatch.setattr(service, "listen", lambda: None)
    monkeypatch.setattr(service, "work", lambda: None)
    view = tmp_path / "view.json"
    watch = Thread(target=service.watch, daemon=True)
    watch.start()
    try:
        wait_for_file(view, watch.is_alive)
        # A fast relaunch can overwrite closed=true between two polls.
        beat(tmp_path, "second")
        watch.join(3)
        assert not watch.is_alive() and service.stop.is_set()
        assert json.loads(view.read_text("utf8"))["session"] == "first"
    finally:
        beat(tmp_path, "second", closed=True)
        watch.join(3)


def test_worker_pauses_and_resumes_on_the_next_heartbeat(tmp_path, monkeypatch):
    beat(tmp_path, "active")
    service = home.Home(tmp_path)
    service.session = "active"
    key = "PARENT01"
    save_json(service.catalog.folder / (key + ".json"), dict(deleted=True))
    service.shelf.enqueue(key, "1")
    stale = time.time() - 60
    os.utime(tmp_path / "context.json", (stale, stale))

    # Advance two worker ticks without relying on OS thread scheduling.
    ticks = iter(["stale", "awake", "stop"])

    def wait(_):
        tick = next(ticks)
        if tick == "awake":
            assert service.shelf.next("") == key
            beat(tmp_path, "active")
        return tick == "stop"

    monkeypatch.setattr(service.stop, "wait", wait)
    service.work()
    assert service.nest.one("SELECT state FROM jobs WHERE parent=?", (key,))[0] == "empty"


def test_bulk_tombstones_retire_old_jobs_without_reading(tmp_path):
    beat(tmp_path, "active")
    service = home.Home(tmp_path)
    paths = [service.catalog.folder / f"B{i:07}.json" for i in range(3)]
    for path in paths:
        save_json(path, dict(deleted=True))
        # Rows from v0.6.1 use the file timestamp as a string.
        service.shelf.enqueue(path.stem, str(path.stat().st_mtime_ns))
    with closing(service.nest.connect()) as db, db:
        db.execute("UPDATE jobs SET state='ready'")
    os.utime(paths[1], (1000000000, 1000000000))
    service.sync_catalog()
    with closing(service.nest.connect()) as db:
        assert not db.execute("SELECT 1 FROM jobs").fetchone()
        assert db.execute("SELECT count(*) FROM catalog_state WHERE cohort='deleted'").fetchone()[0] == 3


def test_busy_view_file_retries_the_receipt_without_replaying_command(tmp_path, monkeypatch):
    beat(tmp_path, "test")
    service = home.Home(tmp_path)
    monkeypatch.setattr(service, "listen", lambda: None)
    monkeypatch.setattr(service, "work", lambda: None)
    save_json(tmp_path / "commands" / "one.json", dict(session="test", expires=time.time() + 60))
    processed = []
    monkeypatch.setattr(service, "command", lambda c: processed.append(c) or "saved")
    writes = []

    def save(path, data):
        assert path.name == "view.json"
        writes.append(data)
        if len(writes) == 1:
            raise PermissionError()
        service.stop.set()

    monkeypatch.setattr(home, "save_json", save)
    service.watch()
    assert len(processed) == 1
    assert writes[1]["receipts"]["one"] == dict(ok=True, message="saved")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows service file lock")
def test_successor_retries_real_lock_during_rapid_restart(tmp_path):
    import msvcrt

    beat(tmp_path, "second")
    # Observe the second native lock attempt. The first must have failed, even
    # on machines where a cold interpreter takes several seconds to start.
    script = """
import runpy, sys
from pathlib import Path
attempts = 0
def observe(event, args):
    global attempts
    if event == "msvcrt.locking":
        attempts += 1
        if attempts == 2:
            (Path(sys.argv[1]) / "retry").touch()
sys.addaudithook(observe)
runpy.run_module("papercrow.home", run_name="__main__")
"""
    with (tmp_path / "home.lock").open("a+b") as old:
        msvcrt.locking(old.fileno(), msvcrt.LK_NBLCK, 1)
        child = subprocess.Popen([sys.executable, "-B", "-c", script, str(tmp_path), "second"])
        try:
            wait_for_file(tmp_path / "retry", lambda: child.poll() is None)
            msvcrt.locking(old.fileno(), msvcrt.LK_UNLCK, 1)
            view = tmp_path / "view.json"
            wait_for_file(view, lambda: child.poll() is None)
            assert json.loads(view.read_text("utf8"))["session"] == "second"
            beat(tmp_path, "second", closed=True)
            assert child.wait(5) == 0
        finally:
            if child.poll() is None:
                child.terminate()
                child.wait(5)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows service file lock")
def test_contended_lock_has_a_deadline(tmp_path, monkeypatch):
    import msvcrt

    def busy(*args):
        raise OSError("lock held")

    beat(tmp_path, "next")
    monkeypatch.setattr(sys, "argv", ["papercrow.home", str(tmp_path), "next"])
    monkeypatch.setattr(msvcrt, "locking", busy)
    clock = SimpleNamespace(monotonic=iter(range(20)).__next__, sleep=lambda _: None)
    monkeypatch.setattr(home, "time", clock)
    home.main()
    fault = json.loads((tmp_path / "fault.json").read_text("utf8"))
    assert fault["session"] == "next" and fault["error"] == "service_busy"
    assert not (tmp_path / "view.json").exists()
