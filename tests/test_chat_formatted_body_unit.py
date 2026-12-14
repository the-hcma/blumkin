"""Formatted (Markdown/HTML) chat bodies and the cramped plain-text lint (issue #848)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from msgraph.generated.models.body_type import BodyType

from blumkin.config import BlumkinConfig, MessagePolicyConfig, load_config
from blumkin.message_policy import (
    fence_indented_code,
    sanitize_chat_html,
    validate_link_lists_have_formatting,
    validate_structured_chat_has_formatting,
)
from blumkin.providers.google.chat import chat_draft as google_chat_draft
from blumkin.skills.chat import (
    chat_draft,
    chat_edit,
    chat_edit_draft,
    chat_send,
    format_draft_human,
)

_STRUCTURED = "Plan:\n\n- step one\n- step two\n\nThanks"
_CHAT = {"chat_type": "oneOnOne", "id": "chat-1", "members": ["Sam Rivera"], "topic": None}


def _cfg(tmp_path: Path, **policy: bool) -> BlumkinConfig:
    return cast(
        BlumkinConfig,
        SimpleNamespace(
            client_id="x",
            compose_state_path=tmp_path / "compose_state.json",
            message_policy=MessagePolicyConfig(**policy),
            preferences=SimpleNamespace(confirm_cooldown_seconds=20),
            wo1162425_scopes=True,
        ),
    )


def _one_chat(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_find(*, with_name: str, config=None) -> dict[str, Any]:
        return {"items": [_CHAT], "partial": False, "query": with_name, "skipped": 0}

    monkeypatch.setattr("blumkin.skills.chat.chat_find", fake_find)


def _client(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    client = MagicMock()
    reply = SimpleNamespace(
        id="m1",
        body=SimpleNamespace(content="x", content_type="html"),
        created_date_time=None,
        from_=None,
    )
    client.me.chats.by_chat_id.return_value.messages.post = AsyncMock(return_value=reply)
    client.me.chats.by_chat_id.return_value.messages.by_chat_message_id.return_value.patch = (
        AsyncMock(return_value=reply)
    )
    monkeypatch.setattr("blumkin.skills.chat.create_graph_client", lambda _cfg: client)
    return client


# --- sanitizer


def test_sanitizer_keeps_the_teams_subset() -> None:
    markup = (
        "<h2>T</h2><p>a <strong>b</strong> <em>c</em></p>"
        "<ul><li>x</li></ul><pre><code>k</code></pre>"
    )
    assert sanitize_chat_html(markup) == markup


def test_sanitizer_drops_other_tags_but_keeps_their_text() -> None:
    assert sanitize_chat_html("<div><span>hi</span></div>") == "hi"


def test_sanitizer_drops_script_and_style_with_their_content() -> None:
    assert sanitize_chat_html("<p>a</p><script>alert(1)</script><style>p{}</style>") == "<p>a</p>"


@pytest.mark.parametrize(
    "markup",
    [
        "<head><title>T</title><body><p>Hello</p></body>",
        "<html><head><meta charset=utf-8><p>Hello</p>",
        "<head><title>T</title><p>Hello</p><body>",
    ],
)
def test_sanitizer_never_loses_the_body_to_an_unclosed_head(markup: str) -> None:
    assert sanitize_chat_html(markup) == "<p>Hello</p>"


def test_sanitizer_removes_attributes_except_a_safe_href() -> None:
    out = sanitize_chat_html(
        '<p onclick="x()" style="color:red"><a href="https://x.io" id="1">l</a></p>'
    )
    assert out == '<p><a href="https://x.io">l</a></p>'


@pytest.mark.parametrize("href", ["javascript:alert(1)", "data:text/html,x", "//evil.example"])
def test_sanitizer_drops_unsafe_links(href: str) -> None:
    assert sanitize_chat_html(f'<a href="{href}">x</a>') == "<a>x</a>"


def test_sanitizer_escapes_stray_markup_in_text_and_closes_open_tags() -> None:
    assert sanitize_chat_html("<p>1 < 2 &amp; <b>bold") == "<p>1 &lt; 2 &amp; <b>bold</b></p>"


# --- lint rule


@pytest.mark.parametrize(
    "text",
    [
        "Plan:\n\n- one\n- two",
        "Steps\n\n1. first\n2. second",
        "Intro\n\n# Heading\n\nbody",
        "Config:\n\n```\nkey = 1\n```",
        "Run this:\n\n    make build\n\ndone",
    ],
)
def test_structured_plain_text_is_refused(text: str, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="--body-type markdown"):
        validate_structured_chat_has_formatting(text, config=_cfg(tmp_path), body_type="text")


@pytest.mark.parametrize(
    "text",
    [
        "just a quick note",
        "line one\nline two\nline three",
        "- a lone list with no sections\n- second",
        "two paragraphs\n\nno markers here",
        "Hi Sam\n\nCan we talk at 3? Thanks - Henrique",
    ],
)
def test_short_or_unstructured_text_is_accepted(text: str, tmp_path: Path) -> None:
    validate_structured_chat_has_formatting(text, config=_cfg(tmp_path), body_type="text")


def test_formatted_body_types_skip_the_lint(tmp_path: Path) -> None:
    for kind in ("markdown", "html"):
        validate_structured_chat_has_formatting(_STRUCTURED, config=_cfg(tmp_path), body_type=kind)


def test_the_lint_can_be_switched_off_per_profile(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, require_formatting_for_structured_chat=False)
    validate_structured_chat_has_formatting(_STRUCTURED, config=cfg, body_type="text")


def test_the_rule_parses_from_the_profile_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        '[profiles.default]\nclient_id = "abc"\n'
        "[profiles.default.message_policy]\nrequire_formatting_for_structured_chat = false\n"
    )
    assert load_config().message_policy.require_formatting_for_structured_chat is False


def test_the_rule_defaults_on() -> None:
    assert MessagePolicyConfig().require_formatting_for_structured_chat is True


# --- draft, send and edit


def test_draft_rejects_structured_text_before_resolving_or_storing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _one_chat(monkeypatch)
    with pytest.raises(ValueError, match="--body-type markdown"):
        asyncio.run(chat_draft(with_name="Sam", text=_STRUCTURED, config=_cfg(tmp_path)))
    assert not (tmp_path / "compose_state.json").exists()


def test_markdown_draft_renders_html_and_shows_the_body_type(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _one_chat(monkeypatch)
    client = _client(monkeypatch)
    payload = asyncio.run(
        chat_draft(with_name="Sam", text=_STRUCTURED, body_type="markdown", config=_cfg(tmp_path))
    )
    draft = payload["draft"]
    assert draft["body_type"] == "markdown"
    assert "<ul><li>step one</li><li>step two</li></ul>" in draft["text"]
    assert "body type: markdown (sent as HTML)" in "\n".join(format_draft_human(payload))
    client.me.chats.by_chat_id.assert_not_called()  # composing sends nothing


def test_markdown_send_posts_an_html_body(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _one_chat(monkeypatch)
    client = _client(monkeypatch)
    cfg = _cfg(tmp_path)
    draft = asyncio.run(
        chat_draft(with_name="Sam", text="**hi** there", body_type="markdown", config=cfg)
    )
    asyncio.run(chat_send(draft_id=draft["draft"]["id"], config=cfg))
    sent = cast(Any, client.me.chats.by_chat_id.return_value.messages.post.await_args).args[0]
    assert sent.body.content_type == BodyType.Html
    assert sent.body.content == "<p><strong>hi</strong> there</p>"


def test_html_draft_is_sanitized(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _one_chat(monkeypatch)
    payload = asyncio.run(
        chat_draft(
            with_name="Sam",
            text='<p onclick="x()">hi</p><script>bad()</script>',
            body_type="html",
            config=_cfg(tmp_path),
        )
    )
    assert payload["draft"]["text"] == "<p>hi</p>"


def test_text_draft_is_unchanged_and_sent_as_text(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _one_chat(monkeypatch)
    client = _client(monkeypatch)
    cfg = _cfg(tmp_path)
    draft = asyncio.run(chat_draft(with_name="Sam", text="**not bold** <tag>", config=cfg))
    assert draft["draft"]["body_type"] == "text"
    assert draft["draft"]["text"] == "**not bold** <tag>"
    asyncio.run(chat_send(draft_id=draft["draft"]["id"], config=cfg))
    sent = cast(Any, client.me.chats.by_chat_id.return_value.messages.post.await_args).args[0]
    assert sent.body.content_type == BodyType.Text


def test_unknown_body_type_is_refused(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _one_chat(monkeypatch)
    with pytest.raises(ValueError, match="--body-type must be one of"):
        asyncio.run(chat_draft(with_name="Sam", text="hi", body_type="rtf", config=_cfg(tmp_path)))


def test_dash_rule_runs_on_the_rendered_body(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _one_chat(monkeypatch)
    with pytest.raises(ValueError, match="disallowed dash"):
        asyncio.run(
            chat_draft(
                with_name="Sam", text="a &mdash; b", body_type="markdown", config=_cfg(tmp_path)
            )
        )


def test_empty_after_formatting_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="no content once formatted"):
        asyncio.run(
            chat_edit_draft(
                chat_id="c",
                message_id="m",
                text="<script>x</script>",
                body_type="html",
                config=_cfg(tmp_path),
            )
        )


def test_edit_reformats_a_sent_message_in_place(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client = _client(monkeypatch)
    cfg = _cfg(tmp_path)
    draft = asyncio.run(
        chat_edit_draft(
            chat_id="c1", message_id="m1", text=_STRUCTURED, body_type="markdown", config=cfg
        )
    )
    assert draft["draft"]["body_type"] == "markdown"
    asyncio.run(chat_edit(draft_id=draft["draft"]["id"], config=cfg))
    patch = cast(
        Any,
        client.me.chats.by_chat_id.return_value.messages.by_chat_message_id.return_value.patch,
    ).await_args.args[0]
    assert patch.body.content_type == BodyType.Html
    assert "<ul>" in patch.body.content


def test_edit_draft_applies_the_structured_lint_to_text(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="--body-type markdown"):
        asyncio.run(
            chat_edit_draft(chat_id="c", message_id="m", text=_STRUCTURED, config=_cfg(tmp_path))
        )


def test_google_chat_refuses_a_formatted_body(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="Microsoft \\(Teams\\) profiles only"):
        asyncio.run(
            google_chat_draft(
                with_name="Sam", text="hi", body_type="markdown", config=_cfg(tmp_path)
            )
        )


def test_markdown_keeps_an_indented_block_as_code(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _one_chat(monkeypatch)
    payload = asyncio.run(
        chat_draft(
            with_name="Sam",
            text="Run this:\n\n    if True:\n        print(1)\n\ndone",
            body_type="markdown",
            config=_cfg(tmp_path),
        )
    )
    assert "<pre><code>if True:\n    print(1)</code></pre>" in payload["draft"]["text"]


def test_markdown_tables_keep_their_cells() -> None:
    from blumkin.skills.chat import _compose_chat_body

    cfg = cast(Any, SimpleNamespace(message_policy=MessagePolicyConfig()))
    body, _ = _compose_chat_body(
        "| Name | Count |\n| --- | --- |\n| Sam | 2 |", "markdown", config=cfg
    )
    assert "<td>Sam</td><td>2</td>" in body and "<th>Name</th>" in body


@pytest.mark.parametrize(
    "markup", ["<p></p>", "<p><script>x</script></p>", "<p>&nbsp;</p>", "<b> </b>"]
)
def test_html_with_no_visible_text_is_refused(markup: str, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="no content once formatted"):
        asyncio.run(
            chat_edit_draft(
                chat_id="c", message_id="m", text=markup, body_type="html", config=_cfg(tmp_path)
            )
        )


def test_an_existing_fence_with_an_indented_line_is_left_alone() -> None:
    text = "```\nx\n\n    y\n```\n\nafter"
    assert fence_indented_code(text) == text


def test_an_indented_list_continuation_stays_prose() -> None:
    text = "1. item\n\n    more text\n2. b"
    assert fence_indented_code(text) == text


def test_an_indented_block_after_a_paragraph_is_fenced() -> None:
    assert fence_indented_code("Run:\n\n    make\n\ndone") == "Run:\n\n```\nmake\n```\n\ndone"


def test_blank_lines_inside_an_indented_block_keep_it_one_block() -> None:
    assert fence_indented_code("    a\n\n    b") == "```\na\n\nb\n```"


def test_a_tilde_fence_is_left_alone() -> None:
    text = "~~~\nx\n\n    y\n~~~"
    assert fence_indented_code(text) == text


def test_an_indented_block_holding_a_fence_line_is_left_as_written() -> None:
    text = "Run:\n\n    ```bash\n    ls\n\nafter"
    assert fence_indented_code(text) == "Run:\n\n    ```bash\n    ls\n\nafter"


# --- bare link lists (issue #986)

_LINKS = (
    "Intro line.\n\nDev: https://example.com/a-long-link\n\n"
    "Prod: https://example.com/another-long-link\n\nClosing line."
)


def test_two_bare_links_in_a_text_body_are_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="require_formatting_for_link_lists"):
        validate_link_lists_have_formatting(_LINKS, config=_cfg(tmp_path), body_type="text")


@pytest.mark.parametrize(
    "text",
    [
        "See https://example.com/only-one for details.",
        "Dev: https://example.com/a\n\nno second link here",
        "no links at all",
    ],
)
def test_one_link_or_none_is_accepted(text: str, tmp_path: Path) -> None:
    validate_link_lists_have_formatting(text, config=_cfg(tmp_path), body_type="text")


def test_links_without_spaces_between_them_still_count_as_two(tmp_path: Path) -> None:
    text = "Links: (https://one.example/a),(https://two.example/b)"
    with pytest.raises(ValueError, match="two or more bare links"):
        validate_link_lists_have_formatting(text, config=_cfg(tmp_path), body_type="text")


def test_an_incomplete_scheme_is_not_a_link(tmp_path: Path) -> None:
    text = "Use http://, https://. or https://real.example/page for it"
    validate_link_lists_have_formatting(text, config=_cfg(tmp_path), body_type="text")


@pytest.mark.parametrize(
    "text",
    [
        "Dev:https://a.example\nProd:https://b.example",
        "-https://a.example\n-https://b.example",
        "1.https://a.example\n2.https://b.example",
        "*https://a.example *https://b.example",
        "https://a.example,https://b.example",
        "https://a.example;https://b.example",
    ],
)
def test_links_after_a_colon_a_list_marker_or_a_plain_separator_still_count(
    text: str, tmp_path: Path
) -> None:
    with pytest.raises(ValueError, match="two or more bare links"):
        validate_link_lists_have_formatting(text, config=_cfg(tmp_path), body_type="text")


def test_a_non_breaking_space_separates_two_links_even_after_a_query(tmp_path: Path) -> None:
    text = "https://a.example?x=1\u00a0https://b.example"
    with pytest.raises(ValueError, match="two or more bare links"):
        validate_link_lists_have_formatting(text, config=_cfg(tmp_path), body_type="text")


@pytest.mark.parametrize(
    "text",
    [
        "Use http://? or https://real.example",
        "e.g. https://\u2026 vs https://real.example",
        "paths like https:///x and https://-y then https://real.example",
    ],
)
def test_a_scheme_without_a_host_is_not_a_link(text: str, tmp_path: Path) -> None:
    validate_link_lists_have_formatting(text, config=_cfg(tmp_path), body_type="text")


def test_bracketed_links_with_a_query_on_the_first_still_count_as_two(tmp_path: Path) -> None:
    text = "Links: (https://one.example/a?x=1),(https://two.example/b)"
    with pytest.raises(ValueError, match="two or more bare links"):
        validate_link_lists_have_formatting(text, config=_cfg(tmp_path), body_type="text")


def test_an_archive_style_link_with_a_url_in_its_path_is_one_link(tmp_path: Path) -> None:
    text = "Saved copy: https://web.archive.org/web/20250101000000/https://example.org/article"
    validate_link_lists_have_formatting(text, config=_cfg(tmp_path), body_type="text")


def test_ipv6_and_unicode_hosts_count_as_links(tmp_path: Path) -> None:
    for text in (
        "https://[2001:db8::1]/a https://[2001:db8::2]/b",
        "https://b\u00fccher.example/a and https://\u4f8b\u3048.example/b",
    ):
        with pytest.raises(ValueError, match="two or more bare links"):
            validate_link_lists_have_formatting(text, config=_cfg(tmp_path), body_type="text")


def test_a_link_inside_another_links_query_is_not_a_second_link(tmp_path: Path) -> None:
    text = "Open https://example.com/redirect?urls=https://one.example,https://two.example now"
    validate_link_lists_have_formatting(text, config=_cfg(tmp_path), body_type="text")


def test_formatted_body_types_and_the_opt_out_skip_the_link_check(tmp_path: Path) -> None:
    for kind in ("markdown", "html"):
        validate_link_lists_have_formatting(_LINKS, config=_cfg(tmp_path), body_type=kind)
    cfg = _cfg(tmp_path, require_formatting_for_link_lists=False)
    validate_link_lists_have_formatting(_LINKS, config=cfg, body_type="text")


def test_the_link_rule_parses_and_defaults_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert MessagePolicyConfig().require_formatting_for_link_lists is True
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        '[profiles.default]\nclient_id = "abc"\n'
        "[profiles.default.message_policy]\nrequire_formatting_for_link_lists = false\n"
    )
    assert load_config().message_policy.require_formatting_for_link_lists is False


def test_chat_draft_refuses_two_bare_links_and_accepts_them_as_markdown(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _one_chat(monkeypatch)
    with pytest.raises(ValueError, match="two or more bare links"):
        asyncio.run(chat_draft(with_name="Sam", text=_LINKS, config=_cfg(tmp_path)))
    assert not (tmp_path / "compose_state.json").exists()
    as_markdown = _LINKS.replace(
        "https://example.com/a-long-link", "[Dev](https://example.com/a)"
    ).replace("https://example.com/another-long-link", "[Prod](https://example.com/b)")
    _client(monkeypatch)
    payload = asyncio.run(
        chat_draft(with_name="Sam", text=as_markdown, body_type="markdown", config=_cfg(tmp_path))
    )
    assert payload["draft"]["body_type"] == "markdown"
