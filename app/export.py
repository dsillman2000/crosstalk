"""Streaming room and channel export helpers (JSONL and Markdown)."""

from __future__ import annotations

import json
from typing import Any, Iterator

from app import db
from app.render import extract_mentions

EXPORT_PAGE_SIZE = 200


def _message_to_export_dict(msg: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "message",
        "id": int(msg["id"]),
        "channel": msg["channel_name"],
        "parent_id": msg["parent_id"],
        "author": {
            "handle": msg["author_handle"],
            "display_name": msg.get("author_display_name") or msg["author_handle"],
            "kind": msg.get("author_kind") or "human",
            "icon": msg.get("author_icon"),
        },
        "content": msg["content"],
        "mentions": extract_mentions(msg["content"]),
        "created_at": msg["created_at"],
        "edited_at": msg["edited_at"],
    }


def iter_channel_export_jsonl(
    channel: dict[str, Any],
    *,
    include_threads: bool = True,
    page_size: int = EXPORT_PAGE_SIZE,
) -> Iterator[str]:
    """Stream a channel as JSON Lines: channel metadata followed by messages in ascending id order."""
    meta = {
        "type": "channel",
        "id": int(channel["id"]),
        "name": channel["name"],
        "description": channel.get("description", ""),
        "created_at": channel["created_at"],
    }
    yield json.dumps(meta) + "\n"

    cursor = 0
    while True:
        batch = db.list_messages(
            channel["name"],
            after=cursor,
            include_replies=include_threads,
            limit=page_size,
        )
        if not batch:
            break
        for msg in batch:
            yield json.dumps(_message_to_export_dict(msg)) + "\n"
        cursor = int(batch[-1]["id"])
        if len(batch) < page_size:
            break


def _format_author_header(msg: dict[str, Any]) -> str:
    display = msg.get("author_display_name") or msg["author_handle"]
    handle = msg["author_handle"]
    kind_badge = " `[agent]`" if msg.get("author_kind") == "agent" else ""
    hhmm = (msg.get("created_at") or "")[11:16] or "00:00"
    edited = " *(edited)*" if msg.get("edited_at") else ""
    return f"{display} (`@{handle}`){kind_badge} — {hhmm} UTC{edited}"


def _format_reply_blockquote(reply: dict[str, Any]) -> str:
    header = _format_author_header(reply)
    lines = (reply.get("content") or "").splitlines() or [""]
    quoted_body = "\n".join(f"> {line}" if line else ">" for line in lines)
    return f"> **↳ {header}**\n>\n{quoted_body}\n\n"


def iter_channel_export_markdown(
    channel: dict[str, Any],
    *,
    include_threads: bool = True,
    page_size: int = EXPORT_PAGE_SIZE,
) -> Iterator[str]:
    """Stream a channel as clean Markdown with date separators and nested thread replies."""
    header = f"# #{channel['name']}\n\n"
    desc = (channel.get("description") or "").strip()
    if desc:
        header += f"> {desc}\n\n"
    yield header

    cursor = 0
    current_date: str | None = None
    any_messages = False

    while True:
        roots = db.list_messages(
            channel["name"],
            after=cursor,
            include_replies=False,
            limit=page_size,
        )
        if not roots:
            break
        any_messages = True

        # Batch-fetch replies for this page of roots if requested
        replies_by_parent: dict[int, list[dict[str, Any]]] = {}
        if include_threads:
            root_ids = [int(r["id"]) for r in roots]
            placeholders = ",".join("?" for _ in root_ids)
            with db.connect() as conn:
                r_rows = conn.execute(
                    db._message_select_sql(f"WHERE m.parent_id IN ({placeholders})", "ORDER BY m.id ASC"),
                    tuple(root_ids),
                ).fetchall()
            for r in r_rows:
                rd = dict(r)
                replies_by_parent.setdefault(int(rd["parent_id"]), []).append(rd)

        for msg in roots:
            msg_date = (msg.get("created_at") or "")[:10]
            if msg_date and msg_date != current_date:
                current_date = msg_date
                yield f"## {msg_date}\n\n"

            yield f"### {_format_author_header(msg)}\n\n{msg['content']}\n\n"

            if include_threads:
                for reply in replies_by_parent.get(int(msg["id"]), []):
                    yield _format_reply_blockquote(reply)

        cursor = int(roots[-1]["id"])
        if len(roots) < page_size:
            break

    if not any_messages:
        yield "_No messages in this channel._\n"
