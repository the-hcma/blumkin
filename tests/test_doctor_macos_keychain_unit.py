"""`doctor`'s macOS-keychain-missing warning (issue #308)."""

from __future__ import annotations

import json
import shlex
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

from click.testing import CliRunner

from blumkin import cli
from blumkin.cli import main
from blumkin.config import BlumkinConfig, MailSignatureConfig, PreferencesConfig, ProviderKind
from blumkin.secret_store import macos_keychain_missing

_OWN_COMMAND = f"{shlex.quote(sys.prefix + '/bin/blumkin')} mcp serve"
_CONFIG = '[profiles.default]\nclient_id = "abc"\ntenant_id = "example.com"\ndefault_tz = "UTC"\n'


def _cfg(*, token_storage: str = "auto") -> BlumkinConfig:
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
        provider=ProviderKind.MICROSOFT,
        tags=(),
        tenant_id="example.com",
        wo1162425_scopes=False,
        token_storage=token_storage,
    )


def _provider() -> MagicMock:
    provider = MagicMock()
    provider.auth_status.return_value = {
        "client_id_configured": True,
        "token_cache": True,
        "auth_record": True,
        "requested_scopes": [],
    }
    provider.account_email.return_value = ""
    return provider


def test_doctor_is_quiet_when_macos_keychain_is_present(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "config.toml").write_text(_CONFIG)
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(cli, "macos_keychain_missing", lambda cfg: False)
    with patch("blumkin.cli._workspace", return_value=_provider()):
        result = CliRunner().invoke(main, ["doctor", "--json"])
    payload = json.loads(result.stdout)
    assert payload["warnings"] == []


def test_doctor_flags_missing_ms_client_id_with_a_usable_but_empty_keychain(
    tmp_path: Path, monkeypatch
) -> None:
    """Same as `test_doctor_still_flags_a_genuinely_missing_ms_client_id`, but
    with a real (usable) keychain backend that simply has nothing vaulted -
    not a `_keyring_module() is None` short-circuit. `app_secret_backend`
    must actually probe the empty store and return `"none"`, not just fail
    open because no backend was available at all (issue #368 review, round
    4: the existing test above never exercised this path)."""
    from blumkin import secret_store

    (tmp_path / "config.toml").write_text(
        '[profiles.default]\ntenant_id = "example.com"\ndefault_tz = "UTC"\n'
    )
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(cli, "macos_keychain_missing", lambda cfg: False)

    class _FakeKeyring:
        def get_password(self, service: str, username: str) -> str | None:
            return None

        def set_password(self, service: str, username: str, password: str) -> None:
            pass

    monkeypatch.setattr(secret_store, "_keyring_module", lambda: _FakeKeyring())

    provider = _provider()
    provider.auth_status.return_value = {
        "client_id_configured": False,
        "token_cache": True,
        "auth_record": True,
        "requested_scopes": [],
    }
    with patch("blumkin.cli._workspace", return_value=provider):
        result = CliRunner().invoke(main, ["doctor", "--json"])
    payload = json.loads(result.output)
    assert any(
        p.startswith("client_id missing in config.toml") for p in payload.get("problems", [])
    )


def test_doctor_still_flags_a_genuinely_missing_ms_client_id(tmp_path: Path, monkeypatch) -> None:
    """The `client_id missing` problem must still fire when no vaulted
    `ms_client_id` exists either - `doctor`'s vault check must not mask a
    real misconfiguration."""
    from blumkin import secret_store

    (tmp_path / "config.toml").write_text(
        '[profiles.default]\ntenant_id = "example.com"\ndefault_tz = "UTC"\n'
    )
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(cli, "macos_keychain_missing", lambda cfg: False)
    monkeypatch.setattr(secret_store, "_keyring_module", lambda: None)

    provider = _provider()
    provider.auth_status.return_value = {
        "client_id_configured": False,
        "token_cache": True,
        "auth_record": True,
        "requested_scopes": [],
    }
    with patch("blumkin.cli._workspace", return_value=provider):
        result = CliRunner().invoke(main, ["doctor", "--json"])
    payload = json.loads(result.output)
    assert any(
        p.startswith("client_id missing in config.toml") for p in payload.get("problems", [])
    )


