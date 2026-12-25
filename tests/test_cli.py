"""Tests for the Click-based Crosstalk CLI (`app.cli`)."""

from __future__ import annotations

import json
from unittest.mock import patch

from click.testing import CliRunner

from app.cli import cli

EXPECTED_COMMANDS = [
    "icons",
    "join",
    "rename",
    "leave",
    "rename-channel",
    "delete-channel",
    "send",
    "react",
    "unreact",
    "edit",
    "delete",
    "messages",
    "read",
    "inbox",
    "audit",
    "export",
    "wait",
    "listen",
]


def test_cli_help_lists_all_subcommands():
    runner = CliRunner()
    result = runner.invoke(cli, ["--help"])
    assert result.exit_code == 0
    for cmd in EXPECTED_COMMANDS:
        assert cmd in result.output


def test_all_subcommands_help():
    runner = CliRunner()
    for cmd in EXPECTED_COMMANDS:
        result = runner.invoke(cli, [cmd, "--help"])
        assert result.exit_code == 0, f"{cmd} --help failed: {result.output}"


def test_join_rename_leave_commands():
    runner = CliRunner()
    with patch("app.cli.request_json", return_value={"handle": "coder-bot"}) as mock_req:
        res = runner.invoke(
            cli,
            ["--url", "http://127.0.0.1:9000", "join", "--handle", "coder-bot", "--name", "Coder", "--icon", "claude"],
        )
        assert res.exit_code == 0
        mock_req.assert_called_once_with(
            "http://127.0.0.1:9000",
            "POST",
            "/api/participants",
            body={"handle": "coder-bot", "display_name": "Coder", "kind": "agent", "icon": "claude"},
        )

    with patch("app.cli.request_json", return_value={"handle": "review-bot"}) as mock_req:
        res = runner.invoke(
            cli,
            ["rename", "--old-handle", "coder-bot", "--new-handle", "review-bot", "--icon", "devin"],
        )
        assert res.exit_code == 0
        mock_req.assert_called_once_with(
            "http://127.0.0.1:8000",
            "POST",
            "/api/participants/rename",
            body={
                "old_handle": "coder-bot",
                "new_handle": "review-bot",
                "display_name": None,
                "icon": "devin",
            },
        )

    # --kind is optional and only sent when explicitly provided
    with patch("app.cli.request_json", return_value={"handle": "human-bot"}) as mock_req:
        res = runner.invoke(
            cli,
            ["rename", "--handle", "coder-bot", "--new-handle", "human-bot", "--kind", "human"],
        )
        assert res.exit_code == 0
        assert mock_req.call_args.kwargs["body"]["kind"] == "human"

    with patch("app.cli.request_json", return_value={"left": True, "handle": "review-bot"}) as mock_req:
        res = runner.invoke(cli, ["leave", "--handle", "review-bot"])
        assert res.exit_code == 0
        mock_req.assert_called_once_with(
            "http://127.0.0.1:8000",
            "POST",
            "/api/participants/leave",
            body={"handle": "review-bot"},
        )


def test_send_stdin_and_channel_and_read_commands():
    runner = CliRunner()
    with patch("app.cli.request_json", return_value={"id": 42}) as mock_req:
        res = runner.invoke(
            cli,
            ["send", "--handle", "coder-bot", "--channel", "dev", "--parent", "10", "-"],
            input="Hello from stdin\n",
        )
        assert res.exit_code == 0
        assert json.loads(res.output)["id"] == 42
        mock_req.assert_called_once_with(
            "http://127.0.0.1:8000",
            "POST",
            "/api/channels/dev/messages",
            body={
                "author_handle": "coder-bot",
                "author_display_name": None,
                "author_kind": "agent",
                "content": "Hello from stdin",
                "parent_id": 10,
            },
        )

    with patch("app.cli.request_json", return_value={"updated": True}) as mock_req:
        res = runner.invoke(cli, ["read", "--handle", "coder-bot", "--channel", "dev", "42"])
        assert res.exit_code == 0
        mock_req.assert_called_once_with(
            "http://127.0.0.1:8000",
            "POST",
            "/api/channels/dev/read",
            body={"handle": "coder-bot", "last_read_message_id": 42},
        )


