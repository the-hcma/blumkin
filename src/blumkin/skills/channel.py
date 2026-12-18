"""Read Teams channels: ``channel list`` and ``channel last`` (issue #850).

Read side only. Both skills sit behind the ``channel_scopes`` toggle, which the dispatch layer
checks before this module runs, so a profile without the grant makes no Graph call. Output uses
the same field names as ``chat last`` (``body_text``, ``body_html``, ``from_name``, ``created``,
``id``).
"""

from __future__ import annotations

import asyncio
import shlex
import uuid
from datetime import UTC, datetime
from typing import Any

from msgraph.generated.models.body_type import BodyType
from msgraph.generated.models.chat_message import ChatMessage
from msgraph.generated.models.item_body import ItemBody
from msgraph.generated.models.o_data_errors.o_data_error import ODataError
from msgraph.generated.teams.item.channels.item.messages.item.set_reaction import (
    set_reaction_post_request_body as _set_body,
)
from msgraph.generated.teams.item.channels.item.messages.item.unset_reaction import (
    unset_reaction_post_request_body as _unset_body,
)
from msgraph.generated.teams.item.channels.item.messages.messages_request_builder import (
    MessagesRequestBuilder,
)

from blumkin.compose_state import claim_draft, composed_content, record_composed, release_claim
from blumkin.config import BlumkinConfig, load_config
from blumkin.graph import create_graph_client, request_config
from blumkin.graph import failed_before_send as _failed_before_send
from blumkin.graph import single_attempt as _single_attempt
from blumkin.mentions import (
    MembersLoader,
    MembersUnavailable,
    bare_at_warnings,
    bare_email_warnings,
    graph_mentions,
    is_markdown,
    mention_names,
    notified,
)
from blumkin.message_policy import (
    sanitize_chat_html,
    validate_no_html_in_text,
    validate_outbound_text,
)
from blumkin.output import sanitize_terminal
from blumkin.reactions import normalize_reaction, wire_reaction
from blumkin.skills.chat import (
    _attachment_to_dict,
    _compose_chat_body,
    _compose_with_mentions,
    _is_ordinary_message,
    _message_to_dict,
    _reacted_text,
    _require_expected_text,
    _save_attachments,
    body_type_line,
    format_react_human,
    mention_lines,
    refuse_html_text,
)
from blumkin.skills.errors import (
    ChannelAccessError,
    ChannelSelectorError,
    ChatDraftNotFoundError,
    ScopeAddonDisabledError,
)

_CHANNEL_SCOPES_HINT = (
    "Set channel_scopes = true in config.toml once the tenant admin has consented to "
    "ChannelMessage.Read.All, Channel.ReadBasic.All and Team.ReadBasic.All, then delete the "
    "token cache and auth record and run `blumkin auth login`."
)
_TEAMS_NOTE = "Only teams you have joined are listed; Graph cannot show teams you are not in."
_CHANNELS_NOTE = (
    "A private channel appears only if you are a member, so one that is missing may exist; "
    "shared channels are listed with type 'shared' (shared_in marks ones hosted elsewhere)."
)
_CHANNEL_WRITE_SCOPES_HINT = (
    "Set channel_write_scopes = true in config.toml (ChannelMessage.Send needs no admin "
    "consent, but the read scopes do), then delete the token cache and auth record and run "
    "`blumkin auth login`."
)
_CHANNEL_EDIT_SCOPES_HINT = (
    "Set channel_edit_scopes = true in config.toml once the tenant admin has consented to "
    "ChannelMessage.ReadWrite (Graph refuses editing and deleting with ChannelMessage.Edit "
    "alone), then delete the token cache and auth record and run `blumkin auth login`."
)
_CLAIM_SECONDS = 600
_POST_BUDGET_SECONDS = 300  # well inside the claim, so it cannot lapse mid-post
_PAGE_SIZE = 50
# Graph orders channel posts by the last activity of the whole thread, not by when the root
# was posted, so the newest root can sit behind older busy threads: scan this many pages
# (_PAGE_SIZE posts each) before choosing the newest `n`.
_MAX_POST_PAGES = 10
_MAX_LIST_PAGES = 20


async def _collect(first: Any, next_page: Any, *, max_pages: int) -> tuple[list[Any], bool]:
    """All ``value`` rows of a Graph collection, following ``@odata.nextLink``.

    Returns ``(rows, complete)``; ``complete`` is false when ``max_pages`` stopped the walk.
    """
    rows: list[Any] = []
    page = first
    pages = 0
    while page is not None:
        rows.extend(page.value or [])
        pages += 1
        link = getattr(page, "odata_next_link", None)
        if not link:
            return rows, True
        if pages >= max_pages:
            return rows, False
        page = await next_page(link)
    return rows, True


async def team_list(*, config: BlumkinConfig | None = None) -> dict[str, Any]:
    """The teams the signed-in user has joined (Graph lists no others), with archived state."""
    cfg = config or load_config()
    client = create_graph_client(cfg)
    items = sorted(await _joined_teams(client), key=lambda item: item["name"].casefold())
    return {"items": items, "notes": [_TEAMS_NOTE]}


async def channel_list(
    *,
    team: str,
    config: BlumkinConfig | None = None,
) -> dict[str, Any]:
    """The channels of one team the user belongs to, with each channel's type.

    Standard, private and hosted shared channels come from the team itself (a private channel
    only if the caller is a member); shared channels hosted by another team or tenant come
    from the team's ``incomingChannels`` and carry ``shared_in: true``. ``notes`` says what
    Graph cannot show.
    """
    cfg = config or load_config()
    client = create_graph_client(cfg)
    resolved = await _resolve_team(client, team)
    items, degraded = await _team_channels(client, resolved)
    items.sort(key=lambda item: str(item["name"]).casefold())
    notes = [_CHANNELS_NOTE]
    if degraded is not None:
        notes.append(
            f"Shared channels could not be read (HTTP {degraded}); channels hosted by another "
            "team may be missing from this list. Try again."
        )
    return {"items": items, "notes": notes, "team": resolved}


