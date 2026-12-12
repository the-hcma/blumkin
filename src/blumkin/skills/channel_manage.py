"""Create a Teams channel and manage who is in it (issue #942).

``channel create`` makes a standard or private channel; ``channel members list|add|remove|
set-role`` read and change a channel's members; ``team members list`` reads a team's own members
(so a person can be added to the team before its private channel). Everything sits behind the
``channel_manage_scopes`` toggle (Channel.Create, ChannelMember.ReadWrite.All and
TeamMember.Read.All, which may need tenant admin consent), so a refusal names the toggle and the
next step instead of a bare "Access denied". Each write takes ``dry_run`` and then makes no write
call: it says what would be created or changed.
"""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import quote

from kiota_abstractions.method import Method
from kiota_abstractions.request_information import RequestInformation
from msgraph.generated.models.aad_user_conversation_member import AadUserConversationMember
from msgraph.generated.models.channel import Channel
from msgraph.generated.models.channel_membership_type import ChannelMembershipType
from msgraph.generated.models.conversation_member import ConversationMember
from msgraph.generated.models.conversation_member_collection_response import (
    ConversationMemberCollectionResponse as _MembersPage,
)
from msgraph.generated.models.o_data_errors.o_data_error import ODataError

from blumkin.config import BlumkinConfig, load_config
from blumkin.graph import create_graph_client, single_attempt
from blumkin.skills.channel import _resolve_channel, _resolve_team
from blumkin.skills.errors import ChannelAccessError, ScopeAddonDisabledError

_BASE = "https://graph.microsoft.com/v1.0"
_ERROR_MAP: dict[str, Any] = {"4XX": ODataError, "5XX": ODataError}
_CHANNELS_URL = _BASE + "/teams/{team}/channels"
_CHANNEL_MEMBERS_URL = _BASE + "/teams/{team}/channels/{channel}/members"
_CHANNEL_MEMBER_URL = _BASE + "/teams/{team}/channels/{channel}/members/{member}"
_TEAM_MEMBERS_URL = _BASE + "/teams/{team}/members"
_MAX_PAGES = 20
_ROLES = ("member", "owner")
_KINDS = ("private", "standard")
_USER_BIND = "user@odata.bind"

_SCOPES = "Channel.Create, ChannelMember.ReadWrite.All and TeamMember.Read.All"
_HINT = (
    "Set channel_manage_scopes = true in config.toml once the tenant admin has consented to "
    f"{_SCOPES}, delete the token cache and auth record, then run `blumkin auth login`. "
    "Channels are Microsoft Teams only."
)


