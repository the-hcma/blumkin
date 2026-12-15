"""``--show-as`` on calendar create and update (issue #989)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from click.testing import CliRunner
from msgraph.generated.models.free_busy_status import FreeBusyStatus

from blumkin.cli import main
from blumkin.config import (
    BlumkinConfig,
    MailSignatureConfig,
    MessagePolicyConfig,
    PreferencesConfig,
)
from blumkin.providers.google_provider import GoogleWorkspaceProvider
from blumkin.providers.kind import ProviderKind
from blumkin.skills.calendar_writes import calendar_create, calendar_update, normalize_show_as

_GOOGLE_CAL = "blumkin.providers.google.calendar"
_NY = "America/New_York"


def _event(**fields: object) -> SimpleNamespace:
    base = {
        "id": "evt",
        "subject": "PTO",
        "start": None,
        "end": None,
        "is_all_day": True,
        "is_organizer": True,
        "location": None,
        "organizer": None,
        "response_status": None,
        "online_meeting": None,
    }
    return SimpleNamespace(**{**base, **fields})


def _graph(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    client = MagicMock()
    client.me.events.post = AsyncMock(return_value=_event())
    client.me.events.by_event_id.return_value.patch = AsyncMock(return_value=_event())
    monkeypatch.setattr("blumkin.skills.calendar_writes.create_graph_client", lambda _c: client)
    monkeypatch.setattr(
        "blumkin.skills.calendar_writes.load_config",
        lambda: SimpleNamespace(
            default_tz=_NY,
            client_id="x",
            account_type="organizational",
            message_policy=MessagePolicyConfig(),
        ),
    )
    monkeypatch.setattr("blumkin.skills.calendar_writes.record_composed", lambda *_a, **_k: None)
    return client


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("free", FreeBusyStatus.Free),
        ("busy", FreeBusyStatus.Busy),
        ("tentative", FreeBusyStatus.Tentative),
        ("oof", FreeBusyStatus.Oof),
        ("working-elsewhere", FreeBusyStatus.WorkingElsewhere),
        ("Working_Elsewhere", FreeBusyStatus.WorkingElsewhere),
    ],
)
def test_graph_create_sets_show_as(
    monkeypatch: pytest.MonkeyPatch, value: str, expected: FreeBusyStatus
) -> None:
    client = _graph(monkeypatch)
    asyncio.run(
        calendar_create(
            subject="PTO",
            start_raw="2026-12-24",
            all_day=True,
            duration="3d",
            show_as=value,
            teams=False,
            tz_name=_NY,
        )
    )
    assert client.me.events.post.await_args.args[0].show_as == expected


def test_graph_create_without_show_as_leaves_the_provider_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _graph(monkeypatch)
    asyncio.run(
        calendar_create(
            subject="PTO", start_raw="2026-12-24", all_day=True, teams=False, tz_name=_NY
        )
    )
    assert client.me.events.post.await_args.args[0].show_as is None


def test_graph_update_changes_only_show_as(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _graph(monkeypatch)
    asyncio.run(calendar_update(event_id="evt", show_as="free", tz_name=_NY))
    patch_body = client.me.events.by_event_id.return_value.patch.await_args.args[0]
    assert patch_body.show_as == FreeBusyStatus.Free
    assert patch_body.attendees is None and patch_body.subject is None
    client.me.events.by_event_id.return_value.get.assert_not_called()  # no extra read


def test_an_unknown_value_is_refused_before_any_call(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _graph(monkeypatch)
    with pytest.raises(ValueError, match="--show-as must be one of"):
        asyncio.run(
            calendar_create(subject="x", start_raw="2026-12-24", all_day=True, show_as="away")
        )
    with pytest.raises(ValueError, match="--show-as must be one of"):
        asyncio.run(calendar_update(event_id="evt", show_as="away"))
    client.me.events.post.assert_not_called()


def test_normalize_leaves_none_alone() -> None:
    assert normalize_show_as(None) is None


def _google_cfg(config_dir: Path) -> BlumkinConfig:
    oauth = config_dir / "desktop-client.json"
    oauth.write_text('{"installed": {"client_id": "id.apps.googleusercontent.com"}}')
    return BlumkinConfig(
        client_id="id.apps.googleusercontent.com",
        config_dir=config_dir,
        default_tz=_NY,
        email="",
        files_scopes=False,
        google_oauth_client_file=oauth,
        graph_timeout_seconds=60.0,
        mail_signature=MailSignatureConfig(),
        preferences=PreferencesConfig(),
        profile="default",
        provider=ProviderKind.GOOGLE,
        tags=(),
        tenant_id="",
        wo1162425_scopes=False,
    )


def _google_service() -> MagicMock:
    service = MagicMock()
    events = service.events.return_value
    events.insert.return_value.execute.return_value = {
        "id": "g",
        "summary": "PTO",
        "start": {"date": "2026-12-24"},
        "end": {"date": "2026-12-27"},
    }
    events.patch.return_value.execute.return_value = {"id": "g", "summary": "PTO"}
    return service


def _google(service: MagicMock):
    return patch.multiple(
        _GOOGLE_CAL,
        get_credentials=MagicMock(return_value=MagicMock()),
        build_api_service=MagicMock(return_value=service),
    )


@pytest.mark.parametrize(("value", "expected"), [("free", "transparent"), ("busy", "opaque")])
def test_google_create_maps_show_as_to_transparency(
    tmp_path: Path, value: str, expected: str
) -> None:
    service = _google_service()
    with _google(service):
        asyncio.run(
            GoogleWorkspaceProvider(_google_cfg(tmp_path)).calendar_create(
                subject="PTO", start_raw="2026-12-24", all_day=True, show_as=value
            )
        )
    assert service.events.return_value.insert.call_args.kwargs["body"]["transparency"] == expected


@pytest.mark.parametrize("value", ["tentative", "oof", "working-elsewhere"])
def test_google_refuses_a_value_it_cannot_map_instead_of_guessing(
    tmp_path: Path, value: str
) -> None:
    service = _google_service()
    with _google(service):
        provider = GoogleWorkspaceProvider(_google_cfg(tmp_path))
        with pytest.raises(ValueError, match="only free and busy"):
            asyncio.run(
                provider.calendar_create(
                    subject="PTO", start_raw="2026-12-24", all_day=True, show_as=value
                )
            )
        with pytest.raises(ValueError, match="only free and busy"):
            asyncio.run(provider.calendar_update(event_id="g", show_as=value))
    service.events.return_value.insert.assert_not_called()
    service.events.return_value.patch.assert_not_called()


def test_google_update_of_show_as_alone_notifies_nobody(tmp_path: Path) -> None:
    service = _google_service()
    with _google(service):
        asyncio.run(
            GoogleWorkspaceProvider(_google_cfg(tmp_path)).calendar_update(
                event_id="g", show_as="free"
            )
        )
    kwargs = service.events.return_value.patch.call_args.kwargs
    assert kwargs["body"] == {"transparency": "transparent"}
    assert kwargs["sendUpdates"] == "none"


def test_google_update_of_show_as_with_another_field_still_notifies(tmp_path: Path) -> None:
    service = _google_service()
    with _google(service):
        asyncio.run(
            GoogleWorkspaceProvider(_google_cfg(tmp_path)).calendar_update(
                event_id="g", show_as="free", subject="New"
            )
        )
    assert service.events.return_value.patch.call_args.kwargs["sendUpdates"] == "all"


def test_the_cli_passes_show_as_through_create_and_update() -> None:
    provider = MagicMock()
    provider.calendar_create = AsyncMock(return_value={"event": {"id": "e", "show_as": "free"}})
    provider.calendar_update = AsyncMock(return_value={"event": {"id": "e", "show_as": "free"}})
    with patch("blumkin.cli._workspace", return_value=provider):
        runner = CliRunner()
        created = runner.invoke(
            main,
            [
                "--json",
                "calendar",
                "create",
                "--subject",
                "PTO",
                "--start",
                "2026-12-24",
                "--all-day",
                "--show-as",
                "free",
            ],
        )
        updated = runner.invoke(
            main,
            ["--json", "calendar", "update", "--event-id", "e", "--show-as", "oof", "--yes"],
        )
    assert created.exit_code == 0, created.output
    assert json.loads(created.output)["event"]["show_as"] == "free"
    assert provider.calendar_create.await_args.kwargs["show_as"] == "free"
    assert updated.exit_code == 0, updated.output
    assert provider.calendar_update.await_args.kwargs["show_as"] == "oof"


def test_the_cli_rejects_a_value_outside_the_list() -> None:
    result = CliRunner().invoke(
        main, ["calendar", "create", "--subject", "x", "--start", "2026-12-24", "--show-as", "away"]
    )
    assert result.exit_code != 0 and "away" in result.output


@pytest.mark.parametrize(
    ("skill_id", "arguments"),
    [
        (
            "calendar.create",
            {"subject": "x", "start": "2026-12-26T09:00", "show_as": "oof"},
        ),
        (
            "calendar.update",
            {"event_id": "e", "start": "2026-12-26T09:00", "show_as": "tentative", "yes": True},
        ),
    ],
)
def test_google_refuses_an_unmappable_value_before_the_booking_guard(
    tmp_path: Path, skill_id: str, arguments: dict[str, object]
) -> None:
    from blumkin.skills.dispatch import run_skill

    provider = MagicMock()
    with (
        patch("blumkin.skills.dispatch.check_booking", new=AsyncMock()) as guard,
        pytest.raises(ValueError, match="only free and busy"),
    ):
        asyncio.run(run_skill(skill_id, arguments, config=_google_cfg(tmp_path), provider=provider))
    guard.assert_not_called()
    assert not provider.method_calls


def test_an_unknown_value_is_refused_by_dispatch_before_the_guard(tmp_path: Path) -> None:
    from blumkin.skills.dispatch import run_skill

    with (
        patch("blumkin.skills.dispatch.check_booking", new=AsyncMock()) as guard,
        pytest.raises(ValueError, match="--show-as must be one of"),
    ):
        asyncio.run(
            run_skill(
                "calendar.create",
                {"subject": "x", "start": "2026-12-26T09:00", "show_as": "away"},
                config=_google_cfg(tmp_path),
                provider=MagicMock(),
            )
        )
    guard.assert_not_called()


def _microsoft_cfg() -> BlumkinConfig:
    return cast(
        BlumkinConfig,
        SimpleNamespace(
            account_type="organizational",
            default_tz=_NY,
            email="me@example.com",
            preferences=SimpleNamespace(),
            provider=ProviderKind.MICROSOFT,
            wo1162425_scopes=False,
        ),
    )


def test_a_microsoft_profile_refuses_an_unknown_value_before_the_guard() -> None:
    from blumkin.skills.dispatch import run_skill

    provider = MagicMock()
    with (
        patch("blumkin.skills.dispatch.check_booking", new=AsyncMock()) as guard,
        pytest.raises(ValueError, match="--show-as must be one of"),
    ):
        asyncio.run(
            run_skill(
                "calendar.create",
                {"subject": "x", "start": "2026-12-26T09:00", "show_as": "away"},
                config=_microsoft_cfg(),
                provider=provider,
            )
        )
    guard.assert_not_called()
    assert not provider.method_calls


@pytest.mark.parametrize("value", ["oof", "tentative", "working-elsewhere"])
def test_a_microsoft_profile_lets_every_listed_value_through_to_the_provider(value: str) -> None:
    from blumkin.skills.dispatch import run_skill

    provider = MagicMock()
    provider.calendar_create = AsyncMock(return_value={"event": {"id": "e", "show_as": value}})
    with patch("blumkin.skills.dispatch.check_booking", new=AsyncMock(return_value=None)):
        asyncio.run(
            run_skill(
                "calendar.create",
                {"subject": "x", "start": "2026-12-26T09:00", "show_as": value},
                config=_microsoft_cfg(),
                provider=provider,
            )
        )
    assert provider.calendar_create.await_args.kwargs["show_as"] == value


def test_a_microsoft_update_refuses_an_unknown_value_before_the_guard() -> None:
    from blumkin.skills.dispatch import run_skill

    provider = MagicMock()
    with (
        patch("blumkin.skills.dispatch.check_booking", new=AsyncMock()) as guard,
        pytest.raises(ValueError, match="--show-as must be one of"),
    ):
        asyncio.run(
            run_skill(
                "calendar.update",
                {"event_id": "e", "start": "2026-12-26T09:00", "show_as": "away", "yes": True},
                config=_microsoft_cfg(),
                provider=provider,
            )
        )
    guard.assert_not_called()
    assert not provider.method_calls