async def channel_last(
    *,
    team: str,
    channel: str,
    n: int = 5,
    replies: bool = False,
    before: str | None = None,
    config: BlumkinConfig | None = None,
    resolved: tuple[dict[str, Any], dict[str, Any]] | None = None,
    max_pages: int | None = None,
) -> dict[str, Any]:
    """The latest ``n`` posts of one channel, newest first, optionally with thread replies.

    ``before`` is the ``next_before`` cursor of an earlier call (``CREATED|ID``): only posts
    that sort after it (older, or created at the same instant with a smaller id) are returned,
    so paging back never repeats a post. A post can be missed when later replies pushed its
    thread past the scan window: Graph orders posts by last activity, not by creation, so each
    call rescans the same newest pages (so every cursor comes from one candidate set), and when
    the window is exhausted the result says so in ``notes`` instead of looking like the end.

    ``resolved`` (the team and channel an earlier call returned) skips looking them up again, and
    ``max_pages`` bounds the scan: a watch uses both, since it polls every few seconds.
    """
    if n < 1:
        raise ValueError("--n must be >= 1")
    cursor = (before or "").strip() or None
    limit = _parse_cursor(cursor) if cursor is not None else None
    if cursor is not None and limit is None:
        raise ValueError(
            "--before must be the `next_before` value of an earlier `channel last --json` "
            "(CREATED|ID, an ISO 8601 timestamp and a post id)"
        )
    cfg = config or load_config()
    client = create_graph_client(cfg)
    if resolved is not None:
        resolved_team, resolved_channel = resolved
    else:
        resolved_team = await _resolve_team(client, team)
        resolved_channel = await _resolve_channel(client, resolved_team, channel)
    builder = client.teams.by_team_id(resolved_team["id"]).channels.by_channel_id(
        resolved_channel["id"]
    )
    query = MessagesRequestBuilder.MessagesRequestBuilderGetQueryParameters(top=_PAGE_SIZE)
    try:
        rows, complete = await _collect(
            await builder.messages.get(request_config(query)),
            lambda link: builder.messages.with_url(link).get(),
            max_pages=_MAX_POST_PAGES if max_pages is None else max_pages,
        )
        seen: set[str] = set()
        roots = []
        for msg in rows:
            if not _is_ordinary_message(msg) or str(msg.id) in seen:
                continue
            seen.add(str(msg.id))
            if limit is not None and not _sorts_after(msg, limit):
                continue
            roots.append(msg)
        roots.sort(key=_sort_key, reverse=True)
        more = len(roots) > n
        items = []
        for msg in roots[:n]:
            item = _message_to_dict(msg)
            thread = await _replies(builder, str(msg.id)) if replies and msg.id else None
            item["replies"] = thread[0] if thread else None
            item["replies_complete"] = thread[1] if thread else None
            items.append(item)
    except ODataError as err:
        raise _translate(
            err, what=f"channel {resolved_channel['name']!r}", channel=resolved_channel
        ) from err
    notes: list[str] = []
    if not complete and not items and cursor is not None:
        notes.append(
            "No older post was found in the scanned window, but older posts may exist beyond "
            "it; Graph lists channel posts by last activity, so this tool cannot page further."
        )
    return {
        "channel": resolved_channel,
        "complete": complete,  # false: only the newest scanned pages were considered
        "items": items,
        # Pass this as --before for the next older page; None when nothing older was seen.
        "next_before": (
            f"{items[-1]['created']}|{items[-1]['id']}"
            if items and (more or not complete)
            else None
        ),
        "notes": notes,
        "team": resolved_team,
    }


def _as_utc(value: Any) -> datetime | None:
    if isinstance(value, str):
        parsed = _parse_cursor(value)
        when = parsed[0] if parsed else None
    else:
        when = value
    if not isinstance(when, datetime):
        return None
    return when if when.tzinfo else when.replace(tzinfo=UTC)


def _parse_cursor(value: str) -> tuple[datetime, str] | None:
    """``CREATED|ID`` (the id is optional for a hand-typed timestamp) as ``(when, id)``."""
    if value.count("|") > 1:
        return None
    stamp, sep, post_id = value.partition("|")
    if sep and not post_id.strip():
        return None
    try:
        parsed = datetime.fromisoformat(stamp.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)), post_id.strip()


def _sort_key(msg: Any) -> tuple[datetime, str]:
    return _as_utc(msg.created_date_time) or datetime.min.replace(tzinfo=UTC), str(msg.id)


def _sorts_after(msg: Any, limit: tuple[datetime, str]) -> bool:
    """True when ``msg`` is older than the cursor, or created at its instant with a smaller id."""
    when = _as_utc(msg.created_date_time)
    if when is None:
        return False
    if when != limit[0]:
        return when < limit[0]
    return bool(limit[1]) and str(msg.id) < limit[1]


async def channel_thread(
    *,
    team: str,
    channel: str,
    message_id: str,
    config: BlumkinConfig | None = None,
) -> dict[str, Any]:
    """One post and every reply to it, replies oldest first, each tied to the parent id."""
    mid = message_id.strip()
    if not mid:
        raise ValueError("--message-id is required")
    cfg = config or load_config()
    client = create_graph_client(cfg)
    resolved_team = await _resolve_team(client, team)
    resolved_channel = await _resolve_channel(client, resolved_team, channel)
    builder = client.teams.by_team_id(resolved_team["id"]).channels.by_channel_id(
        resolved_channel["id"]
    )
    await _require_thread_root(client, resolved_team, resolved_channel, mid)
    try:
        root = await builder.messages.by_chat_message_id(mid).get()
        found, complete = await _replies(builder, mid)
    except ODataError as err:
        raise _translate(err, what=f"message {mid!r}", channel=resolved_channel) from err
    post = _message_to_dict(root)
    for reply in found:
        reply["parent_id"] = mid
    return {
        "channel": resolved_channel,
        "complete": complete,
        "message": post,
        "replies": found,
        "team": resolved_team,
    }


async def _attachment_target(
    cfg: BlumkinConfig, team: str, channel: str, message_id: str
) -> tuple[dict[str, Any], dict[str, Any], Any, str]:
    mid = message_id.strip()
    if not mid:
        raise ValueError("--message-id is required")
    client = create_graph_client(cfg)
    resolved_team = await _resolve_team(client, team)
    resolved_channel = await _resolve_channel(client, resolved_team, channel)
    builder = client.teams.by_team_id(resolved_team["id"]).channels.by_channel_id(
        resolved_channel["id"]
    )
    try:
        message = await builder.messages.by_chat_message_id(mid).get()
    except ODataError as err:
        if getattr(err, "response_status_code", None) == 404:
            raise LookupError(
                f"no post {mid!r} in channel {resolved_channel['name']!r}; pass the id of a post "
                "that starts a thread (from `channel last --json`), not a reply's id"
            ) from err
        raise _translate(err, what=f"message {mid!r}", channel=resolved_channel) from err
    return resolved_team, resolved_channel, message, mid


async def channel_attachments_list(
    *,
    team: str,
    channel: str,
    message_id: str,
    config: BlumkinConfig | None = None,
) -> dict[str, Any]:
    """The attachments of one channel post (a post, not a reply: pass the post's id)."""
    cfg = config or load_config()
    resolved_team, resolved_channel, message, mid = await _attachment_target(
        cfg, team, channel, message_id
    )
    return {
        "attachments": [
            _attachment_to_dict(att) for att in (getattr(message, "attachments", None) or [])
        ],
        "channel": resolved_channel,
        "message_id": mid,
        "team": resolved_team,
    }


async def channel_attachments_download(
    *,
    team: str,
    channel: str,
    message_id: str,
    out: str,
    attachment_id: str | None = None,
    download_all: bool = False,
    config: BlumkinConfig | None = None,
) -> dict[str, Any]:
    """Download the files attached to one channel post (needs ``files_scopes``)."""
    if not out.strip():
        raise ValueError("--out is required")
    aid = (attachment_id or "").strip() or None
    if bool(aid) == bool(download_all):
        raise ValueError("provide exactly one of --attachment-id or --all")
    cfg = config or load_config()
    listed = await channel_attachments_list(
        team=team, channel=channel, message_id=message_id, config=cfg
    )
    saved, skipped = await _save_attachments(
        cfg,
        listed["attachments"],
        listed["message_id"],
        out=out,
        attachment_id=aid,
        download_all=download_all,
    )
    return {
        "channel": listed["channel"],
        "message_id": listed["message_id"],
        "saved": saved,
        "skipped": skipped,
        "team": listed["team"],
    }


