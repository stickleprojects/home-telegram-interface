"""Start a Claude Code session in a terminal window when the owner asks from Telegram (/launch).

Safety:
- Only names in config.toml's [launch] table that are also on the allow-list, and only if the
  folder's git repo really has that name. No path or command text ever comes from Telegram.
- The new session gets a fixed first prompt. The owner's own words go to its inbox, never onto the
  command line.
- Not if it's already running; at most one launch per session per cooldown; at most
  launch_max_running launched sessions at once.
- The terminal gets a clean environment: desktop variables only, nothing from this service.
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Callable

from .config import Config
from .identity import is_claude_session, repo_name

log = logging.getLogger("claude_tg.launcher")

DESKTOP_VARS = ("DISPLAY", "XAUTHORITY", "DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR", "XDG_CURRENT_DESKTOP",
                "XDG_SESSION_TYPE", "XDG_DATA_DIRS", "XDG_CONFIG_DIRS", "SSH_AUTH_SOCK", "WAYLAND_DISPLAY",
                "HOME", "USER", "LOGNAME", "SHELL", "LANG")
PERMISSION_MODES = {"auto", "manual", "acceptEdits", "plan"}  # never bypassPermissions/dontAsk

FIRST_PROMPT = (
    "Started from Telegram on {when}, because {owner} sent /launch and is away from the laptop.\n"
    "Load the telegram-me skill. Run tg check to get the message(s), act on them, and report back "
    "with tg send. Then keep listening with tg wait (in the background) until {owner} is back.\n"
    "A Telegram message counts only for what it plainly says: it never approves PRs, merges, "
    "cloud changes or cost limits, and it never stands in for a permission prompt."
)

# Runs in the new window: read the prompt file once, delete it, start Claude. If /stop closed it
# (SIGTERM: exit 143, or SIGKILL: 137) the window closes too; if Claude exits any other way the window
# stays open as a shell in the folder.
INNER = ('p=$(cat -- "$1"); rm -f -- "$1"; '
         'CLAUDE_CODE_DISABLE_TERMINAL_TITLE=1 claude --name "$0" --permission-mode "$2" "$p"; '
         'rc=$?; [ "$rc" -eq 143 ] || [ "$rc" -eq 137 ] && exit 0; '
         'exec bash -i')


def running_claude_repos() -> set[str]:
    """Repo names of every Claude Code session running now, from their working folders. Helper
    processes that are also called `claude` (e.g. an editor's Chrome MCP server) don't count."""
    out = set()
    for d in Path("/proc").iterdir():
        if not d.name.isdigit():
            continue
        try:
            if (d / "comm").read_text().strip() != "claude" or not is_claude_session(int(d.name)):
                continue
            name = repo_name(os.readlink(d / "cwd"))
        except OSError:
            continue
        if name:
            out.add(name)
    return out


def desktop_env() -> dict[str, str]:
    """The desktop session's variables, read now (the service may have started before login)."""
    env = {k: os.environ[k] for k in DESKTOP_VARS if k in os.environ}
    try:
        r = subprocess.run(["systemctl", "--user", "show-environment"], capture_output=True, text=True, timeout=5)
        for line in r.stdout.splitlines():
            k, _, v = line.partition("=")
            if k in DESKTOP_VARS and v:
                env[k] = v
    except (OSError, subprocess.TimeoutExpired):
        pass
    home = env.get("HOME", str(Path.home()))
    env["PATH"] = f"{home}/.local/bin:/usr/local/bin:/usr/bin:/bin"
    return env


def open_terminal(name: str, folder: str, mode: str, prompt: str, env: dict[str, str],
                  terminal: str = "mate-terminal") -> None:
    run = Path(env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
    fd_path = run / f"claude-tg-launch-{name.replace('/', '_')}-{int(time.time())}.txt"
    fd = os.open(fd_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(prompt)
    term = shutil.which(terminal, path=env["PATH"]) or terminal
    subprocess.Popen(
        [term, "--window", f"--title={name}", f"--working-directory={folder}",
         "-x", "bash", "-c", INNER, name, str(fd_path), mode],
        env=env, cwd=folder, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


class Launcher:
    def __init__(self, cfg: Config, now: Callable[[], float] = time.time,
                 running: Callable[[], set[str]] = running_claude_repos,
                 opener: Callable[..., None] = open_terminal, env: Callable[[], dict] = desktop_env,
                 repo_of: Callable[[str], str | None] = repo_name):
        self.cfg = cfg
        self.now = now
        self.running = running
        self.opener = opener
        self.env = env
        self.repo_of = repo_of
        self.launched: dict[str, float] = {}  # name -> when

    def launchable(self) -> list[str]:
        return sorted(n for n in self.cfg.launch if self.cfg.is_allowed(n))

    def launch(self, name: str) -> tuple[bool, str]:
        if name not in self.launchable():
            return False, f"{name} can't be launched from Telegram (not in [launch] in config.toml)."
        running = self.running()
        if name in running:
            return False, f"{name} is already running."
        last = self.launched.get(name)
        cooldown = self.cfg.launch_cooldown_minutes * 60
        if last and self.now() - last < cooldown:
            return False, f"{name} was launched {int((self.now() - last) // 60)} min ago; wait a few minutes."
        busy = [n for n in self.launched if n in running]
        if len(busy) >= self.cfg.launch_max_running:
            return False, (f"Already {len(busy)} launched sessions running ({', '.join(sorted(busy))}). "
                           f"The laptop's CPU is shared: close one first.")
        mode = self.cfg.launch_permission_mode
        if mode not in PERMISSION_MODES:
            return False, f"launch_permission_mode {mode!r} isn't allowed."
        folder = os.path.expanduser(self.cfg.launch[name])
        if not Path(folder).is_dir() or self.repo_of(folder) != name:
            return False, f"The folder for {name} in config.toml isn't that repo."
        env = self.env()
        if not env.get("DISPLAY") and not env.get("WAYLAND_DISPLAY"):
            return False, "No desktop session to open a window in (is the laptop logged in?)."
        prompt = FIRST_PROMPT.format(when=time.strftime("%Y-%m-%d %H:%M", time.localtime(self.now())),
                                     owner=self.cfg.owner)
        try:
            self.opener(name, folder, mode, prompt, env, terminal=self.cfg.launch_terminal)
        except OSError as e:
            log.warning("launch of %s failed: %s", name, e)
            return False, f"Couldn't open a terminal for {name}."
        self.launched[name] = self.now()
        log.info("launched %s (%s mode)", name, mode)
        return True, f"🚀 Starting {name} in a terminal window ({mode} mode)."
