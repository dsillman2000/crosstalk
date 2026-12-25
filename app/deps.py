"""Shared helpers, templates, Pydantic models, and async DB bridge for Crosstalk routers."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, Callable, TypeVar

from fastapi import HTTPException, Request
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from app import db, icons
from app.hub import hub
from app.render import extract_mentions, render_markdown

T = TypeVar("T")

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
LOGO_SVG_PATH = Path(__file__).resolve().parent / "static" / "crosstalk.svg"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
templates.env.globals["render_avatar"] = icons.render_avatar_html


async def run_db(fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """Run blocking SQLite work off the asyncio event loop."""
    return await asyncio.to_thread(fn, *args, **kwargs)


# ---------------------------------------------------------------------------
# Shared domain / SSE helpers
# ---------------------------------------------------------------------------


def enrich_message(msg: dict[str, Any]) -> dict[str, Any]:
    enriched = dict(msg)
    enriched["mentions"] = extract_mentions(msg["content"])
    enriched["html"] = render_markdown(msg["content"])
    return enriched


def enrich_receipt(receipt: dict[str, Any]) -> dict[str, Any]:
    enriched = dict(receipt)
    enriched["avatar_html"] = icons.render_avatar_html(
        receipt["handle"],
        receipt.get("display_name"),
        kind=receipt.get("kind", "human"),
        icon_slug=receipt.get("icon"),
    )
    return enriched


def publish_logged_event(ev: dict[str, Any] | None, *, channel: str | None = None) -> None:
    if ev is None:
        return
    hub.publish(
        ev["kind"],
        ev["payload"],
        channel=channel,
        event_id=ev["id"],
        channel_id=ev.get("channel_id"),
    )


def record_read_receipt(channel_name: str, handle: str | None, last_read_message_id: int) -> dict[str, Any] | None:
    if not handle or last_read_message_id <= 0:
        return None
    try:
        enriched, ev = db.upsert_read_receipt(
            channel_name, handle, last_read_message_id, return_event=True
        )
    except (KeyError, ValueError):
        return None
    if enriched is None:
        return None
    publish_logged_event(ev, channel=enriched["channel_name"])
    hub.publish(
        "state.updated",
        {
            "channel": enriched["channel_name"],
            "handle": enriched["handle"],
            "last_read_message_id": enriched["last_read_message_id"],
            "reason": "receipt.updated",
        },
        channel=None,
    )
    return enriched


def get_participants_with_presence() -> list[dict[str, Any]]:
    online = hub.presence_snapshot()
    participants = db.list_participants()
    seen = set()
    result = []
    for p in participants:
        h = p["handle"]
        seen.add(h)
        pres = online.get(h)
        result.append(
            {
                **p,
                "online": pres is not None,
                "modes": pres["modes"] if pres else [],
            }
        )
    for h, pres in online.items():
        if h not in seen:
            result.append(
                {
                    "handle": h,
                    "display_name": h,
                    "kind": pres["kind"],
                    "icon": None,
                    "online": True,
                    "modes": pres["modes"],
                }
            )
    result.sort(key=lambda x: (0 if x["online"] else 1, 0 if x["kind"] == "agent" else 1, x["handle"]))
    return result


def sse_frame(data: str, *, event: str | None = None, event_id: str | None = None) -> str:
    lines: list[str] = []
    if event_id is not None:
        lines.append(f"id: {event_id}")
    if event is not None:
        lines.append(f"event: {event}")
    for line in data.splitlines() or [""]:
        lines.append(f"data: {line}")
    return "\n".join(lines) + "\n\n"


def render_template_str(name: str, context: dict[str, Any]) -> str:
    return templates.get_template(name).render(**context)


def wrap_hx_partial(target: str, swap: str, inner_html: str) -> str:
    return f'<hx-partial hx-target="{target}" hx-swap="{swap}">{inner_html}</hx-partial>'


def resolve_channel(channel_name: str) -> dict[str, Any]:
    """Look up a channel, mapping malformed names to 400 and missing ones to 404."""
    try:
        ch = db.get_channel(channel_name)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if ch is None:
        raise HTTPException(status_code=404, detail=f"Channel #{channel_name} not found")
    return ch


def normalize_dom_prefix(prefix: str | None) -> str:
    """Only main-list (`msg-`) and thread-root (`thread-msg-`) DOM id prefixes are valid."""
    return "thread-msg-" if prefix == "thread-msg-" else "msg-"


def resolve_sse_cursor(request: Request, after: int | None) -> int | None:
    cursor = after
    last_event_id_hdr = request.headers.get("last-event-id", "").strip()
    if last_event_id_hdr.isdigit():
        hdr_id = int(last_event_id_hdr)
        cursor = max(cursor, hdr_id) if cursor is not None else hdr_id
    return cursor


def render_message_created_partials(data: dict[str, Any]) -> str:
    if data["parent_id"] is None:
        msg_html = render_template_str(
            "partials/message.html",
            {"msg": data, "in_thread": False},
        )
        return wrap_hx_partial("#messages-list", "beforeend", msg_html)
    pid = data["parent_id"]
    reply_html = render_template_str(
        "partials/message.html",
        {"msg": data, "in_thread": True},
    )
    partials = wrap_hx_partial(f"#thread-replies-{pid}", "beforeend", reply_html)
    parent = db.get_message(pid)
    if parent is not None:
        btn_html = render_template_str(
            "partials/reply_button.html",
            {"msg": enrich_message(parent)},
        )
        partials += wrap_hx_partial(f"#reply-btn-{pid}", "outerHTML", btn_html)
    return partials


def serialize_notification_payload(data: dict[str, Any], *, replayed: bool = False) -> str:
    payload: dict[str, Any] = {
        "id": data["id"],
        "channel_name": data["channel_name"],
        "parent_id": data.get("parent_id"),
        "author_handle": data["author_handle"],
        "author_display_name": data.get("author_display_name") or data["author_handle"],
        "mentions": data.get("mentions") or [],
        "content": data.get("content") or "",
    }
    if replayed:
        payload["replayed"] = True
    return json.dumps(payload)


def render_sse_html_event(
    etype: str,
    data: dict[str, Any],
    *,
    norm_channel: str,
    event_id: int | None = None,
    replayed: bool = False,
) -> tuple[list[str], str]:
    """Render one event into SSE frame(s) for /sse/html, returning (frames, updated_norm_channel)."""
    eid = str(event_id) if event_id is not None else None
    frames: list[str] = []

    if etype == "message.created":
        frames.append(sse_frame(render_message_created_partials(data), event_id=eid))
        frames.append(
            sse_frame(
                serialize_notification_payload(data, replayed=replayed),
                event="message.created",
                event_id=eid,
            )
        )

    elif etype == "message.updated":
        msg_html = render_template_str(
            "partials/message.html",
            {"msg": data, "in_thread": data["parent_id"] is not None, "dom_prefix": "msg-"},
        )
        partials = wrap_hx_partial(f"#msg-{data['id']}", "outerHTML", msg_html)
        if data["parent_id"] is None:
            thread_html = render_template_str(
                "partials/message.html",
                {"msg": data, "in_thread": True, "dom_prefix": "thread-msg-"},
            )
            partials += wrap_hx_partial(f"#thread-msg-{data['id']}", "outerHTML", thread_html)
        frames.append(sse_frame(partials, event_id=eid))

    elif etype == "message.deleted":
        partials = wrap_hx_partial(f"#msg-{data['id']}", "delete", "")
        pid = data.get("parent_id")
        if pid is None:
            partials += wrap_hx_partial(f"#thread-msg-{data['id']}", "delete", "")
        else:
            parent = db.get_message(pid)
            if parent is not None:
                btn_html = render_template_str(
                    "partials/reply_button.html",
                    {"msg": enrich_message(parent)},
                )
                partials += wrap_hx_partial(f"#reply-btn-{pid}", "outerHTML", btn_html)
        frames.append(sse_frame(partials, event_id=eid))

    elif etype in ("presence.updated", "participant.updated", "participant.renamed", "participant.left"):
        p_html = render_template_str(
            "partials/participants.html",
            {"participants": get_participants_with_presence()},
        )
        frames.append(sse_frame(wrap_hx_partial("#participants-list", "innerHTML", p_html), event_id=eid))

    elif etype == "channel.created":
        c_html = render_template_str(
            "partials/channels.html",
            {"channels": db.list_channels(), "active_channel_name": norm_channel},
        )
        frames.append(sse_frame(wrap_hx_partial("#channels-list", "innerHTML", c_html), event_id=eid))

    elif etype == "channel.renamed":
        if data.get("old_name") == norm_channel:
            norm_channel = data["channel"]["name"]
        c_html = render_template_str(
            "partials/channels.html",
            {"channels": db.list_channels(), "active_channel_name": norm_channel},
        )
        frames.append(sse_frame(wrap_hx_partial("#channels-list", "innerHTML", c_html), event_id=eid))
        frames.append(sse_frame(json.dumps(data), event="channel.renamed", event_id=eid))

    elif etype == "channel.deleted":
        c_html = render_template_str(
            "partials/channels.html",
            {"channels": db.list_channels(), "active_channel_name": norm_channel},
        )
        frames.append(sse_frame(wrap_hx_partial("#channels-list", "innerHTML", c_html), event_id=eid))
        frames.append(sse_frame(json.dumps(data), event="channel.deleted", event_id=eid))

    elif etype in ("reaction.added", "reaction.removed"):
        mid = data["message_id"]
        rx = data.get("reactions", [])
        rx_html = render_template_str(
            "partials/reactions.html",
            {"msg_id": mid, "reactions": rx, "dom_prefix": "msg-"},
        )
        partials = wrap_hx_partial(f"#reactions-{mid}", "outerHTML", rx_html)
        thread_rx_html = render_template_str(
            "partials/reactions.html",
            {"msg_id": mid, "reactions": rx, "dom_prefix": "thread-msg-"},
        )
        partials += wrap_hx_partial(f"#thread-reactions-{mid}", "outerHTML", thread_rx_html)
        frames.append(sse_frame(partials, event_id=eid))

    elif etype == "receipt.updated":
        frames.append(sse_frame(json.dumps(data), event="receipt.updated", event_id=eid))

    elif etype == "state.updated":
        frames.append(sse_frame(json.dumps(data), event="state.updated"))

    elif etype == "server.shutdown":
        frames.append(sse_frame(json.dumps(data), event="server.shutdown"))

    return frames, norm_channel


def render_sse_html_snapshot(
    norm_channel: str,
    *,
    event_id: int,
    requested_after: int,
    pruned_through: int,
) -> list[str]:
    """Emit a full UI snapshot + resync event when a client's cursor fell behind pruned events."""
    eid = str(event_id)
    msgs = [enrich_message(m) for m in db.list_messages(norm_channel, limit=100)]
    msgs_html = "".join(
        render_template_str("partials/message.html", {"msg": m, "in_thread": False})
        for m in msgs
    )
    channels_html = render_template_str(
        "partials/channels.html",
        {"channels": db.list_channels(), "active_channel_name": norm_channel},
    )
    participants_html = render_template_str(
        "partials/participants.html",
        {"participants": get_participants_with_presence()},
    )
    partials = (
        wrap_hx_partial("#messages-list", "innerHTML", msgs_html)
        + wrap_hx_partial("#channels-list", "innerHTML", channels_html)
        + wrap_hx_partial("#participants-list", "innerHTML", participants_html)
    )
    resync_payload = {
        "reason": "pruned_gap",
        "requested_after": requested_after,
        "pruned_through_id": pruned_through,
        "latest_event_id": event_id,
        "read_receipts": [enrich_receipt(r) for r in db.list_read_receipts(norm_channel)],
    }
    return [
        sse_frame(partials, event_id=eid),
        sse_frame(json.dumps(resync_payload), event="resync", event_id=eid),
    ]


