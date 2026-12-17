"""Use 1Password secrets without any person or agent seeing a value (issue #957).

The rule behind every choice here: a secret value is never seen by an agent, never printed,
never logged and never kept on this computer. So there is no command that prints a value:

- ``secret run`` resolves references in memory, puts them in the *environment of one child
  process* (never its arguments, never a file) and masks every value in that child's output
  before it reaches the terminal, so neither a person's screen nor an agent's transcript gets it.
- ``secret put`` takes a value only from a hidden prompt at a real terminal, after the person has
  read what will be written and answered ``y``. An agent cannot satisfy it, and is told to ask the
  user to run it. It creates a new item and never overwrites one.
- ``secret list`` shows titles, ids and categories only.
- ``secret copy`` is for a person pasting into a login form: macOS only, a real terminal only,
  a concealed and transient pasteboard entry, cleared by a detached helper.

Values are held in as few places as practical and dropped promptly, but Python cannot promise to
wipe memory: this is best effort, and the core-dump limit is set to zero for the process.

The SDK is the optional ``onepassword`` extra and is imported only when a command runs. Sign in
with ``OP_SERVICE_ACCOUNT_TOKEN`` (environment only; never passed on to a child, never shown) or
the desktop app named by ``onepassword_account``. Every call runs under a hard time limit so a
locked desktop app cannot hang a terminal.
"""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import errno
import getpass
import hashlib
import io
import json
import os
import re
import resource
import select
import stat
import subprocess
import sys
import threading
import time
import warnings
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, BinaryIO, Protocol, TypeVar
from urllib.parse import quote, quote_plus

from blumkin import dialog
from blumkin.config import BlumkinConfig
from blumkin.dialog import Row
from blumkin.extras import missing_extra_hint
from blumkin.version import build_version

CATEGORIES: dict[str, str] = {
    "apicredentials": "ApiCredentials",
    "login": "Login",
    "password": "Password",
    "securenote": "SecureNote",
}

CLEARED = "cleared"
CLEAR_AFTER_DEFAULT = 30
CLEAR_AFTER_MAX = 120
CLEAR_AFTER_MIN = 5
CONSUMED_CHANGED = "changed"
CONSUMED_DELETED = "deleted"
CONSUMED_LEFT = "left"
CONSUMED_MISSING = "missing"
CONSUMED_UNZEROED = "deleted_unzeroed"
MAX_HELD_BYTES = 1 << 20
PUMP_GRACE_SECONDS = 2.0
#: `--expires` value to the SDK's duration, shortest first (the order is the policy order).
SHARE_DURATIONS = {
    "1h": "OneHour",
    "1d": "OneDay",
    "7d": "SevenDays",
    "14d": "FourteenDays",
    "30d": "ThirtyDays",
}

#: Builds an authenticated SDK client. Tests replace it with a fake; production uses `_connect`.
ClientFactory = Callable[[BlumkinConfig], Awaitable[Any]]
DEFAULT_CATEGORY = "password"
DEFAULT_FIELD = "password"
ENV_TOKEN = "OP_SERVICE_ACCOUNT_TOKEN"
EMAIL_MAX_LENGTH = 254
HARD_TIMEOUT_SECONDS = 90.0
HELPER_ACK_SECONDS = 5.0
FAILED = "failed"
FILE_MAX_BYTES = 64 * 1024
FILE_MAX_FIELDS = 32
INTEGRATION_FALLBACK_VERSION = "0.0.0"
INTEGRATION_NAME = "blumkin"
KEPT = "kept"
KIND_ABORTED = "aborted"
KIND_AUTH = "auth"
KIND_FAILED = "failed"
KIND_HUMAN_REQUIRED = "human_required"
KIND_NOT_FOUND = "not_found"
KIND_UNAVAILABLE = "unavailable"
KIND_UNSUPPORTED = "unsupported"
KIND_USAGE = "usage"
MASK = b"[masked]"
MODE_DESKTOP = "desktop"
MODE_NONE = "none"
MODE_SERVICE_ACCOUNT = "service_account"
OSASCRIPT = "/usr/bin/osascript"
PASTEBOARD_GENERAL = "general"
TERMINATE_GRACE_SECONDS = 5.0
WRITE_FAILED = -3
WRITE_NOT_STARTED = -2
WRITE_UNKNOWN = -1
PASTEBOARD_MARKERS = ("org.nspasteboard.ConcealedType", "org.nspasteboard.TransientType")


@dataclass(frozen=True, slots=True)
class Consumed:
    """What `put --from-file` did to its file afterwards: a state and a value-free phrase."""

    state: str
    detail: str


class MacPasteboard:
    """The macOS pasteboard, driven through ``osascript`` (JavaScript for Automation).

    The value goes to ``osascript`` on its standard input only: never its arguments, never a
    file. The clear helper is given the pasteboard's change count and a delay, never the value.
    ``name`` picks a named pasteboard (tests use one, so the real clipboard is not touched).
    """

    def __init__(self, name: str = PASTEBOARD_GENERAL) -> None:
        self._name = name

    def __repr__(self) -> str:
        return f"MacPasteboard({self._name!r})"

    def clear_if_unchanged(self, count: int | None, *, wait: bool, seconds: float = 0) -> bool:
        """Clear the pasteboard after ``seconds`` iff its change count is still ``count``.

        ``None`` clears whatever is there (used right after a write whose outcome is unknown).
        With ``wait`` false the work is handed to a detached helper that outlives this process
        and the terminal. Neither the value nor blumkin's sign-in token reaches the helper.
        Returns True when a waited clear erased the pasteboard, False when it was left alone
        because something newer was copied (and always False for the detached helper).
        """
        command = [
            OSASCRIPT,
            "-l",
            "JavaScript",
            "-e",
            _CLEAR_SCRIPT,
            self._name,
            "*" if count is None else str(count),
            str(seconds),
        ]
        if wait:
            done = subprocess.run(
                command, capture_output=True, check=True, env=_tool_env(), timeout=30
            )
            return done.stdout.strip() == b"cleared"
        helper = subprocess.Popen(
            [*command, "ack"],
            close_fds=True,
            env=_tool_env(),
            start_new_session=True,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
        )
        assert helper.stdout is not None
        acknowledged = False
        try:
            ready, _, _ = select.select([helper.stdout], [], [], HELPER_ACK_SECONDS)
            acknowledged = bool(ready) and helper.stdout.readline().strip() == b"ready"
        finally:
            # Also on Ctrl-C: a helper nobody listens to would die on its first write.
            helper.stdout.close()
            if not acknowledged:
                helper.kill()
                helper.wait()
        if not acknowledged:
            raise subprocess.SubprocessError("the clipboard helper did not start")
        return False

    def write_concealed(self, value: str) -> int:
        """Replace the pasteboard with ``value`` marked concealed and transient; the new count.

        Returns ``WRITE_NOT_STARTED`` when the tool could not be launched (the pasteboard is
        untouched) and ``WRITE_UNKNOWN`` when it ran but the outcome cannot be confirmed.
        """
        try:
            done = subprocess.run(
                [OSASCRIPT, "-l", "JavaScript", "-e", _WRITE_SCRIPT, self._name],
                capture_output=True,
                check=False,
                env=_tool_env(),
                input=value.encode(),
                timeout=30,
            )
            if done.returncode != 0:
                return WRITE_UNKNOWN
            if done.stdout.strip() == b"failed":
                return WRITE_FAILED  # the script already cleared its own write, nothing else
            return int(done.stdout.strip())
        except OSError:
            return WRITE_NOT_STARTED
        except ValueError, subprocess.TimeoutExpired:
            return WRITE_UNKNOWN


