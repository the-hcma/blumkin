"""Google Gmail read skills (skill-shaped payloads)."""

from __future__ import annotations

import base64
import email.utils
import html as html_lib
import re
from datetime import UTC, date, datetime
from email.header import decode_header, make_header
from typing import Any, Literal

import icalendar
from googleapiclient.errors import HttpError

from blumkin.attachments import (
    existing_entry_names,
    prepare_download_directory,
    resolve_attachment_dest,
    resolve_single_download_dest,
    sanitize_attachment_filename,
    unique_filename,
    write_new_private_file,
)
from blumkin.config import BlumkinConfig, load_config
from blumkin.mail_sync import MailSyncResetError
from blumkin.prompt_injection import scan_mail_message
from blumkin.providers.google_auth import MAIL_READ_SCOPES, get_credentials
from blumkin.providers.google_http import build_api_service, execute
from blumkin.skills.mail import (
    MailAttachmentNotFoundError,
    MailFolderNotFoundError,
    MailMessageNotFoundError,
)
from blumkin.threaded_replies import LOOKUP_TOP

MailBodyType = Literal["html", "text"]

# Gmail exposes system labels that behave like mail folders; the rest (STARRED,
# IMPORTANT, CATEGORY_*, …) are views, not containers, so they are left out of
# `mail folders`. Values are the display names used by the Microsoft provider.
_FOLDER_SYSTEM_LABELS = {
    "DRAFT": "Drafts",
    "INBOX": "Inbox",
    "SENT": "Sent Items",
    "SPAM": "Junk Email",
    "TRASH": "Deleted Items",
}
# Bound the per-label count fan-out (one labels.get each). Mailboxes rarely have
# this many labels; a bigger set is truncated like the Microsoft folder walk.
_MAX_MAIL_FOLDERS = 300