def test_doctor_treats_a_vaulted_ms_client_id_as_configured(tmp_path: Path, monkeypatch) -> None:
    """`client_id_configured: False` (the field `status_dict` derives straight
    from `config.toml`, never touching the keychain - see the one-touch
    guarantee in `test_status_dict_touches_one_keychain_item_for_both_bundled_kinds`)
    must not fail `doctor` when a `ms_client_id` is vaulted instead (issue #368
    review): a fully working, vaulted-only profile must not be reported as
    broken."""
    from blumkin import secret_store
    from blumkin.app_secrets import write_app_secret

    (tmp_path / "config.toml").write_text(
        '[profiles.default]\ntenant_id = "example.com"\ndefault_tz = "UTC"\n'
    )
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(cli, "macos_keychain_missing", lambda cfg: False)

    class _FakeKeyring:
        def __init__(self) -> None:
            self.store: dict[tuple[str, str], str] = {}

        class errors:
            class PasswordDeleteError(Exception):
                pass

        def get_password(self, service: str, username: str) -> str | None:
            return self.store.get((service, username))

        def set_password(self, service: str, username: str, password: str) -> None:
            self.store[(service, username)] = password

    fake = _FakeKeyring()
    monkeypatch.setattr(secret_store, "_keyring_module", lambda: fake)
    from blumkin.config import load_config

    write_app_secret(load_config(), "ms_client_id", "vaulted-client-id")

    provider = _provider()
    provider.auth_status.return_value = {
        "client_id_configured": False,
        "token_cache": True,
        "auth_record": True,
        "requested_scopes": [],
    }
    with patch("blumkin.cli._workspace", return_value=provider):
        result = CliRunner().invoke(main, ["doctor", "--json"])
    payload = json.loads(result.output)
    assert not any(
        p.startswith("client_id missing in config.toml") for p in payload.get("problems", [])
    )


def test_doctor_warns_when_macos_keychain_is_missing(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "config.toml").write_text(_CONFIG)
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(cli, "macos_keychain_missing", lambda cfg: True)
    with patch("blumkin.cli._workspace", return_value=_provider()):
        result = CliRunner().invoke(main, ["doctor", "--json"])
    payload = json.loads(result.stdout)
    # Non-fatal, like the rest of `token_storage = "auto"` (issue #287): ok stays
    # true and the exit code stays 0, it is only reported.
    assert payload["ok"] is True
    assert result.exit_code == 0
    assert payload["problems"] == []
    assert any("keychain" in warning.lower() for warning in payload["warnings"])


def test_doctor_json_reports_account_type(tmp_path: Path, monkeypatch) -> None:
    """`doctor --json` builds its own `account_type` key from `cfg` directly
    (cli.py), independently of `status_dict()` - must not drift/rename
    silently (issue #297 review)."""
    (tmp_path / "config.toml").write_text(
        '[profiles.default]\nclient_id = "abc"\ntenant_id = "consumers"\n'
        'default_tz = "UTC"\naccount_type = "personal"\n'
    )
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(cli, "macos_keychain_missing", lambda cfg: False)
    with patch("blumkin.cli._workspace", return_value=_provider()):
        result = CliRunner().invoke(main, ["doctor", "--json"])
    payload = json.loads(result.stdout)
    assert payload["account_type"] == "personal"

    with patch("blumkin.cli._workspace", return_value=_provider()):
        result = CliRunner().invoke(main, ["doctor"])
    assert "account_type: personal" in result.stdout


