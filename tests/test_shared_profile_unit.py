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
account = "me@example.com"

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
        (_SHARED.replace("me@example.com", "someone@gmail.com", 1), "personal account"),
        (_SHARED.replace("work-entra]", "time-sheet]", 1), "has the name of a task"),
    ],
)
def test_a_task_that_does_not_fit_a_shared_profile_is_refused(text: str, message: str) -> None:
    import tomllib

    with pytest.raises(ProviderConfigError, match=message):
        _browser_config(tomllib.loads(text))


def test_the_attach_list_belongs_to_one_browser_process(tmp_path: Path) -> None:
    write_session(tmp_path, _SESSION)
    assert record_attached(tmp_path, _SESSION, "time-sheet") == ["time-sheet"]
    assert record_attached(tmp_path, _SESSION, "expense-report") == [
        "expense-report",
        "time-sheet",
    ]
    restarted = BrowserSession(browser="edge", pid=_SESSION.pid + 1, port=1, started_at="x")
    assert attached_tasks(tmp_path, restarted) == []
    assert detach_task(tmp_path, _SESSION, "time-sheet") == ["expense-report"]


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
        tmp_path, ["time-sheet", "expense-report"], "work-entra", account="me@example.com"
    )

    assert plan["written"] is False and plan["kept"] == "time-sheet"
    assert (tmp_path / "config.toml").read_text() == before
    assert (tmp_path / "browser-profiles" / "time-sheet").is_dir()


def test_share_keeps_one_signed_in_folder_and_points_the_others_at_it(tmp_path: Path) -> None:
    _private_tasks(tmp_path, "time-sheet", "expense-report")

    result = share_profiles(
        tmp_path,
        ["time-sheet", "expense-report"],
        "work-entra",
        account="me@example.com",
        write=True,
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
        account="me@example.com",
        delete_unused=True,
        write=True,
    )

    assert not (tmp_path / "browser-profiles" / "expense-report").exists()


