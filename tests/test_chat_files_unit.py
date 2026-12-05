"""Attaching files to a chat message (issue #863, part 2)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from msgraph.generated.models.body_type import BodyType
from msgraph.generated.models.o_data_errors.main_error import MainError
from msgraph.generated.models.o_data_errors.o_data_error import ODataError

from blumkin.chat_files import CHAT_FILES_FOLDER, MAX_ATTACHMENTS, ChatFilesError
from blumkin.config import BlumkinConfig, MessagePolicyConfig
from blumkin.skills.chat import chat_draft, chat_send, format_draft_human
from blumkin.skills.errors import ScopeAddonDisabledError

_CHAT = ({"chat_type": "oneOnOne", "id": "chat-1", "members": ["Sam"]}, "chat-1", False, 0)


def _cfg(tmp_path: Path, *, docs: bool = True) -> BlumkinConfig:
    config_dir = tmp_path / "cfg"
    config_dir.mkdir(exist_ok=True)
    return cast(
        BlumkinConfig,
        SimpleNamespace(
            client_id="x",
            compose_state_path=tmp_path / "compose_state.json",
            config_dir=config_dir,
            docs_scopes=docs,
            google_oauth_client_file=None,
            message_policy=MessagePolicyConfig(),
            preferences=SimpleNamespace(confirm_cooldown_seconds=20),
            wo1162425_scopes=True,
        ),
    )


def _file(tmp_path: Path, name: str = "report.pdf", data: bytes = b"hello") -> Path:
    path = tmp_path / name
    path.write_bytes(data)
    return path


def _existing_chat(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("blumkin.skills.chat._resolve_chat_target", AsyncMock(return_value=_CHAT))


def _draft(cfg: BlumkinConfig, *files: Path, text: str = "see attached") -> dict[str, Any]:
    return asyncio.run(
        chat_draft(chat_id="chat-1", text=text, attach=[str(f) for f in files], config=cfg)
    )


def _etag(name: str) -> str:
    """A drive item's eTag: a GUID (from the name, so each file differs) and a version."""
    digits = f"{abs(hash(name)) % 10**12:012d}"
    return f'"{{aaaaaaaa-bbbb-cccc-dddd-{digits}}},2"'


def _members(*ids: str | None) -> SimpleNamespace:
    return SimpleNamespace(
        value=[SimpleNamespace(user_id=i, display_name=f"Member {n}") for n, i in enumerate(ids)],
        odata_next_link=None,
    )


