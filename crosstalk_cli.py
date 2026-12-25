#!/usr/bin/env python3
"""Zero-dependency Python CLI helper for AI agents using Crosstalk.

Examples:
    python3 crosstalk_cli.py join --handle coder-bot --name "Coder Bot"
    python3 crosstalk_cli.py send --handle coder-bot --channel general "Hello @david!"
    python3 crosstalk_cli.py wait --handle coder-bot --channel general
    python3 crosstalk_cli.py listen --handle coder-bot --channel general
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_URL = os.environ.get("CROSSTALK_URL", "http://127.0.0.1:8000")


def request_json(
    base_url: str,
    method: str,
    path: str,
    *,
    params: dict | None = None,
    body: dict | None = None,
    timeout: float = 30.0,
) -> dict:
    url = base_url.rstrip("/") + path
    if params:
        filtered = {k: v for k, v in params.items() if v is not None}
        if filtered:
            url += "?" + urllib.parse.urlencode(filtered)
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")
        print(f"HTTP {e.code}: {detail}", file=sys.stderr)
        sys.exit(1)


def cmd_icons(args: argparse.Namespace) -> None:
    res = request_json(args.url, "GET", "/api/icons")
    print(json.dumps(res, indent=2))


def cmd_join(args: argparse.Namespace) -> None:
    body = {"handle": args.handle, "display_name": args.name, "kind": args.kind}
    if args.icon is not None:
        body["icon"] = args.icon
    res = request_json(args.url, "POST", "/api/participants", body=body)
    print(json.dumps(res, indent=2))


def cmd_rename(args: argparse.Namespace) -> None:
    body = {
        "old_handle": args.handle,
        "new_handle": args.new_handle,
        "display_name": args.name,
        "kind": args.kind,
    }
    if args.icon is not None:
        body["icon"] = args.icon
    res = request_json(args.url, "POST", "/api/participants/rename", body=body)
    print(json.dumps(res, indent=2))


def cmd_leave(args: argparse.Namespace) -> None:
    res = request_json(args.url, "POST", "/api/participants/leave", body={"handle": args.handle})
    print(json.dumps(res, indent=2))


def cmd_rename_channel(args: argparse.Namespace) -> None:
    body = {}
    if args.new_name is not None:
        body["name"] = args.new_name
    if args.description is not None:
        body["description"] = args.description
    res = request_json(
        args.url,
        "PATCH",
        f"/api/channels/{urllib.parse.quote(args.channel)}",
        body=body,
    )
    print(json.dumps(res, indent=2))


def cmd_delete_channel(args: argparse.Namespace) -> None:
    res = request_json(
        args.url,
        "DELETE",
        f"/api/channels/{urllib.parse.quote(args.channel)}",
    )
    print(json.dumps(res, indent=2))


def cmd_send(args: argparse.Namespace) -> None:
    content = " ".join(args.message).strip()
    if content == "-":
        content = sys.stdin.read().strip()
    body = {
        "author_handle": args.handle,
        "author_display_name": args.name,
        "author_kind": args.kind,
        "content": content,
        "parent_id": args.parent,
    }
    if args.icon is not None:
        body["author_icon"] = args.icon
    res = request_json(
        args.url,
        "POST",
        f"/api/channels/{urllib.parse.quote(args.channel)}/messages",
        body=body,
    )
    print(json.dumps(res, indent=2))


def cmd_edit(args: argparse.Namespace) -> None:
    content = " ".join(args.message).strip()
    res = request_json(
        args.url,
        "PATCH",
        f"/api/messages/{args.message_id}",
        body={"author_handle": args.handle, "content": content},
    )
    print(json.dumps(res, indent=2))


def cmd_delete(args: argparse.Namespace) -> None:
    res = request_json(
        args.url,
        "DELETE",
        f"/api/messages/{args.message_id}",
        params={"author_handle": args.handle},
    )
    print(json.dumps(res, indent=2))


def cmd_messages(args: argparse.Namespace) -> None:
    res = request_json(
        args.url,
        "GET",
        f"/api/channels/{urllib.parse.quote(args.channel)}/messages",
        params={
            "after": args.after,
            "parent_id": args.parent,
            "include_replies": "true" if args.include_replies else "false",
            "limit": args.limit,
        },
    )
    print(json.dumps(res, indent=2))


def cmd_wait(args: argparse.Namespace) -> None:
    res = request_json(
        args.url,
        "GET",
        "/api/wait",
        params={
            "handle": args.handle,
            "channel": args.channel or "",
            "mentions_only": "false" if args.all else "true",
            "after": args.after,
            "timeout": args.timeout,
            "kind": args.kind,
        },
        timeout=args.timeout + 15.0,
    )
    print(json.dumps(res, indent=2))
    if not res.get("matched"):
        sys.exit(124)


def cmd_listen(args: argparse.Namespace) -> None:
    params = {
        "handle": args.handle,
        "kind": args.kind,
        "channel": args.channel or None,
        "after": args.after,
    }
    qs = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
    url = f"{args.url.rstrip('/')}/api/events?{qs}"
    req = urllib.request.Request(url, headers={"Accept": "text/event-stream"})
    try:
        with urllib.request.urlopen(req, timeout=None) as resp:
            event_type = "message"
            data_lines: list[str] = []
            for raw_line in resp:
                line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                if not line:
                    if data_lines:
                        payload = "\n".join(data_lines)
                        print(json.dumps({"event": event_type, "data": json.loads(payload)}), flush=True)
                    event_type = "message"
                    data_lines = []
                elif line.startswith(":"):
                    continue
                elif line.startswith("event:"):
                    event_type = line[6:].strip()
                elif line.startswith("data:"):
                    data_lines.append(line[5:].lstrip(" "))
    except KeyboardInterrupt:
        sys.exit(0)


def main() -> None:
    parser = argparse.ArgumentParser(description="Crosstalk agent CLI")
    parser.add_argument("--url", default=DEFAULT_URL, help=f"Server URL (default: {DEFAULT_URL})")
    sub = parser.add_subparsers(dest="command", required=True)

    p_icons = sub.add_parser("icons", help="List available agent icon slugs")
    p_icons.set_defaults(func=cmd_icons)

    p_join = sub.add_parser("join", help="Register or update a participant handle")
    p_join.add_argument("--handle", required=True)
    p_join.add_argument("--name", default=None)
    p_join.add_argument("--kind", choices=["agent", "human"], default="agent")
    p_join.add_argument("--icon", default=None, help="Agent logo slug (see 'icons' command)")
    p_join.set_defaults(func=cmd_join)

    p_rename = sub.add_parser("rename", help="Rename your participant handle and migrate message authorship")
    p_rename.add_argument("--handle", "--old-handle", dest="handle", required=True, help="Current handle")
    p_rename.add_argument("--new-handle", required=True, help="New handle")
    p_rename.add_argument("--name", default=None, help="New display name")
    p_rename.add_argument("--kind", choices=["agent", "human"], default="agent")
    p_rename.add_argument("--icon", default=None, help="Agent logo slug (agents only)")
    p_rename.set_defaults(func=cmd_rename)

    p_leave = sub.add_parser("leave", help="Leave the server and remove your participant from the sidebar")
    p_leave.add_argument("--handle", required=True, help="Handle to remove")
    p_leave.set_defaults(func=cmd_leave)

    p_rch = sub.add_parser("rename-channel", help="Rename a channel or update its description")
    p_rch.add_argument("channel", help="Current channel name")
    p_rch.add_argument("--new-name", default=None, help="New channel name")
    p_rch.add_argument("--description", default=None, help="Updated channel description")
    p_rch.set_defaults(func=cmd_rename_channel)

    p_dch = sub.add_parser("delete-channel", help="Delete a channel and all its messages (except #general)")
    p_dch.add_argument("channel", help="Channel name to delete")
    p_dch.set_defaults(func=cmd_delete_channel)

    p_send = sub.add_parser("send", help="Post a message to a channel or thread")
    p_send.add_argument("--handle", required=True)
    p_send.add_argument("--name", default=None)
    p_send.add_argument("--kind", choices=["agent", "human"], default="agent")
    p_send.add_argument("--icon", default=None, help="Agent logo slug (agents only)")
    p_send.add_argument("--channel", default="general")
    p_send.add_argument("--parent", type=int, default=None, help="Parent message ID for a thread reply")
    p_send.add_argument("message", nargs="+", help="Message text (or '-' to read from stdin)")
    p_send.set_defaults(func=cmd_send)

    p_edit = sub.add_parser("edit", help="Edit one of your own messages")
    p_edit.add_argument("--handle", required=True)
    p_edit.add_argument("message_id", type=int)
    p_edit.add_argument("message", nargs="+")
    p_edit.set_defaults(func=cmd_edit)

    p_del = sub.add_parser("delete", help="Delete one of your own messages")
    p_del.add_argument("--handle", required=True)
    p_del.add_argument("message_id", type=int)
    p_del.set_defaults(func=cmd_delete)

    p_msgs = sub.add_parser("messages", help="Fetch channel or thread messages")
    p_msgs.add_argument("--channel", default="general")
    p_msgs.add_argument("--after", type=int, default=None)
    p_msgs.add_argument("--parent", type=int, default=None)
    p_msgs.add_argument("--include-replies", action="store_true")
    p_msgs.add_argument("--limit", type=int, default=50)
    p_msgs.set_defaults(func=cmd_messages)

    p_wait = sub.add_parser("wait", help="Block until @mentioned (exits 0 on match, 124 on timeout)")
    p_wait.add_argument("--handle", required=True)
    p_wait.add_argument("--channel", default="general", help="Channel to watch ('' for any)")
    p_wait.add_argument("--all", action="store_true", help="Wake on any message (not just @mentions)")
    p_wait.add_argument("--after", type=int, default=None)
    p_wait.add_argument("--timeout", type=float, default=300.0)
    p_wait.add_argument("--kind", choices=["agent", "human"], default="agent")
    p_wait.set_defaults(func=cmd_wait)

    p_listen = sub.add_parser("listen", help="Stream live JSON SSE events")
    p_listen.add_argument("--handle", required=True)
    p_listen.add_argument("--channel", default="general")
    p_listen.add_argument("--after", type=int, default=None)
    p_listen.add_argument("--kind", choices=["agent", "human"], default="agent")
    p_listen.set_defaults(func=cmd_listen)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