def test_doctor_json_reports_a_capability_summary(tmp_path: Path, monkeypatch) -> None:
    """`doctor --json`'s `capabilities` block reuses capability_summary (issue #313)."""
    (tmp_path / "config.toml").write_text(_CONFIG)
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(cli, "macos_keychain_missing", lambda cfg: False)
    provider = _provider()
    provider.auth_status.return_value["granted_scopes"] = [
        "Calendars.ReadWrite",
        "Mail.ReadWrite",
        "Mail.Send",
    ]
    with patch("blumkin.cli._workspace", return_value=provider):
        result = CliRunner().invoke(main, ["doctor", "--json"])
    payload = json.loads(result.stdout)
    assert payload["capabilities"]["mail"] is True
    assert payload["capabilities"]["calendar"] is True
    assert payload["capabilities"]["tasks"] is True
    assert payload["capabilities"]["docs"] is False


def test_doctor_human_output_lists_available_families(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "config.toml").write_text(_CONFIG)
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(cli, "macos_keychain_missing", lambda cfg: False)
    provider = _provider()
    provider.auth_status.return_value["granted_scopes"] = ["Mail.ReadWrite", "Mail.Send"]
    with patch("blumkin.cli._workspace", return_value=provider):
        result = CliRunner().invoke(main, ["doctor"])
    assert "available: mail, tasks" in result.stdout


def test_macos_keychain_missing_false_off_darwin(monkeypatch) -> None:
    from blumkin import secret_store

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(secret_store, "_keyring_module", lambda: None)
    assert macos_keychain_missing(_cfg()) is False


def test_macos_keychain_missing_false_when_backend_usable(monkeypatch) -> None:
    from blumkin import secret_store

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(secret_store, "_keyring_module", lambda: object())
    assert macos_keychain_missing(_cfg()) is False


def test_macos_keychain_missing_false_when_opted_into_file(monkeypatch) -> None:
    from blumkin import secret_store

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(secret_store, "_keyring_module", lambda: None)
    assert macos_keychain_missing(_cfg(token_storage="file")) is False


def test_macos_keychain_missing_true_when_darwin_and_no_backend(monkeypatch) -> None:
    from blumkin import secret_store

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(secret_store, "_keyring_module", lambda: None)
    assert macos_keychain_missing(_cfg()) is True


# ------------------------------------------------------------------ stale processes (#408)


def test_doctor_warns_about_an_orphaned_agent(tmp_path: Path, monkeypatch) -> None:
    from blumkin.agent import processes as agent_processes

    (tmp_path / "config.toml").write_text(_CONFIG)
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(cli, "macos_keychain_missing", lambda cfg: False)
    orphan = agent_processes.AgentInstance(
        socket_path=Path("/tmp/legacy/agent.sock"), pid=1, version="1.9.2", is_primary=False
    )
    monkeypatch.setattr(cli.agent_processes, "orphaned_agent_instances", lambda: [orphan])
    with patch("blumkin.cli._workspace", return_value=_provider()):
        result = CliRunner().invoke(main, ["doctor", "--json"])
    payload = json.loads(result.stdout)
    assert any("orphaned blumkin-agent" in warning for warning in payload["warnings"])
    assert payload["stale_processes"]["orphaned_agents"] == [
        {"socket_path": "/tmp/legacy/agent.sock", "pid": 1, "version": "1.9.2", "is_primary": False}
    ]
    assert payload["stale_processes"]["mcp_serve"] == []


def _doctor_with_mcp(tmp_path: Path, monkeypatch, *, procs, installed_at) -> dict:
    from blumkin.agent import processes as agent_processes

    (tmp_path / "config.toml").write_text(_CONFIG)
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(cli, "macos_keychain_missing", lambda cfg: False)
    monkeypatch.setattr(cli.agent_processes, "mcp_serve_processes", lambda: procs)
    monkeypatch.setattr(cli.agent_processes, "installed_build_time", lambda: installed_at)
    assert agent_processes.McpServeProcess is not None
    with patch("blumkin.cli._workspace", return_value=_provider()):
        result = CliRunner().invoke(main, ["doctor", "--json"])
    return json.loads(result.stdout)


