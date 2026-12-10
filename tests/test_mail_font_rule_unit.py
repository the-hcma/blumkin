"""Outbound mail is built in one effective font, and a body cannot declare another (#925)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from msgraph.generated.models.body_type import BodyType

from blumkin.config import (
    DEFAULT_FONT_NAME,
    DEFAULT_FONT_SIZE,
    BlumkinConfig,
    PreferencesConfig,
    load_config,
)
from blumkin.skills.mail import (
    _resolve_comment,
    append_mail_signature,
    mail_draft,
    mail_update_draft,
    resolve_mail_body,
)

_DEFAULT_WRAP = f'<div style="font-family:{DEFAULT_FONT_NAME};font-size:{DEFAULT_FONT_SIZE}pt">'


def _config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str = "") -> BlumkinConfig:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        "\n".join(
            [
                text,
                "[profiles.default]",
                'client_id = "abc"',
                "[profiles.default.mail.signature]",
                "enabled = true",
                'name = "Ada Example"',
                "",
            ]
        )
    )
    return load_config()


def _compose(cfg: BlumkinConfig, body: str = "Hello there") -> str:
    content, label, _ = resolve_mail_body(body=body, body_type="markdown", config=cfg)
    return append_mail_signature(content, body_type=label, config=cfg)


def test_the_default_font_is_calibri_11() -> None:
    assert (DEFAULT_FONT_NAME, DEFAULT_FONT_SIZE) == ("Calibri", 11)
    prefs = PreferencesConfig()
    assert (prefs.effective_font_name, prefs.effective_font_size) == ("Calibri", 11)


def test_with_no_font_configured_the_message_is_built_in_the_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _config(tmp_path, monkeypatch)
    result = _compose(cfg)
    assert result.startswith(f"{_DEFAULT_WRAP}<p>Hello there</p></div>")
    assert result.count("font-family:Calibri;font-size:11pt") == 2  # the body and the signature


@pytest.mark.parametrize(
    "text",
    [
        '[preferences]\nfont_name = "Verdana"\nfont_size = 12\n',
        '[profiles.default.preferences]\nfont_name = "Verdana"\nfont_size = 12\n',
    ],
    ids=["top-level", "profile-level"],
)
def test_a_configured_font_wins_over_the_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    if "profiles.default.preferences" in text:
        # a table header must come after [profiles.default]; the helper puts `text` first
        cfg = _config(tmp_path, monkeypatch)
        (tmp_path / "config.toml").write_text((tmp_path / "config.toml").read_text() + "\n" + text)
        cfg = load_config()
    else:
        cfg = _config(tmp_path, monkeypatch, text)
    result = _compose(cfg)
    assert result.count("font-family:Verdana;font-size:12pt") == 2
    assert "Calibri" not in result


def test_a_body_that_declares_another_family_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _config(tmp_path, monkeypatch)
    body = '<p style="font-family:Arial">Hello</p>'
    content, label, _ = resolve_mail_body(body=body, body_type="html", config=cfg)
    with pytest.raises(ValueError) as caught:
        append_mail_signature(content, body_type=label, config=cfg)
    message = str(caught.value)
    assert "font family Arial" in message
    assert "built in Calibri" in message
    assert "require_configured_mail_font" in message


@pytest.mark.parametrize(
    "css",
    ["p{font-family:Arial}", "p { font-size: 14pt }", "body{font:12px Arial}"],
)
def test_a_font_set_in_a_style_block_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, css: str
) -> None:
    cfg = _config(tmp_path, monkeypatch)
    body = f"<style>{css}</style><p>Hi</p>"
    content, label, _ = resolve_mail_body(body=body, body_type="html", config=cfg)
    with pytest.raises(ValueError, match=r"<style> block.*require_configured_mail_font"):
        append_mail_signature(content, body_type=label, config=cfg)


def test_a_style_block_without_a_font_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _config(tmp_path, monkeypatch)
    body = "<style>p{color:#333;margin:0}</style><p>Hi</p>"
    content, label, _ = resolve_mail_body(body=body, body_type="html", config=cfg)
    assert "Hi" in append_mail_signature(content, body_type=label, config=cfg)


def test_a_body_that_declares_another_size_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _config(tmp_path, monkeypatch)
    body = '<p style="font-size:14pt">Hello</p>'
    content, label, _ = resolve_mail_body(body=body, body_type="html", config=cfg)
    with pytest.raises(ValueError, match=r"font size 14pt.*built in 11pt"):
        append_mail_signature(content, body_type=label, config=cfg)


def test_the_effective_font_declared_in_the_body_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _config(tmp_path, monkeypatch)
    body = "<p style=\"font-family:'Calibri', sans-serif;font-size:14.6667px\">Hello</p>"
    content, label, _ = resolve_mail_body(body=body, body_type="html", config=cfg)
    assert "Hello" in append_mail_signature(content, body_type=label, config=cfg)


def test_a_body_with_no_font_declaration_is_wrapped_and_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _config(tmp_path, monkeypatch)
    content, label, _ = resolve_mail_body(body="<p>Hello</p>", body_type="html", config=cfg)
    assert content == f"{_DEFAULT_WRAP}<p>Hello</p></div>"
    assert "Hello" in append_mail_signature(content, body_type=label, config=cfg)


def test_the_rule_can_be_switched_off(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _config(tmp_path, monkeypatch)
    (tmp_path / "config.toml").write_text(
        (tmp_path / "config.toml").read_text()
        + "\n[profiles.default.message_policy]\nrequire_configured_mail_font = false\n"
    )
    cfg = load_config()
    body = '<p style="font-family:Arial;font-size:14pt">Hello</p>'
    content, label, _ = resolve_mail_body(body=body, body_type="html", config=cfg)
    assert "Arial" in append_mail_signature(content, body_type=label, config=cfg)


def test_an_empty_body_stays_empty(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _config(tmp_path, monkeypatch)
    content, _label, _ = resolve_mail_body(body="", body_type="html", config=cfg)
    assert content == ""


def test_reply_and_forward_text_is_built_in_the_effective_font(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _config(tmp_path, monkeypatch)
    monkeypatch.setattr("blumkin.skills.mail.load_config", lambda: cfg)
    comment, markup = _resolve_comment(body="Thanks", body_file=None, body_type=None, config=cfg)
    assert comment == ""
    assert markup.startswith(f"{_DEFAULT_WRAP}<p>Thanks</p></div>")
    with pytest.raises(ValueError, match="font family Arial"):
        _resolve_comment(
            body='<p style="font-family:Arial">x</p>',
            body_file=None,
            body_type="html",
            config=cfg,
        )


def _graph(monkeypatch: pytest.MonkeyPatch, cfg: BlumkinConfig) -> MagicMock:
    client = MagicMock()
    client.me.messages.post = AsyncMock(return_value=SimpleNamespace(id="d1", subject="S"))
    existing = SimpleNamespace(
        id="d1",
        is_draft=True,
        subject="S",
        body=SimpleNamespace(content_type=BodyType.Html, content="<p>old</p>"),
        to_recipients=[],
    )
    handle = client.me.messages.by_message_id.return_value
    handle.get = AsyncMock(return_value=existing)
    handle.patch = AsyncMock(return_value=existing)
    handle.attachments.get = AsyncMock(return_value=SimpleNamespace(value=[]))
    monkeypatch.setattr("blumkin.skills.mail.create_graph_client", lambda _cfg: client)
    monkeypatch.setattr("blumkin.skills.mail.load_config", lambda: cfg)
    return client


def test_draft_and_update_draft_build_in_the_effective_font(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _config(tmp_path, monkeypatch)
    client = _graph(monkeypatch, cfg)
    asyncio.run(mail_draft(to="a@example.com", subject="S", body="Hello", config=cfg))
    posted = client.me.messages.post.await_args.args[0]
    assert posted.body.content.startswith(f"{_DEFAULT_WRAP}<p>Hello</p></div>")
    asyncio.run(mail_update_draft(draft_id="d1", body="Edited", config=cfg))
    patched = client.me.messages.by_message_id.return_value.patch.await_args.args[0]
    assert patched.body.content.startswith(f"{_DEFAULT_WRAP}<p>Edited</p></div>")
    with pytest.raises(ValueError, match="require_configured_mail_font"):
        asyncio.run(
            mail_draft(
                to="a@example.com",
                subject="S",
                body='<p style="font-size:20pt">Big</p>',
                body_type="html",
                config=cfg,
            )
        )


def test_quoted_history_is_not_linted_or_rewritten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the new text is composed here; the quoted original is placed below it untouched."""
    from blumkin.skills.mail import _markup_above_existing

    cfg = _config(tmp_path, monkeypatch)
    quote = '<div id="divRplyFwdMsg"><p style="font-family:Arial;font-size:9pt">old text</p></div>'
    _comment, markup = _resolve_comment(body="Reply", body_file=None, body_type=None, config=cfg)
    merged = _markup_above_existing(markup, quote)
    assert merged.endswith(quote)
    assert merged.startswith(f"{_DEFAULT_WRAP}<p>Reply</p></div>")