async def channel_create(
    *,
    team: str,
    name: str,
    description: str | None = None,
    kind: str = "standard",
    owner: str | None = None,
    dry_run: bool = False,
    config: BlumkinConfig | None = None,
) -> dict[str, Any]:
    """Create a standard or private channel; a private one needs an owner (default: you)."""
    title = name.strip()
    if not title:
        raise ValueError("--name is required")
    kind = _check(kind, _KINDS, "--kind")
    if owner and kind != "private":
        raise ValueError("--owner only applies to a private channel (--kind private)")
    cfg = config or load_config()
    client = create_graph_client(cfg)
    resolved_team = await _resolve_team(client, team)
    owner_ref: str | None = None
    if kind == "private":
        owner_ref = _user(owner, "--owner") if owner and owner.strip() else await _me(client)
    plan = {
        "description": (description or "").strip() or None,
        "kind": kind,
        "name": title,
        "owner": owner_ref,
        "team": resolved_team,
    }
    if dry_run:
        return {"created": None, "dry_run": True, "plan": plan, "team": resolved_team}
    body = Channel(
        display_name=title,
        description=plan["description"],
        membership_type=(
            ChannelMembershipType.Private if kind == "private" else ChannelMembershipType.Standard
        ),
    )
    if owner_ref:
        members: list[ConversationMember] = [_member_body(owner_ref, "owner")]
        body.members = members
    request = RequestInformation(Method.POST, _CHANNELS_URL, {"team": resolved_team["id"]})
    # One attempt: a retried create after a 504 would meet "already exists" and read as a failure.
    request.add_request_options(single_attempt().options)
    request.set_content_from_parsable(client.request_adapter, "application/json", body)
    what = f"creating channel {title!r} in team {resolved_team['name']!r}"
    try:
        created = await client.request_adapter.send_async(request, Channel, _ERROR_MAP)
    except ODataError as err:
        status = getattr(err, "response_status_code", None)
        if status is not None and int(status) >= 500:
            raise RuntimeError(_uncertain_create(title, resolved_team)) from err
        if _name_taken(err):
            raise ValueError(
                f"a channel named {title!r} already exists in team {resolved_team['name']!r}; "
                "nothing was created. `channel list` shows the channels, including private "
                "ones you are in"
            ) from err
        raise _refusal(err, what=what) from err
    except json.JSONDecodeError as err:
        raise RuntimeError(_uncertain_create(title, resolved_team)) from err
    except ValueError, LookupError:
        raise
    except Exception as err:
        raise RuntimeError(_uncertain_create(title, resolved_team)) from err
    if created is None or not created.id:
        raise RuntimeError(_uncertain_create(title, resolved_team))
    return {
        "created": {
            "id": created.id,
            "kind": kind,
            "name": created.display_name or title,
            "web_url": created.web_url,
        },
        "dry_run": False,
        "plan": plan,
        "team": resolved_team,
    }


async def channel_members_list(
    *, team: str, channel: str, config: BlumkinConfig | None = None
) -> dict[str, Any]:
    """The members of a channel with their roles."""
    cfg = config or load_config()
    client = create_graph_client(cfg)
    resolved_team, resolved_channel = await _resolve(client, team, channel)
    members = await _members(
        client,
        _CHANNEL_MEMBERS_URL,
        {"team": resolved_team["id"], "channel": resolved_channel["id"]},
    )
    return {"channel": resolved_channel, "members": members, "team": resolved_team}


async def team_members_list(*, team: str, config: BlumkinConfig | None = None) -> dict[str, Any]:
    """The members of a team with their roles (guests are marked ``guest``)."""
    cfg = config or load_config()
    client = create_graph_client(cfg)
    resolved_team = await _resolve_team(client, team)
    members = await _members(client, _TEAM_MEMBERS_URL, {"team": resolved_team["id"]})
    return {"members": members, "team": resolved_team}


async def channel_members_add(
    *,
    team: str,
    channel: str,
    user: str,
    role: str = "member",
    dry_run: bool = False,
    config: BlumkinConfig | None = None,
) -> dict[str, Any]:
    """Add one person (user id or UPN) to a channel as member or owner."""
    who = _user(user)
    role = _check(role, _ROLES, "--role")
    cfg = config or load_config()
    client = create_graph_client(cfg)
    resolved_team, resolved_channel = await _resolve(client, team, channel)
    _require_own_members(resolved_team, resolved_channel)
    where = {"team": resolved_team["id"], "channel": resolved_channel["id"]}
    existing = _match(
        await _members(client, _CHANNEL_MEMBERS_URL, where), who, required=False, by_name=False
    )
    base = {"channel": resolved_channel, "role": role, "team": resolved_team, "user": who}
    if existing is not None:
        same = _effective(existing["role"]) == role
        if existing["role"] == "guest" and role == "owner":
            raise ValueError(
                f"{existing['display_name'] or who} is a guest, and a guest cannot be an owner"
            )
        return {
            **base,
            "action": "none",
            "dry_run": dry_run,
            "member": existing,
            "note": (
                f"{existing['display_name'] or who} is already {_role_word(existing['role'])} of "
                f"this channel; nothing was changed"
                if same
                else f"{existing['display_name'] or who} is already {_role_word(existing['role'])}"
                f" of this channel; use `channel members set-role` to make them {role}"
            ),
        }
    if dry_run:
        return {**base, "action": "add", "dry_run": True, "member": None, "note": None}
    request = RequestInformation(Method.POST, _CHANNEL_MEMBERS_URL, where)
    request.add_request_options(single_attempt().options)
    request.set_content_from_parsable(
        client.request_adapter, "application/json", _member_body(who, role)
    )
    what = f"adding {who!r} to channel {resolved_channel['name']!r}"
    try:
        created = await _write(
            client, request, AadUserConversationMember, what=what, check=_check_add
        )
    except _AlreadyMember as dup:
        return {**base, "action": "none", "dry_run": False, "member": None, "note": str(dup)}
    return {
        **base,
        "action": "add",
        "dry_run": False,
        "member": _member(created) if created is not None else None,
        "note": None,
    }


