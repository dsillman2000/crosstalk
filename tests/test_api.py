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
