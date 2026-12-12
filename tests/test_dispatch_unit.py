"""Unit coverage for ``blumkin.skills.dispatch.run_skill`` (the shared execution path)."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from blumkin.compose_state import record_composed, seconds_since_composed
from blumkin.config import load_config
from blumkin.providers.kind import ProviderKind
from blumkin.read_state import _key, record_read
from blumkin.skills.dispatch import run_skill, skill_method_name
from blumkin.skills.errors import (
    ConsentRequiredError,
    EmitCooldownError,
    FreshnessRequiredError,
    ScopeAddonDisabledError,
)

_MS = SimpleNamespace(
    account_type="organizational",
    default_tz="UTC",
    provider=ProviderKind.MICROSOFT,
    wo1162425_scopes=True,
)
_MS_NO_ADDON = SimpleNamespace(
    account_type="organizational",
    default_tz="UTC",
    provider=ProviderKind.MICROSOFT,
    wo1162425_scopes=False,
)
_MS_PERSONAL = SimpleNamespace(
    account_type="personal",
    default_tz="UTC",
    provider=ProviderKind.MICROSOFT,
    wo1162425_scopes=True,
)
_GOOGLE = SimpleNamespace(
    account_type="organizational",
    default_tz="UTC",
    provider=ProviderKind.GOOGLE,
    wo1162425_scopes=False,
)


@pytest.fixture(autouse=True)
def _no_booking_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests are about the gates and the argument mapping; the booking guard (#716) has
    its own tests in test_booking_guard_unit.py."""
    monkeypatch.setattr("blumkin.skills.dispatch.check_booking", AsyncMock(return_value=None))


def _provider(*methods: str) -> SimpleNamespace:
    return SimpleNamespace(**{name: AsyncMock(return_value={"ok": True}) for name in methods})


def _run(skill_id: str, args: dict[str, Any], *, config: Any = _MS, provider: Any) -> None:
    asyncio.run(run_skill(skill_id, args, config=config, provider=provider))


def _run_payload(
    skill_id: str, args: dict[str, Any], *, config: Any = _MS, provider: Any
) -> dict[str, Any]:
    return asyncio.run(run_skill(skill_id, args, config=config, provider=provider))


def test_method_name_resolution_including_overrides() -> None:
    assert skill_method_name("calendar.today") == "calendar_today"
    assert skill_method_name("mail.auto-reply") == "mail_auto_reply"
    assert skill_method_name("chat.attachments") == "chat_attachments_list"
    assert skill_method_name("mail.attachments") == "mail_attachments_list"


def test_param_rename_and_tz_name() -> None:
    prov = _provider("calendar_today")
    _run("calendar.today", {"date": "2026-09-10", "tz": "America/New_York"}, provider=prov)
    kwargs = prov.calendar_today.await_args.kwargs
    assert kwargs == {"day": date(2026, 9, 10), "tz_name": "America/New_York"}


def test_calendar_view_folds_from_to_into_a_midnight_range() -> None:
    prov = _provider("calendar_view")
    _run("calendar.view", {"from": "2026-09-01", "to": "2026-09-08", "tz": "UTC"}, provider=prov)
    kwargs = prov.calendar_view.await_args.kwargs
    assert kwargs["start"] == datetime(2026, 9, 1, tzinfo=kwargs["start"].tzinfo)
    assert kwargs["end"] == datetime(2026, 9, 8, tzinfo=kwargs["end"].tzinfo)
    assert "tz" not in kwargs and "tz_name" not in kwargs


def test_mail_list_since_is_tz_aware_only_when_present() -> None:
    prov = _provider("mail_list")
    _run("mail.list", {"from": "dana", "since": "2026-09-01T09:00", "tz": "UTC"}, provider=prov)
    kwargs = prov.mail_list.await_args.kwargs
    assert kwargs["sender"] == "dana"
    assert isinstance(kwargs["since"], datetime) and kwargs["since"].tzinfo is not None
    assert "until" not in kwargs


def test_mail_draft_attach_is_a_list_of_whole_paths_not_characters() -> None:
    # Regression for issue #250: an MCP client may send a single path as a bare
    # string rather than a one-element array. Without `multiple: True` on the
    # `--attach` spec, `_coerce` passed that string straight through, and
    # `mail_draft` iterated it character by character.
    prov = _provider("mail_draft")
    _run(
        "mail.draft",
        {"to": ["a@x.com"], "subject": "s", "attach": "/tmp/report.pdf"},
        provider=prov,
    )
    kwargs = prov.mail_draft.await_args.kwargs
    assert kwargs["attach"] == ["/tmp/report.pdf"]


def test_mail_update_draft_attach_is_a_list_of_whole_paths_not_characters() -> None:
    prov = _provider("mail_update_draft")
    _run(
        "mail.update-draft",
        {"id": "m1", "attach": "/tmp/report.pdf"},
        provider=prov,
    )
    kwargs = prov.mail_update_draft.await_args.kwargs
    assert kwargs["attach"] == ["/tmp/report.pdf"]


def test_mail_draft_attach_does_not_split_a_comma_in_the_filename() -> None:
    # Review follow-up on #250/#251: comma-splitting a bare string is a documented
    # convenience for `email` args only. `--attach` is `type: path`, so a single
    # path containing a literal comma (a real, if unusual, filename) must survive
    # as one whole path, not be torn into two nonexistent ones.
    prov = _provider("mail_draft")
    _run(
        "mail.draft",
        {"to": ["a@x.com"], "subject": "s", "attach": "/tmp/Q3, final.pdf"},
        provider=prov,
    )
    kwargs = prov.mail_draft.await_args.kwargs
    assert kwargs["attach"] == ["/tmp/Q3, final.pdf"]


def test_mail_draft_attach_preserves_an_empty_element_for_the_loud_failure() -> None:
    # Review follow-up: an empty/whitespace-only --attach element must reach
    # mail_draft as an empty string, not be silently dropped - the provider's
    # _read_attachment(""), not dispatch, is what turns it into a loud
    # MailAttachError ("not a directory"). Silently dropping it here would send
    # the message with no attachment and exit 0 instead of failing.
    prov = _provider("mail_draft")
    _run(
        "mail.draft",
        {"to": ["a@x.com"], "subject": "s", "attach": [""]},
        provider=prov,
    )
    kwargs = prov.mail_draft.await_args.kwargs
    assert kwargs["attach"] == [""]


def test_mail_draft_attach_list_of_paths_is_untouched() -> None:
    # A schema-following MCP client sends an array, not a string - each element is
    # already a whole path and must not be re-split on commas either.
    prov = _provider("mail_draft")
    _run(
        "mail.draft",
        {"to": ["a@x.com"], "subject": "s", "attach": ["/tmp/Q3, final.pdf", "/tmp/b.txt"]},
        provider=prov,
    )
    kwargs = prov.mail_draft.await_args.kwargs
    assert kwargs["attach"] == ["/tmp/Q3, final.pdf", "/tmp/b.txt"]


def test_calendar_suggest_with_still_splits_a_comma_separated_string() -> None:
    # Review follow-up on #251: `calendar.suggest --with` is `multiple: True` but,
    # like every other comma-splitting `multiple` arg in the catalog (--to, --cc,
    # --id, ...), it also carries an explicit `coerce: "list"` entry - handled by
    # `_coerce`'s `coerce == "list"` branch, not the `arg.get("multiple")` one this
    # PR touches. That branch is unreachable for any cataloged `email` arg today,
    # so this only pins the (previously untested) coerce="list" path: the MCP shape
    # a schema-following client sends when it joins several addresses into one
    # string rather than an array.
    prov = _provider("calendar_suggest")
    _run(
        "calendar.suggest",
        {
            "with": "a@x.com, b@y.com",
            "start": "2026-09-01T09:00",
            "end": "2026-09-01T18:00",
            "duration": "45m",
        },
        provider=prov,
    )
    kwargs = prov.calendar_suggest.await_args.kwargs
    assert kwargs["with_emails"] == ["a@x.com", "b@y.com"]


