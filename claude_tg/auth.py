"""Sign-in state: which Telegram user is linked to the owner's GitHub sign-in, and until when.

Stored in ~/.config/claude-tg/auth.json, chmod 600. It holds no token.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path
from typing import Callable

from .config import write_private
from .github import GitHub, GitHubError, is_owner

log = logging.getLogger("claude_tg.auth")

OK, SIGNED_OUT, EXPIRED = "ok", "signed_out", "expired"


class AuthStore:
    def __init__(self, path: Path, github_owner_id: int):
        self.path = path
        self.github_owner_id = github_owner_id
        self._lock = threading.Lock()

    def _read(self) -> dict:
        try:
            return json.loads(self.path.read_text())
        except (FileNotFoundError, ValueError):
            return {}

    def _write(self, data: dict) -> None:
        write_private(self.path, json.dumps(data, indent=2))

    def status(self, telegram_user_id: int, now: float) -> str:
        d = self._read()
        if (
            not d
            or d.get("telegram_user_id") != telegram_user_id
            or d.get("github_id") != self.github_owner_id
        ):
            return SIGNED_OUT
        if now >= float(d.get("expires_at", 0)):
            return EXPIRED
        return OK

    def expires_at(self) -> float | None:
        return self._read().get("expires_at")

    def record(self, telegram_user_id: int, github_user: dict, now: float, days: int) -> float:
        expires = now + days * 86400
        with self._lock:
            self._write({
                "telegram_user_id": telegram_user_id,
                "github_id": github_user["id"],
                "github_login": github_user.get("login", ""),
                "signed_in_at": now,
                "expires_at": expires,
                "expiry_notified": False,
            })
        return expires

    def clear(self) -> None:
        with self._lock:
            self._write({})

    def expiry_notice_due(self, telegram_user_id: int, now: float) -> bool:
        d = self._read()
        return self.status(telegram_user_id, now) == EXPIRED and not d.get("expiry_notified")

    def mark_expiry_notified(self) -> None:
        with self._lock:
            d = self._read()
            d["expiry_notified"] = True
            self._write(d)


class LoginManager:
    """Runs the GitHub device flow when the owner sends /login.

    `notify(text, monospace=False)` sends a message to the owner. `spawn(fn)` runs fn in the background (a thread in
    the service, a direct call in tests).
    """

    def __init__(self, client_id: str, github_owner_id: int, signin_days: int, github: GitHub,
                 auth: AuthStore, notify: Callable[..., None],
                 now: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep,
                 spawn: Callable[[Callable[[], None]], None] | None = None):
        self.client_id = client_id
        self.github_owner_id = github_owner_id
        self.signin_days = signin_days
        self.github = github
        self.auth = auth
        self.notify = notify
        self.now = now
        self.sleep = sleep
        self.spawn = spawn or (lambda fn: threading.Thread(target=fn, daemon=True, name="login").start())
        self._generation = 0
        self._lock = threading.Lock()

    def start(self, telegram_user_id: int) -> None:
        if not self.client_id:
            self.notify("GitHub sign-in isn't set up yet: github_client_id is empty in config.toml.")
            return
        with self._lock:
            self._generation += 1
            gen = self._generation
        self.spawn(lambda: self._run(gen, telegram_user_id))

    def _current(self, gen: int) -> bool:
        with self._lock:
            return gen == self._generation

    def _run(self, gen: int, telegram_user_id: int) -> None:
        try:
            d = self.github.start_device_flow(self.client_id)
        except GitHubError as e:
            log.warning("device flow start failed: %s", e)
            self.notify("Couldn't reach GitHub to start sign-in. Try /login again later.")
            return
        minutes = max(1, int(d.get("expires_in", 900)) // 60)
        self.notify(
            f"Sign in to GitHub: open {d.get('verification_uri', 'https://github.com/login/device')} "
            f"and enter the code below (tap it to copy). It expires in {minutes} minutes."
        )
        self.notify(d["user_code"], monospace=True)  # alone, so it copies cleanly
        interval = float(d.get("interval", 5))
        deadline = self.now() + float(d.get("expires_in", 900))
        while self.now() < deadline:
            self.sleep(interval)
            if not self._current(gen):
                return  # a newer /login replaced this one
            try:
                status, token = self.github.poll_token(self.client_id, d["device_code"])
            except GitHubError as e:
                log.warning("device flow poll failed: %s", e)
                continue
            if status == "authorization_pending":
                continue
            if status == "slow_down":
                interval += 5
                continue
            if status != "ok" or not token:
                log.info("sign-in ended: %s", status)
                self.notify("Sign-in was cancelled or the code expired. Send /login to try again.")
                return
            try:
                user = self.github.get_user(token)
            except GitHubError as e:
                log.warning("GET /user failed: %s", e)
                self.notify("Couldn't check your GitHub account. Send /login to try again.")
                return
            finally:
                token = None  # used once; never kept
            if not is_owner(user, self.github_owner_id):
                log.warning("sign-in refused: GitHub account id %s is not the owner", user.get("id"))
                self.notify(
                    f"The GitHub account {user.get('login', '?')} isn't allowed. You're still signed out."
                )
                return
            expires = self.auth.record(telegram_user_id, user, self.now(), self.signin_days)
            log.info("signed in as GitHub %s", user.get("login"))
            self.notify(
                f"Signed in as {user.get('login')}. Your replies will be passed on until "
                f"{time.strftime('%a %d %b %H:%M', time.localtime(expires))}."
            )
            return
        if self._current(gen):
            self.notify("The sign-in code expired. Send /login to try again.")
