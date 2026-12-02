"""Fakes for Telegram and GitHub, and a router wired to them."""
from __future__ import annotations

import itertools
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from claude_tg.auth import AuthStore, LoginManager  # noqa: E402
from claude_tg.config import Config  # noqa: E402
from claude_tg.identity import Registry  # noqa: E402
from claude_tg.router import Router  # noqa: E402
from claude_tg.store import Store  # noqa: E402

OWNER_TG = 555001
STRANGER_TG = 999002
OWNER_GH = 4242001


class FakeBot:
    def __init__(self):
        self.sent: list[dict] = []
        self.photos: list[dict] = []
        self.reactions: list[tuple] = []
        self.callbacks: list[tuple] = []
        self.edits: list[tuple] = []
        self.downloads: list[str] = []
        self._ids = itertools.count(1000)

    def send_message(self, chat_id, text, reply_markup=None, reply_to=None, monospace=False):
        m = {"message_id": next(self._ids), "chat_id": chat_id, "text": text,
             "reply_markup": reply_markup, "reply_to": reply_to, "monospace": monospace}
        self.sent.append(m)
        return m

    def send_photo(self, chat_id, path, caption=""):
        m = {"message_id": next(self._ids), "chat_id": chat_id, "path": str(path), "caption": caption}
        self.photos.append(m)
        return m

    def set_reaction(self, chat_id, message_id, emoji):
        self.reactions.append((message_id, emoji))

    def answer_callback(self, cid, text=""):
        self.callbacks.append((cid, text))

    def edit_text(self, chat_id, message_id, text):
        self.edits.append((message_id, text))

    def download_file(self, file_id, dest):
        self.downloads.append(file_id)
        Path(dest).write_bytes(b"jpeg")
        return dest

    def texts(self) -> list[str]:
        return [m["text"] for m in self.sent]


class FakeGitHub:
    def __init__(self, user: dict | None = None, statuses: list[str] | None = None):
        self.user = user or {"id": OWNER_GH, "login": "acme-dev"}
        self.statuses = list(statuses or ["authorization_pending", "ok"])
        self.tokens_used: list[str] = []

    def start_device_flow(self, client_id):
        return {"device_code": "dev-123", "user_code": "ABCD-1234",
                "verification_uri": "https://github.com/login/device", "expires_in": 900, "interval": 5}

    def poll_token(self, client_id, device_code):
        s = self.statuses.pop(0) if self.statuses else "ok"
        return (s, "gho_faketoken" if s == "ok" else None)

    def get_user(self, token):
        self.tokens_used.append(token)
        return self.user


class Clock:
    def __init__(self, t: float = 1_800_000_000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.t += s


class Harness:
    def __init__(self, tmp: Path, github: FakeGitHub | None = None):
        self.clock = Clock()
        self.cfg = Config(telegram_owner_id=OWNER_TG, github_owner_id=OWNER_GH, github_client_id="Iv1.test",
                          allowed_sessions=["my-app", "otherproj"])
        self.bot = FakeBot()
        self.github = github or FakeGitHub()
        self.store = Store(tmp / "state.sqlite")
        self.auth = AuthStore(tmp / "auth.json", OWNER_GH)
        self.live: set[str] = set()
        self.registry = Registry(alive=lambda k: k in self.live)
        self.login = LoginManager(self.cfg.github_client_id, OWNER_GH, 7, self.github, self.auth,
                                  notify=lambda t, monospace=False: self.bot.send_message(OWNER_TG, t, monospace=monospace),
                                  now=self.clock, sleep=self.clock.sleep, spawn=lambda fn: fn())
        self.router = Router(self.cfg, self.bot, self.store, self.auth, self.login, self.registry,
                             tmp / "inbox", now=self.clock)
        self._mid = itertools.count(1)

    # message builders
    def msg(self, text, user=OWNER_TG, reply_to=None, **extra) -> dict:
        m = {"message_id": next(self._mid), "date": int(self.clock()),
             "from": {"id": user, "is_bot": False, "first_name": "X"},
             "chat": {"id": user, "type": "private"}, "text": text}
        if reply_to is not None:
            m["reply_to_message"] = {"message_id": reply_to}
        m.update(extra)
        return {"update_id": m["message_id"], "message": m}

    def send(self, text, **kw) -> dict:
        u = self.msg(text, **kw)
        self.router.handle_update(u)
        return u["message"]

    def sign_in(self) -> None:
        self.send("/login")
        assert self.auth.status(OWNER_TG, self.clock()) == "ok"
        self.bot.sent.clear()

    def session_says(self, session: str, text: str = "hi") -> int:
        m = self.bot.send_message(OWNER_TG, f"[{session}] {text}")
        self.store.record_sent(m["message_id"], session, self.clock())
        return m["message_id"]

    def all_inbox(self) -> list[tuple[str, str]]:
        out = []
        for s in ["my-app", "my-app#2", "otherproj", "notallowed"]:
            out += [(s, m["text"]) for m in self.store.unread(s)]
        return out


@pytest.fixture
def h(tmp_path) -> Harness:
    return Harness(tmp_path)
