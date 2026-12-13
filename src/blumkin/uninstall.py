"""Planning and execution logic behind ``blumkin uninstall``.

Issue #344 splits teardown into independently confirmable categories: the
agent runtime, MCP registrations, the managed package, local config state,
and keyring items. The CLI layer owns prompting, `--dry-run`, and JSON/human
formatting; this module only computes what is present up front and executes one
category at a time, returning structured results the CLI can report and test
without a Click runner.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from blumkin import app_secrets as app_secrets_mod
from blumkin import keychain_unlock
from blumkin import secret_store as secret_store_mod
from blumkin.agent import client as agent_client
from blumkin.agent.paths import is_supported_platform, runtime_base_dir, runtime_dir
from blumkin.app_secrets import AppSecretKind
from blumkin.config import BlumkinConfig, config_dir, list_profiles, profile_probe_config
from blumkin.install_method import Install, detect_install, uninstall_steps
from blumkin.mcp_install import (
    _LABELS,
    CLIENTS,
    McpInstallError,
    Scope,
    config_path,
    current_entry,
    remove_entry,
    toml_parses,
)
from blumkin.mcp_install import (
    _read_config as read_config,
)
from blumkin.providers.kind import ProviderConfigError
from blumkin.secret_store import (
    SecretKind,
    delete_keyring_entry,
)

Category = Literal["agent", "mcp", "package", "config", "keyring"]
OutcomeName = Literal["failed", "not_present", "removed", "skipped", "would_remove"]

# Declaration order matches the issue's user-visible sequencing (1-5) - not
# alphabetical; this order is part of the CLI's contract.
CATEGORY_ORDER: tuple[Category, ...] = ("agent", "mcp", "package", "config", "keyring")


@dataclass(frozen=True, slots=True)
class Outcome:
    """Structured result for one uninstall target or category."""

    category: Category
    label: str
    outcome: OutcomeName
    detail: str
    client: str | None = None
    scope: Scope | None = None

    def as_dict(self) -> dict[str, str | None]:
        """JSON-ready representation for CLI output."""
        return {
            "category": self.category,
            "client": self.client,
            "detail": self.detail,
            "label": self.label,
            "outcome": self.outcome,
            "scope": self.scope,
        }


@dataclass(frozen=True, slots=True)
class Plan:
    """Every target across every category, computed once up front.

    Profile configs are captured here (not re-read later) specifically so the
    keyring category - which runs last, after config deletion may already have
    removed ``config.toml`` - still knows which profiles existed and what each
    profile's ``token_storage`` preference was.
    """

    agent: Target
    mcp: tuple[Target, ...]
    package: Target
    config: Target
    keyring: Target
    _install: Install
    _keyring_probe_error: str | None
    _profiles: tuple[tuple[str, BlumkinConfig], ...]


@dataclass(frozen=True, slots=True)
class Target:
    """One thing ``blumkin uninstall`` could remove, pending confirmation."""

    category: Category
    label: str
    present: bool
    detail: str
    client: str | None = None
    scope: Scope | None = None


def build_plan(*, cwd: Path | None = None) -> Plan:
    """Compute every uninstall target without deleting or deregistering anything."""
    worktree = Path.cwd() if cwd is None else cwd
    install = detect_install()
    keyring_probe_error: str | None = None
    try:
        profiles = tuple(
            (row["name"], profile_probe_config(str(row["name"]))) for row in list_profiles()
        )
    except ProviderConfigError as exc:
        profiles = ()
        keyring_probe_error = str(exc)
    except tomllib.TOMLDecodeError as exc:
        profiles = ()
        keyring_probe_error = f"config.toml is not valid TOML: {exc}"
    return Plan(
        agent=_build_agent_target(),
        config=_build_config_target(),
        keyring=_build_keyring_target(profiles, probe_error=keyring_probe_error),
        mcp=tuple(
            _build_mcp_target(client, scope, cwd=worktree)
            for client in CLIENTS
            for scope in ("user", "project")
        ),
        package=_build_package_target(install),
        _install=install,
        _keyring_probe_error=keyring_probe_error,
        _profiles=profiles,
    )


def remove_agent() -> Outcome:
    """Stop a running agent if possible, then remove its runtime directory."""
    label = "Stop and remove blumkin-agent"
    if not is_supported_platform():
        return Outcome(
            category="agent",
            label=label,
            outcome="not_present",
            detail="blumkin-agent is not supported on this platform",
        )
    try:
        runtime = runtime_dir()
    except (OSError, RuntimeError) as exc:
        return Outcome(category="agent", label=label, outcome="failed", detail=str(exc))
    shutdown_detail: str | None = None
    try:
        agent_client.call("shutdown", spawn=False)
    except agent_client.AgentUnreachableError as exc:
        shutdown_detail = str(exc)
    except agent_client.AgentUnavailableError:
        pass
    try:
        shutil.rmtree(runtime)
    except FileNotFoundError:
        pass
    except OSError as exc:
        return Outcome(category="agent", label=label, outcome="failed", detail=str(exc))
    if runtime.exists():
        return Outcome(
            category="agent",
            label=label,
            outcome="failed",
            detail=(
                f"{shutdown_detail}; runtime directory still exists at {runtime}"
                if shutdown_detail
                else f"runtime directory still exists at {runtime}"
            ),
        )
    detail = f"removed runtime directory {runtime}"
    if shutdown_detail:
        detail = f"{shutdown_detail}; {detail}"
    return Outcome(category="agent", label=label, outcome="removed", detail=detail)


def remove_config() -> Outcome:
    """Delete blumkin's config directory, refusing to follow a symlink."""
    directory = config_dir()
    label = "Delete local state"
    if directory.is_symlink():
        return Outcome(
            category="config",
            label=label,
            outcome="failed",
            detail=f"{directory} is a symlink - refusing to remove it",
        )
    if not directory.exists():
        return Outcome(
            category="config",
            label=label,
            outcome="not_present",
            detail=f"{directory} is already absent",
        )
    try:
        shutil.rmtree(directory)
    except FileNotFoundError:
        return Outcome(
            category="config",
            label=label,
            outcome="not_present",
            detail=f"{directory} is already absent",
        )
    except OSError as exc:
        return Outcome(category="config", label=label, outcome="failed", detail=str(exc))
    return Outcome(
        category="config",
        label=label,
        outcome="removed",
        detail=f"deleted {directory}",
    )


