"""Reacting to chat and channel messages (issue #863)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from msgraph.generated.models.o_data_errors.main_error import MainError
from msgraph.generated.models.o_data_errors.o_data_error import ODataError

from blumkin.config import BlumkinConfig, load_config
from blumkin.reactions import REACTION_TYPES, normalize_reaction
from blumkin.skills.channel import channel_react, format_channel_react_human
from blumkin.skills.chat import chat_react, format_react_human
from blumkin.skills.errors import ScopeAddonDisabledError

_TEAM = SimpleNamespace(id="t1", display_name="Platform")
_CHANNEL = SimpleNamespace(
    id="c1",
    display_name="General",
    description=None,
    membership_type=SimpleNamespace(value="standard"),
)


def _message(mid: str = "m1", text: str = "ship it", deleted: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        id=mid,
        message_type=None,
        reply_to_id=None,
        deleted_date_time=deleted,
        body=SimpleNamespace(content=text, content_type=SimpleNamespace(value="text")),
        created_date_time="2026-12-03T22:00:00Z",
        from_=SimpleNamespace(user=SimpleNamespace(display_name="Someone", id="other-id")),
        attachments=[],
    )


@pytest.fixture
def cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> BlumkinConfig:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text('[profiles.default]\nclient_id = "abc"\n')
    return load_config()


def _chat_client(monkeypatch: pytest.MonkeyPatch, message: Any = None) -> MagicMock:
    client = MagicMock()
    read = client.me.chats.by_chat_id.return_value.messages.by_chat_message_id.return_value
    read.get = AsyncMock(return_value=message or _message())
    # setReaction / unsetReaction live on /chats/..., not /me/chats/... (404 there, #896).
    target = _chat_target(client)
    target.set_reaction.post = AsyncMock(return_value=None)
    target.unset_reaction.post = AsyncMock(return_value=None)
    monkeypatch.setattr("blumkin.skills.chat.create_graph_client", lambda _cfg: client)
    return client


def _chat_read(client: MagicMock) -> Any:
    return client.me.chats.by_chat_id.return_value.messages.by_chat_message_id.return_value


def _chat_target(client: MagicMock) -> Any:
    return client.chats.by_chat_id.return_value.messages.by_chat_message_id.return_value


def _channel_client(monkeypatch: pytest.MonkeyPatch, message: Any = None) -> MagicMock:
    client = MagicMock()
    client.me.joined_teams.get = AsyncMock(return_value=SimpleNamespace(value=[_TEAM]))
    team = client.teams.by_team_id.return_value
    team.channels.get = AsyncMock(return_value=SimpleNamespace(value=[_CHANNEL]))
    team.incoming_channels.get = AsyncMock(return_value=SimpleNamespace(value=[]))
    post = team.channels.by_channel_id.return_value.messages.by_chat_message_id.return_value
    post.get = AsyncMock(return_value=message or _message())
    post.set_reaction.post = AsyncMock(return_value=None)
    post.unset_reaction.post = AsyncMock(return_value=None)
    reply = post.replies.by_chat_message_id1.return_value
    reply.get = AsyncMock(return_value=_message("r1", "a reply"))
    reply.set_reaction.post = AsyncMock(return_value=None)
    reply.unset_reaction.post = AsyncMock(return_value=None)
    monkeypatch.setattr("blumkin.skills.channel.create_graph_client", lambda _cfg: client)
    return client


def _post(client: MagicMock) -> Any:
    chan = client.teams.by_team_id.return_value.channels.by_channel_id.return_value
    return chan.messages.by_chat_message_id.return_value


def _react(cfg: BlumkinConfig, **kwargs: Any) -> dict[str, Any]:
    args: dict[str, Any] = {
        "team": "Platform",
        "channel": "General",
        "message_id": "m1",
        "reaction": "like",
        "expected_text": "ship it",
    }
    args.update(kwargs)
    return asyncio.run(channel_react(config=cfg, **args))


def _body(call: Any) -> Any:
    return cast(Any, call.await_args).args[0]


def test_the_reaction_list_is_fixed_and_sorted() -> None:
    assert REACTION_TYPES == (
        "angry",
        "done",
        "eyes",
        "heart",
        "laugh",
        "like",
        "party",
        "sad",
        "surprised",
        "thanks",
    )


@pytest.mark.parametrize(
    ("given", "want"),
    [
        ("like", "like"),
        (" Heart ", "heart"),
        ("👍", "like"),
        ("❤", "heart"),
        ("😆", "laugh"),
        ("😢", "sad"),
        ("🙁", "sad"),
        ("✅", "done"),
        ("✔️", "done"),
        ("☑️", "done"),
        ("check", "done"),
        ("🎉", "party"),
        ("tada", "party"),
        ("pray", "thanks"),
        (" DONE ", "done"),
        ("Check", "done"),
        ("👀", "eyes"),
        ("🙏", "thanks"),
    ],
)
def test_a_reaction_is_a_name_or_its_emoji(given: str, want: str) -> None:
    assert normalize_reaction(given) == want


@pytest.mark.parametrize("bad", ["", "  ", "thumbsup", "🚀", "like; drop", "✅✅", "✅ done"])
def test_anything_else_is_refused(bad: str) -> None:
    with pytest.raises(ValueError, match="--reaction must be one of"):
        normalize_reaction(bad)


def test_chat_react_sets_the_reaction_after_reading_the_message(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _chat_client(monkeypatch)
    payload = asyncio.run(
        chat_react(expected_text="ship it", chat_id="c", message_id="m1", reaction="👍", config=cfg)
    )
    target = _chat_target(client)
    _chat_read(client).get.assert_awaited_once()
    _chat_read(client).set_reaction.post.assert_not_called()
    assert _body(target.set_reaction.post).reaction_type == "👍"
    target.unset_reaction.post.assert_not_called()
    assert payload["reaction"] == "like" and payload["removed"] is False
    assert payload["message_text"] == "ship it"
    assert "Reacted like" in "\n".join(format_react_human(payload))


def test_chat_react_remove_unsets_it(cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch) -> None:
    client = _chat_client(monkeypatch)
    payload = asyncio.run(
        chat_react(
            expected_text="ship it",
            chat_id="c",
            message_id="m1",
            reaction="heart",
            remove=True,
            config=cfg,
        )
    )
    target = _chat_target(client)
    assert _body(target.unset_reaction.post).reaction_type == "❤️"
    target.set_reaction.post.assert_not_called()
    assert "Removed heart" in "\n".join(format_react_human(payload))


def test_chat_react_refuses_a_deleted_message_without_writing(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _chat_client(monkeypatch, _message(deleted="2026-12-03T23:00:00Z"))
    with pytest.raises(ValueError, match="is deleted"):
        asyncio.run(
            chat_react(
                expected_text="ship it", chat_id="c", message_id="m1", reaction="like", config=cfg
            )
        )
    _chat_target(client).set_reaction.post.assert_not_called()


def test_chat_react_refuses_a_bad_reaction_before_any_call(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _chat_client(monkeypatch)
    with pytest.raises(ValueError, match="--reaction"):
        asyncio.run(
            chat_react(
                expected_text="ship it", chat_id="c", message_id="m1", reaction="nope", config=cfg
            )
        )
    _chat_read(client).get.assert_not_called()


def test_chat_react_needs_both_ids(cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch) -> None:
    _chat_client(monkeypatch)
    with pytest.raises(ValueError, match="--chat-id and --message-id"):
        asyncio.run(
            chat_react(
                expected_text="ship it", chat_id=" ", message_id="m1", reaction="like", config=cfg
            )
        )


def test_the_message_text_shown_is_one_trimmed_line(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    _chat_client(monkeypatch, _message(text="x" * 300 + "\nsecond line"))
    payload = asyncio.run(
        chat_react(
            expected_text="x" * 300 + "\nsecond line",
            chat_id="c",
            message_id="m1",
            reaction="like",
            config=cfg,
        )
    )
    assert len(payload["message_text"]) == 120 and payload["message_text"].endswith("...")


def test_channel_react_sets_a_reaction_on_a_post(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _channel_client(monkeypatch)
    payload = _react(cfg, reaction="laugh")
    assert _body(_post(client).set_reaction.post).reaction_type == "😆"
    assert payload["team"]["id"] == "t1" and payload["reply_to"] is None
    assert "Reacted laugh" in "\n".join(format_channel_react_human(payload))


def test_channel_react_can_remove_a_reaction(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _channel_client(monkeypatch)
    _react(cfg, remove=True)
    assert _body(_post(client).unset_reaction.post).reaction_type == "👍"
    _post(client).set_reaction.post.assert_not_called()


def test_channel_react_reaches_a_reply_through_its_thread(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _channel_client(monkeypatch)
    _react(cfg, message_id="r1", reply_to="m1", expected_text="a reply")
    reply = _post(client).replies.by_chat_message_id1.return_value
    reply.set_reaction.post.assert_awaited_once()
    _post(client).set_reaction.post.assert_not_called()


def test_channel_react_refuses_a_deleted_post(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _channel_client(monkeypatch, _message(deleted="2026-12-03T23:00:00Z"))
    with pytest.raises(ValueError, match="is deleted"):
        _react(cfg)
    _post(client).set_reaction.post.assert_not_called()


def test_channel_react_to_a_missing_post_says_which_id_to_pass(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _channel_client(monkeypatch)
    _post(client).get = AsyncMock(
        side_effect=ODataError(response_status_code=404, error=MainError(message="nf"))
    )
    with pytest.raises(LookupError, match="--reply-to"):
        _react(cfg, message_id="zz")


def test_a_missing_scope_names_the_write_toggle(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _channel_client(monkeypatch)
    _post(client).set_reaction.post = AsyncMock(
        side_effect=ODataError(
            response_status_code=403, error=MainError(message="Missing scope permissions")
        )
    )
    with pytest.raises(ScopeAddonDisabledError) as raised:
        _react(cfg)
    assert "channel_write_scopes" in str(raised.value.hint)


def test_an_expired_session_stays_an_auth_error(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _channel_client(monkeypatch)
    _post(client).set_reaction.post = AsyncMock(side_effect=ODataError(response_status_code=401))
    with pytest.raises(ODataError):
        _react(cfg)


def _gate_config(**overrides: Any) -> Any:
    from blumkin.providers.kind import ProviderKind

    base: dict[str, Any] = {
        "provider": ProviderKind.MICROSOFT,
        "account_type": "organizational",
        "channel_scopes": True,
        "channel_write_scopes": True,
        "channel_edit_scopes": False,
        "wo1162425_scopes": True,
        "docs_scopes": False,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


_CHAT_ARGS = {
    "chat_id": "c",
    "message_id": "m",
    "reaction": "like",
    "expected_text": "x",
    "yes": True,
}
_CHANNEL_ARGS = {
    "team": "P",
    "channel": "G",
    "message_id": "m",
    "reaction": "like",
    "expected_text": "x",
    "yes": True,
}


def test_each_react_skill_refuses_without_yes_before_any_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from blumkin.skills.dispatch import run_skill

    forbidden = MagicMock(side_effect=AssertionError("no Graph call without --yes"))
    monkeypatch.setattr("blumkin.skills.channel.create_graph_client", forbidden)
    monkeypatch.setattr("blumkin.skills.chat.create_graph_client", forbidden)
    for skill, args in (("chat.react", _CHAT_ARGS), ("channel.react", _CHANNEL_ARGS)):
        with pytest.raises(Exception, match="yes|confirm") as err:
            asyncio.run(run_skill(skill, {**args, "yes": False}, config=_gate_config()))
        assert not isinstance(err.value, AssertionError)
    forbidden.assert_not_called()


def test_channel_react_needs_the_write_toggle(monkeypatch: pytest.MonkeyPatch) -> None:
    from blumkin.skills.dispatch import run_skill

    forbidden = MagicMock(side_effect=AssertionError("no Graph call with the toggle off"))
    monkeypatch.setattr("blumkin.skills.channel.create_graph_client", forbidden)
    with pytest.raises(ScopeAddonDisabledError) as err:
        asyncio.run(
            run_skill(
                "channel.react", _CHANNEL_ARGS, config=_gate_config(channel_write_scopes=False)
            )
        )
    assert "channel_write_scopes = true" in (err.value.hint or "")
    forbidden.assert_not_called()


def test_chat_react_needs_the_teams_toggle(monkeypatch: pytest.MonkeyPatch) -> None:
    from blumkin.skills.dispatch import run_skill

    forbidden = MagicMock(side_effect=AssertionError("no Graph call with the toggle off"))
    monkeypatch.setattr("blumkin.skills.chat.create_graph_client", forbidden)
    with pytest.raises(ScopeAddonDisabledError):
        asyncio.run(
            run_skill("chat.react", _CHAT_ARGS, config=_gate_config(wo1162425_scopes=False))
        )
    forbidden.assert_not_called()


def test_a_personal_account_cannot_react(monkeypatch: pytest.MonkeyPatch) -> None:
    from blumkin.skills.dispatch import run_skill

    for skill, args in (("chat.react", _CHAT_ARGS), ("channel.react", _CHANNEL_ARGS)):
        with pytest.raises(ScopeAddonDisabledError):
            asyncio.run(run_skill(skill, args, config=_gate_config(account_type="personal")))


def test_google_fails_closed_on_both_react_commands(tmp_path: Path) -> None:
    from blumkin.providers.google_provider import GoogleWorkspaceProvider
    from blumkin.providers.kind import ProviderKind

    cfg = SimpleNamespace(provider=ProviderKind.GOOGLE, config_dir=tmp_path)
    provider = GoogleWorkspaceProvider(cast(Any, cfg))
    with pytest.raises(ValueError, match="chat react is Microsoft Teams only"):
        asyncio.run(
            provider.chat_react(
                expected_text="ship it", chat_id="c", message_id="m", reaction="like"
            )
        )
    with pytest.raises(ValueError, match="channel react is Microsoft Teams only"):
        asyncio.run(
            provider.channel_react(
                team="t", channel="c", message_id="m", reaction="like", expected_text="x"
            )
        )


def test_a_private_channel_refusal_says_react_to_it(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _channel_client(monkeypatch)
    monkeypatch.setattr(_CHANNEL.membership_type, "value", "private")
    _post(client).set_reaction.post = AsyncMock(
        side_effect=ODataError(response_status_code=403, error=MainError(message="Forbidden"))
    )
    with pytest.raises(Exception, match="react to it"):
        _react(cfg)


def test_the_wire_value_is_the_emoji_for_each_name() -> None:
    from blumkin.reactions import wire_reaction

    assert [wire_reaction(name) for name in REACTION_TYPES] == [
        "😠",
        "✅",
        "👀",
        "❤️",
        "😆",
        "👍",
        "🎉",
        "😢",
        "😮",
        "🙏",
    ]


def test_a_missing_read_scope_on_the_pre_read_names_the_read_scopes(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _channel_client(monkeypatch)
    _post(client).get = AsyncMock(
        side_effect=ODataError(
            response_status_code=403, error=MainError(message="Missing scope permissions")
        )
    )
    with pytest.raises(ScopeAddonDisabledError) as raised:
        _react(cfg)
    assert "channel_scopes = true" in str(raised.value.hint)
    assert "ChannelMessage.Read.All" in str(raised.value.hint)
    _post(client).set_reaction.post.assert_not_called()


def test_chat_react_refuses_stale_expected_text_without_writing(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _chat_client(monkeypatch)
    with pytest.raises(ValueError, match="does not match"):
        asyncio.run(
            chat_react(
                chat_id="c", message_id="m1", reaction="like", expected_text="old", config=cfg
            )
        )
    _chat_target(client).set_reaction.post.assert_not_called()


def test_channel_react_refuses_stale_expected_text_without_writing(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _channel_client(monkeypatch)
    with pytest.raises(ValueError, match="does not match"):
        _react(cfg, expected_text="old")
    _post(client).set_reaction.post.assert_not_called()
    _post(client).unset_reaction.post.assert_not_called()


def test_expected_text_is_compared_after_trimming_and_empty_matches_no_text(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _chat_client(monkeypatch, _message(text="  \n"))
    asyncio.run(
        chat_react(chat_id="c", message_id="m1", reaction="like", expected_text="", config=cfg)
    )
    _chat_target(client).set_reaction.post.assert_awaited_once()
    client = _channel_client(monkeypatch, _message(text=" ship it "))
    _react(cfg, expected_text="ship it")
    _post(client).set_reaction.post.assert_awaited_once()


def test_the_error_says_the_list_is_fixed() -> None:
    with pytest.raises(ValueError, match="the list is fixed"):
        normalize_reaction("🚀")


def test_an_extra_reaction_sends_its_emoji(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _chat_client(monkeypatch)
    asyncio.run(
        chat_react(
            expected_text="ship it", chat_id="c", message_id="m1", reaction="done", config=cfg
        )
    )
    post = _chat_target(client).set_reaction.post
    assert _body(post).reaction_type == "✅"