async def channel_members_remove(
    *,
    team: str,
    channel: str,
    user: str,
    dry_run: bool = False,
    config: BlumkinConfig | None = None,
) -> dict[str, Any]:
    """Remove one member (matched by user id, email or exact display name) from a channel."""
    who = _user(user)
    cfg = config or load_config()
    client = create_graph_client(cfg)
    resolved_team, resolved_channel = await _resolve(client, team, channel)
    _require_own_members(resolved_team, resolved_channel)
    where = {"team": resolved_team["id"], "channel": resolved_channel["id"]}
    found = _match(await _members(client, _CHANNEL_MEMBERS_URL, where), who, required=True)
    assert found is not None
    result = {
        "action": "remove",
        "channel": resolved_channel,
        "dry_run": dry_run,
        "member": found,
        "team": resolved_team,
        "user": who,
    }
    if dry_run:
        return result
    request = RequestInformation(
        Method.DELETE, _CHANNEL_MEMBER_URL, {**where, "member": found["id"]}
    )
    request.add_request_options(single_attempt().options)
    what = f"removing {who!r} from channel {resolved_channel['name']!r}"
    await _write(client, request, None, what=what, check=None)
    return result


async def channel_members_set_role(
    *,
    team: str,
    channel: str,
    user: str,
    role: str,
    dry_run: bool = False,
    config: BlumkinConfig | None = None,
) -> dict[str, Any]:
    """Make an existing member an owner or a plain member."""
    who = _user(user)
    role = _check(role, _ROLES, "--role")
    cfg = config or load_config()
    client = create_graph_client(cfg)
    resolved_team, resolved_channel = await _resolve(client, team, channel)
    _require_own_members(resolved_team, resolved_channel)
    where = {"team": resolved_team["id"], "channel": resolved_channel["id"]}
    found = _match(await _members(client, _CHANNEL_MEMBERS_URL, where), who, required=True)
    assert found is not None
    if found["role"] == "guest" and role == "owner":
        raise ValueError(
            f"{found['display_name'] or who} is a guest, and a guest cannot be an owner"
        )
    unchanged = _effective(found["role"]) == role
    result = {
        "action": "none" if unchanged else "set-role",
        "channel": resolved_channel,
        "dry_run": dry_run,
        "from_role": found["role"],
        "member": found,
        "role": role,
        "team": resolved_team,
        "user": who,
    }
    if dry_run or unchanged:
        return result
    body = AadUserConversationMember(roles=["owner"] if role == "owner" else [])
    request = RequestInformation(
        Method.PATCH, _CHANNEL_MEMBER_URL, {**where, "member": found["id"]}
    )
    request.add_request_options(single_attempt().options)
    request.set_content_from_parsable(client.request_adapter, "application/json", body)
    what = f"changing the role of {who!r} in channel {resolved_channel['name']!r}"
    await _write(client, request, AadUserConversationMember, what=what, check=None)
    return result


