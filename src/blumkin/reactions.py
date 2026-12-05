"""The reactions blumkin can set on a Teams message (issue #863).

Callers pick one of six named reactions (or type its emoji); the emoji is what is sent to
Graph, whose ``setReaction`` / ``unsetReaction`` actions ask for Unicode. They do not say which
emoji a name stands for: the mapping follows the Teams picker and is not verified against a live
tenant. Only the fixed list is offered, so an agent cannot send an arbitrary string as a
reaction.
"""

from __future__ import annotations

#: Name -> its emoji. The name is what callers type; the emoji is what Graph's ``reactionType``
#: carries (see ``wire_reaction``).
REACTION_EMOJI: dict[str, str] = {
    "angry": "😠",
    "heart": "❤️",
    "laugh": "😆",
    "like": "👍",
    "sad": "😢",
    "surprised": "😮",
}

#: Other emoji people type for a reaction. They are accepted as input only: what is sent is
#: always the emoji in ``REACTION_EMOJI``.
_ALIASES: dict[str, str] = {"🙁": "sad"}

REACTION_TYPES: tuple[str, ...] = tuple(sorted(REACTION_EMOJI))


def wire_reaction(name: str) -> str:
    """What Graph's ``reactionType`` carries for ``name``: the emoji.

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
    if text.replace("\ufe0f", "") in _ALIASES:
        return _ALIASES[text.replace("\ufe0f", "")]
    raise ValueError(
        f"--reaction must be one of {', '.join(REACTION_TYPES)} (or its emoji), got {text!r}"
    )
