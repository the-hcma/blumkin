"""One execution path for every provider-backed skill.

:func:`run_skill` takes a skill id and a plain argument dict (the shape the CLI
callbacks and the MCP server both produce), applies the catalog's ``param`` /
``coerce`` metadata plus a small set of per-skill preprocessors, runs the consent
and add-on-scope gates, and calls the matching :class:`WorkspaceProvider` method.
Exceptions propagate unchanged - callers classify them with
:func:`blumkin.skills.errors.classify_exception`.
"""

from __future__ import annotations

import difflib
from collections.abc import Callable
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from blumkin.booking_guard import GUARDED_SKILLS, check_booking
from blumkin.compose_state import clear_composed, record_composed, seconds_since_composed
from blumkin.config import BlumkinConfig
from blumkin.contacts import people_context
from blumkin.output import emit_warning
from blumkin.providers import get_provider
from blumkin.providers.kind import ProviderKind
from blumkin.read_state import record_read, seconds_since_read
from blumkin.skills import (
    CHANNEL_EDIT_SKILLS,
    CHANNEL_FILES_SKILLS,
    CHANNEL_MANAGE_SKILLS,
    CHANNEL_SKILLS,
    CHANNEL_WRITE_SKILLS,
    CONFIG_SKILLS,
    DOCS_SKILLS,
    DRIVE_SKILLS,
    PERSONAL_ACCOUNT_UNSUPPORTED_SKILLS,
    SKILL_METHOD_OVERRIDES,
    WO1162425_SKILLS,
    describe_skill,
)
from blumkin.skills.calendar import parse_local_datetime
from blumkin.skills.calendar_leave import leave_view
from blumkin.skills.calendar_writes import (
    google_transparency,
    normalize_show_as,
    parse_duration,
    parse_recurrence,
)
from blumkin.skills.docs_read import docs_read
from blumkin.skills.errors import (
    ConsentRequiredError,
    EmitCooldownError,
    FreshnessRequiredError,
    ScopeAddonDisabledError,
)
from blumkin.tasks import tasks_create, tasks_delete, tasks_list, tasks_show, tasks_update

# Skills that retire a draft id for good - its compose-cooldown record (and, for
# chat, the stashed content) is no longer meaningful once the draft is sent,
# edited, or deleted. Value is the raw argument key holding that draft id.
_COMPOSE_CLEAR_SKILLS: dict[str, str] = {
    "chat.edit": "draft_id",
    "channel.edit": "draft_id",
    "channel.send": "draft_id",
    "chat.send": "draft_id",
    "mail.cancel-send": "id",
    "mail.delete-draft": "id",
    "mail.send-draft": "id",
}

# Draft skills that take a draft `id` which a provider may know under two ids (Gmail shows a
# draft's message id but acts on its draft id, issue #718). The id is made canonical before the
# cooldown gate, so the compose record, the gate and the clear all use one identity.
_CANONICAL_DRAFT_SKILLS = frozenset({"mail.delete-draft", "mail.send-draft", "mail.update-draft"})

# Skills whose payload carries a fresh/edited ``{"draft": {"id": ...}}`` - each
# call (re)stamps that draft's compose timestamp, so an edit right before send
# restarts the cooldown rather than grandfathering in the original compose time.
# Chat's compose skills (``chat.draft`` / ``chat.edit-draft``) are not listed
# here - each provider's implementation stamps its own draft id directly (with
# stashed content the generic hook below has no way to produce).
_COMPOSE_RECORD_SKILLS: frozenset[str] = frozenset(
    {"mail.draft", "mail.forward", "mail.reply", "mail.update-draft"}
)

# CONFIG_SKILLS handlers: async, take the resolved kwargs plus `config`, touch no
# provider. Keyed by skill id.
_CONFIG_HANDLERS: dict[str, Callable[..., Any]] = {
    "docs.read": docs_read,
    "people.context": people_context,
    "tasks.create": tasks_create,
    "tasks.delete": tasks_delete,
    "tasks.list": tasks_list,
    "tasks.show": tasks_show,
    "tasks.update": tasks_update,
}

# Either key satisfies the notify gate. The MCP server maps its synthetic
# ``confirm`` boolean onto ``yes`` before calling run_skill.
_CONSENT_KEYS = ("yes", "confirm")

# `emit` skills gated on the confirm cooldown (issue #365): skill id -> the raw
# argument key holding the id of the artifact that must have sat composed for
# at least ``preferences.confirm_cooldown_seconds``. Skills that produce or edit
# such an artifact stamp/clear it via ``_COMPOSE_RECORD_SKILLS`` /
# ``_COMPOSE_CLEAR_SKILLS`` above (or, for chat, their own `CONFIG_SKILLS` handler).
# ``calendar.update`` is gated the same way: ``calendar.create`` stamps the new
# event's id directly (mirroring chat's compose skills, since its payload shape
# is ``{"event": {"id": ...}}``, not the generic ``{"draft": {"id": ...}}``), so
# an update landing right after create (typically the one that first adds
# attendees) must clear the cooldown first. Editing a pre-existing event (never
# composed this session) has no record and fails open, same as everywhere else.
# ``calendar.update`` is further narrowed by ``_COOLDOWN_GATE_REQUIRES_ARG``
# below: only an update that actually adds/replaces attendees (``--with``) is
# gated - a plain edit (subject/time/location/body) to a just-created event is
# not a notification and must not be blocked by this.
_COOLDOWN_GATED_SKILLS: dict[str, str] = {
    "calendar.update": "event_id",
    "channel.edit": "draft_id",
    "channel.send": "draft_id",
    "chat.edit": "draft_id",
    "chat.send": "draft_id",
    "mail.send-draft": "id",
}

