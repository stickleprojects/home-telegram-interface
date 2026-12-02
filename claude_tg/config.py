"""Paths, settings (config.toml) and secrets (secrets.env).

Settings are not secret. Secrets (the bot token, and an OAuth client secret if one ever exists)
live in secrets.env, which must be chmod 600: the service refuses to start otherwise.
"""
from __future__ import annotations

import os
import re
import stat
import tomllib
from dataclasses import dataclass, field
from pathlib import Path


def config_dir() -> Path:
    return Path(os.environ.get("CLAUDE_TG_CONFIG_DIR", Path.home() / ".config" / "claude-tg"))


def state_dir() -> Path:
    return Path(os.environ.get("CLAUDE_TG_STATE_DIR", Path.home() / ".local" / "state" / "claude-tg"))


def socket_path() -> Path:
    if "CLAUDE_TG_SOCKET" in os.environ:
        return Path(os.environ["CLAUDE_TG_SOCKET"])
    run = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return Path(run) / "claude-tg.sock"


CONFIG_TEMPLATE = """\
# claude-tg settings. Nothing here is secret; the bot token goes in secrets.env.

# Your Telegram user id, and the name sessions call you by. `claude-tg-setup pair` fills these in.
telegram_owner_id = 0
owner_name = ""

# The GitHub account that counts as you: its numeric id, which survives a rename.
# `claude-tg-setup github-app` looks it up from your username.
github_owner_id = 0

# Client ID of the GitHub OAuth App (device flow, no scopes). Not secret.
github_client_id = ""

# Sessions (git repo names, as in the origin remote) that may use the bot.
allowed_sessions = []

# How long a GitHub sign-in lasts.
signin_days = 7

# /launch from Telegram: permission mode for launched sessions, how many launched sessions may run
# at once, and how soon one session may be launched again.
launch_permission_mode = "auto"
launch_max_running = 3
launch_cooldown_minutes = 5
# The terminal /launch opens (it must accept --window, --title=, --working-directory= and -x).
launch_terminal = "mate-terminal"

# Sessions that /launch may start, and the folder each opens in. No path ever comes from Telegram.
[launch]
# my-project = "~/code/my-project"
"""

SECRETS_TEMPLATE = """\
# claude-tg secrets. Keep this file chmod 600. Never commit, paste or log it.
TELEGRAM_BOT_TOKEN=
"""


@dataclass
class Config:
    telegram_owner_id: int = 0
    owner_name: str = ""
    github_owner_id: int = 0
    github_client_id: str = ""
    allowed_sessions: list[str] = field(default_factory=list)
    signin_days: int = 7
    # Sessions /launch may start: name -> folder. Only these, and only if also allowed.
    launch: dict[str, str] = field(default_factory=dict)
    launch_permission_mode: str = "auto"
    launch_max_running: int = 3
    launch_cooldown_minutes: int = 5
    launch_terminal: str = "mate-terminal"

    @property
    def owner(self) -> str:
        """How sessions refer to the owner in messages."""
        return self.owner_name.strip() or "the owner"

    def is_allowed(self, repo: str) -> bool:
        return repo in self.allowed_sessions


def load_config(directory: Path | None = None) -> Config:
    path = (directory or config_dir()) / "config.toml"
    data = tomllib.loads(path.read_text())
    cfg = Config()
    for key in Config.__dataclass_fields__:
        if key in data:
            setattr(cfg, key, data[key])
    return cfg


class SecretsError(Exception):
    pass


def check_private(path: Path) -> None:
    """Refuse a secrets file that group or others can read or write."""
    mode = path.stat().st_mode
    if mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise SecretsError(f"{path} must be chmod 600 (it is {oct(mode & 0o777)})")


def load_secrets(directory: Path | None = None) -> dict[str, str]:
    path = (directory or config_dir()) / "secrets.env"
    check_private(path)
    out: dict[str, str] = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def write_private(path: Path, text: str) -> None:
    """Write a file that only the owner can read, atomically."""
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def set_value(directory: Path, key: str, toml_value: str) -> None:
    """Set one top-level `key = value` line in config.toml (value already in TOML form)."""
    path = directory / "config.toml"
    text = path.read_text()
    line = f"{key} = {toml_value}"
    pattern = rf"(?m)^{re.escape(key)}\s*=.*$"
    if re.search(pattern, text):
        text = re.sub(pattern, lambda _m: line, text)
    else:
        text = line + "\n" + text
    path.write_text(text)


def set_owner_id(directory: Path, owner_id: int) -> None:
    set_value(directory, "telegram_owner_id", str(int(owner_id)))


def set_secret(directory: Path, key: str, value: str) -> None:
    """Add or replace one KEY=value line in secrets.env, keeping it chmod 600."""
    path = directory / "secrets.env"
    lines = path.read_text().splitlines() if path.exists() else []
    lines = [ln for ln in lines if not ln.strip().startswith(f"{key}=")]
    lines.append(f"{key}={value}")
    write_private(path, "\n".join(lines) + "\n")
