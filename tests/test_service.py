"""End to end over a real Unix socket: the tg client talks to the service; Telegram is faked."""
from __future__ import annotations

import io
import os
import threading
import time
from contextlib import redirect_stdout

import pytest

from claude_tg import client
from claude_tg.identity import Peer
from claude_tg.router import READ
from claude_tg.service import Service, SocketServer

from conftest import OWNER_TG


@pytest.fixture
def svc(h, tmp_path, monkeypatch):
    sock = tmp_path / "s.sock"
    monkeypatch.setenv("CLAUDE_TG_SOCKET", str(sock))
    peer = {"repo": "my-app", "key": "k1", "uid": os.getuid(), "cwd": "/x", "chosen": None}
    h.live.add("k1")

    def resolve(_conn):
        return Peer(pid=1, uid=peer["uid"], repo=peer["repo"], key=peer["key"], cwd=peer["cwd"],
                    chosen_name=peer["chosen"])

    s = Service(h.cfg, h.bot, h.store, h.router, h.registry, resolve=resolve, now=h.clock)
    server = SocketServer(sock, s)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield s, peer
    s.stopping.set()
    server.shutdown()
    server.server_close()


def run(*argv) -> tuple[int, str]:
    out = io.StringIO()
    with redirect_stdout(out):
        code = client.main(list(argv))
    return code, out.getvalue()


def test_socket_is_private(svc, tmp_path):
    assert oct((tmp_path / "s.sock").stat().st_mode & 0o777) == "0o600"


def test_send_is_labelled_and_works_while_signed_out(svc, h):
    assert h.auth.status(OWNER_TG, h.clock()) == "signed_out"
    code, out = run("send", "build", "done")
    assert (code, out.strip()) == (0, "ok")
    assert h.bot.sent[-1]["text"] == "[my-app] build done"
    assert h.store.session_for_message(h.bot.sent[-1]["message_id"]) == "my-app"


def test_long_message_is_split(svc, h):
    assert run("send", "x" * 9000)[0] == 0
    assert len(h.bot.sent) == 3


def test_not_allowed_session_is_refused(svc, h):
    _, peer = svc
    peer["repo"] = "not-allowed-repo"
    code, out = run("send", "hi")
    assert code == 1 and "not on the allow-list" in out
    assert h.bot.sent == []
    code, out = run("check")
    assert code == 1


def test_other_uid_is_refused(svc, h):
    _, peer = svc
    peer["uid"] = os.getuid() + 1
    assert run("send", "hi")[0] == 1
    assert h.bot.sent == []


def test_not_a_repo_is_refused(svc):
    _, peer = svc
    peer["repo"] = None
    code, out = run("whoami")
    assert code == 1 and "git repo" in out


def test_whoami(svc):
    assert run("whoami") == (0, "my-app\n")


def test_photo_checks(svc, h, tmp_path):
    img = tmp_path / "a.png"
    img.write_bytes(b"png")
    assert run("photo", str(img), "cap")[0] == 0
    assert h.bot.photos[-1]["caption"] == "[my-app] cap"
    assert "absolute" in run("photo", "a.png")[1]
    txt = tmp_path / "a.txt"
    txt.write_text("x")
    assert "only PNG" in run("photo", str(txt))[1]
    assert "no such file" in run("photo", str(tmp_path / "nope.png"))[1]


def test_check_then_ack_marks_read_and_reacts(svc, h):
    h.sign_in()
    h.send("/to my-app hello")
    code, out = run("check")
    assert code == 0 and "hello" in out and "never approves" in out
    time.sleep(0.2)  # the service handles the ack after the client has printed
    assert h.store.unread("my-app") == []
    assert any(e == READ for _, e in h.bot.reactions)
    assert run("check")[0] == 3


def test_message_not_acked_stays_unread(svc, h):
    h.sign_in()
    h.send("/to my-app keep me")
    resp, s, _f = client._talk({"op": "check"}, 10)  # read but never ack (client killed)
    s.close()
    assert resp["messages"][0]["text"] == "keep me"
    time.sleep(0.2)
    assert len(h.store.unread("my-app")) == 1


def test_wait_wakes_on_message_and_doesnt_block_others(svc, h):
    h.sign_in()
    result = {}

    def waiter():
        result["r"] = run("wait", "--timeout", "10")

    t = threading.Thread(target=waiter)
    t.start()
    time.sleep(0.3)
    # Another session can still use the service while one waits.
    assert run("send", "still works")[0] == 0
    h.send("/to my-app wake up")
    t.join(5)
    assert not t.is_alive()
    assert result["r"][0] == 0 and "wake up" in result["r"][1]


def test_wait_times_out(svc):
    t0 = time.monotonic()
    assert run("wait", "--timeout", "0.5")[0] == 3
    assert time.monotonic() - t0 < 5


def test_inboxes_are_per_session(svc, h):
    h.sign_in()
    h.send("/to otherproj for other")
    assert run("check")[0] == 3
    assert len(h.store.unread("otherproj")) == 1


def test_service_down(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_TG_SOCKET", str(tmp_path / "none.sock"))
    code, out = run("send", "hi")
    assert code == 1 and "isn't running" in out


def test_second_service_refuses_to_start(svc, h, tmp_path):
    s, _ = svc
    with pytest.raises(SystemExit):
        SocketServer(tmp_path / "s.sock", s)


def test_unreadable_session_folder_is_reported_as_such(svc):
    _, peer = svc
    peer["repo"], peer["cwd"] = None, None
    code, out = run("whoami")
    assert code == 1 and "couldn't read this session's folder" in out


def test_a_name_i_gave_the_session_is_used(svc, h):
    _, peer = svc
    peer["chosen"] = "steve"
    assert run("whoami") == (0, "steve\n")
    assert run("send", "hello")[0] == 0
    assert h.bot.sent[-1]["text"] == "[steve] hello"
    h.sign_in()
    h.send("/to steve hi there")
    assert run("check")[0] == 0
    h.send("/who")
    assert "steve: running" in h.bot.texts()[-1]


def test_a_chosen_name_doesnt_get_past_the_allow_list(svc, h):
    _, peer = svc
    peer.update(repo="not-allowed-repo", chosen="my-app")
    code, out = run("send", "hi")
    assert code == 1 and "not on the allow-list" in out
    assert h.bot.sent == []


def test_a_chosen_name_cant_take_another_allowed_repos_name(svc, h):
    _, peer = svc
    peer.update(repo="my-app", chosen="otherproj")
    assert run("whoami") == (0, "my-app\n")


def test_replies_to_a_named_session_after_it_ends_stay_allowed(svc, h):
    _, peer = svc
    peer["chosen"] = "steve"
    run("send", "bye")
    sent = h.bot.sent[-1]["message_id"]
    h.live.discard("k1")
    h.sign_in()
    h.send("see you", reply_to=sent)
    assert ("steve", "see you") in [(s, m["text"]) for s in ["steve"] for m in h.store.unread(s)]


def test_reading_a_message_starts_typing_and_sending_stops_it(svc, h):
    s, peer = svc
    peer["key"] = "claude:4242:1"
    h.live.add("claude:4242:1")
    h.sign_in()
    h.send("/to my-app do the thing")
    assert run("check")[0] == 0
    time.sleep(0.2)
    assert s.typing.watching() == ["my-app"]
    assert run("send", "done")[0] == 0
    assert s.typing.watching() == []


def test_nothing_read_means_no_typing(svc, h):
    s, _ = svc
    assert run("check")[0] == 3
    assert s.typing.watching() == []
