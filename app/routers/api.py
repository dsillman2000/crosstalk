"""JSON Agent & Client REST API routes for Crosstalk."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import JSONResponse, StreamingResponse

from app import db, export, icons
from app.deps import (
    ChannelIn,
    ChannelUpdateIn,
    MessageIn,
    MessageUpdateIn,
    ParticipantIn,
    ParticipantLeaveIn,
    ParticipantRenameIn,
    ReactionIn,
    ReadReceiptIn,
    enrich_message,
    enrich_receipt,
    get_participants_with_presence,
    publish_logged_event,
    record_read_receipt,
    resolve_channel,
    run_db,
)
from app.hub import hub

router = APIRouter()


@router.get("/api/health")
async def api_health():
    return {"status": "ok", "online_count": len(hub.presence_snapshot())}


@router.get("/api/icons")
async def api_list_icons():
    return {"icons": icons.list_icon_slugs()}


@router.get("/api/participants")
async def api_list_participants():
    participants = await run_db(get_participants_with_presence)
    return {"participants": participants}


@router.post("/api/participants", status_code=201)
async def api_upsert_participant(body: ParticipantIn):
    kwargs: dict[str, Any] = {"display_name": body.display_name, "kind": body.kind}
    if "icon" in body.model_fields_set:
        kwargs["icon"] = body.icon
    try:
        requested = db.normalize_handle(body.handle)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    online_handles = set(hub.presence_snapshot())
    try:
        if requested in online_handles:
            # Another agent is already live under this handle — allocate a
            # distinct suffixed handle so simultaneous agents never collide.
            p, ev = await run_db(
                db.register_unique_participant,
                requested,
                blocked_handles=online_handles,
                **kwargs,
                return_event=True,
            )
        else:
            p, ev = await run_db(db.upsert_participant, body.handle, **kwargs, return_event=True)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    publish_logged_event(ev, channel=None)
    hub.publish("presence.updated", {"online": hub.presence_snapshot()}, channel=None)
    return p


@router.post("/api/participants/rename")
async def api_rename_participant(body: ParticipantRenameIn):
    kwargs: dict[str, Any] = {
        "display_name": body.display_name,
        "kind": body.kind,
    }
    if "icon" in body.model_fields_set:
        kwargs["icon"] = body.icon
    try:
        p, ev = await run_db(
            db.rename_participant,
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


@router.post("/api/participants/leave")
async def api_leave_participant(body: ParticipantLeaveIn):
    try:
        norm = db.normalize_handle(body.handle)
        deleted, ev = await run_db(
            db.delete_participant,
            norm,
            action="participant.leave",
            actor_handle=norm,
            return_event=True,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    disconnected = hub.disconnect_handle(norm)
    publish_logged_event(ev, channel=None)
    hub.publish("presence.updated", {"online": hub.presence_snapshot()}, channel=None)
    return {"left": True, "deleted": deleted, "disconnected": disconnected, "handle": norm}


@router.delete("/api/participants/{handle}")
async def api_delete_participant(handle: str):
    try:
        norm = db.normalize_handle(handle)
        deleted, ev = await run_db(
            db.delete_participant,
            norm,
            action="participant.remove",
            return_event=True,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    disconnected = hub.disconnect_handle(norm)
    publish_logged_event(ev, channel=None)
    hub.publish("presence.updated", {"online": hub.presence_snapshot()}, channel=None)
    return {"deleted": deleted, "disconnected": disconnected, "handle": norm}


@router.get("/api/channels")
async def api_list_channels():
    channels = await run_db(db.list_channels)
    return {"channels": channels}


@router.post("/api/channels", status_code=201)
async def api_create_channel(body: ChannelIn):
    try:
        channel, created, ev = await run_db(db.create_channel, body.name, body.description, return_event=True)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if created:
        publish_logged_event(ev, channel=None)
    return JSONResponse(content=channel, status_code=201 if created else 200)


@router.patch("/api/channels/{channel_name}")
async def api_update_channel(channel_name: str, body: ChannelUpdateIn):
    if body.name is None and body.description is None:
        raise HTTPException(status_code=400, detail="Provide name and/or description to update")
    try:
        old_norm = db.normalize_channel(channel_name)
        updated, ev = await run_db(
            db.rename_channel,
            old_norm,
            new_name=body.name,
            description=body.description,
            return_event=True,
        )
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    hub.rename_channel(old_norm, updated["name"])
    publish_logged_event(ev, channel=None)
    return updated


@router.delete("/api/channels/{channel_name}")
async def api_delete_channel(channel_name: str):
    try:
        deleted, ev = await run_db(db.delete_channel, channel_name, return_event=True)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    publish_logged_event(ev, channel=None)
    return {"deleted": True, "name": deleted["name"]}


@router.get("/api/channels/{channel_name}/read")
async def api_list_read_receipts(channel_name: str):
    ch = await run_db(resolve_channel, channel_name)
    raw = await run_db(db.list_read_receipts, ch["name"])
    receipts = [enrich_receipt(r) for r in raw]
    return {"channel": ch["name"], "receipts": receipts}


@router.post("/api/channels/{channel_name}/read")
async def api_mark_channel_read(channel_name: str, body: ReadReceiptIn):
    ch = await run_db(resolve_channel, channel_name)
    try:
        norm_handle = db.normalize_handle(body.handle)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    updated = await run_db(record_read_receipt, ch["name"], norm_handle, body.last_read_message_id)
    if updated is not None:
        return {"updated": True, "receipt": updated}
    all_receipts = await run_db(db.list_read_receipts, ch["name"])
    existing = next((r for r in all_receipts if r["handle"] == norm_handle), None)
    return {"updated": False, "receipt": enrich_receipt(existing) if existing else None}


@router.get("/api/channels/{channel_name}/messages")
async def api_list_messages(
    channel_name: str,
    after: int | None = Query(None),
    parent_id: int | None = Query(None),
    include_replies: bool = Query(False),
    limit: int = Query(100, ge=1, le=500),
):
    ch = await run_db(resolve_channel, channel_name)
    raw = await run_db(
        db.list_messages,
        ch["name"],
        after=after,
        parent_id=parent_id,
        include_replies=include_replies,
        limit=limit,
    )
    msgs = [enrich_message(m) for m in raw]
    return {"channel": ch["name"], "messages": msgs}


@router.post("/api/channels/{channel_name}/messages", status_code=201)
async def api_create_message(channel_name: str, body: MessageIn):
    kwargs: dict[str, Any] = {
        "parent_id": body.parent_id,
        "author_display_name": body.author_display_name,
        "author_kind": body.author_kind,
        "kind": body.kind,
        "meta": body.meta,
    }
    if "author_icon" in body.model_fields_set:
        kwargs["author_icon"] = body.author_icon
    try:
        enriched, ev = await run_db(
            db.create_message,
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


@router.patch("/api/messages/{message_id}")
async def api_update_message(message_id: int, body: MessageUpdateIn):
    kwargs: dict[str, Any] = {}
    if "kind" in body.model_fields_set:
        kwargs["kind"] = body.kind
    if "meta" in body.model_fields_set:
        kwargs["meta"] = body.meta
    try:
        enriched, ev = await run_db(
            db.update_message,
            message_id,
            body.author_handle,
            body.content,
            **kwargs,
            return_event=True,
        )
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    publish_logged_event(ev, channel=enriched["channel_name"])
    return enriched


@router.post("/api/messages/{message_id}/reactions")
async def api_add_reaction(message_id: int, body: ReactionIn):
    try:
        result, ev = await run_db(db.add_reaction, message_id, body.handle, body.emoji, return_event=True)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    publish_logged_event(ev, channel=result["channel_name"])
    return result


@router.delete("/api/messages/{message_id}/reactions/{emoji}")
async def api_remove_reaction(message_id: int, emoji: str, handle: str = Query(...)):
    try:
        result, ev = await run_db(db.remove_reaction, message_id, handle, emoji, return_event=True)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    publish_logged_event(ev, channel=result["channel_name"])
    return result


@router.delete("/api/messages/{message_id}")
async def api_delete_message(message_id: int, author_handle: str = Query(...)):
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
    return {"deleted": True, "id": deleted["id"]}


@router.get("/api/state")
async def api_unread_state(
    handle: str = Query(..., description="Handle to compute unread and mention counts for"),
    include_replies: bool = Query(False, description="Include thread replies in unread_count"),
):
    try:
        return await run_db(db.get_unread_state, handle, include_replies=include_replies)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/api/audit")
async def api_audit_log(
    after: int | None = Query(None, description="Pagination cursor (returns entries with id < after)"),
    limit: int = Query(50, ge=1, le=200),
    action: str | None = Query(None, description="Filter by action (e.g. message.edit, channel.create)"),
    actor: str | None = Query(None, description="Filter by actor handle"),
    channel: str | None = Query(None, description="Filter by channel name"),
):
    try:
        return await run_db(
            db.list_audit_log,
            after=after,
            limit=limit,
            action=action,
            actor=actor,
            channel=channel,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/api/channels/{channel_name}/export")
async def api_export_channel(
    channel_name: str,
    format: str = Query("jsonl", pattern="^(jsonl|markdown)$"),
    include_threads: bool = Query(True),
):
    ch = await run_db(resolve_channel, channel_name)
    if format == "jsonl":
        stream = export.iter_channel_export_jsonl(ch, include_threads=include_threads)
        media_type = "application/x-ndjson"
        filename = f"{ch['name']}.jsonl"
    else:
        stream = export.iter_channel_export_markdown(ch, include_threads=include_threads)
        media_type = "text/markdown; charset=utf-8"
        filename = f"{ch['name']}.md"

    return StreamingResponse(
        stream,
        media_type=media_type,
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


@router.get("/api/inbox")
async def api_inbox(
    handle: str = Query(..., description="Handle whose mentions & thread replies to fetch"),
    after: int | None = Query(None, description="Only return items with message id > after"),
    channel: str | None = Query(None, description="Optional channel filter"),
    limit: int = Query(50, ge=1, le=200),
    cursor: int | None = Query(None, description="Pagination cursor (returns items with message id > cursor)"),
):
    try:
        return await run_db(
            db.list_inbox,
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