def remove_keyring(
    profiles: tuple[tuple[str, BlumkinConfig], ...], *, probe_error: str | None = None
) -> Outcome:
    """Delete keyring entries for every captured profile, leaving files untouched."""
    label = "Delete blumkin-owned keyring items"
    if probe_error is not None:
        return Outcome(category="keyring", label=label, outcome="failed", detail=probe_error)
    states = {name: _profile_keyring_state(cfg) for name, cfg in profiles}
    touched = sorted(name for name, state in states.items() if state.present or state.unknown)
    if not touched:
        return Outcome(
            category="keyring",
            label=label,
            outcome="not_present",
            detail="no keyring-backed secrets detected for configured profiles",
        )
    failures: list[str] = []
    removed_profiles: list[str] = []
    attempted_profiles: list[str] = []
    for name, cfg in profiles:
        state = states[name]
        if not (state.present or state.unknown):
            continue
        if state.backend_unavailable:
            failures.append(f"{name}: OS keychain backend unavailable")
            continue
        failed = False
        unconfirmed = False  # a read after a delete that could not tell
        for kind in _SECRET_KINDS:
            try:
                delete_keyring_entry(cfg, kind)
            except Exception as exc:
                failed = True
                failures.append(f"{name}:{kind}: {exc}")
        for app_kind in _APP_SECRET_KINDS:
            try:
                app_secrets_mod.delete_app_secret(cfg, app_kind)
            except Exception as exc:
                failed = True
                failures.append(f"{name}:{app_kind}: {exc}")
                continue
            # The keychain answers "not found" for a delete it refused too: an entry that is
            # still there is a failure. A read that cannot tell is a failure too when the entry
            # was known to be there; when even the probe could not tell, "attempted cleanup".
            try:
                still_there = app_secrets_mod.app_secret_still_vaulted(cfg, app_kind)
            except Exception:
                still_there = False
                unconfirmed = True
            if still_there:
                failed = True
                failures.append(f"{name}:{app_kind}: still in the OS keychain after the delete")
        if unconfirmed and state.present:
            # It was there, a delete ran, and the read-back could not show it gone: not "removed".
            failed = True
            failures.append(f"{name}: removal could not be confirmed")
        if failed:
            continue
        if state.present:
            removed_profiles.append(name)
        else:
            attempted_profiles.append(name)
    if failures:
        return Outcome(
            category="keyring",
            label=label,
            outcome="failed",
            detail="; ".join(failures),
        )
    detail_parts: list[str] = []
    if removed_profiles:
        detail_parts.append("removed keyring entries for " + ", ".join(removed_profiles))
    if attempted_profiles:
        detail_parts.append(
            "attempted cleanup where keyring presence could not be confirmed for "
            + ", ".join(attempted_profiles)
        )
    detail = "; ".join(detail_parts)
    return Outcome(category="keyring", label=label, outcome="removed", detail=detail)


