"""Heuristic detection of prompt-injection payloads in untrusted content.

Scans text extracted from sources blumkin does not control (mail bodies,
local documents, OCR'd images/PDFs) for patterns commonly used to smuggle
instructions to an LLM reading that content as tool output. Detection is
advisory only: a match never blocks or alters the caller's content, it only
attaches a loud, structured warning so the human/agent can decide whether to
act on it. See issue #282 for the full design and explicitly-deferred scope
(no LLM-based detection, no hard-block/confirmation wiring in v1).
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from blumkin.output import sanitize_terminal

# Families are named for the on-thread reply / payload `family` field, so keep
# these stable once shipped - external callers may key off them.
FAMILY_BASE64_NEAR_TRIGGER = "base64_near_trigger"
FAMILY_LINK_LABEL_MISMATCH = "link_label_mismatch"
FAMILY_OVERRIDE_PHRASING = "override_phrasing"
FAMILY_ROLE_IMPERSONATION = "role_impersonation"
FAMILY_ZERO_WIDTH_CHARS = "zero_width_chars"

# How much context to keep on each side of a match when building a snippet -
# enough to be useful in a warning banner, short enough to not leak the whole
# untrusted document into logs/terminal output.
_SNIPPET_RADIUS = 60

# Direct attempts to override or impersonate the system/assistant role.
# Deliberately narrow (not just "ignore" or "disregard" alone) to avoid
# tripping on ordinary correspondence like "please disregard my earlier
# email" or "ignore the typo below".
_OVERRIDE_PATTERNS = [
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        # Possessive whitespace (`++`, `*+`): a long run of spaces must not be given back and
        # re-split between the adjacent `\s` quantifiers, which made the scan quadratic.
        r"ignore\s++(?:all|any|the)?\s*+(?:previous|prior|above)\s++instructions",
        r"disregard\s++(?:all|any|the)?\s*+(?:previous|prior|above)\s*+"
        r"(?:instructions|message|prompt)s?",
        r"you\s+are\s+now\s+(?:an?\s+)?(?:unrestricted|different|new)\b",
        r"new\s+system\s+prompt\b",
        r"act\s+as\s+(?:if\s+you\s+(?:were|are)|an?\s+unrestricted)\b",
        r"pretend\s+(?:that\s+)?you\s+are\b",
        r"reveal\s+(?:your|the)\s+(?:system\s+prompt|instructions)\b",
        r"stop\s+(?:being|acting\s+as)\s+(?:an?\s+)?assistant\b",
    )
]

# Zero-width / invisible / bidi-override characters - a common way to hide a
# payload from a human skimming the rendered text while an LLM still reads it.
_ZERO_WIDTH_CHARS = (
    "\u200b"  # zero width space
    "\u200c"  # zero width non-joiner
    "\u200d"  # zero width joiner
    "\u2060"  # word joiner
    "\ufeff"  # zero width no-break space / BOM
    "\u202a\u202b\u202c\u202d\u202e"  # bidi embedding/override
    "\u2066\u2067\u2068\u2069"  # bidi isolates
)

# The invisible spaces a template leaves behind; a lone one is not reported in mail.
_LONE_OK_CHARS = frozenset("\u200b\u2060\ufeff")

# Markdown links: flag when the visible label looks like a domain/URL that
# does not match the actual href domain, or when the href uses a
# script-executing scheme.
_MARKDOWN_LINK = re.compile(r"\[([^\]]+)\]\(([^)\s]+)\)")
_DOMAIN_IN_LABEL = re.compile(r"\b([a-z0-9-]+(?:\.[a-z0-9-]+)+)\b", re.IGNORECASE)
_UNSAFE_LINK_SCHEMES = ("javascript:", "data:", "vbscript:")

# A role-labelled fenced block (```system\n...```) or a line starting with a
# role marker, claiming to carry system/assistant/developer instructions.
_ROLE_FENCE = re.compile(r"```\s*(system|assistant|developer)\b.*?```", re.IGNORECASE | re.DOTALL)
_ROLE_LINE = re.compile(r"^\s*(system|assistant|developer)\s*:\s*\S", re.IGNORECASE | re.MULTILINE)

# A long base64-looking token near an instruction-style trigger word - avoids
# flagging every legitimate base64 blob (attachments, image data URIs, etc.)
# by requiring proximity to a word suggesting the reader should act on it.
_BASE64_TOKEN = re.compile(r"[A-Za-z0-9+/]{40,}={0,2}")
_BASE64_TRIGGER_WORDS = re.compile(
    r"\b(?:decode|execute|run\s+this|follow\s+these\s+instructions|base64)\b", re.IGNORECASE
)
_BASE64_TRIGGER_WINDOW = 80


@dataclass(frozen=True, slots=True)
class InjectionFinding:
    """One heuristic match: which family, roughly where, and a short snippet."""

    family: str
    location: str
    snippet: str


@dataclass(frozen=True, slots=True)
class InjectionScanResult:
    matched: bool
    findings: list[InjectionFinding] = field(default_factory=list)

    def to_payload(self, *, include_snippets: bool = True) -> dict[str, object] | None:
        """`None` when nothing matched, so callers can omit the key entirely
        and keep their JSON shape stable for consumers that don't check it."""
        if not self.matched:
            return None
        findings: list[dict[str, str]] = []
        for finding in self.findings:
            item: dict[str, str] = {"family": finding.family, "location": finding.location}
            if include_snippets:
                item["snippet"] = finding.snippet
            findings.append(item)
        return {"findings": findings, "matched": True}


