"""Outbound mail lint: one font, real paragraph spacing, no double signature."""

from __future__ import annotations

from pathlib import Path

import pytest

from blumkin.config import BlumkinConfig, ProviderConfigError, load_config
from blumkin.skills.mail import append_mail_signature, resolve_mail_body


def _config(tmp_path: Path, monkeypatch, *, extra: str = "") -> BlumkinConfig:
    # The tests here are about the consistency rule, so the configured-font rule (tested in
    # tests/test_mail_font_rule_unit.py) is off.
    header = "[profiles.default.message_policy]\n"
    off = "require_configured_mail_font = false\n"
    extra = (
        extra.replace(header, header + off, 1) if header in extra else extra + f"\n{header}{off}"
    )
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        "\n".join(
            [
                "[profiles.default]",
                'client_id = "abc"',
                "[profiles.default.mail.signature]",
                "enabled = true",
                'name = "Ada Example"',
                'title = "Engineer"',
                "[profiles.default.preferences]",
                'font_name = "Calibri"',
                "font_size = 11",
                extra,
                "",
            ]
        )
    )
    return load_config()


def test_message_policy_parses_the_new_rules(tmp_path: Path, monkeypatch) -> None:
    cfg = _config(
        tmp_path,
        monkeypatch,
        extra="[profiles.default.message_policy]\nforbid_double_signature = false\n"
        "require_teams_link = false\nrequire_consistent_mail_format = false\n",
    )
    assert cfg.message_policy.forbid_double_signature is False
    assert cfg.message_policy.require_teams_link is False
    assert cfg.message_policy.require_consistent_mail_format is False
    assert cfg.message_policy.forbid_unicode_dashes is True


def test_message_policy_rules_default_to_on(tmp_path: Path, monkeypatch) -> None:
    cfg = _config(tmp_path, monkeypatch)
    assert cfg.message_policy.forbid_double_signature is True
    assert cfg.message_policy.require_teams_link is True
    assert cfg.message_policy.require_consistent_mail_format is True


def test_message_policy_rejects_a_non_boolean_new_rule(tmp_path: Path, monkeypatch) -> None:
    with pytest.raises(ProviderConfigError, match="require_teams_link must be a boolean"):
        _config(
            tmp_path,
            monkeypatch,
            extra='[profiles.default.message_policy]\nrequire_teams_link = "yes please"\n',
        )


def test_signature_is_wrapped_in_the_body_font(tmp_path: Path, monkeypatch) -> None:
    cfg = _config(tmp_path, monkeypatch)
    body, label, _ = resolve_mail_body(body="Hello there", body_type="markdown", config=cfg)
    result = append_mail_signature(body, body_type=label, config=cfg)
    assert result.count("font-family:Calibri;font-size:11pt") == 2
    assert result.index("Ada Example") > result.rindex("</p>")


def test_body_ending_in_the_configured_name_is_refused(tmp_path: Path, monkeypatch) -> None:
    cfg = _config(tmp_path, monkeypatch)
    body, label, _ = resolve_mail_body(
        body="Thanks for the time.\n\nAda Example", body_type="markdown", config=cfg
    )
    with pytest.raises(ValueError, match="already ends with a signature.*--no-signature"):
        append_mail_signature(body, body_type=label, config=cfg)


def test_body_ending_in_a_first_name_sign_off_is_refused(tmp_path: Path, monkeypatch) -> None:
    cfg = _config(tmp_path, monkeypatch)
    body, label, _ = resolve_mail_body(
        body="See you then.\n\nBest,\nAda", body_type="markdown", config=cfg
    )
    with pytest.raises(ValueError, match="already ends with a signature"):
        append_mail_signature(body, body_type=label, config=cfg)


def test_sign_off_is_allowed_when_the_signature_is_opted_out(tmp_path: Path, monkeypatch) -> None:
    cfg = _config(tmp_path, monkeypatch)
    body, label, _ = resolve_mail_body(
        body="See you then.\n\nBest,\nAda", body_type="markdown", config=cfg
    )
    assert append_mail_signature(body, body_type=label, config=cfg, no_signature=True) == body


def test_double_signature_rule_can_be_switched_off(tmp_path: Path, monkeypatch) -> None:
    cfg = _config(
        tmp_path,
        monkeypatch,
        extra="[profiles.default.message_policy]\nforbid_double_signature = false\n",
    )
    body, label, _ = resolve_mail_body(body="Hi\n\nAda Example", body_type="markdown", config=cfg)
    assert "Engineer" in append_mail_signature(body, body_type=label, config=cfg)


