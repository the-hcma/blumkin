"""Hermetic tests for Phase 3 write skills."""

from __future__ import annotations

import asyncio
import json
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest
from kiota_serialization_json.json_serialization_writer import JsonSerializationWriter
from msgraph.generated.models.body_type import BodyType
from msgraph.generated.models.o_data_errors.main_error import MainError
from msgraph.generated.models.o_data_errors.o_data_error import ODataError
from msgraph.generated.models.online_meeting_provider_type import OnlineMeetingProviderType

from blumkin.config import MailSignatureConfig, MessagePolicyConfig, PreferencesConfig
from blumkin.skills.calendar import _event_to_dict
from blumkin.skills.calendar_writes import (
    _needs_accept,
    calendar_accept,
    calendar_cancel,
    calendar_create,
    format_cancel_human,
    format_create_human,
    format_rsvp_human,
    format_update_human,
    parse_duration,
    reminder_minutes_before_start,
)
from blumkin.skills.mail import (
    MailBodyFileError,
    MailDraftNotFoundError,
    MailMessageNotFoundError,
    format_cancel_send_human,
    format_delete_draft_human,
    format_draft_human,
    format_send_draft_human,
    mail_cancel_send,
    mail_delete_draft,
    mail_draft,
    mail_send_draft,
    mail_update_draft,
    resolve_mail_body,
)

_W = '<div style="font-family:Calibri;font-size:11pt">'


def _mail_config(*, confirm_cooldown_seconds: int = 20) -> SimpleNamespace:
    scratch = Path(tempfile.mkdtemp())  # compose state (the send's claim) lives here
    return SimpleNamespace(
        client_id="x",
        compose_state_path=scratch / "compose_state.json",
        config_dir=scratch,
        default_tz="UTC",
        mail_signature=MailSignatureConfig(),
        message_policy=MessagePolicyConfig(),
        preferences=PreferencesConfig(confirm_cooldown_seconds=confirm_cooldown_seconds),
    )


def test_parse_duration() -> None:
    assert parse_duration("30m") == timedelta(minutes=30)
    assert parse_duration("1h") == timedelta(hours=1)
    assert parse_duration("2d") == timedelta(days=2)
    assert parse_duration("1w") == timedelta(weeks=1)
    with pytest.raises(ValueError):
        parse_duration("bad")


def test_reminder_minutes_before_start() -> None:
    assert reminder_minutes_before_start("30m") == 30
    assert reminder_minutes_before_start("1d") == 1440
    with pytest.raises(ValueError, match="positive"):
        reminder_minutes_before_start("0m")
    with pytest.raises(ValueError, match="four-week maximum"):
        reminder_minutes_before_start("5w")


def test_calendar_accept_by_event_id_mocked(monkeypatch) -> None:
    client = MagicMock()
    # The pre-check of #757 reads `isCancelled` first: a live meeting.
    client.me.events.by_event_id.return_value.get = AsyncMock(
        return_value=SimpleNamespace(id="evt", is_cancelled=False)
    )
    client.me.events.by_event_id.return_value.accept.post = AsyncMock(return_value=None)
    monkeypatch.setattr("blumkin.skills.calendar_writes.create_graph_client", lambda _cfg: client)
    monkeypatch.setattr(
        "blumkin.skills.calendar_writes.load_config",
        lambda: SimpleNamespace(default_tz="UTC", client_id="x"),
    )
    payload = asyncio.run(calendar_accept(event_id="evt-1", today_pending=False))
    assert payload == {"accepted": ["evt-1"], "count": 1, "skipped": []}
    client.me.events.by_event_id.assert_called_once_with("evt-1")
    accept_await = client.me.events.by_event_id.return_value.accept.post.await_args
    assert accept_await is not None
    assert accept_await.args[0].send_response is True


def test_calendar_accept_requires_exactly_one_mode() -> None:
    with pytest.raises(ValueError, match="exactly one"):
        asyncio.run(calendar_accept(event_id=None, today_pending=False))
    with pytest.raises(ValueError, match="exactly one"):
        asyncio.run(calendar_accept(event_id="evt-1", today_pending=True))


def test_calendar_accept_today_pending_mocked(monkeypatch) -> None:
    async def fake_today(**_kwargs):
        return {
            "items": [
                {"id": "a", "is_organizer": False, "response": "ResponseType.NotResponded"},
                {"id": "b", "is_organizer": True, "response": "ResponseType.NotResponded"},
                {"id": "c", "is_organizer": False, "response": "ResponseType.Accepted"},
                {"id": "d", "is_organizer": False, "response": "ResponseType.Declined"},
                {"id": "e", "is_organizer": False, "response": "ResponseType.TentativelyAccepted"},
            ]
        }

    client = MagicMock()
    # The pre-check of #757 reads `isCancelled` first: a live meeting.
    client.me.events.by_event_id.return_value.get = AsyncMock(
        return_value=SimpleNamespace(id="evt", is_cancelled=False)
    )
    client.me.events.by_event_id.return_value.accept.post = AsyncMock(return_value=None)
    monkeypatch.setattr("blumkin.skills.calendar_writes.calendar_today", fake_today)
    monkeypatch.setattr("blumkin.skills.calendar_writes.create_graph_client", lambda _cfg: client)
    monkeypatch.setattr(
        "blumkin.skills.calendar_writes.load_config",
        lambda: SimpleNamespace(default_tz="America/New_York", client_id="x"),
    )
    payload = asyncio.run(calendar_accept(event_id=None, today_pending=True))
    assert payload["accepted"] == ["a"]
    assert payload["count"] == 1
    accept_await = client.me.events.by_event_id.return_value.accept.post.await_args
    assert accept_await is not None
    assert accept_await.args[0].send_response is True


def test_needs_accept_filters_responses() -> None:
    assert _needs_accept({"is_organizer": False, "response": "ResponseType.NotResponded"})
    assert _needs_accept({"is_organizer": False, "response": None})
    assert not _needs_accept({"is_organizer": True, "response": "ResponseType.NotResponded"})
    assert not _needs_accept({"is_organizer": False, "response": "ResponseType.Accepted"})
    assert not _needs_accept({"is_organizer": False, "response": "ResponseType.Declined"})
    assert not _needs_accept(
        {"is_organizer": False, "response": "ResponseType.TentativelyAccepted"}
    )


def test_needs_accept_from_event_to_dict() -> None:
    tz = ZoneInfo("UTC")

    def event(*, response: str | None, is_organizer: bool = False) -> SimpleNamespace:
        response_status = None if response is None else SimpleNamespace(response=response)
        return SimpleNamespace(
            end=None,
            id="evt-1",
            is_all_day=False,
            is_organizer=is_organizer,
            location=None,
            online_meeting=None,
            organizer=None,
            response_status=response_status,
            start=None,
            subject="Sync",
        )

    pending = _event_to_dict(event(response="NotResponded"), tz)
    missing = _event_to_dict(event(response=None), tz)
    accepted = _event_to_dict(event(response="Accepted"), tz)
    assert _needs_accept(pending)
    assert _needs_accept(missing)
    assert not _needs_accept(accepted)
    assert "response" in pending
    assert "is_organizer" in pending