def _require_own_members(team: dict[str, Any], channel: dict[str, Any]) -> None:
    """Only a private or shared channel has members of its own to change."""
    if channel.get("type") not in ("private", "shared"):
        raise ValueError(
            f"{channel['name']!r} is a standard channel: its members are the team's, so change "
            f"them in team {team['name']!r} (`team members list` shows who is in it)"
        )


def _effective(role: str) -> str:
    """A guest is an account kind, not a role: in a channel it counts as a plain member."""
    return "member" if role == "guest" else role


def _name_taken(err: ODataError) -> bool:
    """Whether Graph refused a create because the channel name is already used.

    Graph answers 409 for some tenants and a 400 for others, whose message is a long backend
    string carrying ``ChannelNameAlreadyExist`` / "DisplayName already exists" inside it.
    """
    status = getattr(err, "response_status_code", None)
    if status == 409:
        return True
    message = str(getattr(getattr(err, "error", None), "message", "") or "").lower()
    return status == 400 and (
        "channelnamealreadyexist" in message or "displayname already exists" in message
    )


def _check(value: str, allowed: tuple[str, ...], flag: str) -> str:
    cleaned = (value or "").strip().casefold()
    if cleaned not in allowed:
        raise ValueError(f"{flag} must be one of: {', '.join(allowed)}")
    return cleaned


_DUPLICATE_NOTE = (
    "Graph says that person is already in this channel (a sign-in name that differs from the "
    "member's email is only recognised by Graph); nothing was changed. `channel members list` "
    "shows who is in it"
)


class _AlreadyMember(ValueError):
    """Graph's own answer that the person is in the channel: a no-op, not a failure."""


def _check_add(err: ODataError) -> Exception | None:
    status = getattr(err, "response_status_code", None)
    message = str(getattr(getattr(err, "error", None), "message", "") or "")
    if status == 409 or (status == 400 and "already" in message.lower()):
        # The member list shows mail addresses, not sign-in names, so a person whose UPN differs
        # from their mail is only found by Graph itself.
        return _AlreadyMember(_DUPLICATE_NOTE)
    if status in (400, 404) and message:
        return ValueError(
            f"Graph would not add that person: {message}. `add` binds what you give as a user id "
            "or sign-in name (UPN), so a mail address that is not the sign-in name is refused: "
            "use the user id. A guest has to be in the team already (`team members list`)"
        )
    return None


def _member(row: Any) -> dict[str, Any]:
    roles = [str(r).casefold() for r in (getattr(row, "roles", None) or [])]
    role = "owner" if "owner" in roles else ("guest" if "guest" in roles else "member")
    return {
        "display_name": getattr(row, "display_name", None),
        "email": getattr(row, "email", None),
        "id": getattr(row, "id", None),
        "role": role,
        "user_id": getattr(row, "user_id", None),
    }


def _member_body(user: str, role: str) -> AadUserConversationMember:  # noqa: D103
    body = AadUserConversationMember(roles=["owner"] if role == "owner" else [])
    quoted = user.replace("'", "''")  # an OData key doubles its quotes: o'brien@x.com
    key = quote(quoted, safe="@'._-~")  # `#` in a guest sign-in name must not start a fragment
    body.additional_data = {_USER_BIND: f"{_BASE}/users('{key}')"}
    return body


async def _members(client: Any, url: str, params: dict[str, str]) -> list[dict[str, Any]]:
    request = RequestInformation(Method.GET, f"{url}?%24top=100", params)
    rows: list[dict[str, Any]] = []
    for _ in range(_MAX_PAGES):
        try:
            page = await client.request_adapter.send_async(request, _MembersPage, _ERROR_MAP)
        except ODataError as err:
            raise _refusal(err, what="reading the members", write=False) from err
        if page is None:
            return rows
        rows.extend(_member(row) for row in (page.value or []))
        if not page.odata_next_link:
            return rows
        request = RequestInformation(Method.GET, page.odata_next_link, {})
    raise RuntimeError(
        f"more than {_MAX_PAGES * 100} members; refusing to act on a list that was not read whole"
    )


