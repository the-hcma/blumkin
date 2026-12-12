"""Calendar skills."""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from msgraph.generated.models.date_time_time_zone import DateTimeTimeZone
from msgraph.generated.models.o_data_errors.o_data_error import ODataError
from msgraph.generated.models.recurrence_pattern_type import RecurrencePatternType
from msgraph.generated.models.recurrence_range_type import RecurrenceRangeType
from msgraph.generated.users.item.calendar.calendar_view.calendar_view_request_builder import (
    CalendarViewRequestBuilder,
)
from msgraph.generated.users.item.calendar.get_schedule.get_schedule_post_request_body import (
    GetSchedulePostRequestBody,
)
from msgraph.generated.users.item.events.item.event_item_request_builder import (
    EventItemRequestBuilder,
)
from msgraph.generated.users.item.user_item_request_builder import UserItemRequestBuilder

from blumkin.auth import AuthRequiredError
from blumkin.config import BlumkinConfig, load_config
from blumkin.graph import create_graph_client, is_id_lookup_failure, request_config
from blumkin.output import sanitize_terminal
from blumkin.skills.calendar_leave import format_leave_lines
from blumkin.skills.freebusy_suggest import collect_busy_intervals, raise_if_schedule_errors


class CalendarAmbiguousError(Exception):
    """More than one calendar matched the given name."""


class CalendarEventCancelledError(Exception):
    """The organizer cancelled the meeting, so there is nothing left to respond to (#757)."""


class CalendarEventNotCancelledError(Exception):
    """`calendar remove-cancelled` was asked to remove a meeting that is still on (#757)."""


class CalendarEventNotFoundError(Exception):
    """No event matched the given id."""


# Runaway guard on the calendar-list walk. Real accounts have a handful; this only
# trips on a pathological mailbox or a paging bug, and we raise rather than return
# a truncated list that name resolution would treat as authoritative.
_MAX_CALENDARS = 2000
#: Events asked for per page of a calendar view, and most pages followed (so 5000 events).
_VIEW_MAX_PAGES = 50
_VIEW_PAGE_SIZE = 100


class CalendarListTooLargeError(Exception):
    """More calendars than ``_MAX_CALENDARS`` with pages pending; the walk is not authoritative."""

    def __init__(self, provider: str = "calendar") -> None:
        super().__init__(
            f"stopped after {_MAX_CALENDARS} {provider} calendars with more pages "
            "pending; refusing to act on a truncated calendar list"
        )


class CalendarNotFoundError(Exception):
    """No calendar matched the given name or id."""


# Graph rejects getSchedule requests with more than 20 schedules.
_GET_SCHEDULE_MAX_ADDRESSES = 20


async def calendar_freebusy(
    *,
    with_emails: list[str],
    start: datetime,
    end: datetime,
    config: BlumkinConfig | None = None,
) -> dict[str, Any]:
    if not with_emails:
        raise ValueError("at least one --with email is required")
    if end <= start:
        raise ValueError("--end must be after --start")
    cfg = config or load_config()
    tz_name = start.tzinfo.key if isinstance(start.tzinfo, ZoneInfo) else str(start.tzinfo)
    client = create_graph_client(cfg)
    schedules: list[Any] = []
    for offset in range(0, len(with_emails), _GET_SCHEDULE_MAX_ADDRESSES):
        body = GetSchedulePostRequestBody(
            schedules=list(with_emails[offset : offset + _GET_SCHEDULE_MAX_ADDRESSES]),
            start_time=_to_graph_dtz(start),
            end_time=_to_graph_dtz(end),
            availability_view_interval=30,
        )
        response = await client.me.calendar.get_schedule.post(body)
        schedules.extend([] if response is None else (response.value or []))
    items = [
        _schedule_to_dict(entry, ZoneInfo(tz_name) if tz_name else ZoneInfo("UTC"))
        for entry in schedules
    ]
    return {
        "end": end.isoformat(),
        "items": items,
        "start": start.isoformat(),
        "timezone": tz_name,
    }


async def calendar_list(*, config: BlumkinConfig | None = None) -> dict[str, Any]:
    """List the calendars this account can see (id, name, default, editability, owner)."""
    cfg = config or load_config()
    client = create_graph_client(cfg)
    calendars = [_calendar_to_dict(cal) for cal in await _all_graph_calendars(client)]
    return {"calendars": calendars, "count": len(calendars)}


async def calendar_get(
    *,
    event_id: str,
    body_type: str = "text",
    calendar: str | None = None,
    tz_name: str | None = None,
    config: BlumkinConfig | None = None,
) -> dict[str, Any]:
    """Read one event in full - body, per-attendee responses, recurrence, join URL."""
    eid = event_id.strip()
    if not eid:
        raise ValueError("--event-id is required")
    wanted = _parse_event_body_type(body_type)
    cfg = config or load_config()
    tz = ZoneInfo(tz_name or cfg.default_tz)
    client = create_graph_client(cfg)
    events = await _graph_events_builder(client, calendar)
    query = EventItemRequestBuilder.EventItemRequestBuilderGetQueryParameters(
        select=[
            "attendees",
            "body",
            "end",
            "id",
            "isAllDay",
            "isCancelled",
            "isOrganizer",
            "location",
            "onlineMeeting",
            "organizer",
            "originalEndTimeZone",
            "originalStartTimeZone",
            "recurrence",
            "responseStatus",
            "seriesMasterId",
            "showAs",
            "start",
            "subject",
            "type",
            "webLink",
        ],
    )
    headers = {"Prefer": f'outlook.body-content-type="{wanted}"'}
    try:
        event = await events.by_event_id(eid).get(request_config(query, headers=headers))
    except ODataError as exc:
        if not is_id_lookup_failure(exc):
            raise
        raise CalendarEventNotFoundError(f"event not found: {eid}") from exc
    if event is None or not event.id:
        raise CalendarEventNotFoundError(f"event not found: {eid}")
    return {"event": _event_detail_to_dict(event, tz, wanted)}


