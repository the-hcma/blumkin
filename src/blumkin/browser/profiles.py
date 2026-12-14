"""Per-task browser profiles and the session records kept inside them (issue #465).

Each task gets its own browser profile directory under `<config dir>/browser-profiles/`,
created `0700` with a marker file so blumkin only ever attaches to, lists or deletes
profiles it created. A running browser is recorded in a `0600` session file next to the
profile data; cookies from the user's manual sign-in live only in that directory.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path


@dataclass(frozen=True, slots=True)
class BrowserProfile:
    task: str
    path: Path
    #: A private folder left behind when its task moved to a shared profile (`profile share`):
    #: unused, but it still holds that task's old cookies until it is deleted.
    unused: bool = False
    #: The `[browser.profiles.NAME]` identity profile whose folder this is (the task uses a
    #: shared folder, or this entry is that folder itself); None for a private per-task folder.
    shared: str | None = None


class BrowserProfileError(ValueError):
    """A profile name or directory is not usable."""


@dataclass(frozen=True, slots=True)
class BrowserSession:
    browser: str
    pid: int
    port: int
    started_at: str
    #: The task's `browser_args` the browser was started with (#987); empty for a session an
    #: older blumkin recorded, or a browser started with none.
    args: tuple[str, ...] = ()

    @property
    def endpoint(self) -> str:
        return f"http://{DEBUG_HOST}:{self.port}"


DEBUG_HOST = "127.0.0.1"


ATTACH_FILENAME = ".blumkin-attached.json"


ATTACH_LOCK_FILENAME = ".blumkin-attach.lock"


LOCK_FILENAME = ".blumkin-launch.lock"


MARKER_FILENAME = ".blumkin-profile.json"


class NotBlumkinProfileError(BrowserProfileError):
    """The directory is not a profile blumkin created."""


PROFILES_DIRNAME = "browser-profiles"


class ProfileBusyError(BrowserProfileError):
    """Another launch or delete is already working on the profile."""


class ProfileInUseError(BrowserProfileError):
    """The profile is busy: its browser is running, or a launch for it is in progress."""


class ProfileBrowserRunningError(ProfileInUseError):
    """The profile's browser is still running (and can be closed)."""


SESSION_FILENAME = ".blumkin-session.json"