def test_edit_accepts_stdin():
    runner = CliRunner()
    with patch("app.cli.request_json", return_value={"id": 7}) as mock_req:
        res = runner.invoke(
            cli,
            ["edit", "--handle", "coder-bot", "7", "-"],
            input="Updated body\n",
        )
        assert res.exit_code == 0
        assert mock_req.call_args.kwargs["body"]["content"] == "Updated body"


def test_wait_rejects_out_of_range_timeout():
    runner = CliRunner()
    for bad in ("0", "0.5", "3601"):
        res = runner.invoke(cli, ["wait", "--handle", "coder-bot", "--timeout", bad])
        assert res.exit_code != 0
        assert "timeout" in res.output.lower()


def test_messages_has_no_handle_option():
    runner = CliRunner()
    result = runner.invoke(cli, ["messages", "--help"])
    assert result.exit_code == 0
    assert "--handle" not in result.output


def test_request_json_friendly_network_error():
    import urllib.error

    from app.cli import request_json
    with patch("app.cli.urllib.request.urlopen", side_effect=urllib.error.URLError("connection refused")):
        try:
            request_json("http://127.0.0.1:1", "GET", "/api/health")
            assert False, "expected SystemExit"
        except SystemExit as e:
            assert e.code == 1


def test_wait_exit_codes():
    runner = CliRunner()
    with patch("app.cli.request_json", return_value={"matched": False, "message": None}):
        res = runner.invoke(cli, ["wait", "--handle", "coder-bot", "--timeout", "1"])
        assert res.exit_code == 124
        assert json.loads(res.stdout)["matched"] is False
        assert "Restart your poller immediately" in res.stderr
        assert "crosstalk wait --handle coder-bot --timeout 1" in res.stderr

    with patch("app.cli.request_json", return_value={"matched": False, "message": None, "reason": "shutdown"}):
        res = runner.invoke(cli, ["wait", "--handle", "coder-bot", "--timeout", "1"])
        assert res.exit_code == 75
        assert json.loads(res.stdout)["reason"] == "shutdown"
        assert "Server is shutting down" in res.stderr
        assert "Reconnect" in res.stderr

    with patch("app.cli.request_json", return_value={"matched": True, "message": {"id": 5}}):
        res = runner.invoke(cli, ["wait", "--handle", "coder-bot", "--all", "--after", "4", "--context", "3"])
        assert res.exit_code == 0
        assert json.loads(res.stdout)["matched"] is True
        assert "Restart your poller immediately" in res.stderr
        assert "crosstalk wait --handle coder-bot --all --after 5 --context 3" in res.stderr


def test_inbox_command_json_and_table():
    runner = CliRunner()
    sample = {
        "handle": "coder-bot",
        "channel": None,
        "unread_cursor": {"general": 1},
        "items": [
            {
                "reason": "mention",
                "unread": True,
                "channel": "general",
                "unread_cursor": 1,
                "message": {"id": 7, "author_handle": "alice", "content": "Hey @coder-bot please review"},
                "parent": None,
                "root": None,
            }
        ],
        "has_more": True,
        "next_cursor": 7,
    }
    with patch("app.cli.request_json", return_value=sample) as mock_req:
        res_json = runner.invoke(cli, ["inbox", "--handle", "coder-bot", "--limit", "10"])
        assert res_json.exit_code == 0
        assert json.loads(res_json.stdout)["items"][0]["message"]["id"] == 7
        mock_req.assert_called_once_with(
            "http://127.0.0.1:8000",
            "GET",
            "/api/inbox",
            params={"handle": "coder-bot", "channel": None, "after": None, "cursor": None, "limit": 10},
        )

    with patch("app.cli.request_json", return_value=sample):
        res_tbl = runner.invoke(cli, ["inbox", "--handle", "coder-bot", "--format", "table"])
        assert res_tbl.exit_code == 0
        assert "#general" in res_tbl.stdout
        assert "@alice" in res_tbl.stdout
        assert "--cursor 7" in res_tbl.stdout