def test_a_mention_of_the_name_mid_body_is_not_a_signature(tmp_path: Path, monkeypatch) -> None:
    cfg = _config(tmp_path, monkeypatch)
    body, label, _ = resolve_mail_body(
        body="Ada Example will join the call.\n\nPlease confirm the time.\n\nThanks for the help.",
        body_type="markdown",
        config=cfg,
    )
    assert "Engineer" in append_mail_signature(body, body_type=label, config=cfg)


def test_html_body_mixing_font_families_is_refused(tmp_path: Path, monkeypatch) -> None:
    cfg = _config(tmp_path, monkeypatch)
    html = '<p style="font-family:Arial">One</p><p style="font-family:Georgia">Two</p>'
    with pytest.raises(ValueError, match="mixes font families"):
        append_mail_signature(html, body_type="html", config=cfg)


def test_html_body_mixing_font_sizes_is_refused(tmp_path: Path, monkeypatch) -> None:
    cfg = _config(tmp_path, monkeypatch)
    html = '<span style="font-size:10pt">One</span><span style="font-size:14pt">Two</span>'
    with pytest.raises(ValueError, match="mixes font sizes"):
        append_mail_signature(html, body_type="html", config=cfg)


def test_html_body_with_br_br_paragraph_breaks_is_refused(tmp_path: Path, monkeypatch) -> None:
    cfg = _config(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="consecutive <br> tags.*own <p>"):
        append_mail_signature("First<br><br>Second", body_type="html", config=cfg)


def test_a_word_ending_in_the_first_name_is_not_a_sign_off(tmp_path: Path, monkeypatch) -> None:
    cfg = _config(tmp_path, monkeypatch)
    body, label, _ = resolve_mail_body(body="We ship to Canada", body_type="markdown", config=cfg)
    assert "Engineer" in append_mail_signature(body, body_type=label, config=cfg)


@pytest.mark.parametrize("quote", ["'", "&quot;"])
def test_html_body_mixing_quoted_font_families_is_refused(
    tmp_path: Path, monkeypatch, quote: str
) -> None:
    cfg = _config(tmp_path, monkeypatch)
    html = (
        f'<p style="font-family:{quote}Arial{quote}">One</p>'
        f'<p style="font-family:{quote}Georgia{quote}">Two</p>'
    )
    with pytest.raises(ValueError, match="mixes font families"):
        append_mail_signature(html, body_type="html", config=cfg, no_signature=True)


def test_signature_template_with_its_own_fonts_is_not_refused(tmp_path: Path, monkeypatch) -> None:
    cfg = _config(tmp_path, monkeypatch)
    object.__setattr__(
        cfg.mail_signature,
        "html_template",
        '<span style="font-family:Arial;font-size:9pt">Ada</span><br><br>Example',
    )
    body, label, _ = resolve_mail_body(body="Hello", body_type="markdown", config=cfg)
    result = append_mail_signature(body, body_type=label, config=cfg)
    assert "font-size:9pt" in result


def test_body_and_signature_are_joined_without_br_br(tmp_path: Path, monkeypatch) -> None:
    cfg = _config(tmp_path, monkeypatch)
    body, label, _ = resolve_mail_body(body="Hello", body_type="markdown", config=cfg)
    result = append_mail_signature(body, body_type=label, config=cfg)
    assert "<br><br>" not in result
    assert "<div><br></div>" in result


def test_markdown_paragraphs_get_real_paragraph_spacing(tmp_path: Path, monkeypatch) -> None:
    cfg = _config(tmp_path, monkeypatch)
    body, label, _ = resolve_mail_body(body="First\n\nSecond", body_type="markdown", config=cfg)
    assert body.count("<p>") == 2
    assert (
        "<br><br>"
        not in append_mail_signature(body, body_type=label, config=cfg)
        .split("Ada Example")[0]
        .rsplit("</div>", 1)[0]
    )


def test_format_rule_can_be_switched_off(tmp_path: Path, monkeypatch) -> None:
    cfg = _config(
        tmp_path,
        monkeypatch,
        extra="[profiles.default.message_policy]\nrequire_consistent_mail_format = false\n",
    )
    assert append_mail_signature(
        "First<br><br>Second", body_type="html", config=cfg, no_signature=True
    )