def test_calendar_suggest_with_splits_a_comma_inside_one_list_element() -> None:
    # Review follow-up on #259: the CLI array shape (a real list, e.g. `--with`
    # passed once with an embedded comma, or the MCP array-with-one-joined-string
    # shape) must split the same way the bare MCP string does above - this is the
    # `coerce: "list"` contract every comma-splitting `multiple` arg shares
    # (--to, --cc, --id, --with, --optional), not something specific to --fields.
    # A bare email address never legitimately contains a literal comma, so
    # splitting here is always the intended outcome for this field.
    prov = _provider("calendar_suggest")
    _run(
        "calendar.suggest",
        {
            "with": ["a@x.com, b@y.com"],
            "start": "2026-09-01T09:00",
            "end": "2026-09-01T18:00",
            "duration": "45m",
        },
        provider=prov,
    )
    kwargs = prov.calendar_suggest.await_args.kwargs
    assert kwargs["with_emails"] == ["a@x.com", "b@y.com"]


def test_freebusy_and_suggest_coercions() -> None:
    prov = _provider("calendar_suggest")
    _run(
        "calendar.suggest",
        {
            "with": ["a@x.com"],
            "start": "2026-09-01T09:00",
            "end": "2026-09-01T18:00",
            "duration": "45m",
            "limit": 5,
        },
        provider=prov,
    )
    kwargs = prov.calendar_suggest.await_args.kwargs
    assert kwargs["with_emails"] == ["a@x.com"]
    assert kwargs["duration"] == timedelta(minutes=45)
    assert isinstance(kwargs["start"], datetime)


def test_calendar_create_recurrence_and_require_repeat() -> None:
    prov = _provider("calendar_create")
    _run(
        "calendar.create",
        {
            "subject": "x",
            "start": "2026-09-22T09:00",
            "repeat": "weekly",
            "count": 3,
            "interval": 1,
            "no_teams": False,
        },
        provider=prov,
    )
    assert prov.calendar_create.await_args.kwargs["recurrence"] is not None

    with pytest.raises(ValueError, match="require --repeat"):
        _run(
            "calendar.create",
            {
                "subject": "x",
                "start": "2026-09-22T09:00",
                "count": 3,
                "interval": 1,
                "no_teams": False,
            },
            provider=_provider("calendar_create"),
        )


def test_calendar_create_never_passes_with_emails_for_a_solo_hold() -> None:
    prov = _provider("calendar_create")
    _run(
        "calendar.create",
        {"subject": "Focus", "start": "2026-09-22T09:00", "no_teams": True},
        provider=prov,
    )
    assert "with_emails" not in prov.calendar_create.await_args.kwargs


def test_no_teams_flag_is_negated_into_the_teams_kwarg(monkeypatch) -> None:
    prov = _provider("calendar_create")
    _run(
        "calendar.create",
        {"subject": "hold", "start": "2026-09-22T09:00", "no_teams": True},
        provider=prov,
    )
    assert prov.calendar_create.await_args.kwargs["teams"] is False

    monkeypatch.setattr(
        "blumkin.skills.dispatch.seconds_since_composed", lambda *_args, **_kwargs: None
    )
    cfg = SimpleNamespace(**vars(_MS), preferences=SimpleNamespace(confirm_cooldown_seconds=20))

    prov = _provider("calendar_update")
    _run(
        "calendar.update",
        {"event_id": "e1", "no_teams": False, "yes": True},
        config=cfg,
        provider=prov,
    )
    assert prov.calendar_update.await_args.kwargs["teams"] is True

    # omitted -> not passed, provider keeps its default (leave unchanged)
    prov = _provider("calendar_update")
    _run(
        "calendar.update",
        {"event_id": "e1", "no_teams": None, "yes": True},
        config=cfg,
        provider=prov,
    )
    assert "teams" not in prov.calendar_update.await_args.kwargs


def test_rsvp_zone_precheck_raises_on_bad_zone() -> None:
    from zoneinfo import ZoneInfoNotFoundError

    with pytest.raises(ZoneInfoNotFoundError):
        _run(
            "calendar.decline",
            {"today_pending": True, "tz": "Not/AZone", "yes": True},
            provider=_provider("calendar_decline"),
        )


def test_auto_reply_tristate_and_dirty_guard() -> None:
    prov = _provider("mail_auto_reply")
    _run("mail.auto-reply", {"on": False, "off": False}, provider=prov)
    assert prov.mail_auto_reply.await_args.kwargs["enable"] is None

    with pytest.raises(ValueError, match="pass --on"):
        _run("mail.auto-reply", {"on": False, "off": False, "message": "brb"}, provider=prov)


def test_consent_gate_fires_for_notify_and_required_yes_skills() -> None:
    with pytest.raises(ConsentRequiredError):
        _run("chat.send", {"with": "Ada", "text": "hi"}, provider=_provider("chat_send"))
    with pytest.raises(ConsentRequiredError):
        _run("mail.delete", {"id": ["m1"]}, provider=_provider("mail_delete"))
    # confirm= is an accepted synonym for --yes (the MCP path)
    _run("mail.delete", {"id": ["m1"], "confirm": True}, provider=_provider("mail_delete"))


def test_wo1162425_gate_microsoft_only() -> None:
    with pytest.raises(ScopeAddonDisabledError):
        _run(
            "chat.send",
            {"with": "Ada", "text": "hi", "yes": True},
            config=_MS_NO_ADDON,
            provider=_provider("chat_send"),
        )
    # Google grants the equivalent via its own consent - no gate.
    _run(
        "people.resolve",
        {"name": "Ada"},
        config=_GOOGLE,
        provider=_provider("people_resolve"),
    )


def test_wo1162425_gate_runs_before_consent() -> None:
    # chat.send with neither --yes nor the add-on scope: the add-on error wins,
    # matching the CLI ordering.
    with pytest.raises(ScopeAddonDisabledError):
        _run(
            "chat.send",
            {"with": "Ada", "text": "hi"},
            config=_MS_NO_ADDON,
            provider=_provider("chat_send"),
        )


def test_personal_account_gate_blocks_chat_and_meeting_and_people_resolve() -> None:
    for skill_id, args, method in (
        ("chat.find", {"with": "Ada"}, "chat_find"),
        ("chat.send", {"with": "Ada", "text": "hi", "yes": True}, "chat_send"),
        ("meeting.get", {"event_id": "e1"}, "meeting_get"),
        ("people.resolve", {"name": "Ada"}, "people_resolve"),
    ):
        with pytest.raises(ScopeAddonDisabledError, match="personal Microsoft Account"):
            _run(skill_id, args, config=_MS_PERSONAL, provider=_provider(method))


def test_personal_account_gate_runs_before_wo1162425_gate() -> None:
    # A personal account is also missing the add-on scopes by construction (issue
    # #297), but the clearer "not available for personal accounts" message should
    # win over the generic add-on-disabled one.
    with pytest.raises(ScopeAddonDisabledError, match="personal Microsoft Account"):
        _run(
            "chat.send",
            {"with": "Ada", "text": "hi", "yes": True},
            config=SimpleNamespace(
                account_type="personal",
                default_tz="UTC",
                provider=ProviderKind.MICROSOFT,
                wo1162425_scopes=False,
            ),
            provider=_provider("chat_send"),
        )


