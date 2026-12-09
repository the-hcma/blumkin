"""Unit tests for `calendar view --only leave` (issue #915)."""

from __future__ import annotations

from typing import Any

import pytest

from blumkin.skills.calendar_leave import days_covered, entry_kind, format_leave_lines, leave_view
from blumkin.skills.dispatch import _postprocess_items


def _item(**kw: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": "e",
        "subject": "x",
        "start": "2026-12-01T00:00:00",
        "end": "2026-12-02T00:00:00",
        "is_all_day": True,
        "is_organizer": True,
        "show_as": "free",
    }
    return {**base, **kw}


def _payload(*items: dict[str, Any], complete: bool = True) -> dict[str, Any]:
    return {"start": "2026-12-01", "end": "2026-12-08", "complete": complete, "items": list(items)}


def test_calendar_view_only_requires_leave() -> None:
    with pytest.raises(ValueError):
        _postprocess_items("calendar.view", _payload(), {"only": "nope"})


def test_days_covered_end_is_exclusive() -> None:
    item = _item(start="2026-12-01T00:00:00", end="2026-12-03T00:00:00")
    assert [d.isoformat() for d in days_covered(item)] == ["2026-12-01", "2026-12-02"]


def test_entry_kind() -> None:
    assert entry_kind(_item(show_as="oof", is_all_day=False)) == "out_of_office"
    assert entry_kind(_item()) == "all_day"
    assert entry_kind(_item(is_all_day=False)) is None


def test_format_lists_days_and_empty() -> None:
    out = leave_view(_payload(_item(subject="Vacation")), judge_ownership=True)
    assert any("2026-12-01" in line and "Vacation" in line for line in format_leave_lines(out))
    empty = leave_view(_payload(), judge_ownership=True)
    assert "no leave" in format_leave_lines(empty)[0]


def test_leave_view_clips_to_range() -> None:
    item = _item(start="2026-11-29T00:00:00", end="2026-12-03T00:00:00")
    out = leave_view(_payload(item), judge_ownership=True)
    assert [d["date"] for d in out["days"]] == ["2026-12-01", "2026-12-02"]


def test_leave_view_keeps_complete_flag() -> None:
    assert leave_view(_payload(complete=False), judge_ownership=True)["complete"] is False


def test_leave_view_multi_day_spans_days() -> None:
    item = _item(end="2026-12-04T00:00:00")
    out = leave_view(_payload(item), judge_ownership=True)
    assert len(out["days"]) == 3


def test_leave_view_oof_timed_entry_counts() -> None:
    item = _item(
        is_all_day=False, show_as="oof", start="2026-12-02T09:00:00", end="2026-12-02T17:00:00"
    )
    out = leave_view(_payload(item), judge_ownership=True)
    assert out["items"][0]["kind"] == "out_of_office"


def test_leave_view_skips_others_unless_calendar_named() -> None:
    theirs = _item(is_organizer=False)
    assert leave_view(_payload(theirs), judge_ownership=True)["items"] == []
    assert len(leave_view(_payload(theirs), judge_ownership=False)["items"]) == 1


def test_days_covered_microsoft_all_day_west_of_utc() -> None:
    """Graph's midnight-UTC all-day entry arrives as 19:00 the evening before in New York."""
    item = _item(start="2026-12-14T19:00:00-05:00", end="2026-12-15T19:00:00-05:00")
    assert [d.isoformat() for d in days_covered(item)] == ["2026-12-15"]


def test_days_covered_microsoft_all_day_east_of_utc() -> None:
    item = _item(start="2026-12-15T02:00:00+02:00", end="2026-12-16T02:00:00+02:00")
    assert [d.isoformat() for d in days_covered(item)] == ["2026-12-15"]


def test_days_covered_google_all_day_is_local_midnight() -> None:
    item = _item(start="2026-12-15T00:00:00+02:00", end="2026-12-16T00:00:00+02:00")
    assert [d.isoformat() for d in days_covered(item)] == ["2026-12-15"]


def test_leave_view_first_day_west_of_utc_is_kept() -> None:
    item = _item(start="2026-11-30T19:00:00-05:00", end="2026-12-01T19:00:00-05:00")
    out = leave_view(_payload(item), judge_ownership=True)
    assert [d["date"] for d in out["days"]] == ["2026-12-01"]


@pytest.mark.parametrize(
    ("event", "expected"),
    [
        ({"eventType": "outOfOffice"}, "oof"),
        ({"transparency": "transparent"}, "free"),
        ({}, "busy"),
    ],
)
def test_google_show_as(event: dict[str, Any], expected: str) -> None:
    from zoneinfo import ZoneInfo

    from blumkin.providers.google.calendar import _event_to_dict

    ev = {"id": "g", "start": {"dateTime": "2026-12-02T09:00:00-05:00"}, "end": {}, **event}
    assert _event_to_dict(ev, ZoneInfo("UTC"))["show_as"] == expected


@pytest.mark.parametrize("event_type", ["workingLocation", "birthday"])
def test_google_non_leave_all_day_types_are_skipped(event_type: str) -> None:
    out = leave_view(_payload(_item(event_type=event_type)), judge_ownership=True)
    assert out["items"] == []


def test_oof_ending_at_midnight_does_not_cover_the_next_day() -> None:
    item = _item(
        is_all_day=False, show_as="oof", start="2026-12-02T09:00:00", end="2026-12-03T00:00:00"
    )
    assert [d.isoformat() for d in days_covered(item)] == ["2026-12-02"]


def test_dispatch_judges_ownership_unless_calendar_is_named() -> None:
    theirs = _item(is_organizer=False)
    own = _postprocess_items("calendar.view", _payload(theirs), {"only": "leave"})
    assert own["items"] == []
    named = _postprocess_items(
        "calendar.view", _payload(theirs), {"only": "leave", "calendar": "Holidays"}
    )
    assert len(named["items"]) == 1
