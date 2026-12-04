"""Steer replies and forwards towards ``mail reply`` / ``mail forward`` (issue #866).

A reply composed as a fresh ``mail draft`` with ``RE:`` typed into the subject does not join
the original conversation: the recipient sees a new thread, the quoted original is missing and
the recipients inherited from the original are lost. ``mail.draft`` and ``mail.update-draft``
share these checks across the Microsoft and Google providers.

The rule is ``message_policy.require_threaded_replies`` (default on). ``--new-thread`` is the
explicit opt-out for a deliberate new conversation. The mailbox lookup is read-only, bounded
and fails open: a lookup error never blocks a draft, it only leaves a visible note.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Iterable
from email.utils import getaddresses
from typing import Any, Literal

from blumkin.config import BlumkinConfig

ThreadKind = Literal["forward", "reply"]

#: How many mailbox matches the lookup reads. The check only needs to know whether one exists.
LOOKUP_TOP = 10

#: Graph cannot filter a ``$search`` by folder, so one wider page is read and the first
#: ``LOOKUP_TOP`` eligible messages are kept.
LOOKUP_FETCH = 50

#: One or more leading ``RE:`` / ``FW:`` / ``Fwd:`` markers (any case, spaces around the colon).
_PREFIX_RE = re.compile(r"^\s*((?:re|fw|fwd)\s*:\s*)+", re.IGNORECASE)
_FIRST_PREFIX_RE = re.compile(r"^\s*(re|fw|fwd)\s*:", re.IGNORECASE)
_SPACE_RE = re.compile(r"\s+")

#: Anything that is not a letter, digit or space: Graph ``$search`` (KQL) and Gmail ``q=`` both
#: give such characters meaning (``-draft`` excludes, ``Q4: budget`` is a field query).
_SEARCH_SYNTAX_RE = re.compile(r"[^\w\s]")

Search = Callable[[str], Awaitable[list[dict[str, Any]]]]


async def guard_new_draft(
    subject: str,
    recipients: Iterable[str],
    *,
    config: BlumkinConfig,
    new_thread: bool,
    search: Search,
) -> dict[str, Any]:
    """Run every new-draft check; returns the notes to show in the draft output.

    Raises ``ValueError`` when the draft looks like a reply. ``new_thread`` is echoed back so
    the output shows the author asked for a fresh conversation.
    """
    kind = check_new_draft_subject(subject, config=config, new_thread=new_thread)
    extras: dict[str, Any] = {}
    if new_thread:
        extras["new_thread"] = True
    if kind is not None or new_thread or not config.message_policy.require_threaded_replies:
        return extras
    match, note = await find_replied_to(subject, recipients, search=search)
    if match is not None:
        refuse_lookup_match(match, subject, config=config)
    if note:
        extras["thread_check"] = note
    return extras


def check_new_draft_subject(
    subject: str, *, config: BlumkinConfig, new_thread: bool = False
) -> ThreadKind | None:
    """Refuse a fresh draft whose subject says it is a reply or forward.

    Returns the kind when the rule is off or ``new_thread`` lets it through (so the caller can
    still report it), and ``None`` for an ordinary subject. Raises ``ValueError`` otherwise.
    """
    kind = subject_kind(subject)
    if kind is None or new_thread or not config.message_policy.require_threaded_replies:
        return kind
    raise ValueError(_refusal(kind, subject))


async def find_replied_to(
    subject: str, recipients: Iterable[str], *, search: Search
) -> tuple[dict[str, Any] | None, str | None]:
    """Look for a mailbox message the draft looks like a reply to: same subject, same person.

    ``search`` takes the subject's words (punctuation stripped, so it can never be read as
    search syntax) and returns candidates: dicts with ``id``, ``subject`` and ``participants``
    (every sender and recipient address of the message), with drafts and deleted mail already
    left out. A candidate matches when its subject equals this one (reply markers, case and
    spacing ignored) and a participant is one of ``recipients``.

    Returns ``(match, note)``. ``note`` is set when the lookup could not run, so the caller can
    say so instead of silently skipping the check.
    """
    query = _SEARCH_SYNTAX_RE.sub(" ", normalized_subject(subject))
    query = _SPACE_RE.sub(" ", query).strip()
    # A recipient can be typed "Ada <ada@example.com>"; only the bare address is comparable.
    wanted = {address.strip().lower() for _name, address in getaddresses(recipients) if address}
    if not query or not wanted:
        return None, None
    try:
        candidates = await search(query)
    except Exception as err:  # noqa: BLE001 - a lookup error must never block a draft
        return None, f"thread check skipped: mailbox lookup failed ({type(err).__name__})"
    target = normalized_subject(subject)
    for item in candidates:
        if normalized_subject(str(item.get("subject") or "")) != target:
            continue
        people = {str(address).strip().lower() for address in item.get("participants") or []}
        if people & wanted:
            return item, None
    return None, None


def normalized_subject(subject: str) -> str:
    """The subject without reply/forward markers, case and spacing folded for comparison."""
    return _SPACE_RE.sub(" ", _PREFIX_RE.sub("", subject)).strip().lower()


def refuse_lookup_match(match: dict[str, Any], subject: str, *, config: BlumkinConfig) -> None:
    """Raise for a subject-and-recipient match unless the rule is off."""
    if not config.message_policy.require_threaded_replies:
        return
    message_id = match.get("id")
    raise ValueError(
        f"this draft looks like a reply: the mailbox already has a message with subject "
        f"{match.get('subject')!r} to or from the same person (id {message_id}), and a fresh "
        f"draft would start a new thread without the quoted original or its recipients. "
        f"{_fix(message_id)}"
    )


def subject_kind(subject: str) -> ThreadKind | None:
    """``reply`` for ``RE:``, ``forward`` for ``FW:`` / ``Fwd:``, else ``None``."""
    found = _FIRST_PREFIX_RE.match(subject)
    if found is None:
        return None
    return "reply" if found.group(1).lower() == "re" else "forward"


def check_subject_change(
    existing_subject: str | None,
    new_subject: str,
    *,
    config: BlumkinConfig,
    new_thread: bool = False,
    has_reply_headers: bool = False,
) -> None:
    """Keep a threaded draft threaded, and a fresh draft from posing as a reply.

    A draft is part of a thread when its subject carries a reply/forward marker or the provider
    says it has ``In-Reply-To`` / ``References`` headers (a reply in another language, or one
    whose subject was edited, has no English marker). A threaded draft keeps the same subject
    text, and the marker too when it had one. A draft that is not threaded may not be given a
    reply/forward marker, because that only imitates a reply. ``new_thread`` skips both.
    """
    if new_thread or not config.message_policy.require_threaded_replies:
        return
    had_marker = subject_kind(existing_subject or "") is not None
    if had_marker or has_reply_headers:
        same = normalized_subject(new_subject) == normalized_subject(existing_subject or "")
        if (had_marker and subject_kind(new_subject) is None) or not same:
            raise ValueError(
                f"this draft is part of a thread ({existing_subject!r}); changing its subject to "
                f"{new_subject!r} would break the thread. Keep the subject, or pass --new-thread "
                "to start a fresh conversation on purpose"
            )
        return
    kind = subject_kind(new_subject)
    if kind is not None:
        raise ValueError(_refusal(kind, new_subject))


def _fix(message_id: object = None) -> str:
    target = f"--id {message_id}" if message_id else "--id <message id>"
    return (
        f"Answer it with `mail reply {target}` (add `--all` for reply-all) or "
        f"`mail forward {target}`, which keep the thread; or pass --new-thread if you mean to "
        "start a new conversation"
    )


def _refusal(kind: ThreadKind, subject: str) -> str:
    verb = "reply" if kind == "reply" else "forward"
    return (
        f"the subject {subject!r} marks this {verb}, but a fresh draft does not join the "
        f"original conversation: the quoted original and the inherited recipients are missing. "
        f"{_fix()}"
    )
