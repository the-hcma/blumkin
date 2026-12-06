"""A plain-text chat or channel body that holds HTML tags is refused at draft time (issue #875)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import MagicMock

import pytest

from blumkin.config import BlumkinConfig, MessagePolicyConfig
from blumkin.skills.channel import (
    channel_draft,
    channel_edit_draft,
    format_channel_draft_human,
    format_channel_edit_draft_human,
)
from blumkin.skills.chat import (
    _compose_chat_body,
    body_type_line,
    chat_draft,
    chat_edit_draft,
    format_draft_human,
    format_edit_draft_human,
)

_HINT = r"--body-type html"


def _cfg(tmp_path: Path, *, html_rule: bool = True) -> BlumkinConfig:
    config_dir = tmp_path / "cfg"
    config_dir.mkdir(exist_ok=True)
    return cast(
        BlumkinConfig,
        SimpleNamespace(
            client_id="x",
            compose_state_path=tmp_path / "compose_state.json",
            config_dir=config_dir,
            message_policy=MessagePolicyConfig(forbid_html_in_text=html_rule),
            preferences=SimpleNamespace(confirm_cooldown_seconds=20),
            wo1162425_scopes=True,
        ),
    )


@pytest.fixture(autouse=True)
def _no_graph(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every refusal here happens before Graph is reached: any client use is a failure."""
    forbidden = MagicMock(side_effect=AssertionError("no Graph call before the body is checked"))
    monkeypatch.setattr("blumkin.skills.chat.create_graph_client", forbidden)
    monkeypatch.setattr("blumkin.skills.channel.create_graph_client", forbidden)


@pytest.mark.parametrize(
    "body",
    [
        "<p>hello</p>",
        "see <b>this</b>",
        "line<br>two",
        "line<br/>two",
        '<a href="https://example.com">link</a>',
        "<ul><li>one</li></ul>",
        "<PRE>x</PRE>",
        '<div class="x">y</div>',
        "<code>x</code>",
        "<h1>Title</h1>",
        "closing only</p>",
        "</a>",
        'line<br title="a < b">two',
        '<img alt="<3" src="image.png">',
        "<a title='x > y' href='https://e.example'>l</a>",
    ],
)
def test_a_text_body_with_html_tags_is_refused_with_the_fix(tmp_path: Path, body: str) -> None:
    with pytest.raises(ValueError, match=_HINT):
        _compose_chat_body(body, None, config=_cfg(tmp_path))


@pytest.mark.parametrize(
    "body",
    [
        "a < b and c > d",
        "mail me <name@example.com>",
        "<name@example.com> wrote",
        "x<y>z",
        "if (a<b) {}",
        "5 <3 you",
        "<a@example.com>",
        '<at id="0">Sam</at> hello',
    ],
)
def test_a_less_than_sign_or_an_email_in_angle_brackets_is_not_a_tag(
    tmp_path: Path, body: str
) -> None:
    content, kind = _compose_chat_body(body, "text", config=_cfg(tmp_path))
    assert kind == "text" and content == body


def test_the_same_body_is_accepted_as_html_or_markdown(tmp_path: Path) -> None:
    content, kind = _compose_chat_body("<p>hello</p>", "html", config=_cfg(tmp_path))
    assert kind == "html" and "hello" in content
    _compose_chat_body("<b>hi</b> there", "markdown", config=_cfg(tmp_path))


def test_the_refusal_names_the_tag_and_every_way_out(tmp_path: Path) -> None:
    with pytest.raises(ValueError) as err:
        _compose_chat_body("<p>hello</p>", None, config=_cfg(tmp_path))
    text = str(err.value)
    assert "<p>" in text and "--body-type html" in text and "markdown" in text
    assert "remove the tags" in text and "forbid_html_in_text = false" in text


def test_the_rule_can_be_switched_off_for_the_profile(tmp_path: Path) -> None:
    content, _ = _compose_chat_body("use the <b> tag", None, config=_cfg(tmp_path, html_rule=False))
    assert content == "use the <b> tag"


