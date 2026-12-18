"""Teams chat skills (read + write)."""

from __future__ import annotations

import asyncio
import base64
import html as html_lib
import re
import time
import uuid
from collections.abc import Awaitable, Callable, Sequence
from typing import Any
from urllib.parse import urlparse

from kiota_abstractions.method import Method
from kiota_abstractions.request_information import RequestInformation
from kiota_abstractions.serialization.parsable_factory import ParsableFactory
from msgraph.generated.chats.item.messages.item.set_reaction import (
    set_reaction_post_request_body as _set_body,
)
from msgraph.generated.chats.item.messages.item.unset_reaction import (
    unset_reaction_post_request_body as _unset_body,
)
from msgraph.generated.models.aad_user_conversation_member import AadUserConversationMember
from msgraph.generated.models.body_type import BodyType
from msgraph.generated.models.chat import Chat
from msgraph.generated.models.chat_message import ChatMessage
from msgraph.generated.models.chat_type import ChatType
from msgraph.generated.models.conversation_member import ConversationMember
from msgraph.generated.models.item_body import ItemBody
from msgraph.generated.models.o_data_errors.o_data_error import ODataError
from msgraph.generated.users.item.chats.item.messages.messages_request_builder import (
    MessagesRequestBuilder,
)
from msgraph.generated.users.item.user_item_request_builder import UserItemRequestBuilder

from blumkin.attachments import (
    existing_entry_names,
    prepare_download_directory,
    resolve_attachment_dest,
    resolve_single_download_dest,
    sanitize_attachment_filename,
    unique_filename,
    write_new_private_file,
)
from blumkin.auth import effective_scopes
from blumkin.chat_files import (
    attachment_lines,
    attachment_plan,
    message_with_files,
    share_with_members,
    upload_files,
)
from blumkin.chat_match import partial_message, skip_reasons, skipped_summary
from blumkin.compose_state import (
    claim_draft,
    composed_content,
    lease_seconds,
    record_composed,
    release_claim,
)
from blumkin.config import BlumkinConfig, load_config
from blumkin.graph import create_graph_client, failed_before_send, request_config, single_attempt
from blumkin.mentions import (
    MembersLoader,
    MembersUnavailable,
    bare_at_warnings,
    bare_email_warnings,
    finish,
    graph_mentions,
    is_markdown,
    mention_names,
    notified,
    resolve_mentions,
    tokenize,
    verify_tags,
)
from blumkin.message_policy import (
    CHAT_BODY_TYPES,
    chat_html_has_visible_text,
    fence_indented_code,
    sanitize_chat_html,
    validate_link_lists_have_formatting,
    validate_no_bare_urls_in_html,
    validate_no_html_in_text,
    validate_outbound_text,
    validate_structured_chat_has_formatting,
)
from blumkin.output import sanitize_terminal
from blumkin.reactions import REACTION_EMOJI, normalize_reaction, wire_reaction
from blumkin.skills.docs import parse_body as _parse_doc_body
from blumkin.skills.docs import render_email_html as _render_html
from blumkin.skills.people import people_resolve

# Teams stores chat files in SharePoint/OneDrive, so bytes come from the shares API
# rather than the chat message itself — that needs a delegated Files.* scope.
FILES_SCOPE_PREFIX = "Files."


class ChatAttachmentNotFoundError(Exception):
    """Attachment id missing on the chat message (not_found)."""


class ChatAttachmentScopeError(Exception):
    """Download needs a delegated Files.* scope the token does not hold (missing_scope)."""


class ChatAttachmentSkippedError(Exception):
    """Attachment is not a downloadable file (usage)."""


class ChatDraftNotFoundError(Exception):
    """Draft id missing, expired past the confirm cooldown's prune window, or
    already emitted/cleared (not_found)."""


class ChatMessageNotFoundError(Exception):
    """Chat message id missing, or no message carries attachments (not_found)."""


async def chat_attachments_download(
    *,
    out: str,
    attachment_id: str | None = None,
    chat_id: str | None = None,
    download_all: bool = False,
    latest: bool = False,
    message_id: str | None = None,
    with_name: str | None = None,
    config: BlumkinConfig | None = None,
) -> dict[str, Any]:
    if not out.strip():
        raise ValueError("--out is required")
    aid = (attachment_id or "").strip() or None
    if bool(aid) == bool(download_all):
        raise ValueError("provide exactly one of --attachment-id or --all")
    cfg = config or load_config()
    listed = await chat_attachments_list(
        chat_id=chat_id,
        latest=latest,
        message_id=message_id,
        with_name=with_name,
        config=cfg,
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
        "chat": listed["chat"],
        "chat_id": listed["chat_id"],
        "message_id": listed["message_id"],
        "saved": saved,
        "skipped": skipped,
    }


