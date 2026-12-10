"""Read an Oracle time card's header and totals from its page text (#913).

The card's status, period and daily hours are shown as plain text around the data grid, so
they are read from the page text a `read` gives; the grid rows come from `cell` reads. Nothing
here touches the page: this module only parses text that was already read, which is untrusted
page text, so every value is a short, checked token (a date, a number, one status line).
"""

from __future__ import annotations

import re
from dataclasses import dataclass

_DAY = re.compile(r"[A-Z][a-z]{2},[A-Z][a-z]{2} \d{1,2}")
_HOURS = re.compile(r"\d{1,3}(?:\.\d{1,3})?")
_PERIOD = re.compile(r"(\d{2}/\d{2}/\d{4}) to (\d{2}/\d{2}/\d{4})")
_PERSON_NUMBER = re.compile(r"[A-Za-z0-9-]{1,20}")
#: A status is one short line of words ("Saved", "Not Submitted"), never a sentence or a name.
_STATUS = re.compile(r"[A-Za-z][A-Za-z ]{0,29}")


class NotATimeCardError(ValueError):
    """The page text is not an Oracle time card (no `Time Card Period`)."""


@dataclass(frozen=True, slots=True)
class CardHeader:
    """What the page text says about the card around its grid."""

    days: tuple[tuple[str, float], ...]
    period_end: str
    period_start: str
    person_number: str | None
    status: str | None
    total_hours: float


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


def _after(lines: list[str], label: str) -> str | None:
    for index, line in enumerate(lines[:-1]):
        if line == label:
            return lines[index + 1]
    return None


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
