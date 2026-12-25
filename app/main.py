"""FastAPI application for Crosstalk (HTML + htmx 4 hx-sse + JSON Agent API)."""

from __future__ import annotations

import asyncio
import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, Form, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from app import db, icons
from app.hub import hub
from app.render import extract_mentions, render_markdown

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
LOGO_SVG_PATH = Path(__file__).resolve().parent / "static" / "crosstalk.svg"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
templates.env.globals["render_avatar"] = icons.render_avatar_html


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.init_db()
    yield


app = FastAPI(title="Crosstalk", version="0.1.0", lifespan=lifespan)

# ---------------------------------------------------------------------------
# Local trust boundary (threat model: no auth, localhost-only by default)
# ---------------------------------------------------------------------------

_LOCAL_HOSTNAMES = {"localhost", "127.0.0.1", "::1"}
_UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def _allowed_hostnames() -> set[str]:
    """Hostnames permitted in Host/Origin headers.

    Defaults to loopback names; extend via CROSSTALK_ALLOWED_HOSTS (comma-separated)
    or CROSSTALK_HOST when explicitly binding a LAN interface.
    """
    allowed = set(_LOCAL_HOSTNAMES)
    for env_name in ("CROSSTALK_HOST", "CROSSTALK_ALLOWED_HOSTS"):
        for raw in os.environ.get(env_name, "").split(","):
            item = raw.strip().lower()
            if item:
                allowed.add(item.strip("[]"))
    return allowed


def _header_hostname(host_header: str) -> str:
    value = (host_header or "").strip().lower()
    if not value:
        return ""
    if value.startswith("["):
        end = value.find("]")
        return value[1:end] if end != -1 else value
    return value.rsplit(":", 1)[0] if ":" in value else value


def _origin_hostname(origin: str) -> str | None:
    from urllib.parse import urlsplit

    try:
        parsed = urlsplit(origin)
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return None
    return parsed.hostname.lower()


@app.middleware("http")
async def local_trust_boundary(request: Request, call_next):
    """Reject DNS-rebinding hosts and cross-origin browser writes.

    Blocks non-allowlisted Host headers (DNS rebinding) and state-changing
    requests whose Origin/Sec-Fetch-Site indicates a cross-site page (CSRF),
    while allowing local tools (no Origin header) and same-origin browser use.
    """
    allowed = _allowed_hostnames()
    hostname = _header_hostname(request.headers.get("host", ""))
    if hostname and hostname not in allowed:
        return JSONResponse(status_code=400, content={"detail": f"Host not allowed: {hostname}"})

    if request.method in _UNSAFE_METHODS:
        origin = request.headers.get("origin")
        if origin is not None:
            origin_host = _origin_hostname(origin)
            if origin_host is None or origin_host not in allowed:
                return JSONResponse(status_code=403, content={"detail": "Cross-origin request blocked"})
        fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
        if fetch_site and fetch_site not in ("same-origin", "same-site", "none"):
            return JSONResponse(status_code=403, content={"detail": "Cross-site request blocked"})

    return await call_next(request)


# ---------------------------------------------------------------------------
# Helpers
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


class MessageUpdateIn(BaseModel):
    author_handle: str
    content: str


# ---------------------------------------------------------------------------
# HTML / htmx 4 UI routes
# ---------------------------------------------------------------------------


@app.get("/favicon.svg")
@app.get("/logo.svg")
async def brand_logo():
    if not LOGO_SVG_PATH.is_file():
        raise HTTPException(status_code=404, detail="crosstalk.svg not found")
    return FileResponse(LOGO_SVG_PATH, media_type="image/svg+xml")


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    return await channel_page(request, "general")


@app.get("/c/{channel_name}", response_class=HTMLResponse)
async def channel_page(request: Request, channel_name: str):
    try:
        channel = db.get_channel(channel_name)
    except ValueError:
        channel = None
    if channel is None:
        return RedirectResponse(url="/", status_code=302)

    channels = db.list_channels()
    messages = [enrich_message(m) for m in db.list_messages(channel["name"], limit=100)]
    latest_message_id = db.get_latest_message_id(channel["name"])
    latest_event_id = db.get_latest_event_id()
    read_receipts = [enrich_receipt(r) for r in db.list_read_receipts(channel["name"])]
    participants = get_participants_with_presence()

    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "active_channel": channel,
            "channels": channels,
            "messages": messages,
            "latest_message_id": latest_message_id,
            "latest_event_id": latest_event_id,
            "read_receipts": read_receipts,
            "participants": participants,
        },
    )


