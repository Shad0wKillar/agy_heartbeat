# agy_heartbeat

Provision and manage multiple isolated [Google Antigravity CLI (`agy`)](https://antigravity.google/docs/cli/reference) heartbeat accounts on a single headless Linux host—with interactive headless OAuth sign-in, per-minute cron scheduling, and automated health & silence alerting via [Noroshi](https://github.com/Shad0wKillar/noroshi).

## Why this exists

Antigravity CLI stores one active OAuth session per OS user (under `$HOME/.gemini/antigravity-cli/antigravity-oauth-token` on headless Linux). Signing into a second account normally overwrites the first account's credentials.

`agy-heartbeat` solves this by giving each account its own isolated `HOME` directory inside a dedicated subfolder under a configured base directory (`HEARTBEATS_BASE_DIR`). Every account gets:

- Its own isolated `.gemini/antigravity-cli/` directory (`0700`) so credentials, settings, caches, and conversations never collide.
- A self-contained `ping.sh` + `reset.py` keep-alive loop that tracks both Antigravity 5-hour quota buckets (`gemini-5h` and `3p-5h` / Claude) via `agy usage --json`, pings only after a window resets, and immediately deletes the temporary conversation.
- Automatic cron registration (`* * * * *`) gated by `flock` and per-bucket `next-run.*` timestamps.
- Automatic monitoring registration in [Noroshi](https://github.com/Shad0wKillar/noroshi) (`<name>_gemini` and `<name>_claude`) so you get emailed if either quota bucket fails or goes silent beyond the expected 5-hour cycle.

## Prerequisites

- Linux host with `bash`, `cron`, `flock`, `timeout`, and `setsid` (`util-linux`)
- Python 3.9+ (uses only the standard library—no `pip` packages required)
- [Antigravity CLI (`agy`)](https://antigravity.google/docs/getting-started) installed (default: `~/.local/bin/agy`)
- Optional (recommended): [Noroshi](https://github.com/Shad0wKillar/noroshi) installed and configured with SMTP alerts and its cron `noroshi check` job

## Installation

1. Clone this repository onto your server (for example under `~/heartbeats/agy-heartbeat`):

   ```sh
   git clone https://github.com/Shad0wKillar/agy_heartbeat.git "$HOME/heartbeats/agy-heartbeat"
   cd "$HOME/heartbeats/agy-heartbeat"
   ```

2. Create your local `.env` from `.env.example` and adjust paths to match your host:

   ```sh
   install -m 600 .env.example .env
   ```

3. Expose `agy-heartbeat` on your `PATH` (for example via `~/bin`):

   ```sh
   mkdir -p "$HOME/bin"
   ln -sfn "$HOME/heartbeats/agy-heartbeat/agy-heartbeat" "$HOME/bin/agy-heartbeat"
   ```

## Configuration (`.env`)

`agy-heartbeat` reads `.env` from its own directory by default (override with `--env PATH` or `AGY_HEARTBEAT_ENV`). `.env` is gitignored so host-specific paths stay local.

| Variable | Default | Description |
| --- | --- | --- |
| `HEARTBEATS_BASE_DIR` | `$HOME/heartbeats` | Base folder created automatically to store each account subfolder. |
| `AGY_BIN` | `$HOME/.local/bin/agy` | Absolute path to the `agy` CLI binary. |
| `NOROSHI_BIN` | `$HOME/noroshi/.venv/bin/noroshi` | Path to the [Noroshi](https://github.com/Shad0wKillar/noroshi) CLI executable. Leave empty to disable Noroshi integration. |
| `NOROSHI_DB` | `~/.noroshi/jobs.sqlite3` | Optional Noroshi SQLite database path (passed via `--db` when set). |
| `NOROSHI_MAIL_ENV` | `$HOME/.config/noroshi/mail.env` | Optional Noroshi SMTP environment file sourced during the post-setup `noroshi check`. |
| `NOROSHI_STALE_AFTER` | `21600` | Silence threshold in seconds passed to `noroshi attach-log --stale-after` (`21600` = 6 hours, comfortably above the 5-hour quota window). |
| `AGY_GEMINI_MODEL` | `gemini-4-neon-low` | Model used for the Gemini 5-hour quota bucket (`gemini-5h`). |
| `AGY_GEMINI_EFFORT` | `low` | Reasoning effort for the Gemini ping. |
| `AGY_CLAUDE_MODEL` | `claude-sonnet-5-5-low` | Model used for the Claude/3P 5-hour quota bucket (`3p-5h`). |
| `AGY_CLAUDE_EFFORT` | `low` | Reasoning effort for the Claude ping. |
| `AGY_PROMPT` | `hi` | Minimal prompt sent during a heartbeat ping. |
| `AGY_CLI_DISABLE_AUTO_UPDATE` | `true` | Disables background CLI self-updates inside isolated profiles so multiple accounts never race on the shared `agy` binary's updater lock. |

## Quick Start: Add an Account

Run a single command with the desired subfolder name:

```sh
agy-heartbeat agy_work
```

(`agy-heartbeat <name>` is shorthand for `agy-heartbeat add <name>`.)

### What happens step by step

1. Reads `.env` and creates `HEARTBEATS_BASE_DIR` if it does not already exist.
2. Creates `<HEARTBEATS_BASE_DIR>/agy_work/` (`0700`) and `<HEARTBEATS_BASE_DIR>/agy_work/home/` (`0700`).
3. Writes `account.env` (`0600`), `ping.sh` (`0700`), and `reset.py` (`0600`).
4. Runs `agy login --no-browser` inside the isolated `HOME` (`<...>/agy_work/home`):
   - The terminal prints a Google OAuth URL.
   - Open that URL in your local browser, sign in with the target Google account, and copy the authorization code (or full callback URL).
   - Paste the code back into the terminal prompt and press Enter.
   - If you cancel or sign-in fails, the script exits cleanly **without** modifying crontab or Noroshi.
5. Verifies authentication with `agy login --status`.
6. Creates `keepalive.log` (`0600`) **before** registering Noroshi jobs so the initial ping's `OK` markers are picked up immediately.
7. Attaches `agy_work_gemini` and `agy_work_claude` in [Noroshi](https://github.com/Shad0wKillar/noroshi).
8. Adds the idempotent crontab entry:
   ```cron
   * * * * * /path/to/heartbeats/agy_work/ping.sh >/dev/null 2>&1  # heartbeats:agy_work
   ```
9. Runs an initial heartbeat check (`ping.sh`) and `noroshi check`, then prints the verified status.

Re-running `agy-heartbeat agy_work` on an existing account is idempotent—it skips OAuth if already signed in, refreshes `ping.sh`/`reset.py`, and verifies cron and Noroshi registrations without duplicating them.

## Generated Account Layout

Each onboarded account is self-contained under `HEARTBEATS_BASE_DIR`:

```text
<HEARTBEATS_BASE_DIR>/
└── agy_work/                    # mode 0700
    ├── account.env              # per-account AGY_HOME, AGY_BIN, models, effort (mode 0600)
    ├── ping.sh                  # cron entrypoint (mode 0700)
    ├── reset.py                 # 5-hour quota reset inspector (mode 0600)
    ├── home/                    # isolated $HOME for this account (mode 0700)
    │   └── .gemini/
    │       └── antigravity-cli/
    │           └── antigravity-oauth-token
    ├── keepalive.log            # structured UTC log watched by Noroshi
    ├── next-run.gemini          # epoch timestamp for next Gemini bucket check
    ├── next-run.claude          # epoch timestamp for next Claude bucket check
    ├── latest.gemini.log        # JSON output of last Gemini ping
    ├── latest.claude.log        # JSON output of last Claude ping
    └── .lock                    # flock guard preventing overlapping runs
```

## CLI Reference

| Command | Description |
| --- | --- |
| `agy-heartbeat [add] <name>` | Provision/update an account, run OAuth login if needed, attach Noroshi, install cron, and run an initial check. Flags: `--relogin`, `--no-initial-ping`, `--skip-noroshi`, `--skip-cron`, `--agy-home PATH`. |
| `agy-heartbeat list` | List all Antigravity heartbeats under `HEARTBEATS_BASE_DIR` with cron state, Noroshi (`gemini/claude`) state, and signed-in account. |
| `agy-heartbeat status <name>` | Show folder, `AGY_HOME`, auth status, next scheduled Gemini/Claude runs, cron line, Noroshi details, and recent `keepalive.log` lines. |
| `agy-heartbeat login <name>` | Re-run interactive `agy login --no-browser` for an existing account without touching cron or Noroshi. |
| `agy-heartbeat ping <name> [--now]` | Run `ping.sh` manually (pass `--now` to bypass `next-run.*` and force an immediate ping). |
| `agy-heartbeat exec <name> -- <args...>` | Run any `agy` subcommand under that account's isolated `HOME` (for example: `agy-heartbeat exec agy_work -- usage --json`). |
| `agy-heartbeat remove <name> [--delete-files]` | Remove the crontab entry and detach both Noroshi jobs. Keeps the account folder on disk unless `--delete-files` is explicitly passed. |

Pass `--env /path/to/.env` before any subcommand (or export `AGY_HEARTBEAT_ENV`) to target a different configuration file.

## Noroshi Integration

This tool is built to pair with **[Noroshi](https://github.com/Shad0wKillar/noroshi)** (`https://github.com/Shad0wKillar/noroshi`), a lightweight Python/SQLite monitor that watches scheduled job logs and sends SMTP alerts on failures or silence.

For each account `<name>`, `agy-heartbeat` automatically registers two independent Noroshi log monitors against `<name>/keepalive.log`:

- **`<name>_gemini`**
  - Failure regex: `^\S+\s+(?:FAIL|ERROR)\b.*\[gemini\]`
  - Success regex: `^\S+\s+OK\b.*\[gemini\]`
  - Silence limit: `--stale-after $NOROSHI_STALE_AFTER` (default `21600` seconds)
- **`<name>_claude`**
  - Failure regex: `^\S+\s+(?:FAIL|ERROR)\b.*\[claude\]`
  - Success regex: `^\S+\s+OK\b.*\[claude\]`
  - Silence limit: `--stale-after $NOROSHI_STALE_AFTER` (default `21600` seconds)

Make sure Noroshi's own minute-by-minute check is scheduled in your crontab as documented in the [Noroshi README](https://github.com/Shad0wKillar/noroshi):

```cron
* * * * * set -a && . "$HOME/.config/noroshi/mail.env" && "$HOME/noroshi/.venv/bin/noroshi" check
```

If you do not use Noroshi, either leave `NOROSHI_BIN=` empty in `.env` or pass `--skip-noroshi`.

## Operational Details & Reliability Notes

- **Headless token isolation:** On headless Linux without a desktop keyring daemon, `agy` stores credentials under `$HOME/.gemini/antigravity-cli/` (`antigravity-oauth-token-unified` when signed in over SSH, or legacy `antigravity-oauth-token`). `agy-heartbeat`, `ping.sh`, and `reset.py` clear `DBUS_SESSION_BUS_ADDRESS=""` and set `SSH_CONNECTION=1` so `agy` always uses file-based token storage under cron (avoiding keyring fallback misses on `-unified` tokens) and never leaks sessions across profiles.
- **No TTY hangs (`SIGTTIN`/`SIGTTOU`):** Running `timeout` from an interactive terminal puts child commands into a background process group, which can freeze `agy` if it opens `/dev/tty`. `ping.sh` auto-detaches via `setsid -w` when a controlling terminal is present, `reset.py` runs `agy usage --json` in a new session (`start_new_session=True`, `stdin=DEVNULL`) and kills the child process group on timeout, and `agy-heartbeat` spawns `ping.sh` detached.
- **Quota-aware scheduling:** When a 5-hour bucket is already active (`remaining_fraction < 1.0` with a future `reset_time`), `ping.sh` schedules `next-run.<target>` for `reset_time + 60s` and skips sending an unnecessary prompt.
- **Independent weekly-limit handling:** Gemini (`gemini-weekly` / `gemini-5h`) and Claude/3P (`3p-weekly` / `3p-5h`) are tracked independently. If one group exhausts its weekly limit (`remaining_fraction == 0` or its 5-hour bucket is `disabled`), `ping.sh` skips pinging that exhausted group, re-checks at `min(weekly_reset + 60s, now + 4h)` so Noroshi never raises false failures or silence alerts, resumes pinging right after the weekly reset, and keeps rolling the other group's 5-hour window uninterrupted.
- **Transient retry backoff:** Usage and ping failures retry once immediately, log `WARN` (not triggering a Noroshi `FAIL` email on a single transient hiccup), and only emit `FAIL` if the 5-minute retry also fails.
- **Using an existing default `$HOME` account:** If you already have one Antigravity account signed into your real `$HOME/.gemini/`, you can manage it with `agy-heartbeat` by passing `--agy-home "$HOME"` (and setting `AGY_CLI_DISABLE_AUTO_UPDATE=false` in that account's `account.env` so only one profile handles CLI self-updates).
