"""What happens to each incoming Telegram update.

Order of checks, for every message and button press:
1. Not from the owner's Telegram user id, or not a private chat: ignored silently.
2. /login, /start and /help work while signed out. Nothing else does: the owner is told to send
   /login and nothing is passed on to any session.
3. Signed in: the message is routed to a session's inbox.

A message only ever becomes text in a session's inbox. Nothing here approves, merges or changes
anything.
"""
from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Callable

from . import config as C
from . import repos as R
from .auth import EXPIRED, OK, AuthStore, LoginManager
from .config import Config
from .identity import Registry, base_name
from .launcher import Launcher
from .store import Store
from .telegram import Bot, TelegramError

log = logging.getLogger("claude_tg.router")

# (command, what it does): shown by /help, after an unknown command, and in Telegram's "/" menu.
COMMANDS = [
    ("to", "<session> <text>: send a message to a session (a prefix of the name is enough)"),
    ("launch", "<session> [text]: start a session that isn't running, in a window on the laptop"),
    ("stop", "<session>: ask a session to get to a safe point, then close it"),
    ("who", "list sessions: running, not running, or launchable"),
    ("allow", "<repo>: let a repo on the laptop use the bot (you confirm first)"),
    ("disallow", "<session>: take a session off the allow-list"),
    ("login", "sign in with GitHub (needed every 7 days)"),
    ("logout", "sign out"),
    ("help", "show this help"),
]

HELP = (
    "This bot passes messages between you and your Claude Code sessions.\n"
    "• Reply to a session's message to answer that session.\n"
    "• A plain message goes to the last session you sent to; the first time, I'll ask which.\n"
    + "".join(f"• /{c} {d}\n" for c, d in COMMANDS)
    + "Your messages are passed on as words only. They never approve PRs, merges, cloud changes "
    "or cost limits."
)

STOP_REQUEST = (
    "[claude-tg] {owner} asked from Telegram to close this session. Get to a safe point: finish or pause "
    "the current step and don't start new work. Don't push, merge or deploy just to get ready. If {owner} "
    "needs to know where you got to, say so with tg send. Then run `tg shutdown-ready` and this "
    "session will be closed. If closing now would lose or break something, run "
    "`tg shutdown-refuse \"<reason>\"` instead."
)
STOP_TIMEOUT_SECONDS = 600
STOP_PREFIX = "[claude-tg] "  # every stop request starts with this; nothing else in an inbox does

QUEUED, READ = "👌", "👀"
MAX_BUTTONS = 8
MAX_OFFERS = 50  # /allow and /disallow offers kept in memory (only the newest)
CHECK_IN_SECONDS = 120


def _timer(seconds: float, fn: Callable[[], None]) -> None:
    t = threading.Timer(seconds, fn)
    t.daemon = True
    t.start()