def test_even_the_effective_font_in_a_style_block_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _config(tmp_path, monkeypatch)
    body = "<style>p{font-family:Calibri}</style><p>Hi</p>"
    content, label, _ = resolve_mail_body(body=body, body_type="html", config=cfg)
    with pytest.raises(ValueError, match="<style> block"):
        append_mail_signature(content, body_type=label, config=cfg)


def test_the_html_companion_of_a_text_body_is_built_in_the_effective_font(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from blumkin.skills.mail import render_plain_text_email

    cfg = _config(tmp_path, monkeypatch)
    assert render_plain_text_email("Hello", cfg).startswith(f"{_DEFAULT_WRAP}<p>Hello</p>")
    assert render_plain_text_email("Hello") == "<p>Hello</p>"


@pytest.mark.parametrize(
    "style", ["font-family:initial", "font-size:revert", "font:initial"], ids=lambda s: s
)
def test_a_reset_to_the_client_default_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, style: str
) -> None:
    cfg = _config(tmp_path, monkeypatch)
    body = f'<p style="{style}">Hi</p>'
    content, label, _ = resolve_mail_body(body=body, body_type="html", config=cfg)
    with pytest.raises(ValueError, match=r"resets the font.*require_configured_mail_font"):
        append_mail_signature(content, body_type=label, config=cfg)


