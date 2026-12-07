"""/allow and /disallow: add or remove sessions from Telegram, only for repos already on disk, and
only once the owner confirms with a button."""
from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from claude_tg import config as C
from claude_tg.repos import find_repos, origin_name
from claude_tg.router import Router

from conftest import Harness


def make_repo(folder: Path, url: str | None) -> Path:
    (folder / ".git").mkdir(parents=True)
    remote = f'[remote "origin"]\n\turl = {url}\n\tfetch = +refs/heads/*:refs/remotes/origin/*\n' if url else ""
    (folder / ".git" / "config").write_text(f"[core]\n\tbare = false\n{remote}")
    return folder


CONFIG = """\
telegram_owner_id = 1
allowed_sessions = [
  "my-app",
  "otherproj",
]
repo_roots = ["{root}"]

[launch]
"my-app" = "~/code/my-app"

[extra]
"oolite" = "keep me"
"""


@pytest.fixture
def ah(tmp_path):
    root = tmp_path / "code"
    make_repo(root / "oolite", "git@github.com:me/oolite.git")
    make_repo(root / "oolite-helper", "https://github.com/me/oolite-helper")
    make_repo(root / "games" / "spell", "https://github.com/me/spellbound3d.git")
    make_repo(root / "my-app", "https://github.com/me/my-app.git")
    cfgdir = tmp_path / "cfg"
    cfgdir.mkdir()
    (cfgdir / "config.toml").write_text(CONFIG.format(root=root))
    (cfgdir / "config.toml").chmod(0o600)
    h = Harness(tmp_path)
    h.cfg = C.load_config(cfgdir)
    h.cfg.telegram_owner_id = h.router.cfg.telegram_owner_id
    h.cfg.github_owner_id = h.router.cfg.github_owner_id
    h.router = Router(h.cfg, h.bot, h.store, h.auth, h.login, h.registry, tmp_path / "inbox", now=h.clock,
                      config_dir=cfgdir)
    h.root, h.cfgdir = root, cfgdir
    h.sign_in()
    return h


def press(h, data, mid=1):
    h.router.handle_update({"callback_query": {"id": "c", "from": {"id": h.cfg.telegram_owner_id}, "data": data,
                            "message": {"message_id": mid, "chat": {"id": h.cfg.telegram_owner_id,
                                                                    "type": "private"}}}})


def buttons(m):
    return {b["text"]: b["callback_data"] for row in m["reply_markup"]["inline_keyboard"] for b in row}


def saved(h) -> dict:
    return tomllib.loads((h.cfgdir / "config.toml").read_text())


# -- finding repos ------------------------------------------------------------

def test_find_repos_reads_the_origin_name_two_levels_deep(tmp_path):
    make_repo(tmp_path / "a", "git@github.com:me/alpha.git")
    make_repo(tmp_path / "group" / "b", "https://github.com/me/beta")
    make_repo(tmp_path / "group" / "deeper" / "c", "https://github.com/me/gamma")  # three levels: not found
    make_repo(tmp_path / "noremote", None)
    make_repo(tmp_path / ".hidden" / "d", "https://github.com/me/delta")
    make_repo(tmp_path / "node_modules", "https://github.com/me/nm")
    make_repo(tmp_path / "a" / "sub", "https://github.com/me/inside")  # inside a repo: not searched
    (tmp_path / "wt").mkdir()
    (tmp_path / "wt" / ".git").write_text("gitdir: /elsewhere\n")  # a worktree: not a main checkout
    found = find_repos([str(tmp_path)])
    assert found == {"alpha": [str(tmp_path / "a")], "beta": [str(tmp_path / "group" / "b")],
                     "noremote": [str(tmp_path / "noremote")]}


def test_find_repos_lists_every_checkout_shortest_first(tmp_path):
    make_repo(tmp_path / "x" / "longer-name", "https://github.com/me/same")
    make_repo(tmp_path / "same", "https://github.com/me/same")
    assert find_repos([str(tmp_path)])["same"] == [str(tmp_path / "same"), str(tmp_path / "x" / "longer-name")]


def test_find_repos_ignores_missing_roots(tmp_path):
    assert find_repos([str(tmp_path / "nope")]) == {}


def test_origin_name_of_a_folder_without_git(tmp_path):
    assert origin_name(tmp_path) is None


# -- /allow -------------------------------------------------------------------

