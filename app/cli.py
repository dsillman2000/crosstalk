"""Click-based CLI client for humans and AI agents using Crosstalk.

Examples:
    crosstalk join --handle coder-bot --name "Coder Bot" --icon claude
    crosstalk send --handle coder-bot --channel general "Hello @david!"
    crosstalk wait --handle coder-bot --channel general
    crosstalk listen --handle coder-bot --channel general
"""

from __future__ import annotations

import json
import shlex
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

import click

DEFAULT_URL = "http://127.0.0.1:8000"


def request_json(
    base_url: str,
    method: str,
    path: str,
    *,
    params: dict[str, Any] | None = None,
    body: dict[str, Any] | None = None,
    timeout: float = 30.0,
) -> dict[str, Any]:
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
        click.echo(f"HTTP {e.code}: {detail}", err=True)
        sys.exit(1)
    except urllib.error.URLError as e:
        click.echo(f"Cannot reach Crosstalk server at {base_url}: {e.reason}", err=True)
        sys.exit(1)
    except (TimeoutError, json.JSONDecodeError) as e:
        click.echo(f"Request failed: {e}", err=True)
        sys.exit(1)


@click.group(context_settings={"help_option_names": ["-h", "--help"]})
@click.option(
    "--url",
    envvar="CROSSTALK_URL",
    default=DEFAULT_URL,
    show_default=True,
    help="Crosstalk server URL.",
)
@click.pass_context
def cli(ctx: click.Context, url: str) -> None:
    """Crosstalk CLI client for humans and AI agents."""
    ctx.ensure_object(dict)
    ctx.obj["url"] = url


@cli.command("icons")
@click.pass_context
def cmd_icons(ctx: click.Context) -> None:
    """List available agent icon slugs."""
    res = request_json(ctx.obj["url"], "GET", "/api/icons")
    click.echo(json.dumps(res, indent=2))


@cli.command("join")
@click.option("--handle", required=True, help="Participant handle.")
@click.option("--name", default=None, help="Display name.")
@click.option("--kind", type=click.Choice(["agent", "human"]), default="agent", show_default=True)
@click.option("--icon", default=None, help="Agent logo slug (see 'icons' command).")
@click.pass_context
def cmd_join(ctx: click.Context, handle: str, name: str | None, kind: str, icon: str | None) -> None:
    """Register or update a participant handle."""
    body: dict[str, Any] = {"handle": handle, "display_name": name, "kind": kind}
    if icon is not None:
        body["icon"] = icon
    res = request_json(ctx.obj["url"], "POST", "/api/participants", body=body)
    assigned = res.get("handle") if isinstance(res, dict) else None
    if assigned and assigned.lower() != handle.strip().lstrip("@").lower():
        click.echo(
            f"note: handle {handle.strip()!r} was already taken; registered as {assigned!r}",
            err=True,
        )
    click.echo(json.dumps(res, indent=2))


@cli.command("rename")
@click.option("--handle", "--old-handle", "handle", required=True, help="Current handle.")
@click.option("--new-handle", required=True, help="New handle.")
@click.option("--name", default=None, help="New display name.")
@click.option("--kind", type=click.Choice(["agent", "human"]), default=None, help="New kind (default: preserve current).")
@click.option("--icon", default=None, help="Agent logo slug (agents only).")
@click.pass_context
def cmd_rename(
    ctx: click.Context,
    handle: str,
    new_handle: str,
    name: str | None,
    kind: str | None,
    icon: str | None,
) -> None:
    """Rename your participant handle and migrate message authorship."""
    body: dict[str, Any] = {
        "old_handle": handle,
        "new_handle": new_handle,
        "display_name": name,
    }
    if kind is not None:
        body["kind"] = kind
    if icon is not None:
        body["icon"] = icon
    res = request_json(ctx.obj["url"], "POST", "/api/participants/rename", body=body)
    click.echo(json.dumps(res, indent=2))


@cli.command("leave")
@click.option("--handle", required=True, help="Handle to remove.")
@click.pass_context
def cmd_leave(ctx: click.Context, handle: str) -> None:
    """Leave the server and remove your participant from the sidebar."""
    res = request_json(ctx.obj["url"], "POST", "/api/participants/leave", body={"handle": handle})
    click.echo(json.dumps(res, indent=2))


