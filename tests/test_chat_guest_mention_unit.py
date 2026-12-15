"""@-mention a guest who is in the chat, through the chat's own member list (issue #985)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest

from blumkin.config import BlumkinConfig, MessagePolicyConfig
from blumkin.skills.chat import chat_draft

_GUEST_ID = "11111111-2222-3333-4444-555555555555"
_GUEST_UPN = "gus_partner.com#EXT#@contoso.onmicrosoft.com"


def _cfg(tmp_path: Path) -> BlumkinConfig:
    return cast(
        BlumkinConfig,
        SimpleNamespace(
            client_id="x",
            compose_state_path=tmp_path / "compose_state.json",
            message_policy=MessagePolicyConfig(),
            preferences=SimpleNamespace(confirm_cooldown_seconds=20),
            wo1162425_scopes=True,
            directory_scopes=True,
        ),
    )


def _member(name: str, *, email: str | None, user_id: str) -> Any:
    return SimpleNamespace(display_name=name, email=email, user_id=user_id)


def _client(members: list[Any]) -> MagicMock:
    client = MagicMock()
    client.me.get = AsyncMock(return_value=SimpleNamespace(id="me-id"))
    api = MagicMock()
    api.members.get = AsyncMock(return_value=SimpleNamespace(value=members, odata_next_link=None))
    client.me.chats.by_chat_id.return_value = api
    return client


def _use(
    monkeypatch: pytest.MonkeyPatch, client: MagicMock, *, directory_finds: bool = False
) -> None:
    monkeypatch.setattr("blumkin.skills.chat.create_graph_client", lambda _cfg: client)
    monkeypatch.setattr("blumkin.mentions.create_graph_client", lambda _cfg: client, raising=False)

    async def people(**kwargs: Any) -> dict[str, Any]:
        raise LookupError("no people match")

    monkeypatch.setattr("blumkin.mentions.people_resolve", AsyncMock(side_effect=people))


def _chat(monkeypatch: pytest.MonkeyPatch, chat_id: str = "19:abc") -> None:
    async def resolve(**kwargs: Any) -> Any:
        return (
            {"chat_type": "group", "id": chat_id, "members": [], "topic": None},
            chat_id,
            False,
            0,
        )

    monkeypatch.setattr("blumkin.skills.chat._resolve_chat_target", AsyncMock(side_effect=resolve))


def test_a_guest_in_the_chat_is_mentioned_by_exact_email(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _use(
        monkeypatch, _client([_member("Gus (Partner)", email="gus@partner.com", user_id=_GUEST_ID)])
    )
    _chat(monkeypatch)
    draft = asyncio.run(
        chat_draft(
            chat_id="19:abc", text="hi @[gus@partner.com]", body_type="text", config=_cfg(tmp_path)
        )
    )
    assert [m["user_id"] for m in draft["draft"]["mentions"]] == [_GUEST_ID]
    assert draft["notifies"]["people"]


def test_a_guest_is_mentioned_by_the_name_the_chat_shows(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _use(monkeypatch, _client([_member("Gus (Partner)", email=None, user_id=_GUEST_ID)]))
    _chat(monkeypatch)
    draft = asyncio.run(
        chat_draft(chat_id="19:abc", text="hi @[Gus (Partner)]", config=_cfg(tmp_path))
    )
    assert [m["user_id"] for m in draft["draft"]["mentions"]] == [_GUEST_ID]


def test_a_near_miss_is_not_mentioned(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _use(
        monkeypatch, _client([_member("Gus (Partner)", email="gus@partner.com", user_id=_GUEST_ID)])
    )
    _chat(monkeypatch)
    with pytest.raises(LookupError):
        asyncio.run(chat_draft(chat_id="19:abc", text="hi @[Gus]", config=_cfg(tmp_path)))


def test_unreadable_members_keep_the_directory_error_and_add_the_reason(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client = _client([])
    client.me.chats.by_chat_id.return_value.members.get = AsyncMock(
        side_effect=RuntimeError("boom")
    )
    _use(monkeypatch, client)
    _chat(monkeypatch)
    with pytest.raises(LookupError, match="no people match.*could not be read"):
        asyncio.run(
            chat_draft(chat_id="19:abc", text="hi @[gus@partner.com]", config=_cfg(tmp_path))
        )


def test_the_members_are_read_once_for_several_mentions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client = _client(
        [
            _member("Gus", email="gus@partner.com", user_id=_GUEST_ID),
            _member("Ann", email="ann@partner.com", user_id="99999999-2222-3333-4444-555555555555"),
        ]
    )
    _use(monkeypatch, client)
    _chat(monkeypatch)
    draft = asyncio.run(
        chat_draft(
            chat_id="19:abc",
            text="@[gus@partner.com] and @[ann@partner.com]",
            config=_cfg(tmp_path),
        )
    )
    assert len(draft["draft"]["mentions"]) == 2
    assert client.me.chats.by_chat_id.return_value.members.get.await_count == 1


def test_a_new_chat_by_user_id_can_mention_that_person(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client = _client([])
    client.users.by_user_id.return_value.get = AsyncMock(
        return_value=SimpleNamespace(
            id=_GUEST_ID,
            user_type="Guest",
            display_name="Gus",
            mail="gus@partner.com",
            user_principal_name=_GUEST_UPN,
        )
    )
    _use(monkeypatch, client)
    monkeypatch.setattr(
        "blumkin.skills.chat.chat_find",
        AsyncMock(return_value={"items": [], "partial": False, "skipped": 0}),
    )
    draft = asyncio.run(
        chat_draft(user_id=_GUEST_ID, text="hi @[gus@partner.com]", config=_cfg(tmp_path))
    )
    assert [m["user_id"] for m in draft["draft"]["mentions"]] == [_GUEST_ID]
    assert draft["draft"]["creates_chat"] is True


def test_a_new_chat_by_with_can_mention_that_person(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    person = {
        "display_name": "Gus",
        "email": "gus@partner.com",
        "role": "guest",
        "user": _GUEST_ID,
    }
    _use(monkeypatch, _client([]))
    monkeypatch.setattr(
        "blumkin.skills.chat._resolve_chat_target", AsyncMock(side_effect=LookupError("none"))
    )
    monkeypatch.setattr("blumkin.skills.chat._person_for_new_chat", AsyncMock(return_value=person))
    draft = asyncio.run(
        chat_draft(with_name="Gus", text="hi @[gus@partner.com]", config=_cfg(tmp_path))
    )
    assert [m["user_id"] for m in draft["draft"]["mentions"]] == [_GUEST_ID]


def test_a_group_can_mention_a_member_it_will_hold(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    people = [
        {"display_name": "Gus", "email": "gus@partner.com", "role": "guest", "user": _GUEST_ID},
        {"display_name": "Ann", "email": "ann@x.com", "role": "owner", "user": "ann@x.com"},
    ]
    _use(monkeypatch, _client([]))
    monkeypatch.setattr("blumkin.skills.chat._people_for_group", AsyncMock(return_value=people))
    draft = asyncio.run(
        chat_draft(with_name=["Gus", "Ann"], text="hi @[gus@partner.com]", config=_cfg(tmp_path))
    )
    assert [m["user_id"] for m in draft["draft"]["mentions"]] == [_GUEST_ID]


def test_a_member_held_by_sign_in_name_is_not_offered_as_a_mention_target(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    people = [
        {"display_name": "Gus", "email": "gus@partner.com", "role": "guest", "user": _GUEST_ID},
        {"display_name": "Ann", "email": "ann@x.com", "role": "owner", "user": "ann@x.com"},
    ]
    _use(monkeypatch, _client([]))
    monkeypatch.setattr("blumkin.skills.chat._people_for_group", AsyncMock(return_value=people))
    with pytest.raises(LookupError):
        asyncio.run(
            chat_draft(with_name=["Gus", "Ann"], text="hi @[ann@x.com]", config=_cfg(tmp_path))
        )


def test_a_body_without_mentions_is_refused_before_any_chat_lookup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    lookup = AsyncMock(side_effect=AssertionError("looked up"))
    monkeypatch.setattr("blumkin.skills.chat._resolve_chat_target", lookup)
    with pytest.raises(ValueError, match="non-empty"):
        asyncio.run(chat_draft(chat_id="19:abc", text="   ", config=_cfg(tmp_path)))
    lookup.assert_not_called()


def test_a_body_with_mentions_is_composed_only_after_the_chat_is_found(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    order: list[str] = []

    async def resolve(**kwargs: Any) -> Any:
        order.append("target")
        return (
            {"chat_type": "group", "id": "19:abc", "members": [], "topic": None},
            "19:abc",
            False,
            0,
        )

    real = __import__(
        "blumkin.skills.chat", fromlist=["_compose_with_mentions"]
    )._compose_with_mentions

    async def compose(*args: Any, **kwargs: Any) -> Any:
        order.append("compose")
        return await real(*args, **kwargs)

    _use(monkeypatch, _client([_member("Gus", email="gus@partner.com", user_id=_GUEST_ID)]))
    monkeypatch.setattr("blumkin.skills.chat._resolve_chat_target", AsyncMock(side_effect=resolve))
    monkeypatch.setattr("blumkin.skills.chat._compose_with_mentions", compose)
    asyncio.run(chat_draft(chat_id="19:abc", text="hi @[gus@partner.com]", config=_cfg(tmp_path)))
    assert order == ["target", "compose"]


def test_an_expired_sign_in_while_reading_the_members_stays_an_auth_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from msgraph.generated.models.o_data_errors.o_data_error import ODataError

    expired = ODataError()
    expired.response_status_code = 401
    client = _client([])
    client.me.chats.by_chat_id.return_value.members.get = AsyncMock(side_effect=expired)
    _use(monkeypatch, client)
    _chat(monkeypatch)
    with pytest.raises(ODataError):
        asyncio.run(
            chat_draft(chat_id="19:abc", text="hi @[gus@partner.com]", config=_cfg(tmp_path))
        )


def test_a_guest_with_no_mail_is_mentioned_by_the_address_their_sign_in_name_stands_for(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client = _client([])
    client.users.by_user_id.return_value.get = AsyncMock(
        return_value=SimpleNamespace(
            id=_GUEST_ID,
            user_type="Guest",
            display_name="Gus",
            mail=None,
            user_principal_name=_GUEST_UPN,
        )
    )
    _use(monkeypatch, client)
    monkeypatch.setattr(
        "blumkin.skills.chat.chat_find",
        AsyncMock(return_value={"items": [], "partial": False, "skipped": 0}),
    )
    draft = asyncio.run(
        chat_draft(user_id=_GUEST_ID, text="hi @[gus@partner.com]", config=_cfg(tmp_path))
    )
    assert [m["user_id"] for m in draft["draft"]["mentions"]] == [_GUEST_ID]


def test_two_people_with_one_name_stay_ambiguous_even_when_one_is_held_by_sign_in_name(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    people = [
        {"display_name": "Gus", "email": "gus@a.com", "role": "guest", "user": _GUEST_ID},
        {"display_name": "Gus", "email": "gus@b.com", "role": "owner", "user": "gus@b.com"},
    ]
    _use(monkeypatch, _client([]))
    monkeypatch.setattr("blumkin.skills.chat._people_for_group", AsyncMock(return_value=people))
    with pytest.raises(ValueError, match="matches 2 members"):
        asyncio.run(chat_draft(with_name=["Gus", "Gus2"], text="hi @[Gus]", config=_cfg(tmp_path)))


def test_an_outside_contact_is_the_guest_whose_sign_in_name_stands_for_its_address(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _use(
        monkeypatch,
        _client([_member("Gus", email=_GUEST_UPN, user_id=_GUEST_ID)]),
    )
    _chat(monkeypatch)
    contact = {"display_name": "Gus", "email": "gus@partner.com"}
    monkeypatch.setattr(
        "blumkin.mentions.people_resolve",
        AsyncMock(
            return_value={"ambiguous": False, "matches": [contact], "person": contact, "query": {}}
        ),
    )
    draft = asyncio.run(
        chat_draft(chat_id="19:abc", text="hi @[gus@partner.com]", config=_cfg(tmp_path))
    )
    assert [m["user_id"] for m in draft["draft"]["mentions"]] == [_GUEST_ID]


def test_an_outside_contact_is_not_a_guest_of_another_address(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _use(monkeypatch, _client([_member("Gus", email=_GUEST_UPN, user_id=_GUEST_ID)]))
    _chat(monkeypatch)
    contact = {"display_name": "Gus", "email": "gus@elsewhere.com"}
    monkeypatch.setattr(
        "blumkin.mentions.people_resolve",
        AsyncMock(
            return_value={"ambiguous": False, "matches": [contact], "person": contact, "query": {}}
        ),
    )
    with pytest.raises(ValueError, match="not a directory account"):
        asyncio.run(chat_draft(chat_id="19:abc", text="hi @[Gus]", config=_cfg(tmp_path)))