def test_calendar_cancel_mocked(monkeypatch) -> None:
    client = MagicMock()
    client.me.events.by_event_id.return_value.cancel.post = AsyncMock(return_value=None)
    monkeypatch.setattr("blumkin.skills.calendar_writes.create_graph_client", lambda _cfg: client)
    monkeypatch.setattr(
        "blumkin.skills.calendar_writes.load_config",
        lambda: SimpleNamespace(default_tz="UTC", client_id="x"),
    )
    payload = asyncio.run(calendar_cancel(event_id="evt-9"))
    assert payload == {"cancelled": "evt-9"}
    client.me.events.by_event_id.assert_called_once_with("evt-9")
    client.me.events.by_event_id.return_value.cancel.post.assert_awaited_once()


def test_calendar_create_mocked(monkeypatch) -> None:
    created = SimpleNamespace(
        id="evt-new",
        subject="Sync",
        start=None,
        end=None,
        is_all_day=False,
        is_organizer=True,
        location=None,
        organizer=None,
        response_status=None,
        online_meeting=SimpleNamespace(join_url="https://teams.example/join"),
    )
    client = MagicMock()
    client.me.events.post = AsyncMock(return_value=created)
    monkeypatch.setattr("blumkin.skills.calendar_writes.create_graph_client", lambda _cfg: client)
    monkeypatch.setattr(
        "blumkin.skills.calendar_writes.load_config",
        lambda: SimpleNamespace(default_tz="America/New_York", client_id="x"),
    )
    monkeypatch.setattr(
        "blumkin.skills.calendar_writes.record_composed", lambda *_args, **_kwargs: None
    )
    payload = asyncio.run(
        calendar_create(
            subject="Sync",
            start_raw="2026-08-26T11:00",
            duration="30m",
            tz_name="America/New_York",
        )
    )
    assert payload["event"]["id"] == "evt-new"
    assert payload["event"]["online_join_url"] == "https://teams.example/join"
    await_args = client.me.events.post.await_args
    assert await_args is not None
    posted = await_args.args[0]
    assert posted.subject == "Sync"
    assert posted.is_online_meeting is True
    assert posted.online_meeting_provider is OnlineMeetingProviderType.TeamsForBusiness
    assert posted.attendees is None
    start = datetime.fromisoformat(posted.start.date_time)
    end = datetime.fromisoformat(posted.end.date_time)
    assert end - start == timedelta(minutes=30)


def test_calendar_create_refetch_when_join_url_missing(monkeypatch) -> None:
    post_body = SimpleNamespace(
        id="evt-new",
        subject="Sync",
        start=None,
        end=None,
        is_all_day=False,
        is_organizer=True,
        location=None,
        organizer=None,
        response_status=None,
        online_meeting=None,
    )
    fetched = SimpleNamespace(
        id="evt-new",
        subject="Sync",
        start=None,
        end=None,
        is_all_day=False,
        is_organizer=True,
        location=None,
        organizer=None,
        response_status=None,
        online_meeting=SimpleNamespace(join_url="https://teams.example/later"),
    )
    client = MagicMock()
    client.me.events.post = AsyncMock(return_value=post_body)
    client.me.events.by_event_id.return_value.get = AsyncMock(return_value=fetched)
    monkeypatch.setattr("blumkin.skills.calendar_writes.create_graph_client", lambda _cfg: client)
    monkeypatch.setattr(
        "blumkin.skills.calendar_writes.load_config",
        lambda: SimpleNamespace(default_tz="America/New_York", client_id="x"),
    )
    monkeypatch.setattr(
        "blumkin.skills.calendar_writes.record_composed", lambda *_args, **_kwargs: None
    )
    payload = asyncio.run(
        calendar_create(
            subject="Sync",
            start_raw="2026-08-26T11:00",
            duration="30m",
            tz_name="America/New_York",
        )
    )
    assert payload["event"]["online_join_url"] == "https://teams.example/later"
    client.me.events.by_event_id.assert_called_once_with("evt-new")
    client.me.events.by_event_id.return_value.get.assert_awaited_once()


def test_calendar_create_raises_when_join_url_never_appears(monkeypatch) -> None:
    empty = SimpleNamespace(
        id="evt-new",
        subject="Sync",
        start=None,
        end=None,
        is_all_day=False,
        is_organizer=True,
        location=None,
        organizer=None,
        response_status=None,
        online_meeting=None,
    )
    client = MagicMock()
    client.me.events.post = AsyncMock(return_value=empty)
    client.me.events.by_event_id.return_value.get = AsyncMock(return_value=empty)
    monkeypatch.setattr("blumkin.skills.calendar_writes.create_graph_client", lambda _cfg: client)
    monkeypatch.setattr(
        "blumkin.skills.calendar_writes.load_config",
        lambda: SimpleNamespace(default_tz="America/New_York", client_id="x"),
    )
    with pytest.raises(RuntimeError, match="not provisioned"):
        asyncio.run(
            calendar_create(
                subject="Sync",
                start_raw="2026-08-26T11:00",
                duration="30m",
                tz_name="America/New_York",
            )
        )


def test_calendar_create_raises_when_post_has_no_id(monkeypatch) -> None:
    client = MagicMock()
    client.me.events.post = AsyncMock(return_value=SimpleNamespace(id=None, online_meeting=None))
    monkeypatch.setattr("blumkin.skills.calendar_writes.create_graph_client", lambda _cfg: client)
    monkeypatch.setattr(
        "blumkin.skills.calendar_writes.load_config",
        lambda: SimpleNamespace(default_tz="America/New_York", client_id="x"),
    )
    with pytest.raises(RuntimeError, match="no event id from create"):
        asyncio.run(
            calendar_create(
                subject="Sync",
                start_raw="2026-08-26T11:00",
                duration="30m",
                tz_name="America/New_York",
            )
        )


def test_calendar_create_raises_when_post_returns_none(monkeypatch) -> None:
    client = MagicMock()
    client.me.events.post = AsyncMock(return_value=None)
    monkeypatch.setattr("blumkin.skills.calendar_writes.create_graph_client", lambda _cfg: client)
    monkeypatch.setattr(
        "blumkin.skills.calendar_writes.load_config",
        lambda: SimpleNamespace(default_tz="America/New_York", client_id="x"),
    )
    with pytest.raises(RuntimeError, match="no event from create"):
        asyncio.run(
            calendar_create(
                subject="Sync",
                start_raw="2026-08-26T11:00",
                duration="30m",
                tz_name="America/New_York",
            )
        )


def test_calendar_create_raises_when_refetch_returns_none(monkeypatch) -> None:
    client = MagicMock()
    client.me.events.post = AsyncMock(
        return_value=SimpleNamespace(id="evt-new", online_meeting=None)
    )
    client.me.events.by_event_id.return_value.get = AsyncMock(return_value=None)
    monkeypatch.setattr("blumkin.skills.calendar_writes.create_graph_client", lambda _cfg: client)
    monkeypatch.setattr(
        "blumkin.skills.calendar_writes.load_config",
        lambda: SimpleNamespace(default_tz="America/New_York", client_id="x"),
    )
    with pytest.raises(RuntimeError, match="after create re-fetch"):
        asyncio.run(
            calendar_create(
                subject="Sync",
                start_raw="2026-08-26T11:00",
                duration="30m",
                tz_name="America/New_York",
            )
        )


