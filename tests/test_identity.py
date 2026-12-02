from __future__ import annotations

import os
import subprocess

from claude_tg.identity import Registry, find_claude, name_from_remote, repo_name, session_key


def git(cwd, *args):
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True)


def test_name_from_remote():
    assert name_from_remote("git@github.com:acme-dev/my-app.git") == "my-app"
    assert name_from_remote("https://github.com/acme-dev/my-app") == "my-app"
    assert name_from_remote("https://github.com/x/y.git/") == "y"


def test_repo_name_from_origin_in_worktree_and_subfolder(tmp_path):
    repo = tmp_path / "my_app_checkout"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "x")
    git(repo, "remote", "add", "origin", "git@github.com:acme-dev/my-app.git")
    wt = tmp_path / "wt-0094"
    git(repo, "worktree", "add", "-q", str(wt))
    (wt / "sub").mkdir()
    repo_name.cache_clear()
    assert repo_name(str(repo)) == "my-app"
    assert repo_name(str(wt / "sub")) == "my-app"


def test_repo_name_without_remote_uses_main_folder(tmp_path):
    repo = tmp_path / "myproj"
    repo.mkdir()
    git(repo, "init", "-q")
    repo_name.cache_clear()
    assert repo_name(str(repo)) == "myproj"


def test_not_a_repo(tmp_path):
    repo_name.cache_clear()
    assert repo_name(str(tmp_path)) is None


def test_registry_suffixes_and_reuse():
    live = {"a", "b", "c"}
    r = Registry(alive=lambda k: k in live)
    assert r.name_for("my-app", "a") == "my-app"
    assert r.name_for("my-app", "b") == "my-app#2"
    assert r.name_for("my-app", "a") == "my-app"
    assert r.name_for("otherproj", "c") == "otherproj"
    live.discard("a")
    assert r.name_for("my-app", "d") == "my-app"  # freed name is reused
    live.add("d")
    assert r.live_names() == ["my-app", "my-app#2", "otherproj"]


def test_session_key_without_claude_is_shell_session():
    # pytest isn't run under a process called "claude" in CI; under Claude Code it is.
    key = session_key(os.getpid())
    if find_claude(os.getpid()):
        assert key.startswith("claude:")
    else:
        assert key == f"sid:{os.getsid(os.getpid())}"


def test_chosen_session_name(tmp_path, monkeypatch):
    import json

    from claude_tg.identity import chosen_session_name, clean_name
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    (tmp_path / "sessions").mkdir()
    def write(pid, **d):
        (tmp_path / "sessions" / f"{pid}.json").write_text(json.dumps(d))
    write(11, name="steve", nameSource="user")
    write(12, name="my-app-06", nameSource="derived")
    write(13, name="Big Refactor!", nameSource="user")
    (tmp_path / "sessions" / "14.json").write_text("not json")
    assert chosen_session_name("claude:11:5") == "steve"
    assert chosen_session_name("claude:12:5") is None      # generated names change every session
    assert chosen_session_name("claude:13:5") == "Big-Refactor"
    assert chosen_session_name("claude:14:5") is None      # unreadable: fall back to the repo name
    assert chosen_session_name("claude:99:5") is None
    assert chosen_session_name("sid:11") is None
    assert clean_name("  ") is None and len(clean_name("x" * 100)) == 40


def test_registry_uses_the_wanted_name():
    live = {"a", "b"}
    r = Registry(alive=lambda k: k in live)
    assert r.name_for("my-app", "a", "steve") == "steve"
    assert r.name_for("other", "b", "steve") == "steve#2"
    assert r.name_for("my-app", "a", None) == "my-app"  # renamed back


def test_only_registered_claude_processes_are_sessions(tmp_path, monkeypatch):
    from claude_tg.identity import is_claude_session
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    (tmp_path / "sessions").mkdir()
    (tmp_path / "sessions" / f"{os.getpid()}.json").write_text("{}")
    assert is_claude_session(os.getpid())
    assert not is_claude_session(os.getppid())  # e.g. the editor's Chrome MCP helper: no session file


def test_without_a_sessions_folder_known_helpers_are_ruled_out(tmp_path, monkeypatch):
    import subprocess
    import sys

    from claude_tg.identity import is_claude_session
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))  # no sessions/ inside
    helper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(5)", "--claude-in-chrome-mcp"])
    plain = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(5)"])
    try:
        assert not is_claude_session(helper.pid)
        assert is_claude_session(plain.pid)
    finally:
        helper.kill()
        plain.kill()