class Masker:
    """Replace every secret value in a byte stream with a fixed placeholder, chunk by chunk.

    A value split across two chunks is still found: the end of the buffer is held back for as
    long as it could be the start of a value, and no longer, so ordinary output is not delayed.
    Overlapping values (one inside another, or sharing a stretch) are merged into one mask, so
    no fragment of either is left. Besides the raw value it masks the forms a program commonly
    prints it in: JSON-escaped, and percent-encoded (with or without `/` escaped, a space as %20
    or `+`, upper or lower case hex). It cannot see a value the child has
    transformed in any other way (base64, hashing, reversing, splitting over lines).
    """

    def __init__(self, values: Iterable[str]) -> None:
        patterns: set[bytes] = set()
        for value in values:
            patterns.update(_variants(value))
        self._buffer = b""
        self._skip = 0
        self._patterns = tuple(sorted((p for p in patterns if p), key=len, reverse=True))

    def __repr__(self) -> str:
        return "Masker(<values hidden>)"

    def feed(self, chunk: bytes) -> bytes:
        """The part of the stream that is now safe to show, with values masked."""
        self._buffer += chunk
        if not self._patterns:
            out, self._buffer = self._buffer, b""
            return out
        buffer = self._buffer
        spans = self._spans(buffer)
        skip = self._skip
        cut = len(buffer) - self._tail_hold(buffer)
        forced = False
        for start, end in spans:
            if start < cut < end:
                # A run of overlapping matches that never ends would grow the buffer without
                # bound: past the limit, mask the whole run so far and move on.
                if len(buffer) - start > MAX_HELD_BYTES:
                    cut, forced = end, True
                else:
                    cut = start
        if forced:
            # Keep the end of the run (already shown masked) as matching context only, so a
            # value that began inside it and finishes in a later chunk is still masked.
            keep = min(cut, max(len(p) for p in self._patterns) - 1)
            self._buffer, self._skip = buffer[cut - keep :], keep
        else:
            self._buffer, self._skip = buffer[cut:], max(0, skip - cut)
        return _render(buffer, spans, cut, skip)

    def finish(self) -> bytes:
        """The held-back end of the stream, masked, once the child is done."""
        buffer, skip, self._buffer, self._skip = self._buffer, self._skip, b"", 0
        return _render(buffer, self._spans(buffer), len(buffer), skip)

    def _spans(self, buffer: bytes) -> list[tuple[int, int]]:
        found: list[tuple[int, int]] = []
        for pattern in self._patterns:
            index = buffer.find(pattern)
            while index != -1:
                found.append((index, index + len(pattern)))
                index = buffer.find(pattern, index + 1)
        found.sort()
        merged: list[tuple[int, int]] = []
        for start, end in found:
            if merged and start <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], end))
            else:
                merged.append((start, end))
        return merged

    def _tail_hold(self, buffer: bytes) -> int:
        """How many bytes at the end could still be the beginning of a value."""
        hold = 0
        for pattern in self._patterns:
            for length in range(min(len(pattern) - 1, len(buffer)), hold, -1):
                if buffer.endswith(pattern[:length]):
                    hold = length
                    break
        return hold


class Pasteboard(Protocol):
    """What `copy_reference` needs from a pasteboard (the macOS one, or a fake in tests)."""

    def clear_if_unchanged(self, count: int | None, *, wait: bool, seconds: float = 0) -> bool: ...

    def write_concealed(self, value: str) -> int: ...


@dataclass(frozen=True, slots=True)
class PutResult:
    """What `secret put` made: identifiers and names only, never a value."""

    category: str
    fields: tuple[str, ...]
    item_id: str
    title: str
    vault: str
    vault_id: str


class SecretError(Exception):
    """A `secret` command failure. ``kind`` picks the exit code; the message holds no value."""

    def __init__(self, kind: str, message: str, *, hint: str | None = None) -> None:
        super().__init__(message)
        self.hint = hint
        self.kind = kind
        self.message = message


@dataclass(frozen=True, slots=True)
class SecretFile:
    """A checked `put --from-file` source: where it is and what it holds (values stay here)."""

    # The values and the digest of the content never reach a repr (a traceback, a log line).
    digest: str = field(repr=False)
    fields: tuple[tuple[str, str], ...] = field(repr=False)
    identity: tuple[int, int]
    path: str

    @property
    def names(self) -> list[str]:
        return [name for name, _ in self.fields]


TIMEOUT_SECONDS = 30.0


@dataclass(frozen=True, slots=True)
class SharePlan:
    """What `share` would do: names and ids only, never a field value or the link."""

    addresses: tuple[str, ...]
    anyone: bool
    asked_expires: str | None
    expires: str
    item_id: str
    item_title: str
    max_views: int | None
    policy_marker: str
    recipients: tuple[str, ...]
    revision: str
    single_view: bool
    vault_id: str
    vault_title: str


@dataclass(frozen=True, slots=True)
class Tty:
    """A person at a real terminal: show text, read a line, read a line without echo."""

    ask: Callable[[str], str]
    ask_hidden: Callable[[str], str]
    write: Callable[[str], None]


def auth_mode(config: BlumkinConfig) -> str:
    """Which sign-in a `secret` command would use: the service account wins over the desktop."""
    if os.environ.get(ENV_TOKEN, "").strip():
        return MODE_SERVICE_ACCOUNT
    if config.onepassword_account:
        return MODE_DESKTOP
    return MODE_NONE


def check_put_request(title: str, names: Sequence[str], category: str) -> list[str]:
    """Validate what `put` would write before anyone types a value; returns the field ids."""
    if not title.strip():
        raise SecretError(KIND_USAGE, "--title must not be empty.")
    if category not in CATEGORIES:
        raise SecretError(
            KIND_USAGE,
            "--category is not a known category (its text is not shown, in case it is a "
            f"value); use one of {', '.join(sorted(CATEGORIES))}.",
        )
    if not names:
        raise SecretError(KIND_USAGE, "At least one field is needed.")
    for name in names:
        if _FIELD_NAME.fullmatch(name) is None:
            raise SecretError(
                KIND_USAGE,
                "A field name is not allowed (its text is not shown, in case it is a value).",
                hint="Start with an ASCII letter; then ASCII letters, digits, space, '.', '_' "
                "or '-'.",
            )
    ids = [_field_id(name, category, index) for index, name in enumerate(names)]
    if len({name.lower() for name in names}) != len(names) or len(set(ids)) != len(ids):
        raise SecretError(
            KIND_USAGE,
            "Field names must be distinct, and must stay distinct once punctuation is dropped "
            "(`API token` and `API_token` collide).",
        )
    return ids


def check_share_request(
    recipients: Sequence[str], expires: str | None, *, anyone: bool
) -> tuple[list[str], str | None]:
    """Validate what `share` was asked for before any sign-in; the cleaned recipients and expiry.

    Refusals carry fixed text: nothing typed here is echoed back.
    """
    if expires is not None and expires not in SHARE_DURATIONS:
        raise SecretError(
            KIND_USAGE,
            "--expires is not one of the allowed durations (its text is not shown).",
            hint=f"Use one of {', '.join(SHARE_DURATIONS)}.",
        )
    cleaned = [item.strip() for item in recipients]
    if not all(is_email(item) for item in cleaned):
        raise SecretError(
            KIND_USAGE,
            "A --to value is not an email address (its text is not shown).",
            hint="Give each recipient as person@example.com.",
        )
    if anyone and cleaned:
        raise SecretError(KIND_USAGE, "--anyone means no recipients: do not combine it with --to.")
    if not anyone and not cleaned:
        raise SecretError(
            KIND_USAGE,
            "A share needs at least one --to recipient.",
            hint=(
                "Name who may open it, as --to person@example.com. A link anyone can open "
                "needs --anyone and a second confirmation."
            ),
        )
    return cleaned, expires


def check_vault_allowed(config: BlumkinConfig, vault: str) -> None:
    """Refuse a write to a vault the profile does not list (deny by default, exact match)."""
    if config.onepassword_vaults_error:
        raise SecretError(
            KIND_USAGE,
            f"Writing is refused: {config.onepassword_vaults_error}",
            hint="Fix `onepassword_vaults` in config.toml, for example "
            '`onepassword_vaults = ["Engineering"]`.',
        )
    if not config.onepassword_vaults:
        raise SecretError(
            KIND_USAGE,
            "No 1Password vault is allowed for writing in this profile.",
            hint=(
                "Name the vaults `secret put` may write to in config.toml, for example "
                '`onepassword_vaults = ["Engineering"]`, under the profile.'
            ),
        )
    if vault not in config.onepassword_vaults:
        raise SecretError(
            KIND_USAGE,
            f"The vault {vault!r} is not in this profile's onepassword_vaults.",
            hint=(
                "Add it to `onepassword_vaults` in config.toml (spelled exactly as in the "
                "command, a title or an id) if blumkin may write to it."
            ),
        )


def collect_put_values(
    tty: Tty, *, vault: str, title: str, category: str, names: Sequence[str]
) -> list[tuple[str, str]]:
    """Show what will be written, ask ``y`` or ``yes``, then read each value without echo, twice.

    Nothing printed here contains a value. Enter, ``n`` or an unclear answer ends it.
    """
    _show_put_plan(tty, vault=vault, title=title, category=category, names=names)
    if not dialog.confirm(tty.ask, "Create this item?", default=False):
        raise SecretError(KIND_ABORTED, "Not confirmed, so nothing was written.")
    values: list[tuple[str, str]] = []
    for name in names:
        first = tty.ask_hidden(f"Value for {name} (hidden): ")
        if not first.strip():
            raise SecretError(KIND_USAGE, "A field value must not be empty.")
        if tty.ask_hidden(f"Value for {name} again: ") != first:
            raise SecretError(KIND_USAGE, "The two entries differ, so nothing was written.")
        values.append((name, first))
    return values