def test_allow_asks_first_and_changes_nothing_until_confirmed(ah):
    before = (ah.cfgdir / "config.toml").read_text()
    ah.send("/allow oolite")
    m = ah.bot.sent[-1]
    assert f"Found oolite at {ah.root / 'oolite'}" in m["text"]
    assert set(buttons(m)) == {"✅ Allow", "Cancel"}
    assert (ah.cfgdir / "config.toml").read_text() == before
    assert not ah.cfg.is_allowed("oolite")


def test_allow_confirmed_saves_and_takes_effect_now(ah):
    ah.send("/allow oolite")
    press(ah, buttons(ah.bot.sent[-1])["✅ Allow"])
    assert ah.cfg.is_allowed("oolite")
    assert ah.cfg.launch["oolite"] == str(ah.root / "oolite")
    data = saved(ah)
    assert data["allowed_sessions"] == ["my-app", "otherproj", "oolite"]
    assert data["launch"] == {"my-app": "~/code/my-app", "oolite": str(ah.root / "oolite")}
    assert data["extra"] == {"oolite": "keep me"}  # other tables untouched
    assert data["repo_roots"] == [str(ah.root)]
    assert "✅ oolite is allowed" in ah.bot.edits[-1][1]
    assert (ah.cfgdir / "config.toml").stat().st_mode & 0o777 == 0o600


def test_allow_button_works_once(ah):
    ah.send("/allow oolite")
    ok = buttons(ah.bot.sent[-1])["✅ Allow"]
    press(ah, ok)
    press(ah, ok)
    assert ah.bot.callbacks[-1][1].startswith("That's out of date")
    assert saved(ah)["allowed_sessions"].count("oolite") == 1


def test_cancel_changes_nothing(ah):
    before = (ah.cfgdir / "config.toml").read_text()
    ah.send("/allow oolite")
    b = buttons(ah.bot.sent[-1])
    press(ah, b["Cancel"])
    press(ah, b["✅ Allow"])  # the offer is gone after Cancel
    assert (ah.cfgdir / "config.toml").read_text() == before
    assert not ah.cfg.is_allowed("oolite")


def test_allow_prefix_ambiguous_offers_a_choice(ah):
    ah.send("/allow ool")
    m = ah.bot.sent[-1]
    assert "More than one" in m["text"]
    assert set(buttons(m)) == {"oolite", "oolite-helper"}
    press(ah, buttons(m)["oolite-helper"])
    confirm = ah.bot.sent[-1]
    assert "Found oolite-helper" in confirm["text"]
    press(ah, buttons(confirm)["✅ Allow"])
    assert ah.cfg.is_allowed("oolite-helper")


def test_allow_unique_prefix_and_nested_folder(ah):
    ah.send("/allow spell")
    m = ah.bot.sent[-1]
    assert f"Found spellbound3d at {ah.root / 'games' / 'spell'}" in m["text"]


def test_allow_unknown_repo(ah):
    ah.send("/allow nothing-here")
    assert "can't find a git repo called nothing-here" in ah.bot.sent[-1]["text"]


def test_allow_never_takes_a_path_from_telegram(ah, tmp_path):
    elsewhere = make_repo(tmp_path / "outside" / "evil", "https://github.com/me/evil")
    for text in (f"/allow {elsewhere}", "/allow ../outside/evil", "/allow evil"):
        ah.send(text)
        assert "can't find" in ah.bot.sent[-1]["text"]
        assert not ah.bot.sent[-1].get("reply_markup")
    assert not ah.cfg.is_allowed("evil")


def test_allow_already_allowed(ah):
    ah.send("/allow my-app")
    assert ah.bot.sent[-1]["text"] == "my-app is allowed already."


def test_allow_keeps_an_existing_launch_folder(ah):
    ah.cfg.allowed_sessions.remove("my-app")
    ah.send("/allow my-app")
    assert "/launch will open it in ~/code/my-app" in ah.bot.sent[-1]["text"]
    press(ah, buttons(ah.bot.sent[-1])["✅ Allow"])
    assert saved(ah)["launch"]["my-app"] == "~/code/my-app"


def test_allow_rechecks_the_folder_when_confirmed(ah):
    ah.send("/allow oolite")
    ok = buttons(ah.bot.sent[-1])["✅ Allow"]
    (ah.root / "oolite" / ".git" / "config").write_text('[remote "origin"]\n\turl = https://x/other.git\n')
    press(ah, ok)
    assert "isn't oolite any more" in ah.bot.edits[-1][1]
    assert not ah.cfg.is_allowed("oolite")


