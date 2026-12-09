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


def test_days_covered_uses_the_events_own_calendar_dates_west_of_utc() -> None:
    """Midnight UTC shows as 19:00 the evening before in New York; the date stays the 15th."""
    item = _item(
        start="2026-12-14T19:00:00-05:00",
        end="2026-12-15T19:00:00-05:00",
        all_day_dates={"start": "2026-12-15", "end": "2026-12-16"},
    )
    assert [d.isoformat() for d in days_covered(item)] == ["2026-12-15"]


def test_days_covered_event_zone_differs_from_display_zone() -> None:
    """Leave made at midnight in UTC+02:00 shows as 22:00 the evening before in UTC."""
    item = _item(
        start="2026-12-14T22:00:00+00:00",
        end="2026-12-15T22:00:00+00:00",
        all_day_dates={"start": "2026-12-15", "end": "2026-12-16"},
    )
    assert [d.isoformat() for d in days_covered(item)] == ["2026-12-15"]
    payload = {**_payload(item), "start": "2026-12-15", "end": "2026-12-16"}
    assert [d["date"] for d in leave_view(payload, judge_ownership=True)["days"]] == ["2026-12-15"]


def test_days_covered_google_all_day_is_local_midnight() -> None:
    item = _item(start="2026-12-15T00:00:00+02:00", end="2026-12-16T00:00:00+02:00")
    assert [d.isoformat() for d in days_covered(item)] == ["2026-12-15"]


def test_leave_view_first_day_west_of_utc_is_kept() -> None:
    item = _item(
        start="2026-11-30T19:00:00-05:00",
        end="2026-12-01T19:00:00-05:00",
        all_day_dates={"start": "2026-12-01", "end": "2026-12-02"},
    )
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


def test_format_leave_lines_strips_terminal_controls() -> None:
    out = leave_view(_payload(_item(subject="Trip\x1b]0;pwned\x07")), judge_ownership=True)
    text = "\n".join(format_leave_lines(out))
    assert "\x1b" not in text
    assert "\x07" not in text


@pytest.mark.parametrize(
    ("start", "end"),
    [
        ("2026-12-14T22:00:00.0000000", "2026-12-15T22:00:00.0000000"),
        ("2026-12-15T00:00:00.0000000", "2026-12-16T00:00:00.0000000"),
        ("2026-12-15T00:00:00.0000000Z", "2026-12-16T00:00:00.0000000Z"),
        ("2026-12-15T05:00:00.0000000", "2026-12-16T05:00:00.0000000"),
    ],
)
@pytest.mark.parametrize("zone", [None, "America/New_York", "Eastern Standard Time", "UTC"])
def test_graph_all_day_dates_from_utc_bounds(start: str, end: str, zone: str | None) -> None:
    """Whatever zone Graph names, midnight UTC and a few hours off it all date to the 15th."""
    from types import SimpleNamespace as NS

    from blumkin.skills.calendar import _graph_all_day_dates

    ev = NS(
        is_all_day=True,
        start=NS(date_time=start),
        end=NS(date_time=end),
        original_start_time_zone=zone,
        original_end_time_zone=zone,
    )
    assert _graph_all_day_dates(ev) == {"start": "2026-12-15", "end": "2026-12-16"}
    assert _graph_all_day_dates(NS(is_all_day=False)) is None


def test_google_all_day_dates() -> None:
    from zoneinfo import ZoneInfo

    from blumkin.providers.google.calendar import _event_to_dict

    ev = {"id": "g", "start": {"date": "2026-12-15"}, "end": {"date": "2026-12-16"}}
    assert _event_to_dict(ev, ZoneInfo("UTC"))["all_day_dates"] == {
        "start": "2026-12-15",
        "end": "2026-12-16",
    }


@pytest.mark.parametrize(
    ("start", "end", "zone", "first"),
    [
        (
            "2026-12-14T11:00:00.0000000",
            "2026-12-15T11:00:00.0000000",
            "New Zealand Standard Time",
            "15",
        ),
        ("2026-12-14T11:00:00.0000000", "2026-12-15T11:00:00.0000000", "Pacific/Auckland", "15"),
        ("2026-12-15T12:00:00.0000000", "2026-12-16T12:00:00.0000000", "Etc/GMT+12", "15"),
    ],
)
def test_graph_all_day_dates_far_from_utc_use_the_event_zone(
    start: str, end: str, zone: str, first: str
) -> None:
    from types import SimpleNamespace as NS

    from blumkin.skills.calendar import _graph_all_day_dates

    ev = NS(
        is_all_day=True,
        start=NS(date_time=start),
        end=NS(date_time=end),
        original_start_time_zone=zone,
        original_end_time_zone=zone,
    )
    assert _graph_all_day_dates(ev) == {"start": f"2026-12-{first}", "end": "2026-12-16"}


@pytest.mark.parametrize("judge_ownership", [True, False])
def test_cancelled_entries_are_not_leave(judge_ownership: bool) -> None:
    out = leave_view(_payload(_item(is_cancelled=True)), judge_ownership=judge_ownership)
    assert out["items"] == []
    assert out["days"] == []


def test_event_to_dict_carries_cancellation() -> None:
    from types import SimpleNamespace as NS
    from zoneinfo import ZoneInfo

    from blumkin.providers.google.calendar import _event_to_dict as google_dict
    from blumkin.skills.calendar import _event_to_dict as graph_dict

    assert google_dict({"id": "g", "status": "cancelled"}, ZoneInfo("UTC"))["is_cancelled"] is True
    ev = NS(
        id="m",
        start=None,
        end=None,
        organizer=None,
        location=None,
        response_status=None,
        online_meeting=None,
        is_all_day=False,
        is_cancelled=True,
        is_organizer=True,
        subject="s",
    )
    assert graph_dict(ev, ZoneInfo("UTC"))["is_cancelled"] is True


def test_calendar_get_selects_the_original_time_zones() -> None:
    import inspect

    from blumkin.skills import calendar as cal

    source = inspect.getsource(cal.calendar_get)
    assert "originalStartTimeZone" in source
    assert "originalEndTimeZone" in source