def test_doctor_warns_only_about_mcp_serve_started_before_the_install(
    tmp_path: Path, monkeypatch
) -> None:
    from datetime import UTC, datetime

    from blumkin.agent import processes as agent_processes

    installed = datetime(2026, 12, 8, 19, 0, tzinfo=UTC)
    old = agent_processes.McpServeProcess(
        pid=5, command=_OWN_COMMAND, started_at=datetime(2026, 12, 4, 16, 0, tzinfo=UTC)
    )
    new = agent_processes.McpServeProcess(
        pid=6, command=_OWN_COMMAND, started_at=datetime(2026, 12, 8, 20, 0, tzinfo=UTC)
    )
    payload = _doctor_with_mcp(tmp_path, monkeypatch, procs=[old, new], installed_at=installed)
    (warning,) = [w for w in payload["warnings"] if "mcp serve" in w]
    assert "1 `blumkin mcp serve`" in warning
    assert "pid 5" in warning
    assert "6" not in warning.split("pid")[1].split(";")[0]
    assert [p["pid"] for p in payload["stale_processes"]["mcp_serve"]] == [5, 6]
    assert [p["pid"] for p in payload["stale_processes"]["mcp_serve_stale"]] == [5]


def test_doctor_is_silent_when_every_mcp_serve_is_current(tmp_path: Path, monkeypatch) -> None:
    from datetime import UTC, datetime

    from blumkin.agent import processes as agent_processes

    current = agent_processes.McpServeProcess(
        pid=6, command=_OWN_COMMAND, started_at=datetime(2026, 12, 8, 20, 0, tzinfo=UTC)
    )
    payload = _doctor_with_mcp(
        tmp_path,
        monkeypatch,
        procs=[current],
        installed_at=datetime(2026, 12, 8, 19, 0, tzinfo=UTC),
    )
    assert not [w for w in payload["warnings"] if "mcp serve" in w]
    assert payload["stale_processes"]["mcp_serve_stale"] == []


def test_doctor_is_silent_when_the_install_time_is_unknown(tmp_path: Path, monkeypatch) -> None:
    from blumkin.agent import processes as agent_processes

    proc = agent_processes.McpServeProcess(pid=5, command=_OWN_COMMAND, started_at=None)
    payload = _doctor_with_mcp(tmp_path, monkeypatch, procs=[proc], installed_at=None)
    assert not [w for w in payload["warnings"] if "mcp serve" in w]


def test_doctor_omits_account_type_for_a_google_profile(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "config.toml").write_text(
        '[profiles.default]\nprovider = "google"\nemail = "me@example.com"\n'
    )
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(cli, "macos_keychain_missing", lambda cfg: False)
    with patch("blumkin.cli._workspace", return_value=_provider()):
        as_json = CliRunner().invoke(main, ["doctor", "--json"])
        as_text = CliRunner().invoke(main, ["doctor"])
    assert json.loads(as_json.stdout)["account_type"] is None
    assert not [line for line in as_text.stdout.splitlines() if line.startswith("account_type:")]


def test_doctor_still_reports_account_type_for_a_microsoft_profile(
    tmp_path: Path, monkeypatch
) -> None:
    (tmp_path / "config.toml").write_text(_CONFIG)
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(cli, "macos_keychain_missing", lambda cfg: False)
    with patch("blumkin.cli._workspace", return_value=_provider()):
        as_text = CliRunner().invoke(main, ["doctor"])
    assert "account_type: organizational" in as_text.stdout


def _doctor_json(tmp_path: Path, monkeypatch, *, locked) -> dict:
    (tmp_path / "config.toml").write_text(_CONFIG + 'keychain_unlock = "cli"\n')
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(cli, "macos_keychain_missing", lambda cfg: False)
    monkeypatch.setattr(cli.keychain_unlock, "keychain_lock_state", lambda: locked)
    with patch("blumkin.cli._workspace", return_value=_provider()):
        result = CliRunner().invoke(main, ["doctor", "--json"])
    return json.loads(result.stdout)


