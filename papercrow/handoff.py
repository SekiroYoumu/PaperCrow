"""One short-lived, local bookmark per authenticated stdio connection."""

import secrets
import threading
import time
from dataclasses import dataclass

from .source import Problem

LIVE_SECONDS = 12
KEEP_SECONDS = 30 * 60


@dataclass
class Session:
    seen: float
    active: int = 0
    sent: float = 0
    bookmark: dict | None = None
    notified: str | None = None


class Handoffs:
    def __init__(self):
        self.sessions = {}
        self.lock = threading.Lock()

    def _expire(self, now):
        for address, state in list(self.sessions.items()):
            if now - state.seen > LIVE_SECONDS:
                del self.sessions[address]
            elif now - state.sent > KEEP_SECONDS:
                state.bookmark = None
                state.notified = None

    def touch(self, uid, channel, *, used=False, notified=None):
        with self.lock:
            now = time.monotonic()
            self._expire(now)
            state = self.sessions.setdefault((uid, channel), Session(now))
            state.seen = now
            if used:
                state.active = int(time.time())
            if state.bookmark and notified == state.bookmark["id"]:
                state.notified = notified
            return state.bookmark

    def active(self):
        with self.lock:
            self._expire(time.monotonic())
            return [
                dict(uid=uid, channel=channel, active=state.active, notified=state.notified)
                for (uid, channel), state in self.sessions.items()
            ]

    def send(self, uid, channel, parent, attachment, ticket=None):
        with self.lock:
            now = time.monotonic()
            self._expire(now)
            state = self.sessions.get((uid, channel))
            if not state:
                raise Problem("agent_offline")
            state.sent = now
            state.notified = None
            state.bookmark = dict(
                parent=parent, attachment=attachment, id=ticket or secrets.token_hex(8)
            )

    def close(self, uid, channel=None):
        with self.lock:
            for address in list(self.sessions):
                if address[0] == uid and (channel is None or channel == address[1]):
                    del self.sessions[address]
