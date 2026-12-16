"""`blumkin browser init-task`: a built-in task template, created and written only on request.

A browser task needs a profile and a `[browser.tasks.<task>]` policy in `config.toml`. For a
known site the policy is the same for everyone (the hosts it uses and the navigation controls
it needs), so it ships here as a template. The profile is always created first (it is empty and
harmless); the policy is only printed unless the caller asks for it to be written, and a policy
of the same name that already exists is never changed.

`config.toml` holds the user's only settings, so it is written with care: the file is opened
once (never through a symlink, never blocking on a special file), locked, read and checked
under the lock, and extended only if the result is still valid TOML. A write that fails part
way is cut back to the original size.
"""

from __future__ import annotations

import contextlib
import errno
import os
import stat
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from blumkin.browser.profiles import BrowserProfileError, create_profile, validate_task_name
from blumkin.config import validate_browser_task_table
from blumkin.config_lock import config_file_lock
from blumkin.providers.kind import ProviderConfigError


class InitTaskError(ValueError):
    """The template or the task name is unknown, or `config.toml` cannot take the policy."""


@dataclass(frozen=True, slots=True, kw_only=True)
class TaskTemplate:
    """The policy and the first steps for one known site."""

    allowed_controls: tuple[str, ...]
    allowed_hosts: tuple[str, ...]
    #: Buttons that confirm a dialog's own rows (valid only inside a dialog).
    dialog_confirm: tuple[str, ...] = ()
    #: Whether a submit-type confirm may be clicked in a landmark popup inside the page's own
    #: POST form (Oracle draws the `OK` of its popups that way): written as
    #: `dialog_confirm_in_form = true`.
    dialog_confirm_in_form: bool = False
    #: Controls that together mark a popup the page does not flag as a dialog.
    dialog_landmarks: tuple[tuple[str, ...], ...] = ()
    #: Names that stay finalizing for this site although the guard's own list lacks them
    #: (`Clear Time Card` wipes the card): written as `extra_deny_names`.
    extra_deny_names: tuple[str, ...] = ()
    name: str
    #: The site's host differs per organization, so the caller names it (`--host`).
    needs_host: bool = False
    #: Format with `task=`; the commands to run once the policy is in place.
    next_steps: tuple[str, ...]
    summary: str
    #: Whether `--form-url` applies (a template that uploads takes one as well).
    takes_form_url: bool = False
    #: Whether the task picks the user's own account on the identity provider's chooser (written
    #: as `sign_in_account = true`) and takes `--sign-in-host` for a provider that is not built in.
    takes_sign_in: bool = False
    #: Where uploads may be read from when the caller names no folder.
    upload_dirs: tuple[str, ...] = ()
    #: Whether `--upload-dir` applies although the template names no folder of its own.
    takes_upload_dirs: bool = False


