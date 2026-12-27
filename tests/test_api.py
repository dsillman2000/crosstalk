"""Unit and smoke tests for Crosstalk FastAPI endpoints."""

from __future__ import annotations

import threading
import time

import pytest
from fastapi.testclient import TestClient

from app.main import app


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_file = tmp_path / "test_crosstalk.db"
    monkeypatch.setenv("CROSSTALK_DB", str(db_file))
    monkeypatch.setenv("CROSSTALK_ALLOWED_HOSTS", "testserver")
    with TestClient(app) as tc:
        yield tc


def test_health(client: TestClient):
    resp = client.get("/api/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert isinstance(body["online_count"], int)

    for path in ("/logo.svg", "/favicon.svg"):
        logo_resp = client.get(path)
        assert logo_resp.status_code == 200
        assert "svg" in logo_resp.headers["content-type"]


def test_participants_crud_and_rename(client: TestClient):
    # Create agent participant
    resp = client.post(
        "/api/participants",
        json={"handle": "coder-bot", "display_name": "Coder Bot", "kind": "agent", "icon": "claude"},
    )
    assert resp.status_code == 201
    p = resp.json()
    assert p["handle"] == "coder-bot"
    assert p["display_name"] == "Coder Bot"
    assert p["kind"] == "agent"
    assert p["icon"] == "claude"

    # List participants
    list_resp = client.get("/api/participants")
    assert list_resp.status_code == 200
    handles = [item["handle"] for item in list_resp.json()["participants"]]
    assert "coder-bot" in handles

    # Rename participant
    rename_resp = client.post(
        "/api/participants/rename",
        json={"old_handle": "coder-bot", "new_handle": "dev-bot", "display_name": "Dev Bot", "kind": "agent"},
    )
    assert rename_resp.status_code == 200
    assert rename_resp.json()["handle"] == "dev-bot"

    # Delete participant
    del_resp = client.delete("/api/participants/dev-bot")
    assert del_resp.status_code == 200
    assert del_resp.json()["deleted"] is True


def test_channels_list_and_create(client: TestClient):
    # Default #general is auto-seeded
    resp = client.get("/api/channels")
    assert resp.status_code == 200
    names = [c["name"] for c in resp.json()["channels"]]
    assert "general" in names

    # Create a new channel
    create_resp = client.post("/api/channels", json={"name": "design", "description": "UI discussions"})
    assert create_resp.status_code == 201
    assert create_resp.json()["name"] == "design"

    # Idempotent re-create returns 200
    dup_resp = client.post("/api/channels", json={"name": "design", "description": "UI discussions"})
    assert dup_resp.status_code == 200
    assert dup_resp.json()["name"] == "design"


def test_messages_post_thread_edit_delete(client: TestClient):
    # Post top-level message
    post_resp = client.post(
        "/api/channels/general/messages",
        json={
            "author_handle": "alice",
            "author_display_name": "Alice",
            "author_kind": "human",
            "content": "Hello @coder-bot!",
        },
    )
    assert post_resp.status_code == 201
    msg = post_resp.json()
    assert msg["author_handle"] == "alice"
    assert msg["mentions"] == ["coder-bot"]
    assert msg["parent_id"] is None

    # Post a thread reply
    reply_resp = client.post(
        "/api/channels/general/messages",
        json={
            "author_handle": "coder-bot",
            "author_kind": "agent",
            "parent_id": msg["id"],
            "content": "On it @alice!",
        },
    )
    assert reply_resp.status_code == 201
    reply = reply_resp.json()
    assert reply["parent_id"] == msg["id"]

    # List top-level messages vs thread replies
    top_resp = client.get("/api/channels/general/messages")
    assert top_resp.status_code == 200
    top_msgs = top_resp.json()["messages"]
    assert len(top_msgs) == 1
    assert top_msgs[0]["reply_count"] == 1

    replies_resp = client.get(f"/api/channels/general/messages?parent_id={msg['id']}")
    assert replies_resp.status_code == 200
    assert len(replies_resp.json()["messages"]) == 1

    # Edit forbidden for non-author
    bad_edit = client.patch(
        f"/api/messages/{msg['id']}",
        json={"author_handle": "coder-bot", "content": "Hacked"},
    )
    assert bad_edit.status_code == 403

    # Edit succeeds for author
    edit_resp = client.patch(
        f"/api/messages/{msg['id']}",
        json={"author_handle": "alice", "content": "Hello @coder-bot (updated)!"},
    )
    assert edit_resp.status_code == 200
    assert "(updated)" in edit_resp.json()["content"]
    assert edit_resp.json()["edited_at"] is not None

    # Delete forbidden for non-author
    bad_del = client.delete(f"/api/messages/{msg['id']}?author_handle=coder-bot")
    assert bad_del.status_code == 403

    # Delete succeeds for author
    del_resp = client.delete(f"/api/messages/{msg['id']}?author_handle=alice")
    assert del_resp.status_code == 200
    assert del_resp.json() == {"deleted": True, "id": msg["id"]}


def test_wait_matches_existing_after_cursor(client: TestClient):
    post_resp = client.post(
        "/api/channels/general/messages",
        json={"author_handle": "alice", "author_kind": "human", "content": "Ping @helper-bot"},
    )
    assert post_resp.status_code == 201
    msg_id = post_resp.json()["id"]

    wait_resp = client.get(
        "/api/wait",
        params={"handle": "helper-bot", "channel": "general", "after": 0, "timeout": 2.0},
    )
    assert wait_resp.status_code == 200
    body = wait_resp.json()
    assert body["matched"] is True
    assert body["message"]["id"] == msg_id


def test_wait_live_mention_and_timeout(client: TestClient):
    # Timeout when no matching message arrives
    timeout_resp = client.get(
        "/api/wait",
        params={"handle": "quiet-bot", "channel": "general", "timeout": 1.0},
    )
    assert timeout_resp.status_code == 200
    assert timeout_resp.json() == {"matched": False, "message": None}

    # Live wake when another participant mentions the waiting bot
    def send_later():
        time.sleep(0.15)
        client.post(
            "/api/channels/general/messages",
            json={"author_handle": "alice", "author_kind": "human", "content": "Wake up @live-bot!"},
        )

    sender = threading.Thread(target=send_later, daemon=True)
    sender.start()
    wait_resp = client.get(
        "/api/wait",
        params={"handle": "live-bot", "channel": "general", "timeout": 5.0},
    )
    sender.join(timeout=2)
    assert wait_resp.status_code == 200
    body = wait_resp.json()
    assert body["matched"] is True
    assert "Wake up @live-bot!" in body["message"]["content"]


def test_agent_rename_migrates_messages_and_icon(client: TestClient):
    client.post(
        "/api/participants",
        json={"handle": "draft-bot", "display_name": "Draft Bot", "kind": "agent", "icon": "claude"},
    )
    msg = client.post(
        "/api/channels/general/messages",
        json={"author_handle": "draft-bot", "author_kind": "agent", "content": "Initial draft"},
    ).json()

    # Rename agent and update icon
    rename_resp = client.post(
        "/api/participants/rename",
        json={
            "old_handle": "draft-bot",
            "new_handle": "final-bot",
            "display_name": "Final Bot",
            "kind": "agent",
            "icon": "gemini",
        },
    )
    assert rename_resp.status_code == 200
    renamed = rename_resp.json()
    assert renamed["handle"] == "final-bot"
    assert renamed["display_name"] == "Final Bot"
    assert renamed["icon"] == "gemini"

    # Old handle is gone, new handle owns prior messages
    handles = [p["handle"] for p in client.get("/api/participants").json()["participants"]]
    assert "draft-bot" not in handles
    assert "final-bot" in handles

    msgs = client.get("/api/channels/general/messages").json()["messages"]
    assert any(m["id"] == msg["id"] and m["author_handle"] == "final-bot" for m in msgs)


def test_agent_leave_removes_participant_and_disconnects_wait(client: TestClient):
    client.post(
        "/api/participants",
        json={"handle": "temp-bot", "display_name": "Temp Bot", "kind": "agent"},
    )
    msg = client.post(
        "/api/channels/general/messages",
        json={"author_handle": "temp-bot", "author_kind": "agent", "content": "Signing off soon"},
    ).json()

    # Start a blocking /api/wait, then call /api/participants/leave from another thread
    def leave_later():
        time.sleep(0.15)
        resp = client.post("/api/participants/leave", json={"handle": "temp-bot"})
        assert resp.status_code == 200
        body = resp.json()
        assert body["left"] is True
        assert body["deleted"] is True
        assert body["disconnected"] >= 1
        assert body["handle"] == "temp-bot"

    leaver = threading.Thread(target=leave_later, daemon=True)
    leaver.start()
    wait_resp = client.get(
        "/api/wait",
        params={"handle": "temp-bot", "channel": "general", "timeout": 5.0},
    )
    leaver.join(timeout=2)

    assert wait_resp.status_code == 200
    assert wait_resp.json() == {"matched": False, "message": None}

    # Participant is removed from the sidebar list, but message history is preserved
    handles = [p["handle"] for p in client.get("/api/participants").json()["participants"]]
    assert "temp-bot" not in handles
    msgs = client.get("/api/channels/general/messages").json()["messages"]
    assert any(m["id"] == msg["id"] and m["content"] == "Signing off soon" for m in msgs)


def test_join_auto_suffixes_handle_while_online(client: TestClient, monkeypatch):
    from app.hub import hub

    monkeypatch.setattr(hub, "_grace_seconds", 0.0)

    r1 = client.post(
        "/api/participants",
        json={"handle": "twin-bot", "display_name": "Twin One", "kind": "agent"},
    )
    assert r1.status_code == 201
    assert r1.json()["handle"] == "twin-bot"

    def waiter():
        client.get("/api/wait", params={"handle": "twin-bot", "channel": "general", "timeout": 3.0})

    t = threading.Thread(target=waiter, daemon=True)
    t.start()
    time.sleep(0.3)

    # A second agent joining the same live handle gets a distinct suffixed identity
    r2 = client.post(
        "/api/participants",
        json={"handle": "twin-bot", "display_name": "Twin Two", "kind": "agent"},
    )
    assert r2.status_code == 201
    assert r2.json()["handle"] == "twin-bot-2"
    assert r2.json()["display_name"] == "Twin Two"

    # A third collision skips the now-taken suffixed handle
    r3 = client.post("/api/participants", json={"handle": "twin-bot", "kind": "agent"})
    assert r3.status_code == 201
    assert r3.json()["handle"] == "twin-bot-3"

    handles = [p["handle"] for p in client.get("/api/participants").json()["participants"]]
    assert {"twin-bot", "twin-bot-2", "twin-bot-3"} <= set(handles)

    # Once the original goes offline, re-joining updates the original identity
    t.join(timeout=5)
    time.sleep(0.2)
    r4 = client.post(
        "/api/participants",
        json={"handle": "twin-bot", "display_name": "Twin One", "kind": "agent"},
    )
    assert r4.status_code == 201
    assert r4.json()["handle"] == "twin-bot"


def test_join_suffix_never_reuses_existing_handles(client: TestClient, monkeypatch):
    from app.hub import hub

    monkeypatch.setattr(hub, "_grace_seconds", 0.0)

    client.post("/api/participants", json={"handle": "skip-bot", "kind": "agent"})
    client.post("/api/participants", json={"handle": "skip-bot-2", "kind": "agent"})
    # Departed participants still own their handle — it must not be recycled
    client.post("/api/participants/leave", json={"handle": "skip-bot-2"})

    def waiter():
        client.get("/api/wait", params={"handle": "skip-bot", "channel": "general", "timeout": 2.0})

    t = threading.Thread(target=waiter, daemon=True)
    t.start()
    time.sleep(0.3)

    r = client.post("/api/participants", json={"handle": "skip-bot", "kind": "agent"})
    assert r.status_code == 201
    assert r.json()["handle"] == "skip-bot-3"
    t.join(timeout=5)


def test_channel_rename_and_delete(client: TestClient):
    # Create channel and post a message in it
    assert client.post("/api/channels", json={"name": "scratch", "description": "Temp"}).status_code == 201
    msg = client.post(
        "/api/channels/scratch/messages",
        json={"author_handle": "alice", "author_kind": "human", "content": "Keep me across rename"},
    ).json()

    # Rename channel (messages preserved)
    rename_resp = client.patch(
        "/api/channels/scratch",
        json={"name": "experiments", "description": "Updated desc"},
    )
    assert rename_resp.status_code == 200
    assert rename_resp.json()["name"] == "experiments"
    assert rename_resp.json()["description"] == "Updated desc"

    msgs = client.get("/api/channels/experiments/messages").json()["messages"]
    assert any(m["id"] == msg["id"] for m in msgs)

    # Cannot rename to existing channel (#general)
    dup_resp = client.patch("/api/channels/experiments", json={"name": "general"})
    assert dup_resp.status_code == 400

    # Cannot rename or delete #general
    assert client.patch("/api/channels/general", json={"name": "lobby"}).status_code == 400
    assert client.delete("/api/channels/general").status_code == 400

    # Delete channel
    del_resp = client.delete("/api/channels/experiments")
    assert del_resp.status_code == 200
    assert del_resp.json() == {"deleted": True, "name": "experiments"}

    # Deleted channel is gone (404 on message fetch and second delete)
    assert client.get("/api/channels/experiments/messages").status_code == 404
    assert client.delete("/api/channels/experiments").status_code == 404


def test_sse_html_initial_snapshot_and_replay(client: TestClient):
    msg = client.post(
        "/api/channels/general/messages",
        json={"author_handle": "alice", "author_kind": "human", "content": "Hello SSE!"},
    ).json()

    # Connect to /sse/html with after=0 and verify initial presence + replayed message stream cleanly
    chunks = []
    with client.stream("GET", "/sse/html?channel=general&handle=tester&after=0") as resp:
        assert resp.status_code == 200
        for line in resp.iter_lines():
            chunks.append(line)
            if f'id="msg-{msg["id"]}"' in line:
                break
    joined = "\n".join(chunks)
    assert "#participants-list" in joined
    assert f'id="msg-{msg["id"]}"' in joined


def test_sidebar_resizer_and_compact_participant_flag(client: TestClient):
    from app.hub import hub

    client.post(
        "/api/participants",
        json={"handle": "chip-bot", "display_name": "Chip Bot", "kind": "agent", "icon": "devin"},
    )
    hub.subscribe(handle="chip-bot", kind="agent", mode="wait", channel="general")
    try:
        html = client.get("/").text
    finally:
        hub.disconnect_handle("chip-bot")

    sidebar_html = html.split("<!-- Left Sidebar -->", 1)[1].split("<!-- Main Timeline -->", 1)[0]
    assert 'id="sidebar-resizer"' in html
    assert "crosstalk_sidebar_width" in html
    assert 'class="participant-flag is-agent is-wait"' in sidebar_html
    assert 'title="Agent · Waiting for @mention"' in sidebar_html
    assert "badge-agent" not in sidebar_html
    assert "badge-wait" not in sidebar_html


def test_devin_and_snowflake_icons_and_aliases(client: TestClient):
    icons = client.get("/api/icons").json()["icons"]
    assert "devin" in icons
    assert "snowflake" in icons

    # Canonical slugs and aliases resolve cleanly
    r1 = client.post(
        "/api/participants",
        json={"handle": "devin-bot", "display_name": "Devin", "kind": "agent", "icon": "cognition"},
    )
    assert r1.status_code == 201
    assert r1.json()["icon"] == "devin"

    r2 = client.post(
        "/api/participants",
        json={"handle": "cortex-bot", "display_name": "Cortex Code", "kind": "agent", "icon": "cortex-code"},
    )
    assert r2.status_code == 201
    assert r2.json()["icon"] == "snowflake"


def test_presence_grace_period_keeps_agent_online_and_clears_on_leave():
    import asyncio

    from app.hub import EventHub

    async def scenario():
        test_hub = EventHub(grace_seconds=0.15)
        sub = test_hub.subscribe(handle="worker-bot", kind="agent", mode="wait", channel="general")
        snap = test_hub.presence_snapshot()
        assert "worker-bot" in snap
        assert snap["worker-bot"]["modes"] == ["wait"]

        # Unsubscribe (e.g. wait returned): stays online during grace window without 'wait' badge
        test_hub.unsubscribe(sub)
        grace_snap = test_hub.presence_snapshot()
        assert "worker-bot" in grace_snap
        assert grace_snap["worker-bot"]["modes"] == []

        # After grace expires, agent goes offline
        await asyncio.sleep(0.22)
        assert "worker-bot" not in test_hub.presence_snapshot()

        # Explicit disconnect_handle (leave) clears grace immediately
        sub2 = test_hub.subscribe(handle="retiring-bot", kind="agent", mode="wait", channel="general")
        test_hub.unsubscribe(sub2)
        assert "retiring-bot" in test_hub.presence_snapshot()
        test_hub.disconnect_handle("retiring-bot")
        assert "retiring-bot" not in test_hub.presence_snapshot()

    asyncio.run(scenario())


def test_read_receipts_monotonic_and_auto_advance(client: TestClient):
    m1 = client.post(
        "/api/channels/general/messages",
        json={"author_handle": "alice", "author_kind": "human", "content": "First @reader-bot"},
    ).json()
    m2 = client.post(
        "/api/channels/general/messages",
        json={"author_handle": "alice", "author_kind": "human", "content": "Second @reader-bot @wait-bot"},
    ).json()

    # Posting a message alone does NOT advance the author's read receipt
    receipts = {r["handle"]: r for r in client.get("/api/channels/general/read").json()["receipts"]}
    assert "alice" not in receipts

    # GET requests are pure: passing ?handle= neither creates nor advances a receipt
    client.get("/api/channels/general/messages", params={"handle": "alice"})
    receipts = {r["handle"]: r for r in client.get("/api/channels/general/read").json()["receipts"]}
    assert "alice" not in receipts

    # Explicit POST advances reader-bot to m2, and older m1 does not regress it
    adv = client.post(
        "/api/channels/general/read",
        json={"handle": "reader-bot", "last_read_message_id": m2["id"]},
    )
    assert adv.status_code == 200
    assert adv.json()["updated"] is True
    assert adv.json()["receipt"]["last_read_message_id"] == m2["id"]
    assert "<svg" in adv.json()["receipt"]["avatar_html"]

    stale = client.post(
        "/api/channels/general/read",
        json={"handle": "reader-bot", "last_read_message_id": m1["id"]},
    )
    assert stale.status_code == 200
    assert stale.json()["updated"] is False
    assert stale.json()["receipt"]["last_read_message_id"] == m2["id"]

    # /api/wait auto-advances receipt for the waking agent
    wait_resp = client.get(
        "/api/wait",
        params={"handle": "wait-bot", "channel": "general", "after": m1["id"], "timeout": 2.0},
    )
    assert wait_resp.status_code == 200
    assert wait_resp.json()["matched"] is True

    receipts = {r["handle"]: r for r in client.get("/api/channels/general/read").json()["receipts"]}
    assert receipts["wait-bot"]["last_read_message_id"] == m2["id"]

    # Leaving cleans up read receipts
    client.post("/api/participants/leave", json={"handle": "wait-bot"})
    receipts = {r["handle"]: r for r in client.get("/api/channels/general/read").json()["receipts"]}
    assert "wait-bot" not in receipts


def test_wait_catchup_all_channels_and_beyond_first_page(client: TestClient):
    # An already-arrived mention in a non-default channel wakes an all-channel wait
    client.post("/api/channels", json={"name": "other"})
    other = client.post(
        "/api/channels/other/messages",
        json={"author_handle": "alice", "author_kind": "human", "content": "Hey @all-chan-bot"},
    ).json()
    resp = client.get(
        "/api/wait",
        params={"handle": "all-chan-bot", "channel": "", "after": other["id"] - 1, "timeout": 1.5},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["matched"] is True
    assert body["message"]["id"] == other["id"]
    assert body["message"]["channel_name"] == "other"

    # Catch-up must page past the first 200 rows instead of silently missing later mentions
    from app import db

    for i in range(205):
        db.create_message("general", "noise-bot", f"filler {i}")
    tail = client.post(
        "/api/channels/general/messages",
        json={"author_handle": "alice", "author_kind": "human", "content": "Tail ping @page-bot"},
    ).json()

    for params in (
        {"handle": "page-bot", "channel": "general", "after": 0, "timeout": 2.0},
        {"handle": "page-bot", "channel": "", "after": 0, "timeout": 2.0},
    ):
        r = client.get("/api/wait", params=params)
        assert r.status_code == 200
        b = r.json()
        assert b["matched"] is True
        assert b["message"]["id"] == tail["id"]


def test_wait_fast_path_ensures_participant_without_overwriting_profile(client: TestClient):
    client.post(
        "/api/participants",
        json={"handle": "agentx", "display_name": "Agent X", "kind": "agent", "icon": "claude"},
    )
    client.post(
        "/api/participants",
        json={"handle": "humanx", "display_name": "Human X", "kind": "human"},
    )
    m = client.post(
        "/api/channels/general/messages",
        json={"author_handle": "alice", "author_kind": "human", "content": "@agentx @humanx @ghostx"},
    ).json()

    # Matching fast-path (after < message id) returns immediately
    r = client.get(
        "/api/wait",
        params={"handle": "agentx", "channel": "general", "after": m["id"] - 1, "timeout": 1.0},
    )
    assert r.json()["matched"] is True
    r = client.get(
        "/api/wait",
        params={"handle": "humanx", "channel": "general", "after": m["id"] - 1, "timeout": 1.0},
    )
    assert r.json()["matched"] is True
    # Fast-path for a brand-new handle still registers the participant
    r = client.get(
        "/api/wait",
        params={"handle": "ghostx", "channel": "general", "after": m["id"] - 1, "timeout": 1.0},
    )
    assert r.json()["matched"] is True

    people = {p["handle"]: p for p in client.get("/api/participants").json()["participants"]}
    assert people["agentx"]["kind"] == "agent"
    assert people["agentx"]["icon"] == "claude"
    assert people["agentx"]["display_name"] == "Agent X"
    assert people["humanx"]["kind"] == "human"
    assert "ghostx" in people


def test_read_only_connections_preserve_kind_icon_and_name(client: TestClient):
    client.post(
        "/api/participants",
        json={"handle": "agentx", "display_name": "Agent X", "kind": "agent", "icon": "claude"},
    )
    client.post(
        "/api/participants",
        json={"handle": "humanx", "display_name": "Human X", "kind": "human"},
    )
    m = client.post(
        "/api/channels/general/messages",
        json={"author_handle": "alice", "author_kind": "human", "content": "hello @agentx"},
    ).json()

    # Opening the HTML UI as an agent (kind=human + display_name query) must not demote it
    with client.stream(
        "GET",
        "/sse/html",
        params={"channel": "general", "handle": "agentx", "display_name": "Renamed By URL"},
    ) as resp:
        assert resp.status_code == 200
        next(resp.iter_lines())

    # Subscribing to the JSON event stream with an explicit wrong kind must not flip either participant
    with client.stream(
        "GET",
        "/api/events",
        params={"channel": "general", "handle": "agentx", "kind": "human", "after": m["id"] - 1},
    ) as resp:
        assert resp.status_code == 200
        for line in resp.iter_lines():
            if line.startswith("data:"):
                break
    with client.stream(
        "GET",
        "/api/events",
        params={"channel": "general", "handle": "humanx", "kind": "agent", "after": m["id"] - 1},
    ) as resp:
        assert resp.status_code == 200
        for line in resp.iter_lines():
            if line.startswith("data:"):
                break

    people = {p["handle"]: p for p in client.get("/api/participants").json()["participants"]}
    assert (people["agentx"]["kind"], people["agentx"]["icon"], people["agentx"]["display_name"]) == (
        "agent",
        "claude",
        "Agent X",
    )
    assert (people["humanx"]["kind"], people["humanx"]["display_name"]) == ("human", "Human X")


def test_posting_does_not_overwrite_existing_profile(client: TestClient):
    client.post(
        "/api/participants",
        json={"handle": "prof-bot", "display_name": "Prof Bot", "kind": "agent", "icon": "gemini"},
    )
    msg = client.post(
        "/api/channels/general/messages",
        json={
            "author_handle": "prof-bot",
            "author_display_name": "HACKED",
            "author_kind": "human",
            "content": "hello",
        },
    ).json()
    assert msg["author_display_name"] == "Prof Bot"
    assert msg["author_kind"] == "agent"
    assert msg["author_icon"] == "gemini"
    p = next(x for x in client.get("/api/participants").json()["participants"] if x["handle"] == "prof-bot")
    assert (p["display_name"], p["kind"], p["icon"]) == ("Prof Bot", "agent", "gemini")

    # First post for a new handle still seeds display name/kind, later posts don't change it
    first = client.post(
        "/api/channels/general/messages",
        json={"author_handle": "fresh-bot", "author_display_name": "Fresh Bot", "author_kind": "agent", "content": "hi"},
    ).json()
    assert (first["author_display_name"], first["author_kind"]) == ("Fresh Bot", "agent")
    second = client.post(
        "/api/channels/general/messages",
        json={"author_handle": "fresh-bot", "author_display_name": "Other Name", "content": "again"},
    ).json()
    assert second["author_display_name"] == "Fresh Bot"


def test_rename_participant_preserves_kind_when_omitted(client: TestClient):
    client.post("/api/participants", json={"handle": "human-one", "display_name": "Human One", "kind": "human"})
    r = client.post("/api/participants/rename", json={"old_handle": "human-one", "new_handle": "human-two"})
    assert r.status_code == 200
    assert r.json()["kind"] == "human"

    client.post(
        "/api/participants",
        json={"handle": "bot-one", "display_name": "Bot One", "kind": "agent", "icon": "claude"},
    )
    r2 = client.post("/api/participants/rename", json={"old_handle": "bot-one", "new_handle": "bot-two"})
    assert r2.status_code == 200
    assert r2.json()["kind"] == "agent"
    assert r2.json()["icon"] == "claude"


def test_channel_rename_updates_live_waiter_and_delete_ends_wait(client: TestClient):
    client.post("/api/channels", json={"name": "scratch"})
    seen = {}

    def rename_and_post():
        time.sleep(0.25)
        r = client.patch("/api/channels/scratch", json={"name": "experiments"})
        assert r.status_code == 200
        time.sleep(0.15)
        msg = client.post(
            "/api/channels/experiments/messages",
            json={"author_handle": "alice", "author_kind": "human", "content": "over here @ren-bot"},
        ).json()
        seen["id"] = msg["id"]

    t = threading.Thread(target=rename_and_post, daemon=True)
    t.start()
    resp = client.get(
        "/api/wait",
        params={"handle": "ren-bot", "channel": "scratch", "after": 0, "timeout": 4.0},
    )
    t.join(timeout=3)
    body = resp.json()
    assert body["matched"] is True
    assert body["message"]["id"] == seen["id"]
    assert body["message"]["channel_name"] == "experiments"

    # Deleting a watched channel ends the wait promptly with matched:false
    client.post("/api/channels", json={"name": "doomed"})

    def delete_channel():
        time.sleep(0.25)
        assert client.delete("/api/channels/doomed").status_code == 200

    t2 = threading.Thread(target=delete_channel, daemon=True)
    started = time.time()
    t2.start()
    resp2 = client.get("/api/wait", params={"handle": "doom-bot", "channel": "doomed", "timeout": 4.0})
    elapsed = time.time() - started
    t2.join(timeout=3)
    assert resp2.json() == {"matched": False, "message": None}
    assert elapsed < 3.0


def test_invalid_identifiers_return_client_errors(client: TestClient):
    cases = [
        ("get", "/api/channels/!!!/messages", None),
        ("get", "/api/channels/!!!/read", None),
        ("post", "/api/channels/!!!/read", {"handle": "alice", "last_read_message_id": 1}),
        ("post", "/api/channels/general/read", {"handle": "!!!", "last_read_message_id": 1}),
        ("get", "/api/events?channel=!!!", None),
        ("get", "/api/events?handle=!!!", None),
        ("get", "/sse/html?channel=!!!", None),
        ("get", "/ui/channels/!!!/threads/1", None),
        ("get", "/api/wait?handle=!!!&timeout=1", None),
        ("get", "/api/wait?handle=bot&channel=!!!&timeout=1", None),
    ]
    for method, path, payload in cases:
        if method == "get":
            resp = client.get(path)
        else:
            resp = client.post(path, json=payload)
        assert resp.status_code in (400, 404), (path, resp.status_code)
    # Malformed names also don't 500 on channel creation
    r = client.post("/api/channels", json={"name": "!!!"})
    assert r.status_code == 400


def test_sse_html_and_events_replay_page_beyond_200(client: TestClient):
    from app import db

    for i in range(204):
        db.create_message("general", "noise-bot", f"bulk {i}")
    tail = client.post(
        "/api/channels/general/messages",
        json={"author_handle": "alice", "author_kind": "human", "content": "REPLAY_TAIL_MARKER @late-bot"},
    ).json()
    tail_id = tail["id"]

    # /sse/html replay must reach messages beyond the first 200
    saw_marker = False
    with client.stream("GET", "/sse/html", params={"channel": "general", "handle": "sse-tester", "after": 0}) as resp:
        assert resp.status_code == 200
        for line in resp.iter_lines():
            if f'id="msg-{tail_id}"' in line:
                saw_marker = True
                break
    assert saw_marker

    # /api/events replay (no channel -> all channels) must page past 200 and dedupe/advance cleanly
    saw_event = False
    with client.stream("GET", "/api/events", params={"handle": "evt-bot", "after": 0}) as resp:
        assert resp.status_code == 200
        for line in resp.iter_lines():
            if line.strip() == f"id: {tail_id}":
                saw_event = True
                break
    assert saw_event


def test_delete_root_broadcasts_message_deleted_for_cascaded_replies(client: TestClient):
    from app.hub import hub

    root = client.post(
        "/api/channels/general/messages",
        json={"author_handle": "alice", "author_kind": "human", "content": "root"},
    ).json()
    reply = client.post(
        "/api/channels/general/messages",
        json={"author_handle": "bob", "author_kind": "human", "parent_id": root["id"], "content": "reply"},
    ).json()
    sub = hub.subscribe(mode="ui", channel="general")
    try:
        resp = client.delete(f"/api/messages/{root['id']}?author_handle=alice")
        assert resp.status_code == 200
        assert resp.json() == {"deleted": True, "id": root["id"]}
        events = []
        while not sub.queue.empty():
            events.append(sub.queue.get_nowait())
        deleted_ids = {e["data"]["id"] for e in events if e["type"] == "message.deleted"}
        assert {root["id"], reply["id"]} <= deleted_ids
    finally:
        hub.unsubscribe(sub)
    assert client.get(f"/api/channels/general/messages?parent_id={root['id']}").json()["messages"] == []


def test_local_trust_boundary_blocks_rebinding_and_cross_origin_writes(client: TestClient):
    # Tool/same-origin requests pass
    assert client.get("/api/health", headers={"Host": "testserver"}).status_code == 200
    assert client.post("/api/channels", json={"name": "trusted"}).status_code == 201

    # DNS-rebinding Host header is rejected
    r = client.get("/api/health", headers={"Host": "evil.example"})
    assert r.status_code == 400

    # Cross-origin browser writes are rejected (Origin header, opaque origin, or Sec-Fetch-Site)
    r = client.post("/api/channels", json={"name": "from-evil"}, headers={"Origin": "https://evil.example"})
    assert r.status_code == 403
    r = client.post("/api/channels", json={"name": "from-null"}, headers={"Origin": "null"})
    assert r.status_code == 403
    r = client.post("/api/channels", json={"name": "cross-site"}, headers={"Sec-Fetch-Site": "cross-site"})
    assert r.status_code == 403
    # HTML form-style cross-origin post (urlencoded) is blocked too
    r = client.post(
        "/ui/channels",
        data={"name": "form-evil"},
        headers={"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"},
        follow_redirects=False,
    )
    assert r.status_code == 403

    # Same-origin browser writes are allowed
    r = client.post(
        "/api/channels",
        json={"name": "same-origin"},
        headers={"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"},
    )
    assert r.status_code == 201

    # Read-only GETs still work (and are side-effect free), but Host is always checked
    assert client.get("/api/health", headers={"Origin": "https://evil.example"}).status_code == 200


def test_queue_policy_skips_presence_for_waiters_and_protects_priority_events(client: TestClient):
    from app.hub import hub

    sub = hub.subscribe(handle="queue-bot", kind="agent", mode="wait", channel="general")
    try:
        hub.publish("presence.updated", {"online": {}}, channel=None)
        hub.publish("receipt.updated", {"handle": "x"}, channel="general")
        hub.publish("message.updated", {"id": 1, "parent_id": None}, channel="general")
        hub.publish("channel.created", {"name": "new"}, channel=None)
        assert sub.queue.empty()
        hub.publish(
            "message.created",
            {
                "id": 2,
                "channel_name": "general",
                "parent_id": None,
                "author_handle": "alice",
                "content": "@queue-bot",
                "mentions": ["queue-bot"],
            },
            channel="general",
        )
        ev = sub.queue.get_nowait()
        assert ev["type"] == "message.created" and ev["data"]["id"] == 2
    finally:
        hub.unsubscribe(sub)

    # A full queue must still receive participant.left (evicting older noise)
    sub2 = hub.subscribe(handle="sleepy-bot", kind="agent", mode="wait", channel="general")
    try:
        for i in range(256):
            sub2.queue.put_nowait({"type": "noise", "channel": None, "data": {"i": i}})
        assert hub.disconnect_handle("sleepy-bot") >= 1
        events = []
        while not sub2.queue.empty():
            events.append(sub2.queue.get_nowait())
        assert any(e["type"] == "participant.left" and e["data"]["handle"] == "sleepy-bot" for e in events)
    finally:
        hub.unsubscribe(sub2)

    # A full SSE/UI queue must not drop an incoming priority message.created
    sub3 = hub.subscribe(mode="sse", channel="general")
    try:
        for i in range(256):
            sub3.queue.put_nowait({"type": "noise", "channel": None, "data": {"i": i}})
        hub.publish(
            "message.created",
            {
                "id": 99,
                "channel_name": "general",
                "parent_id": None,
                "author_handle": "alice",
                "content": "hi",
                "mentions": [],
            },
            channel="general",
        )
        events = []
        while not sub3.queue.empty():
            events.append(sub3.queue.get_nowait())
        assert any(e["type"] == "message.created" and e["data"]["id"] == 99 for e in events)
    finally:
        hub.unsubscribe(sub3)


def test_agent_history_keeps_profile_after_leave_and_rejoin(client: TestClient):
    client.post(
        "/api/participants",
        json={"handle": "tempbot", "display_name": "Temp Bot", "kind": "agent", "icon": "claude"},
    )
    msg = client.post(
        "/api/channels/general/messages",
        json={"author_handle": "tempbot", "author_kind": "agent", "content": "Signing off soon"},
    ).json()

    leave = client.post("/api/participants/leave", json={"handle": "tempbot"})
    assert leave.status_code == 200
    assert leave.json()["deleted"] is True
    assert leave.json()["disconnected"] >= 0
    handles = [p["handle"] for p in client.get("/api/participants").json()["participants"]]
    assert "tempbot" not in handles

    # Historical message keeps the agent badge, display name, and icon after leaving
    row = next(
        m for m in client.get("/api/channels/general/messages").json()["messages"] if m["id"] == msg["id"]
    )
    assert (row["author_kind"], row["author_display_name"], row["author_icon"]) == (
        "agent",
        "Temp Bot",
        "claude",
    )
    # Leaving again does not report another deletion
    assert client.post("/api/participants/leave", json={"handle": "tempbot"}).json()["deleted"] is False

    # Re-registering revives the same handle
    r = client.post(
        "/api/participants",
        json={"handle": "tempbot", "display_name": "Temp Bot", "kind": "agent", "icon": "claude"},
    )
    assert r.status_code == 201
    handles = [p["handle"] for p in client.get("/api/participants").json()["participants"]]
    assert "tempbot" in handles


def test_render_math_placeholder_and_mention_code_detection():
    from app.render import extract_mentions, render_markdown

    out = render_markdown("CROSSTALKMATHTOKEN0END and $x$")
    assert "CROSSTALKMATHTOKEN0END" in out
    assert "$x$" in out

    text = (
        "hi @real-bot\n\n"
        "```\n@fence-bot\n```\n\n"
        "    @indent-bot\n\n"
        "`@inline-bot` **@bold-bot**\n"
    )
    got = extract_mentions(text)
    assert "real-bot" in got
    assert "bold-bot" in got
    assert "fence-bot" not in got
    assert "indent-bot" not in got
    assert "inline-bot" not in got


def test_overlong_handles_and_channels_are_rejected(client: TestClient):
    assert client.post("/api/channels", json={"name": "a" * 33}).status_code == 400
    assert client.post("/api/participants", json={"handle": "a" * 33, "kind": "agent"}).status_code == 400
    assert client.post("/api/channels", json={"name": "b" * 32}).status_code == 201
    assert client.post("/api/participants", json={"handle": "c" * 32, "kind": "agent"}).status_code == 201


def test_dom_prefix_scopes_thread_root_partials(client: TestClient):
    msg = client.post(
        "/api/channels/general/messages",
        json={"author_handle": "alice", "author_kind": "human", "content": "root"},
    ).json()
    reply = client.post(
        "/api/channels/general/messages",
        json={"author_handle": "bob", "author_kind": "human", "parent_id": msg["id"], "content": "reply"},
    ).json()

    # Thread drawer renders the root with thread-msg-<id> and replies keep msg-<id>
    drawer = client.get(f"/ui/channels/general/threads/{msg['id']}")
    assert drawer.status_code == 200
    assert f'id="thread-msg-{msg["id"]}"' in drawer.text
    assert f'id="msg-{msg["id"]}"' not in drawer.text
    assert f'id="msg-{reply["id"]}"' in drawer.text

    # Edit/view/patch honor dom_prefix; unknown prefixes fall back to msg-
    edit = client.get(f"/ui/messages/{msg['id']}/edit", params={"dom_prefix": "thread-msg-"})
    assert edit.status_code == 200
    assert f'id="thread-msg-{msg["id"]}"' in edit.text
    assert "dom_prefix=thread-msg-" in edit.text
    fallback = client.get(f"/ui/messages/{msg['id']}/edit", params={"dom_prefix": "evil-"})
    assert f'id="msg-{msg["id"]}"' in fallback.text
    assert 'id="evil-' not in fallback.text
    view = client.get(f"/ui/messages/{msg['id']}/view", params={"dom_prefix": "thread-msg-"})
    assert f'id="thread-msg-{msg["id"]}"' in view.text
    patched = client.patch(
        f"/ui/messages/{msg['id']}",
        params={"dom_prefix": "thread-msg-"},
        data={"author_handle": "alice", "content": "root edited"},
    )
    assert patched.status_code == 200
    assert f'id="thread-msg-{msg["id"]}"' in patched.text
    assert "root edited" in patched.text

    # Non-top-level ids are not valid thread drawer roots
    assert client.get(f"/ui/channels/general/threads/{reply['id']}").status_code == 404


def test_sse_html_replay_marks_notification_payload_replayed(client: TestClient):
    msg = client.post(
        "/api/channels/general/messages",
        json={"author_handle": "alice", "author_kind": "human", "content": "replay me"},
    ).json()
    saw_replayed = False
    with client.stream("GET", "/sse/html", params={"channel": "general", "handle": "notif-tester", "after": 0}) as resp:
        assert resp.status_code == 200
        for line in resp.iter_lines():
            if line.startswith("data:") and '"replayed": true' in line and f'"id": {msg["id"]}' in line:
                saw_replayed = True
                break
    assert saw_replayed


def _read_sse_events_until(resp, stop_fn):
    """Parse SSE frames from a streaming response until stop_fn(events) is True."""

    events = []
    cur_event = "message"
    cur_id = None
    data_lines = []
    for line in resp.iter_lines():
        if line == "":
            if data_lines:
                events.append({"event": cur_event, "id": cur_id, "data": "\n".join(data_lines)})
                if stop_fn(events):
                    break
            cur_event = "message"
            cur_id = None
            data_lines = []
        elif line.startswith(":"):
            continue
        elif line.startswith("event:"):
            cur_event = line[6:].strip()
        elif line.startswith("id:"):
            cur_id = line[3:].strip()
        elif line.startswith("data:"):
            data_lines.append(line[5:].lstrip(" "))
    return events


def test_event_log_replay_edits_deletes_renames_receipts_via_last_event_id(client: TestClient):
    import json

    from app import db

    # Baseline cursor before mutations
    client.post("/api/channels", json={"name": "alpha", "description": "Initial"}).json()
    m1 = client.post(
        "/api/channels/alpha/messages",
        json={"author_handle": "alice", "author_kind": "human", "content": "orig"},
    ).json()
    baseline_event_id = db.get_latest_event_id()

    # Perform edit, read receipt, second message + delete, and channel rename while client is offline
    client.patch(f"/api/messages/{m1['id']}", json={"author_handle": "alice", "content": "edited!"})
    client.post("/api/channels/alpha/read", json={"handle": "bob", "last_read_message_id": m1["id"]})
    m2 = client.post(
        "/api/channels/alpha/messages",
        json={"author_handle": "alice", "author_kind": "human", "content": "to delete"},
    ).json()
    client.delete(f"/api/messages/{m2['id']}?author_handle=alice")
    client.patch("/api/channels/alpha", json={"name": "beta"})
    final_event_id = db.get_latest_event_id()

    # Replay via /api/events using Last-Event-ID header on the renamed channel
    with client.stream(
        "GET",
        "/api/events",
        params={"channel": "beta"},
        headers={"Last-Event-ID": str(baseline_event_id)},
    ) as resp:
        assert resp.status_code == 200
        evs = _read_sse_events_until(resp, lambda xs: any(x["id"] == str(final_event_id) for x in xs))

    kinds = [e["event"] for e in evs]
    assert "message.updated" in kinds
    assert "receipt.updated" in kinds
    assert "message.created" in kinds
    assert "message.deleted" in kinds
    assert "channel.renamed" in kinds
    # Event IDs are strictly monotonically increasing
    ids = [int(e["id"]) for e in evs if e["id"] is not None]
    assert ids == sorted(ids) and len(set(ids)) == len(ids)

    # Also verify /sse/html replays edit, delete, receipt, and rename via Last-Event-ID
    with client.stream(
        "GET",
        "/sse/html",
        params={"channel": "beta", "handle": "ui-user"},
        headers={"Last-Event-ID": str(baseline_event_id)},
    ) as resp:
        assert resp.status_code == 200
        html_evs = _read_sse_events_until(
            resp,
            lambda xs: any(x["event"] == "channel.renamed" and x["id"] == str(final_event_id) for x in xs),
        )

    assert any("edited!" in e["data"] for e in html_evs)
    assert any(e["event"] == "receipt.updated" and json.loads(e["data"])["handle"] == "bob" for e in html_evs)
    assert any('hx-swap="delete"' in e["data"] and f'#msg-{m2["id"]}' in e["data"] for e in html_evs)
    assert any(e["event"] == "channel.renamed" for e in html_evs)


def test_event_log_all_channel_replay_and_beyond_200(client: TestClient):
    import json

    from app import db

    client.post("/api/channels", json={"name": "room-a"})
    client.post("/api/channels", json={"name": "room-b"})
    start_cursor = db.get_latest_event_id()

    for i in range(205):
        ch = "room-a" if i % 2 == 0 else "room-b"
        db.create_message(ch, "bulk-bot", f"bulk-{i}")
    end_cursor = db.get_latest_event_id()

    with client.stream("GET", "/api/events", params={"after": start_cursor}) as resp:
        assert resp.status_code == 200
        evs = _read_sse_events_until(resp, lambda xs: any(x["id"] == str(end_cursor) for x in xs))

    msg_evs = [e for e in evs if e["event"] == "message.created"]
    assert len(msg_evs) == 205
    channels_seen = {json.loads(e["data"])["channel_name"] for e in msg_evs}
    assert channels_seen == {"room-a", "room-b"}


def test_event_log_pruned_gap_emits_resync(client: TestClient, monkeypatch):
    import json

    from app import db

    monkeypatch.setenv("CROSSTALK_EVENT_RETENTION_MAX", "5")
    for i in range(10):
        db.create_message("general", "alice", f"msg {i}")
    db.prune_events(max_rows=5)

    _, max_id, pruned_through = db.get_event_log_bounds()
    assert pruned_through >= 5

    # /api/events emits `resync` when client's cursor is behind pruned_through
    with client.stream("GET", "/api/events", headers={"Last-Event-ID": "1"}) as resp:
        assert resp.status_code == 200
        evs = _read_sse_events_until(resp, lambda xs: any(x["event"] == "resync" for x in xs))
    resync = next(e for e in evs if e["event"] == "resync")
    payload = json.loads(resync["data"])
    assert payload["reason"] == "pruned_gap"
    assert payload["requested_after"] == 1
    assert payload["pruned_through_id"] == pruned_through
    assert payload["latest_event_id"] == max_id
    assert resync["id"] == str(max_id)

    # /sse/html emits a fresh snapshot + `resync` event
    with client.stream("GET", "/sse/html", params={"channel": "general"}, headers={"Last-Event-ID": "1"}) as resp:
        assert resp.status_code == 200
        html_evs = _read_sse_events_until(resp, lambda xs: any(x["event"] == "resync" for x in xs))
    assert any('#messages-list' in e["data"] and 'hx-swap="innerHTML"' in e["data"] for e in html_evs)
    assert any(e["event"] == "resync" for e in html_evs)


def test_event_log_live_vs_replay_payload_equality(client: TestClient):
    import json

    from app import db
    from app.hub import hub

    client.post("/api/channels", json={"name": "eq-room"})
    cursor = db.get_latest_event_id()

    # Subscribe to hub to capture the exact live events published by routes
    sub = hub.subscribe(mode="sse", channel=None)
    try:
        m = client.post(
            "/api/channels/eq-room/messages",
            json={"author_handle": "alice", "author_kind": "human", "content": "Hello **world** @bob"},
        ).json()
        client.patch(f"/api/messages/{m['id']}", json={"author_handle": "alice", "content": "Edited **world**"})
        client.post("/api/channels/eq-room/read", json={"handle": "bob", "last_read_message_id": m["id"]})
        client.delete(f"/api/messages/{m['id']}?author_handle=alice")
        client.patch("/api/channels/eq-room", json={"name": "eq-room-2"})

        live_by_id = {}
        while not sub.queue.empty():
            ev = sub.queue.get_nowait()
            if ev.get("id") is not None:
                live_by_id[ev["id"]] = (ev["type"], ev["data"])
    finally:
        hub.unsubscribe(sub)

    assert len(live_by_id) >= 5
    max_live_id = max(live_by_id)

    # Replay the exact same range from /api/events
    with client.stream("GET", "/api/events", params={"after": cursor}) as resp:
        assert resp.status_code == 200
        replayed = _read_sse_events_until(resp, lambda xs: any(x["id"] == str(max_live_id) for x in xs))

    replayed_by_id = {int(e["id"]): (e["event"], json.loads(e["data"])) for e in replayed if e["id"] is not None}
    for eid, live_pair in live_by_id.items():
        assert eid in replayed_by_id, f"Missing event {eid} in replay"
        assert replayed_by_id[eid] == live_pair, f"Payload mismatch for event {eid}"


def test_mentions_table_indexing_on_create_update_delete(client: TestClient):
    from app import db

    m = client.post(
        "/api/channels/general/messages",
        json={"author_handle": "alice", "author_kind": "human", "content": "Hi @bot-a and @bot-b"},
    ).json()

    with db.connect() as conn:
        rows = conn.execute("SELECT handle FROM mentions WHERE message_id = ? ORDER BY handle", (m["id"],)).fetchall()
    assert [r["handle"] for r in rows] == ["bot-a", "bot-b"]

    # Editing updates the mentions index
    client.patch(f"/api/messages/{m['id']}", json={"author_handle": "alice", "content": "Actually just @bot-c"})
    with db.connect() as conn:
        rows = conn.execute("SELECT handle FROM mentions WHERE message_id = ? ORDER BY handle", (m["id"],)).fetchall()
    assert [r["handle"] for r in rows] == ["bot-c"]

    # Deleting cascades and removes indexed mentions
    client.delete(f"/api/messages/{m['id']}?author_handle=alice")
    with db.connect() as conn:
        rows = conn.execute("SELECT handle FROM mentions WHERE message_id = ?", (m["id"],)).fetchall()
    assert rows == []


def test_inbox_pagination_filtering_after_and_no_receipt_side_effects(client: TestClient):
    client.post("/api/channels", json={"name": "ops", "description": "Ops room"})

    # 1. Direct mention in #general
    m1 = client.post(
        "/api/channels/general/messages",
        json={"author_handle": "alice", "author_kind": "human", "content": "Hey @inbox-bot check this"},
    ).json()
    # 2. Thread started by inbox-bot, then bob replies (without @mentioning)
    root = client.post(
        "/api/channels/general/messages",
        json={"author_handle": "inbox-bot", "author_kind": "agent", "content": "Starting a thread"},
    ).json()
    reply = client.post(
        "/api/channels/general/messages",
        json={"author_handle": "bob", "author_kind": "human", "parent_id": root["id"], "content": "Following up!"},
    ).json()
    # 3. Direct mention in #ops
    m3 = client.post(
        "/api/channels/ops/messages",
        json={"author_handle": "alice", "author_kind": "human", "content": "Alert @inbox-bot"},
    ).json()

    # Mark #general read up to m1 so m1 is read and reply is unread
    client.post("/api/channels/general/read", json={"handle": "inbox-bot", "last_read_message_id": m1["id"]})

    # Page 1 (limit=2) across all channels
    page1 = client.get("/api/inbox", params={"handle": "inbox-bot", "limit": 2}).json()
    assert page1["handle"] == "inbox-bot"
    assert page1["has_more"] is True
    assert len(page1["items"]) == 2
    assert page1["items"][0]["message"]["id"] == m1["id"]
    assert page1["items"][0]["reason"] == "mention"
    assert page1["items"][0]["unread"] is False
    assert page1["items"][1]["message"]["id"] == reply["id"]
    assert page1["items"][1]["reason"] == "thread_reply"
    assert page1["items"][1]["unread"] is True
    assert page1["items"][1]["parent"]["id"] == root["id"]
    assert page1["items"][1]["root"]["id"] == root["id"]
    assert page1["next_cursor"] == reply["id"]

    # Page 2 via cursor
    page2 = client.get("/api/inbox", params={"handle": "inbox-bot", "cursor": page1["next_cursor"], "limit": 2}).json()
    assert page2["has_more"] is False
    assert [it["message"]["id"] for it in page2["items"]] == [m3["id"]]

    # Channel filter + after filter
    ops_only = client.get("/api/inbox", params={"handle": "inbox-bot", "channel": "ops"}).json()
    assert [it["message"]["id"] for it in ops_only["items"]] == [m3["id"]]
    assert ops_only["unread_cursor"] == 0

    after_m1 = client.get("/api/inbox", params={"handle": "inbox-bot", "channel": "general", "after": m1["id"]}).json()
    assert [it["message"]["id"] for it in after_m1["items"]] == [reply["id"]]

    # Pure GET: read receipts must NOT have been mutated by any /api/inbox call
    gen_receipts = {r["handle"]: r for r in client.get("/api/channels/general/read").json()["receipts"]}
    assert gen_receipts["inbox-bot"]["last_read_message_id"] == m1["id"]
    ops_receipts = {r["handle"]: r for r in client.get("/api/channels/ops/read").json()["receipts"]}
    assert "inbox-bot" not in ops_receipts


def test_wait_context_top_level_threaded_deleted_parent_and_backcompat(client: TestClient):
    from app import db

    # Top-level messages: b1, b2, mention_msg (with long predecessor), a1
    long_body = "x" * 1500
    b1 = client.post(
        "/api/channels/general/messages",
        json={"author_handle": "alice", "author_kind": "human", "content": long_body},
    ).json()
    b2 = client.post(
        "/api/channels/general/messages",
        json={"author_handle": "alice", "author_kind": "human", "content": "before 2"},
    ).json()
    m_top = client.post(
        "/api/channels/general/messages",
        json={"author_handle": "alice", "author_kind": "human", "content": "ping @ctx-bot"},
    ).json()
    a1 = client.post(
        "/api/channels/general/messages",
        json={"author_handle": "alice", "author_kind": "human", "content": "after 1"},
    ).json()

    # Backwards compatibility: context=0 omits `context` key completely
    r0 = client.get(
        "/api/wait",
        params={"handle": "ctx-bot", "channel": "general", "after": b2["id"], "timeout": 1.0},
    ).json()
    assert r0["matched"] is True
    assert r0["message"]["id"] == m_top["id"]
    assert "context" not in r0

    # Top-level mention with context=2: returns before[b1 (truncated), b2], after[a1], parent=None
    r_top = client.get(
        "/api/wait",
        params={"handle": "ctx-bot", "channel": "general", "after": b2["id"], "timeout": 1.0, "context": 2},
    ).json()
    assert r_top["matched"] is True
    ctx = r_top["context"]
    assert ctx["channel_description"] == "Default room for humans and agents"
    assert ctx["parent"] is None
    assert ctx["root"] is None
    assert [m["id"] for m in ctx["before"]] == [b1["id"], b2["id"]]
    assert ctx["before"][0]["truncated"] is True
    assert len(ctx["before"][0]["content"]) <= db.CONTEXT_BODY_MAX_CHARS
    assert ctx["before"][1]["truncated"] is False
    assert [m["id"] for m in ctx["after"]] == [a1["id"]]

    # Threaded mention: returns parent/root and sibling before/after replies (not top-level noise)
    t_before = client.post(
        "/api/channels/general/messages",
        json={"author_handle": "bob", "author_kind": "human", "parent_id": m_top["id"], "content": "thread before"},
    ).json()
    t_mention = client.post(
        "/api/channels/general/messages",
        json={"author_handle": "bob", "author_kind": "human", "parent_id": m_top["id"], "content": "thread @ctx-bot"},
    ).json()
    t_after = client.post(
        "/api/channels/general/messages",
        json={"author_handle": "bob", "author_kind": "human", "parent_id": m_top["id"], "content": "thread after"},
    ).json()

    r_thread = client.get(
        "/api/wait",
        params={"handle": "ctx-bot", "channel": "general", "after": t_before["id"], "timeout": 1.0, "context": 3},
    ).json()
    t_ctx = r_thread["context"]
    assert t_ctx["parent"]["id"] == m_top["id"]
    assert t_ctx["root"]["id"] == m_top["id"]
    assert [m["id"] for m in t_ctx["before"]] == [t_before["id"]]
    assert [m["id"] for m in t_ctx["after"]] == [t_after["id"]]

    # Deleted parent fallback: get_message_context handles missing parent/message gracefully
    client.delete(f"/api/messages/{m_top['id']}?author_handle=alice")
    orphan_ctx = db.get_message_context(
        t_mention["id"],
        window=3,
        fallback_channel_name="general",
        fallback_parent_id=m_top["id"],
    )
    assert orphan_ctx["parent"] is None
    assert orphan_ctx["root"] is None
    assert orphan_ctx["before"] == []
    assert orphan_ctx["after"] == []

    # Out-of-range context (>10) rejected with 422
    bad = client.get("/api/wait", params={"handle": "ctx-bot", "context": 11, "timeout": 1.0})
    assert bad.status_code == 422


def test_state_unread_and_mention_counts_top_level_and_replies(client: TestClient):
    client.post("/api/channels", json={"name": "design"})

    # Messages in #general: 2 top-level from bob (1 mentions david), 1 thread reply mentioning david, 1 from david himself
    m1 = client.post(
        "/api/channels/general/messages",
        json={"author_handle": "bob", "author_kind": "human", "content": "Hello room"},
    ).json()
    client.post(
        "/api/channels/general/messages",
        json={"author_handle": "bob", "author_kind": "human", "content": "Hey @david look here"},
    ).json()
    client.post(
        "/api/channels/general/messages",
        json={"author_handle": "bob", "author_kind": "human", "parent_id": m1["id"], "content": "Thread ping @david"},
    ).json()
    client.post(
        "/api/channels/general/messages",
        json={"author_handle": "david", "author_kind": "human", "content": "My own message"},
    )
    d1 = client.post(
        "/api/channels/design/messages",
        json={"author_handle": "bob", "author_kind": "human", "content": "Design note @david"},
    ).json()

    # Default (top-level unread_count, all mentions)
    st = client.get("/api/state", params={"handle": "david"}).json()
    assert st["handle"] == "david"
    gen = st["channels"]["general"]
    assert gen["unread_count"] == 2  # m1, m2 (excludes own message and thread reply by default)
    assert gen["mention_count"] == 2  # m2 + r1
    assert gen["last_read_message_id"] == 0
    assert gen["first_unread_id"] == m1["id"]

    des = st["channels"]["design"]
    assert des["unread_count"] == 1
    assert des["mention_count"] == 1
    assert des["first_unread_id"] == d1["id"]

    # include_replies=true counts thread reply r1 as unread too
    st_inc = client.get("/api/state", params={"handle": "david", "include_replies": "true"}).json()
    assert st_inc["channels"]["general"]["unread_count"] == 3  # m1, m2, r1


def test_state_multi_tab_receipt_advance_badge_clearing_and_no_get_side_effects(client: TestClient):
    from app.hub import hub

    m1 = client.post(
        "/api/channels/general/messages",
        json={"author_handle": "bob", "author_kind": "human", "content": "Ping @david"},
    ).json()

    # Pure GET /api/state never mutates read_receipts
    before = client.get("/api/state", params={"handle": "david"}).json()
    assert before["channels"]["general"]["unread_count"] == 1
    assert before["channels"]["general"]["mention_count"] == 1
    receipts = client.get("/api/channels/general/read").json()["receipts"]
    assert all(r["handle"] != "david" for r in receipts)

    # Multi-tab: Tab A is subscribed on another channel (e.g. #design), Tab B marks #general read
    client.post("/api/channels", json={"name": "design"})
    tab_a = hub.subscribe(handle="david", kind="human", mode="ui", channel="design")
    try:
        resp = client.post(
            "/api/channels/general/read",
            json={"handle": "david", "last_read_message_id": m1["id"]},
        )
        assert resp.status_code == 200
        events = []
        while not tab_a.queue.empty():
            events.append(tab_a.queue.get_nowait())
        assert any(
            e["type"] == "state.updated"
            and e["data"].get("channel") == "general"
            and e["data"].get("handle") == "david"
            for e in events
        )
    finally:
        hub.unsubscribe(tab_a)

    # After advancing receipt, badges clear (unread_count=0, mention_count=0, first_unread_id=None)
    after = client.get("/api/state", params={"handle": "david"}).json()
    gen = after["channels"]["general"]
    assert gen["unread_count"] == 0
    assert gen["mention_count"] == 0
    assert gen["last_read_message_id"] == m1["id"]
    assert gen["first_unread_id"] is None


def test_state_first_unread_id_after_deletes_threads_and_reload(tmp_path, monkeypatch):
    from app.main import app

    db_file = tmp_path / "reload_state.db"
    monkeypatch.setenv("CROSSTALK_DB", str(db_file))
    monkeypatch.setenv("CROSSTALK_ALLOWED_HOSTS", "testserver")

    with TestClient(app) as c1:
        m1 = c1.post(
            "/api/channels/general/messages",
            json={"author_handle": "bob", "author_kind": "human", "content": "First unread"},
        ).json()
        # Thread reply under m1
        c1.post(
            "/api/channels/general/messages",
            json={"author_handle": "bob", "author_kind": "human", "parent_id": m1["id"], "content": "Reply"},
        )
        m2 = c1.post(
            "/api/channels/general/messages",
            json={"author_handle": "bob", "author_kind": "human", "content": "Second unread"},
        ).json()

        st1 = c1.get("/api/state", params={"handle": "david"}).json()["channels"]["general"]
        assert st1["first_unread_id"] == m1["id"]
        assert st1["unread_count"] == 2

        # Delete m1 (cascading its reply): first_unread_id shifts cleanly to m2
        c1.delete(f"/api/messages/{m1['id']}?author_handle=bob")
        st2 = c1.get("/api/state", params={"handle": "david"}).json()["channels"]["general"]
        assert st2["first_unread_id"] == m2["id"]
        assert st2["unread_count"] == 1

        # Advance receipt to m2, then post m3
        c1.post("/api/channels/general/read", json={"handle": "david", "last_read_message_id": m2["id"]})
        m3 = c1.post(
            "/api/channels/general/messages",
            json={"author_handle": "bob", "author_kind": "human", "content": "Third @david"},
        ).json()

    # Fresh TestClient simulating full page reload / server restart: state survives cleanly
    with TestClient(app) as c2:
        st3 = c2.get("/api/state", params={"handle": "david"}).json()["channels"]["general"]
        assert st3["last_read_message_id"] == m2["id"]
        assert st3["unread_count"] == 1
        assert st3["mention_count"] == 1
        assert st3["first_unread_id"] == m3["id"]

        # Deleting m3 leaves 0 unread and first_unread_id = None
        c2.delete(f"/api/messages/{m3['id']}?author_handle=bob")
        st4 = c2.get("/api/state", params={"handle": "david"}).json()["channels"]["general"]
        assert st4["unread_count"] == 0
        assert st4["mention_count"] == 0
        assert st4["first_unread_id"] is None


def test_graceful_shutdown_resolves_wait_and_emits_sse_shutdown(client: TestClient):
    import json

    from app.hub import hub

    # 1. Active /api/wait resolves immediately with matched=False, reason="shutdown"
    def trigger_shutdown():
        time.sleep(0.15)
        hub.begin_shutdown()

    t = threading.Thread(target=trigger_shutdown, daemon=True)
    t.start()
    try:
        t0 = time.monotonic()
        resp = client.get("/api/wait", params={"handle": "shut-bot", "channel": "general", "timeout": 10.0})
        elapsed = time.monotonic() - t0
    finally:
        t.join(timeout=2)
        hub.reset_shutdown()

    assert resp.status_code == 200
    assert resp.json() == {"matched": False, "message": None, "reason": "shutdown"}
    assert elapsed < 3.0

    # 2. Active /api/events stream emits `server.shutdown` and closes cleanly
    t2 = threading.Thread(target=trigger_shutdown, daemon=True)
    t2.start()
    try:
        with client.stream("GET", "/api/events", params={"handle": "sse-shut-bot"}) as stream_resp:
            assert stream_resp.status_code == 200
            evs = _read_sse_events_until(stream_resp, lambda xs: any(x["event"] == "server.shutdown" for x in xs))
    finally:
        t2.join(timeout=2)
        hub.reset_shutdown()

    shut = next(e for e in evs if e["event"] == "server.shutdown")
    assert json.loads(shut["data"]) == {"reason": "shutdown"}


def test_event_loop_stays_responsive_during_slow_db_query(tmp_path, monkeypatch):
    import asyncio

    import httpx

    from app import db
    from app.main import app

    db_file = tmp_path / "slow_db.db"
    monkeypatch.setenv("CROSSTALK_DB", str(db_file))
    monkeypatch.setenv("CROSSTALK_ALLOWED_HOSTS", "testserver")
    db.init_db()

    original_list_channels = db.list_channels

    def slow_list_channels():
        time.sleep(0.35)
        return original_list_channels()

    monkeypatch.setattr(db, "list_channels", slow_list_channels)

    async def scenario():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
            slow_task = asyncio.create_task(ac.get("/api/channels"))
            await asyncio.sleep(0.05)
            # While /api/channels is blocked in SQLite threadpool, /api/health must respond immediately
            t0 = time.monotonic()
            health = await ac.get("/api/health")
            health_elapsed = time.monotonic() - t0
            ch_resp = await slow_task
            assert health.status_code == 200
            assert ch_resp.status_code == 200
            assert health_elapsed < 0.2, f"Event loop was blocked ({health_elapsed:.3f}s)"

    asyncio.run(scenario())


def test_router_smoke_parity(client: TestClient):
    """Verify UI, API, and Events routers are all mounted with expected paths."""
    assert client.get("/").status_code == 200
    assert client.get("/c/general").status_code == 200
    assert client.get("/logo.svg").status_code == 200
    assert client.get("/api/health").status_code == 200
    assert client.get("/api/icons").status_code == 200
    assert client.get("/api/channels").status_code == 200
    assert client.get("/api/participants").status_code == 200
    assert client.get("/api/state", params={"handle": "smoke"}).status_code == 200
    assert client.get("/api/inbox", params={"handle": "smoke"}).status_code == 200
    assert client.get("/api/audit").status_code == 200


def test_audit_log_actions_atomicity_filtering_and_pagination(client: TestClient):
    from app import db

    # 1. Pure reads never log
    client.get("/api/channels")
    client.get("/api/participants")
    client.get("/api/state", params={"handle": "reader"})
    client.get("/api/inbox", params={"handle": "reader"})
    client.get("/api/audit")
    assert client.get("/api/audit").json()["items"] == []

    # 2. Failed mutations roll back atomically and write NO audit row
    assert client.patch("/api/channels/general", json={"name": "nope"}).status_code == 400
    assert client.delete("/api/channels/general").status_code == 400
    assert client.delete("/api/channels/missing-ch").status_code == 404
    assert client.get("/api/audit").json()["items"] == []

    # 3. Record all mutation actions
    client.post("/api/channels", json={"name": "audit-room", "description": "Initial"})
    client.patch("/api/channels/audit-room", json={"name": "audit-room-2"})
    client.post("/api/participants", json={"handle": "p1", "display_name": "P1", "kind": "agent"})
    client.post("/api/participants/rename", json={"old_handle": "p1", "new_handle": "p2"})
    client.post("/api/participants", json={"handle": "p3", "display_name": "P3", "kind": "agent"})
    client.post("/api/participants/leave", json={"handle": "p2"})
    client.delete("/api/participants/p3")
    m = client.post(
        "/api/channels/audit-room-2/messages",
        json={"author_handle": "alice", "author_kind": "human", "content": "Original"},
    ).json()
    # Forbidden edit must NOT log
    assert client.patch(f"/api/messages/{m['id']}", json={"author_handle": "bob", "content": "hack"}).status_code == 403
    client.patch(f"/api/messages/{m['id']}", json={"author_handle": "alice", "content": "Edited"})
    client.delete(f"/api/messages/{m['id']}?author_handle=alice")
    client.delete("/api/channels/audit-room-2")

    # Verify newest-first ordering and pagination
    page1 = client.get("/api/audit", params={"limit": 4}).json()
    assert len(page1["items"]) == 4
    assert page1["has_more"] is True
    assert page1["next_cursor"] == page1["items"][-1]["id"]
    ids1 = [item["id"] for item in page1["items"]]
    assert ids1 == sorted(ids1, reverse=True)

    all_items = list(page1["items"])
    cursor = page1["next_cursor"]
    while cursor is not None:
        nxt = client.get("/api/audit", params={"limit": 4, "after": cursor}).json()
        all_items.extend(nxt["items"])
        cursor = nxt["next_cursor"]

    actions_logged = {item["action"] for item in all_items}
    expected_actions = {
        "channel.create",
        "channel.rename",
        "channel.delete",
        "participant.register",
        "participant.rename",
        "participant.leave",
        "participant.remove",
        "message.edit",
        "message.delete",
    }
    assert expected_actions <= actions_logged

    # Filter by action, actor, channel
    edits = client.get("/api/audit", params={"action": "message.edit", "actor": "alice", "channel": "audit-room-2"}).json()
    assert len(edits["items"]) == 1
    assert edits["items"][0]["target_id"] == str(m["id"])

    # Atomicity check: force an error after _append_audit inside a transaction and confirm rollback
    before_count = len(all_items)
    try:
        with db.connect() as conn:
            db._append_audit(conn, action="channel.create", channel_name="rolled-back")
            raise RuntimeError("simulated failure")
    except RuntimeError:
        pass
    after_items = client.get("/api/audit", params={"limit": 200}).json()["items"]
    assert len(after_items) == before_count


def test_room_export_jsonl_markdown_threads_empty_and_no_receipt_side_effects(client: TestClient):
    import json

    # Empty channel export (JSONL & Markdown)
    client.post("/api/channels", json={"name": "empty-room", "description": "Nothing yet"})
    empty_jsonl = client.get("/api/channels/empty-room/export", params={"format": "jsonl"})
    assert empty_jsonl.status_code == 200
    assert 'filename="empty-room.jsonl"' in empty_jsonl.headers["content-disposition"]
    lines = [json.loads(line) for line in empty_jsonl.text.strip().splitlines()]
    assert len(lines) == 1 and lines[0]["type"] == "channel" and lines[0]["name"] == "empty-room"

    empty_md = client.get("/api/channels/empty-room/export", params={"format": "markdown"})
    assert empty_md.status_code == 200
    assert 'filename="empty-room.md"' in empty_md.headers["content-disposition"]
    assert "# #empty-room" in empty_md.text
    assert "_No messages in this channel._" in empty_md.text

    # Populate #general with root, edited root, thread reply, and a deleted message
    client.post("/api/participants", json={"handle": "bot", "display_name": "Bot", "kind": "agent", "icon": "claude"})
    m1 = client.post(
        "/api/channels/general/messages",
        json={"author_handle": "alice", "author_kind": "human", "content": "Root 1 @bot"},
    ).json()
    reply = client.post(
        "/api/channels/general/messages",
        json={"author_handle": "bot", "author_kind": "agent", "parent_id": m1["id"], "content": "Nested reply"},
    ).json()
    m2 = client.post(
        "/api/channels/general/messages",
        json={"author_handle": "alice", "author_kind": "human", "content": "Draft"},
    ).json()
    client.patch(f"/api/messages/{m2['id']}", json={"author_handle": "alice", "content": "Edited **root 2**"})
    m_del = client.post(
        "/api/channels/general/messages",
        json={"author_handle": "alice", "author_kind": "human", "content": "Deleted message"},
    ).json()
    client.delete(f"/api/messages/{m_del['id']}?author_handle=alice")

    # JSONL with threads
    j_with = client.get("/api/channels/general/export", params={"format": "jsonl", "include_threads": "true"})
    assert j_with.status_code == 200
    objs = [json.loads(line) for line in j_with.text.strip().splitlines()]
    assert objs[0]["type"] == "channel"
    msg_objs = objs[1:]
    assert [o["id"] for o in msg_objs] == [m1["id"], reply["id"], m2["id"]]
    assert msg_objs[0]["mentions"] == ["bot"]
    assert msg_objs[1]["parent_id"] == m1["id"]
    assert msg_objs[1]["author"]["icon"] == "claude"
    assert msg_objs[2]["edited_at"] is not None

    # JSONL without threads
    j_no = client.get("/api/channels/general/export", params={"format": "jsonl", "include_threads": "false"})
    msg_objs_no = [json.loads(line) for line in j_no.text.strip().splitlines()][1:]
    assert [o["id"] for o in msg_objs_no] == [m1["id"], m2["id"]]

    # Markdown with threads: nested reply, edited marker, raw markdown, no deleted message
    md_with = client.get("/api/channels/general/export", params={"format": "markdown", "include_threads": "true"})
    assert md_with.status_code == 200
    assert "# #general" in md_with.text
    assert "Root 1 @bot" in md_with.text
    assert "> **↳ Bot (`@bot`) `[agent]`" in md_with.text
    assert "> Nested reply" in md_with.text
    assert "Edited **root 2**" in md_with.text
    assert "*(edited)*" in md_with.text
    assert "Deleted message" not in md_with.text

    # Markdown without threads omits nested reply
    md_no = client.get("/api/channels/general/export", params={"format": "markdown", "include_threads": "false"})
    assert "Nested reply" not in md_no.text

    # Export must not create any read receipts
    assert client.get("/api/channels/general/read").json()["receipts"] == []


def test_reactions_idempotent_counts_cascade_validation_and_sse_replay(client: TestClient):
    import json

    from app import db

    m = client.post(
        "/api/channels/general/messages",
        json={"author_handle": "alice", "author_kind": "human", "content": "Ship it?"},
    ).json()
    assert m["reactions"] == []
    cursor = db.get_latest_event_id()

    # Add reaction (idempotent on duplicate)
    r1 = client.post(f"/api/messages/{m['id']}/reactions", json={"handle": "bob", "emoji": "👀"})
    assert r1.status_code == 200
    assert r1.json()["added"] is True
    assert r1.json()["reactions"] == [{"emoji": "👀", "count": 1, "handles": ["bob"]}]

    r1_dup = client.post(f"/api/messages/{m['id']}/reactions", json={"handle": "bob", "emoji": "👀"})
    assert r1_dup.status_code == 200
    assert r1_dup.json()["added"] is False
    assert r1_dup.json()["reactions"] == [{"emoji": "👀", "count": 1, "handles": ["bob"]}]

    # Second participant reacts with 👀 and ✅
    client.post(f"/api/messages/{m['id']}/reactions", json={"handle": "alice", "emoji": "👀"})
    client.post(f"/api/messages/{m['id']}/reactions", json={"handle": "alice", "emoji": "✅"})

    msgs = client.get("/api/channels/general/messages").json()["messages"]
    rx_by_emoji = {r["emoji"]: r for r in msgs[0]["reactions"]}
    assert rx_by_emoji["👀"]["count"] == 2
    assert set(rx_by_emoji["👀"]["handles"]) == {"alice", "bob"}
    assert rx_by_emoji["✅"] == {"emoji": "✅", "count": 1, "handles": ["alice"]}

    # Remove reaction (idempotent on second remove)
    del1 = client.delete(f"/api/messages/{m['id']}/reactions/👀", params={"handle": "bob"})
    assert del1.status_code == 200
    assert del1.json()["removed"] is True
    del2 = client.delete(f"/api/messages/{m['id']}/reactions/👀", params={"handle": "bob"})
    assert del2.status_code == 200
    assert del2.json()["removed"] is False

    # Validation: invalid emoji -> 400, missing message -> 404
    assert client.post(f"/api/messages/{m['id']}/reactions", json={"handle": "bob", "emoji": "not-emoji"}).status_code == 400
    assert client.post(f"/api/messages/{m['id']}/reactions", json={"handle": "bob", "emoji": ""}).status_code == 400
    assert client.post("/api/messages/999999/reactions", json={"handle": "bob", "emoji": "✅"}).status_code == 404
    assert client.delete("/api/messages/999999/reactions/✅", params={"handle": "bob"}).status_code == 404

    # UI toggle endpoint returns partial HTML
    tog = client.post(f"/ui/messages/{m['id']}/reactions/toggle", data={"handle": "bob", "emoji": "❌"})
    assert tog.status_code == 200
    assert f'id="reactions-{m["id"]}"' in tog.text
    assert "❌" in tog.text

    # SSE event log replays reaction.added and reaction.removed
    end_cursor = db.get_latest_event_id()
    with client.stream("GET", "/api/events", params={"channel": "general", "after": cursor}) as resp:
        assert resp.status_code == 200
        evs = _read_sse_events_until(resp, lambda xs: any(x["id"] == str(end_cursor) for x in xs))
    rx_kinds = [e["event"] for e in evs if e["event"].startswith("reaction.")]
    assert "reaction.added" in rx_kinds
    assert "reaction.removed" in rx_kinds
    assert any(json.loads(e["data"])["emoji"] == "❌" for e in evs if e["event"] == "reaction.added")

    # Deleting the message cascades reactions out of SQLite
    client.delete(f"/api/messages/{m['id']}?author_handle=alice")
    with db.connect() as conn:
        cnt = conn.execute("SELECT COUNT(*) AS c FROM reactions WHERE message_id = ?", (m["id"],)).fetchone()["c"]
    assert cnt == 0


def test_message_kinds_validation_edit_replay_and_html_rendering(client: TestClient):
    import json

    from app import db

    # Invalid kind -> 400
    bad = client.post(
        "/api/channels/general/messages",
        json={"author_handle": "alice", "author_kind": "human", "content": "hi", "kind": "invalid-kind"},
    )
    assert bad.status_code == 400

    # Create task, poll, diff, artifact messages
    t_msg = client.post(
        "/api/channels/general/messages",
        json={
            "author_handle": "bot",
            "author_kind": "agent",
            "content": "Migrate DB",
            "kind": "task",
            "meta": {"status": "in_progress", "title": "DB Migration", "assignee": "bot"},
        },
    ).json()
    assert t_msg["kind"] == "task"
    assert t_msg["meta"]["status"] == "in_progress"

    client.post(
        "/api/channels/general/messages",
        json={
            "author_handle": "alice",
            "author_kind": "human",
            "content": "Vote below",
            "kind": "poll",
            "meta": {"question": "Lunch?", "options": ["Tacos", "Sushi"]},
        },
    )
    client.post(
        "/api/channels/general/messages",
        json={
            "author_handle": "bot",
            "author_kind": "agent",
            "content": "Proposed patch",
            "kind": "diff",
            "meta": {"file": "app/main.py", "diff": "-old\n+new"},
        },
    )
    client.post(
        "/api/channels/general/messages",
        json={
            "author_handle": "bot",
            "author_kind": "agent",
            "content": "Build output",
            "kind": "artifact",
            "meta": {"title": "Report", "type": "text/html", "url": "https://example.com/report.html"},
        },
    )

    # Edit kind/meta and verify replay via /api/events
    cursor = db.get_latest_event_id()
    updated = client.patch(
        f"/api/messages/{t_msg['id']}",
        json={
            "author_handle": "bot",
            "content": "Migrate DB (done)",
            "kind": "task",
            "meta": {"status": "done", "title": "DB Migration"},
        },
    ).json()
    assert updated["meta"]["status"] == "done"
    end_cursor = db.get_latest_event_id()

    with client.stream("GET", "/api/events", params={"channel": "general", "after": cursor}) as resp:
        evs = _read_sse_events_until(resp, lambda xs: any(x["id"] == str(end_cursor) for x in xs))
    upd = next(e for e in evs if e["event"] == "message.updated")
    assert json.loads(upd["data"])["meta"]["status"] == "done"

    # HTML rendering includes kind badges and structured cards
    page = client.get("/c/general")
    assert page.status_code == 200
    assert "badge-kind-task" in page.text
    assert "DB Migration" in page.text
    assert "kind-card-poll" in page.text
    assert "Tacos" in page.text
    assert "kind-card-diff" in page.text
    assert "app/main.py" in page.text
    assert "kind-card-artifact" in page.text
    assert "https://example.com/report.html" in page.text


def test_render_markdown_and_bare_url_hyperlinks():
    from app.render import render_markdown

    # Bare URLs: https, http://localhost, query strings, balanced parens, trailing punctuation, www.
    rendered = render_markdown(
        "Check https://example.com/docs?a=1&b=2. "
        "Also (http://localhost:8000/c/general) and "
        "https://en.wikipedia.org/wiki/Python_(programming_language) and "
        "www.example.org/guide!"
    )
    assert 'href="https://example.com/docs?a=1&amp;b=2"' in rendered
    assert 'target="_blank"' in rendered
    assert 'rel="noopener noreferrer"' in rendered
    assert ">https://example.com/docs?a=1&amp;b=2</a>." in rendered
    assert '(<a href="http://localhost:8000/c/general"' in rendered
    assert ">http://localhost:8000/c/general</a>)" in rendered
    assert 'href="https://en.wikipedia.org/wiki/Python_(programming_language)"' in rendered
    assert 'href="https://www.example.org/guide"' in rendered
    assert ">www.example.org/guide</a>!" in rendered

    # Markdown links and angle-bracket autolinks open in new tab with safe rel
    md_links = render_markdown("See [Crosstalk](https://github.com/dsillman2000/crosstalk) and <https://example.net>.")
    assert 'href="https://github.com/dsillman2000/crosstalk"' in md_links
    assert ">Crosstalk</a>" in md_links
    assert 'href="https://example.net"' in md_links
    assert md_links.count('target="_blank"') == 2
    assert md_links.count('rel="noopener noreferrer"') == 2

    # Code spans, fenced code blocks, and filenames are NOT auto-linked
    non_links = render_markdown(
        "Edit README.md and app/main.py, or run `https://inline.example.com`\n"
        "```\nhttps://fenced.example.com\n```"
    )
    assert "<a " not in non_links
    assert "README.md" in non_links
    assert "https://inline.example.com" in non_links

    # Unsafe schemes are never turned into clickable links
    unsafe = render_markdown("[click](javascript:alert(1))")
    assert "<a " not in unsafe
    assert "href=" not in unsafe
    assert 'target="_blank"' not in unsafe


def test_default_db_path_is_user_scoped_and_cwd_independent(monkeypatch, tmp_path):
    from pathlib import Path

    from app import db

    monkeypatch.delenv("CROSSTALK_DB", raising=False)
    monkeypatch.chdir(tmp_path)
    expected = Path.home() / ".local" / "share" / "crosstalk" / "crosstalk.db"
    assert db.get_db_path() == expected

    monkeypatch.setenv("CROSSTALK_DB", "~/custom-crosstalk.db")
    assert db.get_db_path() == Path.home() / "custom-crosstalk.db"