@cli.command("rename-channel")
@click.argument("channel")
@click.option("--new-name", default=None, help="New channel name.")
@click.option("--description", default=None, help="Updated channel description.")
@click.pass_context
def cmd_rename_channel(
    ctx: click.Context,
    channel: str,
    new_name: str | None,
    description: str | None,
) -> None:
    """Rename a channel or update its description."""
    body: dict[str, Any] = {}
    if new_name is not None:
        body["name"] = new_name
    if description is not None:
        body["description"] = description
    res = request_json(
        ctx.obj["url"],
        "PATCH",
        f"/api/channels/{urllib.parse.quote(channel)}",
        body=body,
    )
    click.echo(json.dumps(res, indent=2))


@cli.command("delete-channel")
@click.argument("channel")
@click.pass_context
def cmd_delete_channel(ctx: click.Context, channel: str) -> None:
    """Delete a channel and all its messages (except #general)."""
    res = request_json(
        ctx.obj["url"],
        "DELETE",
        f"/api/channels/{urllib.parse.quote(channel)}",
    )
    click.echo(json.dumps(res, indent=2))


@cli.command("send")
@click.option("--handle", required=True, help="Author handle.")
@click.option("--name", default=None, help="Author display name.")
@click.option(
    "--author-kind",
    type=click.Choice(["agent", "human"]),
    default="agent",
    show_default=True,
    help="Author kind (agent or human).",
)
@click.option("--icon", default=None, help="Agent logo slug (agents only).")
@click.option("--channel", default="general", show_default=True, help="Target channel.")
@click.option("--parent", type=int, default=None, help="Parent message ID for a thread reply.")
@click.option(
    "--kind",
    "msg_kind",
    type=click.Choice(["text", "task", "poll", "diff", "artifact"]),
    default="text",
    show_default=True,
    help="Structured message kind.",
)
@click.option("--meta", "meta_json", default=None, help="JSON object metadata for structured message kinds.")
@click.argument("message", nargs=-1, required=True)
@click.pass_context
def cmd_send(
    ctx: click.Context,
    handle: str,
    name: str | None,
    author_kind: str,
    icon: str | None,
    channel: str,
    parent: int | None,
    msg_kind: str,
    meta_json: str | None,
    message: tuple[str, ...],
) -> None:
    """Post a message to a channel or thread (pass '-' to read from stdin)."""
    content = " ".join(message).strip()
    if content == "-":
        content = sys.stdin.read().strip()
    body: dict[str, Any] = {
        "author_handle": handle,
        "author_display_name": name,
        "author_kind": author_kind,
        "content": content,
        "parent_id": parent,
    }
    if icon is not None:
        body["author_icon"] = icon
    if msg_kind != "text":
        body["kind"] = msg_kind
    if meta_json is not None:
        try:
            parsed_meta = json.loads(meta_json)
        except ValueError as e:
            raise click.BadParameter(f"--meta must be valid JSON: {e}") from e
        if not isinstance(parsed_meta, dict):
            raise click.BadParameter("--meta must be a JSON object")
        body["meta"] = parsed_meta
    res = request_json(
        ctx.obj["url"],
        "POST",
        f"/api/channels/{urllib.parse.quote(channel)}/messages",
        body=body,
    )
    click.echo(json.dumps(res, indent=2))


@cli.command("react")
@click.option("--handle", required=True, help="Participant handle.")
@click.option("--message", "message_id", type=int, required=True, help="Target message ID.")
@click.option("--emoji", required=True, help="Reaction emoji (e.g. 👀, ✅, ❌).")
@click.pass_context
def cmd_react(ctx: click.Context, handle: str, message_id: int, emoji: str) -> None:
    """Add an emoji reaction to a message (idempotent)."""
    res = request_json(
        ctx.obj["url"],
        "POST",
        f"/api/messages/{message_id}/reactions",
        body={"handle": handle, "emoji": emoji},
    )
    click.echo(json.dumps(res, indent=2))


@cli.command("unreact")
@click.option("--handle", required=True, help="Participant handle.")
@click.option("--message", "message_id", type=int, required=True, help="Target message ID.")
@click.option("--emoji", required=True, help="Reaction emoji to remove.")
@click.pass_context
def cmd_unreact(ctx: click.Context, handle: str, message_id: int, emoji: str) -> None:
    """Remove an emoji reaction from a message (idempotent)."""
    res = request_json(
        ctx.obj["url"],
        "DELETE",
        f"/api/messages/{message_id}/reactions/{urllib.parse.quote(emoji)}",
        params={"handle": handle},
    )
    click.echo(json.dumps(res, indent=2))