TEMPLATES: dict[str, TaskTemplate] = {
    "expense-report": TaskTemplate(
        # Names the Oracle Fusion Expenses flow shows, none of which is a finalizing name:
        # `Actions for * Report` opens a saved report's actions menu (its `Open` item is
        # declared by itself; `Submit`, `Delete` and `Duplicate` never are), and `OK` confirms
        # the attachments dialog only inside that dialog. Edit them to what your form shows.
        allowed_controls=(
            "Actions for * Report",
            "Add Row",
            "Create Item",
            "Create Report",
            "Manage Attachments",
            "Open",
            "Save",
            "Save and Close",
        ),
        allowed_hosts=(),
        dialog_confirm=("OK",),
        # Oracle draws the `OK` of the attachments popup and of the location search inside the
        # report's own form; the landmarks name each popup and the guard still refuses a popup
        # that holds a finalizing control (validated live on #622, see docs/browser-tasks.md).
        dialog_confirm_in_form=True,
        dialog_landmarks=(("Add", "Delete"), ("Reset", "Search")),
        name="expense-report",
        needs_host=True,
        next_steps=(
            "Check the controls in config.toml against what your expense form shows; they are the "
            "names of the Oracle Fusion Expenses flow; none is a finalizing name.",
            "The template sets `dialog_confirm_in_form = true` so a popup's submit-type `OK` "
            "(the attachments dialog, the location search) can be clicked inside the report "
            "form; read the safety limits in docs/browser-tasks.md and remove the line if your "
            "form submits through its own script.",
            "Oracle Fusion needs the browser itself signed in to your work account (the profile "
            "icon in its window, not only the web page), and a work or school account needs "
            'Edge: set `[browser] default = "edge"` and `require_browser_account = '
            '"you@example.com"` under `[browser.tasks.{task}]` so every command that '
            "drives the page refuses until "
            "it is (issue #873).",
            "Launch the browser without `--open`: `blumkin browser launch {task}`, sign in by hand "
            "through the profile icon in its window, then open the form with `blumkin browser "
            "launch {task} --open` (needs `--form-url` here or `form_url` in config.toml) or "
            "`blumkin browser goto {task} <form-url>`; with `require_browser_account` set, opening "
            "the form refuses until the browser is signed in.",
            "Record each page and dialog the flow passes through, one at a time: stay on the "
            "page, then `blumkin browser explore observe {task} PAGE` (it adds the page to the "
            "same draft, or to the stored model); then `blumkin browser explore save {task} "
            "--yes`.",
            "Start the ledger for the report before the first receipt: `blumkin browser ledger "
            "begin {task} <instance>` (rehome refuses an instance that does not exist yet).",
            "File a receipt: `blumkin receipts summarize` the files, confirm the table and the "
            "total with the user, `blumkin receipts rehome ... --yes`, then fill the item with "
            "`blumkin browser fill`, `select` and `upload` (one run per receipt). The task never "
            'submits: end with `blumkin browser handoff {task} --filled "..." --step "..."`.',
        ),
        summary="File receipts into an expense report through the task browser (never submits).",
        upload_dirs=("~/Documents/receipts-archive",),
    ),
    "generic": TaskTemplate(
        # No control setting at all: the task is in open mode (docs/browser-tasks.md), so any
        # ordinary link, tab, option or button of a plain web app can be clicked without
        # declaring it. Finalizing names stay refused for any control, destructive and purchasing
        # ones on a button or menu item only, and blumkin offers no submit command. While it is
        # attached a form's navigating POST is swallowed, but the background-write blocking
        # (`block_background_writes`) is off here, as in any task that does not turn it on, so a
        # page script's own fetch or XHR is not stopped.
        allowed_controls=(),
        allowed_hosts=(),
        name="generic",
        needs_host=True,
        next_steps=(
            "The task is in open mode: it declares no `allowed_controls`, so an ordinary control "
            "of your app can be clicked without listing it. A control named like a finalizing "
            "action (`Submit`, `Send`, `Pay`, `Confirm`, `Approve` and the like) is refused "
            "whatever it is. A destructive, purchasing or bulk name (`Delete`, `Remove`, "
            "`Discard`, `Purchase`, `Subscribe`, `Bulk` and the like) is refused only on a "
            "button or menu item, so a link, tab or option of that name can still be clicked. "
            "Blumkin has no submit command: the user makes that click. A page's own background "
            "requests are "
            "not blocked unless you add `block_background_writes = true`.",
            "To restrict the task to a list of controls instead, add `allowed_controls = [...]` "
            "to its table in config.toml; to go back to open mode, remove every control key "
            "(`allowed_controls`, `allow_all_controls`, `dialog_confirm` and the like).",
            "Launch the browser and open the page: `blumkin browser launch {task} --open` (needs "
            "`--form-url` here or `form_url` in config.toml), then sign in by hand.",
            "Read and fill the page with `blumkin browser read`, `fill`, `select` and `upload`, "
            'and end with `blumkin browser handoff {task} --filled "..." --step "..."`.',
        ),
        summary="Work in any web app through the task browser in open mode (no submit command).",
        takes_form_url=True,
        takes_upload_dirs=True,
    ),
    "teams-transcript": TaskTemplate(
        allowed_controls=("Notes", "Transcript"),
        allowed_hosts=("teams.cloud.microsoft", "teams.microsoft.com", "*.sharepoint.com"),
        name="teams-transcript",
        next_steps=(
            "Narrow `*.sharepoint.com` to your tenant's SharePoint host (for example "
            "`yourtenant-my.sharepoint.com`) in config.toml once you know it: the wildcard "
            "covers every organization's SharePoint.",
            "Launch the browser: `blumkin browser launch {task}`, then sign in to Teams by hand "
            "(SSO and MFA included), open the meeting and show its Transcript view.",
            "Check what the page shows: `blumkin browser frames {task}`.",
            "Capture it: `blumkin browser transcript {task} --duration 34m06s --out "
            "transcript.txt` (use the meeting's length so the coverage report can check the tail).",
        ),
        summary="Capture a Teams meeting transcript through the task browser (read-only).",
    ),
    "time-sheet": TaskTemplate(
        # Oracle Fusion time card: `Copy Previous Time Card` seeds a period from the last one and
        # `Save` keeps the draft. Neither is a finalizing name; `Submit` is never declared and
        # `Clear Time Card` (which wipes the card) is refused outright. Edit them to what your
        # card shows.
        allowed_controls=("Copy Previous Time Card", "Save"),
        allowed_hosts=(),
        extra_deny_names=("Clear Time Card",),
        name="time-sheet",
        needs_host=True,
        next_steps=(
            "Check the controls in config.toml against what your time card shows; none is a "
            "finalizing name, and `Submit` and `Clear Time Card` stay refused.",
            "Put the values that are yours (the project, task and time reporting code, the "
            "period and its anchor day, the default hours) in your task definition, not here.",
            "Oracle Fusion needs the browser itself signed in to your work account (the profile "
            "icon in its window, not only the web page), and a work or school account needs "
            'Edge: set `[browser] default = "edge"` and `require_browser_account = '
            '"you@example.com"` under `[browser.tasks.{task}]` so every command that '
            "drives the page refuses until "
            "it is (issue #873).",
            "Launch the browser without `--open`: `blumkin browser launch {task}`, sign in to the "
            "browser through the profile icon in its window, then open the card with `blumkin "
            "browser launch {task} --open` (needs `--form-url` here or `form_url` in "
            "config.toml) or `blumkin browser goto {task} <form-url>`. If the sign-in page offers "
            "an "
            "account chooser, `blumkin browser sign-in {task}` clicks your work account's tile "
            "(the template set `sign_in_account = true`); sign in by hand for any password or "
            "MFA code.",
            "Read the card's `Time Card Period` and start the period on its first day (Oracle's "
            "can start on a Sunday), then follow the time-sheet skill: ledger first, fill, "
            "save, and hand the final click to the user with `blumkin browser ledger handoff "
            '{task} <instance> --step "..."` (the ledger is not optional).',
        ),
        summary="Fill in a time card through the task browser (never submits).",
        takes_form_url=True,
        takes_sign_in=True,
    ),
}


