"""SQLite persistence layer for Crosstalk (stdlib sqlite3, WAL mode)."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import unicodedata
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from app import icons
from app.render import extract_mentions, render_markdown

DEFAULT_DB_PATH = Path.home() / ".local" / "share" / "crosstalk" / "crosstalk.db"
_UNSET = object()
DEFAULT_EVENT_RETENTION_MAX = 10000
DEFAULT_EVENT_RETENTION_DAYS = 7.0
CONTEXT_BODY_MAX_CHARS = 1000
MESSAGE_KINDS = frozenset({"text", "task", "poll", "diff", "artifact"})
MAX_META_JSON_BYTES = 32768


def validate_message_kind(kind: str | None) -> str:
    if kind is None:
        return "text"
    cleaned = kind.strip().lower()
    if cleaned not in MESSAGE_KINDS:
        allowed = ", ".join(sorted(MESSAGE_KINDS))
        raise ValueError(f"Invalid message kind {kind!r}. Must be one of: {allowed}")
    return cleaned


def validate_message_meta(meta: dict[str, Any] | None) -> dict[str, Any]:
    if meta is None:
        return {}
    if not isinstance(meta, dict):
        raise ValueError("Message meta must be a JSON object")
    encoded = json.dumps(meta).encode("utf-8")
    if len(encoded) > MAX_META_JSON_BYTES:
        raise ValueError(f"Message meta exceeds maximum size ({MAX_META_JSON_BYTES} bytes)")
    return meta


def validate_emoji(raw: str) -> str:
    """Validate a single reaction emoji (allows 👀 ✅ ❌ and arbitrary single emoji, bounded length)."""
    if not isinstance(raw, str):
        raise ValueError("Emoji must be a string")
    emoji = raw.strip()
    if not emoji or len(emoji) > 16 or len(emoji.encode("utf-8")) > 32:
        raise ValueError("Invalid emoji: must be non-empty and at most 16 characters")
    # Reject whitespace, control chars, or plain ASCII letters/words
    has_symbol = False
    for ch in emoji:
        cp = ord(ch)
        if cp < 0x20 or ch.isspace():
            raise ValueError(f"Invalid emoji: {raw!r}")
        if ch in ("\u200d", "\ufe0f", "\ufe0e", "\u20e3"):
            continue
        cat = unicodedata.category(ch)
        # Allow Unicode symbols/modifiers (So, Sk), keycap digits/symbols (#, *, 0-9) only with U+20E3
        if cat in ("So", "Sk"):
            has_symbol = True
            continue
        if ch in "#*0123456789" and "\u20e3" in emoji:
            has_symbol = True
            continue
        raise ValueError(f"Invalid emoji: {raw!r}")
    if not has_symbol:
        raise ValueError(f"Invalid emoji: {raw!r}")
    return emoji

HANDLE_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,31}$")
CHANNEL_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


def utcnow() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def normalize_handle(raw: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "-", raw.strip().lstrip("@")).strip("-_")
    if not cleaned:
        raise ValueError("Handle cannot be empty")
    if len(cleaned) > 32:
        raise ValueError(f"Invalid handle: {raw!r} (maximum 32 characters)")
    if not HANDLE_RE.match(cleaned):
        raise ValueError(f"Invalid handle: {raw!r}")
    return cleaned.lower()


def normalize_channel(raw: str) -> str:
    cleaned = re.sub(r"[^a-z0-9_-]+", "-", raw.strip().lstrip("#").lower()).strip("-_")
    if not cleaned or len(cleaned) > 32 or not CHANNEL_RE.match(cleaned):
        raise ValueError(f"Invalid channel name: {raw!r}")
    return cleaned


def get_db_path() -> Path:
    raw = os.environ.get("CROSSTALK_DB")
    if raw:
        return Path(raw).expanduser()
    return DEFAULT_DB_PATH


@contextmanager
def connect() -> Iterator[sqlite3.Connection]:
    path = get_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000;")
    conn.execute("PRAGMA foreign_keys=ON;")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def close_db() -> None:
    """Flush WAL cleanly during graceful shutdown."""
    path = get_db_path()
    if not path.is_file():
        return
    conn = sqlite3.connect(str(path), timeout=5.0)
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
    except sqlite3.Error:
        pass
    finally:
        conn.close()


def init_db() -> None:
    with connect() as conn:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS channels (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT UNIQUE NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS participants (
                handle TEXT PRIMARY KEY,
                display_name TEXT NOT NULL,
                kind TEXT NOT NULL CHECK(kind IN ('human', 'agent')),
                icon TEXT,
                created_at TEXT NOT NULL,
                last_seen_at TEXT NOT NULL,
                departed_at TEXT
            );

            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                channel_id INTEGER NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
                parent_id INTEGER REFERENCES messages(id) ON DELETE CASCADE,
                author_handle TEXT NOT NULL,
                content TEXT NOT NULL,
                kind TEXT NOT NULL DEFAULT 'text',
                meta TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                edited_at TEXT
            );

            CREATE INDEX IF NOT EXISTS idx_messages_channel_parent_id
                ON messages(channel_id, parent_id, id);
            CREATE INDEX IF NOT EXISTS idx_messages_parent_id
                ON messages(parent_id, id);

            CREATE TABLE IF NOT EXISTS reactions (
                message_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
                handle TEXT NOT NULL,
                emoji TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (message_id, handle, emoji)
            );

            CREATE INDEX IF NOT EXISTS idx_reactions_message_id
                ON reactions(message_id);

            CREATE TABLE IF NOT EXISTS read_receipts (
                channel_id INTEGER NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
                participant_handle TEXT NOT NULL,
                last_read_message_id INTEGER NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (channel_id, participant_handle)
            );

            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kind TEXT NOT NULL,
                channel_id INTEGER,
                message_id INTEGER,
                payload TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_events_channel_id
                ON events(channel_id, id);
            CREATE INDEX IF NOT EXISTS idx_events_created_at
                ON events(created_at);

            CREATE TABLE IF NOT EXISTS event_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS mentions (
                handle TEXT NOT NULL,
                message_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
                PRIMARY KEY (handle, message_id)
            );

            CREATE INDEX IF NOT EXISTS idx_mentions_handle_message
                ON mentions(handle, message_id);

            CREATE TABLE IF NOT EXISTS audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                actor_handle TEXT,
                action TEXT NOT NULL,
                channel_name TEXT,
                target_id TEXT,
                metadata TEXT NOT NULL DEFAULT '{}'
            );

            CREATE INDEX IF NOT EXISTS idx_audit_log_action_id
                ON audit_log(action, id);
            CREATE INDEX IF NOT EXISTS idx_audit_log_actor_id
                ON audit_log(actor_handle, id);
            CREATE INDEX IF NOT EXISTS idx_audit_log_channel_id
                ON audit_log(channel_name, id);
            """
        )

        # Migrate existing DBs missing participants.icon / departed_at or messages.kind / meta
        p_cols = {row["name"] for row in conn.execute("PRAGMA table_info(participants)").fetchall()}
        if "icon" not in p_cols:
            conn.execute("ALTER TABLE participants ADD COLUMN icon TEXT;")
        if "departed_at" not in p_cols:
            conn.execute("ALTER TABLE participants ADD COLUMN departed_at TEXT;")
        m_cols = {row["name"] for row in conn.execute("PRAGMA table_info(messages)").fetchall()}
        if "kind" not in m_cols:
            conn.execute("ALTER TABLE messages ADD COLUMN kind TEXT NOT NULL DEFAULT 'text';")
        if "meta" not in m_cols:
            conn.execute("ALTER TABLE messages ADD COLUMN meta TEXT NOT NULL DEFAULT '{}';")

        # Migrate existing DBs where messages.author_handle had a FK to participants(handle)
        fks = conn.execute("PRAGMA foreign_key_list(messages)").fetchall()
        if any(fk["table"] == "participants" for fk in fks):
            conn.execute("PRAGMA foreign_keys=OFF;")
            conn.executescript(
                """
                CREATE TABLE messages_new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    channel_id INTEGER NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
                    parent_id INTEGER REFERENCES messages(id) ON DELETE CASCADE,
                    author_handle TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    edited_at TEXT
                );
                INSERT INTO messages_new (id, channel_id, parent_id, author_handle, content, created_at, edited_at)
                SELECT id, channel_id, parent_id, author_handle, content, created_at, edited_at FROM messages;
                DROP TABLE messages;
                ALTER TABLE messages_new RENAME TO messages;
                CREATE INDEX IF NOT EXISTS idx_messages_channel_parent_id
                    ON messages(channel_id, parent_id, id);
                CREATE INDEX IF NOT EXISTS idx_messages_parent_id
                    ON messages(parent_id, id);
                """
            )
            conn.execute("PRAGMA foreign_keys=ON;")

        # Auto-seed #general on first startup (no default agent participant)
        existing = conn.execute("SELECT id FROM channels WHERE name = 'general'").fetchone()
        if existing is None:
            now = utcnow()
            conn.execute(
                "INSERT INTO channels (name, description, created_at) VALUES (?, ?, ?)",
                ("general", "Default room for humans and agents", now),
            )
        _backfill_mentions_in_tx(conn)
        _prune_events_in_tx(conn)