# Skill id -> raw argument key that must be present (not None) for the
# cooldown gate to apply at all. Skills absent here are always gated once
# composed. Note: an *explicit* empty list (`with: []`, clearing all
# attendees) still counts as present - it is a real attendee-list change
# (Google patches an empty attendees array with sendUpdates="all", which
# notifies removed attendees) and must not silently bypass the gate. The CLI's
# repeated `--with EMAIL` flag can never itself produce this shape (each
# occurrence requires a value, so it is either omitted -> None, or has at
# least one address); an MCP caller passing a literal `with: []` is the only
# way to reach it, which is exactly what this `is None` check (not a
# truthiness check) is guarding.
_COOLDOWN_GATE_REQUIRES_ARG: dict[str, str] = {
    "calendar.update": "with",
}

# Skill id -> what EmitCooldownError.agent_instructions tells the agent to show
# the user before confirming (issue #365 review): calendar.update's cooldown is
# only ever about attendees, so point at the event details relevant to that
# decision (subject/start/end/agenda/attendees), same shape `calendar
# create`/`calendar get` already print - not the mail/chat-flavoured default.
_COOLDOWN_ARTIFACT_SUMMARY: dict[str, str] = {
    "calendar.update": (
        "the event's subject, start/end time, agenda, and the attendees about to be added/replaced"
    ),
}

# RSVP/cancel skills gated on a fresh `calendar.get` read (issue #365): skill id
# -> the raw argument key holding the event id that must have been read via
# `calendar.get` within `preferences.rsvp_freshness_seconds`. Unlike the
# cooldown gate above, a missing/expired read record is a *violation*, not an
# unprovable-so-let-it-through case - the whole point is to stop the agent
# acting on an id it has not just looked at. `calendar.accept` / `decline` /
# `tentative`'s `--today-pending` bulk mode carries no explicit `event_id`
# (each of those ids is read via `calendar.today` a moment earlier, inside the
# same call, so freshness is inherent rather than gated here); this dict is
# only consulted when the raw argument is present.
_FRESHNESS_GATED_SKILLS: dict[str, str] = {
    "calendar.accept": "event_id",
    "calendar.cancel": "event_id",
    "calendar.decline": "event_id",
    "calendar.remove-cancelled": "event_id",
    "calendar.tentative": "event_id",
}

# Skills in `_FRESHNESS_GATED_SKILLS` that also accept a `--calendar` selector
# of their own (only `calendar.cancel` - `accept`/`decline`/`tentative` always
# act through Graph/Google's flat per-mailbox event lookup and have no
# `--calendar` argument at all). These must match the *exact* calendar
# `calendar.get` was read with, since a fresh read of event "X" in calendar A
# must not satisfy the gate for a different event "X" in calendar B (Graph
# event ids are only unique within a calendar for calendar-scoped lookups).
# Skills without a `--calendar` argument have no selector to match against,
# so they accept a read of that event id under *any* calendar instead - see
# `read_state.seconds_since_read`'s `any_calendar` parameter.
_FRESHNESS_GATED_SKILLS_WITH_CALENDAR_ARG: frozenset[str] = frozenset({"calendar.cancel"})

# `calendar.get`'s successful payload (`{"event": {"id": ...}}`) stamps that
# event id's read-freshness record - see `_apply_read_state` below.
_READ_RECORD_SKILLS: frozenset[str] = frozenset({"calendar.get"})