async def _organizer_mailbox(cfg: BlumkinConfig, *, fallback: str) -> str:
    """Primary SMTP address Graph getSchedule needs; the sign-in UPN can differ from it."""
    client = create_graph_client(cfg)
    query = UserItemRequestBuilder.UserItemRequestBuilderGetQueryParameters(
        select=["mail", "userPrincipalName"]
    )
    try:
        me = await client.me.get(request_config(query))
    except ODataError:
        me = None
    resolved = getattr(me, "mail", None) or getattr(me, "user_principal_name", None) or ""
    address = resolved.strip() or fallback.strip()
    if not address:
        raise AuthRequiredError(
            "could not determine the signed-in account address; run `blumkin auth login`"
        )
    return address


async def calendar_organizer(*, config: BlumkinConfig | None = None) -> str:
    """The signed-in account's primary mailbox, for checks that must be about "you" (issue #725).

    No fallback: a failed lookup raises, so the caller can say it and not mistake the profile's
    `email` label for the signed-in account.
    """
    return await _organizer_mailbox(config or load_config(), fallback="")


async def calendar_suggest(
    *,
    with_emails: list[str],
    start: datetime,
    end: datetime,
    duration: timedelta,
    window: str | None = None,
    treat_tentative: str = "busy",
    step: timedelta | None = None,
    limit: int = 10,
    organizer_email: str,
    config: BlumkinConfig | None = None,
) -> dict[str, Any]:
    """Return mutual free starts for ``duration`` over ``[start, end)``.

    Covers everyone in ``--with`` plus the organizer (``organizer_email``, the signed-in
    account), de-duplicated case-insensitively. Builds on ``calendar freebusy`` (union of
    busy). Does not create an event.
    """
    if duration <= timedelta(0):
        raise ValueError("--duration must be positive")
    if limit < 1:
        raise ValueError("--limit must be >= 1")
    tentative = treat_tentative.strip().lower()
    if tentative not in {"busy", "free"}:
        raise ValueError("--treat-tentative must be 'busy' or 'free'")
    window_bounds = _parse_day_window(window) if window is not None else None
    step_delta = step if step is not None else min(timedelta(minutes=15), duration)
    if step_delta <= timedelta(0):
        raise ValueError("--step must be positive")
    cfg = config or load_config()
    organizer = await _organizer_mailbox(cfg, fallback=organizer_email)
    queried = list(with_emails)
    if organizer.casefold() not in {email.casefold() for email in queried}:
        queried.append(organizer)
    freebusy = await calendar_freebusy(with_emails=queried, start=start, end=end, config=cfg)
    raise_if_schedule_errors(freebusy["items"], requested=queried)
    busy = collect_busy_intervals(freebusy["items"], treat_tentative_busy=(tentative == "busy"))
    slots = find_mutual_free_slots(
        busy=busy,
        range_start=start,
        range_end=end,
        duration=duration,
        window=window_bounds,
        step=step_delta,
        limit=limit,
    )
    return {
        "duration_minutes": int(duration.total_seconds() // 60),
        "end": end.isoformat(),
        "includes_organizer": True,
        "limit": limit,
        "slots": slots,
        "start": start.isoformat(),
        "step_minutes": int(step_delta.total_seconds() // 60),
        "timezone": freebusy["timezone"],
        "treat_tentative": tentative,
        "window": window,
        "with": list(with_emails),
    }


async def calendar_today(
    *,
    day: date | None = None,
    calendar: str | None = None,
    tz_name: str | None = None,
    config: BlumkinConfig | None = None,
) -> dict[str, Any]:
    cfg = config or load_config()
    tz = ZoneInfo(tz_name or cfg.default_tz)
    target = day or datetime.now(tz).date()
    start = datetime(target.year, target.month, target.day, tzinfo=tz)
    end = start + timedelta(days=1)
    payload = await calendar_view(start=start, end=end, calendar=calendar, config=cfg)
    return {
        "complete": payload["complete"],
        "date": target.isoformat(),
        "items": payload["items"],
        "timezone": payload["timezone"],
    }


async def calendar_view(
    *,
    start: datetime,
    end: datetime,
    calendar: str | None = None,
    config: BlumkinConfig | None = None,
) -> dict[str, Any]:
    if end <= start:
        raise ValueError("end must be after start")
    cfg = config or load_config()
    display_tz = start.tzinfo if isinstance(start.tzinfo, ZoneInfo) else ZoneInfo("UTC")
    client = create_graph_client(cfg)
    view_builder = await _graph_calendar_view_builder(client, calendar)
    query = CalendarViewRequestBuilder.CalendarViewRequestBuilderGetQueryParameters(
        start_date_time=start.isoformat(),
        end_date_time=end.isoformat(),
        orderby=["start/dateTime"],
        select=[
            "id",
            "subject",
            "start",
            "end",
            "location",
            "isAllDay",
            "isCancelled",
            "organizer",
            "isOrganizer",
            "responseStatus",
            "seriesMasterId",
            "showAs",
            "onlineMeeting",
            "originalStartTimeZone",
            "originalEndTimeZone",
        ],
        top=_VIEW_PAGE_SIZE,
    )
    view = await view_builder.get(request_config(query))
    items: list[Any] = []
    complete = True
    pages = 0
    while view is not None:
        items.extend(view.value or [])
        pages += 1
        link = getattr(view, "odata_next_link", None)
        if not link:
            break
        if pages >= _VIEW_MAX_PAGES:
            complete = False  # more events exist than the cap allows: say so, never hide it
            break
        view = await view_builder.with_url(str(link)).get()
    events = [_event_to_dict(ev, display_tz) for ev in items]
    return {
        "complete": complete,
        "end": end.isoformat(),
        "items": events,
        "start": start.isoformat(),
        "timezone": str(display_tz),
    }


def find_mutual_free_slots(
    *,
    busy: list[tuple[datetime, datetime]],
    range_start: datetime,
    range_end: datetime,
    duration: timedelta,
    window: tuple[time, time] | None,
    step: timedelta,
    limit: int,
) -> list[dict[str, str]]:
    """Scan ``[range_start, range_end)`` for ``duration`` gaps outside merged ``busy``.

    Duration and step advance in absolute time (UTC) so a fall-back fold does not
    stretch a 30m meeting across 90m of real time. Ambiguous local starts that would
    duplicate a wall-clock hour, or produce a local end before local start, are skipped.
    """
    if range_end <= range_start or duration <= timedelta(0) or limit < 1:
        return []
    merged = _merge_intervals(busy)
    slots: list[dict[str, str]] = []
    seen_walls: set[tuple[date, int, int, int]] = set()
    cursor = range_start
    while _add_absolute(cursor, duration) <= range_end and len(slots) < limit:
        meeting_end = _add_absolute(cursor, duration)
        if window is not None and not _fits_day_window(cursor, meeting_end, window):
            cursor = _advance_past_window(cursor, window, step, range_end)
            continue
        wall = _wall_clock_key(cursor)
        if wall in seen_walls or _wall_end_before_start(cursor, meeting_end):
            cursor = _add_absolute(cursor, step)
            continue
        if not _overlaps_any(cursor, meeting_end, merged):
            slots.append({"end": meeting_end.isoformat(), "start": cursor.isoformat()})
            seen_walls.add(wall)
        cursor = _add_absolute(cursor, step)
    return slots


def format_calendar_get_human(payload: dict[str, Any]) -> list[str]:
    ev = payload.get("event") or {}
    subject = sanitize_terminal(str(ev.get("subject") or "(no subject)"))
    when = "all day" if ev.get("is_all_day") else f"{ev.get('start')} → {ev.get('end')}"
    lines = [f"{subject}  ({when}, {ev.get('timezone')})"]
    if ev.get("is_cancelled"):
        lines.append("  [cancelled]")
    if ev.get("location"):
        lines.append(f"  location: {sanitize_terminal(str(ev['location']))}")
    org = ev.get("organizer") or {}
    if org.get("email"):
        who = _clean(org.get("name") or org["email"])
        lines.append(f"  organizer: {who} <{_clean(org['email'])}>")
    if ev.get("response"):
        lines.append(f"  your response: {_clean(ev['response'])}")
    recurrence = ev.get("recurrence")
    if recurrence:
        lines.append(f"  repeats: {format_recurrence(recurrence)}")
    for att in ev.get("attendees") or []:
        # An external organizer controls these display names / addresses.
        who = _clean(att.get("name") or att.get("email") or "(unknown)")
        response = _clean(att.get("response") or "no response")
        lines.append(f"  • {who} — {response} ({_clean(att.get('type'))})")
    if ev.get("online_join_url"):
        lines.append(f"  join: {sanitize_terminal(str(ev['online_join_url']))}")
    if ev.get("body"):
        lines.append("  ---")
        lines.extend(f"  {line}" for line in sanitize_terminal(str(ev["body"])).splitlines())
    lines.append(f"  id={ev.get('id')}")
    return lines


def format_calendar_list_human(payload: dict[str, Any]) -> list[str]:
    calendars = payload.get("calendars") or []
    lines = [f"{payload.get('count', len(calendars))} calendar(s):"]
    for cal in calendars:
        marks = []
        if cal.get("is_default"):
            marks.append("default")
        if not cal.get("can_edit"):
            marks.append("read-only")
        suffix = f"  [{', '.join(marks)}]" if marks else ""
        name = sanitize_terminal(str(cal.get("name") or "(unnamed)"))
        lines.append(f"  • {name}{suffix}")
        lines.append(f"    id={cal.get('id')}")
    return lines


def format_freebusy_human(payload: dict[str, Any]) -> list[str]:
    lines = [f"Free/busy ({payload['start']} → {payload['end']}, {payload['timezone']})"]
    if not payload["items"]:
        lines.append("  (none)")
        return lines
    for item in payload["items"]:
        avail = item.get("availability_view") or ""
        lines.append(f"  • {_freebusy_schedule_label(item)}: view={avail!r}")
        for slot in item.get("busy") or []:
            lines.append(f"      busy {slot['start']} → {slot['end']} ({slot.get('status')})")
    return lines


def format_recurrence(recurrence: dict[str, Any]) -> str:
    """One-line human summary of a ``recurrence_payload`` dict."""
    freq = str(recurrence.get("freq") or "?")
    if freq == "other":
        # A rule the normalized schema cannot express; show it verbatim rather
        # than asserting a bound (a bounded "other" series has its COUNT/UNTIL
        # only in `raw`).
        return f"custom ({recurrence.get('raw') or 'unrecognized rule'})"
    interval = int(recurrence.get("interval") or 1)
    unit = {"daily": "day", "monthly": "month", "weekly": "week"}.get(freq, freq)
    text = freq if interval == 1 else f"every {interval} {unit}s"
    days = recurrence.get("days")
    if days:
        text += " on " + ", ".join(days)
    if recurrence.get("count") is not None:
        text += f", {recurrence['count']} times"
    elif recurrence.get("until"):
        text += f" until {recurrence['until']}"
    else:
        text += ", no end"
    return text


def format_slot_check_human(payload: dict[str, Any]) -> list[str]:
    """Human output; guest addresses and server error text are untrusted, so they are sanitized."""
    slot = payload["slot"]
    verdict = "OK to propose" if payload["ok"] else "NOT clear to propose"
    lines = [f"{slot['start']} → {slot['end']} ({slot['timezone']}): {verdict}"]
    for finding in payload["findings"]:
        who = "" if finding["who"] == "you" else f"{sanitize_terminal(str(finding['who']))}: "
        lines.append(f"  {finding['check']}: {who}{sanitize_terminal(str(finding['message']))}")
    for warning in payload["warnings"]:
        lines.append(f"  warning: {sanitize_terminal(str(warning))}")
    lines.append(f"  checks run: {', '.join(payload['checked'])}")
    return lines


def format_suggest_human(payload: dict[str, Any]) -> list[str]:
    duration = payload.get("duration_minutes")
    window = payload.get("window") or "all day"
    lines = [
        f"Suggest {duration}m slots ({payload['start']} → {payload['end']}, "
        f"{payload['timezone']}, window={window}): {len(payload.get('slots') or [])}"
    ]
    people = payload.get("with") or []
    if people:
        lines.append(f"  with: {', '.join(str(p) for p in people)}")
    slots = payload.get("slots") or []
    if not slots:
        lines.append("  (none)")
        return lines
    for slot in slots:
        lines.append(f"  • {slot.get('start')} → {slot.get('end')}")
    return lines


def format_today_human(payload: dict[str, Any]) -> list[str]:
    date_label = payload.get("date") or payload.get("start", "")[:10]
    lines = [f"Calendar ({date_label}, {payload['timezone']}): {len(payload['items'])} event(s)"]
    if payload.get("complete") is False:
        lines.append("  warning: more events exist than were read; this list is incomplete")
    if not payload["items"]:
        lines.append("  (none)")
        return lines
    for item in payload["items"]:
        when = "all day" if item.get("is_all_day") else f"{item['start']} → {item['end']}"
        subject = item.get("subject") or "(no subject)"
        loc = item.get("location") or ""
        suffix = f" @ {loc}" if loc else ""
        lines.append(f"  • {when} — {subject}{suffix}")
    return lines


def format_view_human(payload: dict[str, Any]) -> list[str]:
    lines = [
        f"Calendar view ({payload['start']} → {payload['end']}, {payload['timezone']}): "
        f"{len(payload['items'])} event(s)"
    ]
    if payload.get("complete") is False:
        lines.append(
            "  warning: more events exist than were read; this list is incomplete, so narrow "
            "the range"
        )
    if payload.get("only") == "leave":  # sanitized there: subjects can come from other owners
        lines.extend(format_leave_lines(payload))
        return lines
    if not payload["items"]:
        lines.append("  (none)")
        return lines
    for item in payload["items"]:
        # --fields can narrow an item down to a subset that omits start/end (or
        # is_all_day itself), so read every key with .get() like the rest of the
        # human formatters do - a direct item["start"] would KeyError instead of
        # just printing a shorter line.
        if item.get("is_all_day"):
            when = "all day"
        else:
            when = f"{item.get('start', '?')} → {item.get('end', '?')}"
        subject = item.get("subject") or "(no subject)"
        loc = item.get("location") or ""
        suffix = f" @ {loc}" if loc else ""
        lines.append(f"  • {when} — {subject}{suffix}")
    return lines


def parse_local_datetime(raw: str, tz: ZoneInfo) -> datetime:
    """Parse ``YYYY-MM-DD`` or ``YYYY-MM-DDTHH:MM[:SS]`` in ``tz`` (no Z → local)."""
    text = raw.strip()
    # A space between the date and the time reads naturally (`2026-12-10 10:00`).
    spaced = re.fullmatch(r"(\d{4}-\d{2}-\d{2})\s+(\d{1,2}:\d{2}(?::\d{2})?)(Z?)", text)
    if spaced:
        day_part, clock, zulu = spaced.groups()
        hour, _, rest = clock.partition(":")
        text = f"{day_part}T{int(hour):02d}:{rest}{zulu}"
    try:
        if text.endswith("Z"):
            return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(tz)
        if "T" in text:
            dt = datetime.fromisoformat(text)
        else:
            day = date.fromisoformat(text)
            dt = datetime(day.year, day.month, day.day)
    except ValueError:
        raise ValueError(
            "Expected a date or time as YYYY-MM-DD, 'YYYY-MM-DD HH:MM', YYYY-MM-DDTHH:MM[:SS] "
            f"or a UTC time ending in Z, got {raw!r}"
        ) from None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=tz)
    return dt.astimezone(tz)


# Windows zone names, which Graph returns for mailbox defaults alongside IANA names.
# Generated from the CLDR windowsZones.xml default (territory="001") mappings; keys are
# casefolded. Unlisted names fall back to UTC rather than raising.
_WINDOWS_TZ_ALIASES = {
    "afghanistan standard time": "Asia/Kabul",
    "alaskan standard time": "America/Anchorage",
    "aleutian standard time": "America/Adak",
    "altai standard time": "Asia/Barnaul",
    "arab standard time": "Asia/Riyadh",
    "arabian standard time": "Asia/Dubai",
    "arabic standard time": "Asia/Baghdad",
    "argentina standard time": "America/Buenos_Aires",
    "astrakhan standard time": "Europe/Astrakhan",
    "atlantic standard time": "America/Halifax",
    "aus central standard time": "Australia/Darwin",
    "aus central w. standard time": "Australia/Eucla",
    "aus eastern standard time": "Australia/Sydney",
    "azerbaijan standard time": "Asia/Baku",
    "azores standard time": "Atlantic/Azores",
    "bahia standard time": "America/Bahia",
    "bangladesh standard time": "Asia/Dhaka",
    "belarus standard time": "Europe/Minsk",
    "bougainville standard time": "Pacific/Bougainville",
    "canada central standard time": "America/Regina",
    "cape verde standard time": "Atlantic/Cape_Verde",
    "caucasus standard time": "Asia/Yerevan",
    "cen. australia standard time": "Australia/Adelaide",
    "central america standard time": "America/Guatemala",
    "central asia standard time": "Asia/Bishkek",
    "central brazilian standard time": "America/Cuiaba",
    "central europe standard time": "Europe/Budapest",
    "central european standard time": "Europe/Warsaw",
    "central pacific standard time": "Pacific/Guadalcanal",
    "central standard time": "America/Chicago",
    "central standard time (mexico)": "America/Mexico_City",
    "chatham islands standard time": "Pacific/Chatham",
    "china standard time": "Asia/Shanghai",
    "cuba standard time": "America/Havana",
    "dateline standard time": "Etc/GMT+12",
    "e. africa standard time": "Africa/Nairobi",
    "e. australia standard time": "Australia/Brisbane",
    "e. europe standard time": "Europe/Chisinau",
    "e. south america standard time": "America/Sao_Paulo",
    "easter island standard time": "Pacific/Easter",
    "eastern standard time": "America/New_York",
    "eastern standard time (mexico)": "America/Cancun",
    "egypt standard time": "Africa/Cairo",
    "ekaterinburg standard time": "Asia/Yekaterinburg",
    "fiji standard time": "Pacific/Fiji",
    "fle standard time": "Europe/Kiev",
    "georgian standard time": "Asia/Tbilisi",
    "gmt standard time": "Europe/London",
    "greenland standard time": "America/Godthab",
    "greenwich standard time": "Atlantic/Reykjavik",
    "gtb standard time": "Europe/Bucharest",
    "haiti standard time": "America/Port-au-Prince",
    "hawaiian standard time": "Pacific/Honolulu",
    "india standard time": "Asia/Calcutta",
    "iran standard time": "Asia/Tehran",
    "israel standard time": "Asia/Jerusalem",
    "jordan standard time": "Asia/Amman",
    "kaliningrad standard time": "Europe/Kaliningrad",
    "korea standard time": "Asia/Seoul",
    "libya standard time": "Africa/Tripoli",
    "line islands standard time": "Pacific/Kiritimati",
    "lord howe standard time": "Australia/Lord_Howe",
    "magadan standard time": "Asia/Magadan",
    "magallanes standard time": "America/Punta_Arenas",
    "marquesas standard time": "Pacific/Marquesas",
    "mauritius standard time": "Indian/Mauritius",
    "middle east standard time": "Asia/Beirut",
    "montevideo standard time": "America/Montevideo",
    "morocco standard time": "Africa/Casablanca",
    "mountain standard time": "America/Denver",
    "mountain standard time (mexico)": "America/Mazatlan",
    "myanmar standard time": "Asia/Rangoon",
    "n. central asia standard time": "Asia/Novosibirsk",
    "namibia standard time": "Africa/Windhoek",
    "nepal standard time": "Asia/Katmandu",
    "new zealand standard time": "Pacific/Auckland",
    "newfoundland standard time": "America/St_Johns",
    "norfolk standard time": "Pacific/Norfolk",
    "north asia east standard time": "Asia/Irkutsk",
    "north asia standard time": "Asia/Krasnoyarsk",
    "north korea standard time": "Asia/Pyongyang",
    "omsk standard time": "Asia/Omsk",
    "pacific sa standard time": "America/Santiago",
    "pacific standard time": "America/Los_Angeles",
    "pacific standard time (mexico)": "America/Tijuana",
    "pakistan standard time": "Asia/Karachi",
    "paraguay standard time": "America/Asuncion",
    "qyzylorda standard time": "Asia/Qyzylorda",
    "romance standard time": "Europe/Paris",
    "russia time zone 10": "Asia/Srednekolymsk",
    "russia time zone 11": "Asia/Kamchatka",
    "russia time zone 3": "Europe/Samara",
    "russian standard time": "Europe/Moscow",
    "sa eastern standard time": "America/Cayenne",
    "sa pacific standard time": "America/Bogota",
    "sa western standard time": "America/La_Paz",
    "saint pierre standard time": "America/Miquelon",
    "sakhalin standard time": "Asia/Sakhalin",
    "samoa standard time": "Pacific/Apia",
    "sao tome standard time": "Africa/Sao_Tome",
    "saratov standard time": "Europe/Saratov",
    "se asia standard time": "Asia/Bangkok",
    "singapore standard time": "Asia/Singapore",
    "south africa standard time": "Africa/Johannesburg",
    "south sudan standard time": "Africa/Juba",
    "sri lanka standard time": "Asia/Colombo",
    "sudan standard time": "Africa/Khartoum",
    "syria standard time": "Asia/Damascus",
    "taipei standard time": "Asia/Taipei",
    "tasmania standard time": "Australia/Hobart",
    "tocantins standard time": "America/Araguaina",
    "tokyo standard time": "Asia/Tokyo",
    "tomsk standard time": "Asia/Tomsk",
    "tonga standard time": "Pacific/Tongatapu",
    "transbaikal standard time": "Asia/Chita",
    "turkey standard time": "Europe/Istanbul",
    "turks and caicos standard time": "America/Grand_Turk",
    "ulaanbaatar standard time": "Asia/Ulaanbaatar",
    "us eastern standard time": "America/Indianapolis",
    "us mountain standard time": "America/Phoenix",
    "utc": "Etc/UTC",
    "utc+12": "Etc/GMT-12",
    "utc+13": "Etc/GMT-13",
    "utc-02": "Etc/GMT+2",
    "utc-08": "Etc/GMT+8",
    "utc-09": "Etc/GMT+9",
    "utc-11": "Etc/GMT+11",
    "venezuela standard time": "America/Caracas",
    "vladivostok standard time": "Asia/Vladivostok",
    "volgograd standard time": "Europe/Volgograd",
    "w. australia standard time": "Australia/Perth",
    "w. central africa standard time": "Africa/Lagos",
    "w. europe standard time": "Europe/Berlin",
    "w. mongolia standard time": "Asia/Hovd",
    "west asia standard time": "Asia/Tashkent",
    "west bank standard time": "Asia/Hebron",
    "west pacific standard time": "Pacific/Port_Moresby",
    "yakutsk standard time": "Asia/Yakutsk",
    "yukon standard time": "America/Whitehorse",
}


def _add_absolute(dt: datetime, delta: timedelta) -> datetime:
    """Add ``delta`` in absolute time (UTC), then convert back to ``dt``'s zone."""
    if dt.tzinfo is None:
        return dt + delta
    return (dt.astimezone(UTC) + delta).astimezone(dt.tzinfo)


def _advance_past_window(
    cursor: datetime,
    window: tuple[time, time],
    _step: timedelta,
    range_end: datetime,
) -> datetime:
    """Move ``cursor`` forward when the candidate cannot fit in today's window."""
    window_start, _window_end = window
    day = cursor.date()
    day_start = datetime.combine(day, window_start, tzinfo=cursor.tzinfo)
    if cursor < day_start:
        return day_start
    tomorrow_open = datetime.combine(day + timedelta(days=1), window_start, tzinfo=cursor.tzinfo)
    if tomorrow_open < range_end:
        return tomorrow_open
    return range_end


# Graph DayOfWeek label -> RRULE two-letter code, so a read renders recurrence in
# the same shape ``calendar create --json`` emits.
_DOW_TO_CODE = {
    "friday": "fr",
    "monday": "mo",
    "saturday": "sa",
    "sunday": "su",
    "thursday": "th",
    "tuesday": "tu",
    "wednesday": "we",
}
# Only the patterns the normalized recurrence schema can express. RelativeMonthly
# ("2nd Wednesday"), AbsoluteYearly, etc. fall through to freq="other" + raw so
# the selector is not silently dropped.
_GRAPH_PATTERN_TO_FREQ = {
    RecurrencePatternType.AbsoluteMonthly: "monthly",
    RecurrencePatternType.Daily: "daily",
    RecurrencePatternType.Weekly: "weekly",
}


def _attendee_to_dict(attendee: Any) -> dict[str, Any]:
    email = getattr(attendee, "email_address", None)
    status = getattr(attendee, "status", None)
    return {
        "email": getattr(email, "address", None),
        "name": getattr(email, "name", None),
        "response": _enum_value(status.response) if status and status.response else None,
        "type": _enum_value(getattr(attendee, "type", None)),
    }


def _calendar_to_dict(cal: Any) -> dict[str, Any]:
    owner = getattr(cal, "owner", None)
    return {
        "id": getattr(cal, "id", None),
        "name": getattr(cal, "name", None),
        "is_default": bool(getattr(cal, "is_default_calendar", False)),
        "can_edit": bool(getattr(cal, "can_edit", False)),
        "owner": getattr(owner, "address", None),
        "color": getattr(cal, "hex_color", None) or _enum_value(getattr(cal, "color", None)),
    }


async def _graph_events_builder(client: Any, calendar: str | None) -> Any:
    """``client.me.events`` for the default calendar, else the named calendar's events."""
    cal_id = await _resolve_graph_calendar_id(client, calendar)
    if cal_id is None:
        return client.me.events
    return client.me.calendars.by_calendar_id(cal_id).events


async def _graph_calendar_view_builder(client: Any, calendar: str | None) -> Any:
    cal_id = await _resolve_graph_calendar_id(client, calendar)
    if cal_id is None:
        return client.me.calendar.calendar_view
    return client.me.calendars.by_calendar_id(cal_id).calendar_view


async def _all_graph_calendars(client: Any) -> list[Any]:
    """Every calendar from ``/me/calendars``, walking ``@odata.nextLink`` (page ~100)."""
    page = await client.me.calendars.get()
    calendars: list[Any] = []
    while page is not None:
        calendars.extend(page.value or [])
        link = getattr(page, "odata_next_link", None)
        if not link:
            break
        if len(calendars) >= _MAX_CALENDARS:
            raise CalendarListTooLargeError("Graph")
        page = await client.me.calendars.with_url(str(link)).get()
    return calendars


async def _resolve_graph_calendar_id(client: Any, calendar: str | None) -> str | None:
    """A ``--calendar`` name or id -> a calendar id (``None`` = the default calendar).

    Matches an exact id first, then a case-insensitive name; raises on no match or
    an ambiguous name (like ``people resolve``).
    """
    wanted = (calendar or "").strip()
    if not wanted:
        return None
    values = await _all_graph_calendars(client)
    by_id = [c for c in values if getattr(c, "id", None) == wanted]
    if by_id:
        return wanted
    matches = [c for c in values if (getattr(c, "name", "") or "").casefold() == wanted.casefold()]
    if len(matches) == 1:
        return matches[0].id
    if not matches:
        raise CalendarNotFoundError(f"no calendar named {calendar!r}")
    names = ", ".join(sorted({str(getattr(c, "name", "")) for c in matches}))
    raise CalendarAmbiguousError(f"{calendar!r} matches more than one calendar: {names}")


def _busy_slot_to_dict(item: Any, display_tz: ZoneInfo) -> dict[str, Any]:
    return {
        "end": _graph_dt_to_iso(item.end, display_tz),
        "start": _graph_dt_to_iso(item.start, display_tz),
        "status": _enum_value(getattr(item, "status", None)),
    }


def _clean(value: Any) -> str:
    """Terminal-safe rendering of a possibly attacker-controlled string."""
    return sanitize_terminal(str(value)) if value is not None else ""


def _enum_value(member: Any) -> str | None:
    """Wire vocabulary for a kiota enum member (``AttendeeType.Required`` -> ``required``).

    On a real Graph event these fields are ``msgraph-sdk`` enum members whose
    ``str()`` is class-prefixed; ``.value`` is the plain string the Google
    provider and the JSON contract use. Plain-string fixtures pass through.
    """
    if member is None:
        return None
    return str(getattr(member, "value", member))


def _event_detail_to_dict(ev: Any, display_tz: ZoneInfo, body_type: str) -> dict[str, Any]:
    """Full event shape: the ``_event_to_dict`` base plus body, attendees, recurrence."""
    detail = _event_to_dict(ev, display_tz)
    body = getattr(ev, "body", None)
    detail["attendees"] = [_attendee_to_dict(a) for a in (getattr(ev, "attendees", None) or [])]
    detail["body"] = getattr(body, "content", None)
    detail["body_type"] = body_type
    detail["is_cancelled"] = bool(getattr(ev, "is_cancelled", False))
    detail["recurrence"] = _graph_recurrence_to_payload(getattr(ev, "recurrence", None))
    detail["series_master_id"] = getattr(ev, "series_master_id", None)
    detail["web_link"] = getattr(ev, "web_link", None)
    return detail


def _event_to_dict(ev: Any, display_tz: ZoneInfo) -> dict[str, Any]:
    start = _graph_dt_to_iso(ev.start, display_tz)
    end = _graph_dt_to_iso(ev.end, display_tz)
    organizer_name = None
    organizer_email = None
    if ev.organizer and ev.organizer.email_address:
        organizer_name = ev.organizer.email_address.name
        organizer_email = ev.organizer.email_address.address
    location = None
    if ev.location and ev.location.display_name:
        location = ev.location.display_name
    response = None
    if ev.response_status and ev.response_status.response:
        response = _enum_value(ev.response_status.response)
    online = None
    if ev.online_meeting and getattr(ev.online_meeting, "join_url", None):
        online = ev.online_meeting.join_url
    return {
        "all_day_dates": _graph_all_day_dates(ev),
        "end": end,
        "id": ev.id,
        "is_all_day": bool(ev.is_all_day),
        "is_cancelled": bool(getattr(ev, "is_cancelled", False)),
        "is_organizer": None if ev.is_organizer is None else bool(ev.is_organizer),
        "location": location,
        "online_join_url": online,
        "organizer": {"email": organizer_email, "name": organizer_name},
        "response": response,
        "series_master_id": getattr(ev, "series_master_id", None),
        "show_as": _enum_value(getattr(ev, "show_as", None)),
        "start": start,
        "subject": ev.subject,
        "timezone": str(display_tz),
    }


def _fits_day_window(start: datetime, end: datetime, window: tuple[time, time]) -> bool:
    if start.date() != end.date():
        return False
    window_start, window_end = window
    return (
        start.timetz().replace(tzinfo=None) >= window_start
        and end.timetz().replace(tzinfo=None) <= window_end
    )


def _format_time_of_day(value: Any) -> str | None:
    """Normalize Graph TimeOfDay (``datetime.time`` or ``HH:mm:ss…`` string) to ``HH:MM``."""
    if value is None:
        return None
    if hasattr(value, "strftime"):
        return value.strftime("%H:%M")
    text = str(value).strip()
    if not text:
        return None
    # Edm.TimeOfDay often arrives as "09:00:00.0000000"
    return text[:5]


def _freebusy_schedule_label(item: dict[str, Any]) -> str:
    """Human label: ``email (IANA, working HH:MM-HH:MM)`` when hours are known."""
    schedule = item.get("schedule") or "(unknown)"
    hours = item.get("working_hours") or {}
    tz = item.get("timezone") or hours.get("timezone")
    start = hours.get("start")
    end = hours.get("end")
    if tz and start and end:
        return f"{schedule} ({tz}, working {start}-{end})"
    if tz:
        return f"{schedule} ({tz})"
    return str(schedule)


def _graph_all_day_dates(ev: Any) -> dict[str, str] | None:
    """The calendar dates (end exclusive) of an all-day event.

    `calendar_view` sends no `Prefer: outlook.timezone`, so Graph gives the bounds in UTC, and
    which instant stands for an all-day date has been seen to vary: midnight UTC, or midnight in
    the event's own zone. A bound is read in the event's original zone when that lands exactly on
    local midnight (this settles zones 12 or more hours from UTC); otherwise it is rounded to the
    nearest UTC midnight, which is right for a UTC-midnight bound and for any zone within 12 hours.
    """
    if not getattr(ev, "is_all_day", False):
        return None
    dates: dict[str, str] = {}
    for key, zone_attr in (
        ("start", "original_start_time_zone"),
        ("end", "original_end_time_zone"),
    ):
        raw = str(getattr(getattr(ev, key, None), "date_time", "") or "")
        try:
            moment = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=ZoneInfo("UTC"))
        day = (moment + timedelta(hours=12)).astimezone(ZoneInfo("UTC")).date()
        zone = _resolve_tz(getattr(ev, zone_attr, None))
        if zone is not None:
            local = moment.astimezone(zone)
            if local.time() == time(0):
                day = local.date()
        dates[key] = day.isoformat()
    return dates