def test_personal_account_gate_is_microsoft_only() -> None:
    # account_type = "personal" is read for every profile, not just Microsoft
    # ones - the gate must still not fire when the provider is Google, so give
    # this config account_type = "personal" (unlike the shared _GOOGLE
    # fixture) to actually exercise the provider check.
    google_personal = SimpleNamespace(
        account_type="personal",
        default_tz="UTC",
        provider=ProviderKind.GOOGLE,
        wo1162425_scopes=False,
    )
    _run(
        "people.resolve",
        {"name": "Ada"},
        config=google_personal,
        provider=_provider("people_resolve"),
    )


# --------------------------------------------------------------------------- issue #257


def _items_payload(*items: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return {"items": list(items), **extra}


def _items_provider(method_name: str, payload: dict[str, Any]) -> SimpleNamespace:
    return SimpleNamespace(**{method_name: AsyncMock(return_value=payload)})


def test_postprocess_truncates_a_long_body_preview_by_default() -> None:
    long_preview = "x" * 500
    payload = _items_payload({"subject": "s", "body_preview": long_preview})
    result = _run_payload("mail.list", {"top": 10}, provider=_items_provider("mail_list", payload))
    preview = result["items"][0]["body_preview"]
    assert preview == "x" * 150 + "..."
    assert len(preview) == 153


def test_postprocess_does_not_truncate_a_short_body_preview() -> None:
    payload = _items_payload({"subject": "s", "body_preview": "short preview"})
    result = _run_payload("mail.list", {"top": 10}, provider=_items_provider("mail_list", payload))
    assert result["items"][0]["body_preview"] == "short preview"


def test_postprocess_truncation_boundary_is_exact() -> None:
    # Review follow-up: every other truncation test used a preview far longer
    # than 150 chars (or far shorter), so a `>` -> `>=` typo at the cutoff would
    # not have failed anything. Pin exactly-150 (unchanged, no ellipsis) and
    # exactly-151 (truncated) directly.
    at_limit = _items_payload({"subject": "s", "body_preview": "x" * 150})
    over_limit = _items_payload({"subject": "s", "body_preview": "x" * 151})
    at_result = _run_payload(
        "mail.list", {"top": 10}, provider=_items_provider("mail_list", at_limit)
    )
    over_result = _run_payload(
        "mail.list", {"top": 10}, provider=_items_provider("mail_list", over_limit)
    )
    assert at_result["items"][0]["body_preview"] == "x" * 150
    assert over_result["items"][0]["body_preview"] == "x" * 150 + "..."


def test_postprocess_fields_narrows_items_to_exactly_the_requested_keys() -> None:
    payload = _items_payload(
        {
            "created": "2026-01-01",
            "from_email": "a@x.com",
            "subject": "s",
            "body_preview": "p",
            "id": "m1",
            "to_email": "b@x.com",
        },
        count=1,
        folder="inbox",
    )
    result = _run_payload(
        "mail.list",
        {"top": 10, "fields": ["subject", "from_email"]},
        provider=_items_provider("mail_list", payload),
    )
    assert set(result["items"][0]) == {"subject", "from_email"}
    assert result["items"][0] == {"subject": "s", "from_email": "a@x.com"}
    assert result["count"] == 1
    assert result["folder"] == "inbox"


def test_postprocess_fields_preserves_requested_order_per_item() -> None:
    payload = _items_payload({"subject": "s", "from_email": "a@x.com"})
    forward = _run_payload(
        "mail.list",
        {"top": 10, "fields": ["subject", "from_email"]},
        provider=_items_provider("mail_list", payload),
    )
    reverse = _run_payload(
        "mail.list",
        {"top": 10, "fields": ["from_email", "subject"]},
        provider=_items_provider("mail_list", payload),
    )
    assert list(forward["items"][0]) == ["subject", "from_email"]
    assert list(reverse["items"][0]) == ["from_email", "subject"]


def test_postprocess_unknown_field_raises_usage_shaped_value_error() -> None:
    payload = _items_payload({"subject": "s", "from_email": "a@x.com"})
    with pytest.raises(ValueError, match="bogus_field") as exc:
        _run_payload(
            "mail.list",
            {"top": 10, "fields": ["bogus_field"]},
            provider=_items_provider("mail_list", payload),
        )
    assert "subject" in str(exc.value)
    assert "from_email" in str(exc.value)


def test_postprocess_fields_is_a_noop_on_an_empty_items_list() -> None:
    payload = _items_payload(count=0)
    result = _run_payload(
        "mail.list",
        {"top": 10, "fields": ["subject"]},
        provider=_items_provider("mail_list", payload),
    )
    assert result["items"] == []


def test_postprocess_fields_accepts_comma_separated_string() -> None:
    # The MCP shape: a bare comma-joined string.
    payload = _items_payload({"subject": "s", "from_email": "a@x.com", "id": "m1"})
    result = _run_payload(
        "mail.list",
        {"top": 10, "fields": "subject,from_email"},
        provider=_items_provider("mail_list", payload),
    )
    assert set(result["items"][0]) == {"subject", "from_email"}


def test_postprocess_fields_accepts_the_cli_repeatable_shape() -> None:
    # Review follow-up (blocker): Click's `multiple=True` never splits on commas
    # itself, so a single `--fields a,b` CLI invocation arrives as a *list*
    # containing one comma-joined string (["a,b"]), not the two-element list a
    # bare MCP string would produce. Previously only the MCP shape was tested,
    # which hid that this list form fell straight through `_as_list` unsplit and
    # was then rejected by `_filter_fields` as one unknown field.
    payload = _items_payload({"subject": "s", "from_email": "a@x.com", "id": "m1"})
    result = _run_payload(
        "mail.list",
        {"top": 10, "fields": ["subject,from_email"]},
        provider=_items_provider("mail_list", payload),
    )
    assert set(result["items"][0]) == {"subject", "from_email"}

    # The other CLI form: two separate --fields flags, already a real two-element
    # list with no embedded commas - must keep working unchanged.
    result = _run_payload(
        "mail.list",
        {"top": 10, "fields": ["subject", "from_email"]},
        provider=_items_provider("mail_list", payload),
    )
    assert set(result["items"][0]) == {"subject", "from_email"}


def test_postprocess_fields_validates_against_the_union_of_item_keys() -> None:
    # Review follow-up: mail.thread --full adds body/body_type to every item, but
    # only when --full was passed - validating against items[0] alone is
    # incidentally correct only because that key happens to be uniform within one
    # response. Pin the union explicitly with items that legitimately differ.
    payload = _items_payload(
        {"subject": "s1", "id": "m1"},
        {"subject": "s2", "id": "m2", "folder": "inbox"},
    )
    result = _run_payload(
        "mail.search",
        {"query": "q", "fields": ["folder"]},
        provider=_items_provider("mail_search", payload),
    )
    assert result["items"][0] == {"folder": None}
    assert result["items"][1] == {"folder": "inbox"}


@pytest.mark.parametrize(
    ("skill_id", "method_name", "arguments"),
    [
        (
            "calendar.freebusy",
            "calendar_freebusy",
            {"with": ["a@x.com"], "start": "2026-09-01T09:00", "end": "2026-09-01T18:00"},
        ),
        ("calendar.view", "calendar_view", {"from": "2026-09-01", "to": "2026-09-08"}),
        ("mail.inbox", "mail_inbox", {}),
        ("mail.list", "mail_list", {"top": 10}),
        ("mail.search", "mail_search", {"query": "q"}),
        ("mail.thread", "mail_thread", {"id": "m1"}),
    ],
)
def test_postprocess_applies_to_all_six_items_skills(
    skill_id: str, method_name: str, arguments: dict[str, Any]
) -> None:
    long_preview = "y" * 200
    if skill_id == "calendar.freebusy":
        # A schedule item has no body_preview key at all - must be a clean no-op,
        # not an error.
        item = {"email": "a@x.com"}
    else:
        item = {"subject": "s", "body_preview": long_preview}
    payload = _items_payload(item)
    result = _run_payload(skill_id, arguments, provider=_items_provider(method_name, payload))
    if skill_id == "calendar.freebusy":
        assert result["items"][0] == item
    else:
        assert result["items"][0]["body_preview"] == "y" * 150 + "..."


def test_postprocess_mail_thread_full_body_survives_truncation_and_fields() -> None:
    # Review follow-up: mail.thread is the one skill in _ITEMS_SKILLS whose items
    # gain a full `body`/`body_type` when `--full` is passed (mail.py:1277-1279).
    # The parametrized "all six skills" test above only exercises a short
    # subject/body_preview item for mail.thread, so nothing actually proves the
    # documented promise that --full's full body stays untouched while only
    # body_preview is capped - pin it directly against a real --full-shaped item.
    long_body = "b" * 300
    long_preview = "p" * 200
    payload = _items_payload(
        {"subject": "s", "body_preview": long_preview, "body": long_body, "body_type": "text"}
    )
    result = _run_payload(
        "mail.thread",
        {"id": "m1", "full": True, "fields": ["body", "body_type", "body_preview"]},
        provider=_items_provider("mail_thread", payload),
    )
    item = result["items"][0]
    assert item["body"] == long_body
    assert item["body_type"] == "text"
    assert item["body_preview"] == "p" * 150 + "..."


def test_postprocess_is_a_noop_for_skills_outside_items_skills() -> None:
    # A payload with no "items" key can't distinguish "skipped because
    # calendar.today isn't in _ITEMS_SKILLS" from "skipped because there's no
    # items list regardless of membership" - use an items-shaped payload (with a
    # long body_preview and a --fields request) so a typo'd or deleted membership
    # check would make this test fail.
    long_preview = "w" * 200
    payload = _items_payload({"subject": "s", "body_preview": long_preview})
    result = _run_payload(
        "calendar.today",
        {"fields": ["subject"]},
        provider=_items_provider("calendar_today", payload),
    )
    assert result == payload
    assert result["items"][0]["body_preview"] == long_preview


def test_postprocess_truncation_and_fields_compose() -> None:
    long_preview = "z" * 300
    payload = _items_payload({"subject": "s", "body_preview": long_preview, "id": "m1"})
    result = _run_payload(
        "mail.list",
        {"top": 10, "fields": ["body_preview", "subject"]},
        provider=_items_provider("mail_list", payload),
    )
    item = result["items"][0]
    assert set(item) == {"body_preview", "subject"}
    assert item["body_preview"] == "z" * 150 + "..."


# -------------------------------------------------------------- confirm cooldown (issue #365)


def _cooldown_cfg(tmp_path, monkeypatch, *, cooldown_seconds: int | None = None):
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    prefs = "" if cooldown_seconds is None else f"confirm_cooldown_seconds = {cooldown_seconds}\n"
    understand = "i_understand_the_risk = true\n" if cooldown_seconds == 0 else ""
    (tmp_path / "config.toml").write_text(
        '[profiles.default]\nclient_id = "abc"\n'
        f"[profiles.default.preferences]\n{prefs}{understand}"
    )
    return load_config()


def test_mail_send_draft_blocked_before_cooldown_elapses(tmp_path, monkeypatch) -> None:
    cfg = _cooldown_cfg(tmp_path, monkeypatch, cooldown_seconds=60)
    prov = _provider("mail_draft", "mail_send_draft")
    _run(
        "mail.draft",
        {"to": ["a@x.com"], "subject": "s"},
        config=cfg,
        provider=SimpleNamespace(
            mail_draft=AsyncMock(return_value={"draft": {"id": "d1"}}),
        ),
    )
    with pytest.raises(EmitCooldownError) as exc:
        _run("mail.send-draft", {"id": "d1", "yes": True}, config=cfg, provider=prov)
    assert exc.value.retry_after_seconds is not None
    assert 0 < exc.value.retry_after_seconds <= 60
    prov.mail_send_draft.assert_not_awaited()


def test_mail_send_draft_allowed_once_cooldown_elapses(tmp_path, monkeypatch) -> None:
    cfg = _cooldown_cfg(tmp_path, monkeypatch, cooldown_seconds=60)
    cfg.compose_state_path.parent.mkdir(parents=True, exist_ok=True)
    stale = (datetime.now(UTC) - timedelta(seconds=120)).isoformat()
    cfg.compose_state_path.write_text(json.dumps({"d1": stale}))
    prov = _provider("mail_send_draft")
    _run("mail.send-draft", {"id": "d1", "yes": True}, config=cfg, provider=prov)
    prov.mail_send_draft.assert_awaited_once()


def test_mail_send_draft_allowed_when_never_composed_fails_open(tmp_path, monkeypatch) -> None:
    cfg = _cooldown_cfg(tmp_path, monkeypatch, cooldown_seconds=60)
    prov = _provider("mail_send_draft")
    _run("mail.send-draft", {"id": "unknown-draft", "yes": True}, config=cfg, provider=prov)
    prov.mail_send_draft.assert_awaited_once()


def test_mail_send_draft_cooldown_zero_disables_the_gate(tmp_path, monkeypatch) -> None:
    cfg = _cooldown_cfg(tmp_path, monkeypatch, cooldown_seconds=0)
    prov = SimpleNamespace(
        mail_draft=AsyncMock(return_value={"draft": {"id": "d1"}}),
        mail_send_draft=AsyncMock(return_value={"ok": True}),
    )
    _run("mail.draft", {"to": ["a@x.com"], "subject": "s"}, config=cfg, provider=prov)
    _run("mail.send-draft", {"id": "d1", "yes": True}, config=cfg, provider=prov)
    prov.mail_send_draft.assert_awaited_once()


def test_mail_draft_records_a_compose_timestamp(tmp_path, monkeypatch) -> None:
    cfg = _cooldown_cfg(tmp_path, monkeypatch, cooldown_seconds=60)
    prov = SimpleNamespace(mail_draft=AsyncMock(return_value={"draft": {"id": "d1"}}))
    _run("mail.draft", {"to": ["a@x.com"], "subject": "s"}, config=cfg, provider=prov)
    elapsed = seconds_since_composed(cfg, "d1")
    assert elapsed is not None
    assert elapsed < 60


def test_compose_state_write_failure_does_not_fail_a_successful_send(
    tmp_path, monkeypatch, capsys
) -> None:
    """Regression: a filesystem error persisting the cooldown record must not
    turn an already-successful mail.send-draft into a reported failure - that
    would invite a retry that sends the message twice (see issue #365 review)."""
    cfg = _cooldown_cfg(tmp_path, monkeypatch, cooldown_seconds=60)
    prov = SimpleNamespace(mail_send_draft=AsyncMock(return_value={"ok": True}))

    def _boom(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr("blumkin.skills.dispatch.clear_composed", _boom)
    _run("mail.send-draft", {"id": "d1", "yes": True}, config=cfg, provider=prov)
    prov.mail_send_draft.assert_awaited_once()
    assert "confirm-cooldown record was not saved" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("skill_id", "method", "args"),
    [
        ("mail.draft", "mail_draft", {"to": ["a@x.com"], "subject": "s"}),
        ("mail.reply", "mail_reply", {"id": "m1", "body": "thanks"}),
        ("mail.forward", "mail_forward", {"id": "m1", "to": ["a@x.com"], "body": "fyi"}),
        ("mail.update-draft", "mail_update_draft", {"id": "d1", "subject": "edited"}),
    ],
)
def test_every_compose_record_skill_stamps_the_cooldown(
    tmp_path, monkeypatch, skill_id, method, args
) -> None:
    """Pins _COMPOSE_RECORD_SKILLS membership by behavior, not just the literal set -
    a typo/rename here must fail loudly rather than silently drop the cooldown."""
    cfg = _cooldown_cfg(tmp_path, monkeypatch, cooldown_seconds=60)
    prov = SimpleNamespace(**{method: AsyncMock(return_value={"draft": {"id": "d1"}})})
    _run(skill_id, args, config=cfg, provider=prov)
    elapsed = seconds_since_composed(cfg, "d1")
    assert elapsed is not None
    assert elapsed < 60


def test_mail_update_draft_resets_the_compose_clock(tmp_path, monkeypatch) -> None:
    cfg = _cooldown_cfg(tmp_path, monkeypatch, cooldown_seconds=60)
    cfg.compose_state_path.parent.mkdir(parents=True, exist_ok=True)
    stale = (datetime.now(UTC) - timedelta(seconds=120)).isoformat()
    cfg.compose_state_path.write_text(json.dumps({"d1": stale}))
    prov = SimpleNamespace(mail_update_draft=AsyncMock(return_value={"draft": {"id": "d1"}}))
    _run("mail.update-draft", {"id": "d1", "subject": "edited"}, config=cfg, provider=prov)
    elapsed = seconds_since_composed(cfg, "d1")
    assert elapsed is not None
    assert elapsed < 60
    # ... and the freshly-reset clock still blocks an immediate send.
    with pytest.raises(EmitCooldownError):
        _run(
            "mail.send-draft",
            {"id": "d1", "yes": True},
            config=cfg,
            provider=_provider("mail_send_draft"),
        )


def test_mail_send_draft_clears_the_compose_record(tmp_path, monkeypatch) -> None:
    cfg = _cooldown_cfg(tmp_path, monkeypatch, cooldown_seconds=60)
    cfg.compose_state_path.parent.mkdir(parents=True, exist_ok=True)
    stale = (datetime.now(UTC) - timedelta(seconds=120)).isoformat()
    cfg.compose_state_path.write_text(json.dumps({"d1": stale}))
    prov = SimpleNamespace(mail_send_draft=AsyncMock(return_value={"ok": True}))
    _run("mail.send-draft", {"id": "d1", "yes": True}, config=cfg, provider=prov)
    assert seconds_since_composed(cfg, "d1") is None


def test_mail_delete_draft_clears_the_compose_record(tmp_path, monkeypatch) -> None:
    cfg = _cooldown_cfg(tmp_path, monkeypatch, cooldown_seconds=60)
    cfg.compose_state_path.parent.mkdir(parents=True, exist_ok=True)
    now = datetime.now(UTC).isoformat()
    cfg.compose_state_path.write_text(json.dumps({"d1": now}))
    prov = SimpleNamespace(mail_delete_draft=AsyncMock(return_value={"ok": True}))
    _run("mail.delete-draft", {"id": "d1"}, config=cfg, provider=prov)
    assert seconds_since_composed(cfg, "d1") is None


def _chat_cooldown_cfg(tmp_path, monkeypatch, *, cooldown_seconds: int = 60):
    """Like `_cooldown_cfg` but with `wo1162425_scopes = true` - chat.draft/chat.send
    sit behind the WO1162425 addon gate, unlike the mail skills above."""
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        '[profiles.default]\nclient_id = "abc"\nwo1162425_scopes = true\n'
        f"[profiles.default.preferences]\nconfirm_cooldown_seconds = {cooldown_seconds}\n"
    )
    return load_config()