def test_one_font_with_other_attributes_after_the_style_is_not_mixed(
    tmp_path: Path, monkeypatch
) -> None:
    cfg = _config(tmp_path, monkeypatch)
    style = "font-family:Arial;font-size:11pt"
    html = f'<p style="{style}" id="a">One</p><p style="{style}" class="b">Two</p>'
    assert append_mail_signature(html, body_type="html", config=cfg, no_signature=True) == html


def test_a_font_list_counts_by_its_first_family(tmp_path: Path, monkeypatch) -> None:
    cfg = _config(tmp_path, monkeypatch)
    html = (
        '<div style="font-family:Calibri, sans-serif;font-size:11pt">'
        '<p style="font-family:Calibri">Hi</p></div>'
    )
    assert append_mail_signature(html, body_type="html", config=cfg, no_signature=True) == html


def test_escaped_br_text_is_not_a_paragraph_break(tmp_path: Path, monkeypatch) -> None:
    cfg = _config(tmp_path, monkeypatch)
    html = "<p>Do not use &lt;br&gt;&lt;br&gt; here.</p>"
    assert append_mail_signature(html, body_type="html", config=cfg, no_signature=True) == html


def test_br_with_only_whitespace_between_is_still_a_paragraph_break(
    tmp_path: Path, monkeypatch
) -> None:
    cfg = _config(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="consecutive <br> tags"):
        append_mail_signature("A<br> \n <br/>B", body_type="html", config=cfg, no_signature=True)


def test_a_body_that_repeats_an_html_only_signature_template_is_refused(
    tmp_path: Path, monkeypatch
) -> None:
    cfg = _config(tmp_path, monkeypatch)
    object.__setattr__(cfg.mail_signature, "name", "")
    object.__setattr__(cfg.mail_signature, "title", "")
    object.__setattr__(cfg.mail_signature, "html_template", "<p>Custom Signer</p>")
    with pytest.raises(ValueError, match="already ends with a signature"):
        append_mail_signature("<p>Hi</p><p>Custom Signer</p>", body_type="html", config=cfg)


def test_one_authored_font_that_differs_from_the_preference_is_allowed(
    tmp_path: Path, monkeypatch
) -> None:
    cfg = _config(tmp_path, monkeypatch)
    body, label, _ = resolve_mail_body(
        body='<div style="font-family:Arial;font-size:14.6667px">Hi</div>',
        body_type="html",
        config=cfg,
    )
    result = append_mail_signature(body, body_type=label, config=cfg)
    # the signature follows the body's own font, not the Calibri preference
    assert result.endswith("</div>") and 'style="font-family:Arial;font-size:14.6667px"' in result
    assert result.count("font-family:Arial") == 2


def test_authored_fonts_that_mix_are_still_refused_inside_the_preference_wrapper(
    tmp_path: Path, monkeypatch
) -> None:
    cfg = _config(tmp_path, monkeypatch)
    body, label, _ = resolve_mail_body(
        body='<p style="font-family:Arial">A</p><p style="font-family:Georgia">B</p>',
        body_type="html",
        config=cfg,
    )
    with pytest.raises(ValueError, match="mixes font families"):
        append_mail_signature(body, body_type=label, config=cfg)


@pytest.mark.parametrize("closing", ["Thanks, Ada", "Let's ask Ada", "Thanks for the help, Ada"])
def test_addressing_someone_who_shares_the_first_name_is_not_a_signature(
    tmp_path: Path, monkeypatch, closing: str
) -> None:
    cfg = _config(tmp_path, monkeypatch)
    body, label, _ = resolve_mail_body(
        body=f"Call me later.\n\n{closing}", body_type="markdown", config=cfg
    )
    assert "Engineer" in append_mail_signature(body, body_type=label, config=cfg)


def test_the_same_font_size_in_points_and_pixels_is_one_size(tmp_path: Path, monkeypatch) -> None:
    cfg = _config(tmp_path, monkeypatch)
    html = '<span style="font-size:11pt">a</span><span style="font-size:14.6667px">b</span>'
    assert append_mail_signature(html, body_type="html", config=cfg, no_signature=True) == html


def test_different_font_sizes_in_mixed_units_are_still_refused(tmp_path: Path, monkeypatch) -> None:
    cfg = _config(tmp_path, monkeypatch)
    html = '<span style="font-size:11pt">a</span><span style="font-size:20px">b</span>'
    with pytest.raises(ValueError, match="mixes font sizes"):
        append_mail_signature(html, body_type="html", config=cfg, no_signature=True)


