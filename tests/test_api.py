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

    # Fetching messages with ?handle= advances that reader's receipt
    client.get("/api/channels/general/messages", params={"handle": "alice"})
    receipts = {r["handle"]: r for r in client.get("/api/channels/general/read").json()["receipts"]}
    assert receipts["alice"]["last_read_message_id"] == m2["id"]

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