def confirm_put_file(
    tty: Tty, *, vault: str, title: str, category: str, file: SecretFile
) -> list[tuple[str, str]]:
    """Show what the file would create (names only), ask ``y`` or ``yes``; the file's fields.

    The values were read from the file already and are never printed or asked for again.
    """
    _show_put_plan(
        tty,
        vault=vault,
        title=title,
        category=category,
        names=file.names,
        source="the file you named (not shown)",
    )
    if not dialog.confirm(tty.ask, "Create this item?", default=False):
        raise SecretError(KIND_ABORTED, "Not confirmed, so nothing was written.")
    return list(file.fields)


def confirm_share(tty: Tty, plan: SharePlan) -> None:
    """Show what will be shared, and ask (and for ``--anyone`` require a typed second answer).

    Nothing shown is an item value. A bare Enter is no, and ``--anyone`` needs the word typed.
    """
    if plan.single_view:
        views = "once per recipient" + (" (the account's limit)" if plan.max_views == 1 else "")
    elif plan.max_views is not None:
        views = f"at most {plan.max_views} times (the account's limit)"
    else:
        views = "any number of times"
    recipients: Row = (
        ("recipients", "ANYONE who has the link", "danger")
        if plan.anyone
        else (
            "recipients",
            f"{', '.join(plan.recipients)} (each must verify their email)",
        )
    )
    tty.write("")
    for line in dialog.summary_lines(
        "About to create a share link for an existing 1Password item:",
        [
            ("vault", f"{plan.vault_title} (id {plan.vault_id})"),
            ("item", f"{plan.item_title} (id {plan.item_id})"),
            recipients,
            ("expires", str(plan.expires)),
            ("view", views),
        ],
        tone="danger" if plan.anyone else "warn",
    ):
        tty.write(line)
    if not dialog.confirm(tty.ask, "Create the link?", default=False):
        raise SecretError(KIND_ABORTED, "Not confirmed, so no link was created.")
    if plan.anyone and not dialog.confirm_typed(
        tty.ask, "anyone", "Anyone with the link can open it. Type anyone to confirm"
    ):
        raise SecretError(KIND_ABORTED, "Not confirmed, so no link was created.")