def test_chat_edit_blocked_before_cooldown_elapses(tmp_path, monkeypatch) -> None:
    """Pins the `chat.edit-draft` -> `chat.edit` cooldown wiring in
    `_COOLDOWN_GATED_SKILLS`: a freshly composed edit draft must still block an
    immediate `chat.edit` (issue #365 review). `chat.edit-draft` stamps its own
    compose record inside the real provider implementation (not dispatch's
    generic `_COMPOSE_RECORD_SKILLS` hook), so seed it directly with
    `record_composed` the same way that implementation does."""
    cfg = _chat_cooldown_cfg(tmp_path, monkeypatch)
    record_composed(cfg, "d1")

    edit_prov = _provider("chat_edit")
    with pytest.raises(EmitCooldownError) as exc:
        _run("chat.edit", {"draft_id": "d1", "yes": True}, config=cfg, provider=edit_prov)
    assert exc.value.retry_after_seconds is not None
    assert 0 < exc.value.retry_after_seconds <= 60
    edit_prov.chat_edit.assert_not_awaited()


def test_chat_edit_clears_the_compose_record(tmp_path, monkeypatch) -> None:
    """Pins that `chat.edit` reads `draft_id` (not a typo'd key) into
    `_COOLDOWN_GATED_SKILLS`/`_COMPOSE_CLEAR_SKILLS` - a successful emit must clear
    the stashed cooldown record (issue #365 review)."""
    cfg = _chat_cooldown_cfg(tmp_path, monkeypatch)
    cfg.compose_state_path.parent.mkdir(parents=True, exist_ok=True)
    stale = (datetime.now(UTC) - timedelta(seconds=120)).isoformat()
    cfg.compose_state_path.write_text(json.dumps({"d1": stale}))
    prov = _provider("chat_edit")
    _run("chat.edit", {"draft_id": "d1", "yes": True}, config=cfg, provider=prov)
    prov.chat_edit.assert_awaited_once()
    assert seconds_since_composed(cfg, "d1") is None