_AUDIENCE = {
    "private": "only the members of this private channel",
    "shared": "everyone in this shared channel, including people outside the team",
    "standard": "every member of the team",
}


async def channel_draft(
    *,
    team: str,
    channel: str,
    text: str,
    reply_to: str | None = None,
    body_type: str | None = None,
    allow_mass_mention: bool = False,
    config: BlumkinConfig | None = None,
) -> dict[str, Any]:
    """Compose a channel post, or a reply in a thread, locally. Nothing is sent (issue #856).

    Teams holds no server-side draft, so the resolved team and channel and the composed body
    are stashed in blumkin's own per-profile compose state under a fresh ``draft_id``;
    ``channel send --draft-id ... --yes`` reads them back. The audience is part of the
    result so the author sees who will read it before confirming. A reply is checked against
    Graph now: the message must exist in this channel and be a thread root, because Teams
    cannot reply to a reply.
    """
    cfg = config or load_config()
    refuse_html_text(text, body_type, config=cfg)  # before any lookup, so the hint is not hidden
    md = is_markdown(body_type)
    has_mentions = bool(mention_names(text, md))
    mentions: list[dict[str, Any]] = []
    warnings = [*bare_at_warnings(text, md), *bare_email_warnings(text, md)]
    if not has_mentions:  # a plain body is validated before any Graph call
        body_text, kind = _compose_chat_body(text, body_type, config=cfg)
    client = create_graph_client(cfg)
    resolved_team = await _resolve_team(client, team)
    resolved_channel = await _resolve_channel(client, resolved_team, channel, strict=True)
    if has_mentions:
        # Mentions are resolved against this team and channel (`@[channel]` and `@[team]` need
        # them), so the body is composed once both are known; nothing is stored before then.
        body_text, kind, mentions, warnings = await _compose_with_mentions(
            text,
            body_type,
            config=cfg,
            mass_targets={"channel": resolved_channel, "team": resolved_team},
            allow_mass=allow_mass_mention,
            members=_members_loader(client, resolved_team, resolved_channel, cfg),
        )
    root_id = (reply_to or "").strip() or None
    if reply_to is not None and root_id is None:
        raise ValueError("--reply-to must be a message id")
    if root_id is not None:
        await _require_thread_root(client, resolved_team, resolved_channel, root_id)
    draft_id = f"channel-send-{uuid.uuid4().hex}"
    record_composed(
        cfg,
        draft_id,
        content={
            "body_type": kind,
            "channel": resolved_channel,
            "kind": "channel-send",
            "mentions": mentions,
            "reply_to": root_id,
            "team": resolved_team,
            "text": body_text,
        },
    )
    kind_of = str(resolved_channel.get("type") or "standard")
    return {
        "audience": {
            "channel": resolved_channel["name"],
            "channel_type": kind_of,
            "member_count": None,  # needs ChannelMember.Read.All, which blumkin does not request
            "readers": _AUDIENCE.get(kind_of, _AUDIENCE["standard"]),
            "team": resolved_team["name"],
        },
        "channel": resolved_channel,
        "draft": {
            "body_type": kind,
            "id": draft_id,
            "mentions": mentions,
            "reply_to": root_id,
            "text": body_text,
        },
        "notifies": notified(mentions),
        "team": resolved_team,
        "warnings": warnings,
    }


async def channel_send(
    *,
    draft_id: str,
    config: BlumkinConfig | None = None,
) -> dict[str, Any]:
    """Post a draft made by ``channel draft``: a new post, or a reply in its thread.

    The draft is claimed before the post, so a second send of it (concurrent, or retried after
    an outcome nobody saw) is refused until the claim lapses. The post is made without the
    Graph client's automatic retry, so it is exactly one attempt and its result is unambiguous.
    The claim is released when that attempt provably posted nothing: Graph refused it with a 4xx,
    or it failed before leaving (a sign-in error, a failed connect). A timeout, a cancellation,
    a 5xx or any other failure keeps the claim: the message may exist, and posting it again
    would repeat it in the channel.
    """
    cfg = config or load_config()
    draft = _require_channel_draft(cfg, draft_id)
    body = _draft_body(cfg, draft)  # local checks first, so a refusal here claims nothing
    if not claim_draft(cfg, draft_id, ttl_seconds=_CLAIM_SECONDS):
        raise ValueError(
            f"draft {draft_id!r} is already being sent, or a send ended with an unknown "
            f"result; check `channel last` before trying again, or wait {_CLAIM_SECONDS} seconds"
        )
    team, channel = draft["team"], draft["channel"]
    client = create_graph_client(cfg)
    builder = client.teams.by_team_id(team["id"]).channels.by_channel_id(channel["id"])
    reply_to = draft.get("reply_to")
    target = (
        builder.messages.by_chat_message_id(str(reply_to)).replies if reply_to else builder.messages
    )
    message = ChatMessage(body=body)
    if draft.get("mentions"):
        message.mentions = graph_mentions(draft["mentions"])
    try:
        # Bound the whole call (the Graph client's own timeouts are per phase and its retry
        # middleware can wait on Retry-After) well inside the claim, so the claim cannot lapse
        # while this post is still in flight; an overrun is an unknown outcome (claim kept).
        created = await asyncio.wait_for(
            target.post(message, request_configuration=_single_attempt()),
            timeout=_POST_BUDGET_SECONDS,
        )
    except ODataError as err:
        status = getattr(err, "response_status_code", None)
        if isinstance(status, int) and status < 500:
            release_claim(cfg, draft_id)  # a clear refusal: nothing was posted
        raise _translate(
            err, what=f"posting to channel {channel['name']!r}", channel=channel, write=True
        ) from err
    except Exception as err:
        if _failed_before_send(err):
            release_claim(cfg, draft_id)  # the request never left: safe to retry
        raise
    if created is None:
        raise RuntimeError("channel message create returned empty response")
    return {
        "channel": channel,
        "message": _message_to_dict(created),
        "reply_to": reply_to,
        "team": team,
    }


def _message_builder(
    client: Any,
    team: dict[str, Any],
    channel: dict[str, Any],
    message_id: str,
    reply_to: str | None,
) -> Any:
    """The Graph builder for a post, or for a reply when ``reply_to`` names its thread's post."""
    posts = client.teams.by_team_id(team["id"]).channels.by_channel_id(channel["id"]).messages
    if reply_to:
        # the generated SDK names the reply lookup `by_chat_message_id1`
        return posts.by_chat_message_id(reply_to).replies.by_chat_message_id1(message_id)
    return posts.by_chat_message_id(message_id)


