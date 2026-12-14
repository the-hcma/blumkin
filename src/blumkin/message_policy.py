"""Config-driven outbound message lint and policy checks."""

from __future__ import annotations

import html
import re
from html.parser import HTMLParser

from blumkin.config import BlumkinConfig, PreferencesConfig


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


def _count_bare_links(text: str) -> int:
    """How many separate links ``text`` holds.

    A link runs from its scheme to whitespace or a bracket or quote. A scheme inside that run
    starts a link of its own (``https://a.example,https://b.example`` is two) unless it is part of
    the earlier link: glued on after ``/``, ``=`` or ``&`` (``.../web/2025/https://example.org``,
    ``?next=https://b.example``), or anywhere after a ``?`` or ``#`` (a comma-separated list in a
    query). So one link is never refused.
    """
    count = 0
    anchor = 0  # where the last counted link began
    run_end = 0  # where that link's run ends
    for found in _CHAT_LINK_START_RE.finditer(text):
        if found.start() < run_end and (
            text[found.start() - 1] in "/=&" or re.search(r"[?#]", text[anchor : found.start()])
        ):
            continue
        count += 1
        anchor = found.start()
        run_end = _CHAT_LINK_BODY_RE.match(text, found.end()).end()  # type: ignore[union-attr]
    return count


def validate_link_lists_have_formatting(
    text: str, *, config: BlumkinConfig, body_type: str
) -> None:
    """Refuse a plain-text chat body that holds two or more bare links (issue #986).

    Teams shows a ``text`` body with its lines run together, and long links (a share link is
    about 70 characters) make that hard to read. Two or more ``http(s)`` links belong in
    ``--body-type markdown`` (or ``html``) as ``[label](url)``. One link is never refused.
    """
    if body_type != "text" or not config.message_policy.require_formatting_for_link_lists:
        return
    if _count_bare_links(text) < 2:
        return
    raise ValueError(
        "chat text has two or more bare links, which Teams shows run together in a plain-text "
        "message; pass --body-type markdown (or html) and write each as [label](url), or set "
        "require_formatting_for_link_lists = false for the profile "
        "(see docs/outbound-message-policy.md)"
    )


def validate_mail_html_format(content: str, *, config: BlumkinConfig, field_name: str) -> None:
    """Reject HTML mail that mixes fonts or fakes paragraph spacing with ``<br><br>``.

    Reads real ``style`` attributes and real ``<br>`` elements (escaped text such as
    ``&lt;br&gt;`` is only text). Fonts are the ones text actually renders in: they are
    inherited down the element tree, so unstyled text takes the preference wrapper's font.
    A font list counts by its first family.
    """
    policy = config.message_policy
    if not (policy.require_consistent_mail_format or policy.require_configured_mail_font):
        return
    scan = _scan_html(content)
    if policy.require_configured_mail_font:
        _require_configured_font(scan, config=config, field_name=field_name)
    if not policy.require_consistent_mail_format:
        return
    if len(scan.families) > 1:
        raise ValueError(
            f"{field_name} mixes font families ({_labels(scan.families)}); "
            "use one font family throughout (see docs/outbound-message-policy.md)"
        )
    if len(scan.sizes) > 1:
        raise ValueError(
            f"{field_name} mixes font sizes ({_labels(scan.sizes)}); "
            "use one font size throughout (see docs/outbound-message-policy.md)"
        )
    if scan.consecutive_br:
        raise ValueError(
            f"{field_name} separates paragraphs with consecutive <br> tags; "
            "put each paragraph in its own <p> (or use a blank line in markdown) "
            "so the spacing renders the same in every client "
            "(see docs/outbound-message-policy.md)"
        )


