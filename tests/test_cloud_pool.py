"""MinerU queue tests use neither a profile nor a real service."""

import io
import threading
from concurrent.futures import ThreadPoolExecutor
from zipfile import ZipFile

import httpx
import pytest

from papercrow import mineru_queue as queue
from papercrow import parsers
from papercrow.source import Problem


class Clock:
    now = 0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(queue, "time", clock)
    monkeypatch.setattr(parsers, "time", clock)
    monkeypatch.setattr(queue, "submissions", queue.Window(50))
    monkeypatch.setattr(queue, "queries", queue.Window(1000))
    monkeypatch.setattr(parsers, "stored", lambda service: "test")
    monkeypatch.setattr(parsers, "mineru_key", lambda: "test")
    return clock


def simulate(monkeypatch, handle):
    archive = io.BytesIO()
    with ZipFile(archive, "w") as output:
        output.writestr("result/full.md", "Sample text")

    def respond(req):
        result = handle(req)
        if result is not None:
            return result
        if req.method == "POST":
            data = {"batch_id": "a1", "file_urls": ["https://test.invalid/input"]}
        elif req.url.host == "mineru.net":
            assert req.url.path == "/api/v4/extract-results/batch/a1"
            data = {"extract_result": [{"state": "done", "full_zip_url": "https://test.invalid/output"}]}
        else:
            assert "authorization" not in req.headers
            return httpx.Response(200, content=archive.getvalue() if req.method == "GET" else b"")
        return httpx.Response(200, json={"code": 0, "data": data})

    client = httpx.Client
    monkeypatch.setattr(
        parsers.httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(respond), **kw)
    )


def run(folder, seconds=60):
    pdf = folder / "input.pdf"
    pdf.write_bytes(b"fixture")
    parsers.cloud(pdf, folder, seconds, managed=True)


def test_two_independent_rolling_limits_and_total_deadline(clock):
    for _ in range(49):
        queue.submissions.reserve(180)
    clock.sleep(12)
    queue.submissions.reserve(180)
    for _ in range(1000):
        queue.queries.reserve(180)
    assert clock.now == 12
    with pytest.raises(Problem, match="parser_timeout"):
        queue.submissions.reserve(22)
    assert clock.now == 22
    queue.submissions.reserve(180)
    assert clock.now == 60
    queue.queries.reserve(180)
    assert clock.now == 72


def test_four_workers_overlap_without_sharing_consent(clock, tmp_path, monkeypatch):
    barrier = threading.Barrier(4, timeout=5)

    def handle(req):
        if req.method == "PUT":
            barrier.wait()

    def worker(n):
        checks = []
        work = tmp_path / str(n)
        work.mkdir()
        with queue.upload_guard(lambda: checks.append(threading.get_ident())):
            run(work)
        queue.confirm()  # The callback must not leak to the worker's next task.
        assert checks == [threading.get_ident()] * 2
        assert (work / "full.md").read_text() == "Sample text"

    simulate(monkeypatch, handle)
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(worker, range(4)))
    assert len(queue.submissions.starts) == len(queue.queries.starts) == 4


def test_revocation_after_admission_prevents_put(clock, tmp_path, monkeypatch):
    sent = []
    simulate(monkeypatch, lambda req: sent.append(req.method))

    def check():
        if sent:
            raise Problem("select_again")

    with queue.upload_guard(check), pytest.raises(Problem, match="select_again"):
        run(tmp_path)
    assert sent == ["POST"]


def test_key_change_after_reservation_prevents_put(clock, tmp_path, monkeypatch):
    sent = []
    simulate(monkeypatch, lambda req: sent.append(req.method))
    monkeypatch.setattr(parsers, "stored", lambda service: "changed" if sent else "test")
    with pytest.raises(Problem, match="select_again"):
        run(tmp_path)
    assert sent == ["POST"]


def test_queue_full_rechecks_permission_after_wait(clock, tmp_path, monkeypatch):
    sent = []

    def handle(req):
        sent.append(req.method)
        return httpx.Response(200, json={"code": -60009})

    def check():
        if clock.now > 0:
            raise Problem("select_again")

    simulate(monkeypatch, handle)
    with queue.upload_guard(check), pytest.raises(Problem, match="select_again"):
        run(tmp_path)
    assert sent == ["POST"] and clock.now == 2


def test_stop_during_throttle_prevents_reservation(clock, tmp_path, monkeypatch):
    simulate(monkeypatch, lambda req: pytest.fail("unexpected request"))
    queue.submissions.delay(20)
    stop = threading.Event()
    monkeypatch.setattr(stop, "wait", lambda delay: stop.set())
    with queue.upload_guard(None, stop=stop), pytest.raises(Problem, match="delegation_changed"):
        run(tmp_path)
    assert not queue.submissions.starts


def test_rate_limit_then_poll_recovers_without_resubmitting(clock, tmp_path, monkeypatch):
    sent = []

    def handle(req):
        sent.append((req.method, clock.now))
        if len(sent) == 1:
            return httpx.Response(429, headers={"Retry-After": "7"})
        if len(sent) == 4:
            raise httpx.ReadTimeout("lost poll")
        if len(sent) == 5:
            return httpx.Response(503)
        if len(sent) == 6:
            return httpx.Response(
                200, json={"code": 0, "data": {"extract_result": [{"state": "pending"}]}}
            )

    simulate(monkeypatch, handle)
    run(tmp_path)
    assert sent == [
        ("POST", 0),
        ("POST", 7),
        ("PUT", 7),
        ("GET", 7),
        ("GET", 9),
        ("GET", 13),
        ("GET", 15),
        ("GET", 15),
    ]


@pytest.mark.parametrize("failure", ["POST", "PUT"])
def test_uncertain_submission_or_transfer_is_never_replayed(failure, clock, tmp_path, monkeypatch):
    sent = []

    def handle(req):
        sent.append(req.method)
        if req.method == failure:
            raise httpx.ReadTimeout("cannot know if server accepted it")

    simulate(monkeypatch, handle)
    with pytest.raises(httpx.ReadTimeout):
        run(tmp_path)
    assert sent == (["POST"] if failure == "POST" else ["POST", "PUT"])