async def _own_message(
    client: Any,
    team: dict[str, Any],
    channel: dict[str, Any],
    message_id: str,
    reply_to: str | None,
    *,
    verb: str = "edit",
) -> Any:
    """Read one post or reply and refuse unless the signed-in user wrote it (and it is live).

    Teams lets a member edit and delete only their own messages, so another person's post is
    refused here, before any write is attempted.
    """
    try:
        message = await _message_builder(client, team, channel, message_id, reply_to).get()
        me = await client.me.get()
    except ODataError as err:
        if getattr(err, "response_status_code", None) == 404:
            raise LookupError(
                f"no {'reply' if reply_to else 'post'} {message_id!r} in channel "
                f"{channel['name']!r}; pass the id from `channel last --json` "
                "(for a reply, also --reply-to with the id of the post that starts the thread)"
            ) from err
        raise _translate(
            err, what=f"message {message_id!r}", channel=channel, write=True, verb=verb
        ) from err
    if message is None or not message.id:
        raise LookupError(f"no message {message_id!r} in channel {channel['name']!r}")
    if me is None or not me.id:
        raise RuntimeError("could not read the signed-in user to check who wrote the message")
    author = getattr(getattr(getattr(message, "from_", None), "user", None), "id", None)
    if not author or str(author) != str(me.id):
        raise ValueError(
            f"message {message_id!r} was not written by you, and Teams lets you change only "
            "your own messages. Nothing was changed."
        )
    if getattr(message, "deleted_date_time", None):
        raise ValueError(f"message {message_id!r} is already deleted")
    return message


async def channel_edit_draft(
    *,
    team: str,
    channel: str,
    message_id: str,
    text: str,
    reply_to: str | None = None,
    body_type: str | None = None,
    config: BlumkinConfig | None = None,
) -> dict[str, Any]:
    """Compose a replacement body for one of your own channel posts; nothing changes yet.

    Ownership is checked now (and again at ``channel edit``), so a post by someone else is
    refused before any draft exists. ``@[name]`` mentions are resolved like in ``channel draft``
    (guests included): an edit replaces the whole body and its mentions, so a post that already
    tags people keeps those tags only for the names written again, and the result says who is
    newly tagged (``notifies``) and whose tag the edit drops (``warnings``).
    """
    mid = message_id.strip()
    if not mid:
        raise ValueError("--message-id is required")
    cfg = config or load_config()
    refuse_html_text(text, body_type, config=cfg)  # before any lookup, so the hint is not hidden
    md = is_markdown(body_type)
    has_mentions = bool(mention_names(text, md))
    mentions: list[dict[str, Any]] = []
    warnings = [*bare_at_warnings(text, md), *bare_email_warnings(text, md)]
    if not has_mentions:  # a plain body is validated before any Graph call
        body_text, kind = _compose_chat_body(text, body_type, config=cfg)
    parent = (reply_to or "").strip() or None
    client = create_graph_client(cfg)
    resolved_team = await _resolve_team(client, team)
    resolved_channel = await _resolve_channel(client, resolved_team, channel, strict=True)
    current = await _own_message(client, resolved_team, resolved_channel, mid, parent)
    if has_mentions:
        body_text, kind, mentions, warnings = await _compose_with_mentions(
            text,
            body_type,
            config=cfg,
            mass_targets={"channel": resolved_channel, "team": resolved_team},
            allow_mass=False,  # an edit never opens a mass mention
            members=_members_loader(client, resolved_team, resolved_channel, cfg),
        )
    if any(m.get("kind") != "user" for m in mentions):
        # Whatever the profile's forbid_mass_mentions says: an edit must not notify a whole
        # channel or team, and a post that needs that is a new message.
        raise ValueError(
            "@[channel] and @[team] are not supported when editing a post; post a new message "
            "to mention everyone"
        )
    before = _message_to_dict(current)["mentions"]
    already = _tagged_users(before)
    now = {str(m["user_id"]) for m in mentions}
    # An edit never carries a @channel / @team tag, so every one the post has is dropped; a
    # person's tag is kept only when that account is tagged again (a name can repeat).
    dropped = list(
        dict.fromkeys(
            str(m["name"]) for m in before if m.get("user_id") and str(m["user_id"]) not in now
        )
    )
    dropped_mass = list(dict.fromkeys(str(m["name"]) for m in before if not m.get("user_id")))
    if dropped:
        warnings = [
            *warnings,
            f"this edit drops the tag for {', '.join(dropped)}: write @[name] again to keep it",
        ]
    if dropped_mass:
        warnings = [
            *warnings,
            f"this edit drops the @{', @'.join(dropped_mass)} tag, and an edit cannot keep a tag "
            "that is not a person (a channel, team or app): post a new message to tag it again",
        ]
    newly = [m for m in mentions if str(m["user_id"]) not in already]
    draft_id = f"channel-edit-{uuid.uuid4().hex}"
    record_composed(
        cfg,
        draft_id,
        content={
            "body_type": kind,
            "channel": resolved_channel,
            "had_mentions": bool(before),
            "kind": "channel-edit",
            "mentions": mentions,
            "message_id": mid,
            "reply_to": parent,
            "tagged_users": sorted(already),
            "team": resolved_team,
            "text": body_text,
        },
    )
    return {
        "channel": resolved_channel,
        "current": _message_to_dict(current),
        "draft": {
            "body_type": kind,
            "id": draft_id,
            "mentions": mentions,
            "message_id": mid,
            "reply_to": parent,
            "text": body_text,
        },
        "notifies": notified(newly),
        "team": resolved_team,
        "warnings": warnings,
    }


async def channel_edit(
    *,
    draft_id: str,
    config: BlumkinConfig | None = None,
) -> dict[str, Any]:
    """Replace the body of your own post with a draft made by ``channel edit-draft``.

    The draft is claimed first, so a concurrent second ``edit`` is refused; the claim is
    released when the PATCH fails, because replacing a body with the same text is harmless to
    repeat. Ownership is checked again right before the write.
    """
    cfg = config or load_config()
    draft = _require_channel_draft(cfg, draft_id, kind="channel-edit")
    body = _draft_body(cfg, draft)
    team, channel = draft["team"], draft["channel"]
    mid, parent = str(draft["message_id"]), draft.get("reply_to")
    client = create_graph_client(cfg)  # before the claim, so a sign-in failure claims nothing
    if not claim_draft(cfg, draft_id, ttl_seconds=_CLAIM_SECONDS):
        raise ValueError(
            f"draft {draft_id!r} is already being applied; check `channel last` or wait "
            f"{_CLAIM_SECONDS} seconds"
        )
    target = _message_builder(client, team, channel, mid, parent)

    async def apply() -> None:
        current = await _own_message(client, team, channel, mid, parent)
        tagged_now = sorted(_tagged_users(_message_to_dict(current)["mentions"]))
        # A draft from before the snapshot existed is taken to have seen no tags.
        if tagged_now != (draft.get("tagged_users") or []):
            raise ValueError(
                f"the tags on message {mid!r} changed after this draft was composed, so who it "
                "would notify is no longer what was shown; run `channel edit-draft` again. "
                "Nothing was changed."
            )
        message = ChatMessage(body=body)
        if draft.get("mentions"):
            message.mentions = graph_mentions(draft["mentions"])
        elif draft.get("had_mentions"):
            message.mentions = []  # the edit drops every tag the post had
        await target.patch(message, request_configuration=_single_attempt())

    try:
        # The ownership read and the PATCH share one budget well inside the claim, so the claim
        # cannot lapse while this edit is still in flight.
        await asyncio.wait_for(apply(), timeout=_POST_BUDGET_SECONDS)
    except ODataError as err:
        release_claim(cfg, draft_id)
        raise _translate(
            err, what=f"editing message {mid!r}", channel=channel, write=True, verb="edit"
        ) from err
    except BaseException:
        release_claim(cfg, draft_id)
        raise
    # The edit has happened; the claim stays so the draft cannot be applied again over a later
    # edit. Reading the result back is only for the report, so its failure is not an edit failure.
    try:
        updated = await target.get()
    except Exception:
        updated = None
    if updated is None:
        return {
            "channel": channel,
            "edited": mid,
            "message": None,
            "reply_to": parent,
            "team": team,
        }
    return {
        "channel": channel,
        "message": _message_to_dict(updated),
        "reply_to": parent,
        "team": team,
    }


