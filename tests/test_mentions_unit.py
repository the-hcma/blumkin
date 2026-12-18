"""Real @mentions in channel posts and chat messages (issue #857)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from msgraph.generated.models.teamwork_conversation_identity_type import (
    TeamworkConversationIdentityType,
)

from blumkin.config import BlumkinConfig, load_config
from blumkin.mentions import bare_at_warnings, bare_email_warnings, mention_names
from blumkin.message_policy import sanitize_chat_html
from blumkin.skills.channel import (
    channel_draft,
    channel_send,
    format_channel_draft_human,
)
from blumkin.skills.chat import chat_draft, chat_edit_draft, chat_send, format_draft_human
from blumkin.skills.errors import ScopeAddonDisabledError

_SAM = {
    "ambiguous": False,
    "matches": [],
    "person": {
        "id": "uid-sam",
        "display_name": "Sam Rivera",
        "email": "sam@brk.tech",
        "user_principal_name": "sam@brk.tech",
    },
}


@pytest.fixture
def cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> BlumkinConfig:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        '[profiles.default]\nclient_id = "abc"\nchannel_write_scopes = true\n'
        "wo1162425_scopes = true\nchannel_member_scopes = true\n"
    )
    return load_config()


@pytest.fixture
def cfg_without_member_scopes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> BlumkinConfig:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        '[profiles.default]\nclient_id = "abc"\nchannel_write_scopes = true\n'
        "wo1162425_scopes = true\n"
    )
    return load_config()


def _people(monkeypatch: pytest.MonkeyPatch, result: Any = _SAM) -> AsyncMock:
    mock = AsyncMock(side_effect=result if isinstance(result, Exception) else None)
    if not isinstance(result, Exception):
        mock.return_value = result
    monkeypatch.setattr("blumkin.mentions.people_resolve", mock)
    return mock


def _channel_client(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    client = MagicMock()
    client.me.joined_teams.get = AsyncMock(
        return_value=SimpleNamespace(value=[SimpleNamespace(id="t1", display_name="Platform")])
    )
    team = client.teams.by_team_id.return_value
    team.channels.get = AsyncMock(
        return_value=SimpleNamespace(
            value=[
                SimpleNamespace(
                    id="c1",
                    display_name="General",
                    description=None,
                    membership_type=SimpleNamespace(value="standard"),
                )
            ]
        )
    )
    team.incoming_channels.get = AsyncMock(return_value=SimpleNamespace(value=[]))
    team.members.get = AsyncMock(return_value=SimpleNamespace(value=[], odata_next_link=None))
    chan = team.channels.by_channel_id.return_value
    chan.members.get = AsyncMock(return_value=SimpleNamespace(value=[], odata_next_link=None))
    chan.messages.post = AsyncMock(
        return_value=SimpleNamespace(
            id="m1",
            message_type=None,
            body=SimpleNamespace(content="x", content_type=SimpleNamespace(value="html")),
            created_date_time="2026-12-04T10:00:00Z",
            from_=SimpleNamespace(user=SimpleNamespace(display_name="Me", id="u")),
        )
    )
    monkeypatch.setattr("blumkin.skills.channel.create_graph_client", lambda _c: client)
    return client


def _draft(cfg: BlumkinConfig, text: str, **kwargs: Any) -> dict[str, Any]:
    return asyncio.run(
        channel_draft(team="Platform", channel="General", text=text, config=cfg, **kwargs)
    )


# --- syntax


def test_mention_names_reads_the_bracket_syntax_only() -> None:
    assert mention_names("hi @[Sam Rivera] and @[a@b.com], not @Sam") == ["Sam Rivera", "a@b.com"]


def test_a_bare_at_name_is_warned_about_but_an_email_and_a_bracket_are_not() -> None:
    assert len(bare_at_warnings("ping @Sam about it")) == 1
    assert bare_at_warnings("mail sam@brk.tech or @[Sam Rivera]") == []
    assert bare_at_warnings("hi @channel") == []


def test_authored_html_cannot_forge_a_mention_tag() -> None:
    assert sanitize_chat_html('<p>hi <at id="0">Sam</at></p>') == "<p>hi Sam</p>"
    kept = sanitize_chat_html('<p>hi <at id="0">Sam</at></p>', allow_mentions=True)
    assert kept == '<p>hi <at id="0">Sam</at></p>'
    assert sanitize_chat_html('<at id="x">Sam</at>', allow_mentions=True) == "Sam"


# --- channel drafts


def test_a_resolved_mention_shows_who_is_notified_and_becomes_an_at_tag(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    _channel_client(monkeypatch)
    people = _people(monkeypatch)
    payload = _draft(cfg, "Thanks @[Sam Rivera], deploy is done")
    people.assert_awaited_once()
    assert payload["draft"]["body_type"] == "html"
    assert payload["draft"]["text"] == 'Thanks <at id="0">Sam Rivera</at>, deploy is done'
    assert payload["notifies"]["people"] == [
        {"display_name": "Sam Rivera", "email": "sam@brk.tech", "kind": "user"}
    ]
    assert "will notify: Sam Rivera <sam@brk.tech>" in "\n".join(
        format_channel_draft_human(payload)
    )


def test_send_posts_the_html_and_a_mention_entity(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _channel_client(monkeypatch)
    _people(monkeypatch)
    draft_id = _draft(cfg, "Thanks @[Sam Rivera]")["draft"]["id"]
    asyncio.run(channel_send(draft_id=draft_id, config=cfg))
    chan = client.teams.by_team_id.return_value.channels.by_channel_id.return_value
    sent = chan.messages.post.await_args.args[0]
    assert sent.body.content == 'Thanks <at id="0">Sam Rivera</at>'
    (mention,) = sent.mentions
    assert mention.id == 0 and mention.mention_text == "Sam Rivera"
    assert mention.mentioned.user.id == "uid-sam"
    assert mention.mentioned.user.additional_data == {"userIdentityType": "aadUser"}


def test_a_name_used_twice_resolves_once_and_gets_two_entities(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    _channel_client(monkeypatch)
    people = _people(monkeypatch)
    payload = _draft(cfg, "@[Sam Rivera] and again @[Sam Rivera]")
    assert people.await_count == 1
    assert [m["id"] for m in payload["draft"]["mentions"]] == [0, 1]
    assert payload["draft"]["text"].count("<at id=") == 2


def test_markdown_formatting_survives_next_to_a_mention(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    _channel_client(monkeypatch)
    _people(monkeypatch)
    payload = _draft(cfg, "**Done** @[Sam Rivera]", body_type="markdown")
    assert "<strong>Done</strong>" in payload["draft"]["text"]
    assert '<at id="0">Sam Rivera</at>' in payload["draft"]["text"]


def test_text_is_escaped_when_a_mention_turns_it_into_html(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    _channel_client(monkeypatch)
    _people(monkeypatch)
    payload = _draft(cfg, "a < b & c\n@[Sam Rivera]")
    assert payload["draft"]["text"] == 'a &lt; b &amp; c<br><at id="0">Sam Rivera</at>'


def test_an_ambiguous_name_fails_closed_with_the_candidates(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _channel_client(monkeypatch)
    _people(
        monkeypatch,
        {
            "ambiguous": True,
            "matches": [
                {"display_name": "Sam Rivera", "email": "sam@brk.tech"},
                {"display_name": "Sam Rivers", "email": "samr@brk.tech"},
            ],
            "person": None,
        },
    )
    with pytest.raises(ValueError, match=r"matches 2 people.*sam@brk.tech.*samr@brk.tech"):
        _draft(cfg, "hi @[Sam]")
    client.teams.by_team_id.return_value.channels.by_channel_id.assert_not_called()


def test_an_unknown_name_is_not_found(cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch) -> None:
    _channel_client(monkeypatch)
    _people(monkeypatch, LookupError("no person matched 'Zed'"))
    with pytest.raises(LookupError, match="Zed"):
        _draft(cfg, "hi @[Zed]")


def _guest(user_id: str | None = "uid-rod", **fields: Any) -> SimpleNamespace:
    row = {
        "id": "membership-id-not-the-account",  # the membership's own id, never the account's
        "user_id": user_id,
        "display_name": "Pinheiro, Rodrigo",
        "email": "Rodrigo.Pinheiro@pccairframe.com",
    }
    return SimpleNamespace(**{**row, **fields})


def _members(client: MagicMock, *rows: Any, private: bool = False) -> AsyncMock:
    target = (
        client.teams.by_team_id.return_value.channels.by_channel_id.return_value
        if private
        else client.teams.by_team_id.return_value
    )
    target.members.get = AsyncMock(
        return_value=SimpleNamespace(value=list(rows), odata_next_link=None)
    )
    return target.members.get


@pytest.mark.parametrize(
    "written",
    [
        "Pinheiro, Rodrigo",
        "rodrigo.pinheiro@pccairframe.com",
        "rodrigo.pinheiro_pccairframe.com#EXT#@tenant.onmicrosoft.com",
    ],
)
def test_a_guest_who_is_a_team_member_is_mentioned_when_the_directory_finds_nobody(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch, written: str
) -> None:
    # People search never returns guests (#936): the team's members are the fallback.
    client = _channel_client(monkeypatch)
    _people(monkeypatch, LookupError("no people match for 'x'"))
    _members(client, _guest(), _guest("uid-other", display_name="Other", email="o@x.test"))

    payload = _draft(cfg, f"hi @[{written}]")
    asyncio.run(channel_send(draft_id=payload["draft"]["id"], config=cfg))

    assert payload["notifies"]["people"] == [
        {
            "display_name": "Pinheiro, Rodrigo",
            "email": "Rodrigo.Pinheiro@pccairframe.com",
            "kind": "user",
        }
    ]
    chan = client.teams.by_team_id.return_value.channels.by_channel_id.return_value
    (mention,) = chan.messages.post.await_args.args[0].mentions
    assert mention.mentioned.user.id == "uid-rod"


def test_a_guest_the_directory_returns_as_a_non_directory_contact_is_found_in_the_team(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    # People search often lists an outside contact with no account id or sign-in name.
    client = _channel_client(monkeypatch)
    contact = {
        "ambiguous": False,
        "matches": [],
        "person": {
            "display_name": "Pinheiro, Rodrigo",
            "email": "rodrigo.pinheiro@pccairframe.com",
        },
    }
    _people(monkeypatch, contact)
    _members(client, _guest())

    payload = _draft(cfg, "hi @[Pinheiro, Rodrigo]")

    assert [p["email"] for p in payload["notifies"]["people"]] == [
        "Rodrigo.Pinheiro@pccairframe.com"
    ]


def test_an_outside_contact_is_not_replaced_by_a_guest_with_the_same_name_and_another_email(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _channel_client(monkeypatch)
    _people(
        monkeypatch,
        {
            "ambiguous": False,
            "matches": [],
            "person": {"display_name": "Pinheiro, Rodrigo", "email": "rodrigo@other.test"},
        },
    )
    _members(client, _guest())  # a guest of the same name, at pccairframe.com

    with pytest.raises(ValueError, match="is not a directory account"):
        _draft(cfg, "hi @[Pinheiro, Rodrigo]")


def test_an_outside_contact_matches_a_guest_through_any_of_its_scored_addresses(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _channel_client(monkeypatch)
    _people(
        monkeypatch,
        {
            "ambiguous": False,
            "matches": [],
            "person": {
                "display_name": "Pinheiro, Rodrigo",
                "email": "rodrigo@other.test",
                "emails": ["rodrigo@other.test", "Rodrigo.Pinheiro@pccairframe.com"],
            },
        },
    )
    _members(client, _guest())

    payload = _draft(cfg, "hi @[Rodrigo.Pinheiro@pccairframe.com]")

    assert [p["email"] for p in payload["notifies"]["people"]] == [
        "Rodrigo.Pinheiro@pccairframe.com"
    ]


def test_one_account_listed_twice_in_a_shared_channel_is_one_member(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _channel_client(monkeypatch)
    _people(monkeypatch, LookupError("no people match for 'Pinheiro, Rodrigo'"))
    _members(client, _guest(), _guest(id="another-membership-path"))

    payload = _draft(cfg, "hi @[Pinheiro, Rodrigo]")

    assert [p["email"] for p in payload["notifies"]["people"]] == [
        "Rodrigo.Pinheiro@pccairframe.com"
    ]


def test_two_different_accounts_with_one_name_still_fail_closed(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _channel_client(monkeypatch)
    _people(monkeypatch, LookupError("no people match for 'Pinheiro, Rodrigo'"))
    _members(client, _guest(), _guest(user_id="uid-other", email="rp@elsewhere.test"))

    with pytest.raises(ValueError, match="matches 2 members"):
        _draft(cfg, "hi @[Pinheiro, Rodrigo]")


def test_an_expired_sign_in_during_the_member_read_is_not_reported_as_not_found(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    from msgraph.generated.models.o_data_errors.main_error import MainError
    from msgraph.generated.models.o_data_errors.o_data_error import ODataError

    client = _channel_client(monkeypatch)
    _people(monkeypatch, LookupError("no people match for 'Zed'"))
    client.teams.by_team_id.return_value.members.get = AsyncMock(
        side_effect=ODataError(response_status_code=401, error=MainError(message="expired"))
    )

    with pytest.raises(ODataError):
        _draft(cfg, "hi @[Zed]")


def test_a_non_directory_contact_who_is_not_on_the_team_is_still_refused(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _channel_client(monkeypatch)
    _people(
        monkeypatch,
        {"ambiguous": False, "matches": [], "person": {"display_name": "Kim Outside"}},
    )
    _members(client, _guest())

    with pytest.raises(ValueError, match="is not a directory account"):
        _draft(cfg, "hi @[Kim Outside]")


def test_an_ambiguous_directory_name_is_never_settled_by_a_team_member_of_that_name(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _channel_client(monkeypatch)
    _people(
        monkeypatch,
        {
            "ambiguous": True,
            "matches": [
                {"display_name": "Pinheiro, Rodrigo", "email": "a@one.test"},
                {"display_name": "Pinheiro, Rodrigo S", "email": "b@two.test"},
            ],
            "person": None,
        },
    )
    read = _members(client, _guest())

    with pytest.raises(ValueError, match=r"matches 2 people.*a@one.test.*b@two.test"):
        _draft(cfg, "hi @[Pinheiro, Rodrigo]")

    read.assert_not_awaited()  # a member of that name is not known to be any of the candidates


def test_the_team_members_are_not_read_when_the_directory_finds_the_person(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _channel_client(monkeypatch)
    _people(monkeypatch)
    read = _members(client, _guest())

    _draft(cfg, "hi @[Sam Rivera]")

    read.assert_not_awaited()


def test_a_name_that_is_neither_in_the_directory_nor_the_team_is_still_not_found(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _channel_client(monkeypatch)
    _people(monkeypatch, LookupError("no people match for 'Zed'"))
    _members(client, _guest())

    with pytest.raises(LookupError, match="no people match for 'Zed'"):
        _draft(cfg, "hi @[Zed]")


def test_with_the_member_flag_off_a_guest_is_not_looked_for_and_the_error_says_how(
    cfg_without_member_scopes: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _channel_client(monkeypatch)
    _people(monkeypatch, LookupError("no people match for 'Pinheiro, Rodrigo'"))
    read = _members(client, _guest())

    with pytest.raises(LookupError) as err:
        _draft(cfg_without_member_scopes, "hi @[Pinheiro, Rodrigo]")

    assert "no people match for 'Pinheiro, Rodrigo'" in str(err.value)
    assert "channel_member_scopes = true" in str(err.value)
    assert "admin consent" in str(err.value)
    read.assert_not_awaited()  # no Graph call is made for a scope that was never requested


def test_a_refused_member_read_keeps_the_no_people_match_error_and_says_why(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    from msgraph.generated.models.o_data_errors.main_error import MainError
    from msgraph.generated.models.o_data_errors.o_data_error import ODataError

    client = _channel_client(monkeypatch)
    _people(monkeypatch, LookupError("no people match for 'Zed'"))
    client.teams.by_team_id.return_value.members.get = AsyncMock(
        side_effect=ODataError(response_status_code=403, error=MainError(message="Forbidden"))
    )

    with pytest.raises(LookupError) as err:
        _draft(cfg, "hi @[Zed]")

    assert "no people match for 'Zed'" in str(err.value)
    assert "HTTP 403" in str(err.value) and "TeamMember.Read.All" in str(err.value)


def test_a_refused_member_read_is_asked_once_however_many_mentions_need_it(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    from msgraph.generated.models.o_data_errors.main_error import MainError
    from msgraph.generated.models.o_data_errors.o_data_error import ODataError

    client = _channel_client(monkeypatch)
    _people(monkeypatch, LookupError("no people match for 'Zed'"))
    read = AsyncMock(
        side_effect=ODataError(response_status_code=403, error=MainError(message="Forbidden"))
    )
    client.teams.by_team_id.return_value.members.get = read

    with pytest.raises(LookupError, match="HTTP 403"):
        _draft(cfg, "hi @[Zed] and @[Yan]")

    assert read.await_count == 1


def test_a_shared_channel_reads_all_of_its_members(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _channel_client(monkeypatch)
    client.teams.by_team_id.return_value.channels.get = AsyncMock(
        return_value=SimpleNamespace(
            value=[
                SimpleNamespace(
                    id="c1",
                    display_name="General",
                    description=None,
                    membership_type=SimpleNamespace(value="shared"),
                )
            ]
        )
    )
    _people(monkeypatch, LookupError("no people match for 'x'"))
    chan = client.teams.by_team_id.return_value.channels.by_channel_id.return_value
    chan.all_members.get = AsyncMock(
        return_value=SimpleNamespace(value=[_guest()], odata_next_link=None)
    )
    direct = _members(client, private=True)

    payload = _draft(cfg, "hi @[Pinheiro, Rodrigo]")

    assert [p["email"] for p in payload["notifies"]["people"]] == [
        "Rodrigo.Pinheiro@pccairframe.com"
    ]
    direct.assert_not_awaited()  # `members` of a shared channel lists only the direct ones


def test_members_on_a_later_page_are_found(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _channel_client(monkeypatch)
    _people(monkeypatch, LookupError("no people match for 'x'"))
    members = client.teams.by_team_id.return_value.members
    members.get = AsyncMock(
        return_value=SimpleNamespace(
            value=[_guest("uid-a", display_name="Other", email="o@x.test")],
            odata_next_link="https://graph/next",
        )
    )
    members.with_url.return_value.get = AsyncMock(
        return_value=SimpleNamespace(value=[_guest()], odata_next_link=None)
    )

    payload = _draft(cfg, "hi @[Pinheiro, Rodrigo]")

    assert [p["email"] for p in payload["notifies"]["people"]] == [
        "Rodrigo.Pinheiro@pccairframe.com"
    ]


def test_a_member_list_too_long_to_read_whole_refuses_instead_of_guessing(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A same-named guest on an unread page would make one match look unique.
    client = _channel_client(monkeypatch)
    _people(monkeypatch, LookupError("no people match for 'x'"))
    members = client.teams.by_team_id.return_value.members
    members.get = AsyncMock(
        return_value=SimpleNamespace(value=[_guest()], odata_next_link="https://graph/next")
    )
    members.with_url.return_value.get = AsyncMock(
        return_value=SimpleNamespace(value=[_guest()], odata_next_link="https://graph/next")
    )

    with pytest.raises(LookupError, match=r"no people match.*more members than can be searched"):
        _draft(cfg, "hi @[Pinheiro, Rodrigo]")


def test_two_team_members_with_one_display_name_fail_closed(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _channel_client(monkeypatch)
    _people(monkeypatch, LookupError("no people match for 'x'"))
    _members(client, _guest(), _guest("uid-two", email="rodrigo.two@other.test"))

    with pytest.raises(ValueError, match=r"matches 2 members.*rodrigo.two@other.test"):
        _draft(cfg, "hi @[Pinheiro, Rodrigo]")


def test_a_member_without_an_account_id_cannot_be_mentioned(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _channel_client(monkeypatch)
    _people(monkeypatch, LookupError("no people match for 'x'"))
    _members(client, _guest(user_id=None))

    with pytest.raises(LookupError, match="no people match"):
        _draft(cfg, "hi @[Pinheiro, Rodrigo]")


def test_a_private_channel_looks_in_its_own_members(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _channel_client(monkeypatch)
    client.teams.by_team_id.return_value.channels.get = AsyncMock(
        return_value=SimpleNamespace(
            value=[
                SimpleNamespace(
                    id="c1",
                    display_name="General",
                    description=None,
                    membership_type=SimpleNamespace(value="private"),
                )
            ]
        )
    )
    _people(monkeypatch, LookupError("no people match for 'x'"))
    team_read = _members(client)  # the team's members do not include the guest
    _members(client, _guest(), private=True)

    payload = _draft(cfg, "hi @[Pinheiro, Rodrigo]")

    assert [p["email"] for p in payload["notifies"]["people"]] == [
        "Rodrigo.Pinheiro@pccairframe.com"
    ]
    team_read.assert_not_awaited()


def test_an_email_in_the_brackets_is_looked_up_by_email(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    _channel_client(monkeypatch)
    people = _people(monkeypatch)
    _draft(cfg, "hi @[sam@brk.tech]")
    assert people.await_args is not None
    assert people.await_args.kwargs["email"] == "sam@brk.tech"
    assert people.await_args.kwargs["name"] is None


def test_a_non_directory_contact_cannot_be_mentioned(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    _channel_client(monkeypatch)
    _people(
        monkeypatch,
        {
            "ambiguous": False,
            "matches": [],
            "person": {
                "id": "x",
                "display_name": "Pat",
                "email": "pat@gmail.com",
                "user_principal_name": None,
            },
        },
    )
    with pytest.raises(ValueError, match="not a directory account"):
        _draft(cfg, "hi @[Pat]")


def test_mentions_need_the_people_scope(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        '[profiles.default]\nclient_id = "abc"\nchannel_write_scopes = true\n'
    )
    _channel_client(monkeypatch)
    people = _people(monkeypatch)
    with pytest.raises(ScopeAddonDisabledError, match="People.Read"):
        _draft(load_config(), "hi @[Sam Rivera]")
    people.assert_not_awaited()


# --- mass mentions


@pytest.mark.parametrize("name", ["channel", "team", "Channel"])
def test_a_mass_mention_is_refused_by_default(
    name: str, cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    _channel_client(monkeypatch)
    with pytest.raises(ValueError, match="would notify every member.*--allow-mass-mention"):
        _draft(cfg, f"heads up @[{name}]")


def test_the_flag_allows_a_mass_mention_and_the_draft_says_who_is_reached(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _channel_client(monkeypatch)
    payload = _draft(cfg, "heads up @[channel]", allow_mass_mention=True)
    assert payload["notifies"] == {"mass": ["channel"], "people": []}
    assert "will notify EVERYONE in the channel" in "\n".join(format_channel_draft_human(payload))
    asyncio.run(channel_send(draft_id=payload["draft"]["id"], config=cfg))
    chan = client.teams.by_team_id.return_value.channels.by_channel_id.return_value
    (mention,) = chan.messages.post.await_args.args[0].mentions
    conv = mention.mentioned.conversation
    assert (
        conv.id == "c1"
        and conv.conversation_identity_type == TeamworkConversationIdentityType.Channel
    )


def test_a_team_mass_mention_targets_the_team(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _channel_client(monkeypatch)
    payload = _draft(cfg, "all hands @[team]", allow_mass_mention=True)
    asyncio.run(channel_send(draft_id=payload["draft"]["id"], config=cfg))
    chan = client.teams.by_team_id.return_value.channels.by_channel_id.return_value
    (mention,) = chan.messages.post.await_args.args[0].mentions
    assert mention.mentioned.conversation.id == "t1"
    assert (
        mention.mentioned.conversation.conversation_identity_type
        == TeamworkConversationIdentityType.Team
    )


def test_a_profile_can_relax_the_mass_mention_rule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        '[profiles.default]\nclient_id = "abc"\nchannel_write_scopes = true\n'
        "[profiles.default.message_policy]\nforbid_mass_mentions = false\n"
    )
    _channel_client(monkeypatch)
    payload = _draft(load_config(), "heads up @[channel]")
    assert payload["notifies"]["mass"] == ["channel"]


def test_a_bare_at_name_draft_warns_that_nobody_is_notified(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    _channel_client(monkeypatch)
    payload = _draft(cfg, "ping @Sam please")
    assert payload["warnings"] and "notifies nobody" in payload["warnings"][0]
    assert payload["draft"]["mentions"] == [] and payload["draft"]["body_type"] == "text"


def test_a_channel_draft_warns_about_a_bare_address_with_the_link_to_write(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    _channel_client(monkeypatch)
    payload = _draft(cfg, "reach ada@example.com", body_type="markdown")
    assert any("[ada@example.com](mailto:ada@example.com)" in w for w in payload["warnings"])


def test_a_channel_draft_does_not_warn_for_a_text_body_or_a_linked_address(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    _channel_client(monkeypatch)
    assert _draft(cfg, "reach ada@example.com")["warnings"] == []
    linked = _draft(cfg, "[ada@example.com](mailto:ada@example.com)", body_type="markdown")
    assert linked["warnings"] == []


# --- chat


def _chat_client(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    client = MagicMock()
    monkeypatch.setattr("blumkin.skills.chat.create_graph_client", lambda _c: client)
    client.me.chats.by_chat_id.return_value.messages.post = AsyncMock(
        return_value=SimpleNamespace(
            id="m1",
            message_type=None,
            body=SimpleNamespace(content="x", content_type=SimpleNamespace(value="html")),
            created_date_time="2026-12-04T10:00:00Z",
            from_=SimpleNamespace(user=SimpleNamespace(display_name="Me", id="u")),
        )
    )
    monkeypatch.setattr(
        "blumkin.skills.chat._resolve_chat_target",
        AsyncMock(return_value=({"id": "ch1", "chat_type": "group"}, "ch1", False, 0)),
    )
    return client


def test_a_chat_mention_is_sent_with_its_entity_and_shown_in_the_draft(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _chat_client(monkeypatch)
    _people(monkeypatch)
    payload = asyncio.run(chat_draft(text="Hi @[Sam Rivera]", chat_id="ch1", config=cfg))
    assert "will notify: Sam Rivera <sam@brk.tech>" in "\n".join(format_draft_human(payload))
    asyncio.run(chat_send(draft_id=payload["draft"]["id"], config=cfg))
    sent = client.me.chats.by_chat_id.return_value.messages.post.await_args.args[0]
    assert sent.body.content == 'Hi <at id="0">Sam Rivera</at>'
    assert sent.mentions[0].mentioned.user.id == "uid-sam"


def test_a_mass_mention_does_not_exist_in_a_chat(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    _chat_client(monkeypatch)
    with pytest.raises(ValueError, match="does not exist in a chat"):
        asyncio.run(chat_draft(text="hi @[channel]", chat_id="ch1", config=cfg))


def test_a_chat_without_mentions_is_unchanged(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _chat_client(monkeypatch)
    payload = asyncio.run(chat_draft(text="plain", chat_id="ch1", config=cfg))
    assert payload["draft"]["mentions"] == [] and payload["draft"]["body_type"] == "text"
    asyncio.run(chat_send(draft_id=payload["draft"]["id"], config=cfg))
    sent = client.me.chats.by_chat_id.return_value.messages.post.await_args.args[0]
    assert sent.mentions is None


def test_editing_a_message_refuses_the_mention_syntax(cfg: BlumkinConfig) -> None:
    with pytest.raises(ValueError, match="not supported when editing"):
        asyncio.run(
            chat_edit_draft(chat_id="c", message_id="m", text="hi @[Sam Rivera]", config=cfg)
        )


def test_finish_refuses_a_token_the_formatter_dropped() -> None:
    from blumkin.mentions import finish

    resolved = {"Sam": {"display_name": "Sam", "kind": "user", "user_id": "u1"}}
    with pytest.raises(ValueError, match="did not survive formatting"):
        finish("<p>hello</p>", "zz", ["Sam"], resolved)


def test_finish_refuses_a_token_inside_an_attribute_value() -> None:
    from blumkin.mentions import finish

    resolved = {"Sam": {"display_name": "Sam", "kind": "user", "user_id": "u1"}}
    with pytest.raises(ValueError, match="inside a link"):
        finish('<a href="https://x/zz0x?q=1">go</a>', "zz", ["Sam"], resolved)


def test_a_mention_inside_a_markdown_link_url_fails_closed(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    _channel_client(monkeypatch)
    _people(monkeypatch)
    with pytest.raises(ValueError, match="No draft was saved"):
        _draft(cfg, "see [docs](https://example.com/@[Sam]) now", body_type="markdown")


def test_verify_tags_refuses_a_tag_the_sanitizer_removed() -> None:
    from blumkin.mentions import verify_tags

    with pytest.raises(ValueError, match="did not survive sanitizing"):
        verify_tags("<p>hi</p>", [{"id": 0, "display_name": "Sam"}])


def test_a_bracket_after_a_word_is_not_a_mention() -> None:
    assert mention_names("use items@[0] here") == []
    assert mention_names("see x.@[y] and (@[Sam])") == ["Sam"]


def test_mentions_in_code_are_literal_examples() -> None:
    text = "write `@[team]` or\n```\n@[channel]\n```\nthen @[Sam Rivera]"
    assert mention_names(text, True) == ["Sam Rivera"]
    from blumkin.mentions import tokenize

    tokenized, prefix = tokenize(text, True)
    assert "`@[team]`" in tokenized and "@[channel]" in tokenized
    assert f"{prefix}0x" in tokenized and "@[Sam Rivera]" not in tokenized


def test_a_code_example_of_a_mass_mention_is_not_refused(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    _channel_client(monkeypatch)
    payload = _draft(cfg, "type `@[team]` to notify the team", body_type="markdown")
    assert payload["draft"]["mentions"] == []


def test_a_mention_of_someone_outside_the_chat_warns_without_refusing(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    _chat_client(monkeypatch)
    _people(monkeypatch)
    monkeypatch.setattr(
        "blumkin.skills.chat._resolve_chat_target",
        AsyncMock(
            return_value=(
                {"chat_type": "oneOnOne", "id": "ch1", "members": ["Alex Doe", "Me"]},
                "ch1",
                False,
                0,
            )
        ),
    )
    payload = asyncio.run(chat_draft(text="Hi @[Sam Rivera]", with_name="Alex", config=cfg))
    assert any("does not appear among this chat's members" in w for w in payload["warnings"])
    assert payload["draft"]["mentions"][0]["display_name"] == "Sam Rivera"


@pytest.mark.parametrize(
    "text",
    [
        "~~~\n@[Sam]\n",
        "```\n@[Sam]",
        "``use @[Sam] here``",
        "`wrapped\n@[Sam] code`",
    ],
)
def test_code_in_any_markdown_form_is_not_a_mention(text: str) -> None:
    assert mention_names(text, True) == []


@pytest.mark.parametrize("text", ["`@[Sam]`", "```\n@[Sam]\n```", "    @[Sam] review"])
def test_in_a_text_body_backticks_and_indentation_do_not_hide_a_mention(text: str) -> None:
    assert mention_names(text) == ["Sam"]
    assert mention_names(text, False) == ["Sam"]


def test_a_mention_of_a_member_is_accepted_and_unknown_membership_warns(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    _chat_client(monkeypatch)
    _people(monkeypatch)
    monkeypatch.setattr(
        "blumkin.skills.chat._resolve_chat_target",
        AsyncMock(
            return_value=(
                {"chat_type": "group", "id": "ch1", "members": ["Sam Rivera", "Me"]},
                "ch1",
                False,
                0,
            )
        ),
    )
    ok = asyncio.run(chat_draft(text="Hi @[Sam Rivera]", with_name="Sam", config=cfg))
    assert ok["draft"]["mentions"][0]["display_name"] == "Sam Rivera"
    assert not any("members are not known" in w for w in ok["warnings"])
    monkeypatch.setattr(
        "blumkin.skills.chat._resolve_chat_target",
        AsyncMock(return_value=({"chat_type": None, "id": "ch1", "members": []}, "ch1", False, 0)),
    )
    unknown = asyncio.run(chat_draft(text="Hi @[Sam Rivera]", chat_id="ch1", config=cfg))
    assert any("members are not known" in w for w in unknown["warnings"])


def test_a_glued_bracket_warns_instead_of_silently_staying_text() -> None:
    assert mention_names("Hi@[Sam]") == []
    assert any("follows a word or a dot" in w for w in bare_at_warnings("Hi@[Sam]"))


def test_a_fence_needs_a_line_start_and_a_span_stops_at_a_blank_line() -> None:
    assert mention_names("wrote ``` then @[Sam]", True) == ["Sam"]
    assert mention_names("it`s odd\n\nhello @[Sam] and `x`", True) == ["Sam"]


def test_bare_email_warnings_name_each_address_once_with_the_link_to_write() -> None:
    found = bare_email_warnings(
        "Ask ada@example.com or grace@example.org, then ada@example.com", True
    )

    assert len(found) == 2
    assert "[ada@example.com](mailto:ada@example.com)" in found[0]
    assert "[grace@example.org](mailto:grace@example.org)" in found[1]


def test_an_address_already_written_as_a_link_is_not_flagged() -> None:
    body = "Write to [ada@example.com](mailto:ada@example.com) today"

    assert bare_email_warnings(body, True) == []


def test_an_address_inside_a_url_is_part_of_the_url_not_a_bare_address() -> None:
    body = "See https://example.test/?to=ada@example.com and http://x.test/a/b@c.test"

    assert bare_email_warnings(body, True) == []


def test_an_angle_bracket_address_is_still_flagged_because_it_is_not_rendered_as_a_link() -> None:
    # The mail and chat renderers do not turn <addr> into an anchor, so it stays unclickable.
    found = bare_email_warnings("write <ada@example.com> today", True)

    assert len(found) == 1 and "[ada@example.com](mailto:ada@example.com)" in found[0]


def test_an_address_in_a_code_span_or_fence_is_an_example_not_a_warning() -> None:
    body = "Use `ada@example.com` here\n\n```\ngrace@example.org\n```\n"

    assert bare_email_warnings(body, True) == []


def test_an_address_inside_a_mention_is_not_flagged() -> None:
    assert bare_email_warnings("hello @[ada@example.com]", True) == []


def test_text_and_html_bodies_have_no_markdown_link_to_suggest() -> None:
    assert bare_email_warnings("mail ada@example.com", False) == []
    assert bare_email_warnings('<a href="mailto:ada@example.com">ada@example.com</a>', False) == []


def test_a_warning_carries_no_control_characters_from_the_address() -> None:
    found = bare_email_warnings("ping ada@example.com\x1b[31m", True)

    assert all(item.isprintable() for item in found)
