"""Mail read and draft skills."""

from __future__ import annotations

import asyncio
import base64
import binascii
import html as html_lib
import re
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from kiota_abstractions.method import Method
from kiota_abstractions.request_information import RequestInformation
from kiota_abstractions.serialization.parsable_factory import ParsableFactory
from msgraph.generated.models.automatic_replies_setting import AutomaticRepliesSetting
from msgraph.generated.models.automatic_replies_status import AutomaticRepliesStatus
from msgraph.generated.models.body_type import BodyType
from msgraph.generated.models.date_time_time_zone import DateTimeTimeZone
from msgraph.generated.models.email_address import EmailAddress
from msgraph.generated.models.event_message import EventMessage
from msgraph.generated.models.external_audience_scope import ExternalAudienceScope
from msgraph.generated.models.file_attachment import FileAttachment
from msgraph.generated.models.followup_flag import FollowupFlag
from msgraph.generated.models.followup_flag_status import FollowupFlagStatus
from msgraph.generated.models.importance import Importance
from msgraph.generated.models.item_body import ItemBody
from msgraph.generated.models.mailbox_settings import MailboxSettings
from msgraph.generated.models.message import Message
from msgraph.generated.models.o_data_errors.o_data_error import ODataError
from msgraph.generated.models.recipient import Recipient
from msgraph.generated.models.single_value_legacy_extended_property import (
    SingleValueLegacyExtendedProperty,
)
from msgraph.generated.users.item.mail_folders.item.child_folders.child_folders_request_builder import (  # noqa: E501
    ChildFoldersRequestBuilder,
)
from msgraph.generated.users.item.mail_folders.item.messages.delta.delta_request_builder import (
    DeltaRequestBuilder,
)
from msgraph.generated.users.item.mail_folders.mail_folders_request_builder import (
    MailFoldersRequestBuilder,
)
from msgraph.generated.users.item.messages.item.attachments.attachments_request_builder import (
    AttachmentsRequestBuilder,
)
from msgraph.generated.users.item.messages.item.create_forward.create_forward_post_request_body import (  # noqa: E501
    CreateForwardPostRequestBody,
)
from msgraph.generated.users.item.messages.item.create_reply.create_reply_post_request_body import (
    CreateReplyPostRequestBody,
)
from msgraph.generated.users.item.messages.item.create_reply_all.create_reply_all_post_request_body import (  # noqa: E501
    CreateReplyAllPostRequestBody,
)
from msgraph.generated.users.item.messages.item.message_item_request_builder import (
    MessageItemRequestBuilder,
)
from msgraph.generated.users.item.messages.item.move.move_post_request_body import (
    MovePostRequestBody,
)
from msgraph.generated.users.item.messages.messages_request_builder import (
    MessagesRequestBuilder,
)

from blumkin.attachments import (
    existing_entry_names,
    prepare_download_directory,
    resolve_attachment_dest,
    resolve_single_download_dest,
    sanitize_attachment_filename,
    unique_filename,
    write_new_private_file,
)
from blumkin.compose_state import claim_for_emit, lease_seconds, release_claim
from blumkin.config import BlumkinConfig, MailSignatureConfig, load_config
from blumkin.graph import (
    create_graph_client,
    is_id_lookup_failure,
    provably_unsent,
    request_config,
    single_attempt,
)
from blumkin.mail_signature_state import load_signature_state
from blumkin.mail_sync import MailSyncResetError
from blumkin.mentions import bare_email_warnings
from blumkin.message_policy import (
    body_font_declarations,
    should_suppress_signature,
    validate_mail_html_format,
    validate_no_bare_urls_in_html,
    validate_no_double_signature,
    validate_outbound_text,
)
from blumkin.output import sanitize_terminal
from blumkin.prompt_injection import format_injection_warning_banner, scan_mail_message
from blumkin.skills.docs import parse_body as _parse_doc_body
from blumkin.skills.docs import render_email_html as _render_email_html
from blumkin.threaded_replies import (
    LOOKUP_FETCH,
    LOOKUP_TOP,
    check_subject_change,
    guard_new_draft,
)

MailBodyType = Literal["html", "text"]
# What --body-type accepts when *composing* a message. "markdown" is rendered to
# HTML on the wire (see resolve_mail_body); "text" / "html" pass through verbatim.
MailComposeType = Literal["markdown", "html", "text"]
_DEFAULT_COMPOSE_TYPE = "markdown"
_DELTA_MAX_PAGES = 20
_DELTA_PAGE_SIZE = 50
_DELTA_SELECT = (
    "id",
    "from",
    "subject",
    "receivedDateTime",
    "hasAttachments",
    "toRecipients",
    "ccRecipients",
)
_GRAPH_HOSTS = frozenset(
    {
        "dod-graph.microsoft.us",
        "graph.microsoft.com",
        "graph.microsoft.us",
        "microsoftgraph.chinacloudapi.cn",
    }
)
# How long a send holds its draft: past the deferred-delivery hold and the one attempt, so the
# claim cannot lapse while the send is in flight, but a send that died stops blocking a retry.
_SEND_CLAIM_SECONDS = 900
_SYNC_RESET_CODES = frozenset({"resyncrequired", "syncstateinvalid", "syncstatenotfound"})


class MailAttachError(Exception):
    """--attach path could not be used (usage, not auth)."""


class MailAttachmentNotFoundError(Exception):
    """Attachment id missing on the message (not_found)."""


class MailAttachmentSkippedError(Exception):
    """Attachment type is not downloadable in v1 (usage)."""


class MailBodyFileError(Exception):
    """--body-file could not be read (usage, not auth)."""


class MailFolderNotFoundError(Exception):
    """--folder did not resolve to a mail folder (not_found)."""

    def __init__(self, message: str, *, hint: str | None = None) -> None:
        super().__init__(message)
        self.hint = hint


class MailDraftNotFoundError(Exception):
    """Draft id missing or not a draft (not_found)."""


class MailMessageNotFoundError(Exception):
    """Message id missing (not_found)."""

    def __init__(self, message: str, *, hint: str | None = None) -> None:
        super().__init__(message)
        self.hint = hint


MAIL_IMPORTANCE_VALUES = ("high", "normal", "low")

# A message-id lookup that 404s is often a conversation/thread id passed by
# mistake (both look like opaque Graph ids), so point at the actual mismatch
# instead of just "re-check the id" (issue #314).
_MESSAGE_ID_HINT = (
    "If this is a conversation/thread id (e.g. from `mail thread`'s "
    "`conversation_id` field), pass a message id instead - get one from "
    "`blumkin mail list --json` or `blumkin mail get --id ... --json`."
)

# Deferred delivery (issue #365): the Outlook/Exchange extended property that
# holds a just-sent message in Outbox for a while instead of delivering it
# immediately, so `mail.cancel-send` is a real undo - unlike Outlook's native
# message recall, which is unreliable once the recipient has opened the
# message. MAPI property tag 0x3FEF, type PT_SYSTIME; Graph's extended
# property id syntax for that type is "SystemTime <tag>".
_DEFERRED_DELIVERY_PROPERTY_ID = "SystemTime 0x3FEF"

# `mail.cancel-send`'s hint when the message id can no longer be found: most
# likely the deferred-delivery hold window already elapsed and Exchange
# delivered it, at which point there is no reliable way to un-deliver it.
_CANCEL_SEND_HINT = (
    "If the deferred-delivery hold window has already passed, the message has "
    "likely already been delivered - there is no reliable way to un-deliver "
    "it once that happens (this is why blumkin holds it instead of relying on "
    "Outlook's native, unreliable message recall)."
)

# Upper bound on the mail thread walk; a conversation this long is pathological.
_MAX_THREAD_MESSAGES = 500

# `meetingMessageType` belongs to the `EventMessage` subtype, not the base `Message`
# type. Some tenants reject it in `$select` on a `Message` collection endpoint (bare,
# with no cast/expand) with a plain 400 - `_get_messages` and `mail_thread` retry once
# with `_MESSAGE_LIST_SELECT_FIELDS_WITHOUT_MEETING_TYPE` when that happens, mirroring
# `mail_get`'s cast/expand retry for the same underlying tenant quirk.
_MEETING_MESSAGE_TYPE_FIELD = "meetingMessageType"

_MESSAGE_LIST_SELECT_FIELDS = (
    "id",
    "subject",
    "from",
    "toRecipients",
    "ccRecipients",
    "conversationId",
    "createdDateTime",
    "parentFolderId",
    "receivedDateTime",
    "sentDateTime",
    "isRead",
    "hasAttachments",
    "importance",
    "bodyPreview",
    _MEETING_MESSAGE_TYPE_FIELD,
)

_MESSAGE_LIST_SELECT_FIELDS_WITHOUT_MEETING_TYPE = tuple(
    field for field in _MESSAGE_LIST_SELECT_FIELDS if field != _MEETING_MESSAGE_TYPE_FIELD
)


WELL_KNOWN_MAIL_FOLDERS = (
    "archive",
    "deleteditems",
    "drafts",
    "inbox",
    "junkemail",
    "outbox",
    "sentitems",
)


def append_mail_signature(
    content: str,
    *,
    body_type: str,
    config: BlumkinConfig,
    no_signature: bool = False,
    check_urls: bool = True,
) -> str:
    """Append the configured signature when enabled and not opted out.

    Also stands down when either:

    - ``config.mail_signature.client_appends_signature`` is set - a manual,
      per-profile override for cases the automatic probe below does not cover
      (Google/Gmail, reply/forward before issue #231 lands, or before
      ``auth login`` has ever run against this profile); or
    - a login-time probe found that Outlook itself auto-inserts a signature for
      this account (see :mod:`blumkin.mail_signature_state`) - otherwise a draft
      blumkin leaves in the mailbox ends up double-signed once Outlook's compose
      pipeline touches it.

    ``check_urls=False`` is for an HTML copy made from a ``text`` body (the Google plain-text
    alternative): plain text is out of scope for the bare-URL rule.
    """
    validate_outbound_text(content, config=config, field_name="mail body")
    if body_type == "html":
        validate_mail_html_format(content, config=config, field_name="mail body")
        if check_urls:
            validate_no_bare_urls_in_html(content, config=config, field_name="mail body")
    signature = config.mail_signature
    if no_signature or not signature.enabled:
        return content
    if should_suppress_signature(
        config=config,
        detected_outlook_signature=load_signature_state(config).suppresses_signature,
    ):
        return content
    rendered = render_mail_signature(signature, body_type=body_type)
    if not rendered:
        return content
    validate_outbound_text(
        rendered,
        config=config,
        field_name="configured mail signature ([mail.signature])",
    )
    validate_no_double_signature(
        content,
        config=config,
        body_type=body_type,
        signature_text=rendered,
        signature_body_type=body_type,
    )
    if body_type == "html":
        # The signature sits outside the body's font wrapper, so give it the same
        # font; otherwise the sign-off renders in the client default.
        body_font = body_font_declarations(content)
        if body_font:
            rendered = f'<div style="{body_font}">{rendered}</div>'
        else:
            rendered = _apply_font_preference(rendered, config)
        if not content.strip():
            return rendered
        # One blank line (Outlook's own idiom) between body and signature; the signature
        # itself is the user's configured template and is not held to the body rules.
        return f"{content.rstrip()}<div><br></div>{rendered}"
    if not content.strip():
        return rendered
    return f"{content.rstrip()}\n\n{rendered}"


def format_attachments_download_human(payload: dict[str, Any]) -> list[str]:
    lines = [
        f"Saved {len(payload.get('saved', []))} attachment(s) for {payload.get('message_id')!r}"
    ]
    for item in payload.get("saved") or []:
        name = sanitize_terminal(str(item.get("name") or ""))
        saved_path = sanitize_terminal(str(item.get("saved_path") or ""))
        lines.append(f"  • {name!r} → {saved_path}")
    for item in payload.get("skipped") or []:
        name = sanitize_terminal(str(item.get("name") or ""))
        reason = sanitize_terminal(str(item.get("reason") or ""))
        lines.append(f"  • skipped {name!r}: {reason}")
    return lines


def format_attachments_human(payload: dict[str, Any]) -> list[str]:
    attachments = payload.get("attachments") or []
    lines = [f"Attachments on {payload.get('message_id')!r}: {len(attachments)}"]
    if not attachments:
        lines.append("  (none)")
        return lines
    for item in attachments:
        if item.get("skipped"):
            label = sanitize_terminal(str(item.get("name") or item.get("id") or ""))
            attachment_type = sanitize_terminal(str(item.get("attachment_type") or ""))
            skip_reason = sanitize_terminal(str(item.get("skip_reason") or ""))
            lines.append(f"  • {label!r} [{attachment_type}] skipped: {skip_reason}")
        else:
            name = sanitize_terminal(str(item.get("name") or ""))
            content_type = sanitize_terminal(str(item.get("content_type") or ""))
            lines.append(
                f"  • {name!r} ({item.get('size')} bytes, {content_type}) id={item.get('id')}"
            )
    return lines


def format_cancel_send_human(payload: dict[str, Any]) -> list[str]:
    return [f"Send cancelled: {payload.get('cancelled')!r} (message removed from Outbox unsent)"]


def format_delete_draft_human(payload: dict[str, Any]) -> list[str]:
    return [f"Draft deleted: {payload.get('deleted')!r}"]


def format_draft_human(payload: dict[str, Any]) -> list[str]:
    draft = payload.get("draft") or {}
    to_addr = sanitize_terminal(str(draft.get("to") or ""))
    body_type = draft.get("body_type") or "text"
    lines = [
        f"Draft saved: {draft.get('subject')!r} → {to_addr} ({body_type})",
        f"  id={draft.get('id')}",
    ]
    for label in ("cc", "bcc"):
        value = draft.get(label)
        if value:
            lines.append(f"  {label}: {sanitize_terminal(str(value))}")
    for item in draft.get("attachments") or []:
        name = sanitize_terminal(str(item.get("name") or ""))
        lines.append(f"  attached: {name!r} ({item.get('size')} bytes) id={item.get('id')}")
    if draft.get("new_thread"):
        lines.append("  new thread: yes (the author asked for a fresh conversation)")
    if draft.get("thread_check"):
        lines.append(f"  note: {sanitize_terminal(str(draft['thread_check']))}")
    lines.extend(f"  warning: {sanitize_terminal(str(w))}" for w in payload.get("warnings") or [])
    return lines


def format_folders_human(payload: dict[str, Any]) -> list[str]:
    folders = payload.get("folders") or []
    lines = [f"Mail folders: {len(folders)}"]
    if not folders:
        lines.append("  (none)")
        return lines
    for item in folders:
        path = sanitize_terminal(str(item.get("path") or ""))
        lines.append(f"  • {path} — {item.get('total')} message(s), {item.get('unread')} unread")
        lines.append(f"      id={item.get('id')}")
    if payload.get("counts_may_lag"):
        # Graph's folder totals lag; treating 0 as "empty" has already bitten operators.
        lines.append(
            "  (counts may lag Graph; for existence use mail list --folder drafts "
            "or mail get --id, not these totals)"
        )
    if payload.get("truncated"):
        lines.append(f"  (truncated: {_folder_limits_note(payload.get('limits'))})")
    return lines


_MEETING_TYPE_LABELS = {
    "meetingRequest": "request",
    "meetingCancelled": "cancelled",
    "meetingAccepted": "accepted",
    "meetingDeclined": "declined",
    "meetingTenativelyAccepted": "tentative",
}


def _meeting_tag(item: dict[str, Any]) -> str:
    """A short `[meeting: ...]` suffix mirroring `is_meeting_message` /
    `meeting_message_type` so a caller scanning plain-text output (no
    `--json`) can still spot invites and their RSVP state.
    """
    if not item.get("is_meeting_message"):
        return ""
    kind = item.get("meeting_message_type")
    label = _MEETING_TYPE_LABELS.get(kind, None) if isinstance(kind, str) else None
    return f" [meeting: {label or kind or 'invite'}]"


