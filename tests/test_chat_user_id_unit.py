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
    [{"with_name": "Gus"}, {"chat_id": "19:abc"}, {"with_name": ["A", "B"]}, {"topic": "T"}],
)
def test_user_id_is_exclusive_with_the_other_targets(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, extra: dict[str, Any]
) -> None:
    _use(monkeypatch, _client(_guest()))
    with pytest.raises(ValueError, match="--user-id"):
        asyncio.run(chat_draft(user_id=_OID, text="hi", config=_cfg(tmp_path), **extra))


def test_an_id_never_reuses_a_chat_found_by_name(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _use(monkeypatch, _client(_guest()))
    found = AsyncMock()
    monkeypatch.setattr("blumkin.skills.chat.chat_find", found)
    draft = asyncio.run(chat_draft(user_id=_OID, text="hi", config=_cfg(tmp_path)))
    assert draft["draft"]["creates_chat"] is True
    found.assert_not_called()


def test_a_hidden_user_type_falls_back_to_the_ext_upn(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    hidden = SimpleNamespace(
        id=_OID,
        user_type=None,
        display_name="Gus",
        mail=None,
        user_principal_name="gus_partner.com#EXT#@contoso.onmicrosoft.com",
    )
    _use(monkeypatch, _client(hidden))
    draft = asyncio.run(chat_draft(user_id=_OID, text="hi", config=_cfg(tmp_path)))
    assert draft["draft"]["new_chat"]["role"] == "guest"
    assert any("guessed" in w for w in draft["warnings"])


def test_a_known_user_type_is_not_flagged_as_a_guess(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _use(monkeypatch, _client(_guest()))
    draft = asyncio.run(chat_draft(user_id=_OID, text="hi", config=_cfg(tmp_path)))
    assert not any("guessed" in w for w in draft["warnings"])


def test_a_refused_directory_read_names_the_scope(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from msgraph.generated.models.o_data_errors.o_data_error import ODataError

    client = _client(None)
    err = ODataError()
    err.response_status_code = 403
    client.users.by_user_id.return_value.get = AsyncMock(side_effect=err)
    _use(monkeypatch, client)
    with pytest.raises(LookupError, match="User.ReadBasic.All"):
        asyncio.run(chat_draft(user_id=_OID, text="hi", config=_cfg(tmp_path)))


def test_run_skill_hands_the_user_id_to_the_provider(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from blumkin.providers.kind import ProviderKind
    from blumkin.skills.dispatch import run_skill

    seen: dict[str, Any] = {}

    async def fake_draft(**kwargs: Any) -> dict[str, Any]:
        seen.update(kwargs)
        return {"draft": {}}

    monkeypatch.setattr("blumkin.providers.microsoft.chat_draft", fake_draft)
    cfg = cast(Any, _cfg(tmp_path))
    cfg.provider = ProviderKind.MICROSOFT
    cfg.account_type = "organizational"
    cfg.channel_scopes = cfg.channel_write_scopes = cfg.channel_edit_scopes = False
    cfg.docs_scopes = False
    asyncio.run(run_skill("chat.draft", {"user_id": _OID, "text": "hi"}, config=cfg))
    assert seen["user_id"] == _OID


def test_a_malformed_id_is_refused_before_a_mention_is_looked_up(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _use(monkeypatch, _client(_guest()))
    people = AsyncMock()
    monkeypatch.setattr("blumkin.skills.chat.people_resolve", people)
    with pytest.raises(ValueError, match="object id"):
        asyncio.run(chat_draft(user_id="nope", text="hi @[Sam]", config=_cfg(tmp_path)))
    people.assert_not_called()


def test_a_404_is_no_such_user_and_a_userless_select_retry_is_made(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from msgraph.generated.models.o_data_errors.o_data_error import ODataError

    refused = ODataError()
    refused.response_status_code = 400
    client = _client(None)
    client.users.by_user_id.return_value.get = AsyncMock(
        side_effect=[refused, SimpleNamespace(id=_OID, display_name="Gus", mail=None)]
    )
    _use(monkeypatch, client)
    draft = asyncio.run(chat_draft(user_id=_OID, text="hi", config=_cfg(tmp_path)))
    assert draft["draft"]["new_chat"]["user"] == _OID
    missing = ODataError()
    missing.response_status_code = 404
    client.users.by_user_id.return_value.get = AsyncMock(side_effect=missing)
    with pytest.raises(LookupError, match="no directory user"):
        asyncio.run(chat_draft(user_id=_OID, text="hi", config=_cfg(tmp_path)))


def test_no_target_at_all_names_all_three_options(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _use(monkeypatch, _client(_guest()))
    with pytest.raises(ValueError, match="--user-id"):
        asyncio.run(chat_draft(user_id="  ", text="hi", config=_cfg(tmp_path)))


def test_a_google_profile_refuses_user_id(tmp_path: Path) -> None:
    from blumkin.providers.google_provider import GoogleWorkspaceProvider

    provider = GoogleWorkspaceProvider(_cfg(tmp_path))
    with pytest.raises(ValueError, match="Microsoft Teams only"):
        asyncio.run(provider.chat_draft(text="hi", user_id=_OID))