_DOCS_SCOPES_MESSAGE = (
    "docs create / docs update need the Files.ReadWrite Graph scope, which is off. "
    "They read and write a .docx in your OneDrive."
)
_DOCS_SCOPES_HINT = (
    "Set docs_scopes = true in config.toml (once the tenant has granted "
    "Files.ReadWrite), delete the token cache and auth record, then run "
    "`blumkin auth login`. On a Google profile no toggle is needed."
)
_DRIVE_SCOPES_MESSAGE = (
    "drive skills need the Files.ReadWrite Graph scope on Microsoft, which is off "
    "(the same grant docs create uses - there is no separate drive toggle)."
)
_DRIVE_SCOPES_HINT = (
    "Set docs_scopes = true in config.toml (once the tenant has granted "
    "Files.ReadWrite), delete the token cache and auth record, then run "
    "`blumkin auth login`. On a Google profile no toggle is needed."
)
_CHANNEL_SCOPES_MESSAGE = (
    "channel list / last / thread / attachments and team list need the Teams channel Graph "
    "scopes "
    "(Team.ReadBasic.All, Channel.ReadBasic.All, ChannelMessage.Read.All), which are off. "
    "ChannelMessage.Read.All needs tenant admin consent."
)
_CHANNEL_WRITE_MESSAGE = (
    "channel draft / channel send need the Teams channel post scope (ChannelMessage.Send "
    "plus the read scopes), which is off."
)
_CHANNEL_EDIT_MESSAGE = (
    "channel edit-draft / edit / delete need the Teams channel scope ChannelMessage.ReadWrite "
    "(plus the read scopes), which is off. ChannelMessage.ReadWrite needs tenant admin consent."
)
_CHANNEL_EDIT_HINT = (
    "Set channel_edit_scopes = true in config.toml once the tenant admin has consented to "
    "ChannelMessage.ReadWrite, delete the token cache and auth record, then run `blumkin auth "
    "login`. Nothing was sent to Graph. Channels are Microsoft Teams only."
)
_CHANNEL_FILES_MESSAGE = (
    "channel files list / mkdir need the Files.ReadWrite.All scope (plus the channel read "
    "scopes), which is off. Files.ReadWrite.All may need tenant admin consent, depending on "
    "tenant policy."
)
_CHANNEL_FILES_HINT = (
    "Set channel_files_scopes = true in config.toml once Files.ReadWrite.All is consented to "
    "(your tenant may need an admin for that), delete the token cache and auth record, then "
    "run `blumkin auth login`. Nothing was sent to Graph. If your profile's app cannot be "
    "granted it (a Microsoft-owned app such as the Azure CLI cannot), use an app registration "
    "of your own. "
    "Channels are Microsoft Teams only."
)
_CHANNEL_MANAGE_MESSAGE = (
    "channel create / members and team members need the Teams scopes Channel.Create, "
    "ChannelMember.ReadWrite.All and TeamMember.Read.All (plus the channel read scopes), which "
    "are off. They may need tenant admin consent."
)
_CHANNEL_MANAGE_HINT = (
    "Set channel_manage_scopes = true in config.toml once the tenant admin has consented to "
    "Channel.Create, ChannelMember.ReadWrite.All and TeamMember.Read.All, delete the token "
    "cache and auth record, then run `blumkin auth login`. Nothing was sent to Graph. Channels "
    "are Microsoft Teams only."
)
_CHANNEL_WRITE_HINT = (
    "Set channel_write_scopes = true in config.toml, delete the token cache and auth record, "
    "then run `blumkin auth login`. Nothing was sent to Graph. Channels are Microsoft Teams "
    "only."
)
_CHANNEL_SCOPES_HINT = (
    "Set channel_scopes = true in config.toml once the tenant admin has consented, delete "
    "the token cache and auth record, then run `blumkin auth login`. Nothing was sent to "
    "Graph. Channels are Microsoft Teams only."
)
_WO1162425_MESSAGE = (
    "WO1162425 add-on scopes are disabled. Calendar, mail, and chat read "
    "skills work without them; chat write, meeting skills, people resolve, "
    "and mail auto-reply do not."
)
_WO1162425_HINT = (
    "Set wo1162425_scopes = true in config.toml once Remedy WO1162425 has "
    "granted its add-ons (at least Chat.ReadWrite, MailboxSettings.ReadWrite, "
    "OnlineMeetings.ReadWrite, People.Read; see HANDOFF.md, some asks may still "
    "be pending), then delete "
    "the token cache and auth record and run `blumkin auth login`."
)
_PERSONAL_ACCOUNT_MESSAGE = (
    "This skill needs Teams/People-directory Graph scopes that a personal "
    'Microsoft Account (account_type = "personal") can never be granted.'
)
_PERSONAL_ACCOUNT_HINT = (
    "Not available for personal Microsoft accounts. Use a work/school profile "
    '(account_type = "organizational") for chat, meeting, and people resolve skills.'
)
_YES_HINT_DEFAULT = "This action notifies other people. Re-run the command with --yes to confirm."
_YES_HINT_AUTO_REPLY = (
    "This changes your mailbox auto-reply setting. Re-run the command with --yes to confirm."
)
_YES_HINT_TRANSCRIPTION = (
    "This changes a meeting setting (allowTranscription). Re-run the command with --yes to confirm."
)

# Skill ids whose payload shape is `{"items": [...], ...}` with per-item
# `body_preview` - the six read/list/search skills issue #257 targets. Both
# `--fields` and the default body_preview truncation apply only to these.
_ITEMS_SKILLS: frozenset[str] = frozenset(
    {"calendar.freebusy", "calendar.view", "mail.inbox", "mail.list", "mail.search", "mail.thread"}
)
_BODY_PREVIEW_TRUNCATE_LEN = 150


