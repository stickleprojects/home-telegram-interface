"""The claude-tg service: the only thing that polls the bot.

- One thread long-polls Telegram (50 s requests, so it is idle almost all the time).
- A Unix socket (mode 600, in $XDG_RUNTIME_DIR) serves sessions: send, photo, check, wait, whoami.
- A third thread shows "typing…" while a session works on a message it has read (asleep otherwise).

Protocol: one JSON object per line. The client sends a request and gets a response. When a response
carries messages, the client then sends {"ack": [ids]} once it has printed them, and only then are
they marked read (so a killed client doesn't lose a message).
"""
from __future__ import annotations

import json
import logging
import os
import signal
import socket
import socketserver
import sys
import threading
import time
from pathlib import Path
from typing import Callable

from . import config as C
from .auth import AuthStore, LoginManager
from .github import GitHub
from .identity import Peer, Registry, key_alive, resolve_peer
from .launcher import Launcher
from .router import COMMANDS, READ, Router
from .store import Store
from .telegram import CAPTION_LIMIT, Bot, TelegramError, split_text
from .typing_indicator import TypingIndicator

log = logging.getLogger("claude_tg.service")

PHOTO_TYPES = {".png", ".jpg", ".jpeg", ".webp"}
PHOTO_MAX = 10_000_000
WAIT_MAX = 1800
CRASH_NOTICE_GAP = 3600


def close_claude(key: str) -> bool:
    """Close the Claude process a session key names: SIGTERM (Claude exits cleanly in about a
    second), then SIGKILL if it's still there after 20 s. True once it has gone."""
    kind, _, rest = key.partition(":")
    if kind != "claude":
        return False
    pid = int(rest.split(":", 1)[0])
    for sig, wait in ((signal.SIGTERM, 20.0), (signal.SIGKILL, 5.0)):
        if not key_alive(key):
            return True
        try:
            os.kill(pid, sig)
        except ProcessLookupError:
            return True
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            if not key_alive(key):
                return True
            time.sleep(0.25)
    return not key_alive(key)


class RedactFilter(logging.Filter):
    """Belt and braces: scrub secret values from every log record."""

    def __init__(self, secrets: list[str]):
        super().__init__()
        self.secrets = [s for s in secrets if s and len(s) >= 8]

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        for s in self.secrets:
            msg = msg.replace(s, "[redacted]")
        record.msg, record.args = msg, None
        return True