def test_chat_send_blocked_before_cooldown_elapses(tmp_path, monkeypatch) -> None:
    """Mirrors `test_chat_edit_blocked_before_cooldown_elapses` for `chat.send`'s own
    `_COOLDOWN_GATED_SKILLS` entry (issue #365 review)."""
    cfg = _chat_cooldown_cfg(tmp_path, monkeypatch)
    record_composed(cfg, "d1")

    send_prov = _provider("chat_send")
    with pytest.raises(EmitCooldownError) as exc:
        _run("chat.send", {"draft_id": "d1", "yes": True}, config=cfg, provider=send_prov)
    assert exc.value.retry_after_seconds is not None
    assert 0 < exc.value.retry_after_seconds <= 60
    send_prov.chat_send.assert_not_awaited()


def test_chat_send_clears_the_compose_record(tmp_path, monkeypatch) -> None:
    """Mirrors `test_chat_edit_clears_the_compose_record` for `chat.send`'s own
    `_COMPOSE_CLEAR_SKILLS` entry (issue #365 review)."""
    cfg = _chat_cooldown_cfg(tmp_path, monkeypatch)
    cfg.compose_state_path.parent.mkdir(parents=True, exist_ok=True)
    stale = (datetime.now(UTC) - timedelta(seconds=120)).isoformat()
    cfg.compose_state_path.write_text(json.dumps({"d1": stale}))
    prov = _provider("chat_send")
    _run("chat.send", {"draft_id": "d1", "yes": True}, config=cfg, provider=prov)
    prov.chat_send.assert_awaited_once()
    assert seconds_since_composed(cfg, "d1") is None


def test_calendar_update_allowed_once_cooldown_elapses(tmp_path, monkeypatch) -> None:
    cfg = _cooldown_cfg(tmp_path, monkeypatch, cooldown_seconds=60)
    cfg.compose_state_path.parent.mkdir(parents=True, exist_ok=True)
    stale = (datetime.now(UTC) - timedelta(seconds=120)).isoformat()
    cfg.compose_state_path.write_text(json.dumps({"e1": stale}))
    prov = _provider("calendar_update")
    _run(
        "calendar.update",
        {"event_id": "e1", "with": ["sam@example.com"], "yes": True},
        config=cfg,
        provider=prov,
    )
    prov.calendar_update.assert_awaited_once()