def _apply_compose_state(
    skill_id: str, arguments: dict[str, Any], payload: dict[str, Any], config: BlumkinConfig
) -> None:
    """Stamp/clear the compose-cooldown record after a successful call (issue #365).

    Best-effort: the provider call already succeeded by the time this runs, so a
    filesystem error persisting the record must never turn a real success (e.g. a
    sent email) into a reported failure - that would invite a retry that sends it
    twice. Log a warning and move on instead of letting ``OSError`` propagate.
    """
    try:
        if skill_id in _COMPOSE_RECORD_SKILLS:
            draft_id = (payload.get("draft") or {}).get("id")
            if isinstance(draft_id, str) and draft_id:
                record_composed(config, draft_id)
        elif skill_id in _COMPOSE_CLEAR_SKILLS:
            draft_id = arguments.get(_COMPOSE_CLEAR_SKILLS[skill_id])
            if isinstance(draft_id, str) and draft_id:
                clear_composed(config, draft_id)
    except OSError as exc:
        emit_warning(
            f"{skill_id} succeeded, but the confirm-cooldown record was not saved "
            f"({type(exc).__name__})"
        )


def _apply_read_state(
    skill_id: str, arguments: dict[str, Any], payload: dict[str, Any], config: BlumkinConfig
) -> None:
    """Stamp the read-freshness record after a successful ``calendar.get`` (issue #365).

    Best-effort, same reasoning as ``_apply_compose_state``: the read already
    succeeded, so a filesystem error here must not turn that into a reported
    failure - just warn, since worst case a later RSVP/cancel on this event
    re-fails the freshness gate and the agent re-reads it.
    """
    if skill_id not in _READ_RECORD_SKILLS:
        return
    try:
        event_id = (payload.get("event") or {}).get("id")
        if isinstance(event_id, str) and event_id:
            record_read(config, event_id, calendar=arguments.get("calendar"))
    except OSError as exc:
        emit_warning(
            f"{skill_id} succeeded, but the read-freshness record was not saved "
            f"({type(exc).__name__})"
        )


async def _with_canonical_draft_id(
    arguments: dict[str, Any], config: BlumkinConfig, provider: Any | None
) -> dict[str, Any]:
    """`arguments` with `id` replaced by the provider's canonical draft id, when it has one.

    A provider with a single id (no resolver) or a call with no id leaves the arguments as they
    were. A resolver that fails, or answers with no id, is not skipped: the draft's cooldown is
    recorded under its canonical id, so falling back to the caller's id would let a send slip
    past the gate. The error is reported before anything is sent, edited or deleted.
    """
    given = arguments.get("id")
    if not isinstance(given, str) or not given.strip():
        return arguments
    prov = provider if provider is not None else get_provider(config)
    resolve = getattr(prov, "mail_canonical_draft_id", None)
    if resolve is None:
        return arguments
    canonical = await resolve(draft_id=given.strip())
    if not isinstance(canonical, str) or not canonical:
        raise ValueError(f"could not resolve the draft id for {given.strip()!r}")
    return {**arguments, "id": canonical}


def _argkey(name: str) -> str:
    return name.lstrip("-").replace("-", "_")


def _consent_given(arguments: dict[str, Any]) -> bool:
    return any(bool(arguments.get(key)) for key in _CONSENT_KEYS)


def _cooldown_gate(skill_id: str, arguments: dict[str, Any], config: BlumkinConfig) -> None:
    """Refuse an `emit` skill until its composed artifact has cleared the confirm cooldown.

    A missing/unrecorded compose timestamp is treated as unknown, not a
    violation - it fails open rather than blocking on state blumkin cannot
    prove (see ``blumkin.compose_state``).
    """
    arg_key = _COOLDOWN_GATED_SKILLS.get(skill_id)
    if arg_key is None:
        return
    required_arg = _COOLDOWN_GATE_REQUIRES_ARG.get(skill_id)
    if required_arg is not None and arguments.get(required_arg) is None:
        return
    cooldown = config.preferences.confirm_cooldown_seconds
    if cooldown <= 0:
        return
    artifact_id = arguments.get(arg_key)
    if not isinstance(artifact_id, str) or not artifact_id.strip():
        return
    elapsed = seconds_since_composed(config, artifact_id.strip())
    if elapsed is None or elapsed >= cooldown:
        return
    remaining = cooldown - elapsed
    raise EmitCooldownError(
        f"{skill_id} was composed {elapsed:.0f}s ago; the confirm cooldown is {cooldown}s "
        f"({remaining:.0f}s remaining). This is not a signal to just wait and retry - "
        "confirm with the user first.",
        retry_after_seconds=remaining,
        artifact_summary=_COOLDOWN_ARTIFACT_SUMMARY.get(
            skill_id, "recipients/subject/body or message text"
        ),
    )