def consume_secret_file(file: SecretFile) -> Consumed:
    """Overwrite the file with zeros and delete it; what became of it.

    Overwriting is best effort: on APFS and SSDs the old bytes may survive elsewhere on disk.
    The file is opened once for writing; on that same descriptor its device, inode, link count
    and SHA-256 are checked against what was read, and only then is it overwritten. What is left
    is a small window: a process that edits the file in place between that read and the write
    (microseconds) would have its edit zeroed, and a path swapped between the final check and
    the delete would lose the swapped file. A file that is no longer what was read is left alone
    and reported as changed, because it is not what was stored.
    """
    try:
        fd = os.open(file.path, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return Consumed(CONSUMED_MISSING, _MISSING)
    except OSError:
        # A read-only file (mode 0400) cannot be overwritten; the folder may still let it go.
        if not _still_the_file(file):
            return Consumed(CONSUMED_CHANGED, _CHANGED)
        zeroed = False
    else:
        try:
            if not _holds_what_was_read(fd, file):
                return Consumed(CONSUMED_CHANGED, _CHANGED)
            zeroed = True
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                remaining = os.fstat(fd).st_size
                while remaining > 0:
                    written = os.write(fd, bytes(min(remaining, 1 << 16)))
                    if written <= 0:
                        raise OSError(errno.EIO, "no progress")
                    remaining -= written
                os.fsync(fd)
            except OSError:
                zeroed = False
        finally:
            if not _close(fd):
                zeroed = False  # the close reported an error: the overwrite may not be durable
    try:
        current = os.lstat(file.path)
        if (current.st_dev, current.st_ino) != file.identity:
            return Consumed(CONSUMED_CHANGED, _CHANGED)
        os.unlink(file.path)
    except FileNotFoundError:
        return Consumed(CONSUMED_MISSING, _MISSING)
    except OSError:
        return Consumed(CONSUMED_LEFT, "could not be deleted")
    if not zeroed:
        return Consumed(
            CONSUMED_UNZEROED, "was deleted but could not be overwritten with zeros first"
        )
    return Consumed(CONSUMED_DELETED, "was overwritten with zeros and deleted")


def copy_reference(
    config: BlumkinConfig,
    reference: str,
    board: Pasteboard,
    *,
    clear_after: int = CLEAR_AFTER_DEFAULT,
    factory: ClientFactory | None = None,
) -> str:
    """Put one secret on the pasteboard, concealed, and schedule its clearing; the field label.

    The value is resolved in memory, goes to the pasteboard and is dropped. The helper that
    clears it afterwards is told only the change count, so it never clobbers something copied
    later. If the helper cannot be started the pasteboard is cleared at once.
    """
    if not CLEAR_AFTER_MIN <= clear_after <= CLEAR_AFTER_MAX:
        raise SecretError(
            KIND_USAGE,
            f"--clear-after must be {CLEAR_AFTER_MIN} to {CLEAR_AFTER_MAX} seconds.",
        )
    parse_reference(reference)
    label = reference.strip().split("?")[0].rstrip("/").rsplit("/", 1)[-1]
    values = run_sync(resolve_references(config, {"VALUE": reference}, factory=factory))
    try:
        count = board.write_concealed(values.pop("VALUE"))
    except KeyboardInterrupt:
        values.clear()
        # Whether the write happened is unknown, so clearing could erase something else: warn.
        raise _interrupted(FAILED) from None
    values.clear()
    if count == WRITE_FAILED:
        raise SecretError(
            KIND_FAILED,
            "The clipboard did not accept the value, so nothing was copied.",
            hint="Another app may have used the clipboard at the same moment; retry.",
        )
    if count == WRITE_NOT_STARTED:
        raise SecretError(
            KIND_FAILED,
            "Could not start the tool that writes the clipboard, so nothing was copied.",
        )
    if count < 0:
        # The write may have happened, but it cannot be tied to a change count, and clearing
        # blind could erase something the user copied since: warn instead.
        raise SecretError(
            KIND_FAILED,
            "Could not confirm the clipboard write. The clipboard may hold the secret, so "
            "clear it yourself now.",
        )
    try:
        board.clear_if_unchanged(count, wait=False, seconds=clear_after)
    except KeyboardInterrupt:
        raise _interrupted(_cleared_now(board, count)) from None
    except OSError, subprocess.SubprocessError:
        cleared = _cleared_now(board, count)
        raise SecretError(
            KIND_FAILED,
            "The helper that clears the clipboard did not confirm it started, so "
            + {
                CLEARED: "the clipboard was cleared at once.",
                KEPT: "the clipboard was left alone because something newer was copied.",
            }.get(cleared, "clear the clipboard yourself now."),
        ) from None
    return label


async def create_share(
    config: BlumkinConfig,
    vault: str,
    plan: SharePlan,
    *,
    deadline: float | None = None,
    factory: ClientFactory | None = None,
) -> str:
    """Create the link for exactly the plan the person confirmed, and return it.

    ``deadline`` is a `time.monotonic()` instant: if it has passed by the moment the request would
    be sent, nothing is sent (a slow item read must not start a request nobody is waiting for).

    The vault and item are addressed by the confirmed ids, and the policy, expiry, view limit and
    recipients are derived again: if anything differs from what was confirmed nothing is created.
    The item is read in memory only (the SDK needs it), and its values and notes are scrubbed
    from any error text.
    """
    check_vault_allowed(config, vault)
    client = await _client(config, factory)
    scrub: list[str] = []
    creating = False
    try:
        try:
            again, policy, valid = await _share_prepare(
                client,
                plan.vault_id,
                plan.item_id,
                plan.addresses,
                plan.asked_expires,
                anyone=plan.anyone,
                single_view=plan.single_view,
            )
        except SecretError as changed:
            if changed.kind != KIND_USAGE:
                raise
            # What was confirmed is no longer allowed or no longer there: say so, not why.
            raise SecretError(
                KIND_ABORTED,
                "The vault, item, policy or recipients changed while you were confirming, so no "
                "link was created.",
                hint="Run the command again to see and confirm what it would do now.",
            ) from None
        if again != plan:
            raise SecretError(
                KIND_ABORTED,
                "The vault, item, policy or recipients changed while you were confirming, so no "
                "link was created.",
                hint="Run the command again to see and confirm what it would do now.",
            )
        sdk = _sdk_types()
        try:
            full = await asyncio.wait_for(
                client.items.get(plan.vault_id, plan.item_id), TIMEOUT_SECONDS
            )
        except Exception as exc:
            # Decoding the item can fail before any value is known to scrub, and an error that
            # merely looks like a connection problem can still quote one: never show SDK text.
            raise _item_read_error(exc) from None
        scrub = [
            str(f.value) for f in (getattr(full, "fields", None) or []) if getattr(f, "value", None)
        ]
        if _revision(full) != plan.revision:
            raise SecretError(
                KIND_ABORTED,
                "The item changed while you were confirming, so no link was created.",
                hint="Run the command again to see and confirm what it would do now.",
            )
        notes = getattr(full, "notes", None)
        if notes:
            scrub.append(str(notes))
        params = sdk.ItemShareParams(
            recipients=None if plan.anyone else valid,
            expire_after=sdk.ItemShareDuration(SHARE_DURATIONS[plan.expires]),
            one_time_only=plan.single_view,
        )
        if deadline is not None and time.monotonic() >= deadline:
            raise SecretError(
                KIND_FAILED,
                "1Password did not answer in time, so no link was created.",
                hint="Unlock the 1Password desktop app (or check the network), then retry.",
            )
        creating = True
        link = await asyncio.wait_for(
            client.items.shares.create(full, policy, params), TIMEOUT_SECONDS
        )
    except SecretError:
        raise
    except Exception as exc:
        raise _share_error(exc, scrub, creating=creating) from None
    return str(link)


def disable_core_dumps() -> None:
    """Best effort: a crash must not write a core file that holds a value."""
    try:
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    except OSError, ValueError:
        pass


def integration_version(full: str) -> str:
    """The version to tell the SDK: leading numeric dotted part only, digits and dots, <= 20.

    The SDK rejects a version that is long or has a character outside a small set, and blumkin's
    display version can carry a dev marker (`+dev.<sha>.<date>`) or `(<commit>)`.
    """
    found = re.match(r"\d+(?:\.\d+)*", full.strip())
    clean = found.group(0)[:20].rstrip(".") if found else ""
    return clean or INTEGRATION_FALLBACK_VERSION


def is_email(text: str) -> bool:
    """Whether ``text`` looks like an email address (so it is safe to repeat in a hint).

    A bounded, linear check (no backtracking pattern): the SDK's own validation stays the
    authority, this only keeps a typo or a pasted value out of the hint and the request.
    """
    address = text.strip()
    if not 3 <= len(address) <= EMAIL_MAX_LENGTH or any(c.isspace() for c in address):
        return False
    if "://" in address or any(c in address for c in "/\\:;,<>()[]{}\"'`"):
        return False  # a pasted URI or connection string, not an address
    local, at, domain = address.partition("@")
    if not at or not local or "@" in domain:
        return False
    labels = domain.split(".")
    return len(labels) >= 2 and all(labels)


def is_field_name(name: str) -> bool:
    """Whether ``name`` is an allowed field label (so it is safe to repeat in a hint)."""
    return _FIELD_NAME.fullmatch(name) is not None


def is_macos() -> bool:
    """Whether the clipboard commands can work here (they use the macOS pasteboard)."""
    return sys.platform == "darwin"


async def list_items(
    config: BlumkinConfig, vault: str, *, factory: ClientFactory | None = None
) -> list[dict[str, str]]:
    """Titles, ids and categories of the items in one vault. Never a value."""
    client = await _client(config, factory)
    try:
        vault_id, _ = await _resolve_vault(client, vault)
        overviews = await asyncio.wait_for(client.items.list(vault_id), TIMEOUT_SECONDS)
    except SecretError:
        raise
    except Exception as exc:
        raise _classify(exc, scrub=()) from None
    return [
        {"category": _text(o.category), "id": str(o.id), "title": str(o.title)} for o in overviews
    ]


def parse_env_spec(spec: str) -> tuple[str, str]:
    """``NAME=op://vault/item/field`` into the variable name and the reference."""
    name, separator, reference = spec.partition("=")
    if not separator or _ENV_NAME.match(name) is None:
        raise SecretError(
            KIND_USAGE,
            "--env takes NAME=op://vault/item/field.",
            hint="NAME is letters, digits and underscores, and does not start with a digit.",
        )
    if name == ENV_TOKEN:
        raise SecretError(KIND_USAGE, f"{ENV_TOKEN} is blumkin's own sign-in and cannot be set.")
    parse_reference(reference)
    return name, reference


def parse_reference(reference: str) -> str:
    """The vault segment of a secret reference, or a usage error for anything malformed."""
    match = _REFERENCE.match(reference.strip())
    if match is None:
        raise SecretError(
            KIND_USAGE,
            "Not a 1Password secret reference.",
            hint="Use op://<vault>/<item>/<field>, or op://<vault>/<item>/<section>/<field>.",
        )
    return match.group(1)


async def prepare_share(
    config: BlumkinConfig,
    vault: str,
    item: str,
    recipients: Sequence[str],
    expires: str | None,
    *,
    anyone: bool,
    single_view: bool,
    factory: ClientFactory | None = None,
) -> SharePlan:
    """Resolve the vault and item and check the account policy, before anyone is asked anything."""
    check_vault_allowed(config, vault)
    client = await _client(config, factory)
    try:
        plan, _, _ = await _share_prepare(
            client, vault, item, recipients, expires, anyone=anyone, single_view=single_view
        )
    except SecretError:
        raise
    except Exception as exc:
        raise _share_error(exc, []) from None
    return plan


async def put_secret(
    config: BlumkinConfig,
    vault: str,
    title: str,
    fields: Sequence[tuple[str, str]],
    *,
    category: str = DEFAULT_CATEGORY,
    confirmed_vault_id: str | None = None,
    factory: ClientFactory | None = None,
) -> PutResult:
    """Create one NEW item in ``vault`` whose fields are all concealed. Never overwrites.

    With ``confirmed_vault_id`` the vault must still resolve to that id (the one the person
    confirmed), otherwise nothing is written.
    """
    check_vault_allowed(config, vault)
    names = [name for name, _ in fields]
    ids = check_put_request(title, names, category)
    scrub = tuple(value for _, value in fields)
    client = await _client(config, factory)
    sdk = _sdk_types()
    try:
        vault_id, vault_title = await _resolve_vault(client, vault)
        if confirmed_vault_id is not None and vault_id != confirmed_vault_id:
            raise SecretError(
                KIND_USAGE,
                "The vault now resolves to a different one than the one confirmed, so nothing "
                "was written.",
                hint="Run the command again and check the vault shown before typing yes.",
            )
        existing = await asyncio.wait_for(client.items.list(vault_id), TIMEOUT_SECONDS)
    except SecretError:
        raise
    except Exception as exc:
        raise _classify(exc, scrub=scrub) from None
    if any(str(overview.title) == title.strip() for overview in existing):
        raise SecretError(
            KIND_USAGE,
            f"The vault already has an item titled {title.strip()!r}; blumkin never overwrites.",
            hint="Pick another title, or change the existing item in 1Password itself.",
        )
    params = sdk.ItemCreateParams(
        category=sdk.ItemCategory(CATEGORIES[category]),
        vault_id=vault_id,
        title=title.strip(),
        fields=[
            sdk.ItemField(
                id=field_id,
                title=name,
                field_type=sdk.ItemFieldType.CONCEALED,
                value=value,
            )
            for field_id, (name, value) in zip(ids, fields, strict=True)
        ],
    )
    try:
        item = await asyncio.wait_for(client.items.create(params), TIMEOUT_SECONDS)
    except Exception as exc:
        raise _classify(exc, scrub=scrub, wrote=True) from None
    return PutResult(
        category=category,
        fields=tuple(names),
        item_id=str(item.id),
        title=str(item.title),
        vault=vault_title,
        vault_id=vault_id,
    )


def read_secret_file(path: str) -> SecretFile:
    """Check ``path`` and read it as a JSON object of field name to value.

    Every refusal comes before anything is sent and carries fixed text: no part of the file
    (a name, a value, a parse message) is ever shown, only a position.
    """
    # Not os.path.abspath: it would collapse `..` before a symlink before it is resolved.
    target = os.path.expanduser(path)
    if not os.path.isabs(target):
        try:
            target = os.path.join(os.getcwd(), target)
        except OSError:
            raise SecretError(
                KIND_USAGE,
                "The working directory is gone, so a relative --from-file path cannot be used.",
                hint="Change to an existing directory, or give the file's absolute path.",
            ) from None
    try:
        fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            raise SecretError(KIND_USAGE, "The --from-file path does not exist.") from None
        if exc.errno == errno.ELOOP:
            raise SecretError(
                KIND_USAGE, "The --from-file path is a symbolic link, which is refused."
            ) from None
        raise SecretError(KIND_USAGE, "The --from-file path could not be opened.") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise SecretError(
                KIND_USAGE,
                "The --from-file path is not a regular file (pipes and devices are refused).",
            )
        if info.st_uid != os.getuid():
            raise SecretError(
                KIND_USAGE, "The --from-file file is not owned by you, so it is refused."
            )
        if info.st_nlink != 1:
            raise SecretError(
                KIND_USAGE,
                "The --from-file file has more than one name (a hard link), so it is refused: "
                "wiping it would also wipe the other name.",
            )
        if _has_acl(target):
            raise SecretError(
                KIND_USAGE,
                "The --from-file file has an access control list, which could give other "
                "users access beyond its mode (or it could not be checked), so it is refused.",
                hint="Remove it first (on macOS: chmod -N <file>), or make a new file.",
            )
        if info.st_mode & 0o177:
            raise SecretError(
                KIND_USAGE,
                "The --from-file file allows more than owner read and write (group or other "
                "access, or an execute bit), so it is refused.",
                hint="Make it private first: chmod 600 <file>.",
            )
        if info.st_size > FILE_MAX_BYTES:
            raise SecretError(
                KIND_USAGE, f"The --from-file file is larger than {FILE_MAX_BYTES} bytes."
            )
        folder = os.path.realpath(os.path.dirname(target))
        folder_info = os.stat(folder)
        if folder_info.st_uid != os.getuid():
            problem = "is not owned by you"
        elif folder_info.st_mode & 0o022:
            problem = "others can write to (its mode allows group or other write)"
        elif _has_acl(folder):
            # `_has_acl` also says yes when `ls` could not be asked: refuse, and say so.
            problem = (
                "has an access control list that could let others write to it "
                "(or it could not be checked)"
            )
        else:
            problem = ""
        if problem:
            raise SecretError(
                KIND_USAGE,
                f"The --from-file file is in a folder that {problem}, so it is refused.",
                hint="Keep it in a folder you own that only you can write to: create one "
                "first, for example mkdir -m 700 ~/handover.",
            )
        if _in_git_tree(folder):
            raise SecretError(
                KIND_USAGE,
                "The --from-file file is inside a git work tree, where it could be committed.",
                hint="Keep it outside every repository, for example in a new folder under /tmp.",
            )
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, FILE_MAX_BYTES + 1 - total)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > FILE_MAX_BYTES:
                raise SecretError(
                    KIND_USAGE, f"The --from-file file is larger than {FILE_MAX_BYTES} bytes."
                )
        identity = (info.st_dev, info.st_ino)
    except OSError:
        raise SecretError(KIND_USAGE, "The --from-file file could not be read.") from None
    finally:
        _close(fd)  # a read-only descriptor: a failed close must not replace a refusal
    try:
        parsed = json.loads(b"".join(chunks).decode("utf-8"), object_pairs_hook=_unique_pairs)
    except SecretError:
        raise
    except UnicodeDecodeError:
        raise SecretError(KIND_USAGE, "The --from-file file is not UTF-8 text.") from None
    except json.JSONDecodeError as exc:
        raise SecretError(
            KIND_USAGE,
            f"The --from-file file is not valid JSON (line {exc.lineno}, column {exc.colno}).",
            hint='It must look like {"password": "..."}: one object of field name to value.',
        ) from None
    except RecursionError, ValueError:
        raise SecretError(KIND_USAGE, "The --from-file file is not valid JSON.") from None
    if not isinstance(parsed, dict) or not parsed:
        raise SecretError(
            KIND_USAGE,
            "The --from-file file must hold one JSON object with at least one field.",
            hint='It must look like {"password": "..."}: one object of field name to value.',
        )
    if len(parsed) > FILE_MAX_FIELDS:
        raise SecretError(
            KIND_USAGE, f"The --from-file file has more than {FILE_MAX_FIELDS} fields."
        )
    for value in parsed.values():
        if not isinstance(value, str):
            raise SecretError(KIND_USAGE, "Every value in the --from-file file must be a string.")
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            raise SecretError(
                KIND_USAGE,
                "A value in the --from-file file is not valid text (a lone surrogate escape).",
            ) from None
        if not value.strip():
            raise SecretError(KIND_USAGE, "A field value in the --from-file file is empty.")
    return SecretFile(
        digest=hashlib.sha256(b"".join(chunks)).hexdigest(),
        fields=tuple((str(name), str(value)) for name, value in parsed.items()),
        identity=identity,
        path=target,
    )


