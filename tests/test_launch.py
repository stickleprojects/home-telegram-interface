"""/launch: start a session only when it's allowed, configured, and not already running."""
from __future__ import annotations

import pytest

from claude_tg.launcher import INNER, FIRST_PROMPT, Launcher

from conftest import Harness


class Fakes:
    def __init__(self):
        self.running: set[str] = set()
        self.opened: list[dict] = []
        self.timers: list = []
        self.env = {"DISPLAY": ":0", "PATH": "/usr/bin", "HOME": "/home/x"}


@pytest.fixture
def lh(tmp_path):
    h = Harness(tmp_path)
    f = Fakes()
    folder = tmp_path / "my_app_checkout"
    folder.mkdir()
    h.cfg.launch = {"my-app": str(folder), "notallowed": str(folder)}
    repos = {str(folder): "my-app"}
    launcher = Launcher(h.cfg, now=h.clock, running=lambda: set(f.running),
                        opener=lambda name, folder, mode, prompt, env, terminal=None: f.opened.append(
                            {"name": name, "folder": folder, "mode": mode, "prompt": prompt, "env": env}),
                        env=lambda: dict(f.env), repo_of=lambda p: repos.get(p))
    h.router.launcher = launcher
    h.router.schedule = lambda secs, fn: f.timers.append((secs, fn))
    h.f = f
    h.folder = folder
    return h


def test_launch_starts_a_session_with_fixed_prompt_and_queues_the_text(lh):
    lh.sign_in()
    lh.send("/launch my check the nightly build; rm -rf / $(evil)")
    (o,) = lh.f.opened
    assert o["name"] == "my-app" and o["folder"] == str(lh.folder) and o["mode"] == "auto"
    # the owner's words never reach the command line or the prompt; they wait in the inbox.
    assert "nightly" not in o["prompt"] and "evil" not in o["prompt"]
    assert "never approves" in o["prompt"] and "tg check" in o["prompt"]
    assert lh.all_inbox() == [("my-app", "check the nightly build; rm -rf / $(evil)")]
    assert "Starting my-app" in lh.bot.texts()[-1]


def test_already_running_session_is_not_started_again(lh):
    lh.sign_in()
    lh.f.running.add("my-app")
    lh.send("/launch my-app hello")
    assert lh.f.opened == []
    assert "already running" in lh.bot.texts()[-1]
    assert lh.all_inbox() == [("my-app", "hello")]  # the message still gets there


def test_second_launch_within_cooldown_is_refused(lh):
    lh.sign_in()
    lh.send("/launch my-app")
    lh.send("/launch my-app")  # Claude hasn't started yet, so it isn't "running"
    assert len(lh.f.opened) == 1
    assert "wait a few minutes" in lh.bot.texts()[-1]
    lh.clock.t += 6 * 60
    lh.send("/launch my-app")
    assert len(lh.f.opened) == 2


def test_limit_on_launched_sessions(lh, tmp_path):
    lh.sign_in()
    lh.cfg.launch_max_running = 1
    other = tmp_path / "o"
    other.mkdir()
    lh.cfg.launch["otherproj"] = str(other)
    lh.router.launcher.repo_of = lambda p: {str(lh.folder): "my-app", str(other): "otherproj"}.get(p)
    lh.send("/launch my-app")
    lh.f.running.add("my-app")
    lh.send("/launch otherproj")
    assert [o["name"] for o in lh.f.opened] == ["my-app"]
    assert "CPU is shared" in lh.bot.texts()[-1]


def test_not_in_launch_table_or_not_allowed(lh):
    lh.sign_in()
    lh.send("/launch otherproj")  # allowed, but not in [launch]
    lh.send("/launch notallowed")  # in [launch], but not allowed
    assert lh.f.opened == []


def test_folder_must_be_that_repo(lh):
    lh.sign_in()
    lh.router.launcher.repo_of = lambda p: "something-else"
    lh.send("/launch my-app")
    assert lh.f.opened == [] and "isn't that repo" in lh.bot.texts()[-1]


def test_dangerous_permission_modes_are_refused(lh):
    lh.sign_in()
    lh.cfg.launch_permission_mode = "bypassPermissions"
    lh.send("/launch my-app")
    assert lh.f.opened == []


def test_no_desktop(lh):
    lh.sign_in()
    lh.f.env = {"PATH": "/usr/bin"}
    lh.send("/launch my-app")
    assert lh.f.opened == [] and "desktop" in lh.bot.texts()[-1]


def test_launch_needs_sign_in_and_owner(lh):
    lh.send("/launch my-app")
    lh.send("/launch my-app", user=999002)
    assert lh.f.opened == []


def test_to_a_stopped_session_offers_start_button(lh):
    lh.sign_in()
    lh.send("/to my-app please look at #12")
    ask = lh.bot.sent[-1]
    assert "isn't running" in ask["text"]
    start = ask["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    cq = {"callback_query": {"id": "c", "from": {"id": lh.cfg.telegram_owner_id}, "data": start,
                             "message": {"message_id": ask["message_id"],
                                         "chat": {"id": lh.cfg.telegram_owner_id, "type": "private"}}}}
    lh.router.handle_update(cq)
    assert [o["name"] for o in lh.f.opened] == ["my-app"]
    lh.router.handle_update(cq)  # a second press doesn't start a second one
    assert len(lh.f.opened) == 1