def _freshness_gate(skill_id: str, arguments: dict[str, Any], config: BlumkinConfig) -> None:
    """Refuse an RSVP/cancel skill until its event id has been freshly read via `calendar.get`.

    Unlike ``_cooldown_gate``, a missing or expired read record fails *closed*
    (raises) rather than open - the agent must have just looked at the event's
    current state before accepting/declining/cancelling it (see
    ``blumkin.read_state`` and issue #365). Skipped entirely when the raw
    argument is absent (the `--today-pending` bulk path, which reads each id
    via `calendar.today` immediately before acting on it - freshness is
    inherent there, not something a per-id record can usefully re-check).
    """
    arg_key = _FRESHNESS_GATED_SKILLS.get(skill_id)
    if arg_key is None:
        return
    event_id = arguments.get(arg_key)
    if not isinstance(event_id, str) or not event_id.strip():
        return
    window = config.preferences.rsvp_freshness_seconds
    if window <= 0:
        return
    event_id = event_id.strip()
    if skill_id in _FRESHNESS_GATED_SKILLS_WITH_CALENDAR_ARG:
        elapsed = seconds_since_read(config, event_id, calendar=arguments.get("calendar"))
    else:
        elapsed = seconds_since_read(config, event_id, any_calendar=True)
    if elapsed is not None and elapsed <= window:
        return
    reason = (
        f"was last read {elapsed:.0f}s ago; the freshness window is {window}s"
        if elapsed is not None
        else "has never been read with `calendar.get` this session"
    )
    raise FreshnessRequiredError(
        f"{skill_id} --event-id {event_id} {reason}. This is not a signal to just "
        "retry - read the event fresh and confirm with the user first.",
        event_id=event_id,
    )


def _tristate(arguments: dict[str, Any], on_key: str, off_key: str) -> bool | None:
    if arguments.get(on_key):
        return True
    if arguments.get(off_key):
        return False
    return None


def _zone(tz_name: str | None, config: BlumkinConfig) -> ZoneInfo:
    return ZoneInfo(tz_name or config.default_tz)


def _as_list(value: Any, *, split_commas: bool = True, strip: bool = True) -> list[str]:
    """Normalize a CLI-repeated or MCP-array arg value into a flat list of strings.

    Click's ``multiple=True`` never splits on commas itself, so a single
    ``--fields a,b`` (or ``--to``/``--cc``/...) CLI invocation arrives here as
    ``["a,b"]`` - a one-element list, not the two-element list a bare MCP string
    ``"a,b"`` would produce. Splitting every element (not just a bare top-level
    string) makes the two call shapes behave identically, so "repeatable or
    comma-separated" is true from both the CLI and MCP.
    """
    if value is None:
        return []
    parts = [value] if isinstance(value, str) else [str(part) for part in value]
    if not split_commas:
        # Do not drop an empty/whitespace-only element: for --attach (the one
        # `multiple` arg that reaches this branch), a blank path must still reach
        # `_read_attachment` and fail loudly (MailAttachError), not be silently
        # treated as "no attachment" - an empty shell variable in
        # `--attach "$maybe_unset"` should error, not silently send with nothing
        # attached.
        return [part.strip() if strip else part for part in parts]
    result: list[str] = []
    for part in parts:
        result.extend(piece.strip() for piece in part.split(",") if piece.strip())
    return result


def _coerce(value: Any, *, arg: dict[str, Any], tz_name: str | None, config: BlumkinConfig) -> Any:
    coerce = arg.get("coerce")
    if coerce == "list":
        return _as_list(value)
    if coerce == "date":
        if isinstance(value, datetime):
            return value.date()
        if isinstance(value, date):
            return value
        return date.fromisoformat(str(value))
    if coerce == "duration":
        return parse_duration(str(value))
    if coerce == "local_datetime":
        return parse_local_datetime(str(value), _zone(tz_name, config))
    if coerce == "local_midnight":
        day = value.date() if isinstance(value, datetime) else value
        if not isinstance(day, date):
            day = date.fromisoformat(str(value))
        return datetime(day.year, day.month, day.day, tzinfo=_zone(tz_name, config))
    if coerce == "raw":
        return str(value)
    if coerce == "negate_flag":
        return not bool(value)

    arg_type = arg["type"]
    if arg.get("multiple"):
        # Every `multiple` arg that comma-splits today (--to, --cc, calendar's --with,
        # --id, ...) carries its own `coerce: "list"` entry, handled above. This branch is
        # only reached by a `multiple` arg with no such override (`--attach`, and
        # `chat.draft`'s `--with`), where a bare string is one whole value and a literal
        # comma in it (a filename, a "Last, First" display name) must not be a separator.
        # An arg marked `keep_whitespace` (a file path) is passed through untrimmed.
        return _as_list(value, split_commas=False, strip=not arg.get("keep_whitespace"))
    if arg_type == "email" and isinstance(value, str) and "," in value:
        return _as_list(value)
    if arg_type == "flag":
        return bool(value)
    if arg_type == "int":
        return int(value)
    if arg_type == "datetime":
        return str(value)
    return value


# --------------------------------------------------------------------------- preprocessors


def _pp_calendar_create(kwargs: dict[str, Any], raw: dict[str, Any], config: BlumkinConfig) -> None:
    _pp_show_as(kwargs, raw, config)
    repeat = raw.get("repeat")
    count, days, until = raw.get("count"), raw.get("days"), raw.get("until")
    raw_interval = raw.get("interval")
    interval = 1 if raw_interval is None else int(raw_interval)
    if repeat is not None:
        kwargs["recurrence"] = parse_recurrence(
            repeat=str(repeat),
            count=count,
            days=days,
            interval=interval,
            until=str(until) if until is not None else None,
        )
    elif any(v is not None for v in (until, count, days)) or interval != 1:
        raise ValueError("--interval / --until / --count / --days require --repeat")


