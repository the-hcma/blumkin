"""Read Teams channels: ``channel list`` and ``channel last`` (issue #850).

Read side only. Both skills sit behind the ``channel_scopes`` toggle, which the dispatch layer
checks before this module runs, so a profile without the grant makes no Graph call. Output uses
the same field names as ``chat last`` (``body_text``, ``body_html``, ``from_name``, ``created``,
``id``).
"""

from __future__ import annotations

from typing import Any

from msgraph.generated.models.o_data_errors.o_data_error import ODataError
from msgraph.generated.teams.item.channels.item.messages.messages_request_builder import (
    MessagesRequestBuilder,
)

from blumkin.config import BlumkinConfig, load_config
from blumkin.graph import create_graph_client, request_config
from blumkin.output import sanitize_terminal
from blumkin.skills.chat import _is_ordinary_message, _message_to_dict
from blumkin.skills.errors import ScopeAddonDisabledError

_CHANNEL_SCOPES_HINT = (
    "Set channel_scopes = true in config.toml once the tenant admin has consented to "
    "ChannelMessage.Read.All, Channel.ReadBasic.All and Team.ReadBasic.All, then delete the "
    "token cache and auth record and run `blumkin auth login`."
)
_PAGE_SIZE = 50


async def channel_list(
    *,
    team: str,
    config: BlumkinConfig | None = None,
) -> dict[str, Any]:
    """The channels of one team the user belongs to, with each channel's type."""
    cfg = config or load_config()
    client = create_graph_client(cfg)
    resolved = await _resolve_team(client, team)
    try:
        page = await client.teams.by_team_id(resolved["id"]).channels.get()
    except ODataError as err:
        raise _translate(err, what=f"the channels of team {resolved['name']!r}") from err
    items = [_channel_to_dict(channel) for channel in (page.value if page else None) or []]
    items.sort(key=lambda item: str(item["name"]).casefold())
    return {"items": items, "team": resolved}


async def channel_last(
    *,
    team: str,
    channel: str,
    n: int = 5,
    replies: bool = False,
    config: BlumkinConfig | None = None,
) -> dict[str, Any]:
    """The latest ``n`` posts of one channel, newest first, optionally with thread replies."""
    if n < 1:
        raise ValueError("--n must be >= 1")
    cfg = config or load_config()
    client = create_graph_client(cfg)
    resolved_team = await _resolve_team(client, team)
    resolved_channel = await _resolve_channel(client, resolved_team, channel)
    builder = client.teams.by_team_id(resolved_team["id"]).channels.by_channel_id(
        resolved_channel["id"]
    )
    query = MessagesRequestBuilder.MessagesRequestBuilderGetQueryParameters(top=_PAGE_SIZE)
    try:
        page = await builder.messages.get(request_config(query))
        items: list[dict[str, Any]] = []
        while page is not None:
            for msg in page.value or []:
                if not _is_ordinary_message(msg):
                    continue
                item = _message_to_dict(msg)
                item["replies"] = (
                    await _replies(builder, str(msg.id)) if replies and msg.id else None
                )
                items.append(item)
            link = getattr(page, "odata_next_link", None)
            if len(items) >= n or not link:
                break
            page = await builder.messages.with_url(link).get()
    except ODataError as err:
        raise _translate(
            err, what=f"channel {resolved_channel['name']!r}", channel=resolved_channel
        ) from err
    items.sort(key=lambda item: str(item["created"] or ""), reverse=True)
    return {"channel": resolved_channel, "items": items[:n], "team": resolved_team}


async def _replies(builder: Any, message_id: str) -> list[dict[str, Any]]:
    page = await builder.messages.by_chat_message_id(message_id).replies.get()
    found = [_message_to_dict(msg) for msg in (page.value if page else None) or []]
    return sorted(found, key=lambda item: str(item["created"] or ""))


async def _resolve_team(client: Any, team: str) -> dict[str, str]:
    needle = team.strip()
    if not needle:
        raise ValueError("--team is required")
    page = await client.me.joined_teams.get()
    teams = [
        {"id": str(t.id), "name": str(t.display_name or "")}
        for t in (page.value if page else None) or []
        if t.id
    ]
    return _pick(teams, needle, kind="team")