async def channel_delete(
    *,
    team: str,
    channel: str,
    message_id: str,
    expected_text: str,
    reply_to: str | None = None,
    config: BlumkinConfig | None = None,
) -> dict[str, Any]:
    """Soft-delete one of your own posts, once the caller proves it just read it.

    ``--expected-text`` must equal the post's current body text (after trimming), a fresh
    ``channel last`` / ``channel thread`` read standing in for the compose cooldown, exactly
    as ``chat delete`` does. Someone else's post is refused before any write.
    """
    mid = message_id.strip()
    want = expected_text.strip()
    if not mid:
        raise ValueError("--message-id is required")
    if not want:
        raise ValueError("--expected-text must be non-empty")
    cfg = config or load_config()
    parent = (reply_to or "").strip() or None
    client = create_graph_client(cfg)
    resolved_team = await _resolve_team(client, team)
    resolved_channel = await _resolve_channel(client, resolved_team, channel, strict=True)
    current = await _own_message(
        client, resolved_team, resolved_channel, mid, parent, verb="delete"
    )
    actual = str(_message_to_dict(current)["body_text"]).strip()
    if actual != want:
        raise ValueError(
            "--expected-text does not match the current post body; re-read it with "
            "`channel last` / `channel thread` first to confirm you are deleting the right post"
        )
    try:
        await _message_builder(
            client, resolved_team, resolved_channel, mid, parent
        ).soft_delete.post()
    except ODataError as err:
        raise _translate(
            err,
            what=f"deleting message {mid!r}",
            channel=resolved_channel,
            write=True,
            verb="delete",
        ) from err
    return {"channel": resolved_channel, "deleted": mid, "reply_to": parent, "team": resolved_team}


async def channel_react(
    *,
    team: str,
    channel: str,
    message_id: str,
    reaction: str,
    expected_text: str,
    remove: bool = False,
    reply_to: str | None = None,
    config: BlumkinConfig | None = None,
) -> dict[str, Any]:
    """React to (or, with ``remove``, take back a reaction from) a channel post or reply.

    ``--expected-text`` must match the post's current body (after trimming), a fresh ``channel
    last`` / ``channel thread`` read standing in for the compose step, as ``channel delete`` does;
    an empty value matches a post with no text. The message is read first, so a wrong id, a
    deleted message or stale text fails before any write. It may be anyone's, since Teams lets
    every member react. Setting the same reaction twice is harmless, and ``remove`` is its undo.
    """
    mid = message_id.strip()
    if not mid:
        raise ValueError("--message-id is required")
    kind = normalize_reaction(reaction)
    cfg = config or load_config()
    parent = (reply_to or "").strip() or None
    client = create_graph_client(cfg)
    resolved_team = await _resolve_team(client, team)
    resolved_channel = await _resolve_channel(client, resolved_team, channel, strict=True)
    builder = _message_builder(client, resolved_team, resolved_channel, mid, parent)
    # The read-first check needs the read scopes (channel_scopes, admin consent), which the write
    # toggle also turns on; a refusal here names those, not the write toggle that is already on.
    try:
        message = await builder.get()
    except ODataError as err:
        if getattr(err, "response_status_code", None) == 404:
            raise LookupError(
                f"no {'reply' if parent else 'post'} {mid!r} in channel "
                f"{resolved_channel['name']!r}; pass the id from `channel last --json` "
                "(for a reply, also --reply-to with the id of the post that starts the thread)"
            ) from err
        raise _translate(
            err, what=f"reading message {mid!r}", channel=resolved_channel, verb="react"
        ) from err
    if message is None or not message.id:
        raise LookupError(f"no message {mid!r} in channel {resolved_channel['name']!r}")
    if getattr(message, "deleted_date_time", None):
        raise ValueError(f"message {mid!r} is deleted, so it cannot be reacted to")
    _require_expected_text(message, expected_text)
    try:
        if remove:
            await builder.unset_reaction.post(
                _unset_body.UnsetReactionPostRequestBody(reaction_type=wire_reaction(kind))
            )
        else:
            await builder.set_reaction.post(
                _set_body.SetReactionPostRequestBody(reaction_type=wire_reaction(kind))
            )
    except ODataError as err:
        raise _translate(
            err,
            what=f"reacting to message {mid!r}",
            channel=resolved_channel,
            write=True,
            verb="react",
        ) from err
    return {
        "channel": resolved_channel,
        "message_id": mid,
        "message_text": _reacted_text(message),
        "reaction": kind,
        "removed": remove,
        "reply_to": parent,
        "team": resolved_team,
    }


def _draft_body(cfg: BlumkinConfig, draft: dict[str, Any]) -> ItemBody:
    """The Graph body for a stored draft, revalidated against the outbound policy."""
    kind = str(draft.get("body_type") or "text")
    content = str(draft["text"])
    if kind != "text":
        content = sanitize_chat_html(content, allow_mentions=bool(draft.get("mentions")))
    validate_no_html_in_text(content, config=cfg, body_type=kind)  # a draft stored earlier
    validate_outbound_text(content, config=cfg, field_name="chat text")
    return ItemBody(
        content=content, content_type=BodyType.Html if kind != "text" else BodyType.Text
    )


def _require_channel_draft(
    config: BlumkinConfig, draft_id: str, *, kind: str = "channel-send"
) -> dict[str, Any]:
    content = composed_content(config, draft_id)
    if not isinstance(content, dict) or content.get("kind") != kind:
        raise ChatDraftNotFoundError(
            f"no composed channel draft found for --draft-id {draft_id!r}; it may have "
            "already been used, expired, or never existed - run "
            f"`{'channel edit-draft' if kind == 'channel-edit' else 'channel draft'}` again"
        )
    return content