def _sync_message_mentions_in_tx(conn: sqlite3.Connection, message_id: int, content: str) -> list[str]:
    handles = extract_mentions(content)
    conn.execute("DELETE FROM mentions WHERE message_id = ?", (message_id,))
    if handles:
        conn.executemany(
            "INSERT OR IGNORE INTO mentions (handle, message_id) VALUES (?, ?)",
            [(h, message_id) for h in handles],
        )
    return handles


def _backfill_mentions_in_tx(conn: sqlite3.Connection) -> None:
    done = conn.execute("SELECT value FROM event_meta WHERE key = 'mentions_backfilled'").fetchone()
    if done is not None:
        return
    rows = conn.execute("SELECT id, content FROM messages").fetchall()
    for r in rows:
        _sync_message_mentions_in_tx(conn, int(r["id"]), r["content"])
    conn.execute(
        """
        INSERT INTO event_meta (key, value) VALUES ('mentions_backfilled', '1')
        ON CONFLICT(key) DO UPDATE SET value = '1'
        """
    )


def _event_retention_limits() -> tuple[int, float]:
    raw_max = os.environ.get("CROSSTALK_EVENT_RETENTION_MAX")
    raw_days = os.environ.get("CROSSTALK_EVENT_RETENTION_DAYS")
    try:
        max_rows = max(1, int(raw_max)) if raw_max is not None else DEFAULT_EVENT_RETENTION_MAX
    except ValueError:
        max_rows = DEFAULT_EVENT_RETENTION_MAX
    try:
        max_days = max(0.0, float(raw_days)) if raw_days is not None else DEFAULT_EVENT_RETENTION_DAYS
    except ValueError:
        max_days = DEFAULT_EVENT_RETENTION_DAYS
    return max_rows, max_days


def _enrich_message_payload(msg: dict[str, Any]) -> dict[str, Any]:
    enriched = dict(msg)
    enriched["mentions"] = extract_mentions(msg["content"])
    enriched["html"] = render_markdown(msg["content"])
    return enriched


def _enrich_receipt_payload(receipt: dict[str, Any]) -> dict[str, Any]:
    enriched = dict(receipt)
    enriched["avatar_html"] = icons.render_avatar_html(
        receipt["handle"],
        receipt.get("display_name"),
        kind=receipt.get("kind", "human"),
        icon_slug=receipt.get("icon"),
    )
    return enriched


def _prune_events_in_tx(
    conn: sqlite3.Connection,
    *,
    max_rows: int | None = None,
    max_age_days: float | None = None,
) -> int:
    """Prune events older than max_age_days or beyond the latest max_rows, recording the pruned watermark."""
    cfg_rows, cfg_days = _event_retention_limits()
    keep_rows = cfg_rows if max_rows is None else max(1, max_rows)
    keep_days = cfg_days if max_age_days is None else max(0.0, max_age_days)

    pruned_max_id = 0
    total_deleted = 0

    if keep_days > 0:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=keep_days)).replace(microsecond=0).isoformat()
        row = conn.execute(
            "SELECT MAX(id) AS max_id FROM events WHERE created_at < ?",
            (cutoff,),
        ).fetchone()
        if row and row["max_id"] is not None:
            pruned_max_id = max(pruned_max_id, int(row["max_id"]))
            cur = conn.execute("DELETE FROM events WHERE id <= ?", (row["max_id"],))
            total_deleted += cur.rowcount

    # Enforce row-count cap (keep only the latest `keep_rows` events)
    cutoff_row = conn.execute(
        "SELECT id FROM events ORDER BY id DESC LIMIT 1 OFFSET ?",
        (keep_rows,),
    ).fetchone()
    if cutoff_row is not None:
        cutoff_id = int(cutoff_row["id"])
        pruned_max_id = max(pruned_max_id, cutoff_id)
        cur = conn.execute("DELETE FROM events WHERE id <= ?", (cutoff_id,))
        total_deleted += cur.rowcount

    if pruned_max_id > 0:
        existing_meta = conn.execute(
            "SELECT value FROM event_meta WHERE key = 'pruned_through_id'"
        ).fetchone()
        prev = int(existing_meta["value"]) if existing_meta else 0
        new_mark = max(prev, pruned_max_id)
        conn.execute(
            """
            INSERT INTO event_meta (key, value) VALUES ('pruned_through_id', ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (str(new_mark),),
        )
    return total_deleted


def prune_events(*, max_rows: int | None = None, max_age_days: float | None = None) -> int:
    with connect() as conn:
        return _prune_events_in_tx(conn, max_rows=max_rows, max_age_days=max_age_days)


def _append_audit(
    conn: sqlite3.Connection,
    *,
    action: str,
    actor_handle: str | None = None,
    channel_name: str | None = None,
    target_id: str | None = None,
    metadata: dict[str, Any] | None = None,
    created_at: str | None = None,
) -> dict[str, Any]:
    """Append an immutable audit entry inside the active mutation transaction."""
    ts = created_at or utcnow()
    meta_dict = metadata or {}
    cur = conn.execute(
        """
        INSERT INTO audit_log (created_at, actor_handle, action, channel_name, target_id, metadata)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (ts, actor_handle, action, channel_name, target_id, json.dumps(meta_dict)),
    )
    return {
        "id": int(cur.lastrowid),
        "created_at": ts,
        "actor_handle": actor_handle,
        "action": action,
        "channel_name": channel_name,
        "target_id": target_id,
        "metadata": meta_dict,
    }


def list_audit_log(
    *,
    after: int | None = None,
    limit: int = 50,
    action: str | None = None,
    actor: str | None = None,
    channel: str | None = None,
) -> dict[str, Any]:
    """Read-only newest-first paginated query over audit_log."""
    limit = max(1, min(limit, 200))
    clauses: list[str] = []
    params: list[Any] = []
    if after is not None:
        clauses.append("id < ?")
        params.append(after)
    if action:
        clauses.append("action = ?")
        params.append(action.strip())
    if actor:
        clauses.append("actor_handle = ?")
        params.append(normalize_handle(actor))
    if channel:
        clauses.append("channel_name = ?")
        params.append(normalize_channel(channel))

    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    sql = f"""
        SELECT id, created_at, actor_handle, action, channel_name, target_id, metadata
        FROM audit_log
        {where_sql}
        ORDER BY id DESC
        LIMIT ?
    """
    with connect() as conn:
        rows = conn.execute(sql, (*params, limit + 1)).fetchall()
    has_more = len(rows) > limit
    items = [
        {
            "id": int(r["id"]),
            "created_at": r["created_at"],
            "actor_handle": r["actor_handle"],
            "action": r["action"],
            "channel_name": r["channel_name"],
            "target_id": r["target_id"],
            "metadata": json.loads(r["metadata"]),
        }
        for r in rows[:limit]
    ]
    next_cursor = items[-1]["id"] if has_more and items else None
    return {
        "items": items,
        "has_more": has_more,
        "next_cursor": next_cursor,
    }


