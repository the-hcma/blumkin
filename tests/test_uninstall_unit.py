"""Unit coverage for blumkin.uninstall."""

from __future__ import annotations

import dataclasses
import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from blumkin import app_secrets, secret_store, uninstall
from blumkin.agent.client import AgentUnavailableError, AgentUnreachableError
from blumkin.config import load_config
from blumkin.install_method import METHOD_PIPX, METHOD_UNMANAGED, METHOD_UV_TOOL, Install
from blumkin.mcp_install import McpInstallError
from blumkin.providers.kind import ProviderConfigError
from blumkin.secret_store import SecretWriteError


class _PasswordDeleteError(Exception):
    pass


class _FakeKeyring:
    class errors:
        PasswordDeleteError = _PasswordDeleteError

    def __init__(self) -> None:
        self.store: dict[tuple[str, str], str] = {}

    def delete_password(self, service: str, username: str) -> None:
        if (service, username) not in self.store:
            raise _PasswordDeleteError("not found")
        del self.store[(service, username)]

    def get_password(self, service: str, username: str) -> str | None:
        return self.store.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self.store[(service, username)] = password


def _config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    token_storage: str = "keyring",
) -> Any:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        "\n".join(
            [
                "[profiles.default]",
                'client_id = "test-client"',
                f'token_storage = "{token_storage}"',
            ]
        )
        + "\n"
    )
    return load_config()


def _grok_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> dict[str | None, uninstall.Target]:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(uninstall, "list_profiles", lambda: [])
    monkeypatch.setattr(
        uninstall,
        "detect_install",
        lambda: Install(checkout=None, managed_path=Path("/x"), method=METHOD_UNMANAGED),
    )
    project = tmp_path / "repo"
    project.mkdir(exist_ok=True)
    plan = uninstall.build_plan(cwd=project)
    return {t.scope: t for t in plan.mcp if t.client == "grok"}


def _runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    base = tmp_path / "runtime"
    monkeypatch.setenv("BLUMKIN_AGENT_RUNTIME_DIR", str(base))
    runtime = base / f"blumkin-agent-{os.getuid()}"
    runtime.mkdir(parents=True, exist_ok=True)
    return runtime


def test_build_plan_reports_present_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = _runtime(tmp_path, monkeypatch)
    (runtime / "agent.sock").write_text("")
    cfg_dir = tmp_path / "cfg"
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(cfg_dir))
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "config.toml").write_text('[profiles.default]\nclient_id = "test-client"\n')
    monkeypatch.setattr(uninstall, "is_supported_platform", lambda: True)
    monkeypatch.setattr(
        uninstall.agent_client,
        "call",
        lambda *args, **kwargs: (_ for _ in ()).throw(AgentUnavailableError("down")),
    )
    monkeypatch.setenv("HOME", str(tmp_path))
    claude_user = tmp_path / ".claude.json"
    claude_user.write_text(json.dumps({"mcpServers": {"blumkin": {"command": "blumkin"}}}))
    monkeypatch.setattr(
        uninstall,
        "detect_install",
        lambda: Install(checkout=None, managed_path=Path("/x"), method=METHOD_UV_TOOL),
    )
    monkeypatch.setattr(
        uninstall,
        "_profile_keyring_state",
        lambda cfg: uninstall._KeyringState(
            backend_unavailable=False,
            present=True,
            unknown=False,
        ),
    )

    plan = uninstall.build_plan(cwd=tmp_path)

    assert plan.agent.present is True
    assert any(
        target.present
        for target in plan.mcp
        if target.client == "claude" and target.scope == "user"
    )
    assert plan.package.present is True
    assert plan.config.present is True
    assert plan.keyring.present is True


def test_build_plan_marks_a_malformed_grok_config_as_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".grok").mkdir()
    (tmp_path / ".grok" / "config.toml").write_text("[mcp_servers.blumkin\n")
    target = _grok_targets(tmp_path, monkeypatch)["user"]
    assert target.present is True
    assert "not valid TOML" in target.detail