class Router:
    def __init__(self, cfg: Config, bot: Bot, store: Store, auth: AuthStore, login: LoginManager,
                 registry: Registry, photo_dir: Path, now: Callable[[], float] = time.time,
                 launcher: Launcher | None = None,
                 schedule: Callable[[float, Callable[[], None]], None] = _timer,
                 config_dir: Path | None = None,
                 find_repos: Callable[[list[str]], dict[str, list[str]]] = R.find_repos,
                 origin_of: Callable[[Path], str | None] = R.origin_name):
        self.cfg = cfg
        self.bot = bot
        self.store = store
        self.auth = auth
        self.login = login
        self.registry = registry
        self.photo_dir = photo_dir
        self.now = now
        self.launcher = launcher
        self.schedule = schedule
        self.config_dir = config_dir  # None: /allow and /disallow are off (can't save the change)
        self.find_repos = find_repos
        self.origin_of = origin_of
        # offer id -> (action, name, folder). action: "allow"/"disallow" (needs confirming) or
        # "pick-allow"/"pick-disallow" (a choice from a list, which then asks to confirm).
        self._offers: dict[int, tuple[str, str, str | None]] = {}
        self._offer_seq = 0
        self._waiting: dict[str, int] = {}  # session -> number of `tg wait` calls open now
        self._wait_ended: dict[str, float] = {}  # session -> when its last `tg wait` call ended
        self.stop_requests: dict[str, float] = {}  # session -> when /stop was sent
        self._stop_msgs: dict[str, int] = {}  # session -> inbox id of the request
        self._stop_lock = threading.Lock()
        # A /stop still unread from before a restart has no open request behind it any more: take it
        # back, or a session started later would read it and close itself.
        n = store.withdraw_matching(STOP_PREFIX)
        if n:
            log.info("withdrew %d stale stop request(s)", n)

    # -- helpers -----------------------------------------------------------
    @property
    def owner(self) -> int:
        return int(self.cfg.telegram_owner_id)

    def say(self, text: str, reply_markup: dict | None = None, reply_to: int | None = None) -> dict | None:
        try:
            return self.bot.send_message(self.owner, text, reply_markup=reply_markup, reply_to=reply_to)
        except TelegramError as e:
            log.warning("reply failed: %s", e)
            return None

    def react(self, message_id: int | None, emoji: str) -> None:
        if not message_id:
            return
        try:
            self.bot.set_reaction(self.owner, message_id, emoji)
        except TelegramError as e:
            log.debug("reaction failed: %s", e)

    def _from_owner(self, user: dict | None, chat: dict | None) -> bool:
        return (
            self.owner > 0
            and isinstance(user, dict) and user.get("id") == self.owner and not user.get("is_bot")
            and (chat is None or (chat.get("type") == "private" and chat.get("id") == self.owner))
        )

    def candidates(self) -> list[str]:
        """Session names the owner can address: allowed repos, live sessions, and any seen before."""
        names = set(self.cfg.allowed_sessions) | set(self.registry.live_names()) | set(self.store.known_sessions())
        return sorted(n for n in names if self.allowed_name(n))

    def allowed_name(self, name: str) -> bool:
        """Is the repo behind this session name on the allow-list? (Names can be chosen; repos can't.)"""
        repo = self.store.get(f"repo:{name}") or base_name(name)
        return self.cfg.is_allowed(repo)

    def resolve(self, wanted: str) -> tuple[str | None, str]:
        names = self.candidates()
        w = wanted.lower()
        exact = [n for n in names if n.lower() == w]
        if exact:
            return exact[0], ""
        pref = [n for n in names if n.lower().startswith(w)]
        if len(pref) == 1:
            return pref[0], ""
        if len(pref) > 1:
            return None, f"'{wanted}' matches {', '.join(pref)}. Use more of the name."
        return None, f"No session called '{wanted}'. Sessions: {', '.join(names) or 'none'}."

    def deliver(self, session: str, text: str, tg_message_id: int | None) -> None:
        """Every delivery is a session the owner chose, so it becomes the target for plain messages."""
        self.store.add_inbox(session, text, tg_message_id, self.now())
        self.store.put("last_target", session)
        log.info("queued a message for %s (%d chars)", session, len(text))
        self.react(tg_message_id, QUEUED)
        note = self._not_listening_note(session)
        if note:
            self.say(f"⚠️ {note}", reply_to=tg_message_id)

    # -- entry points --------------------------------------------------------
    def tick(self) -> None:
        """Called every poll cycle: tell the owner once when the sign-in has expired."""
        if self.owner and self.auth.expiry_notice_due(self.owner, self.now()):
            self.say("Your sign-in has expired, so replies aren't being passed on. Send /login to sign in. "
                     "Updates from sessions still reach you.")
            self.auth.mark_expiry_notified()

    def handle_update(self, update: dict) -> None:
        if "callback_query" in update:
            self._callback(update["callback_query"])
        elif "message" in update:
            self._message(update["message"])

    def _gate(self) -> bool:
        st = self.auth.status(self.owner, self.now())
        if st == OK:
            return True
        if st == EXPIRED:
            self.say("Your sign-in has expired. Send /login to sign in. Nothing was passed on.")
        else:
            self.say("You're signed out. Send /login to sign in. Nothing was passed on.")
        return False

    def _message(self, m: dict) -> None:
        if not self._from_owner(m.get("from"), m.get("chat")):
            log.info("ignored a message from another Telegram user")
            return
        text = m.get("text") or m.get("caption") or ""
        first, _, rest = text.strip().partition(" ")
        cmd = first.split("@", 1)[0].lower() if first.startswith("/") else ""

        if cmd == "/login":
            self.login.start(self.owner)
            return
        if cmd in ("/start", "/help"):
            self.say(HELP)
            return
        if not self._gate():
            return
        if cmd == "/logout":
            self.auth.clear()
            self.say("Signed out. Send /login to sign in again.")
            return
        if cmd == "/who":
            self._who()
            return
        if cmd == "/launch":
            self._launch_cmd(m, rest.strip())
            return
        if cmd == "/stop":
            self._stop_cmd(rest.strip())
            return
        if cmd == "/allow":
            self._allow_cmd(rest.strip())
            return
        if cmd == "/disallow":
            self._disallow_cmd(rest.strip())
            return

        if cmd == "/to":
            target, _, body = rest.strip().partition(" ")
            if not target:
                self.say("Use: /to <session> <text>")
                return
            session, err = self.resolve(target)
            if not session:
                self.say(err)
                return
            content = self._content(m, body.strip())
            if content:
                self.deliver(session, content, m.get("message_id"))
                self._offer_launch(session, m.get("message_id"))
            return
        if cmd:
            self.say(f"I don't know {cmd}. Here's what I understand:\n\n{HELP}")
            return

        content = self._content(m, text.strip())
        if not content:
            return
        reply = m.get("reply_to_message")
        if reply:
            session = self.store.session_for_message(reply.get("message_id", -1))
            if session and self.allowed_name(session):
                self.deliver(session, content, m.get("message_id"))
                self._offer_launch(session, m.get("message_id"))
                return
        # A plain message: the last session the owner sent to, no guessing. None yet: ask.
        last = self.store.get("last_target")
        if last and last in self.candidates():
            self.deliver(last, content, m.get("message_id"))
            self.say(f"→ {last}", reply_to=m.get("message_id"))
            self._offer_launch(last, m.get("message_id"))
            return
        self._ask_which(content, m.get("message_id"))

    def _content(self, m: dict, text: str) -> str | None:
        """The text to pass on. A photo is saved locally and passed on as its path."""
        photos = m.get("photo")
        if photos:
            best = max(photos, key=lambda p: p.get("file_size", 0) or p.get("width", 0))
            self.photo_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            dest = self.photo_dir / f"{int(self.now())}_{m.get('message_id', 0)}.jpg"
            try:
                self.bot.download_file(best["file_id"], dest)
            except TelegramError as e:
                log.warning("photo download failed: %s", e)
                self.say("I couldn't download that photo, so nothing was passed on.")
                return None
            return f"[photo saved at {dest}]" + (f" {text}" if text else "")
        if m.get("text") is None:  # a document, voice note, sticker ...
            self.say("Only text and photos are passed on.")
            return None
        if not text:
            self.say("That message was empty, so nothing was passed on.")
            return None
        return text

    # -- launching ------------------------------------------------------------
    def running(self) -> set[str]:
        names = set(self.registry.live_names())
        if self.launcher:
            names |= self.launcher.running()
        return names

    def _launchable(self) -> list[str]:
        return self.launcher.launchable() if self.launcher else []

    def _launch_cmd(self, m: dict, rest: str) -> None:
        if not self.launcher or not self._launchable():
            self.say("No sessions can be launched from Telegram ([launch] in config.toml is empty).")
            return
        target, _, body = rest.partition(" ")
        if not target:
            self._pick("launch")
            return
        names = self._launchable()
        exact = [n for n in names if n.lower() == target.lower()]
        pref = exact or [n for n in names if n.lower().startswith(target.lower())]
        if len(pref) != 1:
            self.say(f"'{target}' matches {', '.join(pref) or 'nothing'}. Can be launched: {', '.join(names)}")
            return
        name = pref[0]
        if body.strip():
            content = self._content(m, body.strip())
            if not content:
                return
            self.deliver(name, content, m.get("message_id"))
        self._do_launch(name)

    def _do_launch(self, name: str) -> None:
        ok, msg = self.launcher.launch(name)
        self.say(msg)
        if ok:
            self.schedule(CHECK_IN_SECONDS, lambda: self._check_in(name))

    def _check_in(self, name: str) -> None:
        if name not in self.registry.live_names():
            self.say(f"{name} hasn't checked in after {CHECK_IN_SECONDS // 60} minutes. Its window may be "
                     f"waiting on a prompt at the laptop (e.g. trusting the folder). Messages stay queued.")

    def _offer_launch(self, name: str, reply_to: int | None) -> None:
        if name not in self._launchable() or name in self.running():
            return
        buttons = [[{"text": "Start it", "callback_data": f"l:{name}"[:64]},
                    {"text": "Just queue it", "callback_data": "q:"}]]
        self.say(f"{name} isn't running. Start it?", reply_markup={"inline_keyboard": buttons}, reply_to=reply_to)

    # -- listening --------------------------------------------------------------
    def wait_started(self, session: str) -> None:
        with self._stop_lock:
            self._waiting[session] = self._waiting.get(session, 0) + 1

    def wait_ended(self, session: str) -> None:
        with self._stop_lock:
            self._waiting[session] = max(0, self._waiting.get(session, 0) - 1)
            self._wait_ended[session] = self.now()

    def is_listening(self, session: str) -> bool:
        """Is a `tg wait` open for this session? (tg wait reconnects every 10 minutes; a call that
        ended in the last 15 s still counts, to cover that gap.)"""
        with self._stop_lock:
            return self._waiting.get(session, 0) > 0 or self.now() - self._wait_ended.get(session, -1e9) < 15

    def _not_listening_note(self, session: str) -> str:
        if session not in self.running() or self.is_listening(session):
            return ""
        return (f"{session} isn't listening right now (no tg wait running), so it will only see this "
                f"when it next checks its inbox.")

    # -- stopping ---------------------------------------------------------------
    def _stop_cmd(self, target: str) -> None:
        if not target:
            self._pick("stop")
            return
        session, err = self.resolve(target.split()[0])
        if not session:
            self.say(err)
            return
        if session not in self.running():
            self.say(f"{session} isn't running.")
            return
        with self._stop_lock:
            if session in self.stop_requests:
                self.say(f"Already waiting for {session} to confirm.")
                return
            self.stop_requests[session] = self.now()
        self._stop_msgs[session] = self.store.add_inbox(session, STOP_REQUEST.format(owner=self.cfg.owner),
                                                        None, self.now())
        note = self._not_listening_note(session)
        if session not in self.registry.live_names():
            note = "It hasn't used tg yet, so it will only see this when it next checks its inbox."
        self.say(f"Asked {session} to get to a safe point and confirm. I'll tell you when it's closed."
                 + (f"\n⚠️ {note} It keeps running until then." if note else ""))
        log.info("stop requested for %s", session)
        asked_at = self.stop_requests[session]
        self.schedule(STOP_TIMEOUT_SECONDS, lambda: self._stop_timeout(session, asked_at))

    def _stop_timeout(self, session: str, asked_at: float) -> None:
        with self._stop_lock:
            if self.stop_requests.get(session) != asked_at:
                return  # answered already
            del self.stop_requests[session]
            msg = self._stop_msgs.pop(session, None)
        if msg:
            self.store.withdraw(session, msg)  # unread: it mustn't close a session started later
        self.say(f"{session} hasn't confirmed after {STOP_TIMEOUT_SECONDS // 60} minutes, so it's still running.")

    def take_stop_request(self, session: str) -> bool:
        """Called when a session answers. True only if the owner asked it to stop and that's still open."""
        with self._stop_lock:
            self._stop_msgs.pop(session, None)
            return self.stop_requests.pop(session, None) is not None

    def _session_buttons(self, launch: bool = True, stop: bool = True) -> list[list[dict]]:
        """One button per session: launch the stopped ones that can be launched, stop the running
        ones. (Tapping "/launch" inside message text would send it with no session name.)"""
        live = self.running()
        rows = []
        for n in self.candidates():
            if launch and n not in live and n in self._launchable():
                rows.append([{"text": f"▶ Launch {n}", "callback_data": f"wl:{n}"[:64]}])
            elif stop and n in live and n not in self.stop_requests:
                rows.append([{"text": f"■ Stop {n}", "callback_data": f"ws:{n}"[:64]}])
        return rows[:MAX_BUTTONS * 2]

    def _pick(self, what: str) -> None:
        """/launch or /stop with no session: offer buttons."""
        rows = self._session_buttons(launch=what == "launch", stop=what == "stop")
        if not rows:
            self.say("Nothing to launch: every launchable session is running." if what == "launch"
                     else "No sessions are running.")
            return
        self.say(f"Which session should I {what}?", reply_markup={"inline_keyboard": rows})

    def _who(self) -> None:
        live = self.running()
        lines = []
        for n in self.candidates():
            state = ("running, listening" if self.is_listening(n) else "running, not listening") if n in live else (
                "not running, can be launched" if n in self._launchable() else "not running")
            unread = self.store.unread_count(n)
            stopping = ", waiting for it to confirm stopping" if n in self.stop_requests else ""
            lines.append(f"• {n}: {state}" + (f", {unread} unread" if unread else "") + stopping)
        rows = self._session_buttons()
        self.say("Sessions:\n" + ("\n".join(lines) if lines else "none"),
                 reply_markup={"inline_keyboard": rows} if rows else None)

    def _ask_which(self, content: str, message_id: int | None) -> None:
        running = self.running()
        options = sorted(self.candidates(), key=lambda n: (n not in running, n))  # running ones first
        if not options:
            self.say("There's no session to send that to.")
            return
        pid = self.store.add_pending(content, message_id, self.now())
        buttons = [[{"text": n, "callback_data": f"r:{pid}:{n}"[:64]}] for n in options[:MAX_BUTTONS]]
        self.say("Which session is this for?", reply_markup={"inline_keyboard": buttons}, reply_to=message_id)

    def _callback(self, cq: dict) -> None:
        msg = cq.get("message") or {}
        if not self._from_owner(cq.get("from"), msg.get("chat")):
            log.info("ignored a button press from another Telegram user")
            return
        if self.auth.status(self.owner, self.now()) != OK:
            self._answer(cq, "Send /login first.")
            return
        data = cq.get("data") or ""
        if data.startswith(("ok:", "pk:", "x:")):
            self._offer_button(cq, data, msg)
            return
        if data.startswith("l:") or data == "q:":
            self._launch_button(cq, data, msg)
            return
        if data.startswith(("wl:", "ws:")):
            name = data[3:]
            if name not in self.candidates():
                self._answer(cq, "That session isn't allowed.")
                return
            if data.startswith("wl:"):
                if not self.launcher or name not in self._launchable():
                    self._answer(cq, "That session can't be launched.")
                    return
                self._answer(cq, f"Launching {name}")
                self._do_launch(name)
            else:
                self._answer(cq, f"Asking {name} to stop")
                self._stop_cmd(name)
            return
        parts = data.split(":", 2)
        if len(parts) != 3 or parts[0] != "r" or not parts[1].isdigit():
            self._answer(cq, "")
            return
        session = parts[2]
        if session not in self.candidates():
            self._answer(cq, "That session isn't allowed.")
            return
        pending = self.store.take_pending(int(parts[1]))
        if not pending:
            self._answer(cq, "Already sent.")
            return
        self.deliver(session, pending["text"], pending["tg_message_id"])
        self._answer(cq, f"Sent to {session}")
        try:
            self.bot.edit_text(self.owner, msg.get("message_id"), f"→ {session}")
        except TelegramError as e:
            log.debug("edit failed: %s", e)

    def _launch_button(self, cq: dict, data: str, msg: dict) -> None:
        if data == "q:":
            self._answer(cq, "Left in its inbox")
            new = "Left in its inbox."
        else:
            name = data[2:]
            if not self.launcher or name not in self._launchable():
                self._answer(cq, "That session can't be launched.")
                return
            self._answer(cq, "")
            new = f"Start {name}: see below."
            self._do_launch(name)
        try:
            self.bot.edit_text(self.owner, msg.get("message_id"), new)
        except TelegramError as e:
            log.debug("edit failed: %s", e)

    # -- /allow and /disallow ----------------------------------------------
    # Only repos already on disk under repo_roots can be allowed: no path ever comes from Telegram.
    # Nothing changes until the owner presses the confirming button.
    def _offer(self, action: str, name: str, folder: str | None = None) -> int:
        self._offer_seq += 1
        self._offers[self._offer_seq] = (action, name, folder)
        while len(self._offers) > MAX_OFFERS:
            del self._offers[min(self._offers)]
        return self._offer_seq

    def _allow_off(self) -> str | None:
        if self.config_dir is None:
            return "/allow and /disallow aren't available here."
        if not self.cfg.repo_roots:
            return 'Set repo_roots in config.toml (e.g. repo_roots = ["~/code"]) to use /allow.'
        return None

    def _allow_cmd(self, wanted: str) -> None:
        off = self._allow_off()
        if off:
            self.say(off)
            return
        found = self.find_repos(self.cfg.repo_roots)
        if not wanted:
            names = sorted(n for n in found if not self.cfg.is_allowed(n))
            if not names:
                self.say("Every repo I can find is allowed already.")
                return
            rows = [[{"text": n, "callback_data": f"pk:{self._offer('pick-allow', n)}"}]
                    for n in names[:MAX_BUTTONS * 2]]
            more = f" (the first {MAX_BUTTONS * 2} of {len(names)}; name one to see others)" \
                if len(names) > MAX_BUTTONS * 2 else ""
            self.say(f"Which repo should I allow?{more}", reply_markup={"inline_keyboard": rows})
            return
        if wanted in found:
            matches = [wanted]
        else:
            low = wanted.lower()
            matches = sorted(n for n in found if n.lower() == low) or sorted(
                n for n in found if n.lower().startswith(low))
        if not matches:
            self.say(f"I can't find a git repo called {wanted} in {', '.join(self.cfg.repo_roots)}.")
            return
        if len(matches) > 1:
            rows = [[{"text": n, "callback_data": f"pk:{self._offer('pick-allow', n)}"}]
                    for n in matches[:MAX_BUTTONS * 2]]
            self.say(f"More than one repo starts with {wanted}. Which one?", reply_markup={"inline_keyboard": rows})
            return
        self._confirm_allow(matches[0], found)

    def _confirm_allow(self, name: str, found: dict[str, list[str]]) -> None:
        if self.cfg.is_allowed(name):
            self.say(f"{name} is allowed already.")
            return
        folders = found.get(name) or []
        if not folders:
            self.say(f"I can't find {name} any more.")
            return
        folder = folders[0]
        others = f"\n(Also checked out at: {', '.join(folders[1:])}.)" if len(folders) > 1 else ""
        launch = (f"\n/launch will open it in {self.cfg.launch[name]}." if name in self.cfg.launch
                  else f"\n/launch will open it in {folder}.")
        oid = self._offer("allow", name, folder)
        self.say(f"Found {name} at {folder}.{others}{launch}\nAllow it to use the bot?",
                 reply_markup={"inline_keyboard": [[{"text": "✅ Allow", "callback_data": f"ok:{oid}"},
                                                    {"text": "Cancel", "callback_data": f"x:{oid}"}]]})

    def _disallow_cmd(self, wanted: str) -> None:
        if self.config_dir is None:
            self.say("/allow and /disallow aren't available here.")
            return
        allowed = list(self.cfg.allowed_sessions)
        if not wanted:
            if not allowed:
                self.say("Nothing is allowed.")
                return
            rows = [[{"text": n, "callback_data": f"pk:{self._offer('pick-disallow', n)}"}]
                    for n in sorted(allowed)[:MAX_BUTTONS * 2]]
            self.say("Which session should I take off the allow-list?", reply_markup={"inline_keyboard": rows})
            return
        low = wanted.lower()
        matches = [wanted] if wanted in allowed else (
            sorted(n for n in allowed if n.lower() == low) or sorted(n for n in allowed if n.lower().startswith(low)))
        if not matches:
            self.say(f"{wanted} isn't on the allow-list.")
            return
        if len(matches) > 1:
            self.say(f"More than one session starts with {wanted}: {', '.join(matches)}. Use the full name.")
            return
        self._confirm_disallow(matches[0])

    def _confirm_disallow(self, name: str) -> None:
        if not self.cfg.is_allowed(name):
            self.say(f"{name} isn't on the allow-list.")
            return
        oid = self._offer("disallow", name)
        self.say(f"Take {name} off the allow-list? It won't be able to message you or get your messages, "
                 f"and /launch won't start it.",
                 reply_markup={"inline_keyboard": [[{"text": "Remove", "callback_data": f"ok:{oid}"},
                                                    {"text": "Cancel", "callback_data": f"x:{oid}"}]]})

    def _offer_button(self, cq: dict, data: str, msg: dict) -> None:
        kind, _, oid = data.partition(":")
        offer = self._offers.pop(int(oid), None) if oid.isdigit() else None
        if not offer:
            self._answer(cq, "That's out of date: send the command again.")
            return
        action, name, folder = offer
        if kind == "x":
            self._answer(cq, "Cancelled")
            self._edit(msg, "Cancelled: nothing changed.")
            return
        if kind == "pk":
            self._answer(cq, "")
            if action == "pick-allow" and not self._allow_off():
                self._confirm_allow(name, self.find_repos(self.cfg.repo_roots))
            elif action == "pick-disallow":
                self._confirm_disallow(name)
            return
        if action == "allow":
            self._answer(cq, "")
            self._edit(msg, self._do_allow(name, folder))
        elif action == "disallow":
            self._answer(cq, "")
            self._edit(msg, self._do_disallow(name))
        else:
            self._answer(cq, "")

    def _do_allow(self, name: str, folder: str | None) -> str:
        if self.config_dir is None or not folder:
            return "Nothing changed."
        if self.cfg.is_allowed(name):
            return f"{name} is allowed already."
        # Check again: the folder could have changed since the offer.
        if not Path(folder).is_dir() or self.origin_of(Path(folder)) != name:
            return f"{folder} isn't {name} any more. Nothing changed."
        try:
            C.save_allowed(self.config_dir, self.cfg.allowed_sessions + [name])
            if name not in self.cfg.launch:
                C.set_launch(self.config_dir, name, folder)
        except (OSError, ValueError) as e:  # tomllib.TOMLDecodeError is a ValueError
            log.warning("couldn't save /allow %s: %s", name, e)
            return f"Couldn't update config.toml, so {name} isn't allowed. (Error: {type(e).__name__})"
        # The config object is shared with the service and launcher: change it in place.
        self.cfg.allowed_sessions.append(name)
        self.cfg.launch.setdefault(name, folder)
        log.info("allowed %s from Telegram", name)
        return (f"✅ {name} is allowed. A session in {folder} can use the bot now, and /launch {name} "
                f"can start it.")

    def _do_disallow(self, name: str) -> str:
        if self.config_dir is None:
            return "Nothing changed."
        if not self.cfg.is_allowed(name):
            return f"{name} isn't on the allow-list."
        try:
            C.save_allowed(self.config_dir, [n for n in self.cfg.allowed_sessions if n != name])
            C.remove_launch(self.config_dir, name)
        except (OSError, ValueError) as e:
            log.warning("couldn't save /disallow %s: %s", name, e)
            return f"Couldn't update config.toml, so {name} is still allowed. (Error: {type(e).__name__})"
        while name in self.cfg.allowed_sessions:
            self.cfg.allowed_sessions.remove(name)
        self.cfg.launch.pop(name, None)
        log.info("disallowed %s from Telegram", name)
        return f"🚫 {name} is off the allow-list."

    def _edit(self, msg: dict, text: str) -> None:
        try:
            self.bot.edit_text(self.owner, msg.get("message_id"), text)
        except TelegramError as e:
            log.debug("edit failed: %s", e)

    def _answer(self, cq: dict, text: str) -> None:
        try:
            self.bot.answer_callback(cq.get("id", ""), text)
        except TelegramError as e:
            log.debug("answer callback failed: %s", e)
