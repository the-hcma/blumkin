"""`mail search` polish: a forgiving --since, honest --fields text, full to/cc (#934)."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from blumkin.skills import mail
from blumkin.skills.calendar import parse_local_datetime
from blumkin.skills.dispatch import _filter_fields


def test_a_bad_value_lists_the_accepted_forms() -> None:
    with pytest.raises(ValueError) as caught:
        parse_local_datetime("tomorrow-ish", _NY)
    text = str(caught.value)
    assert "YYYY-MM-DD" in text and "HH:MM" in text and "'tomorrow-ish'" in text
    assert "isoformat" not in text


def test_a_gmail_item_carries_every_to_and_cc_address() -> None:
    from blumkin.providers.google import mail as gmail

    msg = {
        "id": "g1",
        "payload": {
            "headers": [
                {"name": "To", "value": "Ann <ann@example.com>, bob@example.com"},
                {"name": "Cc", "value": "Cy <cy@example.com>"},
                {"name": "From", "value": "Dee <dee@example.com>"},
                {"name": "Subject", "value": "s"},
            ]
        },
    }
    item = gmail._message_to_dict(msg)
    assert [p["email"] for p in item["to"]] == ["ann@example.com", "bob@example.com"]
    assert [p["email"] for p in item["cc"]] == ["cy@example.com"]
    assert item["to_email"] == "ann@example.com"


def test_a_space_between_date_and_time_is_accepted() -> None:
    assert parse_local_datetime("2026-12-10 10:00", _NY) == datetime(
        2026, 12, 10, 10, 0, tzinfo=_NY
    )
    assert parse_local_datetime("2026-12-10 9:05:30", _NY) == datetime(
        2026, 12, 10, 9, 5, 30, tzinfo=_NY
    )


def test_every_to_and_cc_recipient_is_offered() -> None:
    item = mail._message_to_dict(_message())
    assert [p["email"] for p in item["to"]] == ["to1@example.com", "to2@example.com"]
    assert [p["email"] for p in item["cc"]] == ["cc1@example.com", "cc2@example.com"]
    assert item["to_email"] == "to1@example.com"


@pytest.mark.parametrize(
    "formatter", [mail.format_search_human, mail.format_list_human, mail.format_inbox_human]
)
def test_text_output_prints_only_the_requested_fields(formatter) -> None:
    payload = {
        "fields": ["id", "to"],
        "folder": "inbox",
        "items": [{"id": "m1", "to": [{"email": "a@example.com", "name": None}]}],
        "query": "q",
        "top": 5,
    }
    text = "\n".join(formatter(payload))
    assert "id: m1; to: a@example.com" in text
    for placeholder in ("(no date)", "(unknown)", "(no subject)", "[?]"):
        assert placeholder not in text


def test_the_gmail_list_fetch_asks_for_the_cc_header() -> None:
    from blumkin.providers.google import mail as gmail

    assert "Cc" in gmail._LIST_HEADERS


def test_the_graph_list_select_asks_for_cc_recipients() -> None:
    assert "ccRecipients" in mail._MESSAGE_LIST_SELECT_FIELDS
    assert "ccRecipients" in mail._MESSAGE_LIST_SELECT_FIELDS_WITHOUT_MEETING_TYPE


def test_the_graph_new_mail_select_asks_for_to_and_cc() -> None:
    assert {"toRecipients", "ccRecipients"} <= set(mail._DELTA_SELECT)


def test_the_other_forms_still_parse() -> None:
    assert parse_local_datetime("2026-12-10", _NY) == datetime(2026, 12, 10, tzinfo=_NY)
    assert parse_local_datetime("2026-12-10T10:00", _NY) == datetime(2026, 12, 10, 10, tzinfo=_NY)
    assert parse_local_datetime("2026-12-10T15:00:00Z", _NY).hour == 10


def test_thread_text_output_prints_only_the_requested_fields() -> None:
    payload = {
        "conversation_id": "c1",
        "fields": ["id", "cc"],
        "items": [{"id": "m1", "cc": [{"email": "cy@example.com", "name": None}]}],
    }
    text = "\n".join(mail.format_thread_human(payload))
    assert "id: m1; cc: cy@example.com" in text
    assert "(no date)" not in text and "(unknown)" not in text


def test_to_and_cc_survive_fields_narrowing() -> None:
    items = [mail._message_to_dict(_message())]
    narrowed = _filter_fields({"items": items}, ["id", "to", "cc"])
    assert set(narrowed["items"][0]) == {"id", "to", "cc"}
    assert narrowed["fields"] == ["id", "to", "cc"]


def test_without_fields_the_usual_line_is_unchanged() -> None:
    payload = {
        "items": [
            {"from_name": "Ann", "received": "2026-12-10T10:00:00", "subject": "Hi", "folder": "F"}
        ],
        "query": "q",
    }
    assert mail.format_search_human(payload)[1] == "  • 2026-12-10T10:00:00 — Ann: Hi  [F]"


_NY = ZoneInfo("America/New_York")


def _address(address: str, name: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(email_address=SimpleNamespace(address=address, name=name))


def _message(**overrides: object) -> SimpleNamespace:
    base = {
        "body": None,
        "body_preview": "p",
        "cc_recipients": [_address("cc1@example.com", "Cc One"), _address("cc2@example.com")],
        "conversation_id": "c1",
        "created_date_time": None,
        "from_": _address("from@example.com", "From"),
        "has_attachments": False,
        "id": "m1",
        "importance": None,
        "is_read": True,
        "parent_folder_id": None,
        "received_date_time": None,
        "sent_date_time": None,
        "subject": "s",
        "to_recipients": [_address("to1@example.com", "To One"), _address("to2@example.com")],
    }
    return SimpleNamespace(**{**base, **overrides})
