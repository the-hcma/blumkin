"""Read Oracle's Existing Time Cards list from a page's role snapshot (#1041).

The list is a table of the person's time cards, one row per pay period, with its status
(`Saved`, `Submitted`, `Approved`) and hours. Its cells name their column in their accessible
name (`Submitted, Status`, `40, Reported Hours`), so a row is read from the role snapshot a
`read --aria` gives, never from layout. Nothing here touches the page: this module only parses
text that was already read, which is untrusted page text, so every value is a short, checked token
(a date, a number, one status line) and anything else is refused, not passed on.

The list shows only the periods its `Time Period` filter chip covers (a default window around
today), so the filters are reported with the rows: a period that is not listed may be outside them.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime

#: Most rows one read returns: more is a list this reader was not made for.
MAX_LISTED_CARDS = 200


@dataclass(frozen=True, slots=True)
class ListedCard:
    """One row of the list: a period and where its card stands."""

    absence_hours: float | None
    period_end: str
    period_start: str
    reported_hours: float | None
    scheduled_hours: float | None
    status: str
    submitted_on: str | None
    total_hours: float | None


@dataclass(frozen=True, slots=True)
class CardList:
    """The rows the page shows and the filters that limit them."""

    cards: tuple[ListedCard, ...]
    filters: tuple[str, ...]


class NotACardListError(ValueError):
    """The snapshot is not Oracle's Existing Time Cards list, or a row of it is not readable."""


def parse_card_list(snapshot: str) -> CardList:
    """The periods an Existing Time Cards page lists, with the filters that limit them.

    A page without the `Existing Time Cards` heading raises `NotACardListError`, as does a row
    with no period or status, a date that is not a real date, hours that are not plain numbers,
    a status that is not a short plain line, more than `MAX_LISTED_CARDS` rows, and a page whose
    table is not drawn yet (the heading shows first; that is not an empty list).
    """
    lines = [_unquoted(line) for line in snapshot.splitlines()]
    if not any(_HEADING.match(line) for line in lines):
        raise NotACardListError(
            "Expected a page with the heading 'Existing Time Cards', got a different page"
        )
    if not any(_TABLE.match(line) for line in lines):
        # The heading is drawn before the table is: a list with no table yet is not an empty
        # list, and reading it as one would say that no period has a card.
        raise NotACardListError(
            "Expected the Existing Timecards table on the page, got none; wait for the list "
            "to finish loading and read it again"
        )
    filters = tuple(match.group(1) for line in lines if (match := _FILTER.search(line)))
    cards = tuple(_parse_row(block) for block in _rows(_table(lines)))
    if len(cards) > MAX_LISTED_CARDS:
        raise NotACardListError(
            f"Expected at most {MAX_LISTED_CARDS} time cards in the list, got {len(cards)}"
        )
    return CardList(cards=cards, filters=filters)


_CELL = re.compile(r'^(\s*)- cell(?: "(.*?)")?:?(?: .*)?$')
_DATE = re.compile(r"\d{2}/\d{2}/\d{4}")
_FILTER = re.compile(r'listitem "Applied Filter: (.{1,80}?) Press delete to remove"')
_HEADING = re.compile(r'^\s*- heading "Existing Time Cards"')
_HOURS = re.compile(r"\d{1,4}(?:\.\d{1,3})?")
_HOURS_COLUMNS = {
    "Absence Hours": "absence_hours",
    "Reported Hours": "reported_hours",
    "Scheduled Hours": "scheduled_hours",
    "Total Hours": "total_hours",
}
_ROW = re.compile(r"^(\s*)- row\b")
_STATUS = re.compile(r"[A-Za-z][A-Za-z ]{0,29}")
_QUOTED = re.compile(r"^( *)- '((?:[^']|'')*)'(.*)$")
_TABLE = re.compile(r'^\s*- application "Existing Timecards"')


def _table(lines: list[str]) -> list[str]:
    """The lines inside the Existing Timecards table, and only those.

    The snapshot covers the whole page, so a dialog or another table beside the list can hold
    rows of its own: they are not the person's time cards.
    """
    inside: list[str] = []
    indent = -1
    for line in lines:
        depth = len(line) - len(line.lstrip(" "))
        if indent >= 0 and line.strip() and depth <= indent:
            indent = -1  # the table's subtree ended
        if indent >= 0:
            inside.append(line)
        elif _TABLE.match(line):
            indent = depth
    return inside


