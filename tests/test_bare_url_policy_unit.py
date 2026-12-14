"""Bare URLs in html and markdown bodies are refused (issue #993)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import cast

import pytest

from blumkin.config import BlumkinConfig, MessagePolicyConfig
from blumkin.message_policy import validate_no_bare_urls_in_html
from blumkin.skills.chat import _compose_chat_body
from blumkin.skills.mail import append_mail_signature


def _cfg(**policy: bool) -> BlumkinConfig:
    return cast(
        BlumkinConfig,
        SimpleNamespace(
            message_policy=MessagePolicyConfig(**policy),
            account_type="work",
        ),
    )


def test_a_bare_url_in_html_text_is_refused() -> None:
    with pytest.raises(ValueError, match="bare URL 'https://dev.example.com/app'"):
        validate_no_bare_urls_in_html(
            "<ul><li>dev: https://dev.example.com/app</li></ul>", config=_cfg(), field_name="body"
        )


def test_the_message_names_both_fixes() -> None:
    with pytest.raises(ValueError) as caught:
        validate_no_bare_urls_in_html("<p>see http://x.example</p>", config=_cfg(), field_name="b")
    assert '<a href="URL">' in str(caught.value) and "[label](URL)" in str(caught.value)


@pytest.mark.parametrize(
    "markup",
    [
        '<p><a href="https://x.example/a">https://x.example/a</a></p>',  # URL as link text
        '<p><a href="https://x.example/a">the app</a></p>',
        '<p><img src="https://x.example/i.png" alt="i"></p>',  # attribute value only
        '<p title="https://x.example">hello</p>',
        "<pre><code>curl https://x.example</code></pre>",
        "<p>no links here, just text</p>",
        "<p>a &lt; b and name@example.com</p>",
    ],
)
def test_linked_code_and_attribute_urls_pass(markup: str) -> None:
    validate_no_bare_urls_in_html(markup, config=_cfg(), field_name="body")


def test_a_url_after_a_link_is_still_found() -> None:
    markup = '<p><a href="https://a.example">a</a> and https://b.example</p>'
    with pytest.raises(ValueError, match="https://b.example"):
        validate_no_bare_urls_in_html(markup, config=_cfg(), field_name="body")


def test_the_rule_can_be_switched_off() -> None:
    validate_no_bare_urls_in_html(
        "<p>https://x.example</p>",
        config=_cfg(forbid_bare_urls_in_formatted=False),
        field_name="body",
    )


def test_a_markdown_chat_body_with_a_bare_url_is_refused() -> None:
    with pytest.raises(ValueError, match="bare URL"):
        _compose_chat_body("see https://x.example/app", "markdown", config=_cfg())


def test_a_markdown_chat_body_with_a_link_passes() -> None:
    content, kind = _compose_chat_body(
        "see [the app](https://x.example/app)", "markdown", config=_cfg()
    )
    assert kind == "markdown" and 'href="https://x.example/app"' in content


def test_an_html_chat_body_with_a_bare_url_is_refused() -> None:
    with pytest.raises(ValueError, match="bare URL"):
        _compose_chat_body("<p>https://x.example</p>", "html", config=_cfg())


def test_a_plain_text_chat_body_is_out_of_scope() -> None:
    content, kind = _compose_chat_body("see https://x.example/app", "text", config=_cfg())
    assert kind == "text" and "https://x.example/app" in content


def test_an_html_mail_body_with_a_bare_url_is_refused() -> None:
    with pytest.raises(ValueError, match="bare URL"):
        append_mail_signature(
            "<p>https://x.example</p>", body_type="html", config=_cfg(), no_signature=True
        )


def test_a_url_split_by_an_inline_tag_is_still_found() -> None:
    with pytest.raises(ValueError, match="bare URL"):
        validate_no_bare_urls_in_html(
            "<p>https://<b>example.com</b>/x</p>", config=_cfg(), field_name="body"
        )


def test_two_paragraphs_do_not_join_into_a_url() -> None:
    validate_no_bare_urls_in_html(
        "<p>see https://</p><p>example.com is not a url</p>", config=_cfg(), field_name="body"
    )


def test_the_default_markdown_mail_body_is_checked_after_rendering() -> None:
    from blumkin.skills.mail import resolve_mail_body

    cfg = _cfg()
    content, label, _graph = resolve_mail_body(
        body="see https://x.example/app", body_file=None, body_type=None, config=cfg
    )
    with pytest.raises(ValueError, match="bare URL"):
        append_mail_signature(content, body_type=label, config=cfg, no_signature=True)


@pytest.mark.parametrize(
    "markup", ["<p><a>https://x.example</a></p>", '<p><a href="">https://x.example</a></p>']
)
def test_an_anchor_without_a_destination_does_not_hide_its_url(markup: str) -> None:
    with pytest.raises(ValueError, match="bare URL"):
        validate_no_bare_urls_in_html(markup, config=_cfg(), field_name="body")


def test_an_anchor_without_a_destination_does_not_split_a_url() -> None:
    with pytest.raises(ValueError, match="bare URL"):
        validate_no_bare_urls_in_html(
            "<p>https://<a>example.com</a></p>", config=_cfg(), field_name="body"
        )


def test_list_items_and_table_cells_do_not_join_into_a_url() -> None:
    validate_no_bare_urls_in_html(
        "<ul><li>https://</li><li>example.com</li></ul>"
        "<table><tr><td>https://</td><td>example.com</td></tr></table>",
        config=_cfg(),
        field_name="body",
    )