def test_calendar_create_records_a_compose_timestamp(monkeypatch) -> None:
    """issue #365 piece 2: a successful create must stamp the new event's id so
    `calendar.update`'s cooldown gate (dispatch's `_COOLDOWN_GATED_SKILLS`) can
    find it if attendees are added right after."""
    created = SimpleNamespace(
        id="evt-new",
        subject="Sync",
        start=None,
        end=None,
        is_all_day=False,
        is_organizer=True,
        location=None,
        organizer=None,
        response_status=None,
        online_meeting=SimpleNamespace(join_url="https://teams.example/join"),
    )
    client = MagicMock()
    client.me.events.post = AsyncMock(return_value=created)
    monkeypatch.setattr("blumkin.skills.calendar_writes.create_graph_client", lambda _cfg: client)
    monkeypatch.setattr(
        "blumkin.skills.calendar_writes.load_config",
        lambda: SimpleNamespace(default_tz="America/New_York", client_id="x"),
    )
    record_composed = MagicMock()
    monkeypatch.setattr("blumkin.skills.calendar_writes.record_composed", record_composed)
    asyncio.run(
        calendar_create(
            subject="Sync",
            start_raw="2026-08-26T11:00",
            duration="30m",
            tz_name="America/New_York",
        )
    )
    record_composed.assert_called_once()
    assert record_composed.call_args.args[1] == "evt-new"