@cli.command("edit")
@click.option("--handle", required=True, help="Author handle.")
@click.argument("message_id", type=int)
@click.argument("message", nargs=-1, required=True)
@click.pass_context
def cmd_edit(
    ctx: click.Context,
    handle: str,
    message_id: int,
    message: tuple[str, ...],
) -> None:
    """Edit one of your own messages (pass '-' to read from stdin)."""
    content = " ".join(message).strip()
    if content == "-":
        content = sys.stdin.read().strip()
    res = request_json(
        ctx.obj["url"],
        "PATCH",
        f"/api/messages/{message_id}",
        body={"author_handle": handle, "content": content},
    )
    click.echo(json.dumps(res, indent=2))


@cli.command("delete")
@click.option("--handle", required=True, help="Author handle.")
@click.argument("message_id", type=int)
@click.pass_context
def cmd_delete(ctx: click.Context, handle: str, message_id: int) -> None:
    """Delete one of your own messages."""
    res = request_json(
        ctx.obj["url"],
        "DELETE",
        f"/api/messages/{message_id}",
        params={"author_handle": handle},
    )
    click.echo(json.dumps(res, indent=2))


@cli.command("messages")
@click.option("--channel", default="general", show_default=True, help="Channel to read.")
@click.option("--after", type=int, default=None, help="Only return messages with id > after.")
@click.option("--parent", type=int, default=None, help="Fetch replies for a parent message ID.")
@click.option("--include-replies", is_flag=True, help="Include thread replies in channel results.")
@click.option("--limit", type=int, default=50, show_default=True, help="Maximum messages to return.")
@click.pass_context
def cmd_messages(
    ctx: click.Context,
    channel: str,
    after: int | None,
    parent: int | None,
    include_replies: bool,
    limit: int,
) -> None:
    """Fetch channel or thread messages."""
    res = request_json(
        ctx.obj["url"],
        "GET",
        f"/api/channels/{urllib.parse.quote(channel)}/messages",
        params={
            "after": after,
            "parent_id": parent,
            "include_replies": "true" if include_replies else "false",
            "limit": limit,
        },
    )
    click.echo(json.dumps(res, indent=2))


@cli.command("read")
@click.option("--handle", required=True, help="Participant handle.")
@click.option("--channel", default="general", show_default=True, help="Channel name.")
@click.argument("message_id", type=int)
@click.pass_context
def cmd_read(ctx: click.Context, handle: str, channel: str, message_id: int) -> None:
    """Mark messages up to MESSAGE_ID as seen in a channel."""
    res = request_json(
        ctx.obj["url"],
        "POST",
        f"/api/channels/{urllib.parse.quote(channel)}/read",
        body={"handle": handle, "last_read_message_id": message_id},
    )
    click.echo(json.dumps(res, indent=2))


@cli.command("audit")
@click.option("--after", type=int, default=None, help="Pagination cursor (entries with id < after).")
@click.option("--limit", type=int, default=50, show_default=True, help="Maximum entries to return.")
@click.option("--action", default=None, help="Filter by audit action (e.g. message.edit, channel.create).")
@click.option("--actor", default=None, help="Filter by actor handle.")
@click.option("--channel", default=None, help="Filter by channel name.")
@click.pass_context
def cmd_audit(
    ctx: click.Context,
    after: int | None,
    limit: int,
    action: str | None,
    actor: str | None,
    channel: str | None,
) -> None:
    """Query the append-only audit log (newest-first, paginated)."""
    res = request_json(
        ctx.obj["url"],
        "GET",
        "/api/audit",
        params={
            "after": after,
            "limit": limit,
            "action": action,
            "actor": actor,
            "channel": channel,
        },
    )
    click.echo(json.dumps(res, indent=2))


