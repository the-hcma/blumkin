"""Unit tests for workspace provider factory and Microsoft adapter."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from blumkin.config import BlumkinConfig, MailSignatureConfig, PreferencesConfig, load_config
from blumkin.providers import get_provider
from blumkin.providers.google_provider import GoogleWorkspaceProvider
from blumkin.providers.kind import ProviderConfigError, ProviderKind, parse_provider_kind
from blumkin.providers.microsoft import MicrosoftWorkspaceProvider


def test_get_provider_returns_google() -> None:
    cfg = _cfg(provider=ProviderKind.GOOGLE)
    provider = get_provider(cfg)
    assert isinstance(provider, GoogleWorkspaceProvider)
    assert provider.kind is ProviderKind.GOOGLE


def test_get_provider_returns_microsoft() -> None:
    cfg = _cfg()
    provider = get_provider(cfg)
    assert isinstance(provider, MicrosoftWorkspaceProvider)
    assert provider.kind is ProviderKind.MICROSOFT


def test_load_config_provider_default(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text('[profiles.default]\nclient_id = "abc"\n')
    assert load_config().provider is ProviderKind.MICROSOFT


def test_load_config_provider_google(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        '[profiles.default]\nclient_id = "abc"\nprovider = "google"\n'
    )
    cfg = load_config()
    assert cfg.provider is ProviderKind.GOOGLE
    assert cfg.google_token_path == tmp_path / "profiles" / "default" / "google_token.json"


def test_load_config_provider_ignores_env(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        '[profiles.default]\nclient_id = "abc"\nprovider = "microsoft"\n'
    )
    monkeypatch.setenv("BLUMKIN_PROVIDER", "google")
    assert load_config().provider is ProviderKind.MICROSOFT


def test_load_config_provider_non_string_raises(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        '[profiles.default]\nclient_id = "abc"\nprovider = true\n'
    )
    with pytest.raises(ProviderConfigError, match="must be a string"):
        load_config()


def test_load_config_provider_toml(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        '[profiles.default]\nclient_id = "abc"\nprovider = "microsoft"\n'
    )
    assert load_config().provider is ProviderKind.MICROSOFT


def test_microsoft_provider_auth_login_delegates() -> None:
    cfg = _cfg()
    provider = MicrosoftWorkspaceProvider(cfg)
    with (
        patch("blumkin.providers.microsoft.create_credential") as cred,
        patch("blumkin.providers.microsoft.save_token_cache") as save,
        patch("blumkin.providers.microsoft.verify_login") as verify,
    ):
        provider.auth_login()
    cred.assert_called_once_with(cfg, allow_interactive=True)
    save.assert_called_once_with(cfg)
    verify.assert_called_once_with(cfg)  # a login is proven by a silent refresh (#991)


def test_microsoft_provider_delegates_calendar_today() -> None:
    cfg = _cfg()
    provider = MicrosoftWorkspaceProvider(cfg)
    with patch(
        "blumkin.providers.microsoft.calendar_today",
        new=AsyncMock(return_value={"date": "2026-08-29", "items": []}),
    ) as mocked:
        payload = asyncio.run(provider.calendar_today(tz_name="UTC"))
    assert payload["items"] == []
    mocked.assert_awaited_once()
    assert mocked.await_args is not None
    assert mocked.await_args.kwargs["config"] is cfg
    assert mocked.await_args.kwargs["tz_name"] == "UTC"


def test_parse_provider_kind_accepts_google() -> None:
    assert parse_provider_kind("google") is ProviderKind.GOOGLE
    assert parse_provider_kind("Google") is ProviderKind.GOOGLE


def test_parse_provider_kind_accepts_microsoft() -> None:
    assert parse_provider_kind("") is ProviderKind.MICROSOFT
    assert parse_provider_kind("Microsoft") is ProviderKind.MICROSOFT
    assert parse_provider_kind("microsoft") is ProviderKind.MICROSOFT


def test_parse_provider_kind_rejects_unknown() -> None:
    with pytest.raises(ProviderConfigError, match="unknown provider"):
        parse_provider_kind("m365")
    with pytest.raises(ProviderConfigError, match="unknown provider"):
        parse_provider_kind("yahoo")


def _cfg(*, provider: ProviderKind = ProviderKind.MICROSOFT) -> BlumkinConfig:
    return BlumkinConfig(
        client_id="abc",
        config_dir=Path("unused"),
        default_tz="UTC",
        email="",
        files_scopes=False,
        google_oauth_client_file=None,
        graph_timeout_seconds=60.0,
        mail_signature=MailSignatureConfig(),
        preferences=PreferencesConfig(),
        profile="default",
        provider=provider,
        tags=(),
        tenant_id="contoso.com",
        wo1162425_scopes=False,
    )
