"""/stop: the session must confirm before it is closed, and only that session is closed."""
from __future__ import annotations

import io
import os
import threading
import time
from contextlib import redirect_stdout

import pytest

from claude_tg import client
from claude_tg.identity import Peer
from claude_tg.router import STOP_REQUEST

STOP_TEXT = STOP_REQUEST.format(owner="the owner")
from claude_tg.service import Service, SocketServer, close_claude


@pytest.fixture
def st(h, tmp_path, monkeypatch):
    sock = tmp_path / "s.sock"
    monkeypatch.setenv("CLAUDE_TG_SOCKET", str(sock))
    peer = {"repo": "my-app", "key": "claude:4242:99"}
    h.live.add(peer["key"])
    closed: list[str] = []
    timers: list = []
    h.router.schedule = lambda secs, fn: timers.append((secs, fn))

    def resolve(_conn):
        return Peer(pid=1, uid=os.getuid(), repo=peer["repo"], key=peer["key"], cwd="/x")

    s = Service(h.cfg, h.bot, h.store, h.router, h.registry, resolve=resolve, now=h.clock,
                close=lambda key: closed.append(key) or True, close_delay=0)
    server = SocketServer(sock, s)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    h.peer, h.closed, h.timers = peer, closed, timers
    run("whoami")  # the session checks in
    yield h
    server.shutdown()
    server.server_close()


def run(*argv):
    out = io.StringIO()
    with redirect_stdout(out):
        code = client.main(list(argv))
    return code, out.getvalue()


def wait_for(cond, secs=3):
    end = time.monotonic() + secs
    while time.monotonic() < end and not cond():
        time.sleep(0.02)
    return cond()


def test_stop_asks_session_then_closes_it_after_confirmation(st):
    st.sign_in()
    st.send("/stop my")
    assert "Asked my-app" in st.bot.texts()[-1]
    assert st.closed == []  # nothing closed yet
    code, out = run("check")
    assert code == 0 and "tg shutdown-ready" in out
    code, out = run("shutdown-ready")
    assert code == 0 and "will be closed" in out
    assert wait_for(lambda: st.closed == ["claude:4242:99"])
    assert wait_for(lambda: "confirmed and is closed" in st.bot.texts()[-1])


def test_refusal_is_passed_on_and_nothing_closed(st):
    st.sign_in()
    st.send("/stop my-app")
    code, _ = run("shutdown-refuse", "mid", "git", "rebase")
    assert code == 0
    assert st.bot.texts()[-1] == "✋ my-app says not now: mid git rebase"
    time.sleep(0.1)
    assert st.closed == []
    assert run("shutdown-ready")[0] == 1  # the request was answered; it can't be reused


def test_session_cannot_close_itself_without_a_stop(st):
    st.sign_in()
    code, out = run("shutdown-ready")
    assert code == 1 and "no /stop is waiting" in out
    time.sleep(0.1)
    assert st.closed == []


def test_other_session_cannot_answer_anothers_stop(st):
    st.sign_in()
    st.send("/stop my-app")
    st.peer.update(repo="otherproj", key="claude:5555:1")
    st.live.add("claude:5555:1")
    code, out = run("shutdown-ready")
    assert code == 1 and "no /stop is waiting" in out
    time.sleep(0.1)
    assert st.closed == []


def test_confirmation_from_outside_a_claude_session_is_refused(st):
    st.sign_in()
    st.send("/stop my-app")
    st.peer["key"] = "sid:123"
    code, out = run("shutdown-ready")
    assert code == 1 and "no Claude session" in out
    assert st.closed == []


def test_stop_needs_sign_in_and_owner(st):
    st.send("/stop my-app")
    st.send("/stop my-app", user=999002)
    assert st.router.stop_requests == {}
    assert all(m["text"] != STOP_TEXT for m in st.store.unread("my-app"))


def test_stop_not_running_or_unknown_or_twice(st):
    st.sign_in()
    st.send("/stop otherproj")
    assert "isn't running" in st.bot.texts()[-1]
    st.send("/stop nosuch")
    assert "No session called" in st.bot.texts()[-1]
    st.send("/stop my-app")
    st.send("/stop my-app")
    assert "Already waiting" in st.bot.texts()[-1]
    assert [m["text"] for m in st.store.unread("my-app")].count(STOP_TEXT) == 1


def test_stop_times_out_and_session_keeps_running(st):
    st.sign_in()
    st.send("/stop my-app")
    (secs, fn), = st.timers
    assert secs == 600
    fn()
    assert "hasn't confirmed" in st.bot.texts()[-1]
    assert run("shutdown-ready")[0] == 1
    assert st.closed == []


def test_stop_does_not_change_plain_message_target(st):
    st.sign_in()
    st.send("/to otherproj hi")
    st.send("/stop my-app")
    st.send("plain")
    assert ("otherproj", "plain") in st.all_inbox()


def test_close_claude_only_closes_claude_keys():
    assert close_claude("sid:1") is False


def test_close_claude_terminates_a_real_process(monkeypatch):
    import subprocess

    from claude_tg import service
    p = subprocess.Popen(["sleep", "30"])
    st_time = service.key_alive  # keep a reference; use the real check
    from claude_tg.identity import start_time
    key = f"claude:{p.pid}:{start_time(p.pid)}"
    # reap the child in the background so /proc entry goes away once it exits
    threading.Thread(target=p.wait, daemon=True).start()
    assert close_claude(key) is True
    assert p.wait(timeout=5) == -15
    assert st_time(key) is False


def test_timed_out_stop_is_withdrawn_from_the_inbox(st):
    st.sign_in()
    st.send("/stop my-app")
    (_, fn), = st.timers
    fn()
    assert st.store.unread("my-app") == []  # a session started later won't close itself


def test_stale_stop_requests_are_withdrawn_after_a_restart(st, tmp_path):
    from claude_tg.router import Router
    st.sign_in()
    st.send("/to my-app keep this")
    st.send("/stop my-app")
    assert len(st.store.unread("my-app")) == 2
    Router(st.cfg, st.bot, st.store, st.auth, st.login, st.registry, tmp_path / "inbox", now=st.clock)
    assert [m["text"] for m in st.store.unread("my-app")] == ["keep this"]


def test_stop_warns_when_the_session_isnt_listening(st):
    st.sign_in()
    st.send("/stop my-app")
    t = st.bot.texts()[-1]
    assert "isn't listening right now" in t and "keeps running" in t


def test_no_warning_while_a_wait_is_open(st):
    st.sign_in()
    done = threading.Event()
    threading.Thread(target=lambda: (run("wait", "--timeout", "5"), done.set())).start()
    assert wait_for(lambda: st.router.is_listening("my-app"))
    st.send("/stop my-app")
    assert "isn't listening" not in st.bot.texts()[-1]
    assert done.wait(5)


def test_listening_covers_the_gap_between_waits(st):
    st.router.wait_started("my-app")
    st.router.wait_ended("my-app")
    assert st.router.is_listening("my-app")
    st.clock.t += 16
    assert not st.router.is_listening("my-app")


def test_message_to_a_running_session_that_isnt_listening_warns(st):
    st.sign_in()
    st.send("/to my-app hello")
    assert "isn't listening right now" in st.bot.texts()[-1]
    st.send("/who")
    assert "my-app: running, not listening" in st.bot.texts()[-1]