def test_doctor_reports_keychain_mode_and_lock_state(tmp_path: Path, monkeypatch) -> None:
    payload = _doctor_json(tmp_path, monkeypatch, locked=False)
    assert payload["keychain"] == {
        "access": "not_applicable",
        "locked": False,
        "unlock_mode": "cli",
    }
    assert payload["warnings"] == []


def test_doctor_warns_when_this_python_build_needs_keychain_authorization(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(cli.keychain_gate, "state", lambda: "needs_authorization")
    payload = _doctor_json(tmp_path, monkeypatch, locked=False)
    assert payload["keychain"]["access"] == "needs_authorization"
    assert any("blumkin auth keychain" in w for w in payload["warnings"])


def test_doctor_warns_when_the_keychain_is_locked(tmp_path: Path, monkeypatch) -> None:
    payload = _doctor_json(tmp_path, monkeypatch, locked=True)
    assert payload["keychain"]["locked"] is True
    assert any("blumkin auth unlock" in w for w in payload["warnings"])


def test_doctor_reports_unknown_not_unlocked_when_unprobeable(tmp_path: Path, monkeypatch) -> None:
    payload = _doctor_json(tmp_path, monkeypatch, locked=None)
    assert payload["keychain"]["locked"] is None
    assert payload["warnings"] == []


def test_installed_build_time_uses_the_newest_installer_stamp(monkeypatch, tmp_path: Path) -> None:
    import os
    from datetime import UTC, datetime
    from importlib import metadata

    from blumkin.agent import processes as agent_processes

    dist = tmp_path / "blumkin-1.dist-info"
    dist.mkdir()
    for name, stamp in (("INSTALLER", 1_700_000_000.5), ("RECORD", 1_700_000_100.7)):
        (dist / name).write_text("x")
        os.utime(dist / name, (stamp, stamp))
    other = tmp_path / "blumkin" / "RECORD"
    other.parent.mkdir()
    other.write_text("x")
    os.utime(other, (1_800_000_000, 1_800_000_000))

    class _Entry:
        def __init__(self, path: Path, name: str) -> None:
            self._path, self.name = path, name

        def __str__(self) -> str:
            return str(self._path.relative_to(tmp_path))

        def locate(self) -> Path:
            return self._path

    class _Dist:
        def read_text(self, name: str) -> None:
            return None

        files = (
            _Entry(dist / "INSTALLER", "INSTALLER"),
            _Entry(dist / "RECORD", "RECORD"),
            _Entry(other, "RECORD"),
            _Entry(tmp_path / "gone" / "blumkin-9.dist-info" / "RECORD", "RECORD"),
        )

    monkeypatch.setattr(metadata, "distribution", lambda name: _Dist())
    assert agent_processes.installed_build_time() == datetime.fromtimestamp(1_700_000_100, tz=UTC)


def test_installed_build_time_is_none_without_a_distribution(monkeypatch) -> None:
    from importlib import metadata

    from blumkin.agent import processes as agent_processes

    def _missing(name: str):
        raise metadata.PackageNotFoundError(name)

    monkeypatch.setattr(metadata, "distribution", _missing)
    assert agent_processes.installed_build_time() is None


def test_installed_build_time_is_none_when_no_stamp_file_exists(monkeypatch) -> None:
    from importlib import metadata

    from blumkin.agent import processes as agent_processes

    class _Dist:
        files = None

        def read_text(self, name: str) -> None:
            return None

    monkeypatch.setattr(metadata, "distribution", lambda name: _Dist())
    assert agent_processes.installed_build_time() is None


def test_stale_mcp_serve_handles_naive_local_start_times() -> None:
    from datetime import UTC, datetime, timedelta

    from blumkin.agent import processes as agent_processes

    installed = datetime(2026, 12, 8, 19, 0, 0, tzinfo=UTC)
    local_install = installed.astimezone().replace(tzinfo=None)

    def proc(pid: int, naive_start: datetime) -> agent_processes.McpServeProcess:
        return agent_processes.McpServeProcess(
            pid=pid, command=_OWN_COMMAND, started_at=naive_start
        )

    before = proc(1, local_install - timedelta(minutes=5))
    same_second = proc(2, local_install)
    after = proc(3, local_install + timedelta(minutes=5))
    stale = agent_processes.stale_mcp_serve_processes(
        [before, same_second, after], installed_at=installed
    )
    assert [p.pid for p in stale] == [1]


def test_stale_mcp_serve_skips_a_process_with_no_start_time() -> None:
    from datetime import UTC, datetime

    from blumkin.agent import processes as agent_processes

    proc = agent_processes.McpServeProcess(pid=5, command=_OWN_COMMAND, started_at=None)
    installed = datetime(2026, 12, 8, 19, 0, tzinfo=UTC)
    assert agent_processes.stale_mcp_serve_processes([proc], installed_at=installed) == []


def test_installed_build_time_counts_an_editable_checkout_pull(monkeypatch, tmp_path: Path) -> None:
    import json as json_module
    from datetime import UTC, datetime
    from importlib import metadata

    from blumkin.agent import processes as agent_processes

    log = tmp_path / ".git" / "logs" / "HEAD"
    log.parent.mkdir(parents=True)
    sha_a, sha_b = "a" * 40, "b" * 40
    log.write_text(
        f"{'0' * 40} {sha_a} Me <me@example.com> 1700000100 -0500\tclone\n"
        f"{sha_a} {sha_b} Me <me@example.com> 1700000500 -0500\tpull: Fast-forward\n"
        f"{sha_b} {sha_b} Me <me@example.com> 1700009999 -0500\tcheckout: moving\n"
        "garbage line\n"
        f"{sha_a} {sha_b} Me <me@example.com> notatime -0500\tbad\n"
    )

    class _Dist:
        files = None

        def read_text(self, name: str) -> str | None:
            assert name == "direct_url.json"
            return json_module.dumps({"url": tmp_path.as_uri(), "dir_info": {"editable": True}})

    monkeypatch.setattr(metadata, "distribution", lambda name: _Dist())
    assert agent_processes.installed_build_time() == datetime.fromtimestamp(1_700_000_500, tz=UTC)


def test_installed_build_time_ignores_a_non_editable_direct_url(monkeypatch) -> None:
    from importlib import metadata

    from blumkin.agent import processes as agent_processes

    class _Dist:
        files = None

        def read_text(self, name: str) -> str | None:
            return '{"url": "file:///tmp/x", "dir_info": {}}'

    monkeypatch.setattr(metadata, "distribution", lambda name: _Dist())
    assert agent_processes.installed_build_time() is None


def test_installed_build_time_follows_a_linked_worktree_git_pointer(
    monkeypatch, tmp_path: Path
) -> None:
    import json as json_module
    from datetime import UTC, datetime
    from importlib import metadata

    from blumkin.agent import processes as agent_processes

    checkout = tmp_path / "wt"
    checkout.mkdir()
    git_dir = tmp_path / "main" / ".git" / "worktrees" / "wt"
    (git_dir / "logs").mkdir(parents=True)
    (git_dir / "logs" / "HEAD").write_text(
        f"{'a' * 40} {'b' * 40} Me <me@example.com> 1700000900 -0500\tpull\n"
    )
    (checkout / ".git").write_text(f"gitdir: {git_dir}\n")

    class _Dist:
        files = None

        def read_text(self, name: str) -> str:
            return json_module.dumps({"url": checkout.as_uri(), "dir_info": {"editable": True}})

    monkeypatch.setattr(metadata, "distribution", lambda name: _Dist())
    assert agent_processes.installed_build_time() == datetime.fromtimestamp(1_700_000_900, tz=UTC)


def test_stale_mcp_serve_leaves_other_installations_unclassified() -> None:
    from datetime import UTC, datetime

    from blumkin.agent import processes as agent_processes

    started = datetime(2026, 12, 4, tzinfo=UTC)
    installed = datetime(2026, 12, 8, tzinfo=UTC)
    others = [
        agent_processes.McpServeProcess(pid=1, command=command, started_at=started)
        for command in (
            "/elsewhere/.venv/bin/python /elsewhere/.venv/bin/blumkin mcp serve",
            "blumkin mcp serve",
            "uv run --frozen --project /elsewhere blumkin mcp serve",
            "broken 'quote",
        )
    ]
    assert agent_processes.stale_mcp_serve_processes(others, installed_at=installed) == []


def test_stale_mcp_serve_ignores_another_environments_interpreter(monkeypatch, tmp_path) -> None:
    from datetime import UTC, datetime

    from blumkin.agent import processes as agent_processes

    base = tmp_path / "base"
    (base / "bin").mkdir(parents=True)
    (base / "bin" / "python3").write_text("")
    other = tmp_path / "other-venv" / "bin"
    other.mkdir(parents=True)
    (other / "python3").symlink_to(base / "bin" / "python3")
    monkeypatch.setattr(sys, "prefix", str(base))
    proc = agent_processes.McpServeProcess(
        pid=1,
        command=f"{shlex.quote(str(other / 'python3'))} -m blumkin mcp serve",
        started_at=datetime(2026, 12, 4, tzinfo=UTC),
    )
    assert (
        agent_processes.stale_mcp_serve_processes(
            [proc], installed_at=datetime(2026, 12, 8, tzinfo=UTC)
        )
        == []
    )


def _age_symlink(link: Path, when) -> None:
    import os

    os.utime(link, (when.timestamp(), when.timestamp()), follow_symlinks=False)


def test_stale_mcp_serve_follows_a_symlinked_console_script(monkeypatch, tmp_path) -> None:
    from datetime import UTC, datetime

    from blumkin.agent import processes as agent_processes

    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "bin" / "blumkin").write_text("")
    launcher = tmp_path / "local" / "bin"
    launcher.mkdir(parents=True)
    (launcher / "blumkin").symlink_to(venv / "bin" / "blumkin")
    _age_symlink(launcher / "blumkin", datetime(2026, 12, 1, tzinfo=UTC))
    monkeypatch.setattr(sys, "prefix", str(venv))
    proc = agent_processes.McpServeProcess(
        pid=1,
        command=f"/usr/bin/python3 {shlex.quote(str(launcher / 'blumkin'))} mcp serve",
        started_at=datetime(2026, 12, 4, tzinfo=UTC),
    )
    stale = agent_processes.stale_mcp_serve_processes(
        [proc], installed_at=datetime(2026, 12, 8, tzinfo=UTC)
    )
    assert [p.pid for p in stale] == [1]