def _pp_rsvp(kwargs: dict[str, Any], raw: dict[str, Any], config: BlumkinConfig) -> None:
    if kwargs.get("today_pending") or kwargs.get("propose_start"):
        _zone(kwargs.get("tz_name") or raw.get("tz"), config)  # ZoneInfoNotFoundError -> usage


def _pp_auto_reply(kwargs: dict[str, Any], raw: dict[str, Any], config: BlumkinConfig) -> None:
    enable = _tristate(raw, "on", "off")
    kwargs["enable"] = enable
    _dirty_keys = (
        "message",
        "message_file",
        "external_message",
        "external_audience",
        "start",
        "until",
    )
    dirty = any(kwargs.get(k) is not None for k in _dirty_keys)
    if enable is None and dirty:
        raise ValueError(
            "pass --on to turn the auto-reply on (with --message / --start / ...) "
            "or --off to clear it"
        )


def _pp_show_as(kwargs: dict[str, Any], raw: dict[str, Any], config: BlumkinConfig) -> None:
    """Refuse a ``--show-as`` the provider cannot honor before the booking guard reads anything."""
    if kwargs.get("show_as") is None:
        return
    if config.provider is ProviderKind.GOOGLE:
        google_transparency(kwargs["show_as"])
    else:
        normalize_show_as(kwargs["show_as"])


def _pp_tasks_delete(
    kwargs: dict[str, Any], arguments: dict[str, Any], _config: BlumkinConfig
) -> None:
    # ``--yes`` is normally gate-only (param=None); delete needs the flag in-handler
    # so ``--dry-run`` can skip consent while a real delete still requires it.
    # Accept only a real JSON/CLI true - ``bool("false")`` must never authorize.
    kwargs["yes"] = arguments.get("yes") is True or arguments.get("confirm") is True


_PREPROCESSORS: dict[str, Callable[[dict[str, Any], dict[str, Any], BlumkinConfig], None]] = {
    "calendar.accept": _pp_rsvp,
    "calendar.create": _pp_calendar_create,
    "calendar.decline": _pp_rsvp,
    "calendar.tentative": _pp_rsvp,
    "calendar.update": _pp_show_as,
    "mail.auto-reply": _pp_auto_reply,
    "tasks.delete": _pp_tasks_delete,
}


# --------------------------------------------------------------------------- gates


# Skills whose ``--dry-run`` changes nothing, so it needs no ``--yes``.
_DRY_RUN_SKIPS_CONSENT: frozenset[str] = frozenset(
    {
        "channel.create",
        "channel.members.add",
        "channel.members.remove",
        "channel.members.set-role",
        "tasks.delete",
    }
)


def _consent_mode(skill_id: str, spec_args: list[dict[str, Any]]) -> str:
    if skill_id == "mail.auto-reply":
        return "auto_reply"
    if skill_id == "meeting.transcription":
        return "transcription"
    requires_yes = any(a["name"] == "--yes" and a.get("required") for a in spec_args)
    return "always" if requires_yes else "never"