def test_unstyled_text_inherits_the_preference_font_and_mixes_with_an_authored_one(
    tmp_path: Path, monkeypatch
) -> None:
    cfg = _config(tmp_path, monkeypatch)
    body, label, _ = resolve_mail_body(
        body='<p>A</p><p style="font-family:Arial;font-size:14pt">B</p>',
        body_type="html",
        config=cfg,
    )
    with pytest.raises(ValueError, match="mixes font"):
        append_mail_signature(body, body_type=label, config=cfg)


def test_inherit_keywords_are_not_a_separate_font(tmp_path: Path, monkeypatch) -> None:
    cfg = _config(tmp_path, monkeypatch)
    html = (
        '<div style="font-family:Calibri;font-size:11pt">'
        '<span style="font-family:inherit;font-size:inherit">Hello</span></div>'
    )
    assert append_mail_signature(html, body_type="html", config=cfg, no_signature=True) == html


def test_important_is_not_part_of_the_font_value(tmp_path: Path, monkeypatch) -> None:
    cfg = _config(tmp_path, monkeypatch)
    html = (
        '<p style="font-family:Arial;font-size:11pt">a</p>'
        '<p style="font-family:Arial !important;font-size:11pt !important">b</p>'
    )
    assert append_mail_signature(html, body_type="html", config=cfg, no_signature=True) == html


def test_the_font_shorthand_is_checked_too(tmp_path: Path, monkeypatch) -> None:
    cfg = _config(tmp_path, monkeypatch)
    mixed = '<p style="font:11pt Arial">A</p><p style="font:14pt Georgia">B</p>'
    with pytest.raises(ValueError, match="mixes font"):
        append_mail_signature(mixed, body_type="html", config=cfg, no_signature=True)
    same = '<p style="font:11pt Arial">A</p><p style="font:11pt/1.4 Arial">B</p>'
    assert append_mail_signature(same, body_type="html", config=cfg, no_signature=True) == same


def test_signature_punctuation_does_not_hide_a_duplicate(tmp_path: Path, monkeypatch) -> None:
    cfg = _config(tmp_path, monkeypatch)
    object.__setattr__(cfg.mail_signature, "name", "")
    object.__setattr__(cfg.mail_signature, "title", "")
    object.__setattr__(cfg.mail_signature, "html_template", "<p>Custom Signer.</p>")
    with pytest.raises(ValueError, match="already ends with a signature"):
        append_mail_signature("<p>Hi</p><p>Custom Signer.</p>", body_type="html", config=cfg)


def test_unstyled_text_is_named_as_the_client_default_in_the_error(
    tmp_path: Path, monkeypatch
) -> None:
    cfg = _config(tmp_path, monkeypatch)
    with pytest.raises(
        ValueError,
        match=r"mixes font families \(arial, client default\)|"
        r"mixes font families \(client default, arial\)",
    ):
        append_mail_signature(
            '<p style="font-family:Arial">A</p><p>B</p>',
            body_type="html",
            config=cfg,
            no_signature=True,
        )


def test_a_family_on_some_elements_and_a_size_on_others_is_mixed_without_a_wrapper(
    tmp_path: Path, monkeypatch
) -> None:
    cfg = _config(tmp_path, monkeypatch)
    html = '<p style="font-family:Arial">A</p><p style="font-size:11pt">B</p>'
    with pytest.raises(ValueError, match="mixes font"):
        append_mail_signature(html, body_type="html", config=cfg, no_signature=True)


@pytest.mark.parametrize("keyword", ["initial", "revert"])
def test_initial_resets_to_the_client_default_so_it_is_a_different_font(
    tmp_path: Path, monkeypatch, keyword: str
) -> None:
    cfg = _config(tmp_path, monkeypatch)
    html = (
        '<div style="font-family:Arial;font-size:11pt">'
        f'<span style="font-family:{keyword}">x</span><span>y</span></div>'
    )
    with pytest.raises(ValueError, match="mixes font families"):
        append_mail_signature(html, body_type="html", config=cfg, no_signature=True)


