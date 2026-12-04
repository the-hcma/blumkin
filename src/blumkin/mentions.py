"""Real Teams @mentions for channel posts and chat messages (issue #857).

Graph notifies someone only when the message body carries ``<at id="N">Name</at>`` and the
message has a matching ``mentions`` entity. Typing ``@Name`` is plain text and notifies nobody.
Drafts therefore use an explicit syntax, ``@[Display Name]`` (or ``@[user@example.com]``),
resolved to a directory user at draft time; ``@[channel]`` and ``@[team]`` are mass mentions,
refused unless allowed.
"""

from __future__ import annotations

import html
import re
import secrets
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
) -> dict[str, dict[str, Any]]:
    """Resolve every distinct ``@[name]`` in ``text``; fail closed on anything uncertain.

    ``mass_targets`` maps ``channel`` / ``team`` to ``{"id", "name"}`` for a channel post and is
    ``None`` in a chat, where mass mentions do not exist.
    """
    resolved: dict[str, dict[str, Any]] = {}
    for name in mention_names(text, markdown):
        if name in resolved:
            continue
        if name.casefold() in MASS_NAMES:
            resolved[name] = _mass_mention(name, mass_targets, allow_mass, config)
        else:
            resolved[name] = await _user_mention(name, config)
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


async def _user_mention(name: str, config: BlumkinConfig) -> dict[str, Any]:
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
    found = await people_resolve(
        name=None if is_email else name, email=name if is_email else None, config=config
    )
    if found["ambiguous"]:
        listed = ", ".join(f"{p.get('display_name')} <{p.get('email')}>" for p in found["matches"])
        raise ValueError(
            f"@[{name}] matches {len(found['matches'])} people; use the exact email, as in "
            f"@[address@example.com], of one of: {listed}"
        )
    person = found["person"]
    if not person.get("user_principal_name") or not person.get("id"):
        raise ValueError(
            f"@[{name}] is not a directory account ({person.get('display_name') or name}), and "
            "Teams can only mention people in the directory"
        )
    return {
        "display_name": str(person.get("display_name") or name),
        "email": person.get("email"),
        "kind": "user",
        "user_id": str(person["id"]),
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
