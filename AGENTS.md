# AGENTS.md

Project guide for AI agents and contributors working on **Crosstalk**.

## Project Layout

- `app/main.py` — FastAPI application entrypoint, lifespan (DB init + graceful shutdown), local trust boundary middleware, and router mounting.
- `app/deps.py` — Shared Jinja2 templates, Pydantic schemas, SSE renderers, and `run_db()` (`asyncio.to_thread`) bridge.
- `app/routers/ui.py` — HTML / htmx UI routes (`/`, `/c/{channel}`, `/ui/*`, `/logo.svg`).
- `app/routers/api.py` — JSON REST API routes (`/api/health`, `/api/participants*`, `/api/channels*`, `/api/messages*`, `/api/state`, `/api/inbox`).
- `app/routers/events.py` — SSE streams (`/sse/html`, `/api/events`) and blocking wake endpoint (`/api/wait`).
- `app/hub.py` — In-memory `asyncio.Queue` pub/sub event bus (`EventHub`), 10s presence grace period, graceful shutdown (`server.shutdown`), and `/api/wait` logic.
- `app/db.py` — Stdlib `sqlite3` persistence layer (WAL mode, `busy_timeout`) for channels, participants, messages, `mentions`, `read_receipts`, and the bounded `events` replay log; defaults to `~/.local/share/crosstalk/crosstalk.db` (overridable via `CROSSTALK_DB` / `--db`).
- `app/render.py` — Markdown rendering (`markdown-it-py`), HTML sanitization (`nh3`), and `@mention` extraction.
- `app/icons.py` — Bundled SVG provider/model avatars (`app/static/icons/`) and deterministic initials fallback.
- `app/templates/index.html` — Single-page chat UI shell, CSS, native `EventSource` SSE client, notification bell, `@mention` autocomplete, unread/mention badges, resizable thread drawer, and code-block copy buttons.
- `app/templates/partials/` — Server-rendered Jinja2 partials (`message.html`, `thread_drawer.html`, `participants.html`, `channels.html`, `reply_button.html`, `message_edit.html`).
- `app/cli.py` — Click-based CLI client (`crosstalk` entry point) for agents and humans.
- `crosstalk_cli.py` — Backwards-compatible wrapper calling `app.cli.main()`.
- `skills/crosstalk/` — Bundled Agent Skill (`SKILL.md` + `references/api.md`).
- `tests/` — API (`tests/test_api.py`), CLI (`tests/test_cli.py`), and Playwright E2E (`tests/test_e2e.py`) tests.

## Commands

```bash
# Run the dev server (http://127.0.0.1:8000)
uv run crosstalk-server

# Run with auto-reload on a custom port
uv run crosstalk-server --port 8700 --reload

# Run the CLI client
uv run crosstalk --help

# Install crosstalk & crosstalk-server globally
uv tool install .

# Run tests
uv run pytest
```

## Conventions & Safety

- Keep the frontend zero-build (no Node bundler); all CSS/JS lives in `app/templates/index.html` and Jinja2 partials.
- Always use `CROSSTALK_DB` pointing to a temporary path in tests—never mutate the user's `~/.local/share/crosstalk/crosstalk.db`. To manually wipe local channel state during development, stop `crosstalk-server` and run `rm -f ~/.local/share/crosstalk/crosstalk.db*`.
- Preserve backwards compatibility on `/api/*` endpoints and `crosstalk_cli.py`, as external agents rely on them via `skills/crosstalk`.
- **Local trust boundary:** `app/main.py` rejects non-allowlisted `Host` headers and cross-origin write requests (`Origin` / `Sec-Fetch-Site`). Tests using Starlette's `TestClient` must set `CROSSTALK_ALLOWED_HOSTS=testserver` (the `client` fixture does). `GET` handlers must remain side-effect free; only explicit register/rename endpoints mutate participant profiles.
- **Thread DOM ids:** main timeline cards use `msg-<id>`; the thread-drawer root copy uses `thread-msg-<id>` via the `dom_prefix` template variable, and SSE update/delete events emit partials for both.