def test_the_signature_falls_back_to_the_preference_font_without_one_explicit_body_font(
    tmp_path: Path, monkeypatch
) -> None:
    cfg = _config(tmp_path, monkeypatch)
    wrapper = 'style="font-family:Calibri;font-size:11pt"'
    # no explicit body font at all (a family without a size, here)
    only_family = append_mail_signature(
        '<p style="font-family:Arial">Hi</p>', body_type="html", config=cfg
    )
    assert wrapper in only_family and only_family.count("font-family:Arial") == 1
    # a body with several fonts and the rule switched off
    loose = _config(
        tmp_path,
        monkeypatch,
        extra="[profiles.default.message_policy]\nrequire_consistent_mail_format = false\n",
    )
    mixed = append_mail_signature(
        '<p style="font-family:Arial">A</p><p style="font-family:Georgia">B</p>',
        body_type="html",
        config=loose,
    )
    assert wrapper in mixed


def test_text_in_style_script_and_title_elements_is_not_rendered_text(
    tmp_path: Path, monkeypatch
) -> None:
    cfg = _config(tmp_path, monkeypatch)
    html = (
        "<html><head><title>Hello</title><style>p{margin:0}</style><script>var a = 1;</script>"
        '</head><body style="font-family:Arial;font-size:11pt">Hi</body></html>'
    )
    assert append_mail_signature(html, body_type="html", config=cfg, no_signature=True) == html


def test_a_missing_closing_p_tag_does_not_leak_its_font_to_the_next_paragraph(
    tmp_path: Path, monkeypatch
) -> None:
    cfg = _config(tmp_path, monkeypatch)
    html = (
        '<div style="font-family:Calibri;font-size:11pt"><p style="font-family:Arial">x<p>y</div>'
    )
    with pytest.raises(ValueError, match="mixes font families"):
        append_mail_signature(html, body_type="html", config=cfg, no_signature=True)


@pytest.mark.parametrize(
    "html",
    [
        '<div style="font-family:Calibri;font-size:11pt"><ul><li style="font-family:Arial">a'
        "<li>b</ul></div>",
        '<div style="font-family:Calibri;font-size:11pt"><table><tr><td style="font-family:Arial">a'
        "<td>b</table></div>",
        '<div style="font-family:Calibri;font-size:11pt"><p style="font-family:Arial">a'
        "<div>b</div></div>",
    ],
)
def test_implied_end_tags_for_li_td_and_block_elements_stop_inheritance(
    tmp_path: Path, monkeypatch, html: str
) -> None:
    cfg = _config(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="mixes font families"):
        append_mail_signature(html, body_type="html", config=cfg, no_signature=True)


def test_an_unclosed_head_does_not_hide_the_body_text(tmp_path: Path, monkeypatch) -> None:
    cfg = _config(tmp_path, monkeypatch)
    html = (
        "<html><head><title>T</title>"
        '<body><p style="font-family:Arial;font-size:11pt">A</p>'
        '<p style="font-family:Georgia;font-size:11pt">B</p></body></html>'
    )
    with pytest.raises(ValueError, match="mixes font families"):
        append_mail_signature(html, body_type="html", config=cfg, no_signature=True)


@pytest.mark.parametrize(
    "html",
    [
        '<div style="font-family:Calibri;font-size:11pt">'
        '<p style="font-family:Arial"><b>x<p>y</div>',
        '<div style="font-family:Calibri;font-size:11pt"><ul><li style="font-family:Arial">'
        "<span>a<li>b</ul></div>",
    ],
)
def test_an_implied_end_tag_closes_inline_elements_left_open_inside(
    tmp_path: Path, monkeypatch, html: str
) -> None:
    cfg = _config(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="mixes font families"):
        append_mail_signature(html, body_type="html", config=cfg, no_signature=True)


def test_an_open_block_is_not_closed_by_a_paragraph_inside_it(tmp_path: Path, monkeypatch) -> None:
    cfg = _config(tmp_path, monkeypatch)
    style = "font-family:Arial;font-size:11pt"
    html = f'<div style="{style}"><div><p>a<p>b</p></div></div>'
    assert append_mail_signature(html, body_type="html", config=cfg, no_signature=True) == html


def test_legacy_font_tags_with_different_faces_are_mixed(tmp_path: Path, monkeypatch) -> None:
    cfg = _config(tmp_path, monkeypatch)
    html = '<font face="Arial" size="3">A</font><font face="Georgia" size="3">B</font>'
    with pytest.raises(ValueError, match="mixes font families"):
        append_mail_signature(html, body_type="html", config=cfg, no_signature=True)