def test_start_button_while_signed_out_or_from_stranger(lh):
    cq = lambda uid: {"callback_query": {"id": "c", "from": {"id": uid}, "data": "l:my-app",
                                         "message": {"message_id": 1, "chat": {"id": uid, "type": "private"}}}}
    lh.router.handle_update(cq(lh.cfg.telegram_owner_id))
    lh.router.handle_update(cq(999002))
    assert lh.f.opened == []


def test_no_offer_when_running_or_not_launchable(lh):
    lh.sign_in()
    lh.f.running.add("my-app")
    lh.send("/to my-app hi")
    lh.send("/to otherproj hi")
    assert not any("isn't running" in t for t in lh.bot.texts())


def test_check_in_reminder(lh):
    lh.sign_in()
    lh.send("/launch my-app")
    (secs, fn), = lh.f.timers
    assert secs == 120
    fn()
    assert "hasn't checked in" in lh.bot.texts()[-1]
    lh.live.add("k")
    lh.registry.name_for("my-app", "k")
    n = len(lh.bot.sent)
    fn()
    assert len(lh.bot.sent) == n  # quiet once it has checked in


def test_who_shows_running_and_launchable(lh):
    lh.sign_in()
    lh.f.running.add("otherproj")
    lh.send("/who")
    t = lh.bot.texts()[-1]
    assert "otherproj: running" in t and "my-app: not running, can be launched" in t


def test_inner_script_takes_everything_as_arguments():
    # Only fixed text in the shell script; the name, prompt file and mode come in as $0..$2.
    assert "$0" in INNER and "$1" in INNER and "$2" in INNER
    assert "{" not in FIRST_PROMPT.replace("{when}", "").replace("{owner}", "")


def _press(h, data, mid=1):
    h.router.handle_update({"callback_query": {"id": "c", "from": {"id": h.cfg.telegram_owner_id}, "data": data,
                            "message": {"message_id": mid, "chat": {"id": h.cfg.telegram_owner_id,
                                                                    "type": "private"}}}})


def test_who_has_buttons_not_bare_commands(lh):
    lh.sign_in()
    lh.f.running.add("otherproj")
    lh.send("/who")
    m = lh.bot.sent[-1]
    assert "/launch" not in m["text"] and "can be launched" in m["text"]
    labels = {r[0]["text"]: r[0]["callback_data"] for r in m["reply_markup"]["inline_keyboard"]}
    assert labels == {"▶ Launch my-app": "wl:my-app", "■ Stop otherproj": "ws:otherproj"}
    _press(lh, "wl:my-app")
    assert [o["name"] for o in lh.f.opened] == ["my-app"]
    _press(lh, "ws:otherproj")
    assert "otherproj" in lh.router.stop_requests


def test_launch_and_stop_with_no_name_offer_buttons(lh):
    lh.sign_in()
    lh.f.running.add("otherproj")
    lh.send("/launch")
    rows = lh.bot.sent[-1]["reply_markup"]["inline_keyboard"]
    assert [r[0]["callback_data"] for r in rows] == ["wl:my-app"]
    lh.send("/stop")
    rows = lh.bot.sent[-1]["reply_markup"]["inline_keyboard"]
    assert [r[0]["callback_data"] for r in rows] == ["ws:otherproj"]
    assert lh.f.opened == [] and lh.router.stop_requests == {}  # nothing happens until a button is pressed


def test_nothing_to_launch_or_stop(lh):
    lh.sign_in()
    lh.f.running.add("my-app")
    lh.send("/launch")
    assert "every launchable session is running" in lh.bot.texts()[-1]
    lh.f.running.clear()
    lh.send("/stop")
    assert "No sessions are running" in lh.bot.texts()[-1]


def test_who_buttons_are_gated_and_checked(lh):
    _press(lh, "wl:my-app")  # signed out
    lh.sign_in()
    _press(lh, "wl:notallowed")
    _press(lh, "ws:evil")
    assert lh.f.opened == [] and lh.router.stop_requests == {}


@pytest.mark.parametrize("rc,closes", [(143, True), (137, True), (0, False), (1, False)])
def test_window_closes_only_when_stop_closed_claude(tmp_path, rc, closes):
    import subprocess
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "claude").write_text(f"#!/bin/bash\nexit {rc}\n")
    (bindir / "claude").chmod(0o755)
    prompt = tmp_path / "p"
    prompt.write_text("hi")
    script = INNER.replace("exec bash -i", "echo SHELL-STAYS")
    out = subprocess.run(["bash", "-c", script, "name", str(prompt), "auto"], capture_output=True, text=True,
                         env={"PATH": f"{bindir}:/usr/bin:/bin"}, timeout=10).stdout
    assert ("SHELL-STAYS" not in out) == closes
    assert not prompt.exists()