@app.get("/ui/channels/{channel_name}/threads/{parent_id}", response_class=HTMLResponse)
async def ui_thread_drawer(request: Request, channel_name: str, parent_id: int):
    try:
        norm_channel = db.normalize_channel(channel_name)
    except ValueError:
        raise HTTPException(status_code=404, detail="Thread parent not found")
    parent = db.get_message(parent_id)
    if parent is None or parent["channel_name"] != norm_channel or parent["parent_id"] is not None:
        raise HTTPException(status_code=404, detail="Thread parent not found")
    replies = [enrich_message(m) for m in db.list_messages(parent["channel_name"], parent_id=parent_id, limit=200)]
    return templates.TemplateResponse(
        request=request,
        name="partials/thread_drawer.html",
        context={
            "channel_name": parent["channel_name"],
            "parent": enrich_message(parent),
            "replies": replies,
        },
    )


@app.post("/ui/channels", response_class=HTMLResponse)
async def ui_create_channel(name: str = Form(...), description: str = Form("")):
    try:
        channel, created, ev = db.create_channel(name, description, return_event=True)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if created:
        publish_logged_event(ev, channel=None)
    return RedirectResponse(url=f"/c/{channel['name']}", status_code=303)


@app.post("/ui/messages", response_class=HTMLResponse)
async def ui_create_message(
    channel_name: str = Form(...),
    author_handle: str = Form(...),
    author_display_name: str = Form(""),
    content: str = Form(...),
    parent_id: str = Form(""),
):
    pid = int(parent_id) if parent_id.strip().isdigit() else None
    try:
        enriched, ev = db.create_message(
            channel_name,
            author_handle,
            content,
            parent_id=pid,
            author_display_name=author_display_name or None,
            author_kind="human",
            return_event=True,
        )
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    publish_logged_event(ev, channel=enriched["channel_name"])
    hub.publish(
        "state.updated",
        {"channel": enriched["channel_name"], "reason": "message.created"},
        channel=None,
    )
    # SSE delivers the message to all connected tabs (including sender), so return empty 204
    return HTMLResponse(content="", status_code=204)


@app.get("/ui/messages/{message_id}/edit", response_class=HTMLResponse)
async def ui_edit_message_form(
    request: Request,
    message_id: int,
    dom_prefix: str = Query("msg-"),
):
    msg = db.get_message(message_id)
    if msg is None:
        raise HTTPException(status_code=404, detail="Message not found")
    return templates.TemplateResponse(
        request=request,
        name="partials/message_edit.html",
        context={"msg": enrich_message(msg), "dom_prefix": normalize_dom_prefix(dom_prefix)},
    )


@app.get("/ui/messages/{message_id}/view", response_class=HTMLResponse)
async def ui_view_message(
    request: Request,
    message_id: int,
    dom_prefix: str = Query("msg-"),
):
    msg = db.get_message(message_id)
    if msg is None:
        raise HTTPException(status_code=404, detail="Message not found")
    return templates.TemplateResponse(
        request=request,
        name="partials/message.html",
        context={
            "msg": enrich_message(msg),
            "in_thread": msg["parent_id"] is not None,
            "dom_prefix": normalize_dom_prefix(dom_prefix),
        },
    )


@app.patch("/ui/messages/{message_id}", response_class=HTMLResponse)
async def ui_update_message(
    message_id: int,
    author_handle: str = Form(...),
    content: str = Form(...),
    dom_prefix: str = Query("msg-"),
):
    try:
        enriched, ev = db.update_message(message_id, author_handle, content, return_event=True)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    publish_logged_event(ev, channel=enriched["channel_name"])
    return HTMLResponse(
        content=render_template_str(
            "partials/message.html",
            {
                "msg": enriched,
                "in_thread": enriched["parent_id"] is not None,
                "dom_prefix": normalize_dom_prefix(dom_prefix),
            },
        )
    )


@app.delete("/ui/messages/{message_id}", response_class=HTMLResponse)
async def ui_delete_message(message_id: int, author_handle: str = Query(...)):
    try:
        deleted, events = db.delete_message(message_id, author_handle, return_events=True)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    for ev in events:
        publish_logged_event(ev, channel=ev["payload"]["channel_name"])
    hub.publish(
        "state.updated",
        {"channel": deleted["channel_name"], "reason": "message.deleted"},
        channel=None,
    )
    return HTMLResponse(content="", status_code=200)


