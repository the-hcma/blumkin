"""Click CLI entrypoint for blumkin."""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NoReturn

import click
from click.shell_completion import get_completion_class

from blumkin import (
    completion_values,
    dialog,
    help_text,
    keychain_agent,
    keychain_gate,
    keychain_unlock,
    op_secrets,
    op_users,
    secret_store,
)
from blumkin.agent import client as agent_client
from blumkin.agent import processes as agent_processes
from blumkin.agent.paths import binary_status
from blumkin.app_secrets import (
    AppSecretKind,
    app_secret_backend,
    delete_app_secret,
    write_app_secret,
)
from blumkin.auth import (
    AuthRequiredError,
    AuthTransientError,
    MissingScopeError,
    ScopeConsentRequiredError,
    SecretWriteError,
    SecretWriteTimeoutError,
    channel_scope_report,
)
from blumkin.auth_setup import (
    ACCOUNT_TYPES,
    FirstRunConfigError,
    GoogleSetupInput,
    MicrosoftSetupInput,
    apply_google_setup,
    apply_microsoft_setup,
    console_steps,
    create_first_run_config,
    google_setup_from_client_json,
    remove_first_run_config,
)
from blumkin.browser.actions import (
    DEFAULT_PICK_WAIT_S,
    DEFAULT_SIGN_IN_WAIT_S,
    MAX_DIALOG_STEPS,
    MAX_GRID_ROWS,
    MAX_READ_CHARS,
    MAX_READ_LIMIT,
    AccessBlockedError,
    AddressNotAuthorizedError,
    AddressNotSetError,
    DownloadBlockedError,
    HostBlockedError,
    SignInNotAuthorizedError,
    SignInRefusedError,
    SignInTimeoutError,
    UploadBlockedError,
    address_task,
    card_task,
    cards_task,
    cell_row_task,
    cell_task,
    clear_cache_task,
    click_task,
    dialog_task,
    download_task,
    fill_task,
    frames_task,
    goto_task,
    grid_task,
    handoff_task,
    inspect_task,
    options_task,
    pick_task,
    press_task,
    read_task,
    redact_addresses,
    refresh_tab_task,
    reset_session_task,
    select_task,
    sign_in_task,
    transcript_task,
    upload_task,
    verify_task,
    where_task,
)
from blumkin.browser.aria_view import parse_within
from blumkin.browser.browser_account import BrowserAccountError, browser_accounts
from blumkin.browser.capture import (
    SCREENSHOT_MAX_WIDTH,
    clean_captures,
    list_captures,
    screenshot_task,
)
from blumkin.browser.cdp import (
    MAX_WAIT_S,
    MAX_WATCH_S,
    MIN_WATCH_S,
    BrowserActionError,
    BrowserAttachError,
    BrowserDependencyError,
    BrowserNoPageError,
    BrowserProtocolError,
)
from blumkin.browser.commands import (
    WINDOW_TITLE_NOTE,
    TaskNotFoundError,
    close_task_browser,
    create_task_profile,
    delete_task_profile,
    launch_task_browser,
    list_task_profiles,
    raise_task_window,
    task_endpoint,
    task_status,
)
from blumkin.browser.discovery import BrowserConfigError, BrowserNotFoundError
from blumkin.browser.explore import (
    DraftNotFoundError,
    ExploreNeedsConfirmationError,
    ExploreRefusedError,
    PageIdError,
)
from blumkin.browser.explore_commands import (
    explore_click,
    explore_discard,
    explore_forget,
    explore_observe,
    explore_save,
    explore_show,
    record_browser_click,
    require_recordable_click,
)
from blumkin.browser.flow_authoring import FlowSpecError
from blumkin.browser.guard import CLICKABLE_ROLES, PICK_ROLES, SubmitBlockedError
from blumkin.browser.handoff import HandoffError, format_handoff_human
from blumkin.browser.init_task import TEMPLATES, InitTaskError, init_task
from blumkin.browser.launcher import DEFAULT_CLOSE_TIMEOUT_S, BrowserCloseError, BrowserLaunchError
from blumkin.browser.ledger import (
    EXCLUDE_REASONS,
    LedgerError,
    LedgerJournalError,
    LedgerNotFoundError,
)
from blumkin.browser.ledger_commands import (
    ledger_apply,
    ledger_apply_batch,
    ledger_begin,
    ledger_close,
    ledger_decide,
    ledger_discard,
    ledger_exclude,
    ledger_expect,
    ledger_handoff,
    ledger_include,
    ledger_list,
    ledger_reconcile,
    ledger_record,
    ledger_report,
    ledger_stage,
    ledger_status,
    ledger_submitted,
    ledger_verify,
)
from blumkin.browser.model import SiteModelError
from blumkin.browser.model_commands import (
    ModelNotFoundError,
    model_check,
    model_diff,
    model_flow_add,
    model_flows,
    model_versions,
)
from blumkin.browser.narration import ENGINE_NAMES, SPEED_MAX, SPEED_MIN, NarrationOptions
from blumkin.browser.narration_setup import SetupError, run_setup
from blumkin.browser.narration_setup import status as narration_status
from blumkin.browser.profiles import (
    BrowserProfileError,
    ProfileBrowserRunningError,
    ProfileBusyError,
    ProfileInUseError,
    load_profile,
)
from blumkin.browser.receipt_rehome import (
    AlreadyFiledError,
    RehomeError,
    UnconfirmedError,
    file_sha256,
    rehome_receipt,
)
from blumkin.browser.recording import (
    RECORD_FORMATS,
    RECORD_MAX_SECONDS,
    clip_recording,
    narrate_recording,
    recording_status,
    start_recording,
    stop_recording,
)
from blumkin.browser.shared_profile import share_profiles
from blumkin.browser.transcript import parse_duration
from blumkin.browser.window import WindowRaiseError, accessibility_trusted, window_title
from blumkin.capabilities import capability_summary
from blumkin.config import (
    MAX_ADDRESS_CHARS,
    BlumkinConfig,
    config_dir,
    config_dir_source,
    google_oauth_installed_client,
    list_profiles,
    load_browser_setup,
    load_config,
    load_loop_setup,
    load_update_settings,
    set_profile_address,
    set_profile_email,
)
from blumkin.contacts import format_people_context_human
from blumkin.exit_codes import (
    EXIT_AUTH,
    EXIT_MISSING_SCOPE,
    EXIT_NOT_FOUND,
    EXIT_OTHER,
    EXIT_SUCCESS,
    EXIT_USAGE,
    EXIT_WATCH_TIMEOUT,
)
from blumkin.extras import extras_report
from blumkin.install_method import (
    METHOD_EDITABLE_PIPX,
    METHOD_EDITABLE_UV,
    METHOD_PIPX,
    METHOD_SOURCE_CHECKOUT,
    METHOD_UNMANAGED,
    METHOD_UV_TOOL,
    Install,
    detect_install,
    metadata_stale,
    suggested_commands,
    upgrade_steps,
)
from blumkin.loop import commands as loop_commands
from blumkin.loop.agent_session import AgentSessionError
from blumkin.loop.agent_task import AgentItemNotFoundError, AgentReplyError, AgentTaskError
from blumkin.loop.config import LoopConfigError, LoopTriggerNotFoundError
from blumkin.loop.init import LoopInitError, init_profiles
from blumkin.loop.service import LoopServiceError, install_user_unit
from blumkin.mail_export import (
    MailExportError,
    check_exported_pdf,
    export_message,
    read_export_meta,
)
from blumkin.mail_signature_state import (
    clear_signature_state,
    load_signature_state,
    record_signature_state,
)
from blumkin.output import emit_error, emit_json, emit_lines, sanitize_terminal
from blumkin.prompt_injection import format_injection_warning_banner
from blumkin.providers import get_provider
from blumkin.providers.kind import ProviderConfigError, ProviderKind
from blumkin.providers.protocol import WorkspaceProvider
from blumkin.receipt_pdf import ReceiptPdfError, image_to_pdf
from blumkin.receipt_summary import SummaryInput, summarize_receipts
from blumkin.receipts import (
    DEFAULT_FIND_LIMIT,
    Confidence,
    ReceiptField,
    ReceiptFields,
    ReceiptsDirError,
    find_local_receipts,
    read_receipt,
)
from blumkin.repository_status import current_status
from blumkin.secret_store import macos_keychain_missing
from blumkin.skills import (
    describe_skill,
    search_skills,
    skill_domain,
    skill_domains,
    skills_catalog,
)
from blumkin.skills.calendar import (
    format_calendar_get_human,
    format_calendar_list_human,
    format_freebusy_human,
    format_slot_check_human,
    format_suggest_human,
    format_today_human,
    format_view_human,
)
from blumkin.skills.calendar_writes import (
    SHOW_AS_VALUES,
    format_cancel_human,
    format_create_human,
    format_remove_cancelled_human,
    format_rsvp_human,
    format_update_human,
)
from blumkin.skills.channel import (
    format_channel_attachments_download_human,
    format_channel_attachments_human,
    format_channel_delete_human,
    format_channel_draft_human,
    format_channel_edit_draft_human,
    format_channel_edit_human,
    format_channel_last_human,
    format_channel_list_human,
    format_channel_react_human,
    format_channel_send_human,
    format_channel_thread_human,
    format_team_list_human,
)
from blumkin.skills.channel_files import (
    format_channel_files_list_human,
    format_channel_files_mkdir_human,
)
from blumkin.skills.channel_manage import (
    format_channel_create_human,
    format_member_change_human,
    format_members_human,
)
from blumkin.skills.chat import (
    format_attachments_download_human as format_chat_attachments_download_human,
)
from blumkin.skills.chat import (
    format_attachments_human as format_chat_attachments_human,
)
from blumkin.skills.chat import (
    format_delete_human as format_chat_delete_human,
)
from blumkin.skills.chat import (
    format_draft_human as format_chat_draft_human,
)
from blumkin.skills.chat import (
    format_edit_draft_human as format_chat_edit_draft_human,
)
from blumkin.skills.chat import (
    format_edit_human,
    format_find_human,
    format_last_human,
    format_send_human,
)
from blumkin.skills.chat import (
    format_react_human as format_chat_react_human,
)
from blumkin.skills.dispatch import run_skill
from blumkin.skills.docs import format_docs_create_human, format_docs_update_human
from blumkin.skills.docs_read import format_docs_read_human
from blumkin.skills.drive import (
    format_drive_download_human,
    format_drive_export_human,
    format_drive_get_human,
    format_drive_list_human,
    format_drive_mkdir_human,
    format_drive_move_human,
    format_drive_read_human,
    format_drive_rename_human,
    format_drive_upload_human,
)
from blumkin.skills.errors import ErrorInfo, classify_exception
from blumkin.skills.mail import (
    MAIL_IMPORTANCE_VALUES,
    WELL_KNOWN_MAIL_FOLDERS,
    format_attachments_download_human,
    format_attachments_human,
    format_cancel_send_human,
    format_delete_draft_human,
    format_draft_human,
    format_folders_human,
    format_inbox_human,
    format_list_human,
    format_reply_human,
    format_send_draft_human,
    render_mail_signature,
)
from blumkin.skills.mail import (
    format_auto_reply_human as format_mail_auto_reply_human,
)
from blumkin.skills.mail import (
    format_get_human as format_mail_get_human,
)
from blumkin.skills.mail import (
    format_search_human as format_mail_search_human,
)
from blumkin.skills.mail import (
    format_thread_human as format_mail_thread_human,
)
from blumkin.skills.mail import (
    format_triage_human as format_mail_triage_human,
)
from blumkin.skills.meeting import (
    format_get_human as format_meeting_get_human,
)
from blumkin.skills.meeting import format_transcription_human
from blumkin.skills.people import format_resolve_human
from blumkin.tasks import (
    format_tasks_create_human,
    format_tasks_delete_human,
    format_tasks_list_human,
    format_tasks_show_human,
    format_tasks_update_human,
)
from blumkin.update_check import UpdateCheck, check_for_update
from blumkin.version import (
    build_info,
    build_status_fields,
    build_version,
    package_version,
    read_installed_version,
    running_command_path,
    source_tree,
)
from blumkin.watch import format_channel_watch_human, format_chat_watch_human

# Fallback next-step guidance per error slug, used when a call site does not pass
# its own more specific `hint=`. Keep every non-zero exit actionable (issue #97).
_DEFAULT_HINTS: dict[str, str] = {
    "auth_required": (
        "Run `blumkin auth login` on this machine (or `blumkin auth refresh` for an "
        "expired access token), then retry. `blumkin auth status` shows the current state."
    ),
    "keychain_unavailable": (
        "The macOS `security` tool was not found, so blumkin cannot check or unlock the login "
        'keychain. Restore it (it ships in /usr/bin), or set keychain_unlock = "off" in '
        "config.toml."
    ),
    "keychain_not_authorized": (
        "This Python build has not been authorized to use the macOS keychain and there is no "
        "terminal to answer macOS's prompt, so blumkin refused to raise a dialog nobody would "
        "see. Run `blumkin auth keychain` in your own terminal (from an agent session: "
        "`! blumkin auth keychain`), choose Always Allow, then retry. A Homebrew Python update "
        "needs it again."
    ),
    "event_cancelled": (
        "The organizer cancelled this meeting, so it cannot be accepted, declined or marked "
        "tentative. `blumkin calendar get --event-id <id>` shows `is_cancelled`. Clear the "
        "entry with `blumkin calendar remove-cancelled --event-id <id> --yes` (or remove it in "
        "your calendar app; in Outlook: Remove from calendar)."
    ),
    "export_failed": (
        "The message could not be exported. Pick a different --out or --name if a file "
        "already exists, make sure Chrome (or Chromium or Edge) is installed, then retry."
    ),
    "graph_error": (
        "Retry once. If it persists, check `blumkin auth status` and your provider's "
        "service health, and re-run with --json for the raw error."
    ),
    "install_failed": (
        "Completion `--install` could not write the script. Ensure the target path is "
        "a writable file you own (not a directory), then retry with --force."
    ),
    "missing_scope": (
        "The signed-in account is missing a Graph scope for this command. Run "
        "`blumkin doctor`; if the flow needs an add-on scope, set wo1162425_scopes "
        "(or files_scopes) = true in config.toml, delete the token cache and auth "
        "record, then `blumkin auth login`."
    ),
    "not_found": (
        "Re-check the id or name. List first to get a valid one: `blumkin mail list "
        "--json`, `blumkin calendar today --json`, or `blumkin chat find --with NAME --json`."
    ),
    "secret_write_failed": (
        "The token cache or auth record could not be written. If the message says the OS "
        "keychain did not respond, a macOS keychain prompt may be waiting: approve it (or run "
        "`blumkin auth keychain` in a terminal) and retry. Otherwise remove any symlink at "
        "~/.config/blumkin/ (or the cache files), fix the directory permissions, then retry."
    ),
    "server_outdated": (
        "This `blumkin mcp serve` process is older than the currently installed build - "
        "restart the MCP server (reload / restart your editor or MCP client) to pick up "
        "the update, then retry."
    ),
    "booking_blocked": (
        "Pick a slot that passes the weekend, holiday, working-hours and availability checks. "
        "Override one only when the person says the booking is meant (`--allow weekend`), "
        "never on your own."
    ),
    "stale_or_unread": (
        "Call `calendar.get --event-id <id>` (or `calendar get --event-id <id>`) to see the "
        "event's current state, show it to the user, then retry this command."
    ),
    "timeout": (
        "Raise graph_timeout_seconds in config.toml, kill any stuck blumkin processes "
        "(`pkill -f blumkin`), then run `blumkin auth refresh` if the access token expired."
    ),
    "too_soon": (
        "Do not retry immediately. Show the user the exact composed content and wait for "
        "their explicit confirmation before calling this again - the error reports how "
        "many seconds remain (`retry_after_seconds` in --json output)."
    ),
    "transient_error": (
        "The auth provider hit a transient network or server error - this is not a bad "
        "grant. Wait a moment and retry the same command."
    ),
    "upgrade_failed": (
        "Run the failing command directly for the full output. `blumkin upgrade` "
        "picks pipx / uv tool / a checkout reinstall to match how blumkin is "
        "installed; `blumkin doctor` reports the detected method."
    ),
    "usage_error": "See `blumkin COMMAND --help` for the accepted arguments and examples.",
}

# Overrides _DEFAULT_HINTS["secret_write_failed"] (token cache/auth record wording) for
# `auth_set_app_secret` specifically: a SecretWriteError there means the OS keychain
# itself refused the write/delete, not that a token-cache file or symlink is broken.
_APP_SECRET_WRITE_HINT = (
    "The OS keychain could not store or remove this app secret. Install the keychain "
    "extra (`pipx install 'blumkin[keychain]'`), unlock the login keychain, or set "
    'token_storage = "auto"/"keyring" in config.toml, then retry.'
)

# Overrides _DEFAULT_HINTS["missing_scope"] (Microsoft/Graph-only wording) for
# MissingScopeError specifically: it is provider-neutral, unlike the tenant-grant /
# wo1162425_scopes / files_scopes hint that only makes sense for a Microsoft 403
# (issue #133 - a Google profile has neither of those knobs or an MSAL auth record).
_MISSING_SCOPE_HINT = (
    "Run `blumkin auth login` on a TTY and tick every scope box (or click "
    '"Select all") on the consent screen - the message above lists exactly '
    "which scopes are missing."
)

_INSTALL_METHOD_LABELS: dict[str, str] = {
    METHOD_EDITABLE_PIPX: "editable pipx install (-e <path>)",
    METHOD_EDITABLE_UV: "editable uv tool install (-e <path>)",
    METHOD_PIPX: "pipx",
    METHOD_SOURCE_CHECKOUT: "source checkout (not tool-managed)",
    METHOD_UNMANAGED: "not package-managed (plain venv or system)",
    METHOD_UV_TOOL: "uv tool",
}

# One `git pull` / `pipx|uv` step in `blumkin upgrade`. A cold reinstall builds
# no wheels (blumkin is pure Python) but still resolves and downloads deps.
_UPGRADE_STEP_TIMEOUT_S = 300

# Card statuses after which the hours are no longer the user's to change (#1041).
_CLOSED_CARD_STATUSES = frozenset({"Approved", "Submitted"})

# Most receipts `receipts summarize --dir` reads at once; more is an error, not a quiet cut-off.
_SUMMARIZE_MAX_FILES = 500

# `receipts find --new-since`: weeks, days, hours, minutes, seconds, e.g. 1d, 2h30m, 45s.
_NEW_SINCE_SPAN = re.compile(r"(?:(\d+)w)?(?:(\d+)d)?(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?")


def _agent_lock_payload() -> dict[str, Any]:
    """Ask the agent to wipe its cached secrets now; a no-op if none is running.

    Unlike `shutdown`, `lock` no longer exits the agent process (see PR
    #341/issue #339: with a real secret cache to wipe, "drop cached state"
    and "exit the daemon" are distinct operations) - the agent stays up and
    reachable, just with nothing cached until the next `unlock`.

    `spawn=False`: locking must never itself spawn a fresh, unlocked agent -
    that would be the opposite of what an operator asking to lock down
    access wants.
    """
    try:
        response = agent_client.call("lock", spawn=False)
    except agent_client.AgentUnreachableError as exc:
        # A process is listening but did not answer in time - it may still
        # be alive and holding cached state, so this is not the same as
        # "nothing was cached" (see PR #329 review). `ok: False` is set
        # explicitly so `--json` output cannot be misread as success (
        # `emit_json` only defaults `ok` to True when the payload omits it).
        return {
            "agent_running": True,
            "reachable": False,
            "locked": False,
            "error": str(exc),
            "ok": False,
        }
    except agent_client.AgentUnavailableError:
        return {"agent_running": False, "locked": True}
    except RuntimeError as exc:
        # `paths._ensure_private_owned_dir` fails loudly on a hostile runtime
        # dir (planted symlink / wrong owner) by design, rather than
        # `agent_client`'s narrower `OSError` handling silently degrading to
        # "no agent" - but that means it is not caught anywhere below this,
        # so left alone it would surface as a raw traceback instead of a
        # clean CLI error (see PR #329 review).
        return {
            "agent_running": False,
            "reachable": False,
            "locked": False,
            "error": str(exc),
            "ok": False,
        }
    locked = bool(response.get("ok"))
    payload: dict[str, Any] = {"agent_running": True, "locked": locked, "ok": locked}
    if not locked and response.get("error"):
        # e.g. a `protocol_mismatch` reply with `spawn=False`: the agent
        # answered but declined to lock, so this is a real failure, not a
        # successful no-op (see PR #329 review).
        payload["error"] = response["error"]
    return payload


def _presence_time(value: Any) -> str | None:
    """A presence timestamp as UTC text, or `None` for one that is not a usable time.

    The counters file is diagnostic and could hold anything, so `status` must never fail on it.
    """
    if not isinstance(value, int) or isinstance(value, bool):
        return None
    try:
        return datetime.fromtimestamp(value, tz=UTC).strftime("%Y-%m-%d %H:%M:%SZ")
    except ValueError, OverflowError, OSError:
        return None


def _presence_client(value: Any, limit: int = 200) -> str | None:
    """A prompt's client label (or its `why`) as safe terminal text, or `None` when there is none.

    The text comes from another process's name through a file, so control characters become `?`
    and the length is bounded here as well as in the agent. A `why` embeds a client label, so it
    is allowed more room than the label itself (`_PRESENCE_WHY_LIMIT`, the agent's own cap).
    """
    if not isinstance(value, str) or not value:
        return None
    return "".join(c if c.isprintable() else "?" for c in value[:limit])


_PRESENCE_WHY_LIMIT = 512


def _presence_open_line(opened: Any, client: Any = None, why: Any = None) -> list[str]:
    """A line for a prompt that is showing right now, so `status` does not omit it."""
    since = _presence_time(opened)
    if since is None:
        return []
    asked_by = _presence_client(client)
    because = _presence_client(why, _PRESENCE_WHY_LIMIT)
    return [
        f"presence_prompt_open_since: {since}"
        + (f" (asked by {asked_by})" if asked_by else "")
        + (f" because {because}" if because else "")
    ]


def _presence_lock_lines(recent: Any) -> list[str]:
    """One line per recent lock: what ends the device's grant, and who sent it (issue #902)."""
    if not isinstance(recent, list):
        return []
    lines: list[str] = []
    for item in recent[:5]:
        if not isinstance(item, dict):
            continue
        when = _presence_time(item.get("at"))
        if when is None:
            continue
        sent_by = _presence_client(item.get("client")) or "client unknown"
        lines.append(
            f"presence_recent_lock: {when} {_presence_client(item.get('source')) or '?'} "
            f"- sent by {sent_by}"
        )
    return lines


def _presence_recent_lines(recent: Any) -> list[str]:
    """One line per recent prompt: when, how it ended, which request and which client asked, and
    why a prompt was needed."""
    if not isinstance(recent, list):
        return []
    lines: list[str] = []
    for item in recent[:5]:
        if not isinstance(item, dict):
            continue
        when = _presence_time(item.get("at"))
        if when is None:
            continue
        event = item.get("event")
        source = item.get("source")
        asked_by = _presence_client(item.get("client")) or "client unknown"
        because = _presence_client(item.get("why"), _PRESENCE_WHY_LIMIT)
        lines.append(
            f"presence_recent_prompt: {when} {_presence_client(event) or '?'} "
            f"{_presence_client(source) or '?'} - asked by {asked_by}"
            + (f" because {because}" if because else "")
        )
    return lines


def _presence_lines(presence: Any) -> list[str]:
    """The text lines for the agent's presence counters (issue #897); none without any."""
    if not isinstance(presence, dict):
        return []
    last_day = presence.get("last_24h") or {}
    last_week = presence.get("last_7d") or {}
    totals = presence.get("totals") or {}

    def shown(window: dict[str, Any]) -> int:
        # A prompt the user saw counts whether they passed it, declined it or let it time out.
        return sum(
            int(window.get(kind, 0)) for kind in ("fresh", "denied", "timed_out", "interrupted")
        )

    per_hour = presence.get("prompts_per_hour_24h")
    rate = f" ({per_hour:.2f} per hour)" if isinstance(per_hour, int | float) else ""
    when = _presence_time(presence.get("last_prompt_at")) or "never"
    cut = " (history truncated, counts are a lower bound)"
    # The two lifetime counters are not windowed like the prompt counts above them, so they say
    # when they started counting.
    started = _presence_time(presence.get("since"))
    lifetime = f" (since {started})" if started else ""
    # An agent from before locks were counted does not report them: say nothing, not zero. Evicted
    # records can hide a lock, so a truncated history qualifies the count like the prompt counts.
    locked = last_day.get("locked")
    locks_line = (
        [f"presence_locks_24h: {locked}{cut if presence.get('truncated_24h') else ''}"]
        if isinstance(locked, int) and not isinstance(locked, bool)
        else []
    )
    return [
        f"presence_prompts_24h: {shown(last_day)}{rate}"
        f"{cut if presence.get('truncated_24h') else ''}",
        f"presence_prompts_7d: {shown(last_week)}{cut if presence.get('truncated_7d') else ''}",
        f"presence_last_prompt: {when}",
        f"presence_served_by_live_grant: {totals.get('reused', 0)}{lifetime}",
        f"presence_shared_a_prompt: {totals.get('shared', 0)}{lifetime}",
        "presence_failed_24h: "
        f"{last_day.get('denied', 0)} denied, {last_day.get('timed_out', 0)} timed out, "
        f"{last_day.get('busy', 0)} busy, {last_day.get('interrupted', 0)} interrupted",
        *_presence_open_line(
            presence.get("prompt_open_since"),
            presence.get("prompt_open_client"),
            presence.get("prompt_open_why"),
        ),
        *locks_line,
        *_presence_lock_lines(presence.get("recent_locks")),
        *_presence_recent_lines(presence.get("recent_prompts")),
    ]


def _agent_status_payload() -> dict[str, Any]:
    """Report whether the agent is running, without spawning one just to check."""
    try:
        response = agent_client.call("status", spawn=False)
    except agent_client.AgentUnreachableError as exc:
        payload: dict[str, Any] = {"agent_running": True, "reachable": False, "error": str(exc)}
    except agent_client.AgentUnavailableError:
        payload = {"agent_running": False}
    except RuntimeError as exc:
        # See the matching handler in `_agent_lock_payload` - a hostile
        # runtime dir must not surface as an unhandled traceback here either.
        payload = {"agent_running": False, "reachable": False, "error": str(exc)}
    else:
        agent_version = response.get("agent_version")
        payload = {
            "agent_running": True,
            "agent_version": agent_version,
            "agent_pid": response.get("agent_pid"),
            "cached_profiles": response.get("cached_profiles", []),
        }
        # Issue #897: how often the device owner was asked. An agent from before that change
        # does not send it, and `agent status` then simply has nothing to show.
        if isinstance(response.get("presence"), dict):
            payload["presence"] = response["presence"]
        payload.update(_agent_version_skew(agent_version))
    # Issue #408: an agent on a legacy/orphaned socket path is invisible to
    # the check above (it only ever reaches the one socket this build
    # resolves to) - report it regardless of whether the primary agent
    # above is running at all.
    orphaned = [instance.as_dict() for instance in agent_processes.orphaned_agent_instances()]
    if orphaned:
        payload["orphaned_agents"] = orphaned
    return payload


def _agent_stop_payload(*, stop_all: bool = False) -> dict[str, Any]:
    """Shut the agent process down entirely (unlike `lock`, which keeps it running).

    Issue #401: `blumkin upgrade` only swaps the package on disk, so an
    already-running agent keeps serving the *previous* build (and its
    cached credentials) until something retires it - this is that
    something. `spawn=False` mirrors `_agent_lock_payload`: shutting down
    must never itself spawn a fresh agent just to shut it down again.

    `stop_all` (issue #408) additionally stops every orphaned agent found
    on a legacy socket path - the primary agent's own reachability above
    is unaffected either way.
    """
    try:
        response = agent_client.call("shutdown", spawn=False)
    except agent_client.AgentUnreachableError as exc:
        payload: dict[str, Any] = {
            "agent_running": True,
            "reachable": False,
            "stopped": False,
            "error": str(exc),
            "ok": False,
        }
    except agent_client.AgentUnavailableError:
        payload = {"agent_running": False, "stopped": True}
    except RuntimeError as exc:
        # See the matching handler in `_agent_lock_payload`.
        payload = {
            "agent_running": False,
            "reachable": False,
            "stopped": False,
            "error": str(exc),
            "ok": False,
        }
    else:
        stopped = _shutdown_confirmed(response)
        error = response.get("error")
        payload = {"agent_running": True, "stopped": stopped, "ok": stopped}
        if not stopped and error:
            payload["error"] = error
    if stop_all:
        stopped_orphans = []
        for instance in agent_processes.orphaned_agent_instances():
            response = agent_client.call_at(instance.socket_path, "shutdown")
            stopped_orphans.append({**instance.as_dict(), "stopped": _shutdown_confirmed(response)})
        if stopped_orphans:
            payload["orphaned_agents"] = stopped_orphans
    return payload


def _agent_version_skew(agent_version: object) -> dict[str, Any]:
    """Flag a running agent that is older than this CLI's own build.

    Issue #401: `blumkin upgrade` swaps the package on disk, but a
    long-lived agent process keeps running the code (and holding the
    cached credentials) it was originally spawned with, and nothing
    previously surfaced that drift to the operator. Only a plain string
    mismatch - not a semver comparison - since an older agent could in
    principle report a *newer* version too (e.g. a downgrade), and either
    direction is equally worth flagging as "not what this CLI build is".
    """
    if not isinstance(agent_version, str) or not agent_version:
        return {}
    cli_version = package_version()
    if agent_version == cli_version:
        return {"version_skew": False}
    return {
        "version_skew": True,
        "cli_version": cli_version,
        "version_skew_hint": (
            f"agent is running {agent_version}, this CLI is {cli_version} - "
            "run `blumkin agent stop` to retire the old agent"
        ),
    }


def _finite_wait(ctx: click.Context, param: click.Parameter, value: float | None) -> float | None:
    """Reject `nan`, which a numeric range check lets through."""
    if value is not None and math.isnan(value):
        raise click.BadParameter("must be a number of seconds, got nan")
    return value


def _finite_speed(ctx: click.Context, param: click.Parameter, value: float | None) -> float | None:
    """Reject `nan` for a speed, which a numeric range check lets through."""
    if value is not None and math.isnan(value):
        raise click.BadParameter("must be a number from the allowed range, got nan")
    return value


def _browser_action(
    ctx: click.Context,
    as_json_flag: bool,
    task: str,
    call: Callable[[], dict[str, Any]],
    done: str,
    notes: Callable[[dict[str, Any]], list[str]] | None = None,
) -> None:
    """Run one guarded browser action and render its result (`notes` adds lines to the text)."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        payload = call()
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=task)
    if as_json:
        emit_json(payload)
        return
    emit_lines([f"{task}: {done}", *(notes(payload) if notes else [])])


def _goto_notes(payload: dict[str, Any]) -> list[str]:
    """The line `goto` adds when the task's model page did not show within the wait."""
    if not payload.get("landmark_timeout"):
        return []
    if payload.get("landmark_settled"):
        return [
            f"  warning: the page stopped changing after {payload['waited_for_page_s']}s without "
            "showing any landmarks of the model's pages for this address (it may still be "
            "loading, or the model may be out of date); read the page before acting on it"
        ]
    return [
        f"  warning: none of the model's pages for this address showed its landmarks within "
        f"{payload['waited_for_page_s']}s; read the page before acting on it"
    ]


def _raise_option[F: Callable[..., Any]](command: F) -> F:
    """`--no-raise` for the commands that wait for you to sign in in the task's window."""
    return click.option(
        "--raise/--no-raise",
        "raise_window",
        default=True,
        show_default=True,
        help="Bring the task's browser window to the front when you are needed there (macOS).",
    )(command)


def _settle_option[F: Callable[..., Any]](command: F) -> F:
    """`--no-settle` for the field commands that wait for the page afterwards by default."""
    return click.option(
        "--settle/--no-settle",
        "settle",
        default=True,
        show_default=True,
        help="After the action, wait (briefly, bounded) for the page to settle and report "
        "where it ended.",
    )(command)


def _frame_options[F: Callable[..., Any]](command: F) -> F:
    """`--frame` and `--host`: act inside a child frame, which a page on another host may use."""
    for option in (
        click.option(
            "--host",
            default=None,
            help=(
                "Act inside the one child frame on this host (the order of the frames does not "
                "matter); with --frame, refuse unless that frame is on this host."
            ),
        ),
        click.option(
            "--frame",
            type=click.IntRange(min=1),
            default=None,
            help=(
                "Act inside child frame N (see `browser frames`); with allowed_hosts declared "
                "it must be on one."
            ),
        ),
    ):
        command = option(command)
    return command


def _field_options[F: Callable[..., Any]](command: F) -> F:
    """The options `browser fill`, `select` and `upload` share to single out one field."""
    options = [
        click.option(
            "--exact",
            is_flag=True,
            help="Match the whole label, not a case-insensitive part of it.",
        ),
        click.option(
            "--frame",
            type=click.IntRange(min=1),
            default=None,
            help=(
                "Work inside child frame N (see `browser frames`); with allow"
                "ed_hosts declared it must be on one."
            ),
        ),
        click.option(
            "--host",
            default=None,
            help=(
                "Work inside the one child frame on this host (the order of the frames does not "
                "matter); with --frame, refuse unless that frame is on this host."
            ),
        ),
        click.option(
            "--nth",
            type=click.IntRange(min=1),
            default=None,
            help="Which match to use, 1-based in DOM order, when the label is repeated "
            "(default: refuse more than one and list them).",
        ),
        click.option(
            "--role",
            default=None,
            help="Find the field by accessible role and name (for example textbox, combobox).",
        ),
    ]
    for option in reversed(options):
        command = option(command)
    return command


def _card_landing_lines(clicked: str, card: dict[str, Any]) -> list[str]:
    """What a click that landed on a time card says about it (#1041).

    An `Add` for a period that already has a card opens that card with no warning, so the
    result names the status and the period and, for a card that is not a draft any more, says
    to enter nothing.
    """
    withheld = card.get("status_withheld", False)
    status = sanitize_terminal(card["status"] or "no status shown")
    period = f"{sanitize_terminal(card['start'])} to {sanitize_terminal(card['end'])}"
    if withheld:
        lines = [
            "time card (page text, untrusted): status withheld (it read like an instruction), "
            f"{period}"
        ]
    else:
        lines = [f"time card (page text, untrusted): {status}, {period}"]
    if status in _CLOSED_CARD_STATUSES:
        if clicked.strip().lower() == "add":
            lines.append(
                f"this period already has a card ({status}): the Add opened it instead of "
                "creating a new one"
            )
        lines.append(f"a {status} card takes no more hours: enter nothing and tell the user")
    return lines


def _field_action(
    ctx: click.Context,
    as_json_flag: bool,
    task: str,
    call: Callable[[], dict[str, Any]],
    done: str,
) -> None:
    """Like `_browser_action`, and for fill and select also says what the field now holds."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        payload = call()
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=task)
    if as_json:
        emit_json(payload)
        return
    lines = [f"{task}: {done}"]
    if payload.get("matches") is False:
        if "read_back" in payload:
            lines.append(
                f"  the field now holds {sanitize_terminal(payload['read_back'])!r}, "
                "not what was set"
            )
        else:
            lines.append("  the field does not hold what was set (its value is not shown)")
    if payload.get("settled") is False:
        lines.append("  warning: the page was still changing, so what is shown may be stale")
    if payload.get("url"):
        lines.append(f"  now on: {payload['url']}")
    if payload.get("heading"):
        lines.append(f"  heading (page text, untrusted): {sanitize_terminal(payload['heading'])}")
    if "persisted" in payload:  # an upload: what the page shows of the file
        if payload["persisted"] == "input":  # a native input: its own file list is the evidence
            lines.append("  the file input holds the file (the browser's own widget shows it)")
        else:
            lines.append(f"  the page shows the file: {payload['persisted']}")
        if "attached" in payload:
            lines.append(f"  the intended file is attached: {payload['attached']}")
        lines.extend(
            f"  warning: {sanitize_terminal(text)}" for text in payload.get("warnings", ())
        )
    emit_lines(lines)


def _private_value(
    value: str | None,
    from_stdin: bool,
    prompt: str,
    *,
    as_json: bool,
    stdin_flag: str = "--stdin",
    value_noun: str = "a value argument",
) -> str:
    """A value given as an argument, on stdin (bounded, one trailing newline dropped), or asked
    for at a hidden prompt, so a sensitive value need not land in shell history or `ps`."""
    if value is not None and from_stdin:
        _emit_error(
            error="usage_error",
            message=f"Expected {value_noun} or {stdin_flag}, got both",
            as_json=as_json,
        )
        raise SystemExit(EXIT_USAGE)
    if value is not None:
        return value
    if from_stdin:
        limit = 1_000_000
        raw = sys.stdin.read(limit + 1)
        if len(raw) > limit:
            _emit_error(
                error="usage_error",
                message=f"The value on stdin is longer than {limit} characters",
                as_json=as_json,
            )
            raise SystemExit(EXIT_USAGE)
        return raw.removesuffix("\n").removesuffix("\r")
    if not sys.stdin.isatty():
        _emit_error(
            error="usage_error",
            message=f"Expected {value_noun} or {stdin_flag}, got neither (stdin is not a TTY)",
            as_json=as_json,
        )
        raise SystemExit(EXIT_USAGE)
    return click.prompt(prompt, hide_input=True, default="", show_default=False, err=True)


def _refused_choice(question: str, choices: Sequence[str]) -> str:
    """The sentence for a choice question that got no valid answer."""
    return f"No valid answer to {question.rstrip(' ?:.')!r}: pick one of {', '.join(choices)}."


def _rehome_message(exc: BaseException, private: bool) -> str:
    """A rehome failure's text; a private run names the kind of failure, never a path or amount."""
    if not private:
        return str(exc)
    if isinstance(exc, AlreadyFiledError):
        return "This receipt is already filed (the same content); use its existing reference"
    return (
        f"The receipt could not be filed ({type(exc).__name__}); rerun without --private to see why"
    )


def _require_value(value: str, what: str, *, as_json: bool) -> str:
    """Refuse an empty value read from stdin or a prompt (it would clear a field or match one)."""
    if not value:
        _emit_error(
            error="usage_error", message=f"Expected {what}, got an empty one", as_json=as_json
        )
        raise SystemExit(EXIT_USAGE)
    return value


def _require_frame_for_host(frame: int | None, host: str | None) -> None:
    if host is not None and frame is None:
        raise click.UsageError("--host needs --frame")


def _timing_line(timing: Mapping[str, Any]) -> str:
    """`timing: 5.75s (1 click 1.5s, 2 fill 4.25s)` from a result's or an error's timing."""
    each = ", ".join(f"{t['step']} {t['action']} {t['seconds']:g}s" for t in timing["steps"])
    return f"timing: {timing['total_seconds']:g}s ({each})"


def _browser_fail(
    exc: BaseException, *, as_json: bool, task: str, restart_note: str | None = None
) -> NoReturn:
    """Map a browser-command failure onto the standard error envelope and exit code.

    `restart_note` is the launch's `browser_args_note`, kept in the error so a `launch --open`
    that fails after the browser started does not lose the advice (#987).
    """
    hint: str | None = None
    # A flow run that ended in an error carries how long each of its steps took (#1045).
    step_timing = getattr(exc, "step_timing", None)
    if step_timing and not as_json:
        click.echo(_timing_line(step_timing), err=True)
    if isinstance(exc, TaskNotFoundError):
        slug, code = "not_found", EXIT_NOT_FOUND
        hint = f"Create it first: `blumkin browser profile create {task or 'TASK'}`."
    elif isinstance(exc, RehomeError):
        slug, code = "usage_error", EXIT_USAGE
        hint = "Use the `ref` that `receipts rehome --private` printed, with its --instance."
    elif isinstance(exc, BrowserAccountError):
        slug, code = "browser_not_signed_in", EXIT_OTHER
        hint = (
            "Sign the browser itself in (profile icon, Sign in, MFA) and run the command again; "
            f"`blumkin browser status {task or 'TASK'}` shows the accounts it is signed in to."
        )
    elif isinstance(exc, SignInNotAuthorizedError):
        slug, code = "sign_in_not_authorized", EXIT_OTHER
        hint = (
            f"Set `sign_in_account = true` under [browser.tasks.{task or 'TASK'}] in config.toml, "
            "and make sure the profile has its address (`profiles set-email`)."
        )
    elif isinstance(exc, SignInRefusedError):
        slug, code = "sign_in_refused", EXIT_OTHER
        hint = "Pick the account yourself in the browser window; blumkin never types credentials."
    elif isinstance(exc, AddressNotAuthorizedError):
        slug, code = "address_not_authorized", EXIT_OTHER
        hint = (
            f"Set `use_profile_address = true` under [browser.tasks.{task or 'TASK'}] in "
            "config.toml if this task should read the profile's address."
        )
    elif isinstance(exc, AddressNotSetError):
        slug, code = "not_found", EXIT_NOT_FOUND
        hint = "Store one with `blumkin profiles set-address` (it prompts, or use --stdin)."
    elif isinstance(exc, SetupError):
        slug, code = "narration_setup_failed", EXIT_OTHER
        hint = "Nothing half-installed is used; fix what the message says and run it again."
    elif isinstance(exc, SubmitBlockedError):
        slug, code = "submit_blocked", EXIT_OTHER
    elif isinstance(exc, UploadBlockedError):
        slug, code = "upload_blocked", EXIT_OTHER
    elif isinstance(exc, DownloadBlockedError):
        slug, code = "download_blocked", EXIT_OTHER
    elif isinstance(exc, AccessBlockedError):
        slug, code = "access_blocked", EXIT_OTHER
        hint = (
            "Sign the profile's browser in to the work account (profile icon, Sign in, the "
            "account, MFA), then run the original `blumkin browser goto "
            f"{task or 'TASK'}` command again, with its URL if it had one; blumkin never types "
            "credentials."
        )
    elif isinstance(exc, SignInTimeoutError):
        slug, code = "sign_in_timeout", EXIT_OTHER
        hint = (
            "Sign in by hand in the browser window, then run "
            f"`blumkin browser goto {task or 'TASK'}` again (the browser keeps running)."
        )
    elif isinstance(exc, HostBlockedError):
        slug, code = "host_blocked", EXIT_OTHER
    elif isinstance(exc, BrowserActionError):
        slug, code = "browser_action_failed", EXIT_OTHER
    elif isinstance(exc, BrowserDependencyError):
        slug, code = "browser_dependency", EXIT_OTHER
        hint = (
            "Restore playwright with `uv sync --reinstall-package playwright` "
            "in the blumkin clone, `uv tool install -e . --reinstall`, or "
            "`uv tool upgrade blumkin --reinstall-package playwright`, then retry."
        )
    elif isinstance(exc, BrowserNoPageError):
        slug, code = "browser_no_page", EXIT_OTHER
        hint = (
            "The browser is running but has no open page: open a tab in its window, or "
            f"close it (`blumkin browser close {task or 'TASK'}`) and launch it again with "
            "`--open`."
        )
    elif isinstance(exc, BrowserProtocolError):
        slug, code = "browser_attach_failed", EXIT_OTHER
        hint = (
            "The browser is running but attaching to it over DevTools failed; try the command "
            f"again, or close it (`blumkin browser close {task or 'TASK'}`) and launch it again."
        )
    elif isinstance(exc, BrowserAttachError):
        slug, code = "browser_not_running", EXIT_OTHER
        hint = f"Launch it first: `blumkin browser launch {task or 'TASK'}`, then sign in."
    elif isinstance(exc, DraftNotFoundError):
        slug, code = "not_found", EXIT_NOT_FOUND
        hint = f"Run `blumkin browser explore observe {task or 'TASK'} PAGE` first."
    elif isinstance(exc, ExploreRefusedError):
        slug, code = "explore_refused", EXIT_OTHER
    elif isinstance(exc, (ExploreNeedsConfirmationError, PageIdError)):
        slug, code = "usage_error", EXIT_USAGE
    elif isinstance(exc, LedgerNotFoundError):
        slug, code = "not_found", EXIT_NOT_FOUND
        hint = f"Start it with `blumkin browser ledger begin {task or 'TASK'} INSTANCE`."
    elif isinstance(exc, LedgerJournalError):
        slug, code = "ledger_invalid", EXIT_OTHER
    elif isinstance(exc, LedgerError):
        slug, code = "usage_error", EXIT_USAGE
    elif isinstance(exc, ModelNotFoundError):
        slug, code = "not_found", EXIT_NOT_FOUND
        hint = (
            f"Explore and save one first: `blumkin browser explore observe {task or 'TASK'} PAGE`."
        )
    elif isinstance(exc, FlowSpecError):
        slug, code = "usage_error", EXIT_USAGE
    elif isinstance(exc, SiteModelError):
        slug, code = "model_invalid", EXIT_OTHER
    elif isinstance(exc, HandoffError):
        slug, code = "usage_error", EXIT_USAGE
    elif isinstance(exc, BrowserNotFoundError):
        slug, code = "browser_not_found", EXIT_NOT_FOUND
    elif isinstance(exc, WindowRaiseError):
        slug, code = "window_raise_failed", EXIT_OTHER
        hint = "Raise the browser window by hand; the task's browser keeps running."
    elif isinstance(exc, BrowserCloseError):
        slug, code = "browser_close_failed", EXIT_OTHER
        hint = (
            f"Close its window by hand, or retry with `blumkin browser close {task or 'TASK'} "
            "--force` to kill it."
        )
    elif isinstance(exc, BrowserLaunchError):
        slug, code = "browser_launch_failed", EXIT_OTHER
    elif isinstance(exc, (ProfileBusyError, ProfileInUseError)):
        slug, code = "profile_in_use", EXIT_OTHER
        if isinstance(exc, ProfileBrowserRunningError):
            hint = f"Close its browser first: `blumkin browser close {task or 'TASK'}`."

    elif isinstance(exc, ProviderConfigError):
        slug, code = "usage_error", EXIT_USAGE
    elif isinstance(exc, (BrowserConfigError, BrowserProfileError)):
        slug, code = "usage_error", EXIT_USAGE
    else:
        unmapped_extra: dict[str, Any] = {}
        if restart_note:
            unmapped_extra["browser_args_note"] = restart_note
        if step_timing:
            unmapped_extra["timing"] = step_timing
        if unmapped_extra:
            # An error this mapping does not know: classify it as elsewhere, but keep the note
            # and the timing of the steps that ran.
            info = classify_exception(exc)
            if restart_note and not as_json:
                click.echo(f"note: {sanitize_terminal(restart_note)}", err=True)
            _emit_error(
                error=info.slug,
                message=info.message,
                as_json=as_json,
                hint=info.hint,
                agent_instructions=info.agent_instructions,
                retry_after_seconds=info.retry_after_seconds,
                extra=unmapped_extra,
            )
            raise SystemExit(info.exit_code) from exc
        _fail(exc, as_json=as_json)
    chain = getattr(exc, "chain", None)  # the redirect chain of a `goto` that did not finish
    extra: dict[str, Any] = {}
    if chain:
        extra["chain"] = chain
    if step_timing:
        extra["timing"] = step_timing
    if restart_note:
        extra["browser_args_note"] = restart_note
        if not as_json:
            click.echo(f"note: {sanitize_terminal(restart_note)}", err=True)
    _emit_error(
        error=slug,
        message=str(exc),
        as_json=as_json,
        hint=hint,
        extra=extra or None,
    )
    raise SystemExit(code) from exc


def _raise_quietly(task: str) -> None:
    """Raise the task's window and drop the answer (for a hook that wants no value)."""
    _try_raise(task)


def _try_raise(task: str) -> dict[str, Any]:
    """Raise the task's window without ever failing the command that asked for it."""
    if sys.platform != "darwin":
        return {}  # nothing to raise off macOS: no entry at all, rather than a failure per launch
    try:
        payload = raise_task_window(config_dir(), task)
    except Exception as exc:  # noqa: BLE001 - best effort: the browser is running either way
        return {"raised": False, "reason": _clean_line(str(exc))}
    return {
        "raised": True,
        "title": redact_addresses(payload["title"]),
        "untrusted": payload["untrusted"],
    }


def _browser_profile_lines(payload: dict[str, Any]) -> list[str]:
    profiles = payload["profiles"]
    if not profiles:
        return ["no browser profiles (create one with `blumkin browser profile create TASK`)"]
    lines: list[str] = []
    for entry in profiles:
        state = f"running ({entry['endpoint']})" if entry["running"] else "not running"
        if entry["running"] and entry.get("pid"):
            state += f", process {entry['pid']}"
        if entry.get("shared_profile") and entry["shared_profile"] != entry["task"]:
            state += f", shared profile {entry['shared_profile']}"
        if entry.get("attached"):
            state += f", attached: {', '.join(entry['attached'])}"
        lines.append(f"{entry['task']}: {state}")
        accounts = entry.get("browser_accounts") or []
        lines.append(
            "  browser signed in to: "
            + (sanitize_terminal(", ".join(accounts)) if accounts else "no account (not signed in)")
        )
        if entry.get("note"):
            lines.append(f"  note: {entry['note']}")
    return lines


def _clean_line(text: str) -> str:
    """One printable line: whitespace collapsed, control and bidirectional characters gone."""
    return " ".join(sanitize_terminal(_strip_bidi(text)).split())


def _emit_ledger(payload: dict[str, Any], *, as_json: bool, items: bool = False) -> None:
    """Print a ledger status payload: JSON, or its summary line (and items when asked)."""
    if as_json:
        emit_json(payload)
        return
    lines = [f"{payload['task']}/{payload['instance']}: {payload['summary']}"]
    if items:
        lines += [
            f"  {i['kind']} {i['item']}: {i['state']}"
            + (f" ({i['excluded_reason']})" if i.get("excluded_reason") else "")
            for i in payload["items"]
        ]
        if payload.get("on_server") or payload.get("local_only"):
            lines.append(
                f"  on the server (read back): {len(payload['on_server'])}; "
                f"only local or not read back: {len(payload['local_only'])}"
            )
    for held in payload.get("items", ()):
        if held.get("resume"):  # a flow that stopped part way: where, so it is not repeated
            where = held["resume"]["step"]
            flow_name = sanitize_terminal(held["resume"]["flow"])
            if held["resume"].get("unsure"):  # a timeout: the step may have taken effect
                lines.append(
                    f"  {held['kind']} {held['item']}: step {where} of flow {flow_name} ran out "
                    f"of time and may or may not have taken effect; look at the page, then go on "
                    f"with --from-step {where} if it did not, or --from-step {where + 1} if it did"
                )
            else:
                lines.append(
                    f"  {held['kind']} {held['item']}: stopped in flow {flow_name}, go on with "
                    f"--from-step {where}"
                )
    for note in payload.get("decisions") or ():
        if note["answer"] is None:
            lines.append(f"  decision {note['id']} (open): {sanitize_terminal(note['text'])}")
        elif items:
            lines.append(
                f"  decision {note['id']} (answered): {sanitize_terminal(note['text'])} -> "
                f"{sanitize_terminal(note['answer'])}"
            )
    if payload.get("resume"):
        lines.append(f"  {payload['resume']}")
    for warning in payload.get("warnings") or ():
        lines.append(f"  warning: {warning}")
    if payload.get("browser_closed") is True:
        lines.append("  the task browser was closed (its profile is kept)")
    elif payload.get("browser_closed") is False:
        lines.append("  no task browser was running")
    emit_lines(lines)


def _loop_fail(exc: BaseException, *, as_json: bool) -> NoReturn:
    """Map a loop-command failure onto the standard error envelope and exit code."""
    if isinstance(exc, (AgentItemNotFoundError, LoopTriggerNotFoundError)):
        slug, code = "not_found", EXIT_NOT_FOUND
    elif isinstance(exc, AgentReplyError):
        slug, code = "reply_failed", EXIT_OTHER
    elif isinstance(
        exc,
        (
            AgentSessionError,
            AgentTaskError,
            LoopConfigError,
            LoopInitError,
            LoopServiceError,
            OSError,
            ProviderConfigError,
        ),
    ):
        slug, code = "usage_error", EXIT_USAGE
    else:
        _fail(exc, as_json=as_json)
    _emit_error(error=slug, message=str(exc), as_json=as_json)
    raise SystemExit(code) from exc


def _orphaned_agent_lines(payload: dict[str, Any]) -> list[str]:
    """Human-readable lines for `payload["orphaned_agents"]`, or `[]`."""
    orphaned = payload.get("orphaned_agents") or []
    if not orphaned:
        return []
    lines = [
        f"warning: {len(orphaned)} orphaned agent(s) running on other socket paths - "
        "run `blumkin agent stop --all` to retire them"
    ]
    lines.extend(
        f"  orphaned: pid={item.get('pid')} version={item.get('version')} "
        f"socket={item.get('socket_path')}"
        for item in orphaned
    )
    return lines


def _check_lines(path: str, result: dict[str, Any]) -> list[str]:
    verdict = "ok" if result["ok"] else "FAILED"
    lines = [
        f"PDF check {verdict}: {sanitize_terminal(path)} "
        f"({result['pages']} pages, {result['images']} images)"
    ]
    lines.extend(f"  problem: {_clean_line(problem)}" for problem in result["problems"])
    return lines


def _export_lines(payload: dict[str, Any]) -> list[str]:
    if payload["pdf"] is None:
        lines = ["Nothing was written: the rendered PDF failed its check."]
    else:
        lines = [
            f"PDF:  {sanitize_terminal(payload['pdf'])}",
            f"text: {sanitize_terminal(payload['text'])}",
            f"json: {sanitize_terminal(payload['json'])}",
        ]
    if payload["tracking_pixels_removed"]:
        lines.append(f"  removed {payload['tracking_pixels_removed']} tracking pixel(s)")
    lines.extend(_check_lines(payload["pdf"] or "(rendered PDF)", payload["check"]))
    lines.extend(format_injection_warning_banner(payload["injection_warning"]))
    return lines


def _parse_new_since(text: str) -> float:
    """Epoch seconds for `--new-since`: now minus a duration, or an ISO UTC time."""
    value = text.strip()
    span = _NEW_SINCE_SPAN.fullmatch(value)
    if span and any(span.groups()):
        weeks, days, hours, minutes, seconds = (int(part or 0) for part in span.groups())
        total = ((weeks * 7 + days) * 24 + hours) * 3600 + minutes * 60 + seconds
        if total > 0:
            return time.time() - total
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError(
            "Expected --new-since as a duration like 30m, 2h or 1d, or a UTC time like "
            f"2026-10-30T14:00:00Z, got {text!r}"
        ) from None
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)).timestamp()


def _summary_lines(summary: dict[str, Any]) -> list[str]:
    lines = []
    for row in summary["rows"]:
        name = sanitize_terminal(_strip_bidi(Path(row["path"]).name))
        amount = _clean_line(f"{row['total'] or '?'} {row['currency'] or '?'}")
        vendor = _clean_line(row["vendor"] or "(unknown vendor)")
        day = _clean_line(row["date"] or "(no date)")
        lines.append(f"{row['action']:<6} {day:<10}  {vendor}  {amount}  {name}")
        if row["reason"]:
            lines.append(f"         {_clean_line(row['reason'])}")
    totals = ", ".join(f"{amount} {code}" for code, amount in summary["grand_totals"].items())
    lines.append(f"Grand total to file: {totals or '0.00'} ({summary['filing']} receipts)")
    if summary["dropping"]:
        lines.append(f"{summary['dropping']} copies would be dropped (nothing is deleted).")
    if summary["needs_review"]:
        lines.append(f"{summary['needs_review']} need review: ask the user before filing them.")
    lines.append("Confirm this table with the user, then rehome each `file` row with --yes.")
    return lines


def _receipt_field_line(name: str, field: dict[str, Any]) -> str:
    note = f" - {sanitize_terminal(field['note'])}" if field["note"] else ""
    if field["value"] is None:
        return f"  {name}: (unreadable){note}"
    value = sanitize_terminal(str(field["value"]))
    return f"  {name}: {value} ({field['confidence']}){note}"


def _receipt_file_line(entry: dict[str, Any]) -> str:
    # Spaces are kept as they are: the printed name is the one a user copies into `receipts read`.
    name = sanitize_terminal(_strip_bidi(entry["name"]))
    return f"{name} ({entry['size']} bytes, {entry['modified']}, arrived {entry['added']})"


def _shutdown_confirmed(response: dict[str, Any] | None) -> bool:
    """Whether a `shutdown` reply means the probed process actually is (or is
    about to be) gone.

    A legacy/stale agent answers `shutdown` with `{"ok": false, "error":
    "protocol_mismatch"}` - it already committed to shutting itself down
    before replying at all (see `dispatch` in `rust-agent/src/server.rs`),
    so this is the success case `version_skew_hint` asks the operator to
    trigger, not a failure (PR #404 review). Shared by `_agent_stop_payload`
    (both its primary and `--all` orphan branches) and
    `_find_stale_processes`, so all three read this reply identically
    (PR #409 review: two of the three previously read it as a failure).
    """
    return bool(response and (response.get("ok") or response.get("error") == "protocol_mismatch"))


def _strip_bidi(text: str) -> str:
    """`text` without the bidirectional controls that can reorder or disguise what is shown."""
    return re.sub("[\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]", "", text)


def _stopped_orphan_lines(payload: dict[str, Any]) -> list[str]:
    """Human-readable lines for `payload["orphaned_agents"]` after `--all`, or `[]`."""
    orphaned = payload.get("orphaned_agents") or []
    if not orphaned:
        return []
    stopped_count = sum(1 for item in orphaned if item.get("stopped"))
    lines = [f"also stopped {stopped_count} orphaned agent(s):"]
    lines.extend(
        f"  {'stopped' if item.get('stopped') else 'stop failed'}: pid={item.get('pid')} "
        f"version={item.get('version')} socket={item.get('socket_path')}"
        for item in orphaned
    )
    return lines


def _as_json(ctx: click.Context, as_json_flag: bool) -> bool:
    value = bool(ctx.obj.get("as_json") or as_json_flag)
    ctx.obj["as_json"] = value
    return value


def _ask_choice(
    question: str, choices: Sequence[str], *, default: str, err: bool = False
) -> str | None:
    """One of `choices` through the shared dialog (issue #1028): Enter takes the default.

    Ctrl+C or a closed input aborts the command (`click.Abort`). None means three answers named
    no choice: each caller reports that in its own error format (`_refused_choice` words it), so
    a later step never runs on a guess.
    """

    def ask(prompt: str) -> str:
        return click.prompt(prompt, default="", show_default=False, prompt_suffix="", err=err)

    enabled = dialog.color_enabled(sys.stderr if err else sys.stdout)
    return dialog.choose(ask, question, choices, default=default, enabled=enabled)


def _ask_yes_no(question: str, *, default: bool = False, err: bool = False) -> bool:
    """A yes/no question through the shared dialog (issue #1028): Enter takes the default.

    Ctrl+C or a closed input aborts the whole command (`click.Abort`), as `click.confirm` did,
    so a later step is never run on the strength of a cancelled question. Colour follows the
    stream the prompt is written to.
    """

    def ask(prompt: str) -> str:
        return click.prompt(prompt, default="", show_default=False, prompt_suffix="", err=err)

    enabled = dialog.color_enabled(sys.stderr if err else sys.stdout)
    return dialog.confirm(ask, question, default=default, enabled=enabled)


def _auth_status_next_steps(status: dict[str, Any]) -> list[str]:
    """Prescriptive fixes for an unhealthy `auth status`, cached-data only.

    Mirrors `doctor`'s problem list so the two commands never disagree on the
    remediation for the same underlying fact, but only reads fields
    `status_dict()` already returned - no extra keyring round trip (the
    vaulted-client-id check `doctor` affords itself) and no live email probe,
    matching this command's "cached data only" contract (issue #368 review:
    a diagnosis without a next step just makes the operator go read the
    source).
    """
    steps: list[str] = []
    if not status.get("client_id_configured"):
        steps.append(
            "client_id missing in config.toml (`auth status` does not read the OS keychain, "
            "where it may be vaulted: `blumkin doctor` checks it) — run: blumkin auth setup "
            "if it is not vaulted either"
        )
    if not status.get("token_cache") or not status.get("auth_record"):
        steps.append("no token cache / auth record yet — run: blumkin auth login")
    missing_scopes = status.get("missing_scopes") or []
    if missing_scopes:
        steps.append("missing scopes: " + ", ".join(missing_scopes) + " — run: blumkin auth login")
    if status.get("access_token_expired") and not status.get("refresh_token_present"):
        steps.append(
            "access token expired and no refresh token is cached — run: blumkin auth login"
        )
    return steps


def _auth_status_payload(config: BlumkinConfig | None = None) -> dict[str, Any]:
    """Auth-status fields plus the resolved build, account, and capabilities.

    ``account`` reads the cached ``config.toml`` label (written once at
    onboarding by `_populate_profile_email_once`) rather than probing live -
    on Google, ``account_email()`` is a live Gmail call, which would make
    `auth status` block on the network and contradict the "cached data only"
    contract this command and `capabilities` both advertise. A never-logged-in
    or drifted profile leaves it ``None``.
    """
    cfg = config or _load_config()
    payload = dict(_workspace(cfg).auth_status())
    payload.update(build_status_fields())
    payload["account"] = cfg.email or None
    payload["capabilities"] = capability_summary(
        provider=cfg.provider, granted_scopes=payload.get("granted_scopes") or []
    )
    payload["next_steps"] = _auth_status_next_steps(payload)
    return payload


def _completion_install_path(shell: str) -> Path:
    """Conventional per-user path for a shell's blumkin completion script."""
    xdg_data = _xdg_base("XDG_DATA_HOME", Path.home() / ".local" / "share")
    if shell == "bash":
        return xdg_data / "bash-completion" / "completions" / "blumkin.bash"
    if shell == "fish":
        xdg_config = _xdg_base("XDG_CONFIG_HOME", Path.home() / ".config")
        return xdg_config / "fish" / "completions" / "blumkin.fish"
    return xdg_data / "zsh" / "site-functions" / "_blumkin"


def _cli_as_json() -> bool:
    ctx = click.get_current_context(silent=True)
    if ctx is None or not isinstance(ctx.obj, dict):
        return False
    return bool(ctx.obj.get("as_json"))


def _emit_error(
    *,
    error: str,
    message: str,
    as_json: bool,
    hint: str | None = None,
    agent_instructions: str | None = None,
    retry_after_seconds: float | None = None,
    extra: dict[str, Any] | None = None,
) -> None:
    """`emit_error` that falls back to `_DEFAULT_HINTS[error]` when no hint is given."""
    emit_error(
        extra=extra,
        error=error,
        message=message,
        as_json=as_json,
        hint=hint or _DEFAULT_HINTS.get(error),
        agent_instructions=agent_instructions,
        retry_after_seconds=retry_after_seconds,
    )


def _load_config() -> BlumkinConfig:
    """Load config for the active command, cached on the Click context.

    A single command (``_dispatch`` / ``_dispatch_soft``) calls this once directly
    and once more inside the default-argument path of ``_workspace()`` - without
    caching, that means two fresh ``config.toml`` parses per command, and a
    preferences conflict warning (``blumkin.config._preferences_config``) firing
    twice on stderr for one invocation.
    """
    ctx = click.get_current_context(silent=True)
    profile: str | None = None
    if ctx is not None and isinstance(ctx.obj, dict):
        cached = ctx.obj.get("_loaded_config")
        if isinstance(cached, BlumkinConfig):
            return cached
        raw = ctx.obj.get("profile")
        if isinstance(raw, str) and raw.strip():
            profile = raw.strip()
    try:
        cfg = load_config(profile=profile)
    except ProviderConfigError as exc:
        _emit_error(error="usage_error", message=str(exc), as_json=_cli_as_json())
        raise SystemExit(EXIT_USAGE) from exc
    if ctx is not None and isinstance(ctx.obj, dict):
        ctx.obj["_loaded_config"] = cfg
    return cfg


def _populate_profile_email_once() -> str | None:
    """Record the signed-in address in config.toml, once, at onboarding.

    Only writes when the profile has no ``email`` key yet: after that the value is
    a stable operator-set label, not a live mirror (``blumkin doctor`` reports
    drift instead of silently rewriting it). Entirely best-effort - resolving or
    writing must never fail an otherwise successful login.
    """
    try:
        cfg = _load_config()
        if cfg.email:
            return None
        address = _workspace(cfg).account_email()
        if not address:
            return None
        written = set_profile_email(
            cfg.config_path,
            profile=cfg.profile,
            email=address,
        )
    except Exception:
        return None
    return address if written else None


def _print_version(ctx: click.Context, _param: click.Parameter, value: bool) -> None:
    """``--version`` callback: package version, short commit, resolved binary path."""
    if not value or ctx.resilient_parsing:
        return
    click.echo(build_info())
    click.echo(f"running from {running_command_path()}")
    status = current_status(running_commands=list(getattr(ctx.command, "commands", {})))
    note = status.note() if status is not None else None
    if note:
        click.echo(f"note: {note}")
    ctx.exit()


def _prompt_choice(
    question: str, *, type: click.Choice, default: str, err: bool = False
) -> str | None:
    """`click.prompt(question, type=click.Choice(...), default=...)` through `_ask_choice`."""
    return _ask_choice(question, list(type.choices), default=default, err=err)


def _provider_config_hint(message: str) -> str | None:
    """The client_id hint only applies when the failure is actually about client_id.

    Google's ``ProviderConfigError`` is about ``google_oauth_client_file`` (a
    Desktop-client JSON path), not ``client_id`` - showing the Microsoft-only
    remediation there reproduces the exact misleading-hint failure issue #133
    reports, on the Google config path this time (issue #133 review, round 2).
    """
    if "Could not read the client_id" in message:
        return None  # the keychain failed; the message already says how to recover
    if "client_id" in message and "google_oauth_client_file" not in message:
        return "Set client_id in ~/.config/blumkin/config.toml then retry."
    return None


def _checkout_lines(checkout: Any) -> list[str]:
    if checkout.behind_origin is None:
        origin = "origin comparison unavailable"
    elif checkout.behind_origin == 0:
        origin = "up to date with origin"
    else:
        count = checkout.behind_origin
        origin = f"{count} commit{'' if count == 1 else 's'} behind origin"
    if checkout.dirty is None:
        dirty = "status unknown"
    else:
        dirty = "uncommitted changes" if checkout.dirty else "clean"
    return [
        f"checkout: {checkout.path}",
        f"          branch {checkout.branch or '(detached)'}, {origin}, {dirty}",
    ]


def _editable_upgrade_steps(install: Install, *, as_json: bool) -> list[list[str]]:
    """`upgrade_steps` with each leading command resolved to an absolute path.

    Same source list as `suggested_commands` (both from `upgrade_steps`), so the
    printed / `action_taken` text and the argv actually run cannot diverge.
    """
    return [
        [_require_manager(step[0], as_json=as_json), *step[1:]] for step in upgrade_steps(install)
    ]


def _find_stale_processes(*, before: str | None, after: str | None) -> list[dict[str, Any]]:
    """After a real `blumkin upgrade` action, find and retire processes still
    running the previous (`before`) build (issue #408).

    Called only once an upgrade step has actually run, so every process this
    finds necessarily predates it - except an agent, which can legitimately
    respawn on the new (`after`) build between the upgrade finishing and this
    scan running (e.g. a concurrent skill call); such an agent is already
    current and left alone, not shut down as if it were stale (PR #409
    review):

    - every reachable `blumkin-agent` still on the `before` build (current
      socket plus any orphaned legacy one) is stopped outright - it
      respawns on next use, picking up the new build (mirrors `agent stop`,
      issue #401)
    - every running `blumkin mcp serve` process is only reported (it cannot
      safely be killed out from under its host client) with restart
      guidance and `before` as its known build - it was necessarily
      spawned, and has not since restarted, before this upgrade completed
    """
    found: list[dict[str, Any]] = []
    for instance in agent_processes.discover_agent_instances():
        if after is not None and instance.version == after:
            continue
        response = agent_client.call_at(instance.socket_path, "shutdown")
        stopped = _shutdown_confirmed(response)
        found.append(
            {
                "pid": instance.pid,
                "kind": "agent",
                "build": instance.version,
                "started_at": None,
                "action": "stopped" if stopped else "stop_failed",
            }
        )
    for proc in agent_processes.mcp_serve_processes():
        found.append(
            {
                "pid": proc.pid,
                "kind": "mcp_serve",
                "build": before,
                "started_at": proc.started_at.isoformat() if proc.started_at else None,
                "action": "restart_recommended",
            }
        )
    return found


def _emit_upgrade_result(
    install: Install,
    *,
    action_taken: str | None,
    after: str | None,
    as_json: bool,
    before: str | None,
    running_build: str,
    running_path: Path,
    stale: tuple[str, str] | None,
    stale_processes: list[dict[str, Any]] | None = None,
) -> None:
    if as_json:
        emit_json(
            {
                "ok": True,
                "action_taken": action_taken,
                "checkout": install.checkout.as_dict() if install.checkout is not None else None,
                "from": before,
                "install_method": install.method,
                "managed_path": (
                    str(install.managed_path) if install.managed_path is not None else None
                ),
                "manager": install.manager,
                "metadata_stale": stale is not None,
                "running_from": {"build": running_build, "path": str(running_path)},
                "stale_processes": stale_processes or [],
                "suggested_commands": suggested_commands(install),
                "to": after,
            }
        )
        return
    emit_lines(
        _upgrade_human_lines(
            install,
            action_taken=action_taken,
            after=after,
            before=before,
            stale=stale,
            stale_processes=stale_processes,
        )
    )


def _raise_chat_attachment_error(exc: BaseException, *, as_json: bool) -> NoReturn:
    """Kept for tests that call it directly; delegates to the shared classifier."""
    _fail(exc, as_json=as_json)


def _read_app_version(executable: Path) -> str | None:
    """`upgrade`'s before/after check - see `version.read_installed_version`
    for the shared implementation (also used by `mcp_server`'s own
    staleness check, issue #408)."""
    return read_installed_version(executable)


def _require_manager(name: str, *, as_json: bool) -> str:
    """Resolve `name` on PATH or exit `upgrade_failed` - the install needs it."""
    found = shutil.which(name)
    if found is None:
        _emit_error(
            error="upgrade_failed",
            message=f"`{name}` is not on PATH",
            as_json=as_json,
            hint=f"`blumkin upgrade` needs `{name}` for this install - install it and retry.",
        )
        raise SystemExit(EXIT_OTHER)
    return found


def _run_upgrade_command(cmd: list[str], *, as_json: bool, timeout: int) -> None:
    """Run one upgrade step; emit an error and exit non-zero on any failure."""
    printable = " ".join(cmd)
    try:
        completed = subprocess.run(
            cmd, capture_output=True, check=False, text=True, timeout=timeout
        )
    except subprocess.TimeoutExpired as exc:
        _emit_error(
            error="timeout",
            message=f"`{printable}` timed out",
            as_json=as_json,
            hint=f"Run `{printable}` directly to see where it hangs.",
        )
        raise SystemExit(EXIT_OTHER) from exc
    except OSError as exc:
        _emit_error(
            error="upgrade_failed",
            message=f"could not run `{printable}`: {exc}",
            as_json=as_json,
        )
        raise SystemExit(EXIT_OTHER) from exc
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip()
        _emit_error(
            error="upgrade_failed",
            message=f"`{printable}` failed",
            as_json=as_json,
            hint=detail or f"Run `{printable}` directly for the full output.",
        )
        raise SystemExit(EXIT_OTHER)


def _stale_process_lines(stale_processes: list[dict[str, Any]] | None) -> list[str]:
    """Human-readable lines for `upgrade`'s `stale_processes` (issue #408)."""
    if not stale_processes:
        return []
    lines = [f"stale processes found ({len(stale_processes)}):"]
    for item in stale_processes:
        detail = f"pid={item['pid']} build={item.get('build') or '(unknown)'}"
        if item["kind"] == "agent":
            action = "retired" if item["action"] == "stopped" else "could not retire"
            lines.append(f"  agent {detail}: {action}")
        else:
            lines.append(
                f"  mcp serve {detail}: still running the previous build - restart your "
                "MCP client to pick up the upgrade"
            )
    return lines


def _upgrade_human_lines(
    install: Install,
    *,
    action_taken: str | None,
    after: str | None,
    before: str | None,
    stale: tuple[str, str] | None,
    stale_processes: list[dict[str, Any]] | None = None,
) -> list[str]:
    lines = [f"install: {_INSTALL_METHOD_LABELS.get(install.method, install.method)}"]
    if install.managed_path is not None:
        lines.append(f"         {install.managed_path}")
    if install.checkout is not None:
        lines.extend(_checkout_lines(install.checkout))
    if stale is not None:
        lines.append(
            f"note: installed metadata ({stale[0]}) is stale vs the checkout ({stale[1]}) - "
            "reinstall to re-bake it"
        )

    if install.method == METHOD_UNMANAGED:
        lines.append("blumkin upgrade: not package-managed - nothing to upgrade here.")
        lines.append(
            "  install a managed copy:  uv tool install blumkin  (or  pipx install blumkin)"
        )
        return lines

    if action_taken is None and install.checkout is not None:
        lines.append(
            "blumkin upgrade: an editable / source install is not advanced by a package "
            "upgrade. Run:"
        )
        lines.extend(f"  {command}" for command in suggested_commands(install))
        lines.append("  (or re-run `blumkin upgrade --yes` to run them now)")
        return lines

    if action_taken is not None:
        lines.append(f"ran:  {action_taken}")
    lines.append(f"from: {before or '(unknown)'}")
    lines.append(f"to:   {after or '(run `blumkin --version` to confirm)'}")
    lines.extend(_stale_process_lines(stale_processes))
    return lines


def _require_wo1162425_scopes(*, as_json: bool) -> None:
    """Gate the skills that need the Microsoft add-on scopes from Remedy WO1162425.

    Microsoft-only by construction: WO1162425 is an Entra tenant request for
    Chat.ReadWrite / OnlineMeetings.ReadWrite / People.Read. Google grants the
    equivalent access through its own consent screen, so applying this gate there
    would make those verbs unreachable no matter what the operator consented to.
    """
    cfg = _load_config()
    if cfg.provider is not ProviderKind.MICROSOFT:
        return
    if cfg.wo1162425_scopes:
        return
    _emit_error(
        error="usage_error",
        message=(
            "WO1162425 add-on scopes are disabled. Calendar, mail, and chat read "
            "skills work without them; chat write, meeting skills, people resolve, "
            "and mail auto-reply do not."
        ),
        as_json=as_json,
        hint=(
            "Set wo1162425_scopes = true in config.toml once Remedy WO1162425 has "
            "granted its add-ons (at least Chat.ReadWrite, MailboxSettings.ReadWrite, "
            "OnlineMeetings.ReadWrite, People.Read; see HANDOFF.md, some asks may still "
            "be pending), then delete "
            "the token cache and auth record and run `blumkin auth login`."
        ),
    )
    raise SystemExit(EXIT_USAGE)


def _tz_name(ctx: click.Context, tz_flag: str | None) -> str | None:
    return tz_flag if tz_flag is not None else ctx.obj.get("tz_name")


def _workspace(config: BlumkinConfig | None = None) -> WorkspaceProvider:
    try:
        return get_provider(config if config is not None else _load_config())
    except ProviderConfigError as exc:
        _emit_error(error="usage_error", message=str(exc), as_json=_cli_as_json())
        raise SystemExit(EXIT_USAGE) from exc


def _refresh_signature_probe(config: BlumkinConfig) -> None:
    """Best-effort: detect whether the mail client auto-signs, and cache the answer.

    Run from ``auth login`` / ``doctor``. Any failure - the probe (no Mail scope,
    offline, Graph error) or the state write (read-only / full config dir) -
    leaves the cached state untouched and must never break an otherwise
    successful login, so the whole thing is swallowed.
    """
    try:
        detected = asyncio.run(_workspace(config).probe_mail_signature())
        record_signature_state(config, detected=detected)
    except Exception:
        return


def _fail(exc: BaseException, *, as_json: bool) -> NoReturn:
    """Classify any exception and turn it into the documented envelope + exit code."""
    info: ErrorInfo = classify_exception(exc)
    _emit_error(
        error=info.slug,
        message=info.message,
        as_json=as_json,
        hint=info.hint,
        agent_instructions=info.agent_instructions,
        retry_after_seconds=info.retry_after_seconds,
    )
    raise SystemExit(info.exit_code) from exc


def _dispatch(
    ctx: click.Context,
    skill_id: str,
    arguments: dict[str, Any],
    *,
    human: Any,
    as_json_flag: bool,
) -> NoReturn:
    """Run a skill through :func:`run_skill` and emit its payload the standard way."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        payload = asyncio.run(
            run_skill(skill_id, arguments, config=_load_config(), provider=_workspace())
        )
    except Exception as exc:  # noqa: BLE001 - classify_exception owns the taxonomy
        _fail(exc, as_json=as_json)
    if as_json:
        emit_json(payload)
    else:
        emit_lines(human(payload))
    raise SystemExit(EXIT_SUCCESS)


def _dispatch_local(
    ctx: click.Context,
    skill_id: str,
    arguments: dict[str, Any],
    *,
    human: Any,
    as_json_flag: bool,
) -> NoReturn:
    """Like :func:`_dispatch` for a `CONFIG_SKILLS` id - reads an operator file,
    needs no provider, so no auth setup is required to run it."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        payload = asyncio.run(run_skill(skill_id, arguments, config=_load_config()))
    except Exception as exc:  # noqa: BLE001 - classify_exception owns the taxonomy
        _fail(exc, as_json=as_json)
    if as_json:
        emit_json(payload)
    else:
        emit_lines(human(payload))
    raise SystemExit(EXIT_SUCCESS)


_ASCII_NUMBER = re.compile(r"[0-9]+")


def _dialog_nth(specs: Sequence[str], steps: int) -> dict[int, int]:
    """Parse `--nth STEP:N` (STEP a 1-based `--open` position) for `browser dialog`.

    Plain ASCII digits only: `str.isdigit` also accepts `²` and other Unicode digits, which
    `int` then refuses. The close control takes no nth (it is pressed only when the dialog
    that was read shows it, which a position on the whole page cannot tell).
    """
    by_step: dict[int, int] = {}
    for spec in specs:
        head, sep, tail = spec.partition(":")
        head, tail = head.strip(), tail.strip()
        if head.lower() == "close":
            raise click.UsageError(
                f"Expected --nth for an --open step, got {spec!r}: the close control takes "
                "none (it is pressed only when the dialog shows it; Escape closes otherwise)"
            )
        if not sep or not _ASCII_NUMBER.fullmatch(head) or not _ASCII_NUMBER.fullmatch(tail):
            raise click.UsageError(f"Expected --nth as STEP:N (for example 1:2), got {spec!r}")
        step, match = int(head), int(tail)
        if match < 1:
            raise click.UsageError(f"Expected an nth of 1 or more, got {spec!r}")
        if not 1 <= step <= steps:
            raise click.UsageError(f"Expected a step from 1 to {steps} in --nth, got {spec!r}")
        if step in by_step:
            raise click.UsageError(f"Expected one --nth for step {step}, got {spec!r} as well")
        by_step[step] = match
    return by_step


def _control_spec(spec: str) -> tuple[str, str | None]:
    """`NAME` or `ROLE:NAME` as (name, role); only a known role before the colon is a role."""
    head, sep, tail = spec.partition(":")
    if sep and head.strip().lower() in CLICKABLE_ROLES and tail.strip():
        return tail.strip(), head.strip().lower()
    return spec.strip(), None


def _dispatch_soft(
    ctx: click.Context,
    skill_id: str,
    arguments: dict[str, Any],
    *,
    human: Any,
    as_json_flag: bool,
    is_failure: Any,
    fail_exit: Any,
) -> NoReturn:
    """Like :func:`_dispatch` but for skills that report a soft miss on stdout.

    ``chat last`` (no chat matched) / ``people resolve`` (ambiguous) keep their
    payload on stdout with ``ok: false`` and a non-zero exit - the agent guide
    and ``test_diagnostic_commands_report_failure_on_stdout`` pin this.
    """
    as_json = _as_json(ctx, as_json_flag)
    try:
        payload = asyncio.run(
            run_skill(skill_id, arguments, config=_load_config(), provider=_workspace())
        )
    except Exception as exc:  # noqa: BLE001
        _fail(exc, as_json=as_json)
    failed = bool(is_failure(payload))
    if as_json:
        emit_json({**payload, "ok": not failed})
    else:
        emit_lines(human(payload))
    code = fail_exit(payload) if callable(fail_exit) else fail_exit
    raise SystemExit(code if failed else EXIT_SUCCESS)


_GLOBAL_ONLY_OPTIONS = frozenset({"--profile", "--tz"})


def _xdg_base(var: str, default: Path) -> Path:
    """XDG base dir from ``$var``, honoring the spec: a relative value is ignored."""
    value = os.environ.get(var, "")
    candidate = Path(value) if value else default
    return candidate if candidate.is_absolute() else default


class _BlumkinGroup(click.Group):
    """The top-level group: a global option typed after a subcommand gets a placement hint."""

    def invoke(self, ctx: click.Context) -> Any:
        typed_words = [*ctx.protected_args, *ctx.args]  # click empties these as it dispatches
        try:
            return super().invoke(ctx)
        except click.NoSuchOption as exc:
            if exc.option_name not in _GLOBAL_ONLY_OPTIONS:
                raise
            path = " ".join(_subcommand_path(exc.ctx))
            owners = _subcommands_with_option(exc.ctx, exc.option_name)
            if owners:
                typed = [word for word in typed_words if word in owners]
                chosen = typed[0] if typed else owners[0]
                # A group (`loop`, `mcp`) whose subcommands take the option themselves: the
                # global one would not reach them, so point at the subcommand's own.
                raise click.UsageError(
                    f"{exc.option_name} belongs to the subcommand, not to `{path}`: put it "
                    f"after the subcommand, as in `blumkin {path} {chosen} "
                    f"{exc.option_name} VALUE` (also: {', '.join(owners)})",
                    ctx=exc.ctx,
                ) from exc
            raise click.UsageError(
                f"{exc.option_name} is a global option: put it before the subcommand, as in "
                f"`blumkin {exc.option_name} VALUE {path}`",
                ctx=exc.ctx,
            ) from exc


def _subcommands_with_option(ctx: click.Context | None, option: str) -> list[str]:
    """The subcommands of the group `ctx` is for that declare `option` themselves."""
    if ctx is None or not isinstance(ctx.command, click.Group):
        return []
    return sorted(
        name
        for name, command in ctx.command.commands.items()
        if any(option in param.opts for param in command.params)
    )


def _subcommand_path(ctx: click.Context | None) -> list[str]:
    """The subcommand words typed so far (`mail inbox`), for an example in a hint."""
    if ctx is None:
        return []
    path: list[str] = []
    while ctx.parent is not None:  # the root is the program, whatever its name has in it
        path.append(ctx.info_name or "")
        ctx = ctx.parent
    return path[::-1]


@click.group(cls=_BlumkinGroup, epilog=help_text.MAIN_EPILOG)
@click.option(
    "--profile",
    default=None,
    help="Profile name or unique tag (@work, google, …) to act as.",
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    help="Emit machine-readable JSON on stdout (recommended for agents).",
)
@click.option(
    "--tz",
    "tz_name",
    default=None,
    help="IANA timezone for date/time in and out (e.g. America/New_York); default from config.",
)
@click.option(
    "--version",
    is_flag=True,
    callback=_print_version,
    expose_value=False,
    is_eager=True,
    help=(
        "Show the version, commit and binary path (and a note if a nearby checkout has "
        "commands it lacks), then exit."
    ),
)
@click.pass_context
def main(
    ctx: click.Context,
    as_json: bool,
    profile: str | None,
    tz_name: str | None,
) -> None:
    """Microsoft 365 and Google Workspace skills CLI, acting as you (work or personal accounts).

    blumkin turns calendar, mail, chat (Teams or Google Chat), Teams channels, files, docs,
    1Password secrets and browser-assisted tasks into small
    commands a coding agent (or a human) can run over the shell. Mail, calendar, chat, channels and
    files use delegated OAuth: blumkin acts as the signed-in user, never as an app. Secrets use
    1Password's own sign-in, and browser tasks a browser you sign in to yourself.

    Reads work with the base scope set. Writes that notify someone (calendar
    invites, mail sends, chat messages) always require --yes. Run
    `blumkin auth login` once per machine, then `blumkin doctor` to check setup.
    """
    ctx.ensure_object(dict)
    ctx.obj["as_json"] = as_json
    ctx.obj["profile"] = profile
    ctx.obj["tz_name"] = tz_name


@main.group(epilog=help_text.AUTH_EPILOG)
def auth() -> None:
    """Sign in, check token status, refresh, and sign out.

    Delegated public-client OAuth only. The token cache and auth record are
    written under the active config dir and must never be committed.
    """


@auth.command("login", epilog=help_text.AUTH_LOGIN_EPILOG)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def auth_login(ctx: click.Context, as_json_flag: bool) -> None:
    """Sign in via the system browser and cache the tokens on this machine.

    Run once per machine, or again after `auth logout` or a scope change. Writes
    the token cache and auth record under the active config dir. Use
    `auth refresh` in non-interactive shells.
    """
    as_json = _as_json(ctx, as_json_flag)
    try:
        _workspace().auth_login()
    except SecretWriteError as exc:
        _emit_error(
            error="secret_write_failed",
            message=str(exc),
            as_json=as_json,
            hint=(
                "Remove symlinks at the config dir or token cache/auth record "
                "paths under ~/.config/blumkin/, then retry."
            ),
        )
        raise SystemExit(EXIT_OTHER) from exc
    except ProviderConfigError as exc:
        # The client_id hint only fires when the failure is actually about
        # client_id - not a revoked grant, a transient network error, or a
        # Google google_oauth_client_file problem (issue #133).
        _emit_error(
            error="usage_error",
            message=str(exc),
            as_json=as_json,
            hint=_provider_config_hint(str(exc)),
        )
        raise SystemExit(EXIT_USAGE) from exc
    except MissingScopeError as exc:
        _emit_error(
            error="missing_scope", message=str(exc), as_json=as_json, hint=_MISSING_SCOPE_HINT
        )
        raise SystemExit(EXIT_MISSING_SCOPE) from exc
    except AuthTransientError as exc:
        _emit_error(error="transient_error", message=str(exc), as_json=as_json)
        raise SystemExit(EXIT_OTHER) from exc
    except AuthRequiredError as exc:
        _emit_error(
            error="auth_required",
            message=str(exc),
            as_json=as_json,
            hint=ScopeConsentRequiredError.HINT
            if isinstance(exc, ScopeConsentRequiredError)
            else None,
        )
        raise SystemExit(EXIT_AUTH) from exc
    except Exception as exc:
        # Truly unclassified failure (should be rare now that the auth layer
        # types its errors) - no client_id hint here, that would usually be wrong.
        _emit_error(error="auth_required", message=str(exc), as_json=as_json)
        raise SystemExit(EXIT_AUTH) from exc
    populated = _populate_profile_email_once()
    cfg = _load_config()
    if populated and not cfg.email:
        # _load_config() is cached on the Click context for the life of this
        # invocation and never re-reads config.toml, so the email
        # _populate_profile_email_once() just wrote is invisible to it - patch
        # it in here rather than reporting a stale (null) account below.
        cfg = replace(cfg, email=populated)
    _refresh_signature_probe(cfg)
    signature_state = load_signature_state(cfg)
    status = _auth_status_payload(cfg)
    if as_json:
        emit_json(
            {
                "ok": True,
                "email_written": populated,
                "outlook_signature_detected": signature_state.detected,
                "status": status,
            }
        )
    else:
        if status.get("token_storage_backend") == "keyring":
            emit_lines(["Signed in. Credentials stored in the OS keychain."])
        else:
            emit_lines(["Signed in. Token cache written under ~/.config/blumkin/."])
        if populated:
            emit_lines([f"Recorded account email in config.toml: {populated}"])
        if signature_state.suppresses_signature:
            emit_lines(
                [
                    "Outlook adds its own signature for this account - blumkin will "
                    "not append [mail.signature] to drafts (avoids a double signature)."
                ]
            )


@auth.command("logout", epilog=help_text.AUTH_LOGOUT_EPILOG)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def auth_logout(ctx: click.Context, as_json_flag: bool) -> None:
    """Delete this machine's token cache and auth record.

    The next Graph call needs a fresh `auth login`.
    """
    as_json = _as_json(ctx, as_json_flag)
    cfg = _load_config()
    try:
        _workspace(cfg).auth_logout()
    except SecretWriteError as exc:
        # A keyring entry existed but couldn't be deleted (denied, backend
        # error, ...) - surface it rather than report a successful logout
        # that left the credential usable (issue #287 review).
        _emit_error(
            error="secret_write_failed",
            message=str(exc),
            as_json=as_json,
            hint=SecretWriteTimeoutError.HINT if isinstance(exc, SecretWriteTimeoutError) else None,
        )
        raise SystemExit(EXIT_OTHER) from exc
    clear_signature_state(cfg)
    if as_json:
        emit_json({"ok": True})
    else:
        emit_lines(["Logged out (cache files removed)."])


@auth.command("refresh", epilog=help_text.AUTH_REFRESH_EPILOG)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def auth_refresh(ctx: click.Context, as_json_flag: bool) -> None:
    """Mint a new access token from the cached refresh token (no browser).

    The agent-safe way to recover from an expired access token. Exit 3
    (auth_required) means the refresh token is gone - run `auth login` on a TTY.
    """
    as_json = _as_json(ctx, as_json_flag)
    try:
        payload = _workspace().auth_refresh()
    except SecretWriteError as exc:
        _emit_error(
            error="secret_write_failed",
            message=str(exc),
            as_json=as_json,
            hint=SecretWriteTimeoutError.HINT if isinstance(exc, SecretWriteTimeoutError) else None,
        )
        raise SystemExit(EXIT_OTHER) from exc
    except ProviderConfigError as exc:
        _emit_error(
            error="usage_error",
            message=str(exc),
            as_json=as_json,
            hint=_provider_config_hint(str(exc)),
        )
        raise SystemExit(EXIT_USAGE) from exc
    except MissingScopeError as exc:
        _emit_error(
            error="missing_scope", message=str(exc), as_json=as_json, hint=_MISSING_SCOPE_HINT
        )
        raise SystemExit(EXIT_MISSING_SCOPE) from exc
    except AuthTransientError as exc:
        _emit_error(error="transient_error", message=str(exc), as_json=as_json)
        raise SystemExit(EXIT_OTHER) from exc
    except Exception as exc:
        # Covers AuthRequiredError and any unclassified failure alike: the fix is
        # always `auth login` on a TTY (issue #133); a missing consent has its own hint.
        _emit_error(
            error="auth_required",
            message=str(exc),
            as_json=as_json,
            hint=(
                ScopeConsentRequiredError.HINT
                if isinstance(exc, ScopeConsentRequiredError)
                else "Run `blumkin auth login` on a TTY, then retry."
            ),
        )
        raise SystemExit(EXIT_AUTH) from exc
    populated = _populate_profile_email_once()
    if as_json:
        emit_json({"ok": True, "email_written": populated, "status": payload})
    else:
        expires = payload.get("access_token_expires_at") or "(none)"
        emit_lines([f"Silent refresh ok. access_token_expires_at: {expires}"])
        if populated:
            emit_lines([f"Recorded account email in config.toml: {populated}"])


@auth.command("status", epilog=help_text.AUTH_STATUS_EPILOG)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def auth_status(ctx: click.Context, as_json_flag: bool) -> None:
    """Show the config path, client-id state, and token-cache expiry.

    Read this before assuming a hang is a login problem.
    """
    as_json = _as_json(ctx, as_json_flag)
    payload = _auth_status_payload()
    if as_json:
        emit_json(payload)
        return
    lines = [
        f"config_dir: {payload['config_dir']}",
        f"config_path: {payload['config_path']}",
        f"account: {payload['account'] or '(unknown)'}",
        f"client_id_configured: {payload['client_id_configured']}",
        f"tenant_id: {payload['tenant_id']}",
        f"token_cache: {payload['token_cache']}",
        f"auth_record: {payload['auth_record']}",
        f"refresh_token_present: {payload['refresh_token_present']}",
        f"build: {payload['build_version']} ({payload['build_commit']})",
        f"running_from: {payload['running_from']}",
        f"granted_scopes: {', '.join(payload.get('granted_scopes') or []) or '(none)'}",
    ]
    expires_at = payload.get("access_token_expires_at")
    if expires_at is None:
        lines.append("access_token_expires_at: (none)")
    else:
        remaining = payload.get("access_token_expires_in_seconds")
        expired = payload.get("access_token_expired")
        if expired:
            rel = "expired"
        elif remaining is not None:
            hours = remaining / 3600
            if hours < 1:
                rel = f"{max(remaining, 0) // 60}m left"
            else:
                rel = f"{hours:.1f}h left"
        else:
            rel = "?"
        lines.append(f"access_token_expires_at: {expires_at} ({rel})")
        lines.append(
            "note: access tokens are short-lived; a refresh token renews them without a browser"
        )
    available = [family for family, ok in payload["capabilities"].items() if ok]
    lines.append(f"available: {', '.join(available) or 'none'}")
    for step in payload.get("next_steps") or []:
        lines.append(f"next_step: {step}")
    emit_lines(lines)


@auth.command("unlock", epilog=help_text.AUTH_UNLOCK_EPILOG)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def auth_unlock(ctx: click.Context, as_json_flag: bool) -> None:
    """Unlock the macOS login keychain with `security unlock-keychain` (issue #444).

    Prompts for the password on the terminal; blumkin never sees it.
    """
    as_json = _as_json(ctx, as_json_flag)

    def done(status: str, message: str) -> None:
        if as_json:
            emit_json({"ok": True, "status": status})
        else:
            emit_lines([message])

    if sys.platform != "darwin":
        done("not_macos", "not macOS: no login keychain to unlock")
        return

    def fail(slug: str, message: str) -> NoReturn:
        _emit_error(error=slug, message=message, as_json=as_json)
        raise SystemExit(1)

    if not keychain_unlock.available():
        fail(
            "keychain_unavailable",
            "the `security` executable was not found; cannot check or unlock",
        )
    if not keychain_unlock.keychain_is_locked():
        done("already_unlocked", "keychain already unlocked")
        return
    if not sys.stdin.isatty():
        fail(
            "keychain_locked",
            f"no terminal to prompt on; run `! {keychain_unlock.UNLOCK_COMMAND}` in your own shell",
        )
    if not keychain_unlock.unlock():
        fail("keychain_unlock_failed", "keychain unlock failed")
    done("unlocked", "keychain unlocked")


@auth.command("keychain", epilog=help_text.AUTH_KEYCHAIN_EPILOG)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def auth_keychain(ctx: click.Context, as_json_flag: bool) -> None:
    """Authorize this Python build to use the macOS keychain, once, from a terminal (#759).

    Reads every secret of every profile through the keychain so macOS shows its prompt now,
    while you are watching. Without it, a background process (an MCP server, an agent run) is
    refused the keychain instead of raising a dialog nobody answers.
    """
    as_json = _as_json(ctx, as_json_flag)
    if sys.platform != "darwin":
        if as_json:
            emit_json({"ok": True, "status": "not_macos"})
        else:
            emit_lines(["not macOS: no keychain prompt to authorize"])
        return
    if not keychain_gate.interactive():
        _emit_error(
            error="usage_error",
            message=(
                "no terminal in a GUI login session to answer macOS's prompt "
                "(over SSH the dialog cannot be shown)"
            ),
            hint=(
                f"run `{keychain_gate.AUTHORIZE_COMMAND}` in your own terminal "
                f"(from an agent session: `! {keychain_gate.AUTHORIZE_COMMAND}`)"
            ),
            as_json=as_json,
        )
        raise SystemExit(2)
    if not as_json:
        emit_lines(
            [
                "macOS will ask for your login keychain password (once, on this run).",
                "Choose Always Allow, not Allow, so it does not ask again.",
                *(
                    [
                        "The keychain is reached through blumkin-agent: Touch ID or your device "
                        "password may be asked for first, and macOS then names blumkin-agent."
                    ]
                    if keychain_agent.applies()
                    else []
                ),
            ]
        )
    seen: list[str] = []
    try:
        for summary in list_profiles():
            name = str(summary["name"])
            if secret_store.touch_keychain(load_config(profile=name)):
                seen.append(name)
    except Exception as exc:  # noqa: BLE001 - keyring's own errors (KeyringLocked) are not OSErrors
        _emit_error(
            error="keychain_not_authorized",
            message=f"the keychain was not authorized: {exc}",
            hint=f"retry `{keychain_gate.AUTHORIZE_COMMAND}` and choose Always Allow",
            as_json=as_json,
        )
        raise SystemExit(EXIT_AUTH) from exc
    if not seen:
        if as_json:
            emit_json({"ok": True, "status": "nothing_to_authorize", "profiles": []})
        else:
            emit_lines(
                [
                    "no profile uses the macOS keychain (token_storage = file, or no usable "
                    "keychain backend): nothing was authorized"
                ]
            )
        return
    if keychain_agent.in_use() and not keychain_agent.fell_back_ever():
        # Only the agent was authorized (this process asked it, and it answered). The Python
        # build is not, so no marker is written: a direct keychain call, were the agent ever out
        # of reach, still needs `BLUMKIN_KEYCHAIN_VIA_AGENT=0 blumkin auth keychain` to authorize
        # this build. When the agent could not be reached and this run asked the keychain itself,
        # it falls through to the marker below: this Python build is what was authorized.
        if as_json:
            emit_json({"ok": True, "status": "authorized_via_agent", "profiles": seen})
        else:
            emit_lines([f"authorized through blumkin-agent for profiles: {', '.join(seen)}"])
        return
    path = keychain_gate.authorize()
    if as_json:
        emit_json({"ok": True, "status": "authorized", "profiles": seen, "marker": str(path)})
    else:
        emit_lines([f"authorized for profiles: {', '.join(seen) or 'none'}"])


@auth.command("set-app-secret", epilog=help_text.AUTH_SET_APP_SECRET_EPILOG)
@click.option(
    "--kind",
    "kind",
    type=click.Choice(["google_client_secret", "ms_client_id"]),
    required=True,
    help="Which app secret to vault or remove.",
)
@click.option(
    "--from-file",
    "from_file",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help=(
        "Read the value from this file. For google_client_secret, a Desktop "
        "client JSON's installed.client_secret is auto-extracted; any other "
        "file is read as raw text."
    ),
)
@click.option(
    "--stdin", "from_stdin", is_flag=True, help="Read the value from stdin (for scripting)."
)
@click.option(
    "--delete", "delete_flag", is_flag=True, help="Remove any vaulted value instead of writing one."
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def auth_set_app_secret(
    ctx: click.Context,
    kind: str,
    from_file: Path | None,
    from_stdin: bool,
    delete_flag: bool,
    as_json_flag: bool,
) -> None:
    """Vault (or remove) an app secret in the OS keychain (issue #368).

    Never accepts the value as a command-line argument - it would otherwise
    leak into shell history and `ps`. Use `--from-file`, `--stdin`, or the
    interactive hidden prompt on a TTY.
    """
    as_json = _as_json(ctx, as_json_flag)
    app_secret_kind: AppSecretKind = kind  # type: ignore[assignment]  # click.Choice already restricts this
    cfg = _load_config()
    if delete_flag:
        if from_file is not None or from_stdin:
            _emit_error(
                error="usage_error",
                message="--delete cannot be combined with --from-file or --stdin.",
                as_json=as_json,
            )
            raise SystemExit(EXIT_USAGE)
        try:
            delete_app_secret(cfg, app_secret_kind)
        except SecretWriteError as exc:
            _emit_error(
                error="secret_write_failed",
                message=str(exc),
                as_json=as_json,
                hint=_APP_SECRET_WRITE_HINT,
            )
            raise SystemExit(EXIT_OTHER) from exc
        if as_json:
            emit_json({"ok": True, "action": "deleted", "kind": kind})
        else:
            emit_lines([f"Removed any vaulted {kind}."])
        return
    try:
        value = _read_app_secret_value(kind, from_file, from_stdin, as_json=as_json)
    except ProviderConfigError as exc:
        _emit_error(error="usage_error", message=str(exc), as_json=as_json)
        raise SystemExit(EXIT_USAGE) from exc
    try:
        write_app_secret(cfg, app_secret_kind, value)
    except SecretWriteError as exc:
        _emit_error(
            error="secret_write_failed",
            message=str(exc),
            as_json=as_json,
            hint=_APP_SECRET_WRITE_HINT,
        )
        raise SystemExit(EXIT_OTHER) from exc
    if as_json:
        emit_json({"ok": True, "action": "written", "kind": kind})
    else:
        emit_lines([f"Vaulted {kind} in the OS keychain."])


def _read_app_secret_value(
    kind: str, from_file: Path | None, from_stdin: bool, *, as_json: bool = False
) -> str:
    """Resolve the secret value from ``--from-file``, ``--stdin``, or an interactive prompt.

    Never a ``--value TEXT`` flag - the value would otherwise leak into shell
    history and be visible to any other process via `ps` (issue #368).
    ``from_stdin`` is threaded through and checked explicitly rather than
    inferred from ``sys.stdin.isatty()`` alone: a non-TTY stdin (a script or
    agent's inherited pipe) without an explicit ``--stdin`` must not be
    silently consumed as the value - that would let a mis-vaulted string
    silently become the effective client_id/secret until `--delete` is run
    (issue #368 review finding). ``as_json`` routes the interactive prompt's
    echoed text to stderr (matching the ``--delete`` confirmation prompt
    elsewhere in this command), so a ``--json`` consumer's stdout stays
    parseable (issue #368 review finding).
    """
    if from_file is not None:
        try:
            text = from_file.read_text()
        except UnicodeDecodeError as exc:
            raise ProviderConfigError(f"{from_file} is not readable as text: {exc}") from exc
        except OSError as exc:
            raise ProviderConfigError(f"{from_file} could not be read: {exc}") from exc
        if kind == "google_client_secret":
            parsed: Any = None
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError:
                parsed = None
            if isinstance(parsed, dict):
                # Any JSON object (not just one with an installed/web section -
                # a Google service-account key is a JSON object too) must
                # yield a real client_secret or be rejected outright; falling
                # through to raw-text vaulting here would silently shadow the
                # working file value with something useless (e.g. a service
                # account's private key) until `--delete` is run (issue #368
                # review finding).
                try:
                    installed = google_oauth_installed_client(from_file)
                except ProviderConfigError as exc:
                    raise ProviderConfigError(
                        f"{from_file} is a JSON object but has no installed/web client "
                        "object - refusing to vault the raw file contents."
                    ) from exc
                secret = installed.get("client_secret")
                if isinstance(secret, str) and secret.strip():
                    return secret.strip()
                raise ProviderConfigError(
                    f"{from_file} has an installed/web client object but no usable "
                    "client_secret - refusing to vault the raw file contents."
                )
        value = text.strip()
        if not value:
            raise ProviderConfigError(f"{from_file} is empty.")
        return value
    if from_stdin:
        value = sys.stdin.read().strip()
        if not value:
            raise ProviderConfigError("No value read from stdin.")
        return value
    if not sys.stdin.isatty():
        raise ProviderConfigError(
            "stdin is not a TTY and --stdin was not given - refusing to silently read "
            "an inherited pipe as the secret value; pass --stdin explicitly or use "
            "--from-file."
        )
    value = click.prompt(f"Enter the value for {kind}", hide_input=True, err=as_json)
    if not value.strip():
        raise ProviderConfigError("A non-empty value is required.")
    return value.strip()


@auth.command("setup", epilog=help_text.AUTH_SETUP_EPILOG)
@click.option(
    "--from-file",
    "from_file",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="Google: the downloaded Desktop client JSON (client_id, client_secret, "
    "and endpoints are all extracted from it).",
)
@click.option(
    "--stdin",
    "from_stdin",
    is_flag=True,
    help="Google only, without --from-file: read client_secret from stdin.",
)
@click.option("--client-id", "client_id", default=None, help="Google or Microsoft client id.")
@click.option(
    "--provider",
    "provider_flag",
    type=click.Choice(["microsoft", "google"]),
    default=None,
    help="First run only: the provider for the profile in a new config.toml.",
)
@click.option("--tenant-id", "tenant_id", default=None, help="Microsoft only.")
@click.option(
    "--account-type",
    "account_type",
    type=click.Choice(sorted(ACCOUNT_TYPES)),
    default=None,
    help="Microsoft only.",
)
@click.option(
    "--auth-uri", "auth_uri", default="", help="Google only: override authorization endpoint."
)
@click.option("--token-uri", "token_uri", default="", help="Google only: override token endpoint.")
@click.option(
    "--redirect-uri",
    "redirect_uris",
    multiple=True,
    help="Google only: override redirect URI(s) (repeatable).",
)
@click.option(
    "--yes",
    "yes",
    is_flag=True,
    help="Skip the interactive walkthrough (needs every value via flags).",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def auth_setup(
    ctx: click.Context,
    from_file: Path | None,
    from_stdin: bool,
    client_id: str | None,
    provider_flag: str | None,
    tenant_id: str | None,
    account_type: str | None,
    auth_uri: str,
    token_uri: str,
    redirect_uris: tuple[str, ...],
    yes: bool,
    as_json_flag: bool,
) -> None:
    """Guided OAuth app-registration setup for the active profile (issue #368).

    Prints the console steps for the active profile's `provider` (Google
    Cloud Console or Microsoft Entra), then collects and validates the
    resulting client id / secret / tenant before splitting them: secrets to
    the OS keychain (same as `auth set-app-secret`), non-secret fields to
    config.toml. The `[profiles.<name>]` table must already exist.
    """
    as_json = _as_json(ctx, as_json_flag)
    tty = _stdio_is_tty()
    created = _create_first_run_config_if_missing(
        ctx, provider_flag, tty=tty, yes=yes, as_json=as_json
    )
    created_config = created[0] if created is not None else None
    with contextlib.ExitStack() as rollback:
        if created is not None:
            # A setup that does not finish (bad values, a refused secret write, Ctrl-C) must not
            # leave a bare config behind that makes the next run look configured.
            rollback.callback(remove_first_run_config, created[0], directory_was_new=created[1])
        cfg = _load_config()
        if provider_flag is not None and cfg.provider.value != provider_flag:
            _emit_error(
                error="usage_error",
                message="Expected --provider to match the profile's provider, got "
                f"{provider_flag!r} for profile {cfg.profile!r} which uses "
                f"{cfg.provider.value!r}.",
                as_json=as_json,
            )
            raise SystemExit(EXIT_USAGE)
        interactive = tty and not yes
        if not tty and not yes:
            _emit_error(
                error="usage_error",
                message="`auth setup` needs a TTY for the interactive walkthrough; pass --yes "
                "plus every required value's flag for a non-interactive run.",
                as_json=as_json,
            )
            raise SystemExit(EXIT_USAGE)
        provider = cfg.provider.value
        steps = console_steps(provider)
        if not as_json:
            emit_lines(
                [f"Console steps for {provider} (do these first, then come back here):"]
                + [f"  {i}. {step}" for i, step in enumerate(steps, start=1)]
            )
        try:
            if provider == "google":
                data = _collect_google_setup(
                    from_file=from_file,
                    from_stdin=from_stdin,
                    client_id=client_id,
                    auth_uri=auth_uri,
                    token_uri=token_uri,
                    redirect_uris=redirect_uris,
                    interactive=interactive,
                    as_json=as_json,
                )
                apply_google_setup(cfg, data)
                vaulted: bool | None = None
            else:
                ms_data = _collect_microsoft_setup(
                    cfg,
                    client_id=client_id,
                    tenant_id=tenant_id,
                    account_type=account_type,
                    interactive=interactive,
                    as_json=as_json,
                )
                vaulted = apply_microsoft_setup(cfg, ms_data)
        except SecretWriteError as exc:
            _emit_error(
                error="secret_write_failed",
                message=str(exc),
                as_json=as_json,
                hint=_APP_SECRET_WRITE_HINT,
            )
            raise SystemExit(EXIT_OTHER) from exc
        except ProviderConfigError as exc:
            _emit_error(error="usage_error", message=str(exc), as_json=as_json)
            raise SystemExit(EXIT_USAGE) from exc
        if as_json:
            payload: dict[str, object] = {"ok": True, "provider": provider, "profile": cfg.profile}
            if vaulted is False:
                payload["vaulted"] = False
            if created_config is not None:
                payload["created_config"] = str(created_config)
            emit_json(payload)
        else:
            lines = [f"{provider} OAuth client configured for profile {cfg.profile!r}."]
            if created_config is not None:
                lines.insert(
                    0, f"Created {created_config} (mode 0600) with profile {cfg.profile!r}."
                )
            if vaulted is False:
                lines.append(
                    "Note: client_id was not vaulted in the OS keychain (no usable backend) - "
                    "it is saved in config.toml, so `auth login` still works; re-run "
                    "`blumkin auth set-app-secret --kind ms_client_id` once a keychain is "
                    "available to vault it too."
                )
            lines.append(f"Next: blumkin --profile {cfg.profile} auth login")
            emit_lines(lines)
        rollback.pop_all()


def _collect_google_setup(
    *,
    from_file: Path | None,
    from_stdin: bool,
    client_id: str | None,
    auth_uri: str,
    token_uri: str,
    redirect_uris: tuple[str, ...],
    interactive: bool,
    as_json: bool,
) -> GoogleSetupInput:
    """Resolve a ``GoogleSetupInput`` from flags, an ingested JSON, or prompts."""
    if from_file is None and interactive and not (client_id or from_stdin):
        raw_path = click.prompt(
            "Path to the downloaded Desktop client JSON (blank to enter values manually)",
            default="",
            show_default=False,
            err=as_json,
        ).strip()
        if raw_path:
            from_file = Path(raw_path).expanduser()
    if from_file is not None:
        data = google_setup_from_client_json(from_file)
        if client_id and client_id.strip() != data.client_id:
            raise ProviderConfigError(
                f"--client-id {client_id.strip()!r} does not match the client_id in "
                f"{from_file} ({data.client_id!r}) - that file's client_secret belongs "
                "to a different OAuth client. Omit --client-id to use the file's "
                "value, or re-download the file for the client_id you passed."
            )
        return GoogleSetupInput(
            client_id=data.client_id,
            client_secret=data.client_secret,
            auth_uri=auth_uri or data.auth_uri,
            redirect_uris=redirect_uris or data.redirect_uris,
            token_uri=token_uri or data.token_uri,
        )
    if not client_id:
        if not interactive:
            raise ProviderConfigError("--client-id is required (or use --from-file) with --yes.")
        client_id = click.prompt("Google OAuth client id", err=as_json).strip()
    secret = _read_app_secret_value("google_client_secret", None, from_stdin, as_json=as_json)
    return GoogleSetupInput(
        client_id=client_id,
        client_secret=secret,
        auth_uri=auth_uri,
        redirect_uris=redirect_uris,
        token_uri=token_uri,
    )


def _collect_microsoft_setup(
    cfg: BlumkinConfig,
    *,
    client_id: str | None,
    tenant_id: str | None,
    account_type: str | None,
    interactive: bool,
    as_json: bool,
) -> MicrosoftSetupInput:
    """Resolve a ``MicrosoftSetupInput`` from flags or prompts."""
    if not client_id:
        if not interactive:
            raise ProviderConfigError("--client-id is required with --yes.")
        client_id = click.prompt("Application (client) ID", err=as_json).strip()
    if not account_type:
        if not interactive:
            raise ProviderConfigError("--account-type is required with --yes.")
        account_type = _ask_choice(
            "Account type",
            sorted(ACCOUNT_TYPES),
            default=cfg.account_type,
            err=as_json,
        )
        if account_type is None:
            raise ProviderConfigError(_refused_choice("Account type", sorted(ACCOUNT_TYPES)))
    if not tenant_id:
        if not interactive:
            raise ProviderConfigError("--tenant-id is required with --yes.")
        # Asked after account_type (not before) so the default reflects that
        # choice: a personal account's only sane default is "consumers", not
        # whatever GUID happened to already be in config.toml (which could be
        # a leftover from a previous organizational setup and would fail
        # validate_microsoft_setup below if the operator just hits Enter).
        default_tenant = cfg.tenant_id or None
        if account_type == "personal" and (
            default_tenant is None or default_tenant.strip().lower() not in {"common", "consumers"}
        ):
            default_tenant = "consumers"
        tenant_id = click.prompt(
            "Directory (tenant) ID (or 'consumers' for a personal Microsoft account)",
            default=default_tenant,
            err=as_json,
        ).strip()
    return MicrosoftSetupInput(account_type=account_type, client_id=client_id, tenant_id=tenant_id)


@main.group(epilog=help_text.AGENT_EPILOG)
def agent() -> None:
    """Check on / lock / stop the blumkin-agent background process.

    The agent (issue #328/#339) is the background process that holds
    time-boxed, decrypted credentials so blumkin only needs to re-verify
    local presence (Touch ID / device password) roughly once per TTL
    rather than on every command. `status` reports which profiles are
    currently cached (and flags version skew after an upgrade - issue
    #401); `lock` wipes cached secrets (one profile, or all of them)
    without shutting the agent down; `stop` shuts it down entirely.
    """


@agent.command("lock", epilog=help_text.AGENT_LOCK_EPILOG)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def agent_lock(ctx: click.Context, as_json_flag: bool) -> None:
    """Drop the agent's cached secrets now, instead of waiting for their TTL.

    The agent itself keeps running (see PR #341) - only its cached state
    is wiped. A no-op (not an error) if no agent is currently running -
    either way, nothing is cached afterward.
    """
    as_json = _as_json(ctx, as_json_flag)
    payload = _agent_lock_payload()
    if as_json:
        emit_json(payload)
        if payload.get("reachable") is False or not payload.get("locked", True):
            raise SystemExit(EXIT_OTHER)
        return
    if payload.get("reachable") is False:
        emit_lines([f"lock failed: could not reach the agent - {payload.get('error')}"])
        raise SystemExit(EXIT_OTHER)
    if payload["agent_running"] and not payload["locked"]:
        detail = f" - {payload['error']}" if payload.get("error") else ""
        emit_lines([f"lock failed: agent did not confirm the lock{detail}"])
        raise SystemExit(EXIT_OTHER)
    elif payload["agent_running"]:
        emit_lines(["locked: cached state was wiped; the agent is still running"])
    else:
        emit_lines(["locked: no agent was running (nothing was cached)"])


@agent.command("status", epilog=help_text.AGENT_STATUS_EPILOG)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def agent_status(ctx: click.Context, as_json_flag: bool) -> None:
    """Show whether the agent is running, without starting one just to check."""
    as_json = _as_json(ctx, as_json_flag)
    payload = _agent_status_payload()
    if as_json:
        emit_json(payload)
        return
    if payload.get("reachable") is False:
        emit_lines(
            [
                f"agent_running: {str(payload['agent_running']).lower()}",
                f"reachable: false ({payload.get('error')})",
                *_orphaned_agent_lines(payload),
            ]
        )
        return
    if not payload["agent_running"]:
        emit_lines(["agent_running: false", *_orphaned_agent_lines(payload)])
        return
    lines = [
        "agent_running: true",
        f"agent_version: {payload.get('agent_version')}",
        f"agent_pid: {payload.get('agent_pid')}",
        f"cached_profiles: {', '.join(payload.get('cached_profiles') or []) or '(none)'}",
    ]
    lines.extend(_presence_lines(payload.get("presence")))
    if payload.get("version_skew"):
        lines.append(f"warning: {payload.get('version_skew_hint')}")
    lines.extend(_orphaned_agent_lines(payload))
    emit_lines(lines)


@agent.command("stop", epilog=help_text.AGENT_STOP_EPILOG)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.option(
    "--all",
    "stop_all",
    is_flag=True,
    help="Also stop every orphaned agent found on a legacy socket path (issue #408).",
)
@click.pass_context
def agent_stop(ctx: click.Context, as_json_flag: bool, stop_all: bool) -> None:
    """Shut the agent process down entirely - it respawns on next use.

    Unlike `lock`, this actually exits the agent process, retiring one
    still running a previous build after `blumkin upgrade` (issue #401). A
    no-op (not an error) if no agent is currently running. `--all` also
    stops any orphaned agent this build's socket resolution would not
    otherwise reach - e.g. one left running on a pre-#403 legacy path
    (issue #408).
    """
    as_json = _as_json(ctx, as_json_flag)
    payload = _agent_stop_payload(stop_all=stop_all)
    if as_json:
        emit_json(payload)
        if payload.get("reachable") is False or not payload.get("stopped", True):
            raise SystemExit(EXIT_OTHER)
        return
    if payload.get("reachable") is False:
        emit_lines(
            [
                f"stop failed: could not reach the agent - {payload.get('error')}",
                *_stopped_orphan_lines(payload),
            ]
        )
        raise SystemExit(EXIT_OTHER)
    if payload["agent_running"] and not payload["stopped"]:
        detail = f" - {payload['error']}" if payload.get("error") else ""
        emit_lines(
            [
                f"stop failed: agent did not confirm shutdown{detail}",
                *_stopped_orphan_lines(payload),
            ]
        )
        raise SystemExit(EXIT_OTHER)
    elif payload["agent_running"]:
        emit_lines(["stopped: the agent process is shutting down", *_stopped_orphan_lines(payload)])
    else:
        emit_lines(["stopped: no agent was running", *_stopped_orphan_lines(payload)])


class _CaptionedCommand(click.Command):
    """A browser command that leaves a caption in the task's recording, when one is running."""

    def invoke(self, ctx: click.Context) -> Any:
        from blumkin.browser.recording import note_command

        task = ctx.params.get("task")
        if isinstance(task, str) and self.name is not None:
            try:
                note_command(config_dir(), task, self.name, dict(ctx.params))
            except Exception:  # noqa: BLE001 - a caption is a courtesy: the command reports its own errors
                pass
        return super().invoke(ctx)


class _BrowserGroup(click.Group):
    """The `browser` group: its direct commands caption a running recording."""

    command_class = _CaptionedCommand


@main.group(cls=_BrowserGroup, epilog=help_text.BROWSER_EPILOG)
def browser() -> None:
    """Browser-assisted tasks: per-task profiles you sign in to yourself.

    A task such as an expense report or a time sheet runs in a dedicated browser
    profile that blumkin launches and you sign in to by hand (issue #462). The task
    fills in the form and never submits; it ends by telling you what to click.
    """


@browser.command("init-task", epilog=help_text.BROWSER_INIT_TASK_EPILOG)
@click.argument("task", required=False)
@click.option(
    "--template",
    "template",
    type=click.Choice(sorted(TEMPLATES)),
    default=None,
    help="The built-in task template to start from (default: the one named TASK when TASK is a "
    "template name, otherwise teams-transcript).",
)
@click.option(
    "--yes", "yes", is_flag=True, help="Write the table to config.toml (never overwrites)."
)
@click.option(
    "--host",
    "hosts",
    multiple=True,
    help="A host the task's pages may be on (repeatable); replaces the template's hosts. "
    "Required for templates whose site differs per organization (expense-report, time-sheet).",
)
@click.option(
    "--upload-dir",
    "upload_dirs",
    multiple=True,
    help="A folder uploads may be read from (repeatable); replaces the template's folder.",
)
@click.option(
    "--form-url",
    "form_url",
    default="",
    help="The page the task works on (https, on one of the hosts): what `browser goto` and "
    "`browser launch --open` open.",
)
@click.option(
    "--sign-in-host",
    "sign_in_hosts",
    multiple=True,
    help="An identity-provider host that is not built in (repeatable), for the templates that "
    "pick your account at sign-in (time-sheet).",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def browser_init_task(
    ctx: click.Context,
    task: str | None,
    template: str | None,
    yes: bool,
    hosts: tuple[str, ...],
    upload_dirs: tuple[str, ...],
    form_url: str,
    sign_in_hosts: tuple[str, ...],
    as_json_flag: bool,
) -> None:
    """Create a task's browser profile and its starting policy from a built-in template."""
    as_json = _as_json(ctx, as_json_flag)
    if template is None:
        template = task if task in TEMPLATES else "teams-transcript"
    name = task or template
    try:
        payload = init_task(
            config_dir(),
            name,
            template,
            write=yes,
            hosts=hosts,
            upload_dirs=upload_dirs,
            form_url=form_url,
            sign_in_hosts=sign_in_hosts,
        )
    except InitTaskError as exc:
        _emit_error(error="usage_error", message=str(exc), as_json=as_json)
        raise SystemExit(EXIT_USAGE) from exc
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=name)
    if as_json:
        emit_json(payload)
        return
    lines = [payload["summary"], "", payload["table"].rstrip()]
    if payload["written"]:
        lines.extend(["", f"added to {payload['config_path']}"])
    elif payload["already_declared"]:
        lines.extend(
            ["", f"{name} is already declared in {payload['config_path']}; left unchanged"]
        )
    else:
        lines.extend(
            ["", f"not written: add it to {payload['config_path']} yourself, or re-run with --yes"]
        )
    lines.extend(["", "Next:"])
    lines.extend(f"  {number}. {step}" for number, step in enumerate(payload["next_steps"], 1))
    emit_lines(lines)


@browser.command("launch", epilog=help_text.BROWSER_LAUNCH_EPILOG)
@click.argument("task")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.option(
    "--open",
    "open_page",
    is_flag=True,
    help="Open the task's form_url right away, waiting through the sign-in redirect while you "
    "sign in by hand.",
)
@click.option(
    "--sign-in-wait",
    "sign_in_wait_s",
    type=click.FloatRange(min=0.0, max=MAX_WAIT_S),
    callback=_finite_wait,
    default=None,
    help=f"With --open: seconds to wait for you to sign in (default {DEFAULT_SIGN_IN_WAIT_S:g}).",
)
@_raise_option
@click.pass_context
def browser_launch(
    ctx: click.Context,
    task: str,
    as_json_flag: bool,
    open_page: bool,
    sign_in_wait_s: float | None,
    raise_window: bool,
) -> None:
    """Launch the task's browser on its profile so you can sign in by hand."""
    as_json = _as_json(ctx, as_json_flag)
    if sign_in_wait_s is not None and not open_page:
        raise click.UsageError("--sign-in-wait needs --open")
    try:
        setup = load_browser_setup()
        payload = launch_task_browser(setup, task)
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=task)
    if raise_window and (raised_entry := _try_raise(task)):
        payload["raised"] = raised_entry
    if open_page:
        try:
            payload["opened"] = goto_task(
                setup,
                task,
                None,
                sign_in_wait_s=DEFAULT_SIGN_IN_WAIT_S if sign_in_wait_s is None else sign_in_wait_s,
            )
        except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
            if not as_json:
                click.echo(
                    f"{task}: the browser is running ({payload['endpoint']}); "
                    f"retry with `blumkin browser goto {task}`",
                    err=True,
                )
            # The restart advice must not be lost because the page did not open.
            _browser_fail(
                exc, as_json=as_json, task=task, restart_note=payload.get("browser_args_note")
            )
    if as_json:
        emit_json(payload)
        return
    lines = [
        f"{task}: browser {'already running' if payload['already_running'] else 'launched'} "
        f"({payload['browser']}, {payload['endpoint']})"
    ]
    raised = payload.get("raised")
    if raised and raised.get("raised"):
        lines.append(f"window raised: {sanitize_terminal(raised.get('title') or '(untitled)')}")
    elif raised and sys.platform == "darwin":
        # The reason is long and technical (it stays in `--json`); the person needs to know
        # the window may be hidden, where to look, and what to allow (#1043).
        name = sanitize_terminal(str(payload["browser"])).capitalize()
        lines.append(
            f"window not raised: the {name} window may be behind other windows; look for the "
            f"separate {name} icon in the Dock, or allow your terminal under System Settings > "
            "Privacy & Security > Accessibility"
        )
    if payload["fallback_from"]:
        lines.append(
            f"note: {payload['fallback_from']} is not installed; using {payload['browser']}"
        )
    accounts = payload.get("browser_accounts") or []
    lines.append(
        "browser signed in to: "
        + (sanitize_terminal(", ".join(accounts)) if accounts else "no account (not signed in)")
    )
    if payload.get("browser_args"):
        lines.append(f"browser switches: {sanitize_terminal(' '.join(payload['browser_args']))}")
    if payload.get("browser_args_note"):
        lines.append(f"note: {sanitize_terminal(payload['browser_args_note'])}")
    if "opened" in payload:
        lines.append(f"opened {sanitize_terminal(payload['opened']['url'])}")
    else:
        lines.append(payload["sign_in"])
    emit_lines(lines)


@browser.command("address", epilog=help_text.BROWSER_ADDRESS_EPILOG)
@click.argument("task")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def browser_address(ctx: click.Context, task: str, as_json_flag: bool) -> None:
    """Print the profile's physical address, for a task authorized to use it."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        cfg = _load_config()
        payload = address_task(load_browser_setup(), task, address=cfg.address, profile=cfg.profile)
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=task)
    if as_json:
        emit_json(payload)
        return
    emit_lines([sanitize_terminal(payload["address"])])


@browser.command("click", epilog=help_text.BROWSER_CLICK_EPILOG)
@click.argument("task")
@click.argument("name")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.option(
    "--role",
    default=None,
    help="Accessible role of the control (default: find it by name across the clickable roles).",
)
@click.option(
    "--wait",
    "wait_s",
    type=click.FloatRange(min=0.0, max=MAX_WAIT_S),
    callback=_finite_wait,
    default=None,
    help="Seconds to wait for the control (default 5 by name, 30 with --role).",
)
@click.option(
    "--nth",
    type=click.IntRange(min=1),
    default=None,
    help="Which match to click, 1-based in DOM order (the order `browser read --aria` lists "
    "them), when the page legitimately repeats the name (default: refuse more than one).",
)
@click.option(
    "--expect-heading",
    "expect_heading",
    default=None,
    help="After the click, wait up to 15 s for a heading with this text; fail (the click WAS "
    "made) when none shows.",
)
@click.option(
    "--record",
    "record_page",
    default=None,
    help="Also record the click as the next step of the exploration draft, on this page "
    "(observe it first); checked before the click is made.",
)
@_frame_options
@click.pass_context
def browser_click(
    ctx: click.Context,
    task: str,
    name: str,
    as_json_flag: bool,
    role: str | None,
    wait_s: float | None,
    nth: int | None,
    expect_heading: str | None,
    record_page: str | None,
    frame: int | None,
    host: str | None,
) -> None:
    """Click a control the task declared (never a submit or finalizing control).

    For a page that renders its controls in a child frame on another host, --host (or
    --frame) clicks inside that frame; the control must still be declared and the frame's host
    allowed.
    """
    as_json = _as_json(ctx, as_json_flag)
    if record_page is not None and (frame is not None or host is not None):
        raise click.UsageError("--record cannot be combined with --frame or --host")
    try:
        setup = load_browser_setup()
        if record_page is not None:
            require_recordable_click(
                setup, task, record_page, name, expect_heading=expect_heading, nth=nth, role=role
            )
        payload = click_task(
            setup,
            task,
            name,
            role,
            wait_s,
            nth,
            expect_heading,
            wrong_role_fast=True,
            frame=frame,
            host=host,
        )
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=task)
    if record_page is not None:
        # The click was made, so a failure to record it is reported next to it, not raised.
        try:
            record_browser_click(
                setup, task, record_page, payload["role"], name, expect_heading=expect_heading
            )
            payload["recorded_step"] = True
        except Exception as exc:  # noqa: BLE001 - reported, not raised
            payload["recorded_step"] = False
            payload["record_error"] = redact_addresses(_clean_line(str(exc)))
    if as_json:
        emit_json(payload)
        return
    which = f" (match {nth})" if nth is not None else ""
    lines = [f"{task}: clicked {payload['role']} {sanitize_terminal(name)!r}{which}"]
    if record_page is not None:
        lines.append(
            f"recorded as a step of the draft on {record_page}"
            if payload["recorded_step"]
            else "the click was made but not recorded"
            + (f": {payload['record_error']}" if payload.get("record_error") else "")
        )
    if payload.get("settled") is False:
        lines.append("warning: the page was still changing, so the heading below may be stale")
    if payload.get("url"):
        lines.append(f"now on: {payload['url']}")
    if payload.get("heading_withheld"):
        lines.append("heading: withheld (it read like an instruction)")
    if payload.get("heading"):
        lines.append(f"heading (page text, untrusted): {sanitize_terminal(payload['heading'])}")
    if payload.get("card"):
        lines.extend(_card_landing_lines(name, payload["card"]))
    emit_lines(lines)


@browser.command("close", epilog=help_text.BROWSER_CLOSE_EPILOG)
@click.argument("task")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.option(
    "--force",
    is_flag=True,
    help="Kill the browser if it has not exited after --wait (its profile may need to recover).",
)
@click.option(
    "--wait",
    "wait_s",
    type=click.FloatRange(min=0.0, max=MAX_WAIT_S),
    callback=_finite_wait,
    default=DEFAULT_CLOSE_TIMEOUT_S,
    show_default=True,
    help="Seconds to wait for the browser to exit after asking it to quit.",
)
@click.pass_context
def browser_close(
    ctx: click.Context, task: str, as_json_flag: bool, force: bool, wait_s: float
) -> None:
    """Close TASK's browser, keeping its profile (saved sign-in) for next time."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        payload = close_task_browser(config_dir(), task, force=force, timeout_s=wait_s)
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=task)
    if as_json:
        emit_json(payload)
        return
    if not payload["was_running"]:
        emit_lines([f"{task}: no browser was running"])
        return
    if payload.get("kept_running"):
        others = ", ".join(payload["still_attached"])
        verb = "detached" if payload.get("was_attached") else "was not attached"
        emit_lines(
            [
                f"{task}: {verb}; the browser stays open for {others} "
                f"(it closes with the last one, or `browser close {task} --force`)"
            ]
        )
        return
    how = "killed" if payload["forced"] else "closed"
    emit_lines([f"{task}: browser {how} (profile kept; `browser launch {task}` opens it again)"])


@browser.command("clear-cache", epilog=help_text.BROWSER_CLEAR_CACHE_EPILOG)
@click.argument("task")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def browser_clear_cache(ctx: click.Context, task: str, as_json_flag: bool) -> None:
    """Empty TASK's browser cache without signing it out (a stale script can blank a page)."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        payload = clear_cache_task(load_browser_setup(), task)
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=task)
    if as_json:
        emit_json(payload)
        return
    emit_lines([f"{task}: browser cache cleared (sign-in kept); reload the page"])


@browser.command("reset-session", epilog=help_text.BROWSER_RESET_SESSION_EPILOG)
@click.argument("task")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.option("--yes", is_flag=True, help="Confirm: this signs the profile out of every site.")
@click.pass_context
def browser_reset_session(ctx: click.Context, task: str, as_json_flag: bool, yes: bool) -> None:
    """Delete TASK's saved sign-in (its cookies), keeping the profile; sign in again by hand."""
    as_json = _as_json(ctx, as_json_flag)
    if not yes:
        _browser_fail(
            ValueError(
                "Expected --yes to sign the profile out of every site, got none; "
                "nothing was changed"
            ),
            as_json=as_json,
            task=task,
        )
    try:
        payload = reset_session_task(load_browser_setup(), task)
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=task)
    if as_json:
        emit_json(payload)
        return
    emit_lines(
        [
            f"{task}: cleared {payload['cookies_cleared']} cookies (profile kept)",
            f"sign in again: `blumkin browser goto {task}`, then sign in by hand",
        ]
    )


@browser.group("explore", epilog=help_text.BROWSER_EXPLORE_EPILOG)
def browser_explore() -> None:
    """Explore a site once and record its structure as a reusable model."""


@browser_explore.command("click", epilog=help_text.BROWSER_EXPLORE_CLICK_EPILOG)
@click.argument("task")
@click.argument("name")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.option("--page", "page_id", default=None, help="Record the click as a step on this page.")
@click.option("--role", default="button", show_default=True, help="Accessible role of the control.")
@click.pass_context
def browser_explore_click(
    ctx: click.Context, task: str, name: str, as_json_flag: bool, page_id: str | None, role: str
) -> None:
    """Follow a link, or press a control after you confirm at your terminal."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        payload = explore_click(load_browser_setup(), task, name, page_id=page_id, role=role)
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=task)
    if as_json:
        emit_json(payload)
        return
    state = "clicked" if payload["clicked"] else "not clicked"
    emit_lines([f"{task}: {payload['role']} {sanitize_terminal(name)!r} {state}"])
    if payload["hint"]:
        emit_lines([sanitize_terminal(payload["hint"])])


@browser_explore.command("discard", epilog=help_text.BROWSER_EXPLORE_DISCARD_EPILOG)
@click.argument("task")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def browser_explore_discard(ctx: click.Context, task: str, as_json_flag: bool) -> None:
    """Drop the in-progress exploration draft."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        payload = explore_discard(load_browser_setup(), task)
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=task)
    if as_json:
        emit_json(payload)
        return
    emit_lines([f"{task}: draft {'discarded' if payload['discarded'] else 'was empty'}"])


@browser_explore.command("forget", epilog=help_text.BROWSER_EXPLORE_FORGET_EPILOG)
@click.argument("task")
@click.argument("page_id")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def browser_explore_forget(ctx: click.Context, task: str, page_id: str, as_json_flag: bool) -> None:
    """Drop one page from the in-progress draft."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        payload = explore_forget(load_browser_setup(), task, page_id)
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=task)
    if as_json:
        emit_json(payload)
        return
    emit_lines(
        [
            f"{task}: page {page_id} {'dropped' if payload['forgotten'] else 'was not there'}",
            *(f"  warning: {sanitize_terminal(text)}" for text in payload.get("warnings", ())),
        ]
    )


@browser_explore.command("observe", epilog=help_text.BROWSER_EXPLORE_OBSERVE_EPILOG)
@click.argument("task")
@click.argument("page_id")
@click.option(
    "--kind",
    type=click.Choice(["page", "dialog", "list-of-values"]),
    default=None,
    help="What the page is: a popup the page does not mark as a dialog, or a list-of-values "
    "dialog whose rows are chosen by their text (default: an already recorded page keeps its "
    "kind).",
)
@click.option(
    "--landmark",
    "landmarks",
    multiple=True,
    help="With --kind dialog: a control that marks the popup's container (at least two).",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def browser_explore_observe(
    ctx: click.Context,
    task: str,
    page_id: str,
    kind: str | None,
    landmarks: tuple[str, ...],
    as_json_flag: bool,
) -> None:
    """Record the page the task's browser is on in the draft."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        payload = explore_observe(
            load_browser_setup(), task, page_id, kind=kind, landmarks=landmarks
        )
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=task)
    if as_json:
        emit_json(payload)
        return
    emit_lines(
        [
            f"{task}: {payload['kind']} {payload['page']} ({payload['url_template']}) recorded "
            f"with {payload['controls']} control(s); {payload['skipped']} label(s) skipped",
            *(f"  warning: {sanitize_terminal(text)}" for text in payload.get("warnings", ())),
        ]
    )


@browser_explore.command("save", epilog=help_text.BROWSER_EXPLORE_SAVE_EPILOG)
@click.argument("task")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.option("--yes", is_flag=True, help="Confirm saving the draft as the task's next model.")
@click.pass_context
def browser_explore_save(ctx: click.Context, task: str, as_json_flag: bool, yes: bool) -> None:
    """Store the draft as the next version of the task's model."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        payload = explore_save(load_browser_setup(), task, yes=yes)
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=task)
    if as_json:
        emit_json(payload)
        return
    emit_lines(
        [f"{task}: model saved as version {payload['version']} ({payload['pages']} page(s))"]
    )


@browser_explore.command("show", epilog=help_text.BROWSER_EXPLORE_SHOW_EPILOG)
@click.argument("task")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def browser_explore_show(ctx: click.Context, task: str, as_json_flag: bool) -> None:
    """Show what the draft would save."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        payload = explore_show(load_browser_setup(), task)
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=task)
    if as_json:
        emit_json(payload)
        return
    if not payload["pages"]:
        emit_lines([f"{task}: no exploration draft (start with `blumkin browser explore observe`)"])
        return
    lines = [f"{task}: {len(payload['pages'])} page(s), {payload['steps']} step(s)"]
    for page in payload["pages"]:
        marked = f", finalizing: {', '.join(page['finalizing'])}" if page["finalizing"] else ""
        shown = "" if page["kind"] == "page" else f" [{page['kind']}]"
        lines.append(
            f"  {page['page_id']}{shown} {page['url_template']} - "
            f"{page['controls']} control(s){marked}"
        )
        if page.get("dialog_landmarks"):
            # Each name as a TOML basic string, so the line can be pasted into config.toml.
            listed = ", ".join(
                json.dumps(sanitize_terminal(n), ensure_ascii=False)
                for n in page["dialog_landmarks"]
            )
            lines.append(f"    config: dialog_landmarks = [{listed}]")
    emit_lines(lines)


@browser.command("dialog", epilog=help_text.BROWSER_DIALOG_EPILOG)
@click.argument("task")
@click.option(
    "--close",
    "close_spec",
    default=None,
    help="Declared control that closes it, as NAME or ROLE:NAME (default: Escape).",
)
@click.option(
    "--expand-options",
    is_flag=True,
    help="List the options of each dropdown the dialog holds (default: a one-line summary).",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.option(
    "--nth",
    "nth_specs",
    multiple=True,
    help="Which match to use when the page repeats a name, as STEP:N: STEP is the 1-based "
    "--open position, N the 1-based match in DOM order (for example `--nth 1:2`); repeatable.",
)
@click.option(
    "--open",
    "open_specs",
    multiple=True,
    required=True,
    help=f"Declared control to click to open it, as NAME or ROLE:NAME; repeat up to "
    f"{MAX_DIALOG_STEPS} times, in order (a menu, then its item).",
)
@click.option(
    "--wait",
    "wait_s",
    type=click.FloatRange(min=0.0, max=MAX_WAIT_S),
    callback=_finite_wait,
    default=5.0,
    show_default=True,
    help="Seconds to wait for the dialog to appear.",
)
@click.option(
    "--within",
    default="dialog",
    show_default=True,
    help="The subtree to read, ROLE or ROLE:NAME (a `menu` for a menu with no dialog).",
)
@click.pass_context
def browser_dialog(
    ctx: click.Context,
    task: str,
    close_spec: str | None,
    expand_options: bool,
    as_json_flag: bool,
    nth_specs: tuple[str, ...],
    open_specs: tuple[str, ...],
    wait_s: float,
    within: str,
) -> None:
    """Open a dialog through declared controls, read what it shows and close it again."""
    as_json = _as_json(ctx, as_json_flag)
    step_nth = _dialog_nth(nth_specs, len(open_specs))
    try:
        payload = dialog_task(
            load_browser_setup(),
            task,
            [_control_spec(spec) for spec in open_specs],
            close=_control_spec(close_spec) if close_spec is not None else None,
            expand_options=expand_options,
            nth=step_nth,
            wait_s=wait_s,
            within=within,
        )
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=task)
    if as_json:
        emit_json(payload)
        return
    state = "closed" if payload["closed"] else "STILL OPEN: look at the page before going on"
    lines = [f"{task}: read the {payload['within']} ({state})", payload["untrusted"]]
    lines.extend(format_injection_warning_banner(payload["injection_warning"]))
    if payload["within_matches"] > 1:
        lines.append(f"Note: {payload['within_matches']} matches; only the first is shown.")
    lines.append(sanitize_terminal(payload["text"].rstrip("\n")))
    if payload["truncated"]:
        lines.append("(the text was cut at the read limit)")
    if not payload["loaded"]:
        lines.append("Note: it showed an empty grid or nothing to press when the wait ended.")
    for item in payload["controls"]:
        flag = " (disabled)" if item["disabled"] else ""
        lines.append(f"  {item['role']} {sanitize_terminal(item['name'])!r}{flag}")
    emit_lines(lines)


@browser.command("download", epilog=help_text.BROWSER_DOWNLOAD_EPILOG)
@click.argument("task")
@click.argument("control")
@click.option(
    "--into",
    "into",
    type=click.Path(path_type=Path),
    required=True,
    help="An existing folder inside the task's download_dirs to save the file in.",
)
@click.option("--name", "name", default=None, help="Save as this file name (default: the page's).")
@click.option("--role", default=None, help="Accessible role of the control (default: by name).")
@click.option(
    "--wait",
    "wait_s",
    type=click.FloatRange(min=0.0, max=MAX_WAIT_S),
    callback=_finite_wait,
    default=None,
    help="Seconds to wait for the control (default 5 by name, 30 with --role).",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def browser_download(
    ctx: click.Context,
    task: str,
    control: str,
    into: Path,
    name: str | None,
    role: str | None,
    wait_s: float | None,
    as_json_flag: bool,
) -> None:
    """Click a declared control that starts a download and keep the text file it saves."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        payload = download_task(
            load_browser_setup(), task, control, into=into, name=name, role=role, wait_s=wait_s
        )
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=task)
    if as_json:
        emit_json(payload)
        return
    lines = [f"{task}: saved {sanitize_terminal(payload['file'])} ({payload['bytes']} bytes)"]
    lines.extend(format_injection_warning_banner(payload["injection_warning"]))
    emit_lines(lines)


@browser.command("fill", epilog=help_text.BROWSER_FILL_EPILOG)
@click.argument("task")
@click.argument("label")
@click.argument("value", required=False)
@_field_options
@click.option("--stdin", "from_stdin", is_flag=True, help="Read the value from standard input.")
@click.option(
    "--no-read-back",
    "no_read_back",
    is_flag=True,
    help="Never print the field's value (use for a sensitive value); `matches` still says.",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@_settle_option
@click.pass_context
def browser_fill(
    ctx: click.Context,
    task: str,
    label: str,
    value: str | None,
    from_stdin: bool,
    no_read_back: bool,
    as_json_flag: bool,
    exact: bool,
    frame: int | None,
    host: str | None,
    nth: int | None,
    role: str | None,
    settle: bool,
) -> None:
    """Fill the field with that label and report the value it holds afterwards."""
    json_mode = _as_json(ctx, as_json_flag)
    secret = _private_value(value, from_stdin, "Value", as_json=json_mode)
    if value is None:
        _require_value(secret, "a value", as_json=json_mode)
    _field_action(
        ctx,
        as_json_flag,
        task,
        lambda: fill_task(
            load_browser_setup(),
            task,
            label,
            secret,
            show_read_back=not no_read_back and value is not None,
            settle=settle,
            exact=exact,
            frame=frame,
            host=host,
            nth=nth,
            role=role,
        ),
        "filled",
    )


@browser.command("frames", epilog=help_text.BROWSER_FRAMES_EPILOG)
@click.argument("task")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.option(
    "--wait",
    "wait_s",
    type=click.FloatRange(min=0.0, max=MAX_WAIT_S),
    callback=_finite_wait,
    default=2.0,
    show_default=True,
    help="Seconds to wait for a frame that attaches late.",
)
@click.pass_context
def browser_frames(ctx: click.Context, task: str, as_json_flag: bool, wait_s: float) -> None:
    """List the page's child frames (host only) and whether the task allows each."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        payload = frames_task(load_browser_setup(), task, wait_s)
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=task)
    if as_json:
        emit_json(payload)
        return
    if not payload["frames"]:
        emit_lines(["no child frames on the page"])
        return
    emit_lines(
        [
            f"{frame['index']}  {sanitize_terminal(frame['host'] or '(no host)')}  "
            + ("allowed" if frame["allowed"] else "not allowed")
            for frame in payload["frames"]
        ]
    )


@browser.command("goto", epilog=help_text.BROWSER_GOTO_EPILOG)
@click.argument("task")
@click.argument("url", required=False)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.option(
    "--sign-in-wait",
    "sign_in_wait_s",
    type=click.FloatRange(min=0.0, max=MAX_WAIT_S),
    callback=_finite_wait,
    default=DEFAULT_SIGN_IN_WAIT_S,
    show_default=True,
    help="Seconds to wait for you to sign in when the site redirects to an identity provider "
    "(0 looks once; a redirect chain that is still moving is followed for up to 20 seconds more).",
)
@_raise_option
@click.pass_context
def browser_goto(
    ctx: click.Context,
    task: str,
    url: str | None,
    as_json_flag: bool,
    sign_in_wait_s: float,
    raise_window: bool,
) -> None:
    """Open an http or https page (default: the task's form_url) in the task's browser."""
    _browser_action(
        ctx,
        as_json_flag,
        task,
        lambda: goto_task(
            load_browser_setup(),
            task,
            url,
            sign_in_wait_s=sign_in_wait_s,
            on_sign_in=(lambda: _raise_quietly(task)) if raise_window else None,
        ),
        "opened",
        notes=_goto_notes,
    )


@browser.command("raise", epilog=help_text.BROWSER_RAISE_EPILOG)
@click.argument("task")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def browser_raise(ctx: click.Context, task: str, as_json_flag: bool) -> None:
    """Bring TASK's browser window to the front (macOS), found by its recorded process."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        payload = raise_task_window(config_dir(), task)
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=task)
    payload["title"] = redact_addresses(payload["title"])
    if as_json:
        emit_json(payload)
        return
    title = sanitize_terminal(payload["title"]) if payload["title"] else "(untitled)"
    emit_lines([f"{task}: raised the window {title!r} (process {payload['pid']})"])


@browser.group("captures", epilog=help_text.BROWSER_CAPTURES_EPILOG)
def browser_captures() -> None:
    """List or remove the screenshots and recordings the task browsers wrote."""


@browser_captures.command("clean", epilog=help_text.BROWSER_CAPTURES_CLEAN_EPILOG)
@click.argument("task", required=False)
@click.option("--all", "everything", is_flag=True, help="Remove the captures of every task.")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def browser_captures_clean(
    ctx: click.Context, task: str | None, everything: bool, as_json_flag: bool
) -> None:
    """Remove one task's captures (or, with --all, every task's)."""
    as_json = _as_json(ctx, as_json_flag)
    if (task is None) == (not everything):
        raise click.UsageError("Expected a TASK or --all, got " + ("both" if task else "neither"))
    try:
        removed = clean_captures(config_dir(), task)
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=task or "")
    payload = {"ok": True, "removed": removed, "task": task}
    if as_json:
        emit_json(payload)
        return
    emit_lines([f"removed {removed} capture file(s) for {task or 'every task'}"])


@browser_captures.command("list", epilog=help_text.BROWSER_CAPTURES_LIST_EPILOG)
@click.argument("task", required=False)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def browser_captures_list(ctx: click.Context, task: str | None, as_json_flag: bool) -> None:
    """List the captures on disk (one task's, or all), newest first."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        found = list_captures(config_dir(), task)
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=task or "")
    if as_json:
        emit_json({"captures": found, "count": len(found), "ok": True})
        return
    emit_lines(
        [f"{len(found)} capture(s)"]
        + [
            f"  {item['path']}  ({item['bytes']} bytes"
            + (f", {item['files']} files" if "files" in item else "")
            + f", {item['age_s']}s old)"
            for item in found
        ]
    )


@browser.group("record", epilog=help_text.BROWSER_RECORD_EPILOG)
def browser_record() -> None:
    """Record TASK's browser as a video you can watch and forward, at the speed it happened."""


def _record_encode_options[F: Callable[..., Any]](command: F) -> F:
    """The options `record stop` and `record clip` share for the file they write."""
    for option in reversed(
        [
            click.option(
                "--format",
                "fmt",
                type=click.Choice(list(RECORD_FORMATS)),
                default="mp4",
                show_default=True,
                help="MP4 (plays anywhere; needs ffmpeg) or a short GIF.",
            ),
            click.option(
                "--out",
                type=click.Path(path_type=Path, dir_okay=False),
                help="Write here (the file must not exist yet) instead of the captures folder.",
            ),
            click.option(
                "--speed",
                type=click.FloatRange(min=0.1, max=50.0),
                callback=_finite_wait,
                default=1.0,
                show_default=True,
                help="Play back this many times faster than it happened (1 is real speed).",
            ),
            click.option(
                "--trim-idle",
                "trim_idle",
                type=click.FloatRange(min=0.1),
                callback=_finite_wait,
                default=None,
                help="Show no one stretch longer than this many seconds (a long wait).",
            ),
            click.option(
                "--keep-frames", is_flag=True, help="Keep the numbered JPEG frames and index."
            ),
        ]
    ):
        command = option(command)
    return command


def _narration_options[F: Callable[..., Any]](command: F) -> F:
    """The options `record stop` takes for the narration of the video it writes."""
    for option in reversed(
        [
            click.option(
                "--narration/--no-narration",
                "narration",
                default=True,
                show_default=True,
                help="Speak the cues given with `narrate` into the video (MP4 only).",
            ),
            click.option(
                "--voice",
                help="The engine's voice for the narration (the engine's own default if unset).",
            ),
            click.option(
                "--narration-speed",
                type=click.FloatRange(min=SPEED_MIN, max=SPEED_MAX),
                callback=_finite_speed,
                default=1.0,
                show_default=True,
                help="How fast the narration is spoken (1 is the voice's normal pace).",
            ),
            click.option(
                "--engine",
                type=click.Choice(list(ENGINE_NAMES)),
                default="auto",
                show_default=True,
                help="The offline speech engine: Kokoro once `narration setup` was run, else say.",
            ),
            click.option(
                "--hold-for-narration",
                is_flag=True,
                help="Let the video run past the session's end, the last frame held, so the "
                "last cue is heard whole (the video is then longer than the session).",
            ),
        ]
    ):
        command = option(command)
    return command


def _record_notes(p: dict[str, Any]) -> list[str]:
    cards = f", {p['cards']} left out" if p["cards"] else ""
    captions = f", {p['captions']} captions" if p["captions"] else ""
    return [
        f"  {p['path']}  ({p['seconds']} s, {p['bytes']} bytes, {p['frames']} frames"
        f"{cards}{captions}, ended: {p['ended']})",
        *_narration_notes(p.get("narration")),
        *([f"  frames: {p['frames_dir']}"] if p["frames_dir"] else []),
        f"  {p['untrusted']}",
    ]


def _narration_notes(told: dict[str, Any] | None) -> list[str]:
    """The line a written video adds for its narration (counts only, never the text)."""
    if not told:
        return []
    if "skipped" in told:
        return [f"  narration: {told['cues']} cue(s) left out ({told['skipped']})"]
    late = f", {told['late']} late by up to {told['max_late_s']} s" if told["late"] else ""
    cut = f", {told['cut']} cut off at the end" if told["cut"] else ""
    hold = f", the video held {told['hold_s']} s for it" if told["hold_s"] else ""
    return [
        f"  narration: {told['cues']} cue(s), {told['spoken_s']} s of {told['engine']} "
        f"({told['voice']}){late}{cut}{hold}"
    ]


def _record_mask_option[F: Callable[..., Any]](command: F) -> F:
    """`--mask` for the record commands: elements covered in every picture a recording keeps."""
    return click.option(
        "--mask",
        multiple=True,
        metavar="ROLE[:NAME]",
        help=(
            "Cover every element with this role (and exact name, when given) with a solid bar "
            "in every picture the recording keeps; repeat it. A stretch where a mask matches "
            "nothing is left out of the video as a card. Frames are taken by the browser with "
            "the bars drawn, so the video is less smooth than an unmasked one."
        ),
    )(command)


@browser_record.command("start", epilog=help_text.BROWSER_RECORD_START_EPILOG)
@click.argument("task")
@_record_mask_option
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def browser_record_start(
    ctx: click.Context, task: str, mask: tuple[str, ...], as_json_flag: bool
) -> None:
    """Start recording TASK's page until `record stop` (it only looks)."""
    _browser_action(
        ctx,
        as_json_flag,
        task,
        lambda: start_recording(load_browser_setup(), task, masks=mask),
        "recording started",
        notes=lambda p: [
            *([f"  covered by {p['masks']} mask option(s)"] if p.get("masks") else []),
            f"  stop it with: blumkin browser record stop {task}",
        ],
    )


@browser_record.command("stop", epilog=help_text.BROWSER_RECORD_STOP_EPILOG)
@click.argument("task")
@_record_encode_options
@_narration_options
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def browser_record_stop(
    ctx: click.Context,
    task: str,
    fmt: str,
    out: Path | None,
    speed: float,
    trim_idle: float | None,
    keep_frames: bool,
    narration: bool,
    voice: str | None,
    narration_speed: float,
    engine: str,
    hold_for_narration: bool,
    as_json_flag: bool,
) -> None:
    """Stop TASK's recording and write the video."""
    _browser_action(
        ctx,
        as_json_flag,
        task,
        lambda: stop_recording(
            load_browser_setup(),
            task,
            fmt=fmt,
            out=out,
            speed=speed,
            trim_idle_s=trim_idle,
            keep_frames=keep_frames,
            narration=(
                NarrationOptions(
                    engine=engine,
                    voice=voice,
                    speed=narration_speed,
                    hold=hold_for_narration,
                )
                if narration
                else None
            ),
        ),
        "recording written",
        notes=_record_notes,
    )


@browser_record.command("status", epilog=help_text.BROWSER_RECORD_STATUS_EPILOG)
@click.argument("task")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def browser_record_status(ctx: click.Context, task: str, as_json_flag: bool) -> None:
    """Say whether TASK is being recorded, and for how long."""

    def notes(p: dict[str, Any]) -> list[str]:
        if p["recording"]:
            return [f"  recording for {p['seconds']} s"]
        if p.get("unfinished"):
            return [
                f"  an unfinished recording is waiting: run `blumkin browser record stop {task}`"
            ]
        return ["  not recording"]

    _browser_action(
        ctx,
        as_json_flag,
        task,
        lambda: recording_status(load_browser_setup(), task),
        "recording status",
        notes=notes,
    )


@browser_record.command("clip", epilog=help_text.BROWSER_RECORD_CLIP_EPILOG)
@click.argument("task")
@click.option(
    "--seconds",
    type=click.FloatRange(min=1.0, max=RECORD_MAX_SECONDS),
    callback=_finite_wait,
    required=True,
    help=f"How long to record, 1 to {RECORD_MAX_SECONDS:g} seconds.",
)
@_record_mask_option
@_record_encode_options
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def browser_record_clip(
    ctx: click.Context,
    task: str,
    mask: tuple[str, ...],
    seconds: float,
    fmt: str,
    out: Path | None,
    speed: float,
    trim_idle: float | None,
    keep_frames: bool,
    as_json_flag: bool,
) -> None:
    """Record TASK's page for a fixed number of seconds and write the video."""
    _browser_action(
        ctx,
        as_json_flag,
        task,
        lambda: clip_recording(
            load_browser_setup(),
            task,
            seconds=seconds,
            fmt=fmt,
            out=out,
            speed=speed,
            trim_idle_s=trim_idle,
            keep_frames=keep_frames,
            masks=mask,
        ),
        "recording written",
        notes=_record_notes,
    )


@browser.group("narration", epilog=help_text.BROWSER_NARRATION_EPILOG)
def browser_narration() -> None:
    """Set up and check the offline voice that narrates a recording."""


@browser_narration.command("setup", epilog=help_text.BROWSER_NARRATION_SETUP_EPILOG)
@click.option(
    "--yes",
    is_flag=True,
    help="Do not ask: download and install after the plan is shown (about 500 MB on disk).",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def browser_narration_setup(ctx: click.Context, yes: bool, as_json_flag: bool) -> None:
    """Download and install the Kokoro voice once, after you confirm what that means."""
    as_json = _as_json(ctx, as_json_flag)
    if as_json and not yes:
        raise click.UsageError(
            "Expected --yes with --json (a prompt cannot be answered), got neither"
        )

    def confirm(shown: dict[str, Any]) -> bool:
        if yes:
            return True
        emit_lines(_narration_plan_lines(shown))
        return _ask_yes_no("Download and install it?")

    try:
        result = run_setup(
            config_dir(),
            confirm=confirm,
            say=(lambda text: None) if as_json else (lambda text: emit_lines([f"  {text}"])),
        )
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task="")
    if as_json:
        emit_json(result)
        return
    if result["already"]:
        emit_lines(["narration voice: already set up"])
    else:
        emit_lines([f"narration voice: set up (a test word took {result['test_seconds']} s)"])


@browser_narration.command("status", epilog=help_text.BROWSER_NARRATION_STATUS_EPILOG)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def browser_narration_status(ctx: click.Context, as_json_flag: bool) -> None:
    """Say whether the Kokoro voice is set up, and which engine `auto` will use."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        found = narration_status(config_dir())
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task="")
    found["auto"] = "kokoro" if found["installed"] else "say"
    if as_json:
        emit_json({"ok": True, **found})
        return
    emit_lines(
        [
            "kokoro: " + ("set up" if found["installed"] else "not set up"),
            f"auto uses: {found['auto']}"
            + ("" if found["installed"] else " (run `blumkin browser narration setup` for Kokoro)"),
        ]
    )


def _narration_plan_lines(shown: dict[str, Any]) -> list[str]:
    """What the setup is about to fetch, for the person to read before they say yes."""
    lines = [
        "The Kokoro voice needs these three downloads (each checked against a pinned SHA-256):"
    ]
    for item in shown["downloads"]:
        lines.append(f"  {item['name']}  {item['size'] / 1e6:.1f} MB  ({item['purpose']})")
        lines.append(f"    from {item['url']}")
    lines.append(
        "and these Python packages (pinned version ranges; your installer's index and no hash "
        "check), into a private folder:"
    )
    lines.append("  " + ", ".join(shown["packages"]))
    lines.append(
        f"{shown['total_bytes'] / 1e6:.0f} MB for the three files, plus about 130 MB for the "
        "packages: about 500 MB on disk, kept under your blumkin config folder."
    )
    return lines


@browser.command("narrate", epilog=help_text.BROWSER_NARRATE_EPILOG)
@click.argument("task")
@click.argument("text")
@click.option(
    "--ahead",
    is_flag=True,
    help="Place the cue just before the next browser command, so it is heard before the click.",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def browser_narrate(
    ctx: click.Context, task: str, text: str, ahead: bool, as_json_flag: bool
) -> None:
    """Add a spoken cue to TASK's running recording (your own words, never the page's)."""
    _browser_action(
        ctx,
        as_json_flag,
        task,
        lambda: narrate_recording(load_browser_setup(), task, text, ahead=ahead),
        "narration added",
        notes=lambda p: [f"  {p['cues']} cue(s) so far; `record stop {task}` speaks them"],
    )


@browser.command("screenshot", epilog=help_text.BROWSER_SCREENSHOT_EPILOG)
@click.argument("task")
@click.option(
    "--within",
    help="Capture one element, as ROLE or ROLE:NAME (for example dialog), not the viewport.",
)
@click.option(
    "--mask",
    multiple=True,
    metavar="ROLE[:NAME]",
    help=(
        "Cover every element with this role (and exact name, when given) with a solid bar "
        "before the picture is kept; repeat it. A mask that matches nothing refuses the capture."
    ),
)
@click.option("--full-page", is_flag=True, help="Capture the whole scrollable page.")
@click.option(
    "--max-width",
    type=click.IntRange(min=0),
    default=SCREENSHOT_MAX_WIDTH,
    show_default=True,
    help="Shrink a wider image to this many pixels (0 keeps the display's own size).",
)
@click.option(
    "--out",
    type=click.Path(path_type=Path, dir_okay=False),
    help="Write here (the file must not exist yet) instead of the captures folder.",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def browser_screenshot(
    ctx: click.Context,
    task: str,
    within: str | None,
    mask: tuple[str, ...],
    full_page: bool,
    max_width: int,
    out: Path | None,
    as_json_flag: bool,
) -> None:
    """Take a PNG of TASK's page (never a sign-in page; it only looks)."""
    _browser_action(
        ctx,
        as_json_flag,
        task,
        lambda: screenshot_task(
            load_browser_setup(),
            task,
            within=within,
            full_page=full_page,
            max_width=max_width,
            out=out,
            mask=mask,
        ),
        "screenshot taken",
        notes=lambda p: [
            f"  {p['path']}  ({p['width']}x{p['height']}, {p['bytes']} bytes)",
            *([f"  covered by {p['masks']} mask option(s)"] if p["masks"] else []),
            f"  {p['untrusted']}",
        ],
    )


@browser.command("sign-in", epilog=help_text.BROWSER_SIGN_IN_EPILOG)
@click.argument("task")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.option(
    "--wait",
    "wait_s",
    type=click.FloatRange(min=0.0, max=MAX_WAIT_S),
    callback=_finite_wait,
    default=DEFAULT_PICK_WAIT_S,
    show_default=True,
    help="Seconds to wait, after the click, for the page to reach one of the task's hosts.",
)
@click.pass_context
def browser_sign_in(ctx: click.Context, task: str, as_json_flag: bool, wait_s: float) -> None:
    """Pick the profile's own account on an identity provider's account picker (never types)."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        payload = sign_in_task(
            load_browser_setup(), task, email=_load_config().email, wait_s=wait_s
        )
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=task)
    if as_json:
        emit_json(payload)
        return
    lines = [f"{task}: selected the account {payload['account']} on {payload['host']}"]
    if payload.get("next"):
        lines.append(sanitize_terminal(str(payload["next"])))
    emit_lines(lines)


@browser.command("handoff", epilog=help_text.BROWSER_HANDOFF_EPILOG)
@click.argument("task")
@click.option(
    "--decision", "decisions", multiple=True, help="A decision the user still has to make."
)
@click.option("--filled", "filled", multiple=True, help="What the task filled in (repeatable).")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.option("--step", "steps", multiple=True, help="A final step for the user, in order.")
@click.pass_context
def browser_handoff(
    ctx: click.Context,
    task: str,
    decisions: tuple[str, ...],
    filled: tuple[str, ...],
    as_json_flag: bool,
    steps: tuple[str, ...],
) -> None:
    """End a task: filled in, never submitted; here is what you click next."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        result = handoff_task(task, decisions=decisions, filled=filled, steps=steps)
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=task)
    if as_json:
        emit_json({"ok": True, **result.to_payload()})
        return
    emit_lines(format_handoff_human(result).splitlines())


@browser.group("ledger", epilog=help_text.BROWSER_LEDGER_EPILOG)
def browser_ledger() -> None:
    """Remember what has been filed for one instance of a task."""


@browser_ledger.command("apply", epilog=help_text.BROWSER_LEDGER_APPLY_EPILOG)
@click.argument("task")
@click.argument("instance")
@click.argument("kind", type=click.Choice(["day", "receipt"]))
@click.argument("item")
@click.option("--flow", required=True, help="Recorded site-model flow name to run.")
@click.option(
    "--value",
    "value",
    multiple=True,
    help="Flow binding as KEY=VALUE (repeatable), for fill/goto/upload.",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.option("--sha256", default=None, help="SHA-256 of a receipt's file (64 hex digits).")
@click.option(
    "--also-sha256",
    "also_sha256",
    multiple=True,
    help="SHA-256 of another file that supports the same receipt, such as proof of payment "
    "(64 hex digits, repeatable).",
)
@click.option(
    "--from-step",
    "from_step",
    type=click.IntRange(min=1),
    default=None,
    help="Start from this step (1-based), after a handoff step paused the run (default: the "
    "start, unless the item stopped part way).",
)
@click.option(
    "--restart",
    is_flag=True,
    help="Run the flow again from step 1 for an item that stopped part way (steps already "
    "done are repeated).",
)
@click.pass_context
def browser_ledger_apply(
    ctx: click.Context,
    task: str,
    instance: str,
    kind: str,
    item: str,
    flow: str,
    value: tuple[str, ...],
    as_json_flag: bool,
    sha256: str | None,
    also_sha256: tuple[str, ...],
    from_step: int | None,
    restart: bool,
) -> None:
    """Run a recorded flow for one item and mark it filled (no-op if already verified)."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        payload = ledger_apply(
            load_browser_setup(),
            task,
            instance,
            kind,
            item,
            flow=flow,
            value=value,
            sha256=sha256,
            also_sha256=also_sha256,
            from_step=from_step,
            restart=restart,
        )
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=task)
    if as_json:
        emit_json(payload)
        return
    state = payload["item"]["state"]
    noop = " (already verified)" if payload["noop"] else ""
    lines = [f"{task}/{instance}: {kind} {item} {state}{noop}; {payload['status']['summary']}"]
    lines.extend(f"verified {v['parameter']}: {v['status']}" for v in payload.get("verified", ()))
    timing = payload.get("timing")
    if timing:
        lines.append(_timing_line(timing))
    paused = payload.get("paused")
    if paused:
        lines.append(f"paused at step {paused['step']}: {sanitize_terminal(paused['instruction'])}")
        lines.append(
            f"when it is done, run the same command with --from-step {paused['resume_from_step']}"
        )
    emit_lines(lines)


@browser_ledger.command("apply-batch", epilog=help_text.BROWSER_LEDGER_APPLY_BATCH_EPILOG)
@click.argument("task")
@click.argument("instance")
@click.argument("kind", type=click.Choice(["day", "receipt"]))
@click.argument("batch_file", type=click.Path(dir_okay=False, path_type=Path))
@click.option("--flow", required=True, help="Recorded site-model flow name to run for each item.")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def browser_ledger_apply_batch(
    ctx: click.Context,
    task: str,
    instance: str,
    kind: str,
    batch_file: Path,
    flow: str,
    as_json_flag: bool,
) -> None:
    """Run one recorded flow for every item in a JSON file; stop at the first handoff or error."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        payload = ledger_apply_batch(
            load_browser_setup(), task, instance, kind, batch_file, flow=flow
        )
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=task)
    if not payload["ok"]:
        # The failure is in the result (partial items, not_run), so it is printed whole; the
        # message on stderr keeps the output contract of a failing command.
        click.echo(
            f"error: the batch stopped at {sanitize_terminal(payload['stopped_item'])}: "
            f"{sanitize_terminal(payload['error'])}",
            err=True,
        )
    if as_json:
        emit_json(payload)
        if not payload["ok"]:
            raise SystemExit(EXIT_OTHER)
        return
    count, seconds = len(payload["items"]), payload["total_seconds"]
    lines = [f"{task}/{instance}: {count} {kind} item(s) listed, {seconds:g}s in steps"]
    for entry in payload["items"]:
        item = entry["item"]
        noop = " (already verified)" if entry["noop"] else ""
        lines.append(f"{sanitize_terminal(item['item'])}: {item['state']}{noop}")
        timing = entry.get("timing")
        if timing:
            lines.append(_timing_line(timing))
        paused = entry.get("paused")
        if paused:
            lines.append(
                f"paused at step {paused['step']}: {sanitize_terminal(paused['instruction'])}"
            )
            lines.append(
                "when it is done, run `blumkin browser ledger apply` for that item with "
                f"--from-step {paused['resume_from_step']}, then another batch for the rest"
            )
    if payload.get("error"):
        left = f" ({payload['stopped_state']})" if payload.get("stopped_state") else ""
        lines.append(
            f"stopped at {sanitize_terminal(payload['stopped_item'])}{left}: "
            f"{sanitize_terminal(payload['error'])}"
        )
        if payload.get("stopped_timing"):
            lines.append(_timing_line(payload["stopped_timing"]))
    if payload["not_run"]:
        lines.append(f"not run: {sanitize_terminal(', '.join(payload['not_run']))}")
    emit_lines(lines)
    if not payload["ok"]:
        raise SystemExit(EXIT_OTHER)


@browser_ledger.command("begin", epilog=help_text.BROWSER_LEDGER_BEGIN_EPILOG)
@click.argument("task")
@click.argument("instance")
@click.option(
    "--expect", "expect", multiple=True, help="Expected items as KIND=COUNT (repeatable)."
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def browser_ledger_begin(
    ctx: click.Context, task: str, instance: str, expect: tuple[str, ...], as_json_flag: bool
) -> None:
    """Start the ledger for one instance of a task."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        payload = ledger_begin(load_browser_setup(), task, instance, expect=expect)
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=task)
    _emit_ledger(payload, as_json=as_json)


@browser_ledger.command("expect", epilog=help_text.BROWSER_LEDGER_EXPECT_EPILOG)
@click.argument("task")
@click.argument("instance")
@click.option(
    "--expect",
    "expect",
    multiple=True,
    required=True,
    help="New expected items as KIND=COUNT (repeatable); other kinds keep their count.",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def browser_ledger_expect(
    ctx: click.Context, task: str, instance: str, expect: tuple[str, ...], as_json_flag: bool
) -> None:
    """Change how many items an open instance expects, when the plan changed."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        payload = ledger_expect(load_browser_setup(), task, instance, expect=expect)
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=task)
    _emit_ledger(payload, as_json=as_json)


@browser_ledger.command("decide", epilog=help_text.BROWSER_LEDGER_DECIDE_EPILOG)
@click.argument("task")
@click.argument("instance")
@click.argument("decision")
@click.option(
    "--answer",
    required=True,
    help="The person's answer: one short line, no amount.",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def browser_ledger_decide(
    ctx: click.Context,
    task: str,
    instance: str,
    decision: str,
    answer: str,
    as_json_flag: bool,
) -> None:
    """Answer an open decision that a handoff left for the person."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        payload = ledger_decide(load_browser_setup(), task, instance, decision, answer)
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=task)
    _emit_ledger(payload, as_json=as_json, items=True)


@browser_ledger.command("exclude", epilog=help_text.BROWSER_LEDGER_EXCLUDE_EPILOG)
@click.argument("task")
@click.argument("instance")
@click.argument("kind", type=click.Choice(["day", "receipt"]))
@click.argument("item")
@click.option(
    "--reason",
    required=True,
    type=click.Choice(EXCLUDE_REASONS),
    help="Why the person left it out (fixed words, never free text).",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.option("--yes", is_flag=True, help="Confirm that the person chose to leave it out.")
@click.pass_context
def browser_ledger_exclude(
    ctx: click.Context,
    task: str,
    instance: str,
    kind: str,
    item: str,
    reason: str,
    as_json_flag: bool,
    yes: bool,
) -> None:
    """Record that the person left an item out, so no later session files it again."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        payload = ledger_exclude(load_browser_setup(), task, instance, kind, item, reason, yes=yes)
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=task)
    _emit_ledger(payload, as_json=as_json, items=True)


@browser_ledger.command("include", epilog=help_text.BROWSER_LEDGER_INCLUDE_EPILOG)
@click.argument("task")
@click.argument("instance")
@click.argument("kind", type=click.Choice(["day", "receipt"]))
@click.argument("item")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.option("--yes", is_flag=True, help="Confirm that the person wants the item back.")
@click.pass_context
def browser_ledger_include(
    ctx: click.Context,
    task: str,
    instance: str,
    kind: str,
    item: str,
    as_json_flag: bool,
    yes: bool,
) -> None:
    """Take an excluded item back into the report (it is staged again)."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        payload = ledger_include(load_browser_setup(), task, instance, kind, item, yes=yes)
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=task)
    _emit_ledger(payload, as_json=as_json, items=True)


@browser_ledger.command("discard", epilog=help_text.BROWSER_LEDGER_DISCARD_EPILOG)
@click.argument("task")
@click.argument("instance")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.option("--yes", is_flag=True, help="Confirm closing the instance as discarded.")
@click.pass_context
def browser_ledger_discard(
    ctx: click.Context, task: str, instance: str, as_json_flag: bool, yes: bool
) -> None:
    """Close the instance as discarded (the journal is kept)."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        payload = ledger_discard(load_browser_setup(), task, instance, yes=yes)
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=task)
    _emit_ledger(payload, as_json=as_json)


@browser_ledger.command("handoff", epilog=help_text.BROWSER_LEDGER_HANDOFF_EPILOG)
@click.argument("task")
@click.argument("instance")
@click.option(
    "--step",
    "step",
    multiple=True,
    required=True,
    help="Final click instruction for the user (repeatable).",
)
@click.option(
    "--decision",
    "decision",
    multiple=True,
    help="Open decision still needing the user (repeatable).",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def browser_ledger_handoff(
    ctx: click.Context,
    task: str,
    instance: str,
    step: tuple[str, ...],
    decision: tuple[str, ...],
    as_json_flag: bool,
) -> None:
    """Build the filled-in / NOT-submitted handoff from the ledger."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        payload = ledger_handoff(load_browser_setup(), task, instance, step=step, decision=decision)
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=task)
    if as_json:
        emit_json(payload)
        return
    from blumkin.browser.handoff import format_handoff_human, parse_handoff

    emit_lines([format_handoff_human(parse_handoff(payload))])


@browser_ledger.command("list", epilog=help_text.BROWSER_LEDGER_LIST_EPILOG)
@click.argument("task")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def browser_ledger_list(ctx: click.Context, task: str, as_json_flag: bool) -> None:
    """List the task's instances."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        payload = ledger_list(load_browser_setup(), task)
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=task)
    if as_json:
        emit_json(payload)
        return
    if not payload["instances"]:
        begin = f"blumkin browser ledger begin {task} INSTANCE"
        emit_lines([f"{task}: no instances (start one with `{begin}`)"])
        return
    emit_lines([f"{entry['instance']}: {entry['phase']}" for entry in payload["instances"]])


@browser_ledger.command("reconcile", epilog=help_text.BROWSER_LEDGER_RECONCILE_EPILOG)
@click.argument("task")
@click.argument("instance")
@click.argument("kind", type=click.Choice(["day", "receipt"]))
@click.option(
    "--page-item",
    "page_item",
    multiple=True,
    help="Item id observed on the live page (repeatable).",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def browser_ledger_reconcile(
    ctx: click.Context,
    task: str,
    instance: str,
    kind: str,
    page_item: tuple[str, ...],
    as_json_flag: bool,
) -> None:
    """Compare the ledger with page ids (read-only; never re-adds)."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        payload = ledger_reconcile(
            load_browser_setup(), task, instance, kind=kind, page_item=page_item
        )
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=task)
    if as_json:
        emit_json(payload)
        return
    lines = [
        f"{task}/{instance}: matched {len(payload['matched'])}, "
        f"only in ledger {len(payload['only_in_ledger'])}, "
        f"only on page {len(payload['only_on_page'])}"
    ]
    for item in payload["only_in_ledger"]:
        lines.append(f"  ledger only: {item}")
    for item in payload["only_on_page"]:
        lines.append(f"  page only: {item}")
    emit_lines(lines)


@browser_ledger.command("record", epilog=help_text.BROWSER_LEDGER_RECORD_EPILOG)
@click.argument("task")
@click.argument("instance")
@click.argument("kind", type=click.Choice(["day", "receipt"]))
@click.argument("item")
@click.argument("state", type=click.Choice(["staged", "filled", "verified", "failed"]))
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.option("--model-version", type=int, default=None, help="Site model version in use.")
@click.option("--sha256", default=None, help="SHA-256 of a receipt's file (64 hex digits).")
@click.option(
    "--also-sha256",
    "also_sha256",
    multiple=True,
    help="SHA-256 of another file that supports the same receipt, such as proof of payment "
    "(64 hex digits, repeatable).",
)
@click.pass_context
def browser_ledger_record(
    ctx: click.Context,
    task: str,
    instance: str,
    kind: str,
    item: str,
    state: str,
    as_json_flag: bool,
    model_version: int | None,
    sha256: str | None,
    also_sha256: tuple[str, ...],
) -> None:
    """Move one item to a new state."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        payload = ledger_record(
            load_browser_setup(),
            task,
            instance,
            kind,
            item,
            state,
            model_version=model_version,
            sha256=sha256,
            also_sha256=also_sha256,
        )
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=task)
    if as_json:
        emit_json(payload)
        return
    emit_lines(
        [
            f"{task}/{instance}: {payload['kind']} {payload['item']} {payload['state']}; "
            f"{payload['summary']}"
        ]
    )


@browser_ledger.command("stage", epilog=help_text.BROWSER_LEDGER_STAGE_EPILOG)
@click.argument("task")
@click.argument("instance")
@click.argument("kind", type=click.Choice(["day", "receipt"]))
@click.argument("item")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.option("--model-version", type=int, default=None, help="Site model version in use.")
@click.option("--sha256", default=None, help="SHA-256 of a receipt's file (64 hex digits).")
@click.option(
    "--also-sha256",
    "also_sha256",
    multiple=True,
    help="SHA-256 of another file that supports the same receipt, such as proof of payment "
    "(64 hex digits, repeatable).",
)
@click.pass_context
def browser_ledger_stage(
    ctx: click.Context,
    task: str,
    instance: str,
    kind: str,
    item: str,
    as_json_flag: bool,
    model_version: int | None,
    sha256: str | None,
    also_sha256: tuple[str, ...],
) -> None:
    """Stage one item (no-op if already verified)."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        payload = ledger_stage(
            load_browser_setup(),
            task,
            instance,
            kind,
            item,
            sha256=sha256,
            also_sha256=also_sha256,
            model_version=model_version,
        )
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=task)
    if as_json:
        emit_json(payload)
        return
    noop = " (already verified)" if payload["noop"] else ""
    emit_lines(
        [
            f"{task}/{instance}: {kind} {item} {payload['item']['state']}{noop}; "
            f"{payload['status']['summary']}"
        ]
    )


@browser_ledger.command("close", epilog=help_text.BROWSER_LEDGER_CLOSE_EPILOG)
@click.argument("task")
@click.argument("instance")
@click.option(
    "--outcome",
    type=click.Choice(["done", "pending"]),
    required=True,
    help="What the user said: done with the trip, or the instance stays pending.",
)
@click.option(
    "--close-browser",
    "close_browser",
    is_flag=True,
    help="After recording the answer, close the task browser (its profile is kept).",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.option("--yes", is_flag=True, help="Confirm that the user gave that answer.")
@click.pass_context
def browser_ledger_close(
    ctx: click.Context,
    task: str,
    instance: str,
    outcome: str,
    close_browser: bool,
    as_json_flag: bool,
    yes: bool,
) -> None:
    """Record whether the session ended done or pending, then optionally close the browser."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        payload = ledger_close(
            load_browser_setup(),
            task,
            instance,
            close_browser=close_browser,
            outcome=outcome,
            yes=yes,
        )
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=task)
    _emit_ledger(payload, as_json=as_json)


@browser_ledger.command("report", epilog=help_text.BROWSER_LEDGER_REPORT_EPILOG)
@click.argument("task")
@click.argument("instance")
@click.option("--report-id", default=None, help="The report number the server gave it.")
@click.option(
    "--draft-saved/--no-draft-saved",
    "draft_saved",
    default=None,
    help="Whether a draft of the report is saved on the server.",
)
@click.option(
    "--total-confirmed/--no-total-confirmed",
    "total_confirmed",
    default=None,
    help="Whether the user confirmed the report's total (the amount is never recorded).",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def browser_ledger_report(
    ctx: click.Context,
    task: str,
    instance: str,
    report_id: str | None,
    draft_saved: bool | None,
    total_confirmed: bool | None,
    as_json_flag: bool,
) -> None:
    """Record the report itself: its server-side id, that a draft is saved, a confirmed total."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        payload = ledger_report(
            load_browser_setup(),
            task,
            instance,
            draft_saved=draft_saved,
            report_id=report_id,
            total_confirmed=total_confirmed,
        )
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=task)
    _emit_ledger(payload, as_json=as_json)


@browser_ledger.command("status", epilog=help_text.BROWSER_LEDGER_STATUS_EPILOG)
@click.argument("task")
@click.argument("instance")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def browser_ledger_status(ctx: click.Context, task: str, instance: str, as_json_flag: bool) -> None:
    """Show where the instance stands."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        payload = ledger_status(load_browser_setup(), task, instance)
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=task)
    _emit_ledger(payload, as_json=as_json, items=True)


@browser_ledger.command("submitted", epilog=help_text.BROWSER_LEDGER_SUBMITTED_EPILOG)
@click.argument("task")
@click.argument("instance")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.option("--yes", is_flag=True, help="Confirm that you submitted the real form yourself.")
@click.pass_context
def browser_ledger_submitted(
    ctx: click.Context, task: str, instance: str, as_json_flag: bool, yes: bool
) -> None:
    """Record that you submitted the real form."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        payload = ledger_submitted(load_browser_setup(), task, instance, yes=yes)
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=task)
    _emit_ledger(payload, as_json=as_json)


@browser_ledger.command("verify", epilog=help_text.BROWSER_LEDGER_VERIFY_EPILOG)
@click.argument("task")
@click.argument("instance")
@click.argument("kind", type=click.Choice(["day", "receipt"]))
@click.argument("item")
@click.option(
    "--present/--missing",
    "present",
    default=True,
    help="Whether the item was found on the live page.",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.option("--model-version", type=int, default=None, help="Site model version in use.")
@click.option("--sha256", default=None, help="SHA-256 of a receipt's file (64 hex digits).")
@click.option(
    "--also-sha256",
    "also_sha256",
    multiple=True,
    help="SHA-256 of another file that supports the same receipt, such as proof of payment "
    "(64 hex digits, repeatable).",
)
@click.pass_context
def browser_ledger_verify(
    ctx: click.Context,
    task: str,
    instance: str,
    kind: str,
    item: str,
    present: bool,
    as_json_flag: bool,
    model_version: int | None,
    sha256: str | None,
    also_sha256: tuple[str, ...],
) -> None:
    """Mark an item verified when the page shows it, otherwise failed."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        payload = ledger_verify(
            load_browser_setup(),
            task,
            instance,
            kind,
            item,
            present=present,
            sha256=sha256,
            also_sha256=also_sha256,
            model_version=model_version,
        )
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=task)
    if as_json:
        emit_json(payload)
        return
    noop = " (already verified)" if payload["noop"] else ""
    emit_lines(
        [
            f"{task}/{instance}: {kind} {item} {payload['item']['state']}{noop}; "
            f"{payload['status']['summary']}"
        ]
    )


@browser.group("model", epilog=help_text.BROWSER_MODEL_EPILOG)
def browser_model() -> None:
    """Check a recorded site model against the live site, list and compare versions."""


@browser_model.command("check", epilog=help_text.BROWSER_MODEL_CHECK_EPILOG)
@click.argument("task")
@click.argument("page_id")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.option("--version", "version", type=int, default=None, help="Check this saved version.")
@click.pass_context
def browser_model_check(
    ctx: click.Context, task: str, page_id: str, as_json_flag: bool, version: int | None
) -> None:
    """Grade a page of the model against the page the task's browser is on."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        payload = model_check(load_browser_setup(), task, page_id, version=version)
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=task)
    if as_json:
        emit_json(payload)
    else:
        lines = [f"{task}: {page_id} is {payload['grade']} (model version {payload['version']})"]
        if not payload["url_matches"]:
            lines.append(
                f"  the address looks like {payload['url_template']}, not the recorded page"
            )
        lines.extend(f"  {sanitize_terminal(f['note'])}" for f in payload["findings"])
        emit_lines(lines)
    if not payload["ok"]:
        raise SystemExit(EXIT_OTHER)


@browser_model.command("diff", epilog=help_text.BROWSER_MODEL_DIFF_EPILOG)
@click.argument("task")
@click.argument("old", type=int)
@click.argument("new", type=int, required=False)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def browser_model_diff(
    ctx: click.Context, task: str, old: int, new: int | None, as_json_flag: bool
) -> None:
    """Show what changed between two saved versions (the second defaults to the current)."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        payload = model_diff(load_browser_setup(), task, old, new)
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=task)
    if as_json:
        emit_json(payload)
        return
    emit_lines(
        [f"{task}: version {payload['old']} -> {payload['new']}"]
        + [sanitize_terminal(line) for line in payload["lines"]]
    )


@browser_model.group("flow", epilog=help_text.BROWSER_MODEL_FLOW_EPILOG)
def browser_model_flow() -> None:
    """Write a flow into the site model from short specs, without recording it by clicking."""


@browser_model_flow.command("add", epilog=help_text.BROWSER_MODEL_FLOW_ADD_EPILOG)
@click.argument("task")
@click.argument("name")
@click.option(
    "--param",
    "params",
    multiple=True,
    help="A parameter as NAME:KIND (date, file, text) or NAME:choice=A|B (repeatable).",
)
@click.option(
    "--step",
    "steps",
    multiple=True,
    required=True,
    help='A step, in order (repeatable): ACTION [CONTROL] key=value ..., e.g. "fill amount '
    'page=form bind=amount".',
)
@click.option("--replace", is_flag=True, help="Replace a flow of the same name.")
@click.option(
    "--yes", is_flag=True, help="Save it as the next model version (default: check only)."
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def browser_model_flow_add(
    ctx: click.Context,
    task: str,
    name: str,
    params: tuple[str, ...],
    steps: tuple[str, ...],
    replace: bool,
    yes: bool,
    as_json_flag: bool,
) -> None:
    """Add a flow to the task's model; without --yes it only checks the flow."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        payload = model_flow_add(
            load_browser_setup(),
            task,
            name,
            params=params,
            replace=replace,
            steps=steps,
            yes=yes,
        )
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=task)
    if as_json:
        emit_json(payload)
        return
    verb = "replaced" if payload["replaced"] else "added"
    if payload["saved"]:
        lines = [f"{task}: {verb} flow {payload['flow']} (model version {payload['version']})"]
    else:
        lines = [
            f"{task}: flow {payload['flow']} is valid ({payload['steps']} steps); "
            "run again with --yes to save it as the next model version"
        ]
    emit_lines(lines)


@browser_model.command("flows", epilog=help_text.BROWSER_MODEL_FLOWS_EPILOG)
@click.argument("task")
@click.argument("name", required=False)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def browser_model_flows(
    ctx: click.Context, task: str, name: str | None, as_json_flag: bool
) -> None:
    """List the flows of the task's current model with their parameters and steps."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        payload = model_flows(load_browser_setup(), task, name)
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=task)
    if as_json:
        emit_json(payload)
        return
    lines = [f"{task}: model version {payload['version']}, {len(payload['flows'])} flow(s)"]
    for flow in payload["flows"]:
        params = sanitize_terminal(
            " ".join(
                f"{p['name']}:{p['kind']}"
                + (f"={'|'.join(p['choices'])}" if p.get("choices") else "")
                for p in flow["params"]
            )
        )
        lines.append(f"{sanitize_terminal(flow['name'])}" + (f" ({params})" if params else ""))
        for number, step in enumerate(flow["steps"], 1):
            words = " ".join(
                f"{key}={step[key]!r}" if step[key] == "" else f"{key}={step[key]}"
                for key in sorted(step)
                if key not in ("action", "control")
            )
            lines.append(
                sanitize_terminal(
                    f"  {number}. {step['action']} {step.get('control', '')} {words}".rstrip()
                )
            )
    emit_lines(lines)


@browser_model.command("versions", epilog=help_text.BROWSER_MODEL_VERSIONS_EPILOG)
@click.argument("task")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def browser_model_versions(ctx: click.Context, task: str, as_json_flag: bool) -> None:
    """List the saved versions of the task's model."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        payload = model_versions(load_browser_setup(), task)
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=task)
    if as_json:
        emit_json(payload)
        return
    store_line = f"  store: {sanitize_terminal(payload['store'])}"
    if not payload["versions"]:
        emit_lines(
            [f"{task}: no saved model (start with `blumkin browser explore observe`)", store_line]
        )
        return
    listed = ", ".join(str(number) for number in payload["versions"])
    emit_lines([f"{task}: versions {listed} (current {payload['current']})", store_line])


@browser.command("pick", epilog=help_text.BROWSER_PICK_EPILOG)
@click.argument("task")
@click.argument("text")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.option(
    "--nth",
    type=click.IntRange(min=1),
    default=None,
    help="Which match to choose, 1-based in DOM order, when several rows have the same text.",
)
@click.option(
    "--role",
    type=click.Choice(sorted(PICK_ROLES)),
    default="row",
    show_default=True,
    help="What the thing to choose is.",
)
@_frame_options
@click.pass_context
def browser_pick(
    ctx: click.Context,
    task: str,
    text: str,
    as_json_flag: bool,
    nth: int | None,
    role: str,
    frame: int | None,
    host: str | None,
) -> None:
    """Choose a row, option or cell by its exact text, such as a search result.

    --host (or --frame) chooses inside a child frame on another host.
    """
    as_json = _as_json(ctx, as_json_flag)
    try:
        payload = pick_task(
            load_browser_setup(), task, text, nth=nth, role=role, frame=frame, host=host
        )
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=task)
    if as_json:
        emit_json(payload)
        return
    which = f" (match {nth})" if nth is not None else ""
    emit_lines([f"{task}: picked {role} {sanitize_terminal(text)!r}{which}"])


@browser.command("press", epilog=help_text.BROWSER_PRESS_EPILOG)
@click.argument("task")
@click.argument("label")
@click.argument("key")
@_field_options
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def browser_press(
    ctx: click.Context,
    task: str,
    label: str,
    key: str,
    as_json_flag: bool,
    exact: bool,
    frame: int | None,
    host: str | None,
    nth: int | None,
    role: str | None,
) -> None:
    """Press a key in a field (Enter is refused: it submits a form)."""
    _browser_action(
        ctx,
        as_json_flag,
        task,
        lambda: press_task(
            load_browser_setup(),
            task,
            label,
            key,
            exact=exact,
            frame=frame,
            host=host,
            nth=nth,
            role=role,
        ),
        "pressed",
    )


@browser.command("card", epilog=help_text.BROWSER_CARD_EPILOG)
@click.argument("task")
@click.option(
    "--quiet",
    "quiet",
    is_flag=True,
    help="Leave out the untrusted-page-text reminder (injection warnings are still shown).",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def browser_card(ctx: click.Context, task: str, quiet: bool, as_json_flag: bool) -> None:
    """Report an Oracle time card: status, period, total hours and its rows (read-only)."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        payload = card_task(load_browser_setup(), task)
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=task)
    if as_json:
        emit_json(payload)
        return
    status = sanitize_terminal(payload["status"] or "no status shown")
    period = payload["period"]
    lines = [
        f"{task}: time card {status}, {period['start']} to {period['end']}, "
        f"{payload['total_hours']:.3f} hours"
    ]
    if payload["person_number"]:
        lines.append(f"  person number: {sanitize_terminal(payload['person_number'])}")
    for row in payload["rows"]:
        lines.append(
            f"  row {row['row']}: {sanitize_terminal(row['project'])} / "
            f"{sanitize_terminal(row['task'])} / {sanitize_terminal(row['code'])} "
            f"({row['total_hours']:.3f} hours)"
        )
        lines.extend(
            f"    {sanitize_terminal(day)}: {hours:.3f}" for day, hours in row["hours"].items()
        )
    if not payload["totals_agree"]:
        lines.append(
            f"  the rows add up to {payload['rows_total_hours']:.3f} hours, not the "
            f"{payload['total_hours']:.3f} the day totals show: read the card again"
        )
    lines.extend(format_injection_warning_banner(payload["injection_warning"]))
    if not quiet:
        lines.append(payload["untrusted"])
    emit_lines(lines)


@browser.command("cards", epilog=help_text.BROWSER_CARDS_EPILOG)
@click.argument("task")
@click.option(
    "--quiet",
    "quiet",
    is_flag=True,
    help="Leave out the untrusted-page-text reminder (injection warnings are still shown).",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def browser_cards(ctx: click.Context, task: str, quiet: bool, as_json_flag: bool) -> None:
    """List the Oracle time cards the open Existing Time Cards page shows (read-only)."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        payload = cards_task(load_browser_setup(), task)
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=task)
    if as_json:
        emit_json(payload)
        return
    cards = payload["cards"]
    lines = [f"{task}: {len(cards)} time card(s) listed"]
    for card in cards:
        status = sanitize_terminal(card["status"])
        parts = [
            f"{label} {card[key]:g}h"
            for label, key in (
                ("reported", "reported_hours"),
                ("scheduled", "scheduled_hours"),
                ("absence", "absence_hours"),
                ("total", "total_hours"),
            )
            if card.get(key) is not None
        ]
        if card.get("submitted_on"):
            parts.append(f"submitted {card['submitted_on']}")
        detail = f", {', '.join(parts)}" if parts else ""
        lines.append(f"  {card['period_start']} to {card['period_end']}: {status}{detail}")
        if status in _CLOSED_CARD_STATUSES:
            lines.append(f"    a {status} card takes no more hours: enter nothing for it")
    if payload["filters"]:
        shown = "; ".join(sanitize_terminal(f) for f in payload["filters"])
        lines.append(f"limited by: {shown} (a period outside it is not listed)")
    lines.extend(format_injection_warning_banner(payload["injection_warning"]))
    if not quiet:
        lines.append(payload["untrusted"])
    emit_lines(lines)


@browser.command("cell", epilog=help_text.BROWSER_CELL_EPILOG)
@click.argument("task")
@click.argument("row")
@click.argument("column", required=False)
@click.argument("value", required=False)
@click.option(
    "--grid",
    "grid",
    type=click.IntRange(min=1),
    default=1,
    show_default=True,
    help="Which data grid on the page, counting from 1.",
)
@click.option(
    "--quiet",
    "quiet",
    is_flag=True,
    help="Leave out the untrusted-page-text reminder (injection warnings are still shown).",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def browser_cell(
    ctx: click.Context,
    task: str,
    row: str,
    column: str | None,
    value: str | None,
    grid: int,
    quiet: bool,
    as_json_flag: bool,
) -> None:
    """Read or edit one cell of an Oracle JET data grid; with no COLUMN, read the whole row."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        if column is None:
            payload = cell_row_task(load_browser_setup(), task, row, grid=grid)
        else:
            payload = cell_task(load_browser_setup(), task, row, column, value, grid=grid)
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=task)
    if as_json:
        emit_json(payload)
        return
    lines: list[str]
    if column is None:
        lines = [
            f"{task}: read row {payload['row']} ({sanitize_terminal(payload['row_label'])}), "
            f"{len(payload['cells'])} column(s)"
        ]
        lines.extend(
            f"  {sanitize_terminal(c['column_label']) or c['column']}: "
            f"{sanitize_terminal(c['text'])}"
            for c in payload["cells"]
        )
    else:
        cell = payload["cell"]
        verb = "edited" if payload["edited"] else "read"
        lines = [
            f"{task}: {verb} row {cell['row']} ({sanitize_terminal(cell['row_label'])}), "
            f"column {cell['column']} ({sanitize_terminal(cell['column_label'])}): "
            f"{sanitize_terminal(cell['text'])!r}"
        ]
    lines.extend(format_injection_warning_banner(payload["injection_warning"]))
    if not quiet:
        lines.append(payload["untrusted"])
    emit_lines(lines)


@browser.command("grid", epilog=help_text.BROWSER_GRID_EPILOG)
@click.argument("task")
@click.option(
    "--within",
    "within",
    default=None,
    help="Which grid, ROLE or ROLE:NAME (for example `grid:Time card`); default the first.",
)
@click.option(
    "--frame",
    "frame",
    type=click.IntRange(min=1),
    default=None,
    help=(
        "Read child frame N (see `browser frames`); with allowed_hosts declared it must be on one."
    ),
)
@click.option(
    "--host",
    "host",
    default=None,
    help="With --frame: refuse unless that frame is on this host (numbers can shift).",
)
@click.option(
    "--max-rows",
    "max_rows",
    type=click.IntRange(min=1, max=MAX_GRID_ROWS),
    default=200,
    show_default=True,
    help="Rows to list.",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def browser_grid(
    ctx: click.Context,
    task: str,
    within: str | None,
    frame: int | None,
    host: str | None,
    max_rows: int,
    as_json_flag: bool,
) -> None:
    """List a grid's rows and the fields in each cell, so a cell can be reached by its row."""
    as_json = _as_json(ctx, as_json_flag)
    _require_frame_for_host(frame, host)
    if within is not None:
        try:
            parse_within(within)
        except ValueError as exc:
            raise click.UsageError(str(exc)) from exc
    try:
        payload = grid_task(
            load_browser_setup(), task, within=within, frame=frame, host=host, max_rows=max_rows
        )
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=task)
    if as_json:
        emit_json(payload)
        return
    grid = payload["grid"]
    lines = [f"{sanitize_terminal(payload['title'])} - {sanitize_terminal(payload['url'])}"]
    lines.extend(format_injection_warning_banner(payload["injection_warning"]))
    lines.extend(["", payload["untrusted"], ""])
    lines.append(
        f"{grid['role']} {sanitize_terminal(grid['name'])!r}: {len(payload['rows'])} row(s)"
    )
    if payload["columns"]:
        lines.append("  columns: " + " | ".join(sanitize_terminal(c) for c in payload["columns"]))
    for row in payload["rows"]:
        lines.append(f"  row {row['row']}: {sanitize_terminal(row['label'])}")
        for cell in row["cells"]:
            parts = [sanitize_terminal(str(cell["text"]))] if cell["text"] else []
            parts.extend(
                f"--role {f['role']} --exact {shlex.quote(sanitize_terminal(f['name']))} "
                f"--nth {f['nth']}"
                for f in cell["fields"]
            )
            lines.append(f"    {sanitize_terminal(str(cell['column']))}: {'; '.join(parts)}")
    if payload.get("empty_rows"):
        lines.append(f"  ({payload['empty_rows']} empty row(s) not listed)")
    if payload["truncated"]:
        lines.append("  (more rows follow: raise --max-rows)")
    emit_lines(lines)


@browser.command("read", epilog=help_text.BROWSER_READ_EPILOG)
@click.argument("task")
@click.option("--aria", is_flag=True, help="Show the ARIA snapshot (roles and names), not text.")
@click.option(
    "--compact",
    "compact",
    is_flag=True,
    help="With text: collapse runs of whitespace to one space and drop blank lines.",
)
@click.option(
    "--frame",
    "frame",
    type=click.IntRange(min=1),
    default=None,
    help=(
        "Read child frame N (see `browser frames`) instead of the pag"
        "e; with allowed_hosts declared it must be on one."
    ),
)
@click.option(
    "--host",
    "host",
    default=None,
    help="With --frame: refuse unless that frame is on this host (numbers can shift).",
)
@click.option(
    "--within",
    "within",
    default=None,
    help="With --aria: keep one subtree, ROLE or ROLE:NAME (for example `dialog`).",
)
@click.option(
    "--options",
    "expand_options",
    is_flag=True,
    help="List every option of a dropdown (summarized by default in --aria and in a text read of "
    "the page; a frame text read always lists them).",
)
@click.option(
    "--offset",
    "offset",
    type=click.IntRange(min=0),
    default=0,
    show_default=True,
    help="Start at this character (the JSON `next_offset` says where the next window starts).",
)
@click.option(
    "--limit",
    "limit",
    type=click.IntRange(min=1, max=MAX_READ_LIMIT),
    default=MAX_READ_CHARS,
    show_default=True,
    help="Characters to return.",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.option(
    "--wait",
    "wait_s",
    type=click.FloatRange(min=0.0, max=MAX_WAIT_S),
    callback=_finite_wait,
    default=None,
    help="With --frame: seconds to wait for the frame to attach (and, as text, have text).",
)
@click.pass_context
def browser_read(
    ctx: click.Context,
    task: str,
    aria: bool,
    compact: bool,
    frame: int | None,
    host: str | None,
    within: str | None,
    expand_options: bool,
    offset: int,
    limit: int,
    as_json_flag: bool,
    wait_s: float | None,
) -> None:
    """Read the page, or one child frame (`--frame`), as text or an ARIA snapshot (untrusted)."""
    as_json = _as_json(ctx, as_json_flag)
    if compact and aria:
        raise click.UsageError("--compact applies to a text read, not --aria")
    if host is not None and frame is None:
        raise click.UsageError("--host needs --frame")
    if wait_s is not None and frame is None:
        raise click.UsageError("--wait needs --frame")
    if within is not None and not aria:
        raise click.UsageError("--within needs --aria")
    if within is not None:
        try:
            parse_within(within)
        except ValueError as exc:
            raise click.UsageError(str(exc)) from exc
    try:
        payload = read_task(
            load_browser_setup(),
            task,
            aria=aria,
            compact=compact,
            frame=frame,
            host=host,
            wait_s=wait_s or 0.0,
            within=within,
            expand_options=expand_options,
            offset=offset,
            limit=limit,
        )
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=task)
    if as_json:
        emit_json(payload)
        return
    lines = [f"{sanitize_terminal(payload['title'])} - {sanitize_terminal(payload['url'])}"]
    lines.extend(format_injection_warning_banner(payload["injection_warning"]))
    lines.extend(["", payload["untrusted"], ""])
    lines.extend(sanitize_terminal(payload["text"]).splitlines())
    if payload["within_matches"] > 1:
        lines.extend(
            ["", f"[{payload['within_matches']} nodes matched --within; the first is shown]"]
        )
    if payload["truncated"]:
        lines.extend(
            [
                "",
                f"[truncated: characters {payload['offset']} to {payload['next_offset']} of "
                f"{payload['total_chars']} are shown; continue with --offset "
                f"{payload['next_offset']}]",
            ]
        )
    emit_lines(lines)


@browser.command("refresh-tab", epilog=help_text.BROWSER_REFRESH_TAB_EPILOG)
@click.argument("task")
@click.argument("tab")
@click.option("--via", required=True, help="The other tab to select first (a declared control).")
@click.option(
    "--wait",
    "wait_s",
    type=click.FloatRange(min=0.0, max=MAX_WAIT_S),
    callback=_finite_wait,
    default=None,
    help="Seconds to wait for each tab to appear (default 30).",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def browser_refresh_tab(
    ctx: click.Context, task: str, tab: str, via: str, wait_s: float | None, as_json_flag: bool
) -> None:
    """Reload a tab's pane by selecting another tab and then this one again."""
    if via == tab:
        raise click.UsageError("--via must name a different tab than the one to refresh")
    _browser_action(
        ctx,
        as_json_flag,
        task,
        lambda: refresh_tab_task(load_browser_setup(), task, tab, via, wait_s),
        f"refreshed tab {sanitize_terminal(tab)!r} via {sanitize_terminal(via)!r}",
    )


@browser.command("transcript", epilog=help_text.BROWSER_TRANSCRIPT_EPILOG)
@click.argument("task")
@click.option(
    "--duration",
    "duration",
    default=None,
    help="How long the meeting ran (34m06s, 1h05m, 34:06 or seconds), to check the tail.",
)
@click.option(
    "--out",
    "out",
    type=click.Path(path_type=Path),
    default=None,
    help="Write the transcript to this new file (mode 0600) instead of stdout.",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def browser_transcript(
    ctx: click.Context, task: str, duration: str | None, out: Path | None, as_json_flag: bool
) -> None:
    """Capture a Teams transcript pane end to end and report any gaps (read-only)."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        duration_s = parse_duration(duration) if duration is not None else None
    except ValueError as exc:
        raise click.UsageError(str(exc)) from exc
    try:
        payload = transcript_task(load_browser_setup(), task, duration_s=duration_s, out=out)
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=task)
    if as_json:
        emit_json(payload)
        return
    coverage = payload["coverage"]
    lines: list[str] = []
    lines.extend(format_injection_warning_banner(payload["injection_warning"]))
    if payload["text"] is not None:
        lines.extend([payload["untrusted"], ""])
        lines.extend(sanitize_terminal(payload["text"]).splitlines())
        lines.append("")
    verdict = "complete" if coverage["complete"] else "INCOMPLETE"
    where = f" -> {payload['out']}" if payload["out"] else ""
    lines.append(
        f"{task}: transcript {verdict}, {coverage['entries']} entries, "
        f"{len(coverage['speakers'])} speakers{where}"
    )
    lines.extend(f"  problem: {problem}" for problem in coverage["problems"])
    emit_lines(lines)


@browser.command("options", epilog=help_text.BROWSER_OPTIONS_EPILOG)
@click.argument("task")
@click.argument("label")
@_field_options
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def browser_options(
    ctx: click.Context,
    task: str,
    label: str,
    as_json_flag: bool,
    exact: bool,
    frame: int | None,
    host: str | None,
    nth: int | None,
    role: str | None,
) -> None:
    """List every option of the dropdown with that label, choosing none."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        payload = options_task(
            load_browser_setup(),
            task,
            label,
            exact=exact,
            frame=frame,
            host=host,
            nth=nth,
            role=role,
        )
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=task)
    if as_json:
        emit_json(payload)
        return
    lines = [f"{task}: {payload['count']} option(s) in {sanitize_terminal(label)!r}"]
    lines.extend(["", payload["untrusted"], ""])
    lines.extend(f"  {sanitize_terminal(name)}" for name in payload["options"])
    if not payload["complete"]:
        lines.append("  (the list may hold more: the scroll or option cap was reached)")
    if not payload["closed"]:
        lines.append("  warning: the list could not be closed; look at the page before going on")
    emit_lines(lines)


@browser.command("inspect", epilog=help_text.BROWSER_INSPECT_EPILOG)
@click.argument("task")
@click.argument("label", required=False)
@_field_options
@click.option(
    "--requests",
    "requests",
    is_flag=True,
    help="List the resources the page loaded since its last navigation (no label).",
)
@click.option(
    "--watch",
    "watch",
    type=click.FloatRange(min=MIN_WATCH_S, max=MAX_WATCH_S),
    default=None,
    help="With --requests: listen for this many seconds instead and list the requests the "
    "page makes, with their method (run it as a background command while something acts).",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def browser_inspect(
    ctx: click.Context,
    task: str,
    label: str | None,
    as_json_flag: bool,
    exact: bool,
    frame: int | None,
    host: str | None,
    nth: int | None,
    role: str | None,
    requests: bool,
    watch: float | None,
) -> None:
    """Facts about one element (class names, visibility, state) or the page's resources."""
    if requests == (label is not None):
        raise click.UsageError("give a LABEL to inspect, or --requests (not both, not neither)")
    if watch is not None and not requests:
        raise click.UsageError("--watch needs --requests")
    as_json = _as_json(ctx, as_json_flag)
    try:
        payload = inspect_task(
            load_browser_setup(),
            task,
            label,
            exact=exact,
            frame=frame,
            host=host,
            nth=nth,
            requests=requests,
            role=role,
            watch=watch,
        )
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=task)
    if as_json:
        emit_json(payload)
        return
    if payload.get("mode") == "requests":
        watched = payload.get("watched_s")
        lines = [
            f"{task}: {payload['count']} request(s) in the {watched} seconds watched"
            if watched is not None
            else f"{task}: {payload['count']} resource(s) loaded since the last navigation"
        ]
        lines.extend(
            f"  {entry.get('method', ''):<7} {entry['kind']:<14} "
            f"{entry.get('outcome') or entry['status'] or '-':>7} "
            f"{entry['ms']:>5} ms  {sanitize_terminal(entry['where'])}"
            for entry in payload["requests"]
        )
        emit_lines(lines)
        return
    shown = sanitize_terminal(label or "")
    if payload["status"] == "missing":
        asked = f", fewer than --nth {nth}" if nth is not None else ""
        emit_lines([f"{task}: {shown!r} is missing ({payload['count']} match(es){asked})"])
        return
    if payload["status"] != "found":
        emit_lines(
            [
                f"{task}: {shown!r} is {payload['status']} ({payload['count']} match(es), "
                f"{payload['visible_count']} visible); narrow it with --nth, --exact or --role"
            ]
        )
        return
    state = ", ".join(
        word
        for word, on in (
            ("visible" if payload["visible"] else "hidden", True),
            ("enabled" if payload["enabled"] else "disabled", True),
            ("focused", payload["focused"]),
            ("read-only", payload["readonly"]),
        )
        if on
    )
    kind = payload["tag"] + (f" type={payload['input_type']}" if payload["input_type"] else "")
    lines = [f"{task}: {shown!r} is a {kind}"]
    if payload["element_role"]:
        lines.append(f"  role: {sanitize_terminal(payload['element_role'])}")
    lines.append(f"  state: {state}")
    lines.append(
        "  classes: " + (" ".join(sanitize_terminal(c) for c in payload["classes"]) or "(none)")
    )
    lines.append(f"  matches: {payload['count']} ({payload['visible_count']} visible)")
    emit_lines(lines)


@browser.command("select", epilog=help_text.BROWSER_SELECT_EPILOG)
@click.argument("task")
@click.argument("label")
@click.argument("option")
@_field_options
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@_settle_option
@click.pass_context
def browser_select(
    ctx: click.Context,
    task: str,
    label: str,
    option: str,
    as_json_flag: bool,
    exact: bool,
    frame: int | None,
    host: str | None,
    nth: int | None,
    role: str | None,
    settle: bool,
) -> None:
    """Choose an option in the dropdown (native select or combobox) with that label."""
    _field_action(
        ctx,
        as_json_flag,
        task,
        lambda: select_task(
            load_browser_setup(),
            task,
            label,
            option,
            settle=settle,
            exact=exact,
            frame=frame,
            host=host,
            nth=nth,
            role=role,
        ),
        "selected",
    )


@browser.command("upload", epilog=help_text.BROWSER_UPLOAD_EPILOG)
@click.argument("task")
@click.argument("label")
@click.argument("path", type=click.Path(path_type=Path), required=False)
@_field_options
@click.option(
    "--receipt-ref",
    "receipt_ref",
    default=None,
    help="Upload the filed receipt with this reference (from `receipts rehome --private`) "
    "instead of a path; needs --instance.",
)
@click.option("--instance", default=None, help="With --receipt-ref: the instance it was filed in.")
@click.option(
    "--private",
    is_flag=True,
    help="Keep the file's name, and the names the page holds, out of the result.",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@_settle_option
@click.pass_context
def browser_upload(
    ctx: click.Context,
    task: str,
    label: str,
    path: Path | None,
    receipt_ref: str | None,
    instance: str | None,
    private: bool,
    as_json_flag: bool,
    exact: bool,
    frame: int | None,
    host: str | None,
    nth: int | None,
    role: str | None,
    settle: bool,
) -> None:
    """Attach an existing file to the file field with that label."""
    _field_action(
        ctx,
        as_json_flag,
        task,
        lambda: upload_task(
            load_browser_setup(),
            task,
            label,
            path,
            settle=settle,
            exact=exact,
            frame=frame,
            host=host,
            nth=nth,
            role=role,
            receipt_ref=receipt_ref,
            instance=instance,
            private=private,
        ),
        "uploaded",
    )


@browser.command("verify", epilog=help_text.BROWSER_VERIFY_EPILOG)
@click.argument("task")
@click.argument("label")
@click.argument("expected", required=False)
@_field_options
@click.option("--stdin", "from_stdin", is_flag=True, help="Read the expected value from stdin.")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def browser_verify(
    ctx: click.Context,
    task: str,
    label: str,
    expected: str | None,
    from_stdin: bool,
    as_json_flag: bool,
    exact: bool,
    frame: int | None,
    host: str | None,
    nth: int | None,
    role: str | None,
) -> None:
    """Check whether a field holds the expected value, without ever printing the value."""
    as_json = _as_json(ctx, as_json_flag)
    wanted = _private_value(expected, from_stdin, "Expected value", as_json=as_json)
    _require_value(wanted, "a value to compare with", as_json=as_json)
    try:
        payload = verify_task(
            load_browser_setup(),
            task,
            label,
            wanted,
            exact=exact,
            frame=frame,
            host=host,
            nth=nth,
            role=role,
        )
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=task)
    if as_json:
        emit_json(payload)
    else:
        emit_lines([f"{task}: {label!r} is {payload['status']}"])
    if not payload["ok"]:
        raise SystemExit(EXIT_OTHER)


@browser.group("profile", epilog=help_text.BROWSER_PROFILE_EPILOG)
def browser_profile() -> None:
    """Create, list and delete the per-task browser profiles."""


@browser_profile.command("create", epilog=help_text.BROWSER_PROFILE_CREATE_EPILOG)
@click.argument("task")
@click.option(
    "--shared",
    is_flag=True,
    help="TASK names a shared identity profile (`[browser.profiles.NAME]`), not a task.",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def browser_profile_create(ctx: click.Context, task: str, shared: bool, as_json_flag: bool) -> None:
    """Create the browser profile for TASK: private, or the shared one its config names."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        payload = create_task_profile(config_dir(), task, shared=shared)
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=task)
    if as_json:
        emit_json(payload)
        return
    verb = "created" if payload["created"] else "already exists"
    kind = f" (shared profile {payload['shared_profile']})" if payload["shared_profile"] else ""
    emit_lines([f"{task}: profile {verb} at {payload['path']}{kind}"])


@browser_profile.command("share", epilog=help_text.BROWSER_PROFILE_SHARE_EPILOG)
@click.argument("tasks", nargs=-1, required=True)
@click.option("--as", "name", required=True, help="The name of the shared profile to create.")
@click.option(
    "--account",
    required=True,
    help="The sign-in address (an email address) every task uses; written to config.toml.",
)
@click.option(
    "--keep", default=None, help="The task whose signed-in folder is kept (default: first)."
)
@click.option(
    "--delete-unused",
    is_flag=True,
    help="Also delete the other tasks' now-unused folders (their cookies); needs --yes.",
)
@click.option("--yes", is_flag=True, help="Do it: without it, only the plan is shown.")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def browser_profile_share(
    ctx: click.Context,
    tasks: tuple[str, ...],
    name: str,
    account: str,
    keep: str | None,
    delete_unused: bool,
    yes: bool,
    as_json_flag: bool,
) -> None:
    """Put TASKS (one account) on one shared, signed-in browser profile."""
    as_json = _as_json(ctx, as_json_flag)
    if delete_unused and not yes:
        _emit_error(
            error="usage_error",
            message="Expected --yes with --delete-unused (it deletes the saved sign-ins), got none",
            as_json=as_json,
        )
        raise SystemExit(EXIT_USAGE)
    try:
        payload = share_profiles(
            config_dir(),
            list(tasks),
            name,
            account=account,
            keep=keep,
            delete_unused=delete_unused,
            write=yes,
        )
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=name)
    if as_json:
        emit_json(payload)
        return
    verb = "shared" if payload["written"] else "would share"
    lines = [
        f"{', '.join(payload['tasks'])}: {verb} the profile {name!r} (account {account}), "
        f"keeping the signed-in folder of {payload['kept']}"
    ]
    if not payload["written"]:
        lines.append("nothing was changed; run it again with --yes to do it")
    elif payload["delete_failed"]:
        lines.append(
            "could not delete: " + ", ".join(payload["delete_failed"]) + " (remove them by hand)"
        )
    elif payload["unused"] and not payload["deleted_unused"]:
        lines.append(
            "the other tasks' old folders are unused; delete each with "
            "`blumkin browser profile delete TASK --yes`"
        )
    emit_lines(lines)


@browser_profile.command("delete", epilog=help_text.BROWSER_PROFILE_DELETE_EPILOG)
@click.argument("task")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.option("--yes", is_flag=True, help="Confirm deleting the profile and its saved sign-in.")
@click.pass_context
def browser_profile_delete(ctx: click.Context, task: str, as_json_flag: bool, yes: bool) -> None:
    """Delete TASK's browser profile, including its saved sign-in and cookies."""
    as_json = _as_json(ctx, as_json_flag)
    if not yes:
        _emit_error(
            error="usage_error",
            message=(
                f"Expected --yes to delete the browser profile for task {task!r} (it removes "
                "the saved sign-in and cookies for that task), got none"
            ),
            as_json=as_json,
        )
        raise SystemExit(EXIT_USAGE)
    try:
        payload = delete_task_profile(config_dir(), task)
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=task)
    if as_json:
        emit_json(payload)
        return
    emit_lines([f"{task}: profile deleted"])


@browser_profile.command("list", epilog=help_text.BROWSER_PROFILE_LIST_EPILOG)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def browser_profile_list(ctx: click.Context, as_json_flag: bool) -> None:
    """List the task browser profiles and whether each one's browser is running."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        payload = list_task_profiles(config_dir())
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task="")
    if as_json:
        emit_json(payload)
        return
    emit_lines(_browser_profile_lines(payload))


@browser.command("endpoint", epilog=help_text.BROWSER_ENDPOINT_EPILOG)
@click.argument("task")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def browser_endpoint(ctx: click.Context, task: str, as_json_flag: bool) -> None:
    """Print the DevTools endpoint of the task's running browser (it changes every launch)."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        payload = task_endpoint(config_dir(), task)
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=task)
    if as_json:
        emit_json(payload)
        return
    emit_lines([payload["endpoint"]])


@browser.command("status", epilog=help_text.BROWSER_STATUS_EPILOG)
@click.argument("task", required=False)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.option(
    "--verbose",
    is_flag=True,
    help="Also attach and show where the browser is now (host, path, title); needs a TASK.",
)
@click.pass_context
def browser_status(ctx: click.Context, task: str | None, as_json_flag: bool, verbose: bool) -> None:
    """Show the task browser profiles, running state and DevTools endpoint."""
    as_json = _as_json(ctx, as_json_flag)
    if verbose and task is None:
        _emit_error(
            error="usage_error",
            message="Expected a TASK with --verbose (it attaches to that task's browser), got none",
            as_json=as_json,
        )
        raise SystemExit(EXIT_USAGE)
    try:
        payload = task_status(config_dir(), task)
    except Exception as exc:  # noqa: BLE001 - _browser_fail owns the mapping
        _browser_fail(exc, as_json=as_json, task=task or "")
    if verbose and task is not None and not payload["profiles"][0]["running"]:
        payload["page"] = None
        payload["page_error"] = "the browser is not running (start it with `browser launch`)"
    elif verbose and task is not None:
        # An attach that fails is itself the finding (the DevTools attach can break), so it is
        # reported next to the status (exit 0) and does not hide it.
        try:
            payload["page"] = where_task(load_browser_setup(), task)
        except Exception as exc:  # noqa: BLE001 - reported, not raised
            payload["page"] = None
            payload["page_error"] = redact_addresses(_clean_line(str(exc)))
        pid = payload["profiles"][0].get("pid")
        page_info = payload.get("page")
        # The window title is the page title read through the OS, from the front window, which
        # need not be the page that was checked: it is shown only when it carries the title of
        # the page that was (an allowed or sign-in host, title not withheld), else withheld.
        page_title = (page_info or {}).get("title") or ""
        if pid and page_info and page_title:
            title_text = window_title(pid)
            if title_text and page_title.casefold() in title_text.casefold():
                payload["window_title"] = redact_addresses(title_text)
                payload["window_title_note"] = WINDOW_TITLE_NOTE
    if as_json:
        emit_json(payload)
        return
    lines = _browser_profile_lines(payload)
    page = payload.get("page")
    if page is not None:
        where = f"{page['scheme']}://{page['host']}{page['path']}" if page["host"] else "(no page)"
        marks = [
            "allowed host" if page["on_allowed_host"] else "not an allowed host",
            "sign-in host" if page["on_sign_in_host"] else "not a sign-in host",
        ]
        lines.append(f"  page: {sanitize_terminal(where)} ({', '.join(marks)})")
        if page["title"]:
            lines.append(f"  title: {sanitize_terminal(page['title'])}")
        if (
            page["host"]
            and not page["path"]
            and not (page["on_allowed_host"] or page["on_sign_in_host"])
        ):
            lines.append("  (path and title are not shown for a host the task may not use)")
    elif payload.get("page_error"):
        lines.append(f"  page: not shown: {payload['page_error']}")
    window = payload.get("window_title")
    if window:
        lines.append(f"  window: {sanitize_terminal(str(window))}")
    emit_lines(lines)


@main.group(epilog=help_text.LOOP_EPILOG)
def loop() -> None:
    """Unattended loop and cron runner: triggers name a task and an instance.

    One process owns the work queue (issue #501). Runs for the same task instance
    are serialized; a kill switch stops every run. Mail and schedule feeders live
    under #499 / #503.
    """


@loop.command("agent", epilog=help_text.LOOP_AGENT_EPILOG)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def loop_agent(ctx: click.Context, as_json_flag: bool) -> None:
    """Run your agent in a pty to work through waiting loop items, logging the session."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        payload = loop_commands.run_agent(load_loop_setup())
    except Exception as exc:  # noqa: BLE001 - _loop_fail owns the mapping
        _loop_fail(exc, as_json=as_json)
    if as_json:
        emit_json(payload)
    else:
        lines = [payload["message"]]
        if payload["log"]:
            lines.append(f"log: {payload['log']}")
        if not payload["ok"]:
            lines.extend(f"  still waiting: {item}" for item in payload["remaining"])
        emit_lines(lines)
    if not payload["ok"]:
        raise SystemExit(EXIT_OTHER)


@loop.command("finish", epilog=help_text.LOOP_FINISH_EPILOG)
@click.argument("item", shell_complete=completion_values.waiting_item_ids)
@click.option("--doc", "docs", multiple=True, help="Google Docs/Drive link to reply with.")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.option("--needs-user", "needs_user", default=None, help="Hand the item back, with why.")
@click.pass_context
def loop_finish(
    ctx: click.Context,
    item: str,
    docs: tuple[str, ...],
    as_json_flag: bool,
    needs_user: str | None,
) -> None:
    """Close a waiting item: reply with its link(s), or hand it back."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        payload = loop_commands.finish(load_loop_setup(), item, docs=docs, needs_user=needs_user)
    except Exception as exc:  # noqa: BLE001 - _loop_fail owns the mapping
        _loop_fail(exc, as_json=as_json)
    if as_json:
        emit_json({"ok": True, **payload})
        return
    closed = payload["item"]
    if closed["state"] == "done":
        emit_lines([f"{closed['id']}: replied with {len(closed['docs'])} link(s), done"])
        return
    emit_lines([f"{closed['id']}: handed back (needs_user)"])


@loop.command("init", epilog=help_text.LOOP_INIT_EPILOG)
@click.option(
    "--profile",
    "profiles",
    multiple=True,
    help="Mailbox profile to authenticate (repeatable; default: every profile).",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def loop_init(ctx: click.Context, profiles: tuple[str, ...], as_json_flag: bool) -> None:
    """Authenticate mailbox profiles for the loop mail feeder (interactive once)."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        payload = init_profiles(config_dir(), profiles=list(profiles) or None)
    except Exception as exc:  # noqa: BLE001 - _loop_fail owns the mapping
        _loop_fail(exc, as_json=as_json)
    if as_json:
        emit_json(payload)
        return
    lines = []
    for row in payload["profiles"]:
        if row["ok"]:
            lines.append(f"{row['profile']}: ready ({row['provider']})")
        else:
            lines.append(f"{row['profile']}: failed ({row.get('error', 'error')})")
    emit_lines(lines)
    if not payload["ok"]:
        raise SystemExit(EXIT_AUTH)


@loop.command("install-service", epilog=help_text.LOOP_INSTALL_SERVICE_EPILOG)
@click.option(
    "--blumkin-path",
    default=None,
    type=click.Path(path_type=Path, exists=True, dir_okay=False),
    help="Absolute path to the blumkin executable (default: from PATH).",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def loop_install_service(ctx: click.Context, blumkin_path: Path | None, as_json_flag: bool) -> None:
    """Install a systemd user unit that runs `blumkin loop run`."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        path = install_user_unit(blumkin_path=str(blumkin_path) if blumkin_path else None)
    except (LoopServiceError, OSError) as exc:
        _loop_fail(exc, as_json=as_json)
    payload = {"ok": True, "unit": str(path), "unit_name": path.name}
    if as_json:
        emit_json(payload)
        return
    emit_lines(
        [
            f"wrote {path}",
            "enable with: systemctl --user daemon-reload && "
            "systemctl --user enable --now blumkin-loop",
        ]
    )


@loop.command("list", epilog=help_text.LOOP_LIST_EPILOG)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def loop_list(ctx: click.Context, as_json_flag: bool) -> None:
    """List configured loop and cron triggers."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        setup = load_loop_setup()
        rows = loop_commands.list_triggers(setup)
    except Exception as exc:  # noqa: BLE001 - _loop_fail owns the mapping
        _loop_fail(exc, as_json=as_json)
    if as_json:
        emit_json({"ok": True, "triggers": rows})
        return
    if not rows:
        emit_lines(["no triggers configured under [loop.triggers.*] or [cron.*]"])
        return
    lines = []
    for row in rows:
        paused = "paused" if row["paused"] else "active"
        lines.append(f"{row['name']}: {row['kind']} -> {row['task']}/{row['instance']} ({paused})")
    emit_lines(lines)


@loop.command("pause", epilog=help_text.LOOP_PAUSE_EPILOG)
@click.argument("trigger", shell_complete=completion_values.loop_trigger_names)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def loop_pause(ctx: click.Context, trigger: str, as_json_flag: bool) -> None:
    """Pause a trigger so it does not run until resumed."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        payload = loop_commands.pause(load_loop_setup(), trigger)
    except Exception as exc:  # noqa: BLE001 - _loop_fail owns the mapping
        _loop_fail(exc, as_json=as_json)
    if as_json:
        emit_json({"ok": True, **payload})
        return
    emit_lines([f"{trigger}: paused" + ("" if payload["changed"] else " (already)")])


@loop.command("pending", epilog=help_text.LOOP_PENDING_EPILOG)
@click.option(
    "--handed-back", "handed_back", is_flag=True, help="Also list items handed back, with why."
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def loop_pending(ctx: click.Context, as_json_flag: bool, handed_back: bool) -> None:
    """List items waiting for an agent."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        payload = loop_commands.pending(load_loop_setup(), handed_back=handed_back)
    except Exception as exc:  # noqa: BLE001 - _loop_fail owns the mapping
        _loop_fail(exc, as_json=as_json)
    if as_json:
        emit_json({"ok": True, **payload})
        return
    if not payload["items"]:
        emit_lines(["nothing waiting"])
        return
    lines = [payload["instructions"], ""]
    for entry in payload["items"]:
        lines.append(f"{entry['id']}: template {entry['template']} ({entry['state']})")
        if entry["note"]:
            lines.append(f"  handed back: {sanitize_terminal(entry['note'])}")
        lines.extend(f"  page: {path}" for path in entry["files"])
    emit_lines(lines)


@loop.command("resume", epilog=help_text.LOOP_RESUME_EPILOG)
@click.argument("trigger", shell_complete=completion_values.loop_trigger_names)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def loop_resume(ctx: click.Context, trigger: str, as_json_flag: bool) -> None:
    """Resume a paused trigger (does not catch up missed runs by itself)."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        payload = loop_commands.resume(load_loop_setup(), trigger)
    except Exception as exc:  # noqa: BLE001 - _loop_fail owns the mapping
        _loop_fail(exc, as_json=as_json)
    if as_json:
        emit_json({"ok": True, **payload})
        return
    emit_lines([f"{trigger}: resumed" + ("" if payload["changed"] else " (already)")])


@loop.command("run", epilog=help_text.LOOP_RUN_EPILOG)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def loop_run(ctx: click.Context, as_json_flag: bool) -> None:
    """Run the foreground loop process (for the systemd user service)."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        payload = loop_commands.run_foreground(load_loop_setup())
    except Exception as exc:  # noqa: BLE001 - _loop_fail owns the mapping
        _loop_fail(exc, as_json=as_json)
    if as_json:
        emit_json(payload)
        return
    emit_lines(["loop stopped"])


@loop.command("run-once", epilog=help_text.LOOP_RUN_ONCE_EPILOG)
@click.argument("trigger", shell_complete=completion_values.loop_trigger_names)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def loop_run_once(ctx: click.Context, trigger: str, as_json_flag: bool) -> None:
    """Run one trigger now and journal the outcome."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        payload = loop_commands.run_once(load_loop_setup(), trigger)
    except Exception as exc:  # noqa: BLE001 - _loop_fail owns the mapping
        _loop_fail(exc, as_json=as_json)
    if as_json:
        emit_json({"ok": True, **payload})
        return
    if payload["skipped"]:
        emit_lines([f"{trigger}: skipped ({payload['skip_reason']})"])
        return
    run = payload["run"]
    emit_lines([f"{trigger}: {run['outcome']} ({run['reason']})"])


@loop.command("status", epilog=help_text.LOOP_STATUS_EPILOG)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def loop_status(ctx: click.Context, as_json_flag: bool) -> None:
    """Show kill switch, paused triggers and recent runs."""
    as_json = _as_json(ctx, as_json_flag)
    try:
        payload = loop_commands.status(load_loop_setup())
    except Exception as exc:  # noqa: BLE001 - _loop_fail owns the mapping
        _loop_fail(exc, as_json=as_json)
    if as_json:
        emit_json({"ok": True, **payload})
        return
    lines = [
        f"kill_switch: {'engaged' if payload['kill_switch'] else 'clear'} "
        f"({payload['kill_switch_path']})",
    ]
    if payload["paused"]:
        lines.append("paused: " + ", ".join(payload["paused"]))
    else:
        lines.append("paused: (none)")
    for sync_row in payload["mail_sync"]:
        lines.append(
            f"mail sync {sync_row['profile']}: {sync_row['mode']} "
            f"(last poll {sync_row['last_poll']})"
        )
    if not payload["triggers"]:
        lines.append("triggers: (none)")
    else:
        for row in payload["triggers"]:
            last = row["last_run"]
            last_text = f"{last['outcome']} at {last['at']}" if last else "never run"
            state = "paused" if row["paused"] else "active"
            lines.append(f"{row['name']}: {state}, last={last_text}")
    emit_lines(lines)


@main.group(epilog=help_text.RECEIPTS_EPILOG)
def receipts() -> None:
    """Find, read and rehome receipts for expense tasks (images and PDFs).

    `find` lists receipt files in a directory; `read` OCRs one and reports vendor,
    date, total and currency with a confidence for each (issue #469); `rehome` moves
    a confirmed receipt into the managed instance folder under a canonical name
    (issue #491).
    """


@receipts.command("find", epilog=help_text.RECEIPTS_FIND_EPILOG)
@click.option(
    "--dir",
    "directory",
    required=True,
    type=click.Path(path_type=Path),
    help="Directory holding receipt images and PDFs (not searched recursively).",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.option(
    "--limit",
    default=DEFAULT_FIND_LIMIT,
    show_default=True,
    type=click.IntRange(1, 500),
    help="Most receipts to return (1 to 500).",
)
@click.option(
    "--since",
    default=None,
    help="Only files modified on or after YYYY-MM-DD (UTC, like the times printed).",
)
@click.option(
    "--new-since",
    default=None,
    help=(
        "Only files that arrived (were saved here) within a duration such as 30m or 2h, or "
        "since a UTC time like 2026-10-30T14:00:00Z."
    ),
)
@click.pass_context
def receipts_find(
    ctx: click.Context,
    directory: Path,
    as_json_flag: bool,
    limit: int,
    since: str | None,
    new_since: str | None,
) -> None:
    """List receipt files in a directory, newest first."""
    as_json = _as_json(ctx, as_json_flag)
    since_epoch: float | None = None
    if since is not None:
        try:
            since_epoch = datetime.strptime(since, "%Y-%m-%d").replace(tzinfo=UTC).timestamp()
        except ValueError:
            _emit_error(
                error="usage_error",
                message=f"Expected --since as YYYY-MM-DD, got {since!r}",
                as_json=as_json,
            )
            raise SystemExit(EXIT_USAGE) from None
    new_since_epoch: float | None = None
    if new_since is not None:
        try:
            new_since_epoch = _parse_new_since(new_since)
        except ValueError as exc:
            _emit_error(error="usage_error", message=str(exc), as_json=as_json)
            raise SystemExit(EXIT_USAGE) from None
    try:
        found = find_local_receipts(
            directory, limit=limit, new_since_epoch=new_since_epoch, since_epoch=since_epoch
        )
    except ReceiptsDirError as exc:
        _emit_error(error="not_found", message=str(exc), as_json=as_json)
        raise SystemExit(EXIT_NOT_FOUND) from exc
    payload = {
        "directory": str(directory),
        "ok": True,
        "receipts": [
            {
                "added": datetime.fromtimestamp(item.added_epoch, UTC).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                ),
                "modified": datetime.fromtimestamp(item.modified_epoch, UTC).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                ),
                "name": item.name,
                "path": str(item.path),
                "size": item.size,
            }
            for item in found
        ],
    }
    if as_json:
        emit_json(payload)
        return
    if not found:
        emit_lines([f"no receipts found in {directory}"])
        return
    emit_lines([_receipt_file_line(entry) for entry in payload["receipts"]])


@receipts.command("check", epilog=help_text.RECEIPTS_CHECK_EPILOG)
@click.argument("path", type=click.Path(path_type=Path))
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def receipts_check(ctx: click.Context, path: Path, as_json_flag: bool) -> None:
    """Check a PDF rendered from mail: images present, no blank pages, text matches."""
    as_json = _as_json(ctx, as_json_flag)
    pdf = path.expanduser()
    if not pdf.is_file() or pdf.suffix.lower() != ".pdf":
        _emit_error(
            error="not_found",
            message=f"Expected an existing PDF file, got {str(path)!r}",
            as_json=as_json,
        )
        raise SystemExit(EXIT_NOT_FOUND)
    result = check_exported_pdf(pdf)
    if as_json:
        emit_json({**result, "path": str(pdf)})
    else:
        emit_lines(_check_lines(str(pdf), result))
    raise SystemExit(EXIT_SUCCESS if result["ok"] else EXIT_OTHER)


@receipts.command("read", epilog=help_text.RECEIPTS_READ_EPILOG)
@click.argument("path", type=click.Path(path_type=Path))
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def receipts_read(ctx: click.Context, path: Path, as_json_flag: bool) -> None:
    """Read one receipt and report vendor, date, total and currency with confidence."""
    as_json = _as_json(ctx, as_json_flag)
    file_path = path.expanduser()
    if not file_path.is_file():
        _emit_error(
            error="not_found",
            message=f"Expected an existing receipt file, got {str(path)!r}",
            as_json=as_json,
        )
        raise SystemExit(EXIT_NOT_FOUND)
    if file_path.is_symlink() or file_path.name.startswith("."):
        _emit_error(
            error="usage_error",
            message=(
                "Expected a regular receipt file (not a symlink or a hidden file), "
                f"got {str(path)!r}"
            ),
            as_json=as_json,
        )
        raise SystemExit(EXIT_USAGE)
    reading = asyncio.run(read_receipt(file_path, config=None))
    if reading.status == "unsupported":
        _emit_error(error="usage_error", message=reading.message, as_json=as_json)
        raise SystemExit(EXIT_USAGE)
    payload = reading.to_payload()
    if as_json:
        emit_json(payload)
        return
    ocr = "yes" if reading.ocr_used else "no"
    lines = [f"Receipt {sanitize_terminal(reading.path)} (OCR used: {ocr})"]
    for name in ("vendor", "date", "total", "currency"):
        lines.append(_receipt_field_line(name, payload["fields"][name]))
    if reading.message:
        lines.append(_clean_line(reading.message))
    lines.extend(format_injection_warning_banner(reading.injection_warning))
    emit_lines(lines)


@receipts.command("to-pdf", epilog=help_text.RECEIPTS_TO_PDF_EPILOG)
@click.argument("path", type=click.Path(path_type=Path))
@click.option(
    "--out",
    required=True,
    type=click.Path(),
    help="PDF file to write, or a folder (trailing slash) to get <photo name>.pdf in.",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def receipts_to_pdf(ctx: click.Context, path: Path, out: str, as_json_flag: bool) -> None:
    """Convert a receipt photo (JPEG, PNG, ...) to a one-page PDF; never overwrites."""
    as_json = _as_json(ctx, as_json_flag)
    photo = path.expanduser()
    if not photo.is_file() or photo.is_symlink():
        _emit_error(
            error="not_found",
            message=f"Expected an existing photo file, got {str(path)!r}",
            as_json=as_json,
        )
        raise SystemExit(EXIT_NOT_FOUND)
    dest = Path(out).expanduser()
    if out.endswith(("/", "\\")) or dest.is_dir():
        dest = dest / f"{photo.stem or 'receipt'}.pdf"
    try:
        written = image_to_pdf(photo, dest)
    except ReceiptPdfError as exc:
        _emit_error(error="usage_error", message=str(exc), as_json=as_json)
        raise SystemExit(EXIT_USAGE) from exc
    payload = {"ok": True, "pdf": str(written), "source": str(photo.resolve())}
    if as_json:
        emit_json(payload)
        return
    emit_lines([f"wrote {sanitize_terminal(str(written))}"])


@receipts.command("summarize", epilog=help_text.RECEIPTS_SUMMARIZE_EPILOG)
@click.argument("paths", nargs=-1, type=click.Path(path_type=Path))
@click.option(
    "--dir",
    "directory",
    default=None,
    type=click.Path(path_type=Path),
    help="Also take every receipt file in this directory (not searched recursively).",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def receipts_summarize(
    ctx: click.Context, paths: tuple[Path, ...], directory: Path | None, as_json_flag: bool
) -> None:
    """Group receipts into trips, mark the copies to drop and total what would be filed."""
    as_json = _as_json(ctx, as_json_flag)
    files = [path.expanduser() for path in paths]
    if directory is not None:
        try:
            found = find_local_receipts(directory, limit=_SUMMARIZE_MAX_FILES + 1)
        except ReceiptsDirError as exc:
            _emit_error(error="not_found", message=str(exc), as_json=as_json)
            raise SystemExit(EXIT_NOT_FOUND) from exc
        if len(found) > _SUMMARIZE_MAX_FILES:
            _emit_error(
                error="usage_error",
                message=(
                    f"Expected at most {_SUMMARIZE_MAX_FILES} receipts in {str(directory)!r}, "
                    "got more; pass the files you mean"
                ),
                as_json=as_json,
            )
            raise SystemExit(EXIT_USAGE)
        files.extend(item.path for item in found)
    unique = list(dict.fromkeys(files))
    if not unique:
        _emit_error(
            error="usage_error",
            message="Expected receipt files or --dir, got neither",
            as_json=as_json,
        )
        raise SystemExit(EXIT_USAGE)
    missing = [str(path) for path in unique if not path.is_file() or path.is_symlink()]
    if missing:
        _emit_error(
            error="not_found",
            message=f"Expected regular receipt files, got {', '.join(missing)}",
            as_json=as_json,
        )
        raise SystemExit(EXIT_NOT_FOUND)

    async def read_all() -> list[SummaryInput]:
        items = []
        for file_path in unique:
            reading = await read_receipt(file_path, config=None)
            meta = read_export_meta(file_path)
            fields = reading.fields
            items.append(
                SummaryInput(
                    currency=fields.currency.value,
                    currency_confidence=fields.currency.confidence.value,
                    date=fields.date.value,
                    date_confidence=fields.date.confidence.value,
                    injection_warning=reading.injection_warning,
                    message_id=meta["message_id"],
                    path=file_path,
                    received=meta["received"],
                    sha256=file_sha256(file_path),
                    subject=meta["subject"],
                    total=fields.total.value,
                    total_confidence=fields.total.confidence.value,
                    vendor=fields.vendor.value,
                )
            )
        return items

    summary = summarize_receipts(asyncio.run(read_all()))
    if as_json:
        emit_json(summary)
    else:
        emit_lines(_summary_lines(summary))
    raise SystemExit(EXIT_SUCCESS if summary["ok"] else EXIT_OTHER)


@receipts.command("rehome", epilog=help_text.RECEIPTS_REHOME_EPILOG)
@click.argument("path", type=click.Path(path_type=Path))
@click.option("--task", required=True, help="Browser task that owns the expense instance.")
@click.option("--instance", required=True, help="Instance key (trip id, report id).")
@click.option("--date", "receipt_date", required=True, help="Confirmed receipt date YYYY-MM-DD.")
@click.option("--vendor", required=True, help="Confirmed vendor name.")
@click.option(
    "--total",
    default=None,
    help="Confirmed total amount (e.g. 12.50). Lands in shell history and `ps`: omit it to be "
    "asked at a hidden prompt, or use --total-stdin.",
)
@click.option("--total-stdin", is_flag=True, help="Read the confirmed total from standard input.")
@click.option(
    "--private",
    is_flag=True,
    help="Print only an opaque reference: no path, file name or amount.",
)
@click.option("--currency", required=True, help="Confirmed ISO currency code (e.g. USD).")
@click.option(
    "--message-id",
    default=None,
    help="Mail message id when the file came from an attachment (copy, do not move).",
)
@click.option(
    "--replace",
    default=None,
    help="File name or 8+ hex digits of a filed receipt to set aside (kept, not deleted).",
)
@click.option("--yes", is_flag=True, help="Confirm the summarized table and total with the user.")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def receipts_rehome(
    ctx: click.Context,
    path: Path,
    task: str,
    instance: str,
    receipt_date: str,
    vendor: str,
    total: str | None,
    total_stdin: bool,
    private: bool,
    currency: str,
    message_id: str | None,
    replace: str | None,
    yes: bool,
    as_json_flag: bool,
) -> None:
    """Move or copy a confirmed receipt into the managed instance folder."""
    as_json = _as_json(ctx, as_json_flag)
    if not yes:
        _emit_error(
            error="usage_error",
            message="Expected --yes after the user confirmed the receipts summary, got none",
            as_json=as_json,
            hint=(
                "Run `blumkin receipts summarize ... --json`, show the user the table and the "
                "grand total, and pass --yes only once they confirm."
            ),
        )
        raise SystemExit(EXIT_USAGE)
    total = _private_value(
        total,
        total_stdin,
        "Total",
        as_json=as_json,
        stdin_flag="--total-stdin",
        value_noun="--total",
    )
    _require_value(total, "a total", as_json=as_json)
    config = _load_config()
    policy = config.browser.tasks.get(task)
    if policy is None:
        _emit_error(
            error="not_found",
            message=f"Expected a browser task named {task!r} in config.toml, got none",
            as_json=as_json,
        )
        raise SystemExit(EXIT_NOT_FOUND)
    fields = ReceiptFields(
        currency=ReceiptField(confidence=Confidence.HIGH, value=currency.strip().upper()),
        date=ReceiptField(confidence=Confidence.HIGH, value=receipt_date.strip()),
        total=ReceiptField(confidence=Confidence.HIGH, value=total.strip()),
        vendor=ReceiptField(confidence=Confidence.HIGH, value=vendor.strip()),
    )
    try:
        result = rehome_receipt(
            config.config_dir,
            task,
            instance,
            path,
            fields=fields,
            upload_dirs=policy.upload_dirs,
            message_id=message_id,
            replace=replace,
        )
    except AlreadyFiledError as exc:
        _emit_error(error="usage_error", message=_rehome_message(exc, private), as_json=as_json)
        raise SystemExit(EXIT_USAGE) from exc
    except UnconfirmedError as exc:
        _emit_error(error="usage_error", message=_rehome_message(exc, private), as_json=as_json)
        raise SystemExit(EXIT_USAGE) from exc
    except (BrowserProfileError, RehomeError, LedgerError, LedgerNotFoundError) as exc:
        missing = isinstance(exc, LedgerNotFoundError)
        _emit_error(
            error="not_found" if missing else "usage_error",
            hint=(
                f"There is no ledger instance {instance!r} for task {task!r} yet. Start it with "
                f"`blumkin browser ledger begin {task} {instance}`, then run rehome again "
                "(`blumkin browser ledger list "
                f"{task}` shows the existing instances)."
                if missing
                else None
            ),
            message=_rehome_message(exc, private),
            as_json=as_json,
        )
        raise SystemExit(EXIT_NOT_FOUND if missing else EXIT_USAGE) from exc
    except OSError as exc:
        _emit_error(error="usage_error", message=_rehome_message(exc, private), as_json=as_json)
        raise SystemExit(EXIT_USAGE) from exc
    if private:
        redacted = {
            "copied": result.copied,
            "ok": True,
            "ref": result.sha256[:12],
            "replaced": result.replaced is not None,
        }
        if as_json:
            emit_json(redacted)
        else:
            action = "copied" if result.copied else "moved"
            emit_lines([f"{action} receipt {result.sha256[:12]}"])
        return
    payload = result.as_dict() | {"ok": True}
    if as_json:
        emit_json(payload)
        return
    action = "copied" if result.copied else "moved"
    src = sanitize_terminal(str(result.source))
    lines = [f"{action} {src} -> {sanitize_terminal(result.name)}"]
    if result.replaced:
        lines.append(f"set aside {sanitize_terminal(result.replaced)} (kept under superseded/)")
    emit_lines(lines)


@main.group(epilog=help_text.PROFILES_EPILOG)
def profiles() -> None:
    """List and inspect the account profiles in config.toml.

    Each profile is one account (Microsoft or Google). Select one on any command
    with `--profile <name-or-tag>` or the BLUMKIN_PROFILE env var.
    """


@profiles.command("set-email", epilog=help_text.PROFILES_SET_EMAIL_EPILOG)
@click.option(
    "--email",
    "email",
    default=None,
    help="Address to record. Omit to resolve it from the signed-in account.",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def profiles_set_email(ctx: click.Context, email: str | None, as_json_flag: bool) -> None:
    """Record (or correct) the account email on the active profile.

    Unlike the automatic fill on `auth login` / `auth refresh`, this overwrites an
    existing value - it is the explicit way to fix the drift `blumkin doctor`
    reports, and to backfill a profile that was authenticated before the field
    existed. Use `--profile` to pick a profile other than the default.
    """
    as_json = _as_json(ctx, as_json_flag)
    cfg = _load_config()
    address = (email or "").strip()
    if not address:
        address = _workspace(cfg).account_email()
    if not address:
        _emit_error(
            error="not_found",
            message="could not resolve the signed-in account email",
            as_json=as_json,
            hint="Pass --email explicitly, or run `blumkin auth login` for this profile first.",
        )
        raise SystemExit(EXIT_NOT_FOUND)
    try:
        written = set_profile_email(
            cfg.config_path,
            profile=cfg.profile,
            email=address,
            overwrite=True,
        )
    except ValueError as exc:
        _emit_error(error="usage_error", message=str(exc), as_json=as_json)
        raise SystemExit(EXIT_USAGE) from exc
    if not written:
        _emit_error(
            error="usage_error",
            message=f"could not write email into {cfg.config_path}",
            as_json=as_json,
            hint=f'Add `email = "{address}"` under [profiles.{cfg.profile}] by hand.',
        )
        raise SystemExit(EXIT_USAGE)
    if as_json:
        emit_json({"ok": True, "email": address, "profile": cfg.profile})
    else:
        emit_lines([f"Recorded {address} for profile {cfg.profile!r}."])
    raise SystemExit(EXIT_SUCCESS)


@profiles.command("set-address", epilog=help_text.PROFILES_SET_ADDRESS_EPILOG)
@click.option(
    "--address",
    "address",
    default=None,
    help="The address to store (it lands in shell history and `ps`; prefer --stdin or the prompt).",
)
@click.option("--stdin", "from_stdin", is_flag=True, help="Read the address from standard input.")
@click.option("--clear", "clear", is_flag=True, help="Remove the stored address.")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def profiles_set_address(
    ctx: click.Context,
    address: str | None,
    from_stdin: bool,
    clear: bool,
    as_json_flag: bool,
) -> None:
    """Store, or with --clear remove, the operator's physical address on the active profile.

    Optional and unset by default. With no option the address is asked for at a hidden prompt.
    It is never printed back, and never appears in `profiles list`, `doctor` or errors; only a
    browser task whose config sets `use_profile_address = true` can read it.
    """
    as_json = _as_json(ctx, as_json_flag)
    given = [address is not None, from_stdin, clear]
    if sum(given) > 1:
        _emit_error(
            error="usage_error",
            message="Expected at most one of --address, --stdin and --clear, got several",
            as_json=as_json,
        )
        raise SystemExit(EXIT_USAGE)
    cfg = _load_config()
    if clear:
        value = ""
    elif from_stdin:
        # Bounded, and a multi-line address (as copied from a letter) becomes one line.
        limit = MAX_ADDRESS_CHARS * 4
        raw = sys.stdin.read(limit + 1)
        if len(raw) > limit:
            _emit_error(
                error="usage_error",
                message=f"The address on stdin is far longer than {MAX_ADDRESS_CHARS} characters",
                as_json=as_json,
            )
            raise SystemExit(EXIT_USAGE)
        value = ", ".join(part.strip() for part in raw.splitlines() if part.strip())
    elif address is not None:
        value = address.strip()
    else:
        value = click.prompt(
            "Address", hide_input=True, default="", show_default=False, err=True
        ).strip()
    if not clear and not value:
        _emit_error(
            error="usage_error",
            message="Expected an address, got an empty one (use --clear to remove it)",
            as_json=as_json,
        )
        raise SystemExit(EXIT_USAGE)
    try:
        written = set_profile_address(cfg.config_path, profile=cfg.profile, address=value)
    except ValueError as exc:
        _emit_error(error="usage_error", message=str(exc), as_json=as_json)
        raise SystemExit(EXIT_USAGE) from exc
    if not written:
        _emit_error(
            error="usage_error",
            message=f"could not write the address into {cfg.config_path}",
            as_json=as_json,
            hint=f"Check that [profiles.{cfg.profile}] exists in config.toml.",
        )
        raise SystemExit(EXIT_USAGE)
    if as_json:
        emit_json({"address_set": bool(value), "ok": True, "profile": cfg.profile})
    else:
        verb = "Stored an address for" if value else "Cleared the address of"
        emit_lines([f"{verb} profile {cfg.profile!r}."])
    raise SystemExit(EXIT_SUCCESS)


@profiles.command("list", epilog=help_text.PROFILES_LIST_EPILOG)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def profiles_list(ctx: click.Context, as_json_flag: bool) -> None:
    """List configured profiles: name, provider, timezone, tags, and default.

    Prefer --json in agent sessions. `count: 0` means config.toml has no
    profiles. With more than one profile and no --profile / BLUMKIN_PROFILE /
    default_profile to pick one, mail/calendar/chat commands error out.
    """
    as_json = _as_json(ctx, as_json_flag)
    try:
        profiles_payload = list_profiles()
    except ProviderConfigError as exc:
        _emit_error(error="usage_error", message=str(exc), as_json=as_json)
        raise SystemExit(EXIT_USAGE) from exc
    default_profile = next(
        (item["name"] for item in profiles_payload if item.get("is_default")),
        None,
    )
    payload = {
        "count": len(profiles_payload),
        "default_profile": default_profile,
        "profiles": profiles_payload,
    }
    if as_json:
        emit_json(payload)
        return
    if not profiles_payload:
        emit_lines(["(no profiles)"])
        return
    for item in profiles_payload:
        tags = ", ".join(item["tags"]) if item["tags"] else "(none)"
        marker = " (default)" if item["is_default"] else ""
        error = item.get("error")
        lines = [
            f"{item['name']}{marker}: provider={item['provider'] or '(invalid)'} "
            f"email={item['email'] or '(unset)'} "
            f"tz={item['default_tz'] or '(unset)'} tags={tags}"
        ]
        if error:
            # Surface a per-profile config error inline instead of only in
            # --json output, so a typo'd provider/tags is visible without
            # aborting the rest of the listing (issue #293).
            lines.append(f"  error: {error}")
        emit_lines(lines)


@main.group(epilog=help_text.SKILLS_EPILOG)
def skills() -> None:
    """Discover what blumkin can do, as a machine-readable catalog.

    Each skill entry carries a `notifies_others` flag - treat `true` as
    off-limits for verification runs.
    """


def _skills_filtered(domain: str | None, as_json: bool, query: str | None = None) -> list[dict]:
    """Catalog entries in ``domain`` (and matching ``query``); an unknown domain exits not-found."""
    if domain is not None and domain not in {d["domain"] for d in skill_domains()}:
        _emit_error(
            error="not_found",
            message=f"Unknown skill domain: {domain}",
            as_json=as_json,
            hint="List them with `blumkin skills domains`.",
        )
        raise SystemExit(EXIT_NOT_FOUND)
    if query is not None:
        return search_skills(query, domain=domain)
    return [s for s in skills_catalog()["skills"] if domain is None or s["domain"] == domain]


@skills.command("domains", epilog=help_text.SKILLS_DOMAINS_EPILOG)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def skills_domains(ctx: click.Context, as_json_flag: bool) -> None:
    """List the skill domains and how many skills each holds."""
    domains = skill_domains()
    if _as_json(ctx, as_json_flag):
        emit_json({"domains": domains, "ok": True})
        return
    for item in domains:
        emit_lines([f"{item['domain']} ({item['count']}): {item['summary']}"])


@skills.command("list", epilog=help_text.SKILLS_EPILOG)
@click.option("--domain", default=None, help="Only skills in this domain (see `skills domains`).")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def skills_list(ctx: click.Context, domain: str | None, as_json_flag: bool) -> None:
    """List every skill id and one-line summary (prefer --json for agents)."""
    as_json = _as_json(ctx, as_json_flag)
    chosen = _skills_filtered(domain, as_json)
    if as_json:
        emit_json({**skills_catalog(), "skills": chosen})
        return
    for skill in chosen:
        emit_lines([f"{skill['id']}: {skill['summary']}"])


@skills.command("search", epilog=help_text.SKILLS_SEARCH_EPILOG)
@click.argument("query")
@click.option("--domain", default=None, help="Only skills in this domain.")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def skills_search(ctx: click.Context, query: str, domain: str | None, as_json_flag: bool) -> None:
    """Find skills whose id or summary contains QUERY (case-insensitive)."""
    as_json = _as_json(ctx, as_json_flag)
    found = _skills_filtered(domain, as_json, query)
    if as_json:
        emit_json({"ok": True, "skills": found})
        return
    for skill in found:
        emit_lines([f"{skill['id']}: {skill['summary']}"])


@skills.command("describe", epilog=help_text.SKILLS_DESCRIBE_EPILOG)
@click.argument("skill_id")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def skills_describe(ctx: click.Context, skill_id: str, as_json_flag: bool) -> None:
    """Describe one skill: CLI form, args, scopes, and mutate/notify flags.

    SKILL_ID is an id from `blumkin skills list` (e.g. calendar.create).
    """
    as_json = _as_json(ctx, as_json_flag)
    skill = describe_skill(skill_id)
    if skill is None:
        _emit_error(
            error="not_found",
            message=f"Unknown skill: {skill_id}",
            as_json=as_json,
        )
        raise SystemExit(EXIT_NOT_FOUND)
    payload: dict[str, Any] = {
        "args": list(skill.args),
        "cli": list(skill.cli),
        "domain": skill_domain(skill.id),
        "id": skill.id,
        "mutates": skill.mutates,
        "notifies_others": skill.notifies_others,
        "scopes": list(skill.scopes),
        "summary": skill.summary,
    }
    if as_json:
        emit_json(payload)
    else:
        emit_lines(
            [
                f"id: {skill.id}",
                f"cli: {' '.join(skill.cli)}",
                f"summary: {skill.summary}",
                f"mutates: {skill.mutates}",
                f"notifies_others: {skill.notifies_others}",
                f"scopes: {', '.join(skill.scopes) or '(none)'}",
            ]
        )


@main.command(epilog=help_text.COMPLETION_EPILOG)
@click.argument("shell", type=click.Choice(["bash", "zsh", "fish"]))
@click.option(
    "--install",
    is_flag=True,
    help="Write the script to the conventional per-user completion dir instead of printing it.",
)
@click.option(
    "--force",
    is_flag=True,
    help="With --install, overwrite an existing file whose contents differ.",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def completion(
    ctx: click.Context, shell: str, install: bool, force: bool, as_json_flag: bool
) -> None:
    """Print a tab-completion script for bash, zsh, or fish (or --install it).

    Source the output to enable `<TAB>` completion of blumkin commands, options,
    and Choice values. `--install` writes it to the per-user completion directory
    for the shell (idempotent; `--force` overwrites a differing file). See the
    epilog for one-liners per shell.
    """
    as_json = _as_json(ctx, as_json_flag)
    if force and not install:
        _emit_error(
            error="usage_error",
            message="--force only applies with --install",
            as_json=as_json,
        )
        raise SystemExit(EXIT_USAGE)
    comp_cls = get_completion_class(shell)
    if comp_cls is None:  # pragma: no cover - Choice already constrains shell
        _emit_error(
            error="usage_error",
            message=f"no completion support for shell: {shell}",
            as_json=as_json,
            hint="Supported shells: bash, zsh, fish.",
        )
        raise SystemExit(EXIT_USAGE)
    completer = comp_cls(main, {}, "blumkin", "_BLUMKIN_COMPLETE")
    script = completer.source()
    if shell == "bash":
        script = _guard_bash_nosort(script)
    if not script.endswith("\n"):
        script += "\n"

    if not install:
        if as_json:
            emit_json({"shell": shell, "script": script})
        else:
            click.echo(script, nl=False)
        raise SystemExit(EXIT_SUCCESS)

    path = _completion_install_path(shell)
    want = script.encode()

    def _refuse_clobber() -> NoReturn:
        _emit_error(
            error="usage_error",
            message=f"{path} already exists with different contents",
            as_json=as_json,
            hint="Re-run with --force to overwrite it.",
        )
        raise SystemExit(EXIT_USAGE)

    try:
        if path.exists() and not path.is_file():
            # A directory, FIFO, socket, or device at the target: is_file() is
            # False so the paths below would misread it as "nothing there".
            _emit_error(
                error="install_failed",
                message=f"{path} exists but is not a regular file",
                as_json=as_json,
                hint="Remove it (or point XDG_DATA_HOME/XDG_CONFIG_HOME elsewhere), then retry.",
            )
            raise SystemExit(EXIT_OTHER)
        # Compare bytes so a non-UTF-8 file at the target (hand-placed, another
        # tool) is "different", not a decode crash.
        current = path.read_bytes() if path.is_file() else None
        if current == want:
            action = "unchanged"
        elif current is not None and not force:
            _refuse_clobber()
        elif force:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(want)
            action = "written"
        else:
            # Nothing there a moment ago: create exclusively so a racing
            # --install cannot be clobbered without --force.
            path.parent.mkdir(parents=True, exist_ok=True)
            try:
                with path.open("xb") as handle:
                    handle.write(want)
                action = "written"
            except FileExistsError:
                if path.read_bytes() != want:
                    _refuse_clobber()
                action = "unchanged"
    except OSError as exc:
        # A directory at the target, an unwritable XDG dir, or a file owned by
        # another account: report it the way every other I/O site does, not as a
        # raw traceback (and keep the --json contract).
        _emit_error(
            error="install_failed",
            message=f"could not install the completion script to {path}: {exc}",
            as_json=as_json,
            hint="Ensure the path is a writable file (not a directory) that you own.",
        )
        raise SystemExit(EXIT_OTHER) from exc

    if as_json:
        emit_json({"shell": shell, "path": str(path), "action": action})
    else:
        lines = [f"{action}: {path}"]
        if shell == "zsh":
            lines.append(
                f"  ensure {path.parent} is on $fpath before `compinit` "
                "(e.g. in ~/.zshrc), then open a new shell"
            )
        else:
            lines.append("  open a new shell to pick it up")
        emit_lines(lines)
    raise SystemExit(EXIT_SUCCESS)


_BASH_NOSORT_REGISTRATION = re.compile(
    r"^(?P<indent>[ \t]*)complete -o nosort -F (?P<rest>.+)$", re.M
)


def _guard_bash_nosort(script: str) -> str:
    """Ask bash for `-o nosort` only where it exists (bash 4.4 and later).

    Click's template runs `complete -o nosort -F ...` unconditionally. Stock macOS bash 3.2
    rejects it (`complete: nosort: invalid option name`) and registers no completion at all
    (issue #567), so completion still works there, just with bash's own ordering.
    """

    def guarded(match: re.Match[str]) -> str:
        indent = match.group("indent")
        return (
            f"{indent}local nosort_option=''\n"
            f"{indent}if [[ ${{BASH_VERSINFO[0]}} -gt 4 ]] || "
            f"[[ ${{BASH_VERSINFO[0]}} -eq 4 && ${{BASH_VERSINFO[1]}} -ge 4 ]]; then\n"
            f"{indent}    nosort_option='-o nosort'\n"
            f"{indent}fi\n"
            f"{indent}complete $nosort_option -F {match.group('rest')}"
        )

    return _BASH_NOSORT_REGISTRATION.sub(guarded, script)


def _vaulted_client_id_or_secret_present(cfg: BlumkinConfig) -> bool:
    """Whether a vaulted ``ms_client_id`` should satisfy ``client_id_configured``.

    ``status_dict``'s own ``client_id_configured`` field deliberately never
    touches this keychain namespace (it reads ``config.toml`` directly, to
    preserve the one-keychain-touch guarantee asserted by
    ``test_status_dict_touches_one_keychain_item_for_both_bundled_kinds``), so
    without this check ``doctor`` would report "client_id missing in
    config.toml" for a fully working profile whose ``client_id`` lives only
    in the OS keychain (issue #368 review). ``doctor`` runs far less often
    than `auth status`, so it can afford this one extra, lenient round trip.
    """
    if cfg.provider is not ProviderKind.MICROSOFT:
        return False
    return app_secret_backend(cfg, "ms_client_id") == "keyring"


def _channel_scope_lines(report: dict[str, Any]) -> list[str]:
    if not report.get("applicable"):
        return []
    lines = [
        (
            f"channel_scopes: read={report['read_toggle']} write={report['write_toggle']} "
            f"edit={report['edit_toggle']}"
        ),
        f"  requested: {', '.join(report['requested']) or '(none)'}",
        f"  granted: {', '.join(report['granted']) or '(none)'}",
    ]
    if report["missing"]:
        lines.append(f"  missing: {', '.join(report['missing'])}")
    if report["next_step"]:
        lines.append(f"  next: {report['next_step']}")
    return lines


@main.command(epilog=help_text.DOCTOR_EPILOG)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def doctor(ctx: click.Context, as_json_flag: bool) -> None:
    """Check config, token cache, and which scope set is active.

    Exit 3 (auth_required) lists the problems to fix - usually run
    `blumkin auth login`.
    """
    as_json = _as_json(ctx, as_json_flag)
    cfg = _load_config()
    status = _workspace(cfg).auth_status()
    problems: list[str] = []
    if not status["client_id_configured"] and not _vaulted_client_id_or_secret_present(cfg):
        problems.append(
            "client_id missing in config.toml — run: blumkin auth setup (walks through "
            "registering the OAuth app and vaulting/storing the client_id for you)"
        )
    if not status["token_cache"] or not status["auth_record"]:
        problems.append("auth cache incomplete — run: blumkin auth login")
    missing_scopes = status.get("missing_scopes") or []
    if missing_scopes:
        problems.append(
            "missing scopes: " + ", ".join(missing_scopes) + " — run: blumkin auth login"
        )
    # Non-fatal: like the rest of `token_storage = "auto"`, a keychain that can't be
    # used (missing `keyring`, or installed but no real backend reachable - headless
    # session, locked keychain, etc.) must never turn into a hard failure for a
    # non-interactive agent shell; it only means secrets fall back to the file, which
    # `doctor` should surface, not block on (issue #308).
    warnings: list[str] = []
    if cfg.login_browser and shutil.which(cfg.login_browser[0]) is None:
        warnings.append(
            f"login_browser program {cfg.login_browser[0]!r} was not found, so sign-in falls back "
            "to the system default browser - fix the path in config.toml or remove the setting"
        )
    for task_name, policy in sorted(cfg.browser.tasks.items()):
        if not policy.require_browser_account:
            continue
        try:
            owner = load_profile(config_dir(), task_name)
        except (BrowserProfileError, ProviderConfigError) as exc:
            warnings.append(
                f"browser task {task_name!r} requires a browser sign-in "
                f"(require_browser_account) but its profile cannot be checked: "
                f"{redact_addresses(_clean_line(str(exc)))}"
            )
            continue
        if owner is None:
            warnings.append(
                f"browser task {task_name!r} requires its browser profile to be signed in to "
                f"{policy.require_browser_account} (require_browser_account) but it has no "
                f"browser profile: run `blumkin browser profile create {task_name}`, launch it "
                "and sign the browser in"
            )
            continue
        found = browser_accounts(owner.path)
        if policy.require_browser_account.casefold() not in {a.casefold() for a in found}:
            warnings.append(
                f"browser task {task_name!r} requires its browser profile to be signed in to "
                f"{policy.require_browser_account} (require_browser_account) but it is signed "
                f"in to {', '.join(found) or 'no account'}: open the task's browser, use the "
                "profile icon to sign in, then run the task again"
            )
    if cfg.browser.tasks and accessibility_trusted() is False:
        warnings.append(
            "this terminal has no macOS Accessibility permission, so `blumkin browser launch` "
            "cannot bring a task's browser window to the front and it may open behind other "
            "windows - allow your terminal under System Settings > Privacy & Security > "
            "Accessibility"
        )
    if macos_keychain_missing(cfg):
        warnings.append(
            "macOS Keychain support (`keyring`) is missing or unreachable — tokens are "
            "stored in a plaintext file instead; reinstall to restore it: "
            '`pipx install --force blumkin` (or set token_storage = "file" in '
            "config.toml to opt out knowingly)"
        )
    # Non-fatal: config.toml's email is a label written once at onboarding, so a
    # mismatch means the profile was re-authenticated as somebody else. Report it;
    # rewriting the operator's config on their behalf is not doctor's call.
    if cfg.email:
        live = ""
        try:
            live = _workspace(cfg).account_email()
        except Exception:
            live = ""
        if live and live.casefold() != cfg.email.casefold():
            warnings.append(
                f"config.toml email is {cfg.email!r} but this profile is signed in as "
                f"{live!r}; update config.toml if the account really changed"
            )
    # Re-probe the mail-client auto-signature (the Outlook setting Graph does not
    # expose) so a change since login is picked up. Best-effort; needs a working
    # auth cache, so skip it when the checks above already found auth problems.
    if not problems:
        _refresh_signature_probe(cfg)
    signature_state = load_signature_state(cfg)
    if signature_state.suppresses_signature:
        warnings.append(
            "this account's mail client auto-inserts its own signature - blumkin is "
            "not appending [mail.signature] to drafts to avoid a double signature"
        )
    build = build_status_fields()
    install = detect_install()
    stale = metadata_stale(install.checkout.path) if install.checkout is not None else None
    if stale is not None:
        reinstall = next(iter(suggested_commands(install)[1:]), "reinstall from the checkout")
        warnings.append(
            f"installed metadata ({stale[0]}) is stale vs the checkout ({stale[1]}) - a "
            f"`git pull` did not re-bake it; run: {reinstall}"
        )
    repository = current_status(running_commands=list(main.commands))
    repository_note = repository.note() if repository is not None else None
    if repository_note:
        warnings.append(repository_note)
    orphaned_agents = agent_processes.orphaned_agent_instances()
    if orphaned_agents:
        warnings.append(
            f"{len(orphaned_agents)} orphaned blumkin-agent process(es) found on other "
            "socket paths (likely left over from before an upgrade) - run: "
            "blumkin agent stop --all"
        )
    mcp_serve_processes = agent_processes.mcp_serve_processes()
    installed_at = agent_processes.installed_build_time()
    stale_mcp_serve = agent_processes.stale_mcp_serve_processes(
        mcp_serve_processes, installed_at=installed_at
    )
    if stale_mcp_serve:
        pids = ", ".join(str(proc.pid) for proc in stale_mcp_serve)
        warnings.append(
            f"{len(stale_mcp_serve)} `blumkin mcp serve` process(es) still running a "
            f"previous build (pid {pids}; started before the installed build landed) - "
            "restart your MCP client(s) to pick up the upgrade"
        )
    capabilities = capability_summary(
        provider=cfg.provider, granted_scopes=status.get("granted_scopes") or []
    )
    # Tri-state (issue #444): None = unknown (not macOS, no `security`, or a profile
    # pinned to the file backend that never touches the keychain).
    keychain_locked = keychain_unlock.keychain_lock_state() if cfg.token_storage != "file" else None
    if keychain_locked:
        warnings.append(
            "the macOS login keychain is locked - run: blumkin auth unlock "
            f"(keychain_unlock = {cfg.keychain_unlock!r})"
        )
    keychain_access = keychain_gate.state() if cfg.token_storage != "file" else "not_applicable"
    if keychain_access == "needs_authorization":
        warnings.append(
            "this Python build has not been authorized to use the macOS keychain, so a "
            f"background process would be refused it - run: {keychain_gate.AUTHORIZE_COMMAND}"
        )
    resolved_dir, selected_by = config_dir_source()
    tree = source_tree()
    agent_binary = binary_status(tree)
    if tree is not None and agent_binary["supported"]:
        if not agent_binary["present"]:
            warnings.append(
                f"the blumkin-agent binary is not built in this checkout ({agent_binary['path']}); "
                "secrets are read straight from the keychain instead of the agent cache - build "
                "it with a Rust toolchain: uv sync --reinstall-package blumkin"
            )
        elif agent_binary["stale"]:
            warnings.append(
                "the blumkin-agent binary is older than the rust-agent sources in this checkout; "
                "rebuild it: uv sync --reinstall-package blumkin"
            )
    models_dir = _models_location(cfg, warnings)
    payload = {
        "ok": not problems,
        "browser_models": models_dir,
        "keychain": {
            "access": keychain_access,
            "locked": keychain_locked,
            "unlock_mode": cfg.keychain_unlock,
        },
        "build": build,
        "agent_binary": agent_binary,
        "config": {
            "dir": str(resolved_dir),
            "selected_by": selected_by,
            "source_tree": str(tree) if tree is not None else None,
        },
        "capabilities": capabilities,
        "extras": extras_report(),
        "channel_scopes": channel_scope_report(cfg, status.get("granted_scopes") or []),
        "account_type": cfg.account_type if cfg.provider is ProviderKind.MICROSOFT else None,
        "wo1162425_scopes": cfg.wo1162425_scopes,
        "problems": problems,
        "warnings": warnings,
        "repository": repository.as_dict() if repository is not None else None,
        "install": {
            "checkout": install.checkout.as_dict() if install.checkout is not None else None,
            "managed_path": (
                str(install.managed_path) if install.managed_path is not None else None
            ),
            "metadata_stale": stale is not None,
            "method": install.method,
        },
        "mail_signature": {
            "configured": cfg.mail_signature.enabled,
            "outlook_signature_detected": signature_state.detected,
            "suppressed": (
                cfg.mail_signature.client_appends_signature or signature_state.suppresses_signature
            )
            and cfg.mail_signature.enabled,
        },
        "stale_processes": {
            "orphaned_agents": [instance.as_dict() for instance in orphaned_agents],
            "mcp_serve": [proc.as_dict() for proc in mcp_serve_processes],
            "mcp_serve_stale": [proc.as_dict() for proc in stale_mcp_serve],
        },
        "status": status,
        "skills": [s["id"] for s in skills_catalog()["skills"]],
    }
    if as_json:
        emit_json(payload)
    else:
        emit_lines([f"ok: {payload['ok']}"])
        emit_lines([f"build: {build['build_version']} ({build['build_commit']})"])
        emit_lines([f"install: {install.method}"])
        emit_lines([f"running_from: {build['running_from']}"])
        emit_lines(
            [
                f"config_dir: {resolved_dir} ({selected_by})",
                f"source_tree: {tree if tree is not None else '(installed release)'}",
            ]
        )
        emit_lines(
            [
                f"browser_models: {sanitize_terminal(str(models_dir['dir']))} "
                f"({models_dir['source']})"
            ]
        )
        if cfg.provider is ProviderKind.MICROSOFT:
            emit_lines([f"account_type: {cfg.account_type}"])
        emit_lines([f"wo1162425_scopes: {cfg.wo1162425_scopes}"])
        emit_lines([f"requested_scopes: {', '.join(status.get('requested_scopes') or [])}"])
        emit_lines(_channel_scope_lines(payload["channel_scopes"]))
        emit_lines([f"token_storage_backend: {status.get('token_storage_backend', 'file')}"])
        locked_text = "unknown" if keychain_locked is None else ("yes" if keychain_locked else "no")
        emit_lines(
            [
                f"keychain_unlock: {cfg.keychain_unlock}",
                f"keychain_locked: {locked_text}",
                f"keychain_access: {keychain_access}",
            ]
        )
        available = [family for family, ok in capabilities.items() if ok]
        emit_lines([f"available: {', '.join(available) or 'none'}"])
        for problem in problems:
            emit_lines([f"problem: {problem}"])
        for warning in warnings:
            emit_lines([f"warning: {warning}"])
        for row in payload["extras"]:
            state = "installed" if row["installed"] else "not installed"
            gaps = row["missing_binaries"]
            tail = f" (missing on PATH: {', '.join(gaps)})" if gaps else ""
            emit_lines([f"extra: {row['name']} {state}{tail} - unlocks {row['unlocks']}"])
        emit_lines([f"skills: {', '.join(payload['skills'])}"])
    if problems:
        raise SystemExit(EXIT_AUTH)


def _models_location(cfg: BlumkinConfig, warnings: list[str]) -> dict[str, Any]:
    """Where the recorded site models live, for `doctor`; a bad `models_dir` is a warning."""
    from blumkin.browser.model import SiteModelError, resolve_store
    from blumkin.config import BrowserSetup

    custom = cfg.browser.models_dir is not None
    setup = BrowserSetup(browser=cfg.browser, config_dir=cfg.config_dir)
    try:
        where = resolve_store(setup)
    except SiteModelError as exc:
        warnings.append(f"[browser] models_dir cannot be used: {exc}")
        return {"dir": cfg.browser.models_dir, "source": "models_dir (refused)", "usable": False}
    return {
        "dir": str(where),
        "source": "models_dir" if custom else "default",
        "usable": True,
    }


@main.command(epilog=help_text.CAPABILITIES_EPILOG)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def capabilities(ctx: click.Context, as_json_flag: bool) -> None:
    """Report which service families the active profile can use right now.

    The same per-family signal as `doctor`'s `capabilities` block, on its own -
    for an agent or external tool that only needs "what works", not the full
    health check. Does not probe Graph/Google on every call: this is derived
    from cached config/token-scope data, same as `doctor`.
    """
    as_json = _as_json(ctx, as_json_flag)
    cfg = _load_config()
    status = _workspace(cfg).auth_status()
    summary = capability_summary(
        provider=cfg.provider, granted_scopes=status.get("granted_scopes") or []
    )
    payload = {
        "profile": cfg.profile,
        "provider": cfg.provider.value,
        "version": build_version(),
        "capabilities": summary,
    }
    if as_json:
        emit_json(payload)
    else:
        emit_lines([f"profile: {payload['profile']}"])
        emit_lines([f"provider: {payload['provider']}"])
        emit_lines([f"version: {payload['version']}"])
        available = [family for family, ok in summary.items() if ok]
        emit_lines([f"available: {', '.join(available) or 'none'}"])
    raise SystemExit(EXIT_SUCCESS)


@main.command(epilog=help_text.UPGRADE_EPILOG)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.option(
    "--yes",
    "yes",
    is_flag=True,
    help="Run the upgrade commands (an editable / source checkout needs this).",
)
@click.option(
    "--check",
    "check",
    is_flag=True,
    help="Only report whether PyPI has a newer release and what it adds; change nothing.",
)
@click.option(
    "--refresh",
    "refresh",
    is_flag=True,
    help="With --check: ask PyPI now instead of using the answer from the last check.",
)
@click.pass_context
def upgrade(ctx: click.Context, as_json_flag: bool, yes: bool, check: bool, refresh: bool) -> None:
    """Upgrade blumkin the way it was installed - pipx, uv tool, or an editable checkout.

    Detects the install method rather than assuming pipx: `pipx upgrade blumkin`
    for a pipx app, `uv tool upgrade blumkin` for a uv tool, and for an editable
    `-e <path>` install (or a bare source checkout) the git pull + `--force`
    reinstall that a package "upgrade" cannot do - printed to run yourself, or
    run for you with `--yes`. An unmanaged install is reported, not touched.

    `--json` carries `install_method`, `managed_path`, `checkout`,
    `metadata_stale`, `action_taken`, `suggested_commands`, and
    `stale_processes` - any `blumkin-agent` / `blumkin mcp serve` process
    still running the previous build after a real upgrade (issue #408);
    agents are stopped outright (they respawn), `mcp serve` processes are
    only reported, with restart guidance.
    """
    as_json = _as_json(ctx, as_json_flag)
    if refresh and not check:
        raise click.UsageError("--refresh needs --check")
    if check:
        if yes:
            raise click.UsageError("--check only reports; it cannot be combined with --yes")
        _emit_update_check(as_json=as_json, refresh=refresh)
        return
    running_build = build_version()
    running_path = running_command_path()
    install = detect_install()
    before = _read_app_version(install.managed_path) if install.managed_path is not None else None
    stale = metadata_stale(install.checkout.path) if install.checkout is not None else None

    action_taken: str | None = None
    if install.method == METHOD_UNMANAGED:
        _emit_upgrade_result(
            install,
            as_json=as_json,
            action_taken=None,
            after=before,
            before=before,
            running_build=running_build,
            running_path=running_path,
            stale=stale,
        )
        return

    if install.checkout is not None:
        if not yes:
            _emit_upgrade_result(
                install,
                as_json=as_json,
                action_taken=None,
                after=before,
                before=before,
                running_build=running_build,
                running_path=running_path,
                stale=stale,
            )
            return
        for step in _editable_upgrade_steps(install, as_json=as_json):
            _run_upgrade_command(step, as_json=as_json, timeout=_UPGRADE_STEP_TIMEOUT_S)
        action_taken = " && ".join(suggested_commands(install))
    else:
        manager_bin = _require_manager(install.manager or "", as_json=as_json)
        step = (
            [manager_bin, "upgrade", "blumkin"]
            if install.manager == "pipx"
            else [manager_bin, "tool", "upgrade", "blumkin"]
        )
        _run_upgrade_command(step, as_json=as_json, timeout=_UPGRADE_STEP_TIMEOUT_S)
        action_taken = f"{install.manager} {' '.join(step[1:])}"

    after = _read_app_version(install.managed_path) if install.managed_path is not None else None
    stale = metadata_stale(install.checkout.path) if install.checkout is not None else None
    _emit_upgrade_result(
        install,
        as_json=as_json,
        action_taken=action_taken,
        after=after,
        before=before,
        running_build=running_build,
        running_path=running_path,
        stale=stale,
        # A confirmed no-op (`before == after`, both actually measured, e.g.
        # `--yes` on a build that turned out to have nothing to upgrade)
        # changed nothing, so scanning would only report a false "restart
        # your MCP client" / stop every reachable agent for zero actual
        # reason (PR #409 review). `None` means "unmeasurable" (e.g. a
        # source checkout with no `managed_path` to probe), not "unchanged"
        # - always scan in that case rather than silently skip it.
        stale_processes=(
            []
            if before is not None and after is not None and before == after
            else _find_stale_processes(before=before, after=after)
        ),
    )


def _emit_update_check(*, as_json: bool, refresh: bool) -> None:
    """`blumkin upgrade --check`: is PyPI ahead of this install, and what does it add (#1077)?"""
    try:
        settings = load_update_settings()
    except ProviderConfigError as exc:
        _emit_error(error="usage_error", message=str(exc), as_json=as_json)
        raise SystemExit(EXIT_USAGE) from exc
    result = check_for_update(
        config_dir(),
        installed=package_version(),
        settings=settings,
        force=refresh,
    )
    if as_json:
        emit_json(
            {
                "checked": result.checked,
                "disabled": result.disabled,
                "error": result.error,
                "features": list(result.features),
                "fixes": list(result.fixes),
                "installed": result.installed,
                "latest": result.latest,
                "outdated": result.outdated,
            }
        )
    else:
        emit_lines(_update_check_lines(result))
    raise SystemExit(EXIT_SUCCESS)


def _update_check_lines(result: UpdateCheck) -> list[str]:
    if result.disabled:
        return [
            f"installed: {result.installed}",
            "update check: off (enabled = false under [updates] in config.toml, or the CI "
            "variable is set; --refresh asks anyway)",
        ]
    if result.error and not result.outdated:
        return [f"installed: {result.installed}", f"update check: {result.error}"]
    if not result.outdated:
        return [f"installed: {result.installed}", "up to date with PyPI"]
    lines = [
        f"installed: {result.installed}",
        f"latest: {result.latest}",
        "a newer release is available",
    ]
    if result.features:
        lines.append("new features:")
        lines.extend(f"  - {note}" for note in result.features)
    if result.fixes:
        lines.append("bug fixes:")
        lines.extend(f"  - {note}" for note in result.fixes)
    if result.error:
        lines.append(f"update check: {result.error}")
    lines.append("run `blumkin upgrade` to install it (ask the user first)")
    return lines


@main.command("uninstall", epilog=help_text.UNINSTALL_EPILOG)
@click.option(
    "--agent/--no-agent",
    "agent_flag",
    default=None,
    help="Stop and remove the blumkin-agent runtime.",
)
@click.option(
    "--mcp/--no-mcp",
    "mcp_flag",
    default=None,
    help="All MCP registrations across every supported client/scope.",
)
@click.option(
    "--mcp-claude/--no-mcp-claude",
    "mcp_claude_flag",
    default=None,
    help="Claude Code MCP registrations at every scope.",
)
@click.option(
    "--mcp-copilot/--no-mcp-copilot",
    "mcp_copilot_flag",
    default=None,
    help="GitHub Copilot CLI MCP registrations at every scope.",
)
@click.option(
    "--mcp-grok/--no-mcp-grok",
    "mcp_grok_flag",
    default=None,
    help="Grok MCP registrations at every scope.",
)
@click.option(
    "--package/--no-package",
    "package_flag",
    default=None,
    help="Uninstall the managed blumkin package itself.",
)
@click.option(
    "--config/--no-config",
    "config_flag",
    default=None,
    help="Delete ~/.config/blumkin/ (or $BLUMKIN_CONFIG_DIR).",
)
@click.option(
    "--keyring/--no-keyring",
    "keyring_flag",
    default=None,
    help="Delete blumkin-owned keychain/keyring entries.",
)
@click.option("--dry-run", "dry_run", is_flag=True, help="List pending targets; remove nothing.")
@click.option("--yes", "yes", is_flag=True, help="Skip interactive confirmation prompts.")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def uninstall_cmd(
    ctx: click.Context,
    agent_flag: bool | None,
    mcp_flag: bool | None,
    mcp_claude_flag: bool | None,
    mcp_copilot_flag: bool | None,
    mcp_grok_flag: bool | None,
    package_flag: bool | None,
    config_flag: bool | None,
    keyring_flag: bool | None,
    dry_run: bool,
    yes: bool,
    as_json_flag: bool,
) -> None:
    """Tear down blumkin in independent categories, each with its own confirm.

    MCP registrations confirm per client/scope rather than as one blanket step.
    `--yes` only skips prompts - it never implies "remove everything" on its own.
    """
    from blumkin import uninstall as un

    as_json = _as_json(ctx, as_json_flag)
    tty = _stdio_is_tty()
    interactive = tty and not yes and not dry_run
    requested = (
        agent_flag,
        mcp_flag,
        mcp_claude_flag,
        mcp_copilot_flag,
        mcp_grok_flag,
        package_flag,
        config_flag,
        keyring_flag,
    )
    if not dry_run and not tty and not yes:
        _emit_error(
            error="usage_error",
            message="non-interactive uninstall needs --yes and one or more category flags",
            as_json=as_json,
            hint="Example: `blumkin uninstall --agent --package --yes` "
            "or `blumkin uninstall --dry-run --json`.",
        )
        raise SystemExit(EXIT_USAGE)
    if not dry_run and not interactive and not any(flag is not None for flag in requested):
        _emit_error(
            error="usage_error",
            message=(
                "non-interactive uninstall needs at least one category flag; "
                "use --dry-run to inspect only"
            ),
            as_json=as_json,
            hint=(
                "Example: `blumkin uninstall --agent --package --yes` "
                "or `blumkin uninstall --dry-run --json`."
            ),
        )
        raise SystemExit(EXIT_USAGE)

    plan = un.build_plan(cwd=Path.cwd())
    mcp_client_flags = {
        "claude": mcp_claude_flag,
        "copilot": mcp_copilot_flag,
        "grok": mcp_grok_flag,
    }

    def _dry_run_outcome(target: un.Target) -> un.Outcome:
        outcome = "would_remove" if target.present else "not_present"
        return un.Outcome(
            category=target.category,
            client=target.client,
            detail=target.detail,
            label=target.label,
            outcome=outcome,
            scope=target.scope,
        )

    def _skip_outcome(target: un.Target, detail: str) -> un.Outcome:
        return un.Outcome(
            category=target.category,
            client=target.client,
            detail=detail,
            label=target.label,
            outcome="skipped",
            scope=target.scope,
        )

    def _not_present_outcome(target: un.Target) -> un.Outcome:
        return un.Outcome(
            category=target.category,
            client=target.client,
            detail=target.detail,
            label=target.label,
            outcome="not_present",
            scope=target.scope,
        )

    def _confirm(target: un.Target) -> bool:
        if not as_json:
            click.echo(f"{target.label}: {target.detail}")
        return _ask_yes_no(f"Proceed with {target.label}?", err=as_json)

    def _noninteractive_skip(flag_name: str) -> str:
        return f"not confirmed (non-interactive; pass {flag_name} to include it)"

    def _resolve_target(
        target: un.Target,
        *,
        explicit: bool | None,
        flag_name: str,
        remove: Any,
    ) -> un.Outcome:
        # A category excluded by --no-<category> is honored before the
        # dry-run preview, not after: otherwise `--dry-run` reports
        # "would_remove" for a category the same command's non-dry-run
        # run would skip (issue #349).
        if explicit is False:
            if not target.present:
                return _not_present_outcome(target)
            return _skip_outcome(target, f"excluded by {flag_name.replace('--', '--no-', 1)}")
        if dry_run:
            return _dry_run_outcome(target)
        if not target.present:
            return _not_present_outcome(target)
        if explicit is True:
            return remove()
        if interactive:
            return remove() if _confirm(target) else _skip_outcome(target, "not confirmed")
        return _skip_outcome(target, _noninteractive_skip(flag_name))

    agent = _resolve_target(
        plan.agent,
        explicit=agent_flag,
        flag_name="--agent",
        remove=un.remove_agent,
    )

    mcp_results: list[dict[str, Any]] = []
    any_failed = agent.outcome == "failed"
    for target in plan.mcp:
        explicit = mcp_client_flags[target.client or ""]
        flag_name = f"--mcp-{target.client}" if explicit is not None else "--mcp"
        explicit = mcp_flag if explicit is None else explicit
        outcome = _resolve_target(
            target,
            explicit=explicit,
            flag_name=flag_name,
            remove=lambda target=target: un.remove_mcp(
                target.client or "", target.scope or "user", cwd=Path.cwd()
            ),
        )
        any_failed = any_failed or outcome.outcome == "failed"
        mcp_results.append(outcome.as_dict())

    package = _resolve_target(
        plan.package,
        explicit=package_flag,
        flag_name="--package",
        remove=lambda: un.remove_package(plan._install),
    )
    config = _resolve_target(
        plan.config,
        explicit=config_flag,
        flag_name="--config",
        remove=un.remove_config,
    )
    keyring = _resolve_target(
        plan.keyring,
        explicit=keyring_flag,
        flag_name="--keyring",
        remove=lambda: un.remove_keyring(plan._profiles, probe_error=plan._keyring_probe_error),
    )
    any_failed = any_failed or any(row.outcome == "failed" for row in (package, config, keyring))

    payload = {
        "ok": not any_failed,
        "dry_run": dry_run,
        "categories": {
            "agent": agent.as_dict(),
            "mcp": mcp_results,
            "package": package.as_dict(),
            "config": config.as_dict(),
            "keyring": keyring.as_dict(),
        },
    }
    if as_json:
        emit_json(payload)
    else:
        emit_lines(_format_uninstall_human(payload))
    raise SystemExit(EXIT_OTHER if any_failed else EXIT_SUCCESS)


@main.group(epilog=help_text.CALENDAR_EPILOG)
def calendar() -> None:
    """Read your calendar and schedule, and create or respond to events.

    Times are local to the organizer (profile `default_tz`, or `--tz AREA`).
    Date ranges are half-open: `--to` is the first day NOT included. Anything
    that emails attendees requires --yes.
    """


@calendar.command("today", epilog=help_text.CALENDAR_TODAY_EPILOG)
@click.option(
    "--date",
    "day",
    type=click.DateTime(formats=["%Y-%m-%d"]),
    default=None,
    help="Local day to list as YYYY-MM-DD (default: today).",
)
@click.option(
    "--calendar", "calendar", default=None, help="Calendar name or id (default: primary)."
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.option("--tz", "tz_flag", default=None, help="IANA timezone (default from config).")
@click.pass_context
def calendar_today_cmd(
    ctx: click.Context, day: Any, calendar: str | None, as_json_flag: bool, tz_flag: str | None
) -> None:
    """List events for the local day (today, or --date YYYY-MM-DD).

    Graph returns UTC; blumkin converts to --tz or the config default. Use
    --json to get event ids for accept / cancel / update. `--calendar` targets a
    non-default calendar (name or id from `blumkin calendar list`).
    """
    _dispatch(
        ctx,
        "calendar.today",
        {"date": day, "calendar": calendar, "tz": _tz_name(ctx, tz_flag)},
        human=format_today_human,
        as_json_flag=as_json_flag,
    )


@calendar.command("view", epilog=help_text.CALENDAR_VIEW_EPILOG)
@click.option(
    "--from",
    "from_day",
    required=True,
    type=click.DateTime(formats=["%Y-%m-%d"]),
    help="First local day to include (YYYY-MM-DD).",
)
@click.option(
    "--to",
    "to_day",
    required=True,
    type=click.DateTime(formats=["%Y-%m-%d"]),
    help="First local day to EXCLUDE (YYYY-MM-DD); range is half-open.",
)
@click.option(
    "--calendar", "calendar", default=None, help="Calendar name or id (default: primary)."
)
@click.option(
    "--fields",
    "fields",
    multiple=True,
    default=(),
    help="Restrict each item to only these fields; repeatable or comma-separated.",
)
@click.option(
    "--only",
    "only",
    type=click.Choice(["leave"]),
    default=None,
    help=(
        "`leave`: only your own all-day and out-of-office entries, listed per day "
        "(other people's are skipped; with --calendar every entry on that calendar counts)."
    ),
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.option("--tz", "tz_flag", default=None, help="IANA timezone (default from config).")
@click.pass_context
def calendar_view_cmd(
    ctx: click.Context,
    from_day: Any,
    to_day: Any,
    calendar: str | None,
    fields: tuple[str, ...],
    only: str | None,
    as_json_flag: bool,
    tz_flag: str | None,
) -> None:
    """List events across a local date range [--from, --to).

    The range is half-open: `--to` is the first day NOT shown, so
    `--from 2026-09-01 --to 2026-09-08` covers exactly that week.
    """
    _dispatch(
        ctx,
        "calendar.view",
        {
            "from": from_day,
            "to": to_day,
            "calendar": calendar,
            "fields": list(fields),
            **({"only": only} if only is not None else {}),
            "tz": _tz_name(ctx, tz_flag),
        },
        human=format_view_human,
        as_json_flag=as_json_flag,
    )


@calendar.command("get", epilog=help_text.CALENDAR_GET_EPILOG)
@click.option("--event-id", required=True, help="Event id (from a listing).")
@click.option(
    "--body-type",
    default="text",
    show_default=True,
    type=click.Choice(["html", "text"]),
    help="Body format to request; html keeps the markup.",
)
@click.option(
    "--calendar", "calendar", default=None, help="Calendar name or id (default: primary)."
)
@click.option("--tz", "tz_flag", default=None, help="IANA timezone (default from config).")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def calendar_get_cmd(
    ctx: click.Context,
    event_id: str,
    body_type: str,
    calendar: str | None,
    tz_flag: str | None,
    as_json_flag: bool,
) -> None:
    """Read one event in full: body, per-attendee responses, recurrence, join URL.

    Prefer this over scraping a `calendar view` listing once you have the id.
    """
    _dispatch(
        ctx,
        "calendar.get",
        {
            "event_id": event_id,
            "body_type": body_type,
            "calendar": calendar,
            "tz": _tz_name(ctx, tz_flag),
        },
        human=format_calendar_get_human,
        as_json_flag=as_json_flag,
    )


@calendar.command("list", epilog=help_text.CALENDAR_LIST_EPILOG)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def calendar_list_cmd(ctx: click.Context, as_json_flag: bool) -> None:
    """List the calendars this account can see (id, name, default, editability).

    Pass an `id` or `name` from here to `--calendar` on the other calendar verbs.
    """
    _dispatch(ctx, "calendar.list", {}, human=format_calendar_list_human, as_json_flag=as_json_flag)


@calendar.command("freebusy", epilog=help_text.CALENDAR_FREEBUSY_EPILOG)
@click.option(
    "--with",
    "with_emails",
    multiple=True,
    required=True,
    help="Email to query; repeat for several people.",
)
@click.option(
    "--start",
    "start_raw",
    required=True,
    help="Local window start, YYYY-MM-DDTHH:MM.",
)
@click.option(
    "--end",
    "end_raw",
    required=True,
    help="Local window end, YYYY-MM-DDTHH:MM.",
)
@click.option(
    "--fields",
    "fields",
    multiple=True,
    default=(),
    help="Restrict each item to only these fields; repeatable or comma-separated.",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.option("--tz", "tz_flag", default=None, help="IANA timezone (default from config).")
@click.pass_context
def calendar_freebusy_cmd(
    ctx: click.Context,
    with_emails: tuple[str, ...],
    start_raw: str,
    end_raw: str,
    fields: tuple[str, ...],
    as_json_flag: bool,
    tz_flag: str | None,
) -> None:
    """Show busy intervals for one or more people over a window.

    Returns busy blocks (plus each person's timezone / working hours when Graph
    exposes them), not free slots. For ranked mutual-free start times, use
    `calendar suggest`. Do not use this to guess someone's address.
    """
    _dispatch(
        ctx,
        "calendar.freebusy",
        {
            "with": list(with_emails),
            "start": start_raw,
            "end": end_raw,
            "fields": list(fields),
            "tz": _tz_name(ctx, tz_flag),
        },
        human=format_freebusy_human,
        as_json_flag=as_json_flag,
    )


@calendar.command("check", epilog=help_text.CALENDAR_CHECK_EPILOG)
@click.option(
    "--start",
    "start_raw",
    required=True,
    help="Local start of the time to propose, YYYY-MM-DDTHH:MM.",
)
@click.option("--duration", default=None, help="Length, e.g. 30m, 1h (default 30m).")
@click.option(
    "--with",
    "with_emails",
    multiple=True,
    default=(),
    help="Each person the time is proposed to; repeat once per person (you are always included).",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.option("--tz", "tz_flag", default=None, help="IANA timezone (default from config).")
@click.pass_context
def calendar_check_cmd(
    ctx: click.Context,
    start_raw: str,
    duration: str | None,
    with_emails: tuple[str, ...],
    as_json_flag: bool,
    tz_flag: str | None,
) -> None:
    """Check a time before proposing it in a mail or chat message.

    Reads only and books nothing: weekend, holidays, excluded windows, working hours and busy
    time for you and each --with person. Findings are in the result, not an error.
    """
    _dispatch(
        ctx,
        "calendar.check",
        {
            "start": start_raw,
            "duration": duration,
            "with": list(with_emails),
            "tz": _tz_name(ctx, tz_flag),
        },
        human=format_slot_check_human,
        as_json_flag=as_json_flag,
    )


@calendar.command("suggest", epilog=help_text.CALENDAR_SUGGEST_EPILOG)
@click.option(
    "--with",
    "with_emails",
    multiple=True,
    required=True,
    help="Other people who must be free; repeat once per person (you are always included).",
)
@click.option(
    "--start",
    "start_raw",
    required=True,
    help="Earliest local start to consider, YYYY-MM-DDTHH:MM.",
)
@click.option(
    "--end",
    "end_raw",
    required=True,
    help="Latest local end to consider, YYYY-MM-DDTHH:MM.",
)
@click.option(
    "--duration",
    default="30m",
    show_default=True,
    help="Meeting length (e.g. 45m, 1h).",
)
@click.option(
    "--window",
    default=None,
    help="Optional local day clip HH:MM-HH:MM (e.g. 09:00-18:00).",
)
@click.option(
    "--treat-tentative",
    "treat_tentative",
    default="busy",
    show_default=True,
    type=click.Choice(["busy", "free"], case_sensitive=False),
    help="Whether tentative blocks count as busy.",
)
@click.option(
    "--limit",
    default=10,
    show_default=True,
    type=int,
    help="Max number of suggested starts.",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.option("--tz", "tz_flag", default=None, help="IANA timezone (default from config).")
@click.pass_context
def calendar_suggest_cmd(
    ctx: click.Context,
    with_emails: tuple[str, ...],
    start_raw: str,
    end_raw: str,
    duration: str,
    window: str | None,
    treat_tentative: str,
    limit: int,
    as_json_flag: bool,
    tz_flag: str | None,
) -> None:
    """Rank mutual-free start times from everyone's free/busy.

    Always includes your own calendar in addition to every --with address.
    Suggests starts only - it never creates an event. Feed a chosen start into
    `calendar create`. Clip to a working-day window with `--window HH:MM-HH:MM`.
    """
    _dispatch(
        ctx,
        "calendar.suggest",
        {
            "with": list(with_emails),
            "start": start_raw,
            "end": end_raw,
            "duration": duration,
            "window": window,
            "treat_tentative": treat_tentative,
            "limit": limit,
            "tz": _tz_name(ctx, tz_flag),
        },
        human=format_suggest_human,
        as_json_flag=as_json_flag,
    )


def _run_calendar_rsvp(
    ctx: click.Context,
    *,
    verb: str,
    event_id: str | None,
    today_pending: bool,
    yes: bool,
    comment: str | None,
    propose_start: str | None,
    propose_duration: str | None,
    tz_flag: str | None,
    as_json_flag: bool,
) -> None:
    arguments: dict[str, Any] = {
        "event_id": event_id,
        "today_pending": today_pending,
        "comment": comment,
        "tz": _tz_name(ctx, tz_flag),
        "yes": yes,
    }
    if verb != "accept":
        arguments["propose_time"] = propose_start
        arguments["propose_duration"] = propose_duration
    _dispatch(
        ctx,
        f"calendar.{verb}",
        arguments,
        human=format_rsvp_human,
        as_json_flag=as_json_flag,
    )


@calendar.command("accept", epilog=help_text.CALENDAR_ACCEPT_EPILOG)
@click.option("--event-id", "event_id", default=None, help="Single event id to accept.")
@click.option(
    "--today-pending",
    "today_pending",
    is_flag=True,
    help="Accept all not-yet-responded events for today.",
)
@click.option("--comment", "comment", default=None, help="Note to the organizer.")
@click.option("--yes", "yes", is_flag=True, help="Confirm notify-others action.")
@click.option("--tz", "tz_flag", default=None, help="IANA timezone (default from config).")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def calendar_accept_cmd(
    ctx: click.Context,
    event_id: str | None,
    today_pending: bool,
    comment: str | None,
    yes: bool,
    tz_flag: str | None,
    as_json_flag: bool,
) -> None:
    """Accept one invitation (--event-id) or all pending ones for today.

    Sends a response to each organizer, so --yes is required. Event ids come
    from `blumkin calendar today --json`.
    """
    _run_calendar_rsvp(
        ctx,
        verb="accept",
        event_id=event_id,
        today_pending=today_pending,
        yes=yes,
        comment=comment,
        propose_start=None,
        propose_duration=None,
        tz_flag=tz_flag,
        as_json_flag=as_json_flag,
    )


_RSVP_NO_MAYBE_OPTIONS = (
    click.option("--event-id", "event_id", default=None, help="Single event id."),
    click.option(
        "--today-pending",
        "today_pending",
        is_flag=True,
        help="Respond to all not-yet-responded events for today.",
    ),
    click.option("--comment", "comment", default=None, help="Note to the organizer."),
    click.option(
        "--propose-time",
        "propose_start",
        default=None,
        help="Suggest a new start (Microsoft only; e.g. 2026-09-02T15:00).",
    ),
    click.option(
        "--propose-duration",
        "propose_duration",
        default=None,
        help="Length of the proposed slot (with --propose-time; default 30m).",
    ),
    click.option("--yes", "yes", is_flag=True, help="Confirm notify-others action."),
    click.option("--tz", "tz_flag", default=None, help="IANA timezone (default from config)."),
    click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout."),
)


def _rsvp_no_maybe_options(fn):  # noqa: ANN001, ANN202 - Click decorator stack
    for decorator in reversed(_RSVP_NO_MAYBE_OPTIONS):
        fn = decorator(fn)
    return fn


@calendar.command("decline", epilog=help_text.CALENDAR_DECLINE_EPILOG)
@_rsvp_no_maybe_options
@click.pass_context
def calendar_decline_cmd(
    ctx: click.Context,
    event_id: str | None,
    today_pending: bool,
    comment: str | None,
    propose_start: str | None,
    propose_duration: str | None,
    yes: bool,
    tz_flag: str | None,
    as_json_flag: bool,
) -> None:
    """Decline one invitation (--event-id) or all pending ones for today. Requires --yes."""
    _run_calendar_rsvp(
        ctx,
        verb="decline",
        event_id=event_id,
        today_pending=today_pending,
        yes=yes,
        comment=comment,
        propose_start=propose_start,
        propose_duration=propose_duration,
        tz_flag=tz_flag,
        as_json_flag=as_json_flag,
    )


@calendar.command("tentative", epilog=help_text.CALENDAR_DECLINE_EPILOG)
@_rsvp_no_maybe_options
@click.pass_context
def calendar_tentative_cmd(
    ctx: click.Context,
    event_id: str | None,
    today_pending: bool,
    comment: str | None,
    propose_start: str | None,
    propose_duration: str | None,
    yes: bool,
    tz_flag: str | None,
    as_json_flag: bool,
) -> None:
    """Respond "tentative" to one invitation or today's pending ones. Requires --yes."""
    _run_calendar_rsvp(
        ctx,
        verb="tentative",
        event_id=event_id,
        today_pending=today_pending,
        yes=yes,
        comment=comment,
        propose_start=propose_start,
        propose_duration=propose_duration,
        tz_flag=tz_flag,
        as_json_flag=as_json_flag,
    )


@calendar.command("cancel", epilog=help_text.CALENDAR_CANCEL_EPILOG)
@click.option("--event-id", "event_id", required=True, help="Event id to cancel (organizer only).")
@click.option(
    "--calendar", "calendar", default=None, help="Calendar name or id (default: primary)."
)
@click.option("--yes", "yes", is_flag=True, help="Confirm notify-others action.")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def calendar_cancel_cmd(
    ctx: click.Context, event_id: str, calendar: str | None, yes: bool, as_json_flag: bool
) -> None:
    """Cancel an event you organize and notify every attendee. Requires --yes."""
    _dispatch(
        ctx,
        "calendar.cancel",
        {"event_id": event_id, "calendar": calendar, "yes": yes},
        human=format_cancel_human,
        as_json_flag=as_json_flag,
    )


@calendar.command("remove-cancelled", epilog=help_text.CALENDAR_REMOVE_CANCELLED_EPILOG)
@click.option("--event-id", "event_id", required=True, help="Cancelled event id to remove.")
@click.option("--yes", "yes", is_flag=True, help="Confirm this calendar change.")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def calendar_remove_cancelled_cmd(
    ctx: click.Context, event_id: str, yes: bool, as_json_flag: bool
) -> None:
    """Remove a meeting the organizer cancelled from your calendar. Requires --yes."""
    _dispatch(
        ctx,
        "calendar.remove-cancelled",
        {"event_id": event_id, "yes": yes},
        human=format_remove_cancelled_human,
        as_json_flag=as_json_flag,
    )


@calendar.command("create", epilog=help_text.CALENDAR_CREATE_EPILOG)
@click.option("--subject", required=True, help="Event title.")
@click.option(
    "--start",
    "start_raw",
    required=True,
    help="Local start, YYYY-MM-DDTHH:MM (or YYYY-MM-DD with --all-day).",
)
@click.option(
    "--duration",
    default=None,
    help="Length, e.g. 30m, 1h (default 30m); with --all-day, whole days like 2d (default 1d).",
)
@click.option(
    "--all-day",
    "all_day",
    is_flag=True,
    help="All-day event; --start is a date, --duration is in whole days.",
)
@click.option("--location", default=None, help="Free-text location (a room, 'Zoom', a phone line).")
@click.option(
    "--calendar",
    "calendar",
    default=None,
    help="Create on this calendar (name or id; default: primary).",
)
@click.option("--body", default=None, help="Event body / agenda text.")
@click.option("--body-file", "body_file", default=None, help="Read the event body from this file.")
@click.option(
    "--body-type",
    "body_type",
    default="text",
    show_default=True,
    type=click.Choice(["html", "text"]),
    help="Body format (Microsoft only).",
)
@click.option(
    "--remind-email",
    "remind_email",
    default=None,
    help=(
        "Add a reminder this long before start, e.g. 30m, 1h, 1d, 1w. Google: an "
        "email reminder. Microsoft: an Outlook popup reminder (Outlook events have "
        "no per-event email reminder)."
    ),
)
@click.option(
    "--teams/--no-teams",
    default=True,
    show_default=True,
    help=(
        "Teams online meeting via Calendars.ReadWrite isOnlineMeeting; "
        "--no-teams for an offline hold."
    ),
)
@click.option(
    "--repeat",
    "repeat",
    type=click.Choice(["daily", "weekly", "monthly"]),
    default=None,
    help="Make this a recurring series instead of a single event.",
)
@click.option(
    "--interval",
    "interval",
    type=int,
    default=1,
    show_default=True,
    help="Repeat every N days/weeks/months (with --repeat).",
)
@click.option(
    "--until",
    "until",
    default=None,
    help="End the series on this date, YYYY-MM-DD (mutually exclusive with --count).",
)
@click.option(
    "--count",
    "count",
    type=int,
    default=None,
    help="Stop the series after N occurrences (mutually exclusive with --until).",
)
@click.option(
    "--days",
    "days",
    default=None,
    help="Weekly only: comma list of weekdays, e.g. mon,tue,wed,thu,fri.",
)
@click.option(
    "--allow",
    "allow",
    multiple=True,
    type=click.Choice(["busy", "exclusion", "holiday", "hours", "weekend"]),
    help="Override one booking check by name (repeatable); only when the person says the "
    "slot is meant.",
)
@click.option(
    "--show-as",
    "show_as",
    default=None,
    type=click.Choice(SHOW_AS_VALUES, case_sensitive=False),
    help="How the event shows on the calendar: free, tentative, busy, oof or working-elsewhere "
    "(Google has only free and busy). Default: the provider's (busy).",
)
@click.option("--tz", "tz_flag", default=None, help="IANA timezone (default from config).")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def calendar_create_cmd(
    ctx: click.Context,
    subject: str,
    start_raw: str,
    duration: str | None,
    all_day: bool,
    location: str | None,
    calendar: str | None,
    body: str | None,
    body_file: str | None,
    body_type: str,
    remind_email: str | None,
    teams: bool,
    repeat: str | None,
    interval: int,
    until: str | None,
    count: int | None,
    days: str | None,
    allow: tuple[str, ...],
    show_as: str | None,
    tz_flag: str | None,
    as_json_flag: bool,
) -> None:
    """Create an event with no attendees (issue #365: compose/emit split).

    Add attendees afterward with `calendar update --with ... --yes` - that is
    the only way to invite anyone, and it is gated on the confirm cooldown, so
    review the event before it notifies attendees. A Teams online meeting is
    added by default; pass --no-teams for an offline hold. --start stays in
    the organizer timezone. For a cross-zone or external attendee, check
    `calendar freebusy` / `calendar suggest` first. Pass --repeat for a
    recurring series.
    """
    _dispatch(
        ctx,
        "calendar.create",
        {
            "subject": subject,
            "start": start_raw,
            "duration": duration,
            "all_day": all_day,
            "location": location,
            "calendar": calendar,
            "body": body,
            "body_file": body_file,
            "body_type": body_type,
            "remind_email": remind_email,
            "no_teams": not teams,
            "repeat": repeat,
            "interval": interval,
            "until": until,
            "count": count,
            "days": days,
            "allow": list(allow),
            "show_as": show_as,
            "tz": _tz_name(ctx, tz_flag),
        },
        human=format_create_human,
        as_json_flag=as_json_flag,
    )


@calendar.command("update", epilog=help_text.CALENDAR_UPDATE_EPILOG)
@click.option("--event-id", required=True, help="Event id to edit.")
@click.option("--subject", default=None, help="New event title.")
@click.option(
    "--start", "start_raw", default=None, help="New local start (or date with --all-day)."
)
@click.option("--end", "end_raw", default=None, help="New local end (exclusive with --duration).")
@click.option("--duration", default=None, help="New length, e.g. 45m, 1h (exclusive with --end).")
@click.option(
    "--all-day/--no-all-day",
    "all_day",
    default=None,
    help="Convert to / from an all-day event.",
)
@click.option("--location", default=None, help="New free-text location.")
@click.option(
    "--calendar",
    "calendar",
    default=None,
    help="Calendar the event is on (name or id; default: primary).",
)
@click.option("--body", default=None, help="New event body / agenda.")
@click.option("--body-file", "body_file", default=None, help="Read the new body from this file.")
@click.option(
    "--body-type",
    "body_type",
    default="text",
    type=click.Choice(["html", "text"]),
    help="Body format (Microsoft only).",
)
@click.option(
    "--with",
    "with_emails",
    multiple=True,
    help="Replace the attendee list with these emails (repeat per attendee).",
)
@click.option(
    "--teams/--no-teams",
    "teams",
    default=None,
    help="Attach (--teams) or remove (--no-teams) the online meeting; omit to leave it.",
)
@click.option(
    "--allow",
    "allow",
    multiple=True,
    type=click.Choice(["busy", "exclusion", "holiday", "hours", "weekend"]),
    help="Override one booking check by name (repeatable); only when the person says the "
    "slot is meant.",
)
@click.option("--yes", "yes", is_flag=True, help="Confirm notify-others action.")
@click.option(
    "--show-as",
    "show_as",
    default=None,
    type=click.Choice(SHOW_AS_VALUES, case_sensitive=False),
    help="New status for how the event shows on the calendar: free, tentative, busy, oof or "
    "working-elsewhere (Google has only free and busy). Omit to leave it as it is.",
)
@click.option("--tz", "tz_flag", default=None, help="IANA timezone (default from config).")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def calendar_update_cmd(
    ctx: click.Context,
    event_id: str,
    subject: str | None,
    start_raw: str | None,
    end_raw: str | None,
    duration: str | None,
    all_day: bool | None,
    location: str | None,
    calendar: str | None,
    body: str | None,
    body_file: str | None,
    body_type: str,
    with_emails: tuple[str, ...],
    teams: bool | None,
    allow: tuple[str, ...],
    show_as: str | None,
    yes: bool,
    tz_flag: str | None,
    as_json_flag: bool,
) -> None:
    """Edit an existing event's fields. Only the flags you pass are changed. Requires --yes.

    Uses Calendars.ReadWrite. Editing a recurring series edits the whole series.
    """
    _dispatch(
        ctx,
        "calendar.update",
        {
            "event_id": event_id,
            "subject": subject,
            "start": start_raw,
            "end": end_raw,
            "duration": duration,
            "all_day": all_day,
            "location": location,
            "calendar": calendar,
            "body": body,
            "body_file": body_file,
            "body_type": body_type,
            "with": list(with_emails) if with_emails else None,
            "no_teams": None if teams is None else not teams,
            "allow": list(allow),
            "show_as": show_as,
            "tz": _tz_name(ctx, tz_flag),
            "yes": yes,
        },
        human=format_update_human,
        as_json_flag=as_json_flag,
    )


@main.group(epilog=help_text.CHANNEL_EPILOG)
def channel() -> None:
    """Read Teams channel posts, and compose and post to them (Microsoft only).

    Reading (`list`, `last`) needs `channel_scopes = true` (ChannelMessage.Read.All needs
    tenant admin consent). Posting (`draft`, then `send --yes`) needs
    `channel_write_scopes = true`. Editing and deleting your own posts (`edit-draft`, `edit`,
    `delete`) needs `channel_edit_scopes = true` (ChannelMessage.ReadWrite, which needs tenant
    admin consent). With a toggle off, the commands refuse before any Graph call.
    """


@channel.command("list", epilog=help_text.CHANNEL_LIST_EPILOG)
@click.option("--team", required=True, help="Name or id of a team you belong to.")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def channel_list_cmd(ctx: click.Context, team: str, as_json_flag: bool) -> None:
    """List the channels of a team, with each channel's type."""
    _dispatch(
        ctx,
        "channel.list",
        {"team": team},
        human=format_channel_list_human,
        as_json_flag=as_json_flag,
    )


@main.group(epilog=help_text.TEAM_EPILOG)
def team() -> None:
    """List the Teams teams you have joined (read-only; Microsoft only).

    Needs `channel_scopes = true`; with it off the command refuses before any Graph call.
    """


@team.command("list", epilog=help_text.TEAM_EPILOG)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def team_list_cmd(ctx: click.Context, as_json_flag: bool) -> None:
    """List the teams you have joined, with archived state."""
    _dispatch(ctx, "team.list", {}, human=format_team_list_human, as_json_flag=as_json_flag)


@channel.command("draft", epilog=help_text.CHANNEL_DRAFT_EPILOG)
@click.option("--team", required=True, help="Name or id of a team you belong to.")
@click.option("--channel", "channel_name", required=True, help="Channel name or id.")
@click.option("--text", required=True, help="Post body; use ASCII hyphens, not em dashes.")
@click.option(
    "--reply-to",
    "reply_to",
    default=None,
    help="Id of the post that starts a thread, to reply in it (from `channel last --json`).",
)
@click.option(
    "--body-type",
    "body_type",
    type=click.Choice(["text", "markdown", "html"]),
    default="text",
    show_default=True,
    help=(
        "How --text is authored: text is sent as typed; markdown is rendered to HTML; "
        "html is reduced to what Teams supports. A structured text body is refused."
    ),
)
@click.option(
    "--allow-mass-mention",
    "allow_mass_mention",
    is_flag=True,
    help="Let @[channel] / @[team] notify every member (refused by default).",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def channel_draft_cmd(
    ctx: click.Context,
    team: str,
    channel_name: str,
    text: str,
    reply_to: str | None,
    body_type: str,
    allow_mass_mention: bool,
    as_json_flag: bool,
) -> None:
    """Compose a channel post or thread reply locally. Does not post.

    Post it with `channel send --draft-id ... --yes`. No one sees anything from this step.
    Needs `channel_write_scopes = true`. The output shows who will read the post.
    """
    _dispatch(
        ctx,
        "channel.draft",
        {
            "team": team,
            "channel": channel_name,
            "text": text,
            "reply_to": reply_to,
            "body_type": body_type,
            "allow_mass_mention": allow_mass_mention,
        },
        human=format_channel_draft_human,
        as_json_flag=as_json_flag,
    )


@channel.command("send", epilog=help_text.CHANNEL_SEND_EPILOG)
@click.option("--draft-id", required=True, help="Draft id from `channel draft`.")
@click.option("--yes", is_flag=True, help="Confirm posting (required).")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def channel_send_cmd(ctx: click.Context, draft_id: str, yes: bool, as_json_flag: bool) -> None:
    """Post a draft made by `channel draft`. Requires --yes.

    This is visible to everyone in the channel. Needs `channel_write_scopes = true`
    (ChannelMessage.Send).
    """
    _dispatch(
        ctx,
        "channel.send",
        {"draft_id": draft_id, "yes": yes},
        human=format_channel_send_human,
        as_json_flag=as_json_flag,
    )


@channel.command("edit-draft", epilog=help_text.CHANNEL_EDIT_DRAFT_EPILOG)
@click.option("--team", required=True, help="Name or id of a team you belong to.")
@click.option("--channel", "channel_name", required=True, help="Channel name or id.")
@click.option("--message-id", required=True, help="Id of your post (from `channel last --json`).")
@click.option(
    "--reply-to",
    default=None,
    help="Id of the post that starts the thread, when --message-id is your reply.",
)
@click.option("--text", required=True, help="Replacement body; use ASCII hyphens, not em dashes.")
@click.option(
    "--body-type",
    "body_type",
    type=click.Choice(["text", "markdown", "html"]),
    default="text",
    show_default=True,
    help="How --text is authored: text as typed, markdown rendered to HTML, html reduced.",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def channel_edit_draft_cmd(
    ctx: click.Context,
    team: str,
    channel_name: str,
    message_id: str,
    reply_to: str | None,
    text: str,
    body_type: str,
    as_json_flag: bool,
) -> None:
    """Compose a replacement body for one of your own channel posts. Changes nothing.

    Apply it with `channel edit --draft-id ... --yes`. Only your own posts: another person's
    is refused. Needs `channel_edit_scopes = true` (ChannelMessage.ReadWrite, which needs
    tenant admin consent).
    """
    _dispatch(
        ctx,
        "channel.edit-draft",
        {
            "team": team,
            "channel": channel_name,
            "message_id": message_id,
            "reply_to": reply_to,
            "text": text,
            "body_type": body_type,
        },
        human=format_channel_edit_draft_human,
        as_json_flag=as_json_flag,
    )


@channel.command("edit", epilog=help_text.CHANNEL_EDIT_EPILOG)
@click.option("--draft-id", required=True, help="Draft id from `channel edit-draft`.")
@click.option("--yes", is_flag=True, help="Confirm the edit (required).")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def channel_edit_cmd(ctx: click.Context, draft_id: str, yes: bool, as_json_flag: bool) -> None:
    """Replace the body of one of your own channel posts. Requires --yes.

    Everyone who can read the channel sees the edited post. Needs
    `channel_edit_scopes = true` (ChannelMessage.ReadWrite).
    """
    _dispatch(
        ctx,
        "channel.edit",
        {"draft_id": draft_id, "yes": yes},
        human=format_channel_edit_human,
        as_json_flag=as_json_flag,
    )


@channel.command("delete", epilog=help_text.CHANNEL_DELETE_EPILOG)
@click.option("--team", required=True, help="Name or id of a team you belong to.")
@click.option("--channel", "channel_name", required=True, help="Channel name or id.")
@click.option("--message-id", required=True, help="Id of your post (from `channel last --json`).")
@click.option(
    "--reply-to",
    default=None,
    help="Id of the post that starts the thread, when --message-id is your reply.",
)
@click.option(
    "--expected-text",
    required=True,
    help="The post's current body text, exactly (e.g. from `channel last`); proves it was read.",
)
@click.option("--yes", is_flag=True, help="Confirm the soft-delete (required).")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def channel_delete_cmd(
    ctx: click.Context,
    team: str,
    channel_name: str,
    message_id: str,
    reply_to: str | None,
    expected_text: str,
    yes: bool,
    as_json_flag: bool,
) -> None:
    """Soft-delete one of your own channel posts. Requires --yes.

    --expected-text must match the post's current body exactly; a mismatch is refused rather
    than deleting the wrong post. Another person's post is refused before any call. Needs
    `channel_edit_scopes = true` (ChannelMessage.ReadWrite).
    """
    _dispatch(
        ctx,
        "channel.delete",
        {
            "team": team,
            "channel": channel_name,
            "message_id": message_id,
            "reply_to": reply_to,
            "expected_text": expected_text,
            "yes": yes,
        },
        human=format_channel_delete_human,
        as_json_flag=as_json_flag,
    )


@channel.command("react", epilog=help_text.CHANNEL_REACT_EPILOG)
@click.option("--team", required=True, help="Name or id of a team you belong to.")
@click.option("--channel", "channel_name", required=True, help="Channel name or id.")
@click.option("--message-id", required=True, help="Id of the post (from `channel last --json`).")
@click.option(
    "--reply-to",
    default=None,
    help="Id of the post that starts the thread, when --message-id is a reply.",
)
@click.option(
    "--reaction",
    required=True,
    help=(
        "angry, done, eyes, heart, laugh, like, party, sad, surprised or thanks "
        "(or the emoji itself)."
    ),
)
@click.option(
    "--expected-text",
    required=True,
    help="The message's current body text, exactly (from a fresh read; empty if it has none).",
)
@click.option("--remove", is_flag=True, help="Take the reaction back instead of setting it.")
@click.option("--yes", is_flag=True, help="Confirm the reaction (required).")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def channel_react_cmd(
    ctx: click.Context,
    team: str,
    channel_name: str,
    message_id: str,
    reply_to: str | None,
    reaction: str,
    expected_text: str,
    remove: bool,
    yes: bool,
    as_json_flag: bool,
) -> None:
    """React to a channel post or reply, or take your reaction back. Requires --yes.

    Anyone in the channel can see the reaction, and the author may be notified. The message is
    read first, so a wrong id or a deleted message fails before anything is sent. Needs
    `channel_write_scopes = true`.
    """
    _dispatch(
        ctx,
        "channel.react",
        {
            "team": team,
            "channel": channel_name,
            "message_id": message_id,
            "reply_to": reply_to,
            "reaction": reaction,
            "expected_text": expected_text,
            "remove": remove,
            "yes": yes,
        },
        human=format_channel_react_human,
        as_json_flag=as_json_flag,
    )


@channel.command("last", epilog=help_text.CHANNEL_LAST_EPILOG)
@click.option("--team", required=True, help="Name or id of a team you belong to.")
@click.option("--channel", "channel_name", required=True, help="Channel name or id.")
@click.option("--n", "n", default=5, show_default=True, type=int, help="How many posts to show.")
@click.option("--replies", is_flag=True, help="Include each post's thread replies.")
@click.option(
    "--before",
    default=None,
    help="Cursor: only posts older than the `next_before` of an earlier call.",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def channel_last_cmd(
    ctx: click.Context,
    team: str,
    channel_name: str,
    n: int,
    replies: bool,
    before: str | None,
    as_json_flag: bool,
) -> None:
    """Show the latest posts of one channel, newest first."""
    _dispatch(
        ctx,
        "channel.last",
        {"team": team, "channel": channel_name, "n": n, "replies": replies, "before": before},
        human=format_channel_last_human,
        as_json_flag=as_json_flag,
    )


@channel.command("watch", epilog=help_text.CHANNEL_WATCH_EPILOG)
@click.option("--team", required=True, help="Name or id of a team you belong to.")
@click.option("--channel", "channel_name", required=True, help="Channel name or id.")
@click.option(
    "--since",
    default=None,
    help="Cursor of an earlier watch; default: only posts after the watch starts.",
)
@click.option(
    "--timeout", default=300, show_default=True, type=int, help="Seconds to wait (max 86400)."
)
@click.option(
    "--interval", default=10, show_default=True, type=int, help="Seconds between polls (2-300)."
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def channel_watch_cmd(
    ctx: click.Context,
    team: str,
    channel_name: str,
    since: str | None,
    timeout: int,
    interval: int,
    as_json_flag: bool,
) -> None:
    """Wait for a new post in one channel; exit 6 when none arrives before --timeout."""
    _dispatch_soft(
        ctx,
        "channel.watch",
        {
            "team": team,
            "channel": channel_name,
            "since": since,
            "timeout": timeout,
            "interval": interval,
        },
        human=format_channel_watch_human,
        as_json_flag=as_json_flag,
        is_failure=lambda payload: bool(payload.get("timed_out")),
        fail_exit=EXIT_WATCH_TIMEOUT,
    )


@channel.command("thread", epilog=help_text.CHANNEL_THREAD_EPILOG)
@click.option("--team", required=True, help="Name or id of a team you belong to.")
@click.option("--channel", "channel_name", required=True, help="Channel name or id.")
@click.option("--message-id", required=True, help="Id of the post that starts the thread.")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def channel_thread_cmd(
    ctx: click.Context,
    team: str,
    channel_name: str,
    message_id: str,
    as_json_flag: bool,
) -> None:
    """Show one post with all of its replies, in order."""
    _dispatch(
        ctx,
        "channel.thread",
        {"team": team, "channel": channel_name, "message_id": message_id},
        human=format_channel_thread_human,
        as_json_flag=as_json_flag,
    )


@channel.group(
    "attachments", invoke_without_command=True, epilog=help_text.CHANNEL_ATTACHMENTS_EPILOG
)
@click.option("--team", default=None, help="Name or id of a team you belong to.")
@click.option("--channel", "channel_name", default=None, help="Channel name or id.")
@click.option("--message-id", default=None, help="Id of the post (from `channel last --json`).")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def channel_attachments_cmd(
    ctx: click.Context,
    team: str | None,
    channel_name: str | None,
    message_id: str | None,
    as_json_flag: bool,
) -> None:
    """List the file attachments of one channel post (the default action here).

    Use the `download` subcommand to fetch the bytes.
    """
    if ctx.invoked_subcommand is not None:
        _as_json(ctx, as_json_flag)  # `channel attachments --json download ...` keeps its flag
        return
    if not (team and channel_name and message_id):
        raise click.UsageError("--team, --channel and --message-id are required")
    _dispatch(
        ctx,
        "channel.attachments",
        {"team": team, "channel": channel_name, "message_id": message_id},
        human=format_channel_attachments_human,
        as_json_flag=as_json_flag,
    )


@channel_attachments_cmd.command("download", epilog=help_text.CHANNEL_ATTACHMENTS_DOWNLOAD_EPILOG)
@click.option("--team", required=True, help="Name or id of a team you belong to.")
@click.option("--channel", "channel_name", required=True, help="Channel name or id.")
@click.option("--message-id", required=True, help="Id of the post (from `channel last --json`).")
@click.option("--attachment-id", default=None, help="Attachment id (omit with --all).")
@click.option("--all", "download_all", is_flag=True, help="Download every downloadable file.")
@click.option("--out", required=True, type=click.Path(), help="Output file or directory.")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def channel_attachments_download_cmd(
    ctx: click.Context,
    team: str,
    channel_name: str,
    message_id: str,
    attachment_id: str | None,
    download_all: bool,
    out: str,
    as_json_flag: bool,
) -> None:
    """Download one (--attachment-id) or all (--all) files from a channel post.

    Needs `files_scopes` as well as the channel read scopes. --out is a file path for one
    attachment, or a directory with --all.
    """
    _dispatch(
        ctx,
        "channel.attachments.download",
        {
            "all": download_all,
            "attachment_id": attachment_id,
            "channel": channel_name,
            "message_id": message_id,
            "out": out,
            "team": team,
        },
        human=format_channel_attachments_download_human,
        as_json_flag=as_json_flag,
    )


@channel.group("files", epilog=help_text.CHANNEL_FILES_EPILOG)
def channel_files_group() -> None:
    """List and create folders in the Files of a Teams channel.

    Needs `channel_files_scopes = true` (Files.ReadWrite.All, which may need tenant admin
    consent, depending on tenant policy).
    """


@channel_files_group.command("list", epilog=help_text.CHANNEL_FILES_LIST_EPILOG)
@click.option("--team", required=True, help="Name or id of a team you belong to.")
@click.option("--channel", "channel_name", required=True, help="Channel name or id.")
@click.option("--path", default=None, help="Folder under the channel's root; default the root.")
@click.option("--drive-id", default=None, help="A known drive id (must be the channel's own).")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def channel_files_list_cmd(
    ctx: click.Context,
    team: str,
    channel_name: str,
    path: str | None,
    drive_id: str | None,
    as_json_flag: bool,
) -> None:
    """List the files and folders directly under --path in a channel's Files."""
    _dispatch(
        ctx,
        "channel.files.list",
        {"team": team, "channel": channel_name, "path": path, "drive_id": drive_id},
        human=format_channel_files_list_human,
        as_json_flag=as_json_flag,
    )


@channel_files_group.command("mkdir", epilog=help_text.CHANNEL_FILES_MKDIR_EPILOG)
@click.option("--team", required=True, help="Name or id of a team you belong to.")
@click.option("--channel", "channel_name", required=True, help="Channel name or id.")
@click.option("--path", required=True, help="Folder to create; its parent must already exist.")
@click.option("--drive-id", default=None, help="A known drive id (must be the channel's own).")
@click.option("--yes", is_flag=True, help="Confirm: this changes a space shared with the channel.")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def channel_files_mkdir_cmd(
    ctx: click.Context,
    team: str,
    channel_name: str,
    path: str,
    drive_id: str | None,
    yes: bool,
    as_json_flag: bool,
) -> None:
    """Create one folder in a channel's Files and report who can see it.

    An existing name is refused and nothing is replaced. Members of the channel can edit and
    delete each other's files in the folder.
    """
    _dispatch(
        ctx,
        "channel.files.mkdir",
        {
            "team": team,
            "channel": channel_name,
            "path": path,
            "drive_id": drive_id,
            "yes": yes,
        },
        human=format_channel_files_mkdir_human,
        as_json_flag=as_json_flag,
    )


_TEAM_OPT = click.option("--team", required=True, help="Name or id of a team you belong to.")
_CHANNEL_OPT = click.option("--channel", "channel_name", required=True, help="Channel name or id.")
_USER_OPT = click.option(
    "--user",
    required=True,
    help="User id or sign-in name (UPN); remove and set-role also match a member's email.",
)
_DRY_RUN_OPT = click.option(
    "--dry-run", "dry_run", is_flag=True, help="Say what would change; change nothing."
)
_YES_OPT = click.option(
    "--yes", is_flag=True, help="Confirm the change (not needed with --dry-run)."
)
_JSON_OPT = click.option(
    "--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout."
)


@channel.command("create", epilog=help_text.CHANNEL_CREATE_EPILOG)
@_TEAM_OPT
@click.option("--name", required=True, help="Display name of the new channel.")
@click.option("--description", default=None, help="Optional description.")
@click.option(
    "--kind",
    type=click.Choice(["standard", "private"]),
    default="standard",
    show_default=True,
    help="A private channel has its own member list.",
)
@click.option("--owner", default=None, help="Private only: owner's user id or UPN (default: you).")
@_DRY_RUN_OPT
@_YES_OPT
@_JSON_OPT
@click.pass_context
def channel_create_cmd(
    ctx: click.Context,
    team: str,
    name: str,
    description: str | None,
    kind: str,
    owner: str | None,
    dry_run: bool,
    yes: bool,
    as_json_flag: bool,
) -> None:
    """Create a channel in a team (needs channel_manage_scopes = true)."""
    _dispatch(
        ctx,
        "channel.create",
        {
            "team": team,
            "name": name,
            "description": description,
            "kind": kind,
            "owner": owner,
            "dry_run": dry_run,
            "yes": yes,
        },
        human=format_channel_create_human,
        as_json_flag=as_json_flag,
    )


@channel.group("members", epilog=help_text.CHANNEL_MEMBERS_EPILOG)
def channel_members_group() -> None:
    """List the members of a channel, add or remove one, or change a role.

    Needs `channel_manage_scopes = true` (Channel.Create, ChannelMember.ReadWrite.All and
    TeamMember.Read.All, which may need tenant admin consent).
    """


@channel_members_group.command("list", epilog=help_text.CHANNEL_MEMBERS_LIST_EPILOG)
@_TEAM_OPT
@_CHANNEL_OPT
@_JSON_OPT
@click.pass_context
def channel_members_list_cmd(
    ctx: click.Context, team: str, channel_name: str, as_json_flag: bool
) -> None:
    """List a channel's members with their roles."""
    _dispatch(
        ctx,
        "channel.members.list",
        {"team": team, "channel": channel_name},
        human=format_members_human,
        as_json_flag=as_json_flag,
    )


@channel_members_group.command("add", epilog=help_text.CHANNEL_MEMBERS_ADD_EPILOG)
@_TEAM_OPT
@_CHANNEL_OPT
@_USER_OPT
@click.option(
    "--role",
    type=click.Choice(["member", "owner"]),
    default="member",
    show_default=True,
    help="Role to give the person.",
)
@_DRY_RUN_OPT
@_YES_OPT
@_JSON_OPT
@click.pass_context
def channel_members_add_cmd(
    ctx: click.Context,
    team: str,
    channel_name: str,
    user: str,
    role: str,
    dry_run: bool,
    yes: bool,
    as_json_flag: bool,
) -> None:
    """Add a person to a channel (a guest must already be in the team)."""
    _dispatch(
        ctx,
        "channel.members.add",
        {
            "team": team,
            "channel": channel_name,
            "user": user,
            "role": role,
            "dry_run": dry_run,
            "yes": yes,
        },
        human=format_member_change_human,
        as_json_flag=as_json_flag,
    )


@channel_members_group.command("remove", epilog=help_text.CHANNEL_MEMBERS_REMOVE_EPILOG)
@_TEAM_OPT
@_CHANNEL_OPT
@_USER_OPT
@_DRY_RUN_OPT
@_YES_OPT
@_JSON_OPT
@click.pass_context
def channel_members_remove_cmd(
    ctx: click.Context,
    team: str,
    channel_name: str,
    user: str,
    dry_run: bool,
    yes: bool,
    as_json_flag: bool,
) -> None:
    """Remove a member from a channel."""
    _dispatch(
        ctx,
        "channel.members.remove",
        {"team": team, "channel": channel_name, "user": user, "dry_run": dry_run, "yes": yes},
        human=format_member_change_human,
        as_json_flag=as_json_flag,
    )


@channel_members_group.command("set-role", epilog=help_text.CHANNEL_MEMBERS_SET_ROLE_EPILOG)
@_TEAM_OPT
@_CHANNEL_OPT
@_USER_OPT
@click.option("--role", type=click.Choice(["member", "owner"]), required=True, help="The new role.")
@_DRY_RUN_OPT
@_YES_OPT
@_JSON_OPT
@click.pass_context
def channel_members_set_role_cmd(
    ctx: click.Context,
    team: str,
    channel_name: str,
    user: str,
    role: str,
    dry_run: bool,
    yes: bool,
    as_json_flag: bool,
) -> None:
    """Make a channel member an owner or a plain member."""
    _dispatch(
        ctx,
        "channel.members.set-role",
        {
            "team": team,
            "channel": channel_name,
            "user": user,
            "role": role,
            "dry_run": dry_run,
            "yes": yes,
        },
        human=format_member_change_human,
        as_json_flag=as_json_flag,
    )


@team.group("members", epilog=help_text.TEAM_MEMBERS_EPILOG)
def team_members_group() -> None:
    """Read a team's own members (needs channel_manage_scopes = true)."""


@team_members_group.command("list", epilog=help_text.TEAM_MEMBERS_LIST_EPILOG)
@_TEAM_OPT
@_JSON_OPT
@click.pass_context
def team_members_list_cmd(ctx: click.Context, team: str, as_json_flag: bool) -> None:
    """List a team's members with their roles; guests are marked `guest`."""
    _dispatch(
        ctx,
        "team.members.list",
        {"team": team},
        human=format_members_human,
        as_json_flag=as_json_flag,
    )


@main.group(epilog=help_text.CHAT_EPILOG)
def chat() -> None:
    """Read Teams 1:1 chats, and draft/send, edit, or delete your messages.

    Reads (find / last / attachments) work with the base scope set. Writes
    (draft / send / edit-draft / edit / delete) need `wo1162425_scopes = true`.
    Sending and editing are compose/emit pairs (`chat draft` -> `chat send
    --draft-id ... --yes`, `chat edit-draft` -> `chat edit --draft-id ... --yes`);
    deleting requires `--expected-text` proving you already read the message.
    When a display name is ambiguous, pass --chat-id from `chat find`.
    """


@chat.group("attachments", invoke_without_command=True, epilog=help_text.CHAT_ATTACHMENTS_EPILOG)
@click.option("--chat-id", default=None, help="Chat id (exactly one of --chat-id or --with).")
@click.option("--with", "with_name", default=None, help="Display-name substring.")
@click.option("--message-id", default=None, help="Message id (exactly one of this or --latest).")
@click.option("--latest", is_flag=True, help="Use the newest message that has attachments.")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def chat_attachments_cmd(
    ctx: click.Context,
    chat_id: str | None,
    with_name: str | None,
    message_id: str | None,
    latest: bool,
    as_json_flag: bool,
) -> None:
    """List file attachments on a chat message (the default action here).

    Pass exactly one of --chat-id / --with, and one of --message-id / --latest.
    Use the `download` subcommand to fetch bytes.
    """
    if ctx.invoked_subcommand is not None:
        return
    _dispatch(
        ctx,
        "chat.attachments",
        {"chat_id": chat_id, "latest": latest, "message_id": message_id, "with": with_name},
        human=format_chat_attachments_human,
        as_json_flag=as_json_flag,
    )


@chat_attachments_cmd.command("download", epilog=help_text.CHAT_ATTACHMENTS_DOWNLOAD_EPILOG)
@click.option("--chat-id", default=None, help="Chat id (exactly one of --chat-id or --with).")
@click.option("--with", "with_name", default=None, help="Display-name substring.")
@click.option("--message-id", default=None, help="Message id (exactly one of this or --latest).")
@click.option("--latest", is_flag=True, help="Use the newest message that has attachments.")
@click.option("--attachment-id", default=None, help="Attachment id (omit with --all).")
@click.option("--all", "download_all", is_flag=True, help="Download every downloadable file.")
@click.option("--out", required=True, type=click.Path(), help="Output file or directory.")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def chat_attachments_download_cmd(
    ctx: click.Context,
    chat_id: str | None,
    with_name: str | None,
    message_id: str | None,
    latest: bool,
    attachment_id: str | None,
    download_all: bool,
    out: str,
    as_json_flag: bool,
) -> None:
    """Download one (--attachment-id) or all (--all) files from a chat message.

    Needs the `files_scopes` opt-in. Without it, download exits 4
    (missing_scope) with a share URL to open in Teams. --out is a file path for
    one attachment, or a directory with --all.
    """
    _dispatch(
        ctx,
        "chat.attachments.download",
        {
            "attachment_id": attachment_id,
            "chat_id": chat_id,
            "all": download_all,
            "latest": latest,
            "message_id": message_id,
            "out": out,
            "with": with_name,
        },
        human=format_chat_attachments_download_human,
        as_json_flag=as_json_flag,
    )


@chat.command("delete", epilog=help_text.CHAT_DELETE_EPILOG)
@click.option("--chat-id", required=True, help="Teams chat id (from `chat find`).")
@click.option("--message-id", required=True, help="Chat message id to delete (yours).")
@click.option(
    "--expected-text",
    required=True,
    help="The message's current body text, exactly (e.g. from `chat last`); proves it was read.",
)
@click.option("--yes", is_flag=True, help="Confirm soft-delete (required).")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def chat_delete_cmd(
    ctx: click.Context,
    chat_id: str,
    message_id: str,
    expected_text: str,
    yes: bool,
    as_json_flag: bool,
) -> None:
    """Soft-delete one of your chat messages. Requires --yes.

    `--expected-text` must match the message's current body exactly - re-read
    it with `chat last` first; a mismatch is refused rather than deleting the
    wrong message. Every participant sees the message disappear.
    Needs `wo1162425_scopes = true` (Chat.ReadWrite).
    """
    _dispatch(
        ctx,
        "chat.delete",
        {
            "chat_id": chat_id,
            "message_id": message_id,
            "expected_text": expected_text,
            "yes": yes,
        },
        human=format_chat_delete_human,
        as_json_flag=as_json_flag,
    )


@chat.command("react", epilog=help_text.CHAT_REACT_EPILOG)
@click.option("--chat-id", required=True, help="Teams chat id (from `chat find`).")
@click.option("--message-id", required=True, help="Chat message id to react to.")
@click.option(
    "--reaction",
    required=True,
    help=(
        "angry, done, eyes, heart, laugh, like, party, sad, surprised or thanks "
        "(or the emoji itself)."
    ),
)
@click.option(
    "--expected-text",
    required=True,
    help="The message's current body text, exactly (from a fresh read; empty if it has none).",
)
@click.option("--remove", is_flag=True, help="Take the reaction back instead of setting it.")
@click.option("--yes", is_flag=True, help="Confirm the reaction (required).")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def chat_react_cmd(
    ctx: click.Context,
    chat_id: str,
    message_id: str,
    reaction: str,
    expected_text: str,
    remove: bool,
    yes: bool,
    as_json_flag: bool,
) -> None:
    """React to a chat message, or take your reaction back. Requires --yes.

    The other people in the chat see the reaction and the author may be notified. The message is
    read first, so a wrong id or a deleted message fails before anything is sent. Needs
    `wo1162425_scopes = true` (Chat.ReadWrite).
    """
    _dispatch(
        ctx,
        "chat.react",
        {
            "chat_id": chat_id,
            "message_id": message_id,
            "reaction": reaction,
            "expected_text": expected_text,
            "remove": remove,
            "yes": yes,
        },
        human=format_chat_react_human,
        as_json_flag=as_json_flag,
    )


@chat.command("draft", epilog=help_text.CHAT_DRAFT_EPILOG)
@click.option(
    "--with",
    "with_names",
    multiple=True,
    help=(
        "Display name or email of the recipient; with no existing chat, the person is "
        "looked up and `chat send` creates it (exclusive with --chat-id). Repeat it to "
        "start a group chat with several people (Microsoft Teams only)."
    ),
)
@click.option(
    "--topic",
    default=None,
    help="Name of the new group chat (only with two or more --with; at most 250 characters).",
)
@click.option(
    "--attach",
    "attach",
    multiple=True,
    type=click.Path(dir_okay=False, path_type=str),
    help=(
        "Local file to attach (repeat for several, at most 10; Microsoft Teams only). Uploaded to "
        "your OneDrive and shared read-only with the chat's members when `chat send` runs."
    ),
)
@click.option(
    "--chat-id",
    "chat_id",
    default=None,
    help="Explicit chat id from `chat find` (exclusive with --with).",
)
@click.option(
    "--user-id",
    "user_id",
    default=None,
    help=(
        "Directory object id of the person (Microsoft Teams only; exclusive with --with, "
        "--chat-id and --topic). For a guest the name search cannot find: take the id from "
        "`team members list`. Needs directory_scopes."
    ),
)
@click.option("--text", required=True, help="Message body; use ASCII hyphens, not em dashes.")
@click.option(
    "--body-type",
    "body_type",
    type=click.Choice(["text", "markdown", "html"]),
    default="text",
    show_default=True,
    help=(
        "Microsoft (Teams) only; Google Chat accepts text only. How --text is authored: "
        "text is sent as typed; markdown is rendered to HTML; "
        "html is reduced to what Teams supports. A structured text body is refused."
    ),
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def chat_draft_cmd(
    ctx: click.Context,
    with_names: tuple[str, ...],
    topic: str | None,
    attach: tuple[str, ...],
    chat_id: str | None,
    user_id: str | None,
    text: str,
    body_type: str,
    as_json_flag: bool,
) -> None:
    """Compose a chat message locally (by --with name, --chat-id or --user-id). Does not send.

    Send it with `chat send --draft-id ... --yes`. No one is notified by this
    step. Needs `wo1162425_scopes = true`. If --with is ambiguous, use
    --chat-id from `chat find`. Two or more --with start a group chat: nothing is
    created until `chat send`.
    """
    _dispatch(
        ctx,
        "chat.draft",
        {
            "with": with_names or None,
            "topic": topic,
            "attach": attach or None,
            "chat_id": chat_id,
            "user_id": user_id,
            "text": text,
            "body_type": body_type,
        },
        human=format_chat_draft_human,
        as_json_flag=as_json_flag,
    )


@chat.command("edit", epilog=help_text.CHAT_EDIT_EPILOG)
@click.option("--draft-id", required=True, help="Draft id from `chat edit-draft`.")
@click.option("--yes", is_flag=True, help="Confirm edit (required).")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def chat_edit_cmd(
    ctx: click.Context,
    draft_id: str,
    yes: bool,
    as_json_flag: bool,
) -> None:
    """Replace one of your chat message bodies in place. Requires --yes.

    Prepare the replacement text first with `chat edit-draft`. Other people
    have already read the message. Needs `wo1162425_scopes = true`
    (Chat.ReadWrite).
    """
    _dispatch(
        ctx,
        "chat.edit",
        {"draft_id": draft_id, "yes": yes},
        human=format_edit_human,
        as_json_flag=as_json_flag,
    )


@chat.command("edit-draft", epilog=help_text.CHAT_EDIT_DRAFT_EPILOG)
@click.option("--chat-id", required=True, help="Teams chat id (from `chat find`).")
@click.option("--message-id", required=True, help="Chat message id to edit (yours).")
@click.option("--text", required=True, help="Replacement body; use ASCII hyphens, not em dashes.")
@click.option(
    "--body-type",
    "body_type",
    type=click.Choice(["text", "markdown", "html"]),
    default="text",
    show_default=True,
    help=(
        "Microsoft (Teams) only; Google Chat accepts text only. How --text is authored: "
        "text is sent as typed; markdown is rendered to HTML; "
        "html is reduced to what Teams supports. A structured text body is refused."
    ),
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def chat_edit_draft_cmd(
    ctx: click.Context,
    chat_id: str,
    message_id: str,
    text: str,
    body_type: str,
    as_json_flag: bool,
) -> None:
    """Compose a replacement chat-message body locally. Does not edit yet.

    Emit it with `chat edit --draft-id ... --yes`. No one is notified by this
    step.
    """
    _dispatch(
        ctx,
        "chat.edit-draft",
        {"chat_id": chat_id, "message_id": message_id, "text": text, "body_type": body_type},
        human=format_chat_edit_draft_human,
        as_json_flag=as_json_flag,
    )


@chat.command("find", epilog=help_text.CHAT_FIND_EPILOG)
@click.option(
    "--with",
    "with_name",
    required=True,
    help=(
        "Display-name substring to match members; on Microsoft Teams an exact email or "
        "object id also matches."
    ),
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def chat_find_cmd(ctx: click.Context, with_name: str, as_json_flag: bool) -> None:
    """List chats whose members match a display-name substring, an exact email or object id.

    Use it to get a --chat-id when a name matches more than one chat.
    """
    _dispatch(
        ctx, "chat.find", {"with": with_name}, human=format_find_human, as_json_flag=as_json_flag
    )


@chat.command("last", epilog=help_text.CHAT_LAST_EPILOG)
@click.option(
    "--with",
    "with_name",
    default=None,
    help="Display-name substring to match a chat (exclusive with --chat-id).",
)
@click.option(
    "--chat-id",
    "chat_id",
    default=None,
    help="Explicit chat id from `chat find` (exclusive with --with).",
)
@click.option(
    "--contains",
    "contains",
    default=None,
    help="Case-insensitive substring filter over message bodies (local scan, max 500).",
)
@click.option("--n", "n", default=3, show_default=True, type=int, help="How many messages to show.")
@click.option(
    "--allow-partial",
    "allow_partial",
    is_flag=True,
    help="Accept a unique --with match although some chats could not be checked (reads only).",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def chat_last_cmd(
    ctx: click.Context,
    with_name: str | None,
    chat_id: str | None,
    contains: str | None,
    n: int,
    allow_partial: bool,
    as_json_flag: bool,
) -> None:
    """Show the last N messages from one chat (by --with name or --chat-id).

    Exit 5 (not_found) means no chat matched --with among the chats that could be
    checked: when the result says partial, some could not be, so check it before
    concluding no such chat exists. An ambiguous --with is exit 2 (usage_error)
    listing the candidate ids - pass one back as --chat-id.
    """
    _dispatch_soft(
        ctx,
        "chat.last",
        {
            "with": with_name,
            "chat_id": chat_id,
            "contains": contains,
            "n": n,
            "allow_partial": allow_partial,
        },
        human=format_last_human,
        as_json_flag=as_json_flag,
        is_failure=lambda payload: payload.get("chat") is None,
        fail_exit=EXIT_NOT_FOUND,
    )


@chat.command("watch", epilog=help_text.CHAT_WATCH_EPILOG)
@click.option(
    "--with",
    "with_name",
    default=None,
    help="Display-name substring to match a chat (exclusive with --chat-id).",
)
@click.option(
    "--chat-id",
    "chat_id",
    default=None,
    help="Explicit chat id from `chat find` (exclusive with --with).",
)
@click.option(
    "--since",
    default=None,
    help="Cursor of an earlier watch; default: only messages after the watch starts.",
)
@click.option(
    "--timeout", default=300, show_default=True, type=int, help="Seconds to wait (max 86400)."
)
@click.option(
    "--interval", default=10, show_default=True, type=int, help="Seconds between polls (2-300)."
)
@click.option(
    "--allow-partial",
    "allow_partial",
    is_flag=True,
    help="Accept a unique --with match although some chats could not be checked.",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def chat_watch_cmd(
    ctx: click.Context,
    with_name: str | None,
    chat_id: str | None,
    since: str | None,
    timeout: int,
    interval: int,
    allow_partial: bool,
    as_json_flag: bool,
) -> None:
    """Wait for a new message in one chat; exit 6 when none arrives before --timeout."""
    _dispatch_soft(
        ctx,
        "chat.watch",
        {
            "with": with_name,
            "chat_id": chat_id,
            "since": since,
            "timeout": timeout,
            "interval": interval,
            "allow_partial": allow_partial,
        },
        human=format_chat_watch_human,
        as_json_flag=as_json_flag,
        is_failure=lambda payload: payload.get("chat") is None or bool(payload.get("timed_out")),
        fail_exit=lambda payload: (
            EXIT_WATCH_TIMEOUT if payload.get("timed_out") else EXIT_NOT_FOUND
        ),
    )


@chat.command("send", epilog=help_text.CHAT_SEND_EPILOG)
@click.option("--draft-id", required=True, help="Draft id from `chat draft`.")
@click.option("--yes", is_flag=True, help="Confirm send (required).")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def chat_send_cmd(
    ctx: click.Context,
    draft_id: str,
    yes: bool,
    as_json_flag: bool,
) -> None:
    """Send a message composed by `chat draft`. Requires --yes.

    This messages a real person. Needs `wo1162425_scopes = true`
    (Chat.ReadWrite).
    """
    _dispatch(
        ctx,
        "chat.send",
        {"draft_id": draft_id, "yes": yes},
        human=format_send_human,
        as_json_flag=as_json_flag,
    )


@main.group(epilog=help_text.MAIL_EPILOG)
def mail() -> None:
    """Read mail, and draft replies, forwards, and new messages.

    Every drafting verb stays in your mailbox until `mail send-draft --yes` -
    that is the only step that delivers mail. `--from` / `--subject` filter
    locally over a newest-first scan (max 500); `--search` is Graph server-side
    and cannot be combined with those filters.
    """


@mail.command("inbox", epilog=help_text.MAIL_INBOX_EPILOG)
@click.option(
    "--from", "sender", default=None, help="Sender name or address substring (local filter)."
)
@click.option("--subject", default=None, help="Subject substring (local filter).")
@click.option(
    "--search",
    default=None,
    help=(
        "Graph $search term (inbox only); excludes --from / --subject / --since / "
        "--importance / --has-attachments."
    ),
)
@click.option(
    "--since",
    default=None,
    help="Only messages at or after this local time: YYYY-MM-DD, 'YYYY-MM-DD HH:MM' or ...THH:MM.",
)
@click.option(
    "--until",
    default=None,
    help="Only messages strictly before this local time (same forms as --since).",
)
@click.option("--unread", is_flag=True, help="Only unread messages.")
@click.option(
    "--importance",
    default=None,
    type=click.Choice(MAIL_IMPORTANCE_VALUES, case_sensitive=False),
    help="Only messages at this importance (server-side).",
)
@click.option(
    "--has-attachments",
    "has_attachments",
    is_flag=True,
    help="Only messages with a file attachment (server-side).",
)
@click.option("--top", default=10, show_default=True, type=int, help="Max messages to return.")
@click.option(
    "--fields",
    "fields",
    multiple=True,
    default=(),
    help=(
        "Restrict each item to only these fields (for example id,subject,to,cc); repeatable "
        "or comma-separated."
    ),
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.option("--tz", "tz_flag", default=None, help="IANA timezone (default from config).")
@click.pass_context
def mail_inbox_cmd(
    ctx: click.Context,
    sender: str | None,
    subject: str | None,
    search: str | None,
    since: str | None,
    until: str | None,
    unread: bool,
    importance: str | None,
    has_attachments: bool,
    top: int,
    fields: tuple[str, ...],
    as_json_flag: bool,
    tz_flag: str | None,
) -> None:
    """List recent inbox messages, with optional filters or full-text search.

    `--from` / `--subject` match locally over a newest-first scan capped at 500
    (the payload then reports `complete: false`). `--importance` /
    `--has-attachments` filter server-side and compose with the sort.
    `--search` runs on Graph scoped to the inbox and cannot combine with the
    substring, date, importance, or attachment filters. Use `mail search` to
    search the whole mailbox.
    """
    _dispatch(
        ctx,
        "mail.inbox",
        {
            "from": sender,
            "subject": subject,
            "search": search,
            "since": since,
            "until": until,
            "unread": unread,
            "importance": importance,
            "has_attachments": has_attachments,
            "top": top,
            "fields": list(fields),
            "tz": _tz_name(ctx, tz_flag),
        },
        human=format_inbox_human,
        as_json_flag=as_json_flag,
    )


@mail.command("folders", epilog=help_text.MAIL_FOLDERS_EPILOG)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def mail_folders_cmd(ctx: click.Context, as_json_flag: bool) -> None:
    """List mail folders with their ids and message counts.

    Graph's totals can lag - do not treat `total: 0` as proof a folder is
    empty; confirm with `mail list --folder <name>`.
    """
    _dispatch(ctx, "mail.folders", {}, human=format_folders_human, as_json_flag=as_json_flag)


@mail.command("get", epilog=help_text.MAIL_GET_EPILOG)
@click.option("--id", "message_id", required=True, help="Message id (from a listing).")
@click.option(
    "--body-type",
    default="text",
    show_default=True,
    type=click.Choice(["html", "text"]),
    help="Body format to request from Graph; html keeps the markup.",
)
@click.option(
    "--headers",
    "headers",
    multiple=True,
    default=(),
    help=(
        "Include raw headers: `all`, or names such as Date,Message-Id (repeatable or "
        "comma-separated). Off by default: they run 50-70 KB."
    ),
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def mail_get_cmd(
    ctx: click.Context,
    message_id: str,
    body_type: str,
    headers: tuple[str, ...],
    as_json_flag: bool,
) -> None:
    """Read one message in full: participants, timestamps, body, attachments.

    Prefer this over listing and filtering client-side once you have the id.
    """
    _dispatch(
        ctx,
        "mail.get",
        {"id": message_id, "body_type": body_type, "headers": list(headers)},
        human=format_mail_get_human,
        as_json_flag=as_json_flag,
    )


@mail.command("search", epilog=help_text.MAIL_SEARCH_EPILOG)
@click.option("--query", "query", required=True, help="Search term (Graph $search / Gmail q=).")
@click.option(
    "--since",
    default=None,
    help="Only messages at or after this local time: YYYY-MM-DD, 'YYYY-MM-DD HH:MM' or ...THH:MM.",
)
@click.option(
    "--until",
    default=None,
    help="Only messages strictly before this local time (same forms as --since).",
)
@click.option("--top", default=25, show_default=True, type=int, help="Max messages to return.")
@click.option(
    "--fields",
    "fields",
    multiple=True,
    default=(),
    help=(
        "Restrict each item to only these fields (for example id,subject,to,cc); repeatable "
        "or comma-separated."
    ),
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.option("--tz", "tz_flag", default=None, help="IANA timezone (default from config).")
@click.pass_context
def mail_search_cmd(
    ctx: click.Context,
    query: str,
    since: str | None,
    until: str | None,
    top: int,
    fields: tuple[str, ...],
    as_json_flag: bool,
    tz_flag: str | None,
) -> None:
    """Search the whole mailbox (every folder), relevance-ranked.

    `mail list --search` only covers one folder; this covers all of them and
    tags each hit with its `folder`. `--since` / `--until` filter the returned
    page locally ($search cannot combine with a server-side date filter).
    """
    _dispatch(
        ctx,
        "mail.search",
        {
            "query": query,
            "since": since,
            "until": until,
            "top": top,
            "fields": list(fields),
            "tz": _tz_name(ctx, tz_flag),
        },
        human=format_mail_search_human,
        as_json_flag=as_json_flag,
    )


@mail.command("thread", epilog=help_text.MAIL_THREAD_EPILOG)
@click.option("--id", "message_id", required=True, help="Any message id in the conversation.")
@click.option("--full", "full", is_flag=True, help="Include each message's body.")
@click.option(
    "--body-type",
    "body_type",
    default="text",
    show_default=True,
    type=click.Choice(["html", "text"]),
    help="Body format when --full (Microsoft converts server-side).",
)
@click.option(
    "--fields",
    "fields",
    multiple=True,
    default=(),
    help=(
        "Restrict each item to only these fields (for example id,subject,to,cc); repeatable "
        "or comma-separated."
    ),
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def mail_thread_cmd(
    ctx: click.Context,
    message_id: str,
    full: bool,
    body_type: str,
    fields: tuple[str, ...],
    as_json_flag: bool,
) -> None:
    """List every message in the conversation a message belongs to, oldest first."""
    _dispatch(
        ctx,
        "mail.thread",
        {"id": message_id, "full": full, "body_type": body_type, "fields": list(fields)},
        human=format_mail_thread_human,
        as_json_flag=as_json_flag,
    )


@mail.command("list", epilog=help_text.MAIL_LIST_EPILOG)
@click.option(
    "--folder",
    default=None,
    help=(
        f"Well-known name ({', '.join(WELL_KNOWN_MAIL_FOLDERS)}), a folder id, "
        "or a custom folder's display name (default: inbox). "
        "Google accepts only inbox, sentitems, drafts, deleteditems and junkemail; "
        "archive, outbox, a folder id and a custom name are Microsoft only."
    ),
)
@click.option(
    "--orderby",
    default=None,
    type=click.Choice(["created", "received", "sent"]),
    help=(
        "Sort field; defaults to sent for Sent Items, created for Drafts/Outbox, "
        "received otherwise."
    ),
)
@click.option(
    "--from", "sender", default=None, help="Sender name or address substring (local filter)."
)
@click.option("--subject", default=None, help="Subject substring (local filter).")
@click.option(
    "--search",
    default=None,
    help=(
        "Graph $search term (whole mailbox); excludes --from / --subject / --since / "
        "--importance / --has-attachments."
    ),
)
@click.option(
    "--since",
    default=None,
    help="Only messages at or after this local time: YYYY-MM-DD, 'YYYY-MM-DD HH:MM' or ...THH:MM.",
)
@click.option(
    "--until",
    default=None,
    help="Only messages strictly before this local time (same forms as --since).",
)
@click.option("--unread", is_flag=True, help="Only unread messages.")
@click.option(
    "--importance",
    default=None,
    type=click.Choice(MAIL_IMPORTANCE_VALUES, case_sensitive=False),
    help="Only messages at this importance (server-side).",
)
@click.option(
    "--has-attachments",
    "has_attachments",
    is_flag=True,
    help="Only messages with a file attachment (server-side).",
)
@click.option("--top", default=10, show_default=True, type=int, help="Max messages to return.")
@click.option(
    "--fields",
    "fields",
    multiple=True,
    default=(),
    help=(
        "Restrict each item to only these fields (for example id,subject,to,cc); repeatable "
        "or comma-separated."
    ),
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.option("--tz", "tz_flag", default=None, help="IANA timezone (default from config).")
@click.pass_context
def mail_list_cmd(
    ctx: click.Context,
    folder: str | None,
    orderby: str | None,
    sender: str | None,
    subject: str | None,
    search: str | None,
    since: str | None,
    until: str | None,
    unread: bool,
    importance: str | None,
    has_attachments: bool,
    top: int,
    fields: tuple[str, ...],
    as_json_flag: bool,
    tz_flag: str | None,
) -> None:
    """List recent messages from any mail folder (well-known name, id, or name).

    Sort order defaults per folder (sent for Sent Items, created for
    Drafts/Outbox, received otherwise); override with `--orderby`. Same filter
    rules as `mail inbox` (`--importance` / `--has-attachments` are server-side).
    """
    _dispatch(
        ctx,
        "mail.list",
        {
            "folder": folder,
            "orderby": orderby,
            "from": sender,
            "subject": subject,
            "search": search,
            "since": since,
            "until": until,
            "unread": unread,
            "importance": importance,
            "has_attachments": has_attachments,
            "top": top,
            "fields": list(fields),
            "tz": _tz_name(ctx, tz_flag),
        },
        human=format_list_human,
        as_json_flag=as_json_flag,
    )


@mail.group("attachments", invoke_without_command=True, epilog=help_text.MAIL_ATTACHMENTS_EPILOG)
@click.option("--id", "message_id", default=None, help="Message id (from a listing).")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def mail_attachments_cmd(ctx: click.Context, message_id: str | None, as_json_flag: bool) -> None:
    """List attachments (name, size, id) on a message (the default action here).

    Use the `download` subcommand to save them.
    """
    if ctx.invoked_subcommand is not None:
        return
    as_json = _as_json(ctx, as_json_flag)
    if not message_id or not message_id.strip():
        _emit_error(
            error="usage_error",
            message="--id is required",
            as_json=as_json,
            hint="Pass --id <message-id>; get one from `blumkin mail list --json`.",
        )
        raise SystemExit(EXIT_USAGE)
    _dispatch(
        ctx,
        "mail.attachments",
        {"id": message_id},
        human=format_attachments_human,
        as_json_flag=as_json_flag,
    )


@mail_attachments_cmd.command("download", epilog=help_text.MAIL_ATTACHMENTS_DOWNLOAD_EPILOG)
@click.option("--message-id", required=True, help="Message id (from a listing).")
@click.option(
    "--attachment-id",
    default=None,
    help="Attachment id from `mail attachments --id ... --json` (omit with --all).",
)
@click.option("--all", "download_all", is_flag=True, help="Download every file attachment.")
@click.option(
    "--out",
    required=True,
    type=click.Path(),
    help="Output file (single attachment) or directory (with --all).",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def mail_attachments_download_cmd(
    ctx: click.Context,
    message_id: str,
    attachment_id: str | None,
    download_all: bool,
    out: str,
    as_json_flag: bool,
) -> None:
    """Download one (--attachment-id) or all (--all) file attachments.

    Get attachment ids from `mail attachments --id ... --json`.
    """
    _dispatch(
        ctx,
        "mail.attachments.download",
        {
            "message_id": message_id,
            "attachment_id": attachment_id,
            "all": download_all,
            "out": out,
        },
        human=format_attachments_download_human,
        as_json_flag=as_json_flag,
    )


@mail.command("export", epilog=help_text.MAIL_EXPORT_EPILOG)
@click.option("--id", "message_id", required=True, help="Message id (from a listing).")
@click.option(
    "--out",
    required=True,
    type=click.Path(path_type=Path),
    help="Folder for the PDF, text and JSON files (created if missing; not the receipts archive).",
)
@click.option(
    "--name",
    default=None,
    help="File name without extension; default is the received date and the subject.",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def mail_export_cmd(
    ctx: click.Context, message_id: str, out: Path, name: str | None, as_json_flag: bool
) -> None:
    """Render a message body to a verified PDF, with a text and a JSON file beside it.

    Meant for receipts that arrive as HTML mail with no attachment.
    """
    as_json = _as_json(ctx, as_json_flag)
    try:
        payload = asyncio.run(
            export_message(
                _workspace(),
                message_id=message_id,
                out_dir=out,
                name=name,
                browser=_load_config().browser.default,
            )
        )
    except (MailExportError, BrowserNotFoundError) as exc:
        _emit_error(error="export_failed", message=str(exc), as_json=as_json)
        raise SystemExit(EXIT_OTHER) from exc
    except Exception as exc:  # noqa: BLE001 - classify_exception owns the taxonomy
        _fail(exc, as_json=as_json)
    ok = bool(payload["check"]["ok"])
    if as_json:
        emit_json({**payload, "ok": ok})
    else:
        emit_lines(_export_lines(payload))
    raise SystemExit(EXIT_SUCCESS if ok else EXIT_OTHER)


def _run_mail_triage(
    ctx: click.Context, *, verb: str, yes: bool, as_json_flag: bool, arguments: dict[str, Any]
) -> None:
    _dispatch(
        ctx,
        f"mail.{verb}",
        {**arguments, "yes": yes},
        human=format_mail_triage_human,
        as_json_flag=as_json_flag,
    )


@mail.command("delete", epilog=help_text.MAIL_TRIAGE_EPILOG)
@click.option("--id", "message_ids", multiple=True, required=True, help="Message id (repeatable).")
@click.option("--yes", "yes", is_flag=True, help="Confirm this mailbox change.")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def mail_delete_cmd(
    ctx: click.Context, message_ids: tuple[str, ...], yes: bool, as_json_flag: bool
) -> None:
    """Move one or more messages to Deleted Items / Trash (recoverable). Requires --yes."""
    _run_mail_triage(
        ctx, verb="delete", yes=yes, as_json_flag=as_json_flag, arguments={"id": list(message_ids)}
    )


@mail.command("mark", epilog=help_text.MAIL_TRIAGE_EPILOG)
@click.option("--id", "message_ids", multiple=True, required=True, help="Message id (repeatable).")
@click.option("--read/--unread", "read", default=None, help="Mark read or unread.")
@click.option("--flag/--unflag", "flagged", default=None, help="Set or clear the follow-up flag.")
@click.option(
    "--importance",
    default=None,
    type=click.Choice(MAIL_IMPORTANCE_VALUES, case_sensitive=False),
    help="Set importance.",
)
@click.option("--yes", "yes", is_flag=True, help="Confirm this mailbox change.")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def mail_mark_cmd(
    ctx: click.Context,
    message_ids: tuple[str, ...],
    read: bool | None,
    flagged: bool | None,
    importance: str | None,
    yes: bool,
    as_json_flag: bool,
) -> None:
    """Set read/unread, the follow-up flag, and/or importance. Requires --yes."""
    _run_mail_triage(
        ctx,
        verb="mark",
        yes=yes,
        as_json_flag=as_json_flag,
        arguments={
            "id": list(message_ids),
            "read": read,
            "flag": flagged,
            "importance": importance,
        },
    )


@mail.command("move", epilog=help_text.MAIL_TRIAGE_EPILOG)
@click.option("--id", "message_ids", multiple=True, required=True, help="Message id (repeatable).")
@click.option(
    "--to",
    "to",
    required=True,
    help="Destination: a well-known name (archive, deleteditems, …), folder id, or Gmail label.",
)
@click.option("--yes", "yes", is_flag=True, help="Confirm this mailbox change.")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def mail_move_cmd(
    ctx: click.Context, message_ids: tuple[str, ...], to: str, yes: bool, as_json_flag: bool
) -> None:
    """Move one or more messages to a folder (or `archive`). Requires --yes."""
    _run_mail_triage(
        ctx,
        verb="move",
        yes=yes,
        as_json_flag=as_json_flag,
        arguments={"id": list(message_ids), "to": to},
    )


@mail.command("auto-reply", epilog=help_text.MAIL_AUTO_REPLY_EPILOG)
@click.option(
    "--on/--off",
    "enable",
    default=None,
    help="Turn the auto-reply on or off. Omit both to read the current setting.",
)
@click.option("--message", "message", default=None, help="Reply body text.")
@click.option(
    "--message-file",
    "message_file",
    default=None,
    help="Read the reply body from a file (mutually exclusive with --message).",
)
@click.option(
    "--external-message",
    "external_message",
    default=None,
    help="Separate body for senders outside your org (Microsoft only).",
)
@click.option(
    "--external",
    "external_audience",
    default=None,
    type=click.Choice(["none", "contacts", "all"], case_sensitive=False),
    help="Who outside your org gets a reply (default: all).",
)
@click.option(
    "--start",
    "start",
    type=click.DateTime(formats=["%Y-%m-%d"]),
    default=None,
    help="Schedule start date (YYYY-MM-DD).",
)
@click.option(
    "--until",
    "until",
    type=click.DateTime(formats=["%Y-%m-%d"]),
    default=None,
    help="Schedule end date (YYYY-MM-DD).",
)
@click.option("--yes", "yes", is_flag=True, help="Confirm the change (required with --on/--off).")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def mail_auto_reply_cmd(
    ctx: click.Context,
    enable: bool | None,
    message: str | None,
    message_file: str | None,
    external_message: str | None,
    external_audience: str | None,
    start: Any,
    until: Any,
    yes: bool,
    as_json_flag: bool,
) -> None:
    """Read, set, or clear the automatic-reply / vacation responder (out-of-office).

    With no flags this is a read. `--on` needs `--message` or `--message-file`
    and `--yes`; `--off` clears it and needs `--yes`. `--start` / `--until`
    schedule a window. Microsoft needs `wo1162425_scopes` (MailboxSettings.ReadWrite);
    Google needs the `gmail.settings.basic` scope.
    """
    _dispatch(
        ctx,
        "mail.auto-reply",
        {
            "on": enable is True,
            "off": enable is False,
            "message": message,
            "message_file": message_file,
            "external_message": external_message,
            "external": external_audience,
            "start": start,
            "until": until,
            "yes": yes,
        },
        human=format_mail_auto_reply_human,
        as_json_flag=as_json_flag,
    )


mail.add_command(mail_auto_reply_cmd, "oof")


@mail.command("cancel-send", epilog=help_text.MAIL_CANCEL_SEND_EPILOG)
@click.option("--id", "message_id", required=True, help="Message id (still in Outbox).")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def mail_cancel_send_cmd(ctx: click.Context, message_id: str, as_json_flag: bool) -> None:
    """Cancel a message still held in Outbox. No --yes needed - stops a send.

    Fails not_found once the deferred-delivery window has passed and Exchange
    has already delivered the message (Microsoft accounts only).
    """
    _dispatch(
        ctx,
        "mail.cancel-send",
        {"id": message_id},
        human=format_cancel_send_human,
        as_json_flag=as_json_flag,
    )


@mail.command("delete-draft", epilog=help_text.MAIL_DELETE_DRAFT_EPILOG)
@click.option("--id", "draft_id", required=True, help="Draft message id.")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def mail_delete_draft_cmd(ctx: click.Context, draft_id: str, as_json_flag: bool) -> None:
    """Permanently delete a draft. No --yes needed - nobody is notified.

    The safe way to clean up a draft you created only to inspect it.
    """
    _dispatch(
        ctx,
        "mail.delete-draft",
        {"id": draft_id},
        human=format_delete_draft_human,
        as_json_flag=as_json_flag,
    )


@mail.command("draft", epilog=help_text.MAIL_DRAFT_EPILOG)
@click.option(
    "--to",
    multiple=True,
    required=True,
    help="Recipient email (repeatable or comma-separated).",
)
@click.option(
    "--cc",
    multiple=True,
    help="CC recipient email (repeatable or comma-separated).",
)
@click.option(
    "--bcc",
    multiple=True,
    help="BCC recipient email (repeatable or comma-separated).",
)
@click.option("--subject", required=True, help="Message subject.")
@click.option(
    "--attach",
    multiple=True,
    type=click.Path(dir_okay=False, path_type=str),
    help="Attach a file, under 2 MB (repeat for several).",
)
@click.option("--body", default=None, help="Message body (mutually exclusive with --body-file).")
@click.option(
    "--body-file",
    "body_file",
    default=None,
    type=click.Path(exists=True, dir_okay=False, path_type=str),
    help="Read body from a UTF-8 file.",
)
@click.option(
    "--body-type",
    "body_type",
    default=None,
    type=click.Choice(["markdown", "text", "html"], case_sensitive=False),
    help=(
        "How --body is authored; markdown renders to HTML on the wire. "
        "Default: markdown, or text when config sets preferences.html_email = false."
    ),
)
@click.option(
    "--new-thread",
    "new_thread",
    is_flag=True,
    help=(
        "Start a deliberate new conversation: skip the check that refuses a draft that looks "
        "like a reply (use `mail reply` / `mail forward` to answer a message)."
    ),
)
@click.option(
    "--no-signature",
    "no_signature",
    is_flag=True,
    help="Do not append [mail.signature] even when enabled in config.",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def mail_draft_cmd(
    ctx: click.Context,
    to: tuple[str, ...],
    cc: tuple[str, ...],
    bcc: tuple[str, ...],
    subject: str,
    attach: tuple[str, ...],
    body: str | None,
    body_file: str | None,
    body_type: str | None,
    new_thread: bool,
    no_signature: bool,
    as_json_flag: bool,
) -> None:
    """Create a new mail draft. Does not send.

    Send it later with `mail send-draft --id ... --yes`. `--to` / `--cc` /
    `--bcc` repeat or take comma-separated lists. Use ASCII hyphens in the body,
    not em dashes. To answer a message use `mail reply --id ...` (or `mail forward`),
    which keeps the thread: a draft whose subject starts with `RE:` / `FW:`, or that
    matches an existing message to the same person, is refused unless `--new-thread`.
    """
    _dispatch(
        ctx,
        "mail.draft",
        {
            "to": to,
            "cc": cc,
            "bcc": bcc,
            "subject": subject,
            "attach": attach,
            "body": body,
            "body_file": body_file,
            "body_type": body_type,
            "new_thread": new_thread,
            "no_signature": no_signature,
        },
        human=format_draft_human,
        as_json_flag=as_json_flag,
    )


@mail.command("forward", epilog=help_text.MAIL_FORWARD_EPILOG)
@click.option("--id", "message_id", required=True, help="Message id to forward.")
@click.option("--to", required=True, help="Recipient email.")
@click.option(
    "--cc",
    multiple=True,
    help="Add CC recipients (merged with any Graph-inherited CC; repeatable or comma-separated).",
)
@click.option(
    "--bcc",
    multiple=True,
    help="Add BCC recipients (merged with any Graph-inherited BCC; repeatable or comma-separated).",
)
@click.option("--body", default=None, help="Text to add above the forwarded message.")
@click.option("--body-file", default=None, help="Read the added text from a file.")
@click.option(
    "--body-type",
    default=None,
    type=click.Choice(["markdown", "text", "html"], case_sensitive=False),
    help=(
        "How --body is authored; markdown renders to HTML on the wire. "
        "Default: markdown, or text when config sets preferences.html_email = false."
    ),
)
@click.option(
    "--no-signature",
    "no_signature",
    is_flag=True,
    help="Do not append [mail.signature] even when enabled in config.",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def mail_forward_cmd(
    ctx: click.Context,
    message_id: str,
    to: str,
    cc: tuple[str, ...],
    bcc: tuple[str, ...],
    body: str | None,
    body_file: str | None,
    body_type: str | None,
    no_signature: bool,
    as_json_flag: bool,
) -> None:
    """Create a forward draft for a message. Does not send.

    Pass `--body` on create; filling it in later with `mail update-draft --body`
    replaces the quoted original. `--cc` / `--bcc` on create merge with
    inherited recipients. Send with `mail send-draft --yes`.
    """
    _dispatch(
        ctx,
        "mail.forward",
        {
            "id": message_id,
            "to": to,
            "cc": cc or None,
            "bcc": bcc or None,
            "body": body,
            "body_file": body_file,
            "body_type": body_type,
            "no_signature": no_signature,
        },
        human=format_reply_human,
        as_json_flag=as_json_flag,
    )


@mail.command("reply", epilog=help_text.MAIL_REPLY_EPILOG)
@click.option("--id", "message_id", required=True, help="Message id to reply to.")
@click.option("--all", "reply_all", is_flag=True, help="Reply to every recipient (reply-all).")
@click.option(
    "--cc",
    multiple=True,
    help="Add CC recipients (merged with Graph-inherited CC; repeatable or comma-separated).",
)
@click.option(
    "--bcc",
    multiple=True,
    help="Add BCC recipients (merged with Graph-inherited BCC; repeatable or comma-separated).",
)
@click.option("--body", default=None, help="Reply text; omit for an empty draft.")
@click.option("--body-file", default=None, help="Read the reply text from a file.")
@click.option(
    "--body-type",
    default=None,
    type=click.Choice(["markdown", "text", "html"], case_sensitive=False),
    help=(
        "How --body is authored; markdown renders to HTML on the wire. "
        "Default: markdown, or text when config sets preferences.html_email = false."
    ),
)
@click.option(
    "--no-signature",
    "no_signature",
    is_flag=True,
    help="Do not append [mail.signature] even when enabled in config.",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def mail_reply_cmd(
    ctx: click.Context,
    message_id: str,
    reply_all: bool,
    cc: tuple[str, ...],
    bcc: tuple[str, ...],
    body: str | None,
    body_file: str | None,
    body_type: str | None,
    no_signature: bool,
    as_json_flag: bool,
) -> None:
    """Create a reply draft that threads in the recipient's client. Does not send.

    Prefer this over a fresh draft with "RE:" - Graph keeps it in the original
    conversation and inherits recipients. Pass `--body` on create; a later
    `mail update-draft --body` drops the quoted original. Send with
    `mail send-draft --yes`.
    """
    _dispatch(
        ctx,
        "mail.reply",
        {
            "id": message_id,
            "all": reply_all,
            "cc": cc or None,
            "bcc": bcc or None,
            "body": body,
            "body_file": body_file,
            "body_type": body_type,
            "no_signature": no_signature,
        },
        human=format_reply_human,
        as_json_flag=as_json_flag,
    )


@mail.command("signature", epilog=help_text.MAIL_SIGNATURE_EPILOG)
@click.option(
    "--body-type",
    "body_type",
    default="html",
    show_default=True,
    type=click.Choice(["html", "text"], case_sensitive=False),
    help="Render the signature as HTML or plain text.",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def mail_signature_cmd(ctx: click.Context, body_type: str, as_json_flag: bool) -> None:
    """Print the rendered [mail.signature] for the active profile.

    Read-only. Use it to append the exact configured sign-off to a body you are
    composing yourself, instead of hand-reconstructing the markup. Empty output
    means the profile has no signature configured (or it is disabled).

    If `auth login` / `doctor` detected that your mail client (Outlook) already
    auto-inserts a signature, blumkin stops appending [mail.signature] to drafts
    to avoid a double signature; this command reports that as `suppressed`.
    """
    as_json = _as_json(ctx, as_json_flag)
    cfg = _load_config()
    try:
        rendered = render_mail_signature(cfg.mail_signature, body_type=body_type)
    except ValueError as exc:
        _emit_error(error="usage_error", message=str(exc), as_json=as_json)
        raise SystemExit(EXIT_USAGE) from exc
    state = load_signature_state(cfg)
    suppressed = (
        cfg.mail_signature.client_appends_signature or state.suppresses_signature
    ) and cfg.mail_signature.enabled
    if as_json:
        emit_json(
            {
                "ok": True,
                "body_type": body_type.lower(),
                "enabled": cfg.mail_signature.enabled,
                "outlook_signature_detected": state.detected,
                "signature": rendered,
                "suppressed": suppressed,
            }
        )
    else:
        emit_lines([rendered] if rendered else ["(no signature configured)"])
        if suppressed:
            emit_lines(
                [
                    "note: not appended to drafts - your mail client auto-inserts "
                    "its own signature (run `blumkin doctor` to re-check)"
                ]
            )
    raise SystemExit(EXIT_SUCCESS)


@mail.command("send-draft", epilog=help_text.MAIL_SEND_DRAFT_EPILOG)
@click.option("--id", "draft_id", required=True, help="Draft message id to send.")
@click.option("--yes", "yes", is_flag=True, help="Confirm send.")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def mail_send_draft_cmd(ctx: click.Context, draft_id: str, yes: bool, as_json_flag: bool) -> None:
    """Send an existing draft (from draft / reply / forward). Requires --yes.

    This is the step that actually delivers mail.
    """
    _dispatch(
        ctx,
        "mail.send-draft",
        {"id": draft_id, "yes": yes},
        human=format_send_draft_human,
        as_json_flag=as_json_flag,
    )


@mail.command("update-draft", epilog=help_text.MAIL_UPDATE_DRAFT_EPILOG)
@click.option("--id", "draft_id", required=True, help="Draft message id to patch.")
@click.option(
    "--attach",
    multiple=True,
    type=click.Path(dir_okay=False, path_type=str),
    help="Add a file to the draft, under 2 MB (additive; repeat for several).",
)
@click.option("--subject", default=None, help="New subject (omit to leave unchanged).")
@click.option(
    "--to",
    multiple=True,
    help="Replace the entire To list (repeatable or comma-separated; omit to leave unchanged).",
)
@click.option(
    "--cc",
    multiple=True,
    help="Replace the entire CC list (repeatable or comma-separated; omit to leave unchanged).",
)
@click.option(
    "--bcc",
    multiple=True,
    help="Replace the entire BCC list (repeatable or comma-separated; omit to leave unchanged).",
)
@click.option("--body", default=None, help="New body (mutually exclusive with --body-file).")
@click.option(
    "--body-file",
    "body_file",
    default=None,
    type=click.Path(exists=True, dir_okay=False, path_type=str),
    help="Read new body from a UTF-8 file.",
)
@click.option(
    "--body-type",
    "body_type",
    default=None,
    type=click.Choice(["markdown", "text", "html"], case_sensitive=False),
    help=(
        "How --body is authored; markdown renders to HTML on the wire. "
        "Default: markdown, or text when config sets preferences.html_email = false."
    ),
)
@click.option(
    "--keep-quoted",
    "keep_quoted",
    is_flag=True,
    help="Re-append the quoted original from the existing draft after the new body.",
)
@click.option(
    "--new-thread",
    "new_thread",
    is_flag=True,
    help=(
        "Allow a subject change that breaks the thread, or a reply-style subject on a draft "
        "that is not a reply: you mean to start a new conversation."
    ),
)
@click.option(
    "--no-signature",
    "no_signature",
    is_flag=True,
    help="Do not reapply [mail.signature] when replacing the body.",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def mail_update_draft_cmd(
    ctx: click.Context,
    draft_id: str,
    attach: tuple[str, ...],
    subject: str | None,
    to: tuple[str, ...],
    cc: tuple[str, ...],
    bcc: tuple[str, ...],
    body: str | None,
    body_file: str | None,
    body_type: str | None,
    keep_quoted: bool,
    new_thread: bool,
    no_signature: bool,
    as_json_flag: bool,
) -> None:
    """Patch an existing draft in place. Does not send.

    `--to` / `--cc` / `--bcc` and `--body` each REPLACE that field wholesale
    when given - include every value that should remain. `--attach` is additive.
    A reply or forward draft keeps its subject: changing it would break the thread,
    so it is refused unless `--new-thread`.
    """
    _dispatch(
        ctx,
        "mail.update-draft",
        {
            "id": draft_id,
            "attach": attach,
            "subject": subject,
            "to": to or None,
            "cc": cc or None,
            "bcc": bcc or None,
            "body": body,
            "body_file": body_file,
            "body_type": body_type,
            "keep_quoted": keep_quoted,
            "new_thread": new_thread,
            "no_signature": no_signature,
        },
        human=format_draft_human,
        as_json_flag=as_json_flag,
    )


@main.group("mcp", epilog=help_text.MCP_EPILOG)
def mcp_group() -> None:
    """Run and register blumkin as a Model Context Protocol server.

    `install` registers `blumkin mcp serve` with your agent CLIs (Claude Code,
    GitHub Copilot CLI, Grok), `status` shows where it is registered, and
    `serve` is the stdio server itself. Every skill becomes a typed MCP tool
    dispatched through the same `run_skill` path the CLI uses. The `mcp`
    dependency is a core install (no extra to opt into) as of 1.4.0.
    """


@mcp_group.command("serve", epilog=help_text.MCP_SERVE_EPILOG)
@click.option("--profile", "profile", default=None, help="Profile name or tag to act as.")
@click.option("--read-only", "read_only", is_flag=True, help="Expose only non-mutating skills.")
@click.option(
    "--only",
    "only",
    multiple=True,
    help="Expose only skills under this id prefix (repeatable, e.g. --only calendar).",
)
@click.option(
    "--tool-names",
    "tool_names",
    type=click.Choice(["dotted", "underscore"]),
    default="dotted",
    show_default=True,
    help="Tool names: dotted ids (mail.inbox) or underscores (mail_inbox), for clients "
    "such as Grok that skip a name with a dot.",
)
@click.option(
    "--tool-mode",
    "tool_mode",
    type=click.Choice(["flat", "indexed"]),
    default="flat",
    show_default=True,
    help="flat: one tool per skill. indexed: only skills.search, skills.describe and "
    "skills.call, for clients with a tight tool budget.",
)
@click.pass_context
def mcp_serve_cmd(
    ctx: click.Context,
    profile: str | None,
    read_only: bool,
    only: tuple[str, ...],
    tool_names: str,
    tool_mode: str,
) -> None:
    """Start the stdio MCP server. Blocks until the client disconnects."""
    try:
        from blumkin import mcp_server
    except ModuleNotFoundError as exc:
        # `mcp` is a core dependency since 1.4.0, so this only fires for a stale
        # install (e.g. an editable checkout that hasn't re-synced) - a genuinely
        # missing non-`mcp` module is a real bug and must still propagate.
        if exc.name is not None and exc.name != "mcp" and not exc.name.startswith("mcp."):
            raise
        _emit_error(
            error="usage_error",
            message="the MCP server needs the `mcp` package, which is missing from this install",
            as_json=_cli_as_json(),
            hint="Reinstall to pick it up: `pipx install --force blumkin` "
            "(or `uv tool install --force blumkin`; from a checkout, `uv sync`).",
        )
        raise SystemExit(EXIT_USAGE) from exc
    # A command-level --profile wins; otherwise honour the global `blumkin --profile`.
    if profile is None and isinstance(ctx.obj, dict):
        raw = ctx.obj.get("profile")
        if isinstance(raw, str) and raw.strip():
            profile = raw.strip()
    mcp_server.serve(
        profile=profile,
        read_only=read_only,
        only=tuple(only),
        tool_names=tool_names,
        tool_mode=tool_mode,
    )


def _create_first_run_config_if_missing(
    ctx: click.Context,
    provider_flag: str | None,
    *,
    tty: bool,
    yes: bool,
    as_json: bool,
) -> tuple[Path, bool] | None:
    """Create a minimal `config.toml` when the resolved config directory has none.

    Returns the created path and whether the directory was new too, or None when a config
    already exists (nothing is touched).
    """
    directory = config_dir()
    if (directory / "config.toml").exists():
        return None
    provider = _first_run_provider(provider_flag, tty=tty, yes=yes, prompt=_prompt_choice)
    if provider is None:
        asked = tty and not yes and provider_flag is None
        _emit_error(
            error="usage_error",
            message=(
                _refused_choice("Which provider will this profile use?", ["microsoft", "google"])
                if asked
                else f"No config.toml in {directory}. Pass --provider google|microsoft (with "
                "--yes and the value flags) or run `blumkin auth setup` on a terminal to be asked."
            ),
            as_json=as_json,
            hint="Pass --provider google or --provider microsoft." if asked else None,
        )
        raise SystemExit(EXIT_USAGE)
    profile: str | None = None
    if isinstance(ctx.obj, dict):
        raw = ctx.obj.get("profile")
        if isinstance(raw, str) and raw.strip():
            profile = raw.strip()
    if profile is None:
        profile = os.environ.get("BLUMKIN_PROFILE", "").strip() or "default"
    directory_was_new = not directory.exists()
    try:
        return (
            create_first_run_config(directory, profile=profile, provider=provider),
            directory_was_new,
        )
    except FirstRunConfigError as exc:
        _emit_error(error="usage_error", message=str(exc), as_json=as_json)
        raise SystemExit(EXIT_USAGE) from exc


def _first_run_provider(
    flag: str | None, *, tty: bool, yes: bool, prompt: Callable[..., str | None]
) -> str | None:
    """The provider for a new config: the flag, else asked on a terminal, else None."""
    if flag is not None:
        return flag
    if tty and not yes:
        picked = prompt(
            "Which provider will this profile use?",
            type=click.Choice(["microsoft", "google"]),
            default="microsoft",
        )
        return None if picked is None else str(picked)
    return None


def _stdio_is_tty() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


@mcp_group.command("install", epilog=help_text.MCP_INSTALL_EPILOG)
@click.option(
    "--client",
    "clients",
    multiple=True,
    type=click.Choice(["claude", "copilot", "grok"]),
    help="Limit to these clients (repeatable). Default: every one detected.",
)
@click.option(
    "--scope",
    type=click.Choice(["user", "project"]),
    default=None,
    help="user = every repo (~/.claude.json, ~/.copilot, ~/.grok); "
    "project = this directory (.mcp.json, .grok/config.toml). "
    "Prompted if omitted.",
)
@click.option("--profile", "profile", default=None, help="Bake `--profile NAME` into the server.")
@click.option(
    "--read-only", "read_only", is_flag=True, help="Register a server with no mutating tools."
)
@click.option("--only", "only", multiple=True, help="Register `--only PREFIX` (repeatable).")
@click.option(
    "--tool-mode",
    "tool_mode",
    type=click.Choice(["flat", "indexed"]),
    default="flat",
    show_default=True,
    help="Register `--tool-mode indexed`: three search/describe/call tools, not one per skill.",
)
@click.option(
    "--yes", "yes", is_flag=True, help="Apply without the per-client prompt (needs --scope)."
)
@click.option(
    "--force", "force", is_flag=True, help="Re-write an entry even if it already matches."
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def mcp_install_cmd(
    ctx: click.Context,
    clients: tuple[str, ...],
    scope: str | None,
    profile: str | None,
    read_only: bool,
    only: tuple[str, ...],
    tool_mode: str,
    yes: bool,
    force: bool,
    as_json_flag: bool,
) -> None:
    """Register `blumkin mcp serve` with your agent CLIs, confirming each one.

    Detects Claude Code, GitHub Copilot CLI, and Grok and adds blumkin to each
    - via its own `mcp add` where it has one, else a direct config merge. Safe to
    re-run: an entry that already matches is left alone, a stale one is updated.
    """
    from blumkin import mcp_install as mi

    as_json = _as_json(ctx, as_json_flag)
    tty = _stdio_is_tty()
    interactive = tty and not yes

    # Without a TTY there is no per-client prompt, so writing to every client's
    # config must be an explicit opt-in - not the default of a redirected run.
    if not tty and not yes:
        _emit_error(
            error="usage_error",
            message="`mcp install` needs a TTY for the per-client prompt; pass --yes to skip it",
            as_json=as_json,
            hint=f"Non-interactive: `{shlex.quote(mi.dev_launcher() or 'blumkin')} mcp install "
            "--yes --scope user` (also --client / --read-only / ...).",
        )
        raise SystemExit(EXIT_USAGE)

    targets = list(clients) or sorted(mi.detect())
    if not targets:
        _emit_error(
            error="usage_error",
            message="no supported agent CLI found (Claude Code, GitHub Copilot CLI, Grok)",
            as_json=as_json,
            hint="Install one, or pass --client NAME to target it once its config dir exists.",
        )
        raise SystemExit(EXIT_USAGE)

    if scope is None:
        if not interactive:
            _emit_error(
                error="usage_error",
                message="--scope is required with --yes",
                as_json=as_json,
                hint="Pass --scope user or --scope project.",
            )
            raise SystemExit(EXIT_USAGE)
        scope = _ask_choice(
            "Scope (user = every repo, project = this directory)",
            ["user", "project"],
            default="user",
        )
        if scope is None:
            _emit_error(
                error="usage_error",
                message=_refused_choice("Scope", ["user", "project"]),
                as_json=as_json,
                hint="Pass --scope user or --scope project.",
            )
            raise SystemExit(EXIT_USAGE)

    if profile is None and isinstance(ctx.obj, dict):
        raw = ctx.obj.get("profile")
        if isinstance(raw, str) and raw.strip():
            profile = raw.strip()

    if interactive and not (read_only or only or profile):
        read_only = _ask_yes_no("Restrict to read-only (non-mutating) tools?", default=False)
        raw_only = click.prompt(
            "Limit to skill families (space-separated prefixes, blank = all)",
            default="",
            show_default=False,
        ).strip()
        only = tuple(raw_only.split()) if raw_only else ()

    serve = mi.ServeSpec(
        profile=profile, read_only=read_only, only=tuple(only), tool_mode=tool_mode
    )
    binary, on_path = mi.resolve_binary()
    if not as_json:
        if mi.dev_launcher() is not None:
            click.echo(f"note: registering the dev launcher {binary}", err=True)
        elif not on_path:
            click.echo(f"note: `blumkin` is not on PATH - registering {binary}", err=True)
    scope_val: mi.Scope = "project" if scope == "project" else "user"
    plans = mi.build_plan(
        clients=targets, scope=scope_val, binary=binary, serve=serve, cwd=Path.cwd()
    )

    results: list[dict[str, Any]] = []
    any_failed = False
    for plan in plans:
        should = plan.action != "unchanged" or force
        if should and interactive:
            verb = {"add": "Add", "update": "Update"}.get(plan.action, "Re-write")
            suffix = "" if plan.detected else " [not detected on this machine]"
            should = _ask_yes_no(
                f"{verb} blumkin for {plan.label} -> {plan.target}{suffix}",
                default=plan.detected,
            )
        if not should:
            outcome = "unchanged" if plan.action == "unchanged" else "skipped"
            detail = ""
        else:
            try:
                outcome = mi.apply_plan(plan, binary=binary, force=force)
                detail = ""
            except mi.McpInstallError as exc:
                any_failed = True
                outcome = "failed"
                detail = str(exc)
                if not as_json:
                    click.echo(f"  {plan.label}: {exc}", err=True)
                    if exc.hint:
                        click.echo(f"    hint: {exc.hint}", err=True)
        results.append(
            {
                "client": plan.client,
                "label": plan.label,
                "scope": plan.scope,
                "detected": plan.detected,
                "target": plan.target,
                "action": outcome,
                "detail": detail,
            }
        )

    payload = {
        "ok": not any_failed,
        "binary": binary,
        "on_path": on_path,
        "scope": scope_val,
        "serve": [binary, *serve.args()],
        "clients": results,
        "warnings": [warning]
        if (warning := mi.launcher_worktree_warning(mi.dev_launcher()))
        else [],
    }
    if as_json:
        emit_json(payload)
    else:
        for warning in payload["warnings"]:
            click.echo(f"warning: {warning}", err=True)
        emit_lines(_format_mcp_install_human(payload))
    raise SystemExit(EXIT_OTHER if any_failed else EXIT_SUCCESS)


@mcp_group.command("status", epilog=help_text.MCP_STATUS_EPILOG)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def mcp_status_cmd(ctx: click.Context, as_json_flag: bool) -> None:
    """Show which agent CLIs have `blumkin mcp serve` registered, and with what command."""
    from blumkin import mcp_install as mi

    as_json = _as_json(ctx, as_json_flag)
    binary, on_path = mi.resolve_binary()
    detected = mi.detect()
    registrations: list[dict[str, Any]] = []
    scopes: tuple[mi.Scope, ...] = ("user", "project")
    for client in mi.CLIENTS:
        for scope in scopes:
            current = mi.current_entry(client, scope, Path.cwd())
            if current is None:
                continue
            command = str(current.get("command", ""))
            registrations.append(
                {
                    "client": client,
                    "label": mi._LABELS[client],
                    "scope": scope,
                    "config": str(mi.config_path(client, scope, Path.cwd())),
                    "command": command,
                    "args": list(current.get("args") or []),
                    "resolves_to_blumkin": mi.command_is_current(command, binary),
                }
            )
    payload = {
        "ok": True,
        "binary": binary,
        "on_path": on_path,
        "detected": sorted(detected),
        "registrations": registrations,
    }
    if as_json:
        emit_json(payload)
    else:
        emit_lines(_format_mcp_status_human(payload))
    raise SystemExit(EXIT_SUCCESS)


def _format_mcp_install_human(payload: dict[str, Any]) -> list[str]:
    lines = [f"server: {shlex.join(payload['serve'])}  (scope: {payload['scope']})"]
    for row in payload["clients"]:
        mark = {
            "added": "added",
            "updated": "updated",
            "unchanged": "already current",
            "skipped": "skipped",
            "failed": "FAILED",
        }.get(row["action"], row["action"])
        lines.append(f"  {row['label']}: {mark} -> {row['target']}")
    if not payload["ok"]:
        lines.append("one or more clients failed - see the errors above")
    return lines


def _format_mcp_status_human(payload: dict[str, Any]) -> list[str]:
    detected = ", ".join(payload["detected"]) or "none"
    lines = [f"detected clients: {detected}", f"blumkin binary: {payload['binary']}"]
    if not payload["registrations"]:
        lines.append("no client has blumkin registered - run `blumkin mcp install`")
        return lines
    for row in payload["registrations"]:
        cmd = " ".join([row["command"], *row["args"]])
        stale = "" if row["resolves_to_blumkin"] else "  (command does not resolve to this blumkin)"
        lines.append(f"  {row['label']} ({row['scope']}): {cmd}{stale}")
    return lines


def _format_uninstall_human(payload: dict[str, Any]) -> list[str]:
    marks = {
        "failed": "FAILED",
        "not_present": "not present",
        "removed": "removed",
        "skipped": "skipped",
        "would_remove": "would remove",
    }
    lines: list[str] = []
    for name in ("agent", "mcp", "package", "config", "keyring"):
        row = payload["categories"][name]
        if name == "mcp":
            lines.append("MCP registrations:")
            for target in row:
                mark = marks[target["outcome"]]
                detail = f" - {target['detail']}" if target["detail"] else ""
                lines.append(f"  {target['label']}: {mark}{detail}")
            continue
        mark = marks[row["outcome"]]
        detail = f" - {row['detail']}" if row["detail"] else ""
        lines.append(f"{row['label']}: {mark}{detail}")
    if not payload["ok"]:
        lines.append("one or more uninstall steps failed")
    return lines


_SECRET_EXIT_CODES = {
    op_secrets.KIND_ABORTED: EXIT_OTHER,
    op_secrets.KIND_AUTH: EXIT_AUTH,
    op_secrets.KIND_HUMAN_REQUIRED: EXIT_USAGE,
    op_secrets.KIND_NOT_FOUND: EXIT_NOT_FOUND,
    op_secrets.KIND_UNSUPPORTED: EXIT_USAGE,
    op_secrets.KIND_USAGE: EXIT_USAGE,
}
_SECRET_ERROR_SLUGS = {
    op_secrets.KIND_ABORTED: "aborted",
    op_secrets.KIND_AUTH: "auth_required",
    op_secrets.KIND_FAILED: "secret_failed",
    op_secrets.KIND_HUMAN_REQUIRED: "human_required",
    op_secrets.KIND_NOT_FOUND: "not_found",
    op_secrets.KIND_UNAVAILABLE: "missing_extra",
    op_secrets.KIND_UNSUPPORTED: "unsupported_platform",
    op_secrets.KIND_USAGE: "usage_error",
}


def _secret_fail(exc: op_secrets.SecretError, *, as_json: bool) -> NoReturn:
    """Report a `secret` failure (its text holds no value) and exit with its code."""
    _emit_error(
        error=_SECRET_ERROR_SLUGS.get(exc.kind, "secret_failed"),
        message=exc.message,
        as_json=as_json,
        # Always a 1Password-specific hint, never the mail/calendar default for these slugs.
        hint=exc.hint or "Run `blumkin secret --help` for the commands and sign-in options.",
    )
    raise SystemExit(_SECRET_EXIT_CODES.get(exc.kind, EXIT_OTHER)) from exc


def _show_share_link(shared: op_secrets.SharePlan, link: str) -> None:
    """Print the link and its caveat to the terminal; a failed write or flush raises."""
    emit_lines(
        [
            f"Share link for {shared.item_title!r} (it expires in {shared.expires}):",
            link,
            "This link is a capability, not the secret itself: anyone it admits can open the "
            "item, so send it only to the recipient."
            if shared.anyone
            else "This link is a capability, not the secret itself. Each recipient must verify "
            "their email to open it, and it stops working after the expiry.",
        ]
    )
    sys.stdout.flush()


def _user_line(user: op_users.User) -> str:
    return (
        f"{op_users.plain(user.email)}  {op_users.plain(user.display_name)}  "
        f"{user.state}  {op_users.plain(user.id)}"
    )


def _users_ask_the_user(config: BlumkinConfig, tail: str) -> str:
    return (
        "Ask the user to run this themselves in their own terminal window (not through the "
        "agent's shell, and not with the `!` prefix, which gives no real terminal): "
        f"blumkin --profile {shlex.quote(config.profile)} onepassword users {tail}"
    )


def _users_change(ctx: click.Context, user: str, action: str, as_json_flag: bool) -> None:
    """`suspend` / `reactivate`: resolve and check first, then a typed confirmation, then act."""
    as_json = _as_json(ctx, as_json_flag)
    op_secrets.disable_core_dumps()
    config = _load_config()
    try:
        if as_json:
            raise op_secrets.SecretError(
                op_secrets.KIND_USAGE,
                f"`{action}` has no --json form.",
                hint="Run it without --json, in your own terminal window.",
            )
        tty = op_secrets.real_tty()
        if tty is None:
            raise op_secrets.SecretError(
                op_secrets.KIND_HUMAN_REQUIRED,
                f"Changing a person's access ({action}) is for a person at a terminal: an "
                "agent cannot confirm it.",
                # The argument is never repeated: it is unvalidated text.
                hint=_users_ask_the_user(config, f"{action} EMAIL-OR-ID"),
            )
        client = _users_client(config)
        try:
            planned, needed = _users_guard(lambda: op_users.plan_change(client, user, action))
            if not needed:
                who = op_users.plain(planned.email or planned.id)
                emit_lines([f"{who} is already {planned.state}; nothing to do."])
                return
            op_users.confirm_change(tty, config.onepassword_users_account_id, planned, action)
            done = _users_guard(lambda: op_users.apply_change(client, planned, action))
        finally:
            client.close()
    except op_secrets.SecretError as exc:
        _secret_fail(exc, as_json=as_json)
    emit_lines([f"Done: {_user_line(done)}"])


def _users_client(config: BlumkinConfig) -> op_users.UsersClient:
    """A Users API client from the profile and the credentials (never shown)."""
    return _users_guard(lambda: op_users.build_client(config, op_users.load_credentials(config)))


def _users_guard[T](call: Callable[[], T]) -> T:
    """Run ``call``; an unexpected failure becomes a fixed message (no text with a secret)."""
    try:
        return call()
    except op_secrets.SecretError:
        raise
    except Exception:
        raise op_secrets.SecretError(
            op_secrets.KIND_FAILED,
            "The 1Password Users API call failed unexpectedly.",
            hint="Retry; if it keeps failing, check the network and the profile settings.",
        ) from None


@main.group(epilog=help_text.ONEPASSWORD_EPILOG)
def onepassword() -> None:
    """Manage a 1Password account through its OAuth APIs (Business or Enterprise only)."""


@onepassword.group("users", epilog=help_text.ONEPASSWORD_USERS_EPILOG)
def onepassword_users() -> None:
    """List, look up, suspend and reactivate the people in a 1Password account.

    Needs an OAuth app made by an account owner (Integrations > OAuth Application) and
    `onepassword_users_account_id` in the profile. The app's client id and secret come from the
    environment (`OP_USERS_CLIENT_ID`, `OP_USERS_CLIENT_SECRET`) or the OS keychain
    (`set-credentials`), and are never shown. `list` and `get` only read; `suspend` and
    `reactivate` are for a person at a terminal.
    """


@onepassword_users.command("get", epilog=help_text.ONEPASSWORD_USERS_GET_EPILOG)
@click.argument("user")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def onepassword_users_get(ctx: click.Context, user: str, as_json_flag: bool) -> None:
    """Show one user, by email or id (needs the `users.view` scope)."""
    as_json = _as_json(ctx, as_json_flag)
    op_secrets.disable_core_dumps()
    config = _load_config()
    try:
        client = _users_client(config)
        try:
            found = _users_guard(lambda: op_users.find_user(client, user))
        finally:
            client.close()
    except op_secrets.SecretError as exc:
        _secret_fail(exc, as_json=as_json)
    if as_json:
        emit_json({"user": op_users.user_json(found)})
    else:
        emit_lines([_user_line(found)])


@onepassword_users.command("list", epilog=help_text.ONEPASSWORD_USERS_LIST_EPILOG)
@click.option(
    "--state",
    "state",
    type=click.Choice(["active", "suspended"]),
    default=None,
    help="Only users in this state.",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def onepassword_users_list(ctx: click.Context, state: str | None, as_json_flag: bool) -> None:
    """List the people in the account: email, name, state and id (needs `users.view`)."""
    as_json = _as_json(ctx, as_json_flag)
    op_secrets.disable_core_dumps()
    config = _load_config()
    try:
        client = _users_client(config)
        try:
            users = _users_guard(client.list_users)
        finally:
            client.close()
    except op_secrets.SecretError as exc:
        _secret_fail(exc, as_json=as_json)
    if state is not None:
        users = [u for u in users if u.state == state.upper()]
    if as_json:
        emit_json({"users": [op_users.user_json(u) for u in users]})
    else:
        emit_lines([_user_line(u) for u in users])


@onepassword_users.command("reactivate", epilog=help_text.ONEPASSWORD_USERS_REACTIVATE_EPILOG)
@click.argument("user")
@click.option("--json", "as_json_flag", is_flag=True, hidden=True, help="Refused: no JSON form.")
@click.pass_context
def onepassword_users_reactivate(ctx: click.Context, user: str, as_json_flag: bool) -> None:
    """Restore a suspended user's access, for a person at a terminal (needs `users.reactivate`)."""
    _users_change(ctx, user, op_users.ACTION_REACTIVATE, as_json_flag)


@onepassword_users.command("set-credentials", epilog=help_text.ONEPASSWORD_USERS_SET_EPILOG)
@click.option("--delete", "delete_flag", is_flag=True, help="Remove the vaulted credentials.")
@click.option("--json", "as_json_flag", is_flag=True, hidden=True, help="Refused: no JSON form.")
@click.pass_context
def onepassword_users_set_credentials(
    ctx: click.Context, delete_flag: bool, as_json_flag: bool
) -> None:
    """Vault the OAuth app's client id and secret in the OS keychain (typed, hidden)."""
    as_json = _as_json(ctx, as_json_flag)
    op_secrets.disable_core_dumps()
    config = _load_config()
    try:
        if as_json:
            raise op_secrets.SecretError(
                op_secrets.KIND_USAGE,
                "`set-credentials` has no --json form.",
                hint="Run it without --json, in your own terminal window.",
            )
        tty = op_secrets.real_tty()
        if tty is None:
            raise op_secrets.SecretError(
                op_secrets.KIND_HUMAN_REQUIRED,
                "The OAuth credentials are typed by a person at a terminal: they must not "
                "pass through an agent.",
                hint=_users_ask_the_user(
                    config, "set-credentials" + (" --delete" if delete_flag else "")
                ),
            )
        if delete_flag:
            op_users.delete_credentials(config)
            emit_lines(["Removed the vaulted 1Password OAuth client credentials."])
            return
        client_id = tty.ask_hidden("OAuth client id (hidden): ").strip()
        client_secret = tty.ask_hidden("OAuth client secret (hidden): ").strip()
        if not client_id or not client_secret:
            raise op_secrets.SecretError(
                op_secrets.KIND_USAGE, "Both the client id and the client secret are required."
            )
        op_users.store_credentials(config, op_users.Credentials(client_id, client_secret))
    except op_secrets.SecretError as exc:
        _secret_fail(exc, as_json=as_json)
    emit_lines(["Vaulted the 1Password OAuth client credentials in the OS keychain."])


@onepassword_users.command("suspend", epilog=help_text.ONEPASSWORD_USERS_SUSPEND_EPILOG)
@click.argument("user")
@click.option("--json", "as_json_flag", is_flag=True, hidden=True, help="Refused: no JSON form.")
@click.pass_context
def onepassword_users_suspend(ctx: click.Context, user: str, as_json_flag: bool) -> None:
    """Cut off a user's access, for a person at a terminal (needs `users.suspend`)."""
    _users_change(ctx, user, op_users.ACTION_SUSPEND, as_json_flag)


@main.group(epilog=help_text.DOCS_EPILOG)
def docs() -> None:
    """Author a document, or read a local document already on disk.

    Create and update share one authoring format across providers - a Markdown
    subset. The backend is a native Google Doc (`provider = "google"`) or a
    `.docx` uploaded to OneDrive (`provider = "microsoft"`). `read` is local
    only: it extracts text and basic tables from a PDF, DOCX, or XLSX already on
    disk.
    """


@docs.command("create", epilog=help_text.DOCS_CREATE_EPILOG)
@click.option("--title", required=True, help="Document title / file name.")
@click.option(
    "--body", default=None, help="Authored content (mutually exclusive with --body-file)."
)
@click.option(
    "--body-file",
    "body_file",
    default=None,
    type=click.Path(exists=True, dir_okay=False, path_type=str),
    help="Read the content from a UTF-8 file (under 1 MB).",
)
@click.option(
    "--format",
    "body_format",
    default="markdown",
    show_default=True,
    type=click.Choice(["markdown", "text"], case_sensitive=False),
    help="How --body is parsed.",
)
@click.option(
    "--folder",
    default=None,
    help="Destination folder path - existing or created (mkdir -p); drive root if omitted.",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def docs_create_cmd(
    ctx: click.Context,
    title: str,
    body: str | None,
    body_file: str | None,
    body_format: str,
    folder: str | None,
    as_json_flag: bool,
) -> None:
    """Create a document from a Markdown (or plain-text) body.

    Does not notify anyone, so no `--yes`. Pass exactly one of `--body` or
    `--body-file`. Use ASCII hyphens in the body, not em dashes.
    """
    _dispatch(
        ctx,
        "docs.create",
        {
            "title": title,
            "body": body,
            "body_file": body_file,
            "format": body_format,
            "folder": folder,
        },
        human=format_docs_create_human,
        as_json_flag=as_json_flag,
    )


@docs.command("read", epilog=help_text.DOCS_READ_EPILOG)
@click.option(
    "--path",
    required=True,
    type=click.Path(dir_okay=False, path_type=str),
    help=(
        "Local PDF, DOCX, XLSX, or image (png/jpg/jpeg/tif/tiff/bmp/webp) to "
        "read; no provider/auth call is made."
    ),
)
@click.option(
    "--pages",
    default=None,
    help="PDF only: 1-based page range(s) like 1-3 or 1,3,5.",
)
@click.option(
    "--sheet",
    default=None,
    help="XLSX only: worksheet name or 1-based index; first sheet if omitted.",
)
@click.option(
    "--ocr",
    is_flag=True,
    help="PDF only: OCR pages with no text layer (needs the optional `ocr` extra).",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def docs_read_cmd(
    ctx: click.Context,
    path: str,
    pages: str | None,
    sheet: str | None,
    ocr: bool,
    as_json_flag: bool,
) -> None:
    """Read a local PDF, DOCX, XLSX, or image file already on disk.

    This is a pure local file read - no provider, auth, or network setup. PDF
    defaults to native text extraction; pass `--ocr` for scanned/image pages.
    Images (png/jpg/jpeg/tif/tiff/bmp/webp) are always OCR'd - `--ocr` is
    implicit and does not need to be (and cannot be) passed for them.
    """
    _dispatch_local(
        ctx,
        "docs.read",
        {"ocr": ocr, "pages": pages, "path": path, "sheet": sheet},
        human=format_docs_read_human,
        as_json_flag=as_json_flag,
    )


@docs.command("update", epilog=help_text.DOCS_UPDATE_EPILOG)
@click.option("--id", "document_id", required=True, help="Id of a document blumkin created.")
@click.option("--title", default=None, help="New file name (leave off to keep the current one).")
@click.option(
    "--body",
    default=None,
    help="New content; replaces the whole body (mutually exclusive with --body-file).",
)
@click.option(
    "--body-file",
    "body_file",
    default=None,
    type=click.Path(exists=True, dir_okay=False, path_type=str),
    help="Read the new content from a UTF-8 file (under 1 MB).",
)
@click.option(
    "--format",
    "body_format",
    default="markdown",
    show_default=True,
    type=click.Choice(["markdown", "text"], case_sensitive=False),
    help="How --body is parsed.",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def docs_update_cmd(
    ctx: click.Context,
    document_id: str,
    title: str | None,
    body: str | None,
    body_file: str | None,
    body_format: str,
    as_json_flag: bool,
) -> None:
    """Re-render an existing blumkin-created document in place.

    Pass at least one of `--title`, `--body`, or `--body-file`. `--body` replaces
    the entire body - any manual edits made in the document since it was created
    are overwritten. Keeps the id, URL, and sharing. Does not notify anyone, so no
    `--yes`. Use ASCII hyphens in the body, not em dashes.
    """
    _dispatch(
        ctx,
        "docs.update",
        {
            "id": document_id,
            "title": title,
            "body": body,
            "body_file": body_file,
            "format": body_format,
        },
        human=format_docs_update_human,
        as_json_flag=as_json_flag,
    )


@main.group(epilog=help_text.DRIVE_EPILOG)
def drive() -> None:
    """Read and organize your drive (Google Drive / OneDrive).

    Read: `list`, `get`, `download`, `export`, `read`. Organize: `mkdir`,
    `move`, `rename` (each needs `--yes`). On `provider = "microsoft"` these
    need `docs_scopes = true` (Files.ReadWrite - the same grant `docs create`
    uses). On `provider = "google"` the `drive` scope is requested at `blumkin
    auth login`; re-consent once after upgrading.
    """


@drive.command("list", epilog=help_text.DRIVE_LIST_EPILOG)
@click.option("--folder-id", "folder_id", default=None, help="Folder id to list (from a listing).")
@click.option(
    "--folder",
    default=None,
    help="Folder path. Native on Microsoft; best-effort on Google (prefer --folder-id).",
)
@click.option("--query", default=None, help="Name / full-text substring to search for.")
@click.option(
    "--order",
    default="modified",
    show_default=True,
    type=click.Choice(["modified", "name"], case_sensitive=False),
    help="Sort order.",
)
@click.option("--top", default=None, type=int, help="Max items (default 50; 0 = no cap).")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def drive_list_cmd(
    ctx: click.Context,
    folder_id: str | None,
    folder: str | None,
    query: str | None,
    order: str,
    top: int | None,
    as_json_flag: bool,
) -> None:
    """List a drive folder, or search it with --query."""
    _dispatch(
        ctx,
        "drive.list",
        {
            "folder_id": folder_id,
            "folder": folder,
            "query": query,
            "order": order,
            "top": top,
        },
        human=format_drive_list_human,
        as_json_flag=as_json_flag,
    )


@drive.command("get", epilog=help_text.DRIVE_GET_EPILOG)
@click.option("--id", "item_id", required=True, help="Drive item id (from a listing).")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def drive_get_cmd(ctx: click.Context, item_id: str, as_json_flag: bool) -> None:
    """Read one drive item's metadata."""
    _dispatch(
        ctx,
        "drive.get",
        {"id": item_id},
        human=format_drive_get_human,
        as_json_flag=as_json_flag,
    )


@drive.command("download", epilog=help_text.DRIVE_DOWNLOAD_EPILOG)
@click.option("--id", "item_id", required=True, help="Drive item id (from a listing).")
@click.option(
    "--out",
    required=True,
    type=click.Path(path_type=str),
    help="Destination file or directory (on the host running the skill).",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def drive_download_cmd(ctx: click.Context, item_id: str, out: str, as_json_flag: bool) -> None:
    """Download a drive file's raw bytes. Google-native docs -> use `drive export`."""
    _dispatch(
        ctx,
        "drive.download",
        {"id": item_id, "out": out},
        human=format_drive_download_human,
        as_json_flag=as_json_flag,
    )


@drive.command("export", epilog=help_text.DRIVE_EXPORT_EPILOG)
@click.option("--id", "item_id", required=True, help="Drive item id (from a listing).")
@click.option(
    "--to",
    required=True,
    type=click.Path(path_type=str),
    help="Target file; the extension selects the format (pdf/txt/html/csv/docx/xlsx/pptx).",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def drive_export_cmd(ctx: click.Context, item_id: str, to: str, as_json_flag: bool) -> None:
    """Export a native doc (Google Doc / Sheet / Slides, or an Office file) to a file.

    Microsoft honours `pdf` only.
    """
    _dispatch(
        ctx,
        "drive.export",
        {"id": item_id, "to": to},
        human=format_drive_export_human,
        as_json_flag=as_json_flag,
    )


@drive.command("read", epilog=help_text.DRIVE_READ_EPILOG)
@click.option("--id", "item_id", required=True, help="Google Doc id (from a listing).")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def drive_read_cmd(ctx: click.Context, item_id: str, as_json_flag: bool) -> None:
    """Read a Google Doc as flattened Markdown text. Google only."""
    _dispatch(
        ctx,
        "drive.read",
        {"id": item_id},
        human=format_drive_read_human,
        as_json_flag=as_json_flag,
    )


@drive.command("mkdir", epilog=help_text.DRIVE_MKDIR_EPILOG)
@click.option("--path", required=True, help="Folder path; missing parents are created.")
@click.option("--yes", "yes", is_flag=True, help="Required: this changes your drive.")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def drive_mkdir_cmd(ctx: click.Context, path: str, yes: bool, as_json_flag: bool) -> None:
    """Create a folder (mkdir -p). No-op if it already exists."""
    _dispatch(
        ctx,
        "drive.mkdir",
        {"path": path, "yes": yes},
        human=format_drive_mkdir_human,
        as_json_flag=as_json_flag,
    )


@drive.command("move", epilog=help_text.DRIVE_MOVE_EPILOG)
@click.option("--id", "item_id", required=True, help="Id of the file or folder to move.")
@click.option("--to", "to", default=None, help="Destination folder path (one of --to / --to-id).")
@click.option(
    "--to-id", "to_id", default=None, help="Destination folder id (one of --to / --to-id)."
)
@click.option(
    "--make-parents", "make_parents", is_flag=True, help="Create --to if it does not exist."
)
@click.option("--yes", "yes", is_flag=True, help="Required: this changes your drive.")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def drive_move_cmd(
    ctx: click.Context,
    item_id: str,
    to: str | None,
    to_id: str | None,
    make_parents: bool,
    yes: bool,
    as_json_flag: bool,
) -> None:
    """Reparent a file or folder. id / URL / sharing are unchanged."""
    _dispatch(
        ctx,
        "drive.move",
        {
            "id": item_id,
            "to": to,
            "to_id": to_id,
            "make_parents": make_parents,
            "yes": yes,
        },
        human=format_drive_move_human,
        as_json_flag=as_json_flag,
    )


@drive.command("rename", epilog=help_text.DRIVE_RENAME_EPILOG)
@click.option("--id", "item_id", required=True, help="Id of the file or folder to rename.")
@click.option("--name", required=True, help="New name.")
@click.option("--yes", "yes", is_flag=True, help="Required: this changes your drive.")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def drive_rename_cmd(
    ctx: click.Context, item_id: str, name: str, yes: bool, as_json_flag: bool
) -> None:
    """Rename a file or folder in place."""
    _dispatch(
        ctx,
        "drive.rename",
        {"id": item_id, "name": name, "yes": yes},
        human=format_drive_rename_human,
        as_json_flag=as_json_flag,
    )


@drive.command("upload", epilog=help_text.DRIVE_UPLOAD_EPILOG)
@click.option(
    "--file",
    "file",
    required=True,
    type=click.Path(dir_okay=False, path_type=str),
    help="Local file to upload (a regular file).",
)
@click.option("--folder", default=None, help="Destination folder path (must exist); default root.")
@click.option("--folder-id", "folder_id", default=None, help="Destination folder id.")
@click.option(
    "--mime-type",
    "mime_type",
    default=None,
    shell_complete=completion_values.mime_types,
    help="Override the type detected from the file name.",
)
@click.option("--name", default=None, help="Name in the drive; default the local file's name.")
@click.option("--yes", "yes", is_flag=True, help="Required: this adds a file to your drive.")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def drive_upload_cmd(
    ctx: click.Context,
    file: str,
    folder: str | None,
    folder_id: str | None,
    mime_type: str | None,
    name: str | None,
    yes: bool,
    as_json_flag: bool,
) -> None:
    """Upload a local file to Google Drive or OneDrive (never replaces a file)."""
    _dispatch(
        ctx,
        "drive.upload",
        {
            "file": file,
            "folder": folder,
            "folder_id": folder_id,
            "mime_type": mime_type,
            "name": name,
            "yes": yes,
        },
        human=format_drive_upload_human,
        as_json_flag=as_json_flag,
    )


@main.group(epilog=help_text.MEETING_EPILOG)
def meeting() -> None:
    """Inspect and configure the online meeting on an event you organize.

    Organizer-only. Needs `wo1162425_scopes = true`
    (OnlineMeetings.ReadWrite). Event ids come from `blumkin calendar today`.
    """


@meeting.command("get", epilog=help_text.MEETING_GET_EPILOG)
@click.option("--event-id", required=True, help="Calendar event id (from `calendar today`).")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def meeting_get_cmd(ctx: click.Context, event_id: str, as_json_flag: bool) -> None:
    """Resolve an event's online meeting: join URL, id, and settings.

    Exit 5 (not_found) means the event has no online meeting or you are not the
    organizer.
    """
    _dispatch(
        ctx,
        "meeting.get",
        {"event_id": event_id},
        human=format_meeting_get_human,
        as_json_flag=as_json_flag,
    )


@meeting.command("transcription", epilog=help_text.MEETING_TRANSCRIPTION_EPILOG)
@click.option("--event-id", required=True, help="Calendar event id (from `calendar today`).")
@click.option("--enable", is_flag=True, help="Set allowTranscription=true (needs --yes).")
@click.option("--yes", is_flag=True, help="Confirm enable (required with --enable).")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def meeting_transcription_cmd(
    ctx: click.Context,
    event_id: str,
    enable: bool,
    yes: bool,
    as_json_flag: bool,
) -> None:
    """Show transcription flags, or enable them with --enable --yes.

    Without --enable this is a read. With --enable it sets
    allowTranscription=true and needs --yes.
    """
    _dispatch(
        ctx,
        "meeting.transcription",
        {"event_id": event_id, "enable": enable, "yes": yes},
        human=format_transcription_human,
        as_json_flag=as_json_flag,
    )


@main.group(epilog=help_text.PEOPLE_EPILOG)
def people() -> None:
    """Look up who you mean before you invite or message someone.

    `context` reads your local `email-context.md`; `resolve` searches the Graph
    directory (needs `wo1162425_scopes` + People.Read). Both fail closed - never
    guess when more than one person matches.
    """


@people.command("context", epilog=help_text.PEOPLE_CONTEXT_EPILOG)
@click.option("--name", "name", default=None, help="Filter to one contact by name or alias.")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def people_context_cmd(ctx: click.Context, name: str | None, as_json_flag: bool) -> None:
    """List the contacts in `~/.config/blumkin/email-context.md` (name, aliases,
    email, notes).

    Read-only, no network, no auth needed. Blumkin does not turn a name into an
    address itself - use this to look one up, then pass the real email to
    `mail draft` / `calendar create`. Empty output means no `email-context.md`
    (or nothing matched `--name`). The active profile's
    `profiles/<name>/email-context.md` is merged on top of the config-dir file.
    """
    _dispatch_local(
        ctx,
        "people.context",
        {"name": name},
        human=format_people_context_human,
        as_json_flag=as_json_flag,
    )


@people.command("resolve", epilog=help_text.PEOPLE_RESOLVE_EPILOG)
@click.option("--name", "name", default=None, help="Display name to search for.")
@click.option(
    "--email", "email", default=None, help="Exact email for a reverse / exact-match lookup."
)
@click.option(
    "--top",
    default=10,
    show_default=True,
    type=int,
    help="Max Graph people results to consider (max 50).",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def people_resolve_cmd(
    ctx: click.Context,
    name: str | None,
    email: str | None,
    top: int,
    as_json_flag: bool,
) -> None:
    """Resolve a person to an SMTP address, failing closed when ambiguous.

    Zero matches exits 5 (not_found); more than one exits 2 with
    `ambiguous: true` and the candidate list - ask which person, never guess.
    Exactly one match: `person.email` is the address to use.
    """
    _dispatch_soft(
        ctx,
        "people.resolve",
        {"name": name, "email": email, "top": top},
        human=format_resolve_human,
        as_json_flag=as_json_flag,
        is_failure=lambda payload: bool(payload.get("ambiguous")),
        fail_exit=EXIT_USAGE,
    )


@main.group(epilog=help_text.SECRET_EPILOG)
def secret() -> None:
    """Use 1Password secrets without anyone seeing a value (needs the `onepassword` extra).

    No command prints a value. `secret run` gives a command its secrets in the environment and
    masks them in its output; `secret put` is typed by a person at a terminal; `secret list`
    shows titles only. Sign in with `OP_SERVICE_ACCOUNT_TOKEN` or the profile's
    `onepassword_account`.
    """


@secret.command("copy", epilog=help_text.SECRET_COPY_EPILOG)
@click.argument("reference")
@click.option(
    "--clear-after",
    "clear_after",
    type=click.IntRange(op_secrets.CLEAR_AFTER_MIN, op_secrets.CLEAR_AFTER_MAX),
    default=op_secrets.CLEAR_AFTER_DEFAULT,
    show_default=True,
    help="Seconds until the clipboard is cleared (only if nothing else was copied).",
)
@click.pass_context
def secret_copy(ctx: click.Context, reference: str, clear_after: int) -> None:
    """Copy a secret to the macOS clipboard for a person to paste; it clears itself.

    Human only: needs a real terminal, so an agent cannot run it. The value is marked concealed
    and transient, is never shown, and is cleared after --clear-after seconds by a helper that
    outlives the terminal.
    """
    as_json = _as_json(ctx, False)
    op_secrets.disable_core_dumps()
    config = _load_config()
    try:
        if op_secrets.real_tty(needs_stderr=False) is None:
            raise op_secrets.SecretError(
                op_secrets.KIND_HUMAN_REQUIRED,
                "Copying a secret to the clipboard is for a person at a terminal, so an agent "
                "cannot run it, and an agent must never read the clipboard either.",
                hint=(
                    "Ask the user to run this themselves in their own terminal window (not "
                    "through the agent's shell): blumkin secret copy op://VAULT/ITEM/FIELD"
                ),
            )
        if not op_secrets.is_macos():
            raise op_secrets.SecretError(
                op_secrets.KIND_UNSUPPORTED,
                "`secret copy` works on macOS only (it uses the macOS pasteboard).",
                hint="Use `blumkin secret run` to give a command the secret instead.",
            )
        label = op_secrets.copy_reference(
            config, reference, op_secrets.MacPasteboard(), clear_after=clear_after
        )
    except op_secrets.SecretError as exc:
        _secret_fail(exc, as_json=as_json)
    if as_json:
        emit_json({"clears_in_seconds": clear_after, "field": label})
        return
    emit_lines(
        [
            f"Copied {label!r} to the clipboard (concealed). It clears in {clear_after} seconds "
            "if nothing else is copied. The value was not shown."
        ]
    )


@secret.command("list", epilog=help_text.SECRET_LIST_EPILOG)
@click.option("--vault", required=True, help="Vault title or id.")
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def secret_list(ctx: click.Context, vault: str, as_json_flag: bool) -> None:
    """List the titles, ids and categories of the items in one vault (never values)."""
    as_json = _as_json(ctx, as_json_flag)
    op_secrets.disable_core_dumps()
    config = _load_config()
    try:
        items = op_secrets.run_sync(op_secrets.list_items(config, vault))
    except op_secrets.SecretError as exc:
        _secret_fail(exc, as_json=as_json)
    if as_json:
        emit_json({"items": items, "vault": vault})
    else:
        emit_lines([f"{item['id']}  {item['category']}  {item['title']}" for item in items])


@secret.command(
    "put",
    epilog=help_text.SECRET_PUT_EPILOG,
    # Stray arguments are collected and refused by the guard below instead of being echoed back
    # by click's own usage error, so a value typed in the wrong place never reaches stderr.
    context_settings={"allow_extra_args": True, "ignore_unknown_options": True},
)
@click.option("--vault", required=True, help="Vault title or id, as listed in onepassword_vaults.")
@click.option("--title", required=True, help="Title of the new item.")
@click.option(
    "--field",
    "field_names",
    multiple=True,
    help="Name of a concealed field (repeatable; default: password); never its value.",
)
@click.option(
    "--category",
    # Not click.Choice: its error would echo a rejected value, which may be a secret typed by
    # mistake. `check_put_request` refuses an unknown category with fixed text instead.
    default=op_secrets.DEFAULT_CATEGORY,
    show_default=True,
    help=f"1Password item category: {', '.join(sorted(op_secrets.CATEGORIES))}.",
)
@click.option(
    "--stdin",
    "refused_stdin",
    is_flag=True,
    hidden=True,
    help="Refused: a value is typed by a person.",
)
@click.option(
    "--value",
    "refused_value",
    default=None,
    hidden=True,
    help="Refused: a value is typed by a person.",
)
@click.option(
    "--from-file",
    "from_file",
    default=None,
    help=(
        "Read the values from a private JSON file you made ({field name: value}); it is "
        "overwritten and deleted after the item is created. Not with --field."
    ),
)
@click.option(
    "--keep-file",
    is_flag=True,
    help="With --from-file: leave the file in place after the item is created.",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def secret_put(
    ctx: click.Context,
    vault: str,
    title: str,
    field_names: tuple[str, ...],
    category: str,
    refused_stdin: bool,
    refused_value: str | None,
    from_file: str | None,
    keep_file: bool,
    as_json_flag: bool,
) -> None:
    """Create a NEW 1Password item; its values are typed, or read from a private file you made.

    Never reads a value from an argument or a pipe, and an agent cannot confirm it.
    """
    as_json = _as_json(ctx, as_json_flag)
    op_secrets.disable_core_dumps()
    config = _load_config()
    names = list(field_names) or [op_secrets.DEFAULT_FIELD]
    ask_the_user = (
        "Do not give the value to an agent or put it in a command. Ask the user to run this "
        "themselves in their own terminal window (not through the agent's shell): "
        f"blumkin --profile {shlex.quote(config.profile)} secret put "
        f"--vault {shlex.quote(vault)} --title {shlex.quote(title)}"
        + "".join(
            # Only a valid label is repeated: an invalid one may be a value typed by mistake.
            f" --field {shlex.quote(name) if op_secrets.is_field_name(name) else 'FIELD'}"
            for name in field_names
        )
        + (
            f" --category {shlex.quote(category)}"
            if category != op_secrets.DEFAULT_CATEGORY and category in op_secrets.CATEGORIES
            else ""
        )
        + (" --from-file FILE" if from_file is not None else "")
        + (" --keep-file" if from_file is not None and keep_file else "")
    )
    file_note = ""
    file_state: str | None = None
    item_created = False
    create_started = False
    secret_file = None
    try:
        tty = op_secrets.real_tty()
        if refused_stdin or refused_value is not None or ctx.args or tty is None:
            raise op_secrets.SecretError(
                op_secrets.KIND_HUMAN_REQUIRED,
                "A secret value can only be typed by a person at a terminal, or read from a "
                "private file they made: it is never read from an argument, a pipe or stdin.",
                hint=ask_the_user,
            )
        if from_file is None and keep_file:
            raise op_secrets.SecretError(
                op_secrets.KIND_USAGE, "--keep-file only goes with --from-file."
            )
        if from_file is not None and field_names:
            raise op_secrets.SecretError(
                op_secrets.KIND_USAGE,
                "--field cannot be combined with --from-file: the file's keys are the field names.",
            )
        op_secrets.check_vault_allowed(config, vault)
        if from_file is not None:
            # Checked and read before any prompt or sign-in, so a bad file is refused first.
            secret_file = op_secrets.read_secret_file(from_file)
            names = secret_file.names
        op_secrets.check_put_request(title, names, category)
        # Resolve the vault first (id, then an unambiguous title) so nobody types a secret to be
        # told the vault is unknown or ambiguous.
        vault_id, vault_title = op_secrets.run_sync(op_secrets.resolve_put_vault(config, vault))
        shown_vault = f"{vault_title} (id {vault_id})"
        if secret_file is not None:
            fields = op_secrets.confirm_put_file(
                tty, vault=shown_vault, title=title, category=category, file=secret_file
            )
        else:
            fields = op_secrets.collect_put_values(
                tty, vault=shown_vault, title=title, category=category, names=names
            )
        create_started = True
        result = op_secrets.run_sync(
            op_secrets.put_secret(
                config,
                vault,
                title,
                fields,
                category=category,
                confirmed_vault_id=vault_id,
            ),
            wrote=True,
        )
        item_created = True
        del fields
        if secret_file is not None:
            if keep_file:
                file_state = "kept"
                file_note = f" The file {secret_file.path} was kept (--keep-file)."
            else:
                consumed = op_secrets.consume_secret_file(secret_file)
                file_state = consumed.state
                if consumed.state == op_secrets.CONSUMED_DELETED:
                    file_note = (
                        f" The file {secret_file.path} {consumed.detail} "
                        "(best effort: on an SSD or APFS the old bytes may survive elsewhere)."
                    )
                elif consumed.state == op_secrets.CONSUMED_UNZEROED:
                    file_note = (
                        f" The file {secret_file.path} {consumed.detail} "
                        "(the old bytes may survive on disk)."
                    )
                elif consumed.state == op_secrets.CONSUMED_MISSING:
                    file_note = (
                        f" The item WAS created. The file {secret_file.path} {consumed.detail}: "
                        "nothing was overwritten or deleted by blumkin; remove it yourself."
                    )
                elif consumed.state == op_secrets.CONSUMED_CHANGED:
                    file_note = (
                        f" The item WAS created. The file {secret_file.path} {consumed.detail}: "
                        "inspect it before you delete anything, it is not what was stored."
                    )
                else:
                    file_note = (
                        f" The item WAS created, but the file {secret_file.path} "
                        f"{consumed.detail}: remove it yourself."
                    )
    except KeyboardInterrupt:
        if secret_file is not None and item_created:
            # The item exists; only the cleanup was cut short, so the file may be partly zeroed,
            # deleted or untouched. Say what is known and do not claim the file is unchanged.
            _secret_fail(
                op_secrets.SecretError(
                    op_secrets.KIND_ABORTED,
                    f"Interrupted during cleanup, but the item WAS created: {result.item_id} "
                    f"{result.title!r} in vault {result.vault!r} (id {result.vault_id}). The file "
                    f"{secret_file.path} may be partly overwritten, deleted or still there: "
                    "check it and remove it yourself.",
                ),
                as_json=as_json,
            )
        if secret_file is None:
            raise
        if create_started:
            # The create was under way (run_sync turns an interrupt in its wait into this same
            # message; this covers the instant after it returns and before the result is noted).
            _secret_fail(
                op_secrets.SecretError(
                    op_secrets.KIND_ABORTED,
                    "Interrupted, so the item may or may not have been created. The file "
                    f"{secret_file.path} was NOT changed or deleted.",
                    hint=(
                        "Run `blumkin secret list --vault <vault>` and look for the title "
                        "before retrying: a retry could create a duplicate."
                    ),
                ),
                as_json=as_json,
            )
        # Ctrl-C at the `yes` prompt or while the vault was being resolved: nothing was written.
        _secret_fail(
            op_secrets.SecretError(
                op_secrets.KIND_ABORTED,
                f"Interrupted, so nothing was written. The file {secret_file.path} was NOT "
                "changed or deleted.",
            ),
            as_json=as_json,
        )
    except op_secrets.SecretError as exc:
        if secret_file is not None and not item_created:
            # Every failure between reading the file and the cleanup leaves it in place.
            exc = op_secrets.SecretError(
                exc.kind,
                f"{exc.message} The file {secret_file.path} was NOT changed or deleted.",
                hint=exc.hint,
            )
        _secret_fail(exc, as_json=as_json)
    payload = {
        "category": result.category,
        "fields": list(result.fields),
        "id": result.item_id,
        "title": result.title,
        "vault": result.vault,
        "vault_id": result.vault_id,
    }
    if file_state is not None and secret_file is not None:
        # Says what became of the file (a path and a state, never content), so a JSON caller
        # also learns when a file holding secrets is still on disk.
        payload["file"] = {"path": secret_file.path, "state": file_state}
    if as_json:
        emit_json(payload)
    else:
        emit_lines(
            [
                f"Created item {result.item_id} {result.title!r} in vault {result.vault!r} "
                f"(id {result.vault_id}) with fields: {', '.join(result.fields)}.{file_note}"
            ]
        )


@secret.command(
    "run",
    epilog=help_text.SECRET_RUN_EPILOG,
    context_settings={"ignore_unknown_options": True},
)
@click.option(
    "--env",
    "env_specs",
    multiple=True,
    required=True,
    metavar="NAME=op://VAULT/ITEM/FIELD",
    help="Environment variable to set for the command from a 1Password reference (repeatable).",
)
@click.argument("command", nargs=-1, required=True, type=click.UNPROCESSED)
@click.pass_context
def secret_run(ctx: click.Context, env_specs: tuple[str, ...], command: tuple[str, ...]) -> None:
    """Run COMMAND with secrets in its environment, its output masked (use `--` before it).

    Values are resolved in memory and set only in the command's environment, never in its
    arguments or a file. Everything the command prints is masked, so no value reaches the
    terminal or an agent. Exits with the command's own status.
    """
    as_json = _as_json(ctx, False)
    if as_json:
        # The command's own output is plain text: never mix it into machine-readable stdout.
        _secret_fail(
            op_secrets.SecretError(
                op_secrets.KIND_USAGE,
                "`secret run` streams the command's own output, so it has no --json form.",
                hint="Run it without --json.",
            ),
            as_json=True,
        )
    op_secrets.disable_core_dumps()
    config = _load_config()
    try:
        references = dict(op_secrets.parse_env_spec(spec) for spec in env_specs)
        if len(references) != len(env_specs):
            raise op_secrets.SecretError(
                op_secrets.KIND_USAGE, "Each --env must name a different variable."
            )
        values = op_secrets.run_sync(op_secrets.resolve_references(config, references))
        status = op_secrets.run_child(
            command,
            values,
            base_env=os.environ,
            stdout=sys.stdout.buffer,
            stderr=sys.stderr.buffer,
        )
        values.clear()
    except op_secrets.SecretError as exc:
        _secret_fail(exc, as_json=as_json)
    raise SystemExit(status)


@secret.command("share", epilog=help_text.SECRET_SHARE_EPILOG)
@click.option("--vault", required=True, help="Vault title or id, as listed in onepassword_vaults.")
@click.option("--item", required=True, help="Item id, or its title when only one item has it.")
@click.option(
    "--to",
    "recipients",
    multiple=True,
    help="Email of a person who may open the link (repeatable); they must verify it.",
)
@click.option(
    "--expires",
    default=None,
    help=f"How long the link lasts: {', '.join(op_secrets.SHARE_DURATIONS)} "
    "(default: the account's default expiry, never above its maximum).",
)
@click.option("--single-view", is_flag=True, help="Each recipient can open it only once.")
@click.option(
    "--anyone",
    is_flag=True,
    help="Make a link anyone can open (no recipients); asks a second confirmation.",
)
@click.option("--json", "as_json_flag", is_flag=True, hidden=True, help="Refused: no JSON form.")
@click.pass_context
def secret_share(
    ctx: click.Context,
    vault: str,
    item: str,
    recipients: tuple[str, ...],
    expires: str | None,
    single_view: bool,
    anyone: bool,
    as_json_flag: bool,
) -> None:
    """Create a 1Password share link for an item, for a person at a terminal to hand out.

    Recipients are verified by email. The link is shown on the terminal only: never in JSON, a
    log or the clipboard. It is a capability, not the secret. No item value is shown; the item is
    read in memory only because the SDK needs it to create the link.
    """
    as_json = _as_json(ctx, as_json_flag)
    op_secrets.disable_core_dumps()
    config = _load_config()
    ask_the_user = (
        "Ask the user to run this themselves in their own terminal window (not through the "
        "agent's shell, and not with the `!` prefix, which gives no real terminal): "
        f"blumkin --profile {shlex.quote(config.profile)} secret share "
        f"--vault {shlex.quote(vault)} --item {shlex.quote(item)}"
        # Recipients are never repeated: what looks like an address could be a pasted value, and
        # the person types the real ones themselves.
        + " --to EMAIL" * max(1, len(recipients))
        + (
            f" --expires {expires}"
            if expires in op_secrets.SHARE_DURATIONS
            else (" --expires DURATION" if expires is not None else "")
        )
        + (" --single-view" if single_view else "")
        + (" --anyone" if anyone else "")
    )
    try:
        if as_json:
            raise op_secrets.SecretError(
                op_secrets.KIND_USAGE,
                "`secret share` has no --json form: the link is shown on the terminal only.",
                hint="Run it without --json, in your own terminal window.",
            )
        tty = op_secrets.real_tty()
        if tty is None:
            raise op_secrets.SecretError(
                op_secrets.KIND_HUMAN_REQUIRED,
                "Sharing an item is for a person at a terminal: an agent cannot confirm it, and "
                "the link must not pass through one.",
                hint=ask_the_user,
            )
        op_secrets.check_vault_allowed(config, vault)
        cleaned, checked_expires = op_secrets.check_share_request(
            recipients, expires, anyone=anyone
        )
        # Resolve the vault, item, policy and recipients first so nobody confirms for nothing.
        started = time.monotonic()
        plan = op_secrets.run_sync(
            op_secrets.prepare_share(
                config,
                vault,
                item,
                cleaned,
                checked_expires,
                anyone=anyone,
                single_view=single_view,
            )
        )
        # One SDK time budget across both phases; the time spent at the prompt is not counted.
        remaining = op_secrets.HARD_TIMEOUT_SECONDS - (time.monotonic() - started)
        if remaining <= 0:
            # Checked before the prompt, so nobody confirms for nothing. Nothing was started, so
            # no link can exist: this is a plain timeout.
            raise op_secrets.SecretError(
                op_secrets.KIND_FAILED,
                "1Password did not answer in time, so no link was created.",
                hint="Unlock the 1Password desktop app (or check the network), then retry.",
            )
        op_secrets.confirm_share(tty, plan)
        link = op_secrets.run_sync(
            op_secrets.create_share(config, vault, plan, deadline=time.monotonic() + remaining),
            link=True,
            timeout=remaining,
            wrote=True,
        )
        shared = plan
        if op_secrets.real_tty(needs_stderr=False) is None:
            # The terminal went away while the link was being made: never print it elsewhere.
            raise op_secrets.SecretError(
                op_secrets.KIND_FAILED,
                "The terminal closed before the link could be shown, so it was not printed.",
                hint="Check the item's sharing history in 1Password, revoke the link, and retry.",
            )
    except op_secrets.SecretError as exc:
        _secret_fail(exc, as_json=as_json)
    # The link goes to the terminal only (never JSON, a log or the clipboard).
    try:
        _show_share_link(shared, link)
    except OSError, ValueError:
        _secret_fail(
            op_secrets.SecretError(
                op_secrets.KIND_FAILED,
                "A link was created but it may not have been fully shown, so it was not shown "
                "again.",
                hint=(
                    "Check the item's sharing history in 1Password, revoke the link, and retry "
                    "(a retry could leave two active links)."
                ),
            ),
            as_json=False,
        )


@main.group(epilog=help_text.TASKS_EPILOG)
def tasks() -> None:
    """Named reusable prompt templates from `~/.config/blumkin/tasks/*.md`.

    No network, no auth. blumkin surfaces templates and can create, update, or
    delete them; you (or an agent) match the request to a `Trigger:` line,
    confirm the pick, and run the `Prompt:` block. blumkin ships no matcher and
    never calls a model.
    """


@tasks.command("create", epilog=help_text.TASKS_CREATE_EPILOG)
@click.option(
    "--name",
    "name",
    required=True,
    help="File stem (lowercase letters, digits, '.', '_', '-').",
)
@click.option("--prompt", "prompt", required=True, help="Prompt: block body (multi-line OK).")
@click.option("--title", "title", default="", help="Optional # Title line.")
@click.option("--trigger", "trigger", default="", help="Optional one-line Trigger: field.")
@click.option("--input", "input", default="", help="Optional one-line Input: field.")
@click.option("--output", "output", default="", help="Optional one-line Output: field.")
@click.option(
    "--force",
    "force",
    is_flag=True,
    help="Overwrite an existing template file at the destination path.",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def tasks_create_cmd(
    ctx: click.Context,
    name: str,
    prompt: str,
    title: str,
    trigger: str,
    input: str,
    output: str,
    force: bool,
    as_json_flag: bool,
) -> None:
    """Write a new `tasks/<name>.md` prompt template.

    Destination is the active profile's `tasks/` directory when that directory
    already exists; otherwise `<config-dir>/tasks/`. Refuses to overwrite
    without `--force`. Bad names and multi-line one-line fields exit 2.
    """
    _dispatch_local(
        ctx,
        "tasks.create",
        {
            "force": force,
            "input": input,
            "name": name,
            "output": output,
            "prompt": prompt,
            "title": title,
            "trigger": trigger,
        },
        human=format_tasks_create_human,
        as_json_flag=as_json_flag,
    )


@tasks.command("delete", epilog=help_text.TASKS_DELETE_EPILOG)
@click.option(
    "--name",
    "name",
    required=True,
    help="Template name (a unique prefix works).",
    shell_complete=completion_values.task_names,
)
@click.option(
    "--yes",
    "yes",
    is_flag=True,
    help="Confirm deletion (required unless --dry-run).",
)
@click.option(
    "--dry-run",
    "dry_run",
    is_flag=True,
    help="Show the path that would be removed; do not delete.",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def tasks_delete_cmd(
    ctx: click.Context, name: str, yes: bool, dry_run: bool, as_json_flag: bool
) -> None:
    """Remove a `tasks/<name>.md` template file.

    Unknown name exits 5; conflict or ambiguous prefix exits 2. Deletion
    requires `--yes`; `--dry-run` prints the path without removing it.
    """
    _dispatch_local(
        ctx,
        "tasks.delete",
        {"dry_run": dry_run, "name": name, "yes": yes},
        human=format_tasks_delete_human,
        as_json_flag=as_json_flag,
    )


@tasks.command("list", epilog=help_text.TASKS_LIST_EPILOG)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def tasks_list_cmd(ctx: click.Context, as_json_flag: bool) -> None:
    """List every template: name, title, trigger, input, output (not the prompt).

    Empty output means no `tasks/` directory. The active profile's
    `profiles/<name>/tasks/` is merged on top of the config-dir one; a template
    that differs between the two is flagged (`conflict: true`).
    """
    _dispatch_local(ctx, "tasks.list", {}, human=format_tasks_list_human, as_json_flag=as_json_flag)


@tasks.command("show", epilog=help_text.TASKS_SHOW_EPILOG)
@click.option(
    "--name",
    "name",
    required=True,
    help="Template name (a unique prefix works).",
    shell_complete=completion_values.task_names,
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def tasks_show_cmd(ctx: click.Context, name: str, as_json_flag: bool) -> None:
    """Show one template in full, including its `Prompt:` block.

    Unknown name exits 5 (not_found); an ambiguous prefix exits 2 (usage_error)
    with the candidates; a template that conflicts across the two dirs exits 2. A
    template with no usable `**Prompt:**` blockquote also exits 2, naming the file
    and the format, rather than succeeding with an empty prompt; the file is not changed.
    """
    _dispatch_local(
        ctx,
        "tasks.show",
        {"name": name},
        human=format_tasks_show_human,
        as_json_flag=as_json_flag,
    )


@tasks.command("update", epilog=help_text.TASKS_UPDATE_EPILOG)
@click.option(
    "--name",
    "name",
    required=True,
    help="Template name (a unique prefix works).",
    shell_complete=completion_values.task_names,
)
@click.option("--title", "title", default=None, help="Replace the # Title line.")
@click.option("--trigger", "trigger", default=None, help="Replace the Trigger: field.")
@click.option("--input", "input", default=None, help="Replace the Input: field.")
@click.option("--output", "output", default=None, help="Replace the Output: field.")
@click.option("--prompt", "prompt", default=None, help="Replace the Prompt: block body.")
@click.option(
    "--append-prompt",
    "append_prompt",
    default=None,
    help="Add this text after the end of the Prompt: block (instead of resending it all).",
)
@click.option(
    "--replace-old",
    "replace_old",
    default=None,
    help="With --replace-new: the passage of the prompt to change; it must match exactly once.",
)
@click.option(
    "--replace-new",
    "replace_new",
    default=None,
    help="With --replace-old: the text that takes its place (empty to delete the passage).",
)
@click.option("--json", "as_json_flag", is_flag=True, help="Machine-readable JSON on stdout.")
@click.pass_context
def tasks_update_cmd(
    ctx: click.Context,
    name: str,
    title: str | None,
    trigger: str | None,
    input: str | None,
    output: str | None,
    prompt: str | None,
    append_prompt: str | None,
    replace_old: str | None,
    replace_new: str | None,
    as_json_flag: bool,
) -> None:
    """Update fields on an existing template; unspecified fields are preserved.

    Unknown name exits 5; conflict or ambiguous prefix exits 2. Pass at least
    one of `--title` / `--trigger` / `--input` / `--output` / `--prompt` /
    `--append-prompt` / `--replace-old` with `--replace-new`.
    """
    arguments: dict[str, object] = {"name": name}
    if append_prompt is not None:
        arguments["append_prompt"] = append_prompt
    if replace_old is not None:
        arguments["replace_old"] = replace_old
    if replace_new is not None:
        arguments["replace_new"] = replace_new
    if title is not None:
        arguments["title"] = title
    if trigger is not None:
        arguments["trigger"] = trigger
    if input is not None:
        arguments["input"] = input
    if output is not None:
        arguments["output"] = output
    if prompt is not None:
        arguments["prompt"] = prompt
    _dispatch_local(
        ctx,
        "tasks.update",
        arguments,
        human=format_tasks_update_human,
        as_json_flag=as_json_flag,
    )


completion_values.wire(main)  # value completers for every matching parameter, in one place

if __name__ == "__main__":
    main(obj={})
