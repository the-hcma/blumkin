"""Real Teams @mentions for channel posts and chat messages (issue #857).

Graph notifies someone only when the message body carries ``<at id="N">Name</at>`` and the
message has a matching ``mentions`` entity. Typing ``@Name`` is plain text and notifies nobody.
Drafts therefore use an explicit syntax, ``@[Display Name]`` (or ``@[user@example.com]``),
resolved to a directory user at draft time; ``@[channel]`` and ``@[team]`` are mass mentions,
refused unless allowed. A guest (B2B) user is not in the directory search, so a channel post also
looks in the members of the team (or private or shared channel) it goes to (issue #936).
"""

from __future__ import annotations

import html
import re
import secrets
from collections.abc import Awaitable, Callable
from typing import Any

from msgraph.generated.models.chat_message_mention import ChatMessageMention
from msgraph.generated.models.chat_message_mentioned_identity_set import (
    ChatMessageMentionedIdentitySet,
)
from msgraph.generated.models.identity import Identity
from msgraph.generated.models.teamwork_conversation_identity import TeamworkConversationIdentity
from msgraph.generated.models.teamwork_conversation_identity_type import (
    TeamworkConversationIdentityType,
)

from blumkin.config import BlumkinConfig
from blumkin.skills.people import people_resolve

MASS_NAMES = ("channel", "team")
# "@[" right after a word character or a dot is code or text such as `items@[0]`, not a mention.
MENTION_RE = re.compile(r"(?<![\w.])@\[([^\[\]\r\n]{1,100})\]")
#: Reads the people a message is posted to, as `{"id", "display_name", "email"}` dicts, or
#: raises `MembersUnavailable`.
MembersLoader = Callable[[], Awaitable[list[dict[str, Any]]]]