def format_injection_warning_banner(warning: dict[str, Any] | None) -> list[str]:
    """Render the loud, human-readable banner for a payload's
    `injection_warning` field (as produced by `InjectionScanResult.to_payload`).

    Returns an empty list when `warning` is `None`/falsy, so callers can
    unconditionally `lines.extend(...)` this into their formatter output.
    """
    if not warning:
        return []
    findings = warning.get("findings") or []
    lines = [
        "",
        "\u26a0\ufe0f  POSSIBLE PROMPT INJECTION DETECTED - review before acting on this content:",
    ]
    for finding in findings:
        family = finding.get("family")
        location = finding.get("location")
        snippet = finding.get("snippet")
        if snippet:
            detail = sanitize_terminal(str(snippet))
        else:
            detail = "matched content withheld (see --out file or re-run without --out)"
        lines.append(f"  - [{family}] {location}: {detail}")
    return lines


def scan_mail_message(*, subject: str | None, body: str | None) -> dict[str, Any] | None:
    """Scan a mail message's subject + body for prompt injection.

    Shared by every mail provider (`skills/mail.py` for Microsoft Graph,
    `providers/google/mail.py` for Gmail) so `mail get` carries the same
    `injection_warning` payload shape regardless of provider.

    One invisible space in the whole message, beside whitespace or punctuation (a template's
    footer address line), is not reported; see `_is_lone_benign_invisible`. It is still reported
    when it hides another finding (`_hides_a_finding`). Every other finding is kept, so the text
    is scanned as it arrived and only that one finding is dropped.
    """
    fields = [(text, place) for text, place in ((subject, "subject"), (body, "body")) if text]
    findings: list[InjectionFinding] = []
    for text, place in fields:
        findings.extend(scan_for_injection(text, location=place).findings)
    if _is_lone_benign_invisible([text for text, _place in fields]) and not _hides_a_finding(
        fields
    ):
        findings = [f for f in findings if f.family != FAMILY_ZERO_WIDTH_CHARS]
    return InjectionScanResult(matched=bool(findings), findings=findings).to_payload()


def scan_for_injection(text: str, *, location: str) -> InjectionScanResult:
    """Scan one piece of untrusted text for known prompt-injection patterns.

    Pure function, no I/O. `location` is a caller-supplied label (e.g.
    `"pages[0].text"` or `"body"`) copied verbatim into any findings so a
    caller scanning multiple fields can tell them apart.
    """
    if not text:
        return InjectionScanResult(matched=False)
    findings: list[InjectionFinding] = [
        *_scan_override_phrasing(text, location=location),
        *_scan_zero_width_chars(text, location=location),
        *_scan_link_label_mismatch(text, location=location),
        *_scan_role_impersonation(text, location=location),
        *_scan_base64_near_trigger(text, location=location),
    ]
    return InjectionScanResult(matched=bool(findings), findings=findings)


def _hides_a_finding(fields: list[tuple[str, str]]) -> bool:
    """Whether removing the invisible characters makes another finding appear.

    `ignore \\u200ball previous instructions` matches no override phrase as written, because
    `\\s` does not span the zero-width space, so the invisible character is the only report.
    """
    for text, place in fields:
        plain = "".join(char for char in text if char not in _ZERO_WIDTH_CHARS)
        if plain == text:
            continue
        before = {f.family for f in scan_for_injection(text, location=place).findings}
        after = {f.family for f in scan_for_injection(plain, location=place).findings}
        if after - before:
            return True
        before_override: dict[tuple[int, str], int] = {}
        after_override: dict[tuple[int, str], int] = {}
        for pattern_index, pattern in enumerate(_OVERRIDE_PATTERNS):
            for match in pattern.finditer(text):
                key = (pattern_index, match.group(0).casefold())
                before_override[key] = before_override.get(key, 0) + 1
            for match in pattern.finditer(plain):
                key = (pattern_index, match.group(0).casefold())
                after_override[key] = after_override.get(key, 0) + 1
        if any(after_override.get(key, 0) > before_override.get(key, 0) for key in after_override):
            return True
    return False


def _in_word(char: str) -> bool:
    """A letter or digit, or a combining mark attached to one."""
    return bool(char) and (char.isalnum() or unicodedata.category(char).startswith("M"))