async def _save_attachments(
    cfg: BlumkinConfig,
    attachments: list[dict[str, Any]],
    message_id: Any,
    *,
    out: str,
    attachment_id: str | None,
    download_all: bool,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Download the chosen attachments of one message; returns ``(saved, skipped)``.

    Shared by the chat and channel download skills: names are sanitized, files are written
    new and private, and a share Graph refuses is reported with its URL.
    """
    aid = attachment_id
    if download_all:
        targets = [item for item in attachments if item["downloadable"]]
        if not targets:
            # Exiting 0 with an empty directory would look like a successful download.
            raise ChatAttachmentNotFoundError(
                f"no downloadable file attachments on message {message_id!r} "
                f"({len(attachments)} attachment(s) present, none are downloadable files)"
            )
        out_path = prepare_download_directory(out)
    else:
        match = next((item for item in attachments if item["id"] == aid), None)
        if match is None:
            raise ChatAttachmentNotFoundError(f"attachment not found: {aid}")
        if not match["downloadable"]:
            raise ChatAttachmentSkippedError(match["skip_reason"] or "attachment is not a file")
        targets = [match]
        out_path = resolve_single_download_dest(out, match["name"] or str(match["id"]))
    client = create_graph_client(cfg)
    saved: list[dict[str, Any]] = []
    skipped = [
        {
            "id": item["id"],
            "name": item["name"],
            "reason": item["skip_reason"],
            "share_url": item["content_url"],
        }
        for item in attachments
        if not item["downloadable"] and download_all
    ]
    used_names = existing_entry_names(out_path) if download_all else set()
    for meta in targets:
        content_url = str(meta["content_url"])
        _require_files_scope(cfg, content_url)
        try:
            content = await _fetch_shared_item_bytes(client, content_url)
        except Exception as exc:
            # A 403 here means the share itself is denied (needs Files.ReadWrite, or an
            # ACL block). Re-raise with the URL so the operator can open it in a browser.
            if getattr(exc, "response_status_code", None) != 403:
                raise
            raise _files_access_denied(content_url, detail=str(exc)) from exc
        if download_all:
            filename = unique_filename(
                sanitize_attachment_filename(meta["name"] or str(meta["id"])),
                used_names,
            )
            dest = resolve_attachment_dest(out_path, filename)
        else:
            dest = out_path
        write_new_private_file(dest, content)
        saved.append(
            {
                "attachment_id": meta["id"],
                "content_type": meta["content_type"],
                "name": meta["name"],
                "saved_path": str(dest.resolve()),
                "share_url": content_url,
                "size": len(content),
            }
        )
    return saved, skipped


async def chat_attachments_list(
    *,
    chat_id: str | None = None,
    latest: bool = False,
    message_id: str | None = None,
    with_name: str | None = None,
    config: BlumkinConfig | None = None,
) -> dict[str, Any]:
    mid = (message_id or "").strip() or None
    if bool(mid) == bool(latest):
        raise ValueError("provide exactly one of --message-id or --latest")
    cfg = config or load_config()
    chat, target_id, partial, skipped = await _resolve_chat_target(
        chat_id=chat_id, with_name=with_name, config=cfg
    )
    client = create_graph_client(cfg)
    message = (
        await _latest_message_with_attachments(client, target_id)
        if latest
        else await _require_chat_message(client, target_id, str(mid))
    )
    return {
        "attachments": [
            _attachment_to_dict(att) for att in (getattr(message, "attachments", None) or [])
        ],
        "chat": chat,
        "chat_id": target_id,
        "message": _message_to_dict(message),
        "message_id": message.id,
        "partial": partial,
        "skipped": skipped,
    }


async def chat_delete(
    *,
    chat_id: str,
    expected_text: str,
    message_id: str,
    config: BlumkinConfig | None = None,
) -> dict[str, Any]:
    """Soft-delete a chat message, but only once the caller proves it already read it.

    ``--expected-text`` (issue #365) must match the message's current body text
    exactly (after stripping surrounding whitespace) - a fresh `chat.last` /
    `chat.find` read, not a guess, is what stands in for the compose/emit
    cooldown here: there is no content to re-compose before deleting, only a
    message to correctly identify.
    """
    cid = chat_id.strip()
    mid = message_id.strip()
    want_text = expected_text.strip()
    if not cid or not mid:
        raise ValueError("--chat-id and --message-id are required")
    if not want_text:
        raise ValueError("--expected-text must be non-empty")
    cfg = config or load_config()
    client = create_graph_client(cfg)
    message = await _require_chat_message(client, cid, mid)
    actual_text = str(_message_to_dict(message)["body_text"]).strip()
    if actual_text != want_text:
        raise ValueError(
            "--expected-text does not match the current message body; re-read it with "
            "`chat last` / `chat find` first to confirm you are deleting the right message"
        )
    await client.me.chats.by_chat_id(cid).messages.by_chat_message_id(mid).soft_delete.post()
    return {"chat_id": cid, "deleted": mid}


def refuse_html_text(text: str, body_type: str | None, *, config: BlumkinConfig) -> None:
    """Refuse a plain-text body with HTML tags up front, before any mention or channel lookup."""
    kind = (body_type or "text").strip().lower()
    validate_no_html_in_text(text.strip(), config=config, body_type=kind)


def _compose_chat_body(
    text: str, body_type: str | None, *, config: BlumkinConfig
) -> tuple[str, str]:
    """Validate the authored chat text and return ``(wire_content, body_type)``.

    ``text`` is sent as typed; ``markdown`` is rendered to HTML and ``html`` is reduced to
    the subset Teams supports. The outbound policy runs on what goes on the wire.
    """
    kind = (body_type or "text").strip().lower()
    if kind not in CHAT_BODY_TYPES:
        raise ValueError(f"--body-type must be one of {', '.join(CHAT_BODY_TYPES)}, got {kind!r}")
    authored = text.strip()
    if not authored:
        raise ValueError("--text must be non-empty")
    validate_no_html_in_text(authored, config=config, body_type=kind)
    validate_structured_chat_has_formatting(authored, config=config, body_type=kind)
    validate_link_lists_have_formatting(authored, config=config, body_type=kind)
    content = authored
    if kind == "markdown":
        content = sanitize_chat_html(
            _render_html(
                _parse_doc_body(
                    fence_indented_code(authored), body_format="markdown", hard_breaks=True
                )
            )
        )
    elif kind == "html":
        content = sanitize_chat_html(authored)
    if not chat_html_has_visible_text(content) if kind != "text" else not content:
        raise ValueError("--text has no content once formatted")
    if kind != "text":
        validate_no_bare_urls_in_html(content, config=config, field_name="chat text")
    validate_outbound_text(content, config=config, field_name="chat text")
    return content, kind


async def _compose_with_mentions(
    text: str,
    body_type: str | None,
    *,
    config: BlumkinConfig,
    mass_targets: dict[str, dict[str, Any]] | None,
    allow_mass: bool = False,
    members: MembersLoader | None = None,
) -> tuple[str, str, list[dict[str, Any]], list[str]]:
    """Compose a body that may carry ``@[name]`` mentions (issue #857).

    Returns ``(wire_content, body_type, mention_entities, warnings)``. A body with no mention
    is composed exactly as before. With mentions, each is resolved to a directory user (or, in
    a channel, a refused-by-default mass mention) before anything is stored, the composed body
    is HTML with an ``<at id="N">`` tag per mention, and the entities are returned to be sent
    with the message. Plain ``@Name`` is left alone and reported in ``warnings``.
    """
    md = is_markdown(body_type)
    warnings = [*bare_at_warnings(text, md), *bare_email_warnings(text, md)]
    names = mention_names(text, md)
    if not names:
        content, kind = _compose_chat_body(text, body_type, config=config)
        return content, kind, [], warnings
    resolved = await resolve_mentions(
        text,
        config=config,
        mass_targets=mass_targets,
        allow_mass=allow_mass,
        markdown=md,
        members=members,
    )
    tokenized, prefix = tokenize(text, md)
    content, kind = _compose_chat_body(tokenized, body_type, config=config)
    if kind == "text":
        content = html_lib.escape(content, quote=False).replace("\r\n", "\n").replace("\n", "<br>")
        kind = "html"
    content, entities = finish(content, prefix, names, resolved)
    content = sanitize_chat_html(content, allow_mentions=True)
    verify_tags(content, entities)
    validate_outbound_text(content, config=config, field_name="chat text")
    return content, kind, entities, warnings


def _chat_members_loader(chat_id: str, *, config: BlumkinConfig) -> MembersLoader:
    """A reader of an existing chat's members for mentions (issue #985); the result is kept.

    Needs only Chat.Read, which listing chats already holds. A guest is in this list although
    the directory search never returns them. A failed read raises ``MembersUnavailable`` so the
    mention keeps the directory's own error with the reason added.
    """
    cache: list[list[dict[str, Any]] | MembersUnavailable] = []

    async def read() -> list[dict[str, Any]]:
        client = create_graph_client(config)
        try:
            api = client.me.chats.by_chat_id(chat_id).members
            rows = await _collect_pages(
                await api.get(),
                lambda url: client.me.chats.by_chat_id(chat_id).members.with_url(url).get(),
            )
        except Exception as err:
            if _is_reauth_error(err):
                raise
            raise MembersUnavailable(
                "the members of this chat could not be read, so a guest could not be matched"
            ) from err
        return [
            {
                "display_name": getattr(row, "display_name", None),
                "email": getattr(row, "email", None),
                "id": getattr(row, "user_id", None),
            }
            for row in rows
        ]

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

    return load


def _chat_item_body(draft: dict[str, Any], *, config: BlumkinConfig) -> ItemBody:
    """The Graph body for a stored draft, revalidated: HTML for a formatted one.

    A formatted draft stores the rendered HTML, so it is only re-sanitized here, never
    rendered again.
    """
    kind = str(draft.get("body_type") or "text")
    content = str(draft["text"])
    if kind != "text":
        content = sanitize_chat_html(content, allow_mentions=bool(draft.get("mentions")))
    validate_no_html_in_text(content, config=config, body_type=kind)  # a draft stored earlier
    validate_outbound_text(content, config=config, field_name="chat text")
    return ItemBody(
        content=content, content_type=BodyType.Html if kind != "text" else BodyType.Text
    )


async def chat_draft(
    *,
    text: str,
    with_name: str | Sequence[str] | None = None,
    chat_id: str | None = None,
    body_type: str | None = None,
    topic: str | None = None,
    attach: Sequence[str] | None = None,
    user_id: str | None = None,
    config: BlumkinConfig | None = None,
) -> dict[str, Any]:
    """Compose a new chat message locally, without sending it (issue #365).

    Teams/Graph has no server-side chat-draft concept, so the resolved target
    and composed text are stashed in blumkin's own per-profile
    ``compose_state``, keyed by a fresh local ``draft_id``. `chat.send
    --draft-id ... --yes` reads this back rather than accepting inline
    `--text` - the same compose/emit split `mail.draft` / `mail.send-draft`
    already enforce, generalized to a provider with no drafts folder of its
    own. The target is resolved (and an ambiguous `--with` rejected) now, at
    compose time, not re-resolved at send time.

    Two or more ``--with`` start a group chat (issue #861): every person is looked up as for a
    one-on-one chat, any ambiguous, unknown or guest one is refused, and the draft only lists the
    members. Nothing is created until ``chat.send``.

    ``attach`` lists local files (issue #863): each is checked and listed now, and uploaded to
    OneDrive and shared read-only with the chat's members only when the draft is sent.

    ``user_id`` (issue #985) names the other person by directory object id, for a guest the
    people search cannot find (the id comes from `team members list`). It is looked up in the
    directory, which says whether they are a guest, and never combined with another target.
    """
    cfg = config or load_config()
    refuse_html_text(text, body_type, config=cfg)  # before any lookup, so the hint is not hidden
    files = attachment_plan(attach, config=cfg)
    names = _with_names(with_name)
    uid = (user_id or "").strip()
    if uid and (names or (chat_id or "").strip() or (topic or "").strip()):
        raise ValueError("--user-id cannot be combined with --with, --chat-id or --topic")
    if not uid and not names and not (chat_id or "").strip():
        raise ValueError("exactly one of --with, --chat-id or --user-id is required")
    if uid:
        _check_object_id(uid, config=cfg)  # before any mention lookup in the body
    group = len(names) > 1
    if group and (chat_id or "").strip():
        raise ValueError("--chat-id cannot be combined with several --with")
    if not group and (topic or "").strip():
        raise ValueError("--topic only applies to a group chat (two or more --with)")
    # A body with no mention is composed (and refused, if bad) before any lookup; one with
    # mentions waits for the chat, so a mention can be matched against its members.
    has_mentions = bool(mention_names(text, is_markdown(body_type)))
    body_text, kind, mentions, warnings = (
        ("", "text", [], [])
        if has_mentions
        else await _compose_with_mentions(text, body_type, config=cfg, mass_targets=None)
    )
    new_chat: dict[str, Any] | None = None
    partial_lookup = False
    found_partial = False
    new_group: dict[str, Any] | None = None
    if group:
        people = await _people_for_group(names, config=cfg)
        new_group = {"members": people, "topic": _clean_topic(topic, config=cfg)}
        chat = {
            "chat_type": "group",
            "id": None,
            "members": [person["display_name"] for person in people],
            "topic": new_group["topic"],
        }
        target_id, partial, skipped = None, False, 0
    else:
        single = names[0] if names else None
        try:
            if uid:
                # The id is matched exactly against each chat's member ids, and only a
                # one-on-one chat is reused (a group that includes them is not their chat).
                me = await create_graph_client(cfg).me.get()
                if str(getattr(me, "id", "") or "").lower() == uid.lower():
                    raise ValueError("--user-id is your own account; name the other person")
                try:
                    found = await chat_find(with_name=uid, config=cfg, exact_only=True)
                except Exception as exc:
                    if _is_reauth_error(exc):
                        raise
                    # Every chat unreadable (or the list refused): the chat is created, and
                    # Teams returns the existing one-on-one chat if there is one.
                    found = {"items": [], "partial": True, "skipped": 0}
                found_partial = bool(found["partial"])
                direct = [i for i in found["items"] if "oneonone" in str(i["chat_type"]).lower()]
                if len(direct) > 1:
                    ids = ", ".join(str(i["id"]) for i in direct)
                    raise ValueError(f"{len(direct)} one-on-one chats match; pass --chat-id: {ids}")
                if not direct:
                    raise LookupError(f"no one-on-one chat with {uid!r}")
                chat, target_id = direct[0], str(direct[0]["id"])
                partial, skipped = bool(found["partial"]), int(found["skipped"])
            else:
                chat, target_id, partial, skipped = await _resolve_chat_target(
                    chat_id=chat_id, with_name=single, config=cfg
                )
        except LookupError as no_chat:
            partial_lookup = bool(uid and found_partial)
            if uid:
                person = await _person_by_object_id(uid, config=cfg)
            else:
                person = await _person_for_new_chat(
                    single, config=cfg, chat_id=chat_id, cause=no_chat
                )
            chat = {"chat_type": "oneOnOne", "id": None, "members": [person["display_name"]]}
            target_id, partial, skipped = None, False, 0
            new_chat = person
    if has_mentions:
        body_text, kind, mentions, warnings = await _compose_with_mentions(
            text,
            body_type,
            config=cfg,
            mass_targets=None,
            members=_members_for_target(target_id, new_chat, new_group, config=cfg),
        )
    warnings = [*warnings, *_membership_problems(chat, mentions)]
    if new_chat is not None and partial_lookup:
        warnings.append(
            "some chats could not be read, so one with this person may already exist; sending "
            "reuses it (Teams returns the existing one-on-one chat when it is created again)"
        )
    if new_chat is not None and new_chat.get("role_guessed"):
        warnings.append(
            f"the directory did not say whether {new_chat['display_name']} is a guest, so the "
            f"{new_chat['role']} role was guessed from their user principal name; if "
            "`chat send` is refused, start the chat once in Teams and use `chat find`"
        )
    draft_id = f"chat-send-{uuid.uuid4().hex}"
    content: dict[str, Any] = {
        "body_type": kind,
        "chat_id": target_id,
        "kind": "send",
        "mentions": mentions,
        "text": body_text,
    }
    if new_chat is not None:
        content["new_chat"] = new_chat
    if new_group is not None:
        content["new_group"] = new_group
    if files:
        content["attachments"] = files
    record_composed(cfg, draft_id, content=content)
    draft: dict[str, Any] = {
        "body_type": kind,
        "chat_id": target_id,
        "id": draft_id,
        "mentions": mentions,
        "text": body_text,
    }
    if new_chat is not None:
        draft["creates_chat"] = True
        draft["new_chat"] = new_chat
    if new_group is not None:
        draft["creates_chat"] = True
        draft["new_group"] = new_group
    if files:
        draft["attachments"] = [{"name": item["name"], "size": item["size"]} for item in files]
    return {
        "chat": chat,
        "draft": draft,
        "notifies": notified(mentions),
        "partial": partial,
        "query": "; ".join(names) or None,
        "skipped": skipped,
        "warnings": warnings,
    }


def _members_for_target(
    chat_id: str | None,
    new_chat: dict[str, Any] | None,
    new_group: dict[str, Any] | None,
    *,
    config: BlumkinConfig,
) -> MembersLoader | None:
    """Who a mention may name: the members of the chat, or the people a new chat will hold."""
    if chat_id:
        return _chat_members_loader(chat_id, config=config)
    people = [new_chat] if new_chat is not None else list((new_group or {}).get("members") or [])
    if not people:
        return None

    async def known() -> list[dict[str, Any]]:
        # A mention needs the account's object id; a person held by sign-in name (the directory
        # was not read) has none: they still count for ambiguity but are never the one chosen.
        return [
            {
                "display_name": p["display_name"],
                "email": p.get("email"),
                "id": p["user"] if _OBJECT_ID.fullmatch(str(p["user"])) else None,
            }
            for p in people
        ]

    return known


def _membership_problems(chat: dict[str, Any], mentions: list[dict[str, Any]]) -> list[str]:
    """Warn when a mentioned person may not be in the chat (a mention notifies only a member).

    Only a warning: blumkin knows chat members by display name alone, which can differ from the
    directory name (guests, "Last, First") and omits the sender on a new chat, so a refusal
    could be wrong. The draft says who may not be reached and the user decides.
    """
    if not mentions:
        return []
    members = {str(name).casefold() for name in chat.get("members") or []}
    if not members:
        return [
            "chat members are not known for this target, so blumkin cannot confirm the "
            "mentioned people are in it; a mention notifies only a member"
        ]
    outside = sorted(
        {
            str(m["display_name"])
            for m in mentions
            if str(m["display_name"]).casefold() not in members
        }
    )
    if outside:
        return [
            f"{', '.join(outside)} does not appear among this chat's members, so the mention "
            "may notify nobody; check the chat before sending"
        ]
    return []


async def chat_edit(
    *,
    draft_id: str,
    config: BlumkinConfig | None = None,
) -> dict[str, Any]:
    cfg = config or load_config()
    draft = _require_chat_draft(cfg, draft_id, kind="edit")
    cid = str(draft["chat_id"])
    mid = str(draft["message_id"])
    client_body = _chat_item_body(draft, config=cfg)
    client = create_graph_client(cfg)  # before the claim, so a sign-in failure claims nothing
    lease = lease_seconds(cfg, _CLAIM_SECONDS)
    if not claim_draft(cfg, draft_id, ttl_seconds=lease):
        raise ValueError(
            f"draft {draft_id!r} is already being applied; check `chat last` or wait "
            f"{lease} seconds"
        )
    patch = ChatMessage(body=client_body)
    budget = lease - _CLAIM_MARGIN_SECONDS
    message = client.me.chats.by_chat_id(cid).messages.by_chat_message_id(mid)
    try:
        # Bounded inside the claim, so it cannot lapse while this edit is still in flight; a
        # timeout keeps the claim (the PATCH may have applied).
        updated = await asyncio.wait_for(
            message.patch(patch, request_configuration=single_attempt()), timeout=budget
        )
    except BaseException as err:
        # Only a refusal or a failure before the request left frees the draft; a PATCH that may
        # have applied keeps the claim, so a retry cannot overwrite a later edit.
        if _provably_unsent(err, local_refusal=False):
            release_claim(cfg, draft_id)
        raise
    # The edit has happened; the claim stays so the draft cannot be applied again over a later
    # edit. Reading the result back is only for the report.
    if updated is None:
        try:
            updated = await message.get()
        except Exception:
            updated = None
    if updated is None:
        return {"chat_id": cid, "edited": mid, "message": None}
    return {"chat_id": cid, "message": _message_to_dict(updated)}


async def chat_edit_draft(
    *,
    chat_id: str,
    message_id: str,
    text: str,
    body_type: str | None = None,
    config: BlumkinConfig | None = None,
) -> dict[str, Any]:
    """Compose a replacement chat-message body locally, without editing it yet
    (issue #365). Mirrors ``chat_draft``, keyed to an existing ``chat_id`` /
    ``message_id`` rather than a resolved send target - `chat.edit --draft-id
    ... --yes` reads the stashed text back and PATCHes in place.
    """
    cid = chat_id.strip()
    mid = message_id.strip()
    if not cid or not mid:
        raise ValueError("--chat-id and --message-id are required")
    cfg = config or load_config()
    if mention_names(text, is_markdown(body_type)):
        raise ValueError(
            "@[name] mentions are not supported when editing a message yet. An edit replaces the "
            "whole body, so any mention already in the message would become plain text; send a "
            "new message to mention someone"
        )
    body_text, kind = _compose_chat_body(text, body_type, config=cfg)
    draft_id = f"chat-edit-{uuid.uuid4().hex}"
    record_composed(
        cfg,
        draft_id,
        content={
            "body_type": kind,
            "chat_id": cid,
            "kind": "edit",
            "message_id": mid,
            "text": body_text,
        },
    )
    return {
        "draft": {
            "body_type": kind,
            "chat_id": cid,
            "id": draft_id,
            "message_id": mid,
            "text": body_text,
        }
    }


async def chat_find(
    *,
    with_name: str,
    config: BlumkinConfig | None = None,
    exact_only: bool = False,
) -> dict[str, Any]:
    """Chats whose members match ``with_name`` (``exact_only``: by exact email or id only)."""
    needle = with_name.strip().lower()
    if not needle:
        raise ValueError("--with requires a non-empty display name, email or object id")
    cfg = config or load_config()
    client = create_graph_client(cfg)
    chats = await _collect_pages(
        await client.me.chats.get(),
        lambda url: client.me.chats.with_url(url).get(),
    )
    sem = asyncio.Semaphore(_MEMBER_FETCH_CONCURRENCY)
    skip_errors: list[BaseException] = []

    async def _match(chat: Any) -> Any:
        chat_id = chat.id
        if not chat_id:
            return None
        async with sem:
            try:
                members_page = await client.me.chats.by_chat_id(chat_id).members.get()
                members = await _collect_pages(
                    members_page,
                    lambda url: client.me.chats.by_chat_id(chat_id).members.with_url(url).get(),
                )
            except Exception as exc:
                if _is_reauth_error(exc):
                    raise
                skip_errors.append(exc)
                # Skip chats Graph refuses (403 ACL, throttle, lost access); keep searching.
                return _SKIPPED
        member_names = [
            str(name) for member in members if (name := getattr(member, "display_name", None))
        ]
        # An exact email or object id also finds a member (a guest's chat name may differ from
        # the name the directory gives).
        by_key = any(
            needle
            in {
                str(key).lower()
                for key in (getattr(m, "email", None), getattr(m, "user_id", None))
                if key
            }
            for m in members
        )
        if not by_key and (
            exact_only or not any(_name_matches(needle, name) for name in member_names)
        ):
            return None
        return {
            "chat_type": str(chat.chat_type) if chat.chat_type is not None else None,
            "id": chat_id,
            "members": sorted(member_names),
            "topic": chat.topic,
        }

    matched = await asyncio.gather(*[_match(chat) for chat in chats])
    skipped = sum(1 for item in matched if item is _SKIPPED)
    attempted = sum(1 for chat in chats if chat.id)
    matches = [item for item in matched if item is not None and item is not _SKIPPED]
    if attempted and skipped == attempted and not matches:
        if skip_errors and all(
            getattr(exc, "response_status_code", None) == 403 for exc in skip_errors
        ):
            raise skip_errors[-1]
        raise RuntimeError(f"Graph member fetch failed for all {skipped} chats")
    matches.sort(key=_chat_sort_key)
    return {
        "items": matches,
        "partial": skipped > 0,
        "query": with_name,
        "skip_reasons": skip_reasons(
            getattr(exc, "response_status_code", None) for exc in skip_errors
        ),
        "skipped": skipped,
    }


async def chat_last(
    *,
    with_name: str | None = None,
    chat_id: str | None = None,
    contains: str | None = None,
    n: int = 3,
    allow_partial: bool = False,
    config: BlumkinConfig | None = None,
) -> dict[str, Any]:
    """Last ``n`` ordinary messages from one chat, selected by name or explicit id.

    ``--with`` that matches several chats is a fail-closed error listing the ids,
    matching ``chat send`` / ``edit`` / ``delete``: picking an arbitrary one would
    quietly return another person's conversation. ``--chat-id`` is the escape
    hatch, and skips the member-name scan entirely.

    A ``--with`` scan that skipped chats (Graph refused their members) is refused too, since a
    skipped chat might match the same name; ``allow_partial`` accepts a unique match anyway,
    for a read (a 403 skips the same chats on every run). The result still says ``partial``,
    ``skipped`` and ``skip_reasons``. Writes (send, edit, delete) never accept a partial match.

    ``contains`` filters message bodies case-insensitively over a newest-first
    local scan, the same shape ``mail list --from`` / ``--subject`` use: Graph has
    no ``$search`` on chat messages. The scan stops after ``_MAX_SCANNED``
    messages, and ``filters.complete`` says whether the whole chat was read — so
    an empty result reads as "not in the recent N", not "does not exist".
    """
    if n < 1:
        raise ValueError("--n must be >= 1")
    name = (with_name or "").strip() or None
    explicit_id = (chat_id or "").strip() or None
    term = (contains or "").strip() or None
    if bool(name) == bool(explicit_id):
        raise ValueError("exactly one of --with or --chat-id is required")
    cfg = config or load_config()
    if explicit_id is not None:
        chat = {"chat_type": None, "id": explicit_id, "members": [], "topic": None}
        found = {"partial": False, "skipped": 0}
    else:
        assert name is not None
        found = await chat_find(with_name=name, config=cfg)
        items = found["items"]
        if found["partial"] and not allow_partial:
            # A skipped chat (403 / throttle on the member fetch) may match the same
            # name, so neither "exactly one" nor "none" is trustworthy here. Same
            # guard as _resolve_chat_target, plus the way out for a read.
            raise ValueError(partial_message(name, found, allow_hint=True))
        if not items:
            # No-match stays a stdout result (chat: null / ok: false), not an
            # exception — pinned by test_diagnostic_commands_report_failure_on_stdout.
            return {
                "chat": None,
                "filters": _chat_last_filters(term, scanned=None, complete=None),
                "items": [],
                "partial": found["partial"],
                "query": name,
                "skip_reasons": found.get("skip_reasons"),
                "skipped": found["skipped"],
            }
        if len(items) > 1:
            ids = ", ".join(str(item.get("id")) for item in items)
            raise ValueError(
                f"ambiguous chat match for {name!r} ({len(items)} chats); "
                f"pass --chat-id with one of: {ids}"
            )
        chat = items[0]
    client = create_graph_client(cfg)
    chat_id = str(chat["id"])
    query = MessagesRequestBuilder.MessagesRequestBuilderGetQueryParameters(
        orderby=["createdDateTime desc"],
        top=50,
    )
    page = await client.me.chats.by_chat_id(chat_id).messages.get(request_config(query))
    # Newest-first via $orderby; stop once we have n ordinary messages (or, with a
    # --contains term, n matches or the scan cap).
    selected: list[dict[str, Any]] = []
    scanned = 0
    exhausted = False
    hit_cap = False
    while page is not None:
        for msg in page.value or []:
            if not _is_ordinary_message(msg):
                continue
            if term is not None and scanned >= _MAX_SCANNED:
                hit_cap = True
                break
            scanned += 1
            item = _message_to_dict(msg)
            if term is not None and term.casefold() not in str(item["body_text"] or "").casefold():
                continue
            selected.append(item)
            if len(selected) >= n:
                break
        if len(selected) >= n or hit_cap:
            break
        link = getattr(page, "odata_next_link", None)
        if not link:
            # Walked the whole chat without filling n or hitting the cap.
            exhausted = True
            break
        page = await client.me.chats.by_chat_id(chat_id).messages.with_url(link).get()
    return {
        "chat": chat,
        # scanned/complete describe the local --contains scan only; null without it,
        # so nobody reads `complete: true, scanned: 3` as an exhaustive search.
        "filters": _chat_last_filters(
            term,
            scanned=scanned if term is not None else None,
            complete=exhausted if term is not None else None,
        ),
        "items": selected,
        "partial": found["partial"],
        "query": name,
        "skip_reasons": found.get("skip_reasons"),
        "skipped": found["skipped"],
    }


async def chat_react(
    *,
    chat_id: str,
    message_id: str,
    reaction: str,
    expected_text: str,
    remove: bool = False,
    config: BlumkinConfig | None = None,
) -> dict[str, Any]:
    """React to (or, with ``remove``, take back a reaction from) one chat message.

    ``--expected-text`` must match the message's current body (after trimming), a fresh
    ``chat last`` / ``chat find`` read standing in for the compose step, exactly as ``chat delete``
    does; an empty value matches a message with no text. The message is read first, so a wrong id,
    a deleted message or stale text fails before any write. Setting the same reaction twice is
    harmless in Teams, and ``remove`` is its undo.
    """
    cid = chat_id.strip()
    mid = message_id.strip()
    if not cid or not mid:
        raise ValueError("--chat-id and --message-id are required")
    kind = normalize_reaction(reaction)
    cfg = config or load_config()
    client = create_graph_client(cfg)
    message = await _require_chat_message(client, cid, mid)
    if getattr(message, "deleted_date_time", None):
        raise ValueError(f"message {mid!r} is deleted, so it cannot be reacted to")
    _require_expected_text(message, expected_text)
    # Graph documents setReaction/unsetReaction on /chats/...; /me/chats/... answers 404 for them
    # (found live, #896), so the write goes through the top-level chats builder.
    target = client.chats.by_chat_id(cid).messages.by_chat_message_id(mid)
    if remove:
        await target.unset_reaction.post(
            _unset_body.UnsetReactionPostRequestBody(reaction_type=wire_reaction(kind))
        )
    else:
        await target.set_reaction.post(
            _set_body.SetReactionPostRequestBody(reaction_type=wire_reaction(kind))
        )
    return {
        "chat_id": cid,
        "message_id": mid,
        "message_text": _reacted_text(message),
        "reaction": kind,
        "removed": remove,
    }


async def chat_send(
    *,
    draft_id: str,
    config: BlumkinConfig | None = None,
) -> dict[str, Any]:
    cfg = config or load_config()
    draft = _require_chat_draft(cfg, draft_id, kind="send")
    item_body = _chat_item_body(draft, config=cfg)
    files = draft.get("attachments") or []
    if files and not getattr(cfg, "docs_scopes", False):
        from blumkin.skills.errors import ScopeAddonDisabledError

        # The toggle is checked again now: it may have been turned off since the draft.
        raise ScopeAddonDisabledError(
            "this draft has files, and uploading them needs docs_scopes = true (Files.ReadWrite); "
            "nothing was uploaded or sent."
        )
    client = create_graph_client(cfg)
    new_chat = draft.get("new_chat")
    new_group = draft.get("new_group")
    # Every send claims its draft first, so two sends of it cannot both emit (issue #877). With
    # files the claim also covers the uploads, so two cannot both upload. It is released when
    # nothing was posted (a retry reuses the uploads, or posts into the group already created)
    # and kept after an outcome nobody saw, until it lapses.
    hold = lease_seconds(cfg, _CLAIM_SECONDS)
    started = time.monotonic()
    if files:
        # Long enough to outlast the uploads (assumed at least 50 KB a second) and the create.
        hold += min(6 * 3600, sum(int(f["size"]) for f in files) // 50_000)
    if not claim_draft(cfg, draft_id, ttl_seconds=hold):
        raise ValueError(
            f"draft {draft_id!r} is already being sent, or an earlier send has an unknown "
            f"result; check `chat last` before trying again, or wait {hold} seconds"
        )
    claimed = True
    try:
        if (
            files
            and isinstance(new_group, dict)
            and not composed_content(cfg, _created_chat_key(draft_id))
        ):
            # Refuse a group that cannot be created before any file is uploaded.
            await _group_members(client, new_group)
        # Files go up first, before any chat is created: an upload that fails leaves nothing
        # posted and no empty chat behind.
        uploaded = await upload_files(files, draft_id=draft_id, config=cfg) if files else []
    except BaseException:
        if claimed:
            release_claim(cfg, draft_id)
        raise
    remembered = True
    if isinstance(new_chat, dict):
        # The first message to someone with no chat: creating the chat is part of the
        # notifying step, so it happens here and never in `chat draft`.
        try:
            target_id = await _create_one_on_one_chat(client, new_chat)
        except BaseException:
            if claimed:
                release_claim(cfg, draft_id)
            raise
    elif isinstance(new_group, dict):
        target_id, remembered = await _claimed_group_chat(
            cfg, draft_id, client, new_group, already_claimed=claimed
        )
    else:
        target_id = str(draft["chat_id"])
    message = ChatMessage(body=item_body)
    if draft.get("mentions"):
        message.mentions = graph_mentions(draft["mentions"])

    def settle(err: BaseException, *, may_have_posted: bool) -> None:
        """Release the claim when a retry is safe; a message that may have gone out keeps it."""
        unsent = _provably_unsent(err, local_refusal=not may_have_posted)
        retry_safe = not may_have_posted or unsent
        if isinstance(new_group, dict):
            if not remembered:
                outcome = (
                    "may or may not have been posted (check `chat find` first)"
                    if may_have_posted and not unsent
                    else "was not posted"
                )
                raise RuntimeError(
                    f"the group chat {target_id!r} was created but the message {outcome}, "
                    "and blumkin could not remember the chat. Do not send this draft again (it "
                    "would create a second group): send to the existing chat with "
                    f"`chat draft --chat-id {target_id}`"
                ) from err
            if retry_safe:
                release_claim(cfg, draft_id)  # a retry posts into this chat, never a new one
        elif claimed and retry_safe:
            release_claim(cfg, draft_id)

    try:
        if uploaded:
            await asyncio.wait_for(
                share_with_members(client, target_id, uploaded, config=cfg),
                timeout=_remaining(started, hold),
            )
            message.body, message.attachments = message_with_files(item_body, uploaded)
        # Checked before the post, where nothing is yet sent: a spent lease stops here.
        post_budget = _remaining(started, hold)
    except BaseException as err:
        settle(err, may_have_posted=False)  # nothing has been posted yet
        raise
    try:
        # One attempt: the client's automatic retry would re-send a message that may have gone
        # out, and then a final 4xx would look like "nothing was posted".
        # Bounded inside the claim, so it cannot lapse while the post is in flight.
        created = await asyncio.wait_for(
            client.me.chats.by_chat_id(target_id).messages.post(
                message, request_configuration=single_attempt()
            ),
            timeout=post_budget,
        )
    except BaseException as err:
        settle(err, may_have_posted=True)
        raise
    if created is None:
        raise RuntimeError("chat message create returned empty response")
    payload: dict[str, Any] = {
        "chat_id": target_id,
        "message": _message_to_dict(created),
    }
    if uploaded:
        payload["attached"] = [{"name": item["name"], "size": item["size"]} for item in uploaded]
    if isinstance(new_chat, dict):
        payload["created_chat"] = True
    if isinstance(new_group, dict):
        # The remembered chat id stays until compose state ages it out: if retiring the draft
        # fails and it is sent again, it posts into this chat instead of making another.
        payload["created_chat"] = "group"
    return payload


def format_attachments_download_human(payload: dict[str, Any]) -> list[str]:
    saved = payload.get("saved") or []
    lines = [f"Saved {len(saved)} chat attachment(s) from message {payload.get('message_id')!r}"]
    for item in saved:
        name = sanitize_terminal(str(item.get("name") or ""))
        saved_path = sanitize_terminal(str(item.get("saved_path") or ""))
        lines.append(f"  • {name!r} → {saved_path}")
    for item in payload.get("skipped") or []:
        name = sanitize_terminal(str(item.get("name") or item.get("id") or ""))
        reason = sanitize_terminal(str(item.get("reason") or ""))
        lines.append(f"  • skipped {name!r}: {reason}")
    return lines


def format_attachments_human(payload: dict[str, Any]) -> list[str]:
    attachments = payload.get("attachments") or []
    lines = [f"Attachments on chat message {payload.get('message_id')!r}: {len(attachments)}"]
    if not attachments:
        lines.append("  (none)")
        return lines
    for item in attachments:
        name = sanitize_terminal(str(item.get("name") or item.get("id") or ""))
        content_type = sanitize_terminal(str(item.get("content_type") or "unknown"))
        source = sanitize_terminal(str(item.get("source") or "unknown"))
        lines.append(f"  • {name!r} [{content_type}] source={source} id={item.get('id')}")
        if url := item.get("content_url"):
            lines.append(f"    url={sanitize_terminal(str(url))}")
        if reason := item.get("skip_reason"):
            lines.append(f"    not downloadable: {sanitize_terminal(str(reason))}")
    return lines


def format_delete_human(payload: dict[str, Any]) -> list[str]:
    deleted = payload.get("deleted")
    chat_id = payload.get("chat_id")
    return [f"Chat message soft-deleted: {deleted!r} (chat={chat_id!r})"]


def mention_lines(notifies: Any, warnings: Any) -> list[str]:
    """Human lines naming who a mention notifies, and any bare ``@Name`` warnings."""
    lines: list[str] = []
    info = notifies if isinstance(notifies, dict) else {}
    for person in info.get("people") or []:
        who = sanitize_terminal(str(person.get("display_name") or ""))
        email = sanitize_terminal(str(person.get("email") or ""))
        lines.append(f"  will notify: {who} <{email}>")
    for kind in info.get("mass") or []:
        lines.append(f"  will notify EVERYONE in the {kind} (mass mention)")
    lines.extend(f"  warning: {sanitize_terminal(str(w))}" for w in warnings or [])
    return lines


def body_type_line(kind: Any) -> str:
    """The draft line that says how the text will be sent, so it is seen before `--yes`."""
    kind = str(kind or "text")
    return f"  body type: {kind} ({'sent as plain text' if kind == 'text' else 'sent as HTML'})"


def format_draft_human(payload: dict[str, Any]) -> list[str]:
    draft = payload.get("draft") or {}
    text = sanitize_terminal(str(draft.get("text") or ""))
    lines = [
        f"Chat draft composed: {draft.get('id')!r} (chat={draft.get('chat_id')!r})",
        f"  text: {text}",
    ]
    lines.insert(1, body_type_line(draft.get("body_type")))
    lines.extend(mention_lines(payload.get("notifies"), payload.get("warnings")))
    new_chat = draft.get("new_chat")
    if draft.get("creates_chat") and isinstance(new_chat, dict):
        who = sanitize_terminal(str(new_chat.get("display_name") or ""))
        email = sanitize_terminal(str(new_chat.get("email") or ""))
        lines[0] = f"Chat draft composed: {draft.get('id')!r} (no existing chat)"
        lines.append(f"  no existing chat: will create one with {who} <{email}> on send")
    new_group = draft.get("new_group")
    if draft.get("creates_chat") and isinstance(new_group, dict):
        lines[0] = f"Chat draft composed: {draft.get('id')!r} (new group chat)"
        if new_group.get("topic"):
            lines.append(f"  topic: {sanitize_terminal(str(new_group['topic']))}")
        lines.append("  will create a group chat on send, with:")
        for person in new_group.get("members") or []:
            who = sanitize_terminal(str(person.get("display_name") or ""))
            email = sanitize_terminal(str(person.get("email") or ""))
            lines.append(f"    - {who} <{email}>")
    lines.extend(attachment_lines(draft.get("attachments") or []))
    if payload.get("partial"):
        lines.append("  (target resolution was partial; some chats were skipped)")
    return lines


def format_edit_draft_human(payload: dict[str, Any]) -> list[str]:
    draft = payload.get("draft") or {}
    text = sanitize_terminal(str(draft.get("text") or ""))
    lines = [
        f"Chat edit drafted: {draft.get('id')!r} "
        f"(chat={draft.get('chat_id')!r}, message={draft.get('message_id')!r})",
        f"  text: {text}",
    ]
    lines.insert(1, body_type_line(draft.get("body_type")))
    return lines


def format_edit_human(payload: dict[str, Any]) -> list[str]:
    msg = payload.get("message") or {}
    text = sanitize_terminal(str(msg.get("body_text") or ""))
    lines = [
        f"Chat message updated: {(msg.get('id') or payload.get('edited'))!r} "
        f"(chat={payload.get('chat_id')!r})"
    ]
    if msg:
        lines.append(f"  text: {text}")
    else:
        lines.append("  (the new text could not be read back)")
    return lines


def format_find_human(payload: dict[str, Any]) -> list[str]:
    lines = [f"Chats matching {payload['query']!r}: {len(payload['items'])}"]
    skipped = int(payload.get("skipped") or 0)
    if skipped:
        lines.append(
            f"  (skipped {skipped} chat(s) due to Graph errors{skipped_summary(payload)}; "
            "results may be partial)"
        )
    if not payload["items"]:
        lines.append("  (none)")
        return lines
    for item in payload["items"]:
        topic = sanitize_terminal(str(item.get("topic") or "(no topic)"))
        members = sanitize_terminal(", ".join(item.get("members") or []))
        lines.append(f"  • {topic} [{item.get('chat_type')}] members={members}")
        lines.append(f"    id={item.get('id')}")
    return lines


def format_last_human(payload: dict[str, Any]) -> list[str]:
    chat = payload.get("chat")
    skipped = int(payload.get("skipped") or 0)
    if chat is None:
        lines = [f"No chat matched {payload['query']!r}"]
        if skipped:
            lines.append(
                f"  (skipped {skipped} chat(s) due to Graph errors{skipped_summary(payload)}; "
                "results may be partial)"
            )
        return lines
    topic = sanitize_terminal(str(chat.get("topic") or "(no topic)"))
    lines = [f"Last messages in {topic!r} ({chat.get('id')}):"]
    if skipped:
        lines.append(
            f"  (skipped {skipped} chat(s) while matching{skipped_summary(payload)}; "
            "results may be partial)"
        )
    lines.extend(_contains_notes(payload.get("filters") or {}))
    if not payload["items"]:
        lines.append("  (none)")
        return lines
    for item in payload["items"]:
        who = sanitize_terminal(str(item.get("from_name") or "(unknown)"))
        text = sanitize_terminal(str(item.get("body_text") or ""))
        lines.append(f"  • {item.get('created')} {who}: {text}")
    return lines


def format_react_human(payload: dict[str, Any]) -> list[str]:
    verb = "Removed" if payload.get("removed") else "Reacted"
    emoji = REACTION_EMOJI.get(str(payload.get("reaction")), "")
    prep = "from" if payload.get("removed") else "to"
    lines = [
        f"{verb} {payload.get('reaction')} {emoji} {prep} message {payload.get('message_id')!r}"
    ]
    text = sanitize_terminal(str(payload.get("message_text") or ""))
    if text:
        lines.append(f"  message: {text}")
    return lines


def format_send_human(payload: dict[str, Any]) -> list[str]:
    msg = payload.get("message") or {}
    text = sanitize_terminal(str(msg.get("body_text") or ""))
    lines = [
        f"Sent message in chat {payload.get('chat_id')!r}",
        f"  id={msg.get('id')}",
        f"  text: {text}",
    ]
    if payload.get("created_chat") == "group":
        lines.insert(1, "  started a new group chat (each send makes a new one; retries reuse it)")
    elif payload.get("created_chat"):
        lines.insert(1, "  started the one-on-one chat (Teams reuses one that already exists)")
    return lines


_CARD_CONTENT_TYPE_PREFIX = "application/vnd.microsoft.card."
_LATEST_SCAN_PAGE_SIZE = 50
# Cap on the local --contains scan, mirroring mail's _MAX_SCANNED: deep enough for
# the recent history people ask about, shallow enough not to walk months of chat.
_MAX_SCANNED = 500
_MEMBER_FETCH_CONCURRENCY = 8
_MESSAGE_REFERENCE_TYPES = frozenset({"forwardedmessagereference", "messagereference"})
_REFERENCE_CONTENT_TYPE = "reference"
_SKIPPED = object()
_TAG_RE = re.compile(r"<[^>]+>")


def _attachment_source(content_url: str | None) -> str | None:
    if not content_url:
        return None
    host = (urlparse(content_url).hostname or "").casefold()
    if not host:
        return None
    if host.endswith("-my.sharepoint.com"):
        return "onedrive"
    if host.endswith("sharepoint.com"):
        return "sharepoint"
    return "other"


def _attachment_to_dict(attachment: Any) -> dict[str, Any]:
    content_type = (getattr(attachment, "content_type", None) or "").strip()
    content_url = getattr(attachment, "content_url", None) or None
    reason = _skip_reason(content_type, content_url)
    return {
        "content_type": content_type or None,
        "content_url": content_url,
        "downloadable": reason is None,
        "id": getattr(attachment, "id", None),
        "name": getattr(attachment, "name", None),
        "skip_reason": reason,
        "source": _attachment_source(content_url),
    }


def _body_is_html(content_type: Any) -> bool:
    if content_type is None:
        # Graph chat reads usually return HTML when type is omitted.
        return True
    if content_type is BodyType.Html:
        return True
    if content_type is BodyType.Text:
        return False
    return "html" in str(content_type).lower()


def _contains_notes(filters: dict[str, Any]) -> list[str]:
    """Say a --contains filter ran, and whether the scan was cut short.

    Without this the default output prints a bare "(none)", which reads as "this
    chat has no messages" rather than "not in the window I scanned" - the exact
    conflation ``filters.complete`` exists to prevent, and which --json already
    avoids.
    """
    term = filters.get("contains")
    if not term:
        return []
    lines = [f"  filters: contains={sanitize_terminal(str(term))!r}"]
    if filters.get("complete") is False:
        lines.append(
            f"  (stopped after scanning {filters.get('scanned')} message(s); "
            "raise --n or narrow the term - the match may be further back)"
        )
    return lines


def _chat_last_filters(
    term: str | None, *, scanned: int | None, complete: bool | None
) -> dict[str, Any]:
    """``chat last`` filter summary; scanned/complete are null without ``--contains``."""
    return {"complete": complete, "contains": term, "scanned": scanned}


def _chat_sort_key(item: dict[str, Any]) -> tuple[int, str, str]:
    # Prefer 1:1 chats, then topic / id for stability.
    chat_type = (item.get("chat_type") or "").lower()
    prefer = 0 if "oneonone" in chat_type else 1
    return (prefer, str(item.get("topic") or ""), str(item.get("id") or ""))


async def _collect_pages(
    first_page: Any,
    fetch_next: Callable[[str], Awaitable[Any]],
) -> list[Any]:
    """Walk ``@odata.nextLink`` until exhausted; return concatenated ``value`` lists."""
    items: list[Any] = []
    page = first_page
    while page is not None:
        items.extend(page.value or [])
        link = getattr(page, "odata_next_link", None)
        if not link:
            break
        page = await fetch_next(link)
    return items


async def _fetch_shared_item_bytes(client: Any, content_url: str) -> bytes:
    """Download a Teams chat file through the Graph ``/shares`` driveItem endpoint."""
    request_info = RequestInformation(
        Method.GET,
        "https://graph.microsoft.com/v1.0/shares/{shareId}/driveItem/content",
        {"shareId": _sharing_token(content_url)},
    )
    error_mapping: dict[str, ParsableFactory] = {"4XX": ODataError, "5XX": ODataError}
    result = await client.request_adapter.send_primitive_async(request_info, "bytes", error_mapping)
    if result is None:
        raise RuntimeError(f"Graph returned empty content for chat file: {content_url}")
    return bytes(result)


def _files_access_denied(content_url: str, *, detail: str) -> ChatAttachmentScopeError:
    return ChatAttachmentScopeError(
        "Graph denied access to this Teams chat file (403). It may need "
        "Files.ReadWrite or a share grant. Open it in a browser instead: "
        f"{sanitize_terminal(content_url)} ({sanitize_terminal(detail)})"
    )


def _html_to_text(raw: str) -> str:
    text = _TAG_RE.sub(" ", raw)
    text = html_lib.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def _is_ordinary_message(msg: Any) -> bool:
    """True for user messages, excluding system events.

    ``messageType`` deserializes to ``ChatMessageType``, whose ``str()`` is
    ``"ChatMessageType.Message"`` — compare the enum value, not its repr.
    """
    msg_type = getattr(msg, "message_type", None)
    if msg_type is None:
        return True
    return str(getattr(msg_type, "value", msg_type)) == "message"


def _is_reauth_error(exc: BaseException) -> bool:
    """True for HTTP 401 (expired token); re-raise so CLI maps to EXIT_AUTH."""
    return getattr(exc, "response_status_code", None) == 401


async def _latest_message_with_attachments(client: Any, chat_id: str) -> Any:
    """Newest ordinary message in the chat that carries at least one attachment.

    Do not ``$expand=attachments``: Graph treats attachments as a property on
    ``chatMessage`` (not a navigation property), and expand returns 400.
    """
    query = MessagesRequestBuilder.MessagesRequestBuilderGetQueryParameters(
        orderby=["createdDateTime desc"],
        top=_LATEST_SCAN_PAGE_SIZE,
    )
    page = await client.me.chats.by_chat_id(chat_id).messages.get(request_config(query))
    while page is not None:
        for msg in page.value or []:
            if not _is_ordinary_message(msg):
                continue
            if getattr(msg, "attachments", None):
                return msg
        link = getattr(page, "odata_next_link", None)
        if not link:
            break
        page = await client.me.chats.by_chat_id(chat_id).messages.with_url(link).get()
    raise ChatMessageNotFoundError(f"no message with attachments found in chat: {chat_id}")


def _message_to_dict(msg: Any) -> dict[str, Any]:
    body = msg.body
    raw = body.content if body is not None else None
    content_type = getattr(body, "content_type", None) if body is not None else None
    is_html = _body_is_html(content_type)
    if raw is None:
        body_html = None
        body_text = ""
    elif is_html:
        body_html = raw
        body_text = _html_to_text(raw)
    else:
        body_html = None
        body_text = raw
    from_name = None
    from_user = None
    if msg.from_ and msg.from_.user:
        from_name = msg.from_.user.display_name
        from_user = msg.from_.user.id
    return {
        "body_html": body_html,
        "body_text": body_text,
        "created": str(msg.created_date_time) if msg.created_date_time else None,
        "from_name": from_name,
        "from_user": from_user,
        "id": msg.id,
        "mentions": _mentions_of(msg),
        "reactions": _reactions_of(msg),
    }


def _mentions_of(msg: Any) -> list[dict[str, Any]]:
    """The people (or channel, or team) a Teams message mentions, as shown in its text."""
    found: list[dict[str, Any]] = []
    for mention in getattr(msg, "mentions", None) or []:
        target = getattr(mention, "mentioned", None)
        user = getattr(target, "user", None)
        conversation = getattr(target, "conversation", None)
        name = getattr(user, "display_name", None) or getattr(conversation, "display_name", None)
        found.append(
            {
                "id": getattr(mention, "id", None),
                "name": name or getattr(mention, "mention_text", None),
                "text": getattr(mention, "mention_text", None),
                "user_id": getattr(user, "id", None),
            }
        )
    return found


def _reactions_of(msg: Any) -> list[dict[str, Any]]:
    """A Teams message's reactions grouped by kind, each with who set it.

    ``reaction`` is blumkin's name for it (the one ``channel react`` takes) when it has one, and
    the emoji or legacy word Graph sent otherwise, so nothing is dropped.
    """
    from blumkin.reactions import REACTION_EMOJI, normalize_reaction

    groups: dict[str, dict[str, Any]] = {}
    for item in getattr(msg, "reactions", None) or []:
        raw = str(getattr(item, "reaction_type", "") or "")
        if not raw:
            continue
        try:
            # The same reading `react` applies to what a caller types: a heart without its
            # variation selector, a check-mark alias or a legacy word still gets its name.
            name = normalize_reaction(raw)
        except ValueError:
            name = raw  # a reaction blumkin has no name for is kept as Graph sent it
        group = groups.setdefault(
            name,
            {"count": 0, "emoji": REACTION_EMOJI.get(name, raw), "reaction": name, "users": []},
        )
        user = getattr(getattr(item, "user", None), "user", None)
        group["count"] += 1
        group["users"].append(
            {"name": getattr(user, "display_name", None), "user_id": getattr(user, "id", None)}
        )
    return list(groups.values())


def _name_matches(needle: str, display_name: str) -> bool:
    """Match when every whitespace token in ``needle`` appears in ``display_name``."""
    hay = display_name.lower()
    tokens = [t for t in needle.split() if t]
    if not tokens:
        return False
    return all(token in hay for token in tokens)


def _require_chat_draft(config: BlumkinConfig, draft_id: str, *, kind: str) -> dict[str, Any]:
    """Read back a ``chat.draft`` / ``chat.edit-draft``'s stashed content, or raise
    ``ChatDraftNotFoundError`` - covers a typo'd id, an id of the other kind, one
    already emitted (cleared by ``_COMPOSE_CLEAR_SKILLS``), and one pruned by
    ``compose_state``'s age window."""
    content = composed_content(config, draft_id)
    if not isinstance(content, dict) or content.get("kind") != kind:
        raise ChatDraftNotFoundError(
            f"no composed {kind} draft found for --draft-id {draft_id!r}; it may have "
            "already been sent/edited, expired, or never existed - run `chat draft` "
            "or `chat edit-draft` again"
        )
    return content


async def _require_chat_message(client: Any, chat_id: str, message_id: str) -> Any:
    # Attachments are a property on chatMessage; $expand=attachments is rejected by Graph.
    message = (
        await client.me.chats.by_chat_id(chat_id).messages.by_chat_message_id(message_id).get()
    )
    if message is None or not message.id:
        raise ChatMessageNotFoundError(f"chat message not found: {message_id}")
    return message


def _require_expected_text(message: Any, expected_text: str) -> None:
    """Refuse unless the caller's last read of the message still matches its body."""
    actual = str(_message_to_dict(message)["body_text"]).strip()
    if actual != (expected_text or "").strip():
        raise ValueError(
            "--expected-text does not match the current message body; re-read it with "
            "`chat last` / `chat find` (or `channel last` / `channel thread`) first to confirm "
            "you are reacting to the right message"
        )


def _reacted_text(message: Any) -> str:
    """The first line of the message text, trimmed, so a reply shows what was reacted to."""
    text = str(_message_to_dict(message)["body_text"]).strip()
    first = text.splitlines()[0] if text else ""
    return first if len(first) <= 120 else first[:117] + "..."


def _require_files_scope(config: BlumkinConfig, content_url: str) -> None:
    if any(scope.startswith(FILES_SCOPE_PREFIX) for scope in effective_scopes(config)):
        return
    raise ChatAttachmentScopeError(
        "downloading Teams chat files needs a delegated Files.Read scope, which this "
        "sign-in does not hold. Set files_scopes = true in config.toml "
        "once the tenant grants it, then wipe the token cache "
        "and re-login. Until then, open the file in a browser: "
        f"{sanitize_terminal(content_url)}"
    )


_OBJECT_ID = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE
)


def _check_object_id(user_id: str, *, config: BlumkinConfig) -> None:
    if not _OBJECT_ID.fullmatch(user_id):
        raise ValueError(
            f"--user-id {user_id!r} is not a directory object id (a GUID such as "
            "`team members list` shows)"
        )
    if not getattr(config, "wo1162425_scopes", False):
        raise ValueError("starting a chat needs wo1162425_scopes = true")
    if not _can_read_directory(config):
        raise ValueError(
            "--user-id needs directory_scopes = true (User.ReadBasic.All) to look the person "
            "up: set it, wipe the token cache and re-login"
        )


async def _person_by_object_id(user_id: str, *, config: BlumkinConfig) -> dict[str, Any]:
    """The chat member for ``--user-id``: one directory read, guest or member (issue #985)."""
    _check_object_id(user_id, config=config)
    client = create_graph_client(config)
    found = None
    refused: ODataError | None = None
    # userType may be outside what User.ReadBasic.All returns: retry without it on a refusal.
    for select in (
        ["id", "userType", "displayName", "mail", "userPrincipalName"],
        ["id", "displayName", "mail", "userPrincipalName"],
    ):
        try:
            found = await client.users.by_user_id(user_id).get(
                request_configuration=request_config(
                    UserItemRequestBuilder.UserItemRequestBuilderGetQueryParameters(select=select)
                )
            )
            refused = None
            break
        except ODataError as err:
            if getattr(err, "response_status_code", None) not in (400, 403, 404):
                raise
            refused = err
    if refused is not None:
        status = getattr(refused, "response_status_code", None)
        if status == 403:
            raise LookupError(
                f"the directory refused the lookup of {user_id!r}: User.ReadBasic.All may not "
                "be consented; check `blumkin doctor`, then wipe the token cache and re-login"
            ) from refused
        raise LookupError(f"no directory user {user_id!r}") from refused
    if found is None or not getattr(found, "id", None):
        raise LookupError(f"no directory user {user_id!r}")
    # userType may be hidden under User.ReadBasic.All; the `#EXT#` UPN then says guest.
    user_type = str(getattr(found, "user_type", None) or "").lower()
    upn = str(getattr(found, "user_principal_name", None) or "")
    is_guest = user_type == "guest" if user_type else "#EXT#" in upn.upper()
    name = getattr(found, "display_name", None) or getattr(found, "mail", None) or user_id
    return {
        "display_name": name,
        "email": getattr(found, "mail", None) or upn or None,
        "role": "guest" if is_guest else "owner",
        "role_guessed": not user_type,
        "user": str(found.id),
    }


async def _person_for_new_chat(
    with_name: str | None,
    *,
    config: BlumkinConfig,
    chat_id: str | None,
    cause: LookupError,
    group: bool = False,
) -> dict[str, Any]:
    """Resolve ``--with`` to one person when no chat matches, failing closed otherwise.

    Only a name or email with no existing chat gets here; a ``--chat-id`` never does. Zero
    or several people re-raise or refuse, so a message is never started with a guess.
    """
    name = (with_name or "").strip()
    if not name or (chat_id or "").strip() or not getattr(config, "wo1162425_scopes", False):
        raise cause
    try:
        found = await people_resolve(
            name=None if "@" in name else name, email=name if "@" in name else None, config=config
        )
    except LookupError:
        raise cause from None
    except ODataError as err:
        if _is_reauth_error(err):
            raise  # an expired session stays an auth failure (EXIT_AUTH), not a missing chat
        # People.Read not consented or the lookup refused: say so, never a bare Graph error.
        raise LookupError(
            f"{cause} (the people lookup to start a new chat failed: "
            f"{getattr(err.error, 'message', None) or 'Graph refused it'})"
        ) from err
    if found["ambiguous"]:
        candidates = ", ".join(
            f"{p.get('display_name')} <{p.get('email')}>" for p in found["matches"]
        )
        lead = (
            f"{len(found['matches'])} people match {name!r}"
            if group
            else f"no existing chat with {name!r}, and {len(found['matches'])} people match"
        )
        raise ValueError(f"{lead}; pass the exact email of one of: {candidates}")
    person = found["person"]
    # Only a directory account can be bound as a chat member: an email-only hit is a personal
    # contact or an outside address, and its bind would fail at send time.
    user = person.get("user_principal_name")
    if not user:
        raise cause
    role = "owner"
    ext = "#EXT#" in str(user).upper()
    entry: tuple[str, str | None] | None = None
    if _can_read_directory(config):
        try:
            entry = await _directory_entry(user, config=config)
        except ODataError as err:
            # A guest needs the lookup, so its failure keeps the real reason; a member does not.
            if ext or _is_reauth_error(err):
                raise
    # The directory's userType decides, not the UPN shape: a converted B2B member keeps its
    # `#EXT#` UPN, and a guest can have a custom one. The UPN shape is only the fallback when
    # the directory did not say (User.ReadBasic.All may omit userType).
    user_type = (entry[1] or "").lower() if entry else ""
    is_guest = user_type == "guest" if user_type else ext
    if is_guest:
        who = person.get("display_name") or name
        if entry is None:
            # Binding a guest needs the `guest` role and the directory object id (the UPN holds
            # a `#`, which a bind key cannot carry); both come from the directory lookup.
            hint = (
                "the directory lookup found no object id for them"
                if _can_read_directory(config)
                else "set directory_scopes = true (User.ReadBasic.All), wipe the token cache "
                "and re-login so blumkin can look the guest up"
            )
            if group:
                raise LookupError(
                    f"{who} is a guest account, so blumkin cannot add them to a group chat yet: "
                    f"{hint}. Or create the group in Teams, then send to it with `chat find` "
                    "and `chat draft --chat-id`"
                )
            raise LookupError(
                f"{cause} ({who} is a guest account, so blumkin cannot start the chat yet: "
                f"{hint}. Or start it once in Teams, then draft with --with again)"
            )
        role = "guest"
    if entry is not None:
        # The object id is always a valid bind key; a converted member's `#EXT#` UPN is not.
        user = entry[0]
    return {
        "display_name": person.get("display_name") or name,
        "email": person.get("email"),
        "role": role,
        "user": user,
    }


def _can_read_directory(config: BlumkinConfig) -> bool:
    return bool(getattr(config, "directory_scopes", False))


async def _directory_entry(upn: str, *, config: BlumkinConfig) -> tuple[str, str | None] | None:
    """``(object id, userType)`` for ``upn``, or None when the directory refuses or lacks them.

    A read only (``GET /users/{upn}``). ``userType`` is asked for but may come back empty (or be
    refused) under User.ReadBasic.All; the id is selected alone on a refusal so a guest still
    resolves. Only a refusal (400, 403, 404) is "no entry"; an expired session, a throttle or a
    service failure propagates so the real reason is kept. The UPN goes in the URL path, which
    the SDK percent-encodes, so it is passed as is (no OData quote doubling).
    """
    client = create_graph_client(config)
    found = None
    for select in (["id", "userType"], ["id"]):
        try:
            found = await client.users.by_user_id(str(upn)).get(
                request_configuration=request_config(
                    UserItemRequestBuilder.UserItemRequestBuilderGetQueryParameters(select=select)
                )
            )
            break
        except ODataError as err:
            if getattr(err, "response_status_code", None) in (400, 403, 404):
                continue
            raise
    if found is None or not getattr(found, "id", None):
        return None
    user_type = getattr(found, "user_type", None)
    return str(found.id), (str(user_type) if user_type else None)


#: Graph caps a chat topic at 250 characters.
_MAX_TOPIC_CHARS = 250


def _clean_topic(topic: str | None, *, config: BlumkinConfig) -> str | None:
    text = (topic or "").strip()
    if not text:
        return None
    if len(text) > _MAX_TOPIC_CHARS:
        raise ValueError(f"--topic is {len(text)} characters; Teams allows {_MAX_TOPIC_CHARS}")
    validate_outbound_text(text, config=config, field_name="chat topic")
    return text


def _created_chat_key(draft_id: str) -> str:
    """Where the id of a group chat made for ``draft_id`` is remembered between attempts."""
    return f"{draft_id}-created-chat"


def _member_bind(user: str, role: str = "owner") -> ConversationMember:
    base = "https://graph.microsoft.com/v1.0/users('{}')"
    key = str(user).replace("'", "''")  # OData doubles quotes inside a key literal
    return AadUserConversationMember(
        odata_type="#microsoft.graph.aadUserConversationMember",
        roles=[role],
        additional_data={"user@odata.bind": base.format(key)},
    )


#: How long one group-chat create may take, well inside the claim so it cannot lapse mid-send.
_CREATE_BUDGET_SECONDS = 120
_CLAIM_SECONDS = 600
#: Kept between a request's deadline and the end of its claim.
_CLAIM_MARGIN_SECONDS = 60


def _remaining(started: float, lease: int) -> float:
    """What is left of a claim's lease, less the margin.

    Raises before a request starts once the lease is spent (preparation took too long): nothing
    was sent, so the caller releases the claim and a retry reuses the work already done.
    """
    left = lease - _CLAIM_MARGIN_SECONDS - (time.monotonic() - started)
    if left < 1:
        raise ValueError(
            "the claim on this draft ran out while preparing the send; nothing was sent, so "
            "try again"
        )
    return left


async def _claimed_group_chat(
    config: BlumkinConfig,
    draft_id: str,
    client: Any,
    group: dict[str, Any],
    *,
    already_claimed: bool = False,
) -> tuple[str, bool]:
    """Claim the draft, then create (or recall) its group chat; returns ``(chat_id, remembered)``.

    Group creation is not idempotent, so a second send of the draft (concurrent, or retried after
    an outcome nobody saw) is refused until the claim lapses. The create is one attempt, without
    the client's automatic retry, under a time budget inside the claim. The claim is released
    when nothing was created (a local refusal, a Graph 4xx, a sign-in or connect failure); any
    other failure keeps it, because the chat may exist.
    """
    if not already_claimed and not claim_draft(config, draft_id, ttl_seconds=_CLAIM_SECONDS):
        raise ValueError(
            f"draft {draft_id!r} is already being sent, or an earlier send has an unknown "
            f"result; check `chat find` before trying again, or wait {_CLAIM_SECONDS} seconds"
        )
    try:
        return await asyncio.wait_for(
            _create_group_chat(config, draft_id, client, group), timeout=_CREATE_BUDGET_SECONDS
        )
    except BaseException as err:
        if _provably_unsent(err):
            release_claim(config, draft_id)  # provably nothing was created
        raise


def _provably_unsent(err: BaseException, *, local_refusal: bool = True) -> bool:
    """True when ``err`` shows the request never took effect (a local refusal, a Graph 4xx, or a
    failure before anything was sent); any other failure may have gone through.

    ``local_refusal`` is false for a request that was sent: a ``ValueError`` then may be an
    unreadable answer to a request that took effect, so it proves nothing.
    """
    status = getattr(err, "response_status_code", None)
    refused = isinstance(err, ODataError) and status is not None and 400 <= int(status) < 500
    return (local_refusal and isinstance(err, ValueError)) or refused or failed_before_send(err)


async def _create_group_chat(
    config: BlumkinConfig, draft_id: str, client: Any, group: dict[str, Any]
) -> tuple[str, bool]:
    """Create the group chat for ``draft_id`` once; returns ``(chat_id, remembered)``.

    Graph returns the existing chat for a one-on-one but makes a new one for every group
    ``POST``, so the id is remembered right after the create: a retry whose message post failed
    posts into that chat instead of making a second one. ``remembered`` is false when that write
    failed, so the caller can say so instead of presenting the draft as safely retryable.
    """
    key = _created_chat_key(draft_id)
    known = composed_content(config, key)
    if isinstance(known, dict) and known.get("chat_id"):
        return str(known["chat_id"]), True
    # Revalidated now, like the message text: the policy may have changed since the draft.
    topic = _clean_topic(group.get("topic"), config=config)
    me, others = await _group_members(client, group)
    members: list[ConversationMember] = [_member_bind(str(me.id))]
    members.extend(_member_bind(person["user"], person.get("role", "owner")) for person in others)
    created = await client.chats.post(
        Chat(chat_type=ChatType.Group, members=members, topic=topic),
        request_configuration=single_attempt(),
    )
    if created is None or not created.id:
        raise RuntimeError("Graph returned no chat from create")
    try:
        record_composed(config, key, content={"chat_id": str(created.id)})
    except OSError:
        return str(created.id), False
    return str(created.id), True


async def _group_members(client: Any, group: dict[str, Any]) -> tuple[Any, list[dict[str, Any]]]:
    """The signed-in user and the other people of a group draft; refuses when fewer than two.

    Raised before anything is created: listing yourself leaves too few other people.
    """
    me = await client.me.get()
    if me is None or not me.id:
        raise RuntimeError("could not read the signed-in user to start a chat")
    own = {str(me.id).lower(), str(getattr(me, "user_principal_name", "") or "").lower()}
    others = [person for person in group["members"] if str(person["user"]).lower() not in own]
    if len(others) < 2:
        raise ValueError(
            "a group chat needs at least two people besides you; you are one of the --with "
            "names. Draft again with two other people, or use a single --with for a one-on-one"
        )
    return me, others


async def _people_for_group(names: list[str], *, config: BlumkinConfig) -> list[dict[str, Any]]:
    """Resolve every ``--with`` to one directory person, refusing any it cannot pin down."""
    if not getattr(config, "wo1162425_scopes", False):
        raise ValueError(
            "starting a group chat needs wo1162425_scopes = true (it looks each person up "
            "in the directory); nothing was created"
        )
    people: list[dict[str, Any]] = []
    seen: set[str] = set()
    for name in names:
        person = await _person_for_new_chat(
            name,
            config=config,
            chat_id=None,
            cause=LookupError(f"no directory person matches {name!r}"),
            group=True,
        )
        key = str(person["user"]).lower()
        if key not in seen:
            seen.add(key)
            people.append(person)
    if len(people) < 2:
        raise ValueError(
            "a group chat needs at least two different people; use a single --with for a "
            "one-on-one chat"
        )
    return people


def _with_names(with_name: str | Sequence[str] | None) -> list[str]:
    """``--with`` as a list of non-blank names (one string, or the repeated option)."""
    if with_name is None:
        return []
    parts = [with_name] if isinstance(with_name, str) else list(with_name)
    return [part.strip() for part in parts if str(part).strip()]


async def _create_one_on_one_chat(client: Any, person: dict[str, Any]) -> str:
    """Create (or get back, since Graph returns an existing one) the 1:1 chat with ``person``."""
    me = await client.me.get()
    if me is None or not me.id:
        raise RuntimeError("could not read the signed-in user to start a chat")
    members: list[ConversationMember] = [
        _member_bind(str(me.id)),
        _member_bind(str(person["user"]), str(person.get("role") or "owner")),
    ]
    created = await client.chats.post(Chat(chat_type=ChatType.OneOnOne, members=members))
    if created is None or not created.id:
        raise RuntimeError("Graph returned no chat from create")
    return str(created.id)


async def _resolve_chat_target(
    *,
    chat_id: str | None,
    with_name: str | None,
    config: BlumkinConfig,
) -> tuple[dict[str, Any], str, bool, int]:
    """Resolve ``--chat-id`` / ``--with`` to one chat; refuse ambiguous or partial matches."""
    name = (with_name or "").strip() or None
    explicit_id = (chat_id or "").strip() or None
    if bool(name) == bool(explicit_id):
        raise ValueError("exactly one of --with or --chat-id is required")
    if explicit_id is not None:
        chat = {"chat_type": None, "id": explicit_id, "members": [], "topic": None}
        return chat, explicit_id, False, 0
    assert name is not None
    found = await chat_find(with_name=name, config=config)
    items = found["items"]
    if found["partial"]:
        raise ValueError(partial_message(name, found))
    if not items:
        raise LookupError(f"no chat matched {name!r}")
    if len(items) > 1:
        ids = ", ".join(str(item.get("id")) for item in items)
        raise ValueError(
            f"ambiguous chat match for {name!r} ({len(items)} chats); "
            f"pass --chat-id with one of: {ids}"
        )
    chat = items[0]
    return chat, str(chat["id"]), bool(found["partial"]), int(found["skipped"])


def _sharing_token(content_url: str) -> str:
    """Encode a sharing URL as a Graph ``shares`` id (``u!`` + unpadded base64url)."""
    encoded = base64.urlsafe_b64encode(content_url.encode()).decode().rstrip("=")
    return f"u!{encoded}"


def _skip_reason(content_type: str, content_url: str | None) -> str | None:
    """Why an attachment cannot be downloaded, or ``None`` when it is a fetchable file.

    ``content_type`` is sender-controlled and reaches stderr through
    ``ChatAttachmentSkippedError``, so it is sanitized before being embedded.
    """
    folded = content_type.casefold()
    if folded.startswith(_CARD_CONTENT_TYPE_PREFIX):
        return "adaptive card attachment carries no file content"
    if folded in _MESSAGE_REFERENCE_TYPES:
        return "message reference attachment carries no file content"
    safe_type = sanitize_terminal(content_type)
    if not content_url:
        return f"{safe_type or 'attachment'} has no content URL to download from"
    if folded and folded != _REFERENCE_CONTENT_TYPE:
        return f"{safe_type} is not a downloadable chat file in v1"
    return None