def _match(
    members: list[dict[str, Any]], user: str, *, required: bool, by_name: bool = True
) -> dict[str, Any] | None:
    direct = user.casefold()
    decoded = _guest_mail(user)
    needles = {direct, decoded} - {""}
    hits = [
        m
        for m in members
        if direct in {str(m.get("user_id") or "").casefold(), str(m.get("email") or "").casefold()}
        # A guest's sign-in name encodes the mail it was invited with; only a guest can be that
        # person, so another member who now has that mail is never taken for them.
        or (
            decoded and m.get("role") == "guest" and decoded == str(m.get("email") or "").casefold()
        )
    ] or (
        [m for m in members if str(m.get("display_name") or "").casefold() in needles]
        if by_name and "@" not in user  # an email or sign-in name is never a display name
        else []
    )
    if len(hits) > 1:
        names = ", ".join(sorted(str(m.get("email") or m.get("user_id")) for m in hits))
        raise ValueError(f"{user!r} matches more than one member ({names}); give the user id")
    if hits:
        return hits[0]
    if required:
        raise LookupError(
            f"{user!r} is not a member of this channel; `channel members list` shows who is. "
            "Graph names a member by user id, email and display name only, so a sign-in name "
            "that differs from the email has to be given as the user id"
        )
    return None


def _guest_mail(upn: str) -> str:
    """The mail address a guest's sign-in name stands for (``ana_x.com#EXT#@t`` is ``ana@x.com``).

    Graph gives a channel member no UPN, so a guest's sign-in name is matched through the mail
    address it encodes. Anything that is not in that form gives ``""``.
    """
    at = upn.casefold().find("#ext#@")
    head, marker = (upn[:at], True) if at >= 0 else ("", False)
    if not marker or "_" not in head:
        return ""
    local, _, domain = head.rpartition("_")
    return f"{local}@{domain}".casefold() if local and domain else ""


async def _me(client: Any) -> str:
    me = await client.me.get()
    ident = str(getattr(me, "id", "") or "")
    if not ident:
        raise LookupError("could not find your own user id to make you the owner; pass --owner")
    return ident


async def _resolve(client: Any, team: str, channel: str) -> tuple[dict[str, Any], dict[str, Any]]:
    resolved_team = await _resolve_team(client, team)
    resolved_channel = await _resolve_channel(client, resolved_team, channel, strict=True)
    return resolved_team, resolved_channel


def _refusal(err: ODataError, *, what: str, write: bool = True) -> Exception:
    status = getattr(err, "response_status_code", None)
    if status == 401:
        return err  # an expired session stays an auth failure
    message = str(getattr(getattr(err, "error", None), "message", "") or "")
    lowered = message.lower()
    if status == 403 and ("scope" in lowered or "requires one of" in lowered):
        return ScopeAddonDisabledError(
            f"Graph refused {what}: the sign-in does not hold a scope this needs "
            f"({_SCOPES}) ({message}).",
            hint=_HINT,
        )
    if status in (403, 404):
        who = "an owner of" if write else "a member of"
        return ChannelAccessError(
            f"Graph refused {what} ({status}): you may not be {who} this team or channel, "
            f"or the sign-in may lack {_SCOPES}. If you are, set "
            "channel_manage_scopes = true, consent and run `blumkin auth login`"
        )
    if status == 409 or (status == 400 and "already" in lowered):
        return ValueError(f"Graph refused {what}: {message or 'it already exists'}")
    return err


def _role_word(role: str) -> str:
    return "an owner" if role == "owner" else ("a guest" if role == "guest" else "a member")


def _uncertain_create(title: str, team: dict[str, Any]) -> str:
    return (
        f"the answer to creating channel {title!r} in team {team['name']!r} was not seen, so it "
        "may or may not exist; run `channel list` to check before trying again"
    )


