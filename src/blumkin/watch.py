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
from collections.abc import Awaitable, Callable, Mapping, Sequence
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


def throttle_of(err: BaseException) -> BaseException | None:
    """The retryable Graph throttle in ``err`` (or the error it was raised from), if any.

    Its own headers are the ones to read ``Retry-After`` from, not those of a wrapper.
    """
    seen: set[int] = set()
    current: BaseException | None = err
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if getattr(current, "response_status_code", None) in _THROTTLE_STATUSES:
            return current
        current = current.__cause__ or current.__context__
    return None


def throttled(err: BaseException) -> bool:
    """True when ``err`` is, or was raised from, a retryable Graph throttle."""
    return throttle_of(err) is not None


def _backoff(err: BaseException, failures: int, interval: float) -> float:
    """Seconds to wait after a throttle: its ``Retry-After``, else a doubling back-off."""
    found = throttle_of(err)
    asked = retry_after_seconds(found) if found is not None else None
    return asked if asked is not None else min(interval * 2**failures, MAX_INTERVAL_SECONDS)


class _DeadlineError(Exception):
    """The timeout passed while a read was still waiting for its answer."""


async def _bounded(
    call: Awaitable[Mapping[str, Any]], *, deadline: float, clock: Callable[[], float]
) -> Mapping[str, Any]:
    """Await one read for no longer than the time left; ``_DeadlineError`` when that runs out.

    A timeout the read raised itself (a network timeout) is not the deadline and passes through.
    """
    remaining = deadline - clock()
    if remaining <= 0:
        close = getattr(call, "close", None)
        if callable(close):
            close()  # the read never started
        raise _DeadlineError
    try:
        answer = await asyncio.wait_for(call, remaining)
        if clock() > deadline:
            raise _DeadlineError  # an answer that came after the deadline is not used
        return answer
    except TimeoutError:
        if clock() >= deadline - 0.001 or deadline - clock() <= 0:
            raise _DeadlineError from None
        raise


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
    baseline: Sequence[Mapping[str, Any]] | None = None,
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
    if cursor is None and baseline is not None:
        # The read that found the chat or channel is the starting point: a message that arrived
        # after it is new, and a second starting read could swallow it.
        cursor = _newest(baseline)
    failures = 0
    last_throttled = False
    while True:
        wait = interval
        try:
            if cursor is None:  # the starting read: only what arrives after it counts
                first = await _bounded(fetch(1), deadline=deadline, clock=clock)
                cursor = _newest(first["items"])
                failures = 0
                last_throttled = False
                continue
            answer = await _bounded(fetch(WINDOW + 1), deadline=deadline, clock=clock)
            rows = list(answer["items"])
            beyond = bool(answer.get("more"))  # the read stopped before the end of the list
        except _DeadlineError:
            return _timed_out(cursor, since, last_throttled)
        except Exception as err:
            if not throttled(err):
                raise
            failures += 1
            last_throttled = True
            wait = _backoff(err, failures, interval)
        else:
            failures = 0
            last_throttled = False
            fresh: list[tuple[Key, Mapping[str, Any]]] = []
            for item in rows:
                key = _key(item)
                if key is not None and key > cursor:
                    fresh.append((key, item))
            fresh.sort(key=lambda pair: pair[0])
            # Truncated: more new messages than a result carries, or every message read was new
            # while the read stopped early (older new ones may lie beyond it).
            more = len(fresh) > WINDOW or (beyond and len(fresh) == len(rows))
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
            return _timed_out(cursor, since, last_throttled)
        await sleep(wait)


def _newest(items: Sequence[Mapping[str, Any]]) -> Key:
    keys = [key for item in items if (key := _key(item)) is not None]
    return max(keys) if keys else (datetime.min.replace(tzinfo=UTC), "")


def _timed_out(cursor: Key | None, since: str | None, was_throttled: bool) -> dict[str, Any]:
    return {
        "cursor": cursor_text(cursor) if cursor is not None else since,
        "items": [],
        "throttled": was_throttled,
        "timed_out": True,
        "truncated": False,
    }