def init_task(
    config_dir: Path,
    task: str,
    template_name: str,
    *,
    write: bool,
    hosts: Sequence[str] = (),
    upload_dirs: Sequence[str] = (),
    form_url: str = "",
    sign_in_hosts: Sequence[str] = (),
) -> dict[str, Any]:
    """Create the task's profile; add its policy to `config.toml` when `write` is true.

    `hosts`, `upload_dirs` and `form_url` replace what the template starts with; a template whose
    site differs per organization (`needs_host`) refuses to go on without a host.
    `sign_in_hosts` names identity-provider hosts that are not built in, for a template that
    picks the user's account (`takes_sign_in`).
    """
    template = TEMPLATES.get(template_name)
    if template is None:
        raise InitTaskError(
            f"Expected one of {', '.join(sorted(TEMPLATES))}, got template {template_name!r}"
        )
    chosen_hosts = tuple(host.strip().lower() for host in hosts) or template.allowed_hosts
    if template.needs_host and not chosen_hosts:
        raise InitTaskError(
            f"Expected --host for the {template.name!r} template (the site's host differs per "
            "organization, for example erp.example.com), got none"
        )
    if upload_dirs and not (template.upload_dirs or template.takes_upload_dirs):
        raise InitTaskError(
            f"Expected no --upload-dir for the {template.name!r} template (it uploads "
            "nothing), got one"
        )
    if form_url.strip() and not (template.upload_dirs or template.takes_form_url):
        raise InitTaskError(
            f"Expected no --form-url for the {template.name!r} template (it uploads nothing "
            "and opens no form), got one"
        )
    if sign_in_hosts and not template.takes_sign_in:
        raise InitTaskError(
            f"Expected no --sign-in-host for the {template.name!r} template (it does not pick "
            "an account at sign-in), got one"
        )
    chosen_dirs = tuple(upload_dirs) or template.upload_dirs
    chosen_url = form_url.strip()
    chosen_sign_in = tuple(host.strip().lower() for host in sign_in_hosts)
    try:
        validate_task_name(task)
    except BrowserProfileError as exc:
        raise InitTaskError(str(exc)) from exc
    path = config_dir / "config.toml"
    # Read the config first: a file that cannot be read is refused with its own hint, and no
    # profile is created for it.
    _update_config(path, task, "", write=False)
    try:
        create_profile(config_dir, task)
    except BrowserProfileError as exc:
        raise InitTaskError(str(exc)) from exc
    table = render_table(
        task,
        template,
        hosts=chosen_hosts,
        upload_dirs=chosen_dirs,
        form_url=chosen_url,
        sign_in_hosts=chosen_sign_in,
    )
    _check_policy(task, table)
    declared, written = _update_config(path, task, table, write=write)
    return {
        "action": "init-task",
        "already_declared": declared,
        "config_path": str(path),
        "next_steps": [step.format(task=task) for step in template.next_steps],
        "ok": True,
        "summary": template.summary,
        "table": table,
        "task": task,
        "template": template.name,
        "written": written,
    }