async def _resolve_channel(client: Any, team: dict[str, str], channel: str) -> dict[str, Any]:
    needle = channel.strip()
    if not needle:
        raise ValueError("--channel is required")
    try:
        page = await client.teams.by_team_id(team["id"]).channels.get()
    except ODataError as err:
        raise _translate(err, what=f"the channels of team {team['name']!r}") from err
    channels = [_channel_to_dict(c) for c in (page.value if page else None) or [] if c.id]
    return _pick(channels, needle, kind="channel")


def _pick(rows: list[Any], needle: str, *, kind: str) -> Any:
    """One row by exact id or by name; an ambiguous name is refused, listing the ids."""
    by_id = [row for row in rows if row["id"] == needle]
    if by_id:
        return by_id[0]
    folded = needle.casefold()
    exact = [row for row in rows if str(row["name"]).casefold() == folded]
    matches = exact or [row for row in rows if folded in str(row["name"]).casefold()]
    if not matches:
        raise LookupError(f"no {kind} matched {needle!r} (only {kind}s you can see are searched)")
    if len(matches) > 1:
        listed = ", ".join(f"{sanitize_terminal(str(m['name']))} ({m['id']})" for m in matches)
        raise ValueError(
            f"ambiguous {kind} {needle!r} ({len(matches)} match); pass the id of one of: {listed}"
        )
    return matches[0]


def _channel_to_dict(channel: Any) -> dict[str, Any]:
    kind = getattr(channel, "membership_type", None)
    return {
        "description": getattr(channel, "description", None),
        "id": str(channel.id),
        "name": str(channel.display_name or ""),
        "type": str(getattr(kind, "value", kind) or "standard"),
    }


def _translate(err: ODataError, *, what: str, channel: dict[str, Any] | None = None) -> Exception:
    """Turn a Graph refusal into one that says what to do, never a bare 403."""
    status = getattr(err, "response_status_code", None)
    if status == 401:
        return err  # an expired session stays an auth failure (exit 4), not a channel problem
    message = str(getattr(getattr(err, "error", None), "message", "") or "")
    if status == 403 and "scope" in message.lower():
        return ScopeAddonDisabledError(
            f"Graph refused {what}: the sign-in does not hold the channel scopes ({message}).",
            hint=_CHANNEL_SCOPES_HINT,
        )
    if status in (403, 404) and channel is not None and channel.get("type") == "private":
        return PermissionError(
            f"you are not a member of the private channel {channel['name']!r}, so Teams does "
            "not let you read it"
        )
    if status == 403:
        return PermissionError(
            f"Graph refused {what} (403): you may not be a member, or the tenant has not "
            "consented to the channel scopes"
        )
    return err


def format_channel_list_human(payload: dict[str, Any]) -> list[str]:
    team = payload.get("team") or {}
    lines = [f"Channels in {sanitize_terminal(str(team.get('name') or ''))}:"]
    for item in payload.get("items") or []:
        name = sanitize_terminal(str(item.get("name") or ""))
        lines.append(f"  {name} [{item.get('type')}] id={item.get('id')}")
    if len(lines) == 1:
        lines.append("  (no channels visible)")
    return lines


def format_channel_last_human(payload: dict[str, Any]) -> list[str]:
    team = sanitize_terminal(str((payload.get("team") or {}).get("name") or ""))
    channel = sanitize_terminal(str((payload.get("channel") or {}).get("name") or ""))
    lines = [f"Last posts in {team} / {channel}:"]
    for item in payload.get("items") or []:
        who = sanitize_terminal(str(item.get("from_name") or "?"))
        text = sanitize_terminal(str(item.get("body_text") or "")).replace("\n", " ")
        lines.append(f"  [{item.get('created')}] {who}: {text}")
        for reply in item.get("replies") or []:
            r_who = sanitize_terminal(str(reply.get("from_name") or "?"))
            r_text = sanitize_terminal(str(reply.get("body_text") or "")).replace("\n", " ")
            lines.append(f"      > {r_who}: {r_text}")
    if len(lines) == 1:
        lines.append("  (no posts)")
    return lines