def _unquoted(line: str) -> str:
    """A snapshot line with Playwright's single quotes taken off its node.

    A node whose name holds a colon or other YAML-special text comes quoted, with each quote
    inside doubled (`- 'cell "N/A: x, Total Hours"':`). Read as it stands, such a row or cell
    would be skipped, and a card the page lists would look absent.
    """
    match = _QUOTED.match(line)
    if match is None:
        return line
    return f"{match.group(1)}- {match.group(2).replace(chr(39) * 2, chr(39))}{match.group(3)}"


def _date(text: str, what: str) -> str:
    try:
        datetime.strptime(text, "%m/%d/%Y")
    except ValueError:
        raise NotACardListError(f"Expected a real date for the {what}, got {text[:20]!r}") from None
    if not _DATE.fullmatch(text):
        raise NotACardListError(f"Expected a MM/DD/YYYY date for the {what}, got {text[:20]!r}")
    return text


def _hours(text: str, column: str) -> float | None:
    if not text.strip():
        return None
    if not _HOURS.fullmatch(text.strip()):
        raise NotACardListError(f"Expected plain hours in {column}, got {text.strip()[:20]!r}")
    return float(text)


def _parse_row(block: list[str]) -> ListedCard:
    """One data row, from its cell lines and the control each cell holds."""
    start = end = submitted = status = None
    hours: dict[str, float | None] = {}
    cells = _cells(block)
    for name, children in cells:
        if name is None:
            continue
        if any(child.startswith('- link "') for child in children) and start is None:
            start = _date(name, "period start")
        elif any('textbox "Period End Date"' in child for child in children):
            end = _date(name, "period end")
        elif any('textbox "Submission Date"' in child for child in children):
            submitted = _date(name, "submission date") if name.strip() else None
        elif name.endswith(", Status"):
            status = name[: -len(", Status")].strip()
        else:
            for column, key in _HOURS_COLUMNS.items():
                if name.endswith(f", {column}"):
                    hours[key] = _hours(name[: -len(f", {column}")], column)
    if start is None or end is None:
        raise NotACardListError("Expected a period start and end in each row, got none")
    if not status or not _STATUS.fullmatch(status):
        raise NotACardListError(
            f"Expected a short plain status for the period {start}, got "
            f"{'none' if not status else 'one that is not a plain short line'}"
        )
    return ListedCard(
        absence_hours=hours.get("absence_hours"),
        period_end=end,
        period_start=start,
        reported_hours=hours.get("reported_hours"),
        scheduled_hours=hours.get("scheduled_hours"),
        status=status,
        submitted_on=submitted,
        total_hours=hours.get("total_hours"),
    )


def _cells(block: list[str]) -> list[tuple[str | None, list[str]]]:
    """The row's cells as (accessible name, the stripped lines of what each holds)."""
    cells: list[tuple[str | None, list[str]]] = []
    cell_indent = -1
    for line in block[1:]:
        match = _CELL.match(line)
        if match and (cell_indent < 0 or len(match.group(1)) == cell_indent):
            cell_indent = len(match.group(1))
            cells.append((match.group(2), []))
        elif cells and line.strip():
            cells[-1][1].append(line.strip())
    return cells


def _rows(lines: list[str]) -> list[list[str]]:
    """The data rows of the list, each as its own line and the lines nested under it."""
    rows: list[list[str]] = []
    current: list[str] | None = None
    indent = -1
    for line in lines:
        opened = _ROW.match(line)
        if opened:
            current, indent = [line], len(opened.group(1))
            rows.append(current)
        elif current is not None:
            depth = len(line) - len(line.lstrip())
            if line.strip() and depth <= indent:
                current = None
            elif line.strip():
                current.append(line)
    # A header row holds columnheader nodes whatever its column order or accessible name.
    return [r for r in rows if not any(x.strip().startswith("- columnheader") for x in r[1:])]


__all__ = [
    "MAX_LISTED_CARDS",
    "CardList",
    "ListedCard",
    "NotACardListError",
    "parse_card_list",
]