def validate_no_bare_urls_in_html(content: str, *, config: BlumkinConfig, field_name: str) -> None:
    """Refuse an HTML body (also rendered Markdown) with a bare ``http(s)`` URL as plain text.

    Some clients show such a URL as unclickable text (issue #993). A URL inside ``<a>``, inside
    code (``<code>``, ``<pre>``), or in an attribute value (``href``, ``src``) is fine: only
    the visible text outside those is read.
    """
    if not config.message_policy.forbid_bare_urls_in_formatted:
        return
    scanner = _BareUrlScan()
    scanner.feed(content)
    scanner.close()
    if scanner.found:
        raise ValueError(
            f"{field_name} has the bare URL {scanner.found[:60]!r}, which some clients show as "
            'text you cannot click; wrap it as <a href="URL">label</a> in html or as '
            "[label](URL) in markdown, or set forbid_bare_urls_in_formatted = false for the "
            "profile (see docs/outbound-message-policy.md)"
        )


def _require_configured_font(
    scan: _HtmlFormatScan, *, config: BlumkinConfig, field_name: str
) -> None:
    """Refuse text that declares a font other than the one every message is built in.

    Text that declares nothing is not refused: the composer wraps the body in the effective
    font (``preferences.font_name`` / ``font_size``, else the built-in default), so it renders
    in it. A body that sets its own family or size is the case this refuses.
    """
    prefs = getattr(config, "preferences", None) or PreferencesConfig()
    name, size = prefs.effective_font_name, prefs.effective_font_size
    tail = " (rule require_configured_mail_font); see docs/outbound-message-policy.md"
    if scan.unreadable_font:
        raise ValueError(
            f"{field_name} sets a font with a `font` shorthand that cannot be read (a keyword "
            f"size such as large, or a system font), but every message is built in {name} at "
            f"{size}pt: remove it from the body{tail}"
        )
    if scan.reset_family or scan.reset_size:
        raise ValueError(
            f"{field_name} resets the font to the client default (initial or revert), but every "
            f"message is built in {name} at {size}pt: remove the reset from the body{tail}"
        )
    if _STYLE_FONT_RE.search(_CSS_COMMENT.sub(" ", scan.style_text)):
        raise ValueError(
            f"{field_name} sets a font in a <style> block, but every message is built in "
            f"{name} at {size}pt: remove the font from the CSS, which would restyle the whole "
            f"body{tail}"
        )
    for key, declared in scan.families.items():
        if key and key != _family_key(name):
            raise ValueError(
                f"{field_name} sets the font family {_plain_family(declared)}, but every "
                f"message is built in {name}: remove the font from the body, which is wrapped "
                f"in it, or change preferences.font_name{tail}"
            )
    for key, declared in scan.sizes.items():
        if key and key != _normalize_font_size(f"{size}pt"):
            raise ValueError(
                f"{field_name} sets the font size {declared}, but every message is built in "
                f"{size}pt: remove the size from the body, which is wrapped in it, or change "
                f"preferences.font_size{tail}"
            )


def _plain_family(value: str | None) -> str:
    return (value or "").split(",")[0].strip(" '\"")


def _labels(values: dict[str, str | None]) -> str:
    return ", ".join(sorted(key or "client default" for key in values))


def body_font_declarations(content: str) -> str:
    """``font-family:...;font-size:...`` when the body renders in one explicit font, else ``""``.

    The signature is wrapped in this so it matches the body, whichever font the body set.
    """
    scan = _scan_html(content)
    if len(scan.families) != 1 or len(scan.sizes) != 1:
        return ""
    family = next(iter(scan.families.values()))
    size = next(iter(scan.sizes.values()))
    if not family or not size:
        return ""
    return f"font-family:{html.escape(family, quote=True)};font-size:{html.escape(size)}"


def _scan_html(content: str) -> _HtmlFormatScan:
    scan = _HtmlFormatScan()
    scan.feed(content)
    scan.close()
    return scan


def _normalize_font_size(value: str) -> str:
    """Express px and pt sizes in points, so ``11pt`` and ``14.6667px`` are one size."""
    cleaned = re.sub(r"\s+", "", value).casefold()
    match = re.fullmatch(r"(\d+(?:\.\d+)?)(px|pt)", cleaned)
    if match is None:
        return cleaned
    points = float(match.group(1)) * (0.75 if match.group(2) == "px" else 1.0)
    return f"{points:.1f}pt"