def _graph_dt_to_iso(value: Any, display_tz: ZoneInfo) -> str | None:
    if value is None or not getattr(value, "date_time", None):
        return None
    raw = str(value.date_time)
    if raw.endswith("Z"):
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    else:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            # `calendar_view` sends no Prefer header, so a bound without a zone label is UTC
            # there. POST /me/events echoes a naive dateTime alongside the zone the event
            # was created in, and reading that as UTC shifts the reported time by the local
            # offset (issue #46).
            source_tz = _resolve_tz(getattr(value, "time_zone", None))
            dt = dt.replace(tzinfo=source_tz or ZoneInfo("UTC"))
    return dt.astimezone(display_tz).isoformat()


def _graph_recurrence_to_payload(recurrence: Any) -> dict[str, Any] | None:
    """Graph ``patternedRecurrence`` -> the ``calendar create --json`` recurrence shape."""
    pattern = getattr(recurrence, "pattern", None)
    if pattern is None:
        return None
    freq = _GRAPH_PATTERN_TO_FREQ.get(pattern.type)
    if freq is None:
        return {"freq": "other", "raw": str(pattern.type)}
    payload: dict[str, Any] = {"freq": freq, "interval": pattern.interval or 1}
    if freq == "weekly" and pattern.days_of_week:
        payload["days"] = [
            code
            for day in pattern.days_of_week
            if (code := _DOW_TO_CODE.get(str(getattr(day, "value", day)).lower())) is not None
        ]
    if freq == "monthly" and getattr(pattern, "day_of_month", None):
        payload["day_of_month"] = pattern.day_of_month
    rng = getattr(recurrence, "range", None)
    if rng is not None and rng.type == RecurrenceRangeType.Numbered and rng.number_of_occurrences:
        payload["count"] = rng.number_of_occurrences
    elif rng is not None and rng.type == RecurrenceRangeType.EndDate and rng.end_date:
        payload["until"] = rng.end_date.isoformat()
    else:
        payload["ends"] = "never"
    return payload