def _append_event(
    conn: sqlite3.Connection,
    *,
    kind: str,
    payload: dict[str, Any],
    channel_id: int | None = None,
    message_id: int | None = None,
    created_at: str | None = None,
) -> dict[str, Any]:
    ts = created_at or utcnow()
    payload_json = json.dumps(payload)
    cur = conn.execute(
        """
        INSERT INTO events (kind, channel_id, message_id, payload, created_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (kind, channel_id, message_id, payload_json, ts),
    )
    event_id = int(cur.lastrowid)
    max_rows, _ = _event_retention_limits()
    if max_rows <= 500 or event_id % 50 == 0:
        _prune_events_in_tx(conn)
    return {
        "id": event_id,
        "kind": kind,
        "channel_id": channel_id,
        "message_id": message_id,
        "payload": payload,
        "created_at": ts,
    }


def get_latest_event_id() -> int:
    with connect() as conn:
        row = conn.execute("SELECT COALESCE(MAX(id), 0) AS max_id FROM events").fetchone()
        return int(row["max_id"]) if row else 0


def get_event_log_bounds() -> tuple[int, int, int]:
    """Return (min_event_id, max_event_id, pruned_through_id)."""
    with connect() as conn:
        row = conn.execute(
            "SELECT COALESCE(MIN(id), 0) AS min_id, COALESCE(MAX(id), 0) AS max_id FROM events"
        ).fetchone()
        meta = conn.execute(
            "SELECT value FROM event_meta WHERE key = 'pruned_through_id'"
        ).fetchone()
        pruned_through = int(meta["value"]) if meta else 0
        return int(row["min_id"]), int(row["max_id"]), pruned_through


def list_events(
    *,
    after: int = 0,
    channel_id: int | None = None,
    include_channel_lifecycle: bool = True,
    limit: int = 200,
) -> list[dict[str, Any]]:
    """Fetch logged events with id > after ordered by ascending id."""
    limit = max(1, min(limit, 500))
    if channel_id is not None:
        if include_channel_lifecycle:
            sql = """
                SELECT id, kind, channel_id, message_id, payload, created_at
                FROM events
                WHERE id > ?
                  AND (
                      channel_id = ?
                      OR channel_id IS NULL
                      OR kind IN ('channel.created', 'channel.renamed', 'channel.deleted')
                  )
                ORDER BY id ASC
                LIMIT ?
            """
        else:
            sql = """
                SELECT id, kind, channel_id, message_id, payload, created_at
                FROM events
                WHERE id > ?
                  AND (channel_id = ? OR channel_id IS NULL)
                ORDER BY id ASC
                LIMIT ?
            """
        params: tuple[Any, ...] = (after, channel_id, limit)
    else:
        sql = """
            SELECT id, kind, channel_id, message_id, payload, created_at
            FROM events
            WHERE id > ?
            ORDER BY id ASC
            LIMIT ?
        """
        params = (after, limit)

    with connect() as conn:
        rows = conn.execute(sql, params).fetchall()
        result: list[dict[str, Any]] = []
        for r in rows:
            result.append(
                {
                    "id": int(r["id"]),
                    "kind": r["kind"],
                    "channel_id": r["channel_id"],
                    "message_id": r["message_id"],
                    "payload": json.loads(r["payload"]),
                    "created_at": r["created_at"],
                }
            )
        return result


def list_channels() -> list[dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT c.id, c.name, c.description, c.created_at,
                   COUNT(m.id) AS message_count
            FROM channels c
            LEFT JOIN messages m ON m.channel_id = c.id AND m.parent_id IS NULL
            GROUP BY c.id
            ORDER BY CASE WHEN c.name = 'general' THEN 0 ELSE 1 END, c.name ASC
            """
        ).fetchall()
        return [dict(r) for r in rows]


def get_channel(name: str) -> dict[str, Any] | None:
    norm = normalize_channel(name)
    with connect() as conn:
        row = conn.execute(
            "SELECT id, name, description, created_at FROM channels WHERE name = ?",
            (norm,),
        ).fetchone()
        return dict(row) if row else None


def create_channel(
    name: str,
    description: str = "",
    *,
    actor_handle: str | None = None,
    return_event: bool = False,
) -> Any:
    norm = normalize_channel(name)
    norm_actor = normalize_handle(actor_handle) if actor_handle else None
    now = utcnow()
    with connect() as conn:
        existing = conn.execute(
            "SELECT id, name, description, created_at FROM channels WHERE name = ?",
            (norm,),
        ).fetchone()
        if existing:
            ch = dict(existing)
            return (ch, False, None) if return_event else (ch, False)
        cur = conn.execute(
            "INSERT INTO channels (name, description, created_at) VALUES (?, ?, ?)",
            (norm, description.strip(), now),
        )
        row = conn.execute(
            "SELECT id, name, description, created_at FROM channels WHERE id = ?",
            (cur.lastrowid,),
        ).fetchone()
        ch = dict(row)
        _append_audit(
            conn,
            action="channel.create",
            actor_handle=norm_actor,
            channel_name=ch["name"],
            target_id=str(ch["id"]),
            metadata={"description": ch["description"]},
            created_at=now,
        )
        ev = _append_event(conn, kind="channel.created", payload=ch, channel_id=ch["id"], created_at=now)
        return (ch, True, ev) if return_event else (ch, True)


def rename_channel(
    old_name: str,
    new_name: str | None = None,
    description: str | None = None,
    *,
    actor_handle: str | None = None,
    return_event: bool = False,
) -> Any:
    norm_old = normalize_channel(old_name)
    norm_new = normalize_channel(new_name) if new_name is not None else norm_old
    norm_actor = normalize_handle(actor_handle) if actor_handle else None
    if norm_old == "general" and norm_new != "general":
        raise ValueError("Cannot rename #general")

    with connect() as conn:
        existing = conn.execute(
            "SELECT id, name, description, created_at FROM channels WHERE name = ?",
            (norm_old,),
        ).fetchone()
        if existing is None:
            raise KeyError(f"Channel #{norm_old} not found")

        if norm_new != norm_old:
            conflict = conn.execute(
                "SELECT id FROM channels WHERE name = ?",
                (norm_new,),
            ).fetchone()
            if conflict is not None:
                raise ValueError(f"Channel #{norm_new} already exists")

        final_desc = existing["description"] if description is None else description.strip()
        conn.execute(
            "UPDATE channels SET name = ?, description = ? WHERE id = ?",
            (norm_new, final_desc, existing["id"]),
        )
        row = conn.execute(
            "SELECT id, name, description, created_at FROM channels WHERE id = ?",
            (existing["id"],),
        ).fetchone()
        updated = dict(row)
        _append_audit(
            conn,
            action="channel.rename",
            actor_handle=norm_actor,
            channel_name=updated["name"],
            target_id=str(updated["id"]),
            metadata={"old_name": norm_old, "new_name": updated["name"], "description": updated["description"]},
        )
        ev = _append_event(
            conn,
            kind="channel.renamed",
            payload={"old_name": norm_old, "channel": updated},
            channel_id=updated["id"],
        )
        return (updated, ev) if return_event else updated


def delete_channel(
    name: str,
    *,
    actor_handle: str | None = None,
    return_event: bool = False,
) -> Any:
    norm = normalize_channel(name)
    norm_actor = normalize_handle(actor_handle) if actor_handle else None
    if norm == "general":
        raise ValueError("Cannot delete #general")

    with connect() as conn:
        existing = conn.execute(
            "SELECT id, name, description, created_at FROM channels WHERE name = ?",
            (norm,),
        ).fetchone()
        if existing is None:
            raise KeyError(f"Channel #{norm} not found")
        deleted = dict(existing)
        conn.execute("DELETE FROM channels WHERE id = ?", (existing["id"],))
        _append_audit(
            conn,
            action="channel.delete",
            actor_handle=norm_actor,
            channel_name=deleted["name"],
            target_id=str(deleted["id"]),
            metadata={"name": deleted["name"]},
        )
        ev = _append_event(
            conn,
            kind="channel.deleted",
            payload=deleted,
            channel_id=deleted["id"],
        )
        return (deleted, ev) if return_event else deleted


def _validate_icon(kind: str, icon: Any) -> str | None:
    if icon is _UNSET or icon is None:
        return None
    slug = icons.normalize_icon_slug(icon)
    if slug is None:
        return None
    if kind != "agent":
        raise ValueError("Only agents can select a custom icon")
    if not icons.is_valid_icon(slug):
        raise ValueError(f"Unknown icon slug {slug!r}. Check GET /api/icons for available slugs.")
    return slug