def _points(value: str) -> float | None:
    match = re.fullmatch(r"(\d+(?:\.\d+)?)(px|pt)", re.sub(r"\s+", "", value).casefold())
    if match is None:
        return None
    return float(match.group(1)) * (0.75 if match.group(2) == "px" else 1.0)


def _resolve_font_size(value: str, parent: str | None) -> str | None:
    """Resolve an ``em`` or ``%`` size against the inherited size.

    With a known size in points the result is in points. With none (the client default) it is
    a multiple of the default, ``"2em"``, so nested ``2em`` becomes ``"4em"``, and a multiple of
    one is the default itself (``None``). A keyword or unit it cannot resolve is kept as is.
    """
    match = re.fullmatch(r"(\d+(?:\.\d+)?)(em|%)", re.sub(r"\s+", "", value).casefold())
    if match is None:
        return value
    factor = float(match.group(1)) / (100.0 if match.group(2) == "%" else 1.0)
    if not parent:  # the client default: None (never set) or "" (reset by initial / revert)
        return parent if factor == 1.0 else f"{factor:g}em"
    parent_points = _points(parent)
    if parent_points is not None:
        return f"{parent_points * factor:.1f}pt"
    multiple = re.fullmatch(r"(\d+(?:\.\d+)?)em", parent)
    if multiple is None:
        return value
    combined = float(multiple.group(1)) * factor
    return None if combined == 1.0 else f"{combined:g}em"


_LEGACY_FONT_SIZES = {1: "8pt", 2: "10pt", 3: "12pt", 4: "14pt", 5: "18pt", 6: "24pt", 7: "36pt"}


def _legacy_font_size(value: str, current: str | None) -> str | None:
    """The size a ``<font size=...>`` attribute means: 1 to 7, or +n / -n around 3."""
    text = value.strip()
    try:
        level = 3 + int(text) if text[:1] in "+-" else int(text)
    except ValueError:
        return current
    return _LEGACY_FONT_SIZES[min(max(level, 1), 7)]


def _family_key(value: str) -> str:
    """The first family of a list, unquoted, with runs of spaces folded: words stay apart."""
    first = value.split(",")[0].strip().strip("'\"").strip()
    return re.sub(r"\s+", " ", first).casefold()


_VOID_TAGS = frozenset({"area", "base", "br", "col", "hr", "img", "input", "link", "meta", "wbr"})
_INLINE_TAGS = frozenset(
    {"a", "abbr", "b", "big", "cite", "code", "em", "font", "i", "label", "mark", "q", "s"}
    | {"small", "span", "strike", "strong", "sub", "sup", "u"}
)
_NON_RENDERED_TAGS = frozenset({"head", "script", "style", "template", "title"})
_BLOCK_TAGS = frozenset(
    {"address", "blockquote", "div", "dl", "fieldset", "form", "h1", "h2", "h3", "h4", "h5", "h6"}
    | {"hr", "ol", "p", "pre", "table", "ul"}
)
# Start tags that implicitly close an open element, as an HTML parser in a browser does.
_IMPLIED_END = {
    **{tag: frozenset({"p"}) for tag in _BLOCK_TAGS},
    "dd": frozenset({"p", "dd", "dt"}),
    "dt": frozenset({"p", "dd", "dt"}),
    "li": frozenset({"p", "li"}),
    "td": frozenset({"p", "td", "th"}),
    "th": frozenset({"p", "td", "th"}),
    "tr": frozenset({"p", "td", "th", "tr"}),
}
# An unclosed comment runs to the end (as in CSS); consuming it at once keeps this linear.
_CSS_COMMENT = re.compile(r"/\*.*?(?:\*/|\Z)", re.DOTALL)
_STYLE_FONT_RE = re.compile(r"(?<![\w-])(?:font(?:-family|-size)?|all)\s*:", re.IGNORECASE)
_CSS_INHERIT = frozenset({"inherit", "unset"})
_CSS_RESET = frozenset({"initial", "revert"})
_FONT_SHORTHAND_RE = re.compile(
    r"(?:^|\s)(\d+(?:\.\d+)?(?:px|pt|em|rem|%))(?:\s*/\s*\S+)?\s+(?P<family>\S.*)$", re.IGNORECASE
)


