"""claude-tg-setup: create the config files, and pair the bot with your Telegram user id.

    claude-tg-setup init        create ~/.config/claude-tg/ with config.toml and an empty secrets.env (chmod 600)
    claude-tg-setup token       paste the BotFather token (hidden input); it is checked and stored in secrets.env
    claude-tg-setup github-app  create the GitHub OAuth App (opens the form), then check and store its client id
    claude-tg-setup pair        with the service stopped: send /start to the bot, confirm the id shown here
    claude-tg-setup check       show what's set up (never prints secrets)

Secrets are only ever read with hidden input and written to secrets.env (chmod 600). Nothing here
prints, logs or passes them on the command line.
"""
from __future__ import annotations

import getpass
import re
import subprocess
import webbrowser
import sys
import time

from . import config as C
from .github import check_client_id, user_id
from .telegram import Bot, TelegramError


def _toml_str(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def init() -> int:
    d = C.config_dir()
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    d.chmod(0o700)
    cfg, sec = d / "config.toml", d / "secrets.env"
    if not cfg.exists():
        cfg.write_text(C.CONFIG_TEMPLATE)
        print(f"created {cfg}")
    if not sec.exists():
        C.write_private(sec, C.SECRETS_TEMPLATE)
        print(f"created {sec} (chmod 600): put the bot token after TELEGRAM_BOT_TOKEN= in your editor")
    sec.chmod(0o600)
    return 0


OAUTH_FORM = "https://github.com/settings/applications/new"
REPO_URL = "https://github.com/stickleprojects/home-telegram-interface"
CLIENT_ID_RE = re.compile(r"^(Ov23[A-Za-z0-9]{16}|Iv1\.[0-9a-f]{16}|[A-Za-z0-9.]{16,40})$")


def token() -> int:
    init()
    tok = getpass.getpass("Bot token from BotFather (input hidden): ").strip()
    if not re.fullmatch(r"\d{5,}:[A-Za-z0-9_-]{30,}", tok):
        print("That doesn't look like a bot token (digits:letters). Nothing saved.")
        return 1
    try:
        me = Bot(tok).get_me()
    except TelegramError as e:
        print(f"Telegram didn't accept it ({e}). Nothing saved.")
        return 1
    C.set_secret(C.config_dir(), "TELEGRAM_BOT_TOKEN", tok)
    print(f"Saved the token for @{me.get('username')} in {C.config_dir() / 'secrets.env'} (chmod 600).")
    return 0


def github_app(open_browser: bool = True) -> int:
    init()
    print("GitHub has no API for creating OAuth Apps, so this opens the form for you to submit.")
    print("Fill it in with:\n")
    print("  Application name            claude-tg (home laptop)")
    print(f"  Homepage URL                {REPO_URL}")
    print("  Application description     (optional) Telegram bridge sign-in, identity only")
    print("  Authorization callback URL  http://localhost")
    print("  Enable Device Flow          TICK THIS\n")
    print("Then press Register application. Don't generate a client secret: it isn't needed.\n")
    print(f"Form: {OAUTH_FORM}")
    if open_browser:
        webbrowser.open(OAUTH_FORM)
    for _ in range(3):
        cid = input("\nClient ID (shown on the app's page; not secret): ").strip()
        if not CLIENT_ID_RE.match(cid):
            print("That doesn't look like a client id.")
            continue
        result = check_client_id(cid)
        if result == "device_flow_disabled":
            print("GitHub says Device Flow is off for that app: tick 'Enable Device Flow' on its page, "
                  "save, then enter the id again.")
            continue
        if result != "ok":
            print(f"GitHub didn't accept that client id ({result}).")
            continue
        C.set_value(C.config_dir(), "github_client_id", f'"{cid}"')
        print(f"Checked with GitHub and saved github_client_id in {C.config_dir() / 'config.toml'}.")
        break
    else:
        print("Nothing saved.")
        return 1
    if C.load_config().github_owner_id <= 0 and not _set_github_owner():
        return 1
    if input("Did you generate a client secret? [y/N] ").strip().lower() == "y":
        print("It isn't needed: the best thing is to delete it on the app's page.")
        if input("Store it anyway, in secrets.env (chmod 600)? [y/N] ").strip().lower() == "y":
            sec = getpass.getpass("Client secret (input hidden): ").strip()
            if sec:
                C.set_secret(C.config_dir(), "GITHUB_CLIENT_SECRET", sec)
                print("Stored GITHUB_CLIENT_SECRET in secrets.env.")
    print("Done. Restart the service if it's running: systemctl --user restart claude-tg")
    return 0


def _set_github_owner() -> bool:
    """Ask which GitHub account is you, and save its numeric id (only that account can /login)."""
    for _ in range(3):
        name = input("Your GitHub username (the only account that may sign in): ").strip().lstrip("@")
        if not re.fullmatch(r"[A-Za-z0-9-]{1,39}", name):
            print("That isn't a GitHub username.")
            continue
        uid = user_id(name)
        if uid is None:
            print(f"GitHub has no account called {name}.")
            continue
        if input(f"{name} is account id {uid}. Save it? [y/N] ").strip().lower() == "y":
            C.set_value(C.config_dir(), "github_owner_id", str(uid))
            print("Saved github_owner_id in config.toml.")
            return True
    print("github_owner_id not saved.")
    return False


def _service_active() -> bool:
    r = subprocess.run(["systemctl", "--user", "is-active", "--quiet", "claude-tg"], check=False)
    return r.returncode == 0


def pair() -> int:
    if _service_active():
        print("Stop the service first (systemctl --user stop claude-tg): only one poller may run.")
        return 1
    token = C.load_secrets().get("TELEGRAM_BOT_TOKEN", "")
    if not token:
        print("TELEGRAM_BOT_TOKEN is empty in ~/.config/claude-tg/secrets.env")
        return 1
    bot = Bot(token)
    try:
        me = bot.get_me()
    except TelegramError as e:
        print(f"The token didn't work: {e}")
        return 1
    print(f"Bot: @{me.get('username')}. Send it /start from your phone now (waiting up to 5 minutes)...")
    offset, start, deadline = 0, time.time() - 5, time.time() + 300
    while time.time() < deadline:
        for u in bot.get_updates(offset, timeout=30):
            offset = u["update_id"] + 1
            m = u.get("message") or {}
            frm = m.get("from") or {}
            if m.get("date", 0) < start or (m.get("chat") or {}).get("type") != "private" or frm.get("is_bot"):
                continue
            who = " ".join(x for x in (frm.get("first_name"), frm.get("last_name")) if x)
            uname = f" (@{frm['username']})" if frm.get("username") else ""
            print(f"Message from Telegram user id {frm['id']}: {who}{uname}, text {m.get('text', '')!r}")
            if input("Is that you? [y/N] ").strip().lower() == "y":
                bot.get_updates(offset, timeout=0)  # mark it read
                C.set_owner_id(C.config_dir(), frm["id"])
                if not C.load_config().owner_name and frm.get("first_name"):
                    C.set_value(C.config_dir(), "owner_name", _toml_str(frm["first_name"]))
                bot.send_message(frm["id"], "Paired with claude-tg. Send /login to sign in with GitHub.")
                print("Saved telegram_owner_id in config.toml.")
                return 0
            print("Not saved. Waiting for another message...")
    print("Nothing arrived in 5 minutes.")
    return 1


def check() -> int:
    d = C.config_dir()
    cfg = C.load_config()
    try:
        sec = C.load_secrets()
        token_ok = bool(sec.get("TELEGRAM_BOT_TOKEN"))
        extra = sorted(k for k, v in sec.items() if v and k != "TELEGRAM_BOT_TOKEN")
    except (FileNotFoundError, C.SecretsError) as e:
        print(f"secrets.env: {e}")
        token_ok, extra = False, []
    print(f"config dir:        {d}")
    print(f"bot token set:     {'yes' if token_ok else 'NO'}")
    if extra:
        print(f"other secrets:     {', '.join(extra)}")
    print(f"telegram owner id: {cfg.telegram_owner_id or 'NOT PAIRED'}")
    print(f"owner name:        {cfg.owner}")
    print(f"github client id:  {'set' if cfg.github_client_id else 'NOT SET'}")
    print(f"github owner id:   {cfg.github_owner_id or 'NOT SET'}")
    print(f"allowed sessions:  {', '.join(cfg.allowed_sessions)}")
    print(f"service running:   {'yes' if _service_active() else 'no'}")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    cmd = args[0] if args else ""
    if cmd == "init":
        return init()
    if cmd == "token":
        return token()
    if cmd == "github-app":
        return github_app("--no-browser" not in args)
    if cmd == "pair":
        return pair()
    if cmd == "check":
        return check()
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main())