@contextlib.contextmanager
def attach_lock(profile_dir: Path) -> Iterator[None]:
    """Hold the attach lifecycle lock (blocks): attaching, detaching and the last close use it.

    A launch that attaches and a close that decides the browser is no longer wanted cannot
    interleave, so a task is never attached to a browser that is being shut down.
    """
    fd = os.open(profile_dir / ATTACH_LOCK_FILENAME, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def attached_tasks(profile_dir: Path, session: BrowserSession) -> list[str]:
    """The tasks attached to the running browser `session` of a shared profile, sorted.

    The list belongs to one browser process: one recorded for another process (the browser
    was restarted since) counts as empty.
    """
    try:
        raw = json.loads((profile_dir / ATTACH_FILENAME).read_text(encoding="utf-8"))
        names = raw["tasks"]
        if int(raw["pid"]) != session.pid or not isinstance(names, list):
            return []
        return sorted(
            {name for name in names if isinstance(name, str) and is_valid_task_name(name)}
        )
    except OSError, ValueError, KeyError, TypeError:
        return []


def create_profile(config_dir: Path, task: str, *, shared: bool = False) -> BrowserProfile:
    """Create the profile for `task`, or return the existing one blumkin made.

    A task that uses a `[browser.profiles.NAME]` gets that shared folder, and `shared=True`
    makes `task` itself the name of a shared folder. A shared folder is refused inside a git
    working tree: it holds session cookies.

    The directory is built under a staging name (marker included) and renamed into
    place, so a crash or a concurrent create never leaves an unmarked profile behind.
    """
    validate_task_name(task)
    from blumkin.config import shared_profile_name

    name = task if shared else (shared_profile_name(config_dir, task) or task)
    if not shared and name == task and _declared_shared(config_dir, task):
        raise BrowserProfileError(
            f"Expected {task!r} to be a task name, got the name of the shared profile "
            f"[browser.profiles.{task}]; create its folder with `blumkin browser profile create "
            f"{task} --shared`"
        )
    is_shared = shared or name != task
    root = ensure_private_dir(config_dir / PROFILES_DIRNAME)
    path = root / name
    if path.is_symlink():
        raise BrowserProfileError(f"Expected a real directory at {path}, got a symlink")
    if is_shared and (_inside_git_repository(root) or _inside_git_repository(path)):
        raise BrowserProfileError(
            f"Expected the shared browser profile {name!r} outside a git working tree, got "
            f"{root}: it holds session cookies; point BLUMKIN_CONFIG_DIR somewhere else"
        )
    if shared:
        _require_declared(config_dir, name)
    if path.exists():
        found = require_blumkin_profile(path)
        marked = _shared_marker(path, name) is not None
        if is_shared and not marked:
            raise BrowserProfileError(
                f"Expected the folder of the shared browser profile {name!r} to be marked "
                f"shared, got a private folder at {path}; it may hold another account's "
                "sign-in, so move or delete it"
            )
        if not is_shared and marked:
            raise BrowserProfileError(
                f"Expected a private profile for task {task!r}, got a shared browser profile of "
                "that name; use `--shared` for it, or pick another task name"
            )
        return BrowserProfile(task=task, path=found.path, shared=name if is_shared else None)
    _remove_stale_staging(root, name)
    staging = Path(tempfile.mkdtemp(prefix=f".{name}.creating-", dir=root))
    try:
        staging.chmod(0o700)
        marker: dict[str, str | bool] = {"created_at": _utc_now(), "task": name}
        if is_shared:
            marker["shared"] = True
        write_private(staging / MARKER_FILENAME, json.dumps(marker, sort_keys=True))
        os.rename(staging, path)
    except OSError:
        shutil.rmtree(staging, ignore_errors=True)
        if path.exists():
            found = require_blumkin_profile(path)
            return BrowserProfile(task=task, path=found.path, shared=name if is_shared else None)
        raise
    return BrowserProfile(task=task, path=path, shared=name if is_shared else None)


def delete_profile(
    config_dir: Path,
    task: str,
    *,
    is_browser: Callable[[int, Path], bool] | None = None,
    pid_alive: Callable[[int], bool] | None = None,
) -> None:
    """Delete the profile for `task` (cookies included); refuse while its browser runs."""
    validate_task_name(task)
    leftover = private_leftover(config_dir, task)
    profile = leftover or load_profile(config_dir, task, folder=True)
    if profile is None:
        raise BrowserProfileError(
            f"Expected an existing browser profile for task {task!r}, got none"
        )
    if profile.shared is not None and profile.shared != task:
        # The task now uses a shared folder: what `delete` removes is the private folder it had
        # before `profile share` (cookies included), never the shared one.
        raise BrowserProfileError(
            f"Expected a private profile to delete, got task {task!r}, which uses the shared "
            f"profile {profile.shared!r} and has no private folder of its own; the shared "
            f"folder can be deleted (`blumkin browser profile delete {profile.shared} "
            "--yes`) once no task uses it"
        )
    try:
        with profile_lock(profile):
            if (
                read_session(profile.path, pid_alive=pid_alive) is not None
                or running_browser_pid(profile.path, is_browser=is_browser) is not None
            ):
                raise ProfileBrowserRunningError(
                    f"Expected the browser for task {task!r} to be closed before deleting its "
                    "profile, got a running browser"
                )
            shutil.rmtree(profile.path)
    except ProfileBusyError as exc:
        raise ProfileInUseError(
            f"Expected no launch of task {task!r} in progress before deleting its profile, "
            "got one still running"
        ) from exc


def detach_task(profile_dir: Path, session: BrowserSession, task: str) -> list[str]:
    """Remove `task` from the attach list of the running browser; return the tasks left.

    The caller holds `attach_lock`.
    """
    left = [name for name in attached_tasks(profile_dir, session) if name != task]
    _write_attached(profile_dir, session, left)
    return left


def ensure_private_dir(path: Path) -> Path:
    if path.is_symlink():
        raise BrowserProfileError(f"Expected a real directory at {path}, got a symlink")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if stat.S_IMODE(path.stat().st_mode) != 0o700:
        path.chmod(0o700)
    return path


def is_valid_task_name(task: str) -> bool:
    """True when `task` is a name `create_profile` accepts."""
    return _TASK_NAME.fullmatch(task) is not None


def list_profiles(config_dir: Path) -> list[BrowserProfile]:
    """Return the profiles blumkin created, sorted by task name."""
    root = config_dir / PROFILES_DIRNAME
    if not root.is_dir():
        return []
    from blumkin.config import shared_profile_name

    found: list[BrowserProfile] = []
    for child in sorted(root.iterdir()):
        if child.name.startswith("."):
            continue
        if child.is_dir() and not child.is_symlink() and _has_marker(child):
            own = _shared_marker(child, child.name)
            moved = own is None and shared_profile_name(config_dir, child.name) is not None
            found.append(BrowserProfile(task=child.name, path=child, shared=own, unused=moved))
    return found


def load_profile(config_dir: Path, task: str, *, folder: bool = False) -> BrowserProfile | None:
    """Return the profile for `task`, or None when there is none.

    The name of a shared profile is not a task, so it gives None (a browser command must never
    drive the shared folder with no task's limits); `folder=True` asks for that folder itself,
    which only creating and deleting it do.

    A task that uses a `[browser.profiles.NAME]` gets the folder of that shared profile, which
    must be marked as a shared folder and lie outside a git working tree. A config that does not
    load raises `ProviderConfigError` rather than quietly giving the task a private folder.
    """
    from blumkin.config import shared_profile_name

    try:
        validate_task_name(task)
    except BrowserProfileError:
        return None
    shared = shared_profile_name(config_dir, task)
    root = config_dir / PROFILES_DIRNAME
    path = root / (shared or task)
    if not (path.is_dir() and not path.is_symlink() and _has_marker(path)):
        return None
    if shared is not None:
        if _shared_marker(path, shared) is None:
            raise BrowserProfileError(
                f"Expected the folder of the shared browser profile {shared!r} to be marked "
                f"shared, got a private folder at {path}; it may hold another account's "
                "sign-in, so move or delete it"
            )
        if _inside_git_repository(path):
            raise BrowserProfileError(
                f"Expected the shared browser profile {shared!r} outside a git working tree, "
                f"got {root}: it holds session cookies"
            )
        return BrowserProfile(task=task, path=path, shared=shared)
    own = _shared_marker(path, task)
    if not folder and (own is not None or _declared_shared(config_dir, task)):
        return None
    return BrowserProfile(task=task, path=path, shared=own)


def private_leftover(config_dir: Path, task: str) -> BrowserProfile | None:
    """The private folder a task left behind once it moved to a shared profile, if any.

    Found without the shared folder: an unused folder's cleanup must not need it to exist.
    """
    from blumkin.config import shared_profile_name

    shared = shared_profile_name(config_dir, task)
    if shared is None or shared == task:
        return None
    path = config_dir / PROFILES_DIRNAME / task
    if (
        path.is_dir()
        and not path.is_symlink()
        and _has_marker(path)
        and _shared_marker(path, task) is None
    ):
        return BrowserProfile(task=task, path=path)
    return None


def process_is_browser_for(
    pid: int,
    profile_dir: Path,
    *,
    assume_on_unknown: bool = True,
    run: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> bool:
    """True when `pid` is a live process started on `profile_dir`.

    A session file outlives its browser (a crash, a reboot), and the recorded pid may
    since belong to an unrelated process; so liveness alone is not enough. The process
    command line must name the profile directory. When `ps` cannot answer (missing or
    timing out), `assume_on_unknown` decides: True (the default, right for deleting a
    profile) assumes a live pid is the browser; False (right for deciding to reuse a
    session) assumes it is not.
    """
    if not _pid_alive(pid):
        return False
    try:
        completed = (run or subprocess.run)(
            ["ps", "-ww", "-p", str(pid), "-o", "command="],
            capture_output=True,
            check=False,
            text=True,
            timeout=_PS_TIMEOUT_S,
        )
    except OSError, subprocess.TimeoutExpired:
        return assume_on_unknown
    command = completed.stdout.strip()
    if completed.returncode != 0 or not command:
        return False
    return re.search(_user_data_dir_pattern(profile_dir), command) is not None


@contextlib.contextmanager
def profile_lock(profile: BrowserProfile) -> Iterator[None]:
    """Hold the profile's launch lock; a second holder fails fast instead of racing."""
    fd = os.open(profile.path / LOCK_FILENAME, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ProfileBusyError(
                f"Expected no other launch or delete for task {profile.task!r} in progress, "
                "got another still running"
            ) from exc
        yield
    finally:
        os.close(fd)


def read_session(
    profile_dir: Path,
    *,
    pid_alive: Callable[[int], bool] | None = None,
    strict: bool = False,
) -> BrowserSession | None:
    """Return the recorded session when its browser process is still alive.

    `strict` is for deciding to reuse the session: a process that cannot be confirmed as the
    browser (no working `ps`) does not count. The default is for deciding to refuse a delete.
    """
    try:
        raw = json.loads((profile_dir / SESSION_FILENAME).read_text(encoding="utf-8"))
        session = BrowserSession(
            browser=str(raw["browser"]),
            pid=int(raw["pid"]),
            port=int(raw["port"]),
            started_at=str(raw["started_at"]),
            args=_recorded_args(raw.get("args")),
        )
    except OSError, ValueError, KeyError, TypeError, OverflowError:
        return None
    if not 1 < session.pid <= _MAX_PID or not 1 <= session.port <= 65535:
        return None
    alive = pid_alive or (
        lambda pid: process_is_browser_for(pid, profile_dir, assume_on_unknown=not strict)
    )
    return session if alive(session.pid) else None


def record_attached(profile_dir: Path, session: BrowserSession, task: str) -> list[str]:
    """Add `task` to the attach list of the running browser of a shared profile; return it.

    The caller holds `attach_lock`. The session is checked to still be the running one: a
    browser that was closed or restarted in the meantime is refused, never written over.
    """
    current = read_session(profile_dir, strict=True)
    if current is None or current.pid != session.pid:
        raise ProfileBusyError(
            f"Expected the shared browser to stay up while task {task!r} attached, got it "
            "closed or restarted; launch it again"
        )
    tasks = sorted({*attached_tasks(profile_dir, session), task})
    _write_attached(profile_dir, session, tasks)
    return tasks


def remove_session(profile_dir: Path) -> None:
    """Forget the recorded session (the browser keeps running if it still is)."""
    with contextlib.suppress(FileNotFoundError):
        (profile_dir / SESSION_FILENAME).unlink()
    with contextlib.suppress(FileNotFoundError):
        (profile_dir / ATTACH_FILENAME).unlink()


def require_blumkin_profile(path: Path) -> BrowserProfile:
    """Return the profile at `path`, refusing any directory blumkin did not create."""
    if path.is_symlink() or not _has_marker(path):
        raise NotBlumkinProfileError(
            f"Expected a browser profile created by blumkin at {path}, got a directory without "
            "its marker"
        )
    return BrowserProfile(task=path.name, path=path)


def running_browser_pid(
    profile_dir: Path,
    *,
    is_browser: Callable[[int, Path], bool] | None = None,
    strict: bool = False,
) -> int | None:
    """The pid of a browser running on `profile_dir` even with no session record.

    Chrome keeps `SingletonLock`, a symlink to `<host>-<pid>`, in its user data directory
    while it runs. The pid counts only if that process is really a browser on this profile.
    """
    try:
        target = os.readlink(profile_dir / "SingletonLock")
    except OSError:
        return None
    _, _, tail = target.rpartition("-")
    try:
        pid = int(tail)
    except ValueError:
        return None
    check = is_browser or (
        lambda pid, directory: process_is_browser_for(pid, directory, assume_on_unknown=not strict)
    )
    return pid if pid > 1 and check(pid, profile_dir) else None


def validate_task_name(task: str) -> None:
    """Raise `BrowserProfileError` unless `task` is a valid task name."""
    if not _TASK_NAME.fullmatch(task):
        raise BrowserProfileError(
            "Expected a task name of 1-64 lowercase letters, digits, '-' or '_' starting with a "
            f"letter or digit, got {task!r}"
        )


def write_private(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    with contextlib.suppress(FileNotFoundError):
        tmp.unlink()
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def write_session(profile_dir: Path, session: BrowserSession) -> None:
    """Record the running browser for the profile (mode 0600)."""
    payload = {
        "browser": session.browser,
        "pid": session.pid,
        "port": session.port,
        "started_at": session.started_at,
    }
    if session.args:
        payload["args"] = list(session.args)
    write_private(profile_dir / SESSION_FILENAME, json.dumps(payload, sort_keys=True))


_MAX_PID = 2**22


_PS_TIMEOUT_S = 5.0


_STALE_STAGING_S = 3600.0


_TASK_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")


def _recorded_args(value: object) -> tuple[str, ...]:
    """The switches a session file records: a list of strings, anything else counts as none."""
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return tuple(value)
    return ()


def _has_marker(path: Path) -> bool:
    marker = path / MARKER_FILENAME
    return marker.is_file() and not marker.is_symlink()


def _inside_git_repository(path: Path) -> bool:
    """Whether `path`, resolved through any symlink, is in a git working tree."""
    real = path.resolve()
    return any((parent / ".git").exists() for parent in (real, *real.parents))


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError, OverflowError:
        return False
    except PermissionError:
        return True
    return True


def _declared_shared(config_dir: Path, name: str) -> bool:
    from blumkin.config import shared_profile_declared

    return shared_profile_declared(config_dir, name)


def _require_declared(config_dir: Path, name: str) -> None:
    from blumkin.config import shared_profile_declared

    if not shared_profile_declared(config_dir, name):
        raise BrowserProfileError(
            f"Expected [browser.profiles.{name}] to be declared in config.toml before its "
            "folder is created, got no such table"
        )


def _shared_marker(path: Path, task: str) -> str | None:
    """`task` when the folder at `path` is marked as a shared profile folder, else None."""
    try:
        marker = json.loads((path / MARKER_FILENAME).read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None
    return task if isinstance(marker, dict) and marker.get("shared") is True else None


def _remove_stale_staging(root: Path, task: str) -> None:
    """Remove staging directories a crashed create left behind (never a recent one)."""
    cutoff = time.time() - _STALE_STAGING_S
    for leftover in root.glob(f".{task}.creating-*"):
        with contextlib.suppress(OSError):
            if leftover.is_dir() and leftover.stat().st_mtime < cutoff:
                shutil.rmtree(leftover)


def _user_data_dir_pattern(profile_dir: Path) -> str:
    # Followed by the next flag or the end of the command line, so `/x/a` never matches
    # a browser on `/x/ab`; the path itself may contain spaces.
    return rf"--user-data-dir={re.escape(str(profile_dir))}(?=\s+--|\s*$)"


def _write_attached(profile_dir: Path, session: BrowserSession, tasks: list[str]) -> None:
    write_private(
        profile_dir / ATTACH_FILENAME, json.dumps({"pid": session.pid, "tasks": sorted(tasks)})
    )


def _utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