def real_tty(*, needs_stderr: bool = True) -> Tty | None:
    """The person at this terminal, or ``None`` when stdin or stdout is not a real terminal.

    By default stderr must be a terminal too, because the plan and the prompts are written
    there (`put`, `share`). A command that never prompts (`copy`, or the check that the terminal
    is still there after a link was made) passes ``needs_stderr=False`` and leaves stderr free
    to be redirected.
    """
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return None
    if needs_stderr and not sys.stderr.isatty():
        return None

    def ask_hidden(prompt: str) -> str:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            try:
                return getpass.getpass(prompt, stream=sys.stderr)
            except getpass.GetPassWarning:
                raise SecretError(
                    KIND_HUMAN_REQUIRED,
                    "This terminal cannot hide what is typed, so no value was read.",
                ) from None

    def ask(prompt: str) -> str:
        sys.stderr.write(prompt)
        sys.stderr.flush()
        return sys.stdin.readline().rstrip("\n")

    def write(text: str) -> None:
        print(text, file=sys.stderr)

    return Tty(ask=ask, ask_hidden=ask_hidden, write=write)


async def resolve_put_vault(
    config: BlumkinConfig, vault: str, *, factory: ClientFactory | None = None
) -> tuple[str, str]:
    """The id and title of the vault a `put` would write to, before anyone types a value.

    Refuses an unknown or ambiguous vault (the ids are named) so no secret is typed for nothing.
    """
    check_vault_allowed(config, vault)
    client = await _client(config, factory)
    try:
        return await _resolve_vault(client, vault)
    except SecretError:
        raise
    except Exception as exc:
        raise _classify(exc, scrub=()) from None


async def resolve_references(
    config: BlumkinConfig,
    references: Mapping[str, str],
    *,
    factory: ClientFactory | None = None,
) -> dict[str, str]:
    """Resolve each ``op://`` reference to its value, in memory, keyed by environment name."""
    for reference in references.values():
        parse_reference(reference)
    client = await _client(config, factory)
    resolved: dict[str, str] = {}
    for name, reference in references.items():
        try:
            resolved[name] = str(
                await asyncio.wait_for(client.secrets.resolve(reference), TIMEOUT_SECONDS)
            )
        except Exception as exc:
            raise _classify(exc, scrub=()) from None
    return resolved