def _merge_intervals(
    intervals: list[tuple[datetime, datetime]],
) -> list[tuple[datetime, datetime]]:
    if not intervals:
        return []
    ordered = sorted(intervals, key=lambda pair: pair[0])
    merged: list[tuple[datetime, datetime]] = [ordered[0]]
    for start, end in ordered[1:]:
        last_start, last_end = merged[-1]
        if start <= last_end:
            merged[-1] = (last_start, max(last_end, end))
        else:
            merged.append((start, end))
    return merged


def _overlaps_any(
    start: datetime,
    end: datetime,
    intervals: list[tuple[datetime, datetime]],
) -> bool:
    for busy_start, busy_end in intervals:
        if start < busy_end and end > busy_start:
            return True
    return False


def _parse_day_window(raw: str) -> tuple[time, time]:
    text = raw.strip()
    if "-" not in text:
        raise ValueError("--window must look like HH:MM-HH:MM")
    left, right = text.split("-", 1)
    start = _parse_clock(left.strip(), flag="--window")
    end = _parse_clock(right.strip(), flag="--window")
    if end <= start:
        raise ValueError("--window end must be after start")
    return start, end


def _parse_event_body_type(raw: str) -> str:
    label = raw.strip().lower()
    if label not in {"html", "text"}:
        raise ValueError("--body-type must be 'text' or 'html'")
    return label


