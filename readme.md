<div align="center">

<img src="docs/icon.svg" alt="claude-tg icon" width="128" height="128">

# claude-tg

**Keep in touch with your Claude Code sessions from Telegram while you're away from the laptop.**

Sessions send you updates and screenshots. You reply from your phone, and each reply goes back to the right session.

[![pytest](https://github.com/stickleprojects/home-telegram-interface/actions/workflows/test.yml/badge.svg)](https://github.com/stickleprojects/home-telegram-interface/actions/workflows/test.yml)
[![secret-scan](https://github.com/stickleprojects/home-telegram-interface/actions/workflows/secret-scan.yml/badge.svg)](https://github.com/stickleprojects/home-telegram-interface/actions/workflows/secret-scan.yml)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-1F78B4)
![stdlib only](https://img.shields.io/badge/dependencies-stdlib%20only-F7C948)
![cost](https://img.shields.io/badge/cost-free-2ea44f)

</div>

---

## ✨ What it does

| | |
|---|---|
| 📨 **Updates from any session** | `tg send "build done"` or `tg photo shot.png`. Each message is labelled with the session's name automatically. |
| ↩️ **Replies reach the right session** | Reply to a session's message, use `/to my …`, or send a plain message to the session you used last. |
| ⏳ **Wait or check, without blocking** | Each session has its own inbox. Any number of sessions can `tg wait` at once. |
| 👀 **See what's happening** | Reactions show when your message is queued and read, and Telegram shows **typing…** while the session works on it. |
| 🚀 **Start and stop sessions** | `/launch my` opens a stopped session in a terminal window. `/stop my` asks the session to get to a safe point, and closes it only once it confirms. |
| 🔐 **Only you, signed in** | It accepts your Telegram account only, and only after a GitHub sign-in in the last 7 days. |
| 🪶 **Light and free** | One idle long-poll, about 20 MB of memory, standard library only. It needs no server, public address or paid service. |

> **A Telegram message counts only for what it plainly says.** Nothing here turns a message into an
> approval of a PR, a merge, a cloud change or a cost limit. Those stay with a click on GitHub or a
> word at the terminal.

## 🧭 How it works

```mermaid
flowchart LR
    phone["📱 Telegram<br/>(you)"] <-- "Bot API<br/>(outgoing calls only)" --> svc
    subgraph laptop["💻 Laptop"]
        svc["claude-tg service<br/>(systemd user unit,<br/>the only poller)"]
        svc <-- "Unix socket<br/>(chmod 600)" --> a["my-app<br/>tg send / wait"]
        svc <--> b["my-api<br/>tg send / wait"]
        svc <--> c["… other allowed<br/>sessions"]
    end
    svc -. "sign-in check<br/>(device flow)" .-> gh["🐙 GitHub"]
```

- **The service** ([`service.py`](claude_tg/service.py)) is the only program that talks to the bot. It long-polls Telegram and serves sessions on a private socket.
- **Sessions never state their own name.** The service gets the caller's process id from the kernel, finds the folder it's running in, and works out that folder's git repo (every worktree of a repo counts as that repo). An allow-list says which repos may use the bot.
- **What a session is called:**

  | The Claude session… | Is called | Example |
  |---|---|---|
  | was given a name (`claude --name steve`, or renamed) | that name | `[steve]`, `/to steve …` |
  | has Claude's automatic name | its repo's name | `[my-app]`, `/to my …` |
  | shares its name with another running session | the name plus `#2`, `#3` … | `[my-app#2]` |

  Whatever the name, the allow-list is checked against the **repo**. So naming a session can't get it past the allow-list, and a session can't take another allowed repo's name.
- **Routing** ([`router.py`](claude_tg/router.py)) follows fixed rules, with no AI and no guessing:

  | You send | It goes to |
  |---|---|
  | A reply to a session's message | that session |
  | `/to <session> <text>` | that session (a prefix is enough) |
  | A plain message | the last session you sent to; the first time, buttons let you pick |

## 💬 In Telegram

| Command | What it does |
|---|---|
| `/to <session> <text>` | Send a message to a session |
| `/launch <session> [text]` | Start a session that isn't running, in a terminal window on the laptop |
| `/stop <session>` | Ask a session to reach a safe point; it's closed once it confirms |
| `/who` | List sessions: running, not running, or launchable |
| `/allow <repo>` · `/disallow <session>` | Let a repo on the laptop use the bot, or take one off; you confirm with a button first |
| `/login` · `/logout` | Sign in with GitHub (every 7 days) · sign out |
| `/help` | Show the commands (an unknown command shows them too) |

### What you'll see

After you send a message, the bot shows how far it has got:

| You see | On | Means | Set by |
|---|---|---|---|
| 👌 | your message | queued: it's in the session's inbox | the service, when it routes your message |
| 👀 | your message | read: the session has picked it up (`tg check` / `tg wait`) | the service, when the session collects it |
| **typing…** | the top of the chat | working: that session's Claude is busy on it | the service, from Claude Code's busy/idle status |
| `[my-app] …` | a new message | the session's answer | the session, with `tg send` |

"typing…" stops when the session answers, after it has been idle for 20 seconds, or after 30 minutes at most. It costs nothing: no Claude usage, and while a session works it reads one small file and sends one tiny request to Telegram every 4 seconds. Claude sessions never set reactions themselves; they only send text and photos.

## 🤖 In a Claude session

Sessions load the [`telegram-me`](skill/telegram-me/SKILL.md) skill, which uses [`bin/tg`](bin/tg):

```bash
tg send "Tests pass; opening the PR now."     # text (or: … | tg send -)
tg photo /abs/path/screenshot.png "new menu"  # PNG / JPG / WebP, up to 10 MB
tg check                                      # any messages for me? (returns at once)
tg wait                                       # block until one arrives (run it in the background)
tg whoami                                     # this session's name, or why it's refused
tg shutdown-ready | tg shutdown-refuse "why"  # answer a /stop
```

## 🔐 Security model

| Check | How |
|---|---|
| **Who is speaking** | Only your Telegram user id, in a private chat. Anyone else is ignored silently. |
| **Proof it's you** | `/login` starts a GitHub device-flow sign-in with no scopes, and the service checks the account's **numeric id**. It links the sign-in to your Telegram id for 7 days, then asks you to sign in again. The GitHub token is used once, for that check, and then dropped. |
| **Signed out** | Nothing is passed on, and the bot replies "send /login". Updates *to* you keep working. |
| **Which sessions** | The allow-list in `config.toml`, matched on the repo of the folder the kernel reports for the caller, never on a name the session was given. |
| **Allowing from Telegram** | `/allow` only finds git repos already on disk under `repo_roots`; no path ever comes from Telegram. Nothing changes until you press **Allow**, and the sign-in gate applies as for everything else. |
| **Starting and stopping sessions** | Only folders listed in config. The service refuses to start a session that's already running. A session is closed only after it confirms, and only that session is closed. |
| **Secrets** | Kept in `~/.config/claude-tg/` (chmod 600) and never in this repo, a log or a chat. Commits are scanned by gitleaks before they're made and again in CI. |

## 🚀 Setup

Everything is free. [docs/SETUP.md](docs/SETUP.md) has the full walkthrough. In short:

```bash
make install                      # .venv, ~/.config/claude-tg/, user service, skill link
bin/claude-tg-setup token         # paste the BotFather token (input is hidden)
bin/claude-tg-setup github-app    # create the OAuth App; the client id is checked and saved
bin/claude-tg-setup pair          # send /start to the bot; confirm your Telegram id
systemctl --user start claude-tg  # then send /login in Telegram
```

## 🛠️ Development

```bash
make setup   # turn on the gitleaks pre-commit hook (once per clone)
make test    # pytest in .venv (a few seconds; nothing is installed system-wide)
journalctl --user -u claude-tg -f   # service logs (no message text, no secrets)
```

`main` is protected: changes go in by pull request, and the `gitleaks` and `pytest` checks must pass.

<details>
<summary>📁 Layout</summary>

```
claude_tg/
  service.py    the service: Telegram poll loop and Unix-socket server
  router.py     incoming messages: sign-in gate, routing, /launch, /stop, /allow
  identity.py   who's calling: SO_PEERCRED → folder → git repo, plus the name it was given
  auth.py       sign-in state and the GitHub device flow
  github.py     GitHub calls; is_owner() checks the numeric id
  launcher.py   opens a stopped session in a terminal window
  repos.py      finds git repos under repo_roots, for /allow
  store.py      SQLite state: inboxes, which message came from which session
  telegram.py   small Bot API client (errors never include the token)
  client.py     the `tg` command
  setup_cli.py  claude-tg-setup: init, token, github-app, pair, check
skill/telegram-me/   the Claude skill sessions load
systemd/             the user unit (Nice=10, CPUQuota=10%)
tests/               pytest: sign-in gate, routing, socket end to end, start/stop, /allow, secrets
```

</details>
