"""Starting a one-on-one chat with someone you have never chatted with (issue #846)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from msgraph.generated.models.chat_type import ChatType

from blumkin.config import BlumkinConfig, MessagePolicyConfig
from blumkin.skills.chat import chat_draft, chat_send, format_draft_human, format_send_human

_PERSON = {
    "display_name": "Sam Rivera",
    "email": "sam.rivera@example.com",
    "user_principal_name": "sam.rivera@example.com",
}


def _cfg(tmp_path: Path, *, scopes: bool = True) -> BlumkinConfig:
    return cast(
        BlumkinConfig,
        SimpleNamespace(
            client_id="x",
            compose_state_path=tmp_path / "compose_state.json",
            message_policy=MessagePolicyConfig(),
            preferences=SimpleNamespace(confirm_cooldown_seconds=20),
            wo1162425_scopes=scopes,
        ),
    )


def _no_chat(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_find(*, with_name: str, config=None) -> dict[str, Any]:
        return {"items": [], "partial": False, "query": with_name, "skipped": 0}

    monkeypatch.setattr("blumkin.skills.chat.chat_find", fake_find)


def _people(monkeypatch: pytest.MonkeyPatch, matches: list[dict[str, Any]] | None) -> AsyncMock:
    async def fake(**kwargs: Any) -> dict[str, Any]:
        if not matches:
            raise LookupError("no people match")
        one = len(matches) == 1
        return {
            "ambiguous": not one,
            "matches": matches,
            "person": matches[0] if one else None,
            "query": kwargs,
        }

    mock = AsyncMock(side_effect=fake)
    monkeypatch.setattr("blumkin.skills.chat.people_resolve", mock)
    return mock


def _forbid_graph(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    forbidden = MagicMock(side_effect=AssertionError("chat draft must not call Graph"))
    monkeypatch.setattr("blumkin.skills.chat.create_graph_client", forbidden)
    return forbidden


def test_draft_to_a_person_with_no_chat_says_a_chat_will_be_created(
    monkeypatch, tmp_path: Path
) -> None:
    _no_chat(monkeypatch)
    _people(monkeypatch, [_PERSON])
    forbidden = _forbid_graph(monkeypatch)
    payload = asyncio.run(chat_draft(with_name="Sam Rivera", text="hello", config=_cfg(tmp_path)))
    assert payload["draft"]["creates_chat"] is True
    assert payload["draft"]["chat_id"] is None
    assert payload["draft"]["new_chat"]["email"] == "sam.rivera@example.com"
    forbidden.assert_not_called()  # nothing is created or sent by `chat draft`
    text = "\n".join(format_draft_human(payload))
    assert "no existing chat: will create one with Sam Rivera <sam.rivera@example.com>" in text


def test_a_person_given_by_email_is_resolved_by_email(monkeypatch, tmp_path: Path) -> None:
    _no_chat(monkeypatch)
    people = _people(monkeypatch, [_PERSON])
    asyncio.run(chat_draft(with_name="sam.rivera@example.com", text="hi", config=_cfg(tmp_path)))
    assert cast(Any, people.await_args).kwargs["email"] == "sam.rivera@example.com"
    assert cast(Any, people.await_args).kwargs["name"] is None


def test_send_creates_the_chat_then_posts_the_message(monkeypatch, tmp_path: Path) -> None:
    _no_chat(monkeypatch)
    _people(monkeypatch, [_PERSON])
    cfg = _cfg(tmp_path)
    draft = asyncio.run(chat_draft(with_name="Sam Rivera", text="hello", config=cfg))

    client = MagicMock()
    client.me.get = AsyncMock(return_value=SimpleNamespace(id="me-id"))
    client.chats.post = AsyncMock(return_value=SimpleNamespace(id="new-chat-id"))
    client.me.chats.by_chat_id.return_value.messages.post = AsyncMock(
        return_value=SimpleNamespace(
            id="msg-1",
            body=SimpleNamespace(content="hello", content_type="text"),
            created_date_time="2026-12-02T12:00:00Z",
            from_=None,
        )
    )
    monkeypatch.setattr("blumkin.skills.chat.create_graph_client", lambda _cfg: client)

    payload = asyncio.run(chat_send(draft_id=draft["draft"]["id"], config=cfg))

    assert payload["chat_id"] == "new-chat-id"
    assert payload["created_chat"] is True
    created = cast(Any, client.chats.post.await_args).args[0]
    assert created.chat_type == ChatType.OneOnOne
    binds = [m.additional_data["user@odata.bind"] for m in created.members]
    assert binds == [
        "https://graph.microsoft.com/v1.0/users('me-id')",
        "https://graph.microsoft.com/v1.0/users('sam.rivera@example.com')",
    ]
    assert all(m.roles == ["owner"] for m in created.members)
    client.me.chats.by_chat_id.assert_called_once_with("new-chat-id")
    assert "started the one-on-one chat (Teams reuses one that already exists)" in "\n".join(
        format_send_human(payload)
    )


def test_an_ambiguous_person_fails_closed_and_lists_the_candidates(
    monkeypatch, tmp_path: Path
) -> None:
    _no_chat(monkeypatch)
    other = {**_PERSON, "display_name": "Sam Ross", "email": "sam.ross@example.com"}
    _people(monkeypatch, [_PERSON, other])
    forbidden = _forbid_graph(monkeypatch)
    with pytest.raises(ValueError, match=r"2 people match.*sam\.ross@example\.com"):
        asyncio.run(chat_draft(with_name="Sam", text="hi", config=_cfg(tmp_path)))
    forbidden.assert_not_called()
    assert not (tmp_path / "compose_state.json").exists()  # no draft was recorded


def test_an_unknown_person_keeps_the_no_chat_error(monkeypatch, tmp_path: Path) -> None:
    _no_chat(monkeypatch)
    _people(monkeypatch, None)
    with pytest.raises(LookupError, match="no chat matched 'Nobody'"):
        asyncio.run(chat_draft(with_name="Nobody", text="hi", config=_cfg(tmp_path)))


def test_without_the_add_on_scopes_there_is_no_people_lookup(monkeypatch, tmp_path: Path) -> None:
    _no_chat(monkeypatch)
    people = _people(monkeypatch, [_PERSON])
    with pytest.raises(LookupError, match="no chat matched"):
        asyncio.run(chat_draft(with_name="Sam", text="hi", config=_cfg(tmp_path, scopes=False)))
    people.assert_not_awaited()


def test_a_person_without_an_address_cannot_start_a_chat(monkeypatch, tmp_path: Path) -> None:
    _no_chat(monkeypatch)
    _people(monkeypatch, [{"display_name": "Sam Rivera", "email": None}])
    with pytest.raises(LookupError, match="no chat matched"):
        asyncio.run(chat_draft(with_name="Sam", text="hi", config=_cfg(tmp_path)))


def test_an_existing_chat_is_still_used_and_no_people_lookup_happens(
    monkeypatch, tmp_path: Path
) -> None:
    async def fake_find(*, with_name: str, config=None) -> dict[str, Any]:
        item = {"chat_type": "oneOnOne", "id": "chat-1", "members": ["Sam Rivera"], "topic": None}
        return {"items": [item], "partial": False, "query": with_name, "skipped": 0}

    monkeypatch.setattr("blumkin.skills.chat.chat_find", fake_find)
    people = _people(monkeypatch, [_PERSON])
    payload = asyncio.run(chat_draft(with_name="Sam", text="hi", config=_cfg(tmp_path)))
    assert payload["draft"]["chat_id"] == "chat-1"
    assert "creates_chat" not in payload["draft"]
    people.assert_not_awaited()


def test_an_email_only_hit_cannot_start_a_chat(monkeypatch, tmp_path: Path) -> None:
    _no_chat(monkeypatch)
    _people(monkeypatch, [{"display_name": "Sam Rivera", "email": "sam@example.com"}])
    with pytest.raises(LookupError, match="no chat matched"):
        asyncio.run(chat_draft(with_name="Sam", text="hi", config=_cfg(tmp_path)))


def test_a_refused_people_lookup_reports_the_original_error_and_cause(
    monkeypatch, tmp_path: Path
) -> None:
    from msgraph.generated.models.o_data_errors.main_error import MainError
    from msgraph.generated.models.o_data_errors.o_data_error import ODataError

    _no_chat(monkeypatch)
    refused = ODataError(error=MainError(message="Insufficient privileges"))
    monkeypatch.setattr("blumkin.skills.chat.people_resolve", AsyncMock(side_effect=refused))
    with pytest.raises(LookupError, match=r"no chat matched.*Insufficient privileges"):
        asyncio.run(chat_draft(with_name="Sam", text="hi", config=_cfg(tmp_path)))


def test_an_apostrophe_in_the_address_is_doubled_in_the_bind(monkeypatch, tmp_path: Path) -> None:
    _no_chat(monkeypatch)
    person = {**_PERSON, "user_principal_name": "pat.o'brien@example.com"}
    _people(monkeypatch, [person])
    cfg = _cfg(tmp_path)
    draft = asyncio.run(chat_draft(with_name="Pat", text="hello", config=cfg))
    client = MagicMock()
    client.me.get = AsyncMock(return_value=SimpleNamespace(id="me-id"))
    client.chats.post = AsyncMock(return_value=SimpleNamespace(id="c1"))
    client.me.chats.by_chat_id.return_value.messages.post = AsyncMock(
        return_value=SimpleNamespace(
            id="m",
            body=SimpleNamespace(content="hello", content_type="text"),
            created_date_time=None,
            from_=None,
        )
    )
    monkeypatch.setattr("blumkin.skills.chat.create_graph_client", lambda _cfg: client)
    asyncio.run(chat_send(draft_id=draft["draft"]["id"], config=cfg))
    created = cast(Any, client.chats.post.await_args).args[0]
    assert (
        created.members[1]
        .additional_data["user@odata.bind"]
        .endswith("users('pat.o''brien@example.com')")
    )


@pytest.mark.parametrize("posted", [None, SimpleNamespace(id=None)])
def test_a_chat_create_with_no_id_stops_before_posting(
    monkeypatch, tmp_path: Path, posted: Any
) -> None:
    _no_chat(monkeypatch)
    _people(monkeypatch, [_PERSON])
    cfg = _cfg(tmp_path)
    draft = asyncio.run(chat_draft(with_name="Sam", text="hello", config=cfg))
    client = MagicMock()
    client.me.get = AsyncMock(return_value=SimpleNamespace(id="me-id"))
    client.chats.post = AsyncMock(return_value=posted)
    monkeypatch.setattr("blumkin.skills.chat.create_graph_client", lambda _cfg: client)
    with pytest.raises(RuntimeError, match="no chat from create"):
        asyncio.run(chat_send(draft_id=draft["draft"]["id"], config=cfg))
    client.me.chats.by_chat_id.assert_not_called()


def test_no_signed_in_user_stops_before_creating_a_chat(monkeypatch, tmp_path: Path) -> None:
    _no_chat(monkeypatch)
    _people(monkeypatch, [_PERSON])
    cfg = _cfg(tmp_path)
    draft = asyncio.run(chat_draft(with_name="Sam", text="hello", config=cfg))
    client = MagicMock()
    client.me.get = AsyncMock(return_value=None)
    client.chats.post = AsyncMock()
    monkeypatch.setattr("blumkin.skills.chat.create_graph_client", lambda _cfg: client)
    with pytest.raises(RuntimeError, match="signed-in user"):
        asyncio.run(chat_send(draft_id=draft["draft"]["id"], config=cfg))
    client.chats.post.assert_not_awaited()


def test_an_expired_session_in_the_people_lookup_stays_an_auth_error(
    monkeypatch, tmp_path: Path
) -> None:
    from msgraph.generated.models.o_data_errors.o_data_error import ODataError

    _no_chat(monkeypatch)
    expired = ODataError(response_status_code=401)
    monkeypatch.setattr("blumkin.skills.chat.people_resolve", AsyncMock(side_effect=expired))
    with pytest.raises(ODataError):
        asyncio.run(chat_draft(with_name="Sam", text="hi", config=_cfg(tmp_path)))


def test_a_guest_account_cannot_start_a_chat(monkeypatch, tmp_path: Path) -> None:
    _no_chat(monkeypatch)
    guest = {**_PERSON, "user_principal_name": "sam_example.com#EXT#@tenant.onmicrosoft.com"}
    _people(monkeypatch, [guest])
    with pytest.raises(LookupError, match="guest account"):
        asyncio.run(chat_draft(with_name="Sam", text="hi", config=_cfg(tmp_path)))
    assert not (tmp_path / "compose_state.json").exists()