async def _require_thread_root(
    client: Any, team: dict[str, Any], channel: dict[str, Any], message_id: str
) -> None:
    """The message to reply to must exist in this channel and not itself be a reply."""
    builder = client.teams.by_team_id(team["id"]).channels.by_channel_id(channel["id"])
    try:
        message = await builder.messages.by_chat_message_id(message_id).get()
    except ODataError as err:
        if getattr(err, "response_status_code", None) == 404:
            raise LookupError(
                f"no post {message_id!r} in channel {channel['name']!r}; pass the id of a post "
                "that starts a thread (from `channel last --json`), not a reply's id"
            ) from err
        raise _translate(err, what=f"message {message_id!r}", channel=channel) from err
    if message is None:
        raise LookupError(f"no message {message_id!r} in channel {channel['name']!r}")
    if getattr(message, "reply_to_id", None):
        raise ValueError(
            f"message {message_id!r} is itself a reply; Teams replies attach to the post "
            f"that starts the thread ({message.reply_to_id}), so pass that id"
        )


async def _replies(builder: Any, message_id: str) -> tuple[list[dict[str, Any]], bool]:
    replies = builder.messages.by_chat_message_id(message_id).replies
    rows, complete = await _collect(
        await replies.get(),
        lambda link: replies.with_url(link).get(),
        max_pages=_MAX_LIST_PAGES,
    )
    found = [_message_to_dict(msg) for msg in rows if _is_ordinary_message(msg)]
    return sorted(found, key=lambda item: str(item["created"] or "")), complete


async def _resolve_team(client: Any, team: str) -> dict[str, Any]:
    needle = team.strip()
    if not needle:
        raise ValueError("--team is required")
    return _pick(await _joined_teams(client), needle, kind="team")


async def _joined_teams(client: Any) -> list[dict[str, Any]]:
    try:
        rows, _ = await _collect(
            await client.me.joined_teams.get(),
            lambda link: client.me.joined_teams.with_url(link).get(),
            max_pages=_MAX_LIST_PAGES,
        )
    except ODataError as err:
        raise _translate(err, what="your teams") from err
    return [
        {
            "archived": bool(getattr(t, "is_archived", False)),
            "id": str(t.id),
            "name": str(t.display_name or ""),
        }
        for t in rows
        if t.id
    ]


async def _resolve_channel(
    client: Any, team: dict[str, Any], channel: str, *, strict: bool = False
) -> dict[str, Any]:
    """The team's channel named or identified by ``channel``.

    ``strict`` is for callers whose choice has a blast radius (a draft): when the shared-in
    lookup failed, a name is refused rather than resolved against an incomplete candidate
    set, because a same-named shared channel might have been the one meant. An exact id of
    an owned channel never needs that lookup, so it always works.
    """
    needle = channel.strip()
    if not needle:
        raise ValueError("--channel is required")
    own = [_channel_to_dict(c) for c in await _own_channels(client, team) if c.id]
    by_id = [c for c in own if c["id"] == needle]
    if by_id:
        return by_id[0]  # an exact id of the team's own channel needs no shared lookup
    # A name is matched across the team's own and the shared-in channels together, so an exact
    # shared-in name beats a substring of an owned one and a name in both is ambiguous.
    shared, degraded = await _shared_channels(client, team, {c["id"] for c in own})
    picked = _pick(
        [*own, *(_channel_to_dict(c, shared_in=True) for c in shared)], needle, kind="channel"
    )
    if degraded is not None and strict:
        raise ChannelSelectorError(
            f"could not check the channels shared into team {team['name']!r} (HTTP {degraded}), "
            f"so the name {needle!r} might be ambiguous; pass the channel id from "
            "`channel list --json`, or retry"
        )
    if degraded is not None and str(picked["name"]).casefold() != needle.casefold():
        # The shared-in lookup failed, so a partial name that picked an owned channel might
        # really mean a shared-in one: refuse to guess instead of reading the wrong channel.
        raise ChannelSelectorError(
            f"could not check the channels shared into team {team['name']!r} (HTTP {degraded}), "
            f"so {needle!r} may not mean {picked['name']!r}; pass the exact name or id, or retry"
        )
    if picked["shared_in"]:
        raise ChannelSelectorError(
            f"{picked['name']!r} is a channel shared into team {team['name']!r} from another "
            "team; reading channels hosted elsewhere is not supported yet"
        )
    return picked


async def _team_channels(
    client: Any, team: dict[str, Any]
) -> tuple[list[dict[str, Any]], int | None]:
    """Every channel of the team as dicts, plus those shared into it from elsewhere.

    The team's own ``/channels`` call already returns the shared channels the team hosts
    itself (type ``shared``, readable). Channels hosted by another team or tenant come from
    ``incomingChannels`` and carry ``shared_in: true``; they are listed but not readable yet.
    The second value is the HTTP status when that optional lookup was throttled or failed (the
    list may then lack shared-in channels), else ``None``.
    """
    own = await _own_channels(client, team)
    shared, degraded = await _shared_channels(client, team, {str(c.id) for c in own})
    items = [
        *(_channel_to_dict(c) for c in own),
        *(_channel_to_dict(c, shared_in=True) for c in shared),
    ]
    return items, degraded


async def _own_channels(client: Any, team: dict[str, Any]) -> list[Any]:
    """The team's own channels (all pages), with Graph refusals translated."""
    builder = client.teams.by_team_id(team["id"]).channels
    try:
        rows, _ = await _collect(
            await builder.get(),
            lambda link: builder.with_url(link).get(),
            max_pages=_MAX_LIST_PAGES,
        )
    except ODataError as err:
        raise _translate(err, what=f"the channels of team {team['name']!r}") from err
    return rows


async def _shared_channels(
    client: Any, team: dict[str, Any], seen: set[str]
) -> tuple[list[Any], int | None]:
    """Channels shared into the team (``incomingChannels``) and a degraded-status marker.

    A 404, or a 403 that is not about a missing scope, means the team has none the caller may
    see: no channels, no marker. Any other failure of this optional lookup (429, 5xx, ...) adds
    no channels and returns the status as the marker, so a listing can say it may be incomplete
    and a name lookup can refuse to guess. A 403 that names a missing scope (consent) and a 401
    still raise, so a consent or sign-in problem is never hidden.
    """
    builder = client.teams.by_team_id(team["id"]).incoming_channels
    try:
        rows, _ = await _collect(
            await builder.get(),
            lambda link: builder.with_url(link).get(),
            max_pages=_MAX_LIST_PAGES,
        )
    except ODataError as err:
        status = getattr(err, "response_status_code", None)
        translated = _translate(err, what=f"the shared channels of team {team['name']!r}")
        if status in (403, 404) and not isinstance(translated, ScopeAddonDisabledError):
            return [], None
        if status == 401 or isinstance(translated, ScopeAddonDisabledError):
            raise translated from err  # sign-in and consent problems are never hidden
        return [], status
    return [c for c in rows if c.id and str(c.id) not in seen], None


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
        raise ChannelSelectorError(
            f"ambiguous {kind} {needle!r} ({len(matches)} match); pass the id of one of: {listed}"
        )
    return matches[0]


