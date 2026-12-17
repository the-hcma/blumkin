"""Shared pytest fixtures for hermetic blumkin tests."""

from __future__ import annotations

import os
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest
from browser_leaks import closing_leaked_drivers


@pytest.fixture(autouse=True)
def _force_file_secret_backend(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Never let the test suite touch the real OS keychain (issue #287).

    ``token_storage`` defaults to ``"auto"``, which prefers a real keyring
    backend when one is usable - on a developer's macOS laptop that is the
    login Keychain. Without this, tests that assert on the on-disk secret
    file would instead read/write the operator's actual Keychain items.
    Tests that specifically exercise the keyring path install their own fake
    backend via ``blumkin.secret_store`` and don't need this guard.
    """
    if request.node.get_closest_marker("live") is not None:
        return
    from blumkin import cli, secret_store

    monkeypatch.setattr(secret_store, "_keyring_module", lambda: None)
    # The macOS keychain-authorization gate (#759) is about a person at a terminal; a test
    # run has none and must not depend on a marker in the developer's real config dir.
    monkeypatch.setenv("BLUMKIN_KEYCHAIN_GATE", "off")
    # The keychain is reached through the agent by default on macOS (#773); tests that mean it
    # set this back themselves.
    monkeypatch.setenv("BLUMKIN_KEYCHAIN_VIA_AGENT", "0")
    # `doctor`'s macOS-keychain-missing warning (issue #308) is about a *real*
    # absence (stale install, unreachable backend) - not this fixture's own
    # stubbing of `_keyring_module` above, which would otherwise make every
    # hermetic test on a macOS runner look like it has no keychain. Tests that
    # specifically exercise that warning patch `cli.macos_keychain_missing`
    # back themselves.
    monkeypatch.setattr(cli, "macos_keychain_missing", lambda cfg: False)


@pytest.fixture(autouse=True)
def _disable_agent_secret_cache(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Never let the hermetic test suite spawn the real `blumkin-agent` (issue #339).

    `_agent_enabled` is true by default on macOS (`token_reverify_after`
    defaults to 24h, not `None`), so any test that exercises `read_text` /
    `read_text_and_backend` / `read_ms_bundle_and_backend` would otherwise
    spawn the real, compiled agent binary and trigger a real Touch ID/device
    password prompt - the exact "agent keeps asking for authentication"
    disruption from issue #343, just via a different code path. Tests that
    specifically exercise the secret_store<->agent wiring patch
    `secret_store._agent_enabled` back themselves; `test_agent_client_server_unit.py`
    talks to `blumkin.agent.client` directly and is unaffected by this.
    """
    if request.node.get_closest_marker("live") is not None:
        return
    from blumkin import secret_store

    monkeypatch.setattr(secret_store, "_agent_enabled", lambda cfg: False)


@pytest.fixture(autouse=True)
def _isolate_default_blumkin_config(
    request: pytest.FixtureRequest,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Provide a minimal config.toml so missing-file count=0 does not break wiring tests.

    Tests that set ``BLUMKIN_CONFIG_DIR`` themselves (including empty dirs) override
    this. Live tests keep the operator's real config directory.
    """
    if request.node.get_closest_marker("live") is not None:
        return
    root = tmp_path_factory.mktemp("blumkin-default-config")
    (root / "config.toml").write_text(
        '[profiles.default]\nclient_id = "test-client"\n'
        'tenant_id = "contoso.com"\ndefault_tz = "UTC"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(root))


def _remove_tree(path: str) -> None:
    """Remove `path` and everything under it, best effort.

    Not `shutil.rmtree`: it lists directories through `os.scandir`, which some tests replace for
    the whole process while this teardown runs. A sandbox holds at most a `blumkin-agent-<uid>`
    directory and a socket file, so plain `os.listdir`, `os.unlink` and `os.rmdir` are enough.
    """
    try:
        if os.path.isdir(path) and not os.path.islink(path):
            for name in os.listdir(path):
                _remove_tree(os.path.join(path, name))
            os.rmdir(path)
        else:
            os.unlink(path)
    except OSError:
        pass


@pytest.fixture(autouse=True)
def _sandboxed_agent_runtime_dir(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    """Never let a test reach the developer's real `blumkin-agent` (issue #902).

    `_disable_agent_secret_cache` keeps tests from *using* the agent for secrets, but some
    paths talk to it regardless: `invalidate_agent_cache` and `delete_keyring_entry` send a
    `lock`, and a lock ends the device's presence grant for every profile, so the next real
    request prompts Touch ID. A test run on a machine with a live agent therefore made the
    developer's own agent ask for authentication. Every non-live test gets its own empty
    runtime directory instead: the same call finds no agent and is a no-op, and a test that
    means to talk to a (fake or real) agent sets its own directory, as
    `test_agent_client_server_unit.py` does.

    Deliberately a short, flat directory under `/tmp`, not `tmp_path`: the `AF_UNIX` path
    limit is about 104 bytes.
    """
    if request.node.get_closest_marker("live") is not None:
        yield
        return
    runtime_dir = tempfile.mkdtemp(dir="/tmp", prefix="blk-agent-")
    monkeypatch.setenv("BLUMKIN_AGENT_RUNTIME_DIR", runtime_dir)
    try:
        yield
    finally:
        _remove_tree(runtime_dir)


@pytest.fixture(autouse=True)
def _stub_install_detection(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep `blumkin doctor` / `upgrade` off real `pipx` / `git` subprocesses.

    `detect_install` shells out to `pipx list --json` and `git`; every command
    that reports build state calls it. Tests that exercise detection itself use
    `blumkin.install_method` directly (untouched here) or override
    `blumkin.cli.detect_install` with their own fixture.
    """
    if request.node.get_closest_marker("live") is not None:
        return
    from blumkin import cli, install_method

    monkeypatch.setattr(
        cli,
        "detect_install",
        lambda **_kwargs: install_method.Install(
            checkout=None,
            managed_path=Path("/usr/bin/blumkin"),
            method=install_method.METHOD_UNMANAGED,
        ),
    )


@pytest.fixture(autouse=True)
def _stub_keychain_lock_state(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep the suite off the machine's real keychain lock state (issue #444).

    ``keychain_unlock.keychain_lock_state`` asks Security.framework first, so
    without this a hermetic ``doctor`` test on a Mac would report whatever state the
    developer's login keychain happens to be in when the suite runs. Pinned to
    "unlocked" with a reachable GUI, and the module's process-wide caches reset;
    ``tests/test_keychain_unlock_unit.py`` overrides it with its own stubs and
    captures the real function at import for the tests of the probe itself.
    """
    if request.node.get_closest_marker("live") is not None:
        return
    from blumkin import keychain_unlock

    keychain_unlock._reset_for_tests()
    monkeypatch.setattr(keychain_unlock, "_native_lock_state", lambda: False)
    monkeypatch.setattr(keychain_unlock, "gui_available", lambda: True)


@pytest.fixture(autouse=True)
def _stub_agent_process_discovery(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep `agent status` / `agent stop` / `upgrade` / `doctor` off the real
    machine's process list (issue #408).

    `agent_processes.discover_agent_instances` probes several socket paths
    and `agent_processes.mcp_serve_processes` shells out to `ps` - without
    this, a hermetic test's result would depend on whatever `blumkin-agent`
    / `blumkin mcp serve` processes happen to actually be running on the
    machine executing the suite (e.g. the very MCP server serving this
    session). Tests that specifically exercise this discovery patch
    `blumkin.agent.processes` back themselves.
    """
    if request.node.get_closest_marker("live") is not None:
        return
    from blumkin.agent import processes as agent_processes

    monkeypatch.setattr(agent_processes, "discover_agent_instances", lambda: [])
    monkeypatch.setattr(agent_processes, "mcp_serve_processes", lambda: [])


@pytest.fixture(autouse=True)
def _close_leaked_browser_drivers() -> Iterator[None]:
    """Real-browser runs only: a failed test must not leave its Playwright session for the next."""
    if os.environ.get("BLUMKIN_BROWSER_TESTS") != "1":
        yield
        return
    with closing_leaked_drivers():
        yield


@pytest.fixture(autouse=True)
def _no_mailbox_lookup_for_new_drafts(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep ``mail draft`` hermetic: its reply check searches the mailbox (issue #866).

    Tests that exercise the lookup install their own search; every other draft test sees an
    empty mailbox instead of reaching for Graph or Gmail.
    """
    if request.node.get_closest_marker("live") is not None:
        return

    async def _empty(**_kwargs: object) -> list[dict[str, object]]:
        return []

    monkeypatch.setattr("blumkin.skills.mail.thread_candidates", _empty)
    monkeypatch.setattr("blumkin.providers.google.mail_writes.google_thread_candidates", _empty)


@pytest.fixture(autouse=True)
def _never_probe_macos_accessibility(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`doctor` asks macOS whether the terminal may drive windows: never ask it in a test."""
    if request.node.get_closest_marker("live") is not None:
        return
    monkeypatch.setattr("blumkin.cli.accessibility_trusted", lambda: None)