def test_allow_with_no_name_lists_repos_not_yet_allowed(ah):
    ah.send("/allow")
    m = ah.bot.sent[-1]
    assert set(buttons(m)) == {"oolite", "oolite-helper", "spellbound3d"}


def test_allow_needs_repo_roots(ah):
    ah.cfg.repo_roots = []
    ah.send("/allow oolite")
    assert "Set repo_roots" in ah.bot.sent[-1]["text"]


def test_allow_off_without_a_config_dir(h):
    h.sign_in()
    h.send("/allow oolite")
    assert "aren't available" in h.bot.sent[-1]["text"]
    h.send("/disallow my-app")
    assert "aren't available" in h.bot.sent[-1]["text"]
    assert h.cfg.is_allowed("my-app")


# -- /disallow ----------------------------------------------------------------

def test_disallow_confirmed_removes_from_list_and_launch(ah):
    ah.send("/disallow my")
    m = ah.bot.sent[-1]
    assert m["text"].startswith("Take my-app off the allow-list?")
    assert ah.cfg.is_allowed("my-app")
    press(ah, buttons(m)["Remove"])
    assert not ah.cfg.is_allowed("my-app")
    assert "my-app" not in ah.cfg.launch
    data = saved(ah)
    assert data["allowed_sessions"] == ["otherproj"]
    assert data["launch"] == {}
    assert data["extra"] == {"oolite": "keep me"}
    assert "my-app" not in ah.router.candidates()


def test_disallow_unknown(ah):
    ah.send("/disallow zzz")
    assert ah.bot.sent[-1]["text"] == "zzz isn't on the allow-list."


def test_disallow_with_no_name_lists_allowed(ah):
    ah.send("/disallow")
    assert set(buttons(ah.bot.sent[-1])) == {"my-app", "otherproj"}


# -- gating -------------------------------------------------------------------

def test_signed_out_cannot_allow_or_press(ah):
    ah.send("/allow oolite")
    ok = buttons(ah.bot.sent[-1])["✅ Allow"]
    ah.send("/logout")
    press(ah, ok)
    assert ah.bot.callbacks[-1][1] == "Send /login first."
    ah.send("/allow oolite")
    assert "signed out" in ah.bot.sent[-1]["text"]
    assert not ah.cfg.is_allowed("oolite")


def test_someone_else_cannot_press(ah):
    ah.send("/allow oolite")
    ok = buttons(ah.bot.sent[-1])["✅ Allow"]
    ah.router.handle_update({"callback_query": {"id": "c", "from": {"id": 999}, "data": ok,
                             "message": {"message_id": 1, "chat": {"id": 999, "type": "private"}}}})
    assert not ah.cfg.is_allowed("oolite")


# -- config writers -----------------------------------------------------------

def test_set_launch_creates_the_table_and_only_touches_it(tmp_path):
    (tmp_path / "config.toml").write_text('oolite = 1\nallowed_sessions = []\n')
    C.set_launch(tmp_path, "oolite", "/x/oolite")
    C.set_launch(tmp_path, "oolite", "/y/oolite")
    data = tomllib.loads((tmp_path / "config.toml").read_text())
    assert data == {"oolite": 1, "allowed_sessions": [], "launch": {"oolite": "/y/oolite"}}
    C.remove_launch(tmp_path, "oolite")
    assert tomllib.loads((tmp_path / "config.toml").read_text())["oolite"] == 1


def test_remove_launch_handles_bare_and_quoted_keys(tmp_path):
    (tmp_path / "config.toml").write_text('[launch]\na = "1"\n"b" = "2"\nc = "3"\n')
    C.remove_launch(tmp_path, "a")
    C.remove_launch(tmp_path, "b")
    assert tomllib.loads((tmp_path / "config.toml").read_text()) == {"launch": {"c": "3"}}


def test_a_write_that_would_break_the_file_writes_nothing(tmp_path):
    bad = 'allowed_sessions = ["a"]\n[launch\n'
    (tmp_path / "config.toml").write_text(bad)
    with pytest.raises(ValueError):
        C.save_allowed(tmp_path, ["a", "b"])
    assert (tmp_path / "config.toml").read_text() == bad
