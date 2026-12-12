"""Unit tests for blumkin.auth's Microsoft ``client_id`` keychain resolution (issue #368).

``_resolved_client_id`` prefers a vaulted ``ms_client_id`` app secret over
``cfg.client_id``, mirroring Google's ``client_secret`` precedence
(``_vaulted_or_file_client_secret`` in ``providers/google_auth.py``). It is
deliberately used only in ``create_credential`` (the actual token-acquisition
path), not in ``status_dict`` / ``_granted_scopes_from_cache`` - see the
docstring on ``_granted_scopes_from_cache`` for why (keeping ``status_dict``'s
existing "one keychain touch" guarantee for this slice).
"""

from __future__ import annotations

from dataclasses import replace as dataclasses_replace
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from blumkin import auth, keychain_unlock
from blumkin.config import BlumkinConfig, MailSignatureConfig, PreferencesConfig
from blumkin.providers.kind import ProviderKind


def _cfg(*, client_id: str) -> BlumkinConfig:
    return BlumkinConfig(
        client_id=client_id,
        config_dir=Path("unused"),
        default_tz="UTC",
        email="",
        files_scopes=False,
        google_oauth_client_file=None,
        graph_timeout_seconds=60.0,
        mail_signature=MailSignatureConfig(),
        preferences=PreferencesConfig(),
        profile="default",
        provider=ProviderKind.MICROSOFT,
        tags=(),
        tenant_id="brk.tech",
        wo1162425_scopes=False,
    )


def test_resolved_client_id_falls_back_to_toml_when_unvaulted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _cfg(client_id="toml-client-id")
    monkeypatch.setattr(auth, "read_app_secret", lambda cfg, kind: None)  # noqa: ARG005
    assert auth._resolved_client_id(cfg) == "toml-client-id"


def test_resolved_client_id_prefers_vaulted_value(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _cfg(client_id="toml-client-id")
    monkeypatch.setattr(
        auth,
        "read_app_secret",
        lambda cfg, kind: "vaulted-client-id",  # noqa: ARG005
    )
    assert auth._resolved_client_id(cfg) == "vaulted-client-id"


def test_create_credential_raises_when_neither_toml_nor_vault_has_a_client_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _cfg(client_id="")
    monkeypatch.setattr(auth, "read_app_secret_or_reason", lambda cfg, kind: (None, None))  # noqa: ARG005
    with pytest.raises(auth.ProviderConfigError, match="Missing client_id"):
        auth.create_credential(cfg)


def test_a_missing_client_id_names_a_locked_keychain_when_it_just_was(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _cfg(client_id="")
    monkeypatch.setattr(auth, "read_app_secret_or_reason", lambda cfg, kind: (None, None))  # noqa: ARG005
    monkeypatch.setattr(keychain_unlock, "_locked_at", keychain_unlock.time.monotonic())
    with pytest.raises(auth.ProviderConfigError, match=r"^Missing client_id: .*auth unlock"):
        auth.create_credential(cfg)


def test_create_credential_uses_vaulted_client_id_when_toml_is_blank(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A profile with no ``client_id`` in ``config.toml`` at all still authenticates once
    ``ms_client_id`` is vaulted (issue #368's "config.toml + keychain, no mandatory extra
    field" goal)."""
    cfg = _cfg(client_id="")
    monkeypatch.setattr(
        auth,
        "read_app_secret_or_reason",
        lambda cfg, kind: ("vaulted-client-id", None),  # noqa: ARG005
    )
    fake_cred = MagicMock(name="InteractiveBrowserCredential")
    with patch("blumkin.auth.InteractiveBrowserCredential", return_value=fake_cred) as ctor:
        with pytest.raises(auth.AuthRequiredError):
            auth.create_credential(cfg, allow_interactive=False)
    assert ctor.call_args.kwargs["client_id"] == "vaulted-client-id"


def test_create_credential_says_the_client_id_was_unreadable_not_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed keychain read must not be reported as 'edit config.toml' advice (#947)."""
    from blumkin import auth as auth_module

    cfg = _cfg(client_id="")
    reads: list[str] = []

    def _read(c: object, k: str) -> tuple[None, str]:
        reads.append(k)
        return None, "TimeoutError: slow"

    monkeypatch.setattr(auth_module, "read_app_secret_or_reason", _read)

    with pytest.raises(
        auth_module.ProviderConfigError, match="Could not read the client_id.*TimeoutError"
    ):
        auth_module.create_credential(cfg)
    assert reads == ["ms_client_id"], "a failed sign-in must touch the keychain once"


def test_read_app_secret_or_reason_reports_why_a_keyring_read_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from blumkin import app_secrets

    class _Keyring:
        @staticmethod
        def get_password(*_a: object) -> str:
            raise RuntimeError("x" * 500)

    cfg = _cfg(client_id="")
    cfg = dataclasses_replace(cfg, token_storage="keyring")
    monkeypatch.setattr(app_secrets.secret_store, "_keyring_module", lambda: _Keyring)
    monkeypatch.setattr(app_secrets.keychain_unlock, "ensure_unlocked", lambda *_a: None)
    monkeypatch.setattr(app_secrets, "_await_pending_mutation", lambda *_a, **_k: None)

    value, reason = app_secrets.read_app_secret_or_reason(cfg, "ms_client_id")

    assert value is None
    assert reason is not None and reason.startswith("RuntimeError: ") and len(reason) == 200


def test_read_app_secret_or_reason_is_silent_for_file_storage_and_no_keyring(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from blumkin import app_secrets

    cfg = _cfg(client_id="")
    assert app_secrets.read_app_secret_or_reason(
        dataclasses_replace(cfg, token_storage="file"), "ms_client_id"
    ) == (None, None)
    monkeypatch.setattr(app_secrets.secret_store, "_keyring_module", lambda: None)
    assert app_secrets.read_app_secret_or_reason(
        dataclasses_replace(cfg, token_storage="keyring"), "ms_client_id"
    ) == (None, None)


def test_the_setup_hint_is_not_shown_for_an_unreadable_client_id() -> None:
    from blumkin import cli

    assert cli._provider_config_hint("Missing client_id - set it") is not None
    assert (
        cli._provider_config_hint("Could not read the client_id from the OS keychain (x)") is None
    )
