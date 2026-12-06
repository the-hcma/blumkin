"""List and create folders in a channel's Files (issue #874), against a mocked Graph."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from kiota_serialization_json.json_serialization_writer_factory import (
    JsonSerializationWriterFactory,
)
from msgraph.generated.models.conversation_member import ConversationMember
from msgraph.generated.models.conversation_member_collection_response import (
    ConversationMemberCollectionResponse,
)
from msgraph.generated.models.drive_item import DriveItem
from msgraph.generated.models.drive_item_collection_response import DriveItemCollectionResponse
from msgraph.generated.models.folder import Folder
from msgraph.generated.models.item_reference import ItemReference
from msgraph.generated.models.o_data_errors.main_error import MainError
from msgraph.generated.models.o_data_errors.o_data_error import ODataError
from msgraph.generated.models.permission import Permission
from msgraph.generated.models.permission_collection_response import PermissionCollectionResponse

from blumkin.config import BlumkinConfig, load_config
from blumkin.skills.channel_files import (
    channel_files_list,
    channel_files_mkdir,
    format_channel_files_list_human,
    format_channel_files_mkdir_human,
)
from blumkin.skills.errors import ChannelAccessError, ScopeAddonDisabledError

_TEAM = SimpleNamespace(id="t1", display_name="Platform")


def _channel(kind: str = "standard") -> SimpleNamespace:
    return SimpleNamespace(
        id="c1",
        display_name="General",
        description=None,
        membership_type=SimpleNamespace(value=kind),
    )


def _refused(status: int, message: str = "no") -> ODataError:
    return ODataError(response_status_code=status, error=MainError(message=message))


def _root() -> DriveItem:
    return DriveItem(id="root1", name="General", parent_reference=ItemReference(drive_id="d1"))


def _folder(name: str) -> DriveItem:
    return DriveItem(id=f"id-{name}", name=name, folder=Folder())


class _Graph:
    """A request adapter that answers by URL template, recording what it was asked."""

    def __init__(self, *, kind: str = "standard") -> None:
        self.calls: list[Any] = []
        self.handlers: dict[str, Callable[[Any], Any]] = {
            "/filesFolder": lambda _ri: _root(),
            "/children": lambda _ri: DriveItemCollectionResponse(value=[_folder("Drop")]),
            "/members": lambda _ri: ConversationMemberCollectionResponse(
                value=[ConversationMember(), ConversationMember()]
            ),
            "/permissions": lambda _ri: PermissionCollectionResponse(
                value=[Permission(inherited_from=ItemReference(id="x"))]
            ),
        }
        self.client = MagicMock()
        self.client.me.get = AsyncMock(return_value=SimpleNamespace(id="me-id"))
        self.client.me.joined_teams.get = AsyncMock(return_value=SimpleNamespace(value=[_TEAM]))
        team = self.client.teams.by_team_id.return_value
        team.channels.get = AsyncMock(return_value=SimpleNamespace(value=[_channel(kind)]))
        team.incoming_channels.get = AsyncMock(return_value=SimpleNamespace(value=[]))
        self.client.request_adapter.send_async = self._send
        self.client.request_adapter.get_serialization_writer_factory.return_value = (
            JsonSerializationWriterFactory()
        )

    async def _send(self, request: Any, _model: Any, _errors: Any) -> Any:
        self.calls.append(request)
        for key, handler in self.handlers.items():
            if key in request.url_template:
                result = handler(request)
                if isinstance(result, BaseException):
                    raise result
                return result
        raise AssertionError(f"unexpected request {request.url_template}")

    def sent(self, method: str) -> list[Any]:
        return [c for c in self.calls if c.http_method.value == method]


@pytest.fixture
def cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> BlumkinConfig:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        '[profiles.default]\nclient_id = "abc"\nchannel_files_scopes = true\n'
    )
    return load_config()


@pytest.fixture
def graph(monkeypatch: pytest.MonkeyPatch) -> _Graph:
    fake = _Graph()
    monkeypatch.setattr("blumkin.skills.channel_files.create_graph_client", lambda _c: fake.client)
    return fake


def _list(cfg: BlumkinConfig, **kwargs: Any) -> dict[str, Any]:
    return asyncio.run(channel_files_list(team="Platform", channel="General", config=cfg, **kwargs))


def _mkdir(cfg: BlumkinConfig, path: str = "Drop", **kwargs: Any) -> dict[str, Any]:
    return asyncio.run(
        channel_files_mkdir(team="Platform", channel="General", path=path, config=cfg, **kwargs)
    )


def test_the_toggle_requests_the_files_scope_and_implies_the_channel_read_scopes(
    cfg: BlumkinConfig,
) -> None:
    from blumkin.auth import effective_scopes

    assert cfg.channel_files_scopes is True and cfg.channel_scopes is True
    assert "Files.ReadWrite.All" in effective_scopes(cfg)


def test_the_files_scope_is_off_by_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from blumkin.auth import effective_scopes

    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text('[profiles.default]\nclient_id = "abc"\n')
    cfg = load_config()
    assert cfg.channel_files_scopes is False
    assert "Files.ReadWrite.All" not in effective_scopes(cfg)


def test_listing_the_root_reads_the_channels_own_drive(cfg: BlumkinConfig, graph: _Graph) -> None:
    payload = _list(cfg)
    assert payload["drive_id"] == "d1"
    assert [i["name"] for i in payload["items"]] == ["Drop"]
    assert payload["items"][0]["kind"] == "folder"
    assert "Drop/  [folder]" in "\n".join(format_channel_files_list_human(payload))
    children = graph.calls[-1]
    assert children.path_parameters["drive"] == "d1" and children.path_parameters["root"] == "root1"


def test_listing_a_path_reads_that_folder(cfg: BlumkinConfig, graph: _Graph) -> None:
    _list(cfg, path="Drop/2026")
    assert graph.calls[-1].path_parameters["path"] == "Drop/2026"


def test_a_drive_id_that_is_not_the_channels_drive_is_refused(
    cfg: BlumkinConfig, graph: _Graph
) -> None:
    with pytest.raises(ValueError, match="not the drive of channel"):
        _list(cfg, drive_id="other-drive")
    assert not [c for c in graph.calls if "/children" in c.url_template]


def test_mkdir_creates_one_folder_that_fails_on_a_clash(cfg: BlumkinConfig, graph: _Graph) -> None:
    graph.handlers["/children"] = lambda _ri: _folder("Drop")
    payload = _mkdir(cfg)
    assert payload["created"]["name"] == "Drop" and payload["created"]["kind"] == "folder"
    post = graph.sent("POST")[0]
    assert b"conflictBehavior" in post.content and b'"fail"' in post.content


@pytest.mark.parametrize("path", ["../Other/X", "A/./B", ".."])
def test_a_path_that_climbs_out_of_the_channel_is_refused_before_any_request(
    cfg: BlumkinConfig, graph: _Graph, path: str
) -> None:
    with pytest.raises(ValueError, match="must stay inside the channel"):
        _mkdir(cfg, path)
    with pytest.raises(ValueError, match="must stay inside the channel"):
        _list(cfg, path=path)
    assert graph.calls == []


def test_listing_follows_the_next_link(cfg: BlumkinConfig, graph: _Graph) -> None:
    pages = [
        DriveItemCollectionResponse(value=[_folder("A")], odata_next_link="https://next/page2"),
        DriveItemCollectionResponse(value=[_folder("B")]),
    ]
    graph.handlers["/children"] = lambda _ri: pages.pop(0) if pages else _refused(500)
    graph.handlers["https://next"] = graph.handlers["/children"]
    assert [i["name"] for i in _list(cfg)["items"]] == ["A", "B"]


def test_the_member_count_follows_pages_and_is_left_out_when_unknown(
    cfg: BlumkinConfig, graph: _Graph
) -> None:
    graph.handlers["/children"] = lambda _ri: _folder("Drop")
    pages = [
        ConversationMemberCollectionResponse(
            value=[ConversationMember()] * 100, odata_next_link="https://next/members2"
        ),
        ConversationMemberCollectionResponse(value=[ConversationMember()] * 5),
    ]
    graph.handlers["/members"] = lambda _ri: pages.pop(0)
    graph.handlers["https://next"] = graph.handlers["/members"]
    assert _mkdir(cfg)["audience"]["members"] == 105
    # Every page claims a next page: more than are read, so no count at all.
    graph.handlers["/members"] = lambda _ri: ConversationMemberCollectionResponse(
        value=[ConversationMember()], odata_next_link="https://next/again"
    )
    graph.handlers["https://next"] = graph.handlers["/members"]
    assert _mkdir(cfg)["audience"]["members"] is None


def test_a_shared_channel_gives_no_member_count(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _Graph(kind="shared")
    fake.handlers["/children"] = lambda _ri: _folder("Drop")
    monkeypatch.setattr("blumkin.skills.channel_files.create_graph_client", lambda _c: fake.client)
    # A shared-in channel is refused by the resolver, so check the helper directly.
    from blumkin.skills.channel_files import _audience

    out = asyncio.run(
        _audience(fake.client, {"id": "t1"}, {"id": "c1", "name": "G", "type": "shared"})
    )
    assert out["members"] is None and "outside the team" in out["who"]


def test_a_failed_advisory_read_keeps_the_created_folder_in_the_result(
    cfg: BlumkinConfig, graph: _Graph
) -> None:
    graph.handlers["/children"] = lambda _ri: _folder("Drop")
    graph.handlers["/members"] = lambda _ri: _refused(401)
    graph.handlers["/permissions"] = lambda _ri: TimeoutError("slow")
    payload = _mkdir(cfg)
    assert payload["created"]["name"] == "Drop"
    assert payload["audience"]["members"] is None
    assert payload["permissions"]["inherited"] is None


def test_the_create_is_one_attempt_without_graph_retries(cfg: BlumkinConfig, graph: _Graph) -> None:
    from kiota_http.middleware.options import RetryHandlerOption

    graph.handlers["/children"] = lambda _ri: _folder("Drop")
    _mkdir(cfg)
    options = graph.sent("POST")[0].request_options.values()
    retry = next(o for o in options if isinstance(o, RetryHandlerOption))
    assert retry.max_retry == 0 and retry.should_retry is False


@pytest.mark.parametrize("failure", [_refused(504), _refused(503), TimeoutError("no answer")])
def test_a_create_whose_answer_was_not_seen_says_to_list_before_retrying(
    cfg: BlumkinConfig, graph: _Graph, failure: BaseException
) -> None:
    graph.handlers["/children"] = lambda _ri: failure
    with pytest.raises(RuntimeError, match="may or may not exist.*channel files list"):
        _mkdir(cfg)


def test_a_clash_is_a_usage_error_even_when_the_name_has_words_the_auth_check_matches(
    cfg: BlumkinConfig, graph: _Graph
) -> None:
    from blumkin.skills.errors import classify_exception

    graph.handlers["/children"] = lambda _ri: _refused(409)
    with pytest.raises(ValueError) as err:
        _mkdir(cfg, "Missing Reports client_id")
    info = classify_exception(err.value)
    assert info.slug == "usage_error"


def test_a_nested_folder_does_not_claim_the_channels_permissions(
    cfg: BlumkinConfig, graph: _Graph
) -> None:
    graph.handlers["/children"] = lambda _ri: _folder("Drop")
    out = _mkdir(cfg, "Restricted/Drop")["permissions"]
    assert out["inherited"] is None and "parent folder" in out["note"]


def test_a_permission_list_with_more_pages_is_not_confirmed(
    cfg: BlumkinConfig, graph: _Graph
) -> None:
    graph.handlers["/children"] = lambda _ri: _folder("Drop")
    graph.handlers["/permissions"] = lambda _ri: PermissionCollectionResponse(
        value=[Permission(inherited_from=ItemReference(id="x"))], odata_next_link="https://n"
    )
    assert _mkdir(cfg)["permissions"]["inherited"] is None


def test_mkdir_reports_the_audience_and_that_the_folder_inherits(
    cfg: BlumkinConfig, graph: _Graph
) -> None:
    graph.handlers["/children"] = lambda _ri: _folder("Drop")
    payload = _mkdir(cfg)
    assert payload["audience"]["kind"] == "standard" and payload["audience"]["members"] == 2
    assert payload["permissions"]["inherited"] is True
    text = "\n".join(format_channel_files_mkdir_human(payload))
    assert "every member of the team" in text and "edit and delete each other" in text


def test_mkdir_in_a_private_channel_names_the_narrower_audience(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _Graph(kind="private")
    fake.handlers["/children"] = lambda _ri: _folder("Drop")
    monkeypatch.setattr("blumkin.skills.channel_files.create_graph_client", lambda _c: fake.client)
    payload = _mkdir(cfg)
    assert payload["audience"]["kind"] == "private"
    assert "only the members of this private channel" in payload["audience"]["who"]


def test_mkdir_says_so_when_the_folder_has_permissions_of_its_own(
    cfg: BlumkinConfig, graph: _Graph
) -> None:
    graph.handlers["/children"] = lambda _ri: _folder("Drop")
    graph.handlers["/permissions"] = lambda _ri: PermissionCollectionResponse(value=[Permission()])
    out = _mkdir(cfg)["permissions"]
    assert out["inherited"] is None and "could not confirm" in out["note"]


def test_mkdir_survives_graph_refusing_the_extras(cfg: BlumkinConfig, graph: _Graph) -> None:
    graph.handlers["/children"] = lambda _ri: _folder("Drop")
    graph.handlers["/members"] = lambda _ri: _refused(403)
    graph.handlers["/permissions"] = lambda _ri: _refused(403)
    payload = _mkdir(cfg)
    assert payload["audience"]["members"] is None and payload["permissions"]["inherited"] is None


def test_an_existing_folder_fails_closed(cfg: BlumkinConfig, graph: _Graph) -> None:
    graph.handlers["/children"] = lambda _ri: _refused(409)
    with pytest.raises(ValueError, match="already exists.*nothing was changed"):
        _mkdir(cfg)


def test_a_missing_parent_is_named(cfg: BlumkinConfig, graph: _Graph) -> None:
    graph.handlers["/children"] = lambda _ri: _refused(404)
    with pytest.raises(LookupError, match="parent folder 'A'"):
        _mkdir(cfg, "A/B")


def test_a_missing_scope_names_the_scope_and_the_next_step(
    cfg: BlumkinConfig, graph: _Graph
) -> None:
    graph.handlers["/filesFolder"] = lambda _ri: _refused(
        403, "Missing scope permissions on the request"
    )
    with pytest.raises(ScopeAddonDisabledError, match="Files.ReadWrite.All") as err:
        _list(cfg)
    assert "channel_files_scopes" in str(err.value.hint) and "AADSTS65002" in str(err.value.hint)


def test_a_non_member_is_refused_with_a_clear_message(cfg: BlumkinConfig, graph: _Graph) -> None:
    graph.handlers["/filesFolder"] = lambda _ri: _refused(403, "Access denied")
    with pytest.raises(ChannelAccessError, match="Graph refused"):
        _list(cfg)


def test_a_non_member_of_a_private_channel_is_told_so(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _Graph(kind="private")
    fake.handlers["/filesFolder"] = lambda _ri: _refused(403, "Access denied")
    monkeypatch.setattr("blumkin.skills.channel_files.create_graph_client", lambda _c: fake.client)
    with pytest.raises(ChannelAccessError, match="may not be a member of this private channel"):
        _list(cfg)


def test_mkdir_without_yes_is_refused_by_the_consent_gate(
    cfg: BlumkinConfig, graph: _Graph
) -> None:
    from blumkin.skills.dispatch import run_skill

    with pytest.raises(Exception, match="--yes|confirm|consent"):
        asyncio.run(
            run_skill("channel.files.mkdir", {"team": "T", "channel": "C", "path": "P"}, config=cfg)
        )
    assert graph.sent("POST") == []


def test_the_dispatch_refuses_both_skills_with_the_toggle_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from blumkin.skills.dispatch import run_skill

    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        '[profiles.default]\nclient_id = "abc"\nchannel_scopes = true\n'
    )
    for skill, args in (
        ("channel.files.list", {"team": "T", "channel": "C"}),
        ("channel.files.mkdir", {"team": "T", "channel": "C", "path": "P", "yes": True}),
    ):
        with pytest.raises(ScopeAddonDisabledError, match="Files.ReadWrite.All"):
            asyncio.run(run_skill(skill, args, config=load_config()))


def test_a_drive_id_is_refused_when_graph_gives_no_drive_to_check_it_against(
    cfg: BlumkinConfig, graph: _Graph
) -> None:
    graph.handlers["/filesFolder"] = lambda _ri: DriveItem(id="root1", name="General")
    with pytest.raises(LookupError, match="refusing to use --drive-id unchecked"):
        _list(cfg, drive_id="d1")
    with pytest.raises(LookupError, match="no drive"):
        _list(cfg)


def test_listing_a_path_that_is_not_there_says_the_folder_is_missing(
    cfg: BlumkinConfig, graph: _Graph
) -> None:
    graph.handlers["/children"] = lambda _ri: _refused(404)
    with pytest.raises(LookupError, match="no folder 'Nope/Deeper'"):
        _list(cfg, path="Nope/Deeper")


def test_a_missing_root_listing_is_still_an_access_problem(
    cfg: BlumkinConfig, graph: _Graph
) -> None:
    graph.handlers["/children"] = lambda _ri: _refused(404)
    with pytest.raises(ChannelAccessError):
        _list(cfg)
