"""Unit tests for config loading and multi-profile resolution."""

from __future__ import annotations

import json
import re
import stat
import sys
from pathlib import Path

import pytest

from blumkin import auth
from blumkin.config import (
    CONFIRM_COOLDOWN_FLOOR_SECONDS,
    DEFAULT_CONFIRM_COOLDOWN_SECONDS,
    DEFAULT_RSVP_FRESHNESS_SECONDS,
    DEFAULT_TOKEN_REVERIFY_AFTER,
    NAMED_LAYOUT_TOP_LEVEL_TABLES,
    RSVP_FRESHNESS_FLOOR_SECONDS,
    _profile_tables,
    list_profiles,
    load_browser_setup,
    load_config,
)
from blumkin.providers import google_auth
from blumkin.providers.kind import ProviderConfigError


def test_load_config_from_toml(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        '[profiles.default]\nclient_id = "abc-123"\ntenant_id = "contoso.com"\ndefault_tz = "UTC"\n'
    )
    cfg = load_config()
    assert cfg.client_id == "abc-123"
    assert cfg.tenant_id == "contoso.com"
    assert cfg.default_tz == "UTC"
    assert cfg.config_dir == tmp_path
    assert cfg.profile == "default"
    assert cfg.tags == ()
    assert cfg.token_cache_path == tmp_path / "profiles" / "default" / "msal_token_cache.json"
    assert cfg.wo1162425_scopes is False
    assert cfg.google_oauth_client_file is None
    assert cfg.message_policy.forbid_unicode_dashes is True
    assert cfg.message_policy.honor_client_signature_suppression is True


def test_message_policy_overrides_load_from_profile_table(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        "\n".join(
            [
                "[profiles.default]",
                'client_id = "abc-123"',
                "[profiles.default.message_policy]",
                "forbid_unicode_dashes = false",
                "honor_client_signature_suppression = false",
                "",
            ]
        )
    )
    cfg = load_config()
    assert cfg.message_policy.forbid_unicode_dashes is False
    assert cfg.message_policy.honor_client_signature_suppression is False


def test_message_policy_rejects_unknown_keys(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        '[profiles.default]\nclient_id = "abc-123"\n'
        "[profiles.default.message_policy]\nforbid_unicode_dashes = false\n"
        "forbid_unicode_dash = true\n"
    )
    with pytest.raises(ProviderConfigError, match="unknown key.*forbid_unicode_dash"):
        load_config()


def test_token_reverify_after_defaults_to_24_hours(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text('[profiles.default]\nclient_id = "abc-123"\n')

    cfg = load_config()

    assert cfg.token_reverify_after == DEFAULT_TOKEN_REVERIFY_AFTER


@pytest.mark.parametrize(
    ("raw", "seconds"),
    [('"24h"', 24 * 60 * 60), ('"30m"', 30 * 60), ("0", None), ('"never"', None)],
)
def test_token_reverify_after_parses_supported_forms(
    raw: str, seconds: int | None, tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        f'[profiles.default]\nclient_id = "abc-123"\ntoken_reverify_after = {raw}\n'
    )

    cfg = load_config()

    if seconds is None:
        assert cfg.token_reverify_after is None
    else:
        assert cfg.token_reverify_after is not None
        assert int(cfg.token_reverify_after.total_seconds()) == seconds


def test_token_reverify_after_rejects_invalid_values(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        '[profiles.default]\nclient_id = "abc-123"\ntoken_reverify_after = "later"\n'
    )

    with pytest.raises(ProviderConfigError, match="invalid token_reverify_after"):
        load_config()


def test_token_reverify_after_rejects_values_over_one_week(tmp_path: Path, monkeypatch) -> None:
    """The agent's idle-exit window only covers up to 1w (rust-agent/src/server.rs)."""
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        '[profiles.default]\nclient_id = "abc-123"\ntoken_reverify_after = "2w"\n'
    )

    with pytest.raises(ProviderConfigError, match="exceeds the maximum of 1w"):
        load_config()


def test_token_reverify_after_rejects_an_absurdly_large_amount_without_overflowing(
    tmp_path: Path, monkeypatch
) -> None:
    """A huge amount must raise `ProviderConfigError`, not a bare `OverflowError`."""
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        '[profiles.default]\nclient_id = "abc-123"\ntoken_reverify_after = "1000000000w"\n'
    )

    with pytest.raises(ProviderConfigError, match="exceeds the maximum of 1w"):
        load_config()