def render_table(
    task: str,
    template: TaskTemplate,
    *,
    hosts: Sequence[str] | None = None,
    upload_dirs: Sequence[str] | None = None,
    form_url: str = "",
    sign_in_hosts: Sequence[str] = (),
) -> str:
    """The `[browser.tasks.<task>]` table for `template`, as TOML text."""
    lines = [f"[browser.tasks.{task}]"]
    lines.append(
        f"allowed_hosts = {_toml_list(template.allowed_hosts if hosts is None else hosts)}"
    )
    # An empty `allowed_controls` would still count as a control setting (strict mode with
    # nothing allowed), so a template with no controls writes no such key: open mode (#940).
    if template.allowed_controls:
        lines.append(f"allowed_controls = {_toml_list(template.allowed_controls)}")
    if template.dialog_confirm:
        lines.append(f"dialog_confirm = {_toml_list(template.dialog_confirm)}")
    if template.dialog_confirm_in_form:
        lines.append("dialog_confirm_in_form = true")
    if template.dialog_landmarks:
        groups = ", ".join(_toml_list(group) for group in template.dialog_landmarks)
        lines.append(f"dialog_landmarks = [{groups}]")
    if template.extra_deny_names:
        lines.append(f"extra_deny_names = {_toml_list(template.extra_deny_names)}")
    folders = template.upload_dirs if upload_dirs is None else upload_dirs
    if folders:
        lines.append(f"upload_dirs = {_toml_list(folders)}")
    if form_url:
        lines.append(f"form_url = {_toml_string(form_url)}")
    if template.takes_sign_in:
        lines.append("sign_in_account = true")
        if sign_in_hosts:
            lines.append(f"sign_in_hosts = {_toml_list(sign_in_hosts)}")
    return "\n".join(lines) + "\n"


def _check_policy(task: str, table: str) -> None:
    """Refuse a table that the real config loader would reject, before anything is written."""
    try:
        parsed = tomllib.loads(table)
        validate_browser_task_table(task, parsed["browser"]["tasks"][task])
    except (tomllib.TOMLDecodeError, ProviderConfigError, KeyError) as exc:
        raise InitTaskError(f"Expected a valid [browser.tasks.{task}] table, got: {exc}") from exc


def _toml_list(values: Sequence[str]) -> str:
    return "[" + ", ".join(_toml_string(value) for value in values) + "]"


