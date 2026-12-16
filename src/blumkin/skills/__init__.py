"""Skill catalog and skill metadata."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from blumkin.skills.drive import DRIVE_SKILLS as DRIVE_SKILLS
from blumkin.version import get_build_info


@dataclass(frozen=True, slots=True)
class SkillSpec:
    args: list[dict[str, Any]]
    cli: list[str]
    id: str
    mutates: bool
    notifies_others: bool
    scopes: list[str]
    summary: str


# Dotted skill id -> provider method, where `id.replace(".", "_").replace("-", "_")`
# does not land on the right name.
SKILL_METHOD_OVERRIDES: dict[str, str] = {
    "chat.attachments": "chat_attachments_list",
    "mail.attachments": "mail_attachments_list",
}

# Skills that need the Microsoft `docs_scopes` opt-in (Files.ReadWrite). Google
# needs no toggle - it has its own `documents` + `drive.file` grant. The gate is
# applied in the dispatch layer only when the active provider is Microsoft.
DOCS_SKILLS: frozenset[str] = frozenset({"docs.create", "docs.update"})

# Skills that need the Microsoft `channel_scopes` opt-in (issue #850): the Teams channel
# read scopes. Google has no Teams channels, so the provider refuses them there.
CHANNEL_SKILLS: frozenset[str] = frozenset(
    {
        "channel.attachments",
        "channel.attachments.download",
        "channel.last",
        "channel.list",
        "channel.thread",
        "channel.watch",
        "team.list",
    }
)

# Skills that need the Microsoft `channel_write_scopes` opt-in (issue #856): composing and
# posting to a channel. Off by default, separate from the read toggle.
CHANNEL_WRITE_SKILLS: frozenset[str] = frozenset({"channel.draft", "channel.react", "channel.send"})

# Skills that need the Microsoft `channel_edit_scopes` opt-in (issue #860): editing and
# deleting your own channel posts, which Graph allows only with ChannelMessage.ReadWrite (a
# broader scope that needs tenant admin consent), so it is separate from posting.
CHANNEL_EDIT_SKILLS: frozenset[str] = frozenset(
    {"channel.delete", "channel.edit", "channel.edit-draft"}
)

# Skills that need the Microsoft `channel_files_scopes` opt-in (issue #874): listing and
# creating folders in a channel's Files, which Graph guards with Files.ReadWrite.All (tenant
# admin consent), so it is separate from the chat-file read and OneDrive toggles.
CHANNEL_FILES_SKILLS: frozenset[str] = frozenset({"channel.files.list", "channel.files.mkdir"})

# Skills that need the Microsoft `channel_manage_scopes` opt-in (issue #942): creating a channel
# and reading or changing its members, plus a team's own member list.
CHANNEL_MANAGE_SKILLS: frozenset[str] = frozenset(
    {
        "channel.create",
        "channel.members.add",
        "channel.members.list",
        "channel.members.remove",
        "channel.members.set-role",
        "team.members.list",
    }
)

# Skills gated on `wo1162425_scopes` (Microsoft add-on grant). `mail.auto-reply` is
# gated only when it is actually changing a setting - handled in the dispatch layer.
WO1162425_SKILLS: frozenset[str] = frozenset(
    {
        "chat.delete",
        "chat.draft",
        "chat.edit",
        "chat.edit-draft",
        "chat.react",
        "chat.send",
        "meeting.get",
        "meeting.transcription",
        "people.resolve",
    }
)

# Teams-backed skills a personal Microsoft Account (`account_type = "personal"`,
# issue #297) can never use - Chat.Read/Chat.ReadWrite/OnlineMeetings.ReadWrite/
# People.Read are work/school-only, so these fail closed with a clear message
# in the dispatch layer instead of hitting a Graph 400/403.
PERSONAL_ACCOUNT_UNSUPPORTED_SKILLS: frozenset[str] = frozenset(
    {
        "channel.attachments",
        "channel.attachments.download",
        "channel.create",
        "channel.delete",
        "channel.draft",
        "channel.edit",
        "channel.edit-draft",
        "channel.files.list",
        "channel.files.mkdir",
        "channel.last",
        "channel.members.add",
        "channel.members.list",
        "channel.members.remove",
        "channel.members.set-role",
        "channel.list",
        "channel.react",
        "channel.send",
        "channel.thread",
        "channel.watch",
        "chat.attachments",
        "chat.attachments.download",
        "chat.delete",
        "chat.draft",
        "chat.edit",
        "chat.edit-draft",
        "chat.find",
        "chat.last",
        "chat.react",
        "chat.send",
        "chat.watch",
        "meeting.get",
        "meeting.transcription",
        "people.resolve",
        "team.list",
        "team.members.list",
    }
)

# Skills with no `WorkspaceProvider` method - the CLI keeps a bespoke callback and
# the MCP server does not expose them.
BESPOKE_SKILLS: frozenset[str] = frozenset(
    {
        "auth.login",
        "auth.logout",
        "auth.refresh",
        "auth.status",
        "capabilities",
        "doctor",
        "mail.signature",
        "mcp.serve",
        "skills.describe",
        "skills.domains",
        "skills.list",
        "skills.search",
    }
)

# Skills that wait for minutes or hours (a watch): one call outlasts what an MCP client waits for,
# and the MCP result has no exit code to say "nothing new". They are CLI-only; an agent runs them
# as a command and branches on the exit code.
LONG_RUNNING_SKILLS: frozenset[str] = frozenset({"channel.watch", "chat.watch"})

# Skills backed by an operator markdown file in the config dir, not a
# `WorkspaceProvider` method. `run_skill` routes these to a local handler (no
# token, no network); they are NOT in `BESPOKE_SKILLS`, so their args get normal
# `param` enrichment and the MCP server exposes them like any read skill.
CONFIG_SKILLS: frozenset[str] = frozenset(
    {
        "docs.read",
        "people.context",
        "tasks.create",
        "tasks.delete",
        "tasks.list",
        "tasks.show",
        "tasks.update",
    }
)

# (skill id, catalog arg name) -> provider kwarg. Only listed where it differs from
# the default `name.lstrip("-").replace("-", "_")`. `None` means the value is consumed
# by the consent gate or a dispatch preprocessor and never passed as a direct kwarg.
_ARG_PARAM: dict[tuple[str, str], str | None] = {
    # --tz: `tz_name` where the provider method takes it; consumed (folded into a
    # tz-aware datetime) on the range/search verbs.
    ("calendar.accept", "--tz"): "tz_name",
    ("calendar.check", "--tz"): "tz_name",
    ("calendar.create", "--tz"): "tz_name",
    ("calendar.decline", "--tz"): "tz_name",
    ("calendar.get", "--tz"): "tz_name",
    ("calendar.tentative", "--tz"): "tz_name",
    ("calendar.today", "--tz"): "tz_name",
    ("calendar.update", "--tz"): "tz_name",
    ("calendar.freebusy", "--tz"): None,
    ("calendar.suggest", "--tz"): None,
    ("calendar.view", "--only"): None,
    ("calendar.view", "--tz"): None,
    ("mail.inbox", "--tz"): None,
    ("mail.list", "--tz"): None,
    ("mail.search", "--tz"): None,
    # --with: attendee emails vs a display name to resolve.
    ("calendar.check", "--with"): "with_emails",
    ("calendar.update", "--with"): "with_emails",
    ("calendar.freebusy", "--with"): "with_emails",
    ("calendar.suggest", "--with"): "with_emails",
    ("chat.attachments", "--with"): "with_name",
    ("chat.attachments.download", "--with"): "with_name",
    ("chat.draft", "--with"): "with_name",
    ("chat.find", "--with"): "with_name",
    ("chat.last", "--with"): "with_name",
    ("chat.watch", "--with"): "with_name",
    # calendar create/update take the start/end strings raw (the skill parses them);
    # calendar view folds --from/--to into a [start, end) datetime pair.
    ("calendar.check", "--start"): "start_raw",
    ("calendar.create", "--start"): "start_raw",
    ("calendar.update", "--start"): "start_raw",
    ("calendar.update", "--end"): "end_raw",
    ("calendar.view", "--from"): "start",
    ("calendar.view", "--to"): "end",
    ("calendar.today", "--date"): "day",
    ("calendar.decline", "--propose-time"): "propose_start",
    ("calendar.tentative", "--propose-time"): "propose_start",
    # --no-teams is the negated pole of Click's `--teams/--no-teams`; it binds to the
    # `teams` kwarg (negated by the `negate_flag` coerce below).
    ("calendar.create", "--no-teams"): "teams",
    ("calendar.update", "--no-teams"): "teams",
    # --allow names the booking checks to override; the guard reads it, the provider never does.
    ("calendar.create", "--allow"): None,
    ("calendar.update", "--allow"): None,
    # recurrence flags are folded into a single `recurrence` value object.
    ("calendar.create", "--repeat"): None,
    ("calendar.create", "--interval"): None,
    ("calendar.create", "--until"): None,
    ("calendar.create", "--count"): None,
    ("calendar.create", "--days"): None,
    # docs create / update: --format selects the body parser (markdown | text).
    ("docs.create", "--format"): "body_format",
    ("docs.update", "--format"): "body_format",
    ("docs.update", "--id"): "document_id",
    # drive: --id is an item id (--folder-id / --folder / --query / --order / --top
    # / --out / --to map by the default transform).
    ("drive.download", "--id"): "item_id",
    ("drive.export", "--id"): "item_id",
    ("drive.get", "--id"): "item_id",
    ("drive.move", "--id"): "item_id",
    ("drive.move", "--to"): "dest_path",
    ("drive.move", "--to-id"): "dest_folder_id",
    ("drive.read", "--id"): "item_id",
    ("drive.rename", "--id"): "item_id",
    # mail: --from is a sender substring, not a range bound.
    ("mail.inbox", "--from"): "sender",
    ("mail.list", "--from"): "sender",
    # --id spans three id namespaces.
    ("mail.attachments", "--id"): "message_id",
    ("mail.get", "--id"): "message_id",
    ("mail.thread", "--id"): "message_id",
    ("mail.forward", "--id"): "message_id",
    ("mail.reply", "--id"): "message_id",
    ("mail.cancel-send", "--id"): "message_id",
    ("mail.delete", "--id"): "message_ids",
    ("mail.mark", "--id"): "message_ids",
    ("mail.move", "--id"): "message_ids",
    ("mail.delete-draft", "--id"): "draft_id",
    ("mail.send-draft", "--id"): "draft_id",
    ("mail.update-draft", "--id"): "draft_id",
    # --all: download every attachment vs reply to everyone.
    ("chat.attachments.download", "--all"): "download_all",
    ("channel.attachments.download", "--all"): "download_all",
    ("mail.attachments.download", "--all"): "download_all",
    ("mail.reply", "--all"): "reply_all",
    ("mail.mark", "--flag"): "flagged",
    ("mail.auto-reply", "--external"): "external_audience",
    ("mail.auto-reply", "--on"): None,
    ("mail.auto-reply", "--off"): None,
    # --fields: never passed to the provider; the dispatch post-processor reads
    # `arguments["fields"]` directly and filters the returned items.
    ("calendar.freebusy", "--fields"): None,
    ("calendar.view", "--fields"): None,
    ("mail.inbox", "--fields"): None,
    ("mail.list", "--fields"): None,
    ("mail.search", "--fields"): None,
    ("mail.thread", "--fields"): None,
    # --headers: read by the dispatch layer, which trims the message; never a provider argument.
    ("mail.get", "--headers"): None,
}

# (skill id, catalog arg name) -> a coercion the dispatch layer applies on top of the
# `type` vocabulary before calling the provider.
_ARG_COERCE: dict[tuple[str, str], str] = {
    ("calendar.today", "--date"): "date",
    ("calendar.view", "--from"): "local_midnight",
    ("calendar.view", "--to"): "local_midnight",
    ("calendar.check", "--start"): "raw",
    ("calendar.create", "--start"): "raw",
    ("calendar.create", "--no-teams"): "negate_flag",
    ("calendar.update", "--start"): "raw",
    ("calendar.update", "--end"): "raw",
    ("calendar.update", "--no-teams"): "negate_flag",
    ("calendar.freebusy", "--start"): "local_datetime",
    ("calendar.freebusy", "--end"): "local_datetime",
    ("calendar.suggest", "--start"): "local_datetime",
    ("calendar.suggest", "--end"): "local_datetime",
    ("calendar.suggest", "--duration"): "duration",
    # decline/tentative parse the proposed slot themselves (like create/update start/end).
    ("calendar.decline", "--propose-time"): "raw",
    ("calendar.tentative", "--propose-time"): "raw",
    ("mail.inbox", "--since"): "local_datetime",
    ("mail.inbox", "--until"): "local_datetime",
    ("mail.list", "--since"): "local_datetime",
    ("mail.list", "--until"): "local_datetime",
    ("mail.search", "--since"): "local_datetime",
    ("mail.search", "--until"): "local_datetime",
    ("mail.auto-reply", "--start"): "date",
    ("mail.auto-reply", "--until"): "date",
    ("calendar.check", "--with"): "list",
    ("calendar.create", "--allow"): "list",
    ("calendar.update", "--allow"): "list",
    ("calendar.update", "--with"): "list",
    ("calendar.freebusy", "--with"): "list",
    ("calendar.suggest", "--with"): "list",
    ("mail.delete", "--id"): "list",
    ("mail.mark", "--id"): "list",
    ("mail.move", "--id"): "list",
    ("calendar.freebusy", "--fields"): "list",
    ("calendar.view", "--fields"): "list",
    ("mail.inbox", "--fields"): "list",
    ("mail.list", "--fields"): "list",
    ("mail.search", "--fields"): "list",
    ("mail.thread", "--fields"): "list",
    ("mail.get", "--headers"): "list",
}


def _default_param(arg_name: str) -> str:
    return arg_name.lstrip("-").replace("-", "_")


def resolve_arg_param(skill_id: str, arg: dict[str, Any]) -> str | None:
    """The provider kwarg an arg maps to.

    ``None`` means the value is never handed to a provider method as a direct
    kwarg: the skill is bespoke (no ``WorkspaceProvider`` method), or a consent
    gate / dispatch preprocessor consumes the value.
    """
    if skill_id in BESPOKE_SKILLS:
        return None
    name = arg["name"]
    if name == "--yes":
        return None
    if (skill_id, name) in _ARG_PARAM:
        return _ARG_PARAM[(skill_id, name)]
    return _default_param(name)


SKILLS: list[SkillSpec] = [
    SkillSpec(
        id="auth.login",
        cli=["blumkin", "auth", "login"],
        summary="Interactive browser sign-in; write token cache + auth record",
        mutates=True,
        notifies_others=False,
        scopes=[],
        args=[],
    ),
    SkillSpec(
        id="auth.logout",
        cli=["blumkin", "auth", "logout"],
        summary="Delete local token cache and auth record",
        mutates=True,
        notifies_others=False,
        scopes=[],
        args=[],
    ),
    SkillSpec(
        id="auth.refresh",
        cli=["blumkin", "auth", "refresh"],
        summary="Silent token refresh (never opens a browser); persist updated cache",
        mutates=True,
        notifies_others=False,
        scopes=[],
        args=[],
    ),
    SkillSpec(
        id="auth.status",
        cli=["blumkin", "auth", "status"],
        summary="Show whether client id, cache, and auth record are present",
        mutates=False,
        notifies_others=False,
        scopes=[],
        args=[],
    ),
    SkillSpec(
        id="calendar.accept",
        cli=["blumkin", "calendar", "accept"],
        summary=(
            "Accept calendar invitation(s) by event id or today's pending "
            "(single --event-id needs a fresh calendar.get first)"
        ),
        mutates=True,
        notifies_others=True,
        scopes=["Calendars.ReadWrite"],
        args=[
            {"name": "--event-id", "required": False, "type": "string"},
            {"name": "--today-pending", "required": False, "type": "flag"},
            {"name": "--comment", "required": False, "type": "string"},
            {"name": "--tz", "required": False, "type": "iana_tz"},
            {"name": "--yes", "required": True, "type": "flag"},
        ],
    ),
    SkillSpec(
        id="calendar.cancel",
        cli=["blumkin", "calendar", "cancel"],
        summary="Cancel a calendar event and notify attendees (needs a fresh calendar.get first)",
        mutates=True,
        notifies_others=True,
        scopes=["Calendars.ReadWrite"],
        args=[
            {"name": "--event-id", "required": True, "type": "string"},
            {"name": "--calendar", "required": False, "type": "string"},
            {"name": "--yes", "required": True, "type": "flag"},
        ],
    ),
    SkillSpec(
        id="calendar.check",
        cli=["blumkin", "calendar", "check"],
        summary=(
            "Check a time before proposing it in a mail or chat: weekend, holiday, excluded "
            "window, working hours and busy time for you and the people in --with. Reads only "
            "and books nothing (issue #720)"
        ),
        mutates=False,
        notifies_others=False,
        scopes=["Calendars.ReadWrite"],
        args=[
            {"name": "--start", "required": True, "type": "datetime"},
            {"name": "--duration", "required": False, "type": "duration"},
            {
                "name": "--with",
                "required": False,
                "type": "email",
                "multiple": True,
                "note": "the people the time is proposed to; you are always included",
            },
            {"name": "--tz", "required": False, "type": "iana_tz"},
        ],
    ),
    SkillSpec(
        id="calendar.create",
        cli=["blumkin", "calendar", "create"],
        summary=(
            "Create a calendar event with no attendees (Teams online meeting by default; "
            "--no-teams for an offline hold). Add attendees afterward with `calendar update "
            "--with` (issue #365: create/update is a compose/emit split, same as mail.draft "
            "/ mail.send-draft)"
        ),
        mutates=True,
        notifies_others=False,
        scopes=["Calendars.ReadWrite"],
        args=[
            {"name": "--subject", "required": True, "type": "string"},
            {"name": "--start", "required": True, "type": "datetime"},
            {"name": "--duration", "required": False, "type": "duration"},
            {
                "name": "--all-day",
                "required": False,
                "type": "flag",
                "note": "--start is a date, --duration is whole days",
            },
            {"name": "--location", "required": False, "type": "string"},
            {
                "name": "--calendar",
                "required": False,
                "type": "string",
                "note": "name or id; default primary",
            },
            {"name": "--body", "required": False, "type": "string"},
            {"name": "--body-file", "required": False, "type": "path"},
            {
                "name": "--body-type",
                "required": False,
                "type": "enum",
                "values": ["html", "text"],
                "note": "Microsoft only",
            },
            {
                "name": "--remind-email",
                "required": False,
                "type": "duration",
                "note": "reminder lead time; email on Google, Outlook popup on Microsoft",
            },
            {
                "name": "--no-teams",
                "required": False,
                "type": "flag",
                "note": "--teams / --no-teams; a Teams online meeting is attached by default",
            },
            {
                "name": "--allow",
                "required": False,
                "type": "enum",
                "values": ["busy", "exclusion", "holiday", "hours", "weekend"],
                "multiple": True,
                "note": (
                    "override one booking check by name (weekend, holiday, hours, busy, "
                    "exclusion); only when the person says the slot is meant, never on your own"
                ),
            },
            {
                "name": "--show-as",
                "required": False,
                "type": "enum",
                "values": ["free", "tentative", "busy", "oof", "working-elsewhere"],
                "note": (
                    "how the event shows on the calendar; an all-day PTO event shared with a "
                    "team list should be free. Google has only free and busy and refuses the "
                    "rest"
                ),
            },
            {
                "name": "--repeat",
                "required": False,
                "type": "enum",
                "values": ["daily", "weekly", "monthly"],
                "note": "make this a recurring series",
            },
            {
                "name": "--interval",
                "required": False,
                "type": "int",
                "note": "repeat every N days/weeks/months (with --repeat)",
            },
            {
                "name": "--until",
                "required": False,
                "type": "date",
                "note": "end the series on this date; exclusive with --count",
            },
            {
                "name": "--count",
                "required": False,
                "type": "int",
                "note": "stop after N occurrences; exclusive with --until",
            },
            {
                "name": "--days",
                "required": False,
                "type": "string",
                "note": "weekly only: comma list like mon,tue,wed,thu,fri",
            },
            {"name": "--tz", "required": False, "type": "iana_tz"},
        ],
    ),
    SkillSpec(
        id="calendar.decline",
        cli=["blumkin", "calendar", "decline"],
        summary=(
            "Decline calendar invitation(s); optional --comment / --propose-time "
            "(single --event-id needs a fresh calendar.get first)"
        ),
        mutates=True,
        notifies_others=True,
        scopes=["Calendars.ReadWrite"],
        args=[
            {"name": "--event-id", "required": False, "type": "string"},
            {"name": "--today-pending", "required": False, "type": "flag"},
            {"name": "--comment", "required": False, "type": "string"},
            {
                "name": "--propose-time",
                "required": False,
                "type": "datetime",
                "note": "Microsoft only; fails closed on Google",
            },
            {"name": "--propose-duration", "required": False, "type": "duration"},
            {"name": "--tz", "required": False, "type": "iana_tz"},
            {"name": "--yes", "required": True, "type": "flag"},
        ],
    ),
    SkillSpec(
        id="calendar.freebusy",
        cli=["blumkin", "calendar", "freebusy"],
        summary=(
            "Get free/busy for one or more email addresses (includes attendee "
            "timezone / working hours when Graph returns them)"
        ),
        mutates=False,
        notifies_others=False,
        scopes=["Calendars.ReadWrite"],
        args=[
            {"name": "--with", "required": True, "type": "email", "multiple": True},
            {"name": "--start", "required": True, "type": "datetime"},
            {"name": "--end", "required": True, "type": "datetime"},
            {"name": "--tz", "required": False, "type": "iana_tz"},
            {
                "name": "--fields",
                "required": False,
                "type": "string",
                "multiple": True,
                "note": "repeatable or comma-separated; restrict each item to only these fields",
            },
        ],
    ),
    SkillSpec(
        id="calendar.get",
        cli=["blumkin", "calendar", "get"],
        summary=(
            "Read one calendar event in full (body, attendees + responses, recurrence); "
            "stamps the event as freshly read for accept/decline/tentative/cancel"
        ),
        mutates=False,
        notifies_others=False,
        scopes=["Calendars.ReadWrite"],
        args=[
            {"name": "--event-id", "required": True, "type": "string"},
            {"name": "--body-type", "required": False, "type": "enum", "values": ["html", "text"]},
            {"name": "--calendar", "required": False, "type": "string"},
            {"name": "--tz", "required": False, "type": "iana_tz"},
        ],
    ),
    SkillSpec(
        id="calendar.list",
        cli=["blumkin", "calendar", "list"],
        summary="List the calendars this account can see (id, name, default, editability)",
        mutates=False,
        notifies_others=False,
        scopes=["Calendars.ReadWrite"],
        args=[],
    ),
    SkillSpec(
        id="calendar.remove-cancelled",
        cli=["blumkin", "calendar", "remove-cancelled"],
        summary=(
            "Remove a meeting the organizer cancelled from your own calendar (does not notify "
            "anyone; refuses a meeting that is still on; needs a fresh calendar.get first)"
        ),
        mutates=True,
        notifies_others=False,
        scopes=["Calendars.ReadWrite"],
        args=[
            {"name": "--event-id", "required": True, "type": "string"},
            {"name": "--yes", "required": True, "type": "flag"},
        ],
    ),
    SkillSpec(
        id="calendar.suggest",
        cli=["blumkin", "calendar", "suggest"],
        summary=(
            "Suggest mutual free slots for a duration over a range "
            "(from freebusy; does not create an event)"
        ),
        mutates=False,
        notifies_others=False,
        scopes=["Calendars.ReadWrite"],
        args=[
            {"name": "--with", "required": True, "type": "email", "multiple": True},
            {"name": "--start", "required": True, "type": "datetime"},
            {"name": "--end", "required": True, "type": "datetime"},
            {"name": "--duration", "required": False, "type": "duration", "note": "default 30m"},
            {
                "name": "--window",
                "required": False,
                "type": "string",
                "note": "optional HH:MM-HH:MM local day clip",
            },
            {
                "name": "--treat-tentative",
                "required": False,
                "type": "enum",
                "values": ["busy", "free"],
                "note": "default busy",
            },
            {"name": "--limit", "required": False, "type": "int", "note": "default 10"},
            {"name": "--tz", "required": False, "type": "iana_tz"},
        ],
    ),
    SkillSpec(
        id="calendar.tentative",
        cli=["blumkin", "calendar", "tentative"],
        summary=(
            'Respond "tentative" to calendar invitation(s); optional --comment/--propose-time '
            "(single --event-id needs a fresh calendar.get first)"
        ),
        mutates=True,
        notifies_others=True,
        scopes=["Calendars.ReadWrite"],
        args=[
            {"name": "--event-id", "required": False, "type": "string"},
            {"name": "--today-pending", "required": False, "type": "flag"},
            {"name": "--comment", "required": False, "type": "string"},
            {
                "name": "--propose-time",
                "required": False,
                "type": "datetime",
                "note": "Microsoft only; fails closed on Google",
            },
            {"name": "--propose-duration", "required": False, "type": "duration"},
            {"name": "--tz", "required": False, "type": "iana_tz"},
            {"name": "--yes", "required": True, "type": "flag"},
        ],
    ),
    SkillSpec(
        id="calendar.today",
        cli=["blumkin", "calendar", "today"],
        summary="List the signed-in user's events for today",
        mutates=False,
        notifies_others=False,
        scopes=["Calendars.ReadWrite"],
        args=[
            {"name": "--date", "required": False, "type": "date"},
            {"name": "--calendar", "required": False, "type": "string"},
            {"name": "--tz", "required": False, "type": "iana_tz"},
        ],
    ),
    SkillSpec(
        id="calendar.update",
        cli=["blumkin", "calendar", "update"],
        summary="Edit an existing event's fields (only the flags you pass are changed)",
        mutates=True,
        notifies_others=True,
        scopes=["Calendars.ReadWrite"],
        args=[
            {"name": "--event-id", "required": True, "type": "string"},
            {"name": "--subject", "required": False, "type": "string"},
            {"name": "--start", "required": False, "type": "datetime"},
            {"name": "--end", "required": False, "type": "datetime"},
            {"name": "--duration", "required": False, "type": "duration"},
            {
                "name": "--all-day",
                "required": False,
                "type": "flag",
                "note": "--no-all-day converts back to a timed event",
            },
            {"name": "--location", "required": False, "type": "string"},
            {"name": "--calendar", "required": False, "type": "string"},
            {"name": "--body", "required": False, "type": "string"},
            {"name": "--body-file", "required": False, "type": "path"},
            {
                "name": "--body-type",
                "required": False,
                "type": "enum",
                "values": ["html", "text"],
                "note": "Microsoft only",
            },
            {
                "name": "--with",
                "required": False,
                "type": "email",
                "multiple": True,
                "note": "replaces the attendee list",
            },
            {
                "name": "--allow",
                "required": False,
                "type": "enum",
                "values": ["busy", "exclusion", "holiday", "hours", "weekend"],
                "multiple": True,
                "note": (
                    "override one booking check by name (weekend, holiday, hours, busy, "
                    "exclusion); only when the person says the slot is meant, never on your own"
                ),
            },
            {
                "name": "--show-as",
                "required": False,
                "type": "enum",
                "values": ["free", "tentative", "busy", "oof", "working-elsewhere"],
                "note": (
                    "how the event shows on the calendar; an all-day PTO event shared with a "
                    "team list should be free. Google has only free and busy and refuses the "
                    "rest"
                ),
            },
            {
                "name": "--no-teams",
                "required": False,
                "type": "flag",
                "note": "--teams attaches, --no-teams removes the online meeting; omit to leave it",
            },
            {"name": "--tz", "required": False, "type": "iana_tz"},
            {"name": "--yes", "required": True, "type": "flag"},
        ],
    ),
    SkillSpec(
        id="calendar.view",
        cli=["blumkin", "calendar", "view"],
        summary="List events in a half-open local date range [--from, --to)",
        mutates=False,
        notifies_others=False,
        scopes=["Calendars.ReadWrite"],
        args=[
            {"name": "--from", "required": True, "type": "date"},
            {"name": "--to", "required": True, "type": "date"},
            {"name": "--calendar", "required": False, "type": "string"},
            {"name": "--tz", "required": False, "type": "iana_tz"},
            {
                "name": "--fields",
                "required": False,
                "type": "string",
                "multiple": True,
                "note": "repeatable or comma-separated; restrict each item to only these fields",
            },
            {
                "name": "--only",
                "required": False,
                "type": "string",
                "note": (
                    "`leave`: only your own all-day and out-of-office entries, with a per-day "
                    "`days` list (the listing's `complete` flag is kept)"
                ),
            },
        ],
    ),
    SkillSpec(
        id="capabilities",
        cli=["blumkin", "capabilities"],
        summary="Report which service families the active profile can use right now",
        mutates=False,
        notifies_others=False,
        scopes=[],
        args=[],
    ),
    SkillSpec(
        id="channel.attachments",
        cli=["blumkin", "channel", "attachments"],
        summary=(
            "List the file attachments of one Teams channel post "
            "(requires channel_scopes; Microsoft only; read-only)"
        ),
        mutates=False,
        notifies_others=False,
        scopes=["ChannelMessage.Read.All", "Channel.ReadBasic.All", "Team.ReadBasic.All"],
        args=[
            {"name": "--channel", "required": True, "type": "string", "note": "name or id"},
            {
                "name": "--message-id",
                "required": True,
                "type": "string",
                "note": "id of the post (from `channel last --json`)",
            },
            {
                "name": "--team",
                "required": True,
                "type": "string",
                "note": "name or id of a team you belong to; refuses if several match",
            },
        ],
    ),
    SkillSpec(
        id="channel.attachments.download",
        cli=["blumkin", "channel", "attachments", "download"],
        summary=(
            "Download the files of one Teams channel post (exactly one of --attachment-id or "
            "--all; requires channel_scopes and files_scopes; Microsoft only)"
        ),
        mutates=False,
        notifies_others=False,
        scopes=[
            "ChannelMessage.Read.All",
            "Channel.ReadBasic.All",
            "Files.Read",
            "Team.ReadBasic.All",
        ],
        args=[
            {
                "name": "--all",
                "required": False,
                "type": "flag",
                "note": "exactly one of --attachment-id or --all; --out must be a directory",
            },
            {
                "name": "--attachment-id",
                "required": False,
                "type": "string",
                "note": "exactly one of --attachment-id or --all",
            },
            {"name": "--channel", "required": True, "type": "string", "note": "name or id"},
            {
                "name": "--message-id",
                "required": True,
                "type": "string",
                "note": "id of the post (from `channel last --json`)",
            },
            {
                "name": "--out",
                "required": True,
                "type": "path",
                "note": "output file, or a directory with --all",
            },
            {
                "name": "--team",
                "required": True,
                "type": "string",
                "note": "name or id of a team you belong to; refuses if several match",
            },
        ],
    ),
    SkillSpec(
        id="channel.create",
        cli=["blumkin", "channel", "create"],
        summary=(
            "Create a standard or private channel in a team; --dry-run shows the plan (requires "
            "channel_manage_scopes; Microsoft only)"
        ),
        mutates=True,
        notifies_others=False,
        scopes=["Channel.Create"],
        args=[
            {"name": "--description", "required": False, "type": "string"},
            {
                "name": "--dry-run",
                "required": False,
                "type": "flag",
                "note": "say what would change; change nothing",
            },
            {
                "name": "--kind",
                "required": False,
                "type": "string",
                "note": "standard (default) or private",
            },
            {"name": "--name", "required": True, "type": "string"},
            {
                "name": "--owner",
                "required": False,
                "type": "string",
                "note": "private only: user id or UPN, default you",
            },
            {
                "name": "--team",
                "required": True,
                "type": "string",
                "note": "name or id of a team you belong to; refuses if several match",
            },
            {"name": "--yes", "required": True, "type": "flag"},
        ],
    ),
    SkillSpec(
        id="channel.delete",
        cli=["blumkin", "channel", "delete"],
        summary=(
            "Soft-delete one of your own channel posts or replies whose current body matches "
            "--expected-text (requires channel_edit_scopes; Microsoft only)"
        ),
        mutates=True,
        notifies_others=True,
        scopes=["ChannelMessage.ReadWrite"],
        args=[
            {"name": "--channel", "required": True, "type": "string", "note": "name or id"},
            {
                "name": "--expected-text",
                "required": True,
                "type": "string",
                "note": "must match the post's current body exactly (after trimming)",
            },
            {
                "name": "--message-id",
                "required": True,
                "type": "string",
                "note": "id of your post, or of your reply with --reply-to",
            },
            {
                "name": "--reply-to",
                "required": False,
                "type": "string",
                "note": "id of the post that starts the thread, when deleting a reply",
            },
            {
                "name": "--team",
                "required": True,
                "type": "string",
                "note": "name or id of a team you belong to; refuses if several match",
            },
            {"name": "--yes", "required": True, "type": "flag"},
        ],
    ),
    SkillSpec(
        id="channel.draft",
        cli=["blumkin", "channel", "draft"],
        summary=(
            "Compose a Teams channel post, or a reply in a thread, locally without posting it "
            "(requires channel_write_scopes; Microsoft only); shows who will read it"
        ),
        mutates=True,
        notifies_others=False,
        scopes=["Channel.ReadBasic.All", "ChannelMessage.Read.All", "Team.ReadBasic.All"],
        args=[
            {
                "name": "--allow-mass-mention",
                "required": False,
                "type": "flag",
                "note": (
                    "let @[channel] / @[team] notify every member; refused by default "
                    "(profile rule forbid_mass_mentions)"
                ),
            },
            {
                "name": "--body-type",
                "required": False,
                "type": "enum",
                "values": ["text", "markdown", "html"],
                "note": (
                    "How --text is authored; default text (sent as typed); markdown is rendered "
                    "to HTML and html is reduced to what Teams supports; a structured text body "
                    "is refused (require_formatting_for_structured_chat)"
                ),
            },
            {"name": "--channel", "required": True, "type": "string", "note": "name or id"},
            {
                "name": "--reply-to",
                "required": False,
                "type": "string",
                "note": "id of the post that starts a thread (from `channel last --json`)",
            },
            {
                "name": "--team",
                "required": True,
                "type": "string",
                "note": "name or id of a team you belong to; refuses if several match",
            },
            {"name": "--text", "required": True, "type": "string"},
        ],
    ),
    SkillSpec(
        id="channel.edit",
        cli=["blumkin", "channel", "edit"],
        summary=(
            "Replace the body of one of your own channel posts with a draft made by "
            "channel.edit-draft (requires channel_edit_scopes; Microsoft only)"
        ),
        mutates=True,
        notifies_others=True,
        scopes=["ChannelMessage.ReadWrite"],
        args=[
            {
                "name": "--draft-id",
                "required": True,
                "type": "string",
                "note": "draft id from `channel edit-draft`",
            },
            {"name": "--yes", "required": True, "type": "flag"},
        ],
    ),
    SkillSpec(
        id="channel.edit-draft",
        cli=["blumkin", "channel", "edit-draft"],
        summary=(
            "Compose a replacement body for one of your own channel posts locally "
            "(requires channel_edit_scopes; Microsoft only); nothing changes yet"
        ),
        mutates=True,
        notifies_others=False,
        scopes=["ChannelMessage.ReadWrite"],
        args=[
            {
                "name": "--body-type",
                "required": False,
                "type": "enum",
                "values": ["text", "markdown", "html"],
                "note": "how --text is authored; default text",
            },
            {"name": "--channel", "required": True, "type": "string", "note": "name or id"},
            {
                "name": "--message-id",
                "required": True,
                "type": "string",
                "note": "id of your post, or of your reply with --reply-to",
            },
            {
                "name": "--reply-to",
                "required": False,
                "type": "string",
                "note": "id of the post that starts the thread, when editing a reply",
            },
            {
                "name": "--team",
                "required": True,
                "type": "string",
                "note": "name or id of a team you belong to; refuses if several match",
            },
            {"name": "--text", "required": True, "type": "string"},
        ],
    ),
    SkillSpec(
        id="channel.files.list",
        cli=["blumkin", "channel", "files", "list"],
        summary=(
            "List the files and folders in a channel's Files, optionally under --path "
            "(requires channel_files_scopes; Microsoft only)"
        ),
        mutates=False,
        notifies_others=False,
        scopes=["Files.ReadWrite.All"],
        args=[
            {"name": "--channel", "required": True, "type": "string", "note": "name or id"},
            {
                "name": "--drive-id",
                "required": False,
                "type": "string",
                "note": "a known drive id; refused unless it is the channel's own drive",
            },
            {
                "name": "--path",
                "required": False,
                "type": "string",
                "note": "folder under the channel's root; default the root",
            },
            {
                "name": "--team",
                "required": True,
                "type": "string",
                "note": "name or id of a team you belong to; refuses if several match",
            },
        ],
    ),
    SkillSpec(
        id="channel.files.mkdir",
        cli=["blumkin", "channel", "files", "mkdir"],
        summary=(
            "Create one folder in a channel's Files (parent must exist; an existing name is "
            "refused) and report who can see it (requires channel_files_scopes; Microsoft only)"
        ),
        mutates=True,
        notifies_others=False,
        scopes=["Files.ReadWrite.All"],
        args=[
            {"name": "--channel", "required": True, "type": "string", "note": "name or id"},
            {
                "name": "--drive-id",
                "required": False,
                "type": "string",
                "note": "a known drive id; refused unless it is the channel's own drive",
            },
            {
                "name": "--path",
                "required": True,
                "type": "string",
                "note": "folder to create; its parent must already exist",
            },
            {
                "name": "--team",
                "required": True,
                "type": "string",
                "note": "name or id of a team you belong to; refuses if several match",
            },
            {"name": "--yes", "required": True, "type": "flag"},
        ],
    ),
    SkillSpec(
        id="channel.last",
        cli=["blumkin", "channel", "last"],
        summary=(
            "Show the latest posts of one Teams channel, newest first, optionally with thread "
            "replies (requires channel_scopes; Microsoft only; read-only)"
        ),
        mutates=False,
        notifies_others=False,
        scopes=["ChannelMessage.Read.All", "Channel.ReadBasic.All", "Team.ReadBasic.All"],
        args=[
            {"name": "--channel", "required": True, "type": "string", "note": "name or id"},
            {
                "name": "--before",
                "required": False,
                "type": "string",
                "note": "the next_before cursor of an earlier call: posts older than it",
            },
            {"name": "--n", "required": False, "type": "int", "note": "default 5"},
            {
                "name": "--replies",
                "required": False,
                "type": "flag",
                "note": "include each post's thread replies",
            },
            {
                "name": "--team",
                "required": True,
                "type": "string",
                "note": "name or id of a team you belong to; refuses if several match",
            },
        ],
    ),
    SkillSpec(
        id="channel.list",
        cli=["blumkin", "channel", "list"],
        summary=(
            "List the channels of one Teams team with each channel's type "
            "(requires channel_scopes; Microsoft only; read-only)"
        ),
        mutates=False,
        notifies_others=False,
        scopes=["Channel.ReadBasic.All", "Team.ReadBasic.All"],
        args=[
            {
                "name": "--team",
                "required": True,
                "type": "string",
                "note": "name or id of a team you belong to; refuses if several match",
            },
        ],
    ),
    SkillSpec(
        id="channel.members.add",
        cli=["blumkin", "channel", "members", "add"],
        summary=(
            "Add a person to a channel as member or owner; --dry-run shows the plan (requires "
            "channel_manage_scopes; Microsoft only)"
        ),
        mutates=True,
        notifies_others=True,
        scopes=["ChannelMember.ReadWrite.All"],
        args=[
            {"name": "--channel", "required": True, "type": "string", "note": "name or id"},
            {
                "name": "--dry-run",
                "required": False,
                "type": "flag",
                "note": "say what would change; change nothing",
            },
            {
                "name": "--role",
                "required": False,
                "type": "string",
                "note": "member (default) or owner",
            },
            {
                "name": "--team",
                "required": True,
                "type": "string",
                "note": "name or id of a team you belong to; refuses if several match",
            },
            {
                "name": "--user",
                "required": True,
                "type": "string",
                "note": "user id or sign-in name (UPN); a mail address that differs is refused",
            },
            {"name": "--yes", "required": True, "type": "flag"},
        ],
    ),
    SkillSpec(
        id="channel.members.list",
        cli=["blumkin", "channel", "members", "list"],
        summary=(
            "List a channel's members with roles (requires channel_manage_scopes; Microsoft only; "
            "read-only)"
        ),
        mutates=False,
        notifies_others=False,
        scopes=["ChannelMember.ReadWrite.All"],
        args=[
            {"name": "--channel", "required": True, "type": "string", "note": "name or id"},
            {
                "name": "--team",
                "required": True,
                "type": "string",
                "note": "name or id of a team you belong to; refuses if several match",
            },
        ],
    ),
    SkillSpec(
        id="channel.members.remove",
        cli=["blumkin", "channel", "members", "remove"],
        summary=(
            "Remove a member from a channel; --dry-run shows the plan (requires "
            "channel_manage_scopes; Microsoft only)"
        ),
        mutates=True,
        notifies_others=True,
        scopes=["ChannelMember.ReadWrite.All"],
        args=[
            {"name": "--channel", "required": True, "type": "string", "note": "name or id"},
            {
                "name": "--dry-run",
                "required": False,
                "type": "flag",
                "note": "say what would change; change nothing",
            },
            {
                "name": "--team",
                "required": True,
                "type": "string",
                "note": "name or id of a team you belong to; refuses if several match",
            },
            {
                "name": "--user",
                "required": True,
                "type": "string",
                "note": "user id or sign-in name; the member's email also matches",
            },
            {"name": "--yes", "required": True, "type": "flag"},
        ],
    ),
    SkillSpec(
        id="channel.members.set-role",
        cli=["blumkin", "channel", "members", "set-role"],
        summary=(
            "Make a channel member an owner or a plain member; --dry-run shows the plan (requires "
            "channel_manage_scopes; Microsoft only)"
        ),
        mutates=True,
        notifies_others=True,
        scopes=["ChannelMember.ReadWrite.All"],
        args=[
            {"name": "--channel", "required": True, "type": "string", "note": "name or id"},
            {
                "name": "--dry-run",
                "required": False,
                "type": "flag",
                "note": "say what would change; change nothing",
            },
            {"name": "--role", "required": True, "type": "string", "note": "member or owner"},
            {
                "name": "--team",
                "required": True,
                "type": "string",
                "note": "name or id of a team you belong to; refuses if several match",
            },
            {
                "name": "--user",
                "required": True,
                "type": "string",
                "note": "user id or sign-in name; the member's email also matches",
            },
            {"name": "--yes", "required": True, "type": "flag"},
        ],
    ),
    SkillSpec(
        id="channel.react",
        cli=["blumkin", "channel", "react"],
        summary=(
            "React to (or with --remove take back a reaction from) a channel post or reply "
            "(requires channel_write_scopes; Microsoft only)"
        ),
        mutates=True,
        notifies_others=True,
        scopes=[
            "Channel.ReadBasic.All",
            "ChannelMessage.Read.All",
            "ChannelMessage.Send",
            "Team.ReadBasic.All",
        ],
        args=[
            {"name": "--channel", "required": True, "type": "string", "note": "name or id"},
            {
                "name": "--expected-text",
                "required": True,
                "type": "string",
                "note": "must match the current body (trimmed); empty only if it has no text",
            },
            {
                "name": "--message-id",
                "required": True,
                "type": "string",
                "note": "id of the post, or of the reply with --reply-to",
            },
            {
                "name": "--reaction",
                "required": True,
                "type": "string",
                "note": (
                    "one of angry, done, eyes, heart, laugh, like, party, sad, surprised, thanks "
                    "(or its emoji)"
                ),
            },
            {"name": "--remove", "required": False, "type": "flag"},
            {
                "name": "--reply-to",
                "required": False,
                "type": "string",
                "note": "id of the post that starts the thread, when reacting to a reply",
            },
            {
                "name": "--team",
                "required": True,
                "type": "string",
                "note": "name or id of a team you belong to; refuses if several match",
            },
            {"name": "--yes", "required": True, "type": "flag"},
        ],
    ),
    SkillSpec(
        id="channel.send",
        cli=["blumkin", "channel", "send"],
        summary=(
            "Post a draft made by `channel.draft` to its Teams channel, or as a reply in its "
            "thread (requires channel_write_scopes; Microsoft only)"
        ),
        mutates=True,
        notifies_others=True,
        scopes=["ChannelMessage.Send"],
        args=[
            {"name": "--draft-id", "required": True, "type": "string"},
            {"name": "--yes", "required": True, "type": "flag"},
        ],
    ),
    SkillSpec(
        id="channel.thread",
        cli=["blumkin", "channel", "thread"],
        summary=(
            "Show one Teams channel post with all of its replies in order "
            "(requires channel_scopes; Microsoft only; read-only)"
        ),
        mutates=False,
        notifies_others=False,
        scopes=["ChannelMessage.Read.All", "Channel.ReadBasic.All", "Team.ReadBasic.All"],
        args=[
            {"name": "--channel", "required": True, "type": "string", "note": "name or id"},
            {
                "name": "--message-id",
                "required": True,
                "type": "string",
                "note": "id of the post that starts the thread",
            },
            {
                "name": "--team",
                "required": True,
                "type": "string",
                "note": "name or id of a team you belong to; refuses if several match",
            },
        ],
    ),
    SkillSpec(
        id="channel.watch",
        cli=["blumkin", "channel", "watch"],
        summary=(
            "Wait for a new post in one Teams channel: returns the posts newer than the cursor, "
            "or exits 6 on timeout (requires channel_scopes; Microsoft only; read-only)"
        ),
        mutates=False,
        notifies_others=False,
        scopes=["ChannelMessage.Read.All", "Channel.ReadBasic.All", "Team.ReadBasic.All"],
        args=[
            {"name": "--channel", "required": True, "type": "string", "note": "name or id"},
            {
                "name": "--interval",
                "required": False,
                "type": "int",
                "note": "seconds between polls, 2 to 300; default 10",
            },
            {
                "name": "--since",
                "required": False,
                "type": "string",
                "note": "the cursor of an earlier watch; default: only posts after now",
            },
            {
                "name": "--team",
                "required": True,
                "type": "string",
                "note": "name or id of a team you belong to; refuses if several match",
            },
            {
                "name": "--timeout",
                "required": False,
                "type": "int",
                "note": "seconds to wait, at most 86400; default 300",
            },
        ],
    ),
    SkillSpec(
        id="chat.attachments",
        cli=["blumkin", "chat", "attachments"],
        summary=(
            "List attachments on a chat message (exactly one of --chat-id or --with, "
            "and exactly one of --message-id or --latest)"
        ),
        mutates=False,
        notifies_others=False,
        scopes=["Chat.Read"],
        args=[
            {
                "name": "--chat-id",
                "required": False,
                "type": "string",
                "note": "exactly one of --chat-id or --with",
            },
            {
                "name": "--latest",
                "required": False,
                "type": "flag",
                "note": "exactly one of --message-id or --latest; picks newest message "
                "carrying attachments",
            },
            {
                "name": "--message-id",
                "required": False,
                "type": "string",
                "note": "exactly one of --message-id or --latest",
            },
            {
                "name": "--with",
                "required": False,
                "type": "string",
                "note": "exactly one of --chat-id or --with; refuses if multiple matches",
            },
        ],
    ),
    SkillSpec(
        id="chat.attachments.download",
        cli=["blumkin", "chat", "attachments", "download"],
        summary=(
            "Download Teams chat files to disk (exactly one of --attachment-id or --all; "
            "requires files_scopes because chat files live in SharePoint/OneDrive)"
        ),
        mutates=False,
        notifies_others=False,
        scopes=["Chat.Read", "Files.Read"],
        args=[
            {
                "name": "--all",
                "required": False,
                "type": "flag",
                "note": "exactly one of --attachment-id or --all; --out must be a directory",
            },
            {
                "name": "--attachment-id",
                "required": False,
                "type": "string",
                "note": "exactly one of --attachment-id or --all",
            },
            {
                "name": "--chat-id",
                "required": False,
                "type": "string",
                "note": "exactly one of --chat-id or --with",
            },
            {
                "name": "--latest",
                "required": False,
                "type": "flag",
                "note": "exactly one of --message-id or --latest",
            },
            {
                "name": "--message-id",
                "required": False,
                "type": "string",
                "note": "exactly one of --message-id or --latest",
            },
            {
                "name": "--out",
                "required": True,
                "type": "path",
                "note": "file or directory; must be a directory with --all",
            },
            {
                "name": "--with",
                "required": False,
                "type": "string",
                "note": "exactly one of --chat-id or --with",
            },
        ],
    ),
    SkillSpec(
        id="chat.delete",
        cli=["blumkin", "chat", "delete"],
        summary=(
            "Soft-delete a chat message whose current body matches --expected-text "
            "(requires wo1162425_scopes)"
        ),
        mutates=True,
        notifies_others=True,
        scopes=["Chat.ReadWrite"],
        args=[
            {"name": "--chat-id", "required": True, "type": "string"},
            {
                "name": "--expected-text",
                "required": True,
                "type": "string",
                "note": "must match the message's current body exactly (after trimming)",
            },
            {"name": "--message-id", "required": True, "type": "string"},
            {"name": "--yes", "required": True, "type": "flag"},
        ],
    ),
    SkillSpec(
        id="chat.draft",
        cli=["blumkin", "chat", "draft"],
        summary=(
            "Compose a new chat message locally without sending it "
            "(requires wo1162425_scopes; --with or --chat-id; with no chat "
            "matching --with, looks the person up and chat.send creates the chat; two or more "
            "--with draft a new group chat, Microsoft only, created by chat.send)"
        ),
        mutates=True,
        notifies_others=False,
        scopes=["Chat.Read", "People.Read"],
        args=[
            {
                "name": "--attach",
                "required": False,
                "type": "string",
                "multiple": True,
                "keep_whitespace": True,
                "note": (
                    "Microsoft Teams only; a local file, repeated for several (at most 10). "
                    "Needs docs_scopes (Files.ReadWrite). Checked and listed now; chat.send "
                    "uploads each to your OneDrive and shares it read-only with the chat's "
                    "members only (no link)"
                ),
            },
            {
                "name": "--body-type",
                "required": False,
                "type": "enum",
                "values": ["text", "markdown", "html"],
                "note": (
                    "Microsoft (Teams) only; Google Chat accepts text only. How --text is "
                    "authored; default text (sent as typed); markdown is "
                    "rendered to HTML and html is reduced to what Teams supports; a "
                    "structured text body is refused (require_formatting_for_structured_chat)"
                ),
            },
            {
                "name": "--chat-id",
                "required": False,
                "type": "string",
                "note": "exactly one of --with, --chat-id or --user-id",
            },
            {"name": "--text", "required": True, "type": "string"},
            {
                "name": "--user-id",
                "required": False,
                "type": "string",
                "note": (
                    "Microsoft Teams only; the directory object id of the person (from "
                    "`team members list`), for a guest the name search cannot find; exclusive "
                    "with --with, --chat-id and --topic; needs directory_scopes"
                ),
            },
            {
                "name": "--topic",
                "required": False,
                "type": "string",
                "note": "group chat name; only with two or more --with, at most 250 characters",
            },
            {
                "name": "--with",
                "required": False,
                "type": "string",
                "multiple": True,
                "note": (
                    "--with or --chat-id, not both; refuses if multiple matches. Repeat it "
                    "(Microsoft only) to draft a group chat: each person is looked up, any "
                    "ambiguous, unknown or guest one is refused, nothing is created until "
                    "chat.send. A name is never split on commas"
                ),
            },
        ],
    ),
    SkillSpec(
        id="chat.edit",
        cli=["blumkin", "chat", "edit"],
        summary="Send a message body composed by `chat.edit-draft` (requires wo1162425_scopes)",
        mutates=True,
        notifies_others=True,
        scopes=["Chat.ReadWrite"],
        args=[
            {"name": "--draft-id", "required": True, "type": "string"},
            {"name": "--yes", "required": True, "type": "flag"},
        ],
    ),
    SkillSpec(
        id="chat.edit-draft",
        cli=["blumkin", "chat", "edit-draft"],
        summary=(
            "Compose a replacement chat-message body locally without editing it yet "
            "(requires wo1162425_scopes)"
        ),
        mutates=True,
        notifies_others=False,
        scopes=["Chat.ReadWrite"],
        args=[
            {
                "name": "--body-type",
                "required": False,
                "type": "enum",
                "values": ["text", "markdown", "html"],
                "note": (
                    "Microsoft (Teams) only; Google Chat accepts text only. How --text is "
                    "authored; default text (sent as typed); markdown is "
                    "rendered to HTML and html is reduced to what Teams supports; a "
                    "structured text body is refused (require_formatting_for_structured_chat)"
                ),
            },
            {"name": "--chat-id", "required": True, "type": "string"},
            {"name": "--message-id", "required": True, "type": "string"},
            {"name": "--text", "required": True, "type": "string"},
        ],
    ),
    SkillSpec(
        id="chat.find",
        cli=["blumkin", "chat", "find"],
        summary="Find Teams chats whose members match a display name, email or object id",
        mutates=False,
        notifies_others=False,
        scopes=["Chat.Read"],
        args=[
            {
                "name": "--with",
                "required": True,
                "type": "string",
                "note": (
                    "display-name substring; on Microsoft Teams an exact email or directory "
                    "object id also matches a member (Google: display name only)"
                ),
            }
        ],
    ),
    SkillSpec(
        id="chat.last",
        cli=["blumkin", "chat", "last"],
        summary=("Show the last N messages from one chat (exactly one of --with or --chat-id)"),
        mutates=False,
        notifies_others=False,
        scopes=["Chat.Read"],
        args=[
            {
                "name": "--chat-id",
                "required": False,
                "type": "string",
                "note": "exactly one of --with or --chat-id",
            },
            {
                "name": "--contains",
                "required": False,
                "type": "string",
                "note": "case-insensitive body filter over a local newest-first scan (max 500)",
            },
            {"name": "--n", "required": False, "type": "int"},
            {
                "name": "--with",
                "required": False,
                "type": "string",
                "note": "exactly one of --with or --chat-id; refuses if multiple matches",
            },
            {
                "name": "--allow-partial",
                "required": False,
                "type": "flag",
                "note": "accept a unique --with match although some chats could not be checked",
            },
        ],
    ),
    SkillSpec(
        id="chat.react",
        cli=["blumkin", "chat", "react"],
        summary=(
            "React to (or with --remove take back a reaction from) a chat message "
            "(requires wo1162425_scopes; Microsoft only)"
        ),
        mutates=True,
        notifies_others=True,
        scopes=["Chat.ReadWrite"],
        args=[
            {"name": "--chat-id", "required": True, "type": "string"},
            {
                "name": "--expected-text",
                "required": True,
                "type": "string",
                "note": "must match the current body (trimmed); empty only if it has no text",
            },
            {"name": "--message-id", "required": True, "type": "string"},
            {
                "name": "--reaction",
                "required": True,
                "type": "string",
                "note": (
                    "one of angry, done, eyes, heart, laugh, like, party, sad, surprised, thanks "
                    "(or its emoji)"
                ),
            },
            {"name": "--remove", "required": False, "type": "flag"},
            {"name": "--yes", "required": True, "type": "flag"},
        ],
    ),
    SkillSpec(
        id="chat.send",
        cli=["blumkin", "chat", "send"],
        summary="Send a message composed by `chat.draft` (requires wo1162425_scopes)",
        mutates=True,
        notifies_others=True,
        scopes=["Chat.ReadWrite"],
        args=[
            {"name": "--draft-id", "required": True, "type": "string"},
            {"name": "--yes", "required": True, "type": "flag"},
        ],
    ),
    SkillSpec(
        id="chat.watch",
        cli=["blumkin", "chat", "watch"],
        summary=(
            "Wait for a new message in one chat (exactly one of --with or --chat-id): returns "
            "the messages newer than the cursor, or exits 6 on timeout (read-only)"
        ),
        mutates=False,
        notifies_others=False,
        scopes=["Chat.Read"],
        args=[
            {
                "name": "--allow-partial",
                "required": False,
                "type": "flag",
                "note": "accept a unique --with match although some chats could not be checked",
            },
            {
                "name": "--chat-id",
                "required": False,
                "type": "string",
                "note": "exactly one of --with or --chat-id",
            },
            {
                "name": "--interval",
                "required": False,
                "type": "int",
                "note": "seconds between polls, 2 to 300; default 10",
            },
            {
                "name": "--since",
                "required": False,
                "type": "string",
                "note": "the cursor of an earlier watch; default: only messages after now",
            },
            {
                "name": "--timeout",
                "required": False,
                "type": "int",
                "note": "seconds to wait, at most 86400; default 300",
            },
            {
                "name": "--with",
                "required": False,
                "type": "string",
                "note": "exactly one of --with or --chat-id; refuses if multiple matches",
            },
        ],
    ),
    SkillSpec(
        id="docs.create",
        cli=["blumkin", "docs", "create"],
        summary=(
            "Author a document from a Markdown (or plain-text) body and store it in the "
            "user's drive: a real Google Doc, or a .docx uploaded to OneDrive on "
            "Microsoft. Does not notify anyone."
        ),
        mutates=True,
        notifies_others=False,
        scopes=["Files.ReadWrite"],
        args=[
            {"name": "--title", "required": True, "type": "string"},
            {
                "name": "--body",
                "required": False,
                "type": "string",
                "note": "exactly one of --body or --body-file",
            },
            {
                "name": "--body-file",
                "required": False,
                "type": "path",
                "note": "exactly one of --body or --body-file; UTF-8, under 1 MB",
            },
            {
                "name": "--format",
                "required": False,
                "type": "enum",
                "values": ["markdown", "text"],
                "note": "how --body is parsed; default markdown",
            },
            {
                "name": "--folder",
                "required": False,
                "type": "string",
                "note": "destination folder path (existing or created, e.g. "
                "'Language Classes/Portuguese Classes'); drive root if omitted",
            },
        ],
    ),
    SkillSpec(
        id="docs.read",
        cli=["blumkin", "docs", "read"],
        summary=(
            "Read a local PDF, DOCX, or XLSX already on disk - the output of drive "
            "download/export or attachment download - into text plus basic tables. "
            "Local only: no provider, auth, or network calls."
        ),
        mutates=False,
        notifies_others=False,
        scopes=[],
        args=[
            {"name": "--path", "required": True, "type": "path"},
            {
                "name": "--pages",
                "required": False,
                "type": "string",
                "note": "PDF only; 1-based page range(s) like 1-3 or 1,3,5",
            },
            {
                "name": "--sheet",
                "required": False,
                "type": "string",
                "note": "XLSX only; worksheet name or 1-based index; first sheet if omitted",
            },
            {
                "name": "--ocr",
                "required": False,
                "type": "flag",
                "note": "PDF only; use pdf2image + pytesseract when a page has no text layer",
            },
        ],
    ),
    SkillSpec(
        id="docs.update",
        cli=["blumkin", "docs", "update"],
        summary=(
            "Re-render an existing blumkin-created document in place - rename it, "
            "replace its whole body, or both - keeping its id, URL, and sharing. A "
            "body update overwrites any manual edits made in the document. Does not "
            "notify anyone."
        ),
        mutates=True,
        notifies_others=False,
        scopes=["Files.ReadWrite"],
        args=[
            {
                "name": "--id",
                "required": True,
                "type": "string",
                "note": "a document this blumkin install created (tracked locally); "
                "any other id is not_found (exit 5)",
            },
            {
                "name": "--title",
                "required": False,
                "type": "string",
                "note": "rename the file; unchanged if omitted",
            },
            {
                "name": "--body",
                "required": False,
                "type": "string",
                "note": "at most one of --body or --body-file; replaces the entire body",
            },
            {
                "name": "--body-file",
                "required": False,
                "type": "path",
                "note": "at most one of --body or --body-file; UTF-8, under 1 MB",
            },
            {
                "name": "--format",
                "required": False,
                "type": "enum",
                "values": ["markdown", "text"],
                "note": "how --body is parsed; default markdown",
            },
        ],
    ),
    SkillSpec(
        id="doctor",
        cli=["blumkin", "doctor"],
        summary="Check config, cache, and skill scope requirements",
        mutates=False,
        notifies_others=False,
        scopes=[],
        args=[],
    ),
    SkillSpec(
        id="drive.download",
        cli=["blumkin", "drive", "download"],
        summary=(
            "Download a drive file's raw bytes to --out (a file or a directory). "
            "Google-native docs are refused - use `drive export`. --out is a path "
            "on the host running the skill."
        ),
        mutates=False,
        notifies_others=False,
        scopes=["Files.ReadWrite"],
        args=[
            {"name": "--id", "required": True, "type": "string"},
            {"name": "--out", "required": True, "type": "path", "note": "file or directory"},
        ],
    ),
    SkillSpec(
        id="drive.export",
        cli=["blumkin", "drive", "export"],
        summary=(
            "Export a native doc to --to, MIME chosen from the extension "
            "(pdf/txt/html/csv/docx/xlsx/pptx on Google; pdf only on Microsoft). "
            "--to is a file path on the host running the skill."
        ),
        mutates=False,
        notifies_others=False,
        scopes=["Files.ReadWrite"],
        args=[
            {"name": "--id", "required": True, "type": "string"},
            {
                "name": "--to",
                "required": True,
                "type": "path",
                "note": "target file; extension selects the format",
            },
        ],
    ),
    SkillSpec(
        id="drive.get",
        cli=["blumkin", "drive", "get"],
        summary=(
            "Read one drive item's metadata (owners, parents, timestamps, web_url, "
            "export formats). OneDrive on Microsoft."
        ),
        mutates=False,
        notifies_others=False,
        scopes=["Files.ReadWrite"],
        args=[{"name": "--id", "required": True, "type": "string"}],
    ),
    SkillSpec(
        id="drive.list",
        cli=["blumkin", "drive", "list"],
        summary=(
            "List a drive folder or search it (Google Drive / OneDrive). No --folder* "
            "lists the drive root; --query is a name / full-text substring."
        ),
        mutates=False,
        notifies_others=False,
        scopes=["Files.ReadWrite"],
        args=[
            {
                "name": "--folder-id",
                "required": False,
                "type": "string",
                "note": "at most one of --folder-id or --folder",
            },
            {
                "name": "--folder",
                "required": False,
                "type": "string",
                "note": "native path on Microsoft; best-effort name walk on Google "
                "(ambiguous segment -> usage_error) - prefer --folder-id there",
            },
            {
                "name": "--query",
                "required": False,
                "type": "string",
                "note": "name / full-text substring; scoped to --folder* when given",
            },
            {
                "name": "--order",
                "required": False,
                "type": "enum",
                "values": ["modified", "name"],
                "note": "default modified (newest first)",
            },
            {
                "name": "--top",
                "required": False,
                "type": "int",
                "note": "max items; default 50, 0 = no cap (follows every page)",
            },
        ],
    ),
    SkillSpec(
        id="drive.mkdir",
        cli=["blumkin", "drive", "mkdir"],
        summary=(
            "Create a folder (mkdir -p: missing parents too). No-op if it exists. "
            "OneDrive on Microsoft."
        ),
        mutates=True,
        notifies_others=False,
        scopes=["Files.ReadWrite"],
        args=[
            {
                "name": "--path",
                "required": True,
                "type": "string",
                "note": "folder path; intermediate folders are created",
            },
            {"name": "--yes", "required": True, "type": "flag"},
        ],
    ),
    SkillSpec(
        id="drive.move",
        cli=["blumkin", "drive", "move"],
        summary=(
            "Reparent a file or folder into another folder (exactly one of --to / "
            "--to-id). id / URL / sharing are unchanged."
        ),
        mutates=True,
        notifies_others=False,
        scopes=["Files.ReadWrite"],
        args=[
            {"name": "--id", "required": True, "type": "string"},
            {
                "name": "--to",
                "required": False,
                "type": "string",
                "note": "destination folder path (exactly one of --to / --to-id)",
            },
            {
                "name": "--to-id",
                "required": False,
                "type": "string",
                "note": "destination folder id (exactly one of --to / --to-id)",
            },
            {
                "name": "--make-parents",
                "required": False,
                "type": "flag",
                "note": "create --to if it does not exist (mkdir -p)",
            },
            {"name": "--yes", "required": True, "type": "flag"},
        ],
    ),
    SkillSpec(
        id="drive.read",
        cli=["blumkin", "drive", "read"],
        summary=(
            "Read a Google Doc as flattened Markdown text (the inverse of docs "
            "create). Google only - fails closed on Microsoft (Graph has no Word "
            "content API)."
        ),
        mutates=False,
        notifies_others=False,
        scopes=["Files.ReadWrite"],
        args=[{"name": "--id", "required": True, "type": "string"}],
    ),
    SkillSpec(
        id="drive.rename",
        cli=["blumkin", "drive", "rename"],
        summary="Rename a file or folder in place (id / URL / sharing unchanged).",
        mutates=True,
        notifies_others=False,
        scopes=["Files.ReadWrite"],
        args=[
            {"name": "--id", "required": True, "type": "string"},
            {"name": "--name", "required": True, "type": "string"},
            {"name": "--yes", "required": True, "type": "flag"},
        ],
    ),
    SkillSpec(
        id="drive.upload",
        cli=["blumkin", "drive", "upload"],
        summary=(
            "Upload a local file to your drive (Google Drive or OneDrive) as a new file. "
            "Never replaces a file and refuses a name already taken in the folder; notifies no one."
        ),
        mutates=True,
        notifies_others=False,
        scopes=["Files.ReadWrite"],
        args=[
            {
                "name": "--file",
                "required": True,
                "type": "string",
                "note": (
                    "local file to upload: a regular file with a single link, at most 2 GiB, "
                    "never from blumkin's config directory or a credentials location"
                ),
            },
            {
                "name": "--folder",
                "required": False,
                "type": "string",
                "note": "destination folder path (must exist); default the drive root",
            },
            {
                "name": "--folder-id",
                "required": False,
                "type": "string",
                "note": "destination folder id (one of --folder / --folder-id)",
            },
            {
                "name": "--mime-type",
                "required": False,
                "type": "string",
                "note": "override the type detected from the file name",
            },
            {
                "name": "--name",
                "required": False,
                "type": "string",
                "note": "name in the drive; default the local file's name",
            },
            {"name": "--yes", "required": True, "type": "flag"},
        ],
    ),
    SkillSpec(
        id="mail.attachments",
        cli=["blumkin", "mail", "attachments"],
        summary="List attachments on a message",
        mutates=False,
        notifies_others=False,
        scopes=["Mail.ReadWrite"],
        args=[{"name": "--id", "required": True, "type": "string"}],
    ),
    SkillSpec(
        id="mail.attachments.download",
        cli=["blumkin", "mail", "attachments", "download"],
        summary=(
            "Download one or all file attachments from a message "
            "(exactly one of --attachment-id or --all; --out is a file or directory)"
        ),
        mutates=False,
        notifies_others=False,
        scopes=["Mail.ReadWrite"],
        args=[
            {"name": "--message-id", "required": True, "type": "string"},
            {
                "name": "--attachment-id",
                "required": False,
                "type": "string",
                "note": "exactly one of --attachment-id or --all",
            },
            {
                "name": "--all",
                "required": False,
                "type": "flag",
                "note": "exactly one of --attachment-id or --all; --out must be a directory",
            },
            {"name": "--out", "required": True, "type": "path"},
        ],
    ),
    SkillSpec(
        id="mail.auto-reply",
        cli=["blumkin", "mail", "auto-reply"],
        summary=(
            "Read, set, or clear the automatic-reply / vacation responder "
            "(Microsoft needs wo1162425_scopes + MailboxSettings.ReadWrite; "
            "Google needs gmail.settings.basic)"
        ),
        mutates=True,
        notifies_others=False,
        scopes=["MailboxSettings.ReadWrite"],
        args=[
            {
                "name": "--on",
                "required": False,
                "type": "flag",
                "note": "--on/--off; omit both to read. --on needs --message or --message-file",
            },
            {"name": "--off", "required": False, "type": "flag"},
            {"name": "--message", "required": False, "type": "string"},
            {"name": "--message-file", "required": False, "type": "path"},
            {
                "name": "--external-message",
                "required": False,
                "type": "string",
                "note": "Microsoft only; Google has one response body",
            },
            {
                "name": "--external",
                "required": False,
                "type": "enum",
                "values": ["none", "contacts", "all"],
            },
            {"name": "--start", "required": False, "type": "date"},
            {"name": "--until", "required": False, "type": "date"},
            {
                "name": "--yes",
                "required": False,
                "type": "flag",
                "note": "required with --on/--off",
            },
        ],
    ),
    SkillSpec(
        id="mail.cancel-send",
        cli=["blumkin", "mail", "cancel-send"],
        summary=(
            "Cancel a message still held in Outbox before its deferred-delivery "
            "window elapses (issue #365; does not notify recipients - the opposite)"
        ),
        mutates=True,
        notifies_others=False,
        scopes=["Mail.ReadWrite"],
        args=[{"name": "--id", "required": True, "type": "string"}],
    ),
    SkillSpec(
        id="mail.delete",
        cli=["blumkin", "mail", "delete"],
        summary="Move message(s) to Deleted Items / Trash (recoverable)",
        mutates=True,
        notifies_others=False,
        scopes=["Mail.ReadWrite"],
        args=[
            {"name": "--id", "required": True, "type": "string", "multiple": True},
            {"name": "--yes", "required": True, "type": "flag"},
        ],
    ),
    SkillSpec(
        id="mail.delete-draft",
        cli=["blumkin", "mail", "delete-draft"],
        summary="Delete a draft message (does not notify recipients)",
        mutates=True,
        notifies_others=False,
        scopes=["Mail.ReadWrite"],
        args=[{"name": "--id", "required": True, "type": "string"}],
    ),
    SkillSpec(
        id="mail.draft",
        cli=["blumkin", "mail", "draft"],
        summary=(
            "Create a mail draft (exactly one of --body or --body-file required; does not send)"
        ),
        mutates=True,
        notifies_others=False,
        scopes=["Mail.ReadWrite"],
        args=[
            {
                "name": "--to",
                "required": True,
                "type": "email",
                "note": "repeatable or comma-separated",
            },
            {
                "name": "--cc",
                "required": False,
                "type": "email",
                "note": "repeatable or comma-separated",
            },
            {
                "name": "--bcc",
                "required": False,
                "type": "email",
                "note": "repeatable or comma-separated",
            },
            {"name": "--subject", "required": True, "type": "string"},
            {
                "name": "--attach",
                "required": False,
                "type": "path",
                "multiple": True,
                "note": "repeatable; each file must be under 2 MB",
            },
            {
                "name": "--body",
                "required": False,
                "type": "string",
                "note": "exactly one of --body or --body-file",
            },
            {
                "name": "--body-file",
                "required": False,
                "type": "path",
                "note": "exactly one of --body or --body-file",
            },
            {
                "name": "--body-type",
                "required": False,
                "type": "enum",
                "values": ["markdown", "text", "html"],
                "note": (
                    "how --body is authored; default markdown (rendered to HTML on "
                    "the wire), or plain text when preferences.html_email = false"
                ),
            },
            {
                "name": "--new-thread",
                "required": False,
                "type": "flag",
                "note": (
                    "start a deliberate new conversation: skips the check that refuses a draft "
                    "that looks like a reply (use mail.reply / mail.forward to answer a message)"
                ),
            },
            {
                "name": "--no-signature",
                "required": False,
                "type": "flag",
                "note": "skip [mail.signature] when enabled in config",
            },
        ],
    ),
    SkillSpec(
        id="mail.folders",
        cli=["blumkin", "mail", "folders"],
        summary=(
            "List mail folders with their ids and message counts "
            "(counts come from Graph and may lag; not proof of emptiness)"
        ),
        mutates=False,
        notifies_others=False,
        scopes=["Mail.ReadWrite"],
        args=[],
    ),
    SkillSpec(
        id="mail.forward",
        cli=["blumkin", "mail", "forward"],
        summary="Create a forward draft carrying the original message (does not send)",
        mutates=True,
        notifies_others=False,
        scopes=["Mail.ReadWrite"],
        args=[
            {"name": "--id", "required": True, "type": "string"},
            {"name": "--to", "required": True, "type": "email"},
            {
                "name": "--cc",
                "required": False,
                "type": "email",
                "note": "adds to Graph-inherited CC; repeatable or comma-separated",
            },
            {
                "name": "--bcc",
                "required": False,
                "type": "email",
                "note": "adds to Graph-inherited BCC; repeatable or comma-separated",
            },
            {
                "name": "--body",
                "required": False,
                "type": "string",
                "note": "at most one of --body or --body-file; omit for an empty draft",
            },
            {"name": "--body-file", "required": False, "type": "path"},
            {
                "name": "--body-type",
                "required": False,
                "type": "enum",
                "values": ["markdown", "text", "html"],
                "note": (
                    "how --body is authored; default markdown (rendered to HTML on "
                    "the wire), or plain text when preferences.html_email = false"
                ),
            },
            {
                "name": "--no-signature",
                "required": False,
                "type": "flag",
                "note": "skip [mail.signature] when enabled in config",
            },
        ],
    ),
    SkillSpec(
        id="mail.get",
        cli=["blumkin", "mail", "get"],
        summary=(
            "Read one message in full, including its body and attachments; flags "
            "meeting invites/updates/cancellations via is_meeting_message and "
            "meeting_message_type, with linked_event_id/ical_uid/organizer_email/"
            "start/end when resolvable"
        ),
        mutates=False,
        notifies_others=False,
        scopes=["Mail.ReadWrite"],
        args=[
            {"name": "--id", "required": True, "type": "string"},
            {
                "name": "--body-type",
                "required": False,
                "type": "enum",
                "values": ["html", "text"],
                "note": "body format requested from Graph; defaults to text",
            },
            {
                "name": "--headers",
                "required": False,
                "type": "string",
                "multiple": True,
                "note": (
                    "raw headers are left out unless asked: `all`, or names such as "
                    "Date,Message-Id (repeatable or comma-separated); they run 50-70 KB"
                ),
            },
        ],
    ),
    SkillSpec(
        id="mail.inbox",
        cli=["blumkin", "mail", "inbox"],
        summary=(
            "List recent inbox messages, optionally filtered or searched; each item "
            "reports is_meeting_message/meeting_message_type so meeting invites can "
            "be spotted and triaged before opening them (Google accounts report both "
            "as null here — Gmail's list/search API omits the message body needed to "
            "classify them, so use mail.get for a Google message's meeting details)"
        ),
        mutates=False,
        notifies_others=False,
        scopes=["Mail.ReadWrite"],
        args=[
            {"name": "--from", "required": False, "type": "string"},
            {"name": "--subject", "required": False, "type": "string"},
            {
                "name": "--search",
                "required": False,
                "type": "string",
                "note": "Graph $search; cannot be combined with the other filters or --orderby",
            },
            {"name": "--since", "required": False, "type": "datetime"},
            {"name": "--until", "required": False, "type": "datetime"},
            {"name": "--unread", "required": False, "type": "flag"},
            {
                "name": "--importance",
                "required": False,
                "type": "enum",
                "values": ["high", "normal", "low"],
                "note": "server-side; cannot be combined with --search",
            },
            {
                "name": "--has-attachments",
                "required": False,
                "type": "flag",
                "note": "server-side; cannot be combined with --search",
            },
            {"name": "--top", "required": False, "type": "int"},
            {"name": "--tz", "required": False, "type": "iana_tz"},
            {
                "name": "--fields",
                "required": False,
                "type": "string",
                "multiple": True,
                "note": "repeatable or comma-separated; restrict each item to only these fields",
            },
        ],
    ),
    SkillSpec(
        id="mail.list",
        cli=["blumkin", "mail", "list"],
        summary=(
            "List recent messages from a mail folder "
            "(well-known name such as sentitems, or on Microsoft archive or a "
            "folder id; Google accepts only inbox, sentitems, drafts, deleteditems "
            "and junkemail; archive, outbox, a folder id and a custom name are "
            "Microsoft only); "
            "items report is_meeting_message/meeting_message_type (Google accounts "
            "report both as null here — use mail.get for a Google message's meeting "
            "details)"
        ),
        mutates=False,
        notifies_others=False,
        scopes=["Mail.ReadWrite"],
        args=[
            {
                "name": "--folder",
                "required": False,
                "type": "string",
                "note": "well-known name or folder id; omit for the whole mailbox",
            },
            {
                "name": "--orderby",
                "required": False,
                "type": "enum",
                "values": ["created", "received", "sent"],
            },
            {"name": "--from", "required": False, "type": "string"},
            {"name": "--subject", "required": False, "type": "string"},
            {
                "name": "--search",
                "required": False,
                "type": "string",
                "note": "Graph $search; cannot be combined with the other filters or --orderby",
            },
            {"name": "--since", "required": False, "type": "datetime"},
            {"name": "--until", "required": False, "type": "datetime"},
            {"name": "--unread", "required": False, "type": "flag"},
            {
                "name": "--importance",
                "required": False,
                "type": "enum",
                "values": ["high", "normal", "low"],
                "note": "server-side; cannot be combined with --search",
            },
            {
                "name": "--has-attachments",
                "required": False,
                "type": "flag",
                "note": "server-side; cannot be combined with --search",
            },
            {"name": "--top", "required": False, "type": "int"},
            {"name": "--tz", "required": False, "type": "iana_tz"},
            {
                "name": "--fields",
                "required": False,
                "type": "string",
                "multiple": True,
                "note": "repeatable or comma-separated; restrict each item to only these fields",
            },
        ],
    ),
    SkillSpec(
        id="mail.mark",
        cli=["blumkin", "mail", "mark"],
        summary="Set read/unread, the follow-up flag, and/or importance on message(s)",
        mutates=True,
        notifies_others=False,
        scopes=["Mail.ReadWrite"],
        args=[
            {"name": "--id", "required": True, "type": "string", "multiple": True},
            {
                "name": "--read",
                "required": False,
                "type": "flag",
                "note": "--read / --unread; Gmail UNREAD label",
            },
            {
                "name": "--flag",
                "required": False,
                "type": "flag",
                "note": "--flag / --unflag; Gmail STARRED label",
            },
            {
                "name": "--importance",
                "required": False,
                "type": "enum",
                "values": ["high", "normal", "low"],
                "note": "Gmail IMPORTANT label",
            },
            {"name": "--yes", "required": True, "type": "flag"},
        ],
    ),
    SkillSpec(
        id="mail.move",
        cli=["blumkin", "mail", "move"],
        summary="Move message(s) to a folder / label (or archive = remove Inbox)",
        mutates=True,
        notifies_others=False,
        scopes=["Mail.ReadWrite"],
        args=[
            {"name": "--id", "required": True, "type": "string", "multiple": True},
            {
                "name": "--to",
                "required": True,
                "type": "string",
                "note": "well-known name, folder id, or Gmail label",
            },
            {"name": "--yes", "required": True, "type": "flag"},
        ],
    ),
    SkillSpec(
        id="mail.reply",
        cli=["blumkin", "mail", "reply"],
        summary=(
            "Create a reply draft through Graph so it threads: recipients, subject, "
            "and conversation carry over from the original (does not send)"
        ),
        mutates=True,
        notifies_others=False,
        scopes=["Mail.ReadWrite"],
        args=[
            {"name": "--id", "required": True, "type": "string"},
            {"name": "--all", "required": False, "type": "flag", "note": "reply to everyone"},
            {
                "name": "--cc",
                "required": False,
                "type": "email",
                "note": "adds to Graph-inherited CC; repeatable or comma-separated",
            },
            {
                "name": "--bcc",
                "required": False,
                "type": "email",
                "note": "adds to Graph-inherited BCC; repeatable or comma-separated",
            },
            {
                "name": "--body",
                "required": False,
                "type": "string",
                "note": "at most one of --body or --body-file; omit for an empty draft",
            },
            {"name": "--body-file", "required": False, "type": "path"},
            {
                "name": "--body-type",
                "required": False,
                "type": "enum",
                "values": ["markdown", "text", "html"],
                "note": (
                    "how --body is authored; default markdown (rendered to HTML on "
                    "the wire), or plain text when preferences.html_email = false"
                ),
            },
            {
                "name": "--no-signature",
                "required": False,
                "type": "flag",
                "note": "skip [mail.signature] when enabled in config",
            },
        ],
    ),
    SkillSpec(
        id="mail.search",
        cli=["blumkin", "mail", "search"],
        summary=(
            "Search the whole mailbox (every folder); tags each hit with its folder "
            "and its is_meeting_message/meeting_message_type (Google accounts report "
            "both as null here — use mail.get for a Google message's meeting details)"
        ),
        mutates=False,
        notifies_others=False,
        scopes=["Mail.ReadWrite"],
        args=[
            {"name": "--query", "required": True, "type": "string"},
            {"name": "--since", "required": False, "type": "datetime"},
            {"name": "--until", "required": False, "type": "datetime"},
            {"name": "--top", "required": False, "type": "int", "note": "default 25"},
            {"name": "--tz", "required": False, "type": "iana_tz"},
            {
                "name": "--fields",
                "required": False,
                "type": "string",
                "multiple": True,
                "note": "repeatable or comma-separated; restrict each item to only these fields",
            },
        ],
    ),
    SkillSpec(
        id="mail.send-draft",
        cli=["blumkin", "mail", "send-draft"],
        summary="Send an existing draft message",
        mutates=True,
        notifies_others=True,
        scopes=["Mail.Send"],
        args=[
            {"name": "--id", "required": True, "type": "string"},
            {"name": "--yes", "required": True, "type": "flag"},
        ],
    ),
    SkillSpec(
        id="mail.signature",
        cli=["blumkin", "mail", "signature"],
        summary="Print the rendered [mail.signature] for the active profile (read-only)",
        mutates=False,
        notifies_others=False,
        scopes=[],
        args=[
            {
                "name": "--body-type",
                "required": False,
                "type": "enum",
                "values": ["html", "text"],
                "note": "default html",
            },
        ],
    ),
    SkillSpec(
        id="mail.thread",
        cli=["blumkin", "mail", "thread"],
        summary=(
            "List every message in the conversation a message belongs to, oldest "
            "first, including each one's is_meeting_message/meeting_message_type/"
            "organizer_email/start/end when full detail is requested"
        ),
        mutates=False,
        notifies_others=False,
        scopes=["Mail.ReadWrite"],
        args=[
            {"name": "--id", "required": True, "type": "string"},
            {"name": "--full", "required": False, "type": "flag", "note": "include each body"},
            {
                "name": "--body-type",
                "required": False,
                "type": "enum",
                "values": ["html", "text"],
                "note": "with --full; defaults to text",
            },
            {
                "name": "--fields",
                "required": False,
                "type": "string",
                "multiple": True,
                "note": "repeatable or comma-separated; restrict each item to only these fields",
            },
        ],
    ),
    SkillSpec(
        id="mail.update-draft",
        cli=["blumkin", "mail", "update-draft"],
        summary="Patch an existing draft in place (does not send)",
        mutates=True,
        notifies_others=False,
        scopes=["Mail.ReadWrite"],
        args=[
            {"name": "--id", "required": True, "type": "string"},
            {
                "name": "--attach",
                "required": False,
                "type": "path",
                "multiple": True,
                "note": (
                    "repeatable; adds to the draft's existing attachments, reusing"
                    " (not duplicating) a file whose name and content already match one"
                ),
            },
            {
                "name": "--keep-quoted",
                "required": False,
                "type": "flag",
                "note": "re-append the quoted original from the existing draft",
            },
            {
                "name": "--new-thread",
                "required": False,
                "type": "flag",
                "note": (
                    "allow a subject change that breaks a reply/forward draft's thread, or a "
                    "reply marker (RE:/FW:) on a draft that is not a reply: you mean to "
                    "start a new conversation"
                ),
            },
            {
                "name": "--no-signature",
                "required": False,
                "type": "flag",
                "note": "skip reapplying [mail.signature] when replacing the body",
            },
            {"name": "--subject", "required": False, "type": "string"},
            {
                "name": "--to",
                "required": False,
                "type": "email",
                "note": "replaces entire To list; repeatable or comma-separated",
            },
            {
                "name": "--cc",
                "required": False,
                "type": "email",
                "note": "replaces entire CC list; repeatable or comma-separated",
            },
            {
                "name": "--bcc",
                "required": False,
                "type": "email",
                "note": "replaces entire BCC list; repeatable or comma-separated",
            },
            {"name": "--body", "required": False, "type": "string"},
            {"name": "--body-file", "required": False, "type": "path"},
            {
                "name": "--body-type",
                "required": False,
                "type": "enum",
                "values": ["markdown", "text", "html"],
                "note": (
                    "how --body is authored; default markdown (rendered to HTML on "
                    "the wire), or plain text when preferences.html_email = false"
                ),
            },
        ],
    ),
    SkillSpec(
        id="mcp.serve",
        cli=["blumkin", "mcp", "serve"],
        summary="Run blumkin as a Model Context Protocol stdio server for MCP-aware clients",
        mutates=False,
        notifies_others=False,
        scopes=[],
        args=[
            {"name": "--profile", "required": False, "type": "string"},
            {"name": "--read-only", "required": False, "type": "flag"},
            {"name": "--only", "required": False, "type": "string", "multiple": True},
            {
                "name": "--tool-names",
                "required": False,
                "type": "enum",
                "values": ["dotted", "underscore"],
            },
            {
                "name": "--tool-mode",
                "required": False,
                "type": "enum",
                "values": ["flat", "indexed"],
            },
        ],
    ),
    SkillSpec(
        id="meeting.get",
        cli=["blumkin", "meeting", "get"],
        summary=(
            "Show online-meeting details for a calendar event you organize "
            "(requires wo1162425_scopes; attendee-only meetings are not in /me/onlineMeetings)"
        ),
        mutates=False,
        notifies_others=False,
        scopes=["Calendars.ReadWrite", "OnlineMeetings.ReadWrite"],
        args=[{"name": "--event-id", "required": True, "type": "string"}],
    ),
    SkillSpec(
        id="meeting.transcription",
        cli=["blumkin", "meeting", "transcription"],
        summary=(
            "Show or enable allowTranscription on an online meeting (requires wo1162425_scopes)"
        ),
        mutates=True,
        notifies_others=False,
        scopes=["Calendars.ReadWrite", "OnlineMeetings.ReadWrite"],
        args=[
            {"name": "--event-id", "required": True, "type": "string"},
            {"name": "--enable", "required": False, "type": "flag"},
            {
                "name": "--yes",
                "required": False,
                "type": "flag",
                "note": "required with --enable",
            },
        ],
    ),
    SkillSpec(
        id="people.context",
        cli=["blumkin", "people", "context"],
        summary=(
            "List the operator's ~/.config/blumkin/email-context.md contacts "
            "(name, aliases, email, notes) - read-only, no network"
        ),
        mutates=False,
        notifies_others=False,
        scopes=[],
        args=[
            {
                "name": "--name",
                "required": False,
                "type": "string",
                "note": "filter to one contact by name or alias",
            },
        ],
    ),
    SkillSpec(
        id="people.resolve",
        cli=["blumkin", "people", "resolve"],
        summary=(
            "Resolve a display name or email via Graph people search "
            "(fail-closed on zero or multiple matches; requires wo1162425_scopes + "
            "People.Read)"
        ),
        mutates=False,
        notifies_others=False,
        scopes=["People.Read"],
        args=[
            {
                "name": "--name",
                "required": False,
                "type": "string",
                "note": "display name search; provide --name and/or --email",
            },
            {
                "name": "--email",
                "required": False,
                "type": "email",
                "note": "exact email filter / reverse lookup; provide --name and/or --email",
            },
            {"name": "--top", "required": False, "type": "int", "note": "default 10, max 50"},
        ],
    ),
    SkillSpec(
        id="skills.describe",
        cli=["blumkin", "skills", "describe"],
        summary="Describe one skill by id",
        mutates=False,
        notifies_others=False,
        scopes=[],
        args=[{"name": "skill-id", "required": True, "type": "string"}],
    ),
    SkillSpec(
        id="skills.domains",
        cli=["blumkin", "skills", "domains"],
        summary="List the skill domains with how many skills each holds",
        mutates=False,
        notifies_others=False,
        scopes=[],
        args=[],
    ),
    SkillSpec(
        id="skills.list",
        cli=["blumkin", "skills", "list"],
        summary="List Blumkin skills for agent discovery",
        mutates=False,
        notifies_others=False,
        scopes=[],
        args=[
            {
                "name": "--domain",
                "required": False,
                "type": "string",
                "note": "only skills in this domain (see skills domains)",
            }
        ],
    ),
    SkillSpec(
        id="skills.search",
        cli=["blumkin", "skills", "search"],
        summary="Find skills whose id or summary contains a text",
        mutates=False,
        notifies_others=False,
        scopes=[],
        args=[
            {"name": "query", "required": True, "type": "string"},
            {
                "name": "--domain",
                "required": False,
                "type": "string",
                "note": "only skills in this domain",
            },
        ],
    ),
    SkillSpec(
        id="tasks.create",
        cli=["blumkin", "tasks", "create"],
        summary=(
            "Write a new ~/.config/blumkin/tasks/<name>.md prompt template "
            "(or the active profile's tasks/ when that directory exists)"
        ),
        mutates=True,
        notifies_others=False,
        scopes=[],
        args=[
            {
                "name": "--force",
                "required": False,
                "type": "flag",
                "note": "overwrite an existing template file",
            },
            {
                "name": "--input",
                "required": False,
                "type": "string",
                "note": "one-line Input: field",
            },
            {
                "name": "--name",
                "required": True,
                "type": "string",
                "note": "file stem: lowercase letters, digits, ., _, -",
            },
            {
                "name": "--output",
                "required": False,
                "type": "string",
                "note": "one-line Output: field",
            },
            {
                "name": "--prompt",
                "required": True,
                "type": "string",
                "note": "Prompt: block body (multi-line OK)",
            },
            {
                "name": "--title",
                "required": False,
                "type": "string",
                "note": "optional # Title line",
            },
            {
                "name": "--trigger",
                "required": False,
                "type": "string",
                "note": "one-line Trigger: field",
            },
        ],
    ),
    SkillSpec(
        id="tasks.delete",
        cli=["blumkin", "tasks", "delete"],
        summary="Delete a prompt template file (requires --yes; --dry-run shows the path)",
        mutates=True,
        notifies_others=False,
        scopes=[],
        args=[
            {
                "name": "--dry-run",
                "required": False,
                "type": "flag",
                "note": "show the path that would be removed; no --yes needed",
            },
            {
                "name": "--name",
                "required": True,
                "type": "string",
                "note": "template name; a unique prefix is accepted",
            },
            {
                "name": "--yes",
                "required": True,
                "type": "flag",
                "note": "required to delete (not needed with --dry-run)",
            },
        ],
    ),
    SkillSpec(
        id="tasks.list",
        cli=["blumkin", "tasks", "list"],
        summary=(
            "List the operator's ~/.config/blumkin/tasks/*.md prompt templates "
            "(name, title, trigger, input, output) - read-only, no network"
        ),
        mutates=False,
        notifies_others=False,
        scopes=[],
        args=[],
    ),
    SkillSpec(
        id="tasks.show",
        cli=["blumkin", "tasks", "show"],
        summary="Show one prompt template in full, including its Prompt: block",
        mutates=False,
        notifies_others=False,
        scopes=[],
        args=[
            {
                "name": "--name",
                "required": True,
                "type": "string",
                "note": "template name; a unique prefix is accepted",
            },
        ],
    ),
    SkillSpec(
        id="tasks.update",
        cli=["blumkin", "tasks", "update"],
        summary=(
            "Update fields on an existing prompt template in place; "
            "unspecified fields are preserved"
        ),
        mutates=True,
        notifies_others=False,
        scopes=[],
        args=[
            {
                "name": "--append-prompt",
                "required": False,
                "type": "string",
                "note": "add this text after the end of the Prompt: block",
            },
            {
                "name": "--input",
                "required": False,
                "type": "string",
                "note": "replace the Input: field",
            },
            {
                "name": "--name",
                "required": True,
                "type": "string",
                "note": "template name; a unique prefix is accepted",
            },
            {
                "name": "--output",
                "required": False,
                "type": "string",
                "note": "replace the Output: field",
            },
            {
                "name": "--prompt",
                "required": False,
                "type": "string",
                "note": "replace the Prompt: block body",
            },
            {
                "name": "--replace-new",
                "required": False,
                "type": "string",
                "note": "with --replace-old: the text that takes the passage's place",
            },
            {
                "name": "--replace-old",
                "required": False,
                "type": "string",
                "note": "with --replace-new: the passage of the prompt to change; must match once",
            },
            {
                "name": "--title",
                "required": False,
                "type": "string",
                "note": "replace the # Title line",
            },
            {
                "name": "--trigger",
                "required": False,
                "type": "string",
                "note": "replace the Trigger: field",
            },
        ],
    ),
    SkillSpec(
        id="team.list",
        cli=["blumkin", "team", "list"],
        summary=(
            "List the Teams teams you have joined, with archived state "
            "(requires channel_scopes; Microsoft only; read-only)"
        ),
        mutates=False,
        notifies_others=False,
        scopes=["Team.ReadBasic.All"],
        args=[],
    ),
    SkillSpec(
        id="team.members.list",
        cli=["blumkin", "team", "members", "list"],
        summary=(
            "List a team's members with roles (requires channel_manage_scopes; Microsoft only; "
            "read-only)"
        ),
        mutates=False,
        notifies_others=False,
        scopes=["TeamMember.Read.All"],
        args=[
            {
                "name": "--team",
                "required": True,
                "type": "string",
                "note": "name or id of a team you belong to; refuses if several match",
            }
        ],
    ),
]


def _enrich_args() -> None:
    """Attach the resolved provider kwarg (``param``) and coercion hint to every arg.

    Runs once at import so ``describe_skill`` and ``skills_catalog`` agree. ``param``
    is the single source the dispatch layer and the MCP server read, and
    ``tests/test_skills_schema.py`` pins it against the live provider signatures.
    """
    for skill in SKILLS:
        bespoke = skill.id in BESPOKE_SKILLS
        for arg in skill.args:
            arg["param"] = resolve_arg_param(skill.id, arg)
            if bespoke:
                continue  # no provider method - a coerce hint would be meaningless
            coerce = _ARG_COERCE.get((skill.id, arg["name"]))
            if coerce is not None:
                arg["coerce"] = coerce


_enrich_args()


def describe_skill(skill_id: str) -> SkillSpec | None:
    for skill in SKILLS:
        if skill.id == skill_id:
            return skill
    return None


def skill_domain(skill_id: str) -> str:
    """The domain of a skill: the first segment of its dotted id (``mail`` for ``mail.draft``)."""
    return skill_id.split(".", 1)[0]


def skill_domains() -> list[dict[str, Any]]:
    """Every domain, sorted, with how many skills it holds and a sample of their ids."""
    grouped: dict[str, list[str]] = {}
    for skill in SKILLS:
        grouped.setdefault(skill_domain(skill.id), []).append(skill.id)
    return [
        {
            "count": len(ids),
            "domain": domain,
            "summary": "Skills: "
            + ", ".join(i.split(".", 1)[-1] for i in sorted(ids)[:6])
            + (", ..." if len(ids) > 6 else ""),
        }
        for domain, ids in sorted(grouped.items())
    ]


def search_skills(query: str, *, domain: str | None = None) -> list[dict[str, Any]]:
    """Catalog entries whose id or summary contains ``query`` (case-insensitive)."""
    needle = query.strip().lower()
    return [
        skill
        for skill in skills_catalog()["skills"]
        if (domain is None or skill["domain"] == domain)
        and (needle in skill["id"].lower() or needle in skill["summary"].lower())
    ]


def skills_catalog() -> dict[str, Any]:
    package, commit = get_build_info()
    return {
        "build": {"commit": commit, "version": package},
        "cli": "blumkin",
        "skills": [
            {
                "args": list(skill.args),
                "cli": list(skill.cli),
                "domain": skill_domain(skill.id),
                "id": skill.id,
                "mutates": skill.mutates,
                "notifies_others": skill.notifies_others,
                "scopes": list(skill.scopes),
                "summary": skill.summary,
            }
            for skill in SKILLS
        ],
        "version": 1,
    }
