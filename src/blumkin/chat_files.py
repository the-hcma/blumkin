"""Files attached to a Teams chat message (issue #863, part 2).

``chat draft --attach FILE`` only checks and lists the files: nothing is uploaded and no one is
told. ``chat send --yes`` uploads each file to the sender's OneDrive, gives exactly the chat's
members read-only access (no sharing link anyone could open, no invitation mail), and posts the
message with a reference to each file.

A failed upload, or a failed share, stops before the message is posted, so nothing reaches the
chat. The files already uploaded then stay in the sender's OneDrive (any already shared with the
chat's members stay shared, though nothing was posted); a retry of the same draft reuses them
instead of uploading again.
"""

from __future__ import annotations

import html as html_lib
import re
from collections.abc import Sequence
from typing import Any

from msgraph.generated.models.body_type import BodyType
from msgraph.generated.models.chat_message_attachment import ChatMessageAttachment
from msgraph.generated.models.item_body import ItemBody
from msgraph.generated.models.o_data_errors.o_data_error import ODataError

from blumkin.compose_state import composed_content, record_composed
from blumkin.config import BlumkinConfig
from blumkin.output import sanitize_terminal

#: Where the files go in the sender's OneDrive (the folder Teams itself uses for chat files).
CHAT_FILES_FOLDER = "Microsoft Teams Chat Files"

#: Most files one message may carry.
MAX_ATTACHMENTS = 10

_DOCS_SCOPES_HINT = (
    "Set docs_scopes = true in config.toml (Files.ReadWrite), delete the token cache and auth "
    "record, then run `blumkin auth login`. Nothing was composed."
)


_GUID = re.compile(r"[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}")


class ChatFilesError(ValueError):
    """The files cannot be attached, or cannot be shared with the chat."""


def attachment_plan(files: Sequence[str] | None, *, config: BlumkinConfig) -> list[dict[str, Any]]:
    """Check each local file now and describe it; nothing is read beyond its size and time.

    Refuses before a draft exists when the sign-in cannot upload, a file is unusable (missing,
    not a regular file, a credential, too large, a name OneDrive refuses), two share a name, or
    there are too many.
    """
    from blumkin.providers.microsoft_drive import check_onedrive_name
    from blumkin.skills.drive import resolve_upload_source
    from blumkin.skills.errors import ScopeAddonDisabledError

    # A blank argument is kept (not dropped), so it is refused below instead of being sent as text.
    paths = [str(path) for path in files or []]
    if not paths:
        return []
    if not getattr(config, "docs_scopes", False):
        raise ScopeAddonDisabledError(
            "--attach uploads each file to your OneDrive, which needs docs_scopes = true "
            "(Files.ReadWrite); nothing was composed.",
            hint=_DOCS_SCOPES_HINT,
        )
    if len(paths) > MAX_ATTACHMENTS:
        raise ChatFilesError(
            f"a message can carry at most {MAX_ATTACHMENTS} files, got {len(paths)}"
        )
    denied = [config.google_oauth_client_file] if config.google_oauth_client_file else []
    plan: list[dict[str, Any]] = []
    seen: set[str] = set()
    for path in paths:
        with resolve_upload_source(
            path, name=None, mime_type=None, config_dir=config.config_dir, denied=denied
        ) as source:
            check_onedrive_name(source.name)
            key = source.name.casefold()
            if key in seen:
                raise ChatFilesError(
                    f"two files are both named {source.name!r}; rename one so they differ"
                )
            seen.add(key)
            plan.append(
                {
                    "mime_type": source.mime_type,
                    "mtime_ns": source.mtime_ns,
                    "name": source.name,
                    "path": str(source.path),
                    "size": source.size,
                }
            )
    return plan


def attachment_lines(plan: Sequence[dict[str, Any]]) -> list[str]:
    """Human lines for a draft: the files, their sizes, and who will be able to open them."""
    if not plan:
        return []
    lines = [f"  attachments ({len(plan)}), uploaded to your OneDrive on send:"]
    for item in plan:
        lines.append(f"    - {sanitize_terminal(str(item.get('name')))} ({item.get('size')} bytes)")
    lines.append(
        "  on send, each file is shared read-only with the members of the chat (no link anyone "
        "else could use)"
    )
    return lines


def etag_guid(etag: Any) -> str | None:
    """The GUID in a drive item's eTag (``"{GUID},3"``); Teams uses it as the attachment id."""
    found = _GUID.search(str(etag or ""))
    return found.group(0).lower() if found else None


def message_with_files(
    body: ItemBody, uploaded: Sequence[dict[str, Any]]
) -> tuple[ItemBody, list[ChatMessageAttachment]]:
    """The body with one ``<attachment>`` tag per file (as HTML), and the attachments to send."""
    content = str(body.content or "")
    if body.content_type != BodyType.Html:
        content = html_lib.escape(content, quote=False).replace("\r\n", "\n").replace("\n", "<br>")
    attachments: list[ChatMessageAttachment] = []
    tags: list[str] = []
    for item in uploaded:
        attachment_id = str(item["attachment_id"])
        attachments.append(
            ChatMessageAttachment(
                id=attachment_id,
                content_type="reference",
                content_url=str(item["web_url"]),
                name=str(item["name"]),
            )
        )
        tags.append(f'<attachment id="{attachment_id}"></attachment>')
    joined = content + ("<br>" if content else "") + "".join(tags)
    return ItemBody(content=joined, content_type=BodyType.Html), attachments


