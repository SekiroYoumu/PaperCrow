"""Local PDF extraction never hands the children a reader, a database or a cloud token."""

import os
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from unittest.mock import patch

import pytest
from reportlab.pdfgen.canvas import Canvas

from papercrow import parsers, pdf_workers
from papercrow.source import Problem


def document(path, label):
    canvas = Canvas(str(path))
    if label:
        canvas.drawString(70, 740, label)
    canvas.showPage()
    canvas.save()
    return path


def test_bounded_processes_match_local_text_and_close(tmp_path):
    files = [document(tmp_path / f"正文 {i}.pdf", f"Experiment {i}") for i in range(8)]
    expected = [parsers.parse(f, None, None, {"parser": "embedded"}) for f in files]
    start = threading.Barrier(len(files))
    with closing(pdf_workers.PDFWorkers()) as workers:
        settings = {"parser": "embedded", "pdf_workers": workers}
        assert not any(workers._idle)

        def parse(path):
            start.wait(timeout=10)
            return parsers.parse(path, None, None, settings)

        with (
            patch("papercrow.pdf.document", side_effect=AssertionError("parent extraction")),
            ThreadPoolExecutor(len(files)) as threads,
        ):
            assert list(threads.map(parse, files)) == expected
            assert parse_again(workers, files[0]) == expected[0]
        children = list(workers._idle)
        assert len({c.pid for c in children}) == 2
        assert all(c.poll() is None and c.pid != os.getpid() for c in children)
    assert all(c.poll() == 0 for c in children)
    with pytest.raises(Problem, match="parser_failed"):
        workers.parse(files[0])
    workers.close()


def parse_again(workers, path):
    with patch.object(pdf_workers, "_launch", side_effect=AssertionError("should reuse")):
        return workers.parse(path)


def test_invalid_and_scanned_documents_keep_error_codes_and_worker(tmp_path):
    broken = tmp_path / "bad.pdf"
    broken.write_bytes(b"bad")
    blank = document(tmp_path / "blank.pdf", "")
    good = document(tmp_path / "good.pdf", "Available")
    with closing(pdf_workers.PDFWorkers()) as workers:
        with pytest.raises(Problem, match="invalid_pdf"):
            workers.parse(broken)
        with pytest.raises(Problem, match="ocr_required"):
            parse_again(workers, blank)
        assert "Available" in parse_again(workers, good)[0]


def test_idle_worker_loss_does_not_fail_next_document(tmp_path):
    path = document(tmp_path / "idle.pdf", "Still readable")
    with closing(pdf_workers.PDFWorkers()) as workers:
        first = workers.parse(path)
        child = workers._idle[-1]
        child.kill()
        child.wait(timeout=5)
        assert workers.parse(path) == first
        assert workers._idle[-1] is not child


def test_launch_failure_falls_back_once_without_upload(tmp_path):
    path = document(tmp_path / "local.pdf", "Available")
    with (
        closing(pdf_workers.PDFWorkers()) as workers,
        patch.object(pdf_workers, "_launch", side_effect=OSError) as launch,
        patch.object(parsers, "cloud", side_effect=AssertionError("unexpected upload")),
    ):
        for _ in range(2):
            assert "Available" in workers.parse(path)[0]
        launch.assert_called_once()


def child_script(command):
    # Bypass the Windows venv launcher so kill() targets the sleeping process itself.
    return subprocess.Popen(
        [sys._base_executable, "-I", "-c", "import sys,time; print('ready',flush=True); " + command],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


@pytest.mark.parametrize(
    ("script", "reason"),
    [("sys.stdin.readline(); sys.exit(1)", "parser_failed"), ("time.sleep(30)", "parser_timeout")],
)
def test_crash_or_timeout_drops_one_worker_without_retry_in_host(tmp_path, script, reason):
    path = document(tmp_path / "retry.pdf", "Next")
    with closing(pdf_workers.PDFWorkers(timeout=2)) as workers:
        process = child_script(script)
        with (
            patch.object(pdf_workers, "_launch", return_value=process),
            patch("papercrow.pdf.document", side_effect=AssertionError("parent retry")),
            pytest.raises(Problem, match=reason),
        ):
            workers.parse(path)
        assert process.poll() is not None
        workers.timeout = 30
        assert "Next" in workers.parse(path)[0]


def test_close_unblocks_active_and_waiting_calls(tmp_path):
    launched = threading.Event()
    children = []

    def launch():
        child = child_script("time.sleep(30)")
        children.append(child)
        if len(children) == 2:
            launched.set()
        return child

    with (
        patch.object(pdf_workers, "_launch", side_effect=launch),
        ThreadPoolExecutor(5) as threads,
        closing(pdf_workers.PDFWorkers()) as workers,
    ):
        futures = [threads.submit(workers.parse, tmp_path / "queued.pdf") for _ in range(5)]
        assert launched.wait(5)
        workers.close()
        for f in futures:
            with pytest.raises(Problem, match="parser_failed"):
                f.result(timeout=5)
        assert len(children) == 2 and all(c.poll() is not None for c in children)