class Service:
    def __init__(self, cfg: C.Config, bot: Bot, store: Store, router: Router, registry: Registry,
                 resolve: Callable[[socket.socket], Peer] = resolve_peer, now: Callable[[], float] = time.time,
                 close: Callable[[str], bool] = close_claude, close_delay: float = 3.0,
                 typing: TypingIndicator | None = None):
        self.cfg = cfg
        self.bot = bot
        self.store = store
        self.router = router
        self.registry = registry
        self.resolve = resolve
        self.now = now
        self.close = close
        self.close_delay = close_delay
        self.stopping = threading.Event()
        self.typing = typing or TypingIndicator(lambda: bot.send_typing(cfg.telegram_owner_id))

    # -- outbound (sessions → owner) ---------------------------------------
    def send_text(self, session: str, text: str) -> None:
        self.typing.stop(session)
        for chunk in split_text(f"[{session}] {text}"):
            m = self.bot.send_message(self.cfg.telegram_owner_id, chunk)
            self.store.record_sent(m["message_id"], session, self.now())
        log.info("sent a message from %s (%d chars)", session, len(text))

    def send_photo(self, session: str, path: Path, caption: str) -> bool:
        self.typing.stop(session)
        cap = f"[{session}] {caption}".strip()
        truncated = len(cap) > CAPTION_LIMIT
        m = self.bot.send_photo(self.cfg.telegram_owner_id, path, cap[:CAPTION_LIMIT])
        self.store.record_sent(m["message_id"], session, self.now())
        log.info("sent a photo from %s", session)
        return truncated

    # -- requests from sessions ----------------------------------------------
    def identify(self, conn: socket.socket) -> tuple[str | None, str, Peer]:
        peer = self.resolve(conn)
        if peer.uid != os.getuid():
            return None, "refused: different user", peer
        if not peer.repo and peer.cwd is None:
            return None, ("refused: the service couldn't read this session's folder "
                          "(see journalctl --user -u claude-tg)"), peer
        if not peer.repo:
            return None, "refused: this session isn't in a git repo, so it has no name", peer
        if not self.cfg.is_allowed(peer.repo):
            return None, (f"refused: session '{peer.repo}' is not on the allow-list "
                          f"(allowed_sessions in ~/.config/claude-tg/config.toml)"), peer
        wanted = peer.chosen_name
        # A chosen name can't be another allowed repo's name: that would hijack its messages.
        if wanted and wanted != peer.repo and self.cfg.is_allowed(wanted):
            wanted = None
        name = self.registry.name_for(peer.repo, peer.key, wanted)
        self.store.put(f"repo:{name}", peer.repo)  # so the allow-list can be checked by name later
        return name, "", peer

    def handle(self, conn: socket.socket, rfile, wfile) -> None:
        def reply(obj: dict) -> None:
            wfile.write((json.dumps(obj) + "\n").encode())
            wfile.flush()

        line = rfile.readline(1_000_000)
        if not line.strip():
            return  # a probe, or a client that hung up
        try:
            req = json.loads(line)
        except ValueError:
            reply({"ok": False, "error": "bad request"})
            return
        name, err, peer = self.identify(conn)
        if not name:
            log.info("refused a client: %s", err)
            reply({"ok": False, "error": err})
            return
        op = req.get("op")
        try:
            if op == "whoami":
                reply({"ok": True, "session": name})
            elif op == "send":
                text = str(req.get("text", "")).strip()
                if not text:
                    reply({"ok": False, "error": "empty message"})
                    return
                self._need_owner()
                self.send_text(name, text)
                reply({"ok": True, "session": name})
            elif op == "photo":
                self._need_owner()
                path = Path(str(req.get("path", "")))
                problem = self._photo_problem(path)
                if problem:
                    reply({"ok": False, "error": problem})
                    return
                truncated = self.send_photo(name, path, str(req.get("caption", "")))
                reply({"ok": True, "session": name, "caption_truncated": truncated})
            elif op in ("check", "wait"):
                timeout = 0.0 if op == "check" else min(float(req.get("timeout", 600)), WAIT_MAX)
                if op == "wait":
                    self.router.wait_started(name)
                try:
                    msgs = self._wait_for(name, timeout)
                finally:
                    if op == "wait":
                        self.router.wait_ended(name)
                reply({"ok": True, "session": name, "messages": msgs})
                if msgs:
                    self._ack(name, rfile, peer.key)
            elif op in ("shutdown_ready", "shutdown_refuse"):
                if not peer.key.startswith("claude:"):
                    reply({"ok": False, "error": "no Claude session found above this command"})
                    return
                if not self.router.take_stop_request(name):
                    reply({"ok": False, "error": "no /stop is waiting for this session"})
                    return
                if op == "shutdown_refuse":
                    reason = str(req.get("reason", "")).strip() or "no reason given"
                    self.router.say(f"✋ {name} says not now: {reason}")
                    log.info("%s declined /stop", name)
                    reply({"ok": True, "session": name})
                    return
                reply({"ok": True, "session": name, "closing_in": self.close_delay})
                threading.Thread(target=self._close_session, args=(name, peer.key), daemon=True).start()
            else:
                reply({"ok": False, "error": f"unknown op {op!r}"})
        except TelegramError as e:
            log.warning("telegram error for %s: %s", name, e)
            reply({"ok": False, "error": f"Telegram refused it: {e}"})
        except _NotPaired:
            reply({"ok": False, "error": "not paired yet: run claude-tg-setup pair"})

    def _close_session(self, name: str, key: str) -> None:
        time.sleep(self.close_delay)  # let the session's own tg command return first
        if self.close(key):
            log.info("closed %s after it confirmed /stop", name)
            self.router.say(f"🛑 {name} confirmed and is closed.")
        else:
            log.warning("couldn't close %s", name)
            self.router.say(f"{name} confirmed, but I couldn't close it. It may still be running.")

    def _need_owner(self) -> None:
        if not self.cfg.telegram_owner_id:
            raise _NotPaired()

    @staticmethod
    def _photo_problem(path: Path) -> str:
        if not path.is_absolute():
            return "give an absolute path"
        if not path.is_file():
            return "no such file"
        if path.suffix.lower() not in PHOTO_TYPES:
            return "only PNG, JPG and WebP images can be sent"
        if path.stat().st_size > PHOTO_MAX:
            return "image is over 10 MB"
        return ""

    def _wait_for(self, name: str, timeout: float) -> list[dict]:
        deadline = time.monotonic() + timeout
        with self.store.changed:
            while True:
                msgs = self.store.unread(name)
                left = deadline - time.monotonic()
                if msgs or left <= 0 or self.stopping.is_set():
                    return msgs
                self.store.changed.wait(min(left, 30))

    def _ack(self, name: str, rfile, key: str = "") -> None:
        try:
            line = rfile.readline(100_000)
            ids = json.loads(line or b"{}").get("ack", [])
        except (OSError, ValueError):
            return
        read = self.store.mark_delivered(name, [int(i) for i in ids if str(i).isdigit()])
        for tg_id in read:
            self.router.react(tg_id, READ)
        if read:  # it read something the owner sent: show "typing…" while it works on it
            self.typing.watch(key, name)

    # -- polling Telegram -----------------------------------------------------
    def poll_forever(self) -> None:
        offset = int(self.store.get("offset", "0") or 0)
        not_before = 0.0 if offset else self.now() - 600  # first run: skip old chatter
        backoff = 5
        while not self.stopping.is_set():
            self.router.tick()
            try:
                updates = self.bot.get_updates(offset, timeout=50)
                backoff = 5
            except TelegramError as e:
                log.warning("poll failed: %s (retry in %ss)", e, backoff)
                self.stopping.wait(backoff)
                backoff = min(backoff * 2, 300)
                continue
            for u in updates:
                offset = max(offset, u["update_id"] + 1)
                self.store.put("offset", str(offset))
                msg = u.get("message") or {}
                if msg and msg.get("date", 0) < not_before:
                    continue
                try:
                    self.router.handle_update(u)
                except Exception:  # noqa: BLE001
                    log.exception("handling an update failed")