def test_chat_draft_refuses_html_text_before_anything_is_stored(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    with pytest.raises(ValueError, match=_HINT):
        asyncio.run(chat_draft(chat_id="chat-1", text="<p>hi</p>", config=cfg))
    assert not (tmp_path / "compose_state.json").exists()


def test_chat_edit_draft_refuses_html_text(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match=_HINT):
        asyncio.run(
            chat_edit_draft(
                chat_id="chat-1", message_id="m1", text="<b>x</b>", config=_cfg(tmp_path)
            )
        )


def test_channel_draft_refuses_html_text(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match=_HINT):
        asyncio.run(channel_draft(team="P", channel="G", text="<p>hi</p>", config=_cfg(tmp_path)))


def test_channel_edit_draft_refuses_html_text(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match=_HINT):
        asyncio.run(
            channel_edit_draft(
                team="P", channel="G", message_id="m1", text="<i>x</i>", config=_cfg(tmp_path)
            )
        )


def test_every_draft_says_which_body_type_it_will_send() -> None:
    assert body_type_line(None) == "  body type: text (sent as plain text)"
    assert body_type_line("text") == "  body type: text (sent as plain text)"
    assert body_type_line("html") == "  body type: html (sent as HTML)"
    assert body_type_line("markdown") == "  body type: markdown (sent as HTML)"

    chat = format_draft_human({"draft": {"id": "d", "chat_id": "c", "text": "hi"}})
    assert "  body type: text (sent as plain text)" in chat
    chat_html = format_draft_human(
        {"draft": {"id": "d", "chat_id": "c", "text": "x", "body_type": "html"}}
    )
    assert "  body type: html (sent as HTML)" in chat_html
    edit = format_edit_draft_human({"draft": {"id": "d", "text": "hi", "body_type": "text"}})
    assert "  body type: text (sent as plain text)" in edit
    channel = format_channel_draft_human(
        {"audience": {}, "draft": {"id": "d", "text": "hi", "body_type": "html"}}
    )
    assert "  body type: html (sent as HTML)" in channel
    channel_edit = format_channel_edit_draft_human(
        {"current": {"body_text": "a"}, "draft": {"id": "d", "text": "b", "body_type": "text"}}
    )
    assert "  body type: text (sent as plain text)" in channel_edit


@pytest.mark.parametrize(
    "body", ["<p>hi</p> @[Sam Rivera]", "@[Sam Rivera] <b>x</b>", "<p>hi</p> @[channel]"]
)
def test_a_body_with_a_mention_is_refused_before_any_lookup(tmp_path: Path, body: str) -> None:
    """The directory, team and channel lookups would reach Graph: the tag hint comes first."""
    cfg = _cfg(tmp_path)
    with pytest.raises(ValueError, match=_HINT):
        asyncio.run(chat_draft(chat_id="chat-1", text=body, config=cfg))
    with pytest.raises(ValueError, match=_HINT):
        asyncio.run(channel_draft(team="P", channel="G", text=body, config=cfg))


def test_a_stored_text_draft_with_tags_is_refused_when_it_is_sent(tmp_path: Path) -> None:
    """A draft saved before the rule, or while it was off, is checked again at send and edit."""
    from blumkin.skills.chat import _chat_item_body

    draft = {"body_type": "text", "text": "<p>hi</p>"}
    with pytest.raises(ValueError, match=_HINT):
        _chat_item_body(draft, config=_cfg(tmp_path))
    assert _chat_item_body(draft, config=_cfg(tmp_path, html_rule=False)).content == "<p>hi</p>"
    plain = _chat_item_body({"body_type": "text", "text": "a < b"}, config=_cfg(tmp_path))
    assert plain.content == "a < b"


def test_a_stored_channel_text_draft_with_tags_is_refused_when_it_is_sent(tmp_path: Path) -> None:
    from blumkin.skills.channel import _draft_body

    draft = {"body_type": "text", "text": "<b>hi</b>"}
    with pytest.raises(ValueError, match=_HINT):
        _draft_body(_cfg(tmp_path), draft)
    assert _draft_body(_cfg(tmp_path, html_rule=False), draft).content == "<b>hi</b>"