async def share_with_members(
    client: Any, chat_id: str, uploaded: Sequence[dict[str, Any]], *, config: BlumkinConfig
) -> None:
    """Give every other member of the chat read-only access to each uploaded file.

    Refuses, before anything is shared, when a member cannot be named by directory id (so the
    file would not reach them) or the member list is too long to read in one page.
    """
    from blumkin.providers.microsoft_drive import drive_grant_read

    me = await client.me.get()
    own = str(getattr(me, "id", "") or "")
    members = await client.chats.by_chat_id(chat_id).members.get()
    rows = list(getattr(members, "value", None) or [])
    if getattr(members, "odata_next_link", None):
        raise ChatFilesError(
            "this chat has too many members to share a file with them one by one; "
            "send the file another way"
        )
    ids: list[str] = []
    for member in rows:
        user_id = str(getattr(member, "user_id", "") or "")
        if not user_id:
            name = getattr(member, "display_name", None) or "a member"
            raise ChatFilesError(
                f"{name} cannot be given access to the files (no directory id), so nothing was "
                "shared or posted"
            )
        if user_id != own:
            ids.append(user_id)
    if not ids:
        raise ChatFilesError("no other member of the chat to share the files with")
    for item in uploaded:
        try:
            await drive_grant_read(item_id=str(item["id"]), user_ids=ids, config=config)
        except ODataError as err:
            if getattr(err, "response_status_code", None) == 401:
                raise
            reason = getattr(getattr(err, "error", None), "message", None) or "Graph refused it"
            raise ChatFilesError(
                f"could not share {item.get('name')!r} with the chat's members ({reason}); "
                "nothing was posted. Files shared before this one, and possibly this one for "
                "some members, may already be shared; check the sharing in your OneDrive"
            ) from err


async def upload_files(
    plan: Sequence[dict[str, Any]], *, draft_id: str, config: BlumkinConfig
) -> list[dict[str, Any]]:
    """Upload each planned file to OneDrive (once per draft); returns what each became.

    A file that changed since the draft was composed is refused, and the file that was checked
    is the one uploaded. Files already uploaded for this draft by an earlier try are reused, so a
    retry never uploads (or conflicts) twice: they are found in the draft's own folder even when
    the earlier try was cut off before it could note them (a dropped answer), as long as the name
    and size are the drafted ones. That folder is the sender's own, so a file there is theirs.
    """
    from blumkin.providers.microsoft_drive import drive_upload
    from blumkin.skills.drive import DriveUploadError, resolve_upload_source

    key = f"{draft_id}-uploaded-files"
    known = composed_content(config, key)
    done: dict[str, dict[str, Any]] = {}
    if isinstance(known, dict):
        done = {str(item["name"]): item for item in known.get("items") or []}
    folder = f"{CHAT_FILES_FOLDER}/blumkin-{draft_id.rsplit('-', 1)[-1][:12]}"
    present: dict[str, dict[str, Any]] | None = None
    for item in plan:
        name = str(item["name"])
        if name in done:
            # A recorded upload is checked against what is in OneDrive now, so a file replaced
            # since the earlier try is not shared and posted under the old size.
            if present is None:
                present = await _folder_listing(folder, config)
            row = present.get(name)
            if row and row.get("id") == done[name]["id"] and row.get("size") == item["size"]:
                continue
            del done[name]
        # The file is opened and checked once, here, and that open file is the one uploaded, so
        # the bytes sent are the bytes that matched the draft.
        source = resolve_upload_source(
            str(item["path"]),
            name=name,
            mime_type=str(item["mime_type"]),
            config_dir=config.config_dir,
            denied=[config.google_oauth_client_file] if config.google_oauth_client_file else [],
        )
        try:
            if source.size != item["size"] or source.mtime_ns != item["mtime_ns"]:
                raise DriveUploadError(
                    f"{name!r} changed since the draft was composed; draft the message again"
                )
            if present is None:
                present = await _folder_listing(folder, config)
            row = present.get(name)
            if row is not None:
                source.close()  # an earlier try already put it there
                if row.get("size") != item["size"]:
                    raise DriveUploadError(
                        f"{name!r} is already in {folder!r} in your OneDrive but is not the "
                        "drafted file; remove it there or draft the message again"
                    )
                uploaded = row
            else:
                uploaded = (
                    await drive_upload(source=source, folder=folder, name=name, config=config)
                )["item"]
        except BaseException:
            source.close()
            raise
        if uploaded.get("size") != item["size"] or not uploaded.get("id"):
            raise DriveUploadError(
                f"{name!r} was uploaded, but not as the file that was drafted; nothing was "
                "posted. Check your OneDrive and draft the message again"
            )
        guid = etag_guid(uploaded.get("etag"))
        if not uploaded.get("web_url") or guid is None:
            raise DriveUploadError(
                f"OneDrive gave no link or version id for {name!r}, which Teams needs to show the "
                "file; nothing was posted"
            )
        done[name] = {
            "attachment_id": guid,
            "id": uploaded["id"],
            "name": name,
            "size": uploaded["size"],
            "web_url": uploaded["web_url"],
        }
        record_composed(config, key, content={"items": list(done.values())})
    return [done[str(item["name"])] for item in plan]


async def _folder_listing(folder: str, config: BlumkinConfig) -> dict[str, dict[str, Any]]:
    """The files in the draft's own upload folder, by name (the folder is created if missing)."""
    from blumkin.providers.microsoft_drive import drive_list, drive_mkdir

    await drive_mkdir(path=folder, config=config)
    listing = await drive_list(folder=folder, top=100, config=config)
    return {str(row.get("name")): row for row in listing["items"]}
