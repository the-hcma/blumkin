"""Teams channel reads behind the channel_scopes toggle (issue #850)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from msgraph.generated.models.o_data_errors.main_error import MainError
from msgraph.generated.models.o_data_errors.o_data_error import ODataError

from blumkin.auth import BASE_SCOPES, CHANNEL_SCOPES, effective_scopes
from blumkin.config import BlumkinConfig, load_config
from blumkin.providers.kind import ProviderKind
from blumkin.skills.channel import (
    channel_last,
    channel_list,
    format_channel_last_human,
    format_channel_list_human,
    format_team_list_human,
    team_list,
)
from blumkin.skills.dispatch import run_skill
from blumkin.skills.errors import (
    ChannelAccessError,
    ScopeAddonDisabledError,
    classify_exception,
)

_TEAM = SimpleNamespace(id="t1", display_name="Platform")
_OTHER = SimpleNamespace(id="t2", display_name="Platform Ops")


def _channel(cid: str, name: str, kind: str = "standard") -> SimpleNamespace:
    return SimpleNamespace(
        id=cid, display_name=name, description=None, membership_type=SimpleNamespace(value=kind)
    )


def _post(mid: str, text: str, when: str, who: str = "Sam Rivera") -> SimpleNamespace:
    return SimpleNamespace(
        id=mid,
        message_type=None,
        body=SimpleNamespace(content=text, content_type=SimpleNamespace(value="text")),
        created_date_time=when,
        from_=SimpleNamespace(user=SimpleNamespace(display_name=who, id="u1")),
    )


def _cfg() -> BlumkinConfig:
    return cast(BlumkinConfig, SimpleNamespace(client_id="x"))


def _client(
    monkeypatch: pytest.MonkeyPatch,
    *,
    teams: list[Any] | None = None,
    channels: list[Any] | None = None,
    posts: list[Any] | None = None,
    replies: list[Any] | None = None,
    messages_error: Exception | None = None,
    shared: list[Any] | None = None,
    shared_error: Exception | None = None,
) -> MagicMock:
    client = MagicMock()
    client.me.joined_teams.get = AsyncMock(
        return_value=SimpleNamespace(value=teams if teams is not None else [_TEAM])
    )
    team = client.teams.by_team_id.return_value
    team.channels.get = AsyncMock(
        return_value=SimpleNamespace(
            value=channels if channels is not None else [_channel("c1", "General")]
        )
    )
    if shared_error is not None:
        team.incoming_channels.get = AsyncMock(side_effect=shared_error)
    else:
        team.incoming_channels.get = AsyncMock(return_value=SimpleNamespace(value=shared or []))
    chan = team.channels.by_channel_id.return_value
    if messages_error is not None:
        chan.messages.get = AsyncMock(side_effect=messages_error)
    else:
        chan.messages.get = AsyncMock(
            return_value=SimpleNamespace(value=posts or [], odata_next_link=None)
        )
    chan.messages.by_chat_message_id.return_value.replies.get = AsyncMock(
        return_value=SimpleNamespace(value=replies or [])
    )
    monkeypatch.setattr("blumkin.skills.channel.create_graph_client", lambda _cfg: client)
    return client


# --- scopes and the toggle


def test_a_profile_without_the_toggle_requests_exactly_the_base_scopes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text('[profiles.default]\nclient_id = "abc"\n')
    assert effective_scopes(load_config()) == list(BASE_SCOPES)


def test_the_toggle_adds_only_the_channel_read_scopes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        '[profiles.default]\nclient_id = "abc"\nchannel_scopes = true\n'
    )
    scopes = effective_scopes(load_config())
    assert scopes == [*BASE_SCOPES, *CHANNEL_SCOPES]
    assert CHANNEL_SCOPES == [
        "Channel.ReadBasic.All",
        "ChannelMessage.Read.All",
        "Team.ReadBasic.All",
    ]


def test_a_personal_account_never_requests_the_channel_scopes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        '[profiles.default]\nclient_id = "abc"\naccount_type = "personal"\nchannel_scopes = true\n'
    )
    assert not set(CHANNEL_SCOPES) & set(effective_scopes(load_config()))


@pytest.mark.parametrize(
    "skill",
    [
        "channel.list",
        "channel.last",
        "channel.thread",
        "channel.attachments",
        "channel.attachments.download",
    ],
)
def test_with_the_toggle_off_both_skills_refuse_before_any_graph_call(
    skill: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    forbidden = MagicMock(side_effect=AssertionError("no Graph call with the toggle off"))
    monkeypatch.setattr("blumkin.skills.channel.create_graph_client", forbidden)
    config = SimpleNamespace(
        provider=ProviderKind.MICROSOFT,
        account_type="organizational",
        channel_scopes=False,
        wo1162425_scopes=False,
        docs_scopes=False,
    )
    args = (
        {"team": "P"}
        if skill == "channel.list"
        else {"team": "Platform", "channel": "General", "message_id": "m1", "out": "x", "all": True}
    )
    with pytest.raises(ScopeAddonDisabledError, match="channel list / last") as err:
        asyncio.run(run_skill(skill, args, config=cast(Any, config)))
    assert "channel_scopes = true" in (err.value.hint or "")
    assert "admin consent" in str(err.value)
    forbidden.assert_not_called()


# --- channel list


def test_list_shows_each_channel_with_its_type(monkeypatch: pytest.MonkeyPatch) -> None:
    _client(
        monkeypatch,
        channels=[_channel("c2", "Secret", "private"), _channel("c1", "General")],
    )
    payload = asyncio.run(channel_list(team="platform", config=_cfg()))
    assert [(c["name"], c["type"]) for c in payload["items"]] == [
        ("General", "standard"),
        ("Secret", "private"),
    ]
    assert payload["team"] == {"archived": False, "id": "t1", "name": "Platform"}
    assert "Secret [private] id=c2" in "\n".join(format_channel_list_human(payload))


def test_an_ambiguous_team_name_is_refused_with_the_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    _client(monkeypatch, teams=[_TEAM, _OTHER])
    with pytest.raises(ValueError, match=r"ambiguous team.*t1.*t2"):
        asyncio.run(channel_list(team="Plat", config=_cfg()))


def test_an_exact_team_name_wins_over_a_longer_match(monkeypatch: pytest.MonkeyPatch) -> None:
    _client(monkeypatch, teams=[_TEAM, _OTHER])
    payload = asyncio.run(channel_list(team="Platform", config=_cfg()))
    assert payload["team"]["id"] == "t1"


def test_a_team_can_be_given_by_id(monkeypatch: pytest.MonkeyPatch) -> None:
    _client(monkeypatch, teams=[_TEAM, _OTHER])
    assert asyncio.run(channel_list(team="t2", config=_cfg()))["team"]["id"] == "t2"


def test_an_unknown_team_is_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    _client(monkeypatch)
    with pytest.raises(LookupError, match="no team matched"):
        asyncio.run(channel_list(team="Nope", config=_cfg()))


# --- channel last


def test_last_returns_newest_first_with_the_chat_last_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _client(
        monkeypatch,
        posts=[
            _post("m1", "old", "2026-12-01T10:00:00Z"),
            _post("m2", "new", "2026-12-02T10:00:00Z"),
        ],
    )
    payload = asyncio.run(channel_last(team="Platform", channel="General", n=5, config=_cfg()))
    assert [i["id"] for i in payload["items"]] == ["m2", "m1"]
    first = payload["items"][0]
    assert {"body_text", "body_html", "from_name", "created", "id"} <= set(first)
    assert first["from_name"] == "Sam Rivera"
    assert payload["channel"]["name"] == "General"
    assert "Sam Rivera: new" in "\n".join(format_channel_last_human(payload))


def test_last_honours_n_and_skips_system_events(monkeypatch: pytest.MonkeyPatch) -> None:
    system = _post("sys", "joined", "2026-12-03T10:00:00Z")
    system.message_type = SimpleNamespace(value="systemEventMessage")
    _client(
        monkeypatch,
        posts=[
            system,
            _post("m2", "b", "2026-12-02T10:00:00Z"),
            _post("m1", "a", "2026-12-01T10:00:00Z"),
        ],
    )
    payload = asyncio.run(channel_last(team="Platform", channel="General", n=1, config=_cfg()))
    assert [i["id"] for i in payload["items"]] == ["m2"]


def test_replies_are_included_oldest_first_only_when_asked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client(
        monkeypatch,
        posts=[_post("m1", "question", "2026-12-01T10:00:00Z")],
        replies=[
            _post("r2", "later", "2026-12-01T12:00:00Z"),
            _post("r1", "first", "2026-12-01T11:00:00Z"),
        ],
    )
    plain = asyncio.run(channel_last(team="Platform", channel="General", config=_cfg()))
    assert plain["items"][0]["replies"] is None
    with_replies = asyncio.run(
        channel_last(team="Platform", channel="General", replies=True, config=_cfg())
    )
    assert [r["id"] for r in with_replies["items"][0]["replies"]] == ["r1", "r2"]
    assert client.teams.by_team_id.called


def test_an_ambiguous_channel_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _client(monkeypatch, channels=[_channel("c1", "Dev Team"), _channel("c2", "Dev Ops")])
    with pytest.raises(ValueError, match=r"ambiguous channel.*c1.*c2"):
        asyncio.run(channel_last(team="Platform", channel="Dev", config=_cfg()))


def test_n_must_be_positive() -> None:
    with pytest.raises(ValueError, match="--n must be >= 1"):
        asyncio.run(channel_last(team="p", channel="c", n=0, config=_cfg()))


# --- failure modes


def _odata(status: int, message: str) -> ODataError:
    return ODataError(response_status_code=status, error=MainError(message=message))


def test_a_missing_scope_403_names_the_toggle_and_the_consent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _client(monkeypatch, messages_error=_odata(403, "Missing scope permissions on the request"))
    with pytest.raises(ScopeAddonDisabledError, match="channel scopes") as err:
        asyncio.run(channel_last(team="Platform", channel="General", config=_cfg()))
    assert "channel_scopes = true" in (err.value.hint or "")


def test_a_private_channel_the_user_is_not_in_reads_as_not_a_member(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _client(
        monkeypatch,
        channels=[_channel("c9", "Secret", "private")],
        messages_error=_odata(403, "Forbidden"),
    )
    with pytest.raises(ChannelAccessError, match="not a member of the private channel 'Secret'"):
        asyncio.run(channel_last(team="Platform", channel="Secret", config=_cfg()))


def test_an_expired_session_stays_an_auth_error(monkeypatch: pytest.MonkeyPatch) -> None:
    _client(monkeypatch, messages_error=_odata(401, "token expired"))
    with pytest.raises(ODataError):
        asyncio.run(channel_last(team="Platform", channel="General", config=_cfg()))


def test_google_refuses_channels() -> None:
    from blumkin.providers.google_provider import GoogleWorkspaceProvider

    provider = GoogleWorkspaceProvider.__new__(GoogleWorkspaceProvider)
    with pytest.raises(ValueError, match="Microsoft Teams only"):
        asyncio.run(provider.channel_list(team="x"))
    with pytest.raises(ValueError, match="Microsoft Teams only"):
        asyncio.run(provider.channel_last(team="x", channel="y"))


# --- paging


def _paged(first: list[Any], *rest: list[Any]) -> Any:
    """A Graph-style collection whose pages are linked by odata_next_link."""
    pages = [first, *rest]

    def page(index: int) -> SimpleNamespace:
        last = index + 1 >= len(pages)
        return SimpleNamespace(
            value=pages[index], odata_next_link=None if last else f"link-{index + 1}"
        )

    return page


def test_channels_on_a_later_page_are_listed_and_found_by_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client(monkeypatch)
    page = _paged([_channel("c1", "General")], [_channel("c2", "Later")])
    channels = client.teams.by_team_id.return_value.channels
    channels.get = AsyncMock(return_value=page(0))
    channels.with_url.return_value.get = AsyncMock(return_value=page(1))
    listed = asyncio.run(channel_list(team="Platform", config=_cfg()))
    assert [c["id"] for c in listed["items"]] == ["c1", "c2"]
    last = asyncio.run(channel_last(team="Platform", channel="c2", config=_cfg()))
    assert last["channel"]["id"] == "c2"


def test_a_later_page_name_is_part_of_the_ambiguity_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client(monkeypatch)
    page = _paged([_channel("c1", "Dev Team")], [_channel("c2", "Dev Ops")])
    channels = client.teams.by_team_id.return_value.channels
    channels.get = AsyncMock(return_value=page(0))
    channels.with_url.return_value.get = AsyncMock(return_value=page(1))
    with pytest.raises(ValueError, match="ambiguous channel"):
        asyncio.run(channel_last(team="Platform", channel="Dev", config=_cfg()))


def test_the_newest_root_post_is_found_behind_busy_old_threads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client(monkeypatch)
    old = [_post(f"o{i}", "old", f"2026-11-{i + 1:02d}T10:00:00Z") for i in range(3)]
    page = _paged(old, [_post("new", "newest", "2026-12-02T10:00:00Z")])
    messages = client.teams.by_team_id.return_value.channels.by_channel_id.return_value.messages
    messages.get = AsyncMock(return_value=page(0))
    messages.with_url.return_value.get = AsyncMock(return_value=page(1))
    payload = asyncio.run(channel_last(team="Platform", channel="General", n=1, config=_cfg()))
    assert [i["id"] for i in payload["items"]] == ["new"]
    assert payload["complete"] is True


def test_replies_are_fetched_only_for_the_selected_posts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client(
        monkeypatch,
        posts=[_post(f"m{i}", "x", f"2026-12-{i + 1:02d}T10:00:00Z") for i in range(6)],
    )
    asyncio.run(channel_last(team="Platform", channel="General", n=2, replies=True, config=_cfg()))
    messages = client.teams.by_team_id.return_value.channels.by_channel_id.return_value.messages
    assert messages.by_chat_message_id.call_count == 2


def test_a_long_thread_returns_every_reply_page(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client(monkeypatch, posts=[_post("m1", "q", "2026-12-01T10:00:00Z")])
    page = _paged(
        [_post("r1", "a", "2026-12-01T11:00:00Z")], [_post("r2", "b", "2026-12-01T12:00:00Z")]
    )
    messages = client.teams.by_team_id.return_value.channels.by_channel_id.return_value.messages
    thread = messages.by_chat_message_id.return_value.replies
    thread.get = AsyncMock(return_value=page(0))
    thread.with_url.return_value.get = AsyncMock(return_value=page(1))
    payload = asyncio.run(
        channel_last(team="Platform", channel="General", replies=True, config=_cfg())
    )
    assert [r["id"] for r in payload["items"][0]["replies"]] == ["r1", "r2"]


def test_a_very_long_channel_says_the_scan_was_not_complete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client(monkeypatch)
    endless = SimpleNamespace(
        value=[_post("m", "x", "2026-12-01T10:00:00Z")], odata_next_link="more"
    )
    messages = client.teams.by_team_id.return_value.channels.by_channel_id.return_value.messages
    messages.get = AsyncMock(return_value=endless)
    messages.with_url.return_value.get = AsyncMock(return_value=endless)
    payload = asyncio.run(channel_last(team="Platform", channel="General", config=_cfg()))
    assert payload["complete"] is False


def test_an_invalid_channel_scopes_value_is_a_config_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from blumkin.providers.kind import ProviderConfigError

    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        '[profiles.default]\nclient_id = "abc"\nchannel_scopes = "treu"\n'
    )
    with pytest.raises(ProviderConfigError, match="channel_scopes"):
        load_config()


def test_a_team_named_missing_is_a_usage_error_not_an_auth_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from blumkin.skills.errors import classify_exception

    _client(
        monkeypatch,
        teams=[
            SimpleNamespace(id="t1", display_name="Missing Persons"),
            SimpleNamespace(id="t2", display_name="Missing Link"),
        ],
    )
    with pytest.raises(ValueError, match="ambiguous team") as err:
        asyncio.run(channel_list(team="Missing", config=_cfg()))
    info = classify_exception(err.value)
    assert info.slug == "usage_error" and info.exit_code == 2


def test_the_human_output_warns_when_the_scan_or_a_thread_is_incomplete() -> None:
    payload = {
        "team": {"name": "P"},
        "channel": {"name": "G"},
        "complete": False,
        "items": [
            {
                "created": "t",
                "from_name": "Sam",
                "body_text": "q",
                "replies": [],
                "replies_complete": False,
            }
        ],
    }
    text = "\n".join(format_channel_last_human(payload))
    assert "a newer post may be missing" in text
    assert "more replies than were read" in text


def test_a_plain_403_on_a_standard_channel_is_a_not_found_access_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _client(monkeypatch, messages_error=_odata(403, "Forbidden"))
    with pytest.raises(ChannelAccessError, match="may not be a member") as err:
        asyncio.run(channel_last(team="Platform", channel="General", config=_cfg()))
    info = classify_exception(err.value)
    assert (info.slug, info.exit_code) == ("not_found", 5)


def test_a_404_on_a_private_channel_reads_as_not_a_member(monkeypatch: pytest.MonkeyPatch) -> None:
    _client(
        monkeypatch,
        channels=[_channel("c9", "Secret", "private")],
        messages_error=_odata(404, "Not found"),
    )
    with pytest.raises(ChannelAccessError, match="not a member of the private channel"):
        asyncio.run(channel_last(team="Platform", channel="Secret", config=_cfg()))


def test_a_403_listing_the_teams_names_the_channel_toggle(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client(monkeypatch)
    client.me.joined_teams.get = AsyncMock(side_effect=_odata(403, "Missing scope permissions"))
    with pytest.raises(ScopeAddonDisabledError, match="channel scopes") as err:
        asyncio.run(channel_list(team="Platform", config=_cfg()))
    assert "channel_scopes = true" in (err.value.hint or "")


def test_a_graph_error_fetching_replies_is_translated(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client(monkeypatch, posts=[_post("m1", "q", "2026-12-01T10:00:00Z")])
    messages = client.teams.by_team_id.return_value.channels.by_channel_id.return_value.messages
    messages.by_chat_message_id.return_value.replies.get = AsyncMock(
        side_effect=_odata(403, "Forbidden")
    )
    with pytest.raises(ChannelAccessError):
        asyncio.run(channel_last(team="Platform", channel="General", replies=True, config=_cfg()))


def test_replies_complete_is_false_in_the_payload_when_a_thread_is_capped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client(monkeypatch, posts=[_post("m1", "q", "2026-12-01T10:00:00Z")])
    endless = SimpleNamespace(
        value=[_post("r", "a", "2026-12-01T11:00:00Z")], odata_next_link="more"
    )
    messages = client.teams.by_team_id.return_value.channels.by_channel_id.return_value.messages
    thread = messages.by_chat_message_id.return_value.replies
    thread.get = AsyncMock(return_value=endless)
    thread.with_url.return_value.get = AsyncMock(return_value=endless)
    payload = asyncio.run(
        channel_last(team="Platform", channel="General", replies=True, config=_cfg())
    )
    assert payload["items"][0]["replies_complete"] is False


def test_system_event_replies_are_hidden_like_system_event_posts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system = _post("sys", "member added", "2026-12-01T11:30:00Z")
    system.message_type = SimpleNamespace(value="systemEventMessage")
    _client(
        monkeypatch,
        posts=[_post("m1", "q", "2026-12-01T10:00:00Z")],
        replies=[_post("r1", "answer", "2026-12-01T11:00:00Z"), system],
    )
    payload = asyncio.run(
        channel_last(team="Platform", channel="General", replies=True, config=_cfg())
    )
    assert [r["id"] for r in payload["items"][0]["replies"]] == ["r1"]


# --- the write toggle and the doctor report (issue #855)


def _profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra: str) -> BlumkinConfig:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text(f'[profiles.default]\nclient_id = "abc"\n{extra}\n')
    return load_config()


def test_the_write_toggle_adds_the_send_scope_and_implies_the_read_scopes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from blumkin.auth import CHANNEL_WRITE_SCOPES

    cfg = _profile(tmp_path, monkeypatch, "channel_write_scopes = true")
    assert cfg.channel_scopes is True and cfg.channel_write_scopes is True
    assert effective_scopes(cfg) == [*BASE_SCOPES, *CHANNEL_SCOPES, *CHANNEL_WRITE_SCOPES]
    assert CHANNEL_WRITE_SCOPES == ["ChannelMessage.Send"]


def test_the_read_toggle_alone_does_not_request_the_send_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _profile(tmp_path, monkeypatch, "channel_scopes = true")
    assert "ChannelMessage.Send" not in effective_scopes(cfg)
    assert cfg.channel_write_scopes is False


def test_an_invalid_write_toggle_is_a_config_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from blumkin.providers.kind import ProviderConfigError

    with pytest.raises(ProviderConfigError, match="channel_write_scopes"):
        _profile(tmp_path, monkeypatch, 'channel_write_scopes = "yes please"')


def test_a_personal_account_never_requests_the_send_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _profile(tmp_path, monkeypatch, 'account_type = "personal"\nchannel_write_scopes = true')
    assert "ChannelMessage.Send" not in effective_scopes(cfg)


def test_the_report_says_off_when_neither_toggle_is_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from blumkin.auth import channel_scope_report

    report = channel_scope_report(_profile(tmp_path, monkeypatch, ""), [])
    assert report["applicable"] is True and report["requested"] == []
    assert "channel_scopes = true" in report["next_step"]


def test_the_report_lists_missing_scopes_and_says_to_log_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from blumkin.auth import channel_scope_report

    cfg = _profile(tmp_path, monkeypatch, "channel_write_scopes = true")
    report = channel_scope_report(cfg, ["Team.ReadBasic.All", "ChannelMessage.Send"])
    assert report["granted"] == ["Team.ReadBasic.All", "ChannelMessage.Send"]
    assert report["missing"] == ["Channel.ReadBasic.All", "ChannelMessage.Read.All"]
    assert "blumkin auth login" in report["next_step"] and "admin" in report["next_step"]
    assert report["read_toggle"] is True and report["write_toggle"] is True


def test_the_report_is_clean_when_every_requested_scope_is_granted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from blumkin.auth import channel_scope_report

    cfg = _profile(tmp_path, monkeypatch, "channel_scopes = true")
    report = channel_scope_report(cfg, [*CHANNEL_SCOPES, "User.Read"])
    assert report["missing"] == [] and report["next_step"] is None


def test_the_report_does_not_apply_to_personal_accounts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from blumkin.auth import channel_scope_report

    cfg = _profile(tmp_path, monkeypatch, 'account_type = "personal"')
    assert channel_scope_report(cfg, []) == {"applicable": False}


def test_the_doctor_prints_the_channel_report_in_json_and_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    from click.testing import CliRunner

    from blumkin.cli import main

    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        '[profiles.default]\nclient_id = "abc"\nchannel_scopes = true\n'
    )
    as_json = CliRunner().invoke(main, ["doctor", "--json"])
    report = json.loads(as_json.stdout)["channel_scopes"]
    assert report["applicable"] is True and report["read_toggle"] is True
    assert set(report["requested"]) == set(CHANNEL_SCOPES)
    text = CliRunner().invoke(main, ["doctor"]).stdout
    assert "channel_scopes: read=True write=False" in text
    assert "missing: " in text and "next: run `blumkin auth login`" in text


def test_the_report_compares_scope_names_case_insensitively(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from blumkin.auth import channel_scope_report

    cfg = _profile(tmp_path, monkeypatch, "channel_scopes = true")
    report = channel_scope_report(cfg, ["channelmessage.read.all", "TEAM.READBASIC.ALL"])
    assert report["missing"] == ["Channel.ReadBasic.All"]
    assert report["granted"] == ["ChannelMessage.Read.All", "Team.ReadBasic.All"]


# --- discovery: teams, shared channels, notes (issue #858)


def test_team_list_returns_joined_teams_sorted_with_archived_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old = SimpleNamespace(id="t9", display_name="Zeta", is_archived=True)
    _client(monkeypatch, teams=[old, _TEAM])
    payload = asyncio.run(team_list(config=_cfg()))
    assert [(t["name"], t["archived"]) for t in payload["items"]] == [
        ("Platform", False),
        ("Zeta", True),
    ]
    assert "Only teams you have joined" in payload["notes"][0]


def test_team_list_human_output_marks_archived_teams(monkeypatch: pytest.MonkeyPatch) -> None:
    old = SimpleNamespace(id="t9", display_name="Zeta", is_archived=True)
    _client(monkeypatch, teams=[old])
    lines = format_team_list_human(asyncio.run(team_list(config=_cfg())))
    assert "  Zeta [archived] id=t9" in lines


def test_channel_list_includes_shared_channels_typed_shared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _client(
        monkeypatch,
        channels=[_channel("c1", "General"), _channel("c2", "Board", "private")],
        shared=[_channel("c3", "Partners", "shared")],
    )
    payload = asyncio.run(channel_list(team="Platform", config=_cfg()))
    assert {(c["name"], c["type"]) for c in payload["items"]} == {
        ("General", "standard"),
        ("Board", "private"),
        ("Partners", "shared"),
    }


def test_a_shared_channel_already_in_the_team_listing_is_not_duplicated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _client(
        monkeypatch,
        channels=[_channel("c1", "General")],
        shared=[_channel("c1", "General", "shared")],
    )
    payload = asyncio.run(channel_list(team="Platform", config=_cfg()))
    assert [c["id"] for c in payload["items"]] == ["c1"]


@pytest.mark.parametrize("status", [403, 404])
def test_a_refused_shared_channel_read_leaves_the_rest_of_the_listing(
    status: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    _client(monkeypatch, shared_error=_odata(status, "Forbidden"))
    payload = asyncio.run(channel_list(team="Platform", config=_cfg()))
    assert [c["name"] for c in payload["items"]] == ["General"]


def test_an_expired_session_on_the_shared_read_stays_an_auth_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _client(monkeypatch, shared_error=_odata(401, "token expired"))
    with pytest.raises(ODataError):
        asyncio.run(channel_list(team="Platform", config=_cfg()))


def test_channel_list_says_a_private_channel_may_be_invisible(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _client(monkeypatch)
    lines = format_channel_list_human(asyncio.run(channel_list(team="Platform", config=_cfg())))
    assert any("private channel appears only if you are a member" in line for line in lines)


def test_an_ambiguous_team_name_lists_the_candidates_instead_of_guessing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from blumkin.skills.errors import ChannelSelectorError

    _client(monkeypatch, teams=[_TEAM, _OTHER])
    with pytest.raises(ChannelSelectorError, match=r"t1.*t2|t2.*t1"):
        asyncio.run(channel_list(team="platf", config=_cfg()))


def test_team_list_with_the_toggle_off_refuses_before_any_graph_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    forbidden = MagicMock(side_effect=AssertionError("no Graph call with the toggle off"))
    monkeypatch.setattr("blumkin.skills.channel.create_graph_client", forbidden)
    config = SimpleNamespace(
        provider=ProviderKind.MICROSOFT,
        account_type="organizational",
        channel_scopes=False,
        wo1162425_scopes=False,
        docs_scopes=False,
    )
    with pytest.raises(ScopeAddonDisabledError):
        asyncio.run(run_skill("team.list", {}, config=cast(Any, config)))


def test_a_consent_403_on_the_shared_read_is_not_hidden(monkeypatch: pytest.MonkeyPatch) -> None:
    _client(monkeypatch, shared_error=_odata(403, "Missing scope permissions on the request"))
    with pytest.raises(ScopeAddonDisabledError):
        asyncio.run(channel_list(team="Platform", config=_cfg()))


def test_channel_last_makes_no_shared_read_when_the_channel_is_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client(monkeypatch, shared_error=_odata(500, "must not be called"))
    asyncio.run(channel_last(team="Platform", channel="c1", config=_cfg()))
    client.teams.by_team_id.return_value.incoming_channels.get.assert_not_called()


def test_channel_last_on_a_shared_channel_says_it_is_not_readable_yet(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from blumkin.skills.errors import ChannelSelectorError

    _client(monkeypatch, shared=[_channel("c3", "Partners", "shared")])
    with pytest.raises(ChannelSelectorError, match="shared into team .* not supported yet"):
        asyncio.run(channel_last(team="Platform", channel="Partners", config=_cfg()))


def test_team_list_is_refused_on_a_google_profile() -> None:
    from blumkin.providers.google_provider import GoogleWorkspaceProvider

    provider = GoogleWorkspaceProvider.__new__(GoogleWorkspaceProvider)
    with pytest.raises(ValueError, match="Microsoft Teams only"):
        asyncio.run(provider.team_list())


def test_team_list_is_refused_on_a_personal_microsoft_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    forbidden = MagicMock(side_effect=AssertionError("no Graph call on a personal account"))
    monkeypatch.setattr("blumkin.skills.channel.create_graph_client", forbidden)
    config = SimpleNamespace(
        provider=ProviderKind.MICROSOFT,
        account_type="personal",
        channel_scopes=True,
        wo1162425_scopes=False,
        docs_scopes=False,
    )
    with pytest.raises(Exception, match="personal"):
        asyncio.run(run_skill("team.list", {}, config=cast(Any, config)))


def test_a_partial_name_of_a_shared_in_channel_gets_the_shared_explanation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from blumkin.skills.errors import ChannelSelectorError

    _client(monkeypatch, shared=[_channel("c3", "Partners", "shared")])
    with pytest.raises(ChannelSelectorError, match="'Partners' is a channel shared into team"):
        asyncio.run(channel_last(team="Platform", channel="Partn", config=_cfg()))


def test_channel_list_marks_only_channels_hosted_elsewhere_as_shared_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _client(
        monkeypatch,
        channels=[_channel("c1", "Own shared", "shared")],
        shared=[_channel("c3", "Partners", "shared")],
    )
    payload = asyncio.run(channel_list(team="Platform", config=_cfg()))
    assert {c["name"]: c["shared_in"] for c in payload["items"]} == {
        "Own shared": False,
        "Partners": True,
    }


def test_channel_last_reads_a_shared_channel_the_team_hosts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _client(monkeypatch, channels=[_channel("c1", "Own shared", "shared")])
    payload = asyncio.run(channel_last(team="Platform", channel="Own shared", config=_cfg()))
    assert payload["channel"]["name"] == "Own shared"


def test_human_listing_tells_a_hosted_elsewhere_channel_from_one_the_team_hosts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _client(
        monkeypatch,
        channels=[_channel("c1", "Own shared", "shared")],
        shared=[_channel("c3", "Partners", "shared")],
    )
    text = "\n".join(
        format_channel_list_human(asyncio.run(channel_list(team="Platform", config=_cfg())))
    )
    assert "Own shared [shared] id=c1" in text
    assert "Partners [shared, hosted elsewhere] id=c3" in text


@pytest.mark.parametrize("status", [429, 500])
def test_a_throttled_extra_lookup_keeps_the_no_match_answer_for_a_typo(
    status: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    _client(monkeypatch, shared_error=_odata(status, "slow down"))
    with pytest.raises(LookupError, match="no channel matched"):
        asyncio.run(channel_last(team="Platform", channel="Typo", config=_cfg()))


def test_an_auth_failure_on_the_extra_lookup_is_not_turned_into_a_typo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _client(monkeypatch, shared_error=_odata(401, "token expired"))
    with pytest.raises(ODataError):
        asyncio.run(channel_last(team="Platform", channel="Typo", config=_cfg()))


def test_an_exact_shared_in_name_beats_a_substring_of_an_owned_channel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from blumkin.skills.errors import ChannelSelectorError

    _client(
        monkeypatch,
        channels=[_channel("c1", "Partners West")],
        shared=[_channel("c3", "Partners", "shared")],
    )
    with pytest.raises(ChannelSelectorError, match="'Partners' is a channel shared into team"):
        asyncio.run(channel_last(team="Platform", channel="Partners", config=_cfg()))


def test_the_same_name_owned_and_shared_in_is_ambiguous(monkeypatch: pytest.MonkeyPatch) -> None:
    from blumkin.skills.errors import ChannelSelectorError

    _client(
        monkeypatch,
        channels=[_channel("c1", "Partners")],
        shared=[_channel("c3", "Partners", "shared")],
    )
    with pytest.raises(ChannelSelectorError, match="ambiguous channel"):
        asyncio.run(channel_last(team="Platform", channel="Partners", config=_cfg()))


@pytest.mark.parametrize("status", [429, 500])
def test_a_throttled_shared_read_still_lists_the_own_channels_with_a_note(
    status: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    _client(monkeypatch, shared_error=_odata(status, "slow down"))
    payload = asyncio.run(channel_list(team="Platform", config=_cfg()))
    assert [c["name"] for c in payload["items"]] == ["General"]
    assert any(f"HTTP {status}" in note and "may be missing" in note for note in payload["notes"])


@pytest.mark.parametrize("status", [400, 429, 500])
def test_an_owned_channel_name_still_resolves_when_the_shared_read_fails(
    status: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    _client(monkeypatch, shared_error=_odata(status, "optional lookup failed"))
    payload = asyncio.run(channel_last(team="Platform", channel="General", config=_cfg()))
    assert payload["channel"]["name"] == "General"


def test_a_partial_name_is_not_guessed_when_the_shared_read_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from blumkin.skills.errors import ChannelSelectorError

    _client(
        monkeypatch,
        channels=[_channel("c1", "Partners West")],
        shared_error=_odata(500, "boom"),
    )
    with pytest.raises(ChannelSelectorError, match="could not check the channels shared into"):
        asyncio.run(channel_last(team="Platform", channel="Partners", config=_cfg()))


def test_team_list_maps_to_the_provider_method_the_dispatcher_calls() -> None:
    from blumkin.skills.dispatch import skill_method_name

    assert skill_method_name("team.list") == "team_list"


def test_the_edit_toggle_requests_readwrite_and_implies_the_read_scopes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from blumkin.auth import CHANNEL_EDIT_SCOPES

    cfg = _profile(tmp_path, monkeypatch, "channel_edit_scopes = true")
    assert cfg.channel_edit_scopes is True and cfg.channel_scopes is True
    assert cfg.channel_write_scopes is False
    assert CHANNEL_EDIT_SCOPES == ["ChannelMessage.ReadWrite"]
    assert effective_scopes(cfg) == [*BASE_SCOPES, *CHANNEL_SCOPES, *CHANNEL_EDIT_SCOPES]


def test_the_write_toggle_alone_never_requests_readwrite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _profile(tmp_path, monkeypatch, "channel_write_scopes = true")
    assert "ChannelMessage.ReadWrite" not in effective_scopes(cfg)
    assert cfg.channel_edit_scopes is False


def test_an_invalid_edit_toggle_is_a_config_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from blumkin.providers.kind import ProviderConfigError

    with pytest.raises(ProviderConfigError, match="channel_edit_scopes"):
        _profile(tmp_path, monkeypatch, 'channel_edit_scopes = "sure"')


def test_a_personal_account_never_requests_readwrite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _profile(tmp_path, monkeypatch, 'account_type = "personal"\nchannel_edit_scopes = true')
    assert "ChannelMessage.ReadWrite" not in effective_scopes(cfg)


def test_the_report_names_the_edit_toggle_and_its_admin_consent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from blumkin.auth import channel_scope_report

    cfg = _profile(tmp_path, monkeypatch, "channel_edit_scopes = true")
    report = channel_scope_report(cfg, [])
    assert report["edit_toggle"] is True and "ChannelMessage.ReadWrite" in report["requested"]
    assert "ChannelMessage.ReadWrite" in report["next_step"] and "admin" in report["next_step"]
    off = channel_scope_report(_profile(tmp_path, monkeypatch, ""), [])
    assert "channel_edit_scopes = true" in off["next_step"]


def test_the_member_toggle_requests_the_member_scopes_and_implies_the_read_scopes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from blumkin.auth import CHANNEL_MEMBER_SCOPES

    off = _profile(tmp_path, monkeypatch, "")
    assert off.channel_member_scopes is False
    assert not set(CHANNEL_MEMBER_SCOPES) & set(effective_scopes(off))
    cfg = _profile(tmp_path, monkeypatch, "channel_member_scopes = true")
    assert cfg.channel_member_scopes is True and cfg.channel_scopes is True
    assert set(CHANNEL_MEMBER_SCOPES) <= set(effective_scopes(cfg))
    assert set(CHANNEL_MEMBER_SCOPES) == {"ChannelMember.Read.All", "TeamMember.Read.All"}
    # It is not implied by the other channel toggles: a tenant may not grant it.
    posting = _profile(tmp_path, monkeypatch, "channel_write_scopes = true")
    assert posting.channel_member_scopes is False
    assert not set(CHANNEL_MEMBER_SCOPES) & set(effective_scopes(posting))


def test_an_invalid_member_toggle_is_a_config_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from blumkin.providers.kind import ProviderConfigError

    with pytest.raises(ProviderConfigError, match="channel_member_scopes"):
        _profile(tmp_path, monkeypatch, 'channel_member_scopes = "sure"')


def test_a_personal_account_never_requests_the_member_scopes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from blumkin.auth import CHANNEL_MEMBER_SCOPES

    cfg = _profile(tmp_path, monkeypatch, 'account_type = "personal"\nchannel_member_scopes = true')
    assert not set(CHANNEL_MEMBER_SCOPES) & set(effective_scopes(cfg))


def test_the_report_names_the_member_toggle_and_its_admin_consent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from blumkin.auth import channel_scope_report

    cfg = _profile(tmp_path, monkeypatch, "channel_member_scopes = true")
    report = channel_scope_report(cfg, [])
    assert report["member_toggle"] is True
    assert {"TeamMember.Read.All", "ChannelMember.Read.All"} <= set(report["requested"])
    assert "TeamMember.Read.All" in report["next_step"] and "admin" in report["next_step"]
    off = channel_scope_report(_profile(tmp_path, monkeypatch, ""), [])
    assert "channel_member_scopes = true" in off["next_step"]


def test_the_directory_toggle_requests_the_user_lookup_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from blumkin.auth import DIRECTORY_SCOPES

    off = _profile(tmp_path, monkeypatch, "")
    assert off.directory_scopes is False and "User.ReadBasic.All" not in effective_scopes(off)
    cfg = _profile(tmp_path, monkeypatch, "directory_scopes = true")
    assert cfg.directory_scopes is True
    assert DIRECTORY_SCOPES == ["User.ReadBasic.All"]
    assert effective_scopes(cfg) == [*BASE_SCOPES, *DIRECTORY_SCOPES]


def test_an_invalid_directory_toggle_is_a_config_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from blumkin.providers.kind import ProviderConfigError

    with pytest.raises(ProviderConfigError, match="directory_scopes"):
        _profile(tmp_path, monkeypatch, 'directory_scopes = "sure"')


def test_a_personal_account_never_requests_the_directory_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _profile(tmp_path, monkeypatch, 'account_type = "personal"\ndirectory_scopes = true')
    assert "User.ReadBasic.All" not in effective_scopes(cfg)