def test_calendar_update_allowed_when_never_composed_fails_open(tmp_path, monkeypatch) -> None:
    """Adding attendees to a pre-existing event (never `calendar.create`d this
    session) has no compose record at all - the gate must fail open rather than
    block forever on unprovable state, same as everywhere else this gate is
    used. `with` must be present so this actually exercises the
    seconds_since_composed lookup, not the `_COOLDOWN_GATE_REQUIRES_ARG`
    early-return (see test_calendar_update_without_attendees_is_never_gated for
    that branch)."""
    cfg = _cooldown_cfg(tmp_path, monkeypatch, cooldown_seconds=60)
    prov = _provider("calendar_update")
    _run(
        "calendar.update",
        {"event_id": "some-old-event", "with": ["sam@example.com"], "yes": True},
        config=cfg,
        provider=prov,
    )
    prov.calendar_update.assert_awaited_once()


def test_calendar_update_blocked_before_cooldown_elapses(tmp_path, monkeypatch) -> None:
    """Pins the `calendar.create` -> `calendar.update` cooldown wiring in
    `_COOLDOWN_GATED_SKILLS` (issue #365 piece 2): adding attendees right after
    creating the event must refuse until the confirm cooldown has elapsed.
    `calendar.create` stamps its own compose record inside the real provider
    implementation (not dispatch's generic `_COMPOSE_RECORD_SKILLS` hook, since
    its payload shape is `{"event": {"id": ...}}` not `{"draft": {"id": ...}}`),
    so seed it directly with `record_composed` the same way that implementation
    does."""
    cfg = _cooldown_cfg(tmp_path, monkeypatch, cooldown_seconds=60)
    record_composed(cfg, "e1")

    prov = _provider("calendar_update")
    with pytest.raises(EmitCooldownError) as exc:
        _run(
            "calendar.update",
            {"event_id": "e1", "with": ["sam@example.com"], "yes": True},
            config=cfg,
            provider=prov,
        )
    assert exc.value.retry_after_seconds is not None
    assert 0 < exc.value.retry_after_seconds <= 60
    prov.calendar_update.assert_not_awaited()


def test_calendar_update_empty_attendee_list_is_still_gated(tmp_path, monkeypatch) -> None:
    """issue #365 review (CodeRabbit): a literal `with: []` (an MCP caller
    explicitly clearing all attendees - the CLI's repeated `--with EMAIL` flag
    can never produce this shape, only omitted-entirely or non-empty) still
    replaces the attendee list - Google patches an empty attendees array with
    sendUpdates="all", which can notify removed attendees - so
    `_COOLDOWN_GATE_REQUIRES_ARG` must key off "argument present" (`is None`),
    not "argument truthy", or this would silently bypass the gate."""
    cfg = _cooldown_cfg(tmp_path, monkeypatch, cooldown_seconds=60)
    record_composed(cfg, "e1")
    prov = _provider("calendar_update")
    with pytest.raises(EmitCooldownError):
        _run(
            "calendar.update",
            {"event_id": "e1", "with": [], "yes": True},
            config=cfg,
            provider=prov,
        )
    prov.calendar_update.assert_not_awaited()


def test_calendar_update_without_attendees_is_never_gated(tmp_path, monkeypatch) -> None:
    """issue #365 review: the cooldown protects against notifying attendees
    before the organizer has reviewed the event, not against editing it. A plain
    edit (subject/time/location/body, no `--with`) to an event created moments
    ago must proceed immediately - only an update that adds/replaces attendees
    is gated (see `_COOLDOWN_GATE_REQUIRES_ARG`)."""
    cfg = _cooldown_cfg(tmp_path, monkeypatch, cooldown_seconds=60)
    record_composed(cfg, "e1")
    prov = _provider("calendar_update")
    _run(
        "calendar.update",
        {"event_id": "e1", "location": "Room 7", "yes": True},
        config=cfg,
        provider=prov,
    )
    prov.calendar_update.assert_awaited_once()


# -------------------------------------------------------------- RSVP freshness (issue #365)


def _freshness_cfg(tmp_path, monkeypatch, *, freshness_seconds: int | None = None):
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    prefs = "" if freshness_seconds is None else f"rsvp_freshness_seconds = {freshness_seconds}\n"
    understand = "i_understand_the_risk = true\n" if freshness_seconds == 0 else ""
    (tmp_path / "config.toml").write_text(
        '[profiles.default]\nclient_id = "abc"\ndefault_tz = "UTC"\n'
        f"[profiles.default.preferences]\n{prefs}{understand}"
    )
    return load_config()


def test_calendar_cancel_allowed_when_the_same_calendar_was_read(tmp_path, monkeypatch) -> None:
    cfg = _freshness_cfg(tmp_path, monkeypatch, freshness_seconds=300)
    record_read(cfg, "e1", calendar="Work")
    prov = _provider("calendar_cancel")
    _run(
        "calendar.cancel",
        {"event_id": "e1", "calendar": "Work", "yes": True},
        config=cfg,
        provider=prov,
    )
    prov.calendar_cancel.assert_awaited_once()


def test_calendar_cancel_blocked_when_event_was_never_read(tmp_path, monkeypatch) -> None:
    cfg = _freshness_cfg(tmp_path, monkeypatch, freshness_seconds=300)
    prov = _provider("calendar_cancel")
    with pytest.raises(FreshnessRequiredError):
        _run("calendar.cancel", {"event_id": "e1", "yes": True}, config=cfg, provider=prov)
    prov.calendar_cancel.assert_not_awaited()


def test_calendar_cancel_requires_the_same_calendar_calendar_get_read(
    tmp_path, monkeypatch
) -> None:
    """`calendar.cancel` takes its own `--calendar` selector (unlike accept/
    decline/tentative), so a fresh read of event "e1" in calendar "Work" must
    not satisfy the gate for the (potentially different) event "e1" in the
    default calendar - issue #365's cross-calendar identity fix."""
    cfg = _freshness_cfg(tmp_path, monkeypatch, freshness_seconds=300)
    record_read(cfg, "e1", calendar="Work")
    prov = _provider("calendar_cancel")
    with pytest.raises(FreshnessRequiredError):
        _run(
            "calendar.cancel",
            {"event_id": "e1", "yes": True},  # no --calendar: targets the default calendar
            config=cfg,
            provider=prov,
        )
    prov.calendar_cancel.assert_not_awaited()


def test_calendar_get_read_scoped_to_a_calendar_gates_cancel_in_that_calendar(
    tmp_path, monkeypatch
) -> None:
    """End-to-end (not just via `record_read` directly): `calendar.get
    --calendar Work` must satisfy `calendar.cancel --calendar Work`'s gate,
    but not a `calendar.cancel` call targeting the default calendar."""
    cfg = _freshness_cfg(tmp_path, monkeypatch, freshness_seconds=300)
    get_prov = SimpleNamespace(calendar_get=AsyncMock(return_value={"event": {"id": "e1"}}))
    _run("calendar.get", {"event_id": "e1", "calendar": "Work"}, config=cfg, provider=get_prov)

    default_cancel_prov = _provider("calendar_cancel")
    with pytest.raises(FreshnessRequiredError):
        _run(
            "calendar.cancel",
            {"event_id": "e1", "yes": True},
            config=cfg,
            provider=default_cancel_prov,
        )
    default_cancel_prov.calendar_cancel.assert_not_awaited()

    work_cancel_prov = _provider("calendar_cancel")
    _run(
        "calendar.cancel",
        {"event_id": "e1", "calendar": "Work", "yes": True},
        config=cfg,
        provider=work_cancel_prov,
    )
    work_cancel_prov.calendar_cancel.assert_awaited_once()