async def mail_attachments_download(
    *,
    message_id: str,
    out: str,
    attachment_id: str | None = None,
    download_all: bool = False,
    config: BlumkinConfig | None = None,
) -> dict[str, Any]:
    mid = message_id.strip()
    if not mid:
        raise ValueError("--message-id is required")
    if not out.strip():
        raise ValueError("--out is required")
    if download_all == bool(attachment_id and attachment_id.strip()):
        raise ValueError("provide exactly one of --attachment-id or --all")
    cfg = config or load_config()
    service = _gmail_service(cfg)
    attachments = _attachment_parts(_full_message(service, mid).get("payload") or {})
    if download_all:
        out_path = prepare_download_directory(out)
        targets = list(attachments)
        used_names = existing_entry_names(out_path)
    else:
        aid = attachment_id.strip() if attachment_id else ""
        match = next(
            (item for item in attachments if aid in (item.get("id"), item.get("_fetch_id"))),
            None,
        )
        if match is None:
            raise MailAttachmentNotFoundError(f"attachment not found: {aid}")
        targets = [match]
        out_path = resolve_single_download_dest(out, match.get("name") or aid)
        used_names = set()
    saved: list[dict[str, Any]] = []
    for meta in targets:
        aid = str(meta["id"])
        content = _attachment_bytes(_attachment_data(service, mid, str(meta["_fetch_id"])))
        if download_all:
            filename = unique_filename(
                sanitize_attachment_filename(meta.get("name") or aid), used_names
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
    return {"message_id": mid, "saved": saved, "skipped": []}


async def mail_attachments_list(
    *,
    message_id: str,
    config: BlumkinConfig | None = None,
) -> dict[str, Any]:
    mid = message_id.strip()
    if not mid:
        raise ValueError("--id is required")
    cfg = config or load_config()
    service = _gmail_service(cfg)
    payload = _full_message(service, mid).get("payload") or {}
    return {"attachments": _attachment_entries(payload), "message_id": mid}


async def mail_folders(*, config: BlumkinConfig | None = None) -> dict[str, Any]:
    """List Gmail labels that behave as mail folders, with lag-prone message counts.

    ``total`` / ``unread`` come from ``labels.get`` (``messagesTotal`` /
    ``messagesUnread``), which trail the real mailbox; prove existence with
    ``mail list --folder`` / ``mail get``, not a zero count.
    """
    cfg = config or load_config()
    service = _gmail_service(cfg)
    listing = execute(service.users().labels().list(userId="me"))
    folders: list[dict[str, Any]] = []
    # users.labels.list is not paginated (it returns the whole label set), but
    # honor a nextPageToken defensively rather than claim completeness if one appears.
    truncated = bool(listing.get("nextPageToken"))
    for label in listing.get("labels") or []:
        label_id = label.get("id")
        if not isinstance(label_id, str):
            continue
        if label.get("type") == "system":
            path = _FOLDER_SYSTEM_LABELS.get(label_id)
            if path is None:
                continue
        else:
            path = str(label.get("name") or label_id)
        if len(folders) >= _MAX_MAIL_FOLDERS:
            truncated = True
            break
        # One label deleted mid-listing (404) or a transient error shouldn't sink
        # the whole listing — list the folder with unknown counts instead.
        try:
            detail = execute(service.users().labels().get(userId="me", id=label_id))
        except HttpError:
            detail = {}
        folders.append(
            {
                "id": label_id,
                "path": path,
                "total": detail.get("messagesTotal"),
                "unread": detail.get("messagesUnread"),
            }
        )
    folders.sort(key=lambda item: str(item["path"]).casefold())
    return {
        "counts_may_lag": True,
        "folders": folders,
        "limits": {"max_depth": None, "max_folders": _MAX_MAIL_FOLDERS},
        "truncated": truncated,
    }


async def mail_get(
    *,
    message_id: str,
    body_type: str = "text",
    config: BlumkinConfig | None = None,
) -> dict[str, Any]:
    if not message_id.strip():
        raise ValueError("--id is required")
    wanted = _parse_body_type(body_type)
    cfg = config or load_config()
    service = _gmail_service(cfg)
    mid = message_id.strip()
    try:
        raw = execute(service.users().messages().get(userId="me", id=mid, format="full"))
    except HttpError as exc:
        if _http_not_found(exc):
            raise MailMessageNotFoundError(f"message not found: {mid}") from exc
        raise
    return {"message": _message_detail(raw, wanted=wanted, service=service, message_id=mid)}


async def mail_inbox(
    *,
    top: int = 10,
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
    orderby: str | None = None,
    search: str | None = None,
    sender: str | None = None,
    since: datetime | None = None,
    subject: str | None = None,
    unread: bool = False,
    until: datetime | None = None,
    config: BlumkinConfig | None = None,
) -> dict[str, Any]:
    if top < 1:
        raise ValueError("--top must be >= 1")
    if top > 500:
        raise ValueError("--top must be <= 500 (Gmail maxResults limit)")
    label = None if folder is None else folder.strip()
    if folder is not None and not label:
        raise ValueError("--folder cannot be empty")
    if since is not None and until is not None and until <= since:
        raise ValueError("--until must be after --since")
    if orderby is not None:
        key = orderby.strip().lower()
        if key not in {"created", "received", "sent"}:
            raise ValueError("--orderby must be created, received, or sent")
        raise ValueError(
            "--orderby is not supported for provider=google yet "
            "(Gmail messages.list returns recency/relevance order only)"
        )
    cfg = config or load_config()
    service = _gmail_service(cfg)
    well_known = None if label is None else label.casefold()
    label_ids = _label_ids_for_folder(well_known)
    if label is not None and well_known not in _FOLDER_LABELS:
        raise MailFolderNotFoundError(f"mail folder not found: {label}")
    if label is not None and well_known in _FOLDER_LABELS and _FOLDER_LABELS[well_known] is None:
        raise MailFolderNotFoundError(
            f"mail folder {label!r} not supported for provider=google yet"
        )

    query = _build_gmail_query(
        search=search,
        sender=sender,
        since=since,
        subject=subject,
        unread=unread,
        until=until,
    )
    list_kwargs: dict[str, Any] = {"userId": "me", "maxResults": top}
    if label_ids:
        list_kwargs["labelIds"] = label_ids
    if query:
        list_kwargs["q"] = query
    listing = execute(service.users().messages().list(**list_kwargs))
    refs = listing.get("messages") or []
    items: list[dict[str, Any]] = []
    for ref in refs:
        mid = ref.get("id")
        if not mid:
            continue
        msg = execute(
            service.users()
            .messages()
            .get(userId="me", id=mid, format="metadata", metadataHeaders=_LIST_HEADERS)
        )
        items.append(_message_to_dict(msg))

    # Single capped page: nextPageToken means the match set continues — do not claim
    # exhaustiveness (mirrors Microsoft null semantics for a truncated top page).
    truncated = bool(listing.get("nextPageToken"))
    return {
        "filters": {
            "complete": None if truncated else True,
            "from": sender,
            "matched_locally": False,
            "scanned": None if truncated else len(items),
            "search": search,
            "since": _iso_z(since),
            "subject": subject,
            "unread": unread,
            "until": _iso_z(until),
        },
        "folder": well_known or label,
        "items": items,
        "orderby": None,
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
    """Inbox messages added since `state` (a Gmail history id), and the id to use next.

    With no `state` this only takes the mailbox's current history id: nothing is listed, since
    the caller scans the newest messages itself right after. With a saved history id it reads
    the `messageAdded` history of the INBOX label and fetches each new message once. A history
    id Gmail no longer has (404) or a history that never ends raises `MailSyncResetError`; the
    caller then rescans and takes a fresh id.
    """
    cfg = config or load_config()
    service = _gmail_service(cfg)
    if state is None:
        profile = execute(service.users().getProfile(userId="me"))
        history_id = str(profile.get("historyId") or "")
        if not history_id:
            raise MailSyncResetError("Expected Gmail to report a history id, got none")
        return {"items": [], "state": history_id}
    ids: list[str] = []
    latest = state
    page_token: str | None = None
    try:
        for _ in range(_HISTORY_MAX_PAGES):
            kwargs: dict[str, Any] = {
                "userId": "me",
                "startHistoryId": state,
                "historyTypes": ["messageAdded"],
                "labelId": "INBOX",
                "maxResults": 500,
            }
            if page_token:
                kwargs["pageToken"] = page_token
            page = execute(service.users().history().list(**kwargs))
            for entry in page.get("history") or []:
                for added in entry.get("messagesAdded") or []:
                    message = added.get("message") or {}
                    message_id = message.get("id")
                    labels = message.get("labelIds")
                    if not message_id or message_id in ids:
                        continue
                    if labels is not None and "INBOX" not in labels:
                        continue
                    ids.append(message_id)
            latest = str(page.get("historyId") or latest)
            page_token = page.get("nextPageToken")
            if not page_token:
                break
        else:
            raise MailSyncResetError("Expected Gmail to end the history read, got more pages")
    except HttpError as exc:
        if getattr(exc.resp, "status", None) == 404:
            raise MailSyncResetError("Gmail no longer has the saved history id") from exc
        raise
    items: list[dict[str, Any]] = []
    for message_id in ids:
        try:
            raw = execute(
                service.users()
                .messages()
                .get(userId="me", id=message_id, format="metadata", metadataHeaders=_LIST_HEADERS)
            )
        except HttpError as exc:
            if getattr(exc.resp, "status", None) == 404:
                continue  # deleted before it could be read
            raise
        items.append(_message_to_dict(raw))
    return {"items": items, "state": latest}


async def mail_search(
    *,
    query: str,
    top: int = 25,
    since: datetime | None = None,
    until: datetime | None = None,
    config: BlumkinConfig | None = None,
) -> dict[str, Any]:
    """Search the whole mailbox with a Gmail ``q=`` query (already mailbox-wide)."""
    q = query.strip()
    if not q:
        raise ValueError("--query is required")
    if top < 1:
        raise ValueError("--top must be >= 1")
    if top > 500:
        raise ValueError("--top must be <= 500 (Gmail maxResults limit)")
    if since is not None and until is not None and until <= since:
        raise ValueError("--until must be after --since")
    cfg = config or load_config()
    service = _gmail_service(cfg)
    gmail_q = _build_gmail_query(
        search=q, sender=None, since=since, subject=None, unread=False, until=until
    )
    listing = execute(service.users().messages().list(userId="me", maxResults=top, q=gmail_q))
    truncated = bool(listing.get("nextPageToken"))
    items: list[dict[str, Any]] = []
    for ref in listing.get("messages") or []:
        mid = ref.get("id")
        if not mid:
            continue
        msg = execute(
            service.users()
            .messages()
            .get(userId="me", id=mid, format="metadata", metadataHeaders=_LIST_HEADERS)
        )
        item = _message_to_dict(msg)
        item["folder"] = _folder_from_labels(msg.get("labelIds") or [])
        items.append(item)
    return {
        "query": q,
        "items": items,
        "count": len(items),
        # Gmail applies since/until server-side (after:/before:), so unlike the
        # Graph path there is no relevance-window caveat - just top truncation.
        "complete": not truncated,
        "since": _iso_z(since),
        "until": _iso_z(until),
    }


async def thread_candidates(*, query: str, config: BlumkinConfig) -> list[dict[str, Any]]:
    """Messages that could be the one a fresh draft is answering (issue #866).

    Read-only and bounded to ``LOOKUP_TOP``. The sender and every To, Cc and Bcc recipient of
    a message, other than the author, count as participants; drafts are left out by the query
    itself so they cannot fill the result limit, and Gmail already leaves out trash and spam.
    """
    service = _gmail_service(config)
    listing = execute(
        service.users()
        .messages()
        .list(userId="me", maxResults=LOOKUP_TOP, q=f"subject:({query}) -in:drafts")
    )
    refs = listing.get("messages") or []
    # The author is on every message they sent or received, so counting their own address would
    # make a draft that copies them match any mail with the same subject.
    profile = execute(service.users().getProfile(userId="me")) if refs else {}
    own = str(profile.get("emailAddress") or "").lower()
    candidates: list[dict[str, Any]] = []
    for ref in refs:
        mid = ref.get("id")
        if not mid:
            continue
        msg = execute(
            service.users()
            .messages()
            .get(userId="me", id=mid, format="metadata", metadataHeaders=_THREAD_HEADERS)
        )
        if set(msg.get("labelIds") or []) & {"DRAFT", "SPAM", "TRASH"}:
            continue
        headers = _header_map(msg)
        _name, sender = _parse_from(headers.get("from"))
        people = [sender] + [
            entry["email"]
            for key in ("to", "cc", "bcc")
            for entry in _parse_address_list(headers.get(key))
        ]
        candidates.append(
            {
                "id": msg.get("id"),
                "subject": _decode_header_value(headers.get("subject")),
                "participants": [
                    address for address in people if address and address.lower() != own
                ],
            }
        )
    return candidates


async def mail_thread(
    *,
    message_id: str,
    full: bool = False,
    body_type: str = "text",
    config: BlumkinConfig | None = None,
) -> dict[str, Any]:
    """List every message in the Gmail thread the given message belongs to, oldest first."""
    mid = message_id.strip()
    if not mid:
        raise ValueError("--id is required")
    wanted = _parse_body_type(body_type)
    cfg = config or load_config()
    service = _gmail_service(cfg)
    try:
        anchor = execute(service.users().messages().get(userId="me", id=mid, format="minimal"))
    except HttpError as exc:
        if _http_not_found(exc):
            raise MailMessageNotFoundError(f"message not found: {mid}") from exc
        raise
    thread_id = anchor.get("threadId")
    if not thread_id:
        raise MailMessageNotFoundError(f"message not found: {mid}")
    fmt = "full" if full else "metadata"
    kwargs: dict[str, Any] = {"userId": "me", "id": thread_id, "format": fmt}
    if not full:
        kwargs["metadataHeaders"] = _LIST_HEADERS
    thread = execute(service.users().threads().get(**kwargs))
    items: list[dict[str, Any]] = []
    for msg in thread.get("messages") or []:
        item = _message_to_dict(msg)
        if full:
            detail = _message_detail(
                msg, wanted=wanted, service=service, message_id=str(msg.get("id") or mid)
            )
            item["body"] = detail.get("body")
            item["body_type"] = detail.get("body_type", wanted)
            item["is_meeting_message"] = detail.get("is_meeting_message")
            item["meeting_message_type"] = detail.get("meeting_message_type")
            item["ical_uid"] = detail.get("ical_uid")
            item["organizer_email"] = detail.get("organizer_email")
            item["start"] = detail.get("start")
            item["end"] = detail.get("end")
        items.append(item)
    return {"conversation_id": thread_id, "items": items, "count": len(items)}


def _folder_from_labels(label_ids: list[str]) -> str | None:
    for label_id in label_ids:
        name = _FOLDER_SYSTEM_LABELS.get(label_id)
        if name:
            return name
    return "Archive" if "INBOX" not in label_ids else "Inbox"


_FOLDER_LABELS = {
    "archive": None,
    "deleteditems": "TRASH",
    "drafts": "DRAFT",
    "inbox": "INBOX",
    "junkemail": "SPAM",
    "outbox": None,
    "sentitems": "SENT",
}

_HISTORY_MAX_PAGES = 20
_LIST_HEADERS = ["From", "Subject", "To", "Cc", "Date"]
_THREAD_HEADERS = ["From", "Subject", "To", "Cc", "Bcc"]

_OUTBOUND_FOLDERS = frozenset({"drafts", "outbox", "sentitems"})


def _attachment_bytes(data: str) -> bytes:
    return base64.urlsafe_b64decode(data.encode() + b"=" * (-len(data) % 4))


def _attachment_data(service: Any, message_id: str, attachment_id: str) -> str:
    fetched = execute(
        service.users()
        .messages()
        .attachments()
        .get(userId="me", messageId=message_id, id=attachment_id)
    )
    data = fetched.get("data")
    if not isinstance(data, str):
        raise MailAttachmentNotFoundError(f"attachment not found: {attachment_id}")
    return data


def _attachment_entries(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """The attachments as callers see them: no private bookkeeping keys."""
    return [
        {key: value for key, value in entry.items() if not key.startswith("_")}
        for entry in _attachment_parts(payload)
    ]


def _attachment_parts(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Every attachment part, with `_fetch_id` (Gmail's attachmentId for this fetch) kept.

    Gmail issues a new `attachmentId` on every fetch of the same message, so the listed `id`
    is the MIME `partId`, which is stable, and the raw id is only used to fetch the bytes
    from the same response.
    """
    out: list[dict[str, Any]] = []
    _collect_attachment_parts(payload, out)
    return out


def _body_from_payload(
    payload: dict[str, Any], *, wanted: MailBodyType
) -> tuple[str | None, MailBodyType]:
    html_parts: list[str] = []
    text_parts: list[str] = []
    _collect_bodies(payload, html_parts=html_parts, text_parts=text_parts)
    if wanted == "html":
        if html_parts:
            return "".join(html_parts), "html"
        if text_parts:
            return html_lib.escape("\n".join(text_parts)), "html"
        return None, "html"
    if text_parts:
        return "\n".join(text_parts), "text"
    if html_parts:
        return _html_to_text("".join(html_parts)), "text"
    return None, "text"


def _build_gmail_query(
    *,
    search: str | None,
    sender: str | None,
    since: datetime | None,
    subject: str | None,
    unread: bool,
    until: datetime | None,
) -> str | None:
    parts: list[str] = []
    if search:
        parts.append(search.strip())
    if sender:
        parts.append(f"from:{_gmail_phrase(sender.strip())}")
    if subject:
        parts.append(f"subject:{_gmail_phrase(subject.strip())}")
    if unread:
        parts.append("is:unread")
    if since is not None:
        parts.append(f"after:{int(since.astimezone(UTC).timestamp())}")
    if until is not None:
        parts.append(f"before:{int(until.astimezone(UTC).timestamp())}")
    return " ".join(parts) if parts else None


def _collect_attachment_parts(part: dict[str, Any], out: list[dict[str, Any]]) -> None:
    body = part.get("body") or {}
    attachment_id = body.get("attachmentId")
    if isinstance(attachment_id, str) and attachment_id:
        headers = {
            str(h.get("name") or "").casefold(): str(h.get("value") or "")
            for h in (part.get("headers") or [])
            if isinstance(h, dict)
        }
        mime = str(part.get("mimeType") or "application/octet-stream")
        # filename is optional on Content-Disposition (RFC 2183); Gmail still
        # gives the part an attachmentId, so surface it under a fallback name
        # rather than dropping it silently.
        part_id = part.get("partId")
        has_part_id = isinstance(part_id, str) and bool(part_id)
        stable_id = part_id if has_part_id else attachment_id
        filename = str(part.get("filename") or "").strip() or (
            f"attachment-{part_id}" if has_part_id else attachment_id
        )
        out.append(
            {
                "_fetch_id": attachment_id,
                "attachment_type": mime,
                "content_type": mime,
                "id": stable_id,
                "is_inline": _is_inline_disposition(headers.get("content-disposition", ""))
                or "content-id" in headers,
                "name": filename,
                "size": body.get("size"),
                "skipped": False,
            }
        )
    for child in part.get("parts") or []:
        if isinstance(child, dict):
            _collect_attachment_parts(child, out)


def _collect_bodies(
    payload: dict[str, Any],
    *,
    html_parts: list[str],
    text_parts: list[str],
) -> None:
    mime = str(payload.get("mimeType") or "")
    body = payload.get("body") or {}
    data = body.get("data")
    if data and mime == "text/plain":
        text_parts.append(_decode_b64url(data))
    elif data and mime == "text/html":
        html_parts.append(_decode_b64url(data))
    for part in payload.get("parts") or []:
        if isinstance(part, dict):
            _collect_bodies(part, html_parts=html_parts, text_parts=text_parts)


def _decode_b64url(data: str) -> str:
    padded = data + "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(padded.encode()).decode("utf-8", errors="replace")


def _decode_header_value(raw: str | None) -> str | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        return str(make_header(decode_header(text)))
    except Exception:
        return text


def _full_message(service: Any, message_id: str) -> dict[str, Any]:
    try:
        return execute(service.users().messages().get(userId="me", id=message_id, format="full"))
    except HttpError as exc:
        if _http_not_found(exc):
            raise MailMessageNotFoundError(f"message not found: {message_id}") from exc
        raise


def _gmail_phrase(value: str) -> str:
    """Quote a Gmail operator value so multi-word phrases stay atomic."""
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _gmail_service(cfg: BlumkinConfig) -> Any:
    creds = get_credentials(cfg, allow_interactive=False, required_scopes=MAIL_READ_SCOPES)
    return build_api_service("gmail", "v1", creds=creds, config=cfg)


def _header_list(msg: dict[str, Any]) -> list[dict[str, str]]:
    """Preserve duplicate header names in payload order (e.g. Authentication-Results)."""
    headers = ((msg.get("payload") or {}).get("headers")) or []
    out: list[dict[str, str]] = []
    for item in headers:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "")
        value = item.get("value")
        if name and value is not None:
            out.append({"name": name, "value": str(value)})
    return out


def _header_map(msg: dict[str, Any]) -> dict[str, str]:
    # Last-wins map for fields that are single-valued (From, Subject, …).
    out: dict[str, str] = {}
    for item in _header_list(msg):
        out[item["name"].casefold()] = item["value"]
    return out


def _html_to_text(value: str) -> str:
    text = re.sub(r"(?is)<(script|style).*?>.*?</\1>", "", value)
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    # Block-level ends -> a newline, so a rendered Markdown body (headings, list
    # items, table rows) reads as lines in the text/plain alternative instead of
    # one run-together string.
    text = re.sub(r"(?i)</(p|li|h[1-6]|tr|blockquote|pre|div)>|<hr\s*/?>", "\n", text)
    text = re.sub(r"(?s)<.*?>", "", text)
    text = html_lib.unescape(text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _http_not_found(exc: HttpError) -> bool:
    status = getattr(exc.resp, "status", None) if getattr(exc, "resp", None) else None
    return status == 404


def _is_inline_disposition(content_disposition: str) -> bool:
    """True when the Content-Disposition *directive* (not the whole header) is inline.

    A plain substring check would misclassify e.g. ``attachment; filename="inline-report.pdf"``.
    """
    directive = content_disposition.split(";", 1)[0].strip().casefold()
    return directive == "inline"


def _iso_z(value: datetime | None) -> str | None:
    if value is None:
        return None
    moment = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _label_ids_for_folder(well_known: str | None) -> list[str] | None:
    if well_known is None:
        return None
    label = _FOLDER_LABELS.get(well_known)
    if label is None:
        return None
    return [label]


def _calendar_part_bytes(service: Any, message_id: str, part: dict[str, Any]) -> bytes:
    """Decode an iTIP part's body, fetching it as an attachment when Gmail didn't
    inline it.

    Gmail normally inlines a small ``text/calendar`` part's bytes in
    ``body.data``, but an Outlook/Exchange-originated invite can arrive with
    ``Content-Disposition: attachment`` instead, in which case Gmail only sets
    ``body.attachmentId`` and leaves ``body.data`` empty — the same shape this
    module already fetches via ``_attachment_data`` for every other attachment.
    """
    body = part.get("body") or {}
    data = body.get("data")
    if isinstance(data, str) and data:
        return _attachment_bytes(data)
    attachment_id = body.get("attachmentId")
    if isinstance(attachment_id, str) and attachment_id:
        try:
            fetched = _attachment_data(service, message_id, attachment_id)
        except MailAttachmentNotFoundError, HttpError:
            # Metadata is a courtesy read here, not a hard requirement: report
            # "meeting, RSVP unknown" rather than failing the whole message
            # read over a vanished/expired attachment or a transient Google
            # API error (404/403/5xx all surface as HttpError from `execute`).
            return b""
        return _attachment_bytes(fetched)
    return b""


def _find_calendar_part(payload: dict[str, Any]) -> dict[str, Any] | None:
    """Depth-first search for an inline ``text/calendar`` MIME part (iTIP)."""
    if str(payload.get("mimeType") or "").casefold() == "text/calendar":
        return payload
    for part in payload.get("parts") or []:
        if not isinstance(part, dict):
            continue
        found = _find_calendar_part(part)
        if found is not None:
            return found
    return None


def _ics_datetime_to_iso(value: Any) -> str | None:
    """Render an icalendar `DTSTART`/`DTEND` value as an ISO 8601 string.

    `icalendar` already resolves a `TZID`-qualified value against the ICS
    body's own `VTIMEZONE` block (falling back to the IANA database), so this
    only has to convert what it hands back: a `date` (an all-day `VALUE=DATE`)
    or an aware/naive `datetime`. A naive value (RFC 5545's "floating" time,
    with no `TZID` and no trailing ``Z``) is returned as-is since there is no
    zone to resolve it against.
    """
    if isinstance(value, datetime):
        return _iso_z(value) if value.tzinfo is not None else value.strftime("%Y-%m-%dT%H:%M:%S")
    if isinstance(value, date):
        return value.strftime("%Y-%m-%d")
    return None


# Only these methods are an invite/RSVP this tool understands well enough to
# tag as a meeting message; e.g. PUBLISH is a plain calendar broadcast with no
# response expected, so a part with no METHOD (or an unrecognized one) is
# reported as "not a meeting message" rather than guessed at.
_ICS_KNOWN_METHODS = frozenset({"CANCEL", "REPLY", "REQUEST"})
# Named to line up with Graph's `meetingMessageType` values so a caller sees the
# same vocabulary regardless of provider.
_ICS_METHOD_TO_TYPE = {
    "REQUEST": "meetingRequest",
    "CANCEL": "meetingCancelled",
}
_ICS_PARTSTAT_TO_TYPE = {
    "ACCEPTED": "meetingAccepted",
    "DECLINED": "meetingDeclined",
    "TENTATIVE": "meetingTenativelyAccepted",
}


def _not_a_meeting() -> dict[str, Any]:
    return {
        "end": None,
        "ical_uid": None,
        "is_meeting_message": False,
        "meeting_message_type": None,
        "organizer_email": None,
        "start": None,
    }


def _meeting_fields_from_payload(
    payload: dict[str, Any], *, service: Any, message_id: str
) -> dict[str, Any]:
    """Meeting-invite metadata parsed from an inline ``text/calendar`` MIME part.

    Gmail has no first-class "this is a meeting request" field like Graph's
    eventMessage/meetingMessageType, so this looks for the iTIP part Google
    Calendar attaches to invites/updates/cancellations/replies and reads
    METHOD (and, for a REPLY, the attendee's PARTSTAT) out of the parsed ICS
    body via `icalendar`, which handles RFC 5545 line-folding and `VTIMEZONE`
    resolution rather than this module hand-rolling either. Requires the
    ``full`` message format — a ``metadata``-format message has no MIME parts
    to inspect, so this always reports "not a meeting" there.
    """
    part = _find_calendar_part(payload)
    if part is None:
        return _not_a_meeting()
    try:
        raw = _calendar_part_bytes(service, message_id, part)
        calendar = icalendar.Calendar.from_ical(raw) if raw else None
    except ValueError:
        # A part we can't base64-decode or parse as a calendar (malformed,
        # truncated, or otherwise not valid ICS) is the same "we know it's a
        # meeting, not its details" situation as an unfetchable attachment —
        # this is sender-controlled data, so a merely odd part shouldn't fail
        # the whole message read.
        calendar = None
    if calendar is None:
        # Either we found a text/calendar part — Gmail (or the sender) marked
        # this a meeting message — but couldn't fetch/decode/parse its body
        # (a gone or transient-error attachment, or malformed ICS). Report
        # "meeting, RSVP unknown" rather than silently dropping the meeting
        # flag over an unrelated I/O or parse error.
        return {**_not_a_meeting(), "is_meeting_message": True}
    method = str(calendar.get("METHOD") or "").upper() or None
    if method not in _ICS_KNOWN_METHODS:
        # No METHOD, or an unsupported one (e.g. PUBLISH is a broadcast with no
        # response expected) — don't tag this as a meeting message we understand.
        return _not_a_meeting()
    meeting_message_type = _ICS_METHOD_TO_TYPE.get(method)
    event = next(iter(calendar.walk("VEVENT")), None)
    if event is None:
        return {
            **_not_a_meeting(),
            "is_meeting_message": True,
            "meeting_message_type": meeting_message_type,
        }
    if method == "REPLY":
        attendee = event.get("ATTENDEE")
        first = (attendee[0] if isinstance(attendee, list) else attendee) if attendee else None
        partstat = str(first.params.get("PARTSTAT") or "").upper() if first is not None else ""
        meeting_message_type = _ICS_PARTSTAT_TO_TYPE.get(partstat, meeting_message_type)
    organizer = event.get("ORGANIZER")
    organizer_value = str(organizer) if organizer else None
    organizer_email = (
        organizer_value[len("mailto:") :]
        if organizer_value and organizer_value.casefold().startswith("mailto:")
        else organizer_value
    )
    uid = event.get("UID")
    return {
        "is_meeting_message": True,
        "meeting_message_type": meeting_message_type,
        # Google Calendar's event.iCalUID matches this 1:1 — a future
        # `calendar` lookup by iCalUID can resolve it to an event id without a
        # second Gmail round trip.
        "ical_uid": str(uid) if uid else None,
        "organizer_email": organizer_email,
        "start": _ics_datetime_to_iso(getattr(event.get("DTSTART"), "dt", None)),
        "end": _ics_datetime_to_iso(getattr(event.get("DTEND"), "dt", None)),
    }


def _message_detail(
    msg: dict[str, Any], *, wanted: MailBodyType, service: Any, message_id: str | None = None
) -> dict[str, Any]:
    headers = _header_map(msg)
    from_name, from_email = _parse_from(headers.get("from"))
    payload = msg.get("payload") or {}
    body, body_type = _body_from_payload(payload, wanted=wanted)
    label_ids = set(msg.get("labelIds") or [])
    received = _ms_to_iso(msg.get("internalDate"))
    sent = _parse_date_header(headers.get("date")) or received
    subject = _decode_header_value(headers.get("subject"))
    return {
        "attachments": _attachment_entries(payload),
        "body": body,
        "body_preview": msg.get("snippet"),
        "body_type": body_type,
        "cc": _parse_address_list(headers.get("cc")),
        "conversation_id": msg.get("threadId"),
        "created": received,
        "from_email": from_email,
        "from_name": from_name,
        "has_attachments": _payload_has_attachments(payload),
        "id": msg.get("id"),
        "headers": _header_list(msg),
        "injection_warning": scan_mail_message(body=body, subject=subject),
        "internet_message_id": headers.get("message-id"),
        "is_draft": "DRAFT" in label_ids,
        "is_read": "UNREAD" not in label_ids,
        "received": received,
        "sent": sent,
        "subject": subject,
        "to": _parse_address_list(headers.get("to")),
        "web_link": None,
        **_meeting_fields_from_payload(
            payload, service=service, message_id=message_id or str(msg.get("id") or "")
        ),
    }


def _message_to_dict(msg: dict[str, Any]) -> dict[str, Any]:
    headers = _header_map(msg)
    from_name, from_email = _parse_from(headers.get("from"))
    label_ids = set(msg.get("labelIds") or [])
    received = _ms_to_iso(msg.get("internalDate"))
    sent = _parse_date_header(headers.get("date")) or received
    to_addrs = _parse_address_list(headers.get("to"))
    return {
        "body_html": None,
        "body_preview": msg.get("snippet"),
        "body_text": None,
        "created": received,
        "from_email": from_email,
        "from_name": from_name,
        # metadata format has headers only — attachment presence unknown
        "has_attachments": None,
        "id": msg.get("id"),
        "is_read": "UNREAD" not in label_ids,
        "received": received,
        "sent": sent,
        "subject": _decode_header_value(headers.get("subject")),
        "to_email": to_addrs[0]["email"] if to_addrs else None,
        "to": to_addrs,
        "cc": _parse_address_list(headers.get("cc")),
        # metadata format has no MIME parts, so meeting detection is unavailable
        # here — same limitation Graph's list endpoints have for `linked_event_id`.
        "is_meeting_message": None,
        "meeting_message_type": None,
        "ical_uid": None,
        "organizer_email": None,
        "start": None,
        "end": None,
    }


def _ms_to_iso(raw: Any) -> str | None:
    if raw is None:
        return None
    try:
        ms = int(raw)
    except TypeError, ValueError:
        return None
    return datetime.fromtimestamp(ms / 1000.0, tz=UTC).isoformat()


def _parse_address_list(raw: str | None) -> list[dict[str, str | None]]:
    if not raw:
        return []
    out: list[dict[str, str | None]] = []
    for name, addr in email.utils.getaddresses([raw]):
        if not addr:
            continue
        out.append({"email": addr, "name": name or None})
    return out


def _parse_body_type(raw: str) -> MailBodyType:
    label = raw.strip().lower()
    if label not in {"html", "text"}:
        raise ValueError("--body-type must be 'html' or 'text'")
    return label  # type: ignore[return-value]


def _parse_date_header(raw: str | None) -> str | None:
    if not raw:
        return None
    try:
        dt = email.utils.parsedate_to_datetime(raw)
    except Exception:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat()


def _parse_from(raw: str | None) -> tuple[str | None, str | None]:
    if not raw:
        return None, None
    name, addr = email.utils.parseaddr(raw)
    return (name or None), (addr or None)


def _payload_has_attachments(payload: dict[str, Any]) -> bool:
    """True when any MIME part looks like a file attachment (not body text)."""
    filename = str(payload.get("filename") or "").strip()
    body = payload.get("body") or {}
    if filename or body.get("attachmentId"):
        return True
    for part in payload.get("parts") or []:
        if isinstance(part, dict) and _payload_has_attachments(part):
            return True
    return False
