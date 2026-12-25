"""SQLite persistence layer for Crosstalk (stdlib sqlite3, WAL mode)."""

from __future__ import annotations

import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from app import icons

DEFAULT_DB_PATH = Path(os.environ.get("CROSSTALK_DB", "crosstalk.db"))
_UNSET = object()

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
    return Path(os.environ.get("CROSSTALK_DB", str(DEFAULT_DB_PATH)))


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
                created_at TEXT NOT NULL,
                edited_at TEXT
            );

            CREATE INDEX IF NOT EXISTS idx_messages_channel_parent_id
                ON messages(channel_id, parent_id, id);
            CREATE INDEX IF NOT EXISTS idx_messages_parent_id
                ON messages(parent_id, id);

            CREATE TABLE IF NOT EXISTS read_receipts (
                channel_id INTEGER NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
                participant_handle TEXT NOT NULL,
                last_read_message_id INTEGER NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (channel_id, participant_handle)
            );
            """
        )

        # Migrate existing DBs missing participants.icon / departed_at columns
        p_cols = {row["name"] for row in conn.execute("PRAGMA table_info(participants)").fetchall()}
        if "icon" not in p_cols:
            conn.execute("ALTER TABLE participants ADD COLUMN icon TEXT;")
        if "departed_at" not in p_cols:
            conn.execute("ALTER TABLE participants ADD COLUMN departed_at TEXT;")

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


def create_channel(name: str, description: str = "") -> tuple[dict[str, Any], bool]:
    norm = normalize_channel(name)
    now = utcnow()
    with connect() as conn:
        existing = conn.execute(
            "SELECT id, name, description, created_at FROM channels WHERE name = ?",
            (norm,),
        ).fetchone()
        if existing:
            return dict(existing), False
        cur = conn.execute(
            "INSERT INTO channels (name, description, created_at) VALUES (?, ?, ?)",
            (norm, description.strip(), now),
        )
        row = conn.execute(
            "SELECT id, name, description, created_at FROM channels WHERE id = ?",
            (cur.lastrowid,),
        ).fetchone()
        return dict(row), True


def rename_channel(
    old_name: str,
    new_name: str | None = None,
    description: str | None = None,
) -> dict[str, Any]:
    norm_old = normalize_channel(old_name)
    norm_new = normalize_channel(new_name) if new_name is not None else norm_old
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
        return dict(row)


def delete_channel(name: str) -> dict[str, Any]:
    norm = normalize_channel(name)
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
        return deleted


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


def upsert_participant(
    handle: str,
    display_name: str | None = None,
    kind: str = "human",
    icon: Any = _UNSET,
) -> dict[str, Any]:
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
) -> dict[str, Any]:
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
        return dict(row)


def delete_participant(handle: str) -> bool:
    """Mark a participant as departed (keeps message author metadata/icon intact)."""
    norm = normalize_handle(handle)
    now = utcnow()
    with connect() as conn:
        conn.execute("DELETE FROM read_receipts WHERE participant_handle = ?", (norm,))
        cur = conn.execute(
            "UPDATE participants SET departed_at = ? WHERE handle = ? AND departed_at IS NULL",
            (now, norm),
        )
        return cur.rowcount > 0


def upsert_read_receipt(
    channel_name: str,
    handle: str,
    last_read_message_id: int,
) -> dict[str, Any] | None:
    """Monotonically advance a participant's read receipt in a channel.

    Returns the updated receipt dict if the cursor advanced, or None if unchanged.
    """
    if last_read_message_id <= 0:
        return None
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
            return None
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
        return dict(row) if row else None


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


def get_message(message_id: int) -> dict[str, Any] | None:
    with connect() as conn:
        row = conn.execute(_message_select_sql("WHERE m.id = ?"), (message_id,)).fetchone()
        return dict(row) if row else None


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
            return [dict(r) for r in rows]
        else:
            # Fetch the latest `limit` messages, then return in ascending chronological order
            sql = _message_select_sql(where_sql, "ORDER BY m.id DESC", "LIMIT ?")
            rows = conn.execute(sql, (*params, limit)).fetchall()
            return [dict(r) for r in reversed(rows)]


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
        return [dict(r) for r in rows]


def create_message(
    channel_name: str,
    author_handle: str,
    content: str,
    *,
    parent_id: int | None = None,
    author_display_name: str | None = None,
    author_kind: str = "human",
    author_icon: Any = _UNSET,
) -> dict[str, Any]:
    text = content.strip()
    if not text:
        raise ValueError("Message content cannot be empty")
    norm_channel = normalize_channel(channel_name)
    norm_handle = normalize_handle(author_handle)
    validated_icon = _validate_icon(author_kind, author_icon) if author_icon is not _UNSET else _UNSET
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
            INSERT INTO messages (channel_id, parent_id, author_handle, content, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (channel_id, parent_id, norm_handle, text, now),
        )
        row = conn.execute(_message_select_sql("WHERE m.id = ?"), (cur.lastrowid,)).fetchone()
        return dict(row)


def update_message(message_id: int, author_handle: str, content: str) -> dict[str, Any]:
    text = content.strip()
    if not text:
        raise ValueError("Message content cannot be empty")
    norm_handle = normalize_handle(author_handle)
    now = utcnow()
    with connect() as conn:
        existing = conn.execute(
            "SELECT id, author_handle FROM messages WHERE id = ?",
            (message_id,),
        ).fetchone()
        if existing is None:
            raise KeyError(f"Message {message_id} not found")
        if existing["author_handle"] != norm_handle:
            raise PermissionError("You can only edit your own messages")
        conn.execute(
            "UPDATE messages SET content = ?, edited_at = ? WHERE id = ?",
            (text, now, message_id),
        )
        row = conn.execute(_message_select_sql("WHERE m.id = ?"), (message_id,)).fetchone()
        return dict(row)


def delete_message(message_id: int, author_handle: str) -> dict[str, Any]:
    norm_handle = normalize_handle(author_handle)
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
        deleted["deleted_replies"] = descendants
        return deleted