def test_credential_env_vars_do_not_override_toml(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("BLUMKIN_CLIENT_ID", "from-env")
    monkeypatch.setenv("BLUMKIN_TENANT_ID", "env.tenant")
    monkeypatch.setenv("BLUMKIN_TZ", "Europe/London")
    (tmp_path / "config.toml").write_text(
        '[profiles.default]\nclient_id = "from-file"\n'
        'tenant_id = "file.tenant"\ndefault_tz = "UTC"\n'
    )
    cfg = load_config()
    assert cfg.client_id == "from-file"
    assert cfg.tenant_id == "file.tenant"
    assert cfg.default_tz == "UTC"


def test_flat_config_without_profiles_table_raises(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text('client_id = "abc"\ntenant_id = "contoso.com"\n')
    with pytest.raises(ProviderConfigError, match=r"must use \[profiles\.<name>\]"):
        load_config()


def test_flat_config_with_default_profile_excludes_it_from_the_stray_keys(
    tmp_path: Path, monkeypatch
) -> None:
    """default_profile is a recognized top-level key even without [profiles.*] -
    the error must name only the keys that are actually stray."""
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text('default_profile = "work"\nclient_id = "abc"\n')
    with pytest.raises(ProviderConfigError, match=r"flat top-level keys \(client_id\)"):
        load_config()


def test_google_oauth_client_file_loads_client_id(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    oauth = tmp_path / "desktop-client.json"
    oauth.write_text(
        '{"installed": {"client_id": "gid.apps.googleusercontent.com", '
        '"client_secret": "not-a-secret"}}'
    )
    (tmp_path / "config.toml").write_text(
        "[profiles.default]\n"
        'provider = "google"\n'
        f'google_oauth_client_file = "{oauth}"\n'
        'default_tz = "UTC"\n'
    )
    cfg = load_config()
    assert cfg.provider.value == "google"
    assert cfg.client_id == "gid.apps.googleusercontent.com"
    assert cfg.google_oauth_client_file == oauth


def test_google_oauth_endpoints_default_to_empty(tmp_path: Path, monkeypatch) -> None:
    """No toml override: the empty sentinel lets ``_client_config`` fall back (issue #368)."""
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text('[profiles.default]\nclient_id = "abc-123"\n')
    cfg = load_config()
    assert cfg.google_auth_uri == ""
    assert cfg.google_token_uri == ""
    assert cfg.google_redirect_uris == ()


def test_google_oauth_endpoints_load_from_toml(tmp_path: Path, monkeypatch) -> None:
    """Explicit ``config.toml`` overrides for the non-secret OAuth endpoints (issue #368)."""
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        "[profiles.default]\n"
        'provider = "google"\n'
        'client_id = "abc-123"\n'
        'google_auth_uri = "https://toml.example/auth"\n'
        'google_token_uri = "https://toml.example/token"\n'
        'google_redirect_uris = ["http://toml.example/callback"]\n'
    )
    cfg = load_config()
    assert cfg.google_auth_uri == "https://toml.example/auth"
    assert cfg.google_token_uri == "https://toml.example/token"
    assert cfg.google_redirect_uris == ("http://toml.example/callback",)


@pytest.mark.parametrize(
    "toml_key",
    ["google_auth_uri", "google_token_uri"],
)
def test_google_oauth_endpoint_rejects_non_string(
    tmp_path: Path, monkeypatch, toml_key: str
) -> None:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        f'[profiles.default]\nclient_id = "abc"\n{toml_key} = 1\n'
    )
    with pytest.raises(ProviderConfigError, match=toml_key):
        load_config()


def test_google_redirect_uris_rejects_non_list_of_strings(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        '[profiles.default]\nclient_id = "abc"\ngoogle_redirect_uris = "not-a-list"\n'
    )
    with pytest.raises(ProviderConfigError, match="google_redirect_uris"):
        load_config()


def test_missing_tenant_and_tz_have_no_code_defaults(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text('[profiles.default]\nclient_id = "abc"\n')
    cfg = load_config()
    assert cfg.tenant_id == ""
    assert cfg.default_tz == ""
    assert cfg.provider.value == "microsoft"


def _write_multi_profile(tmp_path: Path, oauth: Path | None = None) -> None:
    oauth_line = ""
    if oauth is not None:
        oauth_line = f'google_oauth_client_file = "{oauth}"\n'
    (tmp_path / "config.toml").write_text(
        'default_profile = "work"\n'
        "\n"
        "[profiles.personal]\n"
        'provider = "google"\n'
        'default_tz = "America/New_York"\n'
        f"{oauth_line}"
        'tags = ["@personal", "personal", "google", "gmail"]\n'
        "\n"
        "[profiles.work]\n"
        'provider = "microsoft"\n'
        'client_id = "ms-client"\n'
        'tenant_id = "brk.tech"\n'
        'default_tz = "America/New_York"\n'
        'tags = ["@work", "work", "microsoft", "m365"]\n'
        "\n"
        "[profiles.work.mail.signature]\n"
        "enabled = true\n"
        'name = "Ada"\n'
    )


def test_multi_profile_default_and_token_paths(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    monkeypatch.delenv("BLUMKIN_PROFILE", raising=False)
    oauth = tmp_path / "desktop-client.json"
    oauth.write_text(
        '{"installed": {"client_id": "gid.apps.googleusercontent.com", '
        '"client_secret": "not-a-secret"}}'
    )
    _write_multi_profile(tmp_path, oauth)
    cfg = load_config()
    assert cfg.profile == "work"
    assert cfg.provider.value == "microsoft"
    assert cfg.client_id == "ms-client"
    assert cfg.mail_signature.enabled is True
    assert cfg.mail_signature.name == "Ada"
    assert cfg.tags == ("@work", "m365", "microsoft", "work")
    assert cfg.profile_dir == tmp_path / "profiles" / "work"
    assert cfg.token_cache_path == tmp_path / "profiles" / "work" / "msal_token_cache.json"
    assert cfg.config_path == tmp_path / "config.toml"


def test_load_config_by_tag_and_cli_profile_wins_over_env(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    oauth = tmp_path / "desktop-client.json"
    oauth.write_text(
        '{"installed": {"client_id": "gid.apps.googleusercontent.com", '
        '"client_secret": "not-a-secret"}}'
    )
    _write_multi_profile(tmp_path, oauth)
    monkeypatch.setenv("BLUMKIN_PROFILE", "work")
    cfg = load_config(profile="@personal")
    assert cfg.profile == "personal"
    assert cfg.provider.value == "google"
    assert cfg.google_token_path == tmp_path / "profiles" / "personal" / "google_token.json"


def test_load_config_blumkin_profile_env(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    oauth = tmp_path / "desktop-client.json"
    oauth.write_text(
        '{"installed": {"client_id": "gid.apps.googleusercontent.com", '
        '"client_secret": "not-a-secret"}}'
    )
    _write_multi_profile(tmp_path, oauth)
    monkeypatch.setenv("BLUMKIN_PROFILE", "gmail")
    cfg = load_config()
    assert cfg.profile == "personal"


def test_load_config_ambiguous_without_default_raises(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    monkeypatch.delenv("BLUMKIN_PROFILE", raising=False)
    (tmp_path / "config.toml").write_text(
        "[profiles.a]\n"
        'client_id = "a"\n'
        'tags = ["one"]\n'
        "\n"
        "[profiles.b]\n"
        'client_id = "b"\n'
        'tags = ["two"]\n'
    )
    with pytest.raises(ProviderConfigError, match="multiple profiles"):
        load_config()


def test_load_config_unknown_selector_raises(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text('[profiles.work]\nclient_id = "ms"\ntags = ["@work"]\n')
    with pytest.raises(ProviderConfigError, match="matches no profile"):
        load_config(profile="@personal")


def test_load_config_duplicate_tag_raises(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        "[profiles.a]\n"
        'client_id = "a"\n'
        'tags = ["shared"]\n'
        "\n"
        "[profiles.b]\n"
        'client_id = "b"\n'
        'tags = ["@Shared"]\n'
    )
    with pytest.raises(ProviderConfigError, match="multiple profiles by tag"):
        load_config(profile="shared")


def test_load_config_name_vs_other_tag_raises(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    monkeypatch.delenv("BLUMKIN_PROFILE", raising=False)
    (tmp_path / "config.toml").write_text(
        "[profiles.work]\n"
        'client_id = "ms"\n'
        'provider = "microsoft"\n'
        "\n"
        "[profiles.personal]\n"
        'client_id = "gid"\n'
        'provider = "google"\n'
        'tags = ["work"]\n'
    )
    with pytest.raises(ProviderConfigError, match="name/tag"):
        load_config(profile="work")
    # @-prefix is tag-only: resolves to personal, not the profile named work.
    assert load_config(profile="@work").profile == "personal"


def test_list_profiles_safe_summaries(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    oauth = tmp_path / "desktop-client.json"
    oauth.write_text(
        '{"installed": {"client_id": "gid.apps.googleusercontent.com", '
        '"client_secret": "not-a-secret"}}'
    )
    _write_multi_profile(tmp_path, oauth)
    work_dir = tmp_path / "profiles" / "work"
    work_dir.mkdir(parents=True)
    (work_dir / "msal_token_cache.json").write_text("{}")
    (work_dir / "auth_record.json").write_text("{}")
    personal_dir = tmp_path / "profiles" / "personal"
    personal_dir.mkdir(parents=True)
    (personal_dir / "google_token.json").write_text("{}")

    summaries = list_profiles()
    assert [item["name"] for item in summaries] == ["personal", "work"]
    work = summaries[1]
    assert work["is_default"] is True
    assert work["provider"] == "microsoft"
    assert work["auth_present"]["msal_token_cache"] is True
    assert work["auth_present"]["auth_record"] is True
    assert work["auth_present"]["google_token"] is False
    personal = summaries[0]
    assert personal["is_default"] is False
    assert personal["provider"] == "google"
    assert personal["auth_present"]["google_token"] is True
    dumped = json.dumps(summaries)
    assert "not-a-secret" not in dumped
    assert "ms-client" not in dumped


def test_list_profiles_tolerates_one_bad_profile(tmp_path: Path, monkeypatch) -> None:
    """A single profile with an invalid ``provider`` must not hide every other profile.

    Before this fix, `list_profiles()` called `load_config(profile=name)` per
    profile, and `load_config()` raises `ProviderConfigError` while
    resolving an invalid `provider` - aborting the *entire* `blumkin
    profiles list`/`doctor` call, hiding every other, perfectly healthy
    profile too (issue #293, scenario 1).
    """
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        "[profiles.personal]\n"
        'provider = "microsoft"\n'
        'client_id = "abc"\n'
        "\n"
        "[profiles.broken]\n"
        'provider = "chart"\n'  # typo: should be "microsoft"
        'client_id = "xyz"\n'
    )

    summaries = {item["name"]: item for item in list_profiles()}

    assert set(summaries) == {"personal", "broken"}
    assert summaries["personal"]["provider"] == "microsoft"
    assert "error" not in summaries["personal"]
    assert summaries["broken"]["provider"] == ""
    assert "error" in summaries["broken"]


def test_list_profiles_reports_auth_present_despite_an_invalid_provider(
    tmp_path: Path, monkeypatch
) -> None:
    """`auth_present` must reflect real on-disk credentials even when `provider` is invalid.

    The credential's location on disk (`auth_record_path` / `token_cache_path`
    / `google_token_path`) only ever depends on `config_dir`/`profile`, never
    on `provider` - so a profile that later got a typo'd `provider` must not
    suddenly be reported as logged out when its credential is still sitting
    on disk untouched (issue #293, scenario 2).
    """
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        "[profiles.broken]\n"
        'provider = "chart"\n'  # typo: should be "microsoft"
        'client_id = "xyz"\n'
    )
    profile_dir = tmp_path / "profiles" / "broken"
    profile_dir.mkdir(parents=True)
    (profile_dir / "msal_token_cache.json").write_text("{}")
    (profile_dir / "auth_record.json").write_text("{}")

    summaries = {item["name"]: item for item in list_profiles()}

    assert summaries["broken"]["auth_present"]["msal_token_cache"] is True
    assert summaries["broken"]["auth_present"]["auth_record"] is True
    assert "error" in summaries["broken"]


def test_list_profiles_does_not_abort_on_an_invalid_token_reverify_after(
    tmp_path: Path, monkeypatch
) -> None:
    """An invalid/over-cap `token_reverify_after` must not abort the whole listing.

    `auth_present` is computed via a probe cfg built outside `list_profiles`'s
    per-field try/except guards, so it must never parse `token_reverify_after`
    itself (PR #346 review) - a bad value here would otherwise raise
    `ProviderConfigError` while building the probe and hide every profile's
    summary, not just this one's.
    """
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        "[profiles.broken]\n"
        'client_id = "xyz"\n'
        'token_reverify_after = "2w"\n'  # exceeds the 1w cap
        "\n"
        "[profiles.fine]\n"
        'client_id = "abc"\n'
    )

    summaries = {item["name"]: item for item in list_profiles()}

    assert "error" in summaries["broken"]
    assert summaries["fine"].get("error") is None


def test_list_profiles_reports_malformed_tags_as_a_per_profile_error(
    tmp_path: Path, monkeypatch
) -> None:
    """Malformed ``tags`` on one profile must not blank out its provider/auth_present.

    Loading the provider, resolving tags, and checking `auth_present` are
    three independent concerns; a malformed `tags` entry on `broken` must
    still leave `broken`'s valid `provider` and `auth_present` intact,
    surfaced instead as a per-profile `error` (issue #293).
    """
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        "[profiles.broken]\n"
        'provider = "microsoft"\n'
        'client_id = "xyz"\n'
        "tags = [7]\n"  # malformed: entries must be strings
    )
    profile_dir = tmp_path / "profiles" / "broken"
    profile_dir.mkdir(parents=True)
    (profile_dir / "auth_record.json").write_text("{}")

    summaries = {item["name"]: item for item in list_profiles()}

    assert summaries["broken"]["auth_present"]["auth_record"] is True
    assert summaries["broken"]["provider"] == "microsoft"
    assert summaries["broken"]["tags"] == []
    assert "error" in summaries["broken"]


def test_list_profiles_reports_an_unreadable_google_oauth_client_file_as_an_error(
    tmp_path: Path, monkeypatch
) -> None:
    """A missing/unreadable ``google_oauth_client_file`` must surface as a per-profile error.

    `load_config()` resolves a blank `client_id` from `google_oauth_client_file`
    and raises `ProviderConfigError` if that file is missing or malformed -
    `list_profiles()` must perform (and tolerate a failure of) the same
    check directly, rather than silently reporting the profile as healthy
    with no `client_id` and no explanation (issue #293 review, round 1).
    """
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        "[profiles.g]\n"
        'provider = "google"\n'
        'google_oauth_client_file = "/nope/does-not-exist.json"\n'
    )

    summaries = {item["name"]: item for item in list_profiles()}

    assert summaries["g"]["provider"] == "google"
    assert "error" in summaries["g"]


def test_list_profiles_reports_invalid_preferences_as_an_error(tmp_path: Path, monkeypatch) -> None:
    """A malformed ``[profiles.<name>.preferences]`` table must surface as a per-profile error.

    `load_config()` raises `ProviderConfigError` for a non-table
    `preferences` value (or an invalid `font_size`) - `list_profiles()`
    must perform (and tolerate a failure of) the same check directly
    instead of silently reporting the profile as healthy (issue #293
    review, round 1).
    """
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        "[profiles.broken]\n"
        'provider = "microsoft"\n'
        'client_id = "abc"\n'
        'preferences = "not-a-table"\n'
    )

    summaries = {item["name"]: item for item in list_profiles()}

    assert summaries["broken"]["provider"] == "microsoft"
    assert "error" in summaries["broken"]


def test_list_profiles_reports_invalid_account_type_as_an_error(
    tmp_path: Path, monkeypatch
) -> None:
    """An invalid ``account_type`` must surface as a per-profile error, not only later via
    ``load_config()`` (issue #297 review) - otherwise ``blumkin profiles list`` reports the
    profile as healthy and the typo only bites on first actual use.
    """
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        "[profiles.broken]\n"
        'client_id = "abc"\n'
        'account_type = "consumer"\n'  # typo: should be "personal"
        "\n"
        "[profiles.fine]\n"
        'client_id = "xyz"\n'
        'account_type = "personal"\n'
    )

    summaries = {item["name"]: item for item in list_profiles()}

    assert "account_type" in summaries["broken"]["error"]
    assert summaries["fine"].get("error") is None


def test_resolve_by_selector_still_rejects_a_sibling_profiles_malformed_tags(
    tmp_path: Path, monkeypatch
) -> None:
    """A sibling profile's malformed ``tags`` must still abort selector resolution.

    `list_profiles()` gained tolerance for a malformed `provider`/`tags` on
    one profile, but the actual account-selection path
    (`load_config(profile=...)` -> `_resolve_by_selector`) must keep raising
    when *any* profile's `tags` is unparseable, rather than treating it as
    "no tags" for that profile and resolving around it - an early attempt
    at this fix did exactly that, which would have silently misrouted
    `--profile shared` to `work` instead of raising (issue #293, scenario 3
    - this must never regress).
    """
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    monkeypatch.delenv("BLUMKIN_PROFILE", raising=False)
    (tmp_path / "config.toml").write_text(
        "[profiles.work]\n"
        'provider = "microsoft"\n'
        'client_id = "ms-client"\n'
        'tags = ["shared"]\n'
        "\n"
        "[profiles.personal]\n"
        'provider = "google"\n'
        'tags = ["shared", 7]\n'  # malformed: 7 is not a string
    )

    with pytest.raises(ProviderConfigError, match="tags entries must be"):
        load_config(profile="shared")


def test_resolve_by_selector_still_fails_closed_on_a_genuine_tag_collision(
    tmp_path: Path, monkeypatch
) -> None:
    """The real ``--profile``/``BLUMKIN_PROFILE`` selection path stays fail-closed/loud.

    Two profiles that both carry a well-formed, matching tag must still
    make selector resolution raise on the ambiguity rather than silently
    picking one of them - the collision scan itself, not just malformed-tag
    parsing, must keep failing closed (issue #293, scenario 3).
    """
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    monkeypatch.delenv("BLUMKIN_PROFILE", raising=False)
    (tmp_path / "config.toml").write_text(
        "[profiles.work]\n"
        'provider = "microsoft"\n'
        'client_id = "ms-client"\n'
        'tags = ["shared"]\n'
        "\n"
        "[profiles.personal]\n"
        'provider = "google"\n'
        'tags = ["shared"]\n'
    )

    with pytest.raises(ProviderConfigError, match="multiple profiles"):
        load_config(profile="shared")


def test_missing_config_has_zero_profiles(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    monkeypatch.delenv("BLUMKIN_PROFILE", raising=False)
    assert list_profiles() == []
    with pytest.raises(ProviderConfigError, match="no profiles configured"):
        load_config()


def test_default_profile_alone_raises(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    monkeypatch.delenv("BLUMKIN_PROFILE", raising=False)
    (tmp_path / "config.toml").write_text('default_profile = "work"\n')
    with pytest.raises(ProviderConfigError, match="default_profile set but no profiles"):
        load_config()
    with pytest.raises(ProviderConfigError, match="default_profile set but no profiles"):
        list_profiles()


def test_empty_profiles_table_raises(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text('client_id = "abc"\n[profiles]\n')
    with pytest.raises(ProviderConfigError, match="profiles table is empty"):
        load_config()


def test_named_profiles_reject_stray_flat_keys(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        'client_id = "legacy-ms"\n'
        'tenant_id = "contoso.com"\n'
        "\n"
        "[profiles.personal]\n"
        'provider = "google"\n'
        'client_id = "gid"\n'
    )
    with pytest.raises(ProviderConfigError, match="cannot mix top-level flat keys"):
        load_config()


def test_profile_name_rejects_path_separators(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        'default_profile = "evil"\n[profiles."../../x"]\nclient_id = "ms"\n'
    )
    with pytest.raises(ProviderConfigError, match="single path segment"):
        load_config()


def test_profile_names_reject_case_collision(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        '[profiles.Work]\nclient_id = "a"\n\n[profiles.work]\nclient_id = "b"\n'
    )
    with pytest.raises(ProviderConfigError, match="case-insensitive"):
        load_config()


def test_named_profile_secret_writes_under_profile_dir(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    monkeypatch.delenv("BLUMKIN_PROFILE", raising=False)
    oauth = tmp_path / "desktop-client.json"
    oauth.write_text(
        '{"installed": {"client_id": "gid.apps.googleusercontent.com", '
        '"client_secret": "not-a-secret"}}'
    )
    _write_multi_profile(tmp_path, oauth)

    work = load_config(profile="work")
    auth._cache_bound_cfg = work
    auth._cache_bound_key = auth._cache_key(work)
    auth._token_cache.deserialize("")
    auth._token_cache.has_state_changed = True
    auth.save_token_cache(work)
    assert work.token_cache_path.is_file()
    assert work.token_cache_path == tmp_path / "profiles" / "work" / "msal_token_cache.json"
    assert not (tmp_path / "msal_token_cache.json").exists()

    class _Record:
        def serialize(self) -> str:
            return '{"homeAccountId":"test"}'

    auth._save_auth_record(work, _Record())  # type: ignore[arg-type]
    assert work.auth_record_path == tmp_path / "profiles" / "work" / "auth_record.json"
    assert work.auth_record_path.is_file()
    assert not (tmp_path / "auth_record.json").exists()

    personal = load_config(profile="personal")

    class _Creds:
        def to_json(self) -> str:
            return (
                '{"token": "t", "refresh_token": "r", '
                '"token_uri": "https://oauth2.googleapis.com/token", "client_id": "gid"}'
            )

    google_auth._save_credentials(personal, _Creds())  # type: ignore[arg-type]
    assert personal.google_token_path == tmp_path / "profiles" / "personal" / "google_token.json"
    assert personal.google_token_path.is_file()
    assert not (tmp_path / "google_token.json").exists()

    work.token_cache_path.unlink()
    auth._token_cache.has_state_changed = True
    auth._save_bound_token_cache_at_exit()
    assert work.token_cache_path.is_file()
    assert stat.S_IMODE(work.profile_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE((tmp_path / "profiles").stat().st_mode) == 0o700
    assert stat.S_IMODE(tmp_path.stat().st_mode) == 0o700


def test_atexit_named_profile_refuses_symlinked_profiles_dir(tmp_path: Path, monkeypatch) -> None:
    if sys.platform == "win32":
        pytest.skip("symlink config-dir layout is a POSIX concern")
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        'default_profile = "work"\n[profiles.work]\nclient_id = "ms"\n'
    )
    real_profiles = tmp_path / "real-profiles"
    real_profiles.mkdir()
    profiles_link = tmp_path / "profiles"
    profiles_link.symlink_to(real_profiles)
    work = load_config(profile="work")
    auth._cache_bound_cfg = work
    auth._cache_bound_key = auth._cache_key(work)
    auth._token_cache.deserialize("")
    auth._token_cache.has_state_changed = True
    auth._save_bound_token_cache_at_exit()
    assert not work.token_cache_path.exists()
    assert not (real_profiles / "work" / "msal_token_cache.json").exists()


def test_preferences_conflicting_override_warns_but_profile_value_wins(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    (tmp_path / "config.toml").write_text(
        "[preferences]\n"
        "font_size = 11\n"
        "\n"
        "[profiles.personal]\n"
        'client_id = "b"\n'
        "[profiles.personal.preferences]\n"
        "font_size = 13\n"
    )
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    cfg = load_config(profile="personal")
    assert cfg.preferences.font_size == 13
    err = capsys.readouterr().err
    assert "personal" in err
    assert "preferences.font_size" in err
    assert "13" in err and "11" in err


def test_preferences_default_when_unset(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text('[profiles.default]\nclient_id = "abc"\n')
    cfg = load_config()
    assert cfg.preferences.font_name == ""
    assert cfg.preferences.font_size is None
    assert cfg.preferences.html_email is True


def test_preferences_font_size_must_be_a_positive_int(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "config.toml").write_text(
        '[profiles.default]\nclient_id = "abc"\n[profiles.default.preferences]\nfont_size = -1\n'
    )
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    with pytest.raises(ProviderConfigError, match="positive integer"):
        load_config()


def test_confirm_cooldown_seconds_below_floor_rejected(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "config.toml").write_text(
        '[profiles.default]\nclient_id = "abc"\n'
        "[profiles.default.preferences]\nconfirm_cooldown_seconds = 1\n"
    )
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    with pytest.raises(ProviderConfigError, match="at least"):
        load_config()


def test_confirm_cooldown_seconds_default_when_unset(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text('[profiles.default]\nclient_id = "abc"\n')
    cfg = load_config()
    assert cfg.preferences.confirm_cooldown_seconds == DEFAULT_CONFIRM_COOLDOWN_SECONDS


def test_confirm_cooldown_seconds_env_override(tmp_path: Path, monkeypatch) -> None:
    """The CI/test-only env override bypasses the file's floor/opt-out ceremony for 0."""
    (tmp_path / "config.toml").write_text(
        '[profiles.default]\nclient_id = "abc"\n'
        "[profiles.default.preferences]\nconfirm_cooldown_seconds = 45\n"
    )
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("BLUMKIN_CONFIRM_COOLDOWN_SECONDS", "0")
    cfg = load_config()
    assert cfg.preferences.confirm_cooldown_seconds == 0


def test_confirm_cooldown_seconds_env_override_still_enforces_floor(
    tmp_path: Path, monkeypatch
) -> None:
    (tmp_path / "config.toml").write_text('[profiles.default]\nclient_id = "abc"\n')
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("BLUMKIN_CONFIRM_COOLDOWN_SECONDS", str(CONFIRM_COOLDOWN_FLOOR_SECONDS - 1))
    with pytest.raises(ProviderConfigError, match="at least"):
        load_config()


def test_confirm_cooldown_seconds_from_config(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "config.toml").write_text(
        '[profiles.default]\nclient_id = "abc"\n'
        "[profiles.default.preferences]\nconfirm_cooldown_seconds = 45\n"
    )
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    cfg = load_config()
    assert cfg.preferences.confirm_cooldown_seconds == 45


def test_confirm_cooldown_seconds_zero_requires_understood_risk(
    tmp_path: Path, monkeypatch
) -> None:
    (tmp_path / "config.toml").write_text(
        '[profiles.default]\nclient_id = "abc"\n'
        "[profiles.default.preferences]\nconfirm_cooldown_seconds = 0\n"
    )
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    with pytest.raises(ProviderConfigError, match="i_understand_the_risk"):
        load_config()
    (tmp_path / "config.toml").write_text(
        '[profiles.default]\nclient_id = "abc"\n'
        "[profiles.default.preferences]\nconfirm_cooldown_seconds = 0\n"
        "i_understand_the_risk = true\n"
    )
    cfg = load_config()
    assert cfg.preferences.confirm_cooldown_seconds == 0


def test_rsvp_freshness_seconds_below_floor_rejected(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "config.toml").write_text(
        '[profiles.default]\nclient_id = "abc"\n'
        "[profiles.default.preferences]\nrsvp_freshness_seconds = 1\n"
    )
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    with pytest.raises(ProviderConfigError, match="at least"):
        load_config()


def test_rsvp_freshness_seconds_default_when_unset(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text('[profiles.default]\nclient_id = "abc"\n')
    cfg = load_config()
    assert cfg.preferences.rsvp_freshness_seconds == DEFAULT_RSVP_FRESHNESS_SECONDS


def test_rsvp_freshness_seconds_env_override(tmp_path: Path, monkeypatch) -> None:
    """The CI/test-only env override bypasses the file's floor/opt-out ceremony for 0."""
    (tmp_path / "config.toml").write_text(
        '[profiles.default]\nclient_id = "abc"\n'
        "[profiles.default.preferences]\nrsvp_freshness_seconds = 45\n"
    )
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("BLUMKIN_RSVP_FRESHNESS_SECONDS", "0")
    cfg = load_config()
    assert cfg.preferences.rsvp_freshness_seconds == 0


def test_rsvp_freshness_seconds_env_override_still_enforces_floor(
    tmp_path: Path, monkeypatch
) -> None:
    (tmp_path / "config.toml").write_text('[profiles.default]\nclient_id = "abc"\n')
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("BLUMKIN_RSVP_FRESHNESS_SECONDS", str(RSVP_FRESHNESS_FLOOR_SECONDS - 1))
    with pytest.raises(ProviderConfigError, match="at least"):
        load_config()


def test_rsvp_freshness_seconds_from_config(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "config.toml").write_text(
        '[profiles.default]\nclient_id = "abc"\n'
        "[profiles.default.preferences]\nrsvp_freshness_seconds = 45\n"
    )
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    cfg = load_config()
    assert cfg.preferences.rsvp_freshness_seconds == 45


def test_rsvp_freshness_seconds_zero_requires_understood_risk(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "config.toml").write_text(
        '[profiles.default]\nclient_id = "abc"\n'
        "[profiles.default.preferences]\nrsvp_freshness_seconds = 0\n"
    )
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    with pytest.raises(ProviderConfigError, match="i_understand_the_risk"):
        load_config()
    (tmp_path / "config.toml").write_text(
        '[profiles.default]\nclient_id = "abc"\n'
        "[profiles.default.preferences]\nrsvp_freshness_seconds = 0\n"
        "i_understand_the_risk = true\n"
    )
    cfg = load_config()
    assert cfg.preferences.rsvp_freshness_seconds == 0


def test_preferences_html_email_must_be_a_bool(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "config.toml").write_text(
        '[profiles.default]\nclient_id = "abc"\n'
        '[profiles.default.preferences]\nhtml_email = "sometimes"\n'
    )
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    with pytest.raises(ProviderConfigError, match="must be a boolean"):
        load_config()


@pytest.mark.parametrize("raw", ['html_email = "true"\n', "html_email = 1\n"])
def test_preferences_html_email_rejects_lenient_truthy_forms(
    raw: str, tmp_path: Path, monkeypatch
) -> None:
    """Unlike other config booleans, html_email is strict - it silently flips the
    wire format of every composed message, so a typo like 1/"true" must fail loudly."""
    (tmp_path / "config.toml").write_text(
        f'[profiles.default]\nclient_id = "abc"\n[profiles.default.preferences]\n{raw}'
    )
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    with pytest.raises(ProviderConfigError, match="must be a boolean"):
        load_config()


def test_preferences_profile_non_table_raises(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "config.toml").write_text(
        '[profiles.default]\nclient_id = "abc"\npreferences = "Calibri"\n'
    )
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    with pytest.raises(ProviderConfigError, match="profiles.default.preferences must be a table"):
        load_config()


def test_preferences_profile_override_wins_without_a_conflicting_value(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    (tmp_path / "config.toml").write_text(
        "[preferences]\n"
        'font_name = "Calibri"\n'
        "font_size = 11\n"
        "\n"
        "[profiles.personal]\n"
        'client_id = "b"\n'
        "[profiles.personal.preferences]\n"
        "html_email = false\n"
    )
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    cfg = load_config(profile="personal")
    assert cfg.preferences.font_name == "Calibri"
    assert cfg.preferences.font_size == 11
    assert cfg.preferences.html_email is False
    assert capsys.readouterr().err == ""


def test_preferences_top_level_alongside_profiles_does_not_trip_stray_key_check(
    tmp_path: Path, monkeypatch
) -> None:
    """[preferences] sits next to [profiles.*] (so do browser, cron and loop; see below)."""
    (tmp_path / "config.toml").write_text(
        '[preferences]\nfont_name = "Calibri"\n\n[profiles.work]\nclient_id = "a"\n'
    )
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    assert load_config().preferences.font_name == "Calibri"


def test_preferences_top_level_applies_to_every_profile(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "config.toml").write_text(
        "[preferences]\n"
        'font_name = "Calibri"\n'
        "font_size = 11\n"
        "html_email = false\n"
        "\n"
        "[profiles.work]\n"
        'client_id = "a"\n'
        "\n"
        "[profiles.personal]\n"
        'client_id = "b"\n'
    )
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    for name in ("work", "personal"):
        cfg = load_config(profile=name)
        assert cfg.preferences.font_name == "Calibri"
        assert cfg.preferences.font_size == 11
        assert cfg.preferences.html_email is False


def test_preferences_top_level_non_table_raises(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "config.toml").write_text(
        'preferences = "Calibri"\n\n[profiles.work]\nclient_id = "a"\n'
    )
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    with pytest.raises(ProviderConfigError, match="preferences must be a table"):
        load_config()


# --------------------------------------------------------------------------- issue #575

_ISSUE_575_CONFIG = """\
default_profile = "personal"

[profiles.personal]
provider = "google"
client_id = "abc.apps.googleusercontent.com"

[profiles.work]
provider = "microsoft"
client_id = "abc-123"
tenant_id = "00000000-0000-0000-0000-000000000000"

[browser]
default = "chrome"

[browser.tasks.youtube-transcript]
allowed_hosts = ["youtube.com", "*.youtube.com", "youtu.be"]
allowed_controls = ["More actions", "Show transcript"]
"""


def test_a_browser_table_with_tasks_sits_next_to_named_profiles(
    tmp_path: Path, monkeypatch
) -> None:
    """Exactly the layout `docs/browser-tasks.md` tells you to build (#575)."""
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text(_ISSUE_575_CONFIG)
    assert load_config(profile="personal").provider.value == "google"
    assert load_config(profile="work").provider.value == "microsoft"
    assert load_browser_setup().browser.default == "chrome"
    assert "youtube-transcript" in load_browser_setup().browser.tasks


def test_the_browser_table_can_come_before_the_profiles_too(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        'default_profile = "personal"\n'
        "\n"
        "[browser]\n"
        'default = "chrome"\n'
        "\n"
        "[browser.tasks.youtube-transcript]\n"
        'allowed_hosts = ["youtube.com"]\n'
        'allowed_controls = ["More actions"]\n'
        "\n"
        "[profiles.personal]\n"
        'provider = "google"\n'
        'client_id = "abc.apps.googleusercontent.com"\n'
    )
    assert load_config().provider.value == "google"
    setup = load_browser_setup()
    assert setup.browser.default == "chrome"
    assert "youtube-transcript" in setup.browser.tasks


@pytest.mark.parametrize("table", sorted(NAMED_LAYOUT_TOP_LEVEL_TABLES - {"profiles"}))
def test_every_allowed_top_level_table_sits_next_to_named_profiles(table: str) -> None:
    value: object = "a" if table == "default_profile" else {}
    assert _profile_tables({"profiles": {"a": {}}, table: value})[0] == {"a": {}}


def test_every_top_level_table_the_docs_show_beside_profiles_is_allowed() -> None:
    """A table the docs tell you to add must not be one the loader rejects (#575).

    Reads every fenced `toml` example in the README and `docs/`, so a newly documented
    top-level table fails here until the loader allows it next to `[profiles.*]`.
    """
    root = Path(__file__).resolve().parent.parent
    documented: set[str] = set()
    for path in [root / "README.md", *sorted((root / "docs").rglob("*.md"))]:
        for block in re.findall(r"```toml\r?\n(.*?)```", path.read_text(), re.S):
            documented.update(re.findall(r"^\[\[?([A-Za-z0-9_-]+)[.\]]", block, re.M))
    assert {"browser", "profiles"} <= documented, "the docs should show [browser] and profiles"
    assert documented <= NAMED_LAYOUT_TOP_LEVEL_TABLES, sorted(
        documented - NAMED_LAYOUT_TOP_LEVEL_TABLES
    )


def test_an_unknown_top_level_key_is_still_rejected_and_the_error_lists_the_allowed_tables() -> (
    None
):
    with pytest.raises(ProviderConfigError) as excinfo:
        _profile_tables({"profiles": {"a": {}}, "browsr": {}, "client_id": "x"})
    message = str(excinfo.value)
    assert "(browsr, client_id)" in message
    allowed = "allowed next to [profiles.*]: browser, cron, default_profile, loop, preferences"
    assert f"{allowed}, updates" in message
    # Only an old build rejects an allowed key, and an old build prints its own message, so
    # an "upgrade" hint here could never reach the person it was written for.
    assert "upgrade" not in message and "older than" not in message
