"""The browser's own account sign-in, read from the profile and required by a task (#1009)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from blumkin.browser.browser_account import browser_accounts, require_browser_account
from blumkin.browser.profiles import create_profile
from blumkin.config import load_config
from blumkin.providers.kind import ProviderConfigError

_PROFILE = '[profiles.default]\nclient_id = "abc-123"\ntenant_id = "contoso.com"\n'


def _prefs(folder: Path, accounts: list[Any] | None) -> None:
    (folder / "Default").mkdir(parents=True, exist_ok=True)
    body: dict[str, object] = {} if accounts is None else {"account_info": accounts}
    (folder / "Default" / "Preferences").write_text(json.dumps(body))


def test_no_preferences_file_means_no_account(tmp_path: Path) -> None:
    assert browser_accounts(tmp_path) == ()


def test_a_corrupt_preferences_file_means_no_account(tmp_path: Path) -> None:
    (tmp_path / "Default").mkdir()
    (tmp_path / "Default" / "Preferences").write_text("{not json")
    assert browser_accounts(tmp_path) == ()


def test_the_signed_in_addresses_are_listed_and_nothing_else_is_returned(tmp_path: Path) -> None:
    _prefs(
        tmp_path,
        [
            {"email": "Me@Example.com", "edge_account_type": 2, "access_token": "secret-token"},
            {"email": "other@example.com", "account_id": "123"},
            {"edge_account_type": 2},
            "junk",
        ],
    )
    found = browser_accounts(tmp_path)
    assert found == ("Me@Example.com", "other@example.com")
    assert "secret-token" not in repr(found)


def test_a_crafted_value_is_never_returned(tmp_path: Path) -> None:
    _prefs(
        tmp_path,
        [
            {"email": "me@example.com\x1b]0;pwned\x07"},
            {"email": "line\nbreak@example.com"},
            {"email": "ok@example.com"},
        ],
    )
    assert browser_accounts(tmp_path) == ("ok@example.com",)


def test_the_required_account_matches_without_regard_to_case(tmp_path: Path) -> None:
    _prefs(tmp_path, [{"email": "Me@Example.com"}])
    require_browser_account(tmp_path, "task", "me@example.COM")  # no error


def test_a_missing_account_is_refused_with_how_to_sign_in(tmp_path: Path) -> None:
    _prefs(tmp_path, None)
    with pytest.raises(Exception, match="signed in to me@example.com") as excinfo:
        require_browser_account(tmp_path, "expense-report", "me@example.com")
    message = str(excinfo.value)
    assert "profile icon" in message
    assert "expense-report" in message


def test_a_different_account_is_refused_and_names_only_the_address(tmp_path: Path) -> None:
    _prefs(tmp_path, [{"email": "someone@else.com", "access_token": "secret-token"}])
    with pytest.raises(Exception, match="someone@else.com") as excinfo:
        require_browser_account(tmp_path, "task", "me@example.com")
    assert "secret-token" not in str(excinfo.value)


def test_no_requirement_means_no_check(tmp_path: Path) -> None:
    require_browser_account(tmp_path, "task", "")  # no error, no file needed


def _config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra: str) -> None:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        f'[browser.tasks.t]\nallowed_hosts = ["example.com"]\n{extra}\n\n{_PROFILE}'
    )


def test_the_setting_is_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _config(tmp_path, monkeypatch, 'require_browser_account = " Me@Example.com "')
    assert load_config().browser.tasks["t"].require_browser_account == "Me@Example.com"


def test_the_setting_defaults_to_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _config(tmp_path, monkeypatch, "")
    assert load_config().browser.tasks["t"].require_browser_account == ""


@pytest.mark.parametrize("bad", ["3", "true", '"not an address"', '["a@b.com"]'])
def test_a_bad_value_is_a_config_error(
    bad: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _config(tmp_path, monkeypatch, f"require_browser_account = {bad}")
    with pytest.raises(ProviderConfigError, match="require_browser_account"):
        load_config()


def test_goto_refuses_a_task_whose_profile_is_not_signed_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from blumkin.browser.actions import goto_task
    from blumkin.config import BrowserSetup

    _config(
        tmp_path,
        monkeypatch,
        'require_browser_account = "me@example.com"\nform_url = "https://example.com/x"',
    )
    profile = create_profile(tmp_path, "t")
    _prefs(profile.path, None)
    setup = BrowserSetup(browser=load_config().browser, config_dir=tmp_path)
    with pytest.raises(Exception, match="signed in to me@example.com"):
        goto_task(setup, "t", None)


def test_doctor_warns_for_a_task_whose_profile_is_not_signed_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import MagicMock, patch

    from click.testing import CliRunner

    from blumkin import cli
    from blumkin.cli import main

    _config(tmp_path, monkeypatch, 'require_browser_account = "me@example.com"')
    profile = create_profile(tmp_path, "t")
    _prefs(profile.path, [{"email": "someone@else.com"}])
    provider = MagicMock()
    provider.auth_status.return_value = {
        "client_id_configured": True,
        "token_cache": True,
        "auth_record": True,
        "requested_scopes": [],
    }
    provider.account_email.return_value = ""
    monkeypatch.setattr(cli, "macos_keychain_missing", lambda cfg: False)
    with patch("blumkin.cli._workspace", return_value=provider):
        result = CliRunner().invoke(main, ["doctor", "--json"])
    payload = json.loads(result.stdout)
    assert any(
        "require_browser_account" in w and "someone@else.com" in w for w in payload["warnings"]
    )


def test_doctor_is_quiet_when_the_required_account_is_signed_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import MagicMock, patch

    from click.testing import CliRunner

    from blumkin import cli
    from blumkin.cli import main

    _config(tmp_path, monkeypatch, 'require_browser_account = "me@example.com"')
    profile = create_profile(tmp_path, "t")
    _prefs(profile.path, [{"email": "Me@Example.com"}])
    provider = MagicMock()
    provider.auth_status.return_value = {
        "client_id_configured": True,
        "token_cache": True,
        "auth_record": True,
        "requested_scopes": [],
    }
    provider.account_email.return_value = ""
    monkeypatch.setattr(cli, "macos_keychain_missing", lambda cfg: False)
    with patch("blumkin.cli._workspace", return_value=provider):
        result = CliRunner().invoke(main, ["doctor", "--json"])
    assert not any("require_browser_account" in w for w in json.loads(result.stdout)["warnings"])


def test_launch_open_reports_the_error_slug_when_the_browser_is_not_signed_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import patch

    from click.testing import CliRunner

    from blumkin.browser.browser_account import BrowserAccountError
    from blumkin.cli import main

    _config(tmp_path, monkeypatch, 'require_browser_account = "me@example.com"')
    with (
        patch(
            "blumkin.cli.goto_task", side_effect=BrowserAccountError("signed in to me@example.com")
        ),
        patch(
            "blumkin.cli.launch_task_browser",
            return_value={
                "already_running": False,
                "browser": "edge",
                "endpoint": "http://127.0.0.1:1",
                "fallback_from": None,
                "browser_accounts": [],
                "sign_in": "x",
            },
        ),
    ):
        result = CliRunner().invoke(main, ["browser", "launch", "t", "--open", "--json"])
    assert result.exit_code != 0
    assert "browser_not_signed_in" in result.output


def test_status_text_says_when_the_profile_is_not_signed_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from click.testing import CliRunner

    from blumkin.cli import main

    _config(tmp_path, monkeypatch, "")
    profile = create_profile(tmp_path, "t")
    _prefs(profile.path, None)
    result = CliRunner().invoke(main, ["browser", "status", "t"])
    assert "browser signed in to: no account (not signed in)" in result.output

    _prefs(profile.path, [{"email": "me@example.com"}])
    result = CliRunner().invoke(main, ["browser", "status", "t"])
    assert "browser signed in to: me@example.com" in result.output


def test_doctor_warns_instead_of_failing_when_the_profile_cannot_be_loaded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import MagicMock, patch

    from click.testing import CliRunner

    from blumkin import cli
    from blumkin.browser.profiles import BrowserProfileError
    from blumkin.cli import main

    _config(tmp_path, monkeypatch, 'require_browser_account = "me@example.com"')
    provider = MagicMock()
    provider.auth_status.return_value = {
        "client_id_configured": True,
        "token_cache": True,
        "auth_record": True,
        "requested_scopes": [],
    }
    provider.account_email.return_value = ""
    monkeypatch.setattr(cli, "macos_keychain_missing", lambda cfg: False)
    with (
        patch("blumkin.cli._workspace", return_value=provider),
        patch("blumkin.cli.load_profile", side_effect=BrowserProfileError("folder in a git tree")),
    ):
        result = CliRunner().invoke(main, ["doctor", "--json"])
    payload = json.loads(result.stdout)
    assert any("cannot be checked" in w and "git tree" in w for w in payload["warnings"])


def test_goto_checks_the_profile_the_driver_attaches_to(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from blumkin.browser import actions
    from blumkin.config import BrowserSetup

    _config(
        tmp_path,
        monkeypatch,
        'require_browser_account = "me@example.com"\nform_url = "https://example.com/x"',
    )
    first = create_profile(tmp_path, "t")
    _prefs(first.path, [{"email": "me@example.com"}])
    loads: list[Path] = []
    real_load = actions.load_profile

    def counting_load(*args: object, **kwargs: object) -> object:
        found = real_load(*args, **kwargs)  # type: ignore[arg-type]
        loads.append(found.path if found else tmp_path)
        return found

    class _Stop(Exception):
        pass

    def fake_attach(profile: object, policy: object) -> object:
        raise _Stop

    monkeypatch.setattr(actions, "load_profile", counting_load)
    monkeypatch.setattr(actions, "attach_guarded", fake_attach)
    setup = BrowserSetup(browser=load_config().browser, config_dir=tmp_path)
    with pytest.raises(_Stop):
        actions.goto_task(setup, "t", None)
    # One profile load serves both the account check and the attach, so a profile moved in
    # between cannot be attached unchecked.
    assert loads == [first.path]


def test_doctor_warns_when_the_task_has_no_browser_profile_yet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import MagicMock, patch

    from click.testing import CliRunner

    from blumkin import cli
    from blumkin.cli import main

    _config(tmp_path, monkeypatch, 'require_browser_account = "me@example.com"')
    provider = MagicMock()
    provider.auth_status.return_value = {
        "client_id_configured": True,
        "token_cache": True,
        "auth_record": True,
        "requested_scopes": [],
    }
    provider.account_email.return_value = ""
    monkeypatch.setattr(cli, "macos_keychain_missing", lambda cfg: False)
    with patch("blumkin.cli._workspace", return_value=provider):
        result = CliRunner().invoke(main, ["doctor", "--json"])
    payload = json.loads(result.stdout)
    assert any(
        "has no browser profile" in w and "profile create t" in w for w in payload["warnings"]
    )


def test_fill_and_explore_also_refuse_an_unsigned_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from blumkin.browser import actions
    from blumkin.browser.explore_commands import explore_click, explore_observe
    from blumkin.config import BrowserSetup

    _config(
        tmp_path,
        monkeypatch,
        'require_browser_account = "me@example.com"\nallowed_controls = ["Go"]',
    )
    profile = create_profile(tmp_path, "t")
    _prefs(profile.path, None)
    setup = BrowserSetup(browser=load_config().browser, config_dir=tmp_path)

    def must_not_attach(*args: object, **kwargs: object) -> object:
        raise AssertionError("attached to an unsigned browser")

    monkeypatch.setattr(actions, "attach_guarded", must_not_attach)
    monkeypatch.setattr("blumkin.browser.explore_commands.attach_exploring", must_not_attach)
    with pytest.raises(Exception, match="signed in to me@example.com"):
        actions.fill_task(setup, "t", "Amount", "1")
    with pytest.raises(Exception, match="signed in to me@example.com"):
        explore_click(setup, "t", "Go", page_id=None, role="button")
    with pytest.raises(Exception, match="signed in to me@example.com"):
        explore_observe(setup, "t", "page-1")


def test_sign_in_is_not_blocked_by_the_account_requirement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`browser sign-in`'s account picker is how an unsigned profile gets signed in."""
    from blumkin.browser import actions
    from blumkin.config import BrowserSetup

    _config(
        tmp_path,
        monkeypatch,
        'require_browser_account = "me@example.com"\nsign_in_account = true',
    )
    profile = create_profile(tmp_path, "t")
    _prefs(profile.path, None)

    class _Reached(Exception):
        pass

    def fake_attach(*args: object, **kwargs: object) -> object:
        raise _Reached

    monkeypatch.setattr(actions, "attach_guarded", fake_attach)
    setup = BrowserSetup(browser=load_config().browser, config_dir=tmp_path)
    # With the requirement unmet, sign-in still gets as far as attaching to the browser (a plain
    # command would have been refused before it), because the picker is how the user signs in.
    with pytest.raises((_Reached, actions.SignInNotAuthorizedError)) as excinfo:
        actions.sign_in_task(setup, "t", email="me@example.com")
    assert "signed in to me@example.com" not in str(excinfo.value)