def format_get_human(payload: dict[str, Any]) -> list[str]:
    msg = payload.get("message") or {}
    sender = (
        _format_participant({"email": msg.get("from_email"), "name": msg.get("from_name")})
        or "(unknown sender)"
    )
    lines = [
        sanitize_terminal(str(msg.get("subject") or "(no subject)")) + _meeting_tag(msg),
        f"  from: {sender}",
    ]
    for label, key in (("to", "to"), ("cc", "cc")):
        people = [_format_participant(person) for person in msg.get(key) or []]
        shown = [person for person in people if person]
        if shown:
            lines.append(f"  {label}: {', '.join(shown)}")
    stamp = msg.get("received") or msg.get("sent") or msg.get("created")
    lines.append(f"  date: {stamp or '(no date)'}")
    # `is False` rather than `not`: an absent read state is unknown, and rendering that
    # as "unread" would state something about the message that was never reported.
    flags = [
        name
        for name, on in (("unread", msg.get("is_read") is False), ("draft", msg.get("is_draft")))
        if on
    ]
    if flags:
        lines.append(f"  flags: {', '.join(flags)}")
    for item in msg.get("attachments") or []:
        name = sanitize_terminal(str(item.get("name") or item.get("id") or ""))
        lines.append(f"  attachment: {name!r} ({item.get('size')} bytes) id={item.get('id')}")
    for header in msg.get("headers") or []:
        label = sanitize_terminal(str(header.get("name") or ""))
        lines.append(f"  header: {label}: {sanitize_terminal(str(header.get('value') or ''))}")
    lines.append("")
    warning_lines = format_injection_warning_banner(msg.get("injection_warning"))
    lines.extend(warning_lines)
    if warning_lines:
        lines.append("")
    body = str(msg.get("body") or "").splitlines() or ["(no body)"]
    lines.extend(sanitize_terminal(line) for line in body)
    return lines


def format_inbox_human(payload: dict[str, Any]) -> list[str]:
    # Mirror format_list_human: a search has no sort, so say so rather than looking newest-first.
    orderby = payload.get("orderby")
    order_note = f", by {orderby}" if orderby else ", by relevance"
    lines = [f"Inbox (top {payload['top']}{order_note}): {len(payload['items'])} message(s)"]
    lines.extend(_filter_notes(payload))
    if not payload["items"]:
        lines.append("  (none)")
        return lines
    narrowed = payload.get("fields")
    for item in payload["items"]:
        if narrowed:
            lines.append(_requested_fields_line(item, narrowed))
            continue
        unread = "" if item.get("is_read") else " [unread]"
        who = sanitize_terminal(str(item.get("from_name") or item.get("from_email") or "(unknown)"))
        subject = sanitize_terminal(str(item.get("subject") or "(no subject)"))
        lines.append(f"  • {item.get('received')}{unread} — {who}: {subject}{_meeting_tag(item)}")
    return lines


def format_list_human(payload: dict[str, Any]) -> list[str]:
    items = payload["items"]
    folder = sanitize_terminal(str(payload.get("folder") or "all mail"))
    # A search has no sort order to report: Graph ranks those matches by relevance.
    orderby = payload.get("orderby")
    order_note = f"by {orderby}" if orderby else "by relevance"
    lines = [f"{folder} (top {payload['top']}, {order_note}): {len(items)} message(s)"]
    lines.extend(_filter_notes(payload))
    if not items:
        lines.append("  (none)")
        return lines
    outbound = bool(payload.get("outbound"))
    narrowed = payload.get("fields")
    for item in items:
        if narrowed:
            lines.append(_requested_fields_line(item, narrowed))
            continue
        stamp = (
            item.get(orderby or "received")
            or item.get("received")
            or item.get("created")
            or "(no date)"
        )
        unread = "" if item.get("is_read") else " [unread]"
        if outbound:
            who = "to " + sanitize_terminal(str(item.get("to_email") or "(no recipient)"))
        else:
            who = sanitize_terminal(
                str(item.get("from_name") or item.get("from_email") or "(unknown)")
            )
        subject = sanitize_terminal(str(item.get("subject") or "(no subject)"))
        lines.append(f"  • {stamp}{unread} — {who}: {subject}{_meeting_tag(item)}")
    return lines


def format_auto_reply_human(payload: dict[str, Any]) -> list[str]:
    oof = payload.get("auto_reply") or {}
    if not oof.get("enabled"):
        return ["auto-reply: off"]
    scope = oof.get("scope") or "on"
    lines = [f"auto-reply: {scope}"]
    if oof.get("start") or oof.get("end"):
        lines.append(f"  window: {oof.get('start') or '?'} -> {oof.get('end') or '?'}")
    lines.append(f"  external: {oof.get('external_audience') or '?'}")
    for label, key in (("internal", "internal_message"), ("external", "external_message")):
        body = oof.get(key)
        if body:
            first = sanitize_terminal(str(body)).splitlines()[0] if str(body).strip() else ""
            lines.append(f"  {label}: {first}")
    return lines


def format_triage_human(payload: dict[str, Any]) -> list[str]:
    label, ids = "Marked", []
    for candidate, word in (("moved", "Moved"), ("marked", "Marked"), ("deleted", "Deleted")):
        if candidate in payload:
            label, ids = word, payload.get(candidate) or []
            break
    dest = f" -> {payload['to']}" if payload.get("to") else ""
    lines = [f"{label} {payload.get('count', len(ids))} message(s){dest}:"]
    lines.extend(f"  • {mid}" for mid in ids)
    for item in payload.get("skipped") or []:
        lines.append(f"  • skipped {item.get('id')}: {item.get('reason')}")
    return lines


def format_search_human(payload: dict[str, Any]) -> list[str]:
    items = payload.get("items") or []
    q = sanitize_terminal(str(payload.get("query") or ""))
    lines = [f"search {q!r}: {len(items)} match(es), by relevance"]
    if not items:
        lines.append("  (none)")
        return lines
    narrowed = payload.get("fields")
    for item in items:
        if narrowed:
            lines.append(_requested_fields_line(item, narrowed))
            continue
        stamp = item.get("received") or item.get("created") or "(no date)"
        who = sanitize_terminal(str(item.get("from_name") or item.get("from_email") or "(unknown)"))
        subject = sanitize_terminal(str(item.get("subject") or "(no subject)"))
        folder = sanitize_terminal(str(item.get("folder") or "?"))
        lines.append(f"  • {stamp} — {who}: {subject}  [{folder}]{_meeting_tag(item)}")
    return lines


def format_thread_human(payload: dict[str, Any]) -> list[str]:
    items = payload.get("items") or []
    lines = [f"conversation {payload.get('conversation_id')}: {len(items)} message(s)"]
    narrowed = payload.get("fields")
    for item in items:
        if narrowed:
            lines.append(_requested_fields_line(item, narrowed))
            continue
        stamp = item.get("received") or item.get("sent") or item.get("created") or "(no date)"
        who = sanitize_terminal(str(item.get("from_name") or item.get("from_email") or "(unknown)"))
        subject = sanitize_terminal(str(item.get("subject") or "(no subject)"))
        lines.append(f"  • {stamp} — {who}: {subject}{_meeting_tag(item)}")
        body = item.get("body")
        if body:
            lines.extend(f"    {line}" for line in sanitize_terminal(str(body)).splitlines())
    return lines


def format_reply_human(payload: dict[str, Any]) -> list[str]:
    draft = payload.get("draft") or {}
    recipients = sanitize_terminal(str(draft.get("to") or ""))
    lines = [
        f"{draft.get('kind')} draft saved: {draft.get('subject')!r} "
        f"→ {recipients or '(no recipient)'} ({draft.get('body_type')})",
        f"  id={draft.get('id')}",
        f"  in reply to {draft.get('source_message_id')}"
        if draft.get("kind") != "forward"
        else f"  forwarding {draft.get('source_message_id')}",
    ]
    for label in ("cc", "bcc"):
        value = draft.get(label)
        if value:
            lines.append(f"  {label}: {sanitize_terminal(str(value))}")
    return lines


def format_send_draft_human(payload: dict[str, Any]) -> list[str]:
    lines = [f"Sent draft {payload.get('sent')!r}"]
    held_until = payload.get("held_until")
    if held_until:
        lines.append(
            f"  held in Outbox until {held_until} - `mail cancel-send --id ...` before then to undo"
        )
    return lines


async def mail_attachments_list(
    *,
    message_id: str,
    config: BlumkinConfig | None = None,
) -> dict[str, Any]:
    if not message_id.strip():
        raise ValueError("--id is required")
    cfg = config or load_config()
    client = create_graph_client(cfg)
    mid = message_id.strip()
    await _require_message(client, mid)
    return {"attachments": await _collect_attachments(client, mid), "message_id": mid}


async def mail_attachments_download(
    *,
    message_id: str,
    out: str,
    attachment_id: str | None = None,
    download_all: bool = False,
    config: BlumkinConfig | None = None,
) -> dict[str, Any]:
    if not message_id.strip():
        raise ValueError("--message-id is required")
    if not out.strip():
        raise ValueError("--out is required")
    if download_all == bool(attachment_id and attachment_id.strip()):
        raise ValueError("provide exactly one of --attachment-id or --all")
    if not download_all and not (attachment_id and attachment_id.strip()):
        raise ValueError("provide exactly one of --attachment-id or --all")
    cfg = config or load_config()
    client = create_graph_client(cfg)
    mid = message_id.strip()
    await _require_message(client, mid)
    listed = await mail_attachments_list(message_id=mid, config=cfg)
    attachments = listed["attachments"]
    if download_all:
        out_path = prepare_download_directory(out)
        targets = [a for a in attachments if not a.get("skipped")]
    else:
        aid = attachment_id.strip() if attachment_id else ""
        match = next((a for a in attachments if a.get("id") == aid), None)
        if match is None:
            raise MailAttachmentNotFoundError(f"attachment not found: {aid}")
        if match.get("skipped"):
            raise MailAttachmentSkippedError(
                match.get("skip_reason") or "unsupported attachment type"
            )
        targets = [match]
        out_path = resolve_single_download_dest(out, match.get("name") or aid)
    saved: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    used_names = existing_entry_names(out_path) if download_all else set()
    for meta in attachments if download_all else targets:
        if meta.get("skipped"):
            skipped.append(
                {
                    "id": meta.get("id"),
                    "name": meta.get("name"),
                    "reason": meta.get("skip_reason"),
                }
            )
            continue
        aid = str(meta["id"])
        attachment = (
            await client.me.messages.by_message_id(mid).attachments.by_attachment_id(aid).get()
        )
        if attachment is None:
            raise MailAttachmentNotFoundError(f"attachment not found: {aid}")
        if _attachment_is_skipped(attachment):
            reason = _skip_reason(attachment)
            skipped.append({"id": aid, "name": meta.get("name"), "reason": reason})
            if not download_all:
                raise MailAttachmentSkippedError(reason)
            continue
        content = await _fetch_attachment_bytes(client, mid, aid, attachment)
        if download_all:
            filename = unique_filename(
                sanitize_attachment_filename(meta.get("name") or aid),
                used_names,
            )
            dest = resolve_attachment_dest(out_path, filename)
        else:
            dest = out_path
        write_new_private_file(dest, content)
        saved.append(
            {
                "attachment_id": aid,
                "content_type": meta.get("content_type"),
                "name": meta.get("name"),
                "saved_path": str(dest.resolve()),
                "size": len(content),
            }
        )
    return {"message_id": mid, "saved": saved, "skipped": skipped}


_FLAG_STATUS = {True: FollowupFlagStatus.Flagged, False: FollowupFlagStatus.NotFlagged}
_IMPORTANCE = {"high": Importance.High, "normal": Importance.Normal, "low": Importance.Low}


_OOF_AUDIENCE = {
    "none": ExternalAudienceScope.None_,
    "contacts": ExternalAudienceScope.ContactsOnly,
    "all": ExternalAudienceScope.All,
}
_OOF_AUDIENCE_BACK = {
    ExternalAudienceScope.None_: "none",
    ExternalAudienceScope.ContactsOnly: "contacts",
    ExternalAudienceScope.All: "all",
}


async def mail_auto_reply(
    *,
    enable: bool | None = None,
    message: str | None = None,
    message_file: str | None = None,
    external_message: str | None = None,
    external_audience: str | None = None,
    start: date | None = None,
    until: date | None = None,
    config: BlumkinConfig | None = None,
) -> dict[str, Any]:
    """Read (``enable is None``), turn on (``True``), or clear (``False``) the OOF auto-reply.

    Needs ``MailboxSettings.ReadWrite`` (gated on ``wo1162425_scopes``).
    """
    cfg = config or load_config()
    if enable is None:
        client = create_graph_client(cfg)
        settings = await client.me.mailbox_settings.get()
        current = getattr(settings, "automatic_replies_setting", None)
        return {"auto_reply": _auto_reply_to_dict(current)}
    authored: tuple[str, str] | None = None
    if enable is False:
        setting = AutomaticRepliesSetting(status=AutomaticRepliesStatus.Disabled)
    else:
        body_text = _read_body_arg(message, message_file)
        if not body_text or not body_text.strip():
            raise ValueError("turning auto-reply on needs --message or --message-file")
        validate_outbound_text(body_text, config=cfg, field_name="auto-reply message")
        if external_audience is not None and external_audience not in _OOF_AUDIENCE:
            raise ValueError("--external must be none, contacts, or all")
        scheduled = start is not None or until is not None
        # default_tz is a free-form, unvalidated config string; fall back so a
        # scheduled OOF window never ships an empty/garbage IANA name to Graph.
        tz_name = _oof_zone_name(cfg.default_tz) if scheduled else cfg.default_tz
        # Exchange stores/renders the OOF body as HTML - keep the authored line
        # breaks. An absent or blank --external-message falls back to the internal
        # body (same emptiness test as the internal guard above).
        internal_plain = _oof_plain(body_text)
        external_plain = (
            _oof_plain(external_message)
            if external_message and external_message.strip()
            else internal_plain
        )
        validate_outbound_text(
            external_plain,
            config=cfg,
            field_name="external auto-reply message",
        )
        authored = (internal_plain, external_plain)
        setting = AutomaticRepliesSetting(
            status=AutomaticRepliesStatus.Scheduled
            if scheduled
            else AutomaticRepliesStatus.AlwaysEnabled,
            internal_reply_message=_oof_html(internal_plain),
            external_reply_message=_oof_html(external_plain),
            external_audience=_OOF_AUDIENCE[external_audience or "all"],
            scheduled_start_date_time=_oof_dtz(start, tz_name) if start else None,
            scheduled_end_date_time=_oof_dtz(until, tz_name, end=True) if until else None,
        )
    client = create_graph_client(cfg)
    updated = await client.me.mailbox_settings.patch(
        MailboxSettings(automatic_replies_setting=setting)
    )
    applied = getattr(updated, "automatic_replies_setting", setting)
    result = _auto_reply_to_dict(applied)
    if authored is not None:
        # Echo the plain text the user authored, not the HTML just stored -
        # re-feeding a round-tripped body to --message would double-escape it.
        result["internal_message"], result["external_message"] = authored
    return {"auto_reply": result}


def _oof_dtz(day: date, tz_name: str, *, end: bool = False) -> DateTimeTimeZone:
    """A calendar date -> local midnight in ``tz_name``. ``end`` makes ``--until`` inclusive.

    An OOF window is expressed in whole days, so the ``--until`` day should be
    covered in full: the end boundary is local midnight of the *next* day.
    """
    boundary = day + timedelta(days=1) if end else day
    return DateTimeTimeZone(date_time=f"{boundary.isoformat()}T00:00:00", time_zone=tz_name)


def _oof_plain(text: str) -> str:
    """Authored OOF text, newline- and whitespace-normalized.

    This is what a write echoes back (``_oof_html`` starts from the same value),
    so ``read -> tweak -> re-set`` a body without it drifting.
    """
    return text.replace("\r\n", "\n").replace("\r", "\n").strip()


def _oof_html(text: str) -> str:
    """A plain-text automatic-reply message -> the HTML Exchange actually stores.

    Graph renders ``internal/externalReplyMessage`` as HTML, so a bare-``\\n``
    body arrives in Outlook as one run-on paragraph. Escape the text and turn
    newlines into ``<br>`` so the line breaks survive.

    The no-arg *read* path is deliberately not the inverse: an OOF set outside
    blumkin (Outlook stores a full HTML document) is returned verbatim rather
    than lossily un-HTML'd. A write echoes the authored plain text instead (see
    ``mail_auto_reply``), so only a foreign body ever reads back as markup.
    """
    return html_lib.escape(_oof_plain(text)).replace("\n", "<br>")


def _oof_zone_name(tz_name: str) -> str:
    """A valid IANA zone name, falling back to UTC for an empty/garbage ``default_tz``."""
    try:
        ZoneInfo(tz_name)
    except ZoneInfoNotFoundError, ValueError:
        return "UTC"
    return tz_name


def _read_body_arg(message: str | None, message_file: str | None) -> str | None:
    if message is not None and message_file is not None:
        raise ValueError("pass only one of --message or --message-file")
    if message_file is not None:
        try:
            return Path(message_file).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise ValueError(f"cannot read --message-file {message_file}: {exc}") from exc
    return message


