"""Wait for a new message in a chat or channel by polling (issue #864).

``chat watch`` and ``channel watch`` poll ``chat last`` / ``channel last`` on a bounded interval
and return as soon as a message newer than the cursor appears, or when the timeout passes. The
cursor is ``CREATED|ID`` (the ``cursor`` of the previous result), so a message is never reported
twice. Without one, the watch starts from the newest message now: only later messages count.

Graph throttling (429, 503, 504) is waited out, for as long as its ``Retry-After`` says (or twice
the interval, growing), and never past the timeout. Any other error stops the watch.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from typing import Any

from blumkin.output import sanitize_terminal

#: How many new messages one result carries; more than this are flagged (``truncated``).
WINDOW = 50

MAX_INTERVAL_SECONDS = 300.0
MAX_TIMEOUT_SECONDS = 24 * 3600.0
MIN_INTERVAL_SECONDS = 2.0

_THROTTLE_STATUSES = frozenset({429, 503, 504})

Fetch = Callable[[int], Awaitable[Mapping[str, Any]]]
Key = tuple[datetime, str]


def cursor_text(key: Key) -> str:
    """The ``CREATED|ID`` text of a message key."""
    return f"{key[0].isoformat()}|{key[1]}"


def parse_cursor(value: str) -> Key:
    """``CREATED|ID`` as a key; the id may be left out of a hand-typed timestamp."""
    stamp, _, message_id = value.partition("|")
    try:
        when = datetime.fromisoformat(stamp.strip().replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(
            "--since must be the `cursor` of an earlier watch (CREATED|ID, an ISO 8601 "
            "timestamp and a message id)"
        ) from None
    return (when if when.tzinfo else when.replace(tzinfo=UTC)), message_id.strip()


def retry_after_seconds(err: object) -> float | None:
    """The wait a throttled Graph answer asks for (``Retry-After``), or None when it gave none."""
    headers = getattr(err, "response_headers", None)
    if not headers:
        return None
    try:
        pairs = list(headers.items())
    except AttributeError:
        return None
    for name, value in pairs:
        if str(name).lower() == "retry-after":
            raw = next(iter(value)) if isinstance(value, (set, list, tuple)) else value
            try:
                return max(0.0, float(raw))
            except TypeError, ValueError:
                return None
    return None


def throttled(err: BaseException) -> bool:
    """True when ``err`` (or the error it was raised from) is a retryable Graph throttle."""
    seen: set[int] = set()
    current: BaseException | None = err
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if getattr(current, "response_status_code", None) in _THROTTLE_STATUSES:
            return True
        current = current.__cause__ or current.__context__
    return False


def _key(item: Mapping[str, Any]) -> Key | None:
    created = item.get("created")
    if not created:
        return None
    try:
        return parse_cursor(f"{created}|{item.get('id') or ''}")
    except ValueError:
        return None


def _validate(timeout: float, interval: float, since: str | None = None) -> None:
    if not 0 < timeout <= MAX_TIMEOUT_SECONDS:
        raise ValueError(f"--timeout must be between 1 second and {int(MAX_TIMEOUT_SECONDS)}")
    if not MIN_INTERVAL_SECONDS <= interval <= MAX_INTERVAL_SECONDS:
        raise ValueError(
            f"--interval must be between {int(MIN_INTERVAL_SECONDS)} and "
            f"{int(MAX_INTERVAL_SECONDS)} seconds"
        )
    if since and since.strip():
        parse_cursor(since)  # a bad cursor is refused before anything is read


async def watch(
    fetch: Fetch,
    *,
    since: str | None,
    timeout: float,
    interval: float,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    clock: Callable[[], float] = time.monotonic,
    deadline: float | None = None,
) -> dict[str, Any]:
    """Poll ``fetch(n)`` (newest-first ``items``) until a message newer than the cursor appears.

    Returns ``items`` (oldest first), the ``cursor`` to pass as ``since`` next time, ``timed_out``
    and ``throttled`` (the timeout came while Graph was throttling), and ``truncated`` (more new
    messages than one poll reads: the cursor then moves past the ones not returned).
    """
    _validate(timeout, interval, since)
    if deadline is None:
        deadline = clock() + timeout
    cursor = parse_cursor(since) if since and since.strip() else None
    failures = 0
    last_throttled = False
    while True:
        wait = interval
        try:
            if cursor is None:  # the starting read: only what arrives after it counts
                newest = [key for item in (await fetch(1))["items"] if (key := _key(item))]
                cursor = max(newest) if newest else (datetime.min.replace(tzinfo=UTC), "")
                failures = 0
                last_throttled = False
                continue
            rows = list((await fetch(WINDOW + 1))["items"])
        except Exception as err:
            if not throttled(err):
                raise
            failures += 1
            last_throttled = True
            wait = retry_after_seconds(err) or min(interval * 2**failures, MAX_INTERVAL_SECONDS)
        else:
            failures = 0
            last_throttled = False
            fresh: list[tuple[Key, Mapping[str, Any]]] = []
            for item in rows:
                key = _key(item)
                if key is not None and key > cursor:
                    fresh.append((key, item))
            fresh.sort(key=lambda pair: pair[0])
            more = len(fresh) > WINDOW
            fresh = fresh[-WINDOW:]  # the newest WINDOW; the cursor moves past any older ones
            if fresh:
                return {
                    "cursor": cursor_text(fresh[-1][0]),
                    "items": [item for _, item in fresh],
                    "throttled": False,
                    "timed_out": False,
                    "truncated": more,
                }
        remaining = deadline - clock()
        if remaining <= 0 or wait >= remaining:
            if remaining > 0:
                await sleep(remaining)  # nothing more can happen before the deadline
            return {
                "cursor": cursor_text(cursor) if cursor is not None else since,
                "items": [],
                "throttled": last_throttled,
                "timed_out": True,
                "truncated": False,
            }
        await sleep(wait)


async def _first_read(
    call: Callable[[], Awaitable[Mapping[str, Any]]],
    *,
    interval: float,
    deadline: float,
    sleep: Callable[[float], Awaitable[None]],
    clock: Callable[[], float],
) -> Mapping[str, Any]:
    """The read that finds the chat or channel, waiting out Graph throttling like a poll does.

    A throttle that lasts past the deadline is raised, since there is nothing to watch yet.
    """
    failures = 0
    while True:
        try:
            return await call()
        except Exception as err:
            if not throttled(err):
                raise
            failures += 1
            wait = retry_after_seconds(err) or min(interval * 2**failures, MAX_INTERVAL_SECONDS)
            if clock() + wait >= deadline:
                raise
            await sleep(wait)


async def watch_channel(
    last: Callable[..., Awaitable[Mapping[str, Any]]],
    *,
    team: str,
    channel: str,
    since: str | None,
    timeout: float,
    interval: float,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Watch the top-level posts of a channel (``last`` is the provider's ``channel_last``).

    The team and channel are resolved once, then read by id on every poll. A new reply in an
    old thread is not a new post, so it is not reported.
    """
    _validate(timeout, interval, since)
    deadline = clock() + timeout
    first = await _first_read(
        lambda: last(team=team, channel=channel, n=1),
        interval=interval,
        deadline=deadline,
        sleep=sleep,
        clock=clock,
    )
    team_id, channel_id = str(first["team"]["id"]), str(first["channel"]["id"])

    async def fetch(n: int) -> Mapping[str, Any]:
        return await last(team=team_id, channel=channel_id, n=n)

    result = await watch(
        fetch,
        since=since,
        timeout=timeout,
        interval=interval,
        sleep=sleep,
        clock=clock,
        deadline=deadline,
    )
    return {**result, "channel": first["channel"], "team": first["team"]}