def test_build_plan_marks_malformed_mcp_configs_as_present_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(uninstall, "list_profiles", lambda: [])
    monkeypatch.setattr(
        uninstall,
        "detect_install",
        lambda: Install(checkout=None, managed_path=Path("/x"), method=METHOD_UNMANAGED),
    )
    (tmp_path / ".claude.json").write_text("{ not json")

    plan = uninstall.build_plan(cwd=tmp_path)

    claude_user = next(
        target for target in plan.mcp if target.client == "claude" and target.scope == "user"
    )
    assert claude_user.present is True
    assert "not valid JSON" in claude_user.detail


def test_build_plan_reads_a_grok_registration_from_its_toml_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _grok_targets(tmp_path, monkeypatch)["user"].present is False
    (tmp_path / ".grok").mkdir()
    (tmp_path / ".grok" / "config.toml").write_text(
        '[mcp_servers.blumkin]\ncommand = "blumkin"\nargs = ["mcp", "serve"]\n'
    )
    targets = _grok_targets(tmp_path, monkeypatch)
    assert targets["user"].present is True
    assert targets["project"].present is False  # ./.grok/config.toml is a different file


def test_build_plan_degrades_keyring_probe_errors_to_the_keyring_category(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        uninstall,
        "list_profiles",
        lambda: (_ for _ in ()).throw(ProviderConfigError("bad profiles")),
    )
    monkeypatch.setattr(
        uninstall,
        "detect_install",
        lambda: Install(checkout=None, managed_path=Path("/x"), method=METHOD_UNMANAGED),
    )

    plan = uninstall.build_plan(cwd=tmp_path)

    assert plan.package.present is False
    assert plan.keyring.present is True
    assert plan._keyring_probe_error == "bad profiles"


def test_build_plan_reports_toml_decode_errors_as_keyring_probe_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / "config.toml").write_text("[profiles.default\n")
    monkeypatch.setattr(
        uninstall,
        "detect_install",
        lambda: Install(checkout=None, managed_path=Path("/x"), method=METHOD_UNMANAGED),
    )

    plan = uninstall.build_plan(cwd=tmp_path)

    assert plan.keyring.present is True
    assert plan._keyring_probe_error is not None
    assert plan._keyring_probe_error.startswith("config.toml is not valid TOML")


def test_remove_agent_succeeds_and_deletes_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = _runtime(tmp_path, monkeypatch)
    (runtime / "agent.sock").write_text("")
    monkeypatch.setattr(uninstall, "is_supported_platform", lambda: True)
    monkeypatch.setattr(uninstall.agent_client, "call", lambda *args, **kwargs: {"ok": True})

    outcome = uninstall.remove_agent()

    assert outcome.outcome == "removed"
    assert not runtime.exists()


def test_remove_agent_removes_runtime_for_a_wedged_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = _runtime(tmp_path, monkeypatch)
    monkeypatch.setattr(uninstall, "is_supported_platform", lambda: True)

    def _raise(*args: Any, **kwargs: Any) -> Any:
        raise AgentUnreachableError("wedged")

    monkeypatch.setattr(uninstall.agent_client, "call", _raise)

    outcome = uninstall.remove_agent()

    assert outcome.outcome == "removed"
    assert "wedged" in outcome.detail
    assert not runtime.exists()


def test_remove_agent_reports_runtime_dir_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _runtime(tmp_path, monkeypatch)
    monkeypatch.setattr(uninstall, "is_supported_platform", lambda: True)
    monkeypatch.setattr(
        uninstall,
        "runtime_dir",
        lambda: (_ for _ in ()).throw(RuntimeError("bad")),
    )

    outcome = uninstall.remove_agent()

    assert outcome.outcome == "failed"