def _auto_reply_to_dict(setting: Any) -> dict[str, Any]:
    status = _enum_value_or_none(getattr(setting, "status", None))
    audience = getattr(setting, "external_audience", None)
    return {
        "enabled": status not in (None, "disabled"),
        "scope": status,
        "start": _dtz_iso(getattr(setting, "scheduled_start_date_time", None)),
        "end": _dtz_iso(getattr(setting, "scheduled_end_date_time", None)),
        "internal_message": getattr(setting, "internal_reply_message", None),
        "external_message": getattr(setting, "external_reply_message", None),
        "external_audience": _OOF_AUDIENCE_BACK.get(audience) if audience is not None else None,
    }


def _enum_value_or_none(member: Any) -> str | None:
    if member is None:
        return None
    return str(getattr(member, "value", member))


def _dtz_iso(dtz: Any) -> str | None:
    raw = getattr(dtz, "date_time", None)
    if not raw:
        return None
    tz = getattr(dtz, "time_zone", None)
    return f"{raw} {tz}" if tz else str(raw)


async def mail_cancel_send(
    *,
    message_id: str,
    config: BlumkinConfig | None = None,
) -> dict[str, Any]:
    """Delete a just-sent message from Outbox before its deferred-delivery hold
    elapses (issue #365) - a real undo, unlike Outlook's native message recall,
    which is unreliable once the recipient has opened the message.

    Scoped to the Outbox folder specifically (not a bare by-id delete anywhere
    in the mailbox): once the hold window passes, Exchange delivers the
    message and moves it out of Outbox, so this must 404 rather than silently
    deleting the now-delivered copy from Sent Items and reporting a false
    "cancelled".
    """
    mid = message_id.strip()
    if not mid:
        raise ValueError("--id is required")
    cfg = config or load_config()
    client = create_graph_client(cfg)
    outbox_messages = client.me.mail_folders.by_mail_folder_id("outbox").messages
    try:
        await outbox_messages.by_message_id(mid).delete()
    except ODataError as exc:
        if not is_id_lookup_failure(exc):
            raise
        raise MailMessageNotFoundError(f"message not found: {mid}", hint=_CANCEL_SEND_HINT) from exc
    return {"cancelled": mid}


async def mail_delete(
    *,
    message_ids: Sequence[str],
    config: BlumkinConfig | None = None,
) -> dict[str, Any]:
    """Move one or more messages to Deleted Items (recoverable)."""
    ids = _clean_message_ids(message_ids)
    cfg = config or load_config()
    client = create_graph_client(cfg)
    return await _mail_triage_batch(
        ids, lambda mid: client.me.messages.by_message_id(mid).delete(), key="deleted"
    )


async def mail_mark(
    *,
    message_ids: Sequence[str],
    read: bool | None = None,
    flagged: bool | None = None,
    importance: str | None = None,
    config: BlumkinConfig | None = None,
) -> dict[str, Any]:
    """Set read/unread, the follow-up flag, and/or importance on one or more messages."""
    ids = _clean_message_ids(message_ids)
    if read is None and flagged is None and importance is None:
        raise ValueError("pass at least one of --read/--unread, --flag/--unflag, --importance")
    imp = None if importance is None else _validate_importance(importance)
    cfg = config or load_config()
    client = create_graph_client(cfg)
    patch = Message()
    if read is not None:
        patch.is_read = read
    if flagged is not None:
        patch.flag = FollowupFlag(flag_status=_FLAG_STATUS[flagged])
    if imp is not None:
        patch.importance = _IMPORTANCE[imp]

    async def _apply(mid: str) -> None:
        await client.me.messages.by_message_id(mid).patch(patch)

    return await _mail_triage_batch(ids, _apply, key="marked")


async def mail_move(
    *,
    message_ids: Sequence[str],
    to: str,
    config: BlumkinConfig | None = None,
) -> dict[str, Any]:
    """Move one or more messages to a folder (well-known name or folder id)."""
    ids = _clean_message_ids(message_ids)
    label = to.strip()
    if not label:
        raise ValueError("--to is required")
    cfg = config or load_config()
    client = create_graph_client(cfg)
    destination = _well_known_folder(label)
    if destination is None:
        # Not a well-known name: match a real folder by display name / path (like
        # `mail list --folder`), so `--to "Receipts"` resolves to its id instead of
        # being sent verbatim as a destinationId Graph would 400. An unmatched
        # token is assumed to be a folder id and passed through for Graph to judge.
        target, well_known, _ = await _resolve_folder_fallback(client, label)
        destination = target or well_known or label
    body = MovePostRequestBody(destination_id=destination)

    async def _apply(mid: str) -> None:
        moved = await client.me.messages.by_message_id(mid).move.post(body)
        if moved is None:
            raise MailMessageNotFoundError(f"message not found: {mid}")

    result = await _mail_triage_batch(ids, _apply, key="moved")
    result["to"] = destination
    return result


async def mail_delete_draft(
    *,
    draft_id: str,
    config: BlumkinConfig | None = None,
) -> dict[str, Any]:
    if not draft_id.strip():
        raise ValueError("--id is required")
    cfg = config or load_config()
    client = create_graph_client(cfg)
    mid = draft_id.strip()
    existing = await client.me.messages.by_message_id(mid).get()
    if existing is None or not existing.id:
        raise MailDraftNotFoundError(f"message not found: {mid}")
    if not existing.is_draft:
        raise MailDraftNotFoundError(f"message is not a draft: {mid}")
    await client.me.messages.by_message_id(mid).delete()
    return {"deleted": mid}


async def mail_draft(
    *,
    to: str | Sequence[str],
    subject: str,
    attach: Sequence[str] = (),
    bcc: str | Sequence[str] = (),
    body: str | None = None,
    body_file: str | None = None,
    body_type: str | None = None,
    cc: str | Sequence[str] = (),
    config: BlumkinConfig | None = None,
    new_thread: bool = False,
    no_signature: bool = False,
) -> dict[str, Any]:
    to_addrs = _parse_addresses(to, flag="--to", required=True)
    if to_addrs is None:
        raise ValueError("--to is required")
    cc_addrs = _parse_addresses(cc, flag="--cc", required=False) or []
    bcc_addrs = _parse_addresses(bcc, flag="--bcc", required=False) or []
    subject_clean = _plain_subject(subject)
    if not subject_clean:
        raise ValueError("--subject is required")
    cfg = config or load_config()
    validate_outbound_text(subject_clean, config=cfg, field_name="mail subject")
    thread_notes = await guard_new_draft(
        subject_clean,
        [*to_addrs, *cc_addrs, *bcc_addrs],
        config=cfg,
        new_thread=new_thread,
        search=lambda query: thread_candidates(query=query, config=cfg),
    )
    # Read the files before touching Graph: a bad path should not leave a half-built draft.
    pending = [_read_attachment(path) for path in attach]
    content, body_type_label, graph_body_type = resolve_mail_body(
        body=body, body_file=body_file, body_type=body_type, config=cfg
    )
    content = append_mail_signature(
        content, body_type=body_type_label, config=cfg, no_signature=no_signature
    )
    client = create_graph_client(cfg)
    message = Message(
        bcc_recipients=_recipient_models(bcc_addrs) or None,
        body=_compose_item_body(graph_body_type, content),
        cc_recipients=_recipient_models(cc_addrs) or None,
        subject=subject_clean,
        to_recipients=_recipient_models(to_addrs),
    )
    created = await client.me.messages.post(message)
    if created is None or not created.id:
        raise RuntimeError("Graph returned no draft message")
    try:
        attachments, _created = await _upload_attachments(client, created.id, pending)
    except Exception:
        # A half-attached draft is worse than no draft: delete it so a retry is a no-op.
        try:
            await client.me.messages.by_message_id(created.id).delete()
        except Exception:
            pass
        raise
    return {
        "draft": {
            "attachments": attachments,
            "bcc": _join_addresses(bcc_addrs) or None,
            "body_type": body_type_label,
            "cc": _join_addresses(cc_addrs) or None,
            "id": created.id,
            "subject": created.subject,
            "to": _join_addresses(to_addrs),
            **thread_notes,
        },
        **_warnings_field(
            mail_body_warnings(body=body, body_file=body_file, body_type=body_type, config=cfg)
        ),
    }


async def mail_folders(*, config: BlumkinConfig | None = None) -> dict[str, Any]:
    """List mail folders (including nested ones) so custom folders are addressable.

    ``total`` / ``unread`` come from Graph's ``totalItemCount`` / ``unreadItemCount``,
    which can lag the real mailbox (drafts especially). Treat them as hints; prove
    existence with ``mail list`` / ``mail get``, not a zero count.
    """
    cfg = config or load_config()
    client = create_graph_client(cfg)
    folders: list[dict[str, Any]] = []
    truncated = await _collect_mail_folders(
        client, client.me.mail_folders, folders=folders, prefix="", depth=0
    )
    return {
        "counts_may_lag": True,
        "folders": folders,
        "limits": {"max_depth": _MAX_FOLDER_DEPTH, "max_folders": _MAX_FOLDERS},
        "truncated": truncated,
    }


async def mail_forward(
    *,
    message_id: str,
    to: str,
    body: str | None = None,
    body_file: str | None = None,
    body_type: str | None = None,
    bcc: str | Sequence[str] | None = None,
    cc: str | Sequence[str] | None = None,
    config: BlumkinConfig | None = None,
    no_signature: bool = False,
) -> dict[str, Any]:
    """Create a forward draft, letting Graph carry over the original and its attachments."""
    mid = message_id.strip()
    if not mid:
        raise ValueError("--id is required")
    if not to.strip():
        raise ValueError("--to is required")
    cc_addrs = _parse_addresses(cc, flag="--cc", required=False)
    bcc_addrs = _parse_addresses(bcc, flag="--bcc", required=False)
    cfg = config or load_config()
    comment, markup = _resolve_comment(
        body=body,
        body_file=body_file,
        body_type=body_type,
        config=cfg,
        no_signature=no_signature,
    )
    client = create_graph_client(cfg)
    request = CreateForwardPostRequestBody(
        comment=comment,
        to_recipients=[Recipient(email_address=EmailAddress(address=to.strip()))],
    )
    created = await _create_draft_from(
        client.me.messages.by_message_id(mid).create_forward, request, message_id=mid
    )
    created = await _patch_compose_recipients(client, created, cc=cc_addrs, bcc=bcc_addrs)
    if markup:
        created = await _put_markup_above_quote(client, created, markup)
    return {"draft": _draft_summary(created, source=mid, kind="forward")}


def _is_query_shape_rejection(exc: ODataError) -> bool:
    """True only for a plain 400 - the signal some tenants send back for a `$select`/
    `$expand` shape they reject (e.g. `meetingMessageType` or a cast/expand naming
    a subtype property on the base `Message` type).

    Anything else - 401/403/429/5xx - is a real failure that a blind retry would only
    duplicate (doubling request count and wall-clock right when Graph may be signalling
    back-off), so callers let it propagate rather than mask it behind a second,
    unrelated attempt.
    """
    return getattr(exc, "response_status_code", None) == 400


async def mail_get(
    *,
    message_id: str,
    body_type: str = "text",
    config: BlumkinConfig | None = None,
) -> dict[str, Any]:
    """Read one message in full — participants, timestamps, attachments, and body."""
    if not message_id.strip():
        raise ValueError("--id is required")
    wanted = _parse_body_type(body_type)
    cfg = config or load_config()
    client = create_graph_client(cfg)
    mid = message_id.strip()
    query = MessageItemRequestBuilder.MessageItemRequestBuilderGetQueryParameters(
        select=[
            "body",
            "bodyPreview",
            "ccRecipients",
            "conversationId",
            "createdDateTime",
            "from",
            "hasAttachments",
            "id",
            "internetMessageHeaders",
            "internetMessageId",
            "isDraft",
            "isRead",
            "meetingMessageType",
            "receivedDateTime",
            "sentDateTime",
            "subject",
            "toRecipients",
            "webLink",
        ],
        # Populates `.event` when this is a meeting-request message, so
        # `linked_event_id`/`organizer_email`/`start`/`end` can be read straight
        # off the calendar event without a second lookup. Harmless (empty) for
        # plain messages.
        expand=["Microsoft.Graph.EventMessage/Event($select=id,organizer,start,end)"],
    )
    # Graph converts the body for us when asked, which beats stripping tags locally.
    headers = {"Prefer": f'outlook.body-content-type="{wanted}"'}
    try:
        msg = await client.me.messages.by_message_id(mid).get(
            request_config(query, headers=headers)
        )
    except ODataError as exc:
        if is_id_lookup_failure(exc):
            raise MailMessageNotFoundError(
                f"message not found: {mid}", hint=_MESSAGE_ID_HINT
            ) from exc
        if not _is_query_shape_rejection(exc):
            raise
        # Drop both the subtype cast/expand *and* the bare `meetingMessageType` select
        # (it belongs to `EventMessage`, not the base `Message` type queried here) -
        # a tenant could reject either shape, and leaving the field in `$select` would
        # make this retry fail for the same reason as the first attempt (issue #290).
        query.expand = None
        query.select = [f for f in (query.select or []) if f != _MEETING_MESSAGE_TYPE_FIELD]
        try:
            msg = await client.me.messages.by_message_id(mid).get(
                request_config(query, headers=headers)
            )
        except ODataError as retry_exc:
            if is_id_lookup_failure(retry_exc):
                raise MailMessageNotFoundError(
                    f"message not found: {mid}", hint=_MESSAGE_ID_HINT
                ) from retry_exc
            raise
    if msg is None or not msg.id:
        raise MailMessageNotFoundError(f"message not found: {mid}", hint=_MESSAGE_ID_HINT)
    detail = _message_detail(msg, wanted=wanted)
    if detail["has_attachments"]:
        detail["attachments"] = await _collect_attachments(client, mid)
    return {"message": detail}


async def mail_inbox(
    *,
    top: int = 10,
    has_attachments: bool = False,
    importance: str | None = None,
    search: str | None = None,
    sender: str | None = None,
    since: datetime | None = None,
    subject: str | None = None,
    unread: bool = False,
    until: datetime | None = None,
    config: BlumkinConfig | None = None,
) -> dict[str, Any]:
    payload = await mail_list(
        top=top,
        folder="inbox",
        has_attachments=has_attachments,
        importance=importance,
        search=search,
        sender=sender,
        since=since,
        subject=subject,
        unread=unread,
        until=until,
        config=config,
    )
    return {
        "filters": payload["filters"],
        "items": payload["items"],
        "orderby": payload["orderby"],
        "top": payload["top"],
    }


async def mail_list(
    *,
    top: int = 10,
    folder: str | None = None,
    has_attachments: bool = False,
    importance: str | None = None,
    orderby: str | None = None,
    search: str | None = None,
    sender: str | None = None,
    since: datetime | None = None,
    subject: str | None = None,
    unread: bool = False,
    until: datetime | None = None,
    config: BlumkinConfig | None = None,
) -> dict[str, Any]:
    """List messages from a well-known folder, a folder id, or the whole mailbox."""
    if top < 1:
        raise ValueError("--top must be >= 1")
    label = None if folder is None else folder.strip()
    if folder is not None and not label:
        raise ValueError("--folder cannot be empty")
    requested_sort = None if orderby is None else _validate_orderby(orderby)
    importance = None if importance is None else _validate_importance(importance)
    term = _validate_search(
        search,
        has_attachments=has_attachments,
        importance=importance,
        orderby=requested_sort,
        sender=sender,
        since=since,
        subject=subject,
        unread=unread,
        until=until,
    )
    if since is not None and until is not None and until <= since:
        raise ValueError("--until must be after --since")
    cfg = config or load_config()
    client = create_graph_client(cfg)
    well_known = None if label is None else _well_known_folder(label)
    target = well_known or label
    sort = requested_sort or _default_orderby(well_known)

    async def _fetch(
        folder_target: str | None, sort_label: str
    ) -> tuple[list[Any], int | None, bool | None]:
        # Graph rejects $search alongside $filter or $orderBy, so a search is a
        # relevance-ranked query on its own rather than one more clause.
        if term is not None:
            page = await _get_messages(
                client, folder_target, top=top, sort=None, criteria=None, search=term
            )
            found = [] if page is None else (page.value or [])
            # We asked for `top` and got one page. That is not a scan of the match set,
            # so leave scanned/complete null — a consumer must not read
            # `complete: true, scanned: 3` as "an exhaustive search found three".
            return list(found), None, None
        criteria = _build_filter(
            field=_ORDERBY_FIELDS[sort_label],
            has_attachments=has_attachments,
            importance=importance,
            since=since,
            unread=unread,
            until=until,
        )
        return await _scan_messages(
            client,
            folder_target,
            top=top,
            sort=sort_label,
            criteria=criteria,
            sender=sender,
            subject=subject,
        )

    try:
        items, scanned, complete = await _fetch(target, sort)
    except ODataError as exc:
        # An exact well-known name cannot be a stale id, so only fall back for
        # free-form labels: a real folder of that display name wins over the alias.
        if label is None or well_known is not None or not is_id_lookup_failure(exc):
            raise
        target, well_known, truncated = await _resolve_folder_fallback(client, label)
        if target is None:
            raise MailFolderNotFoundError(
                _folder_not_found_message(label, truncated=truncated),
                hint=_folder_not_found_hint(truncated=bool(truncated)),
            ) from exc
        sort = requested_sort or _default_orderby(well_known)
        items, scanned, complete = await _fetch(target, sort)
    matched_locally = term is None and bool(sender or subject)
    return {
        "filters": {
            "complete": complete,
            "from": sender,
            "has_attachments": has_attachments,
            "importance": importance,
            "matched_locally": matched_locally,
            "scanned": scanned,
            "search": term,
            "since": _odata_datetime(since),
            "subject": subject,
            "unread": unread,
            "until": _odata_datetime(until),
        },
        "folder": target,
        "items": [_message_to_dict(msg) for msg in items],
        "orderby": None if term else sort,
        "outbound": well_known in _OUTBOUND_FOLDERS,
        "top": top,
    }