_BARE_URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
_NO_URL_SCAN_TAGS = frozenset({"a", "code", "pre", "script", "style", "template", "title"})
_URL_BREAK_TAGS = (
    _NO_URL_SCAN_TAGS
    | _BLOCK_TAGS
    | frozenset({"br", "dd", "dt", "hr", "img", "li", "td", "th", "tr"})
)


class _BareUrlScan(HTMLParser):
    """Collects visible text outside links and code, so a URL split by inline tags is whole.

    ``https://<b>example.com</b>`` arrives as two text nodes; the text is joined across inline
    tags and cut at block tags, ``<br>``, and the edges of a link or code.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._skip_depth = 0
        self._anchors: list[bool] = []  # per open <a>: did it hide its text (it has an href)?

    @property
    def found(self) -> str:
        match = _BARE_URL_RE.search("".join(self._parts))
        return match.group(0) if match else ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "a":
            # An anchor without a destination is not a link: it is an inline tag like <b>, and
            # its text is scanned and joined with what is around it.
            linked = any(name == "href" and (value or "").strip() for name, value in attrs)
            self._anchors.append(linked)
            if linked:
                self._parts.append("\n")
                self._skip_depth += 1
            return
        if tag in _URL_BREAK_TAGS:
            self._parts.append("\n")
        if tag in _NO_URL_SCAN_TAGS:
            self._skip_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag == "a":
            if self._anchors and self._anchors.pop():
                self._parts.append("\n")
                if self._skip_depth:
                    self._skip_depth -= 1
            return
        if tag in _URL_BREAK_TAGS:
            self._parts.append("\n")
        if tag in _NO_URL_SCAN_TAGS and self._skip_depth:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if not self._skip_depth:
            self._parts.append(data)


class _HtmlFormatScan(HTMLParser):
    """The fonts text renders in (inherited down the tree) and ``<br><br>`` paragraph breaks.

    ``families`` and ``sizes`` map a normalized value to its declared text, and use ``""``
    for text that sets neither (the client default).
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.families: dict[str, str | None] = {}
        self.sizes: dict[str, str | None] = {}
        self.consecutive_br = False
        self.reset_family = False  # some text was reset to the client default (initial, revert)
        self.reset_size = False
        self.unreadable_font = False  # a `font` shorthand this scan cannot read
        self.style_text = ""  # the CSS of any <style> element: it can restyle every text run
        self._after_br = False
        self._in_style = 0
        self._stack: list[tuple[str, str | None, str | None]] = []
        self._hidden = 0  # depth inside head, script, style, title: never rendered as body text

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "br":
            if self._after_br:
                self.consecutive_br = True
            self._after_br = True
        else:
            self._after_br = False
        if tag in _VOID_TAGS:
            return
        if tag == "body":  # <body> ends an unclosed <head>, whose text was never rendered
            self._hidden = 0
            self._stack = [entry for entry in self._stack if entry[0] != "head"]
        closes = _IMPLIED_END.get(tag, frozenset())
        self._close_implied(closes)
        if tag in _NON_RENDERED_TAGS:
            self._hidden += 1
        if tag == "style":
            self._in_style += 1
        _, family, size = self._stack[-1] if self._stack else ("", None, None)
        if tag == "font":
            for name, value in attrs:
                if name.lower() == "face" and value:
                    family = value
                elif name.lower() == "size" and value:
                    size = _legacy_font_size(value, size)
        for name, value in attrs:
            if name.lower() == "style" and value:
                family, size = self._read_style(value, family, size)
        self._stack.append((tag, family, size))

    def _close_implied(self, closes: frozenset[str]) -> None:
        """Close the nearest open element in ``closes`` and everything inside it.

        Only inline elements may sit between: a block, list or table boundary stops the search.
        """
        while closes:
            for index in range(len(self._stack) - 1, -1, -1):
                name = self._stack[index][0]
                if name in closes:
                    del self._stack[index:]
                    break
                if name not in _INLINE_TAGS:
                    return
            else:
                return

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag not in _VOID_TAGS:
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        self._after_br = False
        if tag in _NON_RENDERED_TAGS and self._hidden:
            self._hidden -= 1
        if tag == "style" and self._in_style:
            self._in_style -= 1
        for index in range(len(self._stack) - 1, -1, -1):
            if self._stack[index][0] == tag:
                del self._stack[index:]
                return

    def handle_data(self, data: str) -> None:
        if self._in_style:
            self.style_text += data
        if not data.strip() or self._hidden:
            return
        self._after_br = False
        _, family, size = self._stack[-1] if self._stack else ("", None, None)
        self.families.setdefault(_family_key(family) if family else "", family)
        self.sizes.setdefault(_normalize_font_size(size) if size else "", size)
        self.reset_family = self.reset_family or family == ""
        self.reset_size = self.reset_size or size == ""

    def _read_style(
        self, style: str, family: str | None, size: str | None
    ) -> tuple[str | None, str | None]:
        """The font after one ``style`` attribute; ``!important`` beats a later plain one."""
        parent_family, parent_size = family, size
        style = _CSS_COMMENT.sub(" ", style)
        important: set[str] = set()  # "family" / "size" already set with !important here
        for declaration in style.split(";"):
            prop, _, value = declaration.partition(":")
            prop = prop.strip().casefold()
            value = value.strip()
            flagged = re.search(r"\s*!\s*important\s*$", value, flags=re.IGNORECASE) is not None
            value = re.sub(r"\s*!\s*important\s*$", "", value, flags=re.IGNORECASE)
            keyword = value.casefold()
            targets = {
                "all": {"family", "size"},
                "font": {"family", "size"},
                "font-family": {"family"},
                "font-size": {"size"},
            }
            wanted = targets.get(prop, set())
            if not flagged:
                wanted = wanted - important
            if not value or not wanted:
                continue
            if flagged:
                important |= wanted
            if keyword in _CSS_INHERIT:  # the parent's font, whatever an earlier line said
                if "family" in wanted:
                    family = parent_family
                if "size" in wanted:
                    size = parent_size
                continue
            if keyword in _CSS_RESET:  # back to the client default, not the parent's font
                # "" (not None): an explicit reset, which `require_configured_mail_font` refuses.
                if "family" in wanted:
                    family = ""
                if "size" in wanted:
                    size = ""
                continue
            if prop == "font-family":
                family = value
            elif prop == "font-size":
                size = _resolve_font_size(value, parent_size)
            elif prop == "font":
                match = _FONT_SHORTHAND_RE.search(value)
                if match is not None:
                    if "size" in wanted:
                        size = _resolve_font_size(match.group(1), parent_size)
                    if "family" in wanted:
                        family = match.group("family")
                else:
                    self.unreadable_font = True  # a keyword size or a system font
        return family, size


