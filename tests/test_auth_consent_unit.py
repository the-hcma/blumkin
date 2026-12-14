"""A scope that was never consented is not a dead refresh token (issue #991)."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from blumkin import auth
from blumkin.auth import (
    AuthRequiredError,
    AuthTransientError,
    create_credential,
    flags_for_missing_scopes,
    verify_login,
)
from blumkin.config import load_config

_CONSENT = (
    "InteractiveBrowserCredential.get_token failed: Interactive authentication is required.\n"
    'Content: {"error":"invalid_grant","error_description":"AADSTS65001: The user or '
    'administrator has not consented to use the application"}'
)


def _setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flags: str = "") -> None:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("BLUMKIN_NONINTERACTIVE", "1")
    (tmp_path / "profiles" / "default").mkdir(parents=True, exist_ok=True)
    (tmp_path / "config.toml").write_text(
        '[profiles.default]\nclient_id = "test-client"\ntenant_id = "contoso.com"\n' + flags
    )
    cache = {
        "AccessToken": {
            "k": {"client_id": "test-client", "target": "Mail.ReadWrite Calendars.ReadWrite"}
        },
        "RefreshToken": {"r": {"secret": "x"}},
    }
    (tmp_path / "profiles" / "default" / "msal_token_cache.json").write_text(json.dumps(cache))
    (tmp_path / "profiles" / "default" / "auth_record.json").write_text("record-bytes")


def _credential(error: str) -> MagicMock:
    cred = MagicMock(name="InteractiveBrowserCredential")
    cred.get_token.side_effect = Exception(error)
    return cred


def _call(cred: MagicMock) -> None:
    with (
        patch("blumkin.auth.AuthenticationRecord.deserialize", return_value=MagicMock()),
        patch("blumkin.auth.InteractiveBrowserCredential", return_value=cred),
    ):
        create_credential()


def test_a_consent_error_says_consent_not_revoked_and_names_the_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup(tmp_path, monkeypatch, "channel_member_scopes = true\n")
    with pytest.raises(AuthRequiredError) as caught:
        _call(_credential(_CONSENT))
    message = str(caught.value)
    assert "AADSTS65001" in message and "not been consented" in message
    assert "Absent from the cached token" in message and "Not yet consented" not in message
    assert "was not revoked or expired" in message
    assert "channel_member_scopes = true" in message
    assert "can also be switched on by a more specific channel flag" in message
    assert "ChannelMember.Read.All" in message and "TeamMember.Read.All" in message
    assert "no `auth logout` is needed" in message and "tenant admin" in message
    assert "refresh token was revoked or expired. Run" not in message


def test_a_dead_refresh_token_still_says_revoked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup(tmp_path, monkeypatch)
    with pytest.raises(AuthRequiredError, match="revoked or expired"):
        _call(_credential("invalid_grant: AADSTS700082 refresh token expired"))


def test_a_consent_error_without_a_cache_still_explains_itself(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup(tmp_path, monkeypatch, "channel_member_scopes = true\n")
    (tmp_path / "profiles" / "default" / "msal_token_cache.json").unlink()
    with pytest.raises(AuthRequiredError, match="has not been consented"):
        _call(_credential(_CONSENT))


def test_flags_for_missing_scopes_names_only_enabled_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup(tmp_path, monkeypatch, "channel_member_scopes = true\ndirectory_scopes = true\n")
    cfg = load_config()
    assert flags_for_missing_scopes(cfg, ["TeamMember.Read.All"]) == ["channel_member_scopes"]
    assert flags_for_missing_scopes(cfg, ["user.readbasic.all"]) == ["directory_scopes"]
    assert flags_for_missing_scopes(cfg, ["Files.ReadWrite.All"]) == []
    assert flags_for_missing_scopes(cfg, []) == []


def test_unconsented_scopes_lists_what_the_cache_lacks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup(tmp_path, monkeypatch, "channel_member_scopes = true\n")
    missing = auth.unconsented_scopes(load_config())
    # The member scopes imply the channel read scopes, so those are missing too.
    assert {"ChannelMember.Read.All", "TeamMember.Read.All"} <= set(missing)
    assert "Mail.ReadWrite" not in missing and missing == sorted(missing)


def test_verify_login_passes_when_the_stored_grant_covers_every_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup(tmp_path, monkeypatch)
    with patch("blumkin.auth.create_credential", return_value=MagicMock()) as made:
        verify_login(load_config())
    assert made.call_args.kwargs == {"allow_interactive": False}


def test_verify_login_does_not_claim_success_when_the_refresh_still_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup(tmp_path, monkeypatch)
    failure = AuthRequiredError("Silent token refresh failed.")
    with (
        patch("blumkin.auth.create_credential", side_effect=failure),
        pytest.raises(AuthRequiredError, match="sign-in finished, but a check afterwards failed"),
    ):
        verify_login(load_config())


def test_verify_login_ignores_a_transient_network_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup(tmp_path, monkeypatch)
    with patch("blumkin.auth.create_credential", side_effect=AuthTransientError("offline")):
        verify_login(load_config())


def test_a_scope_in_two_groups_names_every_enabled_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup(tmp_path, monkeypatch, "channel_member_scopes = true\nchannel_manage_scopes = true\n")
    cfg = load_config()
    assert flags_for_missing_scopes(cfg, ["TeamMember.Read.All"]) == [
        "channel_manage_scopes",
        "channel_member_scopes",
    ]


@pytest.mark.parametrize(("code", "declined"), [("AADSTS65001", False), ("AADSTS65004", True)])
def test_both_consent_codes_map_to_the_consent_error_and_keep_their_code(
    code: str, declined: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup(tmp_path, monkeypatch, "channel_member_scopes = true\n")
    with pytest.raises(AuthRequiredError) as caught:
        _call(_credential(f"invalid_grant: {code}: consent"))
    message = str(caught.value)
    assert code in message and ("declined" in message) is declined
    assert "was not revoked or expired" in message


def test_a_cache_that_does_not_parse_is_unknown_not_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup(tmp_path, monkeypatch, "channel_member_scopes = true\n")
    (tmp_path / "profiles" / "default" / "msal_token_cache.json").write_text("{")
    assert auth.unconsented_scopes(load_config()) == []


def test_every_enabled_flag_that_brings_a_missing_scope_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Implied flags cannot be told from written ones in the loaded config, so all are named."""
    _setup(tmp_path, monkeypatch, "channel_member_scopes = true\nchannel_write_scopes = true\n")
    cfg = load_config()
    assert flags_for_missing_scopes(cfg, ["ChannelMessage.Send"]) == ["channel_write_scopes"]
    assert flags_for_missing_scopes(cfg, ["ChannelMessage.Read.All"]) == ["channel_scopes"]
    assert flags_for_missing_scopes(cfg, ["TeamMember.Read.All"]) == ["channel_member_scopes"]