def test_calendar_create_survives_compose_record_write_failure(monkeypatch, capsys) -> None:
    """issue #365 review: an OSError persisting the cooldown record must never
    turn an already-created event into a reported failure (mirrors dispatch's
    _apply_compose_state guard for mail/chat)."""
    created = SimpleNamespace(
        id="evt-new",
        subject="Sync",
        start=None,
        end=None,
        is_all_day=False,
        is_organizer=True,
        location=None,
        organizer=None,
        response_status=None,
        online_meeting=SimpleNamespace(join_url="https://teams.example/join"),
    )
    client = MagicMock()
    client.me.events.post = AsyncMock(return_value=created)
    monkeypatch.setattr("blumkin.skills.calendar_writes.create_graph_client", lambda _cfg: client)
    monkeypatch.setattr(
        "blumkin.skills.calendar_writes.load_config",
        lambda: SimpleNamespace(default_tz="America/New_York", client_id="x"),
    )

    def _boom(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr("blumkin.skills.calendar_writes.record_composed", _boom)
    result = asyncio.run(
        calendar_create(
            subject="Sync",
            start_raw="2026-08-26T11:00",
            duration="30m",
            tz_name="America/New_York",
        )
    )
    assert result["event"]["id"] == "evt-new"
    assert "confirm-cooldown record was not saved" in capsys.readouterr().err


def test_calendar_create_remind_email_sets_outlook_popup(monkeypatch) -> None:
    created = SimpleNamespace(
        id="evt-new",
        subject="Sync",
        start=None,
        end=None,
        is_all_day=False,
        is_organizer=True,
        location=None,
        organizer=None,
        response_status=None,
        online_meeting=None,
    )
    client = MagicMock()
    client.me.events.post = AsyncMock(return_value=created)
    monkeypatch.setattr("blumkin.skills.calendar_writes.create_graph_client", lambda _cfg: client)
    monkeypatch.setattr(
        "blumkin.skills.calendar_writes.load_config",
        lambda: SimpleNamespace(default_tz="America/New_York", client_id="x"),
    )
    monkeypatch.setattr(
        "blumkin.skills.calendar_writes.record_composed", lambda *_args, **_kwargs: None
    )
    asyncio.run(
        calendar_create(
            subject="Sync",
            start_raw="2026-08-26T11:00",
            remind_email="1h",
            teams=False,
            tz_name="America/New_York",
        )
    )
    post_await = client.me.events.post.await_args
    assert post_await is not None
    posted = post_await.args[0]
    assert posted.is_reminder_on is True
    assert posted.reminder_minutes_before_start == 60


def test_calendar_create_spans_dst_fallback_keeps_length(monkeypatch) -> None:
    """A 1h event starting inside the Nov 2026 fall-back stays one real hour.

    Absolute-time arithmetic: 01:30 EDT + 1h == 01:30 EST, so the wall clock does
    not advance to 02:30 (which would be two elapsed hours).
    """
    created = SimpleNamespace(
        id="evt-new",
        subject="Overlap",
        start=None,
        end=None,
        is_all_day=False,
        is_organizer=True,
        location=None,
        organizer=None,
        response_status=None,
        online_meeting=None,
    )
    client = MagicMock()
    client.me.events.post = AsyncMock(return_value=created)
    monkeypatch.setattr("blumkin.skills.calendar_writes.create_graph_client", lambda _cfg: client)
    monkeypatch.setattr(
        "blumkin.skills.calendar_writes.load_config",
        lambda: SimpleNamespace(default_tz="America/New_York", client_id="x"),
    )
    monkeypatch.setattr(
        "blumkin.skills.calendar_writes.record_composed", lambda *_args, **_kwargs: None
    )
    asyncio.run(
        calendar_create(
            subject="Overlap",
            start_raw="2026-11-01T01:30",
            duration="1h",
            teams=False,
            tz_name="America/New_York",
        )
    )
    post_await = client.me.events.post.await_args
    assert post_await is not None
    posted = post_await.args[0]
    assert posted.start.date_time == "2026-11-01T01:30:00"
    assert posted.end.date_time == "2026-11-01T01:30:00"
    assert posted.start.time_zone == "America/New_York"


def test_calendar_create_without_attendees_mocked(monkeypatch) -> None:
    created = SimpleNamespace(
        id="evt-new",
        subject="Sync",
        start=None,
        end=None,
        is_all_day=False,
        is_organizer=True,
        location=None,
        organizer=None,
        response_status=None,
        online_meeting=None,
    )
    client = MagicMock()
    client.me.events.post = AsyncMock(return_value=created)
    monkeypatch.setattr("blumkin.skills.calendar_writes.create_graph_client", lambda _cfg: client)
    monkeypatch.setattr(
        "blumkin.skills.calendar_writes.load_config",
        lambda: SimpleNamespace(default_tz="America/New_York", client_id="x"),
    )
    monkeypatch.setattr(
        "blumkin.skills.calendar_writes.record_composed", lambda *_args, **_kwargs: None
    )
    asyncio.run(
        calendar_create(
            subject="Sync",
            start_raw="2026-08-26T11:00",
            teams=False,
            tz_name="America/New_York",
        )
    )
    post_await = client.me.events.post.await_args
    assert post_await is not None
    posted = post_await.args[0]
    assert posted.attendees is None


def test_calendar_create_without_teams_mocked(monkeypatch) -> None:
    created = SimpleNamespace(
        id="evt-new",
        subject="Sync",
        start=None,
        end=None,
        is_all_day=False,
        is_organizer=True,
        location=None,
        organizer=None,
        response_status=None,
        online_meeting=None,
    )
    client = MagicMock()
    client.me.events.post = AsyncMock(return_value=created)
    monkeypatch.setattr("blumkin.skills.calendar_writes.create_graph_client", lambda _cfg: client)
    monkeypatch.setattr(
        "blumkin.skills.calendar_writes.load_config",
        lambda: SimpleNamespace(default_tz="America/New_York", client_id="x"),
    )
    monkeypatch.setattr(
        "blumkin.skills.calendar_writes.record_composed", lambda *_args, **_kwargs: None
    )
    asyncio.run(
        calendar_create(
            subject="Sync",
            start_raw="2026-08-26T11:00",
            duration="30m",
            teams=False,
            tz_name="America/New_York",
        )
    )
    post_await = client.me.events.post.await_args
    assert post_await is not None
    posted = post_await.args[0]
    assert posted.is_online_meeting is None
    assert posted.online_meeting_provider is None


def test_calendar_update_teams_true_attaches(monkeypatch) -> None:
    updated = SimpleNamespace(
        id="evt-1",
        subject="Sync",
        start=None,
        end=None,
        is_all_day=False,
        is_organizer=True,
        location=None,
        organizer=None,
        response_status=None,
        online_meeting=SimpleNamespace(join_url="https://teams.example/join"),
    )
    client = MagicMock()
    client.me.events.by_event_id.return_value.patch = AsyncMock(return_value=updated)
    monkeypatch.setattr("blumkin.skills.calendar_writes.create_graph_client", lambda _cfg: client)
    monkeypatch.setattr(
        "blumkin.skills.calendar_writes.load_config",
        lambda: SimpleNamespace(default_tz="America/New_York", client_id="x"),
    )
    from blumkin.skills.calendar_writes import calendar_update

    payload = asyncio.run(calendar_update(event_id="evt-1", teams=True, tz_name="America/New_York"))
    assert payload["event"]["online_join_url"] == "https://teams.example/join"
    _pa = client.me.events.by_event_id.return_value.patch.await_args
    assert _pa is not None
    patched = _pa.args[0]
    assert patched.is_online_meeting is True
    assert patched.online_meeting_provider is OnlineMeetingProviderType.TeamsForBusiness


def test_calendar_update_teams_false_removes(monkeypatch) -> None:
    updated = SimpleNamespace(
        id="evt-1",
        subject="Sync",
        start=None,
        end=None,
        is_all_day=False,
        is_organizer=True,
        location=None,
        organizer=None,
        response_status=None,
        online_meeting=None,
    )
    client = MagicMock()
    client.me.events.by_event_id.return_value.patch = AsyncMock(return_value=updated)
    monkeypatch.setattr("blumkin.skills.calendar_writes.create_graph_client", lambda _cfg: client)
    monkeypatch.setattr(
        "blumkin.skills.calendar_writes.load_config",
        lambda: SimpleNamespace(default_tz="America/New_York", client_id="x"),
    )
    from blumkin.skills.calendar_writes import calendar_update

    asyncio.run(calendar_update(event_id="evt-1", teams=False, tz_name="America/New_York"))
    _pa = client.me.events.by_event_id.return_value.patch.await_args
    assert _pa is not None
    patched = _pa.args[0]
    assert patched.is_online_meeting is False


def test_calendar_update_nothing_to_update_rejected(monkeypatch) -> None:
    monkeypatch.setattr(
        "blumkin.skills.calendar_writes.load_config",
        lambda: SimpleNamespace(default_tz="America/New_York", client_id="x"),
    )
    monkeypatch.setattr(
        "blumkin.skills.calendar_writes.create_graph_client", lambda _cfg: MagicMock()
    )
    from blumkin.skills.calendar_writes import calendar_update

    with pytest.raises(ValueError, match="nothing to update"):
        asyncio.run(calendar_update(event_id="evt-1", tz_name="America/New_York"))


def test_calendar_update_refetch_when_patch_returns_none(monkeypatch) -> None:
    fetched = SimpleNamespace(
        id="evt-1",
        subject="Sync",
        start=None,
        end=None,
        is_all_day=False,
        is_organizer=True,
        location=None,
        organizer=None,
        response_status=None,
        online_meeting=SimpleNamespace(join_url="https://teams.example/join"),
    )
    client = MagicMock()
    client.me.events.by_event_id.return_value.patch = AsyncMock(return_value=None)
    client.me.events.by_event_id.return_value.get = AsyncMock(return_value=fetched)
    monkeypatch.setattr("blumkin.skills.calendar_writes.create_graph_client", lambda _cfg: client)
    monkeypatch.setattr(
        "blumkin.skills.calendar_writes.load_config",
        lambda: SimpleNamespace(default_tz="America/New_York", client_id="x"),
    )
    from blumkin.skills.calendar_writes import calendar_update

    payload = asyncio.run(
        calendar_update(event_id="evt-1", subject="Sync", tz_name="America/New_York")
    )
    assert payload["event"]["id"] == "evt-1"
    client.me.events.by_event_id.return_value.get.assert_awaited_once()


def test_mail_draft_and_send_mocked(monkeypatch) -> None:
    draft = SimpleNamespace(id="draft-1", subject="Hi")
    client = MagicMock()
    client.me.messages.post = AsyncMock(return_value=draft)
    client.me.messages.by_message_id.return_value.send.post = AsyncMock(return_value=None)
    monkeypatch.setattr("blumkin.skills.mail.create_graph_client", lambda _cfg: client)
    monkeypatch.setattr(
        "blumkin.skills.mail.load_config",
        lambda: _mail_config(confirm_cooldown_seconds=0),
    )
    saved = asyncio.run(mail_draft(to="a@b.com", subject="Hi", body="Hello", body_type="text"))
    assert saved["draft"]["id"] == "draft-1"
    assert saved["draft"]["body_type"] == "text"
    post_await = client.me.messages.post.await_args
    assert post_await is not None
    posted = post_await.args[0]
    assert posted.subject == "Hi"
    assert posted.body.content == "Hello"
    assert posted.body.content_type == BodyType.Text
    assert posted.to_recipients[0].email_address.address == "a@b.com"
    # confirm_cooldown_seconds=0 (i_understand_the_risk) skips the deferred-delivery
    # hold entirely, so there is nothing for mail.cancel-send to undo.
    sent = asyncio.run(mail_send_draft(draft_id="draft-1"))
    assert sent == {"sent": "draft-1", "held_until": None}
    client.me.messages.by_message_id.assert_called_once_with("draft-1")
    client.me.messages.by_message_id.return_value.send.post.assert_awaited_once()


def test_mail_send_draft_holds_deferred_delivery_when_cooldown_positive(monkeypatch) -> None:
    call_order: list[str] = []

    async def _patch(*_args, **_kwargs):
        call_order.append("patch")

    async def _send_post(*_args, **_kwargs):
        call_order.append("send")

    client = MagicMock()
    client.me.messages.by_message_id.return_value.patch = AsyncMock(side_effect=_patch)
    client.me.messages.by_message_id.return_value.attachments.get = AsyncMock(
        return_value=SimpleNamespace(value=[])
    )
    client.me.messages.by_message_id.return_value.send.post = AsyncMock(side_effect=_send_post)
    monkeypatch.setattr("blumkin.skills.mail.create_graph_client", lambda _cfg: client)
    monkeypatch.setattr(
        "blumkin.skills.mail.load_config",
        lambda: _mail_config(confirm_cooldown_seconds=20),
    )
    sent = asyncio.run(mail_send_draft(draft_id="draft-1"))
    assert sent["sent"] == "draft-1"
    assert sent["held_until"] is not None
    # The Outbox hold must be set before send.post() runs - patching it after
    # Exchange has already dispatched the message would silently defeat the
    # whole deferred-delivery feature (issue #365).
    assert call_order == ["patch", "send"]
    patch_await = client.me.messages.by_message_id.return_value.patch.await_args
    assert patch_await is not None
    patched = patch_await.args[0]
    [prop] = patched.single_value_extended_properties
    assert prop.id == "SystemTime 0x3FEF"
    assert prop.value == sent["held_until"]
    # Pin the actual hold window against the wall clock (not just against the
    # same value _defer_delivery returned) - a broken deferral computation
    # (wrong sign, wrong units) must fail this test even though `held_until`
    # would still "match itself".
    held_at = datetime.strptime(prop.value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    expected = datetime.now(UTC) + timedelta(seconds=20)
    assert abs((held_at - expected).total_seconds()) < 5
    client.me.messages.by_message_id.return_value.send.post.assert_awaited_once()


def test_mail_send_draft_sends_anyway_when_deferred_delivery_patch_fails(monkeypatch) -> None:
    # The pre-send confirm-cooldown gate (issue #365) is the primary defense and
    # has already been satisfied by the time mail_send_draft runs - a mailbox
    # that rejects this extended property must not block an already-confirmed
    # send, it just means there is nothing for mail.cancel-send to undo.
    client = MagicMock()
    client.me.messages.by_message_id.return_value.patch = AsyncMock(side_effect=ODataError())
    client.me.messages.by_message_id.return_value.attachments.get = AsyncMock(
        return_value=SimpleNamespace(value=[])
    )
    client.me.messages.by_message_id.return_value.send.post = AsyncMock(return_value=None)
    monkeypatch.setattr("blumkin.skills.mail.create_graph_client", lambda _cfg: client)
    monkeypatch.setattr(
        "blumkin.skills.mail.load_config",
        lambda: _mail_config(confirm_cooldown_seconds=20),
    )
    sent = asyncio.run(mail_send_draft(draft_id="draft-1"))
    assert sent == {"sent": "draft-1", "held_until": None}
    client.me.messages.by_message_id.return_value.send.post.assert_awaited_once()


def test_mail_draft_unescapes_html_entities_in_subject(monkeypatch) -> None:
    # An MCP caller composing subject + HTML body together sometimes HTML-escapes
    # the subject too, out of habit - subject is a plain header, never rendered as
    # HTML, so the recipient would otherwise see a literal "&amp;" in Outlook.
    draft = SimpleNamespace(id="draft-1", subject="Q3 & Q4 Plans")
    client = MagicMock()
    client.me.messages.post = AsyncMock(return_value=draft)
    monkeypatch.setattr("blumkin.skills.mail.create_graph_client", lambda _cfg: client)
    monkeypatch.setattr(
        "blumkin.skills.mail.load_config",
        lambda: _mail_config(),
    )
    saved = asyncio.run(
        mail_draft(to="a@b.com", subject="Q3 &amp; Q4 Plans", body="Hello", body_type="text")
    )
    post_await = client.me.messages.post.await_args
    assert post_await is not None
    assert post_await.args[0].subject == "Q3 & Q4 Plans"
    assert saved["draft"]["id"] == "draft-1"


def test_mail_draft_subject_preserves_a_legacy_entity_without_a_semicolon(monkeypatch) -> None:
    # Review follow-up on #252: html.unescape also resolves ~150 legacy HTML4 names
    # that are valid *without* a trailing ";" (&copy, &amp, ...). Only well-formed,
    # ";"-terminated entities should be touched, or an ordinary pasted query string
    # like "...?n=1&copy=2" would be silently mangled to "...?n=1\xa92".
    draft = SimpleNamespace(id="draft-1", subject="link")
    client = MagicMock()
    client.me.messages.post = AsyncMock(return_value=draft)
    monkeypatch.setattr("blumkin.skills.mail.create_graph_client", lambda _cfg: client)
    monkeypatch.setattr(
        "blumkin.skills.mail.load_config",
        lambda: _mail_config(),
    )
    asyncio.run(
        mail_draft(
            to="a@b.com",
            subject="New link: https://x.io/a?n=1&copy=2",
            body="hi",
            body_type="text",
        )
    )
    post_await = client.me.messages.post.await_args
    assert post_await is not None
    assert post_await.args[0].subject == "New link: https://x.io/a?n=1&copy=2"


def test_mail_draft_rejects_a_subject_that_is_only_entities(monkeypatch) -> None:
    # Review follow-up on #252: the "--subject is required" check ran on the raw
    # value before un-escaping, so "&nbsp;" (whitespace once decoded) slipped
    # through and would have posted an empty Subject header.
    monkeypatch.setattr(
        "blumkin.skills.mail.load_config",
        lambda: _mail_config(),
    )
    with pytest.raises(ValueError, match="--subject is required"):
        asyncio.run(mail_draft(to="a@b.com", subject="&nbsp;", body="hi", body_type="text"))


def test_mail_draft_strips_crlf_produced_by_numeric_entities(monkeypatch) -> None:
    # Review follow-up on #252 (security): html.unescape resolves numeric character
    # references too, including &#13;/&#10; (CR/LF). A subject was only stripped at
    # its ends, so an interior pair would have survived into the Subject header -
    # either a crash (the email package rejects CR/LF in a header value) or, on a
    # layer that tolerates it, MIME header injection.
    draft = SimpleNamespace(id="draft-1", subject="HiBcc: attacker@example.com")
    client = MagicMock()
    client.me.messages.post = AsyncMock(return_value=draft)
    monkeypatch.setattr("blumkin.skills.mail.create_graph_client", lambda _cfg: client)
    monkeypatch.setattr(
        "blumkin.skills.mail.load_config",
        lambda: _mail_config(),
    )
    asyncio.run(
        mail_draft(
            to="a@b.com",
            subject="Hi&#13;&#10;Bcc: attacker@example.com",
            body="hi",
            body_type="text",
        )
    )
    post_await = client.me.messages.post.await_args
    assert post_await is not None
    assert post_await.args[0].subject == "HiBcc: attacker@example.com"
    assert "\r" not in post_await.args[0].subject
    assert "\n" not in post_await.args[0].subject


def test_mail_draft_html_and_body_file(tmp_path, monkeypatch) -> None:
    draft = SimpleNamespace(id="draft-html", subject="Html")
    client = MagicMock()
    client.me.messages.post = AsyncMock(return_value=draft)
    monkeypatch.setattr("blumkin.skills.mail.create_graph_client", lambda _cfg: client)
    monkeypatch.setattr(
        "blumkin.skills.mail.load_config",
        lambda: _mail_config(),
    )
    saved = asyncio.run(
        mail_draft(to="a@b.com", subject="Html", body="<p>Hi</p>", body_type="html")
    )
    assert saved["draft"]["body_type"] == "html"
    post_await = client.me.messages.post.await_args
    assert post_await is not None
    posted = post_await.args[0]
    assert posted.body.content_type == BodyType.Html
    assert posted.body.content == _W + "<p>Hi</p></div>"

    path = tmp_path / "message.html"
    path.write_text("<h1>File</h1>", encoding="utf-8")
    asyncio.run(
        mail_draft(
            to="a@b.com",
            subject="File",
            body_file=str(path),
            body_type="html",
        )
    )
    file_await = client.me.messages.post.await_args
    assert file_await is not None
    posted_file = file_await.args[0]
    assert posted_file.body.content == _W + "<h1>File</h1></div>"
    assert posted_file.body.content_type == BodyType.Html

    text_path = tmp_path / "message.txt"
    text_path.write_text("plain file body", encoding="utf-8")
    asyncio.run(
        mail_draft(
            to="a@b.com",
            subject="TextFile",
            body_file=str(text_path),
            body_type="text",
        )
    )
    text_await = client.me.messages.post.await_args
    assert text_await is not None
    posted_text = text_await.args[0]
    assert posted_text.body.content == "plain file body"
    assert posted_text.body.content_type == BodyType.Text


def test_mail_cancel_send_mocked(monkeypatch) -> None:
    client = MagicMock()
    outbox = client.me.mail_folders.by_mail_folder_id.return_value.messages
    outbox.by_message_id.return_value.delete = AsyncMock(return_value=None)
    monkeypatch.setattr("blumkin.skills.mail.create_graph_client", lambda _cfg: client)
    monkeypatch.setattr(
        "blumkin.skills.mail.load_config",
        lambda: _mail_config(),
    )
    payload = asyncio.run(mail_cancel_send(message_id="msg-1"))
    assert payload == {"cancelled": "msg-1"}
    client.me.mail_folders.by_mail_folder_id.assert_called_with("outbox")
    outbox.by_message_id.assert_called_with("msg-1")
    outbox.by_message_id.return_value.delete.assert_awaited_once()
    assert format_cancel_send_human(payload) == [
        "Send cancelled: 'msg-1' (message removed from Outbox unsent)"
    ]


def test_mail_cancel_send_404s_once_already_delivered(monkeypatch) -> None:
    # Once the hold window elapses, Exchange delivers the message and moves it
    # out of Outbox - this must 404 rather than fall back to deleting the
    # now-delivered copy from Sent Items and falsely reporting "cancelled".
    error = ODataError()
    error.response_status_code = 404
    error.error = MainError(code="ErrorItemNotFound", message="not found")
    client = MagicMock()
    outbox = client.me.mail_folders.by_mail_folder_id.return_value.messages
    outbox.by_message_id.return_value.delete = AsyncMock(side_effect=error)
    monkeypatch.setattr("blumkin.skills.mail.create_graph_client", lambda _cfg: client)
    monkeypatch.setattr(
        "blumkin.skills.mail.load_config",
        lambda: _mail_config(),
    )
    with pytest.raises(MailMessageNotFoundError, match="not found"):
        asyncio.run(mail_cancel_send(message_id="msg-1"))


def test_mail_delete_draft_mocked(monkeypatch) -> None:
    existing = SimpleNamespace(id="draft-1", is_draft=True)
    client = MagicMock()
    client.me.messages.by_message_id.return_value.get = AsyncMock(return_value=existing)
    client.me.messages.by_message_id.return_value.delete = AsyncMock(return_value=None)
    monkeypatch.setattr("blumkin.skills.mail.create_graph_client", lambda _cfg: client)
    monkeypatch.setattr(
        "blumkin.skills.mail.load_config",
        lambda: _mail_config(),
    )
    payload = asyncio.run(mail_delete_draft(draft_id="draft-1"))
    assert payload == {"deleted": "draft-1"}
    client.me.messages.by_message_id.assert_called_with("draft-1")
    client.me.messages.by_message_id.return_value.delete.assert_awaited_once()


def test_mail_delete_draft_rejects_non_draft(monkeypatch) -> None:
    existing = SimpleNamespace(id="msg-1", is_draft=False)
    client = MagicMock()
    client.me.messages.by_message_id.return_value.get = AsyncMock(return_value=existing)
    monkeypatch.setattr("blumkin.skills.mail.create_graph_client", lambda _cfg: client)
    monkeypatch.setattr(
        "blumkin.skills.mail.load_config",
        lambda: _mail_config(),
    )
    with pytest.raises(MailDraftNotFoundError, match="not a draft"):
        asyncio.run(mail_delete_draft(draft_id="msg-1"))
    client.me.messages.by_message_id.return_value.delete.assert_not_called()


def test_resolve_mail_body_mutual_exclusion() -> None:
    with pytest.raises(ValueError, match="exactly one"):
        resolve_mail_body(body=None, body_file=None)
    with pytest.raises(ValueError, match="exactly one"):
        resolve_mail_body(body="x", body_file="y")
    with pytest.raises(ValueError, match="body-type"):
        resolve_mail_body(body="x", body_type="richtext")


def test_resolve_mail_body_oserror_propagates(tmp_path, monkeypatch) -> None:
    path = tmp_path / "client_id.txt"
    path.write_text("x", encoding="utf-8")

    def _boom(self, *args, **kwargs):  # noqa: ANN001
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(type(path), "read_text", _boom)
    with pytest.raises(MailBodyFileError, match="cannot read --body-file"):
        resolve_mail_body(body_file=str(path))


def test_resolve_mail_body_unicode_decode_error(tmp_path) -> None:
    path = tmp_path / "binary.bin"
    path.write_bytes(b"\xff\xfe not utf-8")
    with pytest.raises(MailBodyFileError, match="cannot read --body-file"):
        resolve_mail_body(body_file=str(path))


def test_mail_update_draft_mocked(monkeypatch) -> None:
    existing = SimpleNamespace(
        id="draft-1",
        is_draft=True,
        subject="Old",
        body=SimpleNamespace(content_type=BodyType.Text, content="old"),
        to_recipients=[SimpleNamespace(email_address=SimpleNamespace(address="a@b.com"))],
    )
    patched = SimpleNamespace(
        id="draft-1",
        is_draft=True,
        subject="New",
        body=SimpleNamespace(content_type=BodyType.Html, content="<p>new</p>"),
        to_recipients=[SimpleNamespace(email_address=SimpleNamespace(address="a@b.com"))],
    )
    client = MagicMock()
    client.me.messages.by_message_id.return_value.get = AsyncMock(return_value=existing)
    client.me.messages.by_message_id.return_value.patch = AsyncMock(return_value=patched)
    client.me.messages.by_message_id.return_value.attachments.get = AsyncMock(
        return_value=SimpleNamespace(value=[])
    )
    monkeypatch.setattr("blumkin.skills.mail.create_graph_client", lambda _cfg: client)
    monkeypatch.setattr(
        "blumkin.skills.mail.load_config",
        lambda: _mail_config(),
    )
    payload = asyncio.run(
        mail_update_draft(
            draft_id="draft-1",
            subject="New",
            body="<p>new</p>",
            body_type="html",
        )
    )
    assert payload["draft"]["subject"] == "New"
    assert payload["draft"]["body_type"] == "html"
    patch_await = client.me.messages.by_message_id.return_value.patch.await_args
    assert patch_await is not None
    posted = patch_await.args[0]
    assert posted.subject == "New"
    assert posted.body.content_type == BodyType.Html
    assert posted.body.content == _W + "<p>new</p></div>"
    assert posted.to_recipients is None
    writer = JsonSerializationWriter()
    posted.serialize(writer)
    wire = json.loads(writer.get_serialized_content())
    assert "subject" in wire
    assert "body" in wire
    assert "toRecipients" not in wire
    assert "ccRecipients" not in wire


def test_mail_update_draft_requires_at_least_one_field() -> None:
    with pytest.raises(ValueError, match="at least one"):
        asyncio.run(mail_update_draft(draft_id="draft-1"))


def test_mail_update_draft_rejects_empty_body(monkeypatch) -> None:
    existing = SimpleNamespace(
        id="draft-1",
        is_draft=True,
        subject="Old",
        body=SimpleNamespace(content_type=BodyType.Text, content="old"),
        to_recipients=[],
    )
    client = MagicMock()
    client.me.messages.by_message_id.return_value.get = AsyncMock(return_value=existing)
    monkeypatch.setattr("blumkin.skills.mail.create_graph_client", lambda _cfg: client)
    monkeypatch.setattr(
        "blumkin.skills.mail.load_config",
        lambda: _mail_config(),
    )
    with pytest.raises(ValueError, match="non-empty"):
        asyncio.run(mail_update_draft(draft_id="draft-1", body=""))
    with pytest.raises(ValueError, match="non-empty"):
        asyncio.run(mail_update_draft(draft_id="draft-1", body="   "))


def test_mail_update_draft_subject_only(monkeypatch) -> None:
    existing = SimpleNamespace(
        id="draft-1",
        is_draft=True,
        subject="Old",
        body=SimpleNamespace(content_type=BodyType.Html, content="<p>old</p>"),
        to_recipients=[SimpleNamespace(email_address=SimpleNamespace(address="a@b.com"))],
    )
    patched = SimpleNamespace(
        id="draft-1",
        is_draft=True,
        subject="OnlySubject",
        body=existing.body,
        to_recipients=existing.to_recipients,
    )
    client = MagicMock()
    client.me.messages.by_message_id.return_value.get = AsyncMock(return_value=existing)
    client.me.messages.by_message_id.return_value.patch = AsyncMock(return_value=patched)
    client.me.messages.by_message_id.return_value.attachments.get = AsyncMock(
        return_value=SimpleNamespace(value=[])
    )
    monkeypatch.setattr("blumkin.skills.mail.create_graph_client", lambda _cfg: client)
    monkeypatch.setattr(
        "blumkin.skills.mail.load_config",
        lambda: _mail_config(),
    )
    payload = asyncio.run(mail_update_draft(draft_id="draft-1", subject="OnlySubject"))
    assert payload["draft"]["to"] == "a@b.com"
    assert payload["draft"]["body_type"] == "html"
    assert payload["draft"]["subject"] == "OnlySubject"
    patch_await = client.me.messages.by_message_id.return_value.patch.await_args
    assert patch_await is not None
    posted = patch_await.args[0]
    assert posted.subject == "OnlySubject"
    assert posted.body is None
    assert posted.to_recipients is None
    writer = JsonSerializationWriter()
    posted.serialize(writer)
    wire = json.loads(writer.get_serialized_content())
    assert set(wire) <= {"@odata.type", "subject"}
    assert wire["subject"] == "OnlySubject"


def test_mail_update_draft_unescapes_html_entities_in_subject(monkeypatch) -> None:
    existing = SimpleNamespace(
        id="draft-1",
        is_draft=True,
        subject="Old",
        body=SimpleNamespace(content_type=BodyType.Text, content="old"),
        to_recipients=[],
    )
    patched = SimpleNamespace(
        id="draft-1",
        is_draft=True,
        subject="Q3 & Q4 Plans",
        body=existing.body,
        to_recipients=existing.to_recipients,
    )
    client = MagicMock()
    client.me.messages.by_message_id.return_value.get = AsyncMock(return_value=existing)
    client.me.messages.by_message_id.return_value.patch = AsyncMock(return_value=patched)
    client.me.messages.by_message_id.return_value.attachments.get = AsyncMock(
        return_value=SimpleNamespace(value=[])
    )
    monkeypatch.setattr("blumkin.skills.mail.create_graph_client", lambda _cfg: client)
    monkeypatch.setattr(
        "blumkin.skills.mail.load_config",
        lambda: _mail_config(),
    )
    asyncio.run(mail_update_draft(draft_id="draft-1", subject="Q3 &amp; Q4 Plans"))
    patch_await = client.me.messages.by_message_id.return_value.patch.await_args
    assert patch_await is not None
    assert patch_await.args[0].subject == "Q3 & Q4 Plans"


def test_mail_update_draft_rejects_a_subject_that_is_only_entities(monkeypatch) -> None:
    existing = SimpleNamespace(
        id="draft-1",
        is_draft=True,
        subject="Old",
        body=SimpleNamespace(content_type=BodyType.Text, content="old"),
        to_recipients=[],
    )
    client = MagicMock()
    client.me.messages.by_message_id.return_value.get = AsyncMock(return_value=existing)
    monkeypatch.setattr("blumkin.skills.mail.create_graph_client", lambda _cfg: client)
    monkeypatch.setattr(
        "blumkin.skills.mail.load_config",
        lambda: _mail_config(),
    )
    with pytest.raises(ValueError, match="non-empty"):
        asyncio.run(mail_update_draft(draft_id="draft-1", subject="&nbsp;"))


def test_mail_update_draft_body_file(tmp_path, monkeypatch) -> None:
    existing = SimpleNamespace(
        id="draft-1",
        is_draft=True,
        subject="Old",
        body=SimpleNamespace(content_type=BodyType.Text, content="old"),
        to_recipients=[],
    )
    path = tmp_path / "upd.html"
    path.write_text("<p>from file</p>", encoding="utf-8")
    patched = SimpleNamespace(
        id="draft-1",
        is_draft=True,
        subject="Old",
        body=SimpleNamespace(content_type=BodyType.Html, content="<p>from file</p>"),
        to_recipients=[],
    )
    client = MagicMock()
    client.me.messages.by_message_id.return_value.get = AsyncMock(return_value=existing)
    client.me.messages.by_message_id.return_value.patch = AsyncMock(return_value=patched)
    client.me.messages.by_message_id.return_value.attachments.get = AsyncMock(
        return_value=SimpleNamespace(value=[])
    )
    monkeypatch.setattr("blumkin.skills.mail.create_graph_client", lambda _cfg: client)
    monkeypatch.setattr(
        "blumkin.skills.mail.load_config",
        lambda: _mail_config(),
    )
    payload = asyncio.run(
        mail_update_draft(draft_id="draft-1", body_file=str(path), body_type="html")
    )
    assert payload["draft"]["body_type"] == "html"
    patch_await = client.me.messages.by_message_id.return_value.patch.await_args
    assert patch_await is not None
    posted = patch_await.args[0]
    assert posted.body.content == _W + "<p>from file</p></div>"
    assert posted.body.content_type == BodyType.Html
    empty = tmp_path / "empty.txt"
    empty.write_text("   ", encoding="utf-8")
    with pytest.raises(ValueError, match="non-empty"):
        asyncio.run(mail_update_draft(draft_id="draft-1", body_file=str(empty)))


def test_mail_update_draft_refetches_when_patch_returns_none(monkeypatch) -> None:
    existing = SimpleNamespace(
        id="draft-1",
        is_draft=True,
        subject="Old",
        body=SimpleNamespace(content_type=BodyType.Text, content="old"),
        to_recipients=[SimpleNamespace(email_address=SimpleNamespace(address="a@b.com"))],
    )
    after = SimpleNamespace(
        id="draft-1",
        is_draft=True,
        subject="New",
        body=existing.body,
        to_recipients=existing.to_recipients,
    )
    client = MagicMock()
    client.me.messages.by_message_id.return_value.get = AsyncMock(
        side_effect=[existing, SimpleNamespace(internet_message_headers=[]), after]
    )
    client.me.messages.by_message_id.return_value.patch = AsyncMock(return_value=None)
    client.me.messages.by_message_id.return_value.attachments.get = AsyncMock(
        return_value=SimpleNamespace(value=[])
    )
    monkeypatch.setattr("blumkin.skills.mail.create_graph_client", lambda _cfg: client)
    monkeypatch.setattr(
        "blumkin.skills.mail.load_config",
        lambda: _mail_config(),
    )
    payload = asyncio.run(mail_update_draft(draft_id="draft-1", subject="New"))
    assert payload["draft"]["subject"] == "New"
    # draft, its reply headers (a subject change checks the thread), then the post-PATCH refetch
    assert client.me.messages.by_message_id.return_value.get.await_count == 3


def test_mail_update_draft_errors_when_patch_and_refetch_empty(monkeypatch) -> None:
    existing = SimpleNamespace(
        id="draft-1",
        is_draft=True,
        subject="Old",
        body=None,
        to_recipients=[],
    )
    client = MagicMock()
    client.me.messages.by_message_id.return_value.get = AsyncMock(
        side_effect=[existing, SimpleNamespace(internet_message_headers=[]), None]
    )
    client.me.messages.by_message_id.return_value.patch = AsyncMock(return_value=None)
    client.me.messages.by_message_id.return_value.attachments.get = AsyncMock(
        return_value=SimpleNamespace(value=[])
    )
    monkeypatch.setattr("blumkin.skills.mail.create_graph_client", lambda _cfg: client)
    monkeypatch.setattr(
        "blumkin.skills.mail.load_config",
        lambda: _mail_config(),
    )
    with pytest.raises(RuntimeError, match="no message after update-draft"):
        asyncio.run(mail_update_draft(draft_id="draft-1", subject="New"))


def test_mail_update_draft_to_only(monkeypatch) -> None:
    existing = SimpleNamespace(
        id="draft-1",
        is_draft=True,
        subject="Old",
        body=SimpleNamespace(content_type=BodyType.Text, content="old"),
        to_recipients=[SimpleNamespace(email_address=SimpleNamespace(address="a@b.com"))],
    )
    patched = SimpleNamespace(
        id="draft-1",
        is_draft=True,
        subject="Old",
        body=existing.body,
        to_recipients=[SimpleNamespace(email_address=SimpleNamespace(address="c@d.com"))],
    )
    client = MagicMock()
    client.me.messages.by_message_id.return_value.get = AsyncMock(return_value=existing)
    client.me.messages.by_message_id.return_value.patch = AsyncMock(return_value=patched)
    client.me.messages.by_message_id.return_value.attachments.get = AsyncMock(
        return_value=SimpleNamespace(value=[])
    )
    monkeypatch.setattr("blumkin.skills.mail.create_graph_client", lambda _cfg: client)
    monkeypatch.setattr(
        "blumkin.skills.mail.load_config",
        lambda: _mail_config(),
    )
    payload = asyncio.run(mail_update_draft(draft_id="draft-1", to="c@d.com"))
    assert payload["draft"]["to"] == "c@d.com"
    patch_await = client.me.messages.by_message_id.return_value.patch.await_args
    assert patch_await is not None
    posted = patch_await.args[0]
    assert posted.subject is None
    assert posted.body is None
    assert len(posted.to_recipients) == 1
    assert posted.to_recipients[0].email_address.address == "c@d.com"


def test_mail_update_draft_replaces_to_when_multiple_recipients(monkeypatch) -> None:
    existing = SimpleNamespace(
        id="draft-1",
        is_draft=True,
        subject="Old",
        body=None,
        to_recipients=[
            SimpleNamespace(email_address=SimpleNamespace(address="a@b.com")),
            SimpleNamespace(email_address=SimpleNamespace(address="c@d.com")),
        ],
        cc_recipients=[],
        bcc_recipients=[],
    )
    patched = SimpleNamespace(
        id="draft-1",
        is_draft=True,
        subject="Old",
        body=None,
        to_recipients=[SimpleNamespace(email_address=SimpleNamespace(address="e@f.com"))],
        cc_recipients=[],
        bcc_recipients=[],
    )
    client = MagicMock()
    client.me.messages.by_message_id.return_value.get = AsyncMock(return_value=existing)
    client.me.messages.by_message_id.return_value.patch = AsyncMock(return_value=patched)
    client.me.messages.by_message_id.return_value.attachments.get = AsyncMock(
        return_value=SimpleNamespace(value=[])
    )
    monkeypatch.setattr("blumkin.skills.mail.create_graph_client", lambda _cfg: client)
    monkeypatch.setattr(
        "blumkin.skills.mail.load_config",
        lambda: _mail_config(),
    )
    payload = asyncio.run(mail_update_draft(draft_id="draft-1", to="e@f.com"))
    assert payload["draft"]["to"] == "e@f.com"
    patch_await = client.me.messages.by_message_id.return_value.patch.await_args
    assert patch_await is not None
    posted = patch_await.args[0]
    assert len(posted.to_recipients) == 1
    assert posted.to_recipients[0].email_address.address == "e@f.com"


def test_mail_update_draft_rejects_non_draft(monkeypatch) -> None:
    existing = SimpleNamespace(
        id="msg-1",
        is_draft=False,
        subject="Sent",
        body=None,
        to_recipients=[],
    )
    client = MagicMock()
    client.me.messages.by_message_id.return_value.get = AsyncMock(return_value=existing)
    monkeypatch.setattr("blumkin.skills.mail.create_graph_client", lambda _cfg: client)
    monkeypatch.setattr(
        "blumkin.skills.mail.load_config",
        lambda: _mail_config(),
    )
    with pytest.raises(MailDraftNotFoundError, match="not a draft"):
        asyncio.run(mail_update_draft(draft_id="msg-1", subject="Nope"))


def test_mail_update_draft_message_not_found(monkeypatch) -> None:
    client = MagicMock()
    client.me.messages.by_message_id.return_value.get = AsyncMock(return_value=None)
    monkeypatch.setattr("blumkin.skills.mail.create_graph_client", lambda _cfg: client)
    monkeypatch.setattr(
        "blumkin.skills.mail.load_config",
        lambda: _mail_config(),
    )
    with pytest.raises(MailDraftNotFoundError, match="message not found"):
        asyncio.run(mail_update_draft(draft_id="missing", subject="x"))


def test_write_formatters_human() -> None:
    assert any("evt-1" in line for line in format_rsvp_human({"accepted": ["evt-1"], "count": 1}))
    assert any("evt-9" in line for line in format_cancel_human({"cancelled": "evt-9"}))
    create_lines = format_create_human(
        {
            "event": {
                "end": "2026-08-26T11:30",
                "id": "evt-new",
                "online_join_url": "https://teams.example/join",
                "start": "2026-08-26T11:00",
                "subject": "Sync",
            }
        }
    )
    assert any("evt-new" in line for line in create_lines)
    assert any("teams.example" in line for line in create_lines)
    update_lines = format_update_human(
        {
            "event": {
                "id": "evt-upd",
                "online_join_url": "https://teams.example/join",
                "subject": "Sync",
            }
        }
    )
    assert any("evt-upd" in line for line in update_lines)
    assert any("teams.example" in line for line in update_lines)
    draft_lines = format_draft_human({"draft": {"id": "draft-1", "subject": "Hi", "to": "a@b.com"}})
    assert any("draft-1" in line for line in draft_lines)
    assert any("a@b.com" in line for line in draft_lines)
    assert any("draft-1" in line for line in format_send_draft_human({"sent": "draft-1"}))
    assert any("draft-1" in line for line in format_delete_draft_human({"deleted": "draft-1"}))
