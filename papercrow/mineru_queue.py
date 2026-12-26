"""One rolling budget for all MinerU users of this process, including CLI calls."""

import threading
import time
from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar

import httpx

from .source import Problem

_scope = ContextVar("mineru_upload", default=(None, None))


@contextmanager
def upload_guard(check, *, stop=None):
    """Recheck this worker's one-file consent after a wait and before transfer."""
    token = _scope.set((check, stop))
    try:
        yield
    finally:
        _scope.reset(token)


def timeout(deadline):
    _, stop = _scope.get()
    if stop is not None and stop.is_set():
        raise Problem("delegation_changed")
    left = deadline - time.monotonic()
    if left <= 0:
        raise Problem("parser_timeout")
    return min(left, 30)


def wait(seconds, deadline):
    timeout(deadline)
    seconds = min(seconds, max(0, deadline - time.monotonic()))
    _, stop = _scope.get()
    if stop is None:
        time.sleep(seconds)
    else:
        stop.wait(seconds)
    timeout(deadline)


def confirm():
    check, _ = _scope.get()
    if check is not None:
        check()


class Window:
    def __init__(self, limit):
        self.limit = limit
        self.lock = threading.Lock()
        self.starts = deque()
        self.until = 0

    def reserve(self, deadline, check=None):
        while True:
            timeout(deadline)
            if check:
                check()
            with self.lock:
                now = time.monotonic()
                while self.starts and self.starts[0] + 60 <= now:
                    self.starts.popleft()
                ready = self.until
                if len(self.starts) >= self.limit:
                    ready = max(ready, self.starts[0] + 60)
                if ready <= now:
                    self.starts.append(now)
                    return
            # Never hold the shared lock during a wait, file check or network call.
            wait(ready - now, deadline)

    def delay(self, seconds):
        with self.lock:
            self.until = max(self.until, time.monotonic() + seconds)


# https://mineru.net/apiManage/limit counts files, not batches.
# Each upload request here is for exactly one explicitly selected file.
submissions = Window(50)
queries = Window(1000)


def request(send, deadline, *, check=None):
    """Retry rejected reservations and safe GETs. Never replay an uncertain POST or a PUT."""
    window = submissions if check else queries
    for attempt in range(4):
        window.reserve(deadline, check)
        delay = 2 ** (attempt + 1)
        try:
            response = send(timeout(deadline))
            if response.status_code == 429:
                retry = response.headers.get("retry-after", "")
                window.delay(max(delay, int(retry)) if retry.isdecimal() else delay)
                continue
            response.raise_for_status()
        except httpx.HTTPError as error:
            if check or attempt == 3:
                raise
            if isinstance(error, httpx.HTTPStatusError) and error.response.status_code < 500:
                raise
            wait(delay, deadline)
            continue
        payload = response.json()
        if not isinstance(payload, dict):
            raise Problem("cloud_rejected")
        if payload.get("code") == -60009:  # MinerU queue is full.
            window.delay(delay)
            continue
        if payload.get("code") != 0:
            raise Problem("cloud_rejected")
        return payload["data"]
    raise Problem("cloud_rejected")