def test_legacy_font_tags_with_different_sizes_are_mixed_and_equal_ones_are_not(
    tmp_path: Path, monkeypatch
) -> None:
    cfg = _config(tmp_path, monkeypatch)
    mixed = '<font face="Arial" size="3">A</font><font face="Arial" size="5">B</font>'
    with pytest.raises(ValueError, match="mixes font sizes"):
        append_mail_signature(mixed, body_type="html", config=cfg, no_signature=True)
    same = '<font face="Arial" size="+1">A</font><font face="Arial" size="4">B</font>'
    assert append_mail_signature(same, body_type="html", config=cfg, no_signature=True) == same


def test_a_relative_size_that_resolves_to_the_inherited_size_is_not_mixed(
    tmp_path: Path, monkeypatch
) -> None:
    cfg = _config(tmp_path, monkeypatch)
    html = (
        '<div style="font-family:Arial;font-size:11pt">a'
        '<span style="font-size:100%">b</span><span style="font-size:1em">c</span></div>'
    )
    assert append_mail_signature(html, body_type="html", config=cfg, no_signature=True) == html


def test_nested_relative_sizes_compound_and_are_mixed(tmp_path: Path, monkeypatch) -> None:
    cfg = _config(tmp_path, monkeypatch)
    html = (
        '<div style="font-family:Arial;font-size:11pt"><span style="font-size:2em">a'
        '<span style="font-size:2em">b</span></span></div>'
    )
    with pytest.raises(ValueError, match="mixes font sizes"):
        append_mail_signature(html, body_type="html", config=cfg, no_signature=True)


def test_a_plain_text_body_is_checked_against_the_text_signature_not_the_html_template(
    tmp_path: Path, monkeypatch
) -> None:
    cfg = _config(tmp_path, monkeypatch)
    object.__setattr__(cfg.mail_signature, "name", "")
    object.__setattr__(cfg.mail_signature, "title", "Engineer")
    object.__setattr__(cfg.mail_signature, "html_template", "<p>Custom Signer</p>")
    with pytest.raises(ValueError, match="already ends with a signature"):
        append_mail_signature("Thanks\n\nEngineer", body_type="text", config=cfg)
    assert "Engineer" in append_mail_signature(
        "Thanks\n\nCustom Signer", body_type="text", config=cfg
    )


def test_nested_relative_sizes_with_no_known_size_compound(tmp_path: Path, monkeypatch) -> None:
    cfg = _config(tmp_path, monkeypatch)
    html = (
        '<span style="font-family:Arial;font-size:2em">a'
        '<span style="font-family:Arial;font-size:2em">b</span></span>'
    )
    with pytest.raises(ValueError, match="mixes font sizes"):
        append_mail_signature(html, body_type="html", config=cfg, no_signature=True)


def test_a_relative_size_of_one_is_the_client_default(tmp_path: Path, monkeypatch) -> None:
    cfg = _config(tmp_path, monkeypatch)
    html = '<p>a</p><p style="font-size:100%">b</p><p style="font-size:1em">c</p>'
    assert append_mail_signature(html, body_type="html", config=cfg, no_signature=True) == html


def test_whitespace_around_the_shorthand_line_height_separator(tmp_path: Path, monkeypatch) -> None:
    cfg = _config(tmp_path, monkeypatch)
    html = '<p style="font:11pt / 1.4 Arial">a</p><p style="font-family:Arial;font-size:11pt">b</p>'
    assert append_mail_signature(html, body_type="html", config=cfg, no_signature=True) == html


def test_a_table_sign_off_keeps_its_row_and_cell_boundaries(tmp_path: Path, monkeypatch) -> None:
    cfg = _config(tmp_path, monkeypatch)
    html = "<table><tr><td>Ada Example</td></tr><tr><td>Engineer</td></tr></table>"
    with pytest.raises(ValueError, match="already ends with a signature"):
        append_mail_signature(html, body_type="html", config=cfg)


def test_source_newlines_inside_a_paragraph_are_not_signature_lines(
    tmp_path: Path, monkeypatch
) -> None:
    cfg = _config(tmp_path, monkeypatch)
    html = "<p>Please ask\nAda Example\nabout the patch.</p>"
    assert "Engineer" in append_mail_signature(html, body_type="html", config=cfg)


def test_a_relative_size_under_a_reset_is_still_the_client_default(
    tmp_path: Path, monkeypatch
) -> None:
    cfg = _config(tmp_path, monkeypatch, extra="")
    body = '<p style="font-size:initial"><span style="font-size:100%">a</span> b</p>'
    content, label, _ = resolve_mail_body(body=body, body_type="html", config=cfg)
    assert "b" in append_mail_signature(content, body_type=label, config=cfg)