@pytest.mark.parametrize(
    ("result", "expected"),
    [("removed", "removed"), ("absent", "not_present")],
)
def test_remove_mcp_wraps_removed_and_absent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    result: str,
    expected: str,
) -> None:
    monkeypatch.setattr(uninstall, "remove_entry", lambda *args, **kwargs: result)

    assert uninstall.remove_mcp("claude", "user", cwd=tmp_path).outcome == expected


def test_remove_mcp_wraps_failures(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise McpInstallError("nope")

    monkeypatch.setattr(uninstall, "remove_entry", _boom)

    assert uninstall.remove_mcp("claude", "user", cwd=tmp_path).outcome == "failed"


def test_remove_package_covers_success_failure_and_not_present(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install = Install(checkout=None, managed_path=Path("/x"), method=METHOD_PIPX)
    monkeypatch.setattr(
        uninstall.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 0, stdout="done", stderr=""),
    )
    assert uninstall.remove_package(install).outcome == "removed"

    monkeypatch.setattr(
        uninstall.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 1, stdout="", stderr="boom"),
    )
    assert uninstall.remove_package(install).outcome == "failed"

    unmanaged = Install(checkout=None, managed_path=Path("/x"), method=METHOD_UNMANAGED)
    assert uninstall.remove_package(unmanaged).outcome == "not_present"


def test_remove_package_reports_oserror(monkeypatch: pytest.MonkeyPatch) -> None:
    install = Install(checkout=None, managed_path=Path("/x"), method=METHOD_PIPX)

    def _oserror(*args: Any, **kwargs: Any) -> Any:
        raise OSError("missing")

    monkeypatch.setattr(uninstall.subprocess, "run", _oserror)

    assert uninstall.remove_package(install).outcome == "failed"


def test_remove_package_reports_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    install = Install(checkout=None, managed_path=Path("/x"), method=METHOD_PIPX)

    def _timeout(*args: Any, **kwargs: Any) -> Any:
        raise subprocess.TimeoutExpired(cmd=args[0], timeout=60)

    monkeypatch.setattr(uninstall.subprocess, "run", _timeout)

    assert uninstall.remove_package(install).outcome == "failed"


def test_remove_config_covers_success_failure_and_not_present(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = tmp_path / "cfg"
    config.mkdir()
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(config))
    assert uninstall.remove_config().outcome == "removed"
    assert uninstall.remove_config().outcome == "not_present"

    target = tmp_path / "real-cfg"
    target.mkdir()
    link = tmp_path / "symlink-cfg"
    link.symlink_to(target)
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(link))
    assert uninstall.remove_config().outcome == "failed"


def test_remove_keyring_removes_keyring_but_keeps_plaintext_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _config(tmp_path, monkeypatch)
    fake = _FakeKeyring()
    monkeypatch.setattr(secret_store, "_keyring_module", lambda: fake)
    key = (secret_store._KEYRING_SERVICE, secret_store._keyring_account(cfg, "google_token"))
    fake.store[key] = "keyring-value"
    cfg.google_token_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.google_token_path.write_text("file-value")

    outcome = uninstall.remove_keyring(((cfg.profile, cfg),))

    assert outcome.outcome == "removed"
    assert cfg.google_token_path.read_text() == "file-value"
    assert key not in fake.store


