"""`calendar view --only leave`: the user's own leave, out-of-office and all-day entries by day.

A filter over the ordinary `calendar view` payload (so it carries that listing's `complete`
flag unchanged), not a second query: it keeps the all-day and out-of-office entries, drops
other people's, and lists them per day.

An entry is the user's own when they organize it (`is_organizer`): an all-day entry a colleague
invited them to, or one on a shared calendar, belongs to someone else and could be mistaken for
leave. When a `--calendar` was named the user chose that calendar, so ownership is not judged
there (a holiday calendar's entries are organized by the calendar, not by the user).
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

from blumkin.output import sanitize_terminal

#: The kinds an entry is reported as: `out_of_office` (shown as out of office) or `all_day`.
KIND_ALL_DAY = "all_day"
KIND_OUT_OF_OFFICE = "out_of_office"


def days_covered(item: dict[str, Any]) -> list[date]:
    """The local days an entry covers; the end is exclusive, so an all-day entry ends a day early.

    A timed entry that ends exactly at midnight does not cover the day it ends on either.
    """
    # An all-day entry carries its own calendar dates (`all_day_dates`): its start and end,
    # converted to the display zone, can fall on the evening before.
    own = item.get("all_day_dates")
    if isinstance(own, dict) and _day_of(own.get("start")) is not None:
        start = _day_of(own.get("start"))
        end_text = own.get("end")
        end = _day_of(end_text)
    else:
        start = _day_of(item.get("start"))
        end_text = item.get("end")
        end = _day_of(end_text)
    if start is None:
        return []
    if end is None or end <= start:
        return [start]
    last = end
    if _is_midnight(end_text) or item.get("is_all_day"):
        last = end - timedelta(days=1)
    if last < start:
        return [start]
    return [start + timedelta(days=n) for n in range((last - start).days + 1)]


def entry_kind(item: dict[str, Any]) -> str | None:
    """`out_of_office`, `all_day`, or None for an entry that is neither."""
    if item.get("event_type") in _NOT_LEAVE_EVENT_TYPES:
        return None
    if item.get("show_as") == "oof":
        return KIND_OUT_OF_OFFICE
    if item.get("is_all_day"):
        return KIND_ALL_DAY
    return None


def format_leave_lines(payload: dict[str, Any]) -> list[str]:
    """Human lines for a leave view: one per day with its entries."""
    lines: list[str] = []
    for day in payload.get("days") or []:
        names = ", ".join(
            f"{sanitize_terminal(str(entry.get('subject') or '(no subject)'))} "
            f"[{entry.get('kind')}]"
            for entry in day.get("entries") or []
        )
        lines.append(f"  {day['date']}: {names}")
    if not lines:
        lines.append("  (no leave, out-of-office or all-day entries of your own)")
    return lines


def leave_view(payload: dict[str, Any], *, judge_ownership: bool) -> dict[str, Any]:
    """`payload` narrowed to leave entries, with a `days` list and each item's `kind`."""
    kept: list[dict[str, Any]] = []
    for item in payload.get("items") or []:
        kind = entry_kind(item)
        if kind is None or item.get("is_cancelled") is True:
            continue
        if judge_ownership and item.get("is_organizer") is not True:
            continue
        kept.append({**item, "kind": kind})
    first = _day_of(payload.get("start"))
    last = _day_of(payload.get("end"))
    days: dict[date, list[dict[str, Any]]] = {}
    for item in kept:
        for day in days_covered(item):
            if first is not None and day < first:
                continue
            if last is not None and day >= last:
                continue
            days.setdefault(day, []).append(
                {
                    "id": item.get("id"),
                    "kind": item["kind"],
                    "show_as": item.get("show_as"),
                    "subject": item.get("subject"),
                }
            )
    return {
        **payload,
        "days": [{"date": day.isoformat(), "entries": days[day]} for day in sorted(days)],
        "items": kept,
        "only": "leave",
    }


#: Google all-day entry types that are not time off (where you work, someone's birthday).
_NOT_LEAVE_EVENT_TYPES = frozenset({"birthday", "workingLocation"})


def _day_of(raw: Any) -> date | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return datetime.fromisoformat(raw).date()
    except ValueError:
        try:
            return date.fromisoformat(raw[:10])
        except ValueError:
            return None


def _is_midnight(raw: Any) -> bool:
    if not isinstance(raw, str):
        return False
    try:
        moment = datetime.fromisoformat(raw)
    except ValueError:
        return False
    return (moment.hour, moment.minute, moment.second) == (0, 0, 0)