async def _first_read(
    call: Callable[[], Awaitable[Mapping[str, Any]]],
    *,
    interval: float,
    deadline: float,
    sleep: Callable[[float], Awaitable[None]],
    clock: Callable[[], float],
) -> tuple[Mapping[str, Any] | None, bool]:
    """The read that finds the chat or channel, waiting out Graph throttling like a poll does.

    Returns ``(answer, throttled)``. The answer is None when the timeout passed first, whether
    the read was still unanswered at the deadline or Graph was throttling past it: that is a
    timeout like any other, so the caller reports it as one.
    """
    failures = 0
    was_throttled = False
    while True:
        try:
            return await _bounded(call(), deadline=deadline, clock=clock), False
        except _DeadlineError:
            return None, was_throttled
        except Exception as err:
            if not throttled(err):
                raise
            was_throttled = True
            failures += 1
            wait = _backoff(err, failures, interval)
            remaining = deadline - clock()
            if wait >= remaining:
                if remaining > 0:
                    await sleep(remaining)  # a timeout waits the whole time, like a poll
                return None, True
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

    The team and channel are resolved once, then read by id (one page, no lookup) on every poll.
    A new reply in an old thread is not a new post, so it is not reported. Graph lists posts by
    last activity, so a new post pushed off the first page by activity in about 50 other threads
    between two polls is missed; a page that is all new while more exist is flagged ``truncated``.
    """
    _validate(timeout, interval, since)
    deadline = clock() + timeout
    first, was_throttled = await _first_read(
        lambda: last(team=team, channel=channel, n=1),
        interval=interval,
        deadline=deadline,
        sleep=sleep,
        clock=clock,
    )
    if first is None:
        return {**_timed_out(None, since, was_throttled), "channel": None, "team": None}
    team_id, channel_id = str(first["team"]["id"]), str(first["channel"]["id"])

    async def fetch(n: int) -> Mapping[str, Any]:
        # By id, with the lookup done and one page scanned: new posts are at the top of the
        # list (Graph orders by activity), and a poll every few seconds must stay cheap.
        page = await last(
            team=team_id,
            channel=channel_id,
            n=n,
            resolved=(first["team"], first["channel"]),
            max_pages=1,
        )
        return {"items": page["items"], "more": page.get("complete") is False}

    result = await watch(
        fetch,
        since=since,
        timeout=timeout,
        interval=interval,
        sleep=sleep,
        clock=clock,
        deadline=deadline,
        baseline=first["items"],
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
    first, was_throttled = await _first_read(
        lambda: last(with_name=with_name, chat_id=chat_id, n=1, allow_partial=allow_partial),
        interval=interval,
        deadline=deadline,
        sleep=sleep,
        clock=clock,
    )
    if first is None:
        return {
            **_timed_out(None, since, was_throttled),
            "chat": None,
            "query": with_name or chat_id,
        }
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
        baseline=first["items"],
    )
    return {
        **result,
        "chat": chat,
        # How far the search for the chat got, as `chat last` reports it: with --allow-partial,
        # another chat that could match may not have been checked.
        "partial": first.get("partial"),
        "query": first.get("query"),
        "skip_reasons": first.get("skip_reasons"),
        "skipped": first.get("skipped"),
    }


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
    if payload.get("team") is None and payload.get("timed_out"):
        why = " (Graph was throttling)" if payload.get("throttled") else ""
        return [f"Timed out before the channel could be read{why}."]
    team = sanitize_terminal(str((payload.get("team") or {}).get("name") or ""))
    channel = sanitize_terminal(str((payload.get("channel") or {}).get("name") or ""))
    return _human(payload, f"{team} / {channel}")


def format_chat_watch_human(payload: Mapping[str, Any]) -> list[str]:
    chat = payload.get("chat")
    if chat is None and payload.get("timed_out"):
        why = " (Graph was throttling)" if payload.get("throttled") else ""
        return [f"Timed out before the chat {payload.get('query')!r} could be read{why}."]
    if chat is None:
        return [f"No chat matched {payload.get('query')!r}"]
    topic = sanitize_terminal(str(chat.get("topic") or "(no topic)"))
    return _human(payload, f"{topic!r} ({chat.get('id')})")
