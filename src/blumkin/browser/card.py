"""Read an Oracle time card's header and totals from its page text (#913).

The card's status, period and daily hours are shown as plain text around the data grid, so
they are read from the page text a `read` gives; the grid rows come from `cell` reads. Nothing
here touches the page: this module only parses text that was already read, which is untrusted
page text, so every value is a short, checked token (a date, a number, one status line).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta


@dataclass(frozen=True, slots=True)
class CardHeader:
    """What the page text says about the card around its grid."""

    days: tuple[tuple[str, float], ...]
    period_end: str
    period_start: str
    person_number: str | None
    status: str | None
    total_hours: float


class NotATimeCardError(ValueError):
    """The page text is not an Oracle time card (no `Time Card Period`)."""


def normalize_day_label(label: str) -> str:
    """A day-column label with its day number padded to two digits (`Mon,Dec 7` -> `Mon,Dec 07`).

    A card may draw `Dec 7` or `Dec 07`; labels are compared by value, so the padding of one
    page must not decide whether its period looks complete.
    """
    head, _, day = label.rpartition(" ")
    return f"{head} {day.zfill(2)}" if head and day.isdigit() else label


def parse_card_header(text: str) -> CardHeader:
    """Status, period, person number and daily hours from a time card's page text.

    The status is the line before the person's name, just ahead of the `Cancel` /
    `Save and Close` buttons; it is None when the card shows none. The total is the sum of the
    daily hours in the column headers (each day's header is `Mon,Dec 07`, its hours, then the
    word `Quantity`). A page with no `Time Card Period` raises `NotATimeCardError`.
    """
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    period = _after(lines, "Time Card Period")
    match = _PERIOD.fullmatch(period) if period else None
    if match is None:
        raise NotATimeCardError(
            "Expected an Oracle time card page (a `Time Card Period` with its dates), got none"
        )
    number = _after(lines, "Person Number")
    days: list[tuple[str, float]] = []
    for index, line in enumerate(lines[:-2]):
        if (
            _DAY.fullmatch(line)
            and _HOURS.fullmatch(lines[index + 1])
            and lines[index + 2] == "Quantity"
        ):
            days.append((line, float(lines[index + 1])))
    return CardHeader(
        days=tuple(days),
        period_end=match.group(2),
        period_start=match.group(1),
        person_number=number if number and _PERSON_NUMBER.fullmatch(number) else None,
        status=_status(lines),
        total_hours=round(sum(hours for _, hours in days), 3),
    )


def period_day_labels(header: CardHeader) -> list[str]:
    """The day-column labels (`Mon,Dec 07`) the card's own period dates call for, in order.

    The header and the grid are both read from what the page has drawn, so a card that drew
    only one week of two shows the same short list in both; the period's dates are the one
    independent statement of how many days the card has. A period that is not a real date
    range of at most 31 days raises `NotATimeCardError`.
    """
    try:
        first = _parse_date(header.period_start)
        last = _parse_date(header.period_end)
    except ValueError as error:
        raise NotATimeCardError(f"Expected real period dates, got {error}") from error
    count = (last - first).days + 1
    if not 1 <= count <= _MAX_PERIOD_DAYS:
        raise NotATimeCardError(f"Expected a period of 1 to {_MAX_PERIOD_DAYS} days, got {count}")
    return [
        f"{_WEEKDAYS[day.weekday()]},{_MONTHS[day.month - 1]} {day.day:02d}"
        for day in (first + timedelta(days=n) for n in range(count))
    ]


_DAY = re.compile(r"[A-Z][a-z]{2},[A-Z][a-z]{2} \d{1,2}")
_HOURS = re.compile(r"\d{1,3}(?:\.\d{1,3})?")
_MAX_PERIOD_DAYS = 31
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_PERIOD = re.compile(r"(\d{2}/\d{2}/\d{4}) to (\d{2}/\d{2}/\d{4})")
_PERSON_NUMBER = re.compile(r"[A-Za-z0-9-]{1,20}")
#: A status is one short line of words ("Saved", "Not Submitted"), never a sentence or a name.
_STATUS = re.compile(r"[A-Za-z][A-Za-z ]{0,29}")
_WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def _after(lines: list[str], label: str) -> str | None:
    for index, line in enumerate(lines[:-1]):
        if line == label:
            return lines[index + 1]
    return None


def _parse_date(text: str) -> date:
    month, day, year = (int(part) for part in text.split("/"))
    return date(year, month, day)


def _status(lines: list[str]) -> str | None:
    for index, line in enumerate(lines[:-1]):
        if line == "Cancel" and lines[index + 1] == "Save and Close":
            if index < 2:
                return None
            candidate = lines[index - 2]
            if candidate == "Time Card" or not _STATUS.fullmatch(candidate):
                return None
            return candidate
    return None