def validate_no_double_signature(
    content: str,
    *,
    config: BlumkinConfig,
    body_type: str,
    signature_text: str,
    signature_body_type: str = "html",
) -> None:
    """Refuse a body that already ends in a sign-off when blumkin is about to append one.

    ``signature_text`` is the signature exactly as it would be appended, in
    ``signature_body_type`` (``"html"`` or ``"text"``); it is reduced to text lines first.
    """
    if not config.message_policy.forbid_double_signature:
        return
    full_name = config.mail_signature.name.strip().casefold()
    first_name = full_name.split()[0] if full_name else ""
    lines = _plain_lines(content, body_type=body_type)
    signature_lines = {
        line.strip(" ,.;:-").casefold()
        for line in _plain_lines(signature_text, body_type=signature_body_type)
    }
    for index in range(max(0, len(lines) - 3), len(lines)):
        line = lines[index]
        stripped = line.strip(" ,.;:-").casefold()
        previous = lines[index - 1].strip(" ,.;:-").casefold() if index else ""
        # The full name at the end of a short line is a signature. The first name counts only
        # on a line of its own right after a closing word ("Best,"), so "Thanks, Ada" or
        # "Let's ask Ada", addressed to someone who shares the first name, is not refused.
        is_signature = (
            bool(full_name)
            and re.search(rf"(?<!\w){re.escape(full_name)}$", stripped) is not None
            and len(stripped.split()) <= len(full_name.split()) + 2
        ) or (
            bool(first_name)
            and stripped == first_name
            and (previous in _CLOSING_WORDS or index == 0)
        )
        if is_signature or (stripped and stripped in signature_lines):
            raise ValueError(
                f"mail body already ends with a signature ({line.strip()!r}) and the configured "
                "[mail.signature] would be appended as well; drop the sign-off from the body, "
                "or pass --no-signature (see docs/outbound-message-policy.md)"
            )


