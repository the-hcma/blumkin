"""Create a channel and manage its members (issue #942), against a mocked Graph."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from kiota_serialization_json.json_serialization_writer_factory import (
    JsonSerializationWriterFactory,
)
from msgraph.generated.models.aad_user_conversation_member import AadUserConversationMember
from msgraph.generated.models.channel import Channel
from msgraph.generated.models.conversation_member import ConversationMember
from msgraph.generated.models.conversation_member_collection_response import (
    ConversationMemberCollectionResponse,
)
from msgraph.generated.models.o_data_errors.main_error import MainError
from msgraph.generated.models.o_data_errors.o_data_error import ODataError

from blumkin.config import BlumkinConfig, load_config
from blumkin.skills import channel_manage as cm
from blumkin.skills.dispatch import run_skill
from blumkin.skills.errors import ChannelAccessError, ConsentRequiredError, ScopeAddonDisabledError

_TEAM = SimpleNamespace(id="t1", display_name="Platform")


def _channel() -> SimpleNamespace:
    return SimpleNamespace(
        id="c1",
        display_name="Project X",
        description=None,
        membership_type=SimpleNamespace(value="private"),
    )


def _row(user_id: str, name: str, email: str, *roles: str) -> AadUserConversationMember:
    return AadUserConversationMember(
        id=f"m-{user_id}",
        display_name=name,
        email=email,
        user_id=user_id,
        roles=list(roles),
    )


def _refused(status: int, message: str = "no") -> ODataError:
    return ODataError(response_status_code=status, error=MainError(message=message))


class _Graph:
    def __init__(self) -> None:
        self.calls: list[Any] = []
        self.members = [
            _row("u-owner", "Olive Owner", "olive@example.com", "owner"),
            _row("u-ana", "Ana Member", "ana@example.com"),
        ]
        self.handlers: dict[str, Callable[[Any], Any]] = {}
        self.client = MagicMock()
        self.client.me.get = AsyncMock(return_value=SimpleNamespace(id="me-id"))
        self.client.me.joined_teams.get = AsyncMock(return_value=SimpleNamespace(value=[_TEAM]))
        team = self.client.teams.by_team_id.return_value
        team.channels.get = AsyncMock(return_value=SimpleNamespace(value=[_channel()]))
        team.incoming_channels.get = AsyncMock(return_value=SimpleNamespace(value=[]))
        self.client.request_adapter.send_async = self._send
        self.client.request_adapter.get_serialization_writer_factory.return_value = (
            JsonSerializationWriterFactory()
        )

    async def _send(self, request: Any, _model: Any, _errors: Any) -> Any:
        self.calls.append(request)
        method = request.http_method.value
        if (method, request.url_template.split("?")[0]) in {
            ("GET", cm._CHANNEL_MEMBERS_URL),
            ("GET", cm._TEAM_MEMBERS_URL),
        }:
            rows: list[ConversationMember] = [*self.members]
            return ConversationMemberCollectionResponse(value=rows)
        handler = self.handlers.get(method)
        if handler is None:
            raise AssertionError(f"unexpected {method} {request.url_template}")
        result = handler(request)
        if isinstance(result, BaseException):
            raise result
        return result

    def writes(self) -> list[Any]:
        return [c for c in self.calls if c.http_method.value != "GET"]

    def body(self, request: Any) -> dict[str, Any]:
        return json.loads(request.content)


@pytest.fixture
def cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> BlumkinConfig:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        '[profiles.default]\nclient_id = "abc"\nchannel_manage_scopes = true\n'
    )
    return load_config()


@pytest.fixture
def graph(monkeypatch: pytest.MonkeyPatch) -> _Graph:
    fake = _Graph()
    monkeypatch.setattr("blumkin.skills.channel_manage.create_graph_client", lambda _c: fake.client)
    return fake


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


def test_the_toggle_requests_the_scopes_and_implies_the_channel_read_scopes(
    cfg: BlumkinConfig,
) -> None:
    from blumkin.auth import effective_scopes

    assert cfg.channel_manage_scopes is True and cfg.channel_scopes is True
    scopes = effective_scopes(cfg)
    for scope in ("Channel.Create", "ChannelMember.ReadWrite.All", "TeamMember.Read.All"):
        assert scope in scopes
    assert len(scopes) == len(set(scopes))


def test_the_toggle_is_off_by_default_and_must_be_a_boolean(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from blumkin.providers.kind import ProviderConfigError

    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text('[profiles.default]\nclient_id = "abc"\n')
    assert load_config().channel_manage_scopes is False
    (tmp_path / "config.toml").write_text(
        '[profiles.default]\nclient_id = "abc"\nchannel_manage_scopes = "sure"\n'
    )
    with pytest.raises(ProviderConfigError, match="channel_manage_scopes"):
        load_config()


def test_a_private_channel_is_created_with_you_as_owner(cfg: BlumkinConfig, graph: _Graph) -> None:
    graph.handlers["POST"] = lambda _r: Channel(id="new1", display_name="Project X")

    result = _run(
        cm.channel_create(
            team="Platform", name="Project X", kind="private", description="Data drop", config=cfg
        )
    )

    (write,) = graph.writes()
    body = graph.body(write)
    assert body["displayName"] == "Project X" and body["membershipType"] == "private"
    assert body["description"] == "Data drop"
    (member,) = body["members"]
    assert member["roles"] == ["owner"]
    assert member["user@odata.bind"].endswith("/users('me-id')")
    assert result["created"]["id"] == "new1" and result["dry_run"] is False


def test_a_standard_channel_has_no_members_in_its_body(cfg: BlumkinConfig, graph: _Graph) -> None:
    graph.handlers["POST"] = lambda _r: Channel(id="new1", display_name="Plain")

    _run(cm.channel_create(team="Platform", name="Plain", config=cfg))

    body = graph.body(graph.writes()[0])
    assert body["membershipType"] == "standard" and "members" not in body


def test_create_dry_run_writes_nothing_and_says_the_plan(cfg: BlumkinConfig, graph: _Graph) -> None:
    result = _run(
        cm.channel_create(
            team="Platform", name="Project X", kind="private", owner="ana@example.com",
            dry_run=True, config=cfg,
        )
    )  # fmt: skip

    assert graph.writes() == []
    assert result["dry_run"] is True and result["created"] is None
    assert result["plan"]["owner"] == "ana@example.com"
    assert "Would create private channel" in cm.format_channel_create_human(result)[0]


def test_an_owner_for_a_standard_channel_is_refused(cfg: BlumkinConfig, graph: _Graph) -> None:
    with pytest.raises(ValueError, match="private"):
        _run(cm.channel_create(team="Platform", name="X", owner="ana", config=cfg))
    assert graph.writes() == []


def test_a_5xx_on_create_says_to_check_before_retrying(cfg: BlumkinConfig, graph: _Graph) -> None:
    graph.handlers["POST"] = lambda _r: _refused(504)

    with pytest.raises(RuntimeError, match="may or may not exist"):
        _run(cm.channel_create(team="Platform", name="X", config=cfg))
    assert len(graph.writes()) == 1, "a create is never retried"


def test_a_missing_scope_names_the_toggle(cfg: BlumkinConfig, graph: _Graph) -> None:
    graph.handlers["POST"] = lambda _r: _refused(403, "Missing scope permissions on the request")

    with pytest.raises(ScopeAddonDisabledError) as err:
        _run(cm.channel_create(team="Platform", name="X", config=cfg))
    assert "channel_manage_scopes" in str(err.value.hint)


def test_a_plain_403_says_owner_or_scope(cfg: BlumkinConfig, graph: _Graph) -> None:
    graph.handlers["POST"] = lambda _r: _refused(403, "Forbidden")

    with pytest.raises(ChannelAccessError, match="owner"):
        _run(cm.channel_create(team="Platform", name="X", config=cfg))


def test_members_list_reads_roles(cfg: BlumkinConfig, graph: _Graph) -> None:
    graph.members.append(_row("u-guest", "Gus Guest", "gus@x.com", "guest"))

    result = _run(cm.channel_members_list(team="Platform", channel="Project X", config=cfg))

    assert [(m["user_id"], m["role"]) for m in result["members"]] == [
        ("u-owner", "owner"),
        ("u-ana", "member"),
        ("u-guest", "guest"),
    ]
    assert "Olive Owner  [owner]" in cm.format_members_human(result)[1]


def test_team_members_list_reads_the_team_not_the_channel(
    cfg: BlumkinConfig, graph: _Graph
) -> None:
    result = _run(cm.team_members_list(team="Platform", config=cfg))

    assert len(result["members"]) == 2
    assert graph.calls[-1].url_template.startswith(cm._TEAM_MEMBERS_URL)
    assert "Members of team 'Platform'" in cm.format_members_human(result)[0]


def test_add_binds_the_user_with_the_role(cfg: BlumkinConfig, graph: _Graph) -> None:
    graph.handlers["POST"] = lambda _r: _row("u-new", "New", "new@example.com", "owner")

    result = _run(
        cm.channel_members_add(
            team="Platform", channel="Project X", user="new@example.com", role="owner", config=cfg
        )
    )

    body = graph.body(graph.writes()[0])
    assert body["roles"] == ["owner"]
    assert body["user@odata.bind"].endswith("/users('new@example.com')")
    assert body["@odata.type"] == "#microsoft.graph.aadUserConversationMember"
    assert result["action"] == "add" and result["member"]["role"] == "owner"


def test_add_of_someone_already_in_the_channel_changes_nothing(
    cfg: BlumkinConfig, graph: _Graph
) -> None:
    result = _run(
        cm.channel_members_add(
            team="Platform", channel="Project X", user="ANA@example.com", config=cfg
        )
    )

    assert graph.writes() == [] and result["action"] == "none"
    assert "nothing was changed" in result["note"]


def test_add_with_another_role_points_to_set_role(cfg: BlumkinConfig, graph: _Graph) -> None:
    result = _run(
        cm.channel_members_add(
            team="Platform", channel="Project X", user="ana@example.com", role="owner", config=cfg
        )
    )

    assert graph.writes() == [] and "set-role" in result["note"]


def test_add_dry_run_writes_nothing(cfg: BlumkinConfig, graph: _Graph) -> None:
    result = _run(
        cm.channel_members_add(
            team="Platform", channel="Project X", user="new@example.com", dry_run=True, config=cfg
        )
    )

    assert graph.writes() == [] and result["action"] == "add" and result["dry_run"] is True
    assert cm.format_member_change_human(result)[0].startswith("Would add new@example.com")


def test_add_of_a_guest_not_in_the_team_explains_how_to_fix_it(
    cfg: BlumkinConfig, graph: _Graph
) -> None:
    graph.handlers["POST"] = lambda _r: _refused(400, "User is not a member of the team")

    with pytest.raises(ValueError, match="team members list"):
        _run(
            cm.channel_members_add(
                team="Platform", channel="Project X", user="gus@x.com", config=cfg
            )
        )


def test_remove_deletes_the_member_by_membership_id(cfg: BlumkinConfig, graph: _Graph) -> None:
    graph.handlers["DELETE"] = lambda _r: None

    result = _run(
        cm.channel_members_remove(
            team="Platform", channel="Project X", user="Ana Member", config=cfg
        )
    )

    (write,) = graph.writes()
    assert write.http_method.value == "DELETE" and write.path_parameters["member"] == "m-u-ana"
    assert cm.format_member_change_human(result)[0] == "Removed Ana Member to"[:0] + (
        "Removed Ana Member from 'Project X'"
    )


def test_remove_of_a_non_member_is_not_found_and_writes_nothing(
    cfg: BlumkinConfig, graph: _Graph
) -> None:
    with pytest.raises(LookupError, match="not a member"):
        _run(
            cm.channel_members_remove(
                team="Platform", channel="Project X", user="zed@example.com", config=cfg
            )
        )
    assert graph.writes() == []


def test_remove_dry_run_writes_nothing(cfg: BlumkinConfig, graph: _Graph) -> None:
    result = _run(
        cm.channel_members_remove(
            team="Platform", channel="Project X", user="u-ana", dry_run=True, config=cfg
        )
    )

    assert graph.writes() == [] and result["dry_run"] is True


def test_an_ambiguous_name_asks_for_the_user_id(cfg: BlumkinConfig, graph: _Graph) -> None:
    graph.members.append(_row("u-ana2", "Ana Member", "ana2@example.com"))

    with pytest.raises(ValueError, match="more than one member"):
        _run(
            cm.channel_members_remove(
                team="Platform", channel="Project X", user="Ana Member", config=cfg
            )
        )
    assert graph.writes() == []


def test_set_role_patches_the_roles(cfg: BlumkinConfig, graph: _Graph) -> None:
    graph.handlers["PATCH"] = lambda _r: _row("u-ana", "Ana Member", "ana@example.com", "owner")

    result = _run(
        cm.channel_members_set_role(
            team="Platform", channel="Project X", user="ana@example.com", role="owner", config=cfg
        )
    )

    (write,) = graph.writes()
    assert write.http_method.value == "PATCH" and graph.body(write)["roles"] == ["owner"]
    assert result["action"] == "set-role" and result["from_role"] == "member"


def test_set_role_to_member_sends_empty_roles(cfg: BlumkinConfig, graph: _Graph) -> None:
    graph.handlers["PATCH"] = lambda _r: _row("u-owner", "Olive Owner", "olive@example.com")

    _run(
        cm.channel_members_set_role(
            team="Platform", channel="Project X", user="u-owner", role="member", config=cfg
        )
    )

    assert graph.body(graph.writes()[0])["roles"] == []


def test_set_role_to_the_current_role_changes_nothing(cfg: BlumkinConfig, graph: _Graph) -> None:
    result = _run(
        cm.channel_members_set_role(
            team="Platform", channel="Project X", user="u-owner", role="owner", config=cfg
        )
    )

    assert graph.writes() == [] and result["action"] == "none"


def test_a_bad_role_or_user_is_refused_before_any_call(cfg: BlumkinConfig, graph: _Graph) -> None:
    with pytest.raises(ValueError, match="--role"):
        _run(
            cm.channel_members_set_role(
                team="Platform", channel="Project X", user="u", role="admin", config=cfg
            )
        )
    with pytest.raises(ValueError, match="--user"):
        _run(cm.channel_members_add(team="Platform", channel="Project X", user="a/b", config=cfg))
    assert graph.calls == []


def test_a_write_whose_answer_is_not_seen_says_to_check_first(
    cfg: BlumkinConfig, graph: _Graph
) -> None:
    graph.handlers["DELETE"] = lambda _r: _refused(504)

    with pytest.raises(RuntimeError, match="channel members list"):
        _run(
            cm.channel_members_remove(
                team="Platform", channel="Project X", user="u-ana", config=cfg
            )
        )
    assert len(graph.writes()) == 1


def test_a_list_too_long_to_read_whole_is_refused_not_truncated(
    cfg: BlumkinConfig, graph: _Graph, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def endless(_request: Any, _model: Any, _errors: Any) -> Any:
        return ConversationMemberCollectionResponse(value=[], odata_next_link="https://next")

    graph.client.request_adapter.send_async = endless

    with pytest.raises(RuntimeError, match="not read whole"):
        _run(cm.channel_members_list(team="Platform", channel="Project X", config=cfg))


def test_the_dispatch_layer_refuses_with_the_toggle_off_before_any_graph_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text('[profiles.default]\nclient_id = "abc"\n')
    off = load_config()
    for skill, args in (
        ("channel.create", {"team": "T", "name": "N", "yes": True}),
        ("channel.members.list", {"team": "T", "channel": "C"}),
        ("team.members.list", {"team": "T"}),
    ):
        with pytest.raises(ScopeAddonDisabledError) as err:
            _run(run_skill(skill, args, config=off))
        assert "channel_manage_scopes" in str(err.value.hint)


def test_a_write_needs_yes_but_a_dry_run_does_not(
    cfg: BlumkinConfig, graph: _Graph, monkeypatch: pytest.MonkeyPatch
) -> None:
    for skill, args in (
        ("channel.create", {"team": "Platform", "name": "N"}),
        ("channel.members.add", {"team": "Platform", "channel": "Project X", "user": "u"}),
        ("channel.members.remove", {"team": "Platform", "channel": "Project X", "user": "u"}),
        (
            "channel.members.set-role",
            {"team": "Platform", "channel": "Project X", "user": "u", "role": "owner"},
        ),
    ):
        with pytest.raises(ConsentRequiredError):
            _run(run_skill(skill, args, config=cfg))
    assert graph.calls == []


def test_dry_run_through_the_dispatch_layer_needs_no_yes(cfg: BlumkinConfig, graph: _Graph) -> None:
    result = _run(
        run_skill("channel.create", {"team": "Platform", "name": "N", "dry_run": True}, config=cfg)
    )

    assert result["dry_run"] is True and graph.writes() == []


def _standard_channel(graph: _Graph) -> None:
    plain = _channel()
    plain.membership_type = SimpleNamespace(value="standard")
    graph.client.teams.by_team_id.return_value.channels.get = AsyncMock(
        return_value=SimpleNamespace(value=[plain])
    )


@pytest.mark.parametrize("verb", ["add", "remove", "set_role"])
def test_a_standard_channel_has_no_members_of_its_own_to_change(
    cfg: BlumkinConfig, graph: _Graph, verb: str
) -> None:
    _standard_channel(graph)
    extra = {"role": "owner"} if verb != "remove" else {}
    call = getattr(cm, f"channel_members_{verb}")

    with pytest.raises(ValueError, match="standard channel.*team members list"):
        _run(
            call(
                team="Platform",
                channel="Project X",
                user="u-ana",
                dry_run=True,
                config=cfg,
                **extra,
            )
        )
    assert graph.writes() == []


def test_a_guest_already_in_the_channel_counts_as_a_member(
    cfg: BlumkinConfig, graph: _Graph
) -> None:
    graph.members.append(_row("u-guest", "Gus Guest", "gus@x.com", "guest"))

    added = _run(
        cm.channel_members_add(team="Platform", channel="Project X", user="gus@x.com", config=cfg)
    )
    same = _run(
        cm.channel_members_set_role(
            team="Platform", channel="Project X", user="gus@x.com", role="member", config=cfg
        )
    )

    assert graph.writes() == []
    assert added["action"] == "none" and "nothing was changed" in added["note"]
    assert same["action"] == "none"


def test_a_guest_cannot_be_made_an_owner(cfg: BlumkinConfig, graph: _Graph) -> None:
    graph.members.append(_row("u-guest", "Gus Guest", "gus@x.com", "guest"))

    with pytest.raises(ValueError, match="guest cannot be an owner"):
        _run(
            cm.channel_members_set_role(
                team="Platform", channel="Project X", user="gus@x.com", role="owner", config=cfg
            )
        )
    with pytest.raises(ValueError, match="guest cannot be an owner"):
        _run(
            cm.channel_members_add(
                team="Platform", channel="Project X", user="gus@x.com", role="owner", config=cfg
            )
        )
    assert graph.writes() == []


def test_an_already_exists_refusal_says_so(cfg: BlumkinConfig, graph: _Graph) -> None:
    graph.handlers["POST"] = lambda _r: _refused(409, "A channel with that name already exists")

    with pytest.raises(ValueError, match="already exists"):
        _run(cm.channel_create(team="Platform", name="Project X", config=cfg))


@pytest.mark.parametrize(
    "path",
    [
        ("channel", "create"),
        ("channel", "members"),
        ("channel", "members", "list"),
        ("channel", "members", "add"),
        ("channel", "members", "remove"),
        ("channel", "members", "set-role"),
        ("team", "members"),
        ("team", "members", "list"),
    ],
)
def test_the_new_help_keeps_its_example_blocks_unwrapped(path: tuple[str, ...]) -> None:
    from click.testing import CliRunner

    from blumkin.cli import main

    out = CliRunner().invoke(main, [*path, "--help"]).output

    assert "\\b" not in out, "a literal backslash-b means the marker is written with two slashes"
    assert "  blumkin " in out


def test_a_guest_is_found_by_the_sign_in_name_that_encodes_their_email(
    cfg: BlumkinConfig, graph: _Graph
) -> None:
    graph.members.append(_row("u-guest", "Gus Guest", "gus@partner.com", "guest"))
    graph.handlers["DELETE"] = lambda _r: None

    result = _run(
        cm.channel_members_remove(
            team="Platform",
            channel="Project X",
            user="gus_partner.com#EXT#@brk.onmicrosoft.com",
            config=cfg,
        )
    )

    assert result["member"]["user_id"] == "u-guest"
    assert graph.writes()[0].path_parameters["member"] == "m-u-guest"


def test_a_sign_in_name_unlike_the_email_says_to_use_the_user_id(
    cfg: BlumkinConfig, graph: _Graph
) -> None:
    with pytest.raises(LookupError, match="user id"):
        _run(
            cm.channel_members_remove(
                team="Platform", channel="Project X", user="ana.m@corp.example", config=cfg
            )
        )
    assert graph.writes() == []


def test_a_plain_name_with_an_underscore_is_not_taken_for_a_guest_name() -> None:
    assert cm._guest_mail("ana_b@x.com") == ""
    assert cm._guest_mail("a_b.c#EXT#@t") == "a@b.c"


def test_an_empty_answer_is_not_reported_as_an_oversized_list(
    cfg: BlumkinConfig, graph: _Graph
) -> None:
    async def nothing(_request: Any, _model: Any, _errors: Any) -> Any:
        return None

    graph.client.request_adapter.send_async = nothing

    result = _run(cm.team_members_list(team="Platform", config=cfg))

    assert result["members"] == []


def test_an_apostrophe_in_a_sign_in_name_is_quoted_for_the_bind(
    cfg: BlumkinConfig, graph: _Graph
) -> None:
    graph.handlers["POST"] = lambda _r: _row("u-ob", "O'Brien", "o'brien@example.com")

    _run(
        cm.channel_members_add(
            team="Platform", channel="Project X", user="o'brien@example.com", config=cfg
        )
    )

    assert graph.body(graph.writes()[0])["user@odata.bind"].endswith(
        "/users('o''brien@example.com')"
    )


def test_the_owner_of_a_new_channel_is_checked_like_a_user(
    cfg: BlumkinConfig, graph: _Graph
) -> None:
    with pytest.raises(ValueError, match="--owner"):
        _run(
            cm.channel_create(
                team="Platform", name="X", kind="private", owner="a/b", dry_run=True, config=cfg
            )
        )
    assert graph.calls == []


def test_a_channel_shared_in_from_another_team_is_refused(
    cfg: BlumkinConfig, graph: _Graph
) -> None:
    team = graph.client.teams.by_team_id.return_value
    team.channels.get = AsyncMock(return_value=SimpleNamespace(value=[]))
    team.incoming_channels.get = AsyncMock(
        return_value=SimpleNamespace(
            value=[
                SimpleNamespace(
                    id="s1",
                    display_name="Elsewhere",
                    description=None,
                    membership_type=SimpleNamespace(value="shared"),
                )
            ]
        )
    )

    with pytest.raises(ValueError, match="shared into team"):
        _run(
            cm.channel_members_add(
                team="Platform", channel="Elsewhere", user="u-ana", dry_run=True, config=cfg
            )
        )
    assert graph.writes() == []


def test_a_guest_sign_in_name_is_percent_encoded_in_the_bind(
    cfg: BlumkinConfig, graph: _Graph
) -> None:
    graph.handlers["POST"] = lambda _r: _row("u-g", "Gus", "gus@partner.com", "guest")

    _run(
        cm.channel_members_add(
            team="Platform",
            channel="Project X",
            user="gus_partner.com#EXT#@brk.onmicrosoft.com",
            config=cfg,
        )
    )

    bind = graph.body(graph.writes()[0])["user@odata.bind"]
    assert "#" not in bind and "%23EXT%23@brk.onmicrosoft.com" in bind


def test_a_refused_read_does_not_ask_for_ownership(cfg: BlumkinConfig, graph: _Graph) -> None:
    async def refuse(_request: Any, _model: Any, _errors: Any) -> Any:
        raise _refused(403, "Forbidden")

    graph.client.request_adapter.send_async = refuse

    with pytest.raises(ChannelAccessError) as err:
        _run(cm.team_members_list(team="Platform", config=cfg))
    assert "owner" not in str(err.value) and "member of" in str(err.value)


def test_a_scope_refusal_hint_does_not_claim_nothing_was_sent(
    cfg: BlumkinConfig, graph: _Graph
) -> None:
    graph.handlers["POST"] = lambda _r: _refused(403, "Missing scope permissions on the request")

    with pytest.raises(ScopeAddonDisabledError) as err:
        _run(cm.channel_create(team="Platform", name="X", config=cfg))
    assert "Nothing was sent" not in str(err.value.hint)


def test_the_scope_report_covers_the_manage_scopes(cfg: BlumkinConfig) -> None:
    from blumkin.auth import channel_scope_report

    report = channel_scope_report(cfg, ["ChannelMessage.Read.All"])

    assert report["manage_toggle"] is True
    assert {"Channel.Create", "ChannelMember.ReadWrite.All"} <= set(report["missing"])
    assert "Channel.Create" in report["next_step"] and "admin" in report["next_step"]


def test_the_guest_marker_is_matched_without_regard_to_case() -> None:
    assert cm._guest_mail("gus_partner.com#ext#@brk.onmicrosoft.com") == "gus@partner.com"
    assert cm._guest_mail("gus_partner.com#EXT#@brk.onmicrosoft.com") == "gus@partner.com"


def test_add_does_not_take_an_unrelated_display_name_for_the_person(
    cfg: BlumkinConfig, graph: _Graph
) -> None:
    graph.members.append(_row("u-odd", "new@example.com", "other@example.com"))
    graph.handlers["POST"] = lambda _r: _row("u-new", "New", "new@example.com")

    result = _run(
        cm.channel_members_add(
            team="Platform", channel="Project X", user="new@example.com", config=cfg
        )
    )

    assert result["action"] == "add" and len(graph.writes()) == 1


def test_remove_and_set_role_say_exactly_who_was_matched(cfg: BlumkinConfig, graph: _Graph) -> None:
    result = _run(
        cm.channel_members_remove(
            team="Platform", channel="Project X", user="ana@example.com", dry_run=True, config=cfg
        )
    )

    lines = cm.format_member_change_human(result)
    assert any("matched: Ana Member" in line and "user_id=u-ana" in line for line in lines)


def test_adding_by_a_sign_in_name_unlike_the_email_is_a_no_op_not_a_failure(
    cfg: BlumkinConfig, graph: _Graph
) -> None:
    graph.handlers["POST"] = lambda _r: _refused(409, "Conversation member already exists")

    result = _run(
        cm.channel_members_add(
            team="Platform", channel="Project X", user="ana.m@corp.example", config=cfg
        )
    )

    assert result["action"] == "none" and result["member"] is None
    assert "already in this channel" in result["note"] and "nothing was changed" in result["note"]
    assert cm.format_member_change_human(result)[0] == result["note"]


def test_a_guest_sign_in_name_never_selects_a_non_guest_with_the_same_mail(
    cfg: BlumkinConfig, graph: _Graph
) -> None:
    graph.members.append(_row("u-other", "Gus Other", "gus@partner.com"))

    with pytest.raises(LookupError, match="not a member"):
        _run(
            cm.channel_members_remove(
                team="Platform",
                channel="Project X",
                user="gus_partner.com#EXT#@brk.onmicrosoft.com",
                dry_run=True,
                config=cfg,
            )
        )
    assert graph.writes() == []


def test_a_body_that_cannot_be_read_after_a_write_is_an_unseen_answer(
    cfg: BlumkinConfig, graph: _Graph
) -> None:
    def broken(_r: Any) -> Any:
        raise json.JSONDecodeError("bad", "", 0)

    graph.handlers["POST"] = broken
    with pytest.raises(RuntimeError, match="may or may not"):
        _run(cm.channel_create(team="Platform", name="X", config=cfg))
    with pytest.raises(RuntimeError, match="could not be read"):
        _run(
            cm.channel_members_add(
                team="Platform", channel="Project X", user="new@example.com", config=cfg
            )
        )


def test_an_email_never_falls_back_to_a_display_name(cfg: BlumkinConfig, graph: _Graph) -> None:
    graph.members.append(_row("u-odd", "zed@example.com", "other@example.com"))

    with pytest.raises(LookupError, match="not a member"):
        _run(
            cm.channel_members_remove(
                team="Platform", channel="Project X", user="zed@example.com", config=cfg
            )
        )
    assert graph.writes() == []


_REAL_DUPLICATE = (
    "Failed to execute Templates backend request CreateChannelRequest. Request Method: POST, "
    "Response Status Code: BadRequest, ErrorMessage : "
    '{"errors":[{"message":"Channel DisplayName already exists, please use another name.",'
    '"errorCode":"ChannelNameAlreadyExist"}]}'
)


def test_a_duplicate_channel_name_gets_a_clear_message_not_the_raw_backend_text(
    cfg: BlumkinConfig, graph: _Graph
) -> None:
    """The wording Graph really sent for a second create of the same name (#960)."""
    graph.handlers["POST"] = lambda _r: _refused(400, _REAL_DUPLICATE)

    with pytest.raises(ValueError) as err:
        _run(cm.channel_create(team="Platform", name="Project X", kind="private", config=cfg))

    text = str(err.value)
    assert "already exists" in text and "'Project X'" in text and "nothing was created" in text
    assert "channel list" in text
    assert "Templates backend" not in text and "x-operationid" not in text.lower()


def test_a_conflict_status_on_create_is_also_a_duplicate(cfg: BlumkinConfig, graph: _Graph) -> None:
    graph.handlers["POST"] = lambda _r: _refused(409, "Conflict")

    with pytest.raises(ValueError, match="already exists.*nothing was created"):
        _run(cm.channel_create(team="Platform", name="Project X", config=cfg))


def test_an_unrelated_400_on_create_keeps_graphs_own_message(
    cfg: BlumkinConfig, graph: _Graph
) -> None:
    graph.handlers["POST"] = lambda _r: _refused(400, "The display name is too long")

    with pytest.raises(ODataError):
        _run(cm.channel_create(team="Platform", name="Project X", config=cfg))