async def watch_chat(
    last: Callable[..., Awaitable[Mapping[str, Any]]],
    *,
    with_name: str | None,
    chat_id: str | None,
    since: str | None,
    timeout: float,
    interval: float,
    allow_partial: bool,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Watch one chat (``last`` is the provider's ``chat_last``).

    The chat is found once, then read by id on every poll. When ``--with`` matches no chat, the
    result has ``chat: null`` and nothing is watched.
    """
    _validate(timeout, interval, since)
    deadline = clock() + timeout
    first = await _first_read(
        lambda: last(with_name=with_name, chat_id=chat_id, n=1, allow_partial=allow_partial),
        interval=interval,
        deadline=deadline,
        sleep=sleep,
        clock=clock,
    )
    chat = first.get("chat")
    if chat is None:
        return {
            "chat": None,
            "cursor": since,
            "items": [],
            "partial": first.get("partial"),
            "query": first.get("query"),
            "skip_reasons": first.get("skip_reasons"),
            "skipped": first.get("skipped"),
            "throttled": False,
            "timed_out": False,
            "truncated": False,
        }

    async def fetch(n: int) -> Mapping[str, Any]:
        return await last(chat_id=str(chat["id"]), n=n)

    result = await watch(
        fetch,
        since=since,
        timeout=timeout,
        interval=interval,
        sleep=sleep,
        clock=clock,
        deadline=deadline,
    )
    return {**result, "chat": chat}


def _human(payload: Mapping[str, Any], where: str) -> list[str]:
    items = payload.get("items") or []
    if not items:
        why = " (Graph was throttling)" if payload.get("throttled") else ""
        lines = [f"Nothing new in {where} before the timeout{why}."]
    else:
        lines = [f"New in {where}:"]
        for item in items:
            who = sanitize_terminal(str(item.get("from_name") or "(unknown)"))
            text = sanitize_terminal(str(item.get("body_text") or ""))
            lines.append(f"  • {item.get('created')} {who}: {text}")
    if payload.get("truncated"):
        lines.append(
            f"  (more than {WINDOW} new; the newest {WINDOW} are shown; the cursor is past them)"
        )
    lines.append(f"  cursor: {payload.get('cursor')}")
    return lines


def format_channel_watch_human(payload: Mapping[str, Any]) -> list[str]:
    team = sanitize_terminal(str((payload.get("team") or {}).get("name") or ""))
    channel = sanitize_terminal(str((payload.get("channel") or {}).get("name") or ""))
    return _human(payload, f"{team} / {channel}")


def format_chat_watch_human(payload: Mapping[str, Any]) -> list[str]:
    chat = payload.get("chat")
    if chat is None:
        return [f"No chat matched {payload.get('query')!r}"]
    topic = sanitize_terminal(str(chat.get("topic") or "(no topic)"))
    return _human(payload, f"{topic!r} ({chat.get('id')})")