def _run_gates(
    skill_id: str, spec_args: list[dict[str, Any]], arguments: dict[str, Any], config: BlumkinConfig
) -> None:
    # docs create / update need Files.ReadWrite on Microsoft (docs_scopes opt-in);
    # Google carries its own grant and needs no toggle.
    if (
        skill_id in DOCS_SKILLS
        and config.provider is ProviderKind.MICROSOFT
        and not config.docs_scopes
    ):
        raise ScopeAddonDisabledError(_DOCS_SCOPES_MESSAGE, hint=_DOCS_SCOPES_HINT)

    # channel read skills need the Teams channel scopes (channel_scopes opt-in, issue #850).
    if (
        skill_id in CHANNEL_SKILLS
        and config.provider is ProviderKind.MICROSOFT
        and config.account_type != "personal"
        and not config.channel_scopes
    ):
        raise ScopeAddonDisabledError(_CHANNEL_SCOPES_MESSAGE, hint=_CHANNEL_SCOPES_HINT)

    # channel post skills need the write toggle, which also turns the read scopes on (#856).
    if (
        skill_id in CHANNEL_WRITE_SKILLS
        and config.provider is ProviderKind.MICROSOFT
        and config.account_type != "personal"
        and not config.channel_write_scopes
    ):
        raise ScopeAddonDisabledError(_CHANNEL_WRITE_MESSAGE, hint=_CHANNEL_WRITE_HINT)

    # editing and deleting your own posts needs ChannelMessage.ReadWrite (issue #860).
    if (
        skill_id in CHANNEL_EDIT_SKILLS
        and config.provider is ProviderKind.MICROSOFT
        and config.account_type != "personal"
        and not config.channel_edit_scopes
    ):
        raise ScopeAddonDisabledError(_CHANNEL_EDIT_MESSAGE, hint=_CHANNEL_EDIT_HINT)

    # a channel's Files need Files.ReadWrite.All (issue #874).
    if (
        skill_id in CHANNEL_FILES_SKILLS
        and config.provider is ProviderKind.MICROSOFT
        and config.account_type != "personal"
        and not config.channel_files_scopes
    ):
        raise ScopeAddonDisabledError(_CHANNEL_FILES_MESSAGE, hint=_CHANNEL_FILES_HINT)

    # creating a channel and managing members need their own toggle (issue #942).
    if (
        skill_id in CHANNEL_MANAGE_SKILLS
        and config.provider is ProviderKind.MICROSOFT
        and config.account_type != "personal"
        and not config.channel_manage_scopes
    ):
        raise ScopeAddonDisabledError(_CHANNEL_MANAGE_MESSAGE, hint=_CHANNEL_MANAGE_HINT)

    # drive skills reuse the same Microsoft grant (Files.ReadWrite via docs_scopes);
    # Google carries `drive` in its standard scope set (fail-fast in get_credentials).
    if (
        skill_id in DRIVE_SKILLS
        and config.provider is ProviderKind.MICROSOFT
        and not config.docs_scopes
    ):
        raise ScopeAddonDisabledError(_DRIVE_SCOPES_MESSAGE, hint=_DRIVE_SCOPES_HINT)

    # personal Microsoft Account (account_type = "personal", issue #297): chat/
    # meeting/people.resolve skills need Teams/People-directory scopes an MSA can
    # never be granted - fail closed instead of a Graph 400/403.
    if (
        skill_id in PERSONAL_ACCOUNT_UNSUPPORTED_SKILLS
        and config.provider is ProviderKind.MICROSOFT
        and config.account_type == "personal"
    ):
        raise ScopeAddonDisabledError(_PERSONAL_ACCOUNT_MESSAGE, hint=_PERSONAL_ACCOUNT_HINT)

    # wo1162425 add-on scopes (Microsoft only)
    needs_addon = skill_id in WO1162425_SKILLS
    if skill_id == "mail.auto-reply" and _tristate(arguments, "on", "off") is not None:
        needs_addon = True
    if needs_addon and config.provider is ProviderKind.MICROSOFT and not config.wo1162425_scopes:
        raise ScopeAddonDisabledError(_WO1162425_MESSAGE, hint=_WO1162425_HINT)

    # --yes / confirm
    mode = _consent_mode(skill_id, spec_args)
    if (
        mode == "always"
        and not (arguments.get("dry_run") is True and skill_id in _DRY_RUN_SKIPS_CONSENT)
        and not _consent_given(arguments)
    ):
        raise ConsentRequiredError("--yes is required for this command", hint=_YES_HINT_DEFAULT)
    if mode == "auto_reply":
        if _tristate(arguments, "on", "off") is not None and not _consent_given(arguments):
            raise ConsentRequiredError(
                "--yes is required for this command", hint=_YES_HINT_AUTO_REPLY
            )
    if mode == "transcription":
        if arguments.get("enable") and not _consent_given(arguments):
            raise ConsentRequiredError(
                "--yes is required for this command", hint=_YES_HINT_TRANSCRIPTION
            )


def _run_late_gates(skill_id: str, arguments: dict[str, Any], config: BlumkinConfig) -> None:
    """The gates keyed by an id, run once the cheap gates passed and a draft id is canonical."""
    # confirm cooldown (issue #365) - only reachable once --yes/confirm passed above.
    _cooldown_gate(skill_id, arguments, config)
    # RSVP/cancel freshness (issue #365) - same reachability precondition.
    _freshness_gate(skill_id, arguments, config)


# --------------------------------------------------------------------------- entry point


def skill_method_name(skill_id: str) -> str:
    return SKILL_METHOD_OVERRIDES.get(skill_id) or skill_id.replace(".", "_").replace("-", "_")


async def run_skill(
    skill_id: str,
    arguments: dict[str, Any],
    *,
    config: BlumkinConfig,
    provider: Any | None = None,
) -> dict[str, Any]:
    """Dispatch one skill: coerce args, run the gates + preprocessor, call the provider."""
    spec = describe_skill(skill_id)
    if spec is None:
        raise ValueError(f"unknown skill: {skill_id}")

    _run_gates(skill_id, spec.args, arguments, config)
    if skill_id in _CANONICAL_DRAFT_SKILLS:
        arguments = await _with_canonical_draft_id(arguments, config, provider)
    _run_late_gates(skill_id, arguments, config)

    tz_name = arguments.get("tz")
    kwargs: dict[str, Any] = {}
    for arg in spec.args:
        param = arg["param"]
        if param is None:
            continue
        key = _argkey(arg["name"])
        if key not in arguments or arguments[key] is None:
            continue
        kwargs[param] = _coerce(arguments[key], arg=arg, tz_name=tz_name, config=config)

    preprocess = _PREPROCESSORS.get(skill_id)
    if preprocess is not None:
        preprocess(kwargs, arguments, config)

    booking: dict[str, Any] | None = None
    if skill_id in CONFIG_SKILLS:
        payload = await _CONFIG_HANDLERS[skill_id](config=config, **kwargs)
    else:
        prov = provider if provider is not None else get_provider(config)
        if skill_id in GUARDED_SKILLS:
            # A weekend, a holiday, off-hours or a busy slot is refused before anything is
            # booked, unless the caller named the check with --allow (issue #716).
            booking = await check_booking(prov, config, skill_id, kwargs, arguments)
        method = getattr(prov, skill_method_name(skill_id))
        payload = await method(**kwargs)
    if booking is not None:
        payload = {**payload, "booking_checks": booking}
    _apply_compose_state(skill_id, arguments, payload, config)
    _apply_read_state(skill_id, arguments, payload, config)
    if skill_id == "mail.get":
        payload = _choose_headers(payload, _as_list(arguments.get("headers")))
    return _postprocess_items(skill_id, payload, arguments)