def _parse_clock(raw: str, *, flag: str) -> time:
    parts = raw.split(":")
    if len(parts) not in {2, 3}:
        raise ValueError(f"{flag} times must look like HH:MM")
    try:
        hour = int(parts[0])
        minute = int(parts[1])
        second = int(parts[2]) if len(parts) == 3 else 0
    except ValueError as exc:
        raise ValueError(f"{flag} times must look like HH:MM") from exc
    if not (0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= second <= 59):
        raise ValueError(f"{flag} times must look like HH:MM")
    return time(hour=hour, minute=minute, second=second)


def _resolve_tz(name: Any) -> ZoneInfo | None:
    """Best-effort ``ZoneInfo`` from a Graph ``timeZone`` label (IANA or Windows name).

    Returns ``None`` for absent or unrecognized zones so callers can fall back to UTC
    rather than failing a read on an unmapped label.
    """
    if name is None:
        return None
    label = str(name).strip()
    if not label:
        return None
    if label.casefold() in {"tzone://microsoft/utc", "utc"}:
        return ZoneInfo("UTC")
    for candidate in (label, _WINDOWS_TZ_ALIASES.get(label.casefold())):
        if not candidate:
            continue
        try:
            return ZoneInfo(candidate)
        except ValueError, ZoneInfoNotFoundError:
            continue
    return None