class MembersUnavailable(Exception):
    """The people a message is posted to cannot be read (a flag is off, or Graph refused).

    ``reason`` says why and what to do about it; the mention that needed them is then refused
    with the directory's own error ("no people match" or "is not a directory
    account"), with the reason added, never with this one.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


# Fenced blocks and inline code spans show text literally, so a mention there is an example.
_CODE_RE = re.compile(
    # fenced block: opens at the start of a line, runs to a closing fence or the end of the text
    r"^ {0,3}(?P<fence>```|~~~).*?(?:^ {0,3}(?P=fence)|\Z)"
    # inline span of any tick count; it may wrap a line but never crosses a blank line
    r"|(?P<ticks>`+)(?!`)(?:(?!\n[ \t]*\n).)+?(?<!`)(?P=ticks)(?!`)",
    re.DOTALL | re.MULTILINE,
)
_GLUED_RE = re.compile(r"(?<=[\w.])@\[([^\[\]\r\n]{1,100})\]")
# A capitalised word after a bare "@" that is not part of an address or a bracketed mention:
# almost certainly someone who meant to mention a person and will notify nobody.
_BARE_AT_RE = re.compile(r"(?<![\w.@\[])@(?!\[)([A-Z][\w'-]+)")


def is_markdown(body_type: str | None) -> bool:
    """Code spans exist only in a markdown body; in text or HTML the backticks are just text."""
    return (body_type or "text").strip().lower() == "markdown"


def _mention_matches(text: str, markdown: bool = False) -> list[re.Match[str]]:
    """The ``@[...]`` matches, leaving out those inside a markdown code span or fence."""
    code = [match.span() for match in _CODE_RE.finditer(text)] if markdown else []
    return [
        m
        for m in MENTION_RE.finditer(text)
        if not any(start <= m.start() < end for start, end in code)
    ]


def mention_names(text: str, markdown: bool = False) -> list[str]:
    """The names inside ``@[...]`` in order of appearance, repeats included."""
    return [m.group(1).strip() for m in _mention_matches(text, markdown)]


#: An email address that is not part of a longer token. The left boundary excludes the characters
#: that join an address to a URL or query (`/`, `=`, `?`, `&`, `:`, `#`, `%`), so the address in
#: `https://x.test/?to=ada@example.com` is part of a URL, not a bare address.
_EMAIL_RE = re.compile(
    r"(?<![\w.+@\[/=?&:#%-])[\w.+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+(?![\w@-])"
)
#: Link syntax the mail and chat renderers turn into an anchor, `[label](target)`: its label and
#: target are skipped. An `<...>` autolink is not link syntax there and is not exempt.
_LINKED_RE = re.compile(r"\[[^\[\]\n]*\]\([^)\n]*\)")
#: A URL with a scheme, whose query or path may carry an address.
_URL_RE = re.compile(r"(?i)\b(?:https?|ftp)://\S+")


def bare_email_warnings(text: str, markdown: bool = False) -> list[str]:
    """Warn about an email address typed as plain text in a markdown body.

    The body renders it as unlinked text, so a reader cannot click it. Each distinct address
    is named once with the link to write instead. Only a markdown body is checked (a text body
    has no link syntax, and an HTML body carries its own markup); an address in a code span or
    fence, inside a `[label](target)` link or a URL, or inside an `@[...]` mention is left alone.
    """
    if not markdown:
        return []
    stripped = _CODE_RE.sub("", text)
    stripped = _LINKED_RE.sub("", stripped)
    stripped = _URL_RE.sub("", stripped)
    stripped = MENTION_RE.sub("", stripped)
    found: list[str] = []
    seen: set[str] = set()
    for match in _EMAIL_RE.finditer(stripped):
        address = match.group(0)
        key = address.casefold()
        if key in seen or not address.isprintable():
            continue
        seen.add(key)
        found.append(
            f"'{address}' is plain text, so it is not a link; write "
            f"[{address}](mailto:{address}) to make it one"
        )
    return found


def bare_at_warnings(text: str, markdown: bool = False) -> list[str]:
    """Warn about ``@Name`` typed without brackets, which notifies nobody."""
    stripped = _CODE_RE.sub("", text) if markdown else text
    stripped = MENTION_RE.sub("", stripped)
    found = [
        f"'@[{glued.group(1)}]' follows a word or a dot, so it is plain text and notifies "
        "nobody; put a space before the @"
        for glued in _GLUED_RE.finditer(stripped)
    ]
    stripped = _GLUED_RE.sub("", stripped)
    for match in _BARE_AT_RE.finditer(stripped):
        if match.group(1).casefold() in MASS_NAMES:
            continue
        found.append(
            f"'@{match.group(1)}' is plain text and notifies nobody; write @[{match.group(1)}] "
            "(a full name or an email) to mention them"
        )
    return found


async def resolve_mentions(
    text: str,
    *,
    config: BlumkinConfig,
    mass_targets: dict[str, dict[str, Any]] | None,
    allow_mass: bool,
    markdown: bool = False,
    members: MembersLoader | None = None,
) -> dict[str, dict[str, Any]]:
    """Resolve every distinct ``@[name]`` in ``text``; fail closed on anything uncertain.

    ``mass_targets`` maps ``channel`` / ``team`` to ``{"id", "name"}`` for a channel post and is
    ``None`` in a chat, where mass mentions do not exist. ``members`` reads the people the
    message is posted to (``{"id", "display_name", "email"}`` each), once (a failure
    too) and only for a name the directory cannot settle (finds nobody, or only an outside
    contact; several people stay an error, settled by the exact email): guests are in the team
    but not in the directory search.
    """
    resolved: dict[str, dict[str, Any]] = {}
    for name in mention_names(text, markdown):
        if name in resolved:
            continue
        if name.casefold() in MASS_NAMES:
            resolved[name] = _mass_mention(name, mass_targets, allow_mass, config)
        else:
            resolved[name] = await _user_mention(name, config, members)
    return resolved


def _mass_mention(
    name: str,
    mass_targets: dict[str, dict[str, Any]] | None,
    allow_mass: bool,
    config: BlumkinConfig,
) -> dict[str, Any]:
    kind = name.casefold()
    if mass_targets is None:
        raise ValueError(
            f"@[{name}] mentions everyone in a channel or team and does not exist in a chat; "
            "mention people by name"
        )
    if not allow_mass and config.message_policy.forbid_mass_mentions:
        raise ValueError(
            f"@[{name}] would notify every member of the {kind}; pass --allow-mass-mention to "
            "mean it, or set forbid_mass_mentions = false in the profile's [message_policy]"
        )
    target = mass_targets[kind]
    return {
        "conversation_id": str(target["id"]),
        "display_name": str(target["name"]),
        "kind": kind,
    }


async def _user_mention(
    name: str, config: BlumkinConfig, members: MembersLoader | None = None
) -> dict[str, Any]:
    from blumkin.skills.errors import (
        ScopeAddonDisabledError,
    )  # errors imports chat, which imports us

    if not config.wo1162425_scopes:
        raise ScopeAddonDisabledError(
            "mentioning someone looks them up in the directory, which needs People.Read.",
            hint=(
                "Set wo1162425_scopes = true in config.toml, delete the token cache and auth "
                "record, then run `blumkin auth login`. No message was drafted or posted."
            ),
        )
    is_email = "@" in name
    try:
        found = await people_resolve(
            name=None if is_email else name, email=name if is_email else None, config=config
        )
    except LookupError as not_found:
        return await _from_members(name, members, not_found)
    if found["ambiguous"]:
        listed = ", ".join(f"{p.get('display_name')} <{p.get('email')}>" for p in found["matches"])
        # Several directory people share the name: a member of the same name is not known to be
        # any of them, so the exact email stays the only way to settle it.
        raise ValueError(
            f"@[{name}] matches {len(found['matches'])} people; use the exact email, as in "
            f"@[address@example.com], of one of: {listed}"
        )
    person = found["person"]
    if not person.get("user_principal_name") or not person.get("id"):
        return await _from_members(
            name,
            members,
            ValueError(
                f"@[{name}] is not a directory account ({person.get('display_name') or name}), "
                "and Teams can only mention people in the directory"
            ),
            contact=person,
        )
    return {
        "display_name": str(person.get("display_name") or name),
        "email": person.get("email"),
        "kind": "user",
        "user_id": str(person["id"]),
    }


async def _from_members(
    name: str,
    members: MembersLoader | None,
    refusal: Exception,
    contact: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The one member ``name`` points at, or ``refusal`` when there is none to use.

    The directory could not give a usable answer (nobody, or a contact that is not a
    directory account): a guest on the team may still be that person. ``refusal`` is raised when
    the members cannot be read (with the reason added, so a typo is not reported as a scope
    problem) or hold no exact match. When the directory found an outside ``contact``, the member
    is that person only if its email (or the address its guest sign-in name stands for) is one of
    the contact's addresses: a guest who merely
    shares the name is a different identity, so the mention is refused and the exact email asked
    for.
    """
    if members is None:
        raise refusal
    try:
        member = _member_mention(name, await members())
    except MembersUnavailable as unavailable:
        raise type(refusal)(f"{refusal} ({unavailable.reason})") from refusal
    if member is None:
        raise refusal
    if contact is not None:
        known = {
            str(address).casefold()
            for address in (
                contact.get("email"),
                contact.get("user_principal_name"),
                *(contact.get("emails") or []),
            )
            if address
        }
        held = str(member.get("email") or "")
        if not known & {held.casefold(), *(a.casefold() for a in _guest_mail(held))}:
            raise refusal
    return member


