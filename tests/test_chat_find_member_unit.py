"""`chat find` matches a member's email or object id exactly; `--user-id` reuses a 1:1 (#985)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest

from blumkin.config import BlumkinConfig, MessagePolicyConfig
from blumkin.skills.chat import chat_draft, chat_find

_OID = "11111111-2222-3333-4444-555555555555"
_OTHER = "99999999-2222-3333-4444-555555555555"


def _member(name: str, *, email: str | None = None, user_id: str | None = None) -> Any:
    return SimpleNamespace(display_name=name, email=email, user_id=user_id)


def _client(chats: dict[str, tuple[str, list[Any]]]) -> MagicMock:
    client = MagicMock()
    listing = SimpleNamespace(
        value=[
            SimpleNamespace(id=cid, chat_type=kind, topic=None) for cid, (kind, _) in chats.items()
        ],
        odata_next_link=None,
    )
    client.me.chats.get = AsyncMock(return_value=listing)

    def by_chat_id(cid: str) -> MagicMock:
        api = MagicMock()
        api.members.get = AsyncMock(
            return_value=SimpleNamespace(value=chats[cid][1], odata_next_link=None)
        )
        return api

    client.me.chats.by_chat_id.side_effect = by_chat_id
    client.me.get = AsyncMock(return_value=SimpleNamespace(id="me-id"))
    return client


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


def _use(monkeypatch: pytest.MonkeyPatch, client: MagicMock) -> None:
    monkeypatch.setattr("blumkin.skills.chat.create_graph_client", lambda _cfg: client)


def test_a_member_is_found_by_email(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    chats = {"c1": ("oneOnOne", [_member("Gus (Partner)", email="gus@partner.com")])}
    _use(monkeypatch, _client(chats))
    found = asyncio.run(chat_find(with_name="GUS@partner.com", config=_cfg(tmp_path)))
    assert [item["id"] for item in found["items"]] == ["c1"]


def test_a_member_is_found_by_object_id(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    chats = {
        "c1": ("oneOnOne", [_member("Someone", user_id=_OID)]),
        "c2": ("oneOnOne", [_member("Else", user_id=_OTHER)]),
    }
    _use(monkeypatch, _client(chats))
    found = asyncio.run(chat_find(with_name=_OID, config=_cfg(tmp_path)))
    assert [item["id"] for item in found["items"]] == ["c1"]


def test_an_email_is_not_matched_as_a_fragment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    chats = {"c1": ("oneOnOne", [_member("Gus", email="gus@partner.com")])}
    _use(monkeypatch, _client(chats))
    assert asyncio.run(chat_find(with_name="partner.com", config=_cfg(tmp_path)))["items"] == []


def test_user_id_reuses_the_one_on_one_chat_with_that_person(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    chats = {
        "group": ("group", [_member("Gus", user_id=_OID), _member("Ann", user_id=_OTHER)]),
        "dm": ("oneOnOne", [_member("Gus", user_id=_OID)]),
    }
    client = _client(chats)
    _use(monkeypatch, client)
    draft = asyncio.run(chat_draft(user_id=_OID, text="hi", config=_cfg(tmp_path)))
    assert draft["draft"]["chat_id"] == "dm"
    assert "creates_chat" not in draft["draft"]
    client.users.by_user_id.assert_not_called()


def test_user_id_never_reuses_a_group_chat(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    chats = {"group": ("group", [_member("Gus", user_id=_OID), _member("Ann", user_id=_OTHER)])}
    client = _client(chats)
    client.users.by_user_id.return_value.get = AsyncMock(
        return_value=SimpleNamespace(
            id=_OID, user_type="Guest", display_name="Gus", mail=None, user_principal_name=None
        )
    )
    _use(monkeypatch, client)
    draft = asyncio.run(chat_draft(user_id=_OID, text="hi", config=_cfg(tmp_path)))
    assert draft["draft"]["creates_chat"] is True


def test_user_id_refuses_your_own_account(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    client = _client({})
    client.me.get = AsyncMock(return_value=SimpleNamespace(id=_OID))
    _use(monkeypatch, client)
    with pytest.raises(ValueError, match="your own account"):
        asyncio.run(chat_draft(user_id=_OID, text="hi", config=_cfg(tmp_path)))


def test_two_one_on_one_chats_for_an_id_are_refused_with_their_ids(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    chats = {
        "dm1": ("oneOnOne", [_member("Gus", user_id=_OID)]),
        "dm2": ("oneOnOne", [_member("Gus", user_id=_OID)]),
    }
    _use(monkeypatch, _client(chats))
    with pytest.raises(ValueError, match="dm1") as err:
        asyncio.run(chat_draft(user_id=_OID, text="hi", config=_cfg(tmp_path)))
    assert "dm2" in str(err.value)


def test_an_unreadable_chat_does_not_block_the_draft_but_adds_a_warning(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client = _client({"dm": ("oneOnOne", [_member("Other", user_id=_OTHER)])})

    def refuse(cid: str) -> MagicMock:
        api = MagicMock()
        api.members.get = AsyncMock(side_effect=RuntimeError("boom"))
        return api

    client.me.chats.by_chat_id.side_effect = refuse
    client.users.by_user_id.return_value.get = AsyncMock(
        return_value=SimpleNamespace(
            id=_OID, user_type="Guest", display_name="Gus", mail=None, user_principal_name=None
        )
    )
    _use(monkeypatch, client)
    draft = asyncio.run(chat_draft(user_id=_OID, text="hi", config=_cfg(tmp_path)))
    assert draft["draft"]["creates_chat"] is True
    assert any("could not be read" in w for w in draft["warnings"])


def test_a_display_name_that_contains_the_id_is_not_the_person(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    chats = {"dm": ("oneOnOne", [_member(f"Mallory {_OID}", user_id=_OTHER)])}
    client = _client(chats)
    client.users.by_user_id.return_value.get = AsyncMock(
        return_value=SimpleNamespace(
            id=_OID, user_type="Guest", display_name="Gus", mail=None, user_principal_name=None
        )
    )
    _use(monkeypatch, client)
    draft = asyncio.run(chat_draft(user_id=_OID, text="hi", config=_cfg(tmp_path)))
    assert draft["draft"]["creates_chat"] is True
    assert draft["draft"]["chat_id"] is None