def _schedule_error_message(entry: Any) -> str | None:
    err = getattr(entry, "error", None)
    if err is None:
        err = getattr(entry, "free_busy_error", None)
    if err is None:
        return None
    message = getattr(err, "message", None)
    if message:
        return str(message).strip() or None
    text = str(err).strip()
    return text or None


def _schedule_to_dict(entry: Any, display_tz: ZoneInfo) -> dict[str, Any]:
    busy_items = entry.schedule_items or []
    hours = _working_hours_to_dict(getattr(entry, "working_hours", None))
    timezone = hours.get("timezone") if hours else None
    error = _schedule_error_message(entry)
    return {
        "availability_view": entry.availability_view,
        "busy": [_busy_slot_to_dict(item, display_tz) for item in busy_items],
        "error": error,
        "schedule": entry.schedule_id,
        "timezone": timezone,
        "working_hours": hours,
    }


def _to_graph_dtz(value: datetime) -> DateTimeTimeZone:
    if value.tzinfo is None:
        raise ValueError("datetime must be timezone-aware")
    tz = value.tzinfo
    tz_name = tz.key if isinstance(tz, ZoneInfo) else str(tz)
    return DateTimeTimeZone(
        date_time=value.replace(tzinfo=None).isoformat(timespec="seconds"),
        time_zone=tz_name,
    )


