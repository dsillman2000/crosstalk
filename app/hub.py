"""In-memory asyncio pub/sub event bus and live presence tracker."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

from app import db
from app.render import extract_mentions

# Event types a blocking /api/wait subscriber actually consumes. Presence,
# receipts, and edit/delete events must never fill (and evict) wait queues.
WAIT_EVENT_TYPES = frozenset({"message.created", "participant.left", "channel.renamed", "channel.deleted"})
PRIORITY_EVENT_TYPES = WAIT_EVENT_TYPES


@dataclass(eq=False)
class Subscriber:
    queue: asyncio.Queue[dict[str, Any]] = field(default_factory=lambda: asyncio.Queue(maxsize=256))
    handle: str | None = None
    kind: str = "human"
    mode: str = "ui"  # "ui" | "sse" | "wait"
    channel: str | None = None


class EventHub:
    def __init__(self) -> None:
        self._subscribers: set[Subscriber] = set()

    def subscribe(
        self,
        *,
        handle: str | None = None,
        kind: str = "human",
        mode: str = "ui",
        channel: str | None = None,
    ) -> Subscriber:
        norm_handle = None
        if handle:
            try:
                norm_handle = db.normalize_handle(handle)
            except ValueError:
                norm_handle = None
        sub = Subscriber(handle=norm_handle, kind=kind, mode=mode, channel=channel)
        self._subscribers.add(sub)
        if norm_handle:
            self._broadcast_presence()
        return sub

    def unsubscribe(self, sub: Subscriber) -> None:
        was_present = sub in self._subscribers
        self._subscribers.discard(sub)
        if was_present and sub.handle:
            self._broadcast_presence()

    def disconnect_handle(self, handle: str) -> int:
        """Remove all live subscribers for a handle (e.g. when leaving the server)."""
        try:
            norm = db.normalize_handle(handle)
        except ValueError:
            return 0
        removed = 0
        for sub in list(self._subscribers):
            if sub.handle == norm:
                self._subscribers.discard(sub)
                removed += 1
                self._enqueue(
                    sub,
                    {"type": "participant.left", "channel": None, "data": {"handle": norm}},
                    priority=True,
                )
        if removed:
            self._broadcast_presence()
        return removed

    def rename_channel(self, old_name: str, new_name: str) -> int:
        """Update live subscribers watching a channel when that channel is renamed."""
        try:
            norm_old = db.normalize_channel(old_name)
            norm_new = db.normalize_channel(new_name)
        except ValueError:
            return 0
        if norm_old == norm_new:
            return 0
        updated = 0
        for sub in list(self._subscribers):
            if sub.channel == norm_old:
                sub.channel = norm_new
                updated += 1
        return updated

    def rename_handle(self, old_handle: str, new_handle: str, *, kind: str | None = None) -> int:
        """Update live subscriber handles when a participant renames itself."""
        try:
            norm_old = db.normalize_handle(old_handle)
            norm_new = db.normalize_handle(new_handle)
        except ValueError:
            return 0
        updated = 0
        for sub in list(self._subscribers):
            if sub.handle == norm_old:
                sub.handle = norm_new
                if kind in ("human", "agent"):
                    sub.kind = kind
                updated += 1
        if updated:
            self._broadcast_presence()
        return updated

    def presence_snapshot(self) -> dict[str, dict[str, Any]]:
        """Return currently active handles derived from live SSE and /wait connections."""
        active: dict[str, dict[str, Any]] = {}
        for sub in self._subscribers:
            if not sub.handle:
                continue
            entry = active.setdefault(
                sub.handle,
                {"handle": sub.handle, "kind": sub.kind, "modes": set(), "connections": 0},
            )
            entry["modes"].add(sub.mode)
            entry["connections"] += 1
            if sub.kind == "agent":
                entry["kind"] = "agent"
        return {
            h: {
                "handle": info["handle"],
                "kind": info["kind"],
                "modes": sorted(info["modes"]),
                "connections": info["connections"],
            }
            for h, info in active.items()
        }

    def _enqueue(self, sub: Subscriber, event: dict[str, Any], *, priority: bool = False) -> None:
        try:
            sub.queue.put_nowait(event)
        except asyncio.QueueFull:
            if not priority:
                # Drop oldest event if a consumer is stalled
                try:
                    sub.queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
                try:
                    sub.queue.put_nowait(event)
                except asyncio.QueueFull:
                    pass
                return
            # Priority events (mentions, leaves, channel lifecycle) must not be
            # lost behind a stalled backlog: make room until the event fits.
            while True:
                try:
                    sub.queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                try:
                    sub.queue.put_nowait(event)
                    return
                except asyncio.QueueFull:
                    continue

    def publish(self, event_type: str, payload: dict[str, Any], channel: str | None = None) -> None:
        event = {"type": event_type, "channel": channel, "data": payload}
        priority = event_type in PRIORITY_EVENT_TYPES
        for sub in list(self._subscribers):
            # Waiters only care about a tiny event set; don't spam their bounded
            # queues with presence/receipt/update churn.
            if sub.mode == "wait" and event_type not in WAIT_EVENT_TYPES:
                continue
            if sub.channel and channel and sub.channel != channel and event_type != "presence.updated":
                continue
            self._enqueue(sub, event, priority=priority)

    def _broadcast_presence(self) -> None:
        self.publish("presence.updated", {"online": self.presence_snapshot()}, channel=None)

    def _scan_recent_matches(
        self,
        *,
        norm_handle: str,
        norm_channel: str | None,
        mentions_only: bool,
        after: int | None,
    ) -> dict[str, Any] | None:
        """Return the earliest matching message with id > after, paging through history."""
        if after is None:
            return None
        cursor = after
        page_size = 200
        while True:
            if norm_channel is not None:
                batch = db.list_messages(norm_channel, after=cursor, include_replies=True, limit=page_size)
            else:
                batch = db.list_messages_all_channels(after=cursor, include_replies=True, limit=page_size)
            if not batch:
                return None
            for msg in batch:
                if _matches_wait(msg, norm_handle, mentions_only):
                    return msg
            cursor = batch[-1]["id"]
            if len(batch) < page_size:
                return None

    async def wait_for_message(
        self,
        *,
        handle: str,
        channel: str | None = None,
        mentions_only: bool = True,
        after: int | None = None,
        timeout: float = 300.0,
        kind: str = "agent",
    ) -> dict[str, Any] | None:
        norm_handle = db.normalize_handle(handle)
        norm_channel = db.normalize_channel(channel) if channel else None

        # Ensure participant exists (without mutating an existing profile) even
        # when the fast-path below matches immediately.
        participant = db.ensure_participant(norm_handle, kind=kind)
        live_kind = participant["kind"]

        # Fast-path: check already-arrived messages before subscribing/broadcasting presence
        match = self._scan_recent_matches(
            norm_handle=norm_handle,
            norm_channel=norm_channel,
            mentions_only=mentions_only,
            after=after,
        )
        if match is not None:
            return match

        sub = self.subscribe(handle=norm_handle, kind=live_kind, mode="wait", channel=norm_channel)
        try:
            # Re-check after subscribing to close any race window between fast-path and subscribe
            match = self._scan_recent_matches(
                norm_handle=norm_handle,
                norm_channel=norm_channel,
                mentions_only=mentions_only,
                after=after,
            )
            if match is not None:
                return match

            loop = asyncio.get_running_loop()
            deadline = loop.time() + timeout
            while True:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    return None
                try:
                    event = await asyncio.wait_for(sub.queue.get(), timeout=remaining)
                except asyncio.TimeoutError:
                    return None
                etype = event["type"]
                if etype == "participant.left":
                    return None
                if etype == "channel.renamed":
                    data = event["data"] or {}
                    if norm_channel is not None and data.get("old_name") == norm_channel:
                        norm_channel = data["channel"]["name"]
                    continue
                if etype == "channel.deleted":
                    data = event["data"] or {}
                    if norm_channel is not None and data.get("name") == norm_channel:
                        return None
                    continue
                if etype != "message.created":
                    continue
                msg = event["data"]
                if norm_channel and msg.get("channel_name") != norm_channel:
                    continue
                if after is not None and msg.get("id", 0) <= after:
                    continue
                if _matches_wait(msg, norm_handle, mentions_only):
                    return msg
        finally:
            self.unsubscribe(sub)


def _matches_wait(msg: dict[str, Any], handle: str, mentions_only: bool) -> bool:
    if msg.get("author_handle") == handle:
        return False
    if not mentions_only:
        return True
    mentions = msg.get("mentions")
    if mentions is None:
        mentions = extract_mentions(msg.get("content", ""))
    return handle in mentions


hub = EventHub()
