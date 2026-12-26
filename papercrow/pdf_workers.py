"""Two lazy PDFium processes for the Zotero queue. Only the parent publishes results."""

import json
import os
import subprocess
import sys
import threading
from contextlib import suppress
from pathlib import Path

from .parsers import parse
from .source import Problem


def _extract(pdf):
    return parse(pdf, None, None, {"parser": "embedded"})


def _serve():
    # Fail before the startup handshake if the native library is unavailable.
    from . import pdf  # noqa: F401

    out = sys.stdout.buffer
    out.write(b"ready\n")
    out.flush()
    for line in sys.stdin.buffer:
        try:
            result = _extract(Path(json.loads(line)))
        except Problem as exc:
            result = str(exc)
        except Exception:
            result = "parser_failed"
        out.write(json.dumps(result, ensure_ascii=False).encode("utf8") + b"\n")
        out.flush()
        del result


def _launch():
    # Zotero runs pythonw.exe. Use its matching, hidden console interpreter for pipes.
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe":
        exe = exe.with_name("python.exe")
    return subprocess.Popen(
        [str(exe), "-I", "-m", "papercrow.pdf_workers"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        env={
            k: v for k, v in os.environ.items() if k.upper() in {"SYSTEMROOT", "WINDIR", "TEMP", "TMP"}
        },
    )


def _discard(child):
    # EOF lets an idle interpreter release PDFium and exit normally.
    with suppress(OSError):
        child.stdin.close()
    try:
        child.wait(timeout=0.5)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait()
    child.stdout.close()


class PDFWorkers:
    def __init__(self, timeout=300):
        self.timeout = timeout
        self._lock = threading.Condition()
        self._idle = [None, None]
        self._active = set()
        self._closed = False
        self._unavailable = False

    def parse(self, pdf):
        with self._lock:
            self._lock.wait_for(lambda: self._idle or self._closed)
            if self._closed:
                raise Problem("parser_failed")
            child = self._idle.pop()
            if child is not None and child.poll() is not None:
                _discard(child)
                child = None
            starting = child is None
            if starting and not self._unavailable:
                try:
                    child = _launch()
                except OSError:
                    self._unavailable = True
            if child is not None:
                self._active.add(child)
            else:
                self._idle.append(None)
                self._lock.notify()
        if child is None:
            return _extract(pdf)

        reusable = False
        expired = threading.Event()

        def abort():
            expired.set()
            child.kill()

        timer = threading.Timer(self.timeout, abort)
        timer.daemon = True
        timer.start()
        try:
            if starting and child.stdout.readline().rstrip() != b"ready":
                with self._lock:
                    if expired.is_set() or self._closed:
                        raise EOFError
                    self._unavailable = True
                # Startup failed before any input. Never retry a crashing PDF in the host.
                return _extract(pdf)
            child.stdin.write(json.dumps(str(pdf.resolve())).encode() + b"\n")
            child.stdin.flush()
            result = json.loads(child.stdout.readline())
            if isinstance(result, str):
                if result not in ("invalid_pdf", "locked_or_empty", "ocr_required", "parser_failed"):
                    raise ValueError
                reusable = True
                raise Problem(result)
            if not (
                isinstance(result, list)
                and len(result) == 2
                and isinstance(result[0], str)
                and isinstance(result[1], dict)
                and set(result[1]) == {"totalChars", "pages"}
            ):
                raise ValueError
            reusable = True
            return tuple(result)
        except (OSError, EOFError, ValueError):
            raise Problem("parser_timeout" if expired.is_set() else "parser_failed") from None
        finally:
            timer.cancel()
            timer.join()
            with self._lock:
                self._active.remove(child)
                if not reusable or self._closed or expired.is_set():
                    _discard(child)
                    child = None
                if not self._closed:
                    self._idle.append(child)
                    self._lock.notify()

    def close(self):
        with self._lock:
            self._closed = True
            self._lock.notify_all()
            for child in self._active:
                child.kill()
            for child in self._idle:
                if child is not None:
                    _discard(child)
            self._idle.clear()


if __name__ == "__main__":
    _serve()
