"""One shared exception -> error-slug classifier for the CLI and the MCP server.

Every non-zero exit blumkin can produce comes from :func:`classify_exception`. The
CLI turns the :class:`ErrorInfo` into ``emit_error`` + ``SystemExit``; the MCP
server turns it into an ``isError`` tool result. Keeping the ladder in one place
is what stops the two surfaces from drifting.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any
from zoneinfo import ZoneInfoNotFoundError

import httpx

from blumkin.auth import (
    AuthRequiredError,
    AuthTransientError,
    MissingScopeError,
    ScopeConsentRequiredError,
    SecretWriteError,
    SecretWriteTimeoutError,
)
from blumkin.exit_codes import (
    EXIT_AUTH,
    EXIT_MISSING_SCOPE,
    EXIT_NOT_FOUND,
    EXIT_OTHER,
    EXIT_USAGE,
)
from blumkin.keychain_unlock import KeychainNotAuthorizedError
from blumkin.providers.kind import ProviderConfigError
from blumkin.skills.calendar import (
    CalendarAmbiguousError,
    CalendarEventCancelledError,
    CalendarEventNotCancelledError,
    CalendarEventNotFoundError,
    CalendarListTooLargeError,
    CalendarNotFoundError,
)
from blumkin.skills.chat import (
    ChatAttachmentNotFoundError,
    ChatAttachmentScopeError,
    ChatAttachmentSkippedError,
    ChatDraftNotFoundError,
    ChatMessageNotFoundError,
)
from blumkin.skills.docs_read import DocsReadFileNotFoundError
from blumkin.skills.drive import (
    DriveDownloadError,
    DriveExportError,
    DriveFolderAmbiguousError,
    DriveReadUnsupportedError,
    DriveSelectorError,
    DriveUploadError,
)
from blumkin.skills.mail import (
    MailAttachError,
    MailAttachmentNotFoundError,
    MailAttachmentSkippedError,
    MailBodyFileError,
    MailDraftNotFoundError,
    MailFolderNotFoundError,
    MailMessageNotFoundError,
)
from blumkin.tasks import (
    TaskAmbiguousError,
    TaskConflictError,
    TaskExistsError,
    TaskValidationError,
)

# Overrides the Microsoft/Graph-only ``missing_scope`` default hint: a plain
# MissingScopeError is provider-neutral (issue #133).
_MISSING_SCOPE_HINT = (
    "Run `blumkin auth login` on a TTY and tick every scope box (or click "
    '"Select all") on the consent screen - the message above lists exactly '
    "which scopes are missing."
)
_GOOGLE_API_DISABLED_HINT = (
    "The API behind this command is not enabled in your Google Cloud project, which is not "
    "a scope problem. Enable it (APIs & Services, Library, search for the API named in the "
    "message above), wait a minute, then retry."
)
_FREEBUSY_HINT = (
    "A requested calendar returned no schedule. For `calendar suggest`, do not pass your own "
    "address with --with (it already includes you); for `calendar freebusy`, list every "
    "address you want checked, including yours. Otherwise check that each address is a "
    "calendar you can see, then retry."
)
_NOT_CANCELLED_HINT = (
    "`calendar remove-cancelled` only removes a meeting the organizer cancelled "
    "(`is_cancelled` in `calendar get`). Answer a live meeting with `calendar decline`, or "
    "cancel one you organize with `calendar cancel`."
)
_CALENDAR_AMBIGUOUS_HINT = (
    "Pass the calendar id (from `blumkin calendar list --json`), not the name."
)
_SERVER_OUTDATED_HINT = (
    "Restart the MCP server (reload / restart your editor or MCP client) to pick up the update."
)
_TZ_HINT = "Use an IANA name like America/New_York or UTC (not an abbreviation)."


@dataclass(frozen=True, slots=True)
class ErrorInfo:
    slug: str
    exit_code: int
    message: str
    hint: str | None = None
    # Only set on a `too_soon` cooldown rejection (issue #365).
    agent_instructions: str | None = None
    retry_after_seconds: float | None = None


class BookingGuardError(ValueError):
    """A booking lands on a weekend, a holiday, off-hours or a busy slot (issue #716).

    `findings` are the checks that failed and were not named with `--allow`; `warnings` are
    what could not be checked at all. The agent is told not to override on its own: the person
    picks another time, or says the booking is meant.
    """

    def __init__(self, findings: Sequence[Any], *, warnings: Sequence[str] = ()) -> None:
        text = "not booked: " + "; ".join(finding.text() for finding in findings)
        if warnings:
            text += " (not checked: " + "; ".join(warnings) + ")"
        super().__init__(text)
        self.findings = list(findings)
        self.warnings = list(warnings)
        flags = " ".join(f"--allow {name}" for name in sorted({f.check for f in findings}))
        self.hint = (
            "Pick a slot that passes the checks, or, if the person chose this one knowing "
            f"it, repeat the call with {flags}."
        )
        self.agent_instructions = (
            "Do not retry with --allow on your own. Tell the user which checks failed and "
            "propose a slot that passes them; override only when the user says the booking "
            "is meant as it is."
        )


class ConsentRequiredError(ValueError):
    """A notify/mutate skill was called without ``--yes`` / ``confirm``."""

    def __init__(self, message: str, *, hint: str | None = None) -> None:
        super().__init__(message)
        self.hint = hint


class EmitCooldownError(ValueError):
    """An `emit` skill was called before its composed artifact's cooldown elapsed.

    See ``blumkin.compose_state`` and issue #365: this is the code-enforced half
    of "always confirm with the user before a notifying send" - a bare
    ``--yes`` / ``confirm: true`` proves nothing about whether the agent
    actually showed the human what is about to go out.
    """

    def __init__(
        self,
        message: str,
        *,
        retry_after_seconds: float,
        artifact_summary: str = "recipients/subject/body or message text",
    ) -> None:
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds
        self.agent_instructions = (
            f"Do not retry automatically. Show the user the exact composed content "
            f"({artifact_summary}) now, in this turn, and wait for their explicit "
            "go-ahead before calling emit again. Retrying immediately or silently "
            "without a real user confirmation is a policy violation."
        )


class FreshnessRequiredError(ValueError):
    """`calendar.accept` / `decline` / `tentative` / `cancel` was called on an
    event id that was not just freshly read with `calendar.get`.

    See ``blumkin.read_state`` and issue #365: acting on an id read (or never
    read) too long ago risks approving, declining, or cancelling based on
    stale attendees, a since-moved time, or a since-cancelled event - the
    RSVP/cancel equivalent of the emit cooldown, gated on a *read* instead of
    a *compose*.
    """

    def __init__(self, message: str, *, event_id: str) -> None:
        super().__init__(message)
        self.agent_instructions = (
            f"Do not retry automatically. Call `calendar.get --event-id {event_id}` "
            "now, show the user the event's current subject/time/attendees/status, "
            "and only then retry this action. Acting on event data that was not "
            "just freshly read is a policy violation."
        )


class ChannelAccessError(Exception):
    """A channel the signed-in user cannot read (not a member, or Graph refused with a 403).

    Classified as ``not_found``: from the caller's side the channel is not visible.
    """


class FolderExistsError(ValueError):
    """A folder (or file) of that name is already in the channel's Files; nothing was changed.

    Typed so its message, which carries the user's folder name, is never mistaken for an
    authentication failure by the text checks on a plain ``ValueError``.
    """


class ChannelSelectorError(ValueError):
    """A ``channel`` team or channel name that matches more than one team or channel.

    A name that matches nothing is a plain ``LookupError`` (``not_found``). Typed so it is
    classified before the ``ValueError`` message heuristics: a team named "Missing Persons"
    must not read as ``auth_required``.
    """


class ScopeAddonDisabledError(ValueError):
    """A skill needs the WO1162425 add-on scopes but ``wo1162425_scopes`` is off."""

    def __init__(self, message: str, *, hint: str | None = None) -> None:
        super().__init__(message)
        self.hint = hint


class ServerOutdatedError(RuntimeError):
    """A long-running `blumkin mcp serve` process is older than the currently
    installed build (issue #408) - `agent status`'s version-skew warning, but
    for the MCP server itself.

    Distinct from ordinary auth failures: before this, a stale server's
    unreachable-agent symptom (its in-memory `runtime_base_dir` resolution
    predates a socket-path fix like #403, or it is simply talking to an
    agent that has since exited) surfaced misleadingly as `auth_required` -
    an agent stuck calling this server would then chase a bogus
    auth-fixing path that could never actually work (see the "Observed
    scenario" in issue #408).
    """


class UnknownArgumentError(ValueError):
    """A tool call named arguments the skill does not declare (issue #456)."""

    def __init__(self, message: str, *, hint: str | None = None) -> None:
        super().__init__(message)
        self.hint = hint


def graph_http_status(exc: BaseException) -> int | None:
    """Best-effort HTTP status from a kiota/msgraph or googleapiclient exception."""
    for attr in ("response_status_code", "status_code"):
        value = getattr(exc, attr, None)
        if isinstance(value, int):
            return value
    response = getattr(exc, "response", None)
    if response is not None:
        for attr in ("status_code", "status"):
            value = getattr(response, attr, None)
            if isinstance(value, int):
                return value
    return None


def classify_exception(exc: BaseException) -> ErrorInfo:  # noqa: PLR0911 - a flat ladder
    """Map any blumkin exception to its ``(slug, exit_code, message, hint)``."""
    # 0. typed gate exceptions from the dispatch layer
    if isinstance(exc, BookingGuardError):
        return ErrorInfo(
            "booking_blocked",
            EXIT_USAGE,
            str(exc),
            exc.hint,
            agent_instructions=exc.agent_instructions,
        )
    if isinstance(exc, EmitCooldownError):
        return ErrorInfo(
            "too_soon",
            EXIT_USAGE,
            str(exc),
            agent_instructions=exc.agent_instructions,
            retry_after_seconds=exc.retry_after_seconds,
        )
    if isinstance(exc, FreshnessRequiredError):
        return ErrorInfo(
            "stale_or_unread",
            EXIT_USAGE,
            str(exc),
            agent_instructions=exc.agent_instructions,
        )
    if isinstance(exc, ConsentRequiredError | ScopeAddonDisabledError | UnknownArgumentError):
        return ErrorInfo("usage_error", EXIT_USAGE, str(exc), exc.hint)
    if isinstance(exc, ServerOutdatedError):
        return ErrorInfo("server_outdated", EXIT_OTHER, str(exc), _SERVER_OUTDATED_HINT)

    # Task-template errors carry operator text (`--name`, template names, file
    # paths) - classify by type, before the ValueError message heuristics below
    # could re-read that text as `auth_required`.
    if isinstance(
        exc, TaskAmbiguousError | TaskConflictError | TaskExistsError | TaskValidationError
    ):
        return ErrorInfo("usage_error", EXIT_USAGE, str(exc))

    if isinstance(exc, ChannelSelectorError):
        return ErrorInfo("usage_error", EXIT_USAGE, str(exc))
    if isinstance(exc, ChannelAccessError):
        return ErrorInfo("not_found", EXIT_NOT_FOUND, str(exc))

    # Drive input errors quote file and folder names the same way, so they too are classified by
    # type: a name like "Missing_Q3.docx" must not read as `auth_required`.
    if isinstance(
        exc,
        DriveDownloadError
        | DriveExportError
        | DriveFolderAmbiguousError
        | DriveReadUnsupportedError
        | DriveSelectorError
        | DriveUploadError,
    ):
        return ErrorInfo("usage_error", EXIT_USAGE, str(exc))

    # ZoneInfoNotFoundError subclasses KeyError/LookupError, so it must be
    # classified before the generic LookupError branch below.
    if isinstance(exc, ZoneInfoNotFoundError):
        return ErrorInfo("usage_error", EXIT_USAGE, f"invalid timezone: {exc}", _TZ_HINT)
    if isinstance(exc, DocsReadFileNotFoundError):
        return ErrorInfo("not_found", EXIT_NOT_FOUND, str(exc))

    if isinstance(exc, CalendarEventCancelledError):
        return ErrorInfo("event_cancelled", EXIT_USAGE, str(exc))
    if isinstance(exc, CalendarEventNotCancelledError):
        return ErrorInfo("usage_error", EXIT_USAGE, str(exc), _NOT_CANCELLED_HINT)

    # 1. per-verb "not found" / bad-input classes that the CLI catches ahead of the ladder
    if isinstance(
        exc,
        CalendarEventNotFoundError
        | MailFolderNotFoundError
        | MailMessageNotFoundError
        | MailDraftNotFoundError
        | MailAttachmentNotFoundError,
    ):
        # MailFolderNotFoundError / MailMessageNotFoundError carry an optional
        # `hint` for the specific-wrong-call patterns (issue #314); the other
        # `not_found` classes here have none, so fall back to the CLI's generic
        # not_found hint via getattr.
        return ErrorInfo("not_found", EXIT_NOT_FOUND, str(exc), getattr(exc, "hint", None))
    if isinstance(exc, MailAttachError | MailBodyFileError | MailAttachmentSkippedError):
        return ErrorInfo("usage_error", EXIT_USAGE, str(exc))

    # 2. --calendar name resolution
    if isinstance(exc, CalendarAmbiguousError):
        return ErrorInfo("usage_error", EXIT_USAGE, str(exc), _CALENDAR_AMBIGUOUS_HINT)
    if isinstance(exc, CalendarNotFoundError):
        return ErrorInfo("not_found", EXIT_NOT_FOUND, str(exc))
    if isinstance(exc, CalendarListTooLargeError):
        return ErrorInfo("graph_error", EXIT_OTHER, str(exc))

    # 3. chat attachments
    if isinstance(exc, ChatAttachmentScopeError):
        return ErrorInfo("missing_scope", EXIT_MISSING_SCOPE, str(exc))
    if isinstance(
        exc,
        ChatAttachmentNotFoundError
        | ChatDraftNotFoundError
        | ChatMessageNotFoundError
        | LookupError,
    ):
        return ErrorInfo("not_found", EXIT_NOT_FOUND, str(exc))
    if isinstance(exc, ChatAttachmentSkippedError):
        return ErrorInfo("usage_error", EXIT_USAGE, str(exc))

    # 4. secret write / HTTP timeout
    if isinstance(exc, KeychainNotAuthorizedError) or isinstance(
        getattr(exc, "__cause__", None), KeychainNotAuthorizedError
    ):
        return ErrorInfo("keychain_not_authorized", EXIT_AUTH, str(exc))
    if isinstance(exc, SecretWriteTimeoutError):
        return ErrorInfo("secret_write_failed", EXIT_OTHER, str(exc), SecretWriteTimeoutError.HINT)
    if isinstance(exc, SecretWriteError):
        return ErrorInfo("secret_write_failed", EXIT_OTHER, str(exc))
    if isinstance(exc, httpx.TimeoutException | TimeoutError):
        return ErrorInfo("timeout", EXIT_OTHER, str(exc) or "Graph or token HTTP call timed out")

    # 5. auth-layer ValueError classification
    if isinstance(exc, ProviderConfigError):
        return ErrorInfo("usage_error", EXIT_USAGE, str(exc))
    if isinstance(exc, MissingScopeError):
        return ErrorInfo("missing_scope", EXIT_MISSING_SCOPE, str(exc), _MISSING_SCOPE_HINT)
    if isinstance(exc, AuthTransientError):
        return ErrorInfo("transient_error", EXIT_OTHER, str(exc))
    if isinstance(exc, ScopeConsentRequiredError):
        return ErrorInfo("auth_required", EXIT_AUTH, str(exc), ScopeConsentRequiredError.HINT)
    if isinstance(exc, AuthRequiredError):
        return ErrorInfo("auth_required", EXIT_AUTH, str(exc))
    if isinstance(exc, FolderExistsError):
        return ErrorInfo("usage_error", EXIT_USAGE, str(exc))
    if isinstance(exc, ValueError):
        msg = str(exc)
        if msg.startswith("freebusy lookup failed"):
            return ErrorInfo("graph_error", EXIT_OTHER, msg, _FREEBUSY_HINT)
        if (
            "client_id" in msg
            or "Missing" in msg
            or msg.startswith("Authentication required")
            or msg.startswith("Silent token refresh failed")
        ):
            return ErrorInfo("auth_required", EXIT_AUTH, msg)
        return ErrorInfo("usage_error", EXIT_USAGE, msg)

    # 6. Graph HTTP status ladder
    status = graph_http_status(exc)
    if status == 403 and _google_api_is_disabled(exc):
        return ErrorInfo("graph_error", EXIT_OTHER, str(exc), _GOOGLE_API_DISABLED_HINT)
    if status == 401:
        return ErrorInfo("auth_required", EXIT_AUTH, str(exc))
    if status == 403:
        return ErrorInfo("missing_scope", EXIT_MISSING_SCOPE, str(exc))
    if status == 404:
        return ErrorInfo("not_found", EXIT_NOT_FOUND, str(exc))
    return ErrorInfo("graph_error", EXIT_OTHER, str(exc))


def _google_api_is_disabled(exc: BaseException) -> bool:
    """A 403 from a Google API that is off in the Cloud project, not a scope problem."""
    content = getattr(exc, "content", None)
    if not isinstance(content, bytes | bytearray):
        return False
    text = bytes(content).decode("utf-8", errors="replace")
    return "SERVICE_DISABLED" in text or "has not been used in project" in text
