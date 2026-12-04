"""Teams channel posts: ``channel draft`` and ``channel send`` (issue #856)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from msgraph.generated.models.body_type import BodyType
from msgraph.generated.models.o_data_errors.main_error import MainError
from msgraph.generated.models.o_data_errors.o_data_error import ODataError

from blumkin.compose_state import composed_content
from blumkin.config import BlumkinConfig, load_config
from blumkin.providers.kind import ProviderKind
from blumkin.skills.channel import (
    channel_draft,
    channel_send,
    format_channel_draft_human,
    format_channel_send_human,
)
from blumkin.skills.dispatch import run_skill
from blumkin.skills.errors import (
    ChannelAccessError,
    ChatDraftNotFoundError,
    ScopeAddonDisabledError,
)

_TEAM = SimpleNamespace(id="t1", display_name="Platform")


def _channel(cid: str, name: str, kind: str = "standard") -> SimpleNamespace:
    return SimpleNamespace(
        id=cid, display_name=name, description=None, membership_type=SimpleNamespace(value=kind)
    )


def _odata(status: int, message: str) -> ODataError:
    return ODataError(response_status_code=status, error=MainError(message=message))


def _created(mid: str = "m9", text: str = "hello") -> SimpleNamespace:
    return SimpleNamespace(
        id=mid,
        message_type=None,
        body=SimpleNamespace(content=text, content_type=SimpleNamespace(value="text")),
        created_date_time="2026-12-03T22:00:00Z",
        from_=SimpleNamespace(user=SimpleNamespace(display_name="Me", id="u1")),
    )


@pytest.fixture
def cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> BlumkinConfig:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        '[profiles.default]\nclient_id = "abc"\nchannel_write_scopes = true\n'
    )
    return load_config()


def _client(
    monkeypatch: pytest.MonkeyPatch,
    *,
    channels: list[Any] | None = None,
    root: Any = None,
    root_error: Exception | None = None,
    post_error: Exception | None = None,
) -> MagicMock:
    client = MagicMock()
    client.me.joined_teams.get = AsyncMock(return_value=SimpleNamespace(value=[_TEAM]))
    team = client.teams.by_team_id.return_value
    team.channels.get = AsyncMock(
        return_value=SimpleNamespace(
            value=channels if channels is not None else [_channel("c1", "General")]
        )
    )
    team.incoming_channels.get = AsyncMock(return_value=SimpleNamespace(value=[]))
    chan = team.channels.by_channel_id.return_value
    message = chan.messages.by_chat_message_id.return_value
    if root_error is not None:
        message.get = AsyncMock(side_effect=root_error)
    else:
        message.get = AsyncMock(return_value=root or SimpleNamespace(id="r1", reply_to_id=None))
    post = AsyncMock(side_effect=post_error) if post_error else AsyncMock(return_value=_created())
    chan.messages.post = post
    message.replies.post = (
        AsyncMock(side_effect=post_error) if post_error else AsyncMock(return_value=_created("m10"))
    )
    monkeypatch.setattr("blumkin.skills.channel.create_graph_client", lambda _cfg: client)
    return client


def _draft(cfg: BlumkinConfig, **kwargs: Any) -> dict[str, Any]:
    args: dict[str, Any] = {"team": "Platform", "channel": "General", "text": "Deploy is done"}
    args.update(kwargs)
    return asyncio.run(channel_draft(config=cfg, **args))


def test_drafting_sends_nothing_and_shows_the_audience(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(monkeypatch)
    payload = _draft(cfg)
    chan = client.teams.by_team_id.return_value.channels.by_channel_id.return_value
    chan.messages.post.assert_not_called()
    assert payload["audience"]["team"] == "Platform"
    assert payload["audience"]["channel"] == "General"
    assert payload["audience"]["readers"] == "every member of the team"
    assert payload["audience"]["member_count"] is None
    assert payload["draft"]["id"].startswith("channel-send-")
    text = "\n".join(format_channel_draft_human(payload))
    assert "nothing sent" in text and "will be read by: every member of the team" in text


@pytest.mark.parametrize(
    ("kind", "readers"),
    [
        ("private", "only the members of this private channel"),
        ("shared", "everyone in this shared channel, including people outside the team"),
    ],
)
def test_the_audience_names_who_reads_a_private_or_shared_channel(
    kind: str, readers: str, cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    _client(monkeypatch, channels=[_channel("c1", "General", kind)])
    assert _draft(cfg)["audience"]["readers"] == readers


def test_a_draft_stores_the_resolved_team_channel_and_text(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    _client(monkeypatch)
    payload = _draft(cfg)
    stored = composed_content(cfg, payload["draft"]["id"])
    assert isinstance(stored, dict)
    assert stored["kind"] == "channel-send"
    assert stored["team"]["id"] == "t1" and stored["channel"]["id"] == "c1"
    assert stored["text"] == "Deploy is done" and stored["reply_to"] is None


def test_send_posts_a_new_post_and_returns_its_id(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(monkeypatch)
    draft_id = _draft(cfg)["draft"]["id"]
    sent = asyncio.run(channel_send(draft_id=draft_id, config=cfg))
    chan = client.teams.by_team_id.return_value.channels.by_channel_id.return_value
    chan.messages.post.assert_awaited_once()
    body = chan.messages.post.await_args.args[0].body
    assert body.content == "Deploy is done" and body.content_type == BodyType.Text
    assert sent["message"]["id"] == "m9" and sent["reply_to"] is None
    assert "Posted to Platform / General" in "\n".join(format_channel_send_human(sent))


def test_a_reply_goes_to_the_thread_endpoint(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(monkeypatch)
    draft_id = _draft(cfg, reply_to="r1")["draft"]["id"]
    sent = asyncio.run(channel_send(draft_id=draft_id, config=cfg))
    chan = client.teams.by_team_id.return_value.channels.by_channel_id.return_value
    chan.messages.post.assert_not_called()
    chan.messages.by_chat_message_id.return_value.replies.post.assert_awaited_once()
    assert sent["message"]["id"] == "m10" and sent["reply_to"] == "r1"
    assert "Replied in Platform / General" in "\n".join(format_channel_send_human(sent))


def test_replying_to_a_reply_is_refused_with_the_thread_root(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    _client(monkeypatch, root=SimpleNamespace(id="r2", reply_to_id="r1"))
    with pytest.raises(ValueError, match="itself a reply.*pass that id"):
        _draft(cfg, reply_to="r2")


def test_replying_to_a_missing_post_is_not_found(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    _client(monkeypatch, root_error=_odata(404, "Not found"))
    with pytest.raises(LookupError, match="no post 'zz'"):
        _draft(cfg, reply_to="zz")


def test_a_blank_reply_to_is_refused(cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch) -> None:
    _client(monkeypatch)
    with pytest.raises(ValueError, match="--reply-to must be a message id"):
        _draft(cfg, reply_to="  ")


def test_an_ambiguous_channel_fails_closed_at_draft_time(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    from blumkin.skills.errors import ChannelSelectorError

    _client(monkeypatch, channels=[_channel("c1", "Ops East"), _channel("c2", "Ops West")])
    with pytest.raises(ChannelSelectorError, match="ambiguous channel"):
        _draft(cfg, channel="ops")


def test_the_outbound_policy_refuses_an_em_dash_before_anything_is_stored(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(monkeypatch)
    with pytest.raises(ValueError, match="em dash|dash"):
        _draft(cfg, text="done — shipped")
    client.teams.by_team_id.assert_not_called()


def test_markdown_is_sent_as_html(cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client(monkeypatch)
    draft_id = _draft(cfg, text="**shipped** today", body_type="markdown")["draft"]["id"]
    asyncio.run(channel_send(draft_id=draft_id, config=cfg))
    chan = client.teams.by_team_id.return_value.channels.by_channel_id.return_value
    body = chan.messages.post.await_args.args[0].body
    assert body.content_type == BodyType.Html and "<strong>shipped</strong>" in body.content


def test_an_unknown_draft_id_is_refused(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    _client(monkeypatch)
    with pytest.raises(ChatDraftNotFoundError, match="run `channel draft` again"):
        asyncio.run(channel_send(draft_id="channel-send-nope", config=cfg))


def test_a_chat_draft_id_cannot_be_posted_to_a_channel(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    from blumkin.compose_state import record_composed

    _client(monkeypatch)
    record_composed(cfg, "chat-send-1", content={"kind": "send", "text": "hi", "chat_id": "c"})
    with pytest.raises(ChatDraftNotFoundError):
        asyncio.run(channel_send(draft_id="chat-send-1", config=cfg))


def test_a_403_on_a_private_channel_post_says_you_are_not_a_member(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    _client(
        monkeypatch,
        channels=[_channel("c1", "General", "private")],
        post_error=_odata(403, "Forbidden"),
    )
    draft_id = _draft(cfg)["draft"]["id"]
    with pytest.raises(ChannelAccessError, match="not a member.*post to"):
        asyncio.run(channel_send(draft_id=draft_id, config=cfg))


def test_a_missing_scope_on_post_names_the_toggle(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    _client(monkeypatch, post_error=_odata(403, "Missing scope permissions on the request"))
    draft_id = _draft(cfg)["draft"]["id"]
    with pytest.raises(ScopeAddonDisabledError) as err:
        asyncio.run(channel_send(draft_id=draft_id, config=cfg))
    assert "channel_write_scopes = true" in str(err.value.hint)
    assert "write scopes" in str(err.value) or "post scopes" in str(err.value)


def _toggle_off_config(*, read: bool) -> Any:
    return cast(
        Any,
        SimpleNamespace(
            provider=ProviderKind.MICROSOFT,
            account_type="organizational",
            channel_scopes=read,
            channel_write_scopes=False,
            wo1162425_scopes=False,
            docs_scopes=False,
        ),
    )


@pytest.mark.parametrize(
    "skill",
    ["channel.draft", "channel.send", "channel.edit-draft", "channel.edit", "channel.delete"],
)
@pytest.mark.parametrize("read", [False, True])
def test_with_the_write_toggle_off_the_post_skills_refuse_before_any_graph_call(
    skill: str, read: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    forbidden = MagicMock(side_effect=AssertionError("no Graph call with the toggle off"))
    monkeypatch.setattr("blumkin.skills.channel.create_graph_client", forbidden)
    args: dict[str, Any] = {
        "channel.draft": {"team": "P", "channel": "G", "text": "x"},
        "channel.edit-draft": {"team": "P", "channel": "G", "message_id": "m", "text": "x"},
        "channel.delete": {
            "team": "P",
            "channel": "G",
            "message_id": "m",
            "expected_text": "x",
            "yes": True,
        },
    }.get(skill, {"draft_id": "d", "yes": True})
    with pytest.raises(ScopeAddonDisabledError, match="channel_write_scopes|write scopes"):
        asyncio.run(run_skill(skill, args, config=_toggle_off_config(read=read)))


def test_send_without_yes_is_refused_before_any_graph_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from blumkin.skills.errors import ConsentRequiredError

    forbidden = MagicMock(side_effect=AssertionError("no Graph call without consent"))
    monkeypatch.setattr("blumkin.skills.channel.create_graph_client", forbidden)
    config = _toggle_off_config(read=True)
    config.channel_write_scopes = True
    with pytest.raises(ConsentRequiredError):
        asyncio.run(run_skill("channel.send", {"draft_id": "d"}, config=config))


def test_the_post_skills_are_refused_on_a_google_profile() -> None:
    from blumkin.providers.google_provider import GoogleWorkspaceProvider

    provider = GoogleWorkspaceProvider.__new__(GoogleWorkspaceProvider)
    with pytest.raises(ValueError, match="Microsoft Teams only"):
        asyncio.run(provider.channel_draft(team="t", channel="c", text="x"))
    with pytest.raises(ValueError, match="Microsoft Teams only"):
        asyncio.run(provider.channel_send(draft_id="d"))


def _cooldown_cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> BlumkinConfig:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        '[profiles.default]\nclient_id = "abc"\nchannel_write_scopes = true\n'
        "[profiles.default.preferences]\nconfirm_cooldown_seconds = 60\n"
    )
    return load_config()


def test_a_send_inside_the_cooldown_is_refused_and_posts_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from blumkin.compose_state import record_composed
    from blumkin.skills.errors import EmitCooldownError

    cfg = _cooldown_cfg(tmp_path, monkeypatch)
    record_composed(cfg, "channel-send-1")
    provider = SimpleNamespace(channel_send=AsyncMock(return_value={"ok": True}))
    args = {"draft_id": "channel-send-1", "yes": True}
    with pytest.raises(EmitCooldownError) as exc:
        asyncio.run(run_skill("channel.send", args, config=cfg, provider=provider))
    assert exc.value.retry_after_seconds is not None and 0 < exc.value.retry_after_seconds <= 60
    provider.channel_send.assert_not_awaited()


def test_a_successful_send_retires_the_draft_so_it_cannot_post_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json
    from datetime import UTC, datetime, timedelta

    from blumkin.compose_state import seconds_since_composed

    cfg = _cooldown_cfg(tmp_path, monkeypatch)
    cfg.compose_state_path.parent.mkdir(parents=True, exist_ok=True)
    stale = (datetime.now(UTC) - timedelta(seconds=120)).isoformat()
    cfg.compose_state_path.write_text(json.dumps({"channel-send-1": stale}))
    provider = SimpleNamespace(channel_send=AsyncMock(return_value={"ok": True}))
    args = {"draft_id": "channel-send-1", "yes": True}
    asyncio.run(run_skill("channel.send", args, config=cfg, provider=provider))
    provider.channel_send.assert_awaited_once()
    assert seconds_since_composed(cfg, "channel-send-1") is None
    assert composed_content(cfg, "channel-send-1") is None


def test_a_name_is_refused_at_draft_time_when_the_shared_lookup_failed(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    from blumkin.skills.errors import ChannelSelectorError

    client = _client(monkeypatch, channels=[_channel("c1", "Partners")])
    client.teams.by_team_id.return_value.incoming_channels.get = AsyncMock(
        side_effect=_odata(503, "unavailable")
    )
    with pytest.raises(ChannelSelectorError, match="pass the channel id"):
        _draft(cfg, channel="Partners")
    assert _draft(cfg, channel="c1")["channel"]["id"] == "c1"  # an owned id still works


def test_a_second_send_of_a_claimed_draft_is_refused(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    from blumkin.compose_state import claim_draft

    client = _client(monkeypatch)
    draft_id = _draft(cfg)["draft"]["id"]
    assert claim_draft(cfg, draft_id) is True  # another sender holds the draft
    with pytest.raises(ValueError, match="already being sent"):
        asyncio.run(channel_send(draft_id=draft_id, config=cfg))
    chan = client.teams.by_team_id.return_value.channels.by_channel_id.return_value
    chan.messages.post.assert_not_called()


def test_a_clear_refusal_releases_the_claim_so_the_draft_can_be_retried(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(monkeypatch, post_error=_odata(400, "bad request"))
    draft_id = _draft(cfg)["draft"]["id"]
    with pytest.raises(ODataError):
        asyncio.run(channel_send(draft_id=draft_id, config=cfg))
    chan = client.teams.by_team_id.return_value.channels.by_channel_id.return_value
    chan.messages.post = AsyncMock(return_value=_created())
    sent = asyncio.run(channel_send(draft_id=draft_id, config=cfg))
    assert sent["message"]["id"] == "m9"


def test_two_sends_racing_on_one_draft_post_once(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(monkeypatch)
    draft_id = _draft(cfg)["draft"]["id"]

    async def both() -> list[Any]:
        return list(
            await asyncio.gather(
                channel_send(draft_id=draft_id, config=cfg),
                channel_send(draft_id=draft_id, config=cfg),
                return_exceptions=True,
            )
        )

    results = asyncio.run(both())
    chan = client.teams.by_team_id.return_value.channels.by_channel_id.return_value
    assert chan.messages.post.await_count == 1
    assert sum(isinstance(r, ValueError) for r in results) == 1


def _age_claim(cfg: BlumkinConfig, draft_id: str, value: Any) -> None:
    import json

    state = json.loads(cfg.compose_state_path.read_text())
    entry = state[draft_id]
    entry["claimed_at"] = value
    cfg.compose_state_path.write_text(json.dumps(state))


def test_a_lapsed_claim_can_be_taken_again(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime, timedelta

    from blumkin.compose_state import claim_draft

    _client(monkeypatch)
    draft_id = _draft(cfg)["draft"]["id"]
    assert claim_draft(cfg, draft_id) is True
    assert claim_draft(cfg, draft_id) is False  # still held
    _age_claim(cfg, draft_id, (datetime.now(UTC) - timedelta(seconds=600)).isoformat())
    assert claim_draft(cfg, draft_id) is True  # the sender died; the claim lapsed


@pytest.mark.parametrize("junk", ["not-a-date", 12345, None])
def test_an_unreadable_claim_counts_as_lapsed(
    junk: Any, cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    from blumkin.compose_state import claim_draft

    _client(monkeypatch)
    draft_id = _draft(cfg)["draft"]["id"]
    assert claim_draft(cfg, draft_id) is True
    _age_claim(cfg, draft_id, junk)
    assert claim_draft(cfg, draft_id) is True


def test_an_unknown_draft_cannot_be_claimed(cfg: BlumkinConfig) -> None:
    from blumkin.compose_state import claim_draft

    assert claim_draft(cfg, "channel-send-missing") is False


@pytest.mark.parametrize(
    "failure",
    [_odata(500, "boom"), _odata(503, "unavailable"), TimeoutError("read timed out")],
)
def test_an_unknown_outcome_keeps_the_claim_so_the_post_is_not_repeated(
    failure: Exception, cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(monkeypatch, post_error=failure)
    draft_id = _draft(cfg)["draft"]["id"]
    with pytest.raises((ODataError, TimeoutError)):
        asyncio.run(channel_send(draft_id=draft_id, config=cfg))
    chan = client.teams.by_team_id.return_value.channels.by_channel_id.return_value
    chan.messages.post = AsyncMock(return_value=_created())
    with pytest.raises(ValueError, match="unknown result"):
        asyncio.run(channel_send(draft_id=draft_id, config=cfg))
    chan.messages.post.assert_not_called()


def test_a_policy_refusal_at_send_time_claims_nothing(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    from blumkin.compose_state import claim_draft, record_composed

    _client(monkeypatch)
    record_composed(
        cfg,
        "channel-send-bad",
        content={
            "kind": "channel-send",
            "team": {"id": "t1", "name": "Platform"},
            "channel": {"id": "c1", "name": "General", "type": "standard"},
            "text": "done \u2014 shipped",
            "body_type": "text",
            "reply_to": None,
        },
    )
    with pytest.raises(ValueError, match="dash"):
        asyncio.run(channel_send(draft_id="channel-send-bad", config=cfg))
    assert claim_draft(cfg, "channel-send-bad") is True  # still free to fix and retry


def test_a_sign_in_failure_before_the_request_leaves_releases_the_claim(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    from azure.core.exceptions import ClientAuthenticationError

    client = _client(monkeypatch, post_error=ClientAuthenticationError("no token"))
    draft_id = _draft(cfg)["draft"]["id"]
    with pytest.raises(ClientAuthenticationError):
        asyncio.run(channel_send(draft_id=draft_id, config=cfg))
    chan = client.teams.by_team_id.return_value.channels.by_channel_id.return_value
    chan.messages.post = AsyncMock(return_value=_created())
    assert asyncio.run(channel_send(draft_id=draft_id, config=cfg))["message"]["id"] == "m9"


def test_a_post_that_outlives_its_budget_is_cut_off_and_keeps_the_claim(
    cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("blumkin.skills.channel._POST_BUDGET_SECONDS", 0.05)

    async def slow(_message: Any, **_kwargs: Any) -> Any:
        await asyncio.sleep(5)

    client = _client(monkeypatch)
    client.teams.by_team_id.return_value.channels.by_channel_id.return_value.messages.post = slow
    draft_id = _draft(cfg)["draft"]["id"]
    with pytest.raises(TimeoutError):
        asyncio.run(channel_send(draft_id=draft_id, config=cfg))
    with pytest.raises(ValueError, match="unknown result"):
        asyncio.run(channel_send(draft_id=draft_id, config=cfg))


@pytest.mark.parametrize(
    "failure", [httpx.ConnectError("refused"), httpx.ConnectTimeout("connect timed out")]
)
def test_a_connect_failure_means_nothing_was_sent_and_releases_the_claim(
    failure: Exception, cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(monkeypatch, post_error=failure)
    draft_id = _draft(cfg)["draft"]["id"]
    with pytest.raises(type(failure)):
        asyncio.run(channel_send(draft_id=draft_id, config=cfg))
    chan = client.teams.by_team_id.return_value.channels.by_channel_id.return_value
    chan.messages.post = AsyncMock(return_value=_created())
    assert asyncio.run(channel_send(draft_id=draft_id, config=cfg))["message"]["id"] == "m9"


@pytest.mark.parametrize("reply", [False, True])
def test_the_post_is_a_single_attempt_without_graph_retries(
    reply: bool, cfg: BlumkinConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kiota_http.middleware.options import RetryHandlerOption

    client = _client(monkeypatch)
    draft_id = _draft(cfg, reply_to="r1" if reply else None)["draft"]["id"]
    asyncio.run(channel_send(draft_id=draft_id, config=cfg))
    chan = client.teams.by_team_id.return_value.channels.by_channel_id.return_value
    post = (
        chan.messages.by_chat_message_id.return_value.replies.post if reply else chan.messages.post
    )
    options = post.await_args.kwargs["request_configuration"].options
    assert len(options) == 1 and isinstance(options[0], RetryHandlerOption)
    assert options[0].should_retry is False and options[0].max_retry == 0


def test_a_write_only_profile_requests_the_read_scopes_too(
    cfg: BlumkinConfig,
) -> None:
    from blumkin.auth import CHANNEL_SCOPES, CHANNEL_WRITE_SCOPES, effective_scopes

    assert cfg.channel_write_scopes is True and cfg.channel_scopes is True
    scopes = effective_scopes(cfg)
    assert set(CHANNEL_SCOPES) <= set(scopes) and set(CHANNEL_WRITE_SCOPES) <= set(scopes)


def _claim_in_child(config_dir: str, draft_id: str, start_at: float, out: Any) -> None:
    import os
    import time

    os.environ["BLUMKIN_CONFIG_DIR"] = config_dir
    from blumkin.compose_state import claim_draft
    from blumkin.config import load_config as load

    cfg_child = load()
    while time.time() < start_at:
        time.sleep(0.001)
    out.put(claim_draft(cfg_child, draft_id))


def test_separate_processes_racing_on_one_draft_claim_it_exactly_once(
    cfg: BlumkinConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import multiprocessing
    import time

    from blumkin.compose_state import record_composed

    record_composed(cfg, "channel-send-race", content={"kind": "channel-send"})
    ctx = multiprocessing.get_context("spawn")
    out = ctx.Queue()
    start_at = time.time() + 3.0
    procs = [
        ctx.Process(
            target=_claim_in_child, args=(str(tmp_path), "channel-send-race", start_at, out)
        )
        for _ in range(6)
    ]
    for proc in procs:
        proc.start()
    results = [out.get(timeout=60) for _ in procs]
    for proc in procs:
        proc.join(timeout=30)
    assert sorted(results) == [False] * 5 + [True]