@pytest.mark.parametrize(
    "call",
    [
        lambda a, s: a._watched_requests(s, "t", 1.0),
    ],
    ids=["watch-requests"],
)
def test_the_commands_that_attach_directly_also_refuse_an_unsigned_profile(
    call: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from blumkin.browser import actions
    from blumkin.config import BrowserSetup

    _config(tmp_path, monkeypatch, 'require_browser_account = "me@example.com"')
    profile = create_profile(tmp_path, "t")
    _prefs(profile.path, None)

    def must_not_attach(*args: object, **kwargs: object) -> object:
        raise AssertionError("attached to an unsigned browser")

    monkeypatch.setattr(actions, "attach", must_not_attach)
    setup = BrowserSetup(browser=load_config().browser, config_dir=tmp_path)
    with pytest.raises(Exception, match="signed in to me@example.com"):
        call(actions, setup)


@pytest.mark.parametrize(
    "call",
    [
        lambda a, s: a.clear_cache_task(s, "t"),
        lambda a, s: a.reset_session_task(s, "t"),
        lambda a, s: a.where_task(s, "t"),
    ],
    ids=["clear-cache", "reset-session", "where"],
)
def test_recovery_and_diagnostic_commands_still_run_on_an_unsigned_profile(
    call: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from blumkin.browser import actions
    from blumkin.config import BrowserSetup

    _config(tmp_path, monkeypatch, 'require_browser_account = "me@example.com"')
    profile = create_profile(tmp_path, "t")
    _prefs(profile.path, None)

    class _Reached(Exception):
        pass

    def reached(*args: object, **kwargs: object) -> object:
        raise _Reached

    monkeypatch.setattr(actions, "attach", reached)
    setup = BrowserSetup(browser=load_config().browser, config_dir=tmp_path)
    with pytest.raises(_Reached):
        call(actions, setup)


def test_model_check_screenshot_and_recording_also_refuse_an_unsigned_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from blumkin.browser import capture, model_commands, recording
    from blumkin.config import BrowserSetup

    _config(tmp_path, monkeypatch, 'require_browser_account = "me@example.com"')
    profile = create_profile(tmp_path, "t")
    _prefs(profile.path, None)

    def must_not_attach(*args: object, **kwargs: object) -> object:
        raise AssertionError("attached to an unsigned browser")

    monkeypatch.setattr(capture, "attach", must_not_attach)
    monkeypatch.setattr(model_commands, "attach_exploring", must_not_attach)
    monkeypatch.setattr(recording, "attach", must_not_attach)
    setup = BrowserSetup(browser=load_config().browser, config_dir=tmp_path)
    with pytest.raises(Exception, match="signed in to me@example.com"):
        capture._attach_for_capture(setup, "t")
    with pytest.raises(Exception, match="signed in to me@example.com"):
        recording.clip_recording(setup, "t", seconds=1.0, masks=(), fmt="gif")


def _doctor_warnings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, trusted: bool | None, tasks: bool
) -> list[str]:
    from unittest.mock import MagicMock, patch

    from click.testing import CliRunner

    from blumkin import cli
    from blumkin.cli import main

    if tasks:
        _config(tmp_path, monkeypatch, 'form_url = "https://example.com/x"')
    provider = MagicMock()
    provider.auth_status.return_value = {
        "client_id_configured": True,
        "token_cache": True,
        "auth_record": True,
        "requested_scopes": [],
    }
    provider.account_email.return_value = ""
    monkeypatch.setattr(cli, "macos_keychain_missing", lambda cfg: False)
    monkeypatch.setattr(cli, "accessibility_trusted", lambda: trusted)
    with patch("blumkin.cli._workspace", return_value=provider):
        result = CliRunner().invoke(main, ["doctor", "--json"])
    return json.loads(result.stdout)["warnings"]


def test_doctor_warns_when_browser_tasks_exist_but_the_terminal_has_no_accessibility(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    warnings = _doctor_warnings(tmp_path, monkeypatch, trusted=False, tasks=True)

    assert any("Accessibility" in w and "browser launch" in w for w in warnings)


@pytest.mark.parametrize(("trusted", "tasks"), [(True, True), (None, True), (False, False)])
def test_doctor_is_quiet_about_accessibility_when_granted_unknown_or_unused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trusted: bool | None, tasks: bool
) -> None:
    warnings = _doctor_warnings(tmp_path, monkeypatch, trusted=trusted, tasks=tasks)

    assert not any("Accessibility" in w for w in warnings)