def remove_mcp(client: str, scope: Scope, *, cwd: Path | None = None) -> Outcome:
    """Remove one MCP client/scope registration if present."""
    label = _mcp_label(client, scope)
    worktree = Path.cwd() if cwd is None else cwd
    try:
        status = remove_entry(client, scope, worktree)
    except McpInstallError as exc:
        return Outcome(
            category="mcp",
            client=client,
            detail=str(exc),
            label=label,
            outcome="failed",
            scope=scope,
        )
    if status == "absent":
        return Outcome(
            category="mcp",
            client=client,
            detail="no registration present",
            label=label,
            outcome="not_present",
            scope=scope,
        )
    return Outcome(
        category="mcp",
        client=client,
        detail="registration removed",
        label=label,
        outcome="removed",
        scope=scope,
    )


def remove_package(install: Install) -> Outcome:
    """Uninstall the managed blumkin package, when a package manager owns it."""
    label = "Uninstall the blumkin package"
    steps = uninstall_steps(install)
    if not steps:
        return Outcome(
            category="package",
            label=label,
            outcome="not_present",
            detail="no uv tool or pipx managed package install detected",
        )
    cmd = steps[0]
    try:
        completed = subprocess.run(
            cmd,
            capture_output=True,
            check=False,
            text=True,
            timeout=_PACKAGE_UNINSTALL_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        return Outcome(
            category="package",
            label=label,
            outcome="failed",
            detail=f"`{' '.join(cmd)}` timed out after {_PACKAGE_UNINSTALL_TIMEOUT_S}s",
        )
    except OSError as exc:
        return Outcome(category="package", label=label, outcome="failed", detail=str(exc))
    if completed.returncode != 0:
        detail = _subprocess_detail(completed)
        return Outcome(category="package", label=label, outcome="failed", detail=detail)
    return Outcome(
        category="package",
        label=label,
        outcome="removed",
        detail=f"ran `{' '.join(cmd)}`",
    )


_APP_SECRET_KINDS: tuple[AppSecretKind, ...] = (
    "google_client_secret",
    "ms_client_id",
    "onepassword_users_client_id",
    "onepassword_users_client_secret",
)
_PACKAGE_UNINSTALL_TIMEOUT_S = 60
_SECRET_KINDS: tuple[SecretKind, ...] = ("auth_record", "token_cache", "google_token")


def _build_agent_target() -> Target:
    label = "Stop and remove blumkin-agent"
    if not is_supported_platform():
        return Target(
            category="agent",
            label=label,
            present=False,
            detail="blumkin-agent is not supported on this platform",
        )
    runtime = _runtime_dir_path()
    try:
        agent_client.call("ping", spawn=False)
    except agent_client.AgentUnreachableError as exc:
        return Target(category="agent", label=label, present=True, detail=str(exc))
    except agent_client.AgentUnavailableError:
        present = runtime.exists() or (runtime / "agent.sock").exists()
        if present:
            detail = f"stale runtime data under {runtime}"
        else:
            detail = f"no running agent or runtime data under {runtime}"
    else:
        return Target(
            category="agent",
            label=label,
            present=True,
            detail=f"agent is reachable; will shut it down and remove {runtime}",
        )
    return Target(category="agent", label=label, present=present, detail=detail)


def _build_config_target() -> Target:
    directory = config_dir()
    present = directory.is_dir() or directory.is_symlink()
    detail = str(directory)
    if not present:
        detail = f"{directory} is already absent"
    return Target(category="config", label="Delete local state", present=present, detail=detail)


def _build_keyring_target(
    profiles: tuple[tuple[str, BlumkinConfig], ...], *, probe_error: str | None
) -> Target:
    if probe_error is not None:
        return Target(
            category="keyring",
            label="Delete blumkin-owned keyring items",
            present=True,
            detail=probe_error,
        )
    touched = sorted(
        name
        for name, cfg in profiles
        if (state := _profile_keyring_state(cfg)).present or state.unknown
    )
    if touched:
        detail = "profiles: " + ", ".join(touched)
    else:
        detail = "no keyring-backed secrets detected for configured profiles"
    return Target(
        category="keyring",
        label="Delete blumkin-owned keyring items",
        present=bool(touched),
        detail=detail,
    )


def _build_mcp_target(client: str, scope: Scope, *, cwd: Path) -> Target:
    path = config_path(client, scope, cwd)
    if client == "grok":  # TOML, not the JSON `read_config` parses
        if path is not None and not toml_parses(path):
            present = True  # unreadable: maybe still registered, as for an unparseable JSON file
            detail = f"{path} is not valid TOML"
        else:
            present = current_entry(client, scope, cwd) is not None
            detail = "registration present" if present else "no registration present"
    elif path is None or not path.is_file():
        present = False
        detail = "no registration present"
    else:
        try:
            data = read_config(path)
        except McpInstallError as exc:
            present = True
            detail = str(exc)
        else:
            servers = data.get("mcpServers")
            present = isinstance(servers, dict) and isinstance(servers.get("blumkin"), dict)
            detail = "registration present" if present else "no registration present"
    return Target(
        category="mcp",
        client=client,
        detail=detail,
        label=_mcp_label(client, scope),
        present=present,
        scope=scope,
    )


def _build_package_target(install: Install) -> Target:
    manager = install.manager
    if manager is None:
        detail = "no uv tool or pipx managed package install detected"
    else:
        detail = f"{manager}-managed install ({install.method})"
    return Target(
        category="package",
        label="Uninstall the blumkin package",
        present=manager is not None,
        detail=detail,
    )


def _mcp_label(client: str, scope: Scope) -> str:
    return f"Remove MCP registration for {_LABELS[client]} ({scope})"


@dataclass(frozen=True, slots=True)
class _KeyringState:
    backend_unavailable: bool
    present: bool
    unknown: bool


def _app_secret_kind_present(
    cfg: BlumkinConfig, keyring_module: Any, kind: AppSecretKind
) -> tuple[bool, bool]:
    account = app_secrets_mod._account(cfg, kind)
    try:
        keychain_unlock.ensure_unlocked(cfg.keychain_unlock)
        return (
            secret_store_mod._call_keyring_with_timeout(
                keyring_module.get_password, secret_store_mod._KEYRING_SERVICE, account
            )
            is not None,
            False,
        )
    except Exception:
        return (False, True)


def _keyring_kind_present(
    cfg: BlumkinConfig, keyring_module: Any, kind: SecretKind
) -> tuple[bool, bool]:
    account = secret_store_mod._keyring_account(cfg, kind)
    try:
        keychain_unlock.ensure_unlocked(cfg.keychain_unlock)
        if kind in secret_store_mod._BUNDLED_KINDS:
            present = secret_store_mod._bundled_item_present_for_delete(
                keyring_module, account, kind
            )
            return (present, False)
        return (
            secret_store_mod._call_keyring_with_timeout(
                keyring_module.get_password, secret_store_mod._KEYRING_SERVICE, account
            )
            is not None,
            False,
        )
    except Exception:
        return (False, True)


def _profile_keyring_state(cfg: BlumkinConfig) -> _KeyringState:
    """What this profile has in the OS keychain.

    ``token_storage = "file"`` leaves the token kinds out (they live in files then), but an app
    secret vaulted earlier stays in the keychain whatever the setting is now, so those are always
    probed, and a missing backend is "unavailable" in every mode.
    """
    file_mode = cfg.token_storage == "file"
    keyring_module = secret_store_mod._keyring_module()
    if keyring_module is None:
        # No backend (or none could be chosen) does not prove the keychain is empty: a secret
        # vaulted before a switch to file mode may still be there, so cleanup stays unverified.
        return _KeyringState(backend_unavailable=True, present=False, unknown=True)
    present = False
    unknown = False
    for kind in () if file_mode else _SECRET_KINDS:
        kind_present, kind_unknown = _keyring_kind_present(cfg, keyring_module, kind)
        present = present or kind_present
        unknown = unknown or kind_unknown
    for app_kind in _APP_SECRET_KINDS:
        kind_present, kind_unknown = _app_secret_kind_present(cfg, keyring_module, app_kind)
        present = present or kind_present
        unknown = unknown or kind_unknown
    return _KeyringState(backend_unavailable=False, present=present, unknown=unknown)


def _runtime_dir_path() -> Path:
    """Same location `runtime_dir()` resolves to, without its mkdir/chmod
    side effects - this is only used for a read-only presence check
    (`_build_agent_target`), and issue #402's fix lives in
    `runtime_base_dir()` so both call sites stay in lockstep.
    """
    return runtime_base_dir() / f"blumkin-agent-{os.getuid()}"


def _subprocess_detail(completed: subprocess.CompletedProcess[str]) -> str:
    output = (completed.stderr or completed.stdout or "").strip().splitlines()
    if not output:
        return f"`{' '.join(completed.args)}` exited {completed.returncode}"
    return output[-1]