class _Drive:
    """The OneDrive calls, recorded, in the order they happened."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, calls: list[str]) -> None:
        self.calls = calls
        self.uploads: list[dict[str, Any]] = []
        self.grants: list[tuple[str, list[str]]] = []
        self.fail_upload_on: str | None = None
        self.fail_grant: BaseException | None = None
        self.size_override: int | None = None
        self.cut_off_on: str | None = None
        self.no_etag = False
        self.in_folder: dict[str, dict[str, Any]] = {}
        monkeypatch.setattr("blumkin.providers.microsoft_drive.drive_list", self._list)
        monkeypatch.setattr("blumkin.providers.microsoft_drive.drive_mkdir", self._mkdir)
        monkeypatch.setattr("blumkin.providers.microsoft_drive.drive_upload", self._upload)
        monkeypatch.setattr("blumkin.providers.microsoft_drive.drive_grant_read", self._grant)

    async def _list(self, *, folder: str, top: int, config: Any) -> dict[str, Any]:
        self.calls.append(f"list {folder}")
        return {"items": list(self.in_folder.values())}

    async def _mkdir(self, *, path: str, config: Any) -> dict[str, Any]:
        self.calls.append(f"mkdir {path}")
        return {"ok": True}

    async def _upload(self, *, source: Any, folder: str, name: str, config: Any):
        self.calls.append(f"upload {name}")
        with source:
            if name == self.fail_upload_on:
                raise RuntimeError("upload broke")
            size = self.size_override if self.size_override is not None else source.size
        self.uploads.append({"name": name, "folder": folder})
        item = {
            "etag": None if self.no_etag else _etag(name),
            "id": f"id-{name}",
            "name": name,
            "size": size,
            "web_url": f"https://od.example/{name}",
        }
        self.in_folder[name] = item
        if name == self.cut_off_on:
            raise RuntimeError("the answer was lost")
        return {"item": item, "bytes": size}

    async def _grant(self, *, item_id: str, user_ids: list[str], config: Any) -> None:
        self.calls.append(f"grant {item_id}")
        if self.fail_grant is not None:
            raise self.fail_grant
        self.grants.append((item_id, list(user_ids)))


def _client(calls: list[str], members: Any = None) -> MagicMock:
    client = MagicMock()
    client.me.get = AsyncMock(return_value=SimpleNamespace(id="me-id"))

    async def create(chat: Any, **_kwargs: Any) -> Any:
        calls.append("create chat")
        return SimpleNamespace(id="new-chat")

    client.chats.post = AsyncMock(side_effect=create)
    client.chats.by_chat_id.return_value.members.get = AsyncMock(
        return_value=members or _members("me-id", "sam-id")
    )

    async def post(message: Any, **_kwargs: Any) -> Any:
        calls.append("post message")
        return SimpleNamespace(
            id="m1",
            body=SimpleNamespace(content="x", content_type="html"),
            created_date_time="2026-12-05T12:00:00Z",
            from_=None,
        )

    client.me.chats.by_chat_id.return_value.messages.post = AsyncMock(side_effect=post)
    return client


def _sent(client: MagicMock) -> Any:
    return cast(Any, client.me.chats.by_chat_id.return_value.messages.post.await_args).args[0]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    calls: list[str] = []
    _existing_chat(monkeypatch)
    drive = _Drive(monkeypatch, calls)
    client = _client(calls)
    monkeypatch.setattr("blumkin.skills.chat.create_graph_client", lambda _cfg: client)
    return SimpleNamespace(calls=calls, drive=drive, client=client, cfg=_cfg(tmp_path))


def test_a_draft_lists_the_files_and_touches_nothing(
    world: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "blumkin.skills.chat.create_graph_client",
        MagicMock(side_effect=AssertionError("a draft must not call Graph")),
    )
    payload = _draft(world.cfg, _file(tmp_path, "a.pdf", b"12345"), _file(tmp_path, "b.txt"))
    assert [a["name"] for a in payload["draft"]["attachments"]] == ["a.pdf", "b.txt"]
    text = "\n".join(format_draft_human(payload))
    assert "attachments (2)" in text and "a.pdf (5 bytes)" in text and "read-only" in text
    assert world.calls == []


def test_attach_needs_the_docs_toggle(world: Any, tmp_path: Path) -> None:
    with pytest.raises(ScopeAddonDisabledError, match="docs_scopes") as err:
        _draft(_cfg(tmp_path, docs=False), _file(tmp_path))
    assert "docs_scopes = true" in (err.value.hint or "")
    assert not (tmp_path / "compose_state.json").exists()


def test_too_many_files_are_refused(world: Any, tmp_path: Path) -> None:
    files = [_file(tmp_path, f"f{i}.txt") for i in range(MAX_ATTACHMENTS + 1)]
    with pytest.raises(ChatFilesError, match="at most"):
        _draft(world.cfg, *files)


def test_two_files_with_one_name_are_refused(world: Any, tmp_path: Path) -> None:
    other = tmp_path / "sub"
    other.mkdir()
    with pytest.raises(ChatFilesError, match="both named"):
        _draft(world.cfg, _file(tmp_path, "a.txt"), _file(other, "A.TXT"))


def test_a_missing_file_a_folder_and_a_bad_name_are_refused(world: Any, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="no such file"):
        _draft(world.cfg, tmp_path / "nope.txt")
    with pytest.raises(ValueError, match="not a regular file"):
        _draft(world.cfg, tmp_path)
    with pytest.raises(ValueError, match="cannot hold the name"):
        _draft(world.cfg, _file(tmp_path, "bad?.txt"))


def test_a_file_in_the_config_directory_is_refused(world: Any) -> None:
    secret = world.cfg.config_dir / "token.json"
    secret.write_text("{}")
    with pytest.raises(ValueError, match="config"):
        _draft(world.cfg, secret)


def test_send_uploads_shares_with_the_other_members_then_posts(world: Any, tmp_path: Path) -> None:
    payload = asyncio.run(
        chat_send(
            draft_id=_draft(world.cfg, _file(tmp_path, "a.pdf"), _file(tmp_path, "b.txt"))["draft"][
                "id"
            ],
            config=world.cfg,
        )
    )
    assert world.calls[0].startswith(f"mkdir {CHAT_FILES_FOLDER}/")
    assert world.calls[1].startswith("list ")
    assert world.calls[2:] == [
        "upload a.pdf",
        "upload b.txt",
        "grant id-a.pdf",
        "grant id-b.txt",
        "post message",
    ]
    assert world.drive.grants == [("id-a.pdf", ["sam-id"]), ("id-b.txt", ["sam-id"])]
    message = _sent(world.client)
    assert message.body.content_type == BodyType.Html
    assert message.body.content.startswith("see attached<br>")
    assert [a.name for a in message.attachments] == ["a.pdf", "b.txt"]
    assert {a.content_type for a in message.attachments} == {"reference"}
    assert message.attachments[0].content_url == "https://od.example/a.pdf"
    for attachment in message.attachments:
        assert f'<attachment id="{attachment.id}"></attachment>' in message.body.content
    assert [a["name"] for a in payload["attached"]] == ["a.pdf", "b.txt"]


def test_a_text_body_is_escaped_when_it_becomes_html(world: Any, tmp_path: Path) -> None:
    draft = _draft(world.cfg, _file(tmp_path), text="a < b & c\nnext")
    asyncio.run(chat_send(draft_id=draft["draft"]["id"], config=world.cfg))
    assert _sent(world.client).body.content.startswith("a &lt; b &amp; c<br>next<br>")


def test_a_failed_upload_posts_nothing_and_creates_no_chat(
    world: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "blumkin.skills.chat._resolve_chat_target", AsyncMock(side_effect=LookupError("none"))
    )
    monkeypatch.setattr(
        "blumkin.skills.chat._person_for_new_chat",
        AsyncMock(return_value={"display_name": "Sam", "email": "s@x.com", "user": "s@x.com"}),
    )
    cfg = world.cfg
    draft = asyncio.run(
        chat_draft(with_name="Sam", text="hi", attach=[str(_file(tmp_path))], config=cfg)
    )
    world.drive.fail_upload_on = "report.pdf"
    with pytest.raises(RuntimeError, match="upload broke"):
        asyncio.run(chat_send(draft_id=draft["draft"]["id"], config=cfg))
    assert "create chat" not in world.calls and "post message" not in world.calls
    world.client.chats.post.assert_not_called()


def test_files_go_up_before_a_new_chat_is_created(
    world: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "blumkin.skills.chat._resolve_chat_target", AsyncMock(side_effect=LookupError("none"))
    )
    monkeypatch.setattr(
        "blumkin.skills.chat._person_for_new_chat",
        AsyncMock(return_value={"display_name": "Sam", "email": "s@x.com", "user": "s@x.com"}),
    )
    draft = asyncio.run(
        chat_draft(with_name="Sam", text="hi", attach=[str(_file(tmp_path))], config=world.cfg)
    )
    asyncio.run(chat_send(draft_id=draft["draft"]["id"], config=world.cfg))
    assert world.calls.index("upload report.pdf") < world.calls.index("create chat")
    assert world.calls.index("create chat") < world.calls.index("grant id-report.pdf")
    assert world.calls[-1] == "post message"


def test_a_failed_share_posts_nothing(world: Any, tmp_path: Path) -> None:
    world.drive.fail_grant = ODataError(
        response_status_code=403, error=MainError(message="not allowed")
    )
    draft = _draft(world.cfg, _file(tmp_path))
    with pytest.raises(ChatFilesError, match="may already be shared"):
        asyncio.run(chat_send(draft_id=draft["draft"]["id"], config=world.cfg))
    assert "post message" not in world.calls


def test_an_expired_session_in_the_share_stays_an_auth_error(world: Any, tmp_path: Path) -> None:
    world.drive.fail_grant = ODataError(response_status_code=401)
    draft = _draft(world.cfg, _file(tmp_path))
    with pytest.raises(ODataError):
        asyncio.run(chat_send(draft_id=draft["draft"]["id"], config=world.cfg))
    assert "post message" not in world.calls


def test_a_member_with_no_directory_id_stops_before_sharing(world: Any, tmp_path: Path) -> None:
    world.client.chats.by_chat_id.return_value.members.get = AsyncMock(
        return_value=_members("me-id", None)
    )
    draft = _draft(world.cfg, _file(tmp_path))
    with pytest.raises(ChatFilesError, match="no directory id"):
        asyncio.run(chat_send(draft_id=draft["draft"]["id"], config=world.cfg))
    assert world.drive.grants == [] and "post message" not in world.calls


def test_a_chat_with_nobody_else_is_refused(world: Any, tmp_path: Path) -> None:
    world.client.chats.by_chat_id.return_value.members.get = AsyncMock(
        return_value=_members("me-id")
    )
    draft = _draft(world.cfg, _file(tmp_path))
    with pytest.raises(ChatFilesError, match="no other member"):
        asyncio.run(chat_send(draft_id=draft["draft"]["id"], config=world.cfg))


def test_a_file_changed_since_the_draft_is_refused_before_any_upload(
    world: Any, tmp_path: Path
) -> None:
    path = _file(tmp_path)
    draft = _draft(world.cfg, path)
    path.write_bytes(b"something else entirely")
    with pytest.raises(ValueError, match="changed since the draft"):
        asyncio.run(chat_send(draft_id=draft["draft"]["id"], config=world.cfg))
    assert world.drive.uploads == []


def test_an_upload_that_is_not_the_drafted_size_stops_the_send(world: Any, tmp_path: Path) -> None:
    world.drive.size_override = 999
    draft = _draft(world.cfg, _file(tmp_path))
    with pytest.raises(ValueError, match="not as the file that was drafted"):
        asyncio.run(chat_send(draft_id=draft["draft"]["id"], config=world.cfg))
    assert "post message" not in world.calls


def test_a_retry_reuses_the_files_already_uploaded(world: Any, tmp_path: Path) -> None:
    draft = _draft(world.cfg, _file(tmp_path, "a.pdf"), _file(tmp_path, "b.txt"))
    world.drive.fail_upload_on = "b.txt"
    with pytest.raises(RuntimeError):
        asyncio.run(chat_send(draft_id=draft["draft"]["id"], config=world.cfg))
    world.drive.fail_upload_on = None
    asyncio.run(chat_send(draft_id=draft["draft"]["id"], config=world.cfg))
    names = [u["name"] for u in world.drive.uploads]
    assert names == ["a.pdf", "b.txt"]  # a.pdf was not uploaded a second time
    assert world.calls[-1] == "post message"


def test_a_recorded_upload_replaced_in_onedrive_is_not_reused(world: Any, tmp_path: Path) -> None:
    from blumkin.skills.drive import DriveUploadError

    draft = _draft(world.cfg, _file(tmp_path, "a.pdf"), _file(tmp_path, "b.txt"))
    world.drive.fail_upload_on = "b.txt"
    with pytest.raises(RuntimeError):
        asyncio.run(chat_send(draft_id=draft["draft"]["id"], config=world.cfg))
    world.drive.fail_upload_on = None
    world.drive.in_folder["a.pdf"]["size"] = 999  # replaced by someone since the first try
    with pytest.raises(DriveUploadError, match="not the drafted file"):
        asyncio.run(chat_send(draft_id=draft["draft"]["id"], config=world.cfg))
    assert "post message" not in world.calls


def test_send_checks_the_docs_toggle_again(world: Any, tmp_path: Path) -> None:
    draft = _draft(world.cfg, _file(tmp_path))
    world.cfg.docs_scopes = False  # turned off after the draft
    with pytest.raises(ScopeAddonDisabledError, match="docs_scopes"):
        asyncio.run(chat_send(draft_id=draft["draft"]["id"], config=world.cfg))
    assert world.calls == []


def test_a_blank_attach_argument_is_refused_not_dropped(world: Any, tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        asyncio.run(chat_draft(chat_id="chat-1", text="hi", attach=["  "], config=world.cfg))


def test_a_draft_without_files_is_unchanged(world: Any) -> None:
    draft = asyncio.run(chat_draft(chat_id="chat-1", text="plain", config=world.cfg))
    assert "attachments" not in draft["draft"]
    asyncio.run(chat_send(draft_id=draft["draft"]["id"], config=world.cfg))
    message = _sent(world.client)
    assert not message.attachments and message.body.content == "plain"
    assert world.calls == ["post message"]


def test_google_refuses_attach(tmp_path: Path) -> None:
    from blumkin.providers.google_provider import GoogleWorkspaceProvider
    from blumkin.providers.kind import ProviderKind

    cfg = SimpleNamespace(provider=ProviderKind.GOOGLE, config_dir=tmp_path)
    provider = GoogleWorkspaceProvider(cast(Any, cfg))
    with pytest.raises(ValueError, match="Microsoft Teams only"):
        asyncio.run(provider.chat_draft(text="hi", chat_id="c", attach=["x"]))


def test_a_retry_adopts_a_file_that_landed_but_whose_answer_was_lost(
    world: Any, tmp_path: Path
) -> None:
    draft = _draft(world.cfg, _file(tmp_path, "a.pdf"))
    world.drive.cut_off_on = "a.pdf"
    with pytest.raises(RuntimeError, match="answer was lost"):
        asyncio.run(chat_send(draft_id=draft["draft"]["id"], config=world.cfg))
    world.drive.cut_off_on = None
    asyncio.run(chat_send(draft_id=draft["draft"]["id"], config=world.cfg))
    assert [u["name"] for u in world.drive.uploads] == ["a.pdf"]  # never uploaded twice
    assert world.drive.grants[0][0] == "id-a.pdf" and world.calls[-1] == "post message"


def test_a_same_named_file_of_another_size_in_the_folder_is_not_adopted(
    world: Any, tmp_path: Path
) -> None:
    draft = _draft(world.cfg, _file(tmp_path, "a.pdf", b"12345"))
    world.drive.in_folder["a.pdf"] = {
        "etag": _etag("a.pdf"),
        "id": "x",
        "name": "a.pdf",
        "size": 99,
        "web_url": "https://od.example/x",
    }
    with pytest.raises(ValueError, match="not the drafted file"):
        asyncio.run(chat_send(draft_id=draft["draft"]["id"], config=world.cfg))
    assert world.drive.uploads == [] and "post message" not in world.calls


def test_a_draft_already_being_sent_uploads_nothing(world: Any, tmp_path: Path) -> None:
    from blumkin.compose_state import claim_draft

    draft_id = _draft(world.cfg, _file(tmp_path))["draft"]["id"]
    assert claim_draft(world.cfg, draft_id)  # another send holds it
    with pytest.raises(ValueError, match="already being sent"):
        asyncio.run(chat_send(draft_id=draft_id, config=world.cfg))
    assert world.drive.uploads == [] and world.calls == []


def test_the_claim_is_released_after_a_failed_upload_so_a_retry_can_run(
    world: Any, tmp_path: Path
) -> None:
    draft_id = _draft(world.cfg, _file(tmp_path))["draft"]["id"]
    world.drive.fail_upload_on = "report.pdf"
    with pytest.raises(RuntimeError):
        asyncio.run(chat_send(draft_id=draft_id, config=world.cfg))
    world.drive.fail_upload_on = None
    asyncio.run(chat_send(draft_id=draft_id, config=world.cfg))
    assert world.calls[-1] == "post message"


def test_a_group_draft_with_files_claims_once_and_posts(
    world: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    people = [
        {"display_name": "Sam", "email": "s@x.com", "user": "s@x.com"},
        {"display_name": "Dana", "email": "d@x.com", "user": "d@x.com"},
    ]
    monkeypatch.setattr("blumkin.skills.chat._people_for_group", AsyncMock(return_value=people))
    draft = asyncio.run(
        chat_draft(
            with_name=["Sam", "Dana"],
            text="hi",
            attach=[str(_file(tmp_path))],
            config=world.cfg,
        )
    )
    payload = asyncio.run(chat_send(draft_id=draft["draft"]["id"], config=world.cfg))
    assert payload["created_chat"] == "group" and payload["attached"][0]["name"] == "report.pdf"
    assert world.calls.index("upload report.pdf") < world.calls.index("create chat")
    assert world.calls[-1] == "post message"
    created = cast(Any, world.client.chats.post.await_args).args[0]
    binds = [m.additional_data["user@odata.bind"] for m in created.members]
    assert binds == [
        "https://graph.microsoft.com/v1.0/users('me-id')",
        "https://graph.microsoft.com/v1.0/users('s@x.com')",
        "https://graph.microsoft.com/v1.0/users('d@x.com')",
    ]
    assert payload["chat_id"] == "new-chat"
    world.client.me.chats.by_chat_id.assert_called_with("new-chat")


def test_a_group_that_cannot_be_created_uploads_nothing(
    world: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    people = [
        {"display_name": "Me", "email": "me@x.com", "user": "me-id"},
        {"display_name": "Sam", "email": "s@x.com", "user": "s@x.com"},
    ]
    monkeypatch.setattr("blumkin.skills.chat._people_for_group", AsyncMock(return_value=people))
    draft = asyncio.run(
        chat_draft(
            with_name=["Me", "Sam"], text="hi", attach=[str(_file(tmp_path))], config=world.cfg
        )
    )
    with pytest.raises(ValueError, match="at least two people besides you"):
        asyncio.run(chat_send(draft_id=draft["draft"]["id"], config=world.cfg))
    assert world.drive.uploads == [] and "create chat" not in world.calls


def test_a_share_that_times_out_posted_nothing_so_the_claim_is_released(
    world: Any, tmp_path: Path
) -> None:
    draft_id = _draft(world.cfg, _file(tmp_path))["draft"]["id"]
    world.drive.fail_grant = TimeoutError("no answer")
    with pytest.raises(TimeoutError):
        asyncio.run(chat_send(draft_id=draft_id, config=world.cfg))
    assert "post message" not in world.calls
    world.drive.fail_grant = None
    asyncio.run(chat_send(draft_id=draft_id, config=world.cfg))  # a retry is not blocked
    assert world.calls[-1] == "post message"


def test_a_post_with_an_unknown_outcome_keeps_the_claim(world: Any, tmp_path: Path) -> None:
    draft_id = _draft(world.cfg, _file(tmp_path))["draft"]["id"]
    world.client.me.chats.by_chat_id.return_value.messages.post = AsyncMock(
        side_effect=TimeoutError("no answer")
    )
    with pytest.raises(TimeoutError):
        asyncio.run(chat_send(draft_id=draft_id, config=world.cfg))
    with pytest.raises(ValueError, match="already being sent"):
        asyncio.run(chat_send(draft_id=draft_id, config=world.cfg))


def test_a_post_refused_by_graph_releases_the_claim(world: Any, tmp_path: Path) -> None:
    draft_id = _draft(world.cfg, _file(tmp_path))["draft"]["id"]
    world.client.me.chats.by_chat_id.return_value.messages.post = AsyncMock(
        side_effect=ODataError(response_status_code=403, error=MainError(message="no"))
    )
    with pytest.raises(ODataError):
        asyncio.run(chat_send(draft_id=draft_id, config=world.cfg))
    world.client.me.chats.by_chat_id.return_value.messages.post = AsyncMock(
        return_value=SimpleNamespace(
            id="m", body=None, created_date_time="2026-12-05T12:00:00Z", from_=None
        )
    )
    asyncio.run(chat_send(draft_id=draft_id, config=world.cfg))


def test_attach_reaches_the_provider_as_a_list_through_the_skill_runner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from blumkin.providers.kind import ProviderKind
    from blumkin.skills.dispatch import run_skill

    seen: dict[str, Any] = {}

    async def fake(self: Any, **kwargs: Any) -> dict[str, Any]:
        seen.update(kwargs)
        return {"draft": {"id": "d"}}

    monkeypatch.setattr("blumkin.providers.microsoft.MicrosoftWorkspaceProvider.chat_draft", fake)
    cfg = SimpleNamespace(
        provider=ProviderKind.MICROSOFT,
        account_type="organizational",
        wo1162425_scopes=True,
        channel_scopes=False,
        channel_write_scopes=False,
        channel_edit_scopes=False,
        docs_scopes=True,
    )
    asyncio.run(
        run_skill(
            "chat.draft",
            {"text": "hi", "chat_id": "c", "attach": [" /tmp/a b.txt ", "/tmp/c.txt"]},
            config=cast(Any, cfg),
        )
    )
    assert seen["attach"] == [" /tmp/a b.txt ", "/tmp/c.txt"]  # whitespace is part of a name


def test_a_markdown_body_is_not_escaped_again_and_keeps_its_formatting(
    world: Any, tmp_path: Path
) -> None:
    draft = asyncio.run(
        chat_draft(
            chat_id="chat-1",
            text="**bold** note",
            body_type="markdown",
            attach=[str(_file(tmp_path))],
            config=world.cfg,
        )
    )
    asyncio.run(chat_send(draft_id=draft["draft"]["id"], config=world.cfg))
    content = str(_sent(world.client).body.content)
    assert "<strong>bold</strong>" in content and "&lt;" not in content
    assert content.rstrip().endswith("</attachment>")


def test_mention_tags_survive_next_to_the_attachment_tags() -> None:
    from msgraph.generated.models.item_body import ItemBody

    from blumkin.chat_files import message_with_files

    body = ItemBody(content='Hi <at id="0">Sam</at>', content_type=BodyType.Html)
    out, attachments = message_with_files(
        body,
        [
            {
                "attachment_id": "aaaaaaaa-bbbb-cccc-dddd-000000000001",
                "name": "a.pdf",
                "web_url": "https://od.example/a.pdf",
            }
        ],
    )
    content = str(out.content)
    assert content.startswith('Hi <at id="0">Sam</at><br><attachment id="')
    assert "&lt;" not in content and len(attachments) == 1


def test_grant_read_asks_for_a_read_only_directed_invite_with_no_mail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    from kiota_abstractions.method import Method

    from blumkin.providers.microsoft_drive import DriveItemNotFoundError, drive_grant_read

    sent: list[Any] = []
    adapter = MagicMock()
    adapter.send_primitive_async = AsyncMock(
        side_effect=lambda info, _kind, _errors: sent.append(info)
    )
    monkeypatch.setattr(
        "blumkin.providers.microsoft_drive.create_graph_client",
        lambda _cfg: SimpleNamespace(request_adapter=adapter),
    )
    asyncio.run(drive_grant_read(item_id="item-1", user_ids=["u1", " u2 ", ""], config=MagicMock()))
    info = sent[0]
    assert info.http_method == Method.POST
    assert info.url_template.endswith("/me/drive/items/{id}/invite")
    assert info.path_parameters == {"id": "item-1"}
    body = json.loads(info.content)
    assert body == {
        "recipients": [{"objectId": "u1"}, {"objectId": "u2"}],
        "requireSignIn": True,
        "roles": ["read"],
        "sendInvitation": False,
    }
    assert "link" not in info.url_template.lower()

    adapter.send_primitive_async = AsyncMock(side_effect=ODataError(response_status_code=404))
    with pytest.raises(DriveItemNotFoundError):
        asyncio.run(drive_grant_read(item_id="gone", user_ids=["u1"], config=MagicMock()))
    with pytest.raises(ValueError, match="at least one user id"):
        asyncio.run(drive_grant_read(item_id="item-1", user_ids=[" "], config=MagicMock()))


def test_the_attachment_id_is_the_guid_from_the_items_etag(world: Any, tmp_path: Path) -> None:
    draft = _draft(world.cfg, _file(tmp_path, "a.pdf"))
    asyncio.run(chat_send(draft_id=draft["draft"]["id"], config=world.cfg))
    message = _sent(world.client)
    guid = message.attachments[0].id
    assert guid.startswith("aaaaaaaa-bbbb-cccc-dddd-") and len(guid) == 36
    assert f'<attachment id="{guid}"></attachment>' in message.body.content


def test_an_item_with_no_usable_etag_stops_the_send(world: Any, tmp_path: Path) -> None:
    world.drive.no_etag = True
    draft = _draft(world.cfg, _file(tmp_path))
    with pytest.raises(ValueError, match="version id"):
        asyncio.run(chat_send(draft_id=draft["draft"]["id"], config=world.cfg))
    assert world.drive.grants == [] and "post message" not in world.calls


def test_etag_guid_reads_the_guid_and_nothing_else() -> None:
    from blumkin.chat_files import etag_guid

    assert etag_guid('"{A1B2C3D4-0000-1111-2222-333344445555},3"') == (
        "a1b2c3d4-0000-1111-2222-333344445555"
    )
    assert etag_guid('"abc,1"') is None and etag_guid(None) is None


def test_a_paged_member_list_is_refused_before_sharing(world: Any, tmp_path: Path) -> None:
    paged = _members("me-id", "sam-id")
    paged.odata_next_link = "https://graph.example/next"
    world.client.chats.by_chat_id.return_value.members.get = AsyncMock(return_value=paged)
    draft = _draft(world.cfg, _file(tmp_path))
    with pytest.raises(ChatFilesError, match="too many members"):
        asyncio.run(chat_send(draft_id=draft["draft"]["id"], config=world.cfg))
    assert world.drive.grants == [] and "post message" not in world.calls


def test_a_share_failure_says_earlier_files_may_already_be_shared(
    world: Any, tmp_path: Path
) -> None:
    world.drive.fail_grant = ODataError(
        response_status_code=403, error=MainError(message="not allowed")
    )
    draft = _draft(world.cfg, _file(tmp_path))
    with pytest.raises(ChatFilesError, match="may already be shared"):
        asyncio.run(chat_send(draft_id=draft["draft"]["id"], config=world.cfg))


def test_a_share_failure_releases_the_claim_for_an_existing_chat(
    world: Any, tmp_path: Path
) -> None:
    draft_id = _draft(world.cfg, _file(tmp_path))["draft"]["id"]
    world.drive.fail_grant = ODataError(
        response_status_code=403, error=MainError(message="not allowed")
    )
    with pytest.raises(ChatFilesError):
        asyncio.run(chat_send(draft_id=draft_id, config=world.cfg))
    world.drive.fail_grant = None
    asyncio.run(chat_send(draft_id=draft_id, config=world.cfg))
    assert world.calls[-1] == "post message"


def test_a_share_failure_after_a_group_was_created_retries_into_that_chat(
    world: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    people = [
        {"display_name": "Sam", "email": "s@x.com", "user": "s@x.com"},
        {"display_name": "Dana", "email": "d@x.com", "user": "d@x.com"},
    ]
    monkeypatch.setattr("blumkin.skills.chat._people_for_group", AsyncMock(return_value=people))
    draft = asyncio.run(
        chat_draft(
            with_name=["Sam", "Dana"], text="hi", attach=[str(_file(tmp_path))], config=world.cfg
        )
    )
    draft_id = draft["draft"]["id"]
    world.drive.fail_grant = ODataError(
        response_status_code=403, error=MainError(message="not allowed")
    )
    with pytest.raises(ChatFilesError):
        asyncio.run(chat_send(draft_id=draft_id, config=world.cfg))
    world.drive.fail_grant = None
    asyncio.run(chat_send(draft_id=draft_id, config=world.cfg))
    assert world.calls.count("create chat") == 1  # the retry posts into the first group
    assert world.calls[-1] == "post message"


def test_an_invite_answer_that_reports_a_recipient_error_is_refused() -> None:
    import json

    from blumkin.providers.microsoft_drive import DriveUploadError, _check_invite_answer

    ok = json.dumps({"value": [{"id": "p1"}, {"id": "p2"}]}).encode()
    _check_invite_answer(ok, 2)
    _check_invite_answer(b"", 2)
    _check_invite_answer(b"not json", 2)
    with pytest.raises(DriveUploadError, match="1 of 2"):
        _check_invite_answer(json.dumps({"value": [{"id": "p1"}, {"error": {}}]}).encode(), 2)
    with pytest.raises(DriveUploadError, match="1 of 2"):
        _check_invite_answer(json.dumps({"value": [{"id": "p1"}]}).encode(), 2)


def test_an_upload_uses_the_opened_source_it_was_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from blumkin.providers import microsoft_drive
    from blumkin.skills.drive import resolve_upload_source

    path = _file(tmp_path, "a.txt", b"abc")
    cfg = _cfg(tmp_path)
    source = resolve_upload_source(str(path), name=None, mime_type=None, config_dir=cfg.config_dir)
    seen: dict[str, Any] = {}

    async def fake_small(client: Any, data: bytes, mime: str, url: str, params: Any) -> Any:
        seen["data"] = data
        return SimpleNamespace(
            id="i",
            name="a.txt",
            size=3,
            web_url="u",
            e_tag='"{x},1"',
            file=None,
            folder=None,
            parent_reference=None,
            last_modified_date_time=None,
            created_by=None,
            last_modified_by=None,
        )

    monkeypatch.setattr(microsoft_drive, "_put_small", fake_small)
    monkeypatch.setattr(microsoft_drive, "create_graph_client", lambda _c: MagicMock())
    result = asyncio.run(microsoft_drive.drive_upload(source=source, config=cfg))
    assert seen["data"] == b"abc" and result["item"]["etag"] == '"{x},1"'
    assert source.handle.closed
