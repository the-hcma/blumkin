"""Config-driven outbound message lint and policy checks."""

from __future__ import annotations

import html
import re

from blumkin.config import BlumkinConfig


def should_suppress_signature(*, config: BlumkinConfig, detected_outlook_signature: bool) -> bool:
    if not config.message_policy.honor_client_signature_suppression:
        return False
    return config.mail_signature.client_appends_signature or detected_outlook_signature


def validate_outbound_text(content: str, *, config: BlumkinConfig, field_name: str) -> None:
    if not config.message_policy.forbid_unicode_dashes:
        return
    if _DISALLOWED_DASH_RE.search(html.unescape(content)):
        raise ValueError(
            f"{field_name} contains a disallowed dash (— / – / &mdash; / &ndash;); "
            "use ASCII hyphen '-' instead (see docs/outbound-message-policy.md)"
        )


_DISALLOWED_DASH_RE = re.compile(r"[—–]")


def validate_invite_has_teams_link(
    *,
    config: BlumkinConfig,
    has_attendees: bool,
    has_join_url: bool,
    is_all_day: bool,
    teams: bool | None,
) -> None:
    """Refuse to notify attendees about a Teams-capable event that has no Teams link.

    ``teams=False`` is the explicit opt-out (``--no-teams``): the author chose an
    offline meeting. All-day events cannot host a Teams meeting, and a personal
    Microsoft account has no Teams, so neither is held to the rule.
    """
    if not config.message_policy.require_teams_link:
        return
    if not has_attendees or has_join_url or is_all_day or teams is not None:
        return
    if config.account_type == "personal":
        return
    raise ValueError(
        "this event has no Teams link and adding attendees would invite them without one; "
        "pass --teams to attach a Teams meeting, or --no-teams to confirm an offline meeting "
        "(see docs/outbound-message-policy.md)"
    )


def validate_mail_html_format(content: str, *, config: BlumkinConfig, field_name: str) -> None:
    """Reject HTML mail that mixes fonts or fakes paragraph spacing with ``<br><br>``."""
    if not config.message_policy.require_consistent_mail_format:
        return
    content = html.unescape(content)
    families = {_normalize_css(m) for m in _FONT_FAMILY_RE.findall(content)}
    if len(families) > 1:
        raise ValueError(
            f"{field_name} mixes font families ({', '.join(sorted(families))}); "
            "use one font family throughout (see docs/outbound-message-policy.md)"
        )
    sizes = {_normalize_css(m) for m in _FONT_SIZE_RE.findall(content)}
    if len(sizes) > 1:
        raise ValueError(
            f"{field_name} mixes font sizes ({', '.join(sorted(sizes))}); "
            "use one font size throughout (see docs/outbound-message-policy.md)"
        )
    if _FAKE_PARAGRAPH_BREAK_RE.search(content):
        raise ValueError(
            f"{field_name} separates paragraphs with consecutive <br> tags; "
            "put each paragraph in its own <p> (or use a blank line in markdown) "
            "so the spacing renders the same in every client "
            "(see docs/outbound-message-policy.md)"
        )


def validate_no_double_signature(
    content: str, *, config: BlumkinConfig, body_type: str, signature_text: str
) -> None:
    """Refuse a body that already ends in a sign-off when blumkin is about to append one.

    ``signature_text`` is the plain text of the configured signature that would be appended.
    """
    if not config.message_policy.forbid_double_signature:
        return
    configured = config.mail_signature
    names = [part for part in (configured.name.strip(),) if part]
    if names:
        names.append(names[0].split()[0])
    tail = _plain_lines(content, body_type=body_type)[-3:]
    signature_lines = {line.casefold() for line in _plain_lines(signature_text, body_type="text")}
    for line in tail:
        stripped = line.strip(" ,.;:-").casefold()
        ends_with_name = any(
            re.search(rf"(?<!\w){re.escape(name.casefold())}$", stripped) is not None
            and len(stripped.split()) <= len(name.split()) + 2
            for name in names
        )
        if ends_with_name or (stripped and stripped in signature_lines):
            raise ValueError(
                f"mail body already ends with a signature ({line.strip()!r}) and the configured "
                "[mail.signature] would be appended as well; drop the sign-off from the body, "
                "or pass --no-signature (see docs/outbound-message-policy.md)"
            )


def _normalize_css(value: str) -> str:
    return re.sub(r"[\s'\"]+", "", value).casefold()


def _plain_lines(content: str, *, body_type: str) -> list[str]:
    text = content
    if body_type == "html":
        text = re.sub(r"(?i)<\s*(br|/p|/div|/li|/h[1-6])\b[^>]*>", "\n", text)
        text = html.unescape(re.sub(r"<[^>]+>", "", text))
    return [line.strip() for line in text.splitlines() if line.strip()]


_FAKE_PARAGRAPH_BREAK_RE = re.compile(r"(?i)<br\s*/?>\s*<br\s*/?>")
_FONT_FAMILY_RE = re.compile(r"(?i)font-family\s*:\s*([^;<>]+)")
_FONT_SIZE_RE = re.compile(r"(?i)font-size\s*:\s*([^;<>]+)")
