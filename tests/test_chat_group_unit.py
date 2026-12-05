"""Starting a group chat with several people (issue #861)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from msgraph.generated.models.chat_type import ChatType
from msgraph.generated.models.o_data_errors.main_error import MainError
from msgraph.generated.models.o_data_errors.o_data_error import ODataError

from blumkin.config import BlumkinConfig, MessagePolicyConfig
from blumkin.skills.chat import chat_draft, chat_send, format_draft_human, format_send_human

_PEOPLE = {
    "Sam Rivera": {
        "display_name": "Sam Rivera",
        "email": "sam.rivera@example.com",
        "user_principal_name": "sam.rivera@example.com",
    },
    "Dana Cole": {
        "display_name": "Dana Cole",
        "email": "dana.cole@example.com",
        "user_principal_name": "dana.cole@example.com",
    },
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


def _directory(
    monkeypatch: pytest.MonkeyPatch, table: dict[str, list[dict[str, Any]]]
) -> AsyncMock:
    async def fake(**kwargs: Any) -> dict[str, Any]:
        key = kwargs.get("name") or kwargs.get("email")
        matches = table.get(str(key)) or []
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


def _two(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    return _directory(monkeypatch, {name: [person] for name, person in _PEOPLE.items()})


def _forbid_graph(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    forbidden = MagicMock(side_effect=AssertionError("chat draft must not call Graph"))
    monkeypatch.setattr("blumkin.skills.chat.create_graph_client", forbidden)
    return forbidden


def _send_client(
    monkeypatch: pytest.MonkeyPatch,
    *,
    post_ok: bool = True,
    post_error: BaseException | None = None,
) -> MagicMock:
    client = MagicMock()
    client.me.get = AsyncMock(
        return_value=SimpleNamespace(id="me-id", user_principal_name="me@example.com")
    )
    client.chats.post = AsyncMock(return_value=SimpleNamespace(id="group-chat-id"))
    message = SimpleNamespace(
        id="msg-1",
        body=SimpleNamespace(content="hello", content_type="text"),
        created_date_time="2026-12-02T12:00:00Z",
        from_=None,
    )
    post = (
        AsyncMock(return_value=message)
        if post_ok
        else AsyncMock(side_effect=post_error or RuntimeError("x"))
    )
    client.me.chats.by_chat_id.return_value.messages.post = post
    monkeypatch.setattr("blumkin.skills.chat.create_graph_client", lambda _cfg: client)
    return client


def _draft(cfg: BlumkinConfig, **kwargs: Any) -> dict[str, Any]:
    return asyncio.run(
        chat_draft(with_name=["Sam Rivera", "Dana Cole"], text="hello", config=cfg, **kwargs)
    )


def test_drafting_a_group_creates_nothing_and_lists_the_members(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _two(monkeypatch)
    forbidden = _forbid_graph(monkeypatch)
    payload = _draft(_cfg(tmp_path), topic="Launch crew")
    draft = payload["draft"]
    assert draft["creates_chat"] is True and draft["chat_id"] is None
    assert [m["email"] for m in draft["new_group"]["members"]] == [
        "sam.rivera@example.com",
        "dana.cole@example.com",
    ]
    assert draft["new_group"]["topic"] == "Launch crew"
    assert payload["chat"]["chat_type"] == "group"
    forbidden.assert_not_called()
    text = "\n".join(format_draft_human(payload))
    assert "(new group chat)" in text and "topic: Launch crew" in text
    assert "- Sam Rivera <sam.rivera@example.com>" in text
    assert "- Dana Cole <dana.cole@example.com>" in text


def test_a_blank_topic_is_no_topic(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _two(monkeypatch)
    assert _draft(_cfg(tmp_path), topic="  ")["draft"]["new_group"]["topic"] is None


def test_each_person_is_looked_up_by_name_or_email(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    table = {"Sam Rivera": [_PEOPLE["Sam Rivera"]], "dana.cole@example.com": [_PEOPLE["Dana Cole"]]}
    people = _directory(monkeypatch, table)
    asyncio.run(
        chat_draft(
            with_name=["Sam Rivera", "dana.cole@example.com"], text="hi", config=_cfg(tmp_path)
        )
    )
    calls = [c.kwargs for c in people.await_args_list]
    assert calls[0]["name"] == "Sam Rivera" and calls[0]["email"] is None
    assert calls[1]["email"] == "dana.cole@example.com" and calls[1]["name"] is None


def test_an_ambiguous_person_refuses_the_whole_draft(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    other = {**_PEOPLE["Sam Rivera"], "display_name": "Sam Ross", "email": "sam.ross@example.com"}
    _directory(
        monkeypatch,
        {"Sam": [_PEOPLE["Sam Rivera"], other], "Dana Cole": [_PEOPLE["Dana Cole"]]},
    )
    with pytest.raises(ValueError, match=r"2 people match 'Sam'.*sam\.ross@example\.com"):
        asyncio.run(chat_draft(with_name=["Sam", "Dana Cole"], text="hi", config=_cfg(tmp_path)))
    assert not (tmp_path / "compose_state.json").exists()


def test_an_unknown_person_refuses_the_whole_draft(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _directory(monkeypatch, {"Sam Rivera": [_PEOPLE["Sam Rivera"]]})
    with pytest.raises(LookupError, match="no directory person matches 'Nobody'"):
        asyncio.run(
            chat_draft(with_name=["Sam Rivera", "Nobody"], text="hi", config=_cfg(tmp_path))
        )


def test_a_person_with_no_directory_address_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    contact = {"display_name": "Pat", "email": "pat@gmail.com", "user_principal_name": None}
    _directory(monkeypatch, {"Sam Rivera": [_PEOPLE["Sam Rivera"]], "Pat": [contact]})
    with pytest.raises(LookupError, match="no directory person matches 'Pat'"):
        asyncio.run(chat_draft(with_name=["Sam Rivera", "Pat"], text="hi", config=_cfg(tmp_path)))


def test_a_guest_is_refused_as_in_a_one_on_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    guest = {
        "display_name": "Gus",
        "email": "gus@partner.com",
        "user_principal_name": "gus_partner.com#EXT#@contoso.onmicrosoft.com",
    }
    _directory(monkeypatch, {"Sam Rivera": [_PEOPLE["Sam Rivera"]], "Gus": [guest]})
    with pytest.raises(LookupError, match=r"cannot add them to a group chat.*--chat-id"):
        asyncio.run(chat_draft(with_name=["Sam Rivera", "Gus"], text="hi", config=_cfg(tmp_path)))


def test_the_same_person_twice_is_not_a_group(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _two(monkeypatch)
    with pytest.raises(ValueError, match="at least two different people"):
        asyncio.run(
            chat_draft(with_name=["Sam Rivera", "Sam Rivera"], text="hi", config=_cfg(tmp_path))
        )


def test_a_group_needs_the_teams_scope_toggle(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _two(monkeypatch)
    with pytest.raises(ValueError, match="wo1162425_scopes"):
        _draft(_cfg(tmp_path, scopes=False))


def test_chat_id_and_several_with_are_exclusive(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _two(monkeypatch)
    with pytest.raises(ValueError, match="--chat-id cannot be combined"):
        _draft(_cfg(tmp_path), chat_id="19:abc")


def test_a_topic_needs_a_group(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _two(monkeypatch)
    with pytest.raises(ValueError, match="--topic only applies to a group chat"):
        asyncio.run(
            chat_draft(with_name="Sam Rivera", topic="Crew", text="hi", config=_cfg(tmp_path))
        )


def test_a_topic_longer_than_teams_allows_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _two(monkeypatch)
    with pytest.raises(ValueError, match="Teams allows 250"):
        _draft(_cfg(tmp_path), topic="x" * 251)


def test_a_topic_follows_the_outbound_policy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _two(monkeypatch)
    with pytest.raises(ValueError, match="chat topic"):
        _draft(_cfg(tmp_path), topic="Launch — crew")


def test_send_creates_one_group_chat_then_posts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _two(monkeypatch)
    cfg = _cfg(tmp_path)
    draft = _draft(cfg, topic="Launch crew")
    client = _send_client(monkeypatch)

    payload = asyncio.run(chat_send(draft_id=draft["draft"]["id"], config=cfg))

    assert payload["chat_id"] == "group-chat-id" and payload["created_chat"] == "group"
    created = cast(Any, client.chats.post.await_args).args[0]
    assert created.chat_type == ChatType.Group and created.topic == "Launch crew"
    binds = [m.additional_data["user@odata.bind"] for m in created.members]
    assert binds == [
        "https://graph.microsoft.com/v1.0/users('me-id')",
        "https://graph.microsoft.com/v1.0/users('sam.rivera@example.com')",
        "https://graph.microsoft.com/v1.0/users('dana.cole@example.com')",
    ]
    assert all(m.roles == ["owner"] for m in created.members)
    assert "started a new group chat" in "\n".join(format_send_human(payload))


def test_send_leaves_yourself_out_of_the_members_if_you_were_listed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    me = {**_PEOPLE["Sam Rivera"], "user_principal_name": "me@example.com"}
    _directory(
        monkeypatch,
        {
            "Me": [me],
            "Dana Cole": [_PEOPLE["Dana Cole"]],
            "Sam Rivera": [_PEOPLE["Sam Rivera"]],
        },
    )
    cfg = _cfg(tmp_path)
    draft = asyncio.run(
        chat_draft(with_name=["Me", "Dana Cole", "Sam Rivera"], text="hi", config=cfg)
    )
    client = _send_client(monkeypatch)
    asyncio.run(chat_send(draft_id=draft["draft"]["id"], config=cfg))
    created = cast(Any, client.chats.post.await_args).args[0]
    binds = [m.additional_data["user@odata.bind"] for m in created.members]
    assert binds == [
        "https://graph.microsoft.com/v1.0/users('me-id')",
        "https://graph.microsoft.com/v1.0/users('dana.cole@example.com')",
        "https://graph.microsoft.com/v1.0/users('sam.rivera@example.com')",
    ]


def test_a_retry_after_a_failed_post_reuses_the_chat_it_made(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _two(monkeypatch)
    cfg = _cfg(tmp_path)
    draft_id = _draft(cfg)["draft"]["id"]

    refused = ODataError(response_status_code=403, error=MainError(message="no"))
    failing = _send_client(monkeypatch, post_ok=False, post_error=refused)
    with pytest.raises(ODataError):
        asyncio.run(chat_send(draft_id=draft_id, config=cfg))
    assert failing.chats.post.await_count == 1

    retry = _send_client(monkeypatch)
    payload = asyncio.run(chat_send(draft_id=draft_id, config=cfg))
    assert payload["chat_id"] == "group-chat-id"
    retry.chats.post.assert_not_called()  # the chat already exists; no second one
    retry.me.chats.by_chat_id.assert_called_once_with("group-chat-id")


def test_the_remembered_chat_outlives_a_send_so_a_failed_retirement_cannot_make_a_second_group(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from blumkin.compose_state import composed_content
    from blumkin.skills.chat import _created_chat_key

    _two(monkeypatch)
    cfg = _cfg(tmp_path)
    draft_id = _draft(cfg)["draft"]["id"]
    _send_client(monkeypatch)
    asyncio.run(chat_send(draft_id=draft_id, config=cfg))
    assert composed_content(cfg, _created_chat_key(draft_id)) == {"chat_id": "group-chat-id"}
    # The draft survived (dispatch could not retire it); once the claim is gone it is sent
    # again and posts into the same chat.
    from blumkin.compose_state import release_claim

    release_claim(cfg, draft_id)
    again = _send_client(monkeypatch)
    asyncio.run(chat_send(draft_id=draft_id, config=cfg))
    again.chats.post.assert_not_called()


def test_one_with_still_means_a_one_on_one(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def no_chat(*, with_name: str, config: Any = None) -> dict[str, Any]:
        return {"items": [], "partial": False, "query": with_name, "skipped": 0}

    monkeypatch.setattr("blumkin.skills.chat.chat_find", no_chat)
    _two(monkeypatch)
    payload = asyncio.run(chat_draft(with_name=["Sam Rivera"], text="hi", config=_cfg(tmp_path)))
    assert "new_group" not in payload["draft"]
    assert payload["draft"]["new_chat"]["email"] == "sam.rivera@example.com"


def test_google_refuses_a_group(tmp_path: Path) -> None:
    from blumkin.providers.google.chat import chat_draft as google_chat_draft

    with pytest.raises(ValueError, match="Microsoft Teams only"):
        asyncio.run(google_chat_draft(text="hi", with_name=["A", "B"]))
    with pytest.raises(ValueError, match="Microsoft Teams only"):
        asyncio.run(google_chat_draft(text="hi", with_name="A", topic="Crew"))


def test_dispatch_keeps_repeated_with_names_whole_and_never_splits_on_commas(
    tmp_path: Path,
) -> None:
    from blumkin.skills import SKILLS
    from blumkin.skills.dispatch import _coerce

    spec = next(skill for skill in SKILLS if skill.id == "chat.draft")
    arg = next(a for a in spec.args if a["name"] == "--with")
    assert arg.get("multiple") is True
    got = _coerce(
        ["Rivera, Sam", "Dana Cole"], arg=cast(Any, arg), tz_name=None, config=_cfg(tmp_path)
    )
    assert got == ["Rivera, Sam", "Dana Cole"]
    assert _coerce("Sam Rivera", arg=cast(Any, arg), tz_name=None, config=_cfg(tmp_path)) == [
        "Sam Rivera"
    ]


def _skill_config(tmp_path: Path) -> Any:
    from blumkin.providers.kind import ProviderKind

    cfg = _cfg(tmp_path)
    cfg.provider = ProviderKind.MICROSOFT  # type: ignore[attr-defined]
    cfg.account_type = "organizational"  # type: ignore[attr-defined]
    cfg.channel_scopes = False  # type: ignore[attr-defined]
    cfg.channel_write_scopes = False  # type: ignore[attr-defined]
    cfg.channel_edit_scopes = False  # type: ignore[attr-defined]
    cfg.docs_scopes = False  # type: ignore[attr-defined]
    return cfg


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        (("Sam Rivera",), ["Sam Rivera"]),
        (("Sam Rivera", "Dana Cole"), ["Sam Rivera", "Dana Cole"]),
        (("Rivera, Sam", "Dana Cole"), ["Rivera, Sam", "Dana Cole"]),
        ("Sam Rivera", ["Sam Rivera"]),
        (None, None),
    ],
)
def test_run_skill_hands_the_names_and_topic_to_the_provider(
    given: Any, expected: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from blumkin.skills.dispatch import run_skill

    seen: dict[str, Any] = {}

    async def fake_draft(**kwargs: Any) -> dict[str, Any]:
        seen.update(kwargs)
        return {"draft": {}}

    monkeypatch.setattr("blumkin.providers.microsoft.chat_draft", fake_draft)
    args: dict[str, Any] = {"with": given, "topic": "Crew", "text": "hi", "chat_id": "19:abc"}
    if given is None:
        args.pop("with")
    asyncio.run(run_skill("chat.draft", args, config=_skill_config(tmp_path)))
    assert seen.get("with_name") == expected
    assert seen["topic"] == "Crew" and seen["text"] == "hi"


def test_listing_yourself_leaves_too_few_people_and_creates_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    me = {**_PEOPLE["Sam Rivera"], "user_principal_name": "me@example.com"}
    _directory(monkeypatch, {"Me": [me], "Dana Cole": [_PEOPLE["Dana Cole"]]})
    cfg = _cfg(tmp_path)
    draft = asyncio.run(chat_draft(with_name=["Me", "Dana Cole"], text="hi", config=cfg))
    client = _send_client(monkeypatch)
    with pytest.raises(ValueError, match="at least two people besides you"):
        asyncio.run(chat_send(draft_id=draft["draft"]["id"], config=cfg))
    client.chats.post.assert_not_called()


def _failing_record(monkeypatch: pytest.MonkeyPatch) -> None:
    import blumkin.skills.chat as chat_module

    real_record = chat_module.record_composed

    def flaky(config: Any, key: str, *, content: Any = None) -> None:
        if key.endswith("-created-chat"):
            raise OSError("disk full")
        real_record(config, key, content=content)

    monkeypatch.setattr("blumkin.skills.chat.record_composed", flaky)


def test_a_state_write_failure_after_the_chat_exists_does_not_fail_the_send(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _two(monkeypatch)
    cfg = _cfg(tmp_path)
    draft_id = _draft(cfg)["draft"]["id"]
    client = _send_client(monkeypatch)
    _failing_record(monkeypatch)
    payload = asyncio.run(chat_send(draft_id=draft_id, config=cfg))
    assert payload["chat_id"] == "group-chat-id" and payload["created_chat"] == "group"
    assert client.chats.post.await_count == 1


def test_when_the_chat_cannot_be_remembered_and_the_post_fails_the_error_names_the_chat(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from blumkin.compose_state import claim_draft

    _two(monkeypatch)
    cfg = _cfg(tmp_path)
    draft_id = _draft(cfg)["draft"]["id"]
    client = _send_client(monkeypatch, post_ok=False)
    _failing_record(monkeypatch)
    with pytest.raises(RuntimeError, match=r"group-chat-id.*Do not send.*--chat-id"):
        asyncio.run(chat_send(draft_id=draft_id, config=cfg))
    assert client.chats.post.await_count == 1
    # The claim is kept, so a blind retry is refused instead of creating a second group.
    assert claim_draft(cfg, draft_id, ttl_seconds=600) is False


def test_an_unremembered_group_with_an_unknown_post_outcome_says_so_and_keeps_the_claim(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from blumkin.compose_state import claim_draft

    _two(monkeypatch)
    cfg = _cfg(tmp_path)
    draft_id = _draft(cfg)["draft"]["id"]
    _send_client(monkeypatch, post_ok=False, post_error=TimeoutError("no answer"))
    _failing_record(monkeypatch)
    with pytest.raises(RuntimeError, match=r"may or may not have been posted.*chat find"):
        asyncio.run(chat_send(draft_id=draft_id, config=cfg))
    assert claim_draft(cfg, draft_id, ttl_seconds=600) is False


def test_an_unreadable_answer_to_the_post_keeps_the_claim_and_is_not_called_unsent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from blumkin.compose_state import claim_draft

    _two(monkeypatch)
    cfg = _cfg(tmp_path)
    draft_id = _draft(cfg)["draft"]["id"]
    _send_client(monkeypatch, post_ok=False, post_error=ValueError("not json"))
    _failing_record(monkeypatch)
    with pytest.raises(RuntimeError, match=r"may or may not have been posted"):
        asyncio.run(chat_send(draft_id=draft_id, config=cfg))
    assert claim_draft(cfg, draft_id, ttl_seconds=600) is False


def test_an_unremembered_group_with_a_refused_post_says_it_was_not_posted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _two(monkeypatch)
    cfg = _cfg(tmp_path)
    draft_id = _draft(cfg)["draft"]["id"]
    refused = ODataError(response_status_code=403, error=MainError(message="no"))
    _send_client(monkeypatch, post_ok=False, post_error=refused)
    _failing_record(monkeypatch)
    with pytest.raises(RuntimeError, match=r"the message was not posted"):
        asyncio.run(chat_send(draft_id=draft_id, config=cfg))


def test_the_message_is_posted_as_one_attempt_without_graph_retries(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from kiota_http.middleware.options import RetryHandlerOption

    _two(monkeypatch)
    cfg = _cfg(tmp_path)
    draft_id = _draft(cfg)["draft"]["id"]
    client = _send_client(monkeypatch)
    asyncio.run(chat_send(draft_id=draft_id, config=cfg))
    post = client.me.chats.by_chat_id.return_value.messages.post
    options = cast(Any, post.await_args).kwargs["request_configuration"].options
    retry = next(o for o in options if isinstance(o, RetryHandlerOption))
    assert retry.max_retry == 0 and retry.should_retry is False


def test_a_second_send_of_a_claimed_draft_is_refused_and_creates_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from blumkin.compose_state import claim_draft

    _two(monkeypatch)
    cfg = _cfg(tmp_path)
    draft_id = _draft(cfg)["draft"]["id"]
    client = _send_client(monkeypatch)
    assert claim_draft(cfg, draft_id, ttl_seconds=600) is True  # a send is already in flight
    with pytest.raises(ValueError, match="already being sent"):
        asyncio.run(chat_send(draft_id=draft_id, config=cfg))
    client.chats.post.assert_not_called()


def _odata(status: int) -> Any:
    from msgraph.generated.models.o_data_errors.main_error import MainError
    from msgraph.generated.models.o_data_errors.o_data_error import ODataError

    return ODataError(response_status_code=status, error=MainError(message="x"))


@pytest.mark.parametrize(("status", "released"), [(403, True), (400, True), (503, False)])
def test_the_claim_is_released_only_when_nothing_was_created(
    status: int, released: bool, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from msgraph.generated.models.o_data_errors.o_data_error import ODataError

    from blumkin.compose_state import claim_draft

    _two(monkeypatch)
    cfg = _cfg(tmp_path)
    draft_id = _draft(cfg)["draft"]["id"]
    client = _send_client(monkeypatch)
    client.chats.post = AsyncMock(side_effect=_odata(status))
    with pytest.raises(ODataError):
        asyncio.run(chat_send(draft_id=draft_id, config=cfg))
    assert claim_draft(cfg, draft_id, ttl_seconds=600) is released


def test_a_refused_post_into_a_remembered_chat_releases_the_claim_for_a_retry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from blumkin.compose_state import claim_draft

    _two(monkeypatch)
    cfg = _cfg(tmp_path)
    draft_id = _draft(cfg)["draft"]["id"]
    refused = ODataError(response_status_code=403, error=MainError(message="no"))
    _send_client(monkeypatch, post_ok=False, post_error=refused)
    with pytest.raises(ODataError):
        asyncio.run(chat_send(draft_id=draft_id, config=cfg))
    assert claim_draft(cfg, draft_id, ttl_seconds=600) is True


def test_a_post_with_an_unknown_outcome_keeps_the_claim_so_it_cannot_post_twice(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from blumkin.compose_state import claim_draft

    _two(monkeypatch)
    cfg = _cfg(tmp_path)
    draft_id = _draft(cfg)["draft"]["id"]
    _send_client(monkeypatch, post_ok=False, post_error=TimeoutError("no answer"))
    with pytest.raises(TimeoutError):
        asyncio.run(chat_send(draft_id=draft_id, config=cfg))
    assert claim_draft(cfg, draft_id, ttl_seconds=600) is False  # a retry waits for the claim


def test_the_group_create_is_one_attempt_without_graph_retries(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from kiota_http.middleware.options import RetryHandlerOption

    _two(monkeypatch)
    cfg = _cfg(tmp_path)
    draft_id = _draft(cfg)["draft"]["id"]
    client = _send_client(monkeypatch)
    asyncio.run(chat_send(draft_id=draft_id, config=cfg))
    options = cast(Any, client.chats.post.await_args).kwargs["request_configuration"].options
    assert len(options) == 1 and isinstance(options[0], RetryHandlerOption)
    assert options[0].max_retry == 0 and options[0].should_retry is False


def test_the_topic_is_revalidated_at_send_against_the_current_policy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _two(monkeypatch)
    lax = _cfg(tmp_path)
    cast(Any, lax).message_policy = MessagePolicyConfig(forbid_unicode_dashes=False)
    draft_id = _draft(lax, topic="Launch — crew")["draft"]["id"]
    strict = _cfg(tmp_path)  # the policy was tightened after the draft
    client = _send_client(monkeypatch)
    with pytest.raises(ValueError, match="chat topic"):
        asyncio.run(chat_send(draft_id=draft_id, config=strict))
    client.chats.post.assert_not_called()
