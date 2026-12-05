"""The reactions blumkin can set on a Teams message (issue #863).

Graph accepts the six named reactions below (and any unicode emoji). Only the fixed list is
offered, so an agent cannot send an arbitrary string as a reaction.
"""

from __future__ import annotations

#: Name -> the emoji Teams shows for it. The key is what Graph's ``reactionType`` carries.
REACTION_EMOJI: dict[str, str] = {
    "angry": "😠",
    "heart": "❤️",
    "laugh": "😆",
    "like": "👍",
    "sad": "🙁",
    "surprised": "😮",
}

REACTION_TYPES: tuple[str, ...] = tuple(sorted(REACTION_EMOJI))


def wire_reaction(name: str) -> str:
    """What Graph's ``reactionType`` carries for ``name``: the emoji, which its actions document.

    The reaction resource also lists legacy names, but ``setReaction`` / ``unsetReaction`` ask
    for Unicode, so that is what is sent.
    """
    return REACTION_EMOJI[name]


def normalize_reaction(value: str | None) -> str:
    """The Graph reaction name for ``value`` (a name, or the emoji itself); refuse the rest."""
    text = (value or "").strip()
    lowered = text.lower()
    if lowered in REACTION_EMOJI:
        return lowered
    for name, emoji in REACTION_EMOJI.items():
        if text.replace("️", "") == emoji.replace("️", ""):
            return name
    raise ValueError(
        f"--reaction must be one of {', '.join(REACTION_TYPES)} (or its emoji), got {text!r}"
    )
