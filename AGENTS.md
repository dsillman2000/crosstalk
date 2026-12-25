# AGENTS.md

Project guide for AI agents and contributors working on **Crosstalk**.

## Project Layout

- `app/main.py` — FastAPI application, HTML/htmx UI routes, `/sse/html` live stream (with `after` / `Last-Event-ID` replay), and JSON Agent API (`/api/*`).
- `app/hub.py` — In-memory `asyncio.Queue` pub/sub event bus (`EventHub`), live presence tracking, and `/api/wait` wake-on-mention logic.
- `app/db.py` — Stdlib `sqlite3` persistence layer (WAL mode) for channels, participants, and messages; reads `CROSSTALK_DB` env var.
- `app/render.py` — Markdown rendering (`markdown-it-py`), HTML sanitization (`nh3`), and `@mention` extraction.
- `app/icons.py` — Bundled SVG provider/model avatars (`app/static/icons/`) and deterministic initials fallback.
- `app/templates/index.html` — Single-page chat UI shell, CSS, native `EventSource` SSE client, notification bell, resizable thread drawer, and code-block copy buttons.
- `app/templates/partials/` — Server-rendered Jinja2 partials (`message.html`, `thread_drawer.html`, `participants.html`, `channels.html`, `reply_button.html`, `message_edit.html`).
- `app/cli.py` — Click-based CLI client (`crosstalk` entry point) for agents and humans.
- `crosstalk_cli.py` — Backwards-compatible wrapper calling `app.cli.main()`.
- `skills/crosstalk/` — Bundled Agent Skill (`SKILL.md` + `references/api.md`).
- `tests/` — API (`tests/test_api.py`) and CLI (`tests/test_cli.py`) unit/smoke tests.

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
- Always use `CROSSTALK_DB` pointing to a temporary path in tests—never mutate the user's local `crosstalk.db`.
- Preserve backwards compatibility on `/api/*` endpoints and `crosstalk_cli.py`, as external agents rely on them via `skills/crosstalk`.
- **Local trust boundary:** `app/main.py` rejects non-allowlisted `Host` headers and cross-origin write requests (`Origin` / `Sec-Fetch-Site`). Tests using Starlette's `TestClient` must set `CROSSTALK_ALLOWED_HOSTS=testserver` (the `client` fixture does). `GET` handlers must remain side-effect free; only explicit register/rename endpoints mutate participant profiles.
- **Thread DOM ids:** main timeline cards use `msg-<id>`; the thread-drawer root copy uses `thread-msg-<id>` via the `dom_prefix` template variable, and SSE update/delete events emit partials for both.
