"""Bounded per-paper scheduling. Nothing here opens a PDF or grants consent."""

import json
import threading
import time
from collections import Counter
from contextlib import closing, contextmanager
from dataclasses import dataclass

from .providers import DEEPSEEK
from .source import Problem


class CardWindow:
    """Share one adaptive window across the profile's automatic DeepSeek reads."""

    def __init__(self):
        self.lock = threading.Condition()
        self.limit = 8
        self.inflight = 0
        self.successes = 0
        self.until = 0.0
        self.backoff = 2

    def capacity(self):
        with self.lock:
            return self.limit if time.monotonic() >= self.until else 0

    def report(self, reason, elapsed):
        with self.lock:
            now = time.monotonic()
            if now < self.until:
                return  # Count one overload signal per burst, not one per thread.
            if reason in ("model_rate_limited", "model_busy", "model_timeout", "model_unavailable"):
                self.limit = max(1, self.limit // 2)
                self.until = now + self.backoff
                self.backoff = min(60, 2 * self.backoff)
                self.successes = 0
            elif not reason and elapsed < 20:
                self.successes += 1
                if self.successes >= self.limit:
                    self.limit = min(self.limit + 1, 16)
                    self.backoff = 2
                    self.successes = 0
            else:
                self.successes = 0

    @contextmanager
    def slot(self, guard):
        # An already admitted paper may have more than one attachment. Enforce a
        # smaller window before the next send too. No DB or queue lock while waiting.
        with self.lock:
            while self.inflight >= self.limit or time.monotonic() < self.until:
                guard()
                self.lock.wait(0.25)
            self.inflight += 1
        started = time.monotonic()
        reason = ""
        try:
            yield
        except TimeoutError:
            reason = "model_timeout"
            raise
        except Problem as exc:
            reason = str(exc)
            raise
        finally:
            with self.lock:
                self.report(reason, time.monotonic() - started)
                self.inflight -= 1
                self.lock.notify_all()


@dataclass
class Job:
    key: str
    lane: str
    expected: tuple
    settings: dict
    manual: dict | None
    ceiling: int | None
    target: dict
    retry_si: list | None
    upload: dict | None
    identify: dict | None
    preauthorized: bool
    mode: str


def take_jobs(home, selected):
    """Called under queue_lock. Reserve work only when a lane is available."""
    settings = home.settings
    budget = Counter(local=2, foreground=1, upload=4)
    budget["cards"] = home.window.capacity() if settings["target"] == DEEPSEEK else 1
    budget.subtract(job.lane for job in home.active.values())
    with closing(home.nest.connect()) as db:
        pending = {
            key: (revision, details)
            for key, revision, details in db.execute(
                "SELECT parent,revision,details FROM jobs WHERE state='pending' ORDER BY parent=? DESC,rowid",
                (selected,),
            )
        }
    for key in list(home.priority):
        if key not in pending:
            home.priority.pop(key, None)
    immediate = dict.fromkeys([*home.manual, *home.identifications, *home.uploads, *home.priority])
    for key in dict.fromkeys([*immediate, *pending]):
        if key in home.active or key not in pending:
            continue
        details = json.loads(pending[key][1])
        policy = details.get("policy")
        if policy and settings["paused"] and key not in home.priority:
            continue
        # An interactive request for local text need not wait for model capacity.
        auto = policy == "cards" and not settings["paused"] and key not in home.priority
        if key in home.uploads:
            lane = "upload"
        elif key in immediate or not policy:
            lane = "foreground"
        elif auto:
            lane = "cards"
        else:
            lane = "local"
        if budget[lane] <= 0:
            continue
        budget[lane] -= 1
        home.priority.pop(key, None)
        manual = home.manual.pop(key, None)
        identify = home.identifications.pop(key, None)
        yield Job(
            key,
            lane,
            pending[key],
            settings,
            manual,
            home.manual_limits.pop(key, None),
            home.manual_targets.pop(key, DEEPSEEK),
            home.retry_si.pop(key, None),
            home.uploads.pop(key, None),
            identify,
            home.preauthorized.pop(key, False),
            "manual" if manual or identify else "auto" if auto else "local",
        )