def test_calendar_get_records_the_read_freshness(tmp_path, monkeypatch) -> None:
    cfg = _freshness_cfg(tmp_path, monkeypatch, freshness_seconds=300)
    prov = SimpleNamespace(calendar_get=AsyncMock(return_value={"event": {"id": "e1"}}))
    _run("calendar.get", {"event_id": "e1"}, config=cfg, provider=prov)
    accept_prov = _provider("calendar_accept")
    _run("calendar.accept", {"event_id": "e1", "yes": True}, config=cfg, provider=accept_prov)
    accept_prov.calendar_accept.assert_awaited_once()


def test_rsvp_accept_is_satisfied_by_a_read_from_any_calendar(tmp_path, monkeypatch) -> None:
    """`calendar.accept`/`decline`/`tentative` have no `--calendar` argument
    of their own - they always act through Graph/Google's flat per-mailbox
    event lookup - so a read of "e1" recorded under a non-default calendar
    selector must still satisfy their gate (no exact-match regression)."""
    cfg = _freshness_cfg(tmp_path, monkeypatch, freshness_seconds=300)
    record_read(cfg, "e1", calendar="Work")
    prov = _provider("calendar_accept")
    _run("calendar.accept", {"event_id": "e1", "yes": True}, config=cfg, provider=prov)
    prov.calendar_accept.assert_awaited_once()


def test_rsvp_allowed_when_read_is_fresh(tmp_path, monkeypatch) -> None:
    cfg = _freshness_cfg(tmp_path, monkeypatch, freshness_seconds=300)
    record_read(cfg, "e1")
    prov = _provider("calendar_accept")
    _run("calendar.accept", {"event_id": "e1", "yes": True}, config=cfg, provider=prov)
    prov.calendar_accept.assert_awaited_once()


@pytest.mark.parametrize("skill_id", ["calendar.accept", "calendar.decline", "calendar.tentative"])
def test_rsvp_blocked_when_event_was_never_read(tmp_path, monkeypatch, skill_id) -> None:
    cfg = _freshness_cfg(tmp_path, monkeypatch, freshness_seconds=300)
    prov = _provider(skill_method_name(skill_id))
    with pytest.raises(FreshnessRequiredError):
        _run(skill_id, {"event_id": "e1", "yes": True}, config=cfg, provider=prov)
    getattr(prov, skill_method_name(skill_id)).assert_not_awaited()


def test_rsvp_blocked_when_read_is_stale(tmp_path, monkeypatch) -> None:
    cfg = _freshness_cfg(tmp_path, monkeypatch, freshness_seconds=60)
    cfg.read_state_path.parent.mkdir(parents=True, exist_ok=True)
    stale = (datetime.now(UTC) - timedelta(seconds=120)).isoformat()
    cfg.read_state_path.write_text(json.dumps({_key("e1", None): {"read_at": stale}}))
    prov = _provider("calendar_accept")
    with pytest.raises(FreshnessRequiredError):
        _run("calendar.accept", {"event_id": "e1", "yes": True}, config=cfg, provider=prov)
    prov.calendar_accept.assert_not_awaited()


def test_rsvp_freshness_zero_disables_the_gate(tmp_path, monkeypatch) -> None:
    cfg = _freshness_cfg(tmp_path, monkeypatch, freshness_seconds=0)
    prov = _provider("calendar_accept")
    _run("calendar.accept", {"event_id": "e1", "yes": True}, config=cfg, provider=prov)
    prov.calendar_accept.assert_awaited_once()


def test_rsvp_today_pending_bulk_mode_is_never_gated(tmp_path, monkeypatch) -> None:
    """The bulk `--today-pending` path reads each id via `calendar.today`
    immediately before acting on it - it never carries a raw `event_id`
    argument, so `_freshness_gate` must return before touching read state
    at all (issue #365)."""
    cfg = _freshness_cfg(tmp_path, monkeypatch, freshness_seconds=300)
    prov = _provider("calendar_decline")
    _run("calendar.decline", {"today_pending": True, "yes": True}, config=cfg, provider=prov)
    prov.calendar_decline.assert_awaited_once()


@pytest.mark.parametrize(
    ("asked", "suggested"),
    [
        ("from", ["from_email", "from_name"]),
        ("sender", []),
        ("subjct", ["subject"]),
        ("Subject", ["subject"]),
    ],
)
def test_an_unknown_field_suggests_the_closest_valid_names(
    asked: str, suggested: list[str]
) -> None:
    payload = _items_payload({"subject": "s", "from_email": "a@x.com", "from_name": "A"})
    with pytest.raises(ValueError, match=asked) as exc:
        _run_payload(
            "mail.list",
            {"top": 10, "fields": [asked]},
            provider=_items_provider("mail_list", payload),
        )
    message = str(exc.value)
    head = message.split("; valid fields are")[0]
    assert "valid fields are" in message
    if not suggested:
        assert "did you mean" not in head
    else:
        assert head.endswith("(did you mean " + " or ".join(repr(n) for n in suggested) + "?)")


def test_send_by_a_gmail_message_id_still_waits_out_the_cooldown_of_its_draft(
    tmp_path, monkeypatch
) -> None:
    """Gmail lists a draft by its message id but composes it under the draft id (issue #718)."""
    cfg = _cooldown_cfg(tmp_path, monkeypatch, cooldown_seconds=60)
    _run(
        "mail.draft",
        {"to": ["a@x.com"], "subject": "s"},
        config=cfg,
        provider=SimpleNamespace(mail_draft=AsyncMock(return_value={"draft": {"id": "r-draft"}})),
    )
    prov = SimpleNamespace(
        mail_canonical_draft_id=AsyncMock(return_value="r-draft"),
        mail_send_draft=AsyncMock(return_value={"ok": True}),
    )

    with pytest.raises(EmitCooldownError):
        _run("mail.send-draft", {"id": "msg-1", "yes": True}, config=cfg, provider=prov)

    prov.mail_canonical_draft_id.assert_awaited_once_with(draft_id="msg-1")
    prov.mail_send_draft.assert_not_awaited()


def test_update_by_a_gmail_message_id_restarts_the_cooldown_of_the_draft(
    tmp_path, monkeypatch
) -> None:
    cfg = _cooldown_cfg(tmp_path, monkeypatch, cooldown_seconds=60)
    prov = SimpleNamespace(
        mail_canonical_draft_id=AsyncMock(return_value="r-draft"),
        mail_update_draft=AsyncMock(return_value={"draft": {"id": "r-draft"}}),
    )

    _run("mail.update-draft", {"id": "msg-1", "subject": "s"}, config=cfg, provider=prov)

    assert prov.mail_update_draft.await_args.kwargs["draft_id"] == "r-draft"
    assert seconds_since_composed(cfg, "r-draft") is not None
    assert seconds_since_composed(cfg, "msg-1") is None


@pytest.mark.parametrize(
    ("skill_id", "method"),
    [
        ("mail.delete-draft", "mail_delete_draft"),
        ("mail.send-draft", "mail_send_draft"),
        ("mail.update-draft", "mail_update_draft"),
    ],
)
def test_a_failed_draft_id_lookup_stops_the_call_instead_of_skipping_the_cooldown(
    tmp_path, monkeypatch, skill_id: str, method: str
) -> None:
    """A transient lookup failure must not fall back to the message id: the draft's cooldown
    is recorded under its draft id, so a send by the message id would slip past the gate."""
    cfg = _cooldown_cfg(tmp_path, monkeypatch, cooldown_seconds=60)
    prov = SimpleNamespace(
        mail_canonical_draft_id=AsyncMock(side_effect=RuntimeError("transient")),
        **{method: AsyncMock(return_value={"ok": True})},
    )

    with pytest.raises(RuntimeError, match="transient"):
        _run(skill_id, {"id": "msg-1", "yes": True, "subject": "s"}, config=cfg, provider=prov)

    getattr(prov, method).assert_not_awaited()