def _user(user: str, flag: str = "--user") -> str:
    cleaned = (user or "").strip()
    if not cleaned:
        raise ValueError(f"{flag} is required")
    if "/" in cleaned or any(ch in cleaned for ch in "\r\n\t"):
        raise ValueError(f"{flag} must be a user id, an email or a sign-in name")
    return cleaned


async def _write(
    client: Any,
    request: RequestInformation,
    model: Any,
    *,
    what: str,
    check: Any,
) -> Any:
    """Send one write once; a refusal says what to do, an unseen answer says to check first."""
    try:
        return await client.request_adapter.send_async(request, model, _ERROR_MAP)
    except ODataError as err:
        status = getattr(err, "response_status_code", None)
        if status is not None and int(status) >= 500:
            raise RuntimeError(
                f"the answer to {what} was not seen, so it may or may not have happened; "
                "run `channel members list` to check before trying again"
            ) from err
        special = check(err) if check is not None else None
        raise (special or _refusal(err, what=what)) from err
    except json.JSONDecodeError as err:
        raise RuntimeError(
            f"the answer to {what} could not be read, so it may or may not have happened; "
            "run `channel members list` to check before trying again"
        ) from err
    except ValueError, LookupError:
        raise
    except Exception as err:
        raise RuntimeError(
            f"the answer to {what} was not seen, so it may or may not have happened; "
            "run `channel members list` to check before trying again"
        ) from err


def format_channel_create_human(payload: dict[str, Any]) -> list[str]:
    plan = payload["plan"]
    team = payload["team"]["name"]
    if payload["dry_run"]:
        lines = [f"Would create {plan['kind']} channel {plan['name']!r} in team {team!r}"]
        if plan["owner"]:
            lines.append(f"  owner: {plan['owner']}")
        if plan["description"]:
            lines.append(f"  description: {plan['description']}")
        lines.append("  (dry run: nothing was created)")
        return lines
    created = payload["created"]
    return [
        f"Created {created['kind']} channel {created['name']!r} in team {team!r}",
        f"  id={created['id']}",
    ]


def format_members_human(payload: dict[str, Any]) -> list[str]:
    where = payload["channel"]["name"] if "channel" in payload else payload["team"]["name"]
    kind = "channel" if "channel" in payload else "team"
    members = payload["members"]
    lines = [f"Members of {kind} {where!r}: {len(members)}"]
    for member in members:
        name = member["display_name"] or member["email"] or member["user_id"]
        lines.append(
            f"  {name}  [{member['role']}]  {member['email'] or ''}  user_id={member['user_id']}"
        )
    return lines


def format_member_change_human(payload: dict[str, Any]) -> list[str]:
    channel = payload["channel"]["name"]
    who = payload["user"]
    suffix = ["  (dry run: nothing was changed)"] if payload["dry_run"] else []
    if payload["action"] == "none":
        return [payload.get("note") or f"{who} already has the role {payload.get('role')}", *suffix]
    verb = {
        "add": ("Would add" if payload["dry_run"] else "Added", f"to {channel!r}"),
        "remove": ("Would remove" if payload["dry_run"] else "Removed", f"from {channel!r}"),
        "set-role": (
            "Would make" if payload["dry_run"] else "Made",
            f"{payload.get('role')} of {channel!r}",
        ),
    }[payload["action"]]
    extra = f" as {payload['role']}" if payload["action"] == "add" else ""
    lines = [f"{verb[0]} {who} {verb[1]}{extra}"]
    member = payload.get("member")
    if member and payload["action"] in ("remove", "set-role"):
        # An email is matched against the member's mail address, which is not always the sign-in
        # name, so say exactly who it was.
        lines.append(
            f"  matched: {member['display_name'] or '(no name)'}  {member['email'] or ''}  "
            f"user_id={member['user_id']}"
        )
    return [*lines, *suffix]