@pytest.mark.parametrize(
    ("tasks", "name", "account", "message"),
    [
        (["time-sheet", "github-admin"], "work-entra", "me@example.com", "administrator session"),
        (["time-sheet", "expense-report"], "work-entra", "someone@gmail.com", "personal account"),
        (["time-sheet", "missing"], "work-entra", "me@example.com", "browser profile"),
        (["time-sheet"], "time-sheet", "me@example.com", "new name"),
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
            tmp_path, ["time-sheet", "expense-report"], "work-entra", account="me@example.com"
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


def test_the_share_command_refuses_delete_unused_without_yes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text('[profiles.default]\nclient_id = "abc-123"\n')
    runner = CliRunner()
    args = ["browser", "profile", "share", "a", "b", "--as", "w", "--account", "x@example.com"]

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
    args += ["--as", "work-entra", "--account", "me@example.com"]

    plan = runner.invoke(main, args)
    done = runner.invoke(main, [*args, "--yes"])

    assert plan.exit_code == 0 and "would share" in plan.output and "--yes" in plan.output
    assert done.exit_code == 0 and "shared the profile" in done.output
    assert "profile delete TASK --yes" in done.output


def test_old_private_folders_can_be_deleted_after_a_share(tmp_path: Path) -> None:
    from blumkin.browser.commands import delete_task_profile

    _private_tasks(tmp_path, "time-sheet", "expense-report")
    share_profiles(
        tmp_path,
        ["time-sheet", "expense-report"],
        "work-entra",
        account="me@example.com",
        write=True,
    )

    delete_task_profile(tmp_path, "expense-report")

    assert not (tmp_path / "browser-profiles" / "expense-report").exists()
    assert (tmp_path / "browser-profiles" / "work-entra").is_dir()
    with pytest.raises(BrowserProfileError, match="no private folder"):
        delete_task_profile(tmp_path, "expense-report")


def test_a_shared_folder_without_a_declaration_is_nobodys(tmp_path: Path) -> None:
    _config(tmp_path, _SHARED)
    create_task_profile(tmp_path, "work-entra", shared=True)
    _config(tmp_path, "")  # the declaration was removed

    assert load_profile(tmp_path, "work-entra") is None  # never a task
    assert load_profile(tmp_path, "work-entra", folder=True) is not None  # but deletable
    with pytest.raises(BrowserProfileError, match="--shared"):
        create_profile(tmp_path, "work-entra")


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
            account="me@example.com",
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
        account="me@example.com",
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
            tmp_path, ["time-sheet", "expense-report"], "work-entra", account="me@example.com"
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
            account="me@example.com",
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

    monkeypatch.setattr("blumkin.browser.commands._count_pages_quickly", lambda endpoint: 1)
    status = runner.invoke(main, ["browser", "status", "time-sheet"])
    detached = runner.invoke(main, ["browser", "close", "time-sheet"])

    assert "shared profile work-entra" in status.output and "attached:" in status.output
    assert detached.exit_code == 0 and "stays open for expense-report" in detached.output
    assert closed == []


def test_sign_in_refuses_an_address_that_is_not_the_shared_profiles_account(
    tmp_path: Path,
) -> None:
    import tomllib

    from blumkin.browser.actions import SignInNotAuthorizedError, sign_in_task
    from blumkin.config import BrowserSetup

    text = _SHARED.replace(
        'allowed_controls = ["Save"]',
        'allowed_controls = ["Save"]\nsign_in_account = true\nallowed_hosts = ["erp.example.com"]',
        1,
    )
    setup = BrowserSetup(browser=_browser_config(tomllib.loads(text)), config_dir=tmp_path)

    with pytest.raises(SignInNotAuthorizedError, match="shared browser profile"):
        sign_in_task(setup, "time-sheet", email="other@example.com")


def test_a_broken_config_is_an_error_never_a_private_folder(tmp_path: Path) -> None:
    _config(tmp_path, _SHARED)
    create_profile(tmp_path, "time-sheet")
    private = tmp_path / "browser-profiles" / "time-sheet"
    private.mkdir()  # an old private folder of the task
    (private / ".blumkin-profile.json").write_text("{}")
    _config(tmp_path, "[browser\nbroken")

    with pytest.raises(ProviderConfigError, match="config.toml"):
        load_profile(tmp_path, "time-sheet")


def test_a_private_folder_is_not_taken_for_the_shared_one(tmp_path: Path) -> None:
    _config(tmp_path, _SHARED)
    private = tmp_path / "browser-profiles" / "work-entra"
    private.mkdir(parents=True)  # a private folder of that name, not marked shared
    (private / ".blumkin-profile.json").write_text('{"task": "work-entra"}')

    with pytest.raises(BrowserProfileError, match="marked shared"):
        load_profile(tmp_path, "time-sheet")
    with pytest.raises(BrowserProfileError, match="marked shared"):
        create_profile(tmp_path, "time-sheet")


def test_a_named_shared_folder_needs_a_declaration(tmp_path: Path) -> None:
    with pytest.raises(BrowserProfileError, match="to be declared"):
        create_task_profile(tmp_path, "work-entra", shared=True)

    assert not (tmp_path / "browser-profiles" / "work-entra").exists()


def test_an_existing_shared_folder_is_refused_once_it_sits_in_a_git_tree(tmp_path: Path) -> None:
    _config(tmp_path, _SHARED)
    create_profile(tmp_path, "time-sheet")
    (tmp_path / ".git").mkdir()

    with pytest.raises(BrowserProfileError, match="git working tree"):
        load_profile(tmp_path, "time-sheet")
    with pytest.raises(BrowserProfileError, match="git working tree"):
        create_profile(tmp_path, "time-sheet")


def test_a_malformed_attach_record_is_empty(tmp_path: Path) -> None:
    (tmp_path / ".blumkin-attached.json").write_text(
        json.dumps({"pid": _SESSION.pid, "tasks": "sheet"})
    )

    assert attached_tasks(tmp_path, _SESSION) == []


def test_an_attach_for_a_replaced_browser_is_refused(tmp_path: Path) -> None:
    from blumkin.browser.profiles import ProfileBusyError, attach_lock

    write_session(tmp_path, _SESSION)
    stale = BrowserSession(browser="edge", pid=_SESSION.pid + 5, port=1, started_at="x")

    with attach_lock(tmp_path), pytest.raises(ProfileBusyError, match="closed or restarted"):
        record_attached(tmp_path, stale, "time-sheet")

    assert attached_tasks(tmp_path, _SESSION) == []


def test_the_second_launch_attaches_to_the_running_browser(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from blumkin.browser.commands import launch_task_browser
    from blumkin.config import BrowserSetup

    _config(tmp_path, _SHARED)
    profile = create_profile(tmp_path, "time-sheet")
    write_session(profile.path, _SESSION)
    import tomllib

    setup = BrowserSetup(browser=_browser_config(tomllib.loads(_SHARED)), config_dir=tmp_path)

    first = launch_task_browser(setup, "time-sheet")
    second = launch_task_browser(setup, "expense-report")

    assert first["already_running"] and second["already_running"]
    assert second["attached"] == ["expense-report", "time-sheet"]
    assert second["shared_profile"] == "work-entra"


def test_the_last_detach_closes_the_browser_while_holding_the_attach_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import fcntl

    _config(tmp_path, _SHARED)
    profile = create_profile(tmp_path, "time-sheet")
    write_session(profile.path, _SESSION)
    record_attached(profile.path, _SESSION, "time-sheet")
    held: list[bool] = []

    def fake_close(found: Any, **_kw: Any) -> Any:
        from blumkin.browser.launcher import CloseResult

        fd = os.open(found.path / ".blumkin-attach.lock", os.O_RDWR | os.O_CREAT)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            held.append(False)
        except BlockingIOError:
            held.append(True)  # the closer still holds the lock: a launch would have to wait
        finally:
            os.close(fd)
        return CloseResult(forced=False, was_running=True)

    monkeypatch.setattr("blumkin.browser.commands.close_browser", fake_close)

    close_task_browser(tmp_path, "time-sheet")

    assert held == [True]


def test_an_interrupt_after_the_move_puts_the_folder_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _private_tasks(tmp_path, "time-sheet", "expense-report")

    def interrupted(path: Path, text: str) -> None:
        if path.name == "config.toml":
            raise KeyboardInterrupt
        path.write_text(text)

    monkeypatch.setattr("blumkin.browser.shared_profile.write_private", interrupted)

    with pytest.raises(KeyboardInterrupt):
        share_profiles(
            tmp_path,
            ["time-sheet", "expense-report"],
            "work-entra",
            account="me@example.com",
            write=True,
        )

    assert (tmp_path / "browser-profiles" / "time-sheet" / "Cookies").is_file()
    assert not (tmp_path / "browser-profiles" / "work-entra").exists()


def test_share_refuses_a_name_the_config_already_declares(tmp_path: Path) -> None:
    _private_tasks(tmp_path, "time-sheet", "expense-report")
    with (tmp_path / "config.toml").open("a") as handle:
        handle.write('\n[browser.profiles.work-entra]\naccount = "another"\n')

    with pytest.raises(ShareProfileError, match="already declares"):
        share_profiles(
            tmp_path, ["time-sheet", "expense-report"], "work-entra", account="me@example.com"
        )


def test_a_second_share_from_a_stale_snapshot_is_refused(tmp_path: Path) -> None:
    _private_tasks(tmp_path, "time-sheet", "expense-report", "other")
    share_profiles(
        tmp_path, ["time-sheet", "expense-report"], "first", account="me@example.com", write=True
    )

    with pytest.raises(ShareProfileError, match="private profile"):
        share_profiles(
            tmp_path, ["expense-report", "other"], "second", account="me@example.com", write=True
        )

    assert (tmp_path / "browser-profiles" / "other").is_dir()


def test_msn_is_a_personal_domain() -> None:
    import tomllib

    with pytest.raises(ProviderConfigError, match="personal account"):
        _browser_config(tomllib.loads('[browser.profiles.w]\naccount = "someone@msn.com"\n'))


def test_a_declared_shared_name_cannot_be_created_as_a_private_task(tmp_path: Path) -> None:
    _config(tmp_path, _SHARED)

    with pytest.raises(BrowserProfileError, match="--shared"):
        create_profile(tmp_path, "work-entra")

    assert not (tmp_path / "browser-profiles" / "work-entra").exists()


def test_share_refuses_a_symlinked_config(tmp_path: Path) -> None:
    _private_tasks(tmp_path, "time-sheet", "expense-report")
    real = tmp_path / "real.toml"
    (tmp_path / "config.toml").rename(real)
    (tmp_path / "config.toml").symlink_to(real)

    with pytest.raises(ShareProfileError, match="symlink"):
        share_profiles(
            tmp_path, ["time-sheet", "expense-report"], "work-entra", account="me@example.com"
        )


def test_close_says_when_the_task_was_never_attached(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = _cli_env(tmp_path, monkeypatch)
    _config(tmp_path, _SHARED)
    profile = create_profile(tmp_path, "time-sheet")
    write_session(profile.path, _SESSION)
    record_attached(profile.path, _SESSION, "expense-report")
    _closer(monkeypatch)

    result = runner.invoke(main, ["browser", "close", "time-sheet"])

    assert "was not attached" in result.output and "detached" not in result.output


def test_share_completes_task_names_and_keep() -> None:
    from blumkin.completion_values import _WIRING, browser_task_names

    wired = {
        (kind, name): fn
        for kind, name, fn, prefixes in _WIRING
        if ("browser", "profile", "share") in prefixes
    }
    assert wired[("argument", "tasks")] is browser_task_names
    assert wired[("option", "--keep")] is browser_task_names


def test_a_shared_profiles_own_name_is_not_a_task(tmp_path: Path) -> None:
    from blumkin.browser.commands import TaskNotFoundError, require_profile

    _config(tmp_path, _SHARED)
    create_task_profile(tmp_path, "work-entra", shared=True)

    assert load_profile(tmp_path, "work-entra") is None
    with pytest.raises(TaskNotFoundError):
        require_profile(tmp_path, "work-entra")
    folder = load_profile(tmp_path, "work-entra", folder=True)
    assert folder is not None and folder.shared == "work-entra"


def test_launch_refuses_the_shared_profiles_own_name(tmp_path: Path) -> None:
    import tomllib

    from blumkin.browser.commands import TaskNotFoundError, launch_task_browser
    from blumkin.config import BrowserSetup

    _config(tmp_path, _SHARED)
    create_task_profile(tmp_path, "work-entra", shared=True)
    setup = BrowserSetup(browser=_browser_config(tomllib.loads(_SHARED)), config_dir=tmp_path)

    with pytest.raises(TaskNotFoundError):
        launch_task_browser(setup, "work-entra")


def test_status_and_completion_do_not_offer_the_shared_folder_as_a_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from blumkin.browser.commands import task_status
    from blumkin.completion_values import browser_task_names

    _config(tmp_path, _SHARED)
    create_task_profile(tmp_path, "work-entra", shared=True)
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    names = {item.value for item in browser_task_names(None, None, "")}  # type: ignore[arg-type]

    (entry,) = task_status(tmp_path, None, count_pages=lambda endpoint: 0)["profiles"]

    assert "work-entra" not in names
    assert "not a task" in entry["note"]


def test_a_shared_profile_account_must_be_a_sign_in_address() -> None:
    import tomllib

    with pytest.raises(ProviderConfigError, match="sign-in address"):
        _browser_config(tomllib.loads('[browser.profiles.w]\naccount = "sign-in-name"\n'))


def test_a_folder_left_by_a_share_is_listed_as_unused(tmp_path: Path) -> None:
    from blumkin.browser.commands import task_status

    _private_tasks(tmp_path, "time-sheet", "expense-report")
    share_profiles(
        tmp_path,
        ["time-sheet", "expense-report"],
        "work-entra",
        account="me@example.com",
        write=True,
    )

    rows = {p.task: p for p in list_profiles(tmp_path)}
    entries = {
        e["task"]: e
        for e in task_status(tmp_path, None, count_pages=lambda endpoint: 0)["profiles"]
    }

    assert rows["expense-report"].unused is True and rows["work-entra"].unused is False
    assert "unused private folder" in entries["expense-report"]["note"]
    assert "profile delete expense-report" in entries["expense-report"]["note"]


def test_keep_chooses_whose_folder_becomes_the_shared_one(tmp_path: Path) -> None:
    _private_tasks(tmp_path, "time-sheet", "expense-report")

    result = share_profiles(
        tmp_path,
        ["time-sheet", "expense-report"],
        "work-entra",
        account="me@example.com",
        keep="expense-report",
        write=True,
    )

    shared = tmp_path / "browser-profiles" / "work-entra"
    assert (shared / "Cookies").read_text() == "cookies of expense-report"
    assert result["kept"] == "expense-report"
    assert result["unused"] == [str(tmp_path / "browser-profiles" / "time-sheet")]
    assert (tmp_path / "browser-profiles" / "time-sheet").is_dir()


def test_keep_must_be_one_of_the_tasks(tmp_path: Path) -> None:
    _private_tasks(tmp_path, "time-sheet", "expense-report")

    with pytest.raises(ShareProfileError, match="--keep"):
        share_profiles(
            tmp_path,
            ["time-sheet", "expense-report"],
            "work-entra",
            account="me@example.com",
            keep="other",
        )


def test_any_task_command_attaches_the_task_so_close_keeps_the_browser_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from blumkin.browser import cdp

    _config(tmp_path, _SHARED)
    launcher = create_profile(tmp_path, "time-sheet")
    other = load_profile(tmp_path, "expense-report")
    assert other is not None or create_profile(tmp_path, "expense-report")
    write_session(launcher.path, _SESSION)
    record_attached(launcher.path, _SESSION, "time-sheet")
    monkeypatch.setattr(cdp, "open_driver", lambda *a, **k: object())

    cdp.attach(load_profile(tmp_path, "expense-report"))  # type: ignore[arg-type]  # a goto, fill...
    closed = _closer(monkeypatch)
    result = close_task_browser(tmp_path, "time-sheet")

    assert result["kept_running"] is True and result["still_attached"] == ["expense-report"]
    assert closed == []


def test_recording_and_capture_attaches_register_the_task_but_a_diagnostic_does_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from blumkin.browser import cdp

    _config(tmp_path, _SHARED)
    profile = create_profile(tmp_path, "time-sheet")
    write_session(profile.path, _SESSION)
    monkeypatch.setattr(cdp, "open_driver", lambda *a, **k: object())

    cdp.attach(profile, open_page=False)  # a recording or a capture: a real use of the browser
    assert attached_tasks(profile.path, _SESSION) == ["time-sheet"]

    detach_task(profile.path, _SESSION, "time-sheet")
    cdp.attach(profile, open_page=False, register=False)  # `status --verbose`, a request watch
    assert attached_tasks(profile.path, _SESSION) == []


def test_a_config_dir_symlinked_into_a_git_checkout_is_refused(tmp_path: Path) -> None:
    checkout = tmp_path / "checkout"
    (checkout / ".git").mkdir(parents=True)
    real = checkout / "cfg"
    real.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(real)
    _config(alias, _SHARED)

    with pytest.raises(BrowserProfileError, match="git working tree"):
        create_profile(alias, "time-sheet")

    with pytest.raises(ShareProfileError, match="git working tree"):
        share_profiles(alias, ["a-task", "b-task"], "w", account="me@example.com")


def test_a_disk_full_failure_still_restores_the_marker_without_new_space(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _private_tasks(tmp_path, "time-sheet", "expense-report")
    real = write_private_original()

    def full(path: Path, text: str) -> None:
        if path.name == ".blumkin-profile.json" and "shared" in text:
            raise OSError("disk full")
        if path.name == "config.toml":
            raise OSError("disk full")
        real(path, text)

    monkeypatch.setattr("blumkin.browser.shared_profile.write_private", full)

    with pytest.raises(OSError, match="disk full"):
        share_profiles(
            tmp_path,
            ["time-sheet", "expense-report"],
            "work-entra",
            account="me@example.com",
            write=True,
        )

    folder = tmp_path / "browser-profiles" / "time-sheet"
    assert "shared" not in json.loads((folder / ".blumkin-profile.json").read_text())
    assert not (folder / ".blumkin-profile.json.orig").exists()
    assert load_profile(tmp_path, "time-sheet").shared is None  # type: ignore[union-attr]


def write_private_original() -> Any:
    from blumkin.browser.profiles import write_private

    return write_private


def test_an_interrupt_after_the_config_was_replaced_restores_both(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _private_tasks(tmp_path, "time-sheet", "expense-report")
    before = (tmp_path / "config.toml").read_text()
    real = write_private_original()

    def late(path: Path, text: str) -> None:
        real(path, text)
        if path.name == "config.toml" and "work-entra" in text:
            raise KeyboardInterrupt

    monkeypatch.setattr("blumkin.browser.shared_profile.write_private", late)

    with pytest.raises(KeyboardInterrupt):
        share_profiles(
            tmp_path,
            ["time-sheet", "expense-report"],
            "work-entra",
            account="me@example.com",
            write=True,
        )

    assert (tmp_path / "config.toml").read_text() == before
    assert (tmp_path / "browser-profiles" / "time-sheet" / "Cookies").is_file()
    assert not (tmp_path / "browser-profiles" / "work-entra").exists()


def test_the_kept_folder_with_its_own_git_directory_is_refused(tmp_path: Path) -> None:
    _private_tasks(tmp_path, "time-sheet", "expense-report")
    (tmp_path / "browser-profiles" / "time-sheet" / ".git").mkdir()

    with pytest.raises(ShareProfileError, match="git working tree"):
        share_profiles(
            tmp_path,
            ["time-sheet", "expense-report"],
            "work-entra",
            account="me@example.com",
            write=True,
        )


def test_a_shared_folder_with_its_own_git_directory_is_refused(tmp_path: Path) -> None:
    _config(tmp_path, _SHARED)
    create_profile(tmp_path, "time-sheet")
    (tmp_path / "browser-profiles" / "work-entra" / ".git").mkdir()

    with pytest.raises(BrowserProfileError, match="git working tree"):
        load_profile(tmp_path, "time-sheet")


def test_an_unmarked_folder_with_a_declared_shared_name_is_not_a_task(tmp_path: Path) -> None:
    _config(tmp_path, _SHARED)
    create_profile(tmp_path, "work-entra", shared=True)
    marker = tmp_path / "browser-profiles" / "work-entra" / ".blumkin-profile.json"
    marker.write_text(json.dumps({"task": "work-entra"}))

    assert load_profile(tmp_path, "work-entra") is None


def test_an_unused_private_folder_is_deleted_before_the_shared_one_exists(
    tmp_path: Path,
) -> None:
    from blumkin.browser.commands import delete_task_profile

    _config(tmp_path, "[browser.tasks.expense-report]\nallowed_controls = []\n")
    create_profile(tmp_path, "expense-report")
    _config(tmp_path, _SHARED)  # now it names a shared folder that does not exist yet
    folder = tmp_path / "browser-profiles" / "expense-report"
    assert folder.is_dir()

    delete_task_profile(tmp_path, "expense-report")

    assert not folder.exists()


def test_an_interrupt_as_the_rename_completes_puts_the_folder_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _private_tasks(tmp_path, "time-sheet", "expense-report")
    real_rename = os.rename

    def interrupted(src: Any, dst: Any) -> None:
        real_rename(src, dst)
        if Path(dst).name == "work-entra":
            raise KeyboardInterrupt

    monkeypatch.setattr("blumkin.browser.shared_profile.os.rename", interrupted)

    with pytest.raises(KeyboardInterrupt):
        share_profiles(
            tmp_path,
            ["time-sheet", "expense-report"],
            "work-entra",
            account="me@example.com",
            write=True,
        )

    folder = tmp_path / "browser-profiles" / "time-sheet"
    assert (folder / "Cookies").is_file()
    assert not (folder / ".blumkin-profile.json.orig").exists()
    assert not (tmp_path / "browser-profiles" / "work-entra").exists()


@pytest.mark.parametrize(
    "account", ["me@@example.com", "me@example", "a b@example.com", "@example.com"]
)
def test_a_malformed_account_address_is_refused(account: str) -> None:
    import tomllib

    with pytest.raises(ProviderConfigError, match="sign-in address"):
        _browser_config(tomllib.loads(f'[browser.profiles.w]\naccount = "{account}"\n'))
