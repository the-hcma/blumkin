"""Starting a chat with a guest account (issue #862)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from msgraph.generated.models.chat_type import ChatType
from msgraph.generated.models.o_data_errors.o_data_error import ODataError

from blumkin.config import BlumkinConfig, MessagePolicyConfig
from blumkin.skills.chat import chat_draft, chat_send

_GUEST_UPN = "gus_partner.com#EXT#@contoso.onmicrosoft.com"
_GUEST = {
    "display_name": "Gus",
    "email": "gus@partner.com",
    "user_principal_name": _GUEST_UPN,
}
_SAM = {
    "display_name": "Sam Rivera",
    "email": "sam.rivera@example.com",
    "user_principal_name": "sam.rivera@example.com",
}
_DANA = {
    "display_name": "Dana Cole",
    "email": "dana.cole@example.com",
    "user_principal_name": "dana.cole@example.com",
}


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


def _people(monkeypatch: pytest.MonkeyPatch, table: dict[str, dict[str, Any]]) -> None:
    async def fake(**kwargs: Any) -> dict[str, Any]:
        person = table[str(kwargs.get("name") or kwargs.get("email"))]
        return {"ambiguous": False, "matches": [person], "person": person, "query": kwargs}

    monkeypatch.setattr("blumkin.skills.chat.people_resolve", AsyncMock(side_effect=fake))


def _no_chat(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "blumkin.skills.chat._resolve_chat_target",
        AsyncMock(side_effect=LookupError("no chat with that person")),
    )


def _client(*, lookup: Any) -> MagicMock:
    client = MagicMock()
    client.me.get = AsyncMock(return_value=SimpleNamespace(id="me-id", user_principal_name="me@x"))
    client.chats.post = AsyncMock(return_value=SimpleNamespace(id="new-chat"))
    client.users.by_user_id.return_value.get = lookup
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


def test_a_guest_one_on_one_binds_the_object_id_with_the_guest_role(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _no_chat(monkeypatch)
    _people(monkeypatch, {"Gus": _GUEST})
    client = _client(lookup=AsyncMock(return_value=SimpleNamespace(id="gus-oid")))
    _use(monkeypatch, client)
    cfg = _cfg(tmp_path)
    draft = asyncio.run(chat_draft(with_name="Gus", text="hi", config=cfg))
    asyncio.run(chat_send(draft_id=draft["draft"]["id"], config=cfg))
    created = cast(Any, client.chats.post.await_args).args[0]
    assert created.chat_type == ChatType.OneOnOne
    binds = [m.additional_data["user@odata.bind"] for m in created.members]
    assert binds == [
        "https://graph.microsoft.com/v1.0/users('me-id')",
        "https://graph.microsoft.com/v1.0/users('gus-oid')",
    ]
    assert [m.roles for m in created.members] == [["owner"], ["guest"]]
    assert "#" not in "".join(binds)


def test_a_member_keeps_the_owner_role_and_binds_by_object_id(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _no_chat(monkeypatch)
    _people(monkeypatch, {"Sam Rivera": _SAM})
    client = _client(
        lookup=AsyncMock(return_value=SimpleNamespace(id="sam-oid", user_type="Member"))
    )
    _use(monkeypatch, client)
    cfg = _cfg(tmp_path)
    draft = asyncio.run(chat_draft(with_name="Sam Rivera", text="hi", config=cfg))
    asyncio.run(chat_send(draft_id=draft["draft"]["id"], config=cfg))
    created = cast(Any, client.chats.post.await_args).args[0]
    assert [m.roles for m in created.members] == [["owner"], ["owner"]]
    assert created.members[1].additional_data["user@odata.bind"].endswith("('sam-oid')")


def test_a_converted_member_with_an_ext_upn_is_an_owner_not_a_guest(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _no_chat(monkeypatch)
    _people(monkeypatch, {"Gus": _GUEST})
    client = _client(
        lookup=AsyncMock(return_value=SimpleNamespace(id="gus-oid", user_type="Member"))
    )
    _use(monkeypatch, client)
    cfg = _cfg(tmp_path)
    draft = asyncio.run(chat_draft(with_name="Gus", text="hi", config=cfg))
    asyncio.run(chat_send(draft_id=draft["draft"]["id"], config=cfg))
    created = cast(Any, client.chats.post.await_args).args[0]
    assert [m.roles for m in created.members] == [["owner"], ["owner"]]
    assert created.members[1].additional_data["user@odata.bind"].endswith("('gus-oid')")


def test_a_guest_with_a_custom_upn_is_found_by_user_type(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _no_chat(monkeypatch)
    _people(monkeypatch, {"Gus": {**_GUEST, "user_principal_name": "gus@contoso.com"}})
    client = _client(
        lookup=AsyncMock(return_value=SimpleNamespace(id="gus-oid", user_type="Guest"))
    )
    _use(monkeypatch, client)
    cfg = _cfg(tmp_path)
    draft = asyncio.run(chat_draft(with_name="Gus", text="hi", config=cfg))
    asyncio.run(chat_send(draft_id=draft["draft"]["id"], config=cfg))
    created = cast(Any, client.chats.post.await_args).args[0]
    assert [m.roles for m in created.members] == [["owner"], ["guest"]]
    assert created.members[1].additional_data["user@odata.bind"].endswith("('gus-oid')")


def test_a_refused_user_type_select_retries_with_the_id_alone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _no_chat(monkeypatch)
    _people(monkeypatch, {"Gus": _GUEST})
    lookup = AsyncMock(side_effect=[ODataError(response_status_code=403), SimpleNamespace(id="g1")])
    _use(monkeypatch, _client(lookup=lookup))
    draft = asyncio.run(chat_draft(with_name="Gus", text="hi", config=_cfg(tmp_path)))
    assert draft["draft"]["id"]
    selects = [
        c.kwargs["request_configuration"].query_parameters.select for c in lookup.await_args_list
    ]
    assert selects == [["id", "userType"], ["id"]]


def test_a_members_lookup_failure_does_not_block_the_draft(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _no_chat(monkeypatch)
    _people(monkeypatch, {"Sam Rivera": _SAM})
    _use(monkeypatch, _client(lookup=AsyncMock(side_effect=ODataError(response_status_code=503))))
    draft = asyncio.run(chat_draft(with_name="Sam Rivera", text="hi", config=_cfg(tmp_path)))
    assert draft["draft"]["id"]


def test_a_guest_in_a_group_gets_the_guest_role(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _people(monkeypatch, {"Sam Rivera": _SAM, "Gus": _GUEST})
    client = _client(
        lookup=AsyncMock(side_effect=[SimpleNamespace(id="sam-oid"), SimpleNamespace(id="gus-oid")])
    )
    _use(monkeypatch, client)
    cfg = _cfg(tmp_path)
    draft = asyncio.run(chat_draft(with_name=["Sam Rivera", "Gus"], text="hi", config=cfg))
    asyncio.run(chat_send(draft_id=draft["draft"]["id"], config=cfg))
    created = cast(Any, client.chats.post.await_args).args[0]
    assert created.chat_type == ChatType.Group
    assert [m.roles for m in created.members] == [["owner"], ["owner"], ["guest"]]
    assert created.members[2].additional_data["user@odata.bind"].endswith("('gus-oid')")


def test_without_the_directory_toggle_a_guest_is_refused_with_the_fix(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _no_chat(monkeypatch)
    _people(monkeypatch, {"Gus": _GUEST})
    _use(monkeypatch, _client(lookup=AsyncMock(side_effect=AssertionError("no lookup"))))
    with pytest.raises(LookupError, match=r"guest account.*directory_scopes = true"):
        asyncio.run(chat_draft(with_name="Gus", text="hi", config=_cfg(tmp_path, directory=False)))


def test_a_guest_the_directory_cannot_find_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _no_chat(monkeypatch)
    _people(monkeypatch, {"Gus": _GUEST})
    _use(monkeypatch, _client(lookup=AsyncMock(side_effect=ODataError(response_status_code=403))))
    with pytest.raises(LookupError, match="found no object id"):
        asyncio.run(chat_draft(with_name="Gus", text="hi", config=_cfg(tmp_path)))
    assert not (tmp_path / "compose_state.json").exists()


def test_a_service_failure_in_the_guest_lookup_keeps_its_reason(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _no_chat(monkeypatch)
    _people(monkeypatch, {"Gus": _GUEST})
    _use(monkeypatch, _client(lookup=AsyncMock(side_effect=ODataError(response_status_code=503))))
    with pytest.raises(ODataError):
        asyncio.run(chat_draft(with_name="Gus", text="hi", config=_cfg(tmp_path)))


def test_the_guest_lookup_passes_the_upn_as_is(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _no_chat(monkeypatch)
    upn = "o'brien_partner.com#EXT#@contoso.onmicrosoft.com"
    _people(monkeypatch, {"Gus": {**_GUEST, "user_principal_name": upn}})
    lookup = AsyncMock(return_value=SimpleNamespace(id="gus-oid"))
    client = _client(lookup=lookup)
    _use(monkeypatch, client)
    asyncio.run(chat_draft(with_name="Gus", text="hi", config=_cfg(tmp_path)))
    client.users.by_user_id.assert_called_once_with(upn)
    asked = cast(Any, lookup.await_args).kwargs["request_configuration"]
    assert asked.query_parameters.select == ["id", "userType"]


def test_an_expired_session_in_the_guest_lookup_stays_an_auth_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _no_chat(monkeypatch)
    _people(monkeypatch, {"Gus": _GUEST})
    _use(monkeypatch, _client(lookup=AsyncMock(side_effect=ODataError(response_status_code=401))))
    with pytest.raises(ODataError):
        asyncio.run(chat_draft(with_name="Gus", text="hi", config=_cfg(tmp_path)))


def test_the_same_person_by_object_id_is_not_added_twice(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _people(monkeypatch, {"Gus": _GUEST, "gus@partner.com": _GUEST, "Dana Cole": _DANA})
    _use(monkeypatch, _client(lookup=AsyncMock(return_value=SimpleNamespace(id="gus-oid"))))
    with pytest.raises(ValueError, match="at least two different people"):
        asyncio.run(
            chat_draft(with_name=["Gus", "gus@partner.com"], text="hi", config=_cfg(tmp_path))
        )