def test_remove_keyring_removes_bundled_ms_credentials(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _config(tmp_path, monkeypatch)
    fake = _FakeKeyring()
    bundle_key = (
        secret_store._KEYRING_SERVICE,
        secret_store._keyring_account(cfg, "auth_record"),
    )
    fake.store[bundle_key] = json.dumps({"auth_record": "record", "token_cache": "cache"})
    monkeypatch.setattr(secret_store, "_keyring_module", lambda: fake)

    outcome = uninstall.remove_keyring(((cfg.profile, cfg),))

    assert outcome.outcome == "removed"
    assert bundle_key not in fake.store


def test_remove_keyring_removes_vaulted_app_secrets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`blumkin uninstall`'s keyring category must also delete vaulted
    ``google_client_secret`` / ``ms_client_id`` app-secret items (issue
    #368 follow-up) - these live in a separate keyring namespace from the
    grants ``_SECRET_KINDS`` already covers, and were leaked (never
    cleaned up) before this change."""
    cfg = _config(tmp_path, monkeypatch)
    fake = _FakeKeyring()
    app_secret_key = (
        secret_store._KEYRING_SERVICE,
        app_secrets._account(cfg, "google_client_secret"),
    )
    fake.store[app_secret_key] = "vaulted-secret"
    monkeypatch.setattr(secret_store, "_keyring_module", lambda: fake)

    outcome = uninstall.remove_keyring(((cfg.profile, cfg),))

    assert outcome.outcome == "removed"
    assert app_secret_key not in fake.store


def test_remove_keyring_fails_when_an_app_secret_stays_after_the_delete(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The keychain says "not found" for a delete it refused too, so a normal return from
    `delete_app_secret` is not proof: the entry must be confirmed gone (issue #958 review)."""
    cfg = _config(tmp_path, monkeypatch)
    fake = _FakeKeyring()
    key = (
        secret_store._KEYRING_SERVICE,
        app_secrets._account(cfg, "onepassword_users_client_secret"),
    )
    fake.store[key] = "vaulted-secret"
    monkeypatch.setattr(secret_store, "_keyring_module", lambda: fake)
    monkeypatch.setattr(uninstall.app_secrets_mod, "delete_app_secret", lambda cfg, kind: None)

    outcome = uninstall.remove_keyring(((cfg.profile, cfg),))

    assert outcome.outcome == "failed"
    assert "onepassword_users_client_secret" in outcome.detail
    assert "vaulted-secret" not in outcome.detail


def test_remove_keyring_does_not_claim_removal_when_the_readback_cannot_tell(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _config(tmp_path, monkeypatch)
    fake = _FakeKeyring()
    fake.store[
        (secret_store._KEYRING_SERVICE, app_secrets._account(cfg, "onepassword_users_client_id"))
    ] = "vaulted"
    monkeypatch.setattr(secret_store, "_keyring_module", lambda: fake)

    def cannot_tell(cfg: Any, kind: Any) -> bool:
        raise TimeoutError("x")

    monkeypatch.setattr(uninstall.app_secrets_mod, "app_secret_still_vaulted", cannot_tell)

    outcome = uninstall.remove_keyring(((cfg.profile, cfg),))

    assert outcome.outcome == "failed"  # known present, delete ran, removal not shown
    assert "removed keyring entries" not in outcome.detail
    assert "could not be confirmed" in outcome.detail


def test_remove_keyring_attempted_cleanup_when_even_the_probe_could_not_tell(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _config(tmp_path, monkeypatch)
    monkeypatch.setattr(secret_store, "_keyring_module", lambda: _FakeKeyring())
    monkeypatch.setattr(
        uninstall,
        "_profile_keyring_state",
        lambda cfg: uninstall._KeyringState(backend_unavailable=False, present=False, unknown=True),
    )
    monkeypatch.setattr(uninstall, "delete_keyring_entry", lambda cfg, kind: None)
    monkeypatch.setattr(uninstall.app_secrets_mod, "delete_app_secret", lambda cfg, kind: None)

    def cannot_tell(cfg: Any, kind: Any) -> bool:
        raise TimeoutError("x")

    monkeypatch.setattr(uninstall.app_secrets_mod, "app_secret_still_vaulted", cannot_tell)

    outcome = uninstall.remove_keyring(((cfg.profile, cfg),))

    assert outcome.outcome == "removed"
    assert "attempted cleanup" in outcome.detail


def test_file_mode_profile_still_probes_and_removes_app_secrets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`token_storage = "file"` leaves the token kinds out, but an app secret vaulted before the
    switch is still in the keychain: uninstall must find and remove it (issue #958 review)."""
    cfg = _config(tmp_path, monkeypatch)
    keyring_account = app_secrets._account(cfg, "onepassword_users_client_secret")
    fake = _FakeKeyring()
    fake.store[(secret_store._KEYRING_SERVICE, keyring_account)] = "vaulted"
    monkeypatch.setattr(secret_store, "_keyring_module", lambda: fake)
    file_cfg = dataclasses.replace(cfg, token_storage="file")

    state = uninstall._profile_keyring_state(file_cfg)
    assert state.present and not state.backend_unavailable

    outcome = uninstall.remove_keyring(((file_cfg.profile, file_cfg),))

    assert outcome.outcome == "removed"
    assert (secret_store._KEYRING_SERVICE, keyring_account) not in fake.store


def test_file_mode_profile_with_nothing_vaulted_is_not_present(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = dataclasses.replace(_config(tmp_path, monkeypatch), token_storage="file")
    monkeypatch.setattr(secret_store, "_keyring_module", lambda: _FakeKeyring())
    state = uninstall._profile_keyring_state(cfg)
    assert not state.present and not state.unknown
    monkeypatch.setattr(secret_store, "_keyring_module", lambda: None)
    state = uninstall._profile_keyring_state(cfg)  # no backend does not prove it is empty
    assert state.backend_unavailable and state.unknown


def test_build_keyring_target_detects_vaulted_app_secrets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A profile with only a vaulted app secret (no grant ever written) must
    still be reported as `present` so an operator does not skip cleanup and
    unknowingly leave the app secret behind (issue #368 follow-up)."""
    cfg = _config(tmp_path, monkeypatch)
    fake = _FakeKeyring()
    app_secret_key = (secret_store._KEYRING_SERVICE, app_secrets._account(cfg, "ms_client_id"))
    fake.store[app_secret_key] = "vaulted-client-id"
    monkeypatch.setattr(secret_store, "_keyring_module", lambda: fake)

    target = uninstall._build_keyring_target(((cfg.profile, cfg),), probe_error=None)

    assert target.present is True
    assert cfg.profile in target.detail


def test_remove_keyring_reports_backend_unavailable_for_keyring_profiles(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _config(tmp_path, monkeypatch)
    monkeypatch.setattr(secret_store, "_keyring_module", lambda: None)

    outcome = uninstall.remove_keyring(((cfg.profile, cfg),))

    assert outcome.outcome == "failed"


def test_remove_keyring_reports_probe_errors_directly() -> None:
    outcome = uninstall.remove_keyring((), probe_error="boom")

    assert outcome.outcome == "failed"
    assert outcome.detail == "boom"


def test_remove_keyring_reports_not_present_for_file_backed_profiles(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _config(tmp_path, monkeypatch, token_storage="file")
    cfg.google_token_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.google_token_path.write_text("file-value")
    monkeypatch.setattr(secret_store, "_keyring_module", lambda: _FakeKeyring())

    outcome = uninstall.remove_keyring(((cfg.profile, cfg),))

    assert outcome.outcome == "not_present"


def test_remove_keyring_does_not_report_not_present_for_a_file_profile_without_a_backend(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No keychain backend does not prove an app secret vaulted before the switch to file
    storage is gone, so cleanup is reported as unverified, not `not_present`."""
    cfg = _config(tmp_path, monkeypatch, token_storage="file")
    monkeypatch.setattr(secret_store, "_keyring_module", lambda: None)

    outcome = uninstall.remove_keyring(((cfg.profile, cfg),))

    assert outcome.outcome == "failed"
    assert "unavailable" in outcome.detail


def test_remove_keyring_still_attempts_delete_when_probe_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _config(tmp_path, monkeypatch)
    fake = _FakeKeyring()
    key = (secret_store._KEYRING_SERVICE, secret_store._keyring_account(cfg, "google_token"))
    fake.store[key] = "keyring-value"

    def _probe_fails(service: str, username: str) -> str | None:
        raise RuntimeError("locked")

    monkeypatch.setattr(secret_store, "_keyring_module", lambda: fake)
    monkeypatch.setattr(fake, "get_password", _probe_fails)

    outcome = uninstall.remove_keyring(((cfg.profile, cfg),))

    assert outcome.outcome == "removed"
    assert key not in fake.store


def test_remove_keyring_converts_unexpected_delete_errors_to_failed_outcomes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _config(tmp_path, monkeypatch)
    monkeypatch.setattr(
        uninstall,
        "_profile_keyring_state",
        lambda cfg: uninstall._KeyringState(
            backend_unavailable=False,
            present=False,
            unknown=True,
        ),
    )
    monkeypatch.setattr(
        uninstall,
        "delete_keyring_entry",
        lambda cfg, kind: (_ for _ in ()).throw(TimeoutError("timed out")),
    )

    outcome = uninstall.remove_keyring(((cfg.profile, cfg),))

    assert outcome.outcome == "failed"
    assert "timed out" in outcome.detail


def test_remove_keyring_converts_unexpected_app_secret_delete_errors_to_failed_outcomes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`delete_app_secret` raising (e.g. a locked/unavailable backend
    discovered mid-delete) must surface as the same `failed` outcome as a
    grant-delete error, not be swallowed silently (issue #368 follow-up)."""
    cfg = _config(tmp_path, monkeypatch)
    monkeypatch.setattr(
        uninstall,
        "_profile_keyring_state",
        lambda cfg: uninstall._KeyringState(
            backend_unavailable=False,
            present=False,
            unknown=True,
        ),
    )
    monkeypatch.setattr(uninstall, "delete_keyring_entry", lambda cfg, kind: None)
    monkeypatch.setattr(
        uninstall.app_secrets_mod,
        "delete_app_secret",
        lambda cfg, kind: (_ for _ in ()).throw(SecretWriteError("locked")),
    )

    outcome = uninstall.remove_keyring(((cfg.profile, cfg),))

    assert outcome.outcome == "failed"
    assert "locked" in outcome.detail


def test_remove_keyring_reports_not_present_and_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _config(tmp_path, monkeypatch)
    monkeypatch.setattr(secret_store, "_keyring_module", lambda: _FakeKeyring())
    assert uninstall.remove_keyring(((cfg.profile, cfg),)).outcome == "not_present"
    monkeypatch.setattr(
        uninstall,
        "_profile_keyring_state",
        lambda cfg: uninstall._KeyringState(
            backend_unavailable=False,
            present=True,
            unknown=False,
        ),
    )

    def _boom(cfg: Any, kind: Any) -> None:
        if kind == "google_token":
            raise SecretWriteError("locked")

    monkeypatch.setattr(uninstall, "delete_keyring_entry", _boom)
    outcome = uninstall.remove_keyring(((cfg.profile, cfg),))

    assert outcome.outcome == "failed"


def test_locked_keychain_makes_the_uninstall_probes_report_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A locked keychain must read as "unknown", without ever reaching the keyring."""
    from types import SimpleNamespace

    from blumkin import keychain_unlock

    def locked(_mode: str) -> None:
        raise keychain_unlock.KeychainLockedError("keychain locked")

    monkeypatch.setattr(keychain_unlock, "ensure_unlocked", locked)
    monkeypatch.setattr(uninstall.secret_store_mod, "_keyring_account", lambda *_a: "acct")
    monkeypatch.setattr(uninstall.app_secrets_mod, "_account", lambda *_a: "acct")
    monkeypatch.setattr(
        uninstall.secret_store_mod,
        "_call_keyring_with_timeout",
        lambda *_a, **_k: pytest.fail("touched keyring"),
    )
    cfg = SimpleNamespace(keychain_unlock="cli")
    keyring_module = SimpleNamespace(get_password=lambda *_a: pytest.fail("touched keyring"))
    assert uninstall._keyring_kind_present(cfg, keyring_module, "token_cache") == (False, True)  # type: ignore[arg-type]
    assert uninstall._app_secret_kind_present(cfg, keyring_module, "ms_client_id") == (False, True)  # type: ignore[arg-type]
