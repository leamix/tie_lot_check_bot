# TIE Check Bot

Server daemon that monitors TIE card readiness on [form24.es](https://form24.es/en/lote/tie-status) and sends a Telegram alert when your lot is ready for pickup.

## Features

- Periodic checks on a configurable interval (default: 30 minutes)
- On-demand check via `/check`
- Ready alert: one message, pinned in chat
- Bot commands: `/start`, `/check`, `/status`, `/config`, `/pause`, `/resume`, `/reset`
- Multi-user: each private chat has its own search profile in SQLite (one profile per chat)
- Setup wizard in Telegram: province, police office, application year, and lot number (inline keyboards with pagination and text search)
- Province/office lists cached in SQLite for 1 year; lot status cached per office/year with TTL from `LOT_CACHE_TTL_SECONDS` (default 300s)
- Runtime data under `memory/`: SQLite DB, JSON check log

## Telegram commands

| Command   | Behavior |
| --------- | -------- |
| `/start`  | If not configured, starts the setup wizard; otherwise prints the command list |
| `/check`  | Runs a check immediately (uses lot cache when it already shows ready) |
| `/status` | Shows the last stored check result for this chat |
| `/config` | Shows province, office, year, lot, pause state, and check interval |
| `/pause`  | Pauses scheduled checks for this profile |
| `/resume` | Resumes scheduled checks |
| `/reset`  | Deactivates the profile; run `/start` again to reconfigure |

Only private chats are handled; group/supergroup messages are ignored.

## Configuration

Copy `.env.example` to `.env` and set:

| Variable | Required | Default | Purpose |
| -------- | -------- | ------- | ------- |
| `TELEGRAM_BOT_TOKEN` | yes | — | Bot token from [@BotFather](https://t.me/BotFather) |
| `CHECK_INTERVAL_MINUTES` | no | `30` | Scheduler interval |
| `LOT_CACHE_TTL_SECONDS` | no | `300` | Max age of a fresh “not ready” lot cache before refetch |
| `LOG_LEVEL` | no | `INFO` | Logging level |
| `LOT_FETCH_CONCURRENCY` | no | `3` | Parallel remote fetches per scheduler tick |
| `SOURCE_RETRY_ATTEMPTS` | no | `3` | Retries for form24 HTTP calls |
| `SOURCE_RETRY_BASE_SECONDS` | no | `1.0` | Retry backoff base |
| `SOURCE_RETRY_MAX_SECONDS` | no | `12.0` | Retry backoff cap |
| `SOURCE_BACKOFF_BASE_SECONDS` | no | `60` | Cache error backoff base |
| `SOURCE_BACKOFF_MAX_SECONDS` | no | `1800` | Cache error backoff cap |

Each user sets search parameters via `/start` in Telegram.

## How it works

- **checker.py** — Loads province/office lists from the tie-status page HTML (`lote_list` JSON). Status checks use HTTP POST to `https://form24.es/en/lote/check/is-ready` (CSRF token from the status page).
- **scheduler.py** — `AsyncIOScheduler` runs periodic checks for profiles with `is_active=1` and `is_paused=0`. Profiles sharing the same province, office, and year share one remote fetch. Lot cache: if cache says ready, skip remote; if cache is fresh and not ready, reuse cache; otherwise fetch form24 with retries and backoff on errors.
- **bot.py** — `python-telegram-bot` polling, setup wizard, and commands for private chats.
- **notifier.py** — On ready (once per profile until status goes not-ready again): pinned alert and optional result photo if `snapshot_path` is set.
- **state.py** — SQLite at `memory/checks.db` (users, profiles, checks, option cache, lot cache, conversation state); append-only JSON log at `memory/checks.log`.

**Readiness (scheduler and `/check`):** derived from remote lot progress via `build_result_from_remote_status`: ready when `current_lot > your_lot` and years match when both are known. Text markers in the shared remote payload are not used for per-user readiness (remote fetch uses a synthetic `client_lot=1`). A separate `_infer_readiness` path (explicit “not ready” / “ready” text, then lot comparison) exists for full HTTP payloads but is not used by the live bot loop.

## Project layout

```
tie-check-bot/
├── src/tie_bot/       # application code
├── tests/             # pytest
├── memory/            # runtime (created at startup; gitignored)
│   ├── checks.db
│   ├── checks.log
│   └── snapshots/     # optional PNGs
├── .env.example
├── Dockerfile
├── docker-compose.yml
└── pyproject.toml
```

## Local development

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

cp .env.example .env
# set TELEGRAM_BOT_TOKEN

python -m tie_bot.main
```

Warm province/office cache (optional):

```bash
python -m tie_bot.main warm-cache
```

Tests:

```bash
pytest
```

Docker:

```bash
docker compose up --build
```
