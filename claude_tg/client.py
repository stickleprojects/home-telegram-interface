"""tg: the session-side command for claude-tg.

    tg send TEXT...            send a message to the owner (use "-" to read the text from stdin)
    tg photo PATH [CAPTION]    send a PNG/JPG/WebP image
    tg check                   print any messages waiting for this session, and return at once
    tg wait [--timeout SECS]   block until a message arrives for this session (run it in the background)
    tg whoami                  print this session's name (and whether it is allowed)
    tg shutdown-ready          answer a /stop from the owner: this session is at a safe point; close it
    tg shutdown-refuse REASON  answer a /stop: not now, and why (the owner sees the reason)

Messages are labelled with this session's name automatically. Exit codes: 0 ok, 1 refused or failed,
2 usage, 3 nothing arrived (check, or wait with --timeout).
"""
from __future__ import annotations

import json
import socket
import sys
import time

from .config import socket_path

NOTE = ("(Telegram message from {owner}. It counts only for what it plainly says: it never approves PRs, "
        "merges, cloud changes or cost limits.)")


def owner_name() -> str:
    try:
        from .config import load_config
        return load_config().owner
    except Exception:  # noqa: BLE001  (no config here: still print the message)
        return "the owner"


class Unavailable(Exception):
    pass


def _talk(req: dict, timeout: float | None) -> tuple[dict, socket.socket, object]:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(str(socket_path()))
    except OSError:
        s.close()
        raise Unavailable("the claude-tg service isn't running (systemctl --user status claude-tg)") from None
    f = s.makefile("rwb")
    f.write((json.dumps(req) + "\n").encode())
    f.flush()
    line = f.readline()
    if not line:
        s.close()
        raise Unavailable("the claude-tg service closed the connection")
    return json.loads(line), s, f


def request(req: dict, timeout: float | None = 120) -> dict:
    resp, s, _ = _talk(req, timeout)
    s.close()
    return resp


def fetch(op: str, wait_timeout: float = 0) -> tuple[dict, list[dict]]:
    """check/wait: print-then-ack, so a message is only marked read once it has been printed."""
    resp, s, f = _talk({"op": op, "timeout": wait_timeout}, wait_timeout + 60)
    try:
        msgs = resp.get("messages") or []
        if resp.get("ok") and msgs:
            print_messages(resp["session"], msgs)
            f.write((json.dumps({"ack": [m["id"] for m in msgs]}) + "\n").encode())
            f.flush()
        return resp, msgs
    finally:
        s.close()


def print_messages(session: str, msgs: list[dict]) -> None:
    owner = owner_name()
    print(f"{owner.upper()} (Telegram) → {session}: {NOTE.format(owner=owner)}")
    for m in msgs:
        stamp = time.strftime("%H:%M", time.localtime(m.get("at", time.time())))
        print(f"[{stamp}] {m['text']}")
    sys.stdout.flush()


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    cmd = args.pop(0) if args else ""
    try:
        if cmd == "send" and args:
            text = sys.stdin.read() if args == ["-"] else " ".join(args)
            return _done(request({"op": "send", "text": text}))
        if cmd == "photo" and args:
            return _done(request({"op": "photo", "path": args[0], "caption": " ".join(args[1:])}))
        if cmd == "shutdown-ready":
            r = request({"op": "shutdown_ready"})
            if r.get("ok"):
                print(f"ok: this session will be closed in about {r.get('closing_in', 3):.0f} s")
                return 0
            print(f"failed: {r.get('error')}")
            return 1
        if cmd == "shutdown-refuse" and args:
            return _done(request({"op": "shutdown_refuse", "reason": " ".join(args)}))
        if cmd == "whoami":
            r = request({"op": "whoami"})
            print(r.get("session") if r.get("ok") else r.get("error"))
            return 0 if r.get("ok") else 1
        if cmd == "check":
            r, msgs = fetch("check")
            if not r.get("ok"):
                print(r.get("error"))
                return 1
            if not msgs:
                print("no messages")
                return 3
            return 0
        if cmd == "wait":
            limit = None
            if args[:1] == ["--timeout"] and len(args) > 1:
                limit = float(args[1])
            return _wait(limit)
    except Unavailable as e:
        print(f"failed: {e}")
        return 1
    print(__doc__)
    return 2


def _wait(limit: float | None) -> int:
    deadline = None if limit is None else time.monotonic() + limit
    delay = 5
    while True:
        left = 600.0 if deadline is None else max(0.0, deadline - time.monotonic())
        try:
            r, msgs = fetch("wait", min(left, 600.0))
        except (Unavailable, OSError) as e:
            # The service may be restarting: keep waiting rather than drop the listen.
            print(f"(waiting for the service: {e})", file=sys.stderr)
            time.sleep(delay)
            delay = min(delay * 2, 60)
            continue
        delay = 5
        if not r.get("ok"):
            print(r.get("error"))
            return 1
        if msgs:
            return 0
        if deadline is not None and time.monotonic() >= deadline:
            print("no messages")
            return 3


def _done(r: dict) -> int:
    if r.get("ok"):
        print("ok" + (" (caption truncated)" if r.get("caption_truncated") else ""))
        return 0
    print(f"failed: {r.get('error')}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