def _guest_mail(name: str) -> list[str]:
    """The address a guest's sign-in name stands for (``a_b.com#EXT#@t.onmicrosoft.com``)."""
    local, marker, _ = name.casefold().partition("#ext#")
    if not marker or "_" not in local:
        return []
    user, _, domain = local.rpartition("_")
    return [f"{user}@{domain}"] if user and domain else []


def _member_mention(name: str, members: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The one member a name, an email or a guest's sign-in name points at, else None.

    Exact matches only (case ignored), so a mention never lands on a near miss; two accounts
    that match fail closed with their addresses listed. A member with no account id counts toward
    ambiguity but is never the one selected (None is returned when it is the only match).
    """
    wanted = {name.casefold(), *_guest_mail(name)}
    # A guest's address may be held as their sign-in name, which stands for a mail address.
    matches = [
        member
        for member in members
        if str(member.get("display_name") or "").casefold() in wanted
        or str(member.get("email") or "").casefold() in wanted
        or wanted & {a.casefold() for a in _guest_mail(str(member.get("email") or ""))}
    ]
    if not matches:
        return None
    # A shared channel lists one row per membership path, so one account can appear twice; a
    # member with no account id still counts for ambiguity, and is never the one selected.
    matches = list(
        {
            str(member.get("id") or f"x:{member.get('display_name')}:{member.get('email')}"): member
            for member in matches
        }.values()
    )
    if len(matches) > 1:
        listed = ", ".join(f"{m.get('display_name')} <{m.get('email')}>" for m in matches)
        raise ValueError(
            f"@[{name}] matches {len(matches)} members; use the exact email, as in "
            f"@[address@example.com], of one of: {listed}"
        )
    member = matches[0]
    if not member.get("id"):
        return None
    return {
        "display_name": str(member.get("display_name") or name),
        "email": member.get("email"),
        "kind": "user",
        "user_id": str(member["id"]),
    }


def tokenize(text: str, markdown: bool = False) -> tuple[str, str]:
    """Replace each ``@[name]`` with a unique alphanumeric token; returns ``(text, prefix)``."""
    prefix = f"mntn{secrets.token_hex(6)}x"
    out: list[str] = []
    last = 0
    for index, match in enumerate(_mention_matches(text, markdown)):
        out.append(text[last : match.start()])
        out.append(f"{prefix}{index}x")
        last = match.end()
    out.append(text[last:])
    return "".join(out), prefix


def finish(
    content: str,
    prefix: str,
    names: list[str],
    resolved: dict[str, dict[str, Any]],
) -> tuple[str, list[dict[str, Any]]]:
    """Swap the tokens in composed HTML for ``<at>`` tags; return the HTML and the entities."""
    entities: list[dict[str, Any]] = []
    for index, name in enumerate(names):
        info = resolved[name]
        entities.append({"id": index, "text": info["display_name"], **info})
        tag = f'<at id="{index}">{html.escape(info["display_name"], quote=False)}</at>'
        token = f"{prefix}{index}x"
        if content.count(token) != 1:
            raise ValueError(
                f"@[{name}] did not survive formatting (it must sit in plain body text, "
                "not in a link, script or style). No draft was saved."
            )
        if _inside_markup(content, content.index(token)):
            raise ValueError(
                f"@[{name}] cannot sit inside a link or other HTML attribute. No draft was saved."
            )
        content = content.replace(token, tag, 1)
    return content, entities


def _inside_markup(content: str, position: int) -> bool:
    """True when ``position`` falls between a ``<`` and its ``>`` (a tag or attribute)."""
    return content.rfind("<", 0, position) > content.rfind(">", 0, position)


def verify_tags(content: str, entities: list[dict[str, Any]]) -> None:
    """Fail closed unless the final HTML still holds exactly one ``<at>`` tag per entity."""
    for entity in entities:
        if content.count(f'<at id="{entity["id"]}">') != 1:
            raise ValueError(
                f"the mention of {entity['display_name']!r} did not survive sanitizing the "
                "body. No draft was saved."
            )


def graph_mentions(entities: list[dict[str, Any]]) -> list[ChatMessageMention]:
    """The Graph ``mentions`` collection for stored mention entities."""
    out = []
    for entity in entities:
        if entity["kind"] == "user":
            who = ChatMessageMentionedIdentitySet(
                user=Identity(
                    id=entity["user_id"],
                    display_name=entity["display_name"],
                    additional_data={"userIdentityType": "aadUser"},
                )
            )
        else:
            kind = (
                TeamworkConversationIdentityType.Channel
                if entity["kind"] == "channel"
                else TeamworkConversationIdentityType.Team
            )
            who = ChatMessageMentionedIdentitySet(
                conversation=TeamworkConversationIdentity(
                    id=entity["conversation_id"],
                    display_name=entity["display_name"],
                    conversation_identity_type=kind,
                )
            )
        out.append(
            ChatMessageMention(id=entity["id"], mention_text=entity["display_name"], mentioned=who)
        )
    return out


def notified(entities: list[dict[str, Any]]) -> dict[str, Any]:
    """Who a draft will notify, for the author to see before confirming."""
    people = [
        {"display_name": e["display_name"], "email": e.get("email"), "kind": "user"}
        for e in entities
        if e["kind"] == "user"
    ]
    mass = [e["kind"] for e in entities if e["kind"] != "user"]
    return {"mass": sorted(set(mass)), "people": people}