_CLOSING_WORDS = frozenset(
    {
        "all the best",
        "best",
        "best regards",
        "best wishes",
        "cheers",
        "kind regards",
        "many thanks",
        "regards",
        "respectfully",
        "sincerely",
        "thank you",
        "thanks",
        "warm regards",
        "yours",
        "yours truly",
    }
)


_BLOCK_TAG_RE = re.compile(
    r"(?i)<\s*/?\s*(?:br|p|div|li|ul|ol|dl|dd|dt|table|thead|tbody|tfoot|tr|td|th|blockquote"
    r"|pre|hr|h[1-6]|section|article|header|footer)\b[^>]*>"
)


def _plain_lines(content: str, *, body_type: str) -> list[str]:
    """The lines a reader sees: HTML source newlines collapse to spaces, block tags break lines."""
    text = content
    if body_type == "html":
        text = re.sub(r"\s+", " ", text)
        text = _BLOCK_TAG_RE.sub("\n", text)
        text = html.unescape(re.sub(r"<[^>]+>", "", text))
    return [line.strip() for line in text.splitlines() if line.strip()]


CHAT_BODY_TYPES = ("text", "markdown", "html")

_CHAT_ALLOWED_TAGS = frozenset(
    {
        "a", "at", "b", "blockquote", "br", "code", "em", "h1", "h2", "h3", "h4", "h5", "h6", "i",
        "li", "ol", "p", "pre", "s", "strong", "table", "tbody", "td", "th", "thead", "tr",
        "u", "ul",
    }
)  # fmt: skip
_CHAT_VOID_TAGS = frozenset({"br"})
_CHAT_DROP_WITH_CONTENT = frozenset({"script", "style", "title", "iframe", "object"})
_CHAT_SAFE_HREF_RE = re.compile(r"^(https?://|mailto:)", re.IGNORECASE)
# A link starts at `http(s)://` followed by a host: a letter or digit (Unicode ones included, so
# `https://…` is not a link) or an IPv6 literal in brackets. It runs to whitespace or a bracket
# or quote (see `_count_bare_links`).
_CHAT_LINK_START_RE = re.compile(r"https?://(?=[^\W_]|\[[0-9a-f:.]+\])", re.IGNORECASE)
_CHAT_LINK_BODY_RE = re.compile(r"(?:\[[0-9a-f:.]+\])?[^\s<>\"'()\[\]{}]*", re.IGNORECASE)
_CHAT_LIST_MARKER_RE = re.compile(r"^\s*(?:[-*\u2022]|\d+[.)])\s+\S")
_CHAT_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+\S")
_CHAT_INDENTED_RE = re.compile(r"^(?: {4}|\t)\s*\S")
# A real tag name from the set Teams shows (and a few common ones), so `a < b` and an
# email-style `<name@example.com>` are never matched: the name must be followed by whitespace,
# `/` or `>`, and `<a` needs an `href`.
_ATTRS = r"""(?:[^<>"']|"[^"]*"|'[^']*')*"""  # quote-aware: `title="a < b"` stays in the tag
_HTML_TAG_RE = re.compile(
    r"</?(?:p|br|b|strong|i|em|u|s|ul|ol|li|pre|code|div|span|blockquote|h[1-6]|table|tr|td|img)"
    rf"(?:\s{_ATTRS})?/?>"
    rf"|<a\s{_ATTRS}\bhref\b{_ATTRS}>"
    r"|</a\s*>",
    re.IGNORECASE,
)


