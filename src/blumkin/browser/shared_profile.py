"""`browser profile share`: move tasks of one account onto one shared browser profile (#917).

The tasks keep their own `[browser.tasks.<task>]` limits; only the browser folder (cookies, the
signed-in session) becomes shared. One existing, already signed-in task folder is kept and
renamed to the shared profile, so nobody signs in again; the other tasks' folders are reported
as unused and deleted only when asked.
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
    is_valid_task_name,
    load_profile,
    process_is_browser_for,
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
    if (root / name).exists() or name in ordered:
        raise ShareProfileError(
            f"Expected a new name for the shared profile, got {name!r}, which is already a "
            "browser profile or one of the tasks"
        )
    private: dict[str, Path] = {}
    for task in ordered:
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
        if (
            read_session(profile.path, pid_alive=_alive(profile.path)) is not None
            or running_browser_pid(profile.path, is_browser=_alive_pair) is not None
        ):
            raise ShareProfileError(
                f"Expected the browser of task {task!r} to be closed, got a running browser "
                f"(`blumkin browser close {task}`)"
            )
        private[task] = profile.path
    plan = SharePlan(
        account=account,
        keep=keeper,
        name=name,
        tasks=tuple(ordered),
        unused=tuple(t for t in ordered if t != keeper),
    )
    path = config_dir / "config.toml"
    with config_file_lock(path) if write else contextlib.nullcontext():
        doc = _load_document(path)
        _apply_to_document(doc, plan)
        try:
            validate_browser_config_data(json.loads(json.dumps(doc.unwrap(), default=str)))
        except Exception as exc:  # noqa: BLE001 - the config loader names the exact problem
            raise ShareProfileError(
                f"Expected the tasks to fit one shared profile, got: {exc}"
            ) from exc
        if write:
            _perform(config_dir, path, doc, plan, private, delete_unused)
    return {
        "account": account,
        "deleted_unused": bool(write and delete_unused),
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


def _load_document(path: Path) -> tomlkit.TOMLDocument:
    try:
        return (
            tomlkit.parse(path.read_text(encoding="utf-8"))
            if path.is_file()
            else tomlkit.document()
        )
    except (OSError, tomlkit.exceptions.TOMLKitError) as exc:
        raise ShareProfileError(f"Expected a readable config.toml at {path}, got: {exc}") from exc


def _perform(
    config_dir: Path,
    config_path: Path,
    doc: tomlkit.TOMLDocument,
    plan: SharePlan,
    private: dict[str, Path],
    delete_unused: bool,
) -> None:
    root = config_dir / PROFILES_DIRNAME
    target = root / plan.name
    if _inside_git(root):
        raise ShareProfileError(
            f"Expected the shared browser profile outside a git working tree, got {root}: it "
            "holds session cookies"
        )
    source = private[plan.keep]
    os.rename(source, target)
    try:
        _mark_shared(target, plan.name)
        write_private(config_path, tomlkit.dumps(doc))
    except Exception:
        with contextlib.suppress(OSError):
            os.rename(target, source)
        raise
    if delete_unused:
        for task in plan.unused:
            shutil.rmtree(private[task], ignore_errors=True)


def _inside_git(path: Path) -> bool:
    return any((parent / ".git").exists() for parent in (path, *path.parents))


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