def test_stale_mcp_serve_ignores_a_nested_environment(monkeypatch, tmp_path) -> None:
    from datetime import UTC, datetime

    from blumkin.agent import processes as agent_processes

    base = tmp_path / "base"
    nested = base / "envs" / "other"
    (nested / "bin").mkdir(parents=True)
    (nested / "pyvenv.cfg").write_text("home = /usr\n")
    monkeypatch.setattr(sys, "prefix", str(base))
    proc = agent_processes.McpServeProcess(
        pid=1,
        command=f"{shlex.quote(str(nested / 'bin' / 'python'))} -m blumkin mcp serve",
        started_at=datetime(2026, 12, 4, tzinfo=UTC),
    )
    installed = datetime(2026, 12, 8, tzinfo=UTC)
    assert agent_processes.stale_mcp_serve_processes([proc], installed_at=installed) == []


def test_stale_mcp_serve_ignores_a_conda_environment_and_its_symlinked_launcher(
    monkeypatch, tmp_path
) -> None:
    from datetime import UTC, datetime

    from blumkin.agent import processes as agent_processes

    base = tmp_path / "base"
    conda_env = base / "envs" / "other"
    (conda_env / "bin").mkdir(parents=True)
    (conda_env / "conda-meta").mkdir()
    (conda_env / "bin" / "blumkin").write_text("")
    launcher = tmp_path / "local" / "bin"
    launcher.mkdir(parents=True)
    (launcher / "blumkin").symlink_to(conda_env / "bin" / "blumkin")
    monkeypatch.setattr(sys, "prefix", str(base))
    started = datetime(2026, 12, 4, tzinfo=UTC)
    installed = datetime(2026, 12, 8, tzinfo=UTC)
    commands = (
        f"{shlex.quote(str(conda_env / 'bin' / 'python'))} -m blumkin mcp serve",
        f"/usr/bin/python3 {shlex.quote(str(launcher / 'blumkin'))} mcp serve",
    )
    procs = [
        agent_processes.McpServeProcess(pid=n, command=command, started_at=started)
        for n, command in enumerate(commands, start=1)
    ]
    assert agent_processes.stale_mcp_serve_processes(procs, installed_at=installed) == []


