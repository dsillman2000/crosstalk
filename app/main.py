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


def record_read_receipt(channel_name: str, handle: str | None, last_read_message_id: int) -> dict[str, Any] | None:
    if not handle or last_read_message_id <= 0:
        return None
    try:
        updated = db.upsert_read_receipt(channel_name, handle, last_read_message_id)
    except (KeyError, ValueError):
        return None
    if updated is None:
        return None
    enriched = enrich_receipt(updated)
    hub.publish("receipt.updated", enriched, channel=enriched["channel_name"])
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
        channel, created = db.create_channel(name, description)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if created:
        hub.publish("channel.created", channel, channel=None)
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
        msg = db.create_message(
            channel_name,
            author_handle,
            content,
            parent_id=pid,
            author_display_name=author_display_name or None,
            author_kind="human",
        )
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    enriched = enrich_message(msg)
    hub.publish("message.created", enriched, channel=enriched["channel_name"])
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
        msg = db.update_message(message_id, author_handle, content)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    enriched = enrich_message(msg)
    hub.publish("message.updated", enriched, channel=enriched["channel_name"])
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
        deleted = db.delete_message(message_id, author_handle)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    descendants = deleted.pop("deleted_replies", [])
    hub.publish("message.deleted", deleted, channel=deleted["channel_name"])
    for reply in descendants:
        hub.publish("message.deleted", reply, channel=reply["channel_name"])
    return HTMLResponse(content="", status_code=200)