def run_child(
    argv: Sequence[str],
    secrets: Mapping[str, str],
    *,
    base_env: Mapping[str, str],
    stdout: BinaryIO,
    stderr: BinaryIO,
) -> int:
    """Run ``argv`` with ``secrets`` in its environment and mask them in everything it prints.

    A value is put only in the child's environment: never in its arguments, never in a file.
    blumkin's own sign-in token is not passed on. The child's stdout and stderr are piped
    through a `Masker` each, so nothing it prints carries a value to the terminal or an agent.
    Returns the child's exit status (128 plus the signal number when it was killed).
    """
    environment = {key: value for key, value in base_env.items() if key != ENV_TOKEN}
    environment.update(secrets)
    values = list(secrets.values())
    try:
        child = subprocess.Popen(
            list(argv),
            env=environment,
            stderr=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )
    except OSError as exc:
        raise SecretError(
            KIND_NOT_FOUND if isinstance(exc, FileNotFoundError) else KIND_FAILED,
            f"Could not start {argv[0]!r}: {exc.strerror or type(exc).__name__}.",
            hint="Check that the command exists and is executable (use a full path if unsure).",
        ) from None
    finally:
        environment.clear()
    assert child.stdout is not None and child.stderr is not None
    cutoff = threading.Event()
    dropped = threading.Event()
    pumps = [
        threading.Thread(
            target=_pump,
            args=(child.stdout, stdout, Masker(values), cutoff, dropped),
            daemon=True,
        ),
        threading.Thread(
            target=_pump,
            args=(child.stderr, stderr, Masker(values), cutoff, dropped),
            daemon=True,
        ),
    ]
    values.clear()
    for pump in pumps:
        pump.start()
    try:
        status = child.wait()
    except KeyboardInterrupt:
        child.terminate()
        try:
            status = child.wait(TERMINATE_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            child.kill()
            status = child.wait()
    # A descendant that keeps the pipe open must not keep us here: give the readers a short grace
    # to drain what the command wrote, then return its exit status (the readers are daemons).
    deadline = time.monotonic() + PUMP_GRACE_SECONDS
    try:
        for pump in pumps:
            pump.join(max(0.0, deadline - time.monotonic()))
    except KeyboardInterrupt:
        pass
    cutoff.set()
    if dropped.is_set() or any(pump.is_alive() for pump in pumps):
        # A reader is still busy at the cutoff (a slow consumer, or a descendant holding the
        # pipe): say so instead of returning a clean status over possibly missing output.
        try:
            stderr.write(b"[blumkin: some of the command's output may be missing]\n")
            stderr.flush()
        except OSError, ValueError:
            pass
    return status if status >= 0 else 128 - status


def run_sync(
    awaitable: Awaitable[_T],
    *,
    link: bool = False,
    timeout: float | None = None,
    wrote: bool = False,
) -> _T:
    """Run one SDK coroutine to completion from the synchronous CLI, within a hard time limit.

    The SDK's native calls can block the event loop, so the per-call ``asyncio`` timeouts alone
    cannot be trusted to fire. The coroutine therefore runs in a daemon thread that is abandoned
    after ``HARD_TIMEOUT_SECONDS``, which lets the process exit instead of hanging. ``wrote`` marks
    a write, whose timeout leaves the outcome unknown; ``link`` says that write was a share link.
    """
    outcome: list[tuple[bool, Any]] = []

    async def _run() -> _T:
        return await awaitable

    def _work() -> None:
        try:
            outcome.append((True, asyncio.run(_run())))
        except BaseException as exc:
            outcome.append((False, exc))

    thread = threading.Thread(target=_work, name="blumkin-onepassword", daemon=True)
    thread.start()
    try:
        thread.join(HARD_TIMEOUT_SECONDS if timeout is None else timeout)
    except KeyboardInterrupt:
        if wrote and link:
            raise SecretError(
                KIND_ABORTED,
                "Interrupted, so a link may or may not have been created.",
                hint=_unknown_link().hint,
            ) from None
        if wrote:
            # The worker may still create the item: the same unknown outcome as a timeout.
            raise SecretError(
                KIND_ABORTED,
                "Interrupted, so the item may or may not have been created.",
                hint=(
                    "Run `blumkin secret list --vault <vault>` and look for the title before "
                    "retrying: a retry could create a duplicate."
                ),
            ) from None
        raise
    if not outcome:
        if wrote and link:
            raise _unknown_link()
        raise _classify(TimeoutError(), scrub=(), wrote=wrote)
    succeeded, payload = outcome[0]
    if succeeded:
        return payload
    raise payload


_CHANGED = "is no longer what was read (it changed), so it was left alone"
_CLEAR_SCRIPT = """
ObjC.import('AppKit');
ObjC.import('Foundation');
function run(argv) {
  if (argv[3] === 'ack') {
    $.NSFileHandle.fileHandleWithStandardOutput.writeData($('ready\\n').dataUsingEncoding($.NSUTF8StringEncoding));
  }
  $.NSThread.sleepForTimeInterval(Number(argv[2]));
  var pb = argv[0] === 'general' ? $.NSPasteboard.generalPasteboard
                                 : $.NSPasteboard.pasteboardWithName(argv[0]);
  if (argv[1] === '*' || Number(pb.changeCount) === Number(argv[1])) {
    pb.clearContents; return 'cleared';
  }
  return 'kept';
}
"""
_SESSION_ERRORS = frozenset(
    {"AuthExpiredException", "DesktopSessionExpiredException", "RateLimitExceededException"}
)
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_FIELD_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9 _.-]{0,63}$")
_MISSING = "is no longer at that path (if it was renamed, the renamed file still holds the values)"
_REFERENCE = re.compile(r"^op://([^/?#]+)/([^/?#]+)/([^/?#]+)(?:/([^/?#]+))?(?:\?[^#]*)?$")
_T = TypeVar("_T")
_WRITE_SCRIPT = """
ObjC.import('AppKit');
function run(argv) {
  var pb = argv[0] === 'general' ? $.NSPasteboard.generalPasteboard
                                 : $.NSPasteboard.pasteboardWithName(argv[0]);
  var data = $.NSFileHandle.fileHandleWithStandardInput.readDataToEndOfFile;
  var text = $.NSString.alloc.initWithDataEncoding(data, $.NSUTF8StringEncoding);
  var count = Number(pb.clearContents);
  // One item with the text and both markers, published by one call: no reader can see the
  // text on the pasteboard before the markers are there.
  var item = $.NSPasteboardItem.alloc.init;
  var ok = item.setStringForType(text, 'public.utf8-plain-text')
    && item.setDataForType($.NSData.data, 'org.nspasteboard.ConcealedType')
    && item.setDataForType($.NSData.data, 'org.nspasteboard.TransientType')
    && pb.writeObjects($.NSArray.arrayWithObject(item));
  if (!ok) {
    if (Number(pb.changeCount) === count) pb.clearContents;
    return 'failed';
  }
  return String(count);
}
"""


def _classify(exc: Exception, *, scrub: Sequence[str], wrote: bool = False) -> SecretError:
    """Turn an SDK or timeout failure into a `SecretError` whose text holds no secret value.

    ``wrote`` marks a failure while creating an item: a timeout then leaves it unknown whether
    the item exists, so the hint says to look before retrying instead of risking a duplicate.
    """
    if isinstance(exc, TimeoutError):
        if wrote:
            return SecretError(
                KIND_FAILED,
                "1Password did not answer in time, so the item may or may not have been created.",
                hint=(
                    "Run `blumkin secret list --vault <vault>` and look for the title before "
                    "retrying: a retry could create a duplicate."
                ),
            )
        return SecretError(
            KIND_FAILED,
            "1Password did not answer in time.",
            hint="Unlock the 1Password desktop app (or check the network), then retry.",
        )
    name = type(exc).__name__
    if name in {"AuthExpiredException", "DesktopSessionExpiredException"}:
        return SecretError(
            KIND_AUTH,
            "The 1Password session expired or is locked.",
            hint="Unlock or sign in to the 1Password desktop app, then retry.",
        )
    if name == "RateLimitExceededException":
        return SecretError(KIND_FAILED, "1Password rate limit reached; retry later.")
    text = _scrubbed(str(exc), scrub) or name
    lowered = text.lower()
    if isinstance(exc, FileNotFoundError) or "desktop application not found" in lowered:
        return SecretError(
            KIND_AUTH,
            "The 1Password desktop app was not found on this machine.",
            hint=(
                "Install the 1Password desktop app and sign in, turn on Settings > Developer > "
                "SDK integration there, or set OP_SERVICE_ACCOUNT_TOKEN for a service account."
            ),
        )
    if "not found" in lowered or "could not find" in lowered or "no item" in lowered:
        return SecretError(
            KIND_NOT_FOUND,
            text,
            hint="Check the vault, item and field names: `blumkin secret list --vault VAULT`.",
        )
    return SecretError(KIND_FAILED, text)


def _cleared_now(board: Pasteboard, count: int | None) -> str:
    """Clear the pasteboard now: CLEARED, KEPT (something newer was left alone) or FAILED."""
    try:
        return CLEARED if board.clear_if_unchanged(count, wait=True) else KEPT
    except OSError, subprocess.SubprocessError:
        return FAILED


def _describe_recipient(recipient: Any) -> str:
    """A validated recipient as shown to the person: an exact email, or a whole domain."""
    inner = getattr(recipient, "parameters", None)
    email = getattr(inner, "email", None)
    if email:
        return str(email)
    domain = getattr(inner, "domain", None)
    return f"everyone at {domain}" if domain else "a recipient"


async def _client(config: BlumkinConfig, factory: ClientFactory | None) -> Any:
    if factory is not None:
        return await factory(config)
    return await _connect(config)


def _close(fd: int) -> bool:
    """Close ``fd``; whether it worked (close can report a deferred I/O error, never retried)."""
    try:
        os.close(fd)
    except OSError:
        return False
    return True


async def _connect(config: BlumkinConfig) -> Any:
    """Authenticate with the SDK: the service account token, else the desktop app."""
    try:
        from onepassword.client import Client
        from onepassword.defaults import DesktopAuth
    except ImportError:
        raise SecretError(
            KIND_UNAVAILABLE,
            "The 1Password SDK is not installed.",
            hint=missing_extra_hint("onepassword", needs="`secret`"),
        ) from None
    mode = auth_mode(config)
    if mode == MODE_NONE:
        raise SecretError(
            KIND_AUTH,
            "No 1Password sign-in is configured.",
            hint=(
                f"Set {ENV_TOKEN} for a service account, or set `onepassword_account` in "
                "config.toml (the name of your account in the 1Password desktop app)."
            ),
        )
    auth: Any = (
        os.environ[ENV_TOKEN].strip()
        if mode == MODE_SERVICE_ACCOUNT
        else DesktopAuth(config.onepassword_account)
    )
    try:
        client = await asyncio.wait_for(
            Client.authenticate(
                auth=auth,
                integration_name=INTEGRATION_NAME,
                integration_version=integration_version(build_version()),
            ),
            TIMEOUT_SECONDS,
        )
        _quiet_teardown(client)
        return client
    except Exception as exc:
        token = os.environ.get(ENV_TOKEN, "")
        raise _classify(exc, scrub=(token, token.strip())) from None


