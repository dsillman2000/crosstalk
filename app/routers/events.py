"""SSE streaming (/sse/html, /api/events) and blocking wake (/api/wait) routes."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from app import db
from app.deps import (
    enrich_message,
    get_participants_with_presence,
    record_read_receipt,
    render_sse_html_event,
    render_sse_html_snapshot,
    render_template_str,
    resolve_sse_cursor,
    run_db,
    sse_frame,
    wrap_hx_partial,
)
from app.hub import hub

router = APIRouter()


@router.get("/sse/html")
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
    ch_row = await run_db(db.get_channel, norm_channel)
    channel_id = int(ch_row["id"]) if ch_row is not None else None
    norm_handle = None
    if handle:
        try:
            p = await run_db(db.ensure_participant, handle, display_name=display_name, kind="human")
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
            participants = await run_db(get_participants_with_presence)
            initial_presence = render_template_str("partials/participants.html", {"participants": participants})
            yield sse_frame(wrap_hx_partial("#participants-list", "innerHTML", initial_presence))

            # Replay all logged events > cursor (no cap) or emit fresh snapshot on pruned gap.
            replayed_max_id = cursor or 0
            if cursor is not None:
                _, max_ev_id, pruned_through = await run_db(db.get_event_log_bounds)
                if pruned_through > 0 and cursor < pruned_through:
                    replayed_max_id = max(replayed_max_id, max_ev_id)
                    snapshot_frames = await run_db(
                        render_sse_html_snapshot,
                        norm_channel,
                        event_id=max_ev_id,
                        requested_after=cursor,
                        pruned_through=pruned_through,
                    )
                    for frame in snapshot_frames:
                        yield frame
                else:
                    replay_cursor = cursor
                    while True:
                        batch = await run_db(
                            db.list_events,
                            after=replay_cursor,
                            channel_id=channel_id,
                            include_channel_lifecycle=True,
                            limit=200,
                        )
                        if not batch:
                            break
                        for ev in batch:
                            replayed_max_id = max(replayed_max_id, ev["id"])
                            frames, norm_channel = await run_db(
                                render_sse_html_event,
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
                if hub.is_shutting_down:
                    yield sse_frame(json.dumps({"reason": "shutdown"}), event="server.shutdown")
                    break
                if await request.is_disconnected():
                    break
                try:
                    event = await asyncio.wait_for(sub.queue.get(), timeout=20.0)
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
                    continue

                if event["type"] == "server.shutdown":
                    yield sse_frame(json.dumps(event["data"]), event="server.shutdown")
                    break

                ev_id = event.get("id")
                if ev_id is not None:
                    if ev_id <= replayed_max_id:
                        continue
                    replayed_max_id = ev_id

                frames, norm_channel = await run_db(
                    render_sse_html_event,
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


@router.get("/api/events")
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
    ch_row = await run_db(db.get_channel, norm_channel) if norm_channel is not None else None
    channel_id = int(ch_row["id"]) if ch_row is not None else None

    norm_handle = None
    if handle:
        try:
            p = await run_db(db.ensure_participant, handle, kind=kind)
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
            if cursor is not None:
                _, max_ev_id, pruned_through = await run_db(db.get_event_log_bounds)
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
                        batch = await run_db(
                            db.list_events,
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
                                    await run_db(record_read_receipt, ch_name, norm_handle, mid)
                            yield sse_frame(
                                json.dumps(epayload),
                                event=ekind,
                                event_id=str(ev["id"]),
                            )
                        replay_cursor = batch[-1]["id"]
                        if len(batch) < 200:
                            break

            while True:
                if hub.is_shutting_down:
                    yield sse_frame(json.dumps({"reason": "shutdown"}), event="server.shutdown")
                    break
                if await request.is_disconnected():
                    break
                try:
                    event = await asyncio.wait_for(sub.queue.get(), timeout=20.0)
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
                    continue
                if event["type"] == "server.shutdown":
                    yield sse_frame(json.dumps(event["data"]), event="server.shutdown")
                    break
                if event["type"] == "participant.left" and event.get("id") is None:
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
                        await run_db(record_read_receipt, ch_name, norm_handle, mid)
                eid = str(ev_id) if ev_id is not None else None
                yield sse_frame(json.dumps(event["data"]), event=event["type"], event_id=eid)
        finally:
            hub.unsubscribe(sub)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/api/wait")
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
        if hub.is_shutting_down:
            return {"matched": False, "message": None, "reason": "shutdown"}
        return {"matched": False, "message": None}
    enriched = enrich_message(msg)
    await run_db(record_read_receipt, enriched["channel_name"], handle, enriched["id"])
    response: dict[str, Any] = {"matched": True, "message": enriched}
    if context > 0:
        response["context"] = await run_db(
            db.get_message_context,
            enriched["id"],
            window=context,
            fallback_channel_name=enriched["channel_name"],
            fallback_parent_id=enriched.get("parent_id"),
        )
    return response
