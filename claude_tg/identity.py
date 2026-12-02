"""Work out which session is on the other end of the socket.

The caller never states its name. The service reads the connecting process id from the kernel
(SO_PEERCRED), finds that process's working folder, and finds the git repo it is in (the origin
remote's name, so every worktree of a repo gets the same name). The allow-list is always checked
against that repo.

The session's name is the one its owner gave it (`claude --name steve`, or a rename: Claude Code
records it as user-chosen in ~/.claude/sessions/<pid>.json), or else the repo name. The Claude Code
process above the caller identifies the session, so two sessions with the same name get distinct
ones (my-app, my-app#2).

Every process here runs as the same user, so this stops mistakes, not a hostile local program.
"""
from __future__ import annotations

import json
import os
import re
import socket
import struct
import subprocess
import threading
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Callable


@dataclass
class Peer:
    pid: int
    uid: int
    repo: str | None
    key: str  # identifies the Claude session (or the shell session when run by hand)
    cwd: str | None = None
    chosen_name: str | None = None  # the name the owner gave the Claude session, if any


def peer_credentials(conn: socket.socket) -> tuple[int, int]:
    pid, uid, _gid = struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED,
                                                         struct.calcsize("3i")))
    return pid, uid


def _stat_fields(pid: int) -> list[str]:
    s = Path(f"/proc/{pid}/stat").read_text()
    return s[s.rfind(")") + 2:].split()  # fields from #3 (state) on


def parent_pid(pid: int) -> int:
    return int(_stat_fields(pid)[1])


def start_time(pid: int) -> str:
    return _stat_fields(pid)[19]  # field #22


def find_claude(pid: int) -> int | None:
    p = pid
    for _ in range(64):
        if p <= 1:
            return None
        try:
            if Path(f"/proc/{p}/comm").read_text().strip() == "claude":
                return p
            p = parent_pid(p)
        except (OSError, IndexError, ValueError):
            return None
    return None


def session_key(pid: int) -> str:
    c = find_claude(pid)
    if c:
        return f"claude:{c}:{start_time(c)}"
    return f"sid:{os.getsid(pid)}"


def key_alive(key: str) -> bool:
    kind, _, rest = key.partition(":")
    if kind == "claude":
        pid, _, st = rest.partition(":")
        try:
            return start_time(int(pid)) == st
        except (OSError, IndexError, ValueError):
            return False
    if kind == "sid":
        return Path(f"/proc/{rest}").exists()
    return False


def _git(cwd: str, *args: str) -> str | None:
    try:
        r = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else None


def name_from_remote(url: str) -> str:
    tail = url.rstrip("/").replace(":", "/").rsplit("/", 1)[-1]
    return tail[:-4] if tail.endswith(".git") else tail


@lru_cache(maxsize=256)
def repo_name(cwd: str) -> str | None:
    url = _git(cwd, "config", "--get", "remote.origin.url")
    if url:
        return name_from_remote(url)
    common = _git(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if not common:
        return None
    p = Path(common)
    return p.parent.name if p.name == ".git" else p.name.removesuffix(".git")


def sessions_dir() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR", Path.home() / ".claude")) / "sessions"


def clean_name(name: str) -> str | None:
    """A name usable in /to: no spaces, a sensible length, nothing odd."""
    n = re.sub(r"\s+", "-", name.strip())
    n = re.sub(r"[^A-Za-z0-9._-]", "", n)[:40].strip("-.")
    return n or None


def chosen_session_name(key: str) -> str | None:
    """The name the owner gave this Claude session, if they gave one. Claude Code's own generated
    names (nameSource "derived") change every session, so they're ignored. Any problem reading the
    file (it's Claude Code's internal format) means no chosen name."""
    kind, _, rest = key.partition(":")
    if kind != "claude":
        return None
    try:
        d = json.loads((sessions_dir() / f"{rest.split(':', 1)[0]}.json").read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(d, dict) or d.get("nameSource") != "user" or not isinstance(d.get("name"), str):
        return None
    return clean_name(d["name"])


HELPER_FLAGS = ("--claude-in-chrome-mcp", "mcp")


def is_claude_session(pid: int) -> bool:
    """Is this `claude` process a real session, not a helper the editor started (e.g. the Chrome MCP
    server, also called `claude`)? Claude Code registers every session in ~/.claude/sessions/<pid>.json;
    if that folder doesn't exist (older or changed Claude Code), fall back to ruling out known helpers."""
    d = sessions_dir()
    if d.is_dir():
        return (d / f"{pid}.json").exists()
    try:
        args = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")[1:]
    except OSError:
        return False
    return not any(a.decode(errors="replace") in HELPER_FLAGS for a in args)


def resolve_peer(conn: socket.socket) -> Peer:
    pid, uid = peer_credentials(conn)
    try:
        cwd = os.readlink(f"/proc/{pid}/cwd")
    except OSError:
        cwd = None
    key = session_key(pid)
    return Peer(pid=pid, uid=uid, repo=repo_name(cwd) if cwd else None, key=key, cwd=cwd,
                chosen_name=chosen_session_name(key))


class Registry:
    """Gives each live session a display name: the name it was given (or its repo's), with #2, #3 ...
    when several live sessions want the same one."""

    def __init__(self, alive: Callable[[str], bool] = key_alive):
        self._alive = alive
        self._names: dict[str, str] = {}
        self._lock = threading.Lock()

    def name_for(self, repo: str, key: str, wanted: str | None = None) -> str:
        want = wanted or repo
        with self._lock:
            for k in [k for k in self._names if k != key and not self._alive(k)]:
                del self._names[k]
            if key in self._names and self._names[key].split("#")[0] == want:
                return self._names[key]
            taken = {n for k, n in self._names.items() if k != key}
            name, i = want, 2
            while name in taken:
                name, i = f"{want}#{i}", i + 1
            self._names[key] = name
            return name

    def live_names(self) -> list[str]:
        with self._lock:
            return sorted(n for k, n in self._names.items() if self._alive(k))


def base_name(name: str) -> str:
    return name.split("#", 1)[0]