def _field_id(name: str, category: str, index: int) -> str:
    """A stable field id: the built-in ``password`` for a lone password field, else a slug."""
    if category == DEFAULT_CATEGORY and index == 0 and name.lower() == DEFAULT_FIELD:
        return DEFAULT_FIELD
    slug = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")
    return slug or f"field_{index}"


def _has_acl(path: str) -> bool:
    """Whether ``path`` carries an access control list that could give someone else access.

    Python has no ACL API, so ``ls`` is asked. On macOS ``ls -lde`` prints each ACL entry on its
    own line (``0: user:...``); the trailing ``+`` of ``ls -l`` is not used there because a file
    with extended attributes shows ``@`` instead and would hide an ACL. Elsewhere the ``+`` is
    the marker. Unable to ask counts as an ACL: refuse, not guess.

    On macOS an entry that only takes rights away (``deny``) cannot give anyone access, so a list
    of deny entries alone is accepted: the home folder, Downloads and Documents carry
    ``group:everyone deny delete`` by default (#981). An entry that is not clearly a ``deny`` one
    is counted, so a line this cannot parse refuses.
    """
    macos = sys.platform == "darwin"
    try:
        done = subprocess.run(
            ["/bin/ls", "-lde" if macos else "-ld", "--", path],
            capture_output=True,
            check=False,
            timeout=5,
        )
    except OSError, subprocess.SubprocessError:
        return True
    # Bytes, decoded without ever failing: a file name that is not UTF-8 must not stop the check.
    lines = done.stdout.decode("utf-8", errors="surrogateescape").splitlines()
    if done.returncode != 0 or not lines or not lines[0].strip():
        return True
    if macos:
        entries = [line for line in lines[1:] if re.match(r"^\s*\d+: ", line)]
        return any(not re.match(r"^\s*\d+: .+ deny \S+$", line) for line in entries)
    return lines[0].split(None, 1)[0].endswith("+")


def _holds_what_was_read(fd: int, file: SecretFile) -> bool:
    """Whether the open file is the one that was read: same device, inode, links and content."""
    try:
        info = os.fstat(fd)
        if (info.st_dev, info.st_ino) != file.identity or not stat.S_ISREG(info.st_mode):
            return False
        if info.st_nlink != 1 or info.st_size > FILE_MAX_BYTES:
            return False
        content = os.pread(fd, FILE_MAX_BYTES + 1, 0)
    except OSError:
        return False
    return hashlib.sha256(content).hexdigest() == file.digest


def _in_git_tree(folder: str) -> bool:
    """Whether ``folder`` or any parent holds a ``.git`` entry (a repository or a worktree)."""
    current = folder
    while True:
        if os.path.lexists(os.path.join(current, ".git")):
            return True
        parent = os.path.dirname(current)
        if parent == current:
            return False
        current = parent


def _interrupted(cleared: str) -> SecretError:
    """The error for Ctrl-C during `copy`: says whether the clipboard was cleared."""
    return SecretError(
        KIND_ABORTED,
        "Interrupted while copying: "
        + {
            CLEARED: "the clipboard was cleared.",
            KEPT: "the clipboard was left alone because something newer was copied.",
        }.get(cleared, "the clipboard may still hold the secret, so clear it yourself now."),
    )


def _pump(
    source: BinaryIO,
    sink: BinaryIO,
    masker: Masker,
    cutoff: threading.Event | None = None,
    dropped: threading.Event | None = None,
) -> None:
    """Copy a child's stream to ``sink`` through ``masker``, flushing as it goes."""
    open_sink = True

    def emit(data: bytes) -> None:
        nonlocal open_sink
        if data and open_sink and cutoff is not None and cutoff.is_set():
            if dropped is not None:
                dropped.set()
            return
        if data and open_sink:
            try:
                sink.write(data)
                sink.flush()
            except OSError, ValueError:
                open_sink = False  # the reader went away: keep draining so the child never blocks

    while chunk := os.read(source.fileno(), 65536):
        emit(masker.feed(chunk))
    emit(masker.finish())


def _quiet_teardown(client: Any) -> None:
    """Keep the SDK's release-at-exit from printing to stdout; say it on stderr, in fixed words.

    SDK 0.5.0 registers a finalizer that prints a failure to release its client on stdout,
    which would land after a JSON response or outside a `run` command's masked output.
    """
    finalizer = getattr(client, "_finalizer", None)
    info = finalizer.peek() if finalizer is not None else None
    if finalizer is None or not info:
        return
    _, func, args, kwargs = info
    finalizer.detach()

    def release() -> None:
        sink = io.StringIO()
        try:
            with contextlib.redirect_stdout(sink):
                func(*args, **(kwargs or {}))
        except Exception:
            sink.write("failed")
        if sink.getvalue():
            print("blumkin: the 1Password client did not shut down cleanly.", file=sys.stderr)

    atexit.register(release)


def _render(buffer: bytes, spans: Sequence[tuple[int, int]], cut: int, skip: int = 0) -> bytes:
    """``buffer[skip:cut]`` with each span that ends at or before ``cut`` replaced by the mask.

    The first ``skip`` bytes were already shown (masked); they only serve as matching context.
    """
    out = bytearray()
    position = skip
    for start, end in spans:
        if end > cut:
            break
        if end <= skip:
            continue
        out += buffer[position : max(start, position)]
        out += MASK
        position = end
    out += buffer[position:cut]
    return bytes(out)


async def _resolve_vault(client: Any, vault: str) -> tuple[str, str]:
    """The id and title of the vault named by title or id; not found when none matches."""
    overviews = await asyncio.wait_for(client.vaults.list(), TIMEOUT_SECONDS)
    for overview in overviews:
        if str(overview.id) == vault:
            return str(overview.id), str(overview.title)
    matches = [overview for overview in overviews if str(overview.title) == vault]
    if len(matches) > 1:
        ids = ", ".join(sorted(str(overview.id) for overview in matches))
        raise SecretError(
            KIND_USAGE,
            f"{len(matches)} visible vaults are titled {vault!r}.",
            hint=(
                f"Use one vault id instead of the title: {ids}. To write to it (`secret put` "
                "or `secret share`), also add that id to `onepassword_vaults` in config.toml: "
                "a listed title cannot allow a write to either vault."
            ),
        )
    if matches:
        return str(matches[0].id), str(matches[0].title)
    raise SecretError(
        KIND_NOT_FOUND,
        f"No 1Password vault {vault!r} is visible to this sign-in.",
        hint="Check the vault title or id, and that this sign-in can see it.",
    )


def _policy_marker(policy: Any) -> str:
    """A fingerprint of the whole account sharing policy, so any change while confirming (the
    file-sharing rules included) is noticed, not only the fields the plan happens to show."""
    dump = getattr(policy, "model_dump_json", None)
    if callable(dump):
        return str(dump())
    return repr(sorted(vars(policy).items(), key=lambda item: item[0]))


def _revision(overview: Any) -> str:
    """The item's last-change marker, so an edit made while a person confirms is noticed."""
    return str(getattr(overview, "updated_at", "") or "")


def _scrubbed(text: str, secrets: Sequence[str]) -> str:
    """``text`` with every value, its encoded forms and overlaps of values masked together."""
    masker = Masker(secrets)
    return (masker.feed(text.encode()) + masker.finish()).decode(errors="replace")


def _sdk_types() -> Any:
    """The SDK's model module, imported on use so the extra stays optional."""
    try:
        from onepassword import types
    except ImportError:
        raise SecretError(
            KIND_UNAVAILABLE,
            "The 1Password SDK is not installed.",
            hint=missing_extra_hint("onepassword", needs="`secret`"),
        ) from None
    return types


def _share_error(exc: Exception, scrub: Sequence[str], *, creating: bool = False) -> SecretError:
    """A sharing failure as a `SecretError`.

    A permission refusal gets a sharing-specific hint, and a timeout while the link was being
    created says the outcome is unknown (a link may exist) instead of suggesting a plain retry.
    """
    if creating and (isinstance(exc, TimeoutError) or _is_transport_error(exc)):
        return _unknown_link()
    error = _classify(exc, scrub=scrub)
    lowered = error.message.lower()
    if error.kind == KIND_FAILED and _is_transport_error(exc):
        return SecretError(
            KIND_FAILED,
            error.message,
            hint=(
                "The connection to the 1Password desktop app dropped. Make sure it is running and "
                "unlocked and that Settings > Developer > Integrate with other apps is on, then "
                "retry."
            ),
        )
    if error.kind == KIND_FAILED and any(
        word in lowered
        for word in ("permission", "forbidden", "not allowed", "not authorized", "unauthorized")
    ):
        return SecretError(
            KIND_AUTH,
            error.message,
            hint=(
                "This sign-in may not be allowed to share items (a service account might not "
                "be, and an admin policy may forbid it). Try the 1Password desktop app sign-in: "
                "unset OP_SERVICE_ACCOUNT_TOKEN and set `onepassword_account`."
            ),
        )
    return error