# --------------------------------------------------------------------------- postprocessing


def _suggest_fields(unknown: list[str], valid: set[str]) -> str:
    """` (did you mean 'x'?)` for names close to a valid field, or nothing."""
    close: list[str] = []
    for name in unknown:
        folded = name.casefold()
        pool = {field.casefold(): field for field in valid}
        matches = [pool[key] for key in pool if key.startswith(folded + "_")] + [
            pool[key] for key in difflib.get_close_matches(folded, list(pool), n=2, cutoff=0.7)
        ]
        close.extend(match for match in matches if match not in close)
    if not close:
        return ""
    return " (did you mean " + " or ".join(repr(name) for name in sorted(close)) + "?)"


def _filter_fields(payload: dict[str, Any], fields: list[str]) -> dict[str, Any]:
    """Narrow each ``payload["items"]`` dict to just ``fields``, in request order.

    Raises ``ValueError`` (a usage error, same as any other dispatch-layer
    ``ValueError``) naming the valid keys when a requested field does not exist
    on any item - there is nothing sensible to return for a typo'd name, and
    failing loud beats silently dropping it. Validated against the union of
    every item's keys, not just the first: some skills add a key to every item
    only conditionally (e.g. ``mail.thread --full`` adds ``body``/``body_type``
    to every item, but only when ``--full`` was passed at all), so the first
    item is not guaranteed to carry every key the rest of the response does.
    """
    items = payload.get("items")
    if not items:
        return payload
    valid: set[str] = set()
    for item in items:
        valid.update(item)
    unknown = [name for name in fields if name not in valid]
    if unknown:
        raise ValueError(
            f"unknown --fields value(s) {unknown!r}{_suggest_fields(unknown, valid)}; "
            f"valid fields are {sorted(valid)}"
        )
    narrowed = [{name: item.get(name) for name in fields} for item in items]
    # The human formatters print only these, instead of placeholders for what was not asked for.
    return {**payload, "fields": list(fields), "items": narrowed}


def _postprocess_items(
    skill_id: str, payload: dict[str, Any], arguments: dict[str, Any]
) -> dict[str, Any]:
    """Apply the issue #257 list/search shrink: unconditional truncation, then
    optional ``--fields`` narrowing. No-op for any skill outside `_ITEMS_SKILLS`
    or any payload without an ``items`` list.
    """
    if skill_id not in _ITEMS_SKILLS or not isinstance(payload.get("items"), list):
        return payload
    payload = _truncate_body_previews(payload)
    only = arguments.get("only")
    if only is not None:
        if skill_id != "calendar.view" or only != "leave":
            raise ValueError(f"unknown --only value {only!r}; the only one is 'leave'")
        payload = leave_view(payload, judge_ownership=not arguments.get("calendar"))
    fields = _as_list(arguments.get("fields"))
    if fields:
        payload = _filter_fields(payload, fields)
    return payload


def _choose_headers(payload: dict[str, Any], wanted: list[str]) -> dict[str, Any]:
    """`mail get` returns no raw headers unless asked: they run 50-70 KB of ARC and DKIM blobs.

    `--headers all` (alone or among other names) keeps every one; `--headers Date,Message-Id`
    keeps those names (any case).
    The loop and `mail export` call the provider directly and still get them all.
    """
    message = payload.get("message")
    if not isinstance(message, dict) or "headers" not in message:
        return payload
    kept = message["headers"]
    if not wanted:
        kept = None
    elif "all" not in {name.casefold() for name in wanted}:
        names = {name.casefold() for name in wanted}
        kept = [h for h in kept if str(h.get("name", "")).casefold() in names]
    narrowed = {key: value for key, value in message.items() if key != "headers"}
    if kept is not None:
        narrowed["headers"] = kept
    return {**payload, "message": narrowed}


def _truncate_body_previews(payload: dict[str, Any]) -> dict[str, Any]:
    """Cap each item's ``body_preview`` at ``_BODY_PREVIEW_TRUNCATE_LEN`` chars.

    Unconditional - runs whether or not ``--fields`` was passed - because a long
    ``body_preview`` is the actual byte-hog issue #257 reports, independent of
    field selection. Only ``body_preview`` is touched; ``mail.get`` / ``mail.thread
    --full``'s full ``body`` is out of scope.
    """
    items = payload.get("items")
    if not items:
        return payload
    truncated = []
    for item in items:
        preview = item.get("body_preview")
        if isinstance(preview, str) and len(preview) > _BODY_PREVIEW_TRUNCATE_LEN:
            item = {**item, "body_preview": preview[:_BODY_PREVIEW_TRUNCATE_LEN] + "..."}
        truncated.append(item)
    return {**payload, "items": truncated}
