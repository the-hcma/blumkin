"""Edit and delete your own channel posts (issue #860)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from msgraph.generated.models.o_data_errors.main_error import MainError
from msgraph.generated.models.o_data_errors.o_data_error import ODataError

from blumkin.config import BlumkinConfig, load_config
from blumkin.skills.channel import (
    channel_delete,
    channel_edit,
    channel_edit_draft,
    format_channel_delete_human,
    format_channel_edit_draft_human,
    format_channel_edit_human,
)
from blumkin.skills.errors import ChatDraftNotFoundError, ScopeAddonDisabledError

_TEAM = SimpleNamespace(id="t1", display_name="Platform")
_CHANNEL = SimpleNamespace(
    id="c1",
    display_name="General",
    description=None,
    membership_type=SimpleNamespace(value="standard"),
)


def _post(mid: str, text: str, author: str = "me-id") -> SimpleNamespace:
    return SimpleNamespace(
        id=mid,
        message_type=None,
        reply_to_id=None,
        deleted_date_time=None,
        body=SimpleNamespace(content=text, content_type=SimpleNamespace(value="text")),
        created_date_time="2026-12-03T22:00:00Z",
        from_=SimpleNamespace(user=SimpleNamespace(display_name="Someone", id=author)),
    )


@pytest.fixture
def cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> BlumkinConfig:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        '[profiles.default]\nclient_id = "abc"\nchannel_edit_scopes = true\n'
        "wo1162425_scopes = true\nchannel_member_scopes = true\n"
    )
    return load_config()


def _client(monkeypatch: pytest.MonkeyPatch, post: SimpleNamespace | None = None) -> MagicMock:
    client = MagicMock()
    client.me.get = AsyncMock(return_value=SimpleNamespace(id="me-id"))
    client.me.joined_teams.get = AsyncMock(return_value=SimpleNamespace(value=[_TEAM]))
    team = client.teams.by_team_id.return_value
    team.channels.get = AsyncMock(return_value=SimpleNamespace(value=[_CHANNEL]))
    team.incoming_channels.get = AsyncMock(return_value=SimpleNamespace(value=[]))
    message = team.channels.by_channel_id.return_value.messages.by_chat_message_id.return_value
    message.get = AsyncMock(return_value=post or _post("m1", "old text"))
    message.patch = AsyncMock(return_value=None)
    message.soft_delete.post = AsyncMock(return_value=None)
    reply = message.replies.by_chat_message_id1.return_value
    reply.get = AsyncMock(return_value=_post("r1", "my reply"))
    reply.soft_delete.post = AsyncMock(return_value=None)
    monkeypatch.setattr("blumkin.skills.channel.create_graph_client", lambda _cfg: client)
    return client


def _message(client: MagicMock) -> Any:
    chan = client.teams.by_team_id.return_value.channels.by_channel_id.return_value
    return chan.messages.by_chat_message_id.return_value


def _edit_draft(cfg: BlumkinConfig, **kwargs: Any) -> dict[str, Any]:
    args: dict[str, Any] = {
        "team": "Platform",
        "channel": "General",
        "message_id": "m1",
        "text": "new text",
    }
    args.update(kwargs)
    return asyncio.run(channel_edit_draft(config=cfg, **args))


def test_an_edit_draft_shows_current_and_new_text_and_changes_nothing(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(monkeypatch)
    payload = _edit_draft(cfg)
    _message(client).patch.assert_not_called()
    assert payload["draft"]["id"].startswith("channel-edit-")
    text = "\n".join(format_channel_edit_draft_human(payload))
    assert "current: old text" in text and "new: new text" in text
    assert "nothing changed yet" in text


def test_editing_someone_elses_post_is_refused_before_a_draft_exists(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(monkeypatch, _post("m1", "theirs", author="other-id"))
    with pytest.raises(ValueError, match="not written by you"):
        _edit_draft(cfg)
    _message(client).patch.assert_not_called()


def test_edit_replaces_the_body_and_the_draft_cannot_be_reused(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(monkeypatch)
    draft_id = _edit_draft(cfg)["draft"]["id"]
    payload = asyncio.run(channel_edit(draft_id=draft_id, config=cfg))
    sent = _message(client).patch.await_args.args[0]
    assert sent.body.content == "new text"
    assert "Channel post edited" in "\n".join(format_channel_edit_human(payload))
    with pytest.raises(ValueError, match="already being applied"):
        asyncio.run(channel_edit(draft_id=draft_id, config=cfg))
    _message(client).patch.assert_awaited_once()


def test_edit_rechecks_ownership_right_before_the_write(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(monkeypatch)
    draft_id = _edit_draft(cfg)["draft"]["id"]
    _message(client).get = AsyncMock(return_value=_post("m1", "taken over", author="other-id"))
    with pytest.raises(ValueError, match="not written by you"):
        asyncio.run(channel_edit(draft_id=draft_id, config=cfg))
    _message(client).patch.assert_not_called()


def test_a_failed_patch_releases_the_draft_for_a_retry(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(monkeypatch)
    draft_id = _edit_draft(cfg)["draft"]["id"]
    _message(client).patch = AsyncMock(
        side_effect=ODataError(response_status_code=500, error=MainError(message="boom"))
    )
    with pytest.raises(ODataError):
        asyncio.run(channel_edit(draft_id=draft_id, config=cfg))
    _message(client).patch = AsyncMock(return_value=None)
    asyncio.run(channel_edit(draft_id=draft_id, config=cfg))
    _message(client).patch.assert_awaited_once()


def test_a_missing_edit_scope_names_the_toggle(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(monkeypatch)
    draft_id = _edit_draft(cfg)["draft"]["id"]
    _message(client).patch = AsyncMock(
        side_effect=ODataError(
            response_status_code=403, error=MainError(message="Missing scope permissions")
        )
    )
    with pytest.raises(ScopeAddonDisabledError) as err:
        asyncio.run(channel_edit(draft_id=draft_id, config=cfg))
    assert "ChannelMessage.ReadWrite" in str(err.value)
    assert "channel_edit_scopes = true" in str(err.value.hint)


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


def _people(monkeypatch: pytest.MonkeyPatch, result: Any = _SAM) -> AsyncMock:
    mock = AsyncMock(side_effect=result if isinstance(result, Exception) else None)
    if not isinstance(result, Exception):
        mock.return_value = result
    monkeypatch.setattr("blumkin.mentions.people_resolve", mock)
    return mock


def _tagged(mid: str, text: str, *people: tuple[str, str]) -> SimpleNamespace:
    post = _post(mid, text)
    post.mentions = [
        SimpleNamespace(
            id=index,
            mention_text=name,
            mentioned=SimpleNamespace(
                user=SimpleNamespace(display_name=name, id=uid), conversation=None
            ),
        )
        for index, (uid, name) in enumerate(people)
    ]
    return post


def test_an_edit_draft_resolves_a_mention_and_the_edit_sends_its_entity(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(monkeypatch)
    _people(monkeypatch)
    payload = _edit_draft(cfg, text="Hi @[Sam Rivera], fixed")
    assert '<at id="0">Sam Rivera</at>' in payload["draft"]["text"]
    assert [p["display_name"] for p in payload["notifies"]["people"]] == ["Sam Rivera"]
    asyncio.run(channel_edit(draft_id=payload["draft"]["id"], config=cfg))
    sent = _message(client).patch.await_args.args[0]
    (mention,) = sent.mentions
    assert mention.mentioned.user.id == "uid-sam"


def test_keeping_a_tagged_person_in_an_edit_notifies_nobody_new(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(monkeypatch, _tagged("m1", "hi Sam Rivera", ("uid-sam", "Sam Rivera")))
    _people(monkeypatch)
    payload = _edit_draft(cfg, text="hi @[Sam Rivera], now with a link")
    assert payload["notifies"]["people"] == []
    assert payload["warnings"] == []
    asyncio.run(channel_edit(draft_id=payload["draft"]["id"], config=cfg))
    (mention,) = _message(client).patch.await_args.args[0].mentions
    assert mention.mentioned.user.id == "uid-sam"


def test_an_edit_that_drops_a_tag_warns_and_clears_the_mentions(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(monkeypatch, _tagged("m1", "hi Sam Rivera", ("uid-sam", "Sam Rivera")))
    payload = _edit_draft(cfg, text="hi all, fixed a typo")
    assert any("drops the tag for Sam Rivera" in w for w in payload["warnings"])
    asyncio.run(channel_edit(draft_id=payload["draft"]["id"], config=cfg))
    assert _message(client).patch.await_args.args[0].mentions == []


def test_adding_a_mention_to_an_edit_of_a_tagged_post_notifies_only_the_new_person(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    _client(monkeypatch, _tagged("m1", "hi Pat Lee", ("uid-pat", "Pat Lee")))
    _people(monkeypatch)
    payload = _edit_draft(cfg, text="hi @[Sam Rivera]")
    assert [p["display_name"] for p in payload["notifies"]["people"]] == ["Sam Rivera"]
    assert any("Pat Lee" in w for w in payload["warnings"])


def test_a_guest_can_be_mentioned_in_an_edit(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(monkeypatch)
    _people(monkeypatch, LookupError("no people match for 'x'"))
    guest = SimpleNamespace(
        id="membership-id",
        user_id="uid-rod",
        display_name="Pinheiro, Rodrigo",
        email="Rodrigo.Pinheiro@pccairframe.com",
    )
    client.teams.by_team_id.return_value.members.get = AsyncMock(
        return_value=SimpleNamespace(value=[guest], odata_next_link=None)
    )
    payload = _edit_draft(cfg, text="hi @[Pinheiro, Rodrigo]")
    asyncio.run(channel_edit(draft_id=payload["draft"]["id"], config=cfg))
    (mention,) = _message(client).patch.await_args.args[0].mentions
    assert mention.mentioned.user.id == "uid-rod"


def test_an_edit_never_opens_a_mass_mention(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    _client(monkeypatch)
    with pytest.raises(ValueError, match="mass-mention|EVERYONE|everyone"):
        _edit_draft(cfg, text="hi @[channel]")


def test_a_send_draft_is_not_an_edit_draft(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    from blumkin.compose_state import record_composed

    _client(monkeypatch)
    record_composed(cfg, "channel-send-x", content={"kind": "channel-send"})
    with pytest.raises(ChatDraftNotFoundError):
        asyncio.run(channel_edit(draft_id="channel-send-x", config=cfg))


def test_a_reply_is_edited_through_its_thread(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(monkeypatch)
    reply = _message(client).replies.by_chat_message_id1.return_value
    reply.patch = AsyncMock(return_value=None)
    draft_id = _edit_draft(cfg, message_id="r1", reply_to="m1")["draft"]["id"]
    asyncio.run(channel_edit(draft_id=draft_id, config=cfg))
    reply.patch.assert_awaited_once()


def _delete(cfg: BlumkinConfig, **kwargs: Any) -> dict[str, Any]:
    args: dict[str, Any] = {
        "team": "Platform",
        "channel": "General",
        "message_id": "m1",
        "expected_text": "old text",
    }
    args.update(kwargs)
    return asyncio.run(channel_delete(config=cfg, **args))


def test_delete_soft_deletes_your_post_when_the_text_matches(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(monkeypatch)
    payload = _delete(cfg, expected_text="  old text  ")
    _message(client).soft_delete.post.assert_awaited_once()
    assert "soft-deleted: 'm1'" in "\n".join(format_channel_delete_human(payload))


def test_delete_with_stale_text_is_refused_without_deleting(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(monkeypatch)
    with pytest.raises(ValueError, match="does not match"):
        _delete(cfg, expected_text="something else")
    _message(client).soft_delete.post.assert_not_called()


def test_delete_of_someone_elses_post_is_refused_before_any_call(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(monkeypatch, _post("m1", "old text", author="other-id"))
    with pytest.raises(ValueError, match="not written by you"):
        _delete(cfg)
    _message(client).soft_delete.post.assert_not_called()


def test_delete_requires_a_non_empty_expected_text(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    _client(monkeypatch)
    with pytest.raises(ValueError, match="--expected-text"):
        _delete(cfg, expected_text="   ")


def test_delete_of_a_reply_goes_through_its_thread(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(monkeypatch)
    reply = _message(client).replies.by_chat_message_id1.return_value
    _delete(cfg, message_id="r1", reply_to="m1", expected_text="my reply")
    reply.soft_delete.post.assert_awaited_once()


def test_delete_of_an_already_deleted_post_is_refused(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    gone = _post("m1", "old text")
    gone.deleted_date_time = "2026-12-03T23:00:00Z"
    _client(monkeypatch, gone)
    with pytest.raises(ValueError, match="already deleted"):
        _delete(cfg)


def test_a_missing_post_says_which_id_to_pass(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(monkeypatch)
    _message(client).get = AsyncMock(
        side_effect=ODataError(response_status_code=404, error=MainError(message="nf"))
    )
    with pytest.raises(LookupError, match="--reply-to"):
        _delete(cfg, message_id="zz")


def test_the_sdk_names_the_reply_lookup_the_way_the_code_calls_it() -> None:
    from msgraph.generated.teams.item.channels.item.messages.item.replies.replies_request_builder import (  # noqa: E501
        RepliesRequestBuilder,
    )

    assert hasattr(RepliesRequestBuilder, "by_chat_message_id1")


def test_a_post_that_already_mentions_someone_can_be_edited(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(monkeypatch, _tagged("m1", "hi Sam", ("uid-sam", "Sam")))
    payload = _edit_draft(cfg, text="hi all")
    asyncio.run(channel_edit(draft_id=payload["draft"]["id"], config=cfg))
    _message(client).patch.assert_awaited_once()


def test_an_edit_that_landed_is_reported_even_when_the_read_back_fails(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(monkeypatch)
    draft_id = _edit_draft(cfg)["draft"]["id"]
    message = _message(client)
    calls = {"n": 0}

    async def flaky_get() -> Any:
        calls["n"] += 1
        if calls["n"] <= 1:  # the ownership recheck before the write
            return _post("m1", "old text")
        raise RuntimeError("read back failed")

    message.get = flaky_get
    payload = asyncio.run(channel_edit(draft_id=draft_id, config=cfg))
    assert payload["edited"] == "m1" and payload["message"] is None
    assert "m1" in "\n".join(format_channel_edit_human(payload))
    with pytest.raises(ValueError, match="already being applied"):
        asyncio.run(channel_edit(draft_id=draft_id, config=cfg))


def test_edit_and_delete_refusals_say_edit_and_delete_not_post(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(monkeypatch)
    forbidden = ODataError(
        response_status_code=403, error=MainError(message="Missing scope permissions")
    )
    _message(client).soft_delete.post = AsyncMock(side_effect=forbidden)
    with pytest.raises(ScopeAddonDisabledError) as err:
        _delete(cfg)
    assert "ChannelMessage.ReadWrite" in str(err.value)
    assert "channel_edit_scopes = true" in str(err.value.hint)
    assert "post scopes" not in str(err.value)


@pytest.mark.parametrize(
    "message",
    [
        "Missing scope permissions",
        "API requires one of 'ChannelMessage.ReadWrite, Group.ReadWrite.All'",
    ],
)
@pytest.mark.parametrize("private", [False, True])
def test_a_missing_permission_in_either_wording_names_the_scope_the_api_requires(
    message: str, private: bool, cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    kind = "private" if private else "standard"
    chan = SimpleNamespace(
        id="c1",
        display_name="General",
        description=None,
        membership_type=SimpleNamespace(value=kind),
    )
    client = _client(monkeypatch)
    client.teams.by_team_id.return_value.channels.get = AsyncMock(
        return_value=SimpleNamespace(value=[chan])
    )
    draft_id = _edit_draft(cfg)["draft"]["id"]
    _message(client).patch = AsyncMock(
        side_effect=ODataError(response_status_code=403, error=MainError(message=message))
    )
    with pytest.raises(ScopeAddonDisabledError) as err:
        asyncio.run(channel_edit(draft_id=draft_id, config=cfg))
    assert "ChannelMessage.ReadWrite" in str(err.value)
    assert "channel_edit_scopes = true" in str(err.value.hint)


def test_the_recovery_command_depends_on_the_draft_kind(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    _client(monkeypatch)
    with pytest.raises(ChatDraftNotFoundError, match="channel edit-draft"):
        asyncio.run(channel_edit(draft_id="channel-edit-missing", config=cfg))


def test_an_edit_refused_by_the_toggle_never_reaches_graph(monkeypatch: pytest.MonkeyPatch) -> None:
    from typing import cast

    from blumkin.providers.kind import ProviderKind
    from blumkin.skills.dispatch import run_skill

    forbidden = MagicMock(side_effect=AssertionError("no Graph call with the toggle off"))
    monkeypatch.setattr("blumkin.skills.channel.create_graph_client", forbidden)
    config = SimpleNamespace(
        provider=ProviderKind.MICROSOFT,
        account_type="organizational",
        channel_scopes=True,
        channel_write_scopes=True,
        channel_edit_scopes=False,
        wo1162425_scopes=False,
        docs_scopes=False,
    )
    args: dict[str, Any] = {
        "channel.edit-draft": {"team": "P", "channel": "G", "message_id": "m", "text": "x"},
        "channel.edit": {"draft_id": "d", "yes": True},
        "channel.delete": {
            "team": "P",
            "channel": "G",
            "message_id": "m",
            "expected_text": "x",
            "yes": True,
        },
    }
    for skill, skill_args in args.items():
        with pytest.raises(ScopeAddonDisabledError, match="ChannelMessage.ReadWrite") as err:
            asyncio.run(run_skill(skill, skill_args, config=cast(Any, config)))
        assert "channel_edit_scopes = true" in (err.value.hint or "")
    forbidden.assert_not_called()


def test_a_text_edit_with_a_mention_and_a_url_is_not_refused_at_apply(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(monkeypatch)
    _people(monkeypatch)
    payload = _edit_draft(cfg, text="hi @[Sam Rivera] see https://x.example/app")
    asyncio.run(channel_edit(draft_id=payload["draft"]["id"], config=cfg))
    _message(client).patch.assert_awaited_once()


def test_dropping_a_team_tag_is_warned_and_a_repeated_name_is_named_once(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    post = _tagged("m1", "hi Sam Sam", ("uid-sam", "Sam"), ("uid-sam", "Sam"))
    post.mentions.append(
        SimpleNamespace(
            id=2,
            mention_text="Platform",
            mentioned=SimpleNamespace(
                user=None, conversation=SimpleNamespace(display_name="Platform")
            ),
        )
    )
    _client(monkeypatch, post)
    payload = _edit_draft(cfg, text="hi all")
    sam, mass = payload["warnings"]
    assert sam.count("Sam") == 1 and "Platform" not in sam
    assert "Platform" in mass and "cannot keep a channel or team tag" in mass


def test_a_mass_mention_in_an_edit_is_refused_even_when_the_profile_relaxes_the_rule(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "config.toml").write_text(
        '[profiles.default]\nclient_id = "abc"\nchannel_edit_scopes = true\n'
        "wo1162425_scopes = true\n[profiles.default.message_policy]\n"
        "forbid_mass_mentions = false\n"
    )
    relaxed = load_config()
    _client(monkeypatch)
    with pytest.raises(ValueError, match="not supported when editing"):
        _edit_draft(relaxed, text="hi @[channel]")


def test_an_edit_is_refused_when_the_post_tags_changed_after_the_draft(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(monkeypatch, _tagged("m1", "hi Sam", ("uid-sam", "Sam")))
    _people(monkeypatch)
    payload = _edit_draft(cfg, text="hi @[Sam Rivera], again")
    assert payload["notifies"]["people"] == []  # Sam was tagged, so nobody new
    _message(client).get = AsyncMock(return_value=_post("m1", "hi"))  # the tag was removed
    with pytest.raises(ValueError, match="tags on message 'm1' changed"):
        asyncio.run(channel_edit(draft_id=payload["draft"]["id"], config=cfg))
    _message(client).patch.assert_not_called()


def test_a_team_tag_is_dropped_even_when_a_user_has_the_same_name(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    post = _post("m1", "hi Platform")
    post.mentions = [
        SimpleNamespace(
            id=0,
            mention_text="Platform",
            mentioned=SimpleNamespace(
                user=None, conversation=SimpleNamespace(display_name="Platform")
            ),
        )
    ]
    _client(monkeypatch, post)
    _people(
        monkeypatch,
        {
            "ambiguous": False,
            "matches": [],
            "person": {
                "id": "uid-p",
                "display_name": "Platform",
                "email": "p@brk.tech",
                "user_principal_name": "p@brk.tech",
            },
        },
    )
    payload = _edit_draft(cfg, text="hi @[Platform]")
    (warning,) = payload["warnings"]
    assert "drops the @Platform tag" in warning and "cannot keep a channel or team tag" in warning
    assert "write @[name] again" not in warning


def test_a_draft_without_a_tag_snapshot_is_refused_when_the_post_has_tags(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    from blumkin.compose_state import record_composed

    client = _client(monkeypatch, _tagged("m1", "hi Sam", ("uid-sam", "Sam")))
    record_composed(
        cfg,
        "channel-edit-old",
        content={
            "body_type": "text",
            "channel": {"id": "c1", "name": "General"},
            "kind": "channel-edit",
            "message_id": "m1",
            "reply_to": None,
            "team": {"id": "t1", "name": "Platform"},
            "text": "new text",
        },
    )
    with pytest.raises(ValueError, match="tags on message 'm1' changed"):
        asyncio.run(channel_edit(draft_id="channel-edit-old", config=cfg))
    _message(client).patch.assert_not_called()