@pytest.mark.parametrize(
    "style",
    ["font:large Arial", "font:small-caption", "font-family:Arial !important;font-family:Calibri"],
    ids=["keyword-size", "system-font", "important-wins"],
)
def test_a_font_that_renders_differently_than_it_reads_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, style: str
) -> None:
    cfg = _config(tmp_path, monkeypatch)
    content, label, _ = resolve_mail_body(
        body=f'<p style="{style}">Hi</p>', body_type="html", config=cfg
    )
    with pytest.raises(ValueError, match="require_configured_mail_font"):
        append_mail_signature(content, body_type=label, config=cfg)


def test_an_important_effective_font_beats_a_later_other_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _config(tmp_path, monkeypatch)
    style = "font-family:Calibri !important;font-family:Arial"
    content, label, _ = resolve_mail_body(
        body=f'<p style="{style}">Hi</p>', body_type="html", config=cfg
    )
    assert "Hi" in append_mail_signature(content, body_type=label, config=cfg)


def test_a_winning_inherit_takes_the_parents_font_not_the_earlier_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _config(tmp_path, monkeypatch)
    body = (
        '<div style="font-family:Arial"><p style="font-family:Calibri;font-family:inherit">'
        "Hello</p></div>"
    )
    content, label, _ = resolve_mail_body(body=body, body_type="html", config=cfg)
    with pytest.raises(ValueError, match="font family Arial"):
        append_mail_signature(content, body_type=label, config=cfg)


@pytest.mark.parametrize(
    "body",
    [
        "<style>p { font-family/**/: Arial; }</style><p>Hello</p>",
        '<p style="font-family/**/:Arial">Hello</p>',
    ],
    ids=["style-block", "inline"],
)
def test_a_css_comment_does_not_hide_a_font(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str
) -> None:
    cfg = _config(tmp_path, monkeypatch)
    content, label, _ = resolve_mail_body(body=body, body_type="html", config=cfg)
    with pytest.raises(ValueError, match="require_configured_mail_font"):
        append_mail_signature(content, body_type=label, config=cfg)


def test_important_with_a_space_after_the_bang_still_wins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _config(tmp_path, monkeypatch)
    body = '<p style="font-size:18pt ! important;font-size:11pt">Hi</p>'
    content, label, _ = resolve_mail_body(body=body, body_type="html", config=cfg)
    with pytest.raises(ValueError, match="font size 18pt"):
        append_mail_signature(content, body_type=label, config=cfg)


@pytest.mark.parametrize(
    "body",
    [
        "<style>p{all:initial}</style><p>Hi</p>",
        '<p style="all:initial">Hi</p>',
        '<p style="all:revert">Hi</p>',
    ],
    ids=["style-block", "inline-initial", "inline-revert"],
)
def test_the_all_shorthand_cannot_reset_the_font(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str
) -> None:
    cfg = _config(tmp_path, monkeypatch)
    content, label, _ = resolve_mail_body(body=body, body_type="html", config=cfg)
    with pytest.raises(ValueError, match="require_configured_mail_font"):
        append_mail_signature(content, body_type=label, config=cfg)


def test_a_family_that_differs_only_by_a_space_is_a_different_family(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _config(tmp_path, monkeypatch)
    body = "<p style=\"font-family:'Cali bri'\">Hello</p>"
    content, label, _ = resolve_mail_body(body=body, body_type="html", config=cfg)
    with pytest.raises(ValueError, match="font family Cali bri"):
        append_mail_signature(content, body_type=label, config=cfg)


def test_many_unclosed_css_comments_are_scanned_in_linear_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    cfg = _config(tmp_path, monkeypatch)
    body = "<style>" + "/*" * 100_000 + "</style><p>Hello</p>"
    content, label, _ = resolve_mail_body(body=body, body_type="html", config=cfg)
    started = time.monotonic()
    append_mail_signature(content, body_type=label, config=cfg)
    assert time.monotonic() - started < 2.0
