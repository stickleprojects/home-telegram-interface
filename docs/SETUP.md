# Setting up claude-tg

Everything here is free: a Telegram bot, a GitHub OAuth App and a systemd user service. The service
only makes outgoing calls (to api.telegram.org and github.com), so it needs no public address.

## 1. Install

```bash
cd home-telegram-interface    # wherever you cloned it
make install      # creates ~/.config/claude-tg/ (chmod 700), the user service and the skill link
```

## 2. Create the bot (BotFather) and store its token

1. In Telegram, open **@BotFather** and send `/newbot`.
2. Give it a display name (e.g. `Home Claude`) and a username ending in `bot`.
3. BotFather replies with a token. Copy it, then run:

   ```bash
   bin/claude-tg-setup token
   ```

   It reads the token with hidden input, checks it with Telegram, and stores it in
   `~/.config/claude-tg/secrets.env` (chmod 600). Never paste it anywhere else.
4. Optional, in BotFather: `/setjoingroups` → Disable (the bot only works in your private chat).

## 3. Create the GitHub OAuth App and store its client id

```bash
bin/claude-tg-setup github-app
```

GitHub has no API for creating OAuth Apps, so this opens the "New OAuth App" form
(<https://github.com/settings/applications/new>) and shows what to type:

| Field | Value |
|---|---|
| Application name | `claude-tg (home laptop)` |
| Homepage URL | `https://github.com/stickleprojects/home-telegram-interface` |
| Authorization callback URL | `http://localhost` (required by the form; the device flow doesn't use it) |
| Enable Device Flow | **ticked** |

Register it, then paste the **Client ID** at the prompt. The script checks it with GitHub (including
that Device Flow is on) and saves it in `config.toml`. Don't generate a client secret: the device flow
doesn't need one. If one exists anyway, the script can store it in `secrets.env` (hidden input), but
deleting it on GitHub is better. The sign-in asks for no scopes: it can read your public profile,
nothing else. It's an OAuth App, not a GitHub App (GitHub Apps always come with a private key and
secret that this doesn't need).

## 4. Pair your Telegram account, then start

```bash
bin/claude-tg-setup pair          # send /start to the bot; confirm the user id it shows
systemctl --user start claude-tg
bin/claude-tg-setup check         # shows what's set (never the secrets)
```

In Telegram, send `/login`, open github.com/login/device, enter the code, and approve. The bot
confirms you're signed in for 7 days. `allowed_sessions` in `config.toml` lists the sessions (git
repo names) that may use it. A session is called by the name you gave it (`claude --name steve`),
or else by its repo's name. Either way, the allow-list is checked against its repo.

Logs: `journalctl --user -u claude-tg -f` (no message text, no secrets).

## 5. Lock down Telegram (on your side)

- **Two-step verification password:** Settings → Privacy and Security → Two-Step Verification.
  Set a password and a recovery email.
- **Passcode lock on the app:** Settings → Privacy and Security → Passcode Lock (and auto-lock after
  a short time).
- **Active Sessions:** Settings → Devices. End any session you don't recognise, and review it now
  and then. Consider "Automatically terminate old sessions" → 1 month.

## Using it from Telegram

- Reply to a session's message to answer that session.
- `/to my hello` sends a new message to my-app (a prefix is enough).
- A plain message goes to the last session you sent to (by reply, `/to`, a button or `/launch`), and
  the bot confirms with "→ name". Before you've picked one, it shows buttons. Messages from sessions
  never change it.
- `/launch my [first message]` starts a session that isn't running, in a terminal window on the
  laptop (see below). `/to` aimed at a stopped session offers a **Start it** button.
- `/stop my` asks my-app to get to a safe point and confirm; once it does, the service closes
  it and tells you. If it says not now, you get its reason. No answer within 10 minutes: it keeps
  running.
- `/who` lists sessions: running, not running, or launchable. `/login`, `/logout`, `/help`.
- `/allow oolite` adds a session from Telegram (see below); `/disallow oolite` takes one off.
- Any command the bot doesn't know gets the full list of commands. They're also in Telegram's "/" menu.
- 👌 on your message = queued for the session; 👀 = the session has read it; **typing…** at the top of
  the chat = it's working on it (while its Claude is busy; stops when it answers, goes idle, or after 30
  minutes).

Your messages are passed on as words. Nothing here approves PRs, merges, cloud changes or cost limits.

## Launching sessions from Telegram

`[launch]` in `config.toml` lists the sessions `/launch` may start, and the folder each opens in:

```toml
launch_permission_mode = "auto"   # auto, manual, acceptEdits or plan; never bypassPermissions
launch_max_running = 3            # launched sessions running at once (the CPU is shared)
launch_cooldown_minutes = 5       # one launch per session per this long

[launch]
my-app = "~/code/my-app"
```

- A session is launched only if it's on the allow-list and in `[launch]`, its folder really is that
  repo, and no Claude session is running in that repo already (the service checks every `claude`
  process's folder, worktrees included).
- It opens in a terminal window (`launch_terminal`, default `mate-terminal`) titled with its name, so the laptop's desktop must be logged in
  (a locked screen is fine). When Claude exits, the window stays open as a shell in the folder.
- The new session gets a fixed first prompt (load telegram-me, `tg check`, report back, keep
  listening). Your words go to its inbox, never onto the command line.
- If it hasn't checked in after 2 minutes, the bot says so: the window may be waiting on a prompt
  at the laptop (e.g. trusting the folder), which can't be answered from Telegram.
- Each launched session uses your Claude plan's usage, like one started at the laptop.

## Allowing sessions from Telegram (/allow, /disallow)

Set the folders to search in `config.toml` (top level, above `[launch]`):

```toml
repo_roots = ["~/code"]
```

- `/allow <name>` looks for a git repo with that name (its origin remote, or a prefix of it) in those
  folders and up to two levels below them. It replies with the folder it found and **Allow** /
  **Cancel** buttons. `/allow` on its own lists the repos not yet allowed.
- **Allow** adds the repo to `allowed_sessions`, and to `[launch]` with that folder (unless it's there
  already), and it takes effect at once: no restart.
- `/disallow <name>` takes a session off the allow-list and out of `[launch]`, again after a button.
- Only repos already on disk can be added: a name, never a path, comes from Telegram. The folder is
  checked again when you press the button, and `config.toml` is only written if it still parses.

## Closing sessions from Telegram (/stop)

- `/stop <session>` puts a shutdown request in that session's inbox. Nothing is closed until the
  session itself answers `tg shutdown-ready`. A session can't close itself without a `/stop`, and
  can't answer another session's.
- After it confirms, the service ends that session's Claude process (a clean stop; forced only if it
  is still there after 20 seconds) and tells you "🛑 closed". This works for any running session,
  VS Code ones included: there the Claude panel shows the session has ended.
- The session must be listening (`tg wait`) or check its inbox to see the request. If it isn't
  listening, the bot says so straight away (and `/who` shows "running, not listening"). If it doesn't
  answer within 10 minutes, the bot tells you and it keeps running.
- A window opened by `/launch` closes once `/stop` has closed its session. If Claude exits any other
  way, the window stays open as a shell in the folder.
