"""Only the owner, signed in with the owner's GitHub account within the last 7 days, gets through."""
from __future__ import annotations

from claude_tg.auth import AuthStore
from claude_tg.github import is_owner

from conftest import OWNER_GH, OWNER_TG, STRANGER_TG, FakeGitHub, Harness


def test_message_from_another_user_id_is_refused_silently(h):
    h.sign_in()
    h.session_says("my-app")
    h.bot.sent.clear()
    h.send("hello from a stranger", user=STRANGER_TG)
    h.send("/to my-app sneaky", user=STRANGER_TG)
    h.send("/login", user=STRANGER_TG)
    assert h.all_inbox() == []
    assert h.bot.sent == []  # no reply at all, not even a hint
    assert h.bot.reactions == []


def test_owner_id_in_a_group_chat_is_refused(h):
    h.sign_in()
    u = h.msg("/to my-app hi")
    u["message"]["chat"] = {"id": -100123, "type": "group"}
    h.router.handle_update(u)
    assert h.all_inbox() == []


def test_message_before_login_is_refused_and_told_to_login(h):
    h.session_says("my-app")
    h.bot.sent.clear()
    h.send("/to my-app hello")
    h.send("plain hello")
    assert h.all_inbox() == []
    assert all("/login" in t for t in h.bot.texts())
    assert len(h.bot.texts()) == 2


def test_photo_before_login_is_not_downloaded(h):
    h.send("", photo=[{"file_id": "F1", "file_size": 10}])
    assert h.bot.downloads == []
    assert h.all_inbox() == []


def test_expired_sign_in_is_refused(h):
    h.sign_in()
    h.session_says("my-app")
    h.clock.t += 7 * 86400 + 1
    h.bot.sent.clear()
    h.send("/to my-app hello")
    assert h.all_inbox() == []
    assert "expired" in h.bot.texts()[0] and "/login" in h.bot.texts()[0]


def test_still_signed_in_just_before_expiry(h):
    h.sign_in()
    h.clock.t += 7 * 86400 - 60
    h.send("/to my-app hello")
    assert h.all_inbox() == [("my-app", "hello")]


def test_github_account_that_isnt_mine_is_refused(tmp_path):
    h = Harness(tmp_path, github=FakeGitHub(user={"id": 424242, "login": "someone-else"}))
    h.send("/login")
    assert h.auth.status(OWNER_TG, h.clock()) == "signed_out"
    assert any("isn't allowed" in t for t in h.bot.texts())
    h.send("/to my-app hello")
    assert h.all_inbox() == []


def test_same_login_name_but_different_id_is_refused(tmp_path):
    h = Harness(tmp_path, github=FakeGitHub(user={"id": 1, "login": "acme-dev"}))
    h.send("/login")
    assert h.auth.status(OWNER_TG, h.clock()) == "signed_out"


def test_is_owner_rejects_odd_ids():
    assert is_owner({"id": OWNER_GH}, OWNER_GH)
    assert not is_owner({"id": str(OWNER_GH)}, OWNER_GH)
    assert not is_owner({"id": True}, 1)
    assert not is_owner({}, OWNER_GH)
    assert not is_owner({"id": 0}, 0)


def test_denied_device_flow_leaves_you_signed_out(tmp_path):
    h = Harness(tmp_path, github=FakeGitHub(statuses=["authorization_pending", "access_denied"]))
    h.send("/login")
    assert h.auth.status(OWNER_TG, h.clock()) == "signed_out"
    assert any("cancelled" in t for t in h.bot.texts())


def test_login_shows_code_and_signs_in_for_seven_days(h):
    h.send("/login")
    texts = h.bot.texts()
    assert "github.com/login/device" in texts[0]
    # the code comes alone, in monospace, so one tap copies it
    assert texts[1] == "ABCD-1234" and h.bot.sent[1]["monospace"]
    assert "Signed in as acme-dev" in texts[-1]
    assert h.auth.expires_at() == h.clock() + 7 * 86400


def test_token_is_not_stored(h):
    h.sign_in()
    assert h.github.tokens_used == ["gho_faketoken"]
    assert "gho_faketoken" not in h.auth.path.read_text()
    assert oct(h.auth.path.stat().st_mode & 0o777) == "0o600"


def test_sign_in_is_tied_to_the_telegram_user(tmp_path):
    auth = AuthStore(tmp_path / "a.json", OWNER_GH)
    auth.record(OWNER_TG, {"id": OWNER_GH, "login": "x"}, 1000.0, 7)
    assert auth.status(OWNER_TG, 1001.0) == "ok"
    assert auth.status(STRANGER_TG, 1001.0) == "signed_out"


def test_sign_in_for_a_different_github_owner_no_longer_counts(tmp_path):
    AuthStore(tmp_path / "a.json", 777).record(OWNER_TG, {"id": 777, "login": "x"}, 1000.0, 7)
    assert AuthStore(tmp_path / "a.json", OWNER_GH).status(OWNER_TG, 1001.0) == "signed_out"


def test_logout(h):
    h.sign_in()
    h.send("/logout")
    h.send("/to my-app hi")
    assert h.all_inbox() == []


def test_button_press_while_signed_out_or_from_stranger_is_refused(h):
    h.sign_in()
    h.session_says("my-app")
    h.session_says("otherproj")
    h.send("which one?")
    pending_cb = h.bot.sent[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    stranger = {"callback_query": {"id": "c1", "from": {"id": STRANGER_TG}, "data": pending_cb,
                                   "message": {"message_id": 1, "chat": {"id": STRANGER_TG, "type": "private"}}}}
    h.router.handle_update(stranger)
    assert h.all_inbox() == []
    h.send("/logout")
    owner = {"callback_query": {"id": "c2", "from": {"id": OWNER_TG}, "data": pending_cb,
                                "message": {"message_id": 1, "chat": {"id": OWNER_TG, "type": "private"}}}}
    h.router.handle_update(owner)
    assert h.all_inbox() == []
    assert h.bot.callbacks[-1] == ("c2", "Send /login first.")


def test_expiry_notice_is_sent_once(h):
    h.sign_in()
    h.router.tick()
    assert h.bot.sent == []
    h.clock.t += 8 * 86400
    h.router.tick()
    h.router.tick()
    assert len(h.bot.sent) == 1 and "expired" in h.bot.sent[0]["text"]
    h.sign_in()
    h.clock.t += 8 * 86400
    h.router.tick()
    assert len(h.bot.sent) == 1  # a new sign-in re-arms the notice


def test_unpaired_service_ignores_everyone(tmp_path):
    h = Harness(tmp_path)
    h.cfg.telegram_owner_id = 0
    h.send("/login", user=0)
    h.send("/login")
    assert h.bot.sent == [] and h.auth.status(OWNER_TG, h.clock()) == "signed_out"
