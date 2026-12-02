"""Replies reach the right session."""
from __future__ import annotations

from claude_tg.router import QUEUED


def test_reply_to_a_session_message_goes_to_that_session(h):
    h.sign_in()
    a = h.session_says("my-app")
    h.session_says("otherproj")
    m = h.send("yes, do that", reply_to=a)
    assert h.all_inbox() == [("my-app", "yes, do that")]
    assert (m["message_id"], QUEUED) in h.bot.reactions


def test_to_with_exact_name_and_prefix(h):
    h.sign_in()
    h.send("/to my-app one")
    h.send("/to my two")
    h.send("/to OTHER three")
    assert h.all_inbox() == [("my-app", "one"), ("my-app", "two"), ("otherproj", "three")]


def test_to_ambiguous_or_unknown_or_not_allowed(h):
    h.sign_in()
    h.live.add("k2")
    h.registry.name_for("my-app", "k1")
    h.live.add("k1")
    h.registry.name_for("my-app", "k2")  # -> my-app#2
    h.send("/to my-app#2 to the second")
    h.send("/to my-app to the first")
    h.send("/to my hmm")  # "my" is a prefix of both my-app and my-app#2
    h.send("/to notallowed hi")
    h.send("/to")
    assert h.all_inbox() == [("my-app", "to the first"), ("my-app#2", "to the second")]
    texts = h.bot.texts()
    assert any("matches" in t for t in texts)
    assert any("No session called 'notallowed'" in t for t in texts)
    assert any("Use: /to" in t for t in texts)


def test_plain_message_goes_to_the_last_session_i_used(h):
    h.sign_in()
    a = h.session_says("my-app")
    h.send("/to otherproj first")
    h.send("carry on")
    h.send("reply", reply_to=a)
    h.send("and again")
    assert h.all_inbox() == [("my-app", "reply"), ("my-app", "and again"),
                             ("otherproj", "first"), ("otherproj", "carry on")]
    assert h.bot.sent[-1]["text"] == "→ my-app"


def test_messages_from_sessions_dont_change_the_target(h):
    h.sign_in()
    h.send("/to otherproj one")
    h.session_says("my-app")
    h.send("two")
    assert ("otherproj", "two") in h.all_inbox()


def test_target_no_longer_allowed_asks_instead(h):
    h.sign_in()
    h.send("/to otherproj one")
    h.cfg.allowed_sessions.remove("otherproj")
    h.send("two")
    assert ("otherproj", "two") not in h.all_inbox()
    assert "Which session" in h.bot.sent[-1]["text"]


def test_first_plain_message_asks_with_buttons(h):
    h.sign_in()
    h.session_says("my-app")
    h.session_says("otherproj")
    m = h.send("which?")
    assert h.all_inbox() == []
    ask = h.bot.sent[-1]
    rows = ask["reply_markup"]["inline_keyboard"]
    assert {r[0]["text"] for r in rows} == {"my-app", "otherproj"}
    data = next(r[0]["callback_data"] for r in rows if r[0]["text"] == "otherproj")
    cq = {"callback_query": {"id": "c", "from": {"id": h.cfg.telegram_owner_id}, "data": data,
                             "message": {"message_id": ask["message_id"],
                                         "chat": {"id": h.cfg.telegram_owner_id, "type": "private"}}}}
    h.router.handle_update(cq)
    assert h.all_inbox() == [("otherproj", "which?")]
    assert (m["message_id"], QUEUED) in h.bot.reactions
    h.router.handle_update(cq)  # pressing again doesn't send twice
    assert h.all_inbox() == [("otherproj", "which?")]


def test_forged_button_for_session_not_allowed(h):
    h.sign_in()
    h.session_says("my-app")
    h.session_says("otherproj")
    h.send("x")
    pid = h.bot.sent[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"].split(":")[1]
    cq = {"callback_query": {"id": "c", "from": {"id": h.cfg.telegram_owner_id}, "data": f"r:{pid}:evil",
                             "message": {"message_id": 1, "chat": {"id": h.cfg.telegram_owner_id,
                                                                   "type": "private"}}}}
    h.router.handle_update(cq)
    assert h.all_inbox() == []


def test_photo_is_saved_and_passed_on_as_a_path(h, tmp_path):
    h.sign_in()
    u = h.msg(None, photo=[{"file_id": "small", "file_size": 1}, {"file_id": "big", "file_size": 9}],
              caption="/to my-app look")
    h.router.handle_update(u)
    (session, text), = h.all_inbox()
    assert session == "my-app" and text.startswith("[photo saved at ") and text.endswith(" look")
    assert h.bot.downloads == ["big"]
    saved = text.split("at ", 1)[1].split("]")[0]
    assert oct((tmp_path / "inbox").stat().st_mode & 0o777) == "0o700"
    assert saved.startswith(str(tmp_path / "inbox"))


def test_other_message_kinds_are_not_passed_on(h):
    h.sign_in()
    h.session_says("my-app")
    h.send(None, sticker={"file_id": "s"})
    assert h.all_inbox() == []
    assert "Only text and photos" in h.bot.sent[-1]["text"]


def test_who_lists_sessions(h):
    h.sign_in()
    h.live.add("k1")
    h.registry.name_for("my-app", "k1")
    h.send("/to otherproj queued")
    h.send("/who")
    t = h.bot.sent[-1]["text"]
    assert "my-app: running" in t and "otherproj: not running, 1 unread" in t


def test_unknown_command(h):
    h.sign_in()
    h.send("/merge 12")
    assert h.all_inbox() == []
    t = h.bot.sent[-1]["text"]
    assert t.startswith("I don't know /merge") and "/launch" in t and "/stop" in t and "/who" in t


def test_button_choice_becomes_the_target(h):
    h.sign_in()
    h.send("first")
    ask = h.bot.sent[-1]
    data = next(r[0]["callback_data"] for r in ask["reply_markup"]["inline_keyboard"] if r[0]["text"] == "otherproj")
    h.router.handle_update({"callback_query": {"id": "c", "from": {"id": h.cfg.telegram_owner_id}, "data": data,
                            "message": {"message_id": ask["message_id"],
                                        "chat": {"id": h.cfg.telegram_owner_id, "type": "private"}}}})
    h.send("second")
    assert h.all_inbox() == [("otherproj", "first"), ("otherproj", "second")]


def test_unknown_command_with_botname_and_help_lists_every_command(h):
    from claude_tg.router import COMMANDS
    h.sign_in()
    h.send("/frobnicate@home_claude_bot x")
    h.send("/help")
    for t in h.bot.texts()[-2:]:
        assert all(f"/{c}" in t for c, _ in COMMANDS)
