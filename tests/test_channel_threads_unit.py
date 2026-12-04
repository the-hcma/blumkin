"""Channel threads, paging back and attachments (issue #859)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest

from blumkin.config import BlumkinConfig
from blumkin.skills.channel import (
    channel_attachments_download,
    channel_attachments_list,
    channel_last,
    channel_thread,
    format_channel_attachments_download_human,
    format_channel_attachments_human,
    format_channel_last_human,
    format_channel_thread_human,
)
from blumkin.skills.errors import ChatAttachmentNotFoundError

_TEAM = SimpleNamespace(id="t1", display_name="Platform")
_CHANNEL = SimpleNamespace(
    id="c1",
    display_name="General",
    description=None,
    membership_type=SimpleNamespace(value="standard"),
)


def _post(mid: str, text: str, when: str) -> SimpleNamespace:
    return SimpleNamespace(
        id=mid,
        message_type=None,
        body=SimpleNamespace(content=text, content_type=SimpleNamespace(value="text")),
        created_date_time=when,
        from_=SimpleNamespace(user=SimpleNamespace(display_name="Sam Rivera", id="u1")),
    )


def _cfg() -> BlumkinConfig:
    return cast(BlumkinConfig, SimpleNamespace(client_id="x"))


def _client(
    monkeypatch: pytest.MonkeyPatch,
    *,
    posts: list[Any] | None = None,
    replies: list[Any] | None = None,
) -> MagicMock:
    client = MagicMock()
    client.me.joined_teams.get = AsyncMock(return_value=SimpleNamespace(value=[_TEAM]))
    team = client.teams.by_team_id.return_value
    team.channels.get = AsyncMock(return_value=SimpleNamespace(value=[_CHANNEL]))
    team.incoming_channels.get = AsyncMock(return_value=SimpleNamespace(value=[]))
    chan = team.channels.by_channel_id.return_value
    chan.messages.get = AsyncMock(
        return_value=SimpleNamespace(value=posts or [], odata_next_link=None)
    )
    chan.messages.by_chat_message_id.return_value.replies.get = AsyncMock(
        return_value=SimpleNamespace(value=replies or [])
    )
    monkeypatch.setattr("blumkin.skills.channel.create_graph_client", lambda _cfg: client)
    return client


def _pages(monkeypatch: pytest.MonkeyPatch, pages: list[list[Any]]) -> MagicMock:
    client = _client(monkeypatch, posts=pages[0])
    chan = client.teams.by_team_id.return_value.channels.by_channel_id.return_value
    first = SimpleNamespace(value=pages[0], odata_next_link="next-1" if len(pages) > 1 else None)
    chan.messages.get = AsyncMock(return_value=first)
    later = [
        SimpleNamespace(value=rows, odata_next_link=f"next-{i + 2}" if i + 2 < len(pages) else None)
        for i, rows in enumerate(pages[1:])
    ]
    chan.messages.with_url.return_value.get = AsyncMock(side_effect=later)
    return client


def test_last_pages_back_across_graph_pages_without_repeating_a_post(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _pages(
        monkeypatch,
        [
            [_post("m5", "e", "2026-12-05T10:00:00Z"), _post("m4", "d", "2026-12-04T10:00:00Z")],
            [
                _post("m4", "d", "2026-12-04T10:00:00Z"),  # Graph repeats a post across pages
                _post("m3", "c", "2026-12-03T10:00:00Z"),
                _post("m2", "b", "2026-12-02T10:00:00Z"),
                _post("m1", "a", "2026-12-01T10:00:00Z"),
            ],
        ],
    )
    page1 = asyncio.run(channel_last(team="Platform", channel="General", n=2, config=_cfg()))
    assert [i["id"] for i in page1["items"]] == ["m5", "m4"]
    assert page1["next_before"] == f"{page1['items'][-1]['created']}|m4"
    assert "older posts: --before" in "\n".join(format_channel_last_human(page1))


def test_last_before_returns_only_older_posts_and_ends_with_no_cursor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    posts = [
        _post("m3", "c", "2026-12-03T10:00:00Z"),
        _post("m2", "b", "2026-12-02T10:00:00Z"),
        _post("m1", "a", "2026-12-01T10:00:00Z"),
    ]
    _client(monkeypatch, posts=posts)
    older = asyncio.run(
        channel_last(
            team="Platform",
            channel="General",
            n=5,
            before="2026-12-03T10:00:00Z",
            config=_cfg(),
        )
    )
    assert [i["id"] for i in older["items"]] == ["m2", "m1"]
    assert older["next_before"] is None


def test_last_rejects_a_before_that_is_not_a_timestamp(monkeypatch: pytest.MonkeyPatch) -> None:
    _client(monkeypatch)
    with pytest.raises(ValueError, match="--before"):
        asyncio.run(
            channel_last(team="Platform", channel="General", before="yesterday", config=_cfg())
        )


def test_thread_returns_the_post_and_its_replies_in_order_tied_to_the_parent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client(
        monkeypatch,
        replies=[
            _post("r2", "later", "2026-12-01T12:00:00Z"),
            _post("r1", "first", "2026-12-01T11:00:00Z"),
        ],
    )
    chan = client.teams.by_team_id.return_value.channels.by_channel_id.return_value
    root = _post("m1", "question", "2026-12-01T10:00:00Z")
    root.reply_to_id = None
    chan.messages.by_chat_message_id.return_value.get = AsyncMock(return_value=root)
    payload = asyncio.run(
        channel_thread(team="Platform", channel="General", message_id="m1", config=_cfg())
    )
    assert payload["message"]["id"] == "m1"
    assert [r["id"] for r in payload["replies"]] == ["r1", "r2"]
    assert {r["parent_id"] for r in payload["replies"]} == {"m1"}
    text = "\n".join(format_channel_thread_human(payload))
    assert "question" in text and text.index("first") < text.index("later")


def test_thread_refuses_a_reply_id_and_names_the_parent(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client(monkeypatch)
    chan = client.teams.by_team_id.return_value.channels.by_channel_id.return_value
    reply = _post("r1", "x", "2026-12-01T11:00:00Z")
    reply.reply_to_id = "m1"
    chan.messages.by_chat_message_id.return_value.get = AsyncMock(return_value=reply)
    with pytest.raises(ValueError, match="m1"):
        asyncio.run(
            channel_thread(team="Platform", channel="General", message_id="r1", config=_cfg())
        )


def _attached(monkeypatch: pytest.MonkeyPatch, attachments: list[Any]) -> MagicMock:
    client = _client(monkeypatch)
    chan = client.teams.by_team_id.return_value.channels.by_channel_id.return_value
    post = _post("m1", "see file", "2026-12-01T10:00:00Z")
    post.reply_to_id = None
    post.attachments = attachments
    chan.messages.by_chat_message_id.return_value.get = AsyncMock(return_value=post)
    return client


def _file(aid: str, name: str, url: str | None) -> SimpleNamespace:
    return SimpleNamespace(
        id=aid,
        name=name,
        content_type="reference",
        content_url=url,
    )


def test_attachments_list_reports_name_and_downloadability(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _attached(
        monkeypatch,
        [_file("a1", "plan.pdf", "https://contoso.sharepoint.com/plan.pdf")],
    )
    payload = asyncio.run(
        channel_attachments_list(team="Platform", channel="General", message_id="m1", config=_cfg())
    )
    assert payload["message_id"] == "m1"
    assert [a["name"] for a in payload["attachments"]] == ["plan.pdf"]
    assert payload["attachments"][0]["downloadable"] is True


def test_download_all_saves_sanitized_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _attached(
        monkeypatch,
        [_file("a1", "../evil/plan.pdf", "https://contoso.sharepoint.com/plan.pdf")],
    )
    monkeypatch.setattr("blumkin.skills.chat.create_graph_client", lambda _cfg: MagicMock())
    monkeypatch.setattr(
        "blumkin.skills.chat._fetch_shared_item_bytes", AsyncMock(return_value=b"PDFDATA")
    )
    monkeypatch.setattr("blumkin.skills.chat._require_files_scope", lambda *_a, **_k: None)
    out = tmp_path / "dl"
    payload = asyncio.run(
        channel_attachments_download(
            team="Platform",
            channel="General",
            message_id="m1",
            out=str(out),
            download_all=True,
            config=_cfg(),
        )
    )
    saved = Path(payload["saved"][0]["saved_path"])
    assert saved.parent == out.resolve()
    assert saved.read_bytes() == b"PDFDATA"
    assert payload["saved"][0]["size"] == 7


def test_download_all_with_no_files_is_not_found(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _attached(monkeypatch, [])
    with pytest.raises(ChatAttachmentNotFoundError):
        asyncio.run(
            channel_attachments_download(
                team="Platform",
                channel="General",
                message_id="m1",
                out=str(tmp_path / "dl"),
                download_all=True,
                config=_cfg(),
            )
        )


def test_download_needs_exactly_one_selector(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="exactly one"):
        asyncio.run(
            channel_attachments_download(
                team="p",
                channel="c",
                message_id="m1",
                out=str(tmp_path),
                attachment_id="a1",
                download_all=True,
                config=_cfg(),
            )
        )


def test_posts_created_at_the_same_instant_are_neither_repeated_nor_skipped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    same = "2026-12-03T10:00:00Z"
    _client(
        monkeypatch,
        posts=[
            _post("a", "x", same),
            _post("b", "y", same),
            _post("c", "z", "2026-12-01T10:00:00Z"),
        ],
    )
    first = asyncio.run(channel_last(team="Platform", channel="General", n=1, config=_cfg()))
    assert [i["id"] for i in first["items"]] == ["b"]
    second = asyncio.run(
        channel_last(
            team="Platform", channel="General", n=1, before=first["next_before"], config=_cfg()
        )
    )
    assert [i["id"] for i in second["items"]] == ["a"]
    third = asyncio.run(
        channel_last(
            team="Platform", channel="General", n=5, before=second["next_before"], config=_cfg()
        )
    )
    assert [i["id"] for i in third["items"]] == ["c"]


def test_paging_past_the_scan_window_says_so_instead_of_ending_quietly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("blumkin.skills.channel._MAX_POST_PAGES", 1)
    client = _client(monkeypatch, posts=[_post("m5", "e", "2026-12-05T10:00:00Z")])
    chan = client.teams.by_team_id.return_value.channels.by_channel_id.return_value
    chan.messages.get = AsyncMock(
        return_value=SimpleNamespace(
            value=[_post("m5", "e", "2026-12-05T10:00:00Z")], odata_next_link="more"
        )
    )
    payload = asyncio.run(
        channel_last(
            team="Platform", channel="General", before="2026-12-05T10:00:00Z|m5", config=_cfg()
        )
    )
    assert payload["items"] == [] and payload["complete"] is False
    assert any("beyond" in note for note in payload["notes"])
    assert "note:" in "\n".join(format_channel_last_human(payload))


def test_the_before_hint_is_shell_quoted(monkeypatch: pytest.MonkeyPatch) -> None:
    _client(
        monkeypatch,
        posts=[
            _post("m2", "b", "2026-12-02 10:00:00+00:00"),
            _post("m1", "a", "2026-12-01T10:00:00Z"),
        ],
    )
    payload = asyncio.run(channel_last(team="Platform", channel="General", n=1, config=_cfg()))
    assert "--before '" in "\n".join(format_channel_last_human(payload))


def test_download_without_files_scopes_exits_with_the_share_url(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from blumkin.skills.errors import ChatAttachmentScopeError

    url = "https://contoso.sharepoint.com/plan.pdf"
    _attached(monkeypatch, [_file("a1", "plan.pdf", url)])
    monkeypatch.setattr("blumkin.skills.chat.create_graph_client", lambda _cfg: MagicMock())
    monkeypatch.setattr("blumkin.skills.chat.effective_scopes", lambda _cfg: ["Chat.Read"])
    cfg = cast(BlumkinConfig, SimpleNamespace(client_id="x", files_scopes=False))
    with pytest.raises(ChatAttachmentScopeError) as err:
        asyncio.run(
            channel_attachments_download(
                team="Platform",
                channel="General",
                message_id="m1",
                out=str(tmp_path / "out.pdf"),
                attachment_id="a1",
                config=cfg,
            )
        )
    assert url in str(err.value) and "files_scopes" in str(err.value)


def test_thread_warns_when_it_has_more_replies_than_were_read() -> None:
    text = "\n".join(
        format_channel_thread_human(
            {
                "team": {"name": "Platform"},
                "channel": {"name": "General"},
                "message": {"created": "t", "from_name": "Sam", "body_text": "q"},
                "replies": [],
                "complete": False,
            }
        )
    )
    assert "more replies than were read" in text and "(no replies)" in text


def test_attachment_formatters_show_files_skips_and_empty_results() -> None:
    listed = "\n".join(
        format_channel_attachments_human(
            {
                "message_id": "m1",
                "attachments": [
                    {"id": "a1", "name": "plan.pdf", "content_type": "reference"},
                    {"id": "a2", "name": "card", "skip_reason": "adaptive card"},
                ],
            }
        )
    )
    assert "plan.pdf" in listed and "not downloadable: adaptive card" in listed
    assert "(none)" in "\n".join(
        format_channel_attachments_human({"message_id": "m1", "attachments": []})
    )
    saved = "\n".join(
        format_channel_attachments_download_human(
            {
                "message_id": "m1",
                "saved": [{"name": "plan.pdf", "saved_path": "/tmp/plan.pdf"}],
                "skipped": [{"name": "card", "reason": "adaptive card"}],
            }
        )
    )
    assert "Saved 1 file(s)" in saved and "skipped 'card'" in saved


def test_a_bare_channel_attachments_command_is_a_usage_error() -> None:
    from click.testing import CliRunner

    from blumkin.cli import main

    result = CliRunner().invoke(main, ["channel", "attachments"])
    assert result.exit_code == 2
    assert "--team, --channel and --message-id are required" in result.output


@pytest.mark.parametrize(
    "cursor", ["2026-12-03T10:00:00Z|m4|junk", "2026-12-03T10:00:00Z|", "nope|m1"]
)
def test_a_malformed_cursor_is_refused(cursor: str, monkeypatch: pytest.MonkeyPatch) -> None:
    _client(monkeypatch)
    with pytest.raises(ValueError, match="--before"):
        asyncio.run(channel_last(team="Platform", channel="General", before=cursor, config=_cfg()))


def test_a_reply_id_that_graph_does_not_find_at_the_top_level_names_the_rule(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from msgraph.generated.models.o_data_errors.o_data_error import ODataError

    client = _client(monkeypatch)
    chan = client.teams.by_team_id.return_value.channels.by_channel_id.return_value
    missing = ODataError()
    missing.response_status_code = 404
    chan.messages.by_chat_message_id.return_value.get = AsyncMock(side_effect=missing)
    with pytest.raises(LookupError, match="not a reply's id"):
        asyncio.run(
            channel_thread(team="Platform", channel="General", message_id="r1", config=_cfg())
        )


def test_a_group_level_json_flag_reaches_the_download(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from click.testing import CliRunner

    from blumkin.cli import main

    seen: dict[str, Any] = {}

    async def fake(skill: str, args: dict[str, Any], **_k: Any) -> dict[str, Any]:
        seen["skill"] = skill
        return {"channel": {}, "message_id": "m1", "saved": [], "skipped": [], "team": {}}

    monkeypatch.setattr("blumkin.cli.run_skill", fake, raising=False)
    result = CliRunner().invoke(
        main,
        [
            "channel",
            "attachments",
            "--json",
            "download",
            "--team",
            "t",
            "--channel",
            "c",
            "--message-id",
            "m1",
            "--all",
            "--out",
            str(tmp_path),
        ],
    )
    assert seen["skill"] == "channel.attachments.download"
    assert json.loads(result.output)["message_id"] == "m1", result.output