def _members_loader(
    client: Any, team: dict[str, Any], channel: dict[str, Any], config: BlumkinConfig
) -> MembersLoader:
    """A reader of the people a post to this channel reaches (#936).

    A private channel has its own members and a shared channel its ``allMembers`` (the direct
    ones plus those who come through a team); any other channel is read through the team's.
    Guests (B2B users) are in these lists but not in the directory search. Only a member's
    account id, display name and email are kept. Reading them needs ``channel_member_scopes``
    (TeamMember.Read.All and ChannelMember.Read.All, both of which may need tenant admin
    consent); with it off, a refusal from Graph, or a list too long to read whole, the loader
    raises ``MembersUnavailable`` so the mention keeps its own error. The outcome, a failure
    included, is kept, so Graph is asked at most once however many mentions need it.
    """
    cache: list[list[dict[str, Any]] | MembersUnavailable] = []
    kind = channel.get("type")
    team_api = client.teams.by_team_id(team["id"])
    if kind in ("private", "shared"):
        api = team_api.channels.by_channel_id(channel["id"])
        listing = api.all_members if kind == "shared" else api.members
        what = f"channel {channel['name']!r}"
        scope = "ChannelMember.Read.All"
    else:
        api = team_api
        listing = api.members
        what = f"team {team['name']!r}"
        scope = "TeamMember.Read.All"

    async def load() -> list[dict[str, Any]]:
        if not cache:
            try:
                cache.append(await read())
            except MembersUnavailable as err:
                cache.append(err)
        outcome = cache[0]
        if isinstance(outcome, MembersUnavailable):
            raise outcome
        return outcome

    async def read() -> list[dict[str, Any]]:
        if not config.channel_member_scopes:
            raise MembersUnavailable(
                "a guest member of the team can be mentioned once channel_member_scopes = true "
                "is set in config.toml (it requests TeamMember.Read.All and "
                "ChannelMember.Read.All, which may need tenant admin consent), the token cache "
                "and auth record are deleted and `blumkin auth login` is run"
            )
        try:
            rows, complete = await _collect(
                await listing.get(),
                lambda link: listing.with_url(link).get(),
                max_pages=_MAX_LIST_PAGES,
            )
        except ODataError as err:
            status = getattr(err, "response_status_code", None)
            if status == 401:
                raise  # a sign-in problem, not a refusal: let the usual auth recovery see it
            raise MembersUnavailable(
                f"the members of {what} could not be read (HTTP {status}); the sign-in may "
                f"lack {scope}, or you may not be a member"
            ) from err
        if not complete:
            raise MembersUnavailable(
                f"{what} has more members than can be searched here, so a name could match "
                "one that was not read; mention a guest by the exact email in a smaller group"
            )
        return [
            {
                "display_name": getattr(row, "display_name", None),
                "email": getattr(row, "email", None),
                "id": getattr(row, "user_id", None),
            }
            for row in rows
        ]

    return load


def _channel_to_dict(channel: Any, *, shared_in: bool = False) -> dict[str, Any]:
    kind = getattr(channel, "membership_type", None)
    return {
        "description": getattr(channel, "description", None),
        "id": str(channel.id),
        "name": str(channel.display_name or ""),
        "shared_in": shared_in,
        "type": str(getattr(kind, "value", kind) or "standard"),
    }


def _tagged_users(mentions: list[dict[str, Any]]) -> set[str]:
    """The account ids of the people a message already tags."""
    return {str(m["user_id"]) for m in mentions if m.get("user_id")}


def _translate(
    err: ODataError,
    *,
    what: str,
    channel: dict[str, Any] | None = None,
    write: bool = False,
    verb: str = "post",
) -> Exception:
    """Turn a Graph refusal into one that says what to do, never a bare 403.

    ``write`` is true for posting, editing and deleting, so a missing scope names a write
    toggle rather than the read toggle: ``channel_write_scopes`` when posting (no admin consent
    needed), ``channel_edit_scopes`` and ``ChannelMessage.ReadWrite`` for ``verb`` "edit" or
    "delete".
    """
    status = getattr(err, "response_status_code", None)
    if status == 401:
        return err  # an expired session stays an auth failure (exit 4), not a channel problem
    message = str(getattr(getattr(err, "error", None), "message", "") or "")
    lowered = message.lower()
    # Graph words a missing permission two ways: "Missing scope permissions on the request" and
    # "API requires one of 'ChannelMessage.ReadWrite, Group.ReadWrite.All'" (no "scope" in it).
    missing_permission = "scope" in lowered or "requires one of" in lowered
    if status == 403 and missing_permission:
        if write and verb in ("edit", "delete"):
            return ScopeAddonDisabledError(
                f"Graph refused {what}: the sign-in does not hold ChannelMessage.ReadWrite, "
                f"which editing and deleting a channel post require ({message}).",
                hint=_CHANNEL_EDIT_SCOPES_HINT,
            )
        return ScopeAddonDisabledError(
            f"Graph refused {what}: the sign-in does not hold the channel "
            f"{verb if write else ''} scopes ({message}).".replace("  ", " "),
            hint=_CHANNEL_WRITE_SCOPES_HINT if write else _CHANNEL_SCOPES_HINT,
        )
    if status in (403, 404) and channel is not None and channel.get("type") == "private":
        action = (verb + (" to" if verb in ("post", "react") else "")) if write else "read"
        return ChannelAccessError(
            f"you are not a member of the private channel {channel['name']!r}, so Teams does "
            f"not let you {action} it"
        )
    if status == 403:
        return ChannelAccessError(
            f"Graph refused {what} (403): you may not be a member, or the tenant has not "
            "consented to the channel scopes"
        )
    return err


def format_channel_draft_human(payload: dict[str, Any]) -> list[str]:
    draft = payload.get("draft") or {}
    audience = payload.get("audience") or {}
    what = "Reply draft" if draft.get("reply_to") else "Channel post draft"
    team = sanitize_terminal(str(audience.get("team") or ""))
    channel = sanitize_terminal(str(audience.get("channel") or ""))
    lines = [
        f"{what} composed: {draft.get('id')!r} (nothing sent)",
        f"  to: {team} / {channel} [{audience.get('channel_type')}]",
        f"  will be read by: {audience.get('readers')}",
        f"  text: {sanitize_terminal(str(draft.get('text') or ''))}",
    ]
    if draft.get("reply_to"):
        lines.insert(2, f"  in the thread of message {draft.get('reply_to')}")
    lines.append(body_type_line(draft.get("body_type")))
    lines.extend(mention_lines(payload.get("notifies"), payload.get("warnings")))
    return lines


def format_channel_send_human(payload: dict[str, Any]) -> list[str]:
    msg = payload.get("message") or {}
    team = sanitize_terminal(str((payload.get("team") or {}).get("name") or ""))
    channel = sanitize_terminal(str((payload.get("channel") or {}).get("name") or ""))
    what = "Replied in" if payload.get("reply_to") else "Posted to"
    return [
        f"{what} {team} / {channel}",
        f"  id={msg.get('id')}",
        f"  text: {sanitize_terminal(str(msg.get('body_text') or ''))}",
    ]