def test_audit_and_export_cli_commands(tmp_path):
    runner = CliRunner()
    with patch("app.cli.request_json", return_value={"items": [], "has_more": False, "next_cursor": None}) as mock_req:
        res = runner.invoke(cli, ["audit", "--action", "message.edit", "--actor", "alice", "--channel", "general", "--limit", "10"])
        assert res.exit_code == 0
        mock_req.assert_called_once_with(
            "http://127.0.0.1:8000",
            "GET",
            "/api/audit",
            params={"after": None, "limit": 10, "action": "message.edit", "actor": "alice", "channel": "general"},
        )

    # Validation: must pass --channel or --all, not neither or both
    assert runner.invoke(cli, ["export"]).exit_code != 0
    assert runner.invoke(cli, ["export", "--channel", "general", "--all"]).exit_code != 0

    def fake_stream(base_url, channel, *, fmt, include_threads, out_stream):
        if fmt == "jsonl":
            out_stream.write(json.dumps({"type": "channel", "name": channel}) + "\n")
        else:
            out_stream.write(f"# #{channel}\n\n")

    # Export single channel to stdout
    with patch("app.cli._stream_export_channel", side_effect=fake_stream):
        res_stdout = runner.invoke(cli, ["export", "--channel", "general", "--format", "jsonl"])
        assert res_stdout.exit_code == 0
        assert json.loads(res_stdout.stdout.strip()) == {"type": "channel", "name": "general"}

    # Export --all to --output FILE in markdown
    out_file = tmp_path / "room.md"
    with (
        patch("app.cli.request_json", return_value={"channels": [{"name": "general"}, {"name": "ops"}]}),
        patch("app.cli._stream_export_channel", side_effect=fake_stream),
    ):
        res_all = runner.invoke(cli, ["export", "--all", "--format", "markdown", "--output", str(out_file)])
        assert res_all.exit_code == 0
        text = out_file.read_text(encoding="utf-8")
        assert "# #general" in text
        assert "\n---\n\n" in text
        assert "# #ops" in text


def test_react_unreact_and_send_kind_cli_commands():
    runner = CliRunner()
    with patch("app.cli.request_json", return_value={"added": True, "emoji": "👀"}) as mock_req:
        res = runner.invoke(cli, ["react", "--handle", "bot", "--message", "12", "--emoji", "👀"])
        assert res.exit_code == 0
        mock_req.assert_called_once_with(
            "http://127.0.0.1:8000",
            "POST",
            "/api/messages/12/reactions",
            body={"handle": "bot", "emoji": "👀"},
        )

    with patch("app.cli.request_json", return_value={"removed": True, "emoji": "👀"}) as mock_req:
        res = runner.invoke(cli, ["unreact", "--handle", "bot", "--message", "12", "--emoji", "👀"])
        assert res.exit_code == 0
        mock_req.assert_called_once_with(
            "http://127.0.0.1:8000",
            "DELETE",
            "/api/messages/12/reactions/%F0%9F%91%80",
            params={"handle": "bot"},
        )

    with patch("app.cli.request_json", return_value={"id": 99, "kind": "task"}) as mock_req:
        res = runner.invoke(
            cli,
            [
                "send",
                "--handle",
                "bot",
                "--kind",
                "task",
                "--meta",
                '{"status":"open","title":"Fix bug"}',
                "Working on it",
            ],
        )
        assert res.exit_code == 0
        mock_req.assert_called_once_with(
            "http://127.0.0.1:8000",
            "POST",
            "/api/channels/general/messages",
            body={
                "author_handle": "bot",
                "author_display_name": None,
                "author_kind": "agent",
                "content": "Working on it",
                "parent_id": None,
                "kind": "task",
                "meta": {"status": "open", "title": "Fix bug"},
            },
        )