async def _share_item(client: Any, vault_id: str, item: str) -> tuple[str, str, str]:
    """The id, title and revision marker of the item named by id or an unambiguous title."""
    overviews = await asyncio.wait_for(client.items.list(vault_id), TIMEOUT_SECONDS)
    for overview in overviews:
        if str(overview.id) == item:
            return str(overview.id), str(overview.title), _revision(overview)
    matches = [overview for overview in overviews if str(overview.title) == item]
    if len(matches) > 1:
        ids = ", ".join(sorted(str(overview.id) for overview in matches))
        raise SecretError(
            KIND_USAGE,
            f"{len(matches)} items in this vault are titled {item!r}.",
            hint=f"Use one item id instead of the title: {ids}.",
        )
    if matches:
        return str(matches[0].id), str(matches[0].title), _revision(matches[0])
    raise SecretError(
        KIND_NOT_FOUND,
        f"No item {item!r} in this vault.",
        hint="Check the item title or id: `blumkin secret list --vault VAULT`.",
    )


async def _share_prepare(
    client: Any,
    vault: str,
    item: str,
    recipients: Sequence[str],
    expires: str | None,
    *,
    anyone: bool,
    single_view: bool,
) -> tuple[SharePlan, Any, list[Any]]:
    """Vault, item, account policy and recipients resolved and checked; nothing is created.

    The plan holds what would really happen: the account's default expiry when none was asked,
    its view limit applied, and the recipients as the SDK validated them (an exact email, or a
    whole domain when the policy turns it into one).
    """
    vault_id, vault_title = await _resolve_vault(client, vault)
    item_id, item_title, revision = await _share_item(client, vault_id, item)
    policy = await asyncio.wait_for(
        client.items.shares.get_account_policy(vault_id, item_id), TIMEOUT_SECONDS
    )
    kinds = {_text(kind) for kind in policy.allowed_types}
    if anyone and "Public" not in kinds:
        raise SecretError(
            KIND_USAGE,
            "The account policy does not allow links that anyone can open.",
            hint="Share with named recipients instead (--to person@example.com).",
        )
    if not anyone and "Authenticated" not in kinds:
        raise SecretError(
            KIND_USAGE,
            "The account policy does not allow sharing with named recipients.",
            hint="Ask the 1Password account owner to change the sharing policy.",
        )
    order = list(SHARE_DURATIONS.values())
    maximum = _text(policy.max_expiry)
    if expires is None:
        wanted = _text(policy.default_expiry)
        if order.index(wanted) > order.index(maximum):
            wanted = maximum
    else:
        wanted = SHARE_DURATIONS[expires]
        if order.index(wanted) > order.index(maximum):
            longest = next(key for key, value in SHARE_DURATIONS.items() if value == maximum)
            raise SecretError(
                KIND_USAGE,
                "The account policy does not allow a link that lasts that long.",
                hint=f"The longest allowed here is {longest}.",
            )
    max_views = getattr(policy, "max_views", None)
    valid: list[Any] = []
    described: tuple[str, ...] = ()
    if not anyone:
        try:
            valid = list(
                await asyncio.wait_for(
                    client.items.shares.validate_recipients(policy, list(recipients)),
                    TIMEOUT_SECONDS,
                )
            )
        except Exception as exc:
            if (
                isinstance(exc, TimeoutError)
                or type(exc).__name__ in _SESSION_ERRORS
                or _is_transport_error(exc)
            ):
                raise _share_error(exc, []) from None
            raise SecretError(
                KIND_USAGE,
                "The account policy refused a recipient: "
                + (_scrubbed(str(exc), ()) or type(exc).__name__),
                hint="Check each --to address; the policy may limit who can be a recipient.",
            ) from None
        described = tuple(_describe_recipient(r) for r in valid)
    plan = SharePlan(
        addresses=tuple(recipients),
        anyone=anyone,
        asked_expires=expires,
        expires=next(key for key, value in SHARE_DURATIONS.items() if value == wanted),
        item_id=item_id,
        item_title=item_title,
        max_views=max_views,
        policy_marker=_policy_marker(policy),
        recipients=described,
        revision=revision,
        single_view=single_view or max_views == 1,
        vault_id=vault_id,
        vault_title=vault_title,
    )
    return plan, policy, valid


def _item_read_error(exc: Exception) -> SecretError:
    """A failure reading the full item as a fixed message: no SDK text, so no value can leak."""
    if isinstance(exc, TimeoutError):
        return _share_error(TimeoutError(), [])
    if type(exc).__name__ in _SESSION_ERRORS:
        # Known SDK session/rate-limit types: classified by name, their text is never used.
        stand_in = type(type(exc).__name__, (Exception,), {})()
        return _classify(stand_in, scrub=())
    if _is_transport_error(exc):
        return SecretError(
            KIND_FAILED,
            "The connection to 1Password dropped while reading the item.",
            hint=(
                "Make sure the 1Password desktop app is running and unlocked and that Settings > "
                "Developer > Integrate with other apps is on, then retry."
            ),
        )
    return SecretError(
        KIND_FAILED,
        "1Password could not read the item to share it (details are not shown, in case they "
        "hold item data).",
    )


def _is_transport_error(exc: Exception) -> bool:
    """Whether ``exc`` says the connection to 1Password failed (not that a policy refused)."""
    if isinstance(exc, TimeoutError):
        return False  # a timeout has its own wording; it is an OSError but not a dropped link
    lowered = str(exc).lower()
    return isinstance(exc, (ConnectionError, OSError)) or any(
        word in lowered for word in ("connection", "channel is closed", "dropped", "unreachable")
    )


def _show_put_plan(
    tty: Tty,
    *,
    vault: str,
    title: str,
    category: str,
    names: Sequence[str],
    source: str | None = None,
) -> None:
    """Print what `put` will create: names only, never a value."""
    rows: list[Row] = [
        ("vault", vault),
        ("title", title.strip()),
        ("category", category),
        ("fields", f"{', '.join(names)}  (concealed)"),
    ]
    if source is not None:
        rows.append(("values", f"from {source}"))
    tty.write("")
    for line in dialog.summary_lines(
        "About to create a NEW 1Password item (an existing item is never changed):", rows
    ):
        tty.write(line)


def _still_the_file(file: SecretFile) -> bool:
    """Whether the path still names the file that was read, with the content that was read."""
    try:
        fd = os.open(file.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return True  # nothing there to protect; the caller reports it as already gone
    except OSError:
        return False
    try:
        info = os.fstat(fd)
        if (info.st_dev, info.st_ino) != file.identity or not stat.S_ISREG(info.st_mode):
            return False
        if info.st_nlink != 1:  # a hard link made since the file was read
            return False
        if info.st_size > FILE_MAX_BYTES:
            return False
        content = os.read(fd, FILE_MAX_BYTES + 1)
    except OSError:
        return False
    finally:
        _close(fd)
    return hashlib.sha256(content).hexdigest() == file.digest


def _unknown_link() -> SecretError:
    """A share whose reply never came: a link may exist, and a retry could make a second one."""
    return SecretError(
        KIND_FAILED,
        "1Password did not answer in time, so a link may or may not have been created.",
        hint=(
            "Check the item's sharing history in 1Password before retrying: a retry could leave "
            "two active links, and this one was never shown."
        ),
    )


def _text(value: Any) -> str:
    """An enum's value, or the plain string."""
    return str(getattr(value, "value", value))


def _tool_env() -> dict[str, str]:
    """The environment for the pasteboard tool: blumkin's own sign-in token is left out."""
    return {key: value for key, value in os.environ.items() if key != ENV_TOKEN}


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """JSON object hook that refuses a repeated key (a repeat would silently drop a value)."""
    seen: dict[str, Any] = {}
    for key, value in pairs:
        if key in seen:
            raise SecretError(
                KIND_USAGE, "The --from-file file repeats a field name (the name is not shown)."
            )
        seen[key] = value
    return seen


def _variants(value: str) -> set[bytes]:
    """The raw value and the forms a program commonly prints it in (JSON-escaped, %-encoded)."""
    if not value:
        return set()
    percent = {
        quote(value, safe=""),
        quote(value),
        quote_plus(value),
        quote_plus(value, safe="/"),  # urlencode(..., safe='/'): `+` for a space, `/` as is
    }
    percent.add(quote_plus(value))
    percent |= {re.sub(r"%[0-9A-F]{2}", lambda m: m.group(0).lower(), form) for form in percent}
    return {
        value.encode(),
        json.dumps(value, ensure_ascii=False)[1:-1].encode(),
        json.dumps(value)[1:-1].encode(),
        *(form.encode() for form in percent),
    }