def test_a_provider_without_a_draft_id_resolver_keeps_the_id_it_was_given(
    tmp_path, monkeypatch
) -> None:
    cfg = _cooldown_cfg(tmp_path, monkeypatch, cooldown_seconds=0)
    prov = _provider("mail_delete_draft")

    _run("mail.delete-draft", {"id": "m-1", "yes": True}, config=cfg, provider=prov)

    assert prov.mail_delete_draft.await_args.kwargs["draft_id"] == "m-1"


@pytest.mark.parametrize(
    ("skill_id", "method", "result", "reported"),
    [
        ("mail.delete-draft", "mail_delete_draft", {"deleted": "r-draft"}, "deleted"),
        ("mail.send-draft", "mail_send_draft", {"sent": "r-draft"}, "sent"),
        ("mail.update-draft", "mail_update_draft", {"draft": {"id": "r-draft"}}, "draft"),
    ],
)
def test_a_draft_skill_reports_the_draft_id_when_given_a_message_id(
    tmp_path, monkeypatch, skill_id: str, method: str, result: dict[str, Any], reported: str
) -> None:
    """The result carries the stable draft id, as `mail draft` and `mail reply` already do."""
    cfg = _cooldown_cfg(tmp_path, monkeypatch, cooldown_seconds=0)
    prov = SimpleNamespace(
        mail_canonical_draft_id=AsyncMock(return_value="r-draft"),
        **{method: AsyncMock(return_value=result)},
    )
    args: dict[str, Any] = {"id": "msg-1", "yes": True, "subject": "s"}

    payload = _run_payload(skill_id, args, config=cfg, provider=prov)

    assert getattr(prov, method).await_args.kwargs["draft_id"] == "r-draft"  # not the message id
    assert payload[reported] in ("r-draft", {"id": "r-draft"})
    assert args["id"] == "msg-1"  # the caller's own arguments are not rewritten


def test_a_resolver_that_answers_with_no_draft_id_stops_the_call(tmp_path, monkeypatch) -> None:
    cfg = _cooldown_cfg(tmp_path, monkeypatch, cooldown_seconds=60)
    prov = SimpleNamespace(
        mail_canonical_draft_id=AsyncMock(return_value=""),
        mail_send_draft=AsyncMock(return_value={"ok": True}),
    )

    with pytest.raises(ValueError, match="could not resolve the draft id"):
        _run("mail.send-draft", {"id": "msg-1", "yes": True}, config=cfg, provider=prov)

    prov.mail_send_draft.assert_not_awaited()


def test_a_missing_yes_is_reported_before_any_draft_id_lookup(tmp_path, monkeypatch) -> None:
    cfg = _cooldown_cfg(tmp_path, monkeypatch, cooldown_seconds=60)
    prov = SimpleNamespace(
        mail_canonical_draft_id=AsyncMock(side_effect=RuntimeError("lookup")),
        mail_send_draft=AsyncMock(return_value={"ok": True}),
    )

    with pytest.raises(ConsentRequiredError):
        _run("mail.send-draft", {"id": "msg-1"}, config=cfg, provider=prov)

    prov.mail_canonical_draft_id.assert_not_awaited()


def test_a_send_by_message_id_clears_the_cooldown_record_of_its_draft(
    tmp_path, monkeypatch
) -> None:
    cfg = _cooldown_cfg(tmp_path, monkeypatch, cooldown_seconds=60)
    cfg.compose_state_path.parent.mkdir(parents=True, exist_ok=True)
    stale = (datetime.now(UTC) - timedelta(seconds=120)).isoformat()
    cfg.compose_state_path.write_text(json.dumps({"r-draft": stale}))
    prov = SimpleNamespace(
        mail_canonical_draft_id=AsyncMock(return_value="r-draft"),
        mail_send_draft=AsyncMock(return_value={"sent": "r-draft"}),
    )

    _run("mail.send-draft", {"id": "msg-1", "yes": True}, config=cfg, provider=prov)

    prov.mail_send_draft.assert_awaited_once()
    assert seconds_since_composed(cfg, "r-draft") is None


def _mail_get_payload() -> dict[str, Any]:
    return {
        "message": {
            "id": "m1",
            "subject": "s",
            "headers": [
                {"name": "Date", "value": "d"},
                {"name": "Message-Id", "value": "<m@x>"},
                {"name": "ARC-Seal", "value": "x" * 100},
            ],
        }
    }


def test_mail_get_leaves_raw_headers_out_by_default() -> None:
    result = _run_payload(
        "mail.get",
        {"id": "m1"},
        provider=SimpleNamespace(mail_get=AsyncMock(return_value=_mail_get_payload())),
    )
    assert "headers" not in result["message"]
    assert result["message"]["subject"] == "s"


def test_mail_get_headers_all_keeps_every_header() -> None:
    result = _run_payload(
        "mail.get",
        {"id": "m1", "headers": ["all"]},
        provider=SimpleNamespace(mail_get=AsyncMock(return_value=_mail_get_payload())),
    )
    assert len(result["message"]["headers"]) == 3


def test_mail_get_headers_by_name_keeps_only_those_in_any_case() -> None:
    result = _run_payload(
        "mail.get",
        {"id": "m1", "headers": ["date,MESSAGE-ID"]},
        provider=SimpleNamespace(mail_get=AsyncMock(return_value=_mail_get_payload())),
    )
    assert [h["name"] for h in result["message"]["headers"]] == ["Date", "Message-Id"]


def test_the_provider_still_returns_every_header_to_the_loop() -> None:
    from blumkin.skills import mail

    msg = SimpleNamespace(
        body=None, body_preview=None, cc_recipients=[], conversation_id=None,
        created_date_time=None, from_=None, has_attachments=False, id="m1", is_read=True,
        received_date_time=None, sent_date_time=None, subject="s", to_recipients=[],
        internet_message_headers=[SimpleNamespace(name="Authentication-Results", value="spf=pass")],
    )  # fmt: skip
    assert mail._message_detail(msg, wanted="text")["headers"] == [
        {"name": "Authentication-Results", "value": "spf=pass"}
    ]


def test_mail_get_headers_all_wins_when_named_among_others() -> None:
    result = _run_payload(
        "mail.get",
        {"id": "m1", "headers": ["Date", "ALL"]},
        provider=SimpleNamespace(mail_get=AsyncMock(return_value=_mail_get_payload())),
    )
    assert len(result["message"]["headers"]) == 3


def test_the_human_mail_get_output_does_not_need_the_headers() -> None:
    from blumkin.skills.mail import format_get_human

    payload = _run_payload(
        "mail.get",
        {"id": "m1"},
        provider=SimpleNamespace(mail_get=AsyncMock(return_value=_mail_get_payload())),
    )
    assert format_get_human(payload)[0].startswith("s")


def test_the_human_mail_get_output_shows_the_headers_that_were_asked_for() -> None:
    from blumkin.skills.mail import format_get_human

    payload = _run_payload(
        "mail.get",
        {"id": "m1", "headers": ["Message-Id"]},
        provider=SimpleNamespace(mail_get=AsyncMock(return_value=_mail_get_payload())),
    )
    text = "\n".join(format_get_human(payload))
    assert "header: Message-Id: <m@x>" in text
    assert "ARC-Seal" not in text