def _wall_clock_key(dt: datetime) -> tuple[date, int, int, int]:
    """Local civil time key (date + h/m/s), ignoring fold/offset."""
    return (dt.date(), dt.hour, dt.minute, dt.second)


def _wall_end_before_start(start: datetime, end: datetime) -> bool:
    """True when local wall clock goes backwards (fall-back fold artifact)."""
    if end.date() != start.date():
        return False
    return (end.hour, end.minute, end.second) < (start.hour, start.minute, start.second)


def _working_hours_to_dict(hours: Any) -> dict[str, Any] | None:
    """Map Graph ``workingHours`` (from getSchedule) into JSON-friendly fields.

    Timezone prefers a resolved IANA name via ``_resolve_tz``; otherwise the raw
    Windows / custom label. Missing hours stay ``None`` (not an empty object).
    """
    if hours is None:
        return None
    days_raw = getattr(hours, "days_of_week", None) or []
    days = sorted({str(day).split(".")[-1].lower() for day in days_raw if day is not None})
    start_s = _format_time_of_day(getattr(hours, "start_time", None))
    end_s = _format_time_of_day(getattr(hours, "end_time", None))
    tz_obj = getattr(hours, "time_zone", None)
    tz_label = getattr(tz_obj, "name", None) if tz_obj is not None else None
    if isinstance(tz_label, str):
        tz_label = tz_label.strip() or None
    else:
        tz_label = None
    resolved = _resolve_tz(tz_label)
    timezone = resolved.key if resolved is not None else tz_label
    if not days and start_s is None and end_s is None and timezone is None:
        return None
    return {
        "days_of_week": days,
        "end": end_s,
        "start": start_s,
        "timezone": timezone,
    }
