"""Secrets stay in a chmod 600 file and never reach logs or error messages."""
from __future__ import annotations

import io
import logging
import urllib.error
import urllib.request

import pytest

from claude_tg import config as C
from claude_tg import setup_cli
from claude_tg.service import RedactFilter
from claude_tg.telegram import Bot, TelegramError, split_text

TOKEN = "123456789:AAFakeTokenForTestsOnly_abcdefghijklm"


def test_secrets_file_must_be_private(tmp_path):
    p = tmp_path / "secrets.env"
    p.write_text(f"TELEGRAM_BOT_TOKEN={TOKEN}\n")
    p.chmod(0o644)
    with pytest.raises(C.SecretsError):
        C.load_secrets(tmp_path)
    p.chmod(0o600)
    assert C.load_secrets(tmp_path)["TELEGRAM_BOT_TOKEN"] == TOKEN


def test_set_secret_keeps_600_and_replaces(tmp_path):
    C.set_secret(tmp_path, "A", "1")
    C.set_secret(tmp_path, "A", "2")
    C.set_secret(tmp_path, "B", "3")
    p = tmp_path / "secrets.env"
    assert oct(p.stat().st_mode & 0o777) == "0o600"
    assert C.load_secrets(tmp_path) == {"A": "2", "B": "3"}


@pytest.mark.parametrize("exc", [
    urllib.error.URLError("boom"),
    TimeoutError(),
    urllib.error.HTTPError(f"https://api.telegram.org/bot{TOKEN}/getMe", 401, "Unauthorized", {},
                           io.BytesIO(b'{"ok":false,"description":"Unauthorized"}')),
])
def test_telegram_errors_never_include_the_token(monkeypatch, exc):
    monkeypatch.setattr(Bot, "RETRY_PAUSES", ())

    def boom(*a, **k):
        raise exc

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    with pytest.raises(TelegramError) as e:
        Bot(TOKEN).get_me()
    assert TOKEN not in str(e.value)
    assert e.value.__cause__ is None and e.value.__suppress_context__


def test_redact_filter(caplog):
    logger = logging.getLogger("redact-test")
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.addFilter(RedactFilter([TOKEN, ""]))
    logger.addHandler(handler)
    logger.warning("oops %s", f"https://api.telegram.org/bot{TOKEN}/x")
    assert TOKEN not in stream.getvalue() and "[redacted]" in stream.getvalue()


def test_split_text_prefers_newlines():
    parts = split_text("a" * 3000 + "\n" + "b" * 3000)
    assert parts == ["a" * 3000, "b" * 3000]
    assert all(len(p) <= 4096 for p in split_text("c" * 10000))


def test_set_value_in_config(tmp_path):
    (tmp_path / "config.toml").write_text(C.CONFIG_TEMPLATE)
    C.set_value(tmp_path, "github_client_id", '"Ov23liABCDEFGHIJ1234"')
    C.set_owner_id(tmp_path, 42)
    cfg = C.load_config(tmp_path)
    assert cfg.github_client_id == "Ov23liABCDEFGHIJ1234" and cfg.telegram_owner_id == 42
    assert cfg.allowed_sessions == [] and cfg.github_owner_id == 0 and cfg.owner == "the owner"