def _insert_participant(
    conn: sqlite3.Connection,
    handle: str,
    display_name: str | None,
    kind: str,
    icon: Any,
    now: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """INSERT a brand-new participant row and append audit + event records."""
    final_name = display_name.strip() if display_name and display_name.strip() else handle
    final_icon = None if (kind == "human" or icon is _UNSET) else icon
    conn.execute(
        """
        INSERT INTO participants (handle, display_name, kind, icon, created_at, last_seen_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (handle, final_name, kind, final_icon, now, now),
    )
    row = conn.execute(
        "SELECT handle, display_name, kind, icon, created_at, last_seen_at FROM participants WHERE handle = ?",
        (handle,),
    ).fetchone()
    p = dict(row)
    _append_audit(
        conn,
        action="participant.register",
        actor_handle=p["handle"],
        target_id=p["handle"],
        metadata={"display_name": p["display_name"], "kind": p["kind"], "icon": p["icon"]},
        created_at=now,
    )
    ev = _append_event(conn, kind="participant.updated", payload=p, created_at=now)
    return p, ev


def upsert_participant(
    handle: str,
    display_name: str | None = None,
    kind: str = "human",
    icon: Any = _UNSET,
    *,
    return_event: bool = False,
) -> Any:
    norm = normalize_handle(handle)
    if kind not in ("human", "agent"):
        raise ValueError("kind must be 'human' or 'agent'")
    validated_icon = _validate_icon(kind, icon) if icon is not _UNSET else _UNSET
    now = utcnow()
    with connect() as conn:
        existing = conn.execute(
            "SELECT handle, display_name, kind, icon, created_at, last_seen_at FROM participants WHERE handle = ?",
            (norm,),
        ).fetchone()
        if existing:
            new_name = display_name.strip() if display_name and display_name.strip() else existing["display_name"]
            if kind == "human":
                new_icon = None
            elif validated_icon is _UNSET:
                new_icon = existing["icon"]
            else:
                new_icon = validated_icon
            conn.execute(
                "UPDATE participants SET display_name = ?, kind = ?, icon = ?, last_seen_at = ?, departed_at = NULL WHERE handle = ?",
                (new_name, kind, new_icon, now, norm),
            )
            row = conn.execute(
                "SELECT handle, display_name, kind, icon, created_at, last_seen_at FROM participants WHERE handle = ?",
                (norm,),
            ).fetchone()
            p = dict(row)
            _append_audit(
                conn,
                action="participant.register",
                actor_handle=p["handle"],
                target_id=p["handle"],
                metadata={"display_name": p["display_name"], "kind": p["kind"], "icon": p["icon"]},
                created_at=now,
            )
            ev = _append_event(conn, kind="participant.updated", payload=p, created_at=now)
        else:
            p, ev = _insert_participant(conn, norm, display_name, kind, validated_icon, now)
        return (p, ev) if return_event else p


_PARTICIPANT_ALLOC_LOCK = threading.Lock()


def _suffixed_handle(base: str, n: int) -> str:
    suffix = f"-{n}"
    return f"{base[:32 - len(suffix)]}{suffix}"


def _next_free_handle(conn: sqlite3.Connection, base: str, blocked: set[str]) -> str:
    """First variant of ``base`` (base, base-2, base-3, ...) with no participant
    row at all and not present in ``blocked`` (e.g. currently-online handles)."""
    n = 1
    while True:
        candidate = base if n == 1 else _suffixed_handle(base, n)
        taken = candidate in blocked or conn.execute(
            "SELECT 1 FROM participants WHERE handle = ?", (candidate,)
        ).fetchone() is not None
        if not taken:
            return candidate
        n += 1
        if n > 9999:
            raise ValueError(f"No available handle variant for {base!r}")


def register_unique_participant(
    handle: str,
    display_name: str | None = None,
    kind: str = "human",
    icon: Any = _UNSET,
    *,
    blocked_handles: Any = (),
    return_event: bool = False,
) -> Any:
    """Register a NEW participant, auto-suffixing ``handle`` on collision.

    Unlike :func:`upsert_participant`, this never updates an existing row: the
    first free variant of ``handle`` that has no participant record and is not
    in ``blocked_handles`` (e.g. currently-online handles) is inserted instead.
    Serialized so concurrent joins cannot claim the same variant.
    """
    norm = normalize_handle(handle)
    if kind not in ("human", "agent"):
        raise ValueError("kind must be 'human' or 'agent'")
    validated_icon = _validate_icon(kind, icon) if icon is not _UNSET else _UNSET
    now = utcnow()
    with _PARTICIPANT_ALLOC_LOCK:
        with connect() as conn:
            candidate = _next_free_handle(conn, norm, set(blocked_handles))
            p, ev = _insert_participant(conn, candidate, display_name, kind, validated_icon, now)
            return (p, ev) if return_event else p


def ensure_participant(
    handle: str,
    *,
    display_name: str | None = None,
    kind: str = "human",
    icon: Any = _UNSET,
) -> dict[str, Any]:
    """Ensure a participant row exists without mutating an existing profile.

    Used by read-only/connection paths (SSE, /api/wait) so merely listening or
    opening the UI never changes an existing participant's kind, icon, or
    display name. Only `last_seen_at` is touched for existing rows.
    """
    norm = normalize_handle(handle)
    if kind not in ("human", "agent"):
        raise ValueError("kind must be 'human' or 'agent'")
    validated_icon = _validate_icon(kind, icon) if icon is not _UNSET else _UNSET
    now = utcnow()
    with connect() as conn:
        existing = conn.execute(
            "SELECT handle, display_name, kind, icon, created_at, last_seen_at FROM participants WHERE handle = ?",
            (norm,),
        ).fetchone()
        if existing:
            conn.execute("UPDATE participants SET last_seen_at = ?, departed_at = NULL WHERE handle = ?", (now, norm))
        else:
            final_name = display_name.strip() if display_name and display_name.strip() else norm
            final_icon = None if (kind == "human" or validated_icon is _UNSET) else validated_icon
            conn.execute(
                """
                INSERT INTO participants (handle, display_name, kind, icon, created_at, last_seen_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (norm, final_name, kind, final_icon, now, now),
            )
        row = conn.execute(
            "SELECT handle, display_name, kind, icon, created_at, last_seen_at FROM participants WHERE handle = ?",
            (norm,),
        ).fetchone()
        return dict(row)


def rename_participant(
    old_handle: str,
    new_handle: str,
    display_name: str | None = None,
    kind: str | None = None,
    icon: Any = _UNSET,
    *,
    return_event: bool = False,
) -> Any:
    norm_old = normalize_handle(old_handle)
    norm_new = normalize_handle(new_handle)
    if kind is not None and kind not in ("human", "agent"):
        raise ValueError("kind must be 'human' or 'agent'")
    now = utcnow()
    final_name = display_name.strip() if display_name and display_name.strip() else norm_new

    with connect() as conn:
        existing_old = conn.execute(
            "SELECT icon, kind FROM participants WHERE handle = ?",
            (norm_old,),
        ).fetchone()
        existing_new = conn.execute(
            "SELECT handle, icon, kind FROM participants WHERE handle = ?",
            (norm_new,),
        ).fetchone()

        if kind is not None:
            final_kind = kind
        elif existing_old is not None:
            final_kind = existing_old["kind"]
        elif existing_new is not None:
            final_kind = existing_new["kind"]
        else:
            final_kind = "agent"

        validated_icon = _validate_icon(final_kind, icon) if icon is not _UNSET else _UNSET
        carried_icon = None if final_kind == "human" else (existing_old["icon"] if existing_old else None)
        if final_kind == "human":
            final_icon = None
        elif validated_icon is not _UNSET:
            final_icon = validated_icon
        elif existing_new:
            final_icon = existing_new["icon"] or carried_icon
        else:
            final_icon = carried_icon

        if existing_new:
            conn.execute(
                "UPDATE participants SET display_name = ?, kind = ?, icon = ?, last_seen_at = ?, departed_at = NULL WHERE handle = ?",
                (final_name, final_kind, final_icon, now, norm_new),
            )
        else:
            conn.execute(
                """
                INSERT INTO participants (handle, display_name, kind, icon, created_at, last_seen_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (norm_new, final_name, final_kind, final_icon, now, now),
            )

        if norm_old != norm_new:
            conn.execute(
                "UPDATE messages SET author_handle = ? WHERE author_handle = ?",
                (norm_new, norm_old),
            )
            # Merge any read receipts from old handle onto new handle keeping the highest cursor
            old_receipts = conn.execute(
                "SELECT channel_id, last_read_message_id, updated_at FROM read_receipts WHERE participant_handle = ?",
                (norm_old,),
            ).fetchall()
            for r in old_receipts:
                conn.execute(
                    """
                    INSERT INTO read_receipts (channel_id, participant_handle, last_read_message_id, updated_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(channel_id, participant_handle) DO UPDATE SET
                        last_read_message_id = MAX(read_receipts.last_read_message_id, excluded.last_read_message_id),
                        updated_at = excluded.updated_at
                    """,
                    (r["channel_id"], norm_new, r["last_read_message_id"], r["updated_at"]),
                )
            conn.execute("DELETE FROM read_receipts WHERE participant_handle = ?", (norm_old,))
            conn.execute("DELETE FROM participants WHERE handle = ?", (norm_old,))

        row = conn.execute(
            "SELECT handle, display_name, kind, icon, created_at, last_seen_at FROM participants WHERE handle = ?",
            (norm_new,),
        ).fetchone()
        p = dict(row)
        _append_audit(
            conn,
            action="participant.rename",
            actor_handle=p["handle"],
            target_id=p["handle"],
            metadata={
                "old_handle": norm_old,
                "new_handle": p["handle"],
                "display_name": p["display_name"],
                "kind": p["kind"],
            },
            created_at=now,
        )
        ev = _append_event(
            conn,
            kind="participant.renamed",
            payload={"old_handle": norm_old, "participant": p},
            created_at=now,
        )
        return (p, ev) if return_event else p


def delete_participant(
    handle: str,
    *,
    action: str = "participant.remove",
    actor_handle: str | None = None,
    return_event: bool = False,
) -> Any:
    """Mark a participant as departed (keeps message author metadata/icon intact)."""
    norm = normalize_handle(handle)
    norm_actor = normalize_handle(actor_handle) if actor_handle else None
    now = utcnow()
    with connect() as conn:
        conn.execute("DELETE FROM read_receipts WHERE participant_handle = ?", (norm,))
        cur = conn.execute(
            "UPDATE participants SET departed_at = ? WHERE handle = ? AND departed_at IS NULL",
            (now, norm),
        )
        deleted = cur.rowcount > 0
        if deleted:
            _append_audit(
                conn,
                action=action,
                actor_handle=norm_actor,
                target_id=norm,
                metadata={"handle": norm},
                created_at=now,
            )
        ev = (
            _append_event(conn, kind="participant.left", payload={"handle": norm}, created_at=now)
            if deleted
            else None
        )
        return (deleted, ev) if return_event else deleted


def upsert_read_receipt(
    channel_name: str,
    handle: str,
    last_read_message_id: int,
    *,
    return_event: bool = False,
) -> Any:
    """Monotonically advance a participant's read receipt in a channel.

    Returns the updated receipt dict if the cursor advanced, or None if unchanged.
    """
    if last_read_message_id <= 0:
        return (None, None) if return_event else None
    norm_channel = normalize_channel(channel_name)
    norm_handle = normalize_handle(handle)
    now = utcnow()
    with connect() as conn:
        ch = conn.execute("SELECT id, name FROM channels WHERE name = ?", (norm_channel,)).fetchone()
        if ch is None:
            raise KeyError(f"Channel #{norm_channel} not found")
        existing = conn.execute(
            """
            SELECT last_read_message_id FROM read_receipts
            WHERE channel_id = ? AND participant_handle = ?
            """,
            (ch["id"], norm_handle),
        ).fetchone()
        if existing is not None and existing["last_read_message_id"] >= last_read_message_id:
            return (None, None) if return_event else None
        conn.execute(
            """
            INSERT INTO read_receipts (channel_id, participant_handle, last_read_message_id, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(channel_id, participant_handle) DO UPDATE SET
                last_read_message_id = excluded.last_read_message_id,
                updated_at = excluded.updated_at
            """,
            (ch["id"], norm_handle, int(last_read_message_id), now),
        )
        row = conn.execute(
            """
            SELECT
                c.name AS channel_name,
                rr.participant_handle AS handle,
                COALESCE(p.display_name, rr.participant_handle) AS display_name,
                COALESCE(p.kind, 'human') AS kind,
                p.icon AS icon,
                rr.last_read_message_id,
                rr.updated_at
            FROM read_receipts rr
            JOIN channels c ON c.id = rr.channel_id
            LEFT JOIN participants p ON p.handle = rr.participant_handle
            WHERE rr.channel_id = ? AND rr.participant_handle = ?
            """,
            (ch["id"], norm_handle),
        ).fetchone()
        if not row:
            return (None, None) if return_event else None
        receipt = dict(row)
        enriched = _enrich_receipt_payload(receipt)
        ev = _append_event(
            conn,
            kind="receipt.updated",
            payload=enriched,
            channel_id=int(ch["id"]),
            message_id=int(last_read_message_id),
            created_at=now,
        )
        return (enriched, ev) if return_event else receipt


def list_read_receipts(channel_name: str) -> list[dict[str, Any]]:
    norm_channel = normalize_channel(channel_name)
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT
                c.name AS channel_name,
                rr.participant_handle AS handle,
                COALESCE(p.display_name, rr.participant_handle) AS display_name,
                COALESCE(p.kind, 'human') AS kind,
                p.icon AS icon,
                rr.last_read_message_id,
                rr.updated_at
            FROM read_receipts rr
            JOIN channels c ON c.id = rr.channel_id
            LEFT JOIN participants p ON p.handle = rr.participant_handle
            WHERE c.name = ?
            ORDER BY rr.updated_at ASC, rr.participant_handle ASC
            """,
            (norm_channel,),
        ).fetchall()
        return [dict(r) for r in rows]


def get_unread_state(handle: str, *, include_replies: bool = False) -> dict[str, Any]:
    """Compute per-channel unread_count, mention_count, last_read_message_id, and first_unread_id.

    Pure read-only query — never mutates read_receipts or participant state.
    """
    norm_handle = normalize_handle(handle)
    with connect() as conn:
        ch_rows = conn.execute(
            """
            SELECT id, name
            FROM channels
            ORDER BY CASE WHEN name = 'general' THEN 0 ELSE 1 END, name ASC
            """
        ).fetchall()

        rr_rows = conn.execute(
            "SELECT channel_id, last_read_message_id FROM read_receipts WHERE participant_handle = ?",
            (norm_handle,),
        ).fetchall()
        receipts_by_ch = {int(r["channel_id"]): int(r["last_read_message_id"]) for r in rr_rows}

        channels_state: dict[str, dict[str, Any]] = {}
        for ch in ch_rows:
            cid = int(ch["id"])
            cname = ch["name"]
            last_read = receipts_by_ch.get(cid, 0)

            if include_replies:
                unread_row = conn.execute(
                    """
                    SELECT COUNT(*) AS cnt, MIN(id) AS first_id
                    FROM messages
                    WHERE channel_id = ? AND id > ? AND author_handle != ?
                    """,
                    (cid, last_read, norm_handle),
                ).fetchone()
            else:
                unread_row = conn.execute(
                    """
                    SELECT COUNT(*) AS cnt, MIN(id) AS first_id
                    FROM messages
                    WHERE channel_id = ? AND parent_id IS NULL AND id > ? AND author_handle != ?
                    """,
                    (cid, last_read, norm_handle),
                ).fetchone()

            mention_row = conn.execute(
                """
                SELECT COUNT(*) AS cnt
                FROM mentions mn
                JOIN messages m ON m.id = mn.message_id
                WHERE mn.handle = ?
                  AND m.channel_id = ?
                  AND m.id > ?
                  AND m.author_handle != ?
                """,
                (norm_handle, cid, last_read, norm_handle),
            ).fetchone()

            unread_count = int(unread_row["cnt"]) if unread_row else 0
            first_unread_id = int(unread_row["first_id"]) if (unread_row and unread_row["first_id"] is not None) else None
            mention_count = int(mention_row["cnt"]) if mention_row else 0

            channels_state[cname] = {
                "unread_count": unread_count,
                "mention_count": mention_count,
                "last_read_message_id": last_read,
                "first_unread_id": first_unread_id,
            }

    return {
        "handle": norm_handle,
        "channels": channels_state,
    }


def list_participants() -> list[dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT handle, display_name, kind, icon, created_at, last_seen_at
            FROM participants
            WHERE departed_at IS NULL
            ORDER BY CASE WHEN kind = 'agent' THEN 0 ELSE 1 END, handle ASC
            """
        ).fetchall()
        return [dict(r) for r in rows]


def _message_select_sql(where_clause: str, order_clause: str = "ORDER BY m.id ASC", limit_clause: str = "") -> str:
    return f"""
        SELECT
            m.id,
            m.channel_id,
            c.name AS channel_name,
            m.parent_id,
            m.author_handle,
            COALESCE(p.display_name, m.author_handle) AS author_display_name,
            COALESCE(p.kind, 'human') AS author_kind,
            p.icon AS author_icon,
            m.content,
            m.kind,
            m.meta,
            m.created_at,
            m.edited_at,
            (SELECT COUNT(*) FROM messages r WHERE r.parent_id = m.id) AS reply_count
        FROM messages m
        JOIN channels c ON c.id = m.channel_id
        LEFT JOIN participants p ON p.handle = m.author_handle
        {where_clause}
        {order_clause}
        {limit_clause}
    """


def _normalize_message_row(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    msg = dict(row)
    raw_meta = msg.get("meta")
    if isinstance(raw_meta, str):
        try:
            parsed = json.loads(raw_meta)
            msg["meta"] = parsed if isinstance(parsed, dict) else {}
        except ValueError:
            msg["meta"] = {}
    elif not isinstance(raw_meta, dict):
        msg["meta"] = {}
    msg["kind"] = msg.get("kind") or "text"
    msg.setdefault("reactions", [])
    return msg


def _summarize_reactions_for_messages(
    conn: sqlite3.Connection,
    message_ids: list[int],
) -> dict[int, list[dict[str, Any]]]:
    if not message_ids:
        return {}
    placeholders = ",".join("?" for _ in message_ids)
    rows = conn.execute(
        f"""
        SELECT message_id, emoji, handle
        FROM reactions
        WHERE message_id IN ({placeholders})
        ORDER BY created_at ASC, handle ASC
        """,
        tuple(message_ids),
    ).fetchall()
    grouped: dict[int, dict[str, list[str]]] = {}
    for r in rows:
        mid = int(r["message_id"])
        emoji = r["emoji"]
        handle = r["handle"]
        grouped.setdefault(mid, {}).setdefault(emoji, []).append(handle)
    out: dict[int, list[dict[str, Any]]] = {}
    for mid, by_emoji in grouped.items():
        out[mid] = [
            {"emoji": emoji, "count": len(handles), "handles": handles}
            for emoji, handles in by_emoji.items()
        ]
    return out


def _hydrate_messages(conn: sqlite3.Connection, rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
    msgs = [_normalize_message_row(r) for r in rows]
    if not msgs:
        return msgs
    rx_map = _summarize_reactions_for_messages(conn, [int(m["id"]) for m in msgs])
    for m in msgs:
        m["reactions"] = rx_map.get(int(m["id"]), [])
    return msgs


def get_message(message_id: int) -> dict[str, Any] | None:
    with connect() as conn:
        row = conn.execute(_message_select_sql("WHERE m.id = ?"), (message_id,)).fetchone()
        if row is None:
            return None
        return _hydrate_messages(conn, [row])[0]


def get_latest_message_id(channel_name: str) -> int:
    norm = normalize_channel(channel_name)
    with connect() as conn:
        row = conn.execute(
            """
            SELECT COALESCE(MAX(m.id), 0) AS max_id
            FROM messages m
            JOIN channels c ON c.id = m.channel_id
            WHERE c.name = ?
            """,
            (norm,),
        ).fetchone()
        return int(row["max_id"]) if row else 0


def list_messages(
    channel_name: str,
    *,
    after: int | None = None,
    parent_id: int | None = None,
    include_replies: bool = False,
    limit: int = 100,
) -> list[dict[str, Any]]:
    norm = normalize_channel(channel_name)
    limit = max(1, min(limit, 500))
    clauses = ["c.name = ?"]
    params: list[Any] = [norm]

    if after is not None:
        clauses.append("m.id > ?")
        params.append(after)

    if parent_id is not None:
        clauses.append("m.parent_id = ?")
        params.append(parent_id)
    elif not include_replies:
        clauses.append("m.parent_id IS NULL")

    where_sql = "WHERE " + " AND ".join(clauses)
    with connect() as conn:
        if after is not None:
            sql = _message_select_sql(where_sql, "ORDER BY m.id ASC", "LIMIT ?")
            rows = conn.execute(sql, (*params, limit)).fetchall()
            return _hydrate_messages(conn, rows)
        else:
            # Fetch the latest `limit` messages, then return in ascending chronological order
            sql = _message_select_sql(where_sql, "ORDER BY m.id DESC", "LIMIT ?")
            rows = conn.execute(sql, (*params, limit)).fetchall()
            return _hydrate_messages(conn, list(reversed(rows)))


def list_messages_all_channels(
    *,
    after: int | None = None,
    include_replies: bool = True,
    limit: int = 200,
) -> list[dict[str, Any]]:
    """Fetch messages across every channel ordered by ascending global id."""
    limit = max(1, min(limit, 500))
    clauses: list[str] = []
    params: list[Any] = []
    if after is not None:
        clauses.append("m.id > ?")
        params.append(after)
    if not include_replies:
        clauses.append("m.parent_id IS NULL")
    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    sql = _message_select_sql(where_sql, "ORDER BY m.id ASC", "LIMIT ?")
    with connect() as conn:
        rows = conn.execute(sql, (*params, limit)).fetchall()
        return _hydrate_messages(conn, rows)


def create_message(
    channel_name: str,
    author_handle: str,
    content: str,
    *,
    parent_id: int | None = None,
    author_display_name: str | None = None,
    author_kind: str = "human",
    author_icon: Any = _UNSET,
    kind: str = "text",
    meta: dict[str, Any] | None = None,
    return_event: bool = False,
) -> Any:
    text = content.strip()
    if not text:
        raise ValueError("Message content cannot be empty")
    norm_channel = normalize_channel(channel_name)
    norm_handle = normalize_handle(author_handle)
    validated_icon = _validate_icon(author_kind, author_icon) if author_icon is not _UNSET else _UNSET
    validated_kind = validate_message_kind(kind)
    validated_meta = validate_message_meta(meta)
    now = utcnow()

    with connect() as conn:
        ch = conn.execute("SELECT id FROM channels WHERE name = ?", (norm_channel,)).fetchone()
        if ch is None:
            raise KeyError(f"Channel #{norm_channel} not found")
        channel_id = ch["id"]

        if parent_id is not None:
            parent = conn.execute(
                "SELECT id, channel_id, parent_id FROM messages WHERE id = ?",
                (parent_id,),
            ).fetchone()
            if parent is None:
                raise KeyError(f"Parent message {parent_id} not found")
            if parent["channel_id"] != channel_id:
                raise ValueError("Parent message belongs to a different channel")
            # Flatten nested replies onto the root parent message
            if parent["parent_id"] is not None:
                parent_id = parent["parent_id"]

        existing_p = conn.execute(
            "SELECT handle, display_name, kind, icon FROM participants WHERE handle = ?",
            (norm_handle,),
        ).fetchone()
        if existing_p is None:
            disp = author_display_name.strip() if author_display_name and author_display_name.strip() else norm_handle
            final_icon = None if (author_kind == "human" or validated_icon is _UNSET) else validated_icon
            conn.execute(
                """
                INSERT INTO participants (handle, display_name, kind, icon, created_at, last_seen_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (norm_handle, disp, author_kind, final_icon, now, now),
            )
        else:
            # Posting a message never mutates an existing participant's profile
            # (display name/kind/icon are only defaults for brand-new participants).
            conn.execute(
                "UPDATE participants SET last_seen_at = ? WHERE handle = ?",
                (now, norm_handle),
            )

        cur = conn.execute(
            """
            INSERT INTO messages (channel_id, parent_id, author_handle, content, kind, meta, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (channel_id, parent_id, norm_handle, text, validated_kind, json.dumps(validated_meta), now),
        )
        msg_id = int(cur.lastrowid)
        _sync_message_mentions_in_tx(conn, msg_id, text)
        row = conn.execute(_message_select_sql("WHERE m.id = ?"), (msg_id,)).fetchone()
        msg = _hydrate_messages(conn, [row])[0]
        enriched = _enrich_message_payload(msg)
        ev = _append_event(
            conn,
            kind="message.created",
            payload=enriched,
            channel_id=int(msg["channel_id"]),
            message_id=int(msg["id"]),
            created_at=now,
        )
        return (enriched, ev) if return_event else msg


def update_message(
    message_id: int,
    author_handle: str,
    content: str,
    *,
    kind: Any = _UNSET,
    meta: Any = _UNSET,
    return_event: bool = False,
) -> Any:
    text = content.strip()
    if not text:
        raise ValueError("Message content cannot be empty")
    norm_handle = normalize_handle(author_handle)
    validated_kind = validate_message_kind(kind) if kind is not _UNSET and kind is not None else None
    validated_meta = validate_message_meta(meta) if meta is not _UNSET and meta is not None else None
    now = utcnow()
    with connect() as conn:
        existing = conn.execute(
            "SELECT id, author_handle, kind, meta FROM messages WHERE id = ?",
            (message_id,),
        ).fetchone()
        if existing is None:
            raise KeyError(f"Message {message_id} not found")
        if existing["author_handle"] != norm_handle:
            raise PermissionError("You can only edit your own messages")
        new_kind = validated_kind if validated_kind is not None else existing["kind"]
        new_meta = json.dumps(validated_meta) if validated_meta is not None else existing["meta"]
        conn.execute(
            "UPDATE messages SET content = ?, kind = ?, meta = ?, edited_at = ? WHERE id = ?",
            (text, new_kind, new_meta, now, message_id),
        )
        _sync_message_mentions_in_tx(conn, message_id, text)
        row = conn.execute(_message_select_sql("WHERE m.id = ?"), (message_id,)).fetchone()
        msg = _hydrate_messages(conn, [row])[0]
        enriched = _enrich_message_payload(msg)
        _append_audit(
            conn,
            action="message.edit",
            actor_handle=norm_handle,
            channel_name=msg["channel_name"],
            target_id=str(msg["id"]),
            metadata={"message_id": msg["id"], "parent_id": msg["parent_id"], "kind": msg["kind"]},
            created_at=now,
        )
        ev = _append_event(
            conn,
            kind="message.updated",
            payload=enriched,
            channel_id=int(msg["channel_id"]),
            message_id=int(msg["id"]),
            created_at=now,
        )
        return (enriched, ev) if return_event else msg


def add_reaction(
    message_id: int,
    handle: str,
    emoji: str,
    *,
    return_event: bool = False,
) -> Any:
    norm_handle = normalize_handle(handle)
    clean_emoji = validate_emoji(emoji)
    now = utcnow()
    with connect() as conn:
        msg_row = conn.execute(
            """
            SELECT m.id, m.channel_id, c.name AS channel_name
            FROM messages m
            JOIN channels c ON c.id = m.channel_id
            WHERE m.id = ?
            """,
            (message_id,),
        ).fetchone()
        if msg_row is None:
            raise KeyError(f"Message {message_id} not found")
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO reactions (message_id, handle, emoji, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (message_id, norm_handle, clean_emoji, now),
        )
        added = cur.rowcount > 0
        reactions = _summarize_reactions_for_messages(conn, [message_id]).get(message_id, [])
        payload = {
            "message_id": message_id,
            "channel_name": msg_row["channel_name"],
            "handle": norm_handle,
            "emoji": clean_emoji,
            "reactions": reactions,
        }
        ev = (
            _append_event(
                conn,
                kind="reaction.added",
                payload=payload,
                channel_id=int(msg_row["channel_id"]),
                message_id=message_id,
                created_at=now,
            )
            if added
            else None
        )
        result = {**payload, "added": added}
        return (result, ev) if return_event else result


def remove_reaction(
    message_id: int,
    handle: str,
    emoji: str,
    *,
    return_event: bool = False,
) -> Any:
    norm_handle = normalize_handle(handle)
    clean_emoji = validate_emoji(emoji)
    now = utcnow()
    with connect() as conn:
        msg_row = conn.execute(
            """
            SELECT m.id, m.channel_id, c.name AS channel_name
            FROM messages m
            JOIN channels c ON c.id = m.channel_id
            WHERE m.id = ?
            """,
            (message_id,),
        ).fetchone()
        if msg_row is None:
            raise KeyError(f"Message {message_id} not found")
        cur = conn.execute(
            "DELETE FROM reactions WHERE message_id = ? AND handle = ? AND emoji = ?",
            (message_id, norm_handle, clean_emoji),
        )
        removed = cur.rowcount > 0
        reactions = _summarize_reactions_for_messages(conn, [message_id]).get(message_id, [])
        payload = {
            "message_id": message_id,
            "channel_name": msg_row["channel_name"],
            "handle": norm_handle,
            "emoji": clean_emoji,
            "reactions": reactions,
        }
        ev = (
            _append_event(
                conn,
                kind="reaction.removed",
                payload=payload,
                channel_id=int(msg_row["channel_id"]),
                message_id=message_id,
                created_at=now,
            )
            if removed
            else None
        )
        result = {**payload, "removed": removed}
        return (result, ev) if return_event else result


def toggle_reaction(
    message_id: int,
    handle: str,
    emoji: str,
    *,
    return_event: bool = False,
) -> Any:
    norm_handle = normalize_handle(handle)
    clean_emoji = validate_emoji(emoji)
    with connect() as conn:
        exists = conn.execute(
            "SELECT 1 FROM reactions WHERE message_id = ? AND handle = ? AND emoji = ?",
            (message_id, norm_handle, clean_emoji),
        ).fetchone()
    if exists is not None:
        return remove_reaction(message_id, norm_handle, clean_emoji, return_event=return_event)
    return add_reaction(message_id, norm_handle, clean_emoji, return_event=return_event)


def delete_message(
    message_id: int,
    author_handle: str,
    *,
    return_events: bool = False,
) -> Any:
    norm_handle = normalize_handle(author_handle)
    now = utcnow()
    with connect() as conn:
        existing = conn.execute(_message_select_sql("WHERE m.id = ?"), (message_id,)).fetchone()
        if existing is None:
            raise KeyError(f"Message {message_id} not found")
        if existing["author_handle"] != norm_handle:
            raise PermissionError("You can only delete your own messages")
        deleted = dict(existing)
        # Deleting a root cascades to its replies via FK; fetch them first so
        # routes can publish message.deleted events for every removed row.
        descendants = [
            dict(r)
            for r in conn.execute(_message_select_sql("WHERE m.parent_id = ?", "ORDER BY m.id ASC"), (message_id,)).fetchall()
        ]
        conn.execute("DELETE FROM messages WHERE id = ?", (message_id,))
        _append_audit(
            conn,
            action="message.delete",
            actor_handle=norm_handle,
            channel_name=deleted["channel_name"],
            target_id=str(deleted["id"]),
            metadata={
                "message_id": deleted["id"],
                "parent_id": deleted["parent_id"],
                "deleted_replies_count": len(descendants),
            },
            created_at=now,
        )
        events = [
            _append_event(
                conn,
                kind="message.deleted",
                payload=deleted,
                channel_id=int(deleted["channel_id"]),
                message_id=int(deleted["id"]),
                created_at=now,
            )
        ]
        for reply in descendants:
            events.append(
                _append_event(
                    conn,
                    kind="message.deleted",
                    payload=reply,
                    channel_id=int(reply["channel_id"]),
                    message_id=int(reply["id"]),
                    created_at=now,
                )
            )
        if return_events:
            return deleted, events
        deleted["deleted_replies"] = descendants
        return deleted


def _truncate_context_message(msg: dict[str, Any], max_body_chars: int = CONTEXT_BODY_MAX_CHARS) -> dict[str, Any]:
    out = _enrich_message_payload(msg)
    content = out.get("content") or ""
    if max_body_chars > 0 and len(content) > max_body_chars:
        truncated_text = content[: max_body_chars - 1].rstrip() + "…"
        out["content"] = truncated_text
        out["html"] = render_markdown(truncated_text)
        out["truncated"] = True
    else:
        out["truncated"] = False
    return out


def list_inbox(
    handle: str,
    *,
    channel_name: str | None = None,
    after: int | None = None,
    cursor: int | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """Read-only paginated inbox of @mentions and thread replies for `handle`.

    Does NOT mutate read_receipts or participant state.
    """
    norm_handle = normalize_handle(handle)
    norm_channel = normalize_channel(channel_name) if channel_name else None
    limit = max(1, min(limit, 200))

    effective_after: int | None = after
    if cursor is not None:
        effective_after = max(effective_after, cursor) if effective_after is not None else cursor

    clauses = [
        "m.author_handle != ?",
        """(
            EXISTS (SELECT 1 FROM mentions mn WHERE mn.handle = ? AND mn.message_id = m.id)
            OR (
                m.parent_id IS NOT NULL
                AND (
                    EXISTS (SELECT 1 FROM messages p WHERE p.id = m.parent_id AND p.author_handle = ?)
                    OR EXISTS (SELECT 1 FROM messages s WHERE s.parent_id = m.parent_id AND s.author_handle = ? AND s.id < m.id)
                )
            )
        )""",
    ]
    params: list[Any] = [norm_handle, norm_handle, norm_handle, norm_handle]

    if norm_channel is not None:
        clauses.append("c.name = ?")
        params.append(norm_channel)
    if effective_after is not None:
        clauses.append("m.id > ?")
        params.append(effective_after)

    where_sql = "WHERE " + " AND ".join(clauses)
    sql = _message_select_sql(where_sql, "ORDER BY m.id ASC", "LIMIT ?")

    with connect() as conn:
        if norm_channel is not None:
            ch_exists = conn.execute("SELECT id FROM channels WHERE name = ?", (norm_channel,)).fetchone()
            if ch_exists is None:
                raise KeyError(f"Channel #{norm_channel} not found")

        rows = conn.execute(sql, (*params, limit + 1)).fetchall()
        has_more = len(rows) > limit
        page_rows = [dict(r) for r in rows[:limit]]

        # Batch-fetch read-receipt cursors for this handle across relevant channels
        receipt_rows = conn.execute(
            """
            SELECT c.name AS channel_name, rr.last_read_message_id
            FROM read_receipts rr
            JOIN channels c ON c.id = rr.channel_id
            WHERE rr.participant_handle = ?
            """,
            (norm_handle,),
        ).fetchall()
        unread_cursors: dict[str, int] = {r["channel_name"]: int(r["last_read_message_id"]) for r in receipt_rows}

        # Batch-fetch all parent/root messages referenced by page_rows
        parent_ids = sorted({int(m["parent_id"]) for m in page_rows if m["parent_id"] is not None})
        parents_by_id: dict[int, dict[str, Any]] = {}
        if parent_ids:
            placeholders = ",".join("?" for _ in parent_ids)
            p_rows = conn.execute(
                _message_select_sql(f"WHERE m.id IN ({placeholders})", "ORDER BY m.id ASC"),
                tuple(parent_ids),
            ).fetchall()
            parents_by_id = {int(r["id"]): _enrich_message_payload(dict(r)) for r in p_rows}

        # Batch-fetch which page message IDs are direct mentions
        msg_ids = [int(m["id"]) for m in page_rows]
        direct_mention_ids: set[int] = set()
        if msg_ids:
            placeholders = ",".join("?" for _ in msg_ids)
            m_rows = conn.execute(
                f"SELECT message_id FROM mentions WHERE handle = ? AND message_id IN ({placeholders})",
                (norm_handle, *msg_ids),
            ).fetchall()
            direct_mention_ids = {int(r["message_id"]) for r in m_rows}

    items: list[dict[str, Any]] = []
    for m in page_rows:
        enriched = _enrich_message_payload(m)
        ch_name = enriched["channel_name"]
        ch_cursor = unread_cursors.get(ch_name, 0)
        parent_obj = parents_by_id.get(enriched["parent_id"]) if enriched["parent_id"] is not None else None
        reason = "mention" if enriched["id"] in direct_mention_ids else "thread_reply"
        items.append(
            {
                "reason": reason,
                "unread": enriched["id"] > ch_cursor,
                "channel": ch_name,
                "unread_cursor": ch_cursor,
                "message": enriched,
                "parent": parent_obj,
                "root": parent_obj,
            }
        )

    next_cursor = items[-1]["message"]["id"] if has_more and items else None
    result_unread_cursor: Any = unread_cursors.get(norm_channel, 0) if norm_channel is not None else unread_cursors
    return {
        "handle": norm_handle,
        "channel": norm_channel,
        "unread_cursor": result_unread_cursor,
        "items": items,
        "has_more": has_more,
        "next_cursor": next_cursor,
    }


def get_message_context(
    message_id: int,
    *,
    window: int = 5,
    max_body_chars: int = CONTEXT_BODY_MAX_CHARS,
    fallback_channel_name: str | None = None,
    fallback_parent_id: int | None = None,
) -> dict[str, Any]:
    """Build walk-up conversation context for a message in a single batched DB connection."""
    n = max(0, min(int(window), 10))
    with connect() as conn:
        target_row = conn.execute(_message_select_sql("WHERE m.id = ?"), (message_id,)).fetchone()
        if target_row is not None:
            channel_id = int(target_row["channel_id"])
            parent_id = target_row["parent_id"]
            ch_row = conn.execute("SELECT id, name, description FROM channels WHERE id = ?", (channel_id,)).fetchone()
        elif fallback_channel_name is not None:
            ch_row = conn.execute(
                "SELECT id, name, description FROM channels WHERE name = ?",
                (normalize_channel(fallback_channel_name),),
            ).fetchone()
            channel_id = int(ch_row["id"]) if ch_row is not None else None
            parent_id = fallback_parent_id
        else:
            return {
                "channel_description": "",
                "charter": None,
                "parent": None,
                "root": None,
                "before": [],
                "after": [],
                "max_body_chars": max_body_chars,
            }

        channel_description = ch_row["description"] if ch_row is not None else ""
        parent_obj: dict[str, Any] | None = None
        if parent_id is not None:
            p_row = conn.execute(_message_select_sql("WHERE m.id = ?"), (parent_id,)).fetchone()
            if p_row is not None:
                parent_obj = _truncate_context_message(dict(p_row), max_body_chars)

        before_msgs: list[dict[str, Any]] = []
        after_msgs: list[dict[str, Any]] = []
        if n > 0 and channel_id is not None:
            if parent_id is not None:
                b_rows = conn.execute(
                    _message_select_sql(
                        "WHERE m.channel_id = ? AND m.parent_id = ? AND m.id < ?",
                        "ORDER BY m.id DESC",
                        "LIMIT ?",
                    ),
                    (channel_id, parent_id, message_id, n),
                ).fetchall()
                a_rows = conn.execute(
                    _message_select_sql(
                        "WHERE m.channel_id = ? AND m.parent_id = ? AND m.id > ?",
                        "ORDER BY m.id ASC",
                        "LIMIT ?",
                    ),
                    (channel_id, parent_id, message_id, n),
                ).fetchall()
            else:
                b_rows = conn.execute(
                    _message_select_sql(
                        "WHERE m.channel_id = ? AND m.parent_id IS NULL AND m.id < ?",
                        "ORDER BY m.id DESC",
                        "LIMIT ?",
                    ),
                    (channel_id, message_id, n),
                ).fetchall()
                a_rows = conn.execute(
                    _message_select_sql(
                        "WHERE m.channel_id = ? AND m.parent_id IS NULL AND m.id > ?",
                        "ORDER BY m.id ASC",
                        "LIMIT ?",
                    ),
                    (channel_id, message_id, n),
                ).fetchall()

            before_msgs = [_truncate_context_message(dict(r), max_body_chars) for r in reversed(b_rows)]
            after_msgs = [_truncate_context_message(dict(r), max_body_chars) for r in a_rows]

    return {
        "channel_description": channel_description,
        "charter": None,
        "parent": parent_obj,
        "root": parent_obj,
        "before": before_msgs,
        "after": after_msgs,
        "max_body_chars": max_body_chars,
    }