def format_team_list_human(payload: dict[str, Any]) -> list[str]:
    lines = ["Teams you have joined:"]
    for item in payload.get("items") or []:
        name = sanitize_terminal(str(item.get("name") or ""))
        flag = " [archived]" if item.get("archived") else ""
        lines.append(f"  {name}{flag} id={item.get('id')}")
    if len(lines) == 1:
        lines.append("  (no teams)")
    lines.extend(f"  note: {note}" for note in payload.get("notes") or [])
    return lines


def format_channel_list_human(payload: dict[str, Any]) -> list[str]:
    team = payload.get("team") or {}
    lines = [f"Channels in {sanitize_terminal(str(team.get('name') or ''))}:"]
    for item in payload.get("items") or []:
        name = sanitize_terminal(str(item.get("name") or ""))
        where = ", hosted elsewhere" if item.get("shared_in") else ""
        lines.append(f"  {name} [{item.get('type')}{where}] id={item.get('id')}")
    if len(lines) == 1:
        lines.append("  (no channels visible)")
    lines.extend(f"  note: {note}" for note in payload.get("notes") or [])
    return lines


def _reaction_lines(item: dict[str, Any], indent: str) -> list[str]:
    """The reactions and mentions under a post, or nothing when it has neither."""
    lines: list[str] = []
    reactions = item.get("reactions") or []
    if reactions:
        shown = ", ".join(
            f"{sanitize_terminal(str(r['reaction']))} x{r['count']} ("
            + ", ".join(sanitize_terminal(str(u.get("name") or "?")) for u in r["users"])
            + ")"
            for r in reactions
        )
        lines.append(f"{indent}reactions: {shown}")
    mentions = item.get("mentions") or []
    if mentions:
        names = ", ".join(
            sanitize_terminal(str(m.get("name") or m.get("text") or "?")) for m in mentions
        )
        lines.append(f"{indent}mentions: {names}")
    return lines


def format_channel_last_human(payload: dict[str, Any]) -> list[str]:
    team = sanitize_terminal(str((payload.get("team") or {}).get("name") or ""))
    channel = sanitize_terminal(str((payload.get("channel") or {}).get("name") or ""))
    lines = [f"Last posts in {team} / {channel}:"]
    if payload.get("complete") is False:
        lines.append(
            "  (warning: only the most recently active threads were scanned; a newer post "
            "may be missing)"
        )
    for item in payload.get("items") or []:
        who = sanitize_terminal(str(item.get("from_name") or "?"))
        text = sanitize_terminal(str(item.get("body_text") or "")).replace("\n", " ")
        lines.append(f"  [{item.get('created')}] {who}: {text}")
        lines.extend(_reaction_lines(item, "      "))
        if item.get("replies_complete") is False:
            lines.append("      (warning: this thread has more replies than were read)")
        for reply in item.get("replies") or []:
            r_who = sanitize_terminal(str(reply.get("from_name") or "?"))
            r_text = sanitize_terminal(str(reply.get("body_text") or "")).replace("\n", " ")
            lines.append(f"      > {r_who}: {r_text}")
            lines.extend(_reaction_lines(reply, "        "))
    if len(lines) == 1:
        lines.append("  (no posts)")
    if payload.get("next_before"):
        lines.append(f"  older posts: --before {shlex.quote(str(payload['next_before']))}")
    lines.extend(f"  note: {note}" for note in payload.get("notes") or [])
    return lines


def format_channel_thread_human(payload: dict[str, Any]) -> list[str]:
    team = sanitize_terminal(str((payload.get("team") or {}).get("name") or ""))
    channel = sanitize_terminal(str((payload.get("channel") or {}).get("name") or ""))
    post = payload.get("message") or {}
    lines = [f"Thread in {team} / {channel}:"]
    who = sanitize_terminal(str(post.get("from_name") or "?"))
    text = sanitize_terminal(str(post.get("body_text") or "")).replace("\n", " ")
    lines.append(f"  [{post.get('created')}] {who}: {text}")
    lines.extend(_reaction_lines(post, "      "))
    if payload.get("complete") is False:
        lines.append("      (warning: this thread has more replies than were read)")
    for reply in payload.get("replies") or []:
        r_who = sanitize_terminal(str(reply.get("from_name") or "?"))
        r_text = sanitize_terminal(str(reply.get("body_text") or "")).replace("\n", " ")
        lines.append(f"      > [{reply.get('created')}] {r_who}: {r_text}")
        lines.extend(_reaction_lines(reply, "        "))
    if not payload.get("replies"):
        lines.append("      (no replies)")
    return lines


def format_channel_attachments_human(payload: dict[str, Any]) -> list[str]:
    attachments = payload.get("attachments") or []
    lines = [f"Attachments on channel post {payload.get('message_id')!r}: {len(attachments)}"]
    if not attachments:
        lines.append("  (none)")
        return lines
    for item in attachments:
        name = sanitize_terminal(str(item.get("name") or item.get("id") or ""))
        kind = sanitize_terminal(str(item.get("content_type") or "unknown"))
        lines.append(f"  - {name!r} [{kind}] id={item.get('id')}")
        if reason := item.get("skip_reason"):
            lines.append(f"    not downloadable: {sanitize_terminal(str(reason))}")
    return lines


def format_channel_attachments_download_human(payload: dict[str, Any]) -> list[str]:
    saved = payload.get("saved") or []
    lines = [f"Saved {len(saved)} file(s) from channel post {payload.get('message_id')!r}"]
    for item in saved:
        name = sanitize_terminal(str(item.get("name") or ""))
        path = sanitize_terminal(str(item.get("saved_path") or ""))
        lines.append(f"  - {name!r} -> {path}")
    for item in payload.get("skipped") or []:
        name = sanitize_terminal(str(item.get("name") or item.get("id") or ""))
        lines.append(f"  - skipped {name!r}: {sanitize_terminal(str(item.get('reason') or ''))}")
    return lines


def format_channel_edit_draft_human(payload: dict[str, Any]) -> list[str]:
    draft = payload.get("draft") or {}
    current = payload.get("current") or {}
    return [
        f"Channel edit draft composed: {draft.get('id')!r} (nothing changed yet)",
        f"  current: {sanitize_terminal(str(current.get('body_text') or ''))}",
        f"  new: {sanitize_terminal(str(draft.get('text') or ''))}",
        body_type_line(draft.get("body_type")),
        "  everyone who can read the channel will see the edited post",
        *mention_lines(payload.get("notifies"), payload.get("warnings")),
    ]


def format_channel_edit_human(payload: dict[str, Any]) -> list[str]:
    message = payload.get("message") or {}
    return [f"Channel post edited: {(message.get('id') or payload.get('edited'))!r}"]


def format_channel_react_human(payload: dict[str, Any]) -> list[str]:
    return format_react_human(payload)


def format_channel_delete_human(payload: dict[str, Any]) -> list[str]:
    return [f"Channel post soft-deleted: {payload.get('deleted')!r}"]