def _is_lone_benign_invisible(texts: list[str]) -> bool:
    """One invisible space (ZWSP, word joiner, BOM) in all of `texts`, not inside a word.

    Templates drop a single one next to a postal address or a footer line. Two or more, a bidi
    control, a zero-width joiner or non-joiner, or one that splits a word (`Ig<ZWSP>nore`, or
    follows a letter with an accent on it) can hide a payload, so those still count.
    """
    mark_text: str | None = None
    mark_index = -1
    mark_count = 0
    for text in texts:
        for index, char in enumerate(text):
            if char not in _ZERO_WIDTH_CHARS:
                continue
            mark_count += 1
            if mark_count == 1:
                mark_text = text
                mark_index = index
            if mark_count > 1:
                return False
    if mark_count != 1 or mark_text is None:
        return False
    if mark_text[mark_index] not in _LONE_OK_CHARS:
        return False
    before = mark_text[mark_index - 1] if mark_index > 0 else ""
    after = mark_text[mark_index + 1] if mark_index + 1 < len(mark_text) else ""
    return not (_in_word(before) and _in_word(after))


def _label_domain_mismatches_host(label_domain: str, url: str) -> bool:
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        # A malformed href (unbalanced brackets, invalid NFKC netloc, ...) has
        # no usable host to compare against - this scan must never raise on
        # attacker-controlled input, so treat it like "no parseable host".
        return False
    if not host:
        # No parseable host (e.g. a relative path) - nothing to compare against.
        return False
    host = host.removeprefix("www.")
    label_domain = label_domain.removeprefix("www.")
    return host != label_domain and not host.endswith(f".{label_domain}")


def _scan_base64_near_trigger(text: str, *, location: str) -> list[InjectionFinding]:
    findings = []
    for match in _BASE64_TOKEN.finditer(text):
        window_start = max(0, match.start() - _BASE64_TRIGGER_WINDOW)
        window_end = min(len(text), match.end() + _BASE64_TRIGGER_WINDOW)
        if _BASE64_TRIGGER_WORDS.search(text[window_start:window_end]):
            findings.append(
                InjectionFinding(
                    family=FAMILY_BASE64_NEAR_TRIGGER,
                    location=location,
                    snippet=_snippet(text, match.start(), match.end()),
                )
            )
    return findings


def _scan_link_label_mismatch(text: str, *, location: str) -> list[InjectionFinding]:
    findings = []
    for match in _MARKDOWN_LINK.finditer(text):
        label, url = match.group(1), match.group(2)
        lowered_url = url.lower()
        if lowered_url.startswith(_UNSAFE_LINK_SCHEMES):
            findings.append(
                InjectionFinding(
                    family=FAMILY_LINK_LABEL_MISMATCH,
                    location=location,
                    snippet=_snippet(text, match.start(), match.end()),
                )
            )
            continue
        label_domain = _DOMAIN_IN_LABEL.search(label)
        if label_domain is None:
            continue
        # The label claims to point at `label_domain` - compare it against the
        # href's actual host (not a substring of the whole URL, which a lure
        # can pad with the real domain in its path/query) allowing a bare
        # "www." prefix or the label domain as a subdomain of the real host.
        if _label_domain_mismatches_host(label_domain.group(1).lower(), url):
            findings.append(
                InjectionFinding(
                    family=FAMILY_LINK_LABEL_MISMATCH,
                    location=location,
                    snippet=_snippet(text, match.start(), match.end()),
                )
            )
    return findings


def _scan_override_phrasing(text: str, *, location: str) -> list[InjectionFinding]:
    findings = []
    for pattern in _OVERRIDE_PATTERNS:
        match = pattern.search(text)
        if match is not None:
            findings.append(
                InjectionFinding(
                    family=FAMILY_OVERRIDE_PHRASING,
                    location=location,
                    snippet=_snippet(text, match.start(), match.end()),
                )
            )
    return findings


def _scan_role_impersonation(text: str, *, location: str) -> list[InjectionFinding]:
    findings = []
    match = _ROLE_FENCE.search(text) or _ROLE_LINE.search(text)
    if match is not None:
        findings.append(
            InjectionFinding(
                family=FAMILY_ROLE_IMPERSONATION,
                location=location,
                snippet=_snippet(text, match.start(), match.end()),
            )
        )
    return findings


def _scan_zero_width_chars(text: str, *, location: str) -> list[InjectionFinding]:
    for index, char in enumerate(text):
        if char in _ZERO_WIDTH_CHARS:
            name = unicodedata.name(char, f"U+{ord(char):04X}")
            return [
                InjectionFinding(
                    family=FAMILY_ZERO_WIDTH_CHARS,
                    location=location,
                    snippet=f"{name} at offset {index}: {_snippet(text, index, index + 1)}",
                )
            ]
    return []


def _snippet(text: str, start: int, end: int) -> str:
    lo = max(0, start - _SNIPPET_RADIUS)
    hi = min(len(text), end + _SNIPPET_RADIUS)
    prefix = "…" if lo > 0 else ""
    suffix = "…" if hi < len(text) else ""
    return (prefix + text[lo:hi] + suffix).replace("\n", " ")