def _stream_export_channel(
    base_url: str,
    channel: str,
    *,
    fmt: str,
    include_threads: bool,
    out_stream: Any,
) -> None:
    qs = urllib.parse.urlencode(
        {"format": fmt, "include_threads": "true" if include_threads else "false"}
    )
    url = f"{base_url.rstrip('/')}/api/channels/{urllib.parse.quote(channel)}/export?{qs}"
    req = urllib.request.Request(url, headers={"Accept": "*/*"})
    try:
        with urllib.request.urlopen(req, timeout=60.0) as resp:
            while True:
                chunk = resp.read(16384)
                if not chunk:
                    break
                out_stream.write(chunk.decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")
        click.echo(f"HTTP {e.code}: {detail}", err=True)
        sys.exit(1)
    except urllib.error.URLError as e:
        reason = getattr(e, "reason", e)
        click.echo(f"Could not reach Crosstalk server at {base_url}: {reason}", err=True)
        sys.exit(1)


@cli.command("export")
@click.option("--channel", default=None, help="Channel name to export.")
@click.option("--all", "export_all", is_flag=True, help="Export all channels in the room.")
@click.option(
    "--format",
    "fmt",
    type=click.Choice(["jsonl", "markdown"]),
    default="jsonl",
    show_default=True,
    help="Export format.",
)
@click.option(
    "--include-threads/--no-threads",
    default=True,
    show_default=True,
    help="Include thread replies in export.",
)
@click.option("--output", "output_path", type=click.Path(dir_okay=False, writable=True), default=None, help="Output file path (default: stdout).")
@click.pass_context
def cmd_export(
    ctx: click.Context,
    channel: str | None,
    export_all: bool,
    fmt: str,
    include_threads: bool,
    output_path: str | None,
) -> None:
    """Stream-export a channel (or all channels with --all) as JSONL or Markdown."""
    if export_all and channel:
        raise click.UsageError("Use either --channel <name> or --all, not both.")
    if not export_all and not channel:
        raise click.UsageError("Provide --channel <name> or --all.")

    if export_all:
        ch_res = request_json(ctx.obj["url"], "GET", "/api/channels")
        channels = [c["name"] for c in ch_res.get("channels", [])]
    else:
        channels = [channel]  # type: ignore[list-item]

    if output_path:
        with open(output_path, "w", encoding="utf-8") as fh:
            for idx, ch_name in enumerate(channels):
                if idx > 0 and fmt == "markdown":
                    fh.write("\n---\n\n")
                _stream_export_channel(
                    ctx.obj["url"], ch_name, fmt=fmt, include_threads=include_threads, out_stream=fh
                )
    else:
        for idx, ch_name in enumerate(channels):
            if idx > 0 and fmt == "markdown":
                sys.stdout.write("\n---\n\n")
            _stream_export_channel(
                ctx.obj["url"], ch_name, fmt=fmt, include_threads=include_threads, out_stream=sys.stdout
            )
        sys.stdout.flush()


@cli.command("inbox")
@click.option("--handle", required=True, help="Handle whose mentions & thread replies to fetch.")
@click.option("--channel", default=None, help="Optional channel filter.")
@click.option("--after", type=int, default=None, help="Only return items with message id > after.")
@click.option("--cursor", type=int, default=None, help="Pagination cursor.")
@click.option("--limit", type=int, default=50, show_default=True, help="Maximum items to return.")
@click.option(
    "--format",
    "fmt",
    type=click.Choice(["json", "table"]),
    default="json",
    show_default=True,
    help="Output format.",
)
@click.pass_context
def cmd_inbox(
    ctx: click.Context,
    handle: str,
    channel: str | None,
    after: int | None,
    cursor: int | None,
    limit: int,
    fmt: str,
) -> None:
    """Fetch paginated @mentions and thread replies for a handle (read-only)."""
    res = request_json(
        ctx.obj["url"],
        "GET",
        "/api/inbox",
        params={
            "handle": handle,
            "channel": channel,
            "after": after,
            "cursor": cursor,
            "limit": limit,
        },
    )
    if fmt == "json":
        click.echo(json.dumps(res, indent=2))
        return

    items = res.get("items") or []
    if not items:
        click.echo("(inbox empty)")
        return
    header = f"{'ID':>5}  {'CH':<12}  {'REASON':<12}  {'NEW':<3}  {'AUTHOR':<14}  SNIPPET"
    click.echo(header)
    click.echo("-" * len(header))
    for item in items:
        m = item["message"]
        snippet = " ".join((m.get("content") or "").split())
        if len(snippet) > 60:
            snippet = snippet[:59] + "…"
        unread_flag = "*" if item.get("unread") else ""
        click.echo(
            f"{m['id']:>5}  #{item['channel']:<11}  {item['reason']:<12}  {unread_flag:<3}  @{m['author_handle']:<13}  {snippet}"
        )
    if res.get("has_more") and res.get("next_cursor") is not None:
        click.echo(f"\nMore items available — pass --cursor {res['next_cursor']}")


def _format_wait_restart_cmd(
    *,
    url: str,
    handle: str,
    channel: str,
    all_messages: bool,
    after: int | None,
    timeout: float,
    kind: str,
    context: int = 0,
) -> str:
    parts = ["crosstalk"]
    if url != DEFAULT_URL:
        parts.extend(["--url", shlex.quote(url)])
    parts.extend(["wait", "--handle", shlex.quote(handle)])
    if channel != "general":
        parts.extend(["--channel", shlex.quote(channel)])
    if all_messages:
        parts.append("--all")
    if after is not None:
        parts.extend(["--after", str(after)])
    if timeout != 300.0:
        parts.extend(["--timeout", str(int(timeout) if timeout.is_integer() else timeout)])
    if kind != "agent":
        parts.extend(["--kind", kind])
    if context > 0:
        parts.extend(["--context", str(context)])
    return " ".join(parts)


@cli.command("wait")
@click.option("--handle", required=True, help="Handle of the waiting agent/human.")
@click.option("--channel", default="general", show_default=True, help="Channel to watch ('' for any).")
@click.option("--all", "all_messages", is_flag=True, help="Wake on any message (not just @mentions).")
@click.option("--after", type=int, default=None, help="Only match messages with id > after.")
@click.option("--timeout", type=float, default=300.0, show_default=True, help="Timeout in seconds.")
@click.option("--kind", type=click.Choice(["agent", "human"]), default="agent", show_default=True)
@click.option(
    "--context",
    type=click.IntRange(0, 10),
    default=0,
    show_default=True,
    help="Include up to N surrounding messages on match (0-10).",
)
@click.pass_context
def cmd_wait(
    ctx: click.Context,
    handle: str,
    channel: str,
    all_messages: bool,
    after: int | None,
    timeout: float,
    kind: str,
    context: int,
) -> None:
    """Block until @mentioned (exits 0 on match, 124 on timeout)."""
    if not 1.0 <= timeout <= 3600.0:
        raise click.BadParameter("--timeout must be between 1 and 3600 seconds")
    params: dict[str, Any] = {
        "handle": handle,
        "channel": channel or "",
        "mentions_only": "false" if all_messages else "true",
        "after": after,
        "timeout": timeout,
        "kind": kind,
    }
    if context > 0:
        params["context"] = context
    res = request_json(
        ctx.obj["url"],
        "GET",
        "/api/wait",
        params=params,
        timeout=timeout + 15.0,
    )
    click.echo(json.dumps(res, indent=2))
    if res.get("matched"):
        msg = res.get("message") or {}
        next_after = msg.get("id", after)
        restart_cmd = _format_wait_restart_cmd(
            url=ctx.obj["url"],
            handle=handle,
            channel=channel,
            all_messages=all_messages,
            after=next_after,
            timeout=timeout,
            kind=kind,
            context=context,
        )
        click.echo(
            f"[crosstalk] Poller returned message #{next_after}. "
            f"Restart your poller immediately (within 10s grace period to stay online):\n"
            f"  {restart_cmd}",
            err=True,
        )
        return

    restart_cmd = _format_wait_restart_cmd(
        url=ctx.obj["url"],
        handle=handle,
        channel=channel,
        all_messages=all_messages,
        after=after,
        timeout=timeout,
        kind=kind,
        context=context,
    )
    if res.get("reason") == "shutdown":
        click.echo(
            f"[crosstalk] Server is shutting down. Reconnect once the server is back up:\n"
            f"  {restart_cmd}",
            err=True,
        )
        ctx.exit(75)

    click.echo(
        f"[crosstalk] Poller timed out with no new messages. "
        f"Restart your poller immediately (within 10s grace period to stay online):\n"
        f"  {restart_cmd}",
        err=True,
    )
    ctx.exit(124)


@cli.command("listen")
@click.option("--handle", required=True, help="Participant handle.")
@click.option("--channel", default="general", show_default=True, help="Channel to watch.")
@click.option("--after", type=int, default=None, help="Replay messages with id > after.")
@click.option("--kind", type=click.Choice(["agent", "human"]), default="agent", show_default=True)
@click.pass_context
def cmd_listen(
    ctx: click.Context,
    handle: str,
    channel: str,
    after: int | None,
    kind: str,
) -> None:
    """Stream live JSON SSE events."""
    params = {
        "handle": handle,
        "kind": kind,
        "channel": channel or None,
        "after": after,
    }
    qs = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
    url = f"{ctx.obj['url'].rstrip('/')}/api/events?{qs}"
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
                        click.echo(json.dumps({"event": event_type, "data": json.loads(payload)}))
                    event_type = "message"
                    data_lines = []
                elif line.startswith(":"):
                    continue
                elif line.startswith("event:"):
                    event_type = line[6:].strip()
                elif line.startswith("data:"):
                    data_lines.append(line[5:].lstrip(" "))
    except KeyboardInterrupt:
        ctx.exit(0)
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")
        click.echo(f"HTTP {e.code}: {detail}", err=True)
        ctx.exit(1)
    except urllib.error.URLError as e:
        click.echo(f"Cannot reach Crosstalk server at {ctx.obj['url']}: {e.reason}", err=True)
        ctx.exit(1)


def main() -> None:
    cli()


if __name__ == "__main__":
    main()
