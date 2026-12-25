"""HTML / htmx UI routes for Crosstalk."""

from __future__ import annotations

from fastapi import APIRouter, Form, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse

from app import db
from app.deps import (
    LOGO_SVG_PATH,
    enrich_message,
    enrich_receipt,
    get_participants_with_presence,
    normalize_dom_prefix,
    publish_logged_event,
    render_template_str,
    run_db,
    templates,
)
from app.hub import hub

router = APIRouter()


@router.get("/favicon.svg")
@router.get("/logo.svg")
async def brand_logo():
    if not LOGO_SVG_PATH.is_file():
        raise HTTPException(status_code=404, detail="crosstalk.svg not found")
    return FileResponse(LOGO_SVG_PATH, media_type="image/svg+xml")


@router.get("/", response_class=HTMLResponse)
async def index(request: Request):
    return await channel_page(request, "general")


def _load_channel_page_data(channel_name: str):
    try:
        channel = db.get_channel(channel_name)
    except ValueError:
        channel = None
    if channel is None:
        return None
    return {
        "active_channel": channel,
        "channels": db.list_channels(),
        "messages": [enrich_message(m) for m in db.list_messages(channel["name"], limit=100)],
        "latest_message_id": db.get_latest_message_id(channel["name"]),
        "latest_event_id": db.get_latest_event_id(),
        "read_receipts": [enrich_receipt(r) for r in db.list_read_receipts(channel["name"])],
        "participants": get_participants_with_presence(),
    }


@router.get("/c/{channel_name}", response_class=HTMLResponse)
async def channel_page(request: Request, channel_name: str):
    ctx = await run_db(_load_channel_page_data, channel_name)
    if ctx is None:
        return RedirectResponse(url="/", status_code=302)
    return templates.TemplateResponse(request=request, name="index.html", context=ctx)


@router.get("/ui/channels/{channel_name}/threads/{parent_id}", response_class=HTMLResponse)
async def ui_thread_drawer(request: Request, channel_name: str, parent_id: int):
    try:
        norm_channel = db.normalize_channel(channel_name)
    except ValueError:
        raise HTTPException(status_code=404, detail="Thread parent not found")
    parent = await run_db(db.get_message, parent_id)
    if parent is None or parent["channel_name"] != norm_channel or parent["parent_id"] is not None:
        raise HTTPException(status_code=404, detail="Thread parent not found")
    raw_replies = await run_db(db.list_messages, parent["channel_name"], parent_id=parent_id, limit=200)
    replies = [enrich_message(m) for m in raw_replies]
    return templates.TemplateResponse(
        request=request,
        name="partials/thread_drawer.html",
        context={
            "channel_name": parent["channel_name"],
            "parent": enrich_message(parent),
            "replies": replies,
        },
    )


@router.post("/ui/channels", response_class=HTMLResponse)
async def ui_create_channel(name: str = Form(...), description: str = Form("")):
    try:
        channel, created, ev = await run_db(db.create_channel, name, description, return_event=True)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if created:
        publish_logged_event(ev, channel=None)
    return RedirectResponse(url=f"/c/{channel['name']}", status_code=303)


@router.post("/ui/messages", response_class=HTMLResponse)
async def ui_create_message(
    channel_name: str = Form(...),
    author_handle: str = Form(...),
    author_display_name: str = Form(""),
    content: str = Form(...),
    parent_id: str = Form(""),
):
    pid = int(parent_id) if parent_id.strip().isdigit() else None
    try:
        enriched, ev = await run_db(
            db.create_message,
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
    return HTMLResponse(content="", status_code=204)


@router.get("/ui/messages/{message_id}/edit", response_class=HTMLResponse)
async def ui_edit_message_form(
    request: Request,
    message_id: int,
    dom_prefix: str = Query("msg-"),
):
    msg = await run_db(db.get_message, message_id)
    if msg is None:
        raise HTTPException(status_code=404, detail="Message not found")
    return templates.TemplateResponse(
        request=request,
        name="partials/message_edit.html",
        context={"msg": enrich_message(msg), "dom_prefix": normalize_dom_prefix(dom_prefix)},
    )


@router.get("/ui/messages/{message_id}/view", response_class=HTMLResponse)
async def ui_view_message(
    request: Request,
    message_id: int,
    dom_prefix: str = Query("msg-"),
):
    msg = await run_db(db.get_message, message_id)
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


@router.patch("/ui/messages/{message_id}", response_class=HTMLResponse)
async def ui_update_message(
    message_id: int,
    author_handle: str = Form(...),
    content: str = Form(...),
    dom_prefix: str = Query("msg-"),
):
    try:
        enriched, ev = await run_db(db.update_message, message_id, author_handle, content, return_event=True)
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


@router.delete("/ui/messages/{message_id}", response_class=HTMLResponse)
async def ui_delete_message(message_id: int, author_handle: str = Query(...)):
    try:
        deleted, events = await run_db(db.delete_message, message_id, author_handle, return_events=True)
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


@router.post("/ui/messages/{message_id}/reactions/toggle", response_class=HTMLResponse)
async def ui_toggle_reaction(
    message_id: int,
    handle: str = Form(...),
    emoji: str = Form(...),
    dom_prefix: str = Query("msg-"),
):
    try:
        result, ev = await run_db(db.toggle_reaction, message_id, handle, emoji, return_event=True)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    publish_logged_event(ev, channel=result["channel_name"])
    return HTMLResponse(
        content=render_template_str(
            "partials/reactions.html",
            {
                "msg_id": message_id,
                "reactions": result["reactions"],
                "dom_prefix": normalize_dom_prefix(dom_prefix),
            },
        )
    )


@router.delete("/ui/participants/{handle}", response_class=HTMLResponse)
async def ui_delete_participant(handle: str):
    try:
        _, ev = await run_db(db.delete_participant, handle, return_event=True)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    hub.disconnect_handle(handle)
    publish_logged_event(ev, channel=None)
    hub.publish("presence.updated", {"online": hub.presence_snapshot()}, channel=None)
    return HTMLResponse(content="", status_code=200)