@app.delete("/ui/participants/{handle}", response_class=HTMLResponse)
async def ui_delete_participant(handle: str):
    try:
        _, ev = db.delete_participant(handle, return_event=True)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    hub.disconnect_handle(handle)
    publish_logged_event(ev, channel=None)
    hub.publish("presence.updated", {"online": hub.presence_snapshot()}, channel=None)
    return HTMLResponse(content="", status_code=200)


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


def resolve_sse_cursor(request: Request, after: int | None) -> int | None:
    cursor = after
    last_event_id_hdr = request.headers.get("last-event-id", "").strip()
    if last_event_id_hdr.isdigit():
        hdr_id = int(last_event_id_hdr)
        cursor = max(cursor, hdr_id) if cursor is not None else hdr_id
    return cursor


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
            # Keep the thread drawer's root copy (distinct DOM id) in sync.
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

    elif etype == "receipt.updated":
        frames.append(sse_frame(json.dumps(data), event="receipt.updated", event_id=eid))

    elif etype == "state.updated":
        frames.append(sse_frame(json.dumps(data), event="state.updated"))

    return frames, norm_channel


def render_sse_html_snapshot(norm_channel: str, *, event_id: int, requested_after: int, pruned_through: int) -> list[str]:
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


@app.get("/sse/html")
async def sse_html(
    request: Request,
    channel: str = Query("general"),
    handle: str | None = Query(None),
    display_name: str | None = Query(None),
    after: int | None = Query(None),
):
    try:
        norm_channel = db.normalize_channel(channel)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    ch_row = db.get_channel(norm_channel)
    channel_id = int(ch_row["id"]) if ch_row is not None else None
    norm_handle = None
    if handle:
        try:
            p = db.ensure_participant(handle, display_name=display_name, kind="human")
            norm_handle = p["handle"]
        except ValueError:
            norm_handle = None

    cursor = resolve_sse_cursor(request, after)

    # Subscribe BEFORE replaying so live events arriving during replay are buffered (gap-free).
    sub = hub.subscribe(handle=norm_handle, kind="human", mode="ui", channel=norm_channel)

    async def event_stream():
        nonlocal norm_channel
        try:
            # Push initial presence snapshot immediately upon connecting
            initial_presence = render_template_str(
                "partials/participants.html",
                {"participants": get_participants_with_presence()},
            )
            yield sse_frame(wrap_hx_partial("#participants-list", "innerHTML", initial_presence))

            # Replay all logged events > cursor (no cap) or emit fresh snapshot on pruned gap.
            replayed_max_id = cursor or 0
            if cursor is not None:
                _, max_ev_id, pruned_through = db.get_event_log_bounds()
                if pruned_through > 0 and cursor < pruned_through:
                    replayed_max_id = max(replayed_max_id, max_ev_id)
                    for frame in render_sse_html_snapshot(
                        norm_channel,
                        event_id=max_ev_id,
                        requested_after=cursor,
                        pruned_through=pruned_through,
                    ):
                        yield frame
                else:
                    replay_cursor = cursor
                    while True:
                        batch = db.list_events(
                            after=replay_cursor,
                            channel_id=channel_id,
                            include_channel_lifecycle=True,
                            limit=200,
                        )
                        if not batch:
                            break
                        for ev in batch:
                            replayed_max_id = max(replayed_max_id, ev["id"])
                            frames, norm_channel = render_sse_html_event(
                                ev["kind"],
                                ev["payload"],
                                norm_channel=norm_channel,
                                event_id=ev["id"],
                                replayed=True,
                            )
                            for frame in frames:
                                yield frame
                        replay_cursor = batch[-1]["id"]
                        if len(batch) < 200:
                            break

            while True:
                if await request.is_disconnected():
                    break
                try:
                    event = await asyncio.wait_for(sub.queue.get(), timeout=20.0)
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
                    continue

                ev_id = event.get("id")
                if ev_id is not None:
                    if ev_id <= replayed_max_id:
                        continue
                    replayed_max_id = ev_id

                frames, norm_channel = render_sse_html_event(
                    event["type"],
                    event["data"],
                    norm_channel=norm_channel,
                    event_id=ev_id,
                    replayed=False,
                )
                for frame in frames:
                    yield frame
        finally:
            hub.unsubscribe(sub)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ---------------------------------------------------------------------------
# JSON / Agent API routes
# ---------------------------------------------------------------------------