def test_verify_login_keeps_the_real_cause_for_a_non_consent_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup(tmp_path, monkeypatch)
    for cause in (
        AuthRequiredError("Authentication required. Run `blumkin auth login` on a TTY."),
        AuthRequiredError("Microsoft refresh token was revoked or expired. Run `auth login`."),
    ):
        with (
            patch("blumkin.auth.create_credential", side_effect=cause),
            pytest.raises(AuthRequiredError) as caught,
        ):
            verify_login(load_config())
        assert str(cause) in str(caught.value)
        assert "stored grant does not cover" not in str(caught.value)
        assert "auth logout" not in str(caught.value)  # no advice that contradicts the cause


def test_a_cache_with_no_access_token_for_the_client_lists_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup(tmp_path, monkeypatch, "channel_member_scopes = true\n")
    cache = {"AccessToken": {}, "RefreshToken": {"r": {"secret": "x"}}}
    (tmp_path / "profiles" / "default" / "msal_token_cache.json").write_text(json.dumps(cache))
    assert auth.unconsented_scopes(load_config()) == []


def test_verify_login_does_not_repeat_run_login_when_consent_did_not_stick(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup(tmp_path, monkeypatch, "channel_member_scopes = true\n")
    cause = auth._consent_required_error(load_config(), "AADSTS65001")
    assert "Run `blumkin auth login`" in str(cause)  # the plain error still says it
    with (
        patch("blumkin.auth.create_credential", side_effect=cause),
        pytest.raises(AuthRequiredError) as caught,
    ):
        verify_login(load_config())
    message = str(caught.value)
    assert "still not granted" in message and "tenant admin" in message
    assert "What is missing:" in message and "TeamMember.Read.All" in message
    assert "Run `blumkin auth login`" not in message  # the person just did
    assert "auth logout" not in message


def test_the_consent_error_reads_the_token_cache_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup(tmp_path, monkeypatch, "channel_member_scopes = true\n")
    reads: list[str] = []
    real = auth.secret_store.read_text

    def counted(cfg: object, kind: str) -> str | None:
        reads.append(kind)
        return real(cfg, kind)  # type: ignore[arg-type]

    monkeypatch.setattr(auth.secret_store, "read_text", counted)
    auth._consent_required_error(load_config(), "AADSTS65001")
    assert reads.count("token_cache") == 1  # a second read is a second Keychain prompt


def test_a_consent_error_carries_its_own_hint_not_the_generic_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json as json_module

    from click.testing import CliRunner

    from blumkin.auth import ScopeConsentRequiredError
    from blumkin.cli import main
    from blumkin.skills.errors import classify_exception

    _setup(tmp_path, monkeypatch, "channel_member_scopes = true\n")
    cause = auth._consent_required_error(load_config(), "AADSTS65001")
    assert classify_exception(cause).hint == ScopeConsentRequiredError.HINT
    with patch("blumkin.auth.create_credential", side_effect=cause):
        result = CliRunner().invoke(main, ["--json", "auth", "refresh"])
    assert result.exit_code != 0
    hint = json_module.loads(result.output.strip().splitlines()[-1])["hint"]
    assert "tenant admin" in hint and "consent page" in hint
    assert "(or `blumkin auth refresh`" not in hint  # the generic hint is not used


@pytest.mark.parametrize("as_json", [False, True])
def test_a_consent_failure_after_login_carries_the_consent_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, as_json: bool
) -> None:
    from click.testing import CliRunner

    from blumkin.cli import main

    _setup(tmp_path, monkeypatch, "channel_member_scopes = true\n")
    cause = auth._consent_required_error(load_config(), "AADSTS65001")
    with (
        patch("blumkin.providers.microsoft.create_credential"),
        patch("blumkin.providers.microsoft.save_token_cache"),
        patch("blumkin.auth.create_credential", side_effect=cause),
    ):
        args = (["--json"] if as_json else []) + ["auth", "login"]
        result = CliRunner().invoke(main, args)
    assert result.exit_code != 0
    if as_json:
        hint = json.loads(result.output.strip().splitlines()[-1])["hint"]
    else:
        hint = result.output
    assert "tenant admin" in hint and "consent page" in hint
    assert "Run `blumkin auth login` on a TTY, then retry." not in hint
