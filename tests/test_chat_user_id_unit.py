"""``chat draft --user-id``: start a chat with a person by directory object id (issue #985)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from msgraph.generated.models.chat_type import ChatType

from blumkin.config import BlumkinConfig, MessagePolicyConfig
from blumkin.skills.chat import chat_draft, chat_send

_OID = "11111111-2222-3333-4444-555555555555"


def _cfg(tmp_path: Path, *, directory: bool = True) -> BlumkinConfig:
    return cast(
        BlumkinConfig,
        SimpleNamespace(
            client_id="x",
            compose_state_path=tmp_path / "compose_state.json",
            message_policy=MessagePolicyConfig(),
            preferences=SimpleNamespace(confirm_cooldown_seconds=20),
            wo1162425_scopes=True,
            directory_scopes=directory,
        ),
    )


def _client(user: Any) -> MagicMock:
    client = MagicMock()
    client.me.get = AsyncMock(return_value=SimpleNamespace(id="me-id", user_principal_name="me@x"))
    client.chats.post = AsyncMock(return_value=SimpleNamespace(id="new-chat"))
    client.users.by_user_id.return_value.get = AsyncMock(return_value=user)
    client.me.chats.by_chat_id.return_value.messages.post = AsyncMock(
        return_value=SimpleNamespace(
            id="m1",
            body=SimpleNamespace(content="hi", content_type="text"),
            created_date_time="2026-12-02T12:00:00Z",
            from_=None,
        )
    )
    return client


def _use(monkeypatch: pytest.MonkeyPatch, client: MagicMock) -> None:
    monkeypatch.setattr("blumkin.skills.chat.create_graph_client", lambda _cfg: client)
    monkeypatch.setattr(
        "blumkin.skills.chat.chat_find",
        AsyncMock(return_value={"items": [], "partial": False, "skipped": 0}),
    )


def _guest() -> SimpleNamespace:
    return SimpleNamespace(id=_OID, user_type="Guest", display_name="Gus", mail="gus@partner.com")


def test_a_guest_by_object_id_is_drafted_and_bound_with_the_guest_role(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client = _client(_guest())
    _use(monkeypatch, client)
    cfg = _cfg(tmp_path)
    draft = asyncio.run(chat_draft(user_id=_OID, text="hi", config=cfg))
    assert draft["draft"]["creates_chat"] is True
    assert draft["chat"]["members"] == ["Gus"]
    assert draft["draft"]["new_chat"]["role"] == "guest"
    asyncio.run(chat_send(draft_id=draft["draft"]["id"], config=cfg))
    created = cast(Any, client.chats.post.await_args).args[0]
    assert created.chat_type == ChatType.OneOnOne
    assert [m.roles for m in created.members] == [["owner"], ["guest"]]
    assert created.members[1].additional_data["user@odata.bind"].endswith(f"('{_OID}')")


def test_a_member_by_object_id_is_an_owner(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    member = SimpleNamespace(id=_OID, user_type="Member", display_name="Sam", mail="s@x.com")
    _use(monkeypatch, _client(member))
    draft = asyncio.run(chat_draft(user_id=_OID, text="hi", config=_cfg(tmp_path)))
    assert draft["draft"]["new_chat"]["role"] == "owner"


def test_an_unknown_object_id_is_refused(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _use(monkeypatch, _client(None))
    with pytest.raises(LookupError, match="no directory user"):
        asyncio.run(chat_draft(user_id=_OID, text="hi", config=_cfg(tmp_path)))


def test_a_malformed_object_id_is_refused_before_any_lookup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client = _client(_guest())
    _use(monkeypatch, client)
    with pytest.raises(ValueError, match="object id"):
        asyncio.run(chat_draft(user_id="gus@partner.com", text="hi", config=_cfg(tmp_path)))
    client.users.by_user_id.assert_not_called()


def test_without_the_directory_toggle_it_says_how_to_fix_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _use(monkeypatch, _client(_guest()))
    with pytest.raises(ValueError, match="directory_scopes"):
        asyncio.run(chat_draft(user_id=_OID, text="hi", config=_cfg(tmp_path, directory=False)))


@pytest.mark.parametrize(
    "extra",
    [{"with_name": "Gus"}, {"chat_id": "19:abc"}, {"with_name": ["A", "B"]}],
)
def test_user_id_is_exclusive_with_the_other_targets(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, extra: dict[str, Any]
) -> None:
    _use(monkeypatch, _client(_guest()))
    with pytest.raises(ValueError, match="--user-id"):
        asyncio.run(chat_draft(user_id=_OID, text="hi", config=_cfg(tmp_path), **extra))


def test_an_existing_one_on_one_chat_with_that_person_is_reused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _use(monkeypatch, _client(_guest()))
    found = AsyncMock(
        return_value={
            "items": [{"id": "19:old", "chat_type": "oneOnOne", "members": ["Gus"]}],
            "partial": False,
            "skipped": 0,
        }
    )
    monkeypatch.setattr("blumkin.skills.chat.chat_find", found)
    draft = asyncio.run(chat_draft(user_id=_OID, text="hi", config=_cfg(tmp_path)))
    assert draft["draft"]["chat_id"] == "19:old"
    assert "creates_chat" not in draft["draft"]
