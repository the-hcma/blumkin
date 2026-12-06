"""List and create folders in the Files of a Teams channel (issue #874).

A channel's Files live in a SharePoint document library (for a private or shared channel, in
the channel's own site). Graph gives its drive through
``/teams/{team}/channels/{channel}/filesFolder``; the folder tree is then read and written
through ``/drives/{drive}/items/...``. Both need ``Files.ReadWrite.All`` (the
``channel_files_scopes`` toggle), which may need tenant admin consent (depending on the
tenant's policy), so a refusal names the scope and the next step instead of a bare "Access denied".
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from kiota_abstractions.method import Method
from kiota_abstractions.request_information import RequestInformation
from msgraph.generated.models.conversation_member_collection_response import (
    ConversationMemberCollectionResponse as _MembersPage,
)
from msgraph.generated.models.drive_item import DriveItem
from msgraph.generated.models.drive_item_collection_response import DriveItemCollectionResponse
from msgraph.generated.models.folder import Folder
from msgraph.generated.models.o_data_errors.o_data_error import ODataError
from msgraph.generated.models.permission_collection_response import (
    PermissionCollectionResponse as _PermissionsPage,
)

from blumkin.config import BlumkinConfig, load_config
from blumkin.graph import create_graph_client, single_attempt
from blumkin.skills.channel import _AUDIENCE, _resolve_channel, _resolve_team
from blumkin.skills.drive import split_path
from blumkin.skills.errors import ChannelAccessError, FolderExistsError, ScopeAddonDisabledError

_BASE = "https://graph.microsoft.com/v1.0"
_ERROR_MAP: dict[str, Any] = {"4XX": ODataError, "5XX": ODataError}
_FILES_FOLDER_URL = _BASE + "/teams/{team}/channels/{channel}/filesFolder"
_FOLDER_ROOT_URL = _BASE + "/drives/{drive}/items/{root}/children"
_FOLDER_PATH_URL = _BASE + "/drives/{drive}/items/{root}:/{+path}:/children"
_ITEM_PATH_URL = _BASE + "/drives/{drive}/items/{root}:/{+path}"
_ITEM_URL = _BASE + "/drives/{drive}/items/{item}"
_MEMBERS_URL = _BASE + "/teams/{team}/channels/{channel}/members?%24top=100"
_MAX_MEMBER_PAGES = 20
_PAGE = 200
_PERMISSIONS_URL = _BASE + "/drives/{drive}/items/{item}/permissions"

_FILES_SCOPE = "Files.ReadWrite.All"
_FILES_HINT = (
    "Set channel_files_scopes = true in config.toml once Files.ReadWrite.All is consented to "
    "(your tenant may need an admin for that), delete the token cache and auth record, then "
    "run `blumkin auth login`. If your profile's app cannot be granted it (a Microsoft-owned "
    "app such as the Azure CLI cannot, AADSTS65002), use an app registration of your own for "
    "this profile."
)
_NOT_CONFIRMED = (
    "could not confirm that the folder inherits the channel's permissions; check who it is "
    "shared with"
)
_SHARING_WARNING = "Members of the channel can edit and delete each other's files in this folder."


async def channel_files_list(
    *,
    team: str,
    channel: str,
    path: str | None = None,
    drive_id: str | None = None,
    config: BlumkinConfig | None = None,
) -> dict[str, Any]:
    """The files and folders directly under ``path`` (the channel's root when omitted)."""
    segments = _segments(path)
    cfg = config or load_config()
    client = create_graph_client(cfg)
    resolved_team, resolved_channel = await _resolve(client, team, channel)
    drive, root = await _files_root(client, resolved_team, resolved_channel, drive_id)
    where = {"drive": drive, "root": root}
    if segments:
        url, params = _FOLDER_PATH_URL, {**where, "path": _encoded(segments)}
    else:
        url, params = _FOLDER_ROOT_URL, where
    items: list[DriveItem] = []
    request = RequestInformation(Method.GET, f"{url}?%24top={_PAGE}", params)
    while True:
        page = await _send(
            client,
            request,
            DriveItemCollectionResponse,
            what=f"listing {'/'.join(segments) or 'the root'!r} in the Files of "
            f"{resolved_channel['name']!r}",
            channel=resolved_channel,
            missing=("/".join(segments) or None) if segments else None,
        )
        if page is None:
            break
        items.extend(page.value or [])
        if not page.odata_next_link:
            break
        request = RequestInformation(Method.GET, page.odata_next_link, {})
    return {
        "channel": resolved_channel,
        "drive_id": drive,
        "items": [_item(entry) for entry in items],
        "path": "/".join(segments),
        "team": resolved_team,
    }


async def channel_files_mkdir(
    *,
    team: str,
    channel: str,
    path: str,
    drive_id: str | None = None,
    config: BlumkinConfig | None = None,
) -> dict[str, Any]:
    """Create one folder; the parent must exist and a folder already there is refused."""
    segments = _segments(path)
    if not segments:
        raise ValueError("--path must name the folder to create")
    cfg = config or load_config()
    client = create_graph_client(cfg)
    resolved_team, resolved_channel = await _resolve(client, team, channel)
    drive, root = await _files_root(client, resolved_team, resolved_channel, drive_id)
    parent, name = segments[:-1], segments[-1]
    if parent:
        url, params = _FOLDER_PATH_URL, {"drive": drive, "root": root, "path": _encoded(parent)}
    else:
        url, params = _FOLDER_ROOT_URL, {"drive": drive, "root": root}
    # `fail`, so a folder (or file) of that name is never replaced or renamed behind the back.
    body = DriveItem(name=name, folder=Folder())
    body.additional_data = {"@microsoft.graph.conflictBehavior": "fail"}
    request = RequestInformation(Method.POST, url, params)
    # One attempt: the client's retry after a 504 would re-send a create that may have worked,
    # and the 409 it then gets would wrongly read as "already existed, nothing changed".
    request.add_request_options(single_attempt().options)
    request.set_content_from_parsable(client.request_adapter, "application/json", body)
    channel_name = resolved_channel["name"]
    shown = "/".join(segments)
    try:
        created = await client.request_adapter.send_async(request, DriveItem, _ERROR_MAP)
    except ODataError as err:
        status = getattr(err, "response_status_code", None)
        if status == 409:
            raise FolderExistsError(
                f"{'/'.join(segments)!r} already exists in the Files of {channel_name!r}; "
                "nothing was changed"
            ) from err
        if status == 404 and parent:
            raise LookupError(
                f"the parent folder {'/'.join(parent)!r} does not exist in the Files of "
                f"{channel_name!r}; create it first"
            ) from err
        if status is not None and int(status) >= 500:
            raise RuntimeError(_uncertain(shown, channel_name)) from err
        raise _refusal(err, what=f"creating {shown!r}", channel=resolved_channel) from err
    except ValueError, LookupError:
        raise
    except Exception as err:
        # A timeout or dropped answer: the folder may exist, so a blind retry would hit a 409.
        raise RuntimeError(_uncertain(shown, channel_name)) from err
    if created is None:
        raise RuntimeError(_uncertain(shown, channel_name))
    # The folder exists now. The audience and permission reads are advisory: when they fail,
    # the result still carries the created folder, with the details marked unknown.
    try:
        audience = await _audience(client, resolved_team, resolved_channel)
    except Exception:
        audience = _unknown_audience(resolved_channel)
    try:
        permissions = await _permissions(
            client, drive, str(created.id or ""), nested=bool(parent), reachable=bool(created.id)
        )
    except Exception:
        permissions = {"inherited": None, "note": _NOT_CONFIRMED}
    return {
        "audience": audience,
        "channel": resolved_channel,
        "created": _item(created),
        "drive_id": drive,
        "permissions": permissions,
        "team": resolved_team,
        "warning": _SHARING_WARNING,
    }


def _uncertain(shown: str, channel_name: str) -> str:
    return (
        f"the answer to creating {shown!r} in the Files of {channel_name!r} was not seen, so "
        "the folder may or may not exist; run `channel files list` to check before trying again"
    )


def _unknown_audience(channel: dict[str, Any]) -> dict[str, Any]:
    kind = str(channel.get("type") or "standard")
    return {
        "channel": channel["name"],
        "kind": kind,
        "members": None,
        "who": _AUDIENCE.get(kind, _AUDIENCE["standard"]),
    }


async def _audience(client: Any, team: dict[str, Any], channel: dict[str, Any]) -> dict[str, Any]:
    """Who can reach this folder: the channel's kind and, when it is known, its member count.

    The count is left out (None) when Graph refuses it, when the list is longer than the pages
    read here, and for a shared channel, whose indirect members this list does not include.
    """
    kind = str(channel.get("type") or "standard")
    count: int | None = None
    if kind != "shared":
        try:
            count = await _count_members(client, team["id"], channel["id"])
        except ODataError as err:
            if getattr(err, "response_status_code", None) == 401:
                raise  # an expired session stays an auth failure
    return {
        "channel": channel["name"],
        "kind": kind,
        "members": count,
        "who": _AUDIENCE.get(kind, _AUDIENCE["standard"]),
    }


async def _count_members(client: Any, team_id: str, channel_id: str) -> int | None:
    request = RequestInformation(Method.GET, _MEMBERS_URL, {"team": team_id, "channel": channel_id})
    total = 0
    for _ in range(_MAX_MEMBER_PAGES):
        try:
            page = await client.request_adapter.send_async(request, _MembersPage, _ERROR_MAP)
        except ODataError as err:
            if getattr(err, "response_status_code", None) == 401:
                raise
            return None  # a count is a nicety; a refusal here must not fail the create
        if page is None:
            return None
        total += len(page.value or [])
        if not page.odata_next_link:
            return total
        request = RequestInformation(Method.GET, page.odata_next_link, {})
    return None  # more pages than are read here: no count rather than a wrong one


async def _files_root(
    client: Any, team: dict[str, Any], channel: dict[str, Any], drive_id: str | None
) -> tuple[str, str]:
    """The drive id and the root folder id of the channel's Files."""
    request = RequestInformation(
        Method.GET, _FILES_FOLDER_URL, {"team": team["id"], "channel": channel["id"]}
    )
    folder = await _send(
        client,
        request,
        DriveItem,
        what=f"finding the Files of {channel['name']!r}",
        channel=channel,
    )
    if folder is None or not folder.id:
        raise LookupError(f"Graph returned no Files folder for channel {channel['name']!r}")
    parent = folder.parent_reference
    found = str(getattr(parent, "drive_id", "") or "")
    given = (drive_id or "").strip()
    if not found:
        # Without the channel's own drive id there is nothing to check --drive-id against.
        raise LookupError(
            f"Graph returned no drive for the Files of {channel['name']!r}"
            + ("; refusing to use --drive-id unchecked" if given else "")
        )
    if given and given != found:
        raise ValueError(
            f"--drive-id {given!r} is not the drive of channel {channel['name']!r}; refusing "
            "to touch another library. Leave --drive-id out to use the channel's own drive"
        )
    drive = found
    return drive, str(folder.id)


async def _permissions(
    client: Any, drive: str, item: str, *, nested: bool, reachable: bool
) -> dict[str, Any]:
    """Whether the new folder inherits the channel's permissions, only when that is shown.

    Confirmed only for a folder directly under the channel's root whose every permission (one
    complete page) is inherited. A nested folder inherits from its parent, which may have
    permissions of its own, and an entry without an inherited marker proves nothing either way.
    """
    if not reachable:
        return {"inherited": None, "note": _NOT_CONFIRMED}
    try:
        page = await client.request_adapter.send_async(
            RequestInformation(Method.GET, _PERMISSIONS_URL, {"drive": drive, "item": item}),
            _PermissionsPage,
            _ERROR_MAP,
        )
    except ODataError:
        return {"inherited": None, "note": "Graph would not list the folder's permissions"}
    entries = getattr(page, "value", None) or []
    complete = page is not None and not getattr(page, "odata_next_link", None)
    if (
        not nested
        and complete
        and entries
        and all(getattr(entry, "inherited_from", None) is not None for entry in entries)
    ):
        return {
            "inherited": True,
            "note": (
                "the folder inherits the channel's permissions (members edit, owners have "
                "full control)"
            ),
        }
    if nested:
        return {
            "inherited": None,
            "note": (
                "the folder inherits from its parent folder, which may have permissions of "
                "its own; check who it is shared with"
            ),
        }
    return {"inherited": None, "note": _NOT_CONFIRMED}


def _segments(path: str | None) -> list[str]:
    """The path's folder names; ``.`` and ``..`` are refused so a path stays in the channel."""
    segments = split_path(path) if path and path.strip() else []
    if any(segment in (".", "..") for segment in segments):
        raise ValueError("--path may not contain '.' or '..': it must stay inside the channel")
    return segments


def _encoded(segments: list[str]) -> str:
    return "/".join(quote(segment, safe="") for segment in segments)


def _item(entry: DriveItem) -> dict[str, Any]:
    modified = entry.last_modified_date_time
    return {
        "id": entry.id,
        "kind": "folder" if entry.folder is not None else "file",
        "modified": modified.isoformat() if modified is not None else None,
        "name": entry.name,
        "size": entry.size,
        "web_url": entry.web_url,
    }


async def _resolve(client: Any, team: str, channel: str) -> tuple[dict[str, Any], dict[str, Any]]:
    resolved_team = await _resolve_team(client, team)
    resolved_channel = await _resolve_channel(client, resolved_team, channel, strict=True)
    return resolved_team, resolved_channel


def _refusal(err: ODataError, *, what: str, channel: dict[str, Any]) -> Exception:
    """Say what a refusal means and what to do, never a bare 'Access denied'."""
    status = getattr(err, "response_status_code", None)
    if status == 401:
        return err  # an expired session stays an auth failure
    message = str(getattr(getattr(err, "error", None), "message", "") or "")
    lowered = message.lower()
    if status == 403 and ("scope" in lowered or "requires one of" in lowered):
        return ScopeAddonDisabledError(
            f"Graph refused {what}: the sign-in does not hold {_FILES_SCOPE}, which the Files "
            f"of a channel require ({message}).",
            hint=_FILES_HINT,
        )
    if status in (403, 404):
        who = (
            "you may not be a member of this private channel, or the sign-in may lack "
            f"{_FILES_SCOPE}"
            if channel.get("type") == "private"
            else f"you may not be a member of this channel, or the sign-in may lack {_FILES_SCOPE}"
        )
        return ChannelAccessError(
            f"Graph refused {what} ({status}): {who}. If you are a member, set "
            "channel_files_scopes = true, consent to Files.ReadWrite.All and run `blumkin auth "
            "login`"
        )
    return err


async def _send(
    client: Any,
    request: RequestInformation,
    model: Any,
    *,
    what: str,
    channel: dict[str, Any],
    missing: str | None = None,
) -> Any:
    """Send one request; ``missing`` names the folder a 404 means is not there."""
    try:
        return await client.request_adapter.send_async(request, model, _ERROR_MAP)
    except ODataError as err:
        if missing is not None and getattr(err, "response_status_code", None) == 404:
            raise LookupError(
                f"no folder {missing!r} in the Files of {channel['name']!r}; list its parent "
                "to see what is there"
            ) from err
        raise _refusal(err, what=what, channel=channel) from err


def format_channel_files_list_human(payload: dict[str, Any]) -> list[str]:
    where = payload["path"] or "(root)"
    items = payload["items"]
    lines = [f"Files of {payload['channel']['name']!r} - {where}: {len(items)}"]
    if not items:
        lines.append("  (empty)")
    for entry in items:
        mark = "/" if entry["kind"] == "folder" else ""
        lines.append(f"  {entry['name']}{mark}  [{entry['kind']}]  id={entry['id']}")
    return lines


def format_channel_files_mkdir_human(payload: dict[str, Any]) -> list[str]:
    audience = payload["audience"]
    members = audience["members"]
    who = audience["who"] + (f" ({members} member(s))" if members is not None else "")
    return [
        f"Created folder {payload['created']['name']!r} in the Files of "
        f"{payload['channel']['name']!r} ({audience['kind']} channel)",
        f"  visible to: {who}",
        f"  permissions: {payload['permissions']['note']}",
        f"  {payload['warning']}",
    ]