@pytest.fixture
def cfgdir(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_TG_CONFIG_DIR", str(tmp_path / "cfg"))
    return tmp_path / "cfg"


def test_init_creates_private_files(cfgdir):
    setup_cli.init()
    assert oct(cfgdir.stat().st_mode & 0o777) == "0o700"
    assert oct((cfgdir / "secrets.env").stat().st_mode & 0o777) == "0o600"


def test_github_app_stores_checked_client_id(cfgdir, monkeypatch, capsys):
    monkeypatch.setattr(setup_cli, "_set_github_owner", lambda: True)
    answers = iter(["not an id!", "Ov23liDISABLED000000", "Ov23liGOODGOODGOOD00", "n"])
    monkeypatch.setattr("builtins.input", lambda _p="": next(answers))
    monkeypatch.setattr(setup_cli, "check_client_id",
                        lambda cid: "device_flow_disabled" if "DISABLED" in cid else "ok")
    assert setup_cli.github_app(open_browser=False) == 0
    assert C.load_config(cfgdir).github_client_id == "Ov23liGOODGOODGOOD00"
    out = capsys.readouterr().out
    assert "Enable Device Flow" in out


def test_github_app_client_secret_goes_to_secrets_file_only(cfgdir, monkeypatch, capsys):
    monkeypatch.setattr(setup_cli, "_set_github_owner", lambda: True)
    answers = iter(["Ov23liGOODGOODGOOD00", "y", "y"])
    monkeypatch.setattr("builtins.input", lambda _p="": next(answers))
    monkeypatch.setattr(setup_cli, "check_client_id", lambda cid: "ok")
    monkeypatch.setattr(setup_cli.getpass, "getpass", lambda _p="": "s3cr3t-value-xyz")
    assert setup_cli.github_app(open_browser=False) == 0
    assert C.load_secrets(cfgdir)["GITHUB_CLIENT_SECRET"] == "s3cr3t-value-xyz"
    assert "s3cr3t-value-xyz" not in (cfgdir / "config.toml").read_text()
    assert "s3cr3t-value-xyz" not in capsys.readouterr().out


def test_token_is_checked_then_stored_and_never_printed(cfgdir, monkeypatch, capsys):
    monkeypatch.setattr(setup_cli.getpass, "getpass", lambda _p="": TOKEN)
    monkeypatch.setattr(setup_cli.Bot, "get_me", lambda self: {"username": "home_claude_bot"})
    assert setup_cli.token() == 0
    assert C.load_secrets(cfgdir)["TELEGRAM_BOT_TOKEN"] == TOKEN
    assert TOKEN not in capsys.readouterr().out


def test_bad_token_is_not_stored(cfgdir, monkeypatch):
    monkeypatch.setattr(setup_cli.getpass, "getpass", lambda _p="": TOKEN)

    def refuse(self):
        raise TelegramError("getMe: HTTP 401 Unauthorized")

    monkeypatch.setattr(setup_cli.Bot, "get_me", refuse)
    assert setup_cli.token() == 1
    assert C.load_secrets(cfgdir).get("TELEGRAM_BOT_TOKEN") == ""


def test_monospace_entity_covers_the_whole_text(monkeypatch):
    seen = {}

    def fake_post(self, method, body, ctype, timeout):
        seen.update(__import__("json").loads(body))
        return {"message_id": 1}

    monkeypatch.setattr(Bot, "_post", fake_post)
    Bot(TOKEN).send_message(1, "ABCD-1234", monospace=True)
    assert seen["entities"] == [{"type": "code", "offset": 0, "length": 9}]
    seen.clear()
    Bot(TOKEN).send_message(1, "plain")
    assert "entities" not in seen


def test_template_holds_nothing_personal(tmp_path):
    (tmp_path / "config.toml").write_text(C.CONFIG_TEMPLATE)
    cfg = C.load_config(tmp_path)
    assert (cfg.telegram_owner_id, cfg.owner_name, cfg.github_owner_id, cfg.github_client_id) == (0, "", 0, "")
    assert cfg.allowed_sessions == [] and cfg.launch == {}
    assert "/mnt/" not in C.CONFIG_TEMPLATE and "/home/" not in C.CONFIG_TEMPLATE


def test_github_app_asks_for_username_when_owner_not_set(cfgdir, monkeypatch):
    answers = iter(["Ov23liGOODGOODGOOD00", "not a name!", "octocat", "y", "n"])
    monkeypatch.setattr("builtins.input", lambda _p="": next(answers))
    monkeypatch.setattr(setup_cli, "check_client_id", lambda cid: "ok")
    monkeypatch.setattr(setup_cli, "user_id", lambda name: 583231 if name == "octocat" else None)
    assert setup_cli.github_app(open_browser=False) == 0
    assert C.load_config(cfgdir).github_owner_id == 583231


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_send_retries_after_a_connection_failure(monkeypatch):
    calls = []

    def flaky(req, timeout):
        calls.append(1)
        if len(calls) < 3:
            raise urllib.error.URLError(ConnectionRefusedError())
        return _Resp(b'{"ok": true, "result": {"message_id": 7}}')

    monkeypatch.setattr(urllib.request, "urlopen", flaky)
    monkeypatch.setattr("time.sleep", lambda s: None)
    assert Bot(TOKEN).send_message(1, "hi") == {"message_id": 7}
    assert len(calls) == 3


def test_send_gives_up_after_retries_and_never_retries_a_timeout(monkeypatch):
    calls = []

    def down(req, timeout):
        calls.append(1)
        raise urllib.error.URLError(OSError("network unreachable"))

    monkeypatch.setattr(urllib.request, "urlopen", down)
    monkeypatch.setattr("time.sleep", lambda s: None)
    with pytest.raises(TelegramError):
        Bot(TOKEN).send_message(1, "hi")
    assert len(calls) == 4  # first try + 3 retries
    calls.clear()

    def slow(req, timeout):
        calls.append(1)
        raise urllib.error.URLError(TimeoutError())

    monkeypatch.setattr(urllib.request, "urlopen", slow)
    with pytest.raises(TelegramError):
        Bot(TOKEN).send_message(1, "hi")
    assert len(calls) == 1  # it may have been delivered: don't send twice