class _ChatHtmlSanitizer(HTMLParser):
    """Keep the Teams-supported subset of HTML: drop every other tag, keep its text."""

    def __init__(self, *, allow_mentions: bool = False) -> None:
        super().__init__(convert_charrefs=True)
        self._allow_mentions = allow_mentions
        self.out: list[str] = []
        self._open: list[str] = []
        self._skip_depth = 0
        self._skip_tag = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._skip_depth:
            if tag == self._skip_tag:
                self._skip_depth += 1
            return
        if tag in _CHAT_DROP_WITH_CONTENT:
            self._skip_depth, self._skip_tag = 1, tag
            return
        if tag not in _CHAT_ALLOWED_TAGS or (tag == "at" and not self._allow_mentions):
            return
        if tag in _CHAT_VOID_TAGS:
            self.out.append(f"<{tag}>")
            return
        extra = ""
        if tag == "at":
            ident = next((v for k, v in attrs if k == "id" and v), None)
            if ident is None or not ident.strip().isdigit():
                return  # an at tag without a numeric id cannot match a mention entity
            extra = f' id="{ident.strip()}"'
        if tag == "a":
            href = next((v for k, v in attrs if k == "href" and v), None)
            if href and _CHAT_SAFE_HREF_RE.match(href.strip()):
                extra = f' href="{html.escape(href.strip(), quote=True)}"'
        self.out.append(f"<{tag}{extra}>")
        self._open.append(tag)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _CHAT_VOID_TAGS:
            self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        if self._skip_depth:
            if tag == self._skip_tag:
                self._skip_depth -= 1
            return
        if tag in _CHAT_VOID_TAGS or tag not in self._open:
            return
        while self._open:  # close any implied-open inner tags first
            top = self._open.pop()
            self.out.append(f"</{top}>")
            if top == tag:
                break

    def handle_data(self, data: str) -> None:
        if not self._skip_depth:
            self.out.append(html.escape(data, quote=False))

    def result(self) -> str:
        while self._open:
            self.out.append(f"</{self._open.pop()}>")
        return "".join(self.out).strip()


def sanitize_chat_html(markup: str, *, allow_mentions: bool = False) -> str:
    """Reduce an HTML chat body to the subset Teams renders.

    Allowed: paragraphs, headings, lists, bold, italic, underline, strike, links
    (``http(s)`` and ``mailto`` only), ``pre``, ``code``, ``blockquote`` and ``br``. Any other
    tag is dropped but its text kept; ``script`` and ``style`` lose their content too; every
    attribute except a safe ``href`` is removed. ``<at id="N">`` mention tags are kept only with
    ``allow_mentions``, which blumkin sets for a body it built itself next to a ``mentions``
    entity; a hand-typed ``<at>`` in authored HTML is dropped like any other unknown tag.
    """
    parser = _ChatHtmlSanitizer(allow_mentions=allow_mentions)
    parser.feed(markup)
    parser.close()
    return parser.result()


_CHAT_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")


