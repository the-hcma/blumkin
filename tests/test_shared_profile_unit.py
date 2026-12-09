"""Shared browser profiles: tasks of one account share one folder and one browser (issue #917)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from blumkin.browser.commands import close_task_browser, create_task_profile
from blumkin.browser.profiles import (
    BrowserProfileError,
    BrowserSession,
    attached_tasks,
    create_profile,
    detach_task,
    list_profiles,
    load_profile,
    record_attached,
    write_session,
)
from blumkin.browser.shared_profile import ShareProfileError, share_profiles
from blumkin.cli import main
from blumkin.config import _browser_config
from blumkin.providers.kind import ProviderConfigError

_SESSION = BrowserSession(browser="edge", pid=os.getpid(), port=40123, started_at="2026-01-01Z")


def _config(tmp_path: Path, text: str) -> None:
    (tmp_path / "config.toml").write_text(text)


_SHARED = """
[browser.profiles.work-entra]
account = "sign-in-name"

[browser.tasks.time-sheet]
profile = "work-entra"
allowed_controls = ["Save"]

[browser.tasks.expense-report]
profile = "work-entra"
allowed_controls = ["Create Report"]
"""


@pytest.fixture(autouse=True)
def _alive(monkeypatch: pytest.MonkeyPatch) -> None:
    for module in ("profiles", "shared_profile"):
        monkeypatch.setattr(
            f"blumkin.browser.{module}.process_is_browser_for",
            lambda pid, profile_dir, **kwargs: pid == os.getpid(),
        )


def test_tasks_of_a_shared_profile_use_one_folder(tmp_path: Path) -> None:
    _config(tmp_path, _SHARED)

    first = create_profile(tmp_path, "time-sheet")
    second = create_profile(tmp_path, "expense-report")

    assert first.path == second.path == tmp_path / "browser-profiles" / "work-entra"
    assert first.shared == second.shared == "work-entra"
    assert load_profile(tmp_path, "time-sheet") == first


def test_a_task_without_the_key_keeps_its_private_folder(tmp_path: Path) -> None:
    _config(tmp_path, _SHARED + '\n[browser.tasks.other]\nallowed_controls = ["Go"]\n')

    other = create_profile(tmp_path, "other")

    assert other.path == tmp_path / "browser-profiles" / "other" and other.shared is None


def test_the_shared_profile_is_listed_once_and_marked(tmp_path: Path) -> None:
    _config(tmp_path, _SHARED)
    create_profile(tmp_path, "time-sheet")

    (entry,) = list_profiles(tmp_path)

    assert entry.task == "work-entra" and entry.shared == "work-entra"


def test_a_shared_folder_is_refused_inside_a_git_working_tree(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    _config(tmp_path, _SHARED)

    with pytest.raises(BrowserProfileError, match="git working tree"):
        create_profile(tmp_path, "time-sheet")


@pytest.mark.parametrize(
    ("text", "message"),
    [
        (_SHARED.replace('profile = "work-entra"', 'profile = "missing"', 1), "not declared"),
        (
            _SHARED.replace("time-sheet", "time-sheet-admin", 1),
            "administrator session",
        ),
        (
            _SHARED.replace('allowed_controls = ["Save"]', 'account = "other-account"', 1),
            "different accounts",
        ),
        (_SHARED.replace("sign-in-name", "someone@gmail.com", 1), "personal account"),
        (_SHARED.replace("work-entra]", "time-sheet]", 1), "has the name of a task"),
    ],
)
def test_a_task_that_does_not_fit_a_shared_profile_is_refused(text: str, message: str) -> None:
    import tomllib

    with pytest.raises(ProviderConfigError, match=message):
        _browser_config(tomllib.loads(text))


def test_the_attach_list_belongs_to_one_browser_process() -> None:
    from tempfile import TemporaryDirectory

    with TemporaryDirectory() as raw:
        folder = Path(raw)
        assert record_attached(folder, _SESSION, "time-sheet") == ["time-sheet"]
        assert record_attached(folder, _SESSION, "expense-report") == [
            "expense-report",
            "time-sheet",
        ]
        restarted = BrowserSession(browser="edge", pid=_SESSION.pid + 1, port=1, started_at="x")
        assert attached_tasks(folder, restarted) == []
        assert detach_task(folder, _SESSION, "time-sheet") == ["expense-report"]


def _closer(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    from blumkin.browser.launcher import CloseResult

    calls: list[str] = []

    def fake(profile: Any, **_kw: Any) -> CloseResult:
        calls.append(profile.task)
        return CloseResult(forced=False, was_running=True)

    monkeypatch.setattr("blumkin.browser.commands.close_browser", fake)
    return calls


def test_close_detaches_until_the_last_attached_task_leaves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _config(tmp_path, _SHARED)
    profile = create_profile(tmp_path, "time-sheet")
    write_session(profile.path, _SESSION)
    record_attached(profile.path, _SESSION, "time-sheet")
    record_attached(profile.path, _SESSION, "expense-report")
    closed = _closer(monkeypatch)

    first = close_task_browser(tmp_path, "time-sheet")
    last = close_task_browser(tmp_path, "expense-report")

    assert first["kept_running"] is True and first["still_attached"] == ["expense-report"]
    assert closed == ["expense-report"] and last["kept_running"] is False


def test_force_closes_the_browser_for_everyone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _config(tmp_path, _SHARED)
    profile = create_profile(tmp_path, "time-sheet")
    write_session(profile.path, _SESSION)
    record_attached(profile.path, _SESSION, "expense-report")
    closed = _closer(monkeypatch)

    result = close_task_browser(tmp_path, "time-sheet", force=True)

    assert closed == ["time-sheet"] and result["kept_running"] is False


def test_a_private_task_closes_as_before(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    create_profile(tmp_path, "solo")
    closed = _closer(monkeypatch)

    assert close_task_browser(tmp_path, "solo")["still_attached"] == []
    assert closed == ["solo"]


def _private_tasks(tmp_path: Path, *tasks: str) -> None:
    body = "".join(f'[browser.tasks.{t}]\nallowed_controls = ["Save"]\n\n' for t in tasks)
    _config(tmp_path, body)
    for task in tasks:
        create_profile(tmp_path, task)
        (tmp_path / "browser-profiles" / task / "Cookies").write_text(f"cookies of {task}")


def test_share_shows_the_plan_without_yes(tmp_path: Path) -> None:
    _private_tasks(tmp_path, "time-sheet", "expense-report")
    before = (tmp_path / "config.toml").read_text()

    plan = share_profiles(
        tmp_path, ["time-sheet", "expense-report"], "work-entra", account="sign-in-name"
    )

    assert plan["written"] is False and plan["kept"] == "time-sheet"
    assert (tmp_path / "config.toml").read_text() == before
    assert (tmp_path / "browser-profiles" / "time-sheet").is_dir()


def test_share_keeps_one_signed_in_folder_and_points_the_others_at_it(tmp_path: Path) -> None:
    _private_tasks(tmp_path, "time-sheet", "expense-report")

    result = share_profiles(
        tmp_path, ["time-sheet", "expense-report"], "work-entra", account="sign-in-name", write=True
    )

    shared = tmp_path / "browser-profiles" / "work-entra"
    assert (shared / "Cookies").read_text() == "cookies of time-sheet"
    assert not (tmp_path / "browser-profiles" / "time-sheet").exists()
    assert (tmp_path / "browser-profiles" / "expense-report").is_dir()  # kept until asked
    assert result["unused"] == [str(tmp_path / "browser-profiles" / "expense-report")]
    assert load_profile(tmp_path, "expense-report").path == shared  # type: ignore[union-attr]
    assert load_profile(tmp_path, "time-sheet").shared == "work-entra"  # type: ignore[union-attr]
    assert 'allowed_controls = ["Save"]' in (tmp_path / "config.toml").read_text()


def test_share_deletes_the_unused_folders_only_when_asked(tmp_path: Path) -> None:
    _private_tasks(tmp_path, "time-sheet", "expense-report")

    share_profiles(
        tmp_path,
        ["time-sheet", "expense-report"],
        "work-entra",
        account="sign-in-name",
        delete_unused=True,
        write=True,
    )

    assert not (tmp_path / "browser-profiles" / "expense-report").exists()


@pytest.mark.parametrize(
    ("tasks", "name", "account", "message"),
    [
        (["time-sheet", "github-admin"], "work-entra", "sign-in-name", "administrator session"),
        (["time-sheet", "expense-report"], "work-entra", "someone@gmail.com", "personal account"),
        (["time-sheet", "missing"], "work-entra", "sign-in-name", "browser profile"),
        (["time-sheet"], "time-sheet", "sign-in-name", "new name"),
    ],
)
def test_share_refuses_what_does_not_fit(
    tmp_path: Path, tasks: list[str], name: str, account: str, message: str
) -> None:
    _private_tasks(tmp_path, "time-sheet", "expense-report", "github-admin")

    with pytest.raises(ShareProfileError, match=message):
        share_profiles(tmp_path, tasks, name, account=account, write=True)

    assert (tmp_path / "browser-profiles" / "time-sheet").is_dir()  # nothing moved


def test_share_refuses_while_a_browser_runs(tmp_path: Path) -> None:
    _private_tasks(tmp_path, "time-sheet", "expense-report")
    write_session(tmp_path / "browser-profiles" / "expense-report", _SESSION)

    with pytest.raises(ShareProfileError, match="closed"):
        share_profiles(
            tmp_path, ["time-sheet", "expense-report"], "work-entra", account="sign-in-name"
        )


def test_the_shared_profile_cannot_be_deleted_while_a_task_uses_it(tmp_path: Path) -> None:
    from blumkin.browser.commands import delete_task_profile

    _config(tmp_path, _SHARED)
    create_task_profile(tmp_path, "work-entra", shared=True)

    with pytest.raises(BrowserProfileError, match="time-sheet"):
        delete_task_profile(tmp_path, "work-entra")


def test_a_task_cannot_delete_the_shared_folder_by_its_own_name(tmp_path: Path) -> None:
    from blumkin.browser.commands import delete_task_profile

    _config(tmp_path, _SHARED)
    create_profile(tmp_path, "time-sheet")

    with pytest.raises(BrowserProfileError, match="shared profile"):
        delete_task_profile(tmp_path, "time-sheet")


def test_the_share_command_prints_the_plan_and_needs_yes_to_delete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text('[profiles.default]\nclient_id = "abc-123"\n')
    runner = CliRunner()
    args = ["browser", "profile", "share", "a", "b", "--as", "w", "--account", "x"]

    refused = runner.invoke(main, ["--json", *args, "--delete-unused"])
    assert refused.exit_code != 0 and "--yes" in refused.output


def test_status_lists_who_is_attached(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from blumkin.browser.commands import task_status

    _config(tmp_path, _SHARED)
    profile = create_profile(tmp_path, "time-sheet")
    write_session(profile.path, _SESSION)
    record_attached(profile.path, _SESSION, "time-sheet")

    payload = task_status(tmp_path, "time-sheet", count_pages=lambda endpoint: 1)

    (entry,) = payload["profiles"]
    assert entry["attached"] == ["time-sheet"] and entry["shared_profile"] == "work-entra"
    json.dumps(payload)


def _cli_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> CliRunner:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    return CliRunner()


def test_share_cli_prints_the_plan_then_the_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = _cli_env(tmp_path, monkeypatch)
    _private_tasks(tmp_path, "time-sheet", "expense-report")
    args = ["browser", "profile", "share", "time-sheet", "expense-report"]
    args += ["--as", "work-entra", "--account", "sign-in-name"]

    plan = runner.invoke(main, args)
    done = runner.invoke(main, [*args, "--yes"])

    assert plan.exit_code == 0 and "would share" in plan.output and "--yes" in plan.output
    assert done.exit_code == 0 and "shared the profile" in done.output
    assert "profile delete TASK --yes" in done.output


def test_old_private_folders_can_be_deleted_after_a_share(tmp_path: Path) -> None:
    from blumkin.browser.commands import delete_task_profile

    _private_tasks(tmp_path, "time-sheet", "expense-report")
    share_profiles(
        tmp_path, ["time-sheet", "expense-report"], "work-entra", account="sign-in-name", write=True
    )

    delete_task_profile(tmp_path, "expense-report")

    assert not (tmp_path / "browser-profiles" / "expense-report").exists()
    assert (tmp_path / "browser-profiles" / "work-entra").is_dir()
    with pytest.raises(BrowserProfileError, match="no private folder"):
        delete_task_profile(tmp_path, "expense-report")


def test_a_private_folder_named_like_an_undeclared_shared_one_is_not_shared(
    tmp_path: Path,
) -> None:
    create_task_profile(tmp_path, "orphan", shared=True)  # no [browser.profiles.orphan]

    assert load_profile(tmp_path, "orphan") is None
    with pytest.raises(BrowserProfileError, match="--shared"):
        create_profile(tmp_path, "orphan")


def test_a_failed_config_write_restores_the_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _private_tasks(tmp_path, "time-sheet", "expense-report")

    def boom(path: Path, text: str) -> None:
        if path.name == "config.toml":
            raise OSError("disk full")
        path.write_text(text)

    monkeypatch.setattr("blumkin.browser.shared_profile.write_private", boom)

    with pytest.raises(OSError, match="disk full"):
        share_profiles(
            tmp_path,
            ["time-sheet", "expense-report"],
            "work-entra",
            account="sign-in-name",
            write=True,
        )

    marker = json.loads(
        (tmp_path / "browser-profiles" / "time-sheet" / ".blumkin-profile.json").read_text()
    )
    assert "shared" not in marker and marker["task"] == "time-sheet"
    assert load_profile(tmp_path, "time-sheet").shared is None  # type: ignore[union-attr]


def test_a_failed_deletion_is_reported_not_claimed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _private_tasks(tmp_path, "time-sheet", "expense-report")
    monkeypatch.setattr("blumkin.browser.shared_profile.shutil.rmtree", lambda *a, **k: None)

    result = share_profiles(
        tmp_path,
        ["time-sheet", "expense-report"],
        "work-entra",
        account="sign-in-name",
        delete_unused=True,
        write=True,
    )

    assert result["deleted_unused"] is False
    assert result["delete_failed"] == [str(tmp_path / "browser-profiles" / "expense-report")]


def test_the_plan_refuses_a_folder_inside_a_git_working_tree(tmp_path: Path) -> None:
    _private_tasks(tmp_path, "time-sheet", "expense-report")
    (tmp_path / ".git").mkdir()

    with pytest.raises(ShareProfileError, match="git working tree"):
        share_profiles(
            tmp_path, ["time-sheet", "expense-report"], "work-entra", account="sign-in-name"
        )


def test_a_launch_in_progress_blocks_the_move(tmp_path: Path) -> None:
    from blumkin.browser.profiles import profile_lock

    _private_tasks(tmp_path, "time-sheet", "expense-report")
    holder = load_profile(tmp_path, "expense-report")
    assert holder is not None

    with profile_lock(holder), pytest.raises(ShareProfileError, match="launch"):
        share_profiles(
            tmp_path,
            ["time-sheet", "expense-report"],
            "work-entra",
            account="sign-in-name",
            write=True,
        )

    assert (tmp_path / "browser-profiles" / "time-sheet").is_dir()


def test_create_shared_and_close_and_status_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = _cli_env(tmp_path, monkeypatch)
    _config(tmp_path, _SHARED)

    made = runner.invoke(main, ["browser", "profile", "create", "work-entra", "--shared"])
    assert made.exit_code == 0 and "shared profile work-entra" in made.output

    profile = load_profile(tmp_path, "time-sheet")
    assert profile is not None
    write_session(profile.path, _SESSION)
    record_attached(profile.path, _SESSION, "time-sheet")
    record_attached(profile.path, _SESSION, "expense-report")
    closed = _closer(monkeypatch)

    status = runner.invoke(main, ["browser", "status", "time-sheet"])
    detached = runner.invoke(main, ["browser", "close", "time-sheet"])

    assert "shared profile work-entra" in status.output and "attached:" in status.output
    assert detached.exit_code == 0 and "stays open for expense-report" in detached.output
    assert closed == []