def _toml_string(value: str) -> str:
    """A TOML basic string with every character outside printable ASCII escaped.

    Not `json.dumps`: JSON writes a character beyond the first plane as a surrogate pair, which
    TOML forbids; TOML wants one eight-digit `\\U` escape. A lone surrogate is refused.
    """
    escapes = {'"': '\\"', "\\": "\\\\", "\n": "\\n", "\t": "\\t", "\r": "\\r"}
    out = ['"']
    for char in value:
        code = ord(char)
        if char in escapes:
            out.append(escapes[char])
        elif 0x20 <= code < 0x7F:
            out.append(char)
        elif 0xD800 <= code <= 0xDFFF:
            # The value is not echoed: it can be an address with a password in it.
            raise InitTaskError("Expected text without a lone surrogate, got an invalid character")
        elif code <= 0xFFFF:
            out.append(f"\\u{code:04x}")
        else:
            out.append(f"\\U{code:08x}")
    out.append('"')
    return "".join(out)


def _declared_tasks(parsed: dict[str, Any], path: Path) -> set[str]:
    """The tasks `config.toml` already declares; `browser` and `browser.tasks` must be tables."""
    browser = parsed.get("browser", {})
    if not isinstance(browser, dict):
        raise InitTaskError(
            f"Expected [browser] in {path} to be a table, got {type(browser).__name__}"
        )
    tasks = browser.get("tasks", {})
    if not isinstance(tasks, dict):
        raise InitTaskError(
            f"Expected [browser.tasks] in {path} to be a table, got {type(tasks).__name__}"
        )
    return set(tasks)


def _parse(text: str, path: Path) -> dict[str, Any]:
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        hint = (
            "; remove the byte order mark at the start of the file"
            if text.startswith("\ufeff")
            else ""
        )
        raise InitTaskError(f"Expected {path} to be valid TOML, got: {exc}{hint}") from exc


def _read_all(fd: int, size: int) -> bytes:
    chunks: list[bytes] = []
    offset = 0
    while offset < size:
        chunk = os.pread(fd, min(1 << 20, size - offset), offset)
        if not chunk:
            break
        chunks.append(chunk)
        offset += len(chunk)
    return b"".join(chunks)


def _update_config(path: Path, task: str, table: str, *, write: bool) -> tuple[bool, bool]:
    """(already declared, written): check `config.toml` and, when asked, extend it.

    A write holds the shared config lock for the whole read-to-write span, so two runs (or
    another command that edits the file) cannot interleave, and all of it happens on one file
    descriptor.
    """
    if write:
        with config_file_lock(path):
            return _update_locked(path, task, table, write=True)
    return _update_locked(path, task, table, write=False)


def _update_locked(path: Path, task: str, table: str, *, write: bool) -> tuple[bool, bool]:
    flags = os.O_NOFOLLOW | os.O_NONBLOCK | (os.O_RDWR | os.O_CREAT if write else os.O_RDONLY)
    try:
        fd = os.open(path, flags, 0o600)
    except FileNotFoundError:
        return False, False
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise InitTaskError(f"Expected {path} to be a regular file, got a symlink") from exc
        raise
    with contextlib.closing(os.fdopen(fd, "rb", closefd=True)):
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise InitTaskError(f"Expected {path} to be a regular file, got something else")
        size = info.st_size
        try:
            text = _read_all(fd, size).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise InitTaskError(f"Expected {path} to be UTF-8 text, got {exc.reason}") from exc
        declared = task in _declared_tasks(_parse(text, path), path)
        if declared or not write:
            return declared, False
        addition = _separator(text) + table
        try:
            tomllib.loads(text + addition)
        except tomllib.TOMLDecodeError as exc:
            raise InitTaskError(
                f"Expected {path} to take a [browser.tasks.{task}] table, got: {exc}"
            ) from exc
        _append(fd, size, addition.encode("utf-8"))
        return False, True


def _append(fd: int, size: int, data: bytes) -> None:
    """Write `data` at `size`; on any failure cut the file back to `size`."""
    try:
        written = 0
        while written < len(data):
            written += os.pwrite(fd, data[written:], size + written)
        os.fsync(fd)
    except BaseException:
        with contextlib.suppress(OSError):
            os.ftruncate(fd, size)
        raise


def _separator(text: str) -> str:
    """What to put between the existing text and the new table."""
    if not text:
        return ""
    return "\n" if text.endswith("\n") else "\n\n"