@app.get("/api/health")
async def api_health():
    return {"status": "ok", "online_count": len(hub.presence_snapshot())}


@app.get("/api/icons")
async def api_list_icons():
    return {"icons": icons.list_icon_slugs()}


@app.get("/api/participants")
async def api_list_participants():
    return {"participants": get_participants_with_presence()}


@app.post("/api/participants", status_code=201)
async def api_upsert_participant(body: ParticipantIn):
    kwargs: dict[str, Any] = {"display_name": body.display_name, "kind": body.kind}
    if "icon" in body.model_fields_set:
        kwargs["icon"] = body.icon
    try:
        p, ev = db.upsert_participant(body.handle, **kwargs, return_event=True)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    publish_logged_event(ev, channel=None)
    hub.publish("presence.updated", {"online": hub.presence_snapshot()}, channel=None)
    return p


@app.post("/api/participants/rename")
async def api_rename_participant(body: ParticipantRenameIn):
    kwargs: dict[str, Any] = {
        "display_name": body.display_name,
        "kind": body.kind,
    }
    if "icon" in body.model_fields_set:
        kwargs["icon"] = body.icon
    try:
        p, ev = db.rename_participant(
            body.old_handle,
            body.new_handle,
            **kwargs,
            return_event=True,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    hub.rename_handle(body.old_handle, p["handle"], kind=p["kind"])
    publish_logged_event(ev, channel=None)
    hub.publish("presence.updated", {"online": hub.presence_snapshot()}, channel=None)
    return p


@app.post("/api/participants/leave")
async def api_leave_participant(body: ParticipantLeaveIn):
    try:
        norm = db.normalize_handle(body.handle)
        deleted, ev = db.delete_participant(norm, return_event=True)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    disconnected = hub.disconnect_handle(norm)
    publish_logged_event(ev, channel=None)
    hub.publish("presence.updated", {"online": hub.presence_snapshot()}, channel=None)
    return {"left": True, "deleted": deleted, "disconnected": disconnected, "handle": norm}


@app.delete("/api/participants/{handle}")
async def api_delete_participant(handle: str):
    try:
        norm = db.normalize_handle(handle)
        deleted, ev = db.delete_participant(norm, return_event=True)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    disconnected = hub.disconnect_handle(norm)
    publish_logged_event(ev, channel=None)
    hub.publish("presence.updated", {"online": hub.presence_snapshot()}, channel=None)
    return {"deleted": deleted, "disconnected": disconnected, "handle": norm}


@app.get("/api/channels")
async def api_list_channels():
    return {"channels": db.list_channels()}


@app.post("/api/channels", status_code=201)
async def api_create_channel(body: ChannelIn):
    try:
        channel, created, ev = db.create_channel(body.name, body.description, return_event=True)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if created:
        publish_logged_event(ev, channel=None)
    return JSONResponse(content=channel, status_code=201 if created else 200)


@app.patch("/api/channels/{channel_name}")
async def api_update_channel(channel_name: str, body: ChannelUpdateIn):
    if body.name is None and body.description is None:
        raise HTTPException(status_code=400, detail="Provide name and/or description to update")
    try:
        old_norm = db.normalize_channel(channel_name)
        updated, ev = db.rename_channel(
            old_norm, new_name=body.name, description=body.description, return_event=True
        )
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    hub.rename_channel(old_norm, updated["name"])
    publish_logged_event(ev, channel=None)
    return updated


@app.delete("/api/channels/{channel_name}")
async def api_delete_channel(channel_name: str):
    try:
        deleted, ev = db.delete_channel(channel_name, return_event=True)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    publish_logged_event(ev, channel=None)
    return {"deleted": True, "name": deleted["name"]}


@app.get("/api/channels/{channel_name}/read")
async def api_list_read_receipts(channel_name: str):
    ch = resolve_channel(channel_name)
    receipts = [enrich_receipt(r) for r in db.list_read_receipts(ch["name"])]
    return {"channel": ch["name"], "receipts": receipts}


@app.post("/api/channels/{channel_name}/read")
async def api_mark_channel_read(channel_name: str, body: ReadReceiptIn):
    ch = resolve_channel(channel_name)
    try:
        norm_handle = db.normalize_handle(body.handle)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    updated = record_read_receipt(ch["name"], norm_handle, body.last_read_message_id)
    if updated is not None:
        return {"updated": True, "receipt": updated}
    # Return current receipt if cursor did not advance
    existing = next((r for r in db.list_read_receipts(ch["name"]) if r["handle"] == norm_handle), None)
    return {"updated": False, "receipt": enrich_receipt(existing) if existing else None}


@app.get("/api/channels/{channel_name}/messages")
async def api_list_messages(
    channel_name: str,
    after: int | None = Query(None),
    parent_id: int | None = Query(None),
    include_replies: bool = Query(False),
    limit: int = Query(100, ge=1, le=500),
):
    ch = resolve_channel(channel_name)
    msgs = [
        enrich_message(m)
        for m in db.list_messages(
            ch["name"],
            after=after,
            parent_id=parent_id,
            include_replies=include_replies,
            limit=limit,
        )
    ]
    return {"channel": ch["name"], "messages": msgs}


@app.post("/api/channels/{channel_name}/messages", status_code=201)
async def api_create_message(channel_name: str, body: MessageIn):
    kwargs: dict[str, Any] = {
        "parent_id": body.parent_id,
        "author_display_name": body.author_display_name,
        "author_kind": body.author_kind,
    }
    if "author_icon" in body.model_fields_set:
        kwargs["author_icon"] = body.author_icon
    try:
        enriched, ev = db.create_message(
            channel_name,
            body.author_handle,
            body.content,
            **kwargs,
            return_event=True,
        )
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    publish_logged_event(ev, channel=enriched["channel_name"])
    hub.publish(
        "state.updated",
        {"channel": enriched["channel_name"], "reason": "message.created"},
        channel=None,
    )
    hub.publish("presence.updated", {"online": hub.presence_snapshot()}, channel=None)
    return enriched


@app.patch("/api/messages/{message_id}")
async def api_update_message(message_id: int, body: MessageUpdateIn):
    try:
        enriched, ev = db.update_message(message_id, body.author_handle, body.content, return_event=True)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    publish_logged_event(ev, channel=enriched["channel_name"])
    return enriched


@app.delete("/api/messages/{message_id}")
async def api_delete_message(message_id: int, author_handle: str = Query(...)):
    try:
        deleted, events = db.delete_message(message_id, author_handle, return_events=True)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    for ev in events:
        publish_logged_event(ev, channel=ev["payload"]["channel_name"])
    hub.publish(
        "state.updated",
        {"channel": deleted["channel_name"], "reason": "message.deleted"},
        channel=None,
    )
    return {"deleted": True, "id": deleted["id"]}


@app.get("/api/events")
async def api_events(
    request: Request,
    channel: str | None = Query(None),
    handle: str | None = Query(None),
    kind: str = Query("agent", pattern="^(human|agent)$"),
    after: int | None = Query(None),
):
    try:
        norm_channel = db.normalize_channel(channel) if channel else None
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    ch_row = db.get_channel(norm_channel) if norm_channel is not None else None
    channel_id = int(ch_row["id"]) if ch_row is not None else None

    norm_handle = None
    if handle:
        try:
            p = db.ensure_participant(handle, kind=kind)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        norm_handle = p["handle"]
        kind = p["kind"]

    cursor = resolve_sse_cursor(request, after)

    # Subscribe BEFORE replaying so live events arriving during replay are buffered (gap-free).
    sub = hub.subscribe(handle=norm_handle, kind=kind, mode="sse", channel=norm_channel)

    async def event_stream():
        nonlocal norm_channel
        replayed_max_id = cursor if cursor is not None else 0
        try:
            # Replay all logged events > cursor (no cap) or emit `resync` on a pruned gap.
            if cursor is not None:
                _, max_ev_id, pruned_through = db.get_event_log_bounds()
                if pruned_through > 0 and cursor < pruned_through:
                    replayed_max_id = max(replayed_max_id, max_ev_id)
                    yield sse_frame(
                        json.dumps(
                            {
                                "reason": "pruned_gap",
                                "requested_after": cursor,
                                "pruned_through_id": pruned_through,
                                "latest_event_id": max_ev_id,
                            }
                        ),
                        event="resync",
                        event_id=str(max_ev_id),
                    )
                else:
                    replay_cursor = cursor
                    while True:
                        batch = db.list_events(
                            after=replay_cursor,
                            channel_id=channel_id,
                            include_channel_lifecycle=True,
                            limit=200,
                        )
                        if not batch:
                            break
                        for ev in batch:
                            replayed_max_id = max(replayed_max_id, ev["id"])
                            ekind = ev["kind"]
                            epayload = ev["payload"]
                            if ekind == "channel.renamed" and norm_channel is not None and epayload.get("old_name") == norm_channel:
                                norm_channel = epayload["channel"]["name"]
                            if ekind == "message.created" and norm_handle and isinstance(epayload, dict):
                                ch_name = epayload.get("channel_name")
                                mid = epayload.get("id")
                                if ch_name and isinstance(mid, int):
                                    record_read_receipt(ch_name, norm_handle, mid)
                            yield sse_frame(
                                json.dumps(epayload),
                                event=ekind,
                                event_id=str(ev["id"]),
                            )
                        replay_cursor = batch[-1]["id"]
                        if len(batch) < 200:
                            break

            while True:
                if await request.is_disconnected():
                    break
                try:
                    event = await asyncio.wait_for(sub.queue.get(), timeout=20.0)
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
                    continue
                if event["type"] == "participant.left" and event.get("id") is None:
                    # Internal disconnect signal from hub.disconnect_handle
                    break
                ev_id = event.get("id")
                if ev_id is not None:
                    if ev_id <= replayed_max_id:
                        continue
                    replayed_max_id = ev_id
                if event["type"] == "channel.renamed":
                    data = event["data"] or {}
                    if norm_channel is not None and data.get("old_name") == norm_channel:
                        norm_channel = data["channel"]["name"]
                if event["type"] == "message.created" and norm_handle and isinstance(event["data"], dict):
                    ch_name = event["data"].get("channel_name")
                    mid = event["data"].get("id")
                    if ch_name and isinstance(mid, int):
                        record_read_receipt(ch_name, norm_handle, mid)
                eid = str(ev_id) if ev_id is not None else None
                yield sse_frame(json.dumps(event["data"]), event=event["type"], event_id=eid)
        finally:
            hub.unsubscribe(sub)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/api/state")
async def api_unread_state(
    handle: str = Query(..., description="Handle to compute unread and mention counts for"),
    include_replies: bool = Query(False, description="Include thread replies in unread_count"),
):
    try:
        return db.get_unread_state(handle, include_replies=include_replies)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/inbox")
async def api_inbox(
    handle: str = Query(..., description="Handle whose mentions & thread replies to fetch"),
    after: int | None = Query(None, description="Only return items with message id > after"),
    channel: str | None = Query(None, description="Optional channel filter"),
    limit: int = Query(50, ge=1, le=200),
    cursor: int | None = Query(None, description="Pagination cursor (returns items with message id > cursor)"),
):
    try:
        return db.list_inbox(
            handle,
            channel_name=channel or None,
            after=after,
            cursor=cursor,
            limit=limit,
        )
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/wait")
async def api_wait(
    handle: str = Query(..., description="Handle of the waiting agent/human"),
    channel: str | None = Query("general", description="Channel to watch (empty for any)"),
    mentions_only: bool = Query(True, description="Only wake when @handle is mentioned"),
    after: int | None = Query(None, description="Only match messages with id > after"),
    timeout: float = Query(300.0, ge=1.0, le=3600.0),
    kind: str = Query("agent", pattern="^(human|agent)$"),
    context: int = Query(0, ge=0, le=10, description="Number of surrounding messages (0-10) to include on match"),
):
    try:
        msg = await hub.wait_for_message(
            handle=handle,
            channel=channel or None,
            mentions_only=mentions_only,
            after=after,
            timeout=timeout,
            kind=kind,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    if msg is None:
        return {"matched": False, "message": None}
    enriched = enrich_message(msg)
    record_read_receipt(enriched["channel_name"], handle, enriched["id"])
    response: dict[str, Any] = {"matched": True, "message": enriched}
    if context > 0:
        response["context"] = db.get_message_context(
            enriched["id"],
            window=context,
            fallback_channel_name=enriched["channel_name"],
            fallback_parent_id=enriched.get("parent_id"),
        )
    return response


def run() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="Run the Crosstalk server")
    parser.add_argument("--host", default=os.environ.get("CROSSTALK_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("CROSSTALK_PORT", "8000")))
    parser.add_argument("--db", default=os.environ.get("CROSSTALK_DB"))
    parser.add_argument("--reload", action="store_true")
    args = parser.parse_args()

    if args.db:
        os.environ["CROSSTALK_DB"] = args.db
    if args.host:
        os.environ["CROSSTALK_HOST"] = args.host
    uvicorn.run("app.main:app", host=args.host, port=args.port, reload=args.reload)


if __name__ == "__main__":
    run()