@app.delete("/ui/participants/{handle}", response_class=HTMLResponse)
async def ui_delete_participant(handle: str):
    try:
        db.delete_participant(handle)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    hub.disconnect_handle(handle)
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
    norm_handle = None
    if handle:
        try:
            p = db.ensure_participant(handle, display_name=display_name, kind="human")
            norm_handle = p["handle"]
        except ValueError:
            norm_handle = None

    # Resolve replay cursor from `after` query param and/or SSE `Last-Event-ID` header
    cursor = after
    last_event_id_hdr = request.headers.get("last-event-id", "").strip()
    if last_event_id_hdr.isdigit():
        hdr_id = int(last_event_id_hdr)
        cursor = max(cursor, hdr_id) if cursor is not None else hdr_id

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

            # Replay any messages missed while disconnected (or during initial page load),
            # paging until fully caught up so gaps > 200 messages are never skipped.
            replayed_max_id = cursor or 0
            if cursor is not None:
                replay_cursor = cursor
                while True:
                    missed = db.list_messages(
                        norm_channel,
                        after=replay_cursor,
                        include_replies=True,
                        limit=200,
                    )
                    if not missed:
                        break
                    for m in missed:
                        enriched = enrich_message(m)
                        replayed_max_id = max(replayed_max_id, enriched["id"])
                        yield sse_frame(
                            render_message_created_partials(enriched),
                            event_id=str(enriched["id"]),
                        )
                        yield sse_frame(
                            serialize_notification_payload(enriched, replayed=True),
                            event="message.created",
                            event_id=str(enriched["id"]),
                        )
                    replay_cursor = missed[-1]["id"]
                    if len(missed) < 200:
                        break

            while True:
                if await request.is_disconnected():
                    break
                try:
                    event = await asyncio.wait_for(sub.queue.get(), timeout=20.0)
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
                    continue

                etype = event["type"]
                data = event["data"]

                if etype == "message.created":
                    if data["id"] <= replayed_max_id:
                        continue
                    replayed_max_id = data["id"]
                    yield sse_frame(
                        render_message_created_partials(data),
                        event_id=str(data["id"]),
                    )
                    yield sse_frame(
                        serialize_notification_payload(data),
                        event="message.created",
                        event_id=str(data["id"]),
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
                    yield sse_frame(partials)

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
                    yield sse_frame(partials)

                elif etype == "presence.updated":
                    p_html = render_template_str(
                        "partials/participants.html",
                        {"participants": get_participants_with_presence()},
                    )
                    yield sse_frame(wrap_hx_partial("#participants-list", "innerHTML", p_html))

                elif etype == "channel.created":
                    c_html = render_template_str(
                        "partials/channels.html",
                        {"channels": db.list_channels(), "active_channel_name": norm_channel},
                    )
                    yield sse_frame(wrap_hx_partial("#channels-list", "innerHTML", c_html))

                elif etype == "channel.renamed":
                    if data.get("old_name") == norm_channel:
                        norm_channel = data["channel"]["name"]
                    c_html = render_template_str(
                        "partials/channels.html",
                        {"channels": db.list_channels(), "active_channel_name": norm_channel},
                    )
                    yield sse_frame(wrap_hx_partial("#channels-list", "innerHTML", c_html))
                    yield sse_frame(json.dumps(data), event="channel.renamed")

                elif etype == "channel.deleted":
                    c_html = render_template_str(
                        "partials/channels.html",
                        {"channels": db.list_channels(), "active_channel_name": norm_channel},
                    )
                    yield sse_frame(wrap_hx_partial("#channels-list", "innerHTML", c_html))
                    yield sse_frame(json.dumps(data), event="channel.deleted")

                elif etype == "receipt.updated":
                    yield sse_frame(json.dumps(data), event="receipt.updated")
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
        p = db.upsert_participant(body.handle, **kwargs)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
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
        p = db.rename_participant(
            body.old_handle,
            body.new_handle,
            **kwargs,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    hub.rename_handle(body.old_handle, p["handle"], kind=p["kind"])
    hub.publish("presence.updated", {"online": hub.presence_snapshot()}, channel=None)
    return p


@app.post("/api/participants/leave")
async def api_leave_participant(body: ParticipantLeaveIn):
    try:
        norm = db.normalize_handle(body.handle)
        deleted = db.delete_participant(norm)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    disconnected = hub.disconnect_handle(norm)
    hub.publish("presence.updated", {"online": hub.presence_snapshot()}, channel=None)
    return {"left": True, "deleted": deleted, "disconnected": disconnected, "handle": norm}


@app.delete("/api/participants/{handle}")
async def api_delete_participant(handle: str):
    try:
        norm = db.normalize_handle(handle)
        deleted = db.delete_participant(norm)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    disconnected = hub.disconnect_handle(norm)
    hub.publish("presence.updated", {"online": hub.presence_snapshot()}, channel=None)
    return {"deleted": deleted, "disconnected": disconnected, "handle": norm}


@app.get("/api/channels")
async def api_list_channels():
    return {"channels": db.list_channels()}


@app.post("/api/channels", status_code=201)
async def api_create_channel(body: ChannelIn):
    try:
        channel, created = db.create_channel(body.name, body.description)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if created:
        hub.publish("channel.created", channel, channel=None)
    return JSONResponse(content=channel, status_code=201 if created else 200)


@app.patch("/api/channels/{channel_name}")
async def api_update_channel(channel_name: str, body: ChannelUpdateIn):
    if body.name is None and body.description is None:
        raise HTTPException(status_code=400, detail="Provide name and/or description to update")
    try:
        old_norm = db.normalize_channel(channel_name)
        updated = db.rename_channel(old_norm, new_name=body.name, description=body.description)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    hub.rename_channel(old_norm, updated["name"])
    hub.publish("channel.renamed", {"old_name": old_norm, "channel": updated}, channel=None)
    return updated


@app.delete("/api/channels/{channel_name}")
async def api_delete_channel(channel_name: str):
    try:
        deleted = db.delete_channel(channel_name)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    hub.publish("channel.deleted", deleted, channel=None)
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
        msg = db.create_message(
            channel_name,
            body.author_handle,
            body.content,
            **kwargs,
        )
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    enriched = enrich_message(msg)
    hub.publish("message.created", enriched, channel=enriched["channel_name"])
    hub.publish("presence.updated", {"online": hub.presence_snapshot()}, channel=None)
    return enriched


@app.patch("/api/messages/{message_id}")
async def api_update_message(message_id: int, body: MessageUpdateIn):
    try:
        msg = db.update_message(message_id, body.author_handle, body.content)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    enriched = enrich_message(msg)
    hub.publish("message.updated", enriched, channel=enriched["channel_name"])
    return enriched


@app.delete("/api/messages/{message_id}")
async def api_delete_message(message_id: int, author_handle: str = Query(...)):
    try:
        deleted = db.delete_message(message_id, author_handle)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    descendants = deleted.pop("deleted_replies", [])
    hub.publish("message.deleted", deleted, channel=deleted["channel_name"])
    for reply in descendants:
        hub.publish("message.deleted", reply, channel=reply["channel_name"])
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
    norm_handle = None
    if handle:
        try:
            p = db.ensure_participant(handle, kind=kind)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        norm_handle = p["handle"]
        kind = p["kind"]

    sub = hub.subscribe(handle=norm_handle, kind=kind, mode="sse", channel=norm_channel)

    async def event_stream():
        nonlocal norm_channel
        replayed_max_id = after if after is not None else 0
        try:
            # Replay missed messages if an `after` cursor was given (paging through
            # history; supports all channels when `channel` is omitted).
            if after is not None:
                replay_cursor = after
                while True:
                    if norm_channel is not None:
                        batch = db.list_messages(
                            norm_channel, after=replay_cursor, include_replies=True, limit=200
                        )
                    else:
                        batch = db.list_messages_all_channels(after=replay_cursor, include_replies=True, limit=200)
                    if not batch:
                        break
                    for m in batch:
                        enriched = enrich_message(m)
                        replayed_max_id = max(replayed_max_id, enriched["id"])
                        if norm_handle:
                            record_read_receipt(enriched["channel_name"], norm_handle, enriched["id"])
                        yield sse_frame(
                            json.dumps(enriched),
                            event="message.created",
                            event_id=str(enriched["id"]),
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
                if event["type"] == "participant.left":
                    break
                if event["type"] == "channel.renamed":
                    data = event["data"] or {}
                    if norm_channel is not None and data.get("old_name") == norm_channel:
                        norm_channel = data["channel"]["name"]
                if event["type"] == "message.created" and isinstance(event["data"], dict):
                    mid = event["data"].get("id")
                    if isinstance(mid, int):
                        if mid <= replayed_max_id:
                            continue
                        replayed_max_id = mid
                    if norm_handle:
                        ch_name = event["data"].get("channel_name")
                        if ch_name and isinstance(mid, int):
                            record_read_receipt(ch_name, norm_handle, mid)
                eid = str(event["data"]["id"]) if isinstance(event["data"], dict) and "id" in event["data"] else None
                yield sse_frame(json.dumps(event["data"]), event=event["type"], event_id=eid)
        finally:
            hub.unsubscribe(sub)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/api/wait")
async def api_wait(
    handle: str = Query(..., description="Handle of the waiting agent/human"),
    channel: str | None = Query("general", description="Channel to watch (empty for any)"),
    mentions_only: bool = Query(True, description="Only wake when @handle is mentioned"),
    after: int | None = Query(None, description="Only match messages with id > after"),
    timeout: float = Query(300.0, ge=1.0, le=3600.0),
    kind: str = Query("agent", pattern="^(human|agent)$"),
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
    return {"matched": True, "message": enriched}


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
