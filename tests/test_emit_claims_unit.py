"""Chat sends and edits claim their draft, so overlapping calls cannot both emit (issue #877)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from msgraph.generated.models.o_data_errors.main_error import MainError
from msgraph.generated.models.o_data_errors.o_data_error import ODataError

from blumkin.compose_state import claim_draft
from blumkin.config import BlumkinConfig, MessagePolicyConfig
from blumkin.skills.chat import chat_draft, chat_edit, chat_edit_draft, chat_send

_CHAT = ({"chat_type": "oneOnOne", "id": "chat-1", "members": ["Sam"]}, "chat-1", False, 0)


def _cfg(tmp_path: Path) -> BlumkinConfig:
    config_dir = tmp_path / "cfg"
    config_dir.mkdir(exist_ok=True)
    return cast(
        BlumkinConfig,
        SimpleNamespace(
            client_id="x",
            compose_state_path=tmp_path / "compose_state.json",
            config_dir=config_dir,
            docs_scopes=False,
            google_oauth_client_file=None,
            message_policy=MessagePolicyConfig(),
            preferences=SimpleNamespace(confirm_cooldown_seconds=20),
            wo1162425_scopes=True,
        ),
    )


def _message(text: str = "hi") -> SimpleNamespace:
    return SimpleNamespace(
        id="m1",
        body=SimpleNamespace(content=text, content_type="text"),
        created_date_time="2026-12-06T12:00:00Z",
        from_=None,
    )


def _client(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    client = MagicMock()
    client.me.get = AsyncMock(return_value=SimpleNamespace(id="me-id"))
    chat = client.me.chats.by_chat_id.return_value
    chat.messages.post = AsyncMock(return_value=_message())
    item = chat.messages.by_chat_message_id.return_value
    item.patch = AsyncMock(return_value=_message("edited"))
    item.get = AsyncMock(return_value=_message("edited"))
    monkeypatch.setattr("blumkin.skills.chat.create_graph_client", lambda _cfg: client)
    monkeypatch.setattr("blumkin.skills.chat._resolve_chat_target", AsyncMock(return_value=_CHAT))
    return client


def _post(client: MagicMock) -> AsyncMock:
    return cast(AsyncMock, client.me.chats.by_chat_id.return_value.messages.post)


def _patch(client: MagicMock) -> AsyncMock:
    item = client.me.chats.by_chat_id.return_value.messages.by_chat_message_id.return_value
    return cast(AsyncMock, item.patch)


def _send_draft(cfg: BlumkinConfig) -> str:
    return asyncio.run(chat_draft(chat_id="chat-1", text="hi", config=cfg))["draft"]["id"]


def _edit_draft(cfg: BlumkinConfig) -> str:
    result = asyncio.run(chat_edit_draft(chat_id="chat-1", message_id="m1", text="new", config=cfg))
    return result["draft"]["id"]


def _refused(status: int) -> ODataError:
    return ODataError(response_status_code=status, error=MainError(message="no"))


def test_a_second_send_while_one_is_in_flight_is_refused_and_posts_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg = _cfg(tmp_path)
    draft_id = _send_draft(cfg)
    client = _client(monkeypatch)
    assert claim_draft(cfg, draft_id, ttl_seconds=600) is True  # the first send is in flight
    with pytest.raises(ValueError, match="already being sent"):
        asyncio.run(chat_send(draft_id=draft_id, config=cfg))
    _post(client).assert_not_awaited()


def test_two_overlapping_sends_post_exactly_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg = _cfg(tmp_path)
    draft_id = _send_draft(cfg)
    client = _client(monkeypatch)
    release = asyncio.Event()

    async def slow_post(*_args: Any, **_kwargs: Any) -> SimpleNamespace:
        await release.wait()  # the first send is still waiting for Graph
        return _message()

    _post(client).side_effect = slow_post

    async def race() -> list[object]:
        first = asyncio.ensure_future(chat_send(draft_id=draft_id, config=cfg))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        second = await asyncio.gather(
            chat_send(draft_id=draft_id, config=cfg), return_exceptions=True
        )
        release.set()
        return [await first, second[0]]

    first, second = asyncio.run(race())
    assert isinstance(first, dict) and first["chat_id"] == "chat-1"
    assert isinstance(second, ValueError) and "already being sent" in str(second)
    assert _post(client).await_count == 1


def test_a_send_with_an_unknown_outcome_keeps_the_claim(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg = _cfg(tmp_path)
    draft_id = _send_draft(cfg)
    client = _client(monkeypatch)
    _post(client).side_effect = TimeoutError("no answer")
    with pytest.raises(TimeoutError):
        asyncio.run(chat_send(draft_id=draft_id, config=cfg))
    with pytest.raises(ValueError, match="already being sent, or an earlier send has an unknown"):
        asyncio.run(chat_send(draft_id=draft_id, config=cfg))
    assert _post(client).await_count == 1  # the retry never reached Graph


@pytest.mark.parametrize("status", [400, 403, 404, 429])
def test_a_send_graph_refused_releases_the_claim_so_a_retry_can_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, status: int
) -> None:
    cfg = _cfg(tmp_path)
    draft_id = _send_draft(cfg)
    client = _client(monkeypatch)
    _post(client).side_effect = _refused(status)
    with pytest.raises(ODataError):
        asyncio.run(chat_send(draft_id=draft_id, config=cfg))
    _post(client).side_effect = None
    _post(client).return_value = _message()
    assert asyncio.run(chat_send(draft_id=draft_id, config=cfg))["chat_id"] == "chat-1"


def test_a_5xx_answer_may_have_posted_so_it_keeps_the_claim(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg = _cfg(tmp_path)
    draft_id = _send_draft(cfg)
    client = _client(monkeypatch)
    _post(client).side_effect = _refused(504)
    with pytest.raises(ODataError):
        asyncio.run(chat_send(draft_id=draft_id, config=cfg))
    with pytest.raises(ValueError, match="already being sent"):
        asyncio.run(chat_send(draft_id=draft_id, config=cfg))


def test_a_second_edit_while_one_is_in_flight_is_refused_and_changes_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg = _cfg(tmp_path)
    draft_id = _edit_draft(cfg)
    client = _client(monkeypatch)
    assert claim_draft(cfg, draft_id, ttl_seconds=600) is True
    with pytest.raises(ValueError, match="already being applied"):
        asyncio.run(chat_edit(draft_id=draft_id, config=cfg))
    _patch(client).assert_not_awaited()


def test_two_overlapping_edits_patch_exactly_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg = _cfg(tmp_path)
    draft_id = _edit_draft(cfg)
    client = _client(monkeypatch)
    release = asyncio.Event()

    async def slow_patch(*_args: Any, **_kwargs: Any) -> SimpleNamespace:
        await release.wait()
        return _message("edited")

    _patch(client).side_effect = slow_patch

    async def race() -> list[object]:
        first = asyncio.ensure_future(chat_edit(draft_id=draft_id, config=cfg))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        second = await asyncio.gather(
            chat_edit(draft_id=draft_id, config=cfg), return_exceptions=True
        )
        release.set()
        return [await first, second[0]]

    first, second = asyncio.run(race())
    assert isinstance(first, dict) and first["message"]["body_text"] == "edited"
    assert isinstance(second, ValueError)
    assert _patch(client).await_count == 1


def test_a_refused_edit_releases_the_claim_so_a_retry_can_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg = _cfg(tmp_path)
    draft_id = _edit_draft(cfg)
    client = _client(monkeypatch)
    _patch(client).side_effect = _refused(403)
    with pytest.raises(ODataError):
        asyncio.run(chat_edit(draft_id=draft_id, config=cfg))
    _patch(client).side_effect = None
    _patch(client).return_value = _message("edited")
    assert asyncio.run(chat_edit(draft_id=draft_id, config=cfg))["chat_id"] == "chat-1"


def test_an_edit_that_applied_keeps_the_claim_and_reports_even_without_a_read_back(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg = _cfg(tmp_path)
    draft_id = _edit_draft(cfg)
    client = _client(monkeypatch)
    _patch(client).return_value = None
    item = client.me.chats.by_chat_id.return_value.messages.by_chat_message_id.return_value
    item.get = AsyncMock(side_effect=RuntimeError("read failed"))
    result = asyncio.run(chat_edit(draft_id=draft_id, config=cfg))
    assert result == {"chat_id": "chat-1", "edited": "m1", "message": None}
    with pytest.raises(ValueError, match="already being applied"):
        asyncio.run(chat_edit(draft_id=draft_id, config=cfg))


def test_an_edit_that_may_have_applied_keeps_the_claim(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg = _cfg(tmp_path)
    draft_id = _edit_draft(cfg)
    client = _client(monkeypatch)
    _patch(client).side_effect = TimeoutError("no answer")
    with pytest.raises(TimeoutError):
        asyncio.run(chat_edit(draft_id=draft_id, config=cfg))
    with pytest.raises(ValueError, match="already being applied"):
        asyncio.run(chat_edit(draft_id=draft_id, config=cfg))
    assert _patch(client).await_count == 1


def test_google_chat_a_second_send_is_refused_and_a_refusal_releases(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from googleapiclient.errors import HttpError

    from blumkin.compose_state import record_composed
    from blumkin.providers.google import chat as google_chat

    cfg = _cfg(tmp_path)
    record_composed(cfg, "g-1", content={"chat_id": "spaces/A", "kind": "send", "text": "hi"})
    calls: list[int] = []
    outcome: list[BaseException | dict[str, Any]] = [
        HttpError(cast(Any, SimpleNamespace(status=403, reason="x")), b"{}"),
        {"name": "spaces/A/messages/1"},
    ]

    def fake_execute(_request: Any, **_kwargs: Any) -> Any:
        calls.append(1)
        item = outcome.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    monkeypatch.setattr(google_chat, "_chat_service", lambda _cfg: MagicMock())
    monkeypatch.setattr(google_chat, "execute", fake_execute)
    with pytest.raises(HttpError):
        asyncio.run(google_chat.chat_send(draft_id="g-1", config=cfg))
    asyncio.run(google_chat.chat_send(draft_id="g-1", config=cfg))  # a 4xx released it
    assert len(calls) == 2
    with pytest.raises(Exception, match="already being sent|claimed"):
        asyncio.run(google_chat.chat_send(draft_id="g-1", config=cfg))  # now held by the success
    assert len(calls) == 2


def test_an_edit_answer_that_cannot_be_read_keeps_the_claim(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg = _cfg(tmp_path)
    draft_id = _edit_draft(cfg)
    client = _client(monkeypatch)
    _patch(client).side_effect = ValueError("unreadable answer")
    with pytest.raises(ValueError, match="unreadable"):
        asyncio.run(chat_edit(draft_id=draft_id, config=cfg))
    with pytest.raises(ValueError, match="already being applied"):
        asyncio.run(chat_edit(draft_id=draft_id, config=cfg))


def test_the_edit_report_names_the_message_when_there_is_no_read_back() -> None:
    from blumkin.skills.chat import format_edit_human

    lines = format_edit_human({"chat_id": "c1", "edited": "m1", "message": None})
    assert "'m1'" in lines[0] and "could not be read back" in lines[1]


def test_a_chat_edit_is_one_attempt_without_graph_retries(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from kiota_http.middleware.options import RetryHandlerOption

    cfg = _cfg(tmp_path)
    draft_id = _edit_draft(cfg)
    client = _client(monkeypatch)
    asyncio.run(chat_edit(draft_id=draft_id, config=cfg))
    options = cast(Any, _patch(client).await_args).kwargs["request_configuration"].options
    retry = next(o for o in options if isinstance(o, RetryHandlerOption))
    assert retry.max_retry == 0 and retry.should_retry is False


def test_google_chat_edit_refuses_a_second_call_and_a_timeout_keeps_the_claim(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from blumkin.compose_state import record_composed
    from blumkin.providers.google import chat as google_chat

    cfg = _cfg(tmp_path)
    record_composed(
        cfg,
        "g-edit-1",
        content={
            "chat_id": "spaces/A",
            "kind": "edit",
            "message_id": "spaces/A/messages/1",
            "text": "new",
        },
    )
    calls: list[int] = []

    def fake_execute(_request: Any, **_kwargs: Any) -> Any:
        calls.append(1)
        raise TimeoutError("no answer")

    monkeypatch.setattr(google_chat, "_chat_service", lambda _cfg: MagicMock())
    monkeypatch.setattr(google_chat, "_require_message_in_chat", lambda *_a, **_k: None)
    monkeypatch.setattr(google_chat, "execute", fake_execute)
    with pytest.raises(TimeoutError):
        asyncio.run(google_chat.chat_edit(draft_id="g-edit-1", config=cfg))
    with pytest.raises(Exception, match="claimed|already"):
        asyncio.run(google_chat.chat_edit(draft_id="g-edit-1", config=cfg))
    assert len(calls) == 1


def test_google_chat_a_draft_already_retired_is_refused_not_posted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from blumkin.compose_state import record_composed
    from blumkin.providers.google import chat as google_chat

    cfg = _cfg(tmp_path)
    record_composed(cfg, "g-2", content={"chat_id": "spaces/A", "kind": "send", "text": "hi"})
    calls: list[int] = []
    monkeypatch.setattr(google_chat, "_chat_service", lambda _cfg: MagicMock())
    monkeypatch.setattr(google_chat, "execute", lambda *_a, **_k: calls.append(1) or {})
    monkeypatch.setattr(
        google_chat, "_require_chat_draft", lambda *_a, **_k: {"chat_id": "spaces/A", "text": "hi"}
    )
    from blumkin.compose_state import clear_composed

    clear_composed(cfg, "g-2")  # another call succeeded and retired the draft after this read it
    with pytest.raises(ValueError, match="already sent or applied"):
        asyncio.run(google_chat.chat_send(draft_id="g-2", config=cfg))
    assert calls == []


def test_the_lease_outlasts_the_configured_request_timeout() -> None:
    from blumkin.compose_state import lease_seconds

    cfg = cast(BlumkinConfig, SimpleNamespace(graph_timeout_seconds=1800))
    assert lease_seconds(cfg, 600) >= 600 + 1800
    assert lease_seconds(cast(BlumkinConfig, SimpleNamespace()), 600) == 600


def test_a_chat_edit_is_bounded_inside_its_claim_and_a_timeout_keeps_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg = _cfg(tmp_path)
    draft_id = _edit_draft(cfg)
    client = _client(monkeypatch)
    monkeypatch.setattr("blumkin.skills.chat._CLAIM_MARGIN_SECONDS", 599)  # a one second budget

    async def hang(*_a: Any, **_k: Any) -> None:
        await asyncio.sleep(30)

    _patch(client).side_effect = hang
    with pytest.raises(TimeoutError):
        asyncio.run(chat_edit(draft_id=draft_id, config=cfg))
    with pytest.raises(ValueError, match="already being applied"):
        asyncio.run(chat_edit(draft_id=draft_id, config=cfg))


def test_a_claim_keeps_its_owners_lease_when_a_contender_asks_for_less(tmp_path: Path) -> None:
    import datetime as dt

    from blumkin.compose_state import claim_draft, record_composed

    cfg = _cfg(tmp_path)
    record_composed(cfg, "lease-1")
    assert claim_draft(cfg, "lease-1", ttl_seconds=4500) is True
    import json

    path = cfg.compose_state_path
    data = json.loads(path.read_text())
    entry = data["entries"]["lease-1"] if "entries" in data else data["lease-1"]
    entry["claimed_at"] = (dt.datetime.now(dt.UTC) - dt.timedelta(seconds=1100)).isoformat()
    path.write_text(json.dumps(data))
    assert claim_draft(cfg, "lease-1", ttl_seconds=1020) is False  # the owner's 4500 still holds


def test_a_spent_lease_stops_the_send_before_the_post_and_frees_the_draft(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg = _cfg(tmp_path)
    draft_id = _send_draft(cfg)
    client = _client(monkeypatch)
    monkeypatch.setattr("blumkin.skills.chat._CLAIM_MARGIN_SECONDS", 10_000)  # nothing left
    with pytest.raises(ValueError, match="ran out while preparing"):
        asyncio.run(chat_send(draft_id=draft_id, config=cfg))
    _post(client).assert_not_awaited()
    monkeypatch.setattr("blumkin.skills.chat._CLAIM_MARGIN_SECONDS", 60)
    assert asyncio.run(chat_send(draft_id=draft_id, config=cfg))["chat_id"] == "chat-1"
