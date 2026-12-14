"""Launching the task browser on its profile (issue #465)."""

from __future__ import annotations

import fcntl
import json
import os
import signal
import subprocess
from pathlib import Path
from typing import Any

import pytest

from blumkin.browser.discovery import BrowserKind, ResolvedBrowser
from blumkin.browser.launcher import (
    BrowserCloseError,
    BrowserLaunchError,
    _signal_process,
    build_launch_args,
    close_browser,
    launch,
    mark_clean_exit,
)
from blumkin.browser.profiles import (
    BrowserProfile,
    BrowserSession,
    NotBlumkinProfileError,
    create_profile,
    process_is_browser_for,
    read_session,
    write_session,
)

_BROWSER = ResolvedBrowser(
    kind=BrowserKind.CHROME, path=Path("/opt/chrome/chrome"), fallback_from=None
)


class _Killpg:
    """Records process-group signals; the fake processes use pytest's own pid."""

    def __init__(self) -> None:
        self.calls: list[tuple[int, int]] = []

    def __call__(self, pgid: int, sig: int) -> None:
        self.calls.append((pgid, sig))


@pytest.fixture(autouse=True)
def _never_signal_a_real_process_group(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fake processes carry pytest's pid, so an un-injected killpg would hit pytest."""

    def refuse(pgid: int, sig: int) -> None:
        raise AssertionError(f"os.killpg({pgid}, {sig}) must be injected in tests")

    monkeypatch.setattr("blumkin.browser.launcher.os.killpg", refuse)


class _Clock:
    """A fake monotonic clock whose `sleep` advances it (no real waiting)."""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class _Proc:
    def __init__(self, pid: int, exit_code: int | None = None, wait_timeouts: int = 0) -> None:
        self.pid = pid
        self._exit_code = exit_code
        self._wait_timeouts = wait_timeouts
        self.terminated = False
        self.waited = False

    def wait(self, timeout: float | None = None) -> int:
        self.waited = True
        if self._wait_timeouts:
            self._wait_timeouts -= 1
            raise subprocess.TimeoutExpired("browser", timeout or 0.0)
        return 0

    def poll(self) -> int | None:
        return self._exit_code

    def terminate(self) -> None:
        self.terminated = True


class _Popen:
    """Records the launch and, like Chrome, writes DevToolsActivePort into the profile."""

    def __init__(
        self,
        *,
        port_text: str | None = "40123\n/devtools/browser/abc\n",
        exit_code: int | None = None,
        wait_timeouts: int = 0,
    ) -> None:
        self.calls: list[tuple[list[str], dict[str, Any]]] = []
        self.proc = _Proc(os.getpid(), exit_code, wait_timeouts)
        self._port_text = port_text

    def __call__(self, args: list[str], **kwargs: Any) -> _Proc:
        self.calls.append((args, kwargs))
        if self._port_text is not None:
            data_dir = next(a for a in args if a.startswith("--user-data-dir="))
            Path(data_dir.split("=", 1)[1], "DevToolsActivePort").write_text(
                self._port_text, encoding="utf-8"
            )
        return self.proc


def test_launch_args_bind_loopback_on_an_os_allocated_port_with_the_task_profile() -> None:
    args = build_launch_args(Path("/opt/chrome/chrome"), Path("/data/p"))
    assert args[0] == "/opt/chrome/chrome"
    assert "--user-data-dir=/data/p" in args
    assert "--remote-debugging-port=0" in args
    assert "--remote-debugging-address=127.0.0.1" in args
    assert not any("0.0.0.0" in a for a in args)


def test_the_crash_restore_bubble_is_hidden_and_cannot_be_switched_back_on() -> None:
    args = build_launch_args(Path("/opt/chrome/chrome"), Path("/data/p"))
    assert "--hide-crash-restore-bubble" in args
    args = build_launch_args(
        Path("/opt/chrome/chrome"), Path("/data/p"), ["--restore-last-session"]
    )
    assert args.index("--restore-last-session") < args.index("--hide-crash-restore-bubble")


def _preferences(profile_dir: Path, content: Any, mode: int = 0o600) -> Path:
    path = profile_dir / "Default" / "Preferences"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")
    path.chmod(mode)
    return path


def test_a_crashed_exit_is_recorded_as_clean_and_nothing_else_changes(tmp_path: Path) -> None:
    prefs = {
        "profile": {"exit_type": "Crashed", "name": "blumkin", "avatar_index": 26},
        "session": {"restore_on_startup": 1},
    }
    path = _preferences(tmp_path, prefs, mode=0o640)

    assert mark_clean_exit(tmp_path) is True

    after = json.loads(path.read_text(encoding="utf-8"))
    assert after["profile"] == {
        "exit_type": "Normal",
        "exited_cleanly": True,
        "name": "blumkin",
        "avatar_index": 26,
    }
    assert after["session"] == {"restore_on_startup": 1}
    assert path.stat().st_mode & 0o777 == 0o640
    assert [p.name for p in path.parent.iterdir()] == ["Preferences"]


def test_an_exit_already_recorded_as_clean_is_left_alone(tmp_path: Path) -> None:
    path = _preferences(tmp_path, {"profile": {"exit_type": "Normal", "exited_cleanly": True}})
    before = path.stat().st_mtime_ns
    assert mark_clean_exit(tmp_path) is False
    assert path.stat().st_mtime_ns == before


@pytest.mark.parametrize(
    "content", ["not json {", "[1, 2]", '{"profile": "x"}', '{"other": {}}', ""]
)
def test_preferences_that_are_not_the_expected_shape_are_never_rewritten(
    tmp_path: Path, content: str
) -> None:
    path = _preferences(tmp_path, content)
    assert mark_clean_exit(tmp_path) is False
    assert path.read_text(encoding="utf-8") == content


def test_a_profile_without_preferences_is_fine(tmp_path: Path) -> None:
    assert mark_clean_exit(tmp_path) is False
    assert not (tmp_path / "Default").exists()


def test_launch_marks_the_exit_clean_before_the_browser_starts(tmp_path: Path) -> None:
    profile = create_profile(tmp_path, "expense-report")
    path = _preferences(profile.path, {"profile": {"exit_type": "Crashed"}})
    seen: list[str] = []

    class _Checking(_Popen):
        def __call__(self, args: list[str], **kwargs: Any) -> _Proc:
            seen.append(json.loads(path.read_text(encoding="utf-8"))["profile"]["exit_type"])
            return super().__call__(args, **kwargs)

    clock = _Clock()
    launch(profile, _BROWSER, popen=_Checking(), now=clock.monotonic, sleep=clock.sleep)

    assert seen == ["Normal"]


def test_launch_does_not_touch_the_preferences_of_a_browser_already_running(tmp_path: Path) -> None:
    profile = create_profile(tmp_path, "expense-report")
    path = _preferences(profile.path, {"profile": {"exit_type": "Crashed"}})
    write_session(
        profile.path,
        BrowserSession(
            browser="chrome", pid=os.getpid(), port=41000, started_at="2026-01-01T00:00:00Z"
        ),
    )
    result = launch(profile, _BROWSER, popen=_Popen(), pid_alive=lambda pid: True)
    assert result.already_running is True
    assert json.loads(path.read_text(encoding="utf-8"))["profile"]["exit_type"] == "Crashed"


def test_launch_starts_the_browser_detached_and_records_the_endpoint(tmp_path: Path) -> None:
    profile = create_profile(tmp_path, "expense-report")
    popen = _Popen()
    clock = _Clock()

    result = launch(profile, _BROWSER, popen=popen, now=clock.monotonic, sleep=clock.sleep)

    assert result.already_running is False
    assert result.session.port == 40123
    assert result.session.endpoint == "http://127.0.0.1:40123"
    assert result.session.browser == "chrome"
    args, kwargs = popen.calls[0]
    assert f"--user-data-dir={profile.path}" in args
    assert kwargs["start_new_session"] is True
    assert kwargs["stdin"] == subprocess.DEVNULL
    assert kwargs["stdout"] == subprocess.DEVNULL
    assert kwargs["stderr"] == subprocess.DEVNULL
    assert read_session(profile.path, pid_alive=lambda pid: True) == result.session
    assert popen.proc.terminated is False


def test_launch_records_the_extra_switches_the_browser_started_with(tmp_path: Path) -> None:
    profile = create_profile(tmp_path, "expense-report")
    popen = _Popen()
    clock = _Clock()
    switch = "--host-resolver-rules=MAP example.com 1.1.1.1"

    result = launch(
        profile,
        _BROWSER,
        extra_args=(switch,),
        popen=popen,
        now=clock.monotonic,
        sleep=clock.sleep,
    )

    args, _kwargs = popen.calls[0]
    assert switch in args and args.index(switch) < args.index(f"--user-data-dir={profile.path}")
    assert result.session.args == (switch,)
    recorded = read_session(profile.path, pid_alive=lambda pid: True)
    assert recorded is not None and recorded.args == (switch,)


def test_launch_is_idempotent_when_the_browser_is_already_running(tmp_path: Path) -> None:
    profile = create_profile(tmp_path, "expense-report")
    existing = BrowserSession(
        browser="chrome", pid=os.getpid(), port=41000, started_at="2026-01-01T00:00:00Z"
    )
    write_session(profile.path, existing)
    popen = _Popen()

    result = launch(profile, _BROWSER, popen=popen, pid_alive=lambda pid: True)

    assert result.already_running is True
    assert result.session == existing
    assert popen.calls == []


def test_launch_replaces_a_stale_session_and_a_stale_port_file(tmp_path: Path) -> None:
    profile = create_profile(tmp_path, "expense-report")
    write_session(
        profile.path,
        BrowserSession(browser="chrome", pid=2**22 + 999, port=1, started_at="x"),
    )
    (profile.path / "DevToolsActivePort").write_text("1\n/old\n", encoding="utf-8")
    popen = _Popen(port_text="40555\n/devtools/browser/new\n")
    clock = _Clock()

    result = launch(
        profile,
        _BROWSER,
        popen=popen,
        now=clock.monotonic,
        sleep=clock.sleep,
        pid_alive=lambda pid: False,
    )

    assert result.already_running is False
    assert result.session.port == 40555


def test_launch_times_out_and_stops_the_browser_it_started(tmp_path: Path) -> None:
    profile = create_profile(tmp_path, "expense-report")
    popen = _Popen(port_text=None)
    clock = _Clock()
    killpg = _Killpg()

    with pytest.raises(BrowserLaunchError) as excinfo:
        launch(
            profile,
            _BROWSER,
            kill_group=killpg,
            popen=popen,
            now=clock.monotonic,
            sleep=clock.sleep,
            timeout_s=2.0,
        )

    assert "2.0" in str(excinfo.value)
    assert popen.proc.terminated is True
    assert popen.proc.waited is True
    assert killpg.calls == [(popen.proc.pid, signal.SIGTERM)]
    assert read_session(profile.path) is None


def test_launch_reports_a_browser_that_exits_before_opening_a_port(tmp_path: Path) -> None:
    profile = create_profile(tmp_path, "expense-report")
    popen = _Popen(port_text=None, exit_code=3)
    clock = _Clock()

    with pytest.raises(BrowserLaunchError) as excinfo:
        launch(profile, _BROWSER, popen=popen, now=clock.monotonic, sleep=clock.sleep)

    assert "exit code 3" in str(excinfo.value)
    assert clock.sleeps == []


@pytest.mark.parametrize("port_text", ["not-a-port\n/x\n", "0\n/x\n", "70000\n/x\n", ""])
def test_launch_rejects_a_malformed_port_file(tmp_path: Path, port_text: str) -> None:
    profile = create_profile(tmp_path, "expense-report")
    popen = _Popen(port_text=port_text)
    clock = _Clock()
    killpg = _Killpg()

    with pytest.raises(BrowserLaunchError):
        launch(
            profile,
            _BROWSER,
            kill_group=killpg,
            popen=popen,
            now=clock.monotonic,
            sleep=clock.sleep,
            timeout_s=1.0,
        )

    assert popen.proc.terminated is True
    assert killpg.calls == [(popen.proc.pid, signal.SIGTERM)]
    assert read_session(profile.path, pid_alive=lambda pid: True) is None


def test_launch_refuses_a_profile_blumkin_did_not_create(tmp_path: Path) -> None:
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    popen = _Popen()

    with pytest.raises(NotBlumkinProfileError):
        launch(BrowserProfile(task="foreign", path=foreign), _BROWSER, popen=popen)

    assert popen.calls == []


def test_a_second_launch_for_the_same_task_fails_fast_instead_of_racing(tmp_path: Path) -> None:
    profile = create_profile(tmp_path, "expense-report")
    popen = _Popen()
    fd = os.open(profile.path / ".blumkin-launch.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        with pytest.raises(BrowserLaunchError) as excinfo:
            launch(profile, _BROWSER, popen=popen)
    finally:
        os.close(fd)
    assert "another launch" in str(excinfo.value)
    assert "expense-report" in str(excinfo.value)
    assert popen.calls == []
    assert not (profile.path / "DevToolsActivePort").exists()


def test_the_launch_lock_is_released_after_a_launch(tmp_path: Path) -> None:
    profile = create_profile(tmp_path, "expense-report")
    clock = _Clock()
    launch(profile, _BROWSER, popen=_Popen(), now=clock.monotonic, sleep=clock.sleep)
    fd = os.open(profile.path / ".blumkin-launch.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(fd)


def test_extra_arguments_cannot_override_the_profile_or_the_devtools_switches() -> None:
    args = build_launch_args(
        Path("/opt/chrome/chrome"),
        Path("/data/p"),
        (
            "--user-data-dir=/etc",
            "--remote-debugging-port=9222",
            "--remote-debugging-address=0.0.0.0",
            "--headless=new",
        ),
    )

    def last(prefix: str) -> str:
        return [a for a in args if a.startswith(prefix)][-1]

    assert last("--user-data-dir=") == "--user-data-dir=/data/p"
    assert last("--remote-debugging-port=") == "--remote-debugging-port=0"
    assert last("--remote-debugging-address=") == "--remote-debugging-address=127.0.0.1"
    assert "--headless=new" in args
    assert args[0] == "/opt/chrome/chrome"


def test_a_start_url_in_the_extra_arguments_does_not_hide_the_browser_from_the_pid_check() -> None:
    args = build_launch_args(
        Path("/opt/chrome/chrome"), Path("/data/p"), ("https://example.com/start",)
    )
    ps = subprocess.CompletedProcess([], 0, stdout=" ".join(args) + "\n", stderr="")
    assert process_is_browser_for(os.getpid(), Path("/data/p"), run=lambda *a, **k: ps)


def test_a_running_browser_with_no_session_record_is_not_launched_twice(tmp_path: Path) -> None:
    profile = create_profile(tmp_path, "expense-report")
    (profile.path / "SingletonLock").symlink_to("host-4242")
    (profile.path / "DevToolsActivePort").write_text("40123\n/x\n", encoding="utf-8")
    popen = _Popen()
    with pytest.raises(BrowserLaunchError) as excinfo:
        launch(profile, _BROWSER, popen=popen, is_browser=lambda pid, directory: pid == 4242)
    assert "running browser" in str(excinfo.value)
    assert popen.calls == []
    assert (profile.path / "DevToolsActivePort").exists()


def test_a_stale_singleton_lock_does_not_block_a_launch(tmp_path: Path) -> None:
    profile = create_profile(tmp_path, "expense-report")
    (profile.path / "SingletonLock").symlink_to("host-4242")
    clock = _Clock()
    result = launch(
        profile,
        _BROWSER,
        is_browser=lambda pid, directory: False,
        popen=_Popen(),
        now=clock.monotonic,
        sleep=clock.sleep,
    )
    assert result.already_running is False


def test_a_hung_browser_is_killed_after_the_graceful_stop_times_out(tmp_path: Path) -> None:
    profile = create_profile(tmp_path, "expense-report")
    popen = _Popen(port_text=None, wait_timeouts=1)
    clock = _Clock()
    killpg = _Killpg()
    with pytest.raises(BrowserLaunchError):
        launch(
            profile,
            _BROWSER,
            kill_group=killpg,
            popen=popen,
            now=clock.monotonic,
            sleep=clock.sleep,
            timeout_s=1.0,
        )
    pid = popen.proc.pid
    assert killpg.calls == [(pid, signal.SIGTERM), (pid, signal.SIGKILL)]


def test_a_browser_that_already_exited_is_not_signalled(tmp_path: Path) -> None:
    profile = create_profile(tmp_path, "expense-report")
    popen = _Popen(port_text=None, exit_code=3)
    clock = _Clock()
    killpg = _Killpg()
    with pytest.raises(BrowserLaunchError):
        launch(
            profile,
            _BROWSER,
            kill_group=killpg,
            popen=popen,
            now=clock.monotonic,
            sleep=clock.sleep,
        )
    assert killpg.calls == []


def test_a_failure_to_record_the_session_stops_the_browser(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile = create_profile(tmp_path, "expense-report")
    popen = _Popen()
    clock = _Clock()
    killpg = _Killpg()

    def broken(profile_dir: Path, session: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("blumkin.browser.launcher.write_session", broken)
    with pytest.raises(OSError, match="disk full"):
        launch(
            profile,
            _BROWSER,
            kill_group=killpg,
            popen=popen,
            now=clock.monotonic,
            sleep=clock.sleep,
        )
    assert killpg.calls == [(popen.proc.pid, signal.SIGTERM)]


def test_an_interrupt_while_waiting_stops_the_browser_and_propagates(tmp_path: Path) -> None:
    profile = create_profile(tmp_path, "expense-report")
    popen = _Popen(port_text=None)
    killpg = _Killpg()

    def interrupted(seconds: float) -> None:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        launch(
            profile,
            _BROWSER,
            kill_group=killpg,
            popen=popen,
            now=_Clock().monotonic,
            sleep=interrupted,
        )
    assert killpg.calls == [(popen.proc.pid, signal.SIGTERM)]


def test_a_port_file_still_being_written_is_read_again_not_fatal(tmp_path: Path) -> None:
    profile = create_profile(tmp_path, "expense-report")
    popen = _Popen(port_text="40")
    clock = _Clock()
    killpg = _Killpg()
    real_sleep = clock.sleep

    def finish_writing(seconds: float) -> None:
        (profile.path / "DevToolsActivePort").write_text("40123\n/x\n", encoding="utf-8")
        real_sleep(seconds)

    result = launch(
        profile,
        _BROWSER,
        kill_group=killpg,
        popen=popen,
        now=clock.monotonic,
        sleep=finish_writing,
    )
    assert result.session.port == 40123
    assert killpg.calls == []


@pytest.mark.parametrize(
    "extra", [("--",), ("--headless=new", "--", "--user-data-dir=/etc"), ("",)]
)
def test_a_bare_double_dash_or_blank_extra_argument_is_refused(extra: tuple[str, ...]) -> None:
    with pytest.raises(ValueError) as excinfo:
        build_launch_args(Path("/opt/chrome/chrome"), Path("/data/p"), extra)
    assert "Expected" in str(excinfo.value)
    assert "--" in str(excinfo.value)


def test_launch_refuses_a_bare_double_dash_before_starting_anything(tmp_path: Path) -> None:
    profile = create_profile(tmp_path, "expense-report")
    popen = _Popen()
    with pytest.raises(ValueError):
        launch(profile, _BROWSER, extra_args=("--",), popen=popen)
    assert popen.calls == []
    assert not (profile.path / "DevToolsActivePort").exists()


def test_ordinary_switches_and_a_start_url_are_still_accepted() -> None:
    args = build_launch_args(
        Path("/opt/chrome/chrome"),
        Path("/data/p"),
        ("--headless=new", "--no-sandbox", "https://example.com/start"),
    )
    assert "--headless=new" in args
    assert "https://example.com/start" in args


# --------------------------------------------------------------------------- close (issue #574)


class _RunningBrowser:
    """A pretend browser: alive until it is told to stop, and it records every signal."""

    def __init__(self, pid: int = 4242, *, stops_on_term: bool = True) -> None:
        self.pid = pid
        self.alive = True
        self.stops_on_term = stops_on_term
        self.signals: list[tuple[int, int]] = []

    def is_browser(self, pid: int, directory: Path) -> bool:
        return self.alive and pid == self.pid

    def send(self, pid: int, sig: int) -> None:
        self.signals.append((pid, sig))
        if sig == signal.SIGKILL or (sig == signal.SIGTERM and self.stops_on_term):
            self.alive = False


def _running_profile(tmp_path: Path, browser: _RunningBrowser) -> BrowserProfile:
    profile = create_profile(tmp_path, "youtube-transcript")
    write_session(
        profile.path,
        BrowserSession(browser="chrome", pid=browser.pid, port=41000, started_at="x"),
    )
    (profile.path / "DevToolsActivePort").write_text("41000\n/x\n", encoding="utf-8")
    (profile.path / "Cookies").write_text("saved sign-in", encoding="utf-8")
    return profile


def _close(profile: BrowserProfile, browser: _RunningBrowser, **kwargs: Any) -> Any:
    clock = _Clock()
    return close_browser(
        profile,
        is_browser=browser.is_browser,
        send_signal=browser.send,
        now=clock.monotonic,
        sleep=clock.sleep,
        **kwargs,
    )


def test_close_stops_the_browser_gracefully_and_keeps_the_profile(tmp_path: Path) -> None:
    browser = _RunningBrowser()
    profile = _running_profile(tmp_path, browser)

    result = _close(profile, browser)

    assert result.was_running is True and result.forced is False
    assert browser.signals == [(4242, signal.SIGTERM)]
    assert read_session(profile.path, pid_alive=lambda pid: True) is None
    assert not (profile.path / "DevToolsActivePort").exists()
    # The saved sign-in survives: closing is not deleting.
    assert (profile.path / "Cookies").read_text(encoding="utf-8") == "saved sign-in"


def test_close_with_no_browser_running_signals_nothing(tmp_path: Path) -> None:
    browser = _RunningBrowser()
    browser.alive = False
    profile = _running_profile(tmp_path, browser)

    result = _close(profile, browser)

    assert result.was_running is False and result.forced is False
    assert browser.signals == []
    assert read_session(profile.path, pid_alive=lambda pid: True) is None


def test_close_never_signals_a_pid_that_is_not_the_browser_on_this_profile(
    tmp_path: Path,
) -> None:
    """A stale session whose pid was reused by an unrelated process must be left alone."""
    browser = _RunningBrowser()
    profile = _running_profile(tmp_path, browser)
    unrelated = _RunningBrowser(pid=9999)

    result = close_browser(
        profile,
        is_browser=lambda pid, directory: False,
        send_signal=unrelated.send,
    )

    assert result.was_running is False
    assert unrelated.signals == []


def test_close_finds_a_browser_that_has_no_session_record(tmp_path: Path) -> None:
    browser = _RunningBrowser()
    profile = create_profile(tmp_path, "youtube-transcript")
    (profile.path / "SingletonLock").symlink_to("host-4242")

    result = _close(profile, browser)

    assert result.was_running is True
    assert browser.signals == [(4242, signal.SIGTERM)]


def test_close_reports_a_browser_that_will_not_stop_and_does_not_kill_it(
    tmp_path: Path,
) -> None:
    browser = _RunningBrowser(stops_on_term=False)
    profile = _running_profile(tmp_path, browser)

    with pytest.raises(BrowserCloseError) as excinfo:
        _close(profile, browser, timeout_s=3.0)

    assert "--force" in str(excinfo.value)
    assert browser.signals == [(4242, signal.SIGTERM)]
    # Still recorded: it is still running, so it can be closed later.
    assert read_session(profile.path, pid_alive=lambda pid: True) is not None


def test_close_force_kills_a_browser_that_will_not_stop(tmp_path: Path) -> None:
    browser = _RunningBrowser(stops_on_term=False)
    profile = _running_profile(tmp_path, browser)

    result = _close(profile, browser, timeout_s=3.0, force=True)

    assert result.was_running is True and result.forced is True
    assert browser.signals == [(4242, signal.SIGTERM), (4242, signal.SIGKILL)]
    assert read_session(profile.path, pid_alive=lambda pid: True) is None


def test_close_waits_for_a_slow_browser_to_exit(tmp_path: Path) -> None:
    browser = _RunningBrowser(stops_on_term=False)
    profile = _running_profile(tmp_path, browser)
    clock = _Clock()

    def sleep(seconds: float) -> None:
        clock.sleep(seconds)
        if clock.now >= 2.0:
            browser.alive = False

    result = close_browser(
        profile,
        is_browser=browser.is_browser,
        send_signal=browser.send,
        now=clock.monotonic,
        sleep=sleep,
        timeout_s=10.0,
    )

    assert result.was_running is True and result.forced is False
    assert browser.signals == [(4242, signal.SIGTERM)]


def test_close_refuses_a_profile_blumkin_did_not_create(tmp_path: Path) -> None:
    foreign = BrowserProfile(task="x", path=tmp_path)
    with pytest.raises(NotBlumkinProfileError):
        close_browser(
            foreign, is_browser=lambda pid, directory: True, send_signal=lambda p, s: None
        )


def test_close_fails_fast_while_a_launch_holds_the_profile(tmp_path: Path) -> None:
    from blumkin.browser.profiles import ProfileBusyError, profile_lock

    browser = _RunningBrowser()
    profile = _running_profile(tmp_path, browser)
    with profile_lock(profile), pytest.raises(ProfileBusyError):
        _close(profile, browser)
    assert browser.signals == []


class _Ps:
    """A stand-in for `process_is_browser_for` that can lose `ps` part-way through."""

    def __init__(self, pid: int = 4242) -> None:
        self.pid = pid
        self.alive = True
        self.ps_works = True

    def __call__(self, pid: int, directory: Path, *, assume_on_unknown: bool = True) -> bool:
        if pid != self.pid or not self.alive:
            return False
        if not self.ps_works:
            return assume_on_unknown
        return True


def _with_ps(monkeypatch: pytest.MonkeyPatch, ps: _Ps) -> None:
    monkeypatch.setattr("blumkin.browser.launcher.process_is_browser_for", ps)
    monkeypatch.setattr("blumkin.browser.profiles.process_is_browser_for", ps)


def test_close_does_not_report_no_browser_when_ps_cannot_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A live browser must not read as 'not running' just because `ps` timed out."""
    ps = _Ps()
    ps.ps_works = False
    _with_ps(monkeypatch, ps)
    browser = _RunningBrowser()
    profile = _running_profile(tmp_path, browser)

    with pytest.raises(BrowserCloseError, match="could not confirm"):
        close_browser(profile, send_signal=browser.send)

    assert browser.signals == []
    # The live browser's record is not thrown away.
    assert read_session(profile.path, pid_alive=lambda pid: True) is not None


def test_close_keeps_waiting_when_ps_stops_answering_mid_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ps = _Ps()
    _with_ps(monkeypatch, ps)
    browser = _RunningBrowser(stops_on_term=False)
    profile = _running_profile(tmp_path, browser)
    clock = _Clock()

    def sleep(seconds: float) -> None:
        clock.sleep(seconds)
        ps.ps_works = False

    with pytest.raises(BrowserCloseError, match="still running"):
        close_browser(
            profile,
            send_signal=browser.send,
            now=clock.monotonic,
            sleep=sleep,
            timeout_s=2.0,
        )

    # It was not declared closed, and its record and port file were not removed.
    assert read_session(profile.path, pid_alive=lambda pid: True) is not None
    assert (profile.path / "DevToolsActivePort").exists()


def test_close_a_singleton_lock_pointing_at_another_program_signals_nothing(
    tmp_path: Path,
) -> None:
    profile = create_profile(tmp_path, "youtube-transcript")
    (profile.path / "SingletonLock").symlink_to("host-777")
    unrelated = _RunningBrowser(pid=777)

    result = close_browser(
        profile,
        is_browser=lambda pid, directory: False,
        send_signal=unrelated.send,
    )

    assert result.was_running is False
    assert unrelated.signals == []


def test_close_rechecks_just_before_a_kill_and_never_kills_a_process_that_already_left(
    tmp_path: Path,
) -> None:
    browser = _RunningBrowser(stops_on_term=False)
    profile = _running_profile(tmp_path, browser)
    clock = _Clock()
    seen = {"checks": 0}

    def is_browser(pid: int, directory: Path) -> bool:
        seen["checks"] += 1
        # Alive for the identification and the wait, gone by the re-check before the kill.
        return seen["checks"] < 5 and browser.is_browser(pid, directory)

    result = close_browser(
        profile,
        force=True,
        is_browser=is_browser,
        send_signal=browser.send,
        now=clock.monotonic,
        sleep=clock.sleep,
        timeout_s=0.4,
    )

    assert (4242, signal.SIGKILL) not in browser.signals
    assert result.was_running is True


def test_close_clears_chromes_stale_singleton_files_after_a_forced_kill(tmp_path: Path) -> None:
    browser = _RunningBrowser(stops_on_term=False)
    profile = _running_profile(tmp_path, browser)
    (profile.path / "SingletonLock").symlink_to("host-4242")
    (profile.path / "SingletonSocket").symlink_to("/tmp/x/SingletonSocket")
    (profile.path / "SingletonCookie").symlink_to("12345")

    _close(profile, browser, timeout_s=1.0, force=True)

    for name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
        assert not (profile.path / name).is_symlink(), name
    assert (profile.path / "Cookies").exists()


def test_close_leaves_the_singleton_files_to_chrome_after_a_graceful_stop(
    tmp_path: Path,
) -> None:
    browser = _RunningBrowser()
    profile = _running_profile(tmp_path, browser)
    (profile.path / "SingletonCookie").symlink_to("12345")

    _close(profile, browser)

    assert (profile.path / "SingletonCookie").is_symlink()


def test_a_permission_error_while_signalling_is_a_clear_close_error(tmp_path: Path) -> None:
    browser = _RunningBrowser()
    profile = _running_profile(tmp_path, browser)

    def deny(pid: int, sig: int) -> None:
        raise PermissionError("not permitted")

    with pytest.raises(BrowserCloseError, match="not permitted"):
        close_browser(profile, is_browser=browser.is_browser, send_signal=deny)


@pytest.mark.parametrize("which", ["pid", "parent", "group", "session"])
def test_the_default_signaller_refuses_to_signal_the_callers_own_process_tree(
    monkeypatch: pytest.MonkeyPatch, which: str
) -> None:
    def never(*args: Any) -> None:
        raise AssertionError("must not signal")

    monkeypatch.setattr("blumkin.browser.launcher.os.kill", never)
    monkeypatch.setattr("blumkin.browser.launcher.os.killpg", never)
    target = {
        "pid": os.getpid(),
        "parent": os.getppid(),
        "group": os.getpgrp(),
        "session": os.getsid(0),
    }[which]
    with pytest.raises(BrowserCloseError, match="refusing"):
        _signal_process(target, signal.SIGTERM)


def test_the_default_signaller_kills_the_group_only_when_the_pid_leads_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, int, int]] = []
    monkeypatch.setattr("blumkin.browser.launcher.os.kill", lambda p, s: calls.append(("k", p, s)))
    monkeypatch.setattr(
        "blumkin.browser.launcher.os.killpg", lambda p, s: calls.append(("g", p, s))
    )
    monkeypatch.setattr("blumkin.browser.launcher.os.getpgrp", lambda: 1)
    monkeypatch.setattr("blumkin.browser.launcher.os.getsid", lambda _x: 1)
    monkeypatch.setattr("blumkin.browser.launcher.os.getppid", lambda: 1)
    monkeypatch.setattr("blumkin.browser.launcher.os.getpgid", lambda p: p)  # leads its group
    _signal_process(5000, signal.SIGKILL)
    monkeypatch.setattr("blumkin.browser.launcher.os.getpgid", lambda p: 1234)  # does not
    _signal_process(5000, signal.SIGKILL)
    _signal_process(5000, signal.SIGTERM)
    assert calls == [
        ("g", 5000, signal.SIGKILL),
        ("k", 5000, signal.SIGKILL),
        ("k", 5000, signal.SIGTERM),
    ]
