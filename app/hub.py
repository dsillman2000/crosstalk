"""In-memory asyncio pub/sub event bus and live presence tracker."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

from app import db
from app.render import extract_mentions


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
                try:
                    sub.queue.put_nowait({"type": "participant.left", "channel": None, "data": {"handle": norm}})
                except asyncio.QueueFull:
                    pass
        if removed:
            self._broadcast_presence()
        return removed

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

    def publish(self, event_type: str, payload: dict[str, Any], channel: str | None = None) -> None:
        event = {"type": event_type, "channel": channel, "data": payload}
        for sub in list(self._subscribers):
            if sub.channel and channel and sub.channel != channel and event_type != "presence.updated":
                continue
            try:
                sub.queue.put_nowait(event)
            except asyncio.QueueFull:
                # Drop oldest event if a consumer is stalled
                try:
                    sub.queue.get_nowait()
                    sub.queue.put_nowait(event)
                except asyncio.QueueEmpty:
                    pass

    def _broadcast_presence(self) -> None:
        self.publish("presence.updated", {"online": self.presence_snapshot()}, channel=None)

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

        # Fast-path: check already-arrived messages before subscribing/broadcasting presence
        if after is not None and norm_channel is not None:
            recent = db.list_messages(norm_channel, after=after, include_replies=True, limit=100)
            for msg in recent:
                if _matches_wait(msg, norm_handle, mentions_only):
                    return msg

        # Ensure participant exists so it shows up in the sidebar with listening badge
        db.upsert_participant(norm_handle, kind=kind)

        sub = self.subscribe(handle=norm_handle, kind=kind, mode="wait", channel=norm_channel)
        try:
            # Re-check after subscribing to close any race window between fast-path and subscribe
            if after is not None and norm_channel is not None:
                recent = db.list_messages(norm_channel, after=after, include_replies=True, limit=100)
                for msg in recent:
                    if _matches_wait(msg, norm_handle, mentions_only):
                        return msg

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
                if event["type"] == "participant.left":
                    return None
                if event["type"] != "message.created":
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