async def mail_new(
    *,
    state: str | None,
    since: datetime,
    top: int = 50,
    config: BlumkinConfig | None = None,
) -> dict[str, Any]:
    """Inbox messages that arrived since `state`, and the state to use next (Graph delta).

    With no `state` this takes a fresh delta token and returns the messages received since
    `since` (the delta query is filtered, so it never walks the whole mailbox). With a saved
    `state` (the delta link of the last read) it returns only what changed since. Only created
    messages are requested and entries Graph marks removed are skipped. A link that is not a
    Graph delta URL, an expired delta state or a page chain with no end link raises
    `MailSyncResetError`: the caller then rescans and takes a fresh token. A burst longer than the
    page cap returns the messages read so far with the next-page link as the state.
    """
    if state is not None and not _is_graph_delta_url(state):
        raise MailSyncResetError("Expected a Graph delta link as the saved sync state, got another")
    cfg = config or load_config()
    client = create_graph_client(cfg)
    delta = client.me.mail_folders.by_mail_folder_id("inbox").messages.delta
    try:
        if state is None:
            query = DeltaRequestBuilder.DeltaRequestBuilderGetQueryParameters(
                change_type="created",
                filter=f"receivedDateTime ge {_odata_datetime(since)}",
                orderby=["receivedDateTime desc"],
                select=list(_DELTA_SELECT),
            )
            # The page size goes in the Prefer header: it is ignored when unsupported, while an
            # unsupported query option would fail the whole call.
            page = await delta.get(
                request_config(
                    query, headers={"Prefer": f"odata.maxpagesize={max(top, _DELTA_PAGE_SIZE)}"}
                )
            )
        else:
            page = await delta.with_url(state).get()
        items: list[dict[str, Any]] = []
        for number in range(1, _DELTA_MAX_PAGES + 1):
            if page is None:
                break
            for msg in page.value or []:
                if "@removed" in (getattr(msg, "additional_data", None) or {}):
                    continue
                items.append(_message_to_dict(msg))
            if page.odata_delta_link:
                return {"items": items, "state": page.odata_delta_link}
            next_link = page.odata_next_link
            if not next_link or not _is_graph_delta_url(next_link):
                break
            if number == _DELTA_MAX_PAGES:
                # A very long burst: hand back what was read and resume from this page next
                # poll, instead of dropping the rest.
                return {"items": items, "state": next_link}
            page = await delta.with_url(next_link).get()
    except ODataError as exc:
        if _is_sync_reset(exc):
            raise MailSyncResetError("Graph no longer has the saved delta state") from exc
        raise
    raise MailSyncResetError("Expected Graph to end the delta read with a delta link, got none")


async def mail_reply(
    *,
    message_id: str,
    body: str | None = None,
    body_file: str | None = None,
    body_type: str | None = None,
    bcc: str | Sequence[str] | None = None,
    cc: str | Sequence[str] | None = None,
    reply_all: bool = False,
    config: BlumkinConfig | None = None,
    no_signature: bool = False,
) -> dict[str, Any]:
    """Create a reply draft through Graph so it threads with the original.

    Composing a fresh draft with "RE:" prepended looks the same in the sender's outbox
    but is not a reply: it carries no conversation, and Exchange has nothing from which
    to write In-Reply-To and References on send, so it opens a new thread in the
    recipient's client. Graph's createReply puts the draft in the original conversation
    and inherits the recipients and subject.

    Optional ``--cc`` / ``--bcc`` are merged into Graph-inherited recipients (add, not
    replace). Use ``mail update-draft`` when a list must be replaced wholesale.
    """
    mid = message_id.strip()
    if not mid:
        raise ValueError("--id is required")
    cc_addrs = _parse_addresses(cc, flag="--cc", required=False)
    bcc_addrs = _parse_addresses(bcc, flag="--bcc", required=False)
    cfg = config or load_config()
    comment, markup = _resolve_comment(
        body=body,
        body_file=body_file,
        body_type=body_type,
        config=cfg,
        no_signature=no_signature,
    )
    client = create_graph_client(cfg)
    item = client.me.messages.by_message_id(mid)
    if reply_all:
        created = await _create_draft_from(
            item.create_reply_all, CreateReplyAllPostRequestBody(comment=comment), message_id=mid
        )
    else:
        created = await _create_draft_from(
            item.create_reply, CreateReplyPostRequestBody(comment=comment), message_id=mid
        )
    created = await _patch_compose_recipients(client, created, cc=cc_addrs, bcc=bcc_addrs)
    if markup:
        created = await _put_markup_above_quote(client, created, markup)
    kind = "reply-all" if reply_all else "reply"
    return {"draft": _draft_summary(created, source=mid, kind=kind)}


async def mail_search(
    *,
    query: str,
    top: int = 25,
    since: datetime | None = None,
    until: datetime | None = None,
    config: BlumkinConfig | None = None,
) -> dict[str, Any]:
    """Search the whole mailbox (every folder) with Graph ``$search``.

    ``$search`` cannot be combined with ``$filter`` / ``$orderby``, so results are
    relevance-ranked and ``--since`` / ``--until`` are applied locally. When a
    date filter is set the search over-fetches a bounded relevance window before
    filtering, and ``complete`` is ``null`` because a match outside that window
    cannot be ruled out.
    """
    q = query.strip()
    if not q:
        raise ValueError("--query is required")
    if '"' in q:
        # Graph wraps this as $search="<q>" with no escape for an inner quote
        # (same limit _validate_search enforces for `mail list --search`).
        raise ValueError("--query cannot contain a double quote")
    if top < 1:
        raise ValueError("--top must be >= 1")
    if since is not None and until is not None and until <= since:
        raise ValueError("--until must be after --since")
    cfg = config or load_config()
    client = create_graph_client(cfg)
    dated = since is not None or until is not None
    fetch_top = min(max(top * 3, 60), 250) if dated else top
    page = await _get_messages(client, None, top=fetch_top, sort=None, criteria=None, search=q)
    found = [] if page is None else (page.value or [])
    folder_names: dict[str, str] = {}
    items: list[dict[str, Any]] = []
    for msg in found:
        # $search matches Drafts / outbox copies too, and those have a null
        # receivedDateTime. Fall back to sent, then created; if a bound is set and
        # the message has no timestamp at all, it cannot be placed in the window
        # so drop it rather than let it pass both bounds.
        stamp = (
            getattr(msg, "received_date_time", None)
            or getattr(msg, "sent_date_time", None)
            or getattr(msg, "created_date_time", None)
        )
        if dated and stamp is None:
            continue
        if since is not None and stamp is not None and stamp < since:
            continue
        if until is not None and stamp is not None and stamp >= until:
            continue
        item = _message_to_dict(msg)
        fid = item.get("parent_folder_id")
        if fid and fid not in folder_names:
            folder_names[fid] = await _folder_display_name(client, str(fid)) or str(fid)
        item["folder"] = folder_names.get(fid) if fid else None
        items.append(item)
        if len(items) >= top:
            break
    return {
        "query": q,
        "items": items,
        "count": len(items),
        "complete": None if dated else len(found) < fetch_top,
        "since": _odata_datetime(since),
        "until": _odata_datetime(until),
    }


#: Well-known folders whose messages never make a draft look like a reply: a deleted, draft or
#: junk copy is not a conversation the author is answering. Resolved to ids, never matched by
#: display name, which is localized.
_THREAD_CHECK_SKIP_FOLDERS = ("deleteditems", "drafts", "junkemail")


async def _thread_check_skip_ids(client: Any) -> set[str]:
    """Ids of the folders the thread check ignores. A failed read propagates, so the caller's
    fail-open handler reports it instead of silently matching deleted mail."""
    ids: set[str] = set()
    for name in _THREAD_CHECK_SKIP_FOLDERS:
        folder = await client.me.mail_folders.by_mail_folder_id(name).get(
            request_config(
                MailFoldersRequestBuilder.MailFoldersRequestBuilderGetQueryParameters(select=["id"])
            )
        )
        folder_id = getattr(folder, "id", None)
        if folder_id:
            ids.add(str(folder_id))
    return ids


async def _has_reply_headers(client: Any, message_id: str) -> bool:
    """True when the draft carries ``In-Reply-To`` / ``References`` (a real reply or forward).

    Best effort: a failed read answers ``False`` and the subject marker alone decides.
    """
    query = MessageItemRequestBuilder.MessageItemRequestBuilderGetQueryParameters(
        select=["internetMessageHeaders"]
    )
    try:
        msg = await client.me.messages.by_message_id(message_id).get(request_config(query))
    except Exception:  # noqa: BLE001 - the subject marker still applies
        return False
    names = {entry["name"].lower() for entry in _internet_message_headers(msg)}
    return bool(names & {"in-reply-to", "references"})


async def thread_candidates(*, query: str, config: BlumkinConfig) -> list[dict[str, Any]]:
    """Messages that could be the one a fresh draft is answering (issue #866).

    Read-only: one page of ``LOOKUP_FETCH`` subject matches, of which the first ``LOOKUP_TOP``
    eligible ones are kept (drafts and junk are dropped after the read, so the page is wider
    than the list). Every sender and recipient (To, Cc and Bcc) of a
    message other than the author counts as a participant; drafts and messages in Drafts,
    Deleted Items and Junk Email are skipped (by folder id, so a localized mailbox works).
    """
    client = create_graph_client(config)
    params = MessagesRequestBuilder.MessagesRequestBuilderGetQueryParameters(
        top=LOOKUP_FETCH,
        search=f'"subject:({query})"',
        select=[
            "id",
            "subject",
            "from",
            "toRecipients",
            "ccRecipients",
            "bccRecipients",
            "isDraft",
            "parentFolderId",
        ],
    )
    page = await client.me.messages.get(request_config(params))
    found = [] if page is None else (page.value or [])
    skip_ids = await _thread_check_skip_ids(client) if found else set()
    # The author is on every message they sent or received, so counting their own address would
    # make a draft that copies them match any mail with the same subject.
    me = await client.me.get() if found else None
    own = {
        str(address).lower()
        for address in (getattr(me, "mail", None), getattr(me, "user_principal_name", None))
        if address
    }
    candidates: list[dict[str, Any]] = []
    for msg in found:
        if getattr(msg, "is_draft", False):
            continue
        if str(getattr(msg, "parent_folder_id", "") or "") in skip_ids:
            continue
        people = [
            getattr(getattr(entry, "email_address", None), "address", None)
            for entry in [getattr(msg, "from_", None)]
            + list(getattr(msg, "to_recipients", None) or [])
            + list(getattr(msg, "cc_recipients", None) or [])
            + list(getattr(msg, "bcc_recipients", None) or [])
        ]
        if len(candidates) >= LOOKUP_TOP:
            break
        candidates.append(
            {
                "id": msg.id,
                "subject": msg.subject,
                "participants": [
                    str(address)
                    for address in people
                    if address and str(address).lower() not in own
                ],
            }
        )
    return candidates


async def mail_send_draft(
    *,
    draft_id: str,
    config: BlumkinConfig | None = None,
) -> dict[str, Any]:
    if not draft_id.strip():
        raise ValueError("--id is required")
    mid = draft_id.strip()
    cfg = config or load_config()
    client = create_graph_client(cfg)  # before the claim, so a sign-in failure claims nothing
    # A second send of one draft is refused while the first is in flight, or after an outcome
    # nobody saw (issue #877). A draft with no record here (made elsewhere) cannot be claimed.
    lease = lease_seconds(cfg, _SEND_CLAIM_SECONDS)
    claimed = claim_for_emit(cfg, mid, ttl_seconds=lease)
    started = time.monotonic()
    try:
        # Preparation and the send share one budget inside the claim, so it cannot lapse
        # while either is in flight.
        held_until = await asyncio.wait_for(
            _defer_delivery(client, mid, cfg), timeout=max(1.0, (lease - 60) / 2)
        )
    except BaseException:
        if claimed:
            release_claim(cfg, mid)  # preparing the send failed; nothing was sent
        raise
    try:
        # One attempt: the client's retry on 429/503/504 would re-send after a first attempt that
        # may have gone out, and a final 4xx would then look like "nothing was sent".
        await asyncio.wait_for(
            client.me.messages.by_message_id(mid).send.post(request_configuration=single_attempt()),
            timeout=max(1.0, lease - 60 - (time.monotonic() - started)),
        )
    except BaseException as err:
        if claimed and provably_unsent(err):
            release_claim(cfg, mid)
        raise
    return {"sent": mid, "held_until": held_until}