def fence_indented_code(markdown: str) -> str:
    """Turn indented code blocks into fenced ones, which the Markdown renderer keeps as code.

    The renderer strips every paragraph line, so an indented block would lose its indentation.
    As in Markdown, a block starts after a blank line (or at the start), may contain blank
    lines, and ends at the first non-indented line. Existing fences (``` or ~~~, indented by
    at most three spaces) are copied through untouched, and an indented line that continues a
    list item stays prose.
    """
    out: list[str] = []
    block: list[str] = []
    blanks: list[str] = []
    prev_blank = True
    fence = ""
    in_list = False

    def flush() -> None:
        nonlocal block
        if block:
            if any(row.strip().startswith("```") for row in block):
                # The renderer only knows plain ``` fences, so a block holding one cannot be
                # wrapped; keep it as the author wrote it rather than close the fence early.
                out.extend(f"    {row}" for row in block)
            else:
                out.extend(["```", *block, "```"])
            block = []

    for line in markdown.splitlines():
        marker = _CHAT_FENCE_RE.match(line)
        if fence:
            out.append(line)
            if marker and marker.group(1)[0] == fence[0] and len(marker.group(1)) >= len(fence):
                fence = ""
            continue
        if marker:
            flush()
            out.extend(blanks)
            blanks = []
            fence = marker.group(1)
            out.append(line)
            prev_blank = False
            continue
        if not line.strip():
            if block:
                blanks.append("")
            else:
                out.append(line)
            prev_blank = True
            continue
        indented = bool(_CHAT_INDENTED_RE.match(line)) and not in_list
        if indented and (prev_blank or block):
            block.extend(blanks)  # a blank line inside the block belongs to it
            blanks = []
            block.append(line[4:] if line.startswith("    ") else line[1:])
            prev_blank = False
            continue
        flush()
        out.extend(blanks)
        blanks = []
        out.append(line)
        prev_blank = False
        if _CHAT_LIST_MARKER_RE.match(line):
            in_list = True
        elif not line.startswith((" ", "\t")):
            in_list = False
    flush()
    out.extend(blanks)
    return "\n".join(out)


def chat_html_has_visible_text(markup: str) -> bool:
    """True when sanitized chat HTML still shows something (not only empty tags or spaces)."""
    text = html.unescape(re.sub(r"<[^>]+>", "", markup)).replace("\xa0", " ")
    return bool(text.strip())


def validate_structured_chat_has_formatting(
    text: str, *, config: BlumkinConfig, body_type: str
) -> None:
    """Refuse a plain-text chat body that is clearly structured.

    Teams shows a ``text`` body with its paragraphs run together and its indentation lost.
    A body with more than one blank-line-separated section and a list, heading, code fence or
    indented block belongs in ``--body-type markdown`` (or ``html``). Short single-section
    messages are never refused.
    """
    if body_type != "text" or not config.message_policy.require_formatting_for_structured_chat:
        return
    sections = [part for part in re.split(r"\n\s*\n", text.strip()) if part.strip()]
    if len(sections) < 2:
        return
    lines = text.splitlines()
    structured = any(
        _CHAT_LIST_MARKER_RE.match(line)
        or _CHAT_HEADING_RE.match(line)
        or line.strip().startswith("```")
        or _CHAT_INDENTED_RE.match(line)
        for line in lines
    )
    if structured:
        raise ValueError(
            "chat text has sections with lists, headings, code or indentation, which Teams "
            "shows cramped in a plain-text message; pass --body-type markdown (or html), or "
            "set require_formatting_for_structured_chat = false for the profile "
            "(see docs/outbound-message-policy.md)"
        )


def validate_no_html_in_text(text: str, *, config: BlumkinConfig, body_type: str) -> None:
    """Refuse a plain-text chat body that holds HTML tags.

    A ``text`` body is sent as typed, so Teams shows the tags themselves to every reader (issue
    #875). ``a < b`` and ``<name@example.com>`` are not tags and pass.
    """
    if body_type != "text" or not config.message_policy.forbid_html_in_text:
        return
    found = _HTML_TAG_RE.search(text)
    if found:
        raise ValueError(
            f"the text contains the HTML tag {found.group(0)[:40]!r}, which Teams would show as "
            "typed in a plain-text message; pass --body-type html to send the markup as "
            "formatting, remove the tags (or rewrite the body in Markdown with --body-type "
            "markdown, which shows raw HTML literally), or set forbid_html_in_text = false for "
            "the profile (see docs/outbound-message-policy.md)"
        )