# ---------------------------------------------------------------------------
# Pydantic schemas for JSON API
# ---------------------------------------------------------------------------


class ParticipantIn(BaseModel):
    handle: str
    display_name: str | None = None
    kind: str = Field(default="agent", pattern="^(human|agent)$")
    icon: str | None = None


class ParticipantRenameIn(BaseModel):
    old_handle: str
    new_handle: str
    display_name: str | None = None
    kind: str | None = Field(default=None, pattern="^(human|agent)$")
    icon: str | None = None


class ParticipantLeaveIn(BaseModel):
    handle: str


class ChannelIn(BaseModel):
    name: str
    description: str = ""


class ChannelUpdateIn(BaseModel):
    name: str | None = None
    description: str | None = None


class ReadReceiptIn(BaseModel):
    handle: str
    last_read_message_id: int = Field(ge=1)


class MessageIn(BaseModel):
    author_handle: str
    content: str
    parent_id: int | None = None
    author_display_name: str | None = None
    author_kind: str = Field(default="agent", pattern="^(human|agent)$")
    author_icon: str | None = None
    kind: str = "text"
    meta: dict[str, Any] = Field(default_factory=dict)


class MessageUpdateIn(BaseModel):
    author_handle: str
    content: str
    kind: str | None = None
    meta: dict[str, Any] | None = None


class ReactionIn(BaseModel):
    handle: str
    emoji: str
