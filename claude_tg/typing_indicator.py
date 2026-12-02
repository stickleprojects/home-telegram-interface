"""Show Telegram's "typing…" while a session is working on something the owner sent.

Once a session has read the owner's message, its Claude Code status (busy or idle, from
~/.claude/sessions/<pid>.json) is checked every few seconds, and while it is busy the bot sends a
"typing" chat action, which Telegram shows for about 5 seconds. Watching stops when the session
sends something, when it has been idle for a little while, or after a time limit.

It only runs while there's something to watch. If the status can't be read (e.g. a future Claude
Code changes its file), nothing is shown and nothing else is affected.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass
from typing import Callable

from .identity import sessions_dir

log = logging.getLogger("claude_tg.typing")

INTERVAL = 4.0        # Telegram's indicator lasts about 5 s
IDLE_GRACE = 20.0     # a session that has just read a message may take a moment to get busy
MAX_WATCH = 1800.0    # never show "typing" for more than 30 minutes per message


def session_status(key: str) -> str | None:
    """'busy', 'idle', or None if unknown, for a session key like claude:<pid>:<start>."""
    kind, _, rest = key.partition(":")
    if kind != "claude":
        return None
    try:
        d = json.loads((sessions_dir() / f"{rest.split(':', 1)[0]}.json").read_text())
    except (OSError, ValueError):
        return None
    status = d.get("status") if isinstance(d, dict) else None
    return status if isinstance(status, str) else None


@dataclass
class _Watch:
    name: str
    started: float
    last_busy: float


class TypingIndicator:
    def __init__(self, send_typing: Callable[[], None], status: Callable[[str], str | None] = session_status,
                 now: Callable[[], float] = time.monotonic):
        self.send_typing = send_typing
        self.status = status
        self.now = now
        self._watches: dict[str, _Watch] = {}  # session key -> watch
        self._lock = threading.Lock()
        self._wake = threading.Event()

    def watch(self, key: str, name: str) -> None:
        """The session behind `key` has just read a message from the owner."""
        if not key.startswith("claude:"):
            return
        t = self.now()
        with self._lock:
            self._watches[key] = _Watch(name, t, t)
        self._wake.set()

    def stop(self, name: str) -> None:
        """The session sent something: its answer is there, so stop showing it as typing."""
        with self._lock:
            for k in [k for k, w in self._watches.items() if w.name == name]:
                del self._watches[k]

    def watching(self) -> list[str]:
        with self._lock:
            return sorted(w.name for w in self._watches.values())

    def tick(self) -> bool:
        """Check every watched session once; send "typing" if any is busy. True if any are left."""
        t = self.now()
        busy = False
        with self._lock:
            items = list(self._watches.items())
        for key, w in items:
            st = self.status(key)
            if st == "busy":
                w.last_busy = t
                busy = True
            done = t - w.started > MAX_WATCH or (st != "busy" and t - w.last_busy > IDLE_GRACE)
            if done:
                with self._lock:
                    if self._watches.get(key) is w:
                        del self._watches[key]
        if busy:
            try:
                self.send_typing()
            except Exception as e:  # noqa: BLE001  (cosmetic: never let it break anything)
                log.debug("typing indicator failed: %s", e)
        with self._lock:
            return bool(self._watches)

    def run(self, stopping: threading.Event) -> None:
        """The background loop: asleep until there's something to watch."""
        while not stopping.is_set():
            if not self.tick():
                self._wake.wait()
                self._wake.clear()
                continue
            stopping.wait(INTERVAL)