def test_stale_mcp_serve_skips_a_launcher_repointed_after_the_process_started(
    monkeypatch, tmp_path
) -> None:
    from datetime import UTC, datetime

    from blumkin.agent import processes as agent_processes

    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "bin" / "blumkin").write_text("")
    launcher = tmp_path / "local" / "bin"
    launcher.mkdir(parents=True)
    (launcher / "blumkin").symlink_to(venv / "bin" / "blumkin")
    _age_symlink(launcher / "blumkin", datetime(2026, 12, 6, tzinfo=UTC))
    monkeypatch.setattr(sys, "prefix", str(venv))
    proc = agent_processes.McpServeProcess(
        pid=1,
        command=f"/usr/bin/python3 {shlex.quote(str(launcher / 'blumkin'))} mcp serve",
        started_at=datetime(2026, 12, 4, tzinfo=UTC),
    )
    installed = datetime(2026, 12, 8, tzinfo=UTC)
    assert agent_processes.stale_mcp_serve_processes([proc], installed_at=installed) == []


def test_doctor_lists_the_optional_extras(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "config.toml").write_text(_CONFIG)
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(cli, "macos_keychain_missing", lambda cfg: False)
    rows = [
        {
            "installed": False,
            "missing_binaries": ["tesseract"],
            "missing_modules": ["pytesseract"],
            "name": "ocr",
            "unlocks": "scanned PDFs",
        },
        {
            "installed": True,
            "missing_binaries": [],
            "missing_modules": [],
            "name": "xlsx",
            "unlocks": "spreadsheets",
        },
    ]
    monkeypatch.setattr(cli, "extras_report", lambda: rows)
    with patch("blumkin.cli._workspace", return_value=_provider()):
        as_json = CliRunner().invoke(main, ["doctor", "--json"])
        as_text = CliRunner().invoke(main, ["doctor"])
    assert json.loads(as_json.stdout)["extras"] == rows
    assert "extra: ocr not installed (missing on PATH: tesseract) - unlocks scanned PDFs" in (
        as_text.stdout
    )
    assert "extra: xlsx installed - unlocks spreadsheets" in as_text.stdout


def test_doctor_warns_when_the_login_browser_program_is_not_found(
    tmp_path: Path, monkeypatch
) -> None:
    (tmp_path / "config.toml").write_text(
        _CONFIG + 'login_browser = ["no-such-browser-program", "{url}"]\n'
    )
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(cli, "macos_keychain_missing", lambda cfg: False)
    with patch("blumkin.cli._workspace", return_value=_provider()):
        result = CliRunner().invoke(main, ["doctor", "--json"])
    payload = json.loads(result.stdout)
    assert any("login_browser" in w and "no-such-browser-program" in w for w in payload["warnings"])


def test_doctor_is_quiet_when_the_login_browser_program_exists(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "config.toml").write_text(
        _CONFIG + "login_browser = [" + json.dumps(sys.executable) + ', "{url}"]\n'
    )
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(cli, "macos_keychain_missing", lambda cfg: False)
    with patch("blumkin.cli._workspace", return_value=_provider()):
        result = CliRunner().invoke(main, ["doctor", "--json"])
    assert json.loads(result.stdout)["warnings"] == []