async def _defer_delivery(client: Any, message_id: str, config: BlumkinConfig) -> str | None:
    """Best-effort: hold ``message_id`` in Outbox until at least
    ``preferences.confirm_cooldown_seconds`` from now, so ``mail.cancel-send``
    has a real window to undo the send (issue #365) instead of relying on
    Outlook's unreliable native recall.

    A cooldown of ``0`` (``i_understand_the_risk``) skips the hold entirely -
    the operator explicitly opted out of the safety net. A PATCH failure (e.g.
    a mailbox/tenant that rejects this extended property) must not block an
    already-confirmed send; it just means there is nothing for
    ``mail.cancel-send`` to undo, which the ``None`` return communicates.
    """
    seconds = config.preferences.confirm_cooldown_seconds
    if seconds <= 0:
        return None
    hold_until = (datetime.now(UTC) + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        await client.me.messages.by_message_id(message_id).patch(
            Message(
                single_value_extended_properties=[
                    SingleValueLegacyExtendedProperty(
                        id=_DEFERRED_DELIVERY_PROPERTY_ID, value=hold_until
                    )
                ]
            )
        )
    except ODataError:
        return None
    return hold_until


async def mail_thread(
    *,
    message_id: str,
    full: bool = False,
    body_type: str = "text",
    config: BlumkinConfig | None = None,
) -> dict[str, Any]:
    """List every message in the conversation the given message belongs to, oldest first."""
    mid = message_id.strip()
    if not mid:
        raise ValueError("--id is required")
    wanted = _parse_body_type(body_type)
    cfg = config or load_config()
    client = create_graph_client(cfg)
    query = MessageItemRequestBuilder.MessageItemRequestBuilderGetQueryParameters(
        select=["conversationId"]
    )
    try:
        anchor = await client.me.messages.by_message_id(mid).get(request_config(query))
    except ODataError as exc:
        if not is_id_lookup_failure(exc):
            raise
        raise MailMessageNotFoundError(f"message not found: {mid}", hint=_MESSAGE_ID_HINT) from exc
    conversation_id = None if anchor is None else getattr(anchor, "conversation_id", None)
    if not conversation_id:
        raise MailMessageNotFoundError(f"message not found: {mid}", hint=_MESSAGE_ID_HINT)
    escaped = str(conversation_id).replace("'", "''")
    list_query = MessagesRequestBuilder.MessagesRequestBuilderGetQueryParameters(
        top=100,
        # No `$orderby`: Graph rejects a `conversationId` filter combined with a sort as
        # "too complex" (400), so the thread is sorted here, oldest first.
        filter=f"conversationId eq '{escaped}'",
        select=list(_MESSAGE_LIST_SELECT_FIELDS),
    )
    try:
        page = await client.me.messages.get(request_config(list_query))
    except ODataError as exc:
        # Some tenants reject `meetingMessageType` in `$select` on the base `Message`
        # collection with a plain 400 - retry once without it (see `_get_messages`).
        if not _is_query_shape_rejection(exc):
            raise
        list_query.select = list(_MESSAGE_LIST_SELECT_FIELDS_WITHOUT_MEETING_TYPE)
        page = await client.me.messages.get(request_config(list_query))
    messages: list[Any] = []
    while page is not None:
        messages.extend(page.value or [])
        link = getattr(page, "odata_next_link", None)
        if not link or len(messages) >= _MAX_THREAD_MESSAGES:
            break
        page = await client.me.messages.with_url(str(link)).get()
    messages.sort(key=_thread_sort_key)
    items: list[dict[str, Any]] = []
    for msg in messages:
        item = _message_to_dict(msg)
        if full:
            detail = await mail_get(message_id=str(item["id"]), body_type=body_type, config=cfg)
            item["body"] = detail["message"].get("body")
            item["body_type"] = detail["message"].get("body_type", wanted)
            item["is_meeting_message"] = detail["message"].get("is_meeting_message")
            item["meeting_message_type"] = detail["message"].get("meeting_message_type")
            item["linked_event_id"] = detail["message"].get("linked_event_id")
            item["organizer_email"] = detail["message"].get("organizer_email")
            item["start"] = detail["message"].get("start")
            item["end"] = detail["message"].get("end")
        items.append(item)
    return {"conversation_id": conversation_id, "items": items, "count": len(items)}


async def mail_update_draft(
    *,
    draft_id: str,
    attach: Sequence[str] = (),
    bcc: str | Sequence[str] | None = None,
    subject: str | None = None,
    body: str | None = None,
    body_file: str | None = None,
    body_type: str | None = None,
    cc: str | Sequence[str] | None = None,
    keep_quoted: bool = False,
    new_thread: bool = False,
    no_signature: bool = False,
    to: str | Sequence[str] | None = None,
    config: BlumkinConfig | None = None,
) -> dict[str, Any]:
    """Patch a draft in place.

    Replacing the body reapplies ``[mail.signature]`` (use ``no_signature`` to opt
    out), so an edited reply keeps the same styled sign-off the drafting verbs
    add - dropping it silently was the old behaviour. ``keep_quoted`` re-appends
    the quoted original from the existing draft, so editing your half of a reply
    no longer means fetching the draft and re-splicing the thread by hand.
    """
    if not draft_id.strip():
        raise ValueError("--id is required")
    has_body = body is not None or body_file is not None
    to_addrs = _parse_addresses(to, flag="--to", required=False)
    cc_addrs = _parse_addresses(cc, flag="--cc", required=False)
    bcc_addrs = _parse_addresses(bcc, flag="--bcc", required=False)
    if (
        subject is None
        and not has_body
        and to_addrs is None
        and cc_addrs is None
        and bcc_addrs is None
        and not attach
    ):
        raise ValueError(
            "provide at least one of --subject, --body/--body-file, --to, --cc, --bcc, or --attach"
        )
    pending = [_read_attachment(path) for path in attach]
    content: str | None = None
    body_type_label: MailBodyType | None = None
    graph_body_type: BodyType | None = None
    cfg = config or load_config()
    subject_clean: str | None = None
    if subject is not None:
        subject_clean = _plain_subject(subject)
        if not subject_clean:
            raise ValueError("--subject must be non-empty when provided")
        validate_outbound_text(subject_clean, config=cfg, field_name="mail subject")
    if has_body:
        content, body_type_label, graph_body_type = resolve_mail_body(
            body=body, body_file=body_file, body_type=body_type, config=cfg
        )
        if not content.strip():
            raise ValueError("--body/--body-file must be non-empty when provided")
    if content is not None and body_type_label is not None:
        content = append_mail_signature(
            content, body_type=body_type_label, config=cfg, no_signature=no_signature
        )
    client = create_graph_client(cfg)
    mid = draft_id.strip()
    existing = await client.me.messages.by_message_id(mid).get()
    if existing is None or not existing.id:
        raise MailDraftNotFoundError(f"message not found: {mid}")
    if not existing.is_draft:
        raise MailDraftNotFoundError(f"message is not a draft: {mid}")
    if subject_clean is not None:
        check_subject_change(
            existing.subject,
            subject_clean,
            config=cfg,
            new_thread=new_thread,
            has_reply_headers=await _has_reply_headers(client, mid),
        )
    # Validate field changes before any upload so a usage error cannot leave new
    # attachments behind (a retry would then silently duplicate them).
    if content is not None and keep_quoted:
        existing_body = getattr(getattr(existing, "body", None), "content", None)
        _, quoted = split_quoted_original(str(existing_body or ""))
        if quoted:
            # The quoted tail is markup, so the joined body has to be HTML: sending
            # it as text would render the original thread as literal angle brackets.
            head = content
            if body_type_label != "html":
                head = html_lib.escape(head).replace("\n", "<br>")
                body_type_label = "html"
                graph_body_type = BodyType.Html
            content = f"{head}{quoted}"
    patch = Message()
    if subject is not None:
        assert subject_clean is not None
        patch.subject = subject_clean
    if content is not None and graph_body_type is not None:
        patch.body = _compose_item_body(graph_body_type, content)
    if to_addrs is not None:
        patch.to_recipients = _recipient_models(to_addrs)
    if cc_addrs is not None:
        patch.cc_recipients = _recipient_models(cc_addrs)
    if bcc_addrs is not None:
        patch.bcc_recipients = _recipient_models(bcc_addrs)
    # Upload before PATCH so a failed --attach batch cannot leave subject/body/to changed
    # while the CLI exits with an error (mail draft deletes the whole draft instead).
    uploaded, created_this_call = await _upload_attachments(client, mid, pending)
    recipients_patched = to_addrs is not None or cc_addrs is not None or bcc_addrs is not None
    if subject is None and content is None and not recipients_patched:
        # --attach on its own: an empty PATCH would be a pointless round trip.
        updated = existing
    else:
        try:
            updated = await client.me.messages.by_message_id(mid).patch(patch)
            if updated is None:
                # Empty 2xx body — re-fetch so JSON/human output reflects post-PATCH state.
                updated = await client.me.messages.by_message_id(mid).get()
        except Exception:
            await _delete_uploaded_attachments(client, mid, created_this_call)
            raise
    if updated is None:
        await _delete_uploaded_attachments(client, mid, created_this_call)
        raise RuntimeError(f"Graph returned no message after update-draft: {mid}")
    body_out = body_type_label
    if body_out is None and updated.body and updated.body.content_type is not None:
        body_out = "html" if updated.body.content_type == BodyType.Html else "text"
    return {
        "draft": {
            "attachments": await _draft_attachments(client, mid, uploaded),
            "bcc": _recipient_field(bcc_addrs, getattr(updated, "bcc_recipients", None)),
            "body_type": body_out or "text",
            "cc": _recipient_field(cc_addrs, getattr(updated, "cc_recipients", None)),
            "id": updated.id or mid,
            "subject": updated.subject if updated.subject is not None else existing.subject,
            "to": _recipient_field(to_addrs, getattr(updated, "to_recipients", None)) or "",
        },
        **_warnings_field(
            mail_body_warnings(body=body, body_file=body_file, body_type=body_type, config=cfg)
            if has_body
            else []
        ),
    }


def split_quoted_original(body: str) -> tuple[str, str]:
    """Split a reply/forward body into (your text, the quoted original tail).

    Returns ``(body, "")`` when no quoted block is recognised, so a caller can
    always concatenate the two halves back together. Markers cover what the
    providers this CLI drives actually emit: Outlook's ``divRplyFwdMsg`` block
    (optionally preceded by its ``<hr>``), the ``blockquote`` a Gmail-style reply
    uses, and the plain-text ``-----Original Message-----`` separator.
    """
    if not body:
        return "", ""
    lowered = body.lower()
    cut = len(body)
    for marker in ('<div id="divrplyfwdmsg"', "<blockquote", "-----original message-----"):
        index = lowered.find(marker)
        if index != -1:
            cut = min(cut, index)
    if cut == len(body):
        return body, ""
    # Outlook puts an <hr> immediately above divRplyFwdMsg; keep it with the quote
    # so re-joining reproduces the original separator rather than doubling it.
    head = body[:cut]
    hr = head.lower().rfind("<hr")
    if hr != -1 and not head[hr:].lower().partition(">")[2].strip():
        cut = hr
    return body[:cut], body[cut:]


def render_mail_signature(signature: MailSignatureConfig, *, body_type: str) -> str:
    """Render ``[mail.signature]`` as HTML or plain text (empty when nothing to show)."""
    label = _parse_body_type(body_type)
    if label == "html" and signature.html_template:
        return signature.html_template.strip()
    name = signature.name.strip()
    title = signature.title.strip()
    affiliation = signature.affiliation.strip()
    if not name and not title and not affiliation:
        return ""
    if label == "text":
        lines = [part for part in (name, title, affiliation) if part]
        return "\n".join(lines)
    parts: list[str] = []
    if name:
        color = html_lib.escape(signature.name_color, quote=True)
        parts.append(f'<span style="color:{color};font-weight:bold">{html_lib.escape(name)}</span>')
    if title:
        color = html_lib.escape(signature.title_color, quote=True)
        parts.append(f'<span style="color:{color}">{html_lib.escape(title)}</span>')
    if affiliation:
        parts.append(html_lib.escape(affiliation))
    return "<br>".join(parts)


def resolve_mail_body(
    *,
    body: str | None = None,
    body_file: str | None = None,
    body_type: str | None = None,
    config: BlumkinConfig | None = None,
) -> tuple[str, MailBodyType, BodyType]:
    """Resolve --body / --body-file and --body-type into wire content + type.

    ``markdown`` (the default) is rendered to an HTML fragment here, so callers
    downstream only ever deal with ``html`` / ``text`` - a Markdown body reads as
    a formatted message in Gmail and Outlook instead of one collapsed line.
    ``body_type`` omitted (``None``) falls back to ``config.preferences.html_email``
    (plain markdown when ``config`` is also omitted, matching the historical
    default). When ``config`` sets a font preference, an HTML result is wrapped
    in it.
    """
    has_body = body is not None
    has_file = body_file is not None
    if has_body == has_file:
        raise ValueError("exactly one of --body or --body-file is required")
    compose = _parse_compose_body_type(
        body_type if body_type is not None else _default_compose_body_type(config)
    )
    content = _read_mail_body(body, body_file)
    if compose == "markdown":
        return _apply_font_preference(render_markdown_email(content), config), "html", BodyType.Html
    graph_type = BodyType.Html if compose == "html" else BodyType.Text
    if graph_type == BodyType.Html:
        content = _apply_font_preference(content, config)
    return content, compose, graph_type


def _warnings_field(warnings: list[str]) -> dict[str, list[str]]:
    """`{"warnings": [...]}` when there is advice, else nothing (the payload is as before)."""
    return {"warnings": warnings} if warnings else {}


def _read_mail_body(body: str | None, body_file: str | None) -> str:
    """The authored body text, from --body or --body-file (exactly one is set by the caller)."""
    if body_file is None:
        return str(body)
    path = Path(str(body_file))
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise MailBodyFileError(f"cannot read --body-file {path}: {exc}") from exc


def mail_body_warnings(
    *,
    body: str | None = None,
    body_file: str | None = None,
    body_type: str | None = None,
    config: BlumkinConfig | None = None,
) -> list[str]:
    """Advice about a mail body that will not read as the author meant (only a markdown body).

    An address typed as plain text is not a link; each is named with the link to write instead.
    This reads the same authored text and applies the same body-type default as
    `resolve_mail_body`, and never raises for a body it cannot read: that error belongs to the
    caller's own `resolve_mail_body`.
    """
    try:
        compose = _parse_compose_body_type(
            body_type if body_type is not None else _default_compose_body_type(config)
        )
        text = _read_mail_body(body, body_file)
    except MailBodyFileError, ValueError:
        return []
    return bare_email_warnings(text, compose == "markdown")


def wrap_in_effective_font(html_body: str, config: BlumkinConfig | None) -> str:
    """``html_body`` wrapped in the effective font (the preference, else the default)."""
    return _apply_font_preference(html_body, config)


def render_markdown_email(markdown: str) -> str:
    """Render an authored Markdown body to the HTML fragment that goes on the wire.

    ``hard_breaks=True``: a lone newline in a hand-typed body is a real line
    break, not a space - the old ``--body-type text`` default converted ``\\n``
    to ``<br>``, and dropping that on the markdown default would silently reflow
    multi-line notes.
    """
    return _render_email_html(_parse_doc_body(markdown, body_format="markdown", hard_breaks=True))


def render_plain_text_email(text: str, config: BlumkinConfig | None = None) -> str:
    """Render an authored ``--body-type text`` body to a ``multipart/alternative``
    HTML companion, so an HTML-capable client does not display it hard-wrapped.

    Blank-line-separated paragraphs are kept; a single newline inside one is
    folded to a space, undoing manual word-wrap - the wire ``text/plain`` part
    is untouched, this is only the fallback for clients that prefer HTML. No
    Markdown interpretation: unlike :func:`render_markdown_email`, ``**text**``
    stays literal, matching ``--body-type text``'s "send exactly what I typed"
    contract. With ``config`` the result is wrapped in the effective font, like every other
    composed HTML body.
    """
    return _apply_font_preference(
        _render_email_html(_parse_doc_body(text, body_format="text")), config
    )


def _compose_item_body(graph_body_type: BodyType, content: str) -> ItemBody:
    """Build the Graph body, forcing CRLF on a text body.

    Graph's text -> HTML conversion (what every client actually renders) treats
    CRLF as the line delimiter; a bare-LF body comes back with its line breaks
    collapsed. HTML bodies carry their breaks in the markup, so leave them alone.
    """
    if graph_body_type == BodyType.Text:
        content = content.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\r\n")
    return ItemBody(content_type=graph_body_type, content=content)


_FOLDER_PAGE_SIZE = 100
# Graph accepts an attachment inline on the attachments collection only up to 3 MB of
# request body; past that it wants an upload session, which this CLI does not implement.
# Base64 inflates by 4/3, and the JSON wrapper around contentBytes eats more, so keep
# the file itself well under the limit rather than sitting on the exact boundary.
_MAX_ATTACHMENT_BYTES = 2_000_000
# Guardrails for the recursive folder walk: mailboxes with deep or huge folder trees
# should return a useful listing rather than fan out into hundreds of Graph calls.
_MAX_FOLDERS = 500
_MAX_FOLDER_DEPTH = 6
# Cap on the local text scan, applied at page boundaries. Graph returns roughly 100
# messages per request, so this bounds a miss to a handful of round-trips: deep enough
# for the recent mail people ask about, shallow enough that a wrong guess does not hang
# for a minute. --search reaches the whole mailbox server-side when this is not enough.
_MAX_SCANNED = 500
_ORDERBY_FIELDS = {
    "created": "createdDateTime",
    "received": "receivedDateTime",
    "sent": "sentDateTime",
}
# Outbound folders have a null receivedDateTime, which collapses the default ordering.
# Drafts and Outbox have never been sent either, so they order by creation instead.
_FOLDER_DEFAULT_ORDERBY = {
    "drafts": "created",
    "outbox": "created",
    "sentitems": "sent",
}
_OUTBOUND_FOLDERS = frozenset(_FOLDER_DEFAULT_ORDERBY)
# Everyday spellings, applied only after a real folder of that name fails to match.
_MAIL_FOLDER_ALIASES = {
    "deleted": "deleteditems",
    "draft": "drafts",
    "junk": "junkemail",
    "sent": "sentitems",
    "spam": "junkemail",
    "trash": "deleteditems",
}
_SCAN_PAGE_SIZE = 100
_TAG_RE = re.compile(r"<[^>]+>")


def _html_to_text(raw: str) -> str:
    text = _TAG_RE.sub(" ", raw)
    text = html_lib.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def _attachment_is_skipped(attachment: Any) -> bool:
    if isinstance(attachment, FileAttachment):
        return False
    odata_type = (getattr(attachment, "odata_type", None) or "").casefold()
    if odata_type in {"", "#microsoft.graph.fileattachment"}:
        return False
    return True


def _attachment_to_dict(attachment: Any) -> dict[str, Any]:
    skipped = _attachment_is_skipped(attachment)
    payload: dict[str, Any] = {
        "attachment_type": attachment.odata_type,
        "content_type": attachment.content_type,
        "id": attachment.id,
        "is_inline": bool(attachment.is_inline),
        "name": attachment.name,
        "size": attachment.size,
        "skipped": skipped,
    }
    if skipped:
        payload["skip_reason"] = _skip_reason(attachment)
    return payload


def _build_filter(
    *,
    field: str,
    since: datetime | None,
    unread: bool,
    until: datetime | None,
    has_attachments: bool = False,
    importance: str | None = None,
) -> str | None:
    """Assemble the ``$filter`` clauses, or None when nothing was asked for.

    Only comparisons live here. Graph rejects a string function such as ``contains``
    alongside ``$orderby`` with ``InefficientFilter``, whether or not the query is
    scoped to a folder, so text matching happens in ``_scan_messages`` instead.

    Date bounds apply to ``field`` — the same property the listing is sorted by — so
    "mail from last week" means the same thing in Drafts, where receivedDateTime is
    null, as it does in the Inbox.
    """
    clauses: list[str] = []
    if unread:
        clauses.append("isRead eq false")
    if has_attachments:
        clauses.append("hasAttachments eq true")
    if importance is not None:
        # Enum comparison, so it composes with $orderby (unlike a string function).
        clauses.append(f"importance eq '{importance}'")
    if since is not None:
        clauses.append(f"{field} ge {_odata_datetime(since)}")
    if until is not None:
        # Half-open [since, until), matching `calendar view`'s date range.
        clauses.append(f"{field} lt {_odata_datetime(until)}")
    return " and ".join(clauses) or None


async def _collect_attachments(client: Any, message_id: str) -> list[dict[str, Any]]:
    query = AttachmentsRequestBuilder.AttachmentsRequestBuilderGetQueryParameters(
        select=["id", "name", "size", "contentType", "isInline"],
    )
    builder = client.me.messages.by_message_id(message_id).attachments
    page = await builder.get(request_config(query))
    raw: list[Any] = []
    while page is not None:
        raw.extend(page.value or [])
        link = getattr(page, "odata_next_link", None)
        if not link:
            break
        page = await builder.with_url(link).get()
    return [_attachment_to_dict(att) for att in raw]


async def _collect_mail_folders(
    client: Any,
    builder: Any,
    *,
    folders: list[dict[str, Any]],
    prefix: str,
    depth: int,
) -> bool:
    """Append folders under ``builder``; returns True when a cap cut the walk short."""
    if depth > _MAX_FOLDER_DEPTH or len(folders) >= _MAX_FOLDERS:
        return True
    truncated = False
    # Child folders are fetched through their own builder, whose query parameters are a
    # distinct (identically shaped) class; reusing the parent's would be a type mismatch.
    query_type = (
        MailFoldersRequestBuilder.MailFoldersRequestBuilderGetQueryParameters
        if depth == 0
        else ChildFoldersRequestBuilder.ChildFoldersRequestBuilderGetQueryParameters
    )
    query = query_type(
        top=_FOLDER_PAGE_SIZE,
        select=["childFolderCount", "displayName", "id", "totalItemCount", "unreadItemCount"],
    )
    page = await builder.get(request_config(query))
    while page is not None:
        for folder in page.value or []:
            if len(folders) >= _MAX_FOLDERS:
                return True
            name = str(getattr(folder, "display_name", None) or "")
            path = f"{prefix}/{name}" if prefix else name
            folder_id = getattr(folder, "id", None)
            child_count = getattr(folder, "child_folder_count", None) or 0
            folders.append(
                {
                    "child_count": int(child_count),
                    "id": folder_id,
                    "name": name,
                    "path": path,
                    "total": getattr(folder, "total_item_count", None),
                    "unread": getattr(folder, "unread_item_count", None),
                }
            )
            if child_count and folder_id:
                truncated |= await _collect_mail_folders(
                    client,
                    client.me.mail_folders.by_mail_folder_id(str(folder_id)).child_folders,
                    folders=folders,
                    prefix=path,
                    depth=depth + 1,
                )
        link = getattr(page, "odata_next_link", None)
        if not link:
            return truncated
        page = await builder.with_url(str(link)).get()
    return truncated


async def _folder_display_name(client: Any, folder_id: str) -> str | None:
    """Best-effort ``displayName`` for a mail folder id (well-known or custom)."""
    query = MailFoldersRequestBuilder.MailFoldersRequestBuilderGetQueryParameters(
        select=["displayName", "id"]
    )
    try:
        folder = await client.me.mail_folders.by_mail_folder_id(folder_id).get(
            request_config(query)
        )
    except ODataError:
        return None
    return None if folder is None else getattr(folder, "display_name", None)


async def _create_draft_from(builder: Any, request: Any, *, message_id: str) -> Any:
    """POST a create-reply/forward action, mapping a rejected id to not-found."""
    try:
        created = await builder.post(request)
    except ODataError as exc:
        if not is_id_lookup_failure(exc):
            raise
        raise MailMessageNotFoundError(f"message not found: {message_id}") from exc
    if created is None or not getattr(created, "id", None):
        raise RuntimeError(f"Graph returned no draft for message: {message_id}")
    return created


async def _fetch_attachment_bytes(
    client: Any, message_id: str, attachment_id: str, attachment: Any
) -> bytes:
    raw = getattr(attachment, "content_bytes", None)
    if raw:
        if isinstance(raw, bytes):
            return raw
        if isinstance(raw, str):
            try:
                return base64.b64decode(raw)
            except (ValueError, binascii.Error) as exc:
                raise ValueError(f"invalid attachment contentBytes encoding: {exc}") from exc
    request_info = RequestInformation(
        Method.GET,
        "https://graph.microsoft.com/v1.0/me/messages/{message%2Did}/attachments/{attachment%2Did}/$value",
        {
            "attachment%2Did": attachment_id,
            "message%2Did": message_id,
        },
    )
    error_mapping: dict[str, ParsableFactory] = {"4XX": ODataError, "5XX": ODataError}
    result = await client.request_adapter.send_primitive_async(request_info, "bytes", error_mapping)
    if result is None:
        raise RuntimeError(f"Graph returned empty attachment content: {attachment_id}")
    return bytes(result)


def _ambiguous_folder_message(label: str, matches: list[dict[str, Any]]) -> str:
    listed = "; ".join(
        f"{sanitize_terminal(str(item.get('path') or ''))} (id={item.get('id')})"
        for item in matches
    )
    return (
        f"mail folder name is ambiguous: {sanitize_terminal(label)!r} matches {listed}. "
        "Pass the folder id instead."
    )


def _default_orderby(well_known: str | None) -> str:
    return _FOLDER_DEFAULT_ORDERBY.get(well_known or "", "received")


def _draft_summary(created: Any, *, source: str, kind: str) -> dict[str, Any]:
    body_type = "text"
    if created.body is not None and created.body.content_type == BodyType.Html:
        body_type = "html"
    # Same shape as mail.draft / mail.update-draft: a single string, not a list. Reply-all
    # may inherit several recipients, so join them rather than dropping all but the first.
    to_addrs = [
        person["email"]
        for person in _participants(getattr(created, "to_recipients", None))
        if person.get("email")
    ]
    cc_addrs = [
        person["email"]
        for person in _participants(getattr(created, "cc_recipients", None))
        if person.get("email")
    ]
    bcc_addrs = [
        person["email"]
        for person in _participants(getattr(created, "bcc_recipients", None))
        if person.get("email")
    ]
    return {
        "bcc": ", ".join(bcc_addrs) or None,
        "body_type": body_type,
        "cc": ", ".join(cc_addrs) or None,
        "conversation_id": getattr(created, "conversation_id", None),
        "id": created.id,
        "kind": kind,
        "source_message_id": source,
        "subject": created.subject,
        "to": ", ".join(to_addrs),
    }


def _field_text(value: Any) -> str:
    if isinstance(value, list):
        shown = [
            str(entry.get("email") or entry.get("name") or "")
            if isinstance(entry, dict)
            else str(entry)
            for entry in value
        ]
        return sanitize_terminal(", ".join(part for part in shown if part)) or "-"
    if value is None or value == "":
        return "-"
    return sanitize_terminal(str(value))


def _filter_notes(payload: dict[str, Any]) -> list[str]:
    """One line naming the active filters, so a short result set explains itself."""
    filters = payload.get("filters") or {}
    parts = [
        f"{label}={sanitize_terminal(str(filters.get(key)))!r}"
        for label, key in (
            ("search", "search"),
            ("from", "from"),
            ("subject", "subject"),
            ("importance", "importance"),
            ("since", "since"),
            ("until", "until"),
        )
        if filters.get(key)
    ]
    if filters.get("unread"):
        parts.append("unread only")
    if filters.get("has_attachments"):
        parts.append("with attachments")
    if not parts:
        return []
    lines = [f"  filters: {', '.join(parts)}"]
    # Only `complete is False` (hit the scan cap). `None` means we filled `--top`
    # without walking the rest — that is not the same claim, so stay quiet.
    if filters.get("matched_locally") and filters.get("complete") is False:
        # Silence here would read as "no more mail from them", which is a different claim.
        lines.append(
            f"  (stopped after scanning {filters.get('scanned')} messages; "
            "narrow with --since, or use --search for a server-side match)"
        )
    return lines


def _folder_match_key(label: str) -> str:
    return re.sub(r"[\s_-]+", "", label.casefold())


def _folder_limits_note(limits: Any) -> str:
    values = limits if isinstance(limits, dict) else {}
    max_folders = values.get("max_folders", _MAX_FOLDERS)
    max_depth = values.get("max_depth", _MAX_FOLDER_DEPTH)
    return f"listing stops after {max_folders} folders or depth {max_depth}"


def _folder_not_found_message(folder: str, *, truncated: bool = False) -> str:
    known = ", ".join(WELL_KNOWN_MAIL_FOLDERS)
    message = (
        f"mail folder not found: {sanitize_terminal(folder)!r} "
        f"(well-known names: {known}; run 'blumkin mail folders' to list folder ids)"
    )
    if truncated:
        # Without this the guidance is a dead end: the same caps hide the folder there too.
        message += (
            f". The folder listing was truncated ({_folder_limits_note(None)}), "
            "so this name may sit beyond it"
        )
    return message


def _folder_not_found_hint(*, truncated: bool = False) -> str:
    known = ", ".join(WELL_KNOWN_MAIL_FOLDERS)
    hint = f"Use one of the well-known names ({known}), or run `blumkin mail folders --json`"
    if truncated:
        hint += " (the listing is truncated, so the folder may sit beyond it)"
    return hint + " to get a folder id or display name."


def _format_participant(person: dict[str, Any]) -> str:
    name = sanitize_terminal(str(person.get("name") or ""))
    email = sanitize_terminal(str(person.get("email") or ""))
    if name and email:
        return f"{name} <{email}>"
    return name or email


async def _get_messages(
    client: Any,
    folder: str | None,
    *,
    top: int,
    sort: str | None,
    criteria: str | None = None,
    search: str | None = None,
) -> Any:
    query = MessagesRequestBuilder.MessagesRequestBuilderGetQueryParameters(
        top=top,
        filter=criteria,
        search=None if search is None else f'"{search}"',
        orderby=None if sort is None else [f"{_ORDERBY_FIELDS[sort]} desc"],
        select=list(_MESSAGE_LIST_SELECT_FIELDS),
    )
    builder = (
        client.me.messages
        if folder is None
        else client.me.mail_folders.by_mail_folder_id(folder).messages
    )
    try:
        return await builder.get(request_config(query))
    except ODataError as exc:
        # Some tenants reject `meetingMessageType` in `$select` on the base `Message`
        # collection (it belongs to the `EventMessage` subtype, not `Message`) with a
        # plain 400 - retry once without it rather than failing every mail list.
        if not _is_query_shape_rejection(exc):
            raise
        query.select = list(_MESSAGE_LIST_SELECT_FIELDS_WITHOUT_MEETING_TYPE)
        return await builder.get(request_config(query))


def _matches_text(msg: Any, *, sender: str | None, subject: str | None) -> bool:
    """Case-insensitive substring match on sender (name or address) and subject."""
    if subject:
        if subject.casefold() not in str(getattr(msg, "subject", "") or "").casefold():
            return False
    if sender:
        email = getattr(getattr(msg, "from_", None), "email_address", None)
        needle = sender.casefold()
        # Checked per field: joining them would let a query straddle the boundary and
        # match text that appears in neither the address nor the name.
        fields = (str(getattr(email, attr, "") or "").casefold() for attr in ("address", "name"))
        if not any(needle in field for field in fields):
            return False
    return True


def _graph_datetime_iso(value: Any) -> str | None:
    """Render a Graph `DateTimeTimeZone` as an ISO 8601 string.

    `mail_get` never sends a `Prefer: outlook.timezone=...` header, so Graph
    reports event times in UTC by default; a non-UTC zone (e.g. because a
    caller changed that default upstream) is passed through as Graph sent it
    rather than guessed at.
    """
    raw = getattr(value, "date_time", None) if value is not None else None
    if not raw:
        return None
    raw = str(raw)
    time_zone = getattr(value, "time_zone", None) or "UTC"
    if time_zone == "UTC":
        return raw if raw.endswith("Z") else f"{raw}Z"
    return raw


def _meeting_fields(msg: Any) -> dict[str, Any]:
    """Meeting-invite metadata, present only when Graph returned an eventMessage.

    Plain messages deserialize as ``Message`` and simply lack these attributes, so
    ``getattr(..., None)`` is enough to keep this a no-op for regular mail.
    """
    is_meeting = isinstance(msg, EventMessage)
    meeting_message_type = (
        _enum_value_or_none(getattr(msg, "meeting_message_type", None)) if is_meeting else None
    )
    event = getattr(msg, "event", None)
    organizer = getattr(event, "organizer", None) if event is not None else None
    organizer_address = getattr(organizer, "email_address", None) if organizer is not None else None
    return {
        "is_meeting_message": is_meeting,
        "meeting_message_type": meeting_message_type,
        # Only populated when the caller asked Graph to $expand the event (see
        # `mail_get`); null elsewhere rather than a second round trip per message.
        "linked_event_id": getattr(event, "id", None) if event is not None else None,
        "organizer_email": getattr(organizer_address, "address", None)
        if organizer_address is not None
        else None,
        "start": _graph_datetime_iso(getattr(event, "start", None) if event is not None else None),
        "end": _graph_datetime_iso(getattr(event, "end", None) if event is not None else None),
    }


def _message_detail(msg: Any, *, wanted: MailBodyType) -> dict[str, Any]:
    """Shape one message for ``mail get``, honouring the requested body type.

    Graph normally converts the body via the ``Prefer`` header, but the response says
    what it actually sent, so trust that and convert locally only when the two differ.
    """
    body = None
    body_type: MailBodyType = wanted
    if msg.body is not None and msg.body.content:
        body = str(msg.body.content)
        returned: MailBodyType = "html" if msg.body.content_type == BodyType.Html else "text"
        if returned == "html" and wanted == "text":
            body = _html_to_text(body)
        else:
            body_type = returned
    from_email = None
    from_name = None
    if msg.from_ and msg.from_.email_address:
        from_email = msg.from_.email_address.address
        from_name = msg.from_.email_address.name
    created = getattr(msg, "created_date_time", None)
    sent = getattr(msg, "sent_date_time", None)
    received = getattr(msg, "received_date_time", None)
    return {
        "attachments": [],
        "body": body,
        "body_preview": msg.body_preview,
        "body_type": body_type,
        "cc": _participants(getattr(msg, "cc_recipients", None)),
        "conversation_id": getattr(msg, "conversation_id", None),
        "created": str(created) if created else None,
        "from_email": from_email,
        "from_name": from_name,
        "has_attachments": bool(msg.has_attachments),
        "id": msg.id,
        "headers": _internet_message_headers(msg),
        "injection_warning": scan_mail_message(body=body, subject=msg.subject),
        "internet_message_id": getattr(msg, "internet_message_id", None),
        "is_draft": bool(getattr(msg, "is_draft", False)),
        "is_read": bool(msg.is_read),
        "received": str(received) if received else None,
        "sent": str(sent) if sent else None,
        "subject": msg.subject,
        "to": _participants(getattr(msg, "to_recipients", None)),
        "web_link": getattr(msg, "web_link", None),
        **_meeting_fields(msg),
    }


def _internet_message_headers(msg: Any) -> list[dict[str, str]]:
    raw = getattr(msg, "internet_message_headers", None) or []
    out: list[dict[str, str]] = []
    for entry in raw:
        name = getattr(entry, "name", None) or (
            entry.get("name") if isinstance(entry, dict) else None
        )
        value = getattr(entry, "value", None) or (
            entry.get("value") if isinstance(entry, dict) else None
        )
        if isinstance(name, str) and isinstance(value, str):
            out.append({"name": name, "value": value})
    return out


def _is_graph_delta_url(url: str) -> bool:
    """Whether `url` is an https Graph delta URL we may send the bearer token to."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    return (
        parts.scheme == "https"
        and parts.hostname in _GRAPH_HOSTS
        and parts.username is None
        and parts.password is None
        and port is None
        and "/delta" in parts.path
    )


def _is_sync_reset(exc: ODataError) -> bool:
    """Whether Graph says the saved delta state is gone or unusable."""
    status = getattr(exc, "response_status_code", None)
    code = str(getattr(getattr(exc, "error", None), "code", "") or "").casefold()
    return status == 410 or code in _SYNC_RESET_CODES


def _message_to_dict(msg: Any) -> dict[str, Any]:
    from_name = None
    from_email = None
    if msg.from_ and msg.from_.email_address:
        from_name = msg.from_.email_address.name
        from_email = msg.from_.email_address.address
    body_html = None
    body_text = None
    if msg.body and msg.body.content:
        body_html = msg.body.content
        body_text = _html_to_text(body_html)
    created = getattr(msg, "created_date_time", None)
    sent = getattr(msg, "sent_date_time", None)
    return {
        "body_html": body_html,
        "conversation_id": getattr(msg, "conversation_id", None),
        "created": str(created) if created else None,
        "body_preview": msg.body_preview,
        "body_text": body_text,
        "from_email": from_email,
        "from_name": from_name,
        "has_attachments": bool(msg.has_attachments),
        "id": msg.id,
        "importance": getattr(getattr(msg, "importance", None), "value", None),
        "is_read": bool(msg.is_read),
        "parent_folder_id": getattr(msg, "parent_folder_id", None),
        "received": str(msg.received_date_time) if msg.received_date_time else None,
        "sent": str(sent) if sent else None,
        "subject": msg.subject,
        "to_email": _primary_to_address(msg),
        "to": _participants(getattr(msg, "to_recipients", None)),
        "cc": _participants(getattr(msg, "cc_recipients", None)),
        **_meeting_fields(msg),
    }


def _odata_datetime(value: datetime | None) -> str | None:
    if value is None:
        return None
    moment = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _join_addresses(addresses: Sequence[str]) -> str:
    return ", ".join(addresses)


def _merge_addresses(existing: Sequence[str], added: Sequence[str]) -> list[str]:
    """Union addresses case-insensitively, preserving first-seen order."""
    merged: list[str] = []
    seen: set[str] = set()
    for addr in (*existing, *added):
        key = addr.casefold()
        if key in seen:
            continue
        seen.add(key)
        merged.append(addr)
    return merged


_QUOTE_WRAPPER = re.compile(
    r"""<div\b[^>]*?\sid\s*=\s*(?P<quote>["'])divRplyFwdMsg(?P=quote)""", re.IGNORECASE
)
_HR_BEFORE = re.compile(r"<hr\b[^>]*>\s*$", re.IGNORECASE)
_BODY_OPEN = re.compile(r"<body\b[^>]*>", re.IGNORECASE)


def _is_blank_markup(text: str) -> bool:
    """Whether ``text`` is only an empty compose placeholder (empty tags, breaks, spaces)."""
    if re.search(r"<(img|table|blockquote|a|hr)\b", text, re.IGNORECASE):
        return False
    visible = re.sub(r"<[^>]*>|&nbsp;|&#160;|\s", "", text, flags=re.IGNORECASE)
    return not visible


def _markup_above_existing(markup: str, existing: str, *, plain_text: bool = False) -> str:
    """``existing`` (a created reply/forward draft body) with ``markup`` above its quote.

    The markup goes just inside the document's ``<body>`` (or first, for a fragment). Nothing
    the draft already holds is thrown away except an empty compose placeholder: when
    Outlook's quote wrapper (a ``<div>`` whose ``id`` is exactly ``divRplyFwdMsg``, with the
    ``<hr>`` above it) follows nothing but such a placeholder, the placeholder is replaced by
    the markup. Anything else before the quote (an injected signature, the newest message
    when the wrapper belongs to an older reply) stays below the new text, as does the whole
    body when the wrapper is not found. A draft stored as plain text (``plain_text``) is
    escaped, with its line breaks kept, before it goes under the HTML markup.
    """
    if plain_text:
        return f"{markup}{html_lib.escape(existing).replace(chr(10), '<br>')}"
    opened = _BODY_OPEN.search(existing)
    start = opened.end() if opened else 0
    inner = existing[start:]
    wrapper = _QUOTE_WRAPPER.search(inner)
    if wrapper is not None:
        cut = wrapper.start()
        rule = _HR_BEFORE.search(inner[:cut])
        if rule is not None:
            cut = rule.start()
        if _is_blank_markup(inner[:cut]):
            inner = inner[cut:]
    return f"{existing[:start]}{markup}{inner}"


def _parse_addresses(
    value: str | Sequence[str] | None,
    *,
    flag: str,
    required: bool,
) -> list[str] | None:
    """Split repeatable and/or comma-separated address flags into a clean list.

    ``None`` means the flag was omitted (update-draft: leave unchanged). An empty
    provided value is a usage error — clearing a list is not supported yet.
    """
    if value is None:
        if required:
            raise ValueError(f"{flag} is required")
        return None
    parts: Sequence[str] = (value,) if isinstance(value, str) else value
    addresses: list[str] = []
    for raw in parts:
        for piece in str(raw).split(","):
            addr = piece.strip()
            if addr:
                addresses.append(addr)
    if not addresses:
        if required:
            raise ValueError(f"{flag} is required")
        # Bare ``()`` is the draft default for optional --cc/--bcc (no recipients).
        # An explicitly provided blank / comma-only value is a usage error — clearing
        # a list on update-draft is not supported.
        if len(parts) > 0:
            raise ValueError(f"{flag} must be non-empty when provided")
        return []
    return addresses


_HTML_ENTITY_RE = re.compile(r"&(#[0-9]+|#[xX][0-9a-fA-F]+|[a-zA-Z][a-zA-Z0-9]*);")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")


def _plain_subject(subject: str) -> str:
    """Un-escape well-formed HTML entities in a ``--subject`` value, then strip.

    Subject is a plain header, never rendered as HTML, but a caller composing
    a message body and subject together (an MCP client generating both at
    once) sometimes HTML-escapes the subject out of habit, leaving a literal
    ``&amp;`` where the recipient's mail client shows the raw entity instead
    of ``&``.

    Only entities with a closing ``;`` are touched - ``html.unescape`` also
    resolves the ~150 legacy HTML4 names that are valid *without* one
    (``&amp``, ``&copy``, ...), which would mangle ordinary text that merely
    contains an ampersand followed by one of those names, e.g. a pasted query
    string like ``...?n=1&copy=2``. A deliberate literal ``&amp;`` in a
    subject is inherently indistinguishable from an accidentally-escaped one
    and is not recoverable here either way - this only trades the rare former
    for fixing the common latter.

    ``html.unescape`` also resolves numeric character references, including
    ``&#13;``/``&#10;`` (CR/LF), which this function is also fed a
    third-party message's subject through for `mail reply` / `mail forward`
    (:func:`blumkin.providers.google.mail_writes.mail_reply` /
    ``mail_forward``) - a value blumkin never composed. Stripping only the
    ends would leave an interior CR/LF pair, which the ``email`` package's
    header assignment rejects outright, or - on a layer that does not reject
    it - is MIME header injection. Every control character is dropped from
    the whole string, not just the ends.

    Unescaping before stripping (rather than after) means an entity that
    decodes to whitespace at either end - or a subject that is nothing but
    entities, e.g. ``&nbsp;`` - collapses to ``""`` here, where the caller can
    still catch it as empty.
    """
    unescaped = _HTML_ENTITY_RE.sub(lambda m: html_lib.unescape(m.group(0)), subject)
    return _CONTROL_CHAR_RE.sub("", unescaped).strip()


def _apply_font_preference(html_body: str, config: BlumkinConfig | None) -> str:
    """Wrap a composed HTML body in the effective font: the preference, else the default."""
    prefs = getattr(config, "preferences", None)
    if prefs is None or not html_body.strip():
        return html_body  # an empty body stays empty, so it is still caught as empty
    opening = _font_wrapper_open(config)
    if not opening:
        return html_body
    return f"{opening}{html_body}</div>"


def _font_wrapper_open(config: BlumkinConfig | None) -> str:
    """The opening tag ``_apply_font_preference`` wraps a body in, or ``""`` with no config."""
    prefs = getattr(config, "preferences", None)
    if prefs is None:
        return ""
    family = html_lib.escape(prefs.effective_font_name, quote=True)
    return f'<div style="font-family:{family};font-size:{prefs.effective_font_size}pt">'


def _compose_wire_label(raw: str | None, config: BlumkinConfig | None = None) -> MailBodyType:
    """The html/text label a compose ``--body-type`` resolves to on the wire.

    Single source of truth for "markdown and html both go out as HTML; only text
    stays text" - used for signature rendering and reply/forward quoting. ``raw``
    omitted (``None``) falls back to ``_default_compose_body_type``.
    """
    resolved = raw if raw is not None else _default_compose_body_type(config)
    return "text" if _parse_compose_body_type(resolved) == "text" else "html"


def _default_compose_body_type(config: BlumkinConfig | None) -> str:
    """``--body-type`` default when the flag is omitted: markdown, unless
    ``config.preferences.html_email`` is explicitly off, in which case plain text."""
    prefs = getattr(config, "preferences", None)
    if prefs is None or prefs.html_email:
        return _DEFAULT_COMPOSE_TYPE
    return "text"


def _parse_body_type(raw: str) -> MailBodyType:
    label = raw.strip().lower()
    if label not in {"html", "text"}:
        raise ValueError("--body-type must be 'text' or 'html'")
    return label  # type: ignore[return-value]


def _parse_compose_body_type(raw: str) -> MailComposeType:
    label = raw.strip().lower()
    if label not in {"markdown", "html", "text"}:
        raise ValueError("--body-type must be 'markdown', 'text', or 'html'")
    return label  # type: ignore[return-value]


def _participants(recipients: Any) -> list[dict[str, Any]]:
    people: list[dict[str, Any]] = []
    for recipient in recipients or []:
        email = getattr(recipient, "email_address", None)
        if email is None:
            continue
        address = getattr(email, "address", None)
        name = getattr(email, "name", None)
        if address or name:
            people.append({"email": address, "name": name})
    return people


async def _patch_compose_recipients(
    client: Any,
    draft: Any,
    *,
    bcc: list[str] | None,
    cc: list[str] | None,
) -> Any:
    """Merge optional create-time CC/BCC into a reply/forward draft (add, not replace).

    Always returns a live draft (re-fetched when needed) so summary fields reflect
    Graph-inherited recipients even when ``--cc`` / ``--bcc`` were omitted.
    """
    mid = getattr(draft, "id", None)
    if not mid:
        raise RuntimeError("Graph returned a draft without an id after create")
    # createReply/createForward responses often omit recipient collections; re-fetch so
    # the merge base (and the no-flag summary) use the live draft.
    live = await client.me.messages.by_message_id(mid).get()
    if live is None or not getattr(live, "id", None):
        raise RuntimeError(f"Graph returned no draft after create: {mid}")
    if cc is None and bcc is None:
        return live
    patch = Message()
    if cc is not None:
        people = _participants(getattr(live, "cc_recipients", None))
        existing = [str(person["email"]) for person in people if person.get("email")]
        names = {
            str(person["email"]).casefold(): (str(person["name"]) if person.get("name") else None)
            for person in people
            if person.get("email")
        }
        patch.cc_recipients = _recipient_models(
            _merge_addresses(existing, cc), names_by_address=names
        )
    if bcc is not None:
        people = _participants(getattr(live, "bcc_recipients", None))
        existing = [str(person["email"]) for person in people if person.get("email")]
        names = {
            str(person["email"]).casefold(): (str(person["name"]) if person.get("name") else None)
            for person in people
            if person.get("email")
        }
        patch.bcc_recipients = _recipient_models(
            _merge_addresses(existing, bcc), names_by_address=names
        )
    try:
        updated = await client.me.messages.by_message_id(mid).patch(patch)
    except Exception:
        # Half-built reply/forward draft is worse than none: delete so a retry is a no-op.
        # Only wipe on PATCH failure — an empty 2xx body means the merge already landed.
        try:
            await client.me.messages.by_message_id(mid).delete()
        except Exception:
            pass
        raise
    if updated is None:
        # Empty 2xx body — re-fetch so JSON/human output reflects post-PATCH state.
        updated = await client.me.messages.by_message_id(mid).get()
    if updated is None:
        raise RuntimeError(f"Graph returned no message after recipient patch: {mid}")
    return updated


async def _put_markup_above_quote(client: Any, draft: Any, markup: str) -> Any:
    """Make ``markup`` the top of a reply/forward draft, above the quoted original.

    ``_markup_above_existing`` places the markup above Outlook's ``divRplyFwdMsg`` quote
    wrapper. When that wrapper is not found, the whole existing body is kept below the new
    text, so nothing the draft carried is lost. Returns the draft as it is stored afterwards.
    """
    mid = getattr(draft, "id", None)
    if not mid:
        raise RuntimeError("Graph returned a draft without an id after create")
    existing = str(getattr(getattr(draft, "body", None), "content", None) or "")
    patch = Message()
    plain_text = getattr(getattr(draft, "body", None), "content_type", None) == BodyType.Text
    patch.body = _compose_item_body(
        BodyType.Html, _markup_above_existing(markup, existing, plain_text=plain_text)
    )
    try:
        await client.me.messages.by_message_id(mid).patch(patch)
    except Exception:
        # Like a failed recipient patch: no half-made draft is left for a retry to duplicate.
        await _delete_failed_draft(client, mid)
        raise
    live = await client.me.messages.by_message_id(mid).get()
    if live is None or not getattr(live, "id", None):
        raise RuntimeError(f"Graph returned no draft after the body update: {mid}")
    return live


def _primary_to_address(msg: Any) -> str | None:
    recipients = getattr(msg, "to_recipients", None) or []
    for recipient in recipients:
        email = getattr(recipient, "email_address", None)
        address = getattr(email, "address", None) if email is not None else None
        if address:
            return str(address)
    return None


def _recipient_field(provided: list[str] | None, graph_recipients: Any) -> str | None:
    """Prefer addresses just patched; otherwise join what Graph returned."""
    if provided is not None:
        return _join_addresses(provided) or None
    addresses = [
        str(person["email"]) for person in _participants(graph_recipients) if person.get("email")
    ]
    return _join_addresses(addresses) or None


def _recipient_models(
    addresses: Sequence[str],
    *,
    names_by_address: Mapping[str, str | None] | None = None,
) -> list[Recipient]:
    """Build Graph recipients; optional ``names_by_address`` keys are casefolded."""
    models: list[Recipient] = []
    for addr in addresses:
        name = None
        if names_by_address is not None:
            name = names_by_address.get(addr.casefold())
        models.append(Recipient(email_address=EmailAddress(address=addr, name=name)))
    return models


def _read_attachment(path: str) -> tuple[str, bytes]:
    """Read one ``--attach`` file into (name, bytes), rejecting what Graph would reject."""
    source = Path(path)
    # is_file() is False for directories, devices, and FIFOs — those would hang or OOM on
    # read_bytes (/dev/zero, an unwritten pipe) even when st_size looks small.
    if not source.is_file():
        if source.is_dir():
            raise MailAttachError(f"--attach must name a file, not a directory: {path}")
        if not source.exists():
            raise MailAttachError(f"--attach file not found: {path}")
        raise MailAttachError(f"--attach must name a regular file: {path}")
    try:
        size = source.stat().st_size
    except OSError as exc:
        raise MailAttachError(f"--attach file could not be read: {path}: {exc}") from exc
    if size >= _MAX_ATTACHMENT_BYTES:
        raise MailAttachError(
            f"--attach file is too large for a single request "
            f"({size} bytes >= {_MAX_ATTACHMENT_BYTES}): {path}"
        )
    try:
        raw = source.read_bytes()
    except OSError as exc:
        raise MailAttachError(f"--attach file could not be read: {path}: {exc}") from exc
    # The file may have grown between the size check and the read.
    if len(raw) >= _MAX_ATTACHMENT_BYTES:
        raise MailAttachError(
            f"--attach file is too large for a single request "
            f"({len(raw)} bytes >= {_MAX_ATTACHMENT_BYTES}): {path}"
        )
    return sanitize_attachment_filename(source.name), raw


def _requested_fields_line(item: dict[str, Any], fields: Sequence[str]) -> str:
    """One bullet with only the `--fields` the caller asked for; a list shows its addresses."""
    parts = [f"{name}: {_field_text(item.get(name))}" for name in fields]
    return "  • " + "; ".join(parts)


def _resolve_comment(
    *,
    body: str | None,
    body_file: str | None,
    body_type: str | None,
    config: BlumkinConfig | None = None,
    no_signature: bool = False,
) -> tuple[str, str]:
    """Resolve the reply/forward text, which is optional: an empty draft is editable.

    Returns ``(comment, markup)``. A text body goes to Graph as the ``comment`` of
    createReply/createForward (escaped, since the draft body is HTML), which keeps the
    quoted original. Graph reads a ``comment`` as plain text, so HTML and markdown bodies
    would lose their markup there: they come back as ``markup`` instead, for
    ``_put_markup_above_quote`` to place above the quoted original after the draft exists.
    Signatures append in the body's content type.
    """
    cfg = config or load_config()
    if body is None and body_file is None:
        # Nothing to render - markdown and html both give an HTML signature so it
        # matches the HTML quoted original the draft is joined onto.
        label = _compose_wire_label(body_type, config=cfg)
        content = append_mail_signature("", body_type=label, config=cfg, no_signature=no_signature)
    else:
        content, label, _graph_type = resolve_mail_body(
            body=body, body_file=body_file, body_type=body_type, config=cfg
        )
        content = append_mail_signature(
            content, body_type=label, config=cfg, no_signature=no_signature
        )
    if not content:
        return "", ""
    if label == "text":
        return html_lib.escape(content).replace("\n", "<br>"), ""
    return "", content


async def _resolve_folder_fallback(client: Any, label: str) -> tuple[str | None, str | None, bool]:
    """Resolve a --folder label Graph rejected as an id, returning (target, well-known).

    A real folder with that display name wins over the alias table, so a mailbox that
    kept both "Sent Items" and a custom "Sent" after an IMAP migration can still reach
    its own folder by name instead of being silently redirected.
    """
    key = _folder_match_key(label)
    folders: list[dict[str, Any]] = []
    truncated = await _collect_mail_folders(
        client, client.me.mail_folders, folders=folders, prefix="", depth=0
    )
    matches = [
        item
        for item in folders
        if item.get("id")
        and key
        in {
            _folder_match_key(str(item.get("name") or "")),
            _folder_match_key(str(item.get("path") or "")),
        }
    ]
    if len(matches) > 1:
        ids = ", ".join(str(item.get("id")) for item in matches)
        raise MailFolderNotFoundError(
            _ambiguous_folder_message(label, matches),
            hint=f"Pass one of these folder ids instead of the display name: {ids}.",
        )
    if matches:
        return str(matches[0]["id"]), None, truncated
    alias = _MAIL_FOLDER_ALIASES.get(key)
    if alias is not None:
        return alias, alias, truncated
    return None, None, truncated


async def _scan_messages(
    client: Any,
    folder: str | None,
    *,
    top: int,
    sort: str,
    criteria: str | None,
    sender: str | None,
    subject: str | None,
) -> tuple[list[Any], int | None, bool | None]:
    """Return up to ``top`` matches, how many messages were read, and whether that was all.

    Without ``--from`` / ``--subject`` this is a single ordered page, and ``scanned`` /
    ``complete`` stay null: we did not walk the rest of the mailbox, so claiming
    completeness would lie. With them it walks the ordered results applying the
    substring match locally, because Graph will not sort a query containing
    ``contains``. Newest-first order is what makes that tractable: the wanted
    message is usually near the front, and the scan stops at ``_MAX_SCANNED``
    rather than reading an entire mailbox. Filling ``--top`` early also leaves
    ``complete`` null — that stop is not an exhaustive match set either.
    """
    wants_text = bool(sender or subject)
    if not wants_text:
        page = await _get_messages(client, folder, top=top, sort=sort, criteria=criteria)
        found = [] if page is None else (page.value or [])
        return list(found), None, None
    matches: list[Any] = []
    scanned = 0
    page = await _get_messages(client, folder, top=_SCAN_PAGE_SIZE, sort=sort, criteria=criteria)
    builder = (
        client.me.messages
        if folder is None
        else client.me.mail_folders.by_mail_folder_id(folder).messages
    )
    while page is not None:
        for msg in page.value or []:
            scanned += 1
            if _matches_text(msg, sender=sender, subject=subject):
                matches.append(msg)
                if len(matches) >= top:
                    # Filled `--top` without seeing the rest of the mailbox — do not
                    # claim completeness (same honesty as a `--search` page).
                    return matches, scanned, None
        link = getattr(page, "odata_next_link", None)
        if not link:
            # Reaching the end is complete even at the cap: nothing was left unread.
            return matches, scanned, True
        if scanned >= _MAX_SCANNED:
            return matches, scanned, False
        page = await builder.with_url(str(link)).get()
    return matches, scanned, True


async def _delete_failed_draft(client: Any, message_id: str) -> None:
    """Best-effort removal of a draft whose follow-up step failed (a retry must not duplicate)."""
    try:
        await client.me.messages.by_message_id(message_id).delete()
    except Exception:  # noqa: BLE001 - the original error is what the caller needs to see
        return


async def _delete_uploaded_attachments(
    client: Any, message_id: str, uploaded: Sequence[dict[str, Any]]
) -> None:
    """Best-effort undo for attachments posted in the current call."""
    if not uploaded:
        return
    builder = client.me.messages.by_message_id(message_id).attachments
    for item in uploaded:
        aid = item.get("id")
        if not aid:
            continue
        try:
            await builder.by_attachment_id(aid).delete()
        except Exception:
            pass


async def _draft_attachments(
    client: Any, message_id: str, uploaded: Sequence[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Every attachment the draft carries: what it already had, then what this call added.

    The response of `update-draft` reports the draft, not only the files this call attached
    (#564). A Graph error while listing leaves just the uploaded ones, since the update itself has
    already succeeded.
    """
    report: list[dict[str, Any]] = []
    try:
        builder = client.me.messages.by_message_id(message_id).attachments
        query = AttachmentsRequestBuilder.AttachmentsRequestBuilderGetQueryParameters(
            select=["id", "name", "size"],
        )
        page = await builder.get(request_config(query))
        while page is not None:
            for att in getattr(page, "value", None) or []:
                att_id = getattr(att, "id", None)
                if att_id is not None:
                    report.append(
                        {
                            "id": att_id,
                            "name": getattr(att, "name", None),
                            "size": getattr(att, "size", None),
                        }
                    )
            link = getattr(page, "odata_next_link", None)
            if not link:
                break
            page = await builder.with_url(link).get()
    except ODataError:
        # The update itself succeeded; only this extra read failed. Anything that is not a
        # Graph error (auth, a bug) is not swallowed.
        return list(uploaded)
    known = {item["id"] for item in report}
    report.extend(item for item in uploaded if item.get("id") not in known)
    return report


def _thread_sort_key(msg: Any) -> tuple[bool, datetime]:
    """Oldest first by arrival (a draft has no receipt, so its creation); undated last.

    Compared as aware datetimes, not text, so a mixed offset or a naive fixture still orders
    correctly. Graph is asked for the first page of the conversation and the rest are
    followed up to `_MAX_THREAD_MESSAGES`, then sorted: with no `$orderby`, a thread longer
    than that limit keeps the first messages Graph returns, not necessarily the oldest.
    """
    moment = getattr(msg, "received_date_time", None) or getattr(msg, "created_date_time", None)
    if isinstance(moment, str):
        try:
            moment = datetime.fromisoformat(moment)
        except ValueError:
            moment = None
    if not isinstance(moment, datetime):
        return True, datetime.max.replace(tzinfo=UTC)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return False, moment.astimezone(UTC)


async def _upload_attachments(
    client: Any, message_id: str, pending: Sequence[tuple[str, bytes]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Attach already-read files to a draft, one Graph call each, in the order given.

    Returns ``(resolved, created)``: ``resolved`` is every pending file's attachment
    info, in order, for the caller's response; ``created`` is the subset actually
    uploaded in this call, for rollback - callers must pass ``created``, not
    ``resolved``, to :func:`_delete_uploaded_attachments`, or a retry/failure would
    delete attachments that pre-existed the call.

    A pending file whose name and *content* already match an attachment already on
    the message (from an earlier ``--attach`` call, or a repeat within the same
    ``pending``) is reused instead of re-uploaded, so re-attaching the same file
    (e.g. after editing a draft's body) does not leave duplicate copies - see #392.
    Matching is done by name then actual byte content, not Graph's ``size``
    property - that value reflects MIME-encoding overhead (base64 plus headers,
    scaling with the filename's length) rather than the decoded file's byte count,
    so it never equals a local file's ``len(raw)`` and can't be used as a dedup key
    (confirmed against a live mailbox: a 68-byte file was reported as size 220).
    A same-named candidate that isn't a file attachment (e.g. an item or reference
    attachment) has no comparable content and is treated as a non-match rather than
    fetched, since Graph rejects a ``$value`` read for those types. Each candidate's
    content is fetched at most once per call, even if multiple pending files share
    its name. On any other failure, attachments uploaded during this call are
    deleted so a retry does not silently duplicate them. Callers that created the
    draft for this upload should still delete the draft itself.
    """
    if not pending:
        return [], []
    builder = client.me.messages.by_message_id(message_id).attachments
    query = AttachmentsRequestBuilder.AttachmentsRequestBuilderGetQueryParameters(
        select=["id", "name"],
    )
    page = await builder.get(request_config(query))
    # Candidates grouped by name only - content is fetched (and compared) lazily
    # below, only for pending files whose name has at least one same-named
    # candidate, to avoid downloading every existing attachment's bytes up front.
    by_name: dict[str, list[dict[str, Any]]] = {}
    while page is not None:
        for att in getattr(page, "value", None) or []:
            att_name = getattr(att, "name", None)
            att_id = getattr(att, "id", None)
            if att_name is not None and att_id is not None:
                by_name.setdefault(att_name, []).append({"id": att_id, "name": att_name})
        link = getattr(page, "odata_next_link", None)
        if not link:
            break
        page = await builder.with_url(link).get()
    resolved: list[dict[str, Any]] = []
    created_this_call: list[dict[str, Any]] = []
    # Attachments created earlier in this same call, keyed by (name, content) so a
    # repeated --attach of the same file within one command reuses the first
    # upload instead of re-fetching it from Graph.
    seen_this_call: dict[tuple[str, bytes], dict[str, Any]] = {}
    # Candidate content fetched during this call, keyed by attachment id, so two
    # pending files with the same name but different content don't re-fetch the
    # same candidate's bytes from Graph.
    content_cache: dict[str, bytes | None] = {}
    try:
        for name, raw in pending:
            match = seen_this_call.get((name, raw))
            if match is None:
                for candidate in by_name.get(name, []):
                    candidate_id = candidate["id"]
                    if candidate_id not in content_cache:
                        fetched = await builder.by_attachment_id(candidate_id).get()
                        # A same-named item/reference attachment has no file content
                        # to compare - Graph's $value endpoint 405s on it, so treat
                        # it as a non-match instead of fetching its "content".
                        if fetched is not None and _attachment_is_skipped(fetched):
                            content_cache[candidate_id] = None
                        else:
                            try:
                                content_cache[candidate_id] = await _fetch_attachment_bytes(
                                    client, message_id, candidate_id, fetched
                                )
                            except RuntimeError, ValueError:
                                # An existing attachment whose content Graph won't
                                # serve (e.g. no contentBytes and an empty $value)
                                # can't be compared - treat it as a non-match rather
                                # than aborting the whole upload batch over it.
                                content_cache[candidate_id] = None
                        candidate["size"] = getattr(fetched, "size", None) if fetched else None
                    content = content_cache[candidate_id]
                    if content is not None and content == raw:
                        match = {
                            "id": candidate_id,
                            "name": candidate["name"],
                            "size": candidate["size"],
                        }
                        break
            if match is not None:
                resolved.append(match)
                seen_this_call.setdefault((name, raw), match)
                continue
            created = await builder.post(
                FileAttachment(
                    odata_type="#microsoft.graph.fileAttachment",
                    content_bytes=raw,
                    name=name,
                )
            )
            item = {
                "id": getattr(created, "id", None),
                "name": getattr(created, "name", None) or name,
                "size": getattr(created, "size", None) if created is not None else None,
            }
            resolved.append(item)
            created_this_call.append(item)
            seen_this_call[(name, raw)] = item
    except Exception:
        await _delete_uploaded_attachments(client, message_id, created_this_call)
        raise
    return resolved, created_this_call


def _validate_importance(raw: str) -> str:
    label = raw.strip().casefold()
    if label not in MAIL_IMPORTANCE_VALUES:
        allowed = ", ".join(f"'{name}'" for name in MAIL_IMPORTANCE_VALUES)
        raise ValueError(f"--importance must be one of {allowed}")
    return label


def _validate_orderby(raw: str) -> str:
    label = raw.strip().casefold()
    if label not in _ORDERBY_FIELDS:
        allowed = ", ".join(f"'{name}'" for name in sorted(_ORDERBY_FIELDS))
        raise ValueError(f"--orderby must be one of {allowed}")
    return label


def _validate_search(
    raw: str | None,
    *,
    orderby: str | None,
    sender: str | None,
    since: datetime | None,
    subject: str | None,
    unread: bool,
    until: datetime | None,
    has_attachments: bool = False,
    importance: str | None = None,
) -> str | None:
    """Check --search against the two combinations Graph refuses to serve.

    Graph answers ``SearchWithFilter`` and ``SearchWithOrderBy`` for these, so catching
    them here turns an opaque Graph error into a message naming the flag to drop.
    """
    if raw is None:
        return None
    term = raw.strip()
    if not term:
        raise ValueError("--search cannot be empty")
    if '"' in term:
        # $search takes a double-quoted KQL string with no escape for an inner quote.
        raise ValueError("--search cannot contain a double quote")
    conflicting = [
        name
        for name, used in (
            ("--from", sender is not None),
            ("--has-attachments", has_attachments),
            ("--importance", importance is not None),
            ("--since", since is not None),
            ("--subject", subject is not None),
            ("--unread", unread),
            ("--until", until is not None),
        )
        if used
    ]
    if conflicting:
        raise ValueError(
            f"--search cannot be combined with {', '.join(conflicting)}: Graph rejects "
            "$search alongside $filter. Search for the term alone, or filter without it"
        )
    if orderby is not None:
        raise ValueError(
            "--search cannot be combined with --orderby: Graph rejects $search alongside "
            "$orderBy and returns matches by relevance"
        )
    return term


def _well_known_folder(label: str) -> str | None:
    key = _folder_match_key(label)
    return key if key in WELL_KNOWN_MAIL_FOLDERS else None


async def _require_message(client: Any, message_id: str) -> None:
    existing = await client.me.messages.by_message_id(message_id).get()
    if existing is None or not existing.id:
        raise MailMessageNotFoundError(f"message not found: {message_id}")


def _clean_message_ids(message_ids: Sequence[str]) -> list[str]:
    ids = [str(m).strip() for m in message_ids if m and str(m).strip()]
    if not ids:
        raise ValueError("--id is required")
    return ids


async def _mail_triage_batch(
    ids: Sequence[str],
    apply: Callable[[str], Awaitable[None]],
    *,
    key: str,
) -> dict[str, Any]:
    """Run ``apply`` per id; a single id fails loudly, a batch reports per-message skips."""
    done: list[str] = []
    skipped: list[dict[str, str]] = []
    first_error: Exception | None = None
    for mid in ids:
        try:
            await apply(mid)
        except ODataError as exc:
            missing = is_id_lookup_failure(exc)
            reason = f"message not found: {mid}" if missing else str(exc)
            if len(ids) == 1:
                if missing:
                    raise MailMessageNotFoundError(reason) from exc
                raise
            first_error = first_error or exc
            skipped.append({"id": mid, "reason": reason})
            continue
        done.append(mid)
    if len(ids) > 1 and not done and first_error is not None:
        raise first_error
    return {key: done, "count": len(done), "skipped": skipped}


def _skip_reason(attachment: Any) -> str:
    odata_type = getattr(attachment, "odata_type", None) or "attachment"
    return f"{odata_type} not supported in v1"