class _NotPaired(Exception):
    pass


class _Handler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        try:
            self.server.service.handle(self.connection, self.rfile, self.wfile)
        except (BrokenPipeError, ConnectionResetError):
            pass  # the client went away (e.g. a killed `tg wait`)


class SocketServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True

    def __init__(self, path: Path, service: Service):
        self.service = service
        if path.exists():
            probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                probe.connect(str(path))
                raise SystemExit(f"another claude-tg service is already listening on {path}")
            except (ConnectionRefusedError, FileNotFoundError):
                path.unlink(missing_ok=True)
            finally:
                probe.close()
        old = os.umask(0o177)
        try:
            super().__init__(str(path), _Handler)
        finally:
            os.umask(old)
        os.chmod(path, 0o600)


def build(cfg: C.Config, token: str, state: Path) -> tuple[Service, Router]:
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    bot = Bot(token)
    store = Store(state / "state.sqlite")
    auth = AuthStore(C.config_dir() / "auth.json", cfg.github_owner_id)
    registry = Registry()

    def notify(text: str, monospace: bool = False) -> None:
        try:
            bot.send_message(cfg.telegram_owner_id, text, monospace=monospace)
        except TelegramError as e:
            log.warning("notify failed: %s", e)

    login = LoginManager(cfg.github_client_id, cfg.github_owner_id, cfg.signin_days, GitHub(), auth, notify)
    router = Router(cfg, bot, store, auth, login, registry, state / "inbox", launcher=Launcher(cfg),
                    config_dir=C.config_dir())
    return Service(cfg, bot, store, router, registry), router


def main() -> int:
    cfg = C.load_config()
    try:
        secrets = C.load_secrets()
    except (FileNotFoundError, C.SecretsError) as e:
        print(f"claude-tg: {e}", file=sys.stderr)
        return 2
    token = secrets.get("TELEGRAM_BOT_TOKEN", "")
    handler = logging.StreamHandler()
    handler.addFilter(RedactFilter(list(secrets.values())))
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[handler])
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    if not token:
        log.error("TELEGRAM_BOT_TOKEN is empty in secrets.env")
        return 2
    if not cfg.telegram_owner_id:
        log.error("telegram_owner_id is not set: run claude-tg-setup pair")
        return 2
    if cfg.github_owner_id <= 0:
        log.error("github_owner_id is not set: run claude-tg-setup github-app")
        return 2

    state = C.state_dir()
    service, router = build(cfg, token, state)
    server = SocketServer(C.socket_path(), service)
    threading.Thread(target=server.serve_forever, daemon=True, name="socket").start()
    threading.Thread(target=service.typing.run, args=(service.stopping,), daemon=True, name="typing").start()

    marker = state / "running"
    if marker.exists():
        last = float(service.store.get("crash_notice_at", "0") or 0)
        if time.time() - last > CRASH_NOTICE_GAP:
            router.say("claude-tg restarted after an unexpected stop.")
            service.store.put("crash_notice_at", str(time.time()))
    marker.touch()

    def stop(*_):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop)
    try:
        service.bot.set_commands(COMMANDS)  # Telegram's "/" menu
    except TelegramError as e:
        log.warning("couldn't set the command menu: %s", e)
    log.info("claude-tg started; allowed sessions: %s", ", ".join(cfg.allowed_sessions))
    clean = False
    try:
        service.poll_forever()
        clean = True
    except (SystemExit, KeyboardInterrupt):
        clean = True
    finally:
        service.stopping.set()
        service.typing._wake.set()
        with service.store.changed:
            service.store.changed.notify_all()
        server.server_close()
        C.socket_path().unlink(missing_ok=True)
        if clean:  # left behind after a crash, so the restart can say so
            marker.unlink(missing_ok=True)
        log.info("claude-tg stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
