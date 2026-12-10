"""`browser profile share`: move tasks of one account onto one shared browser profile (#917).

The tasks keep their own `[browser.tasks.<task>]` limits; only the browser folder (cookies, the
signed-in session) becomes shared. One existing, already signed-in task folder is kept and
renamed to the shared profile, so its saved sign-in is kept (a session that closing the
browser dropped still needs signing in again); the other tasks' folders are reported as
unused and deleted only when asked.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import tomlkit
import tomlkit.exceptions

from blumkin.browser.profiles import (
    MARKER_FILENAME,
    PROFILES_DIRNAME,
    BrowserProfileError,
    ProfileBusyError,
    is_valid_task_name,
    load_profile,
    process_is_browser_for,
    profile_lock,
    read_session,
    running_browser_pid,
    write_private,
)
from blumkin.config import validate_browser_config_data
from blumkin.config_lock import config_file_lock


class ShareProfileError(BrowserProfileError):
    """The tasks cannot be moved onto a shared profile (the reason is in the message)."""


@dataclass(frozen=True, slots=True)
class SharePlan:
    """What `share_profiles` will do (or did)."""

    account: str
    keep: str
    name: str
    tasks: tuple[str, ...]
    unused: tuple[str, ...]


def share_profiles(
    config_dir: Path,
    tasks: list[str],
    name: str,
    *,
    account: str,
    keep: str | None = None,
    delete_unused: bool = False,
    write: bool = False,
) -> dict[str, Any]:
    """Plan, and with `write` perform, moving `tasks` onto the shared profile `name`.

    The folder of `keep` (the first task by default) becomes the shared folder; the other tasks
    are pointed at it in `config.toml`. Their old folders are deleted only with `delete_unused`.
    Refused while any of the tasks' browsers runs, and for a name or task that does not fit.
    Everything is read and checked again under the config lock, so two runs cannot act on the
    same snapshot; a plan (no `write`) takes the same lock and changes nothing.
    """
    if not is_valid_task_name(name):
        raise ShareProfileError(
            f"Expected a shared profile name of 1-64 lowercase letters, got {name!r}"
        )
    ordered = list(dict.fromkeys(tasks))
    if not ordered:
        raise ShareProfileError("Expected at least one task to share a profile, got none")
    keeper = keep or ordered[0]
    if keeper not in ordered:
        raise ShareProfileError(f"Expected --keep to be one of the tasks {ordered}, got {keeper!r}")
    root = config_dir / PROFILES_DIRNAME
    if _inside_git(root) or _inside_git(root / name):
        raise ShareProfileError(
            f"Expected the shared browser profile outside a git working tree, got {root}: it "
            "holds session cookies"
        )
    plan = SharePlan(
        account=account,
        keep=keeper,
        name=name,
        tasks=tuple(ordered),
        unused=tuple(t for t in ordered if t != keeper),
    )
    path = config_dir / "config.toml"
    if path.is_symlink():
        raise ShareProfileError(
            f"Expected {path} to be a regular file, got a symlink; it would be replaced by a "
            "plain file, so edit the real file by hand"
        )
    with config_file_lock(path), contextlib.ExitStack() as stack:
        doc = _load_document(path)
        _refuse_declared(doc, plan)
        private = _lock_private_folders(config_dir, plan, stack)
        _apply_to_document(doc, plan)
        try:
            validate_browser_config_data(json.loads(json.dumps(doc.unwrap(), default=str)))
        except Exception as exc:  # noqa: BLE001 - the config loader names the exact problem
            raise ShareProfileError(
                f"Expected the tasks to fit one shared profile, got: {exc}"
            ) from exc
        failed = _perform(config_dir, path, doc, plan, private, delete_unused) if write else []
    return {
        "account": account,
        "deleted_unused": bool(write and delete_unused and not failed),
        "delete_failed": failed,
        "kept": keeper,
        "name": name,
        "ok": True,
        "path": str(root / name),
        "tasks": list(ordered),
        "unused": [str(private[t]) for t in plan.unused],
        "written": write,
    }


def _alive(profile_dir: Path) -> Any:
    return lambda pid: process_is_browser_for(pid, profile_dir, assume_on_unknown=True)


def _alive_pair(pid: int, directory: Path) -> bool:
    return process_is_browser_for(pid, directory, assume_on_unknown=True)


def _apply_to_document(doc: tomlkit.TOMLDocument, plan: SharePlan) -> None:
    browser = doc.setdefault("browser", tomlkit.table())
    profiles = browser.setdefault("profiles", tomlkit.table())
    entry = tomlkit.table()
    entry["account"] = plan.account
    profiles[plan.name] = entry
    tasks = browser.setdefault("tasks", tomlkit.table())
    for task in plan.tasks:
        table = tasks.get(task)
        if table is None:
            table = tomlkit.table()
            tasks[task] = table
        table["profile"] = plan.name
        if "account" not in table:
            table["account"] = plan.account


def _config_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return None


def _inside_git(path: Path) -> bool:
    """Whether `path`, resolved through any symlink, is in a git working tree."""
    real = path.resolve()
    return any((parent / ".git").exists() for parent in (real, *real.parents))


def _load_document(path: Path) -> tomlkit.TOMLDocument:
    try:
        return (
            tomlkit.parse(path.read_text(encoding="utf-8"))
            if path.is_file()
            else tomlkit.document()
        )
    except (OSError, tomlkit.exceptions.TOMLKitError) as exc:
        raise ShareProfileError(f"Expected a readable config.toml at {path}, got: {exc}") from exc


def _lock_private_folders(
    config_dir: Path, plan: SharePlan, stack: contextlib.ExitStack
) -> dict[str, Path]:
    """Lock every task's private folder (so no launch starts) and check that its browser is down.

    The tasks are read from the config as it is now (the config lock is held), so a task that
    another run already moved is refused, never moved from a stale snapshot.
    """
    root = config_dir / PROFILES_DIRNAME
    if (root / plan.name).exists():
        raise ShareProfileError(
            f"Expected a new name for the shared profile, got {plan.name!r}, which is already a "
            "browser profile"
        )
    private: dict[str, Path] = {}
    for task in plan.tasks:
        profile = load_profile(config_dir, task)
        if profile is None:
            raise ShareProfileError(
                f"Expected a browser profile for task {task!r}, got none "
                f"(`blumkin browser profile create {task}`)"
            )
        if profile.shared is not None:
            raise ShareProfileError(
                f"Expected task {task!r} to have a private profile, got the shared profile "
                f"{profile.shared!r}"
            )
        try:
            stack.enter_context(profile_lock(profile))
        except ProfileBusyError as exc:
            raise ShareProfileError(
                f"Expected no launch of task {task!r} in progress, got one running"
            ) from exc
        if read_session(profile.path, pid_alive=_alive(profile.path)) is not None or (
            running_browser_pid(profile.path, is_browser=_alive_pair) is not None
        ):
            raise ShareProfileError(
                f"Expected the browser of task {task!r} to be closed, got a running browser "
                f"(`blumkin browser close {task}`)"
            )
        if task == plan.keep and _inside_git(profile.path):
            raise ShareProfileError(
                f"Expected the folder of task {task!r} outside a git working tree, got "
                f"{profile.path}: it would become the shared profile, which holds session cookies"
            )
        private[task] = profile.path
    return private


def _mark_shared(path: Path, name: str) -> None:
    marker_path = path / MARKER_FILENAME
    try:
        marker = json.loads(marker_path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        marker = {}
    if not isinstance(marker, dict):
        marker = {}
    marker["task"] = name
    marker["shared"] = True
    write_private(marker_path, json.dumps(marker, sort_keys=True))


def _perform(
    config_dir: Path,
    config_path: Path,
    doc: tomlkit.TOMLDocument,
    plan: SharePlan,
    private: dict[str, Path],
    delete_unused: bool,
) -> list[str]:
    """Move the kept folder, write the config and delete the unused folders; return failures.

    The caller holds the config lock and every folder's launch lock. An interruption of any
    kind (a Ctrl-C included) between the move and the config commit puts the folder and its
    marker back.
    """
    target = config_dir / PROFILES_DIRNAME / plan.name
    source = private[plan.keep]
    marker_path = source / MARKER_FILENAME
    original_marker = marker_path.read_text(encoding="utf-8")
    original_config = config_path.read_text(encoding="utf-8") if config_path.exists() else None
    new_config = tomlkit.dumps(doc)
    # The original marker is saved beside the marker first (a failure here changes nothing), so
    # putting it back later is a rename that needs no free disk space.
    backup = marker_path.with_name(marker_path.name + ".orig")
    write_private(backup, original_marker)
    try:
        os.rename(source, target)
        _mark_shared(target, plan.name)
        write_private(config_path, new_config)
    except BaseException:
        _remove_temp_files(target / MARKER_FILENAME, config_path)
        if _config_text(config_path) == new_config:
            # An interrupt after the config was replaced: put the config back with the folder,
            # or the tasks would name a folder that is gone.
            with contextlib.suppress(OSError):
                if original_config is None:
                    config_path.unlink()
                else:
                    write_private(config_path, original_config)
        if original_config is None or _config_text(config_path) == original_config:
            moved = target.exists() and not source.exists()
            folder = target if moved else source
            with contextlib.suppress(OSError):
                os.replace(folder / (MARKER_FILENAME + ".orig"), folder / MARKER_FILENAME)
            if moved:
                with contextlib.suppress(OSError):
                    os.rename(target, source)
        raise
    with contextlib.suppress(OSError):
        (target / (MARKER_FILENAME + ".orig")).unlink()
    failed: list[str] = []
    if delete_unused:
        for task in plan.unused:
            shutil.rmtree(private[task], ignore_errors=True)
            if private[task].exists():
                failed.append(str(private[task]))
    return failed


def _refuse_declared(doc: tomlkit.TOMLDocument, plan: SharePlan) -> None:
    """Refuse a name that `config.toml` already declares as a shared profile or a task."""
    browser = doc.get("browser") or {}
    if plan.name in (browser.get("profiles") or {}) or plan.name in (browser.get("tasks") or {}):
        raise ShareProfileError(
            f"Expected a new name for the shared profile, got {plan.name!r}, which config.toml "
            "already declares as a shared profile or a task"
        )


def _remove_temp_files(*paths: Path) -> None:
    """Delete the `.tmp` file a failed `write_private` left (it can hold the disk full)."""
    for path in paths:
        with contextlib.suppress(OSError):
            path.with_name(path.name + ".tmp").unlink()
