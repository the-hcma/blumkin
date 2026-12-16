"""A thin stdio MCP adapter: one tool per blumkin skill, dispatched through run_skill.

The MCP host (Claude Code, GitHub Copilot CLI, Grok) spawns
``blumkin mcp serve`` as a child process, speaks JSON-RPC over stdin/stdout, and
reaps it on session close. There is no daemon and no new auth surface - the same
on-disk token cache and ``load_config`` the CLI uses.

Tools are derived 1:1 from ``skills_catalog()`` so the CLI stays the source of
truth. A tool whose ``run_skill`` consent gate demands ``--yes`` (every notifying
skill, plus ``mail delete`` / ``mark`` / ``move`` and the ``mail.auto-reply`` /
``meeting.transcription`` setting changes) carries a required synthetic
``confirm`` boolean - the MCP mirror of the CLI's ``--yes``.
"""

from __future__ import annotations

import asyncio
import difflib
import json
import re
import threading
import time
import tomllib
from collections.abc import Callable
from typing import Any

from blumkin.config import list_profiles, load_config
from blumkin.providers.kind import ProviderConfigError
from blumkin.skills import BESPOKE_SKILLS, LONG_RUNNING_SKILLS, skill_domain, skills_catalog
from blumkin.skills.dispatch import run_skill
from blumkin.skills.errors import ServerOutdatedError, UnknownArgumentError, classify_exception
from blumkin.version import build_version, read_installed_version, running_command

try:
    import mcp.types as types
    from mcp.server.lowlevel import Server
    from mcp.server.runner import serve_loop
    from mcp.server.stdio import stdio_server
except ModuleNotFoundError as exc:  # pragma: no cover - the CLI wrapper re-raises with a hint
    # `mcp` is a core dependency since 1.4.0; reaching here means this install is
    # stale (e.g. an editable checkout that hasn't re-synced), not a missing extra.
    raise ModuleNotFoundError(
        "the blumkin MCP server needs the `mcp` package, which is missing from "
        "this install; reinstall with `pipx install --force blumkin` "
        "(or `uv sync` from a checkout)"
    ) from exc

# BESPOKE_SKILLS (auth verbs, doctor, skills.*, mail.signature, mcp.serve) have no
# WorkspaceProvider method, so they can never be dispatched - never expose them.
# LONG_RUNNING_SKILLS (the watches) block for minutes and have no exit code over MCP: CLI only.
_EXCLUDED = BESPOKE_SKILLS | LONG_RUNNING_SKILLS
# Known wrong guesses: (tool, argument the caller sent) -> what to send instead (issue #456).
_ARGUMENT_HINTS = {
    ("calendar.create", "attendees"): (
        "calendar.create has no attendees: create the event, then add them with "
        "calendar.update (event_id, with=[...], confirm=true)"
    ),
    ("calendar.create", "end"): (
        "calendar.create takes duration (for example 30m), not end; calendar.update accepts end"
    ),
    ("calendar.create", "teams"): (
        "Microsoft timed events attach a Teams meeting by default; pass no_teams=true to leave "
        "it off (Google calendar.create attaches no online meeting)"
    ),
}
_CONFIRM_SKILLS = frozenset({"mail.auto-reply", "meeting.transcription", "tasks.delete"})
# A synthetic read-only tool (not a catalog skill) so an agent can enumerate the
# accounts this server can act as without shell access - issue #227.
_PROFILES_LIST_TOOL = "profiles.list"
# `--tool-mode indexed` (issue #1014): three generic tools instead of one per skill, so a client
# with a tight tool budget finds a skill by searching the catalog, then calls it by id.
_SKILLS_CALL_TOOL = "skills.call"
_SKILLS_DESCRIBE_TOOL = "skills.describe"
_SKILLS_SEARCH_TOOL = "skills.search"
_INDEX_TOOLS = (_SKILLS_SEARCH_TOOL, _SKILLS_DESCRIBE_TOOL, _SKILLS_CALL_TOOL)
# `--tool-names underscore` (see `tool_wire_name`): Grok skips any tool whose name is not ASCII
# letters, digits, underscores and hyphens, so a dotted id is offered with underscores instead.
_JSON_TYPE = {
    "string": "string",
    "path": "string",
    "duration": "string",
    "iana_tz": "string",
    "email": "string",
    "enum": "string",
    "date": "string",
    "datetime": "string",
    "int": "integer",
    "flag": "boolean",
}


def build_tools(
    *,
    read_only: bool = False,
    only: tuple[str, ...] = (),
    profiles: list[dict[str, Any]] | None = None,
    pinned: bool = False,
) -> list[types.Tool]:
    profiles = profiles or []
    multi = not pinned and len(profiles) >= 2
    tools: list[types.Tool] = []
    for skill in skills_catalog()["skills"]:
        sid = skill["id"]
        if sid in _EXCLUDED:
            continue
        if read_only and skill["mutates"]:
            continue
        if only and not any(sid == p or sid.startswith(f"{p}.") for p in only):
            continue
        meta = {"anthropic/requiresUserInteraction": True} if _needs_confirm(skill) else None
        tools.append(
            types.Tool(
                name=sid,
                description=skill["summary"],
                input_schema=_input_schema(skill, profiles=profiles, multi=multi),
                annotations=_annotations(skill),
                _meta=meta,
            )
        )
    if _selected(_PROFILES_LIST_TOOL, only):
        tools.append(_profiles_list_tool())
    return tools


def build_server(
    *,
    profile: str | None = None,
    read_only: bool = False,
    only: tuple[str, ...] = (),
    stale_check: Callable[[], ServerOutdatedError | None] | None = None,
    tool_names: str = "dotted",
    tool_mode: str = "flat",
) -> Server:
    """Build the low-level MCP `Server`.

    `stale_check` is `None` for every direct caller except `_serve_async`
    (which passes `_stale_server_checker`'s closure - issue #408): kept as an
    explicit, defaulted parameter rather than computed unconditionally in
    here so building a server for tests/introspection never spawns the
    `--version` subprocess that check needs. It is a callable, re-invoked on
    every tool call (internally rate-limited), rather than a value computed
    once here - a server that has been running since *before* an upgrade
    landed must notice the swap while still serving, not only at startup
    (review finding on PR #409: a value frozen at construction time can
    never observe a build change that happens after the server is already
    up).
    """
    pinned = profile is not None
    profiles = _safe_list_profiles()
    multi = not pinned and len(profiles) >= 2
    profile_names = {item["name"] for item in profiles}
    tools = build_tools(read_only=read_only, only=only, profiles=profiles, pinned=pinned)
    # Handlers, hints and the schema tables all key on the dotted id. Only the names a client
    # lists and calls change, and a called name is mapped back to its id before anything else.
    by_wire = {tool_wire_name(tool.name, tool_names): tool.name for tool in tools}
    if len(by_wire) != len(tools):
        raise ValueError(f"--tool-names {tool_names}: two tools would share a name")
    # Every id a text could name, not only the listed ones: `--read-only` or `--only` drop a tool
    # from the list but a description may still point at it.
    all_ids = [s["id"] for s in skills_catalog()["skills"] if s["id"] not in _EXCLUDED]
    all_ids.append(_PROFILES_LIST_TOOL)
    indexed = tool_mode == "indexed"
    if indexed:
        # Skill ids stay dotted in indexed mode: `skills.call` takes the canonical id.
        all_ids = [*_INDEX_TOOLS, _PROFILES_LIST_TOOL]
        by_wire = {tool_wire_name(i, tool_names): i for i in _INDEX_TOOLS}
        if any(tool.name == _PROFILES_LIST_TOOL for tool in tools):
            by_wire[tool_wire_name(_PROFILES_LIST_TOOL, tool_names)] = _PROFILES_LIST_TOOL

    def client_text(text: str) -> str:
        return _rename_ids(text, all_ids, tool_names)

    names = {tool.name for tool in tools}
    if indexed:
        index_tools = _index_tools(
            multi=multi,
            profiles=profiles,
            skills=[s for s in skills_catalog()["skills"] if s["id"] in names],
        )
        keep = [t for t in tools if t.name == _PROFILES_LIST_TOOL]
        listed = [_client_tool(t, tool_names, client_text) for t in [*index_tools, *keep]]
    else:
        listed = [_client_tool(tool, tool_names, client_text) for tool in tools]
    schemas = {tool.name: tool.input_schema for tool in tools}
    skills_by_id = {s["id"]: s for s in skills_catalog()["skills"] if s["id"] in names}
    tool_props = {tool.name: set(tool.input_schema["properties"]) for tool in tools}
    bool_props = {
        tool.name: {
            key
            for key, spec in tool.input_schema["properties"].items()
            if spec.get("type") == "boolean"
        }
        for tool in tools
    }

    async def on_list_tools(_ctx: Any, _params: Any) -> types.ListToolsResult:
        return types.ListToolsResult(tools=listed)

    # Only fixed text is reworded: tool descriptions and the hint for a known wrong guess. Profile
    # names, emails and anything a skill put in a message are data and are never rewritten.
    profiles_tool = tool_wire_name(_PROFILES_LIST_TOOL, tool_names)

    async def on_call_tool(_ctx: Any, params: Any) -> types.CallToolResult:
        if stale_check is not None:
            # Off the event-loop thread (`asyncio.to_thread`): `stale_check`
            # can run a real `--version` subprocess with up to a 30s
            # timeout, and calling it inline here would block every other
            # concurrent tool call on this server for that long (PR #409
            # review).
            stale_error = await asyncio.to_thread(stale_check)
            if stale_error is not None:
                # Issue #408: every tool call on a server whose own build has
                # fallen behind the currently installed one is short-circuited
                # here, before any dispatch is attempted - a stale server's
                # actual failure mode (its in-memory socket/agent state no
                # longer matches reality) previously surfaced misleadingly as
                # `auth_required` instead of "restart me".
                return _error_result(stale_error)
        tool_id = by_wire.get(params.name, "")  # a name this server did not list is unknown
        if tool_id == _PROFILES_LIST_TOOL and _PROFILES_LIST_TOOL in names:
            if params.arguments:
                return _error_result(
                    _unknown_argument_error(params.name, sorted(params.arguments), set())
                )
            return _profiles_list_result(profiles, pinned_name=profile)
        shown = params.name
        raw_args: dict[str, Any] = dict(params.arguments or {})
        if indexed and tool_id == _SKILLS_SEARCH_TOOL:
            return _search_result(raw_args, skills_by_id)
        if indexed and tool_id == _SKILLS_DESCRIBE_TOOL:
            return _describe_result(raw_args, skills_by_id, schemas, client_text)
        if indexed and tool_id == _SKILLS_CALL_TOOL:
            stray = sorted(set(raw_args) - {"arguments", "profile", "skill"})
            if stray:
                return _error_result(
                    _unknown_argument_error(params.name, stray, {"arguments", "profile", "skill"})
                )
            inner = raw_args.get("skill")
            inner_args = raw_args.get("arguments", {})
            if not isinstance(inner, str) or not isinstance(inner_args, dict):
                return _error_result(
                    ValueError("`skill` must be a skill id and `arguments` an object")
                )
            if inner not in names or inner == _PROFILES_LIST_TOOL:
                return _error_result(
                    LookupError(
                        client_text(f"unknown skill: {inner} (find ids with {_SKILLS_SEARCH_TOOL})")
                    )
                )
            if "profile" in inner_args:
                return _error_result(
                    ValueError("pass `profile` next to `skill`, not inside `arguments`")
                )
            outer_profile = raw_args.get("profile")
            tool_id, shown = inner, inner
            raw_args = dict(inner_args)
            if outer_profile is not None:
                raw_args["profile"] = outer_profile
        elif indexed:
            return _error_result(LookupError(f"unknown tool: {params.name}"))
        if tool_id not in names:
            # Not reworded: it must keep the name the client sent, not the one it should send.
            return _error_result(LookupError(f"unknown tool: {params.name}"))
        args: dict[str, Any] = raw_args
        # Per-call account selection (issue #227): a pinned server ignores it, a
        # multi-account server requires it, a single-account server may omit it.
        try:
            selected_profile = _effective_profile(
                args.pop("profile", None),
                pinned_name=profile,
                multi=multi,
                names=profile_names,
                profiles_tool=profiles_tool,
            )
        except ValueError as exc:
            return _error_result(exc)
        # `yes` is the internal consent token; a client consents via `confirm`.
        # An inbound `yes` (e.g. `"yes": "false"`, truthy) would smuggle past the gate.
        if "yes" in args:
            return _error_result(ValueError("pass `confirm`, not `yes`, to consent"))
        # An argument the skill does not declare would be dropped and the call would still
        # succeed (issue #456: attendees, end and teams on calendar.create): refuse it.
        unknown = _unknown_arguments(args, tool_props[tool_id])
        if unknown:
            return _error_result(
                _unknown_argument_error(
                    shown, unknown, tool_props[tool_id], tool_id=tool_id, rewrite=client_text
                )
            )
        # The low-level Server does not type-check arguments against the schema, so
        # a model can send `"confirm": "false"` (truthy) or `"enable": "false"`.
        # Every property advertised as boolean must arrive as a real JSON bool -
        # `bool("false")` must never become a silent yes or a flipped flag.
        for key, value in args.items():
            if key in bool_props[tool_id] and not isinstance(value, bool):
                return _error_result(ValueError(f"`{key}` must be a JSON boolean (true or false)"))
        if "confirm" in args:
            args["yes"] = args.pop("confirm")
        if "on" in args:
            on = args.pop("on")
            args["on"], args["off"] = on, not on
        try:
            payload = await run_skill(tool_id, args, config=load_config(profile=selected_profile))
        except Exception as exc:  # noqa: BLE001 - classify_exception owns the taxonomy
            return _error_result(exc)
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps(payload))],
            structured_content=payload,
        )

    return Server(
        "blumkin",
        version=build_version(),
        instructions=_with_index(
            _server_instructions(profiles, pinned_name=profile, profiles_tool=profiles_tool),
            list(skills_by_id.values()) if indexed else None,
            client_text,
        ),
        on_list_tools=on_list_tools,
        on_call_tool=on_call_tool,
    )


def serve(
    *,
    profile: str | None = None,
    read_only: bool = False,
    only: tuple[str, ...] = (),
    tool_names: str = "dotted",
    tool_mode: str = "flat",
) -> None:
    """Run the stdio MCP server; blocks until the client disconnects."""
    import anyio

    anyio.run(
        lambda: _serve_async(
            profile=profile,
            read_only=read_only,
            only=only,
            tool_names=tool_names,
            tool_mode=tool_mode,
        )
    )


async def serve_streams(server: Server, read_stream: Any, write_stream: Any) -> None:
    """Serve one connection in the handshake era only, until the client disconnects.

    `Server.run` drives the SDK's dual-era loop, where the client's first request decides the
    era. A client that opens with a request carrying the 2026-07-28 `_meta` envelope (a probe)
    locks the connection to that era, and its fallback `initialize` is then refused with
    -32022 "the initialize handshake is not accepted"; over stdio there is no second
    connection to retry on, so Copilot CLI could never connect (issue #563). Serving the
    handshake loop directly accepts that `initialize` and answers an enveloped request that
    arrives before it with an error the client can recover from. This uses the SDK's public
    `serve_loop`, entered inside the server lifespan exactly as `Server.run` does.

    The cost: a client that speaks only the 2026-07-28 era cannot use this stdio server, since
    it never sends `initialize`. Revisit when `Server.run` lets a probe fall back to the
    handshake.
    """
    try:
        async with server.lifespan(server) as lifespan_state:
            await serve_loop(
                server,
                read_stream,
                write_stream,
                lifespan_state=lifespan_state,
                init_options=server.create_initialization_options(),
            )
    finally:
        await write_stream.aclose()


def tool_wire_name(tool_id: str, style: str = "dotted") -> str:
    """The name a client sees for ``tool_id``: the id itself, or with underscores for dots."""
    return tool_id.replace(".", "_") if style == "underscore" else tool_id


def _annotations(skill: dict[str, Any]) -> types.ToolAnnotations:
    return types.ToolAnnotations(
        read_only_hint=not skill["mutates"],
        destructive_hint=skill["notifies_others"],
        open_world_hint=True,
    )


def _client_tool(tool: types.Tool, style: str, rewrite: Callable[[str], str]) -> types.Tool:
    """``tool`` as a client of this ``style`` sees it: renamed, its text renamed to match."""
    if style == "dotted":
        return tool
    schema = json.loads(json.dumps(tool.input_schema))
    for key, spec in schema.get("properties", {}).items():
        if key == "profile":  # lists the accounts: data, not tool references
            continue
        for node in (spec, spec.get("items")):  # a repeatable argument keeps its note in `items`
            if isinstance(node, dict) and isinstance(node.get("description"), str):
                node["description"] = rewrite(node["description"])
    return tool.model_copy(
        update={
            "name": tool_wire_name(tool.name, style),
            "description": rewrite(tool.description or ""),
            "input_schema": schema,
        }
    )


def _error_result(exc: BaseException) -> types.CallToolResult:
    info = classify_exception(exc)
    body: dict[str, Any] = {"ok": False, "error": info.slug, "message": info.message}
    if info.hint:
        body["hint"] = info.hint
    if info.agent_instructions:
        body["agent_instructions"] = info.agent_instructions
    if info.retry_after_seconds is not None:
        body["retry_after_seconds"] = info.retry_after_seconds
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=json.dumps(body))],
        structured_content=body,
        is_error=True,
    )


def _effective_profile(
    requested: Any,
    *,
    pinned_name: str | None,
    multi: bool,
    names: set[str],
    profiles_tool: str = _PROFILES_LIST_TOOL,
) -> str | None:
    """Resolve the account for one call. Raises :class:`ValueError` (-> usage_error)
    when the client must choose and did not, or sent one to a pinned server."""
    if pinned_name is not None:
        if requested is not None:
            raise ValueError(
                f"this server is pinned to profile {pinned_name!r}; remove the `profile` argument"
            )
        return pinned_name
    if requested is not None:
        if not isinstance(requested, str) or not requested.strip():
            raise ValueError("`profile` must be a non-empty string")
        return requested.strip()
    if multi:
        raise ValueError(
            "this blumkin server serves multiple accounts - pass `profile` (one of: "
            f"{', '.join(sorted(names))}); call `{profiles_tool}` for provider and email"
        )
    return None


def _without_profile(schema: dict[str, Any]) -> dict[str, Any]:
    """``schema`` minus the account choice: in indexed mode `profile` rides on `skills.call`."""
    out = json.loads(json.dumps(schema))
    out["properties"].pop("profile", None)
    if "profile" in out.get("required", ()):
        out["required"] = [key for key in out["required"] if key != "profile"]
        if not out["required"]:
            del out["required"]
    return out


def _describe_result(
    args: dict[str, Any],
    skills_by_id: dict[str, dict[str, Any]],
    schemas: dict[str, Any],
    rewrite: Callable[[str], str] = lambda text: text,
) -> types.CallToolResult:
    skill_id = args.get("skill")
    skill = skills_by_id.get(skill_id) if isinstance(skill_id, str) else None
    if skill is None:
        return _error_result(
            LookupError(rewrite(f"unknown skill: {skill_id} (find ids with {_SKILLS_SEARCH_TOOL})"))
        )
    body: dict[str, Any] = {
        "ok": True,
        "domain": skill["domain"],
        "id": skill["id"],
        "input_schema": _without_profile(schemas[skill["id"]]),
        "mutates": skill["mutates"],
        "notifies_others": skill["notifies_others"],
        "scopes": skill["scopes"],
        "summary": skill["summary"],
    }
    return _json_result(body)


def _index_tools(
    *, multi: bool, profiles: list[dict[str, Any]], skills: list[dict[str, Any]]
) -> list[types.Tool]:
    profile_prop: dict[str, Any] = {}
    if multi and profiles:
        profile_prop["profile"] = {
            "type": "string",
            "enum": [item["name"] for item in profiles],
            "description": _profile_arg_description(profiles),
        }
    read = types.ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=True)
    call_required = ["skill", *(["profile"] if profile_prop else [])]
    # Conservative while any callable skill writes or notifies; honest when none does
    # (`--read-only`, or an `--only` of reads).
    writes = any(s["mutates"] for s in skills)
    notifies = any(_needs_confirm(s) or s["notifies_others"] for s in skills)
    return [
        types.Tool(
            name=_SKILLS_SEARCH_TOOL,
            description=(
                "Find blumkin skills. With no arguments, lists the domains (mail, calendar, "
                "chat, ...) and how many skills each holds; with `domain` lists that domain; "
                "with `query` matches ids and summaries. Read-only."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "domain": {"type": "string", "description": "Only skills in this domain."},
                    "query": {"type": "string", "description": "Text in a skill id or summary."},
                },
            },
            annotations=read,
            _meta=None,
        ),
        types.Tool(
            name=_SKILLS_DESCRIBE_TOOL,
            description=(
                "Describe one skill: its summary, whether it mutates or notifies others, its "
                "scopes and the input schema its `arguments` must follow. Read-only."
            ),
            input_schema={
                "type": "object",
                "properties": {"skill": {"type": "string", "description": "A skill id."}},
                "required": ["skill"],
            },
            annotations=read,
            _meta=None,
        ),
        types.Tool(
            name=_SKILLS_CALL_TOOL,
            description=(
                "Run one skill by id with `arguments` shaped as `skills.describe` shows. A skill "
                "that notifies people or changes a shared setting needs `confirm: true` inside "
                "`arguments`. May change data or notify others, depending on the skill."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "arguments": {"type": "object", "description": "The skill's arguments."},
                    "skill": {"type": "string", "description": "A skill id."},
                    **profile_prop,
                },
                "required": call_required,
            },
            annotations=types.ToolAnnotations(
                read_only_hint=not writes, destructive_hint=notifies, open_world_hint=True
            ),
            # It can run a skill that notifies people, so it asks for user interaction as the
            # confirming flat tools do.
            _meta={"anthropic/requiresUserInteraction": True} if notifies else None,
        ),
    ]


def _input_schema(
    skill: dict[str, Any],
    *,
    profiles: list[dict[str, Any]] | None = None,
    multi: bool = False,
) -> dict[str, Any]:
    props: dict[str, Any] = {}
    required: list[str] = []
    for arg in skill["args"]:
        key = _tool_arg_key(arg["name"])
        if key == "yes":
            continue  # replaced by the synthetic `confirm`
        if arg["name"] in ("--on", "--off"):
            key = "on"  # collapse the tri-state to one boolean
        base: dict[str, Any] = {"type": _JSON_TYPE[arg["type"]]}
        if arg["type"] == "enum":
            base["enum"] = list(arg["values"])
        if arg["type"] == "date":
            base["format"] = "date"
        if arg.get("note"):
            base["description"] = arg["note"]
        if arg.get("multiple"):
            base = {"type": "array", "items": base}
        props.setdefault(key, base)
        if arg.get("required"):
            required.append(key)
    if _needs_confirm(skill):
        # tasks.delete: confirm is optional so --dry-run works without it; the
        # consent gate still demands a real true for a non-dry-run delete.
        optional_confirm = skill["id"] == "tasks.delete"
        props["confirm"] = {
            "type": "boolean",
            "description": (
                "True to delete; omit with dry_run. Must be a JSON boolean."
                if optional_confirm
                else "Must be true - this notifies people or changes a shared setting."
            ),
        }
        if not optional_confirm:
            required.append("confirm")
    if multi and profiles:
        props["profile"] = {
            "type": "string",
            "enum": [item["name"] for item in profiles],
            "description": _profile_arg_description(profiles),
        }
        required.append("profile")
    schema: dict[str, Any] = {"type": "object", "properties": props}
    if required:
        schema["required"] = sorted(set(required))
    return schema


def _json_result(body: dict[str, Any]) -> types.CallToolResult:
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=json.dumps(body))],
        structured_content=body,
    )


def _needs_confirm(skill: dict[str, Any]) -> bool:
    """Does ``run_skill``'s consent gate demand ``--yes`` / ``confirm`` for this skill?

    Mirrors ``dispatch._consent_mode``: notifying skills and the two setting-change
    skills always, plus anything the catalog marks ``--yes`` required (``mail
    delete`` / ``mark`` / ``move``).
    """
    if skill["id"] in _CONFIRM_SKILLS:
        return True
    return any(arg["name"] == "--yes" and arg.get("required") for arg in skill["args"])


def _profile_arg_description(profiles: list[dict[str, Any]]) -> str:
    listed = "; ".join(_profile_one_line(item) for item in profiles)
    return (
        f"Which configured account to act as - one of: {listed}. Required. If the "
        "user's request does not make the account obvious, ask them; do not assume "
        "the default."
    )


def _profile_one_line(profile: dict[str, Any]) -> str:
    bits = [f"{profile['name']} ({profile['provider']}, {profile['email'] or 'no email recorded'})"]
    if profile.get("tags"):
        bits.append(f"tags: {', '.join(profile['tags'])}")
    if profile.get("is_default"):
        bits.append("default")
    return " - ".join(bits)


def _profiles_list_result(
    profiles: list[dict[str, Any]], *, pinned_name: str | None
) -> types.CallToolResult:
    body: dict[str, Any] = {
        "ok": True,
        "pinned_profile": pinned_name,
        "profiles": [
            {
                "name": item["name"],
                "provider": item["provider"],
                "email": item["email"],
                "tags": item["tags"],
                "is_default": item["is_default"],
            }
            for item in profiles
        ],
    }
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=json.dumps(body))],
        structured_content=body,
    )


def _profiles_list_tool() -> types.Tool:
    return types.Tool(
        name=_PROFILES_LIST_TOOL,
        description=(
            "List the blumkin accounts this server can act as (name, provider, email, "
            "tags, default). Read-only; touches no account."
        ),
        input_schema={"type": "object", "properties": {}},
        annotations=types.ToolAnnotations(
            read_only_hint=True, destructive_hint=False, open_world_hint=True
        ),
        _meta=None,
    )


def _search_result(
    args: dict[str, Any], skills_by_id: dict[str, dict[str, Any]]
) -> types.CallToolResult:
    unknown = sorted(set(args) - {"domain", "profile", "query"})
    if unknown:
        return _error_result(
            _unknown_argument_error(_SKILLS_SEARCH_TOOL, unknown, {"domain", "profile", "query"})
        )
    query, domain = args.get("query"), args.get("domain")
    if not all(v is None or isinstance(v, str) for v in (query, domain)):
        return _error_result(ValueError("`query` and `domain` must be strings"))
    callable_skills = list(skills_by_id.values())
    counts: dict[str, int] = {}
    for skill in callable_skills:
        counts[skill["domain"]] = counts.get(skill["domain"], 0) + 1
    needle = (query or "").strip().lower()
    matched = (
        [
            skill
            for skill in callable_skills
            if (domain is None or skill["domain"] == domain)
            and (needle in skill["id"].lower() or needle in skill["summary"].lower())
        ]
        if (needle or domain)
        else []
    )
    body: dict[str, Any] = {
        "ok": True,
        "domains": [{"count": n, "domain": d} for d, n in sorted(counts.items())],
        "skills": [
            {
                "domain": s["domain"],
                "id": s["id"],
                "mutates": s["mutates"],
                "notifies_others": s["notifies_others"],
                "summary": s["summary"],
            }
            for s in matched
        ],
    }
    return _json_result(body)


def _with_index(
    base: str | None, skills: list[dict[str, Any]] | None, rewrite: Callable[[str], str]
) -> str | None:
    """``base`` plus, in indexed mode, the searchable domains (``skills`` is None when flat)."""
    if skills is None:
        return base
    counts: dict[str, int] = {}
    for skill in skills:
        counts[skill_domain(skill["id"])] = counts.get(skill_domain(skill["id"]), 0) + 1
    listed = ", ".join(f"{d} ({n})" for d, n in sorted(counts.items()))
    text = rewrite(
        f"Skills are indexed, not listed one by one. Find one with {_SKILLS_SEARCH_TOOL} "
        f"(domains: {listed}), read its arguments with {_SKILLS_DESCRIBE_TOOL}, then run it "
        f"with {_SKILLS_CALL_TOOL}. {_SKILLS_SEARCH_TOOL} and {_SKILLS_DESCRIBE_TOOL} touch no "
        "account, so they need no `profile`; the account rules above apply to "
        f"{_SKILLS_CALL_TOOL}, which takes `profile` next to `skill`."
    )
    return f"{base}\n\n{text}" if base else text


def _rename_ids(text: str, ids: list[str], style: str) -> str:
    """``text`` with each tool id in it written the way a client of this ``style`` calls it."""
    if style == "dotted" or not text:
        return text
    pattern = "|".join(re.escape(i) for i in sorted(ids, key=len, reverse=True))
    return re.sub(
        rf"(?<![\w.@-])(?:{pattern})(?![\w@-]|\.[\w-])",
        lambda m: tool_wire_name(m.group(), style),
        text,
    )


def _safe_list_profiles() -> list[dict[str, Any]]:
    """Configured profiles for schema generation, or ``[]`` if the config cannot be
    read. A malformed / unreadable ``config.toml`` must not stop the server from
    starting - the per-call ``load_config`` still surfaces the error in-band."""
    try:
        return list_profiles()
    except OSError, ProviderConfigError, tomllib.TOMLDecodeError:
        return []


def _selected(tool_id: str, only: tuple[str, ...]) -> bool:
    return not only or any(tool_id == p or tool_id.startswith(f"{p}.") for p in only)


async def _serve_async(
    *,
    profile: str | None,
    read_only: bool,
    only: tuple[str, ...],
    tool_names: str = "dotted",
    tool_mode: str = "flat",
) -> None:
    running_build = build_version()
    stale_check = _stale_server_checker(running_build)
    server = build_server(
        profile=profile,
        read_only=read_only,
        only=only,
        stale_check=stale_check,
        tool_names=tool_names,
        tool_mode=tool_mode,
    )
    async with stdio_server() as (read_stream, write_stream):
        await serve_streams(server, read_stream, write_stream)


def _server_instructions(
    profiles: list[dict[str, Any]],
    *,
    pinned_name: str | None,
    profiles_tool: str = _PROFILES_LIST_TOOL,
) -> str | None:
    if pinned_name is not None:
        match = next((item for item in profiles if item["name"] == pinned_name), None)
        who = f" ({_profile_one_line(match)})" if match else ""
        return (
            f"This blumkin server is pinned to profile {pinned_name!r}{who}. Every tool "
            "acts as that account; the `profile` argument is not accepted."
        )
    if not profiles:
        return None
    listed = "\n".join(f"  - {_profile_one_line(item)}" for item in profiles)
    if len(profiles) == 1:
        return (
            f"This blumkin server acts as a single account:\n{listed}\n"
            "The `profile` argument is optional."
        )
    return (
        "blumkin serves more than one Microsoft 365 / Google account. Every tool call "
        f"must set `profile` to one of:\n{listed}\n"
        "If the user's request does not clearly indicate which account (e.g. \"email my "
        'sister" with both a work and a personal profile), ask them which account to use '
        f"- do not guess or fall back to the default. Call `{profiles_tool}` to re-read this set."
    )


def _stale_server_check(running_build: str) -> ServerOutdatedError | None:
    """Compare this process's own frozen build against a fresh on-disk read.

    `build_version()` is cached (`@lru_cache`) once per process, so its
    value here is exactly what this long-running server started with -
    even if `blumkin upgrade` has since swapped the package out from under
    it. A fresh subprocess spawn (mirroring `blumkin upgrade`'s own
    before/after check) is the only way to see what is *actually* installed
    now (issue #408). Uses `running_command()`, not `running_command_path()`
    directly, so a `python -m blumkin mcp serve` launch (whose `sys.argv[0]`
    resolves to the non-executable `__main__.py`) re-invokes itself as
    `<python> -m blumkin` instead of trying to run that file (PR #409 review).
    """
    installed = read_installed_version(running_command())
    if installed is None or installed == running_build:
        return None
    return ServerOutdatedError(
        f"this MCP server is running blumkin {running_build}, but {installed} is now installed"
    )


def _stale_server_checker(
    running_build: str, *, min_interval_s: float = 30.0
) -> Callable[[], ServerOutdatedError | None]:
    """Return a callable that re-runs `_stale_server_check` at most once per
    `min_interval_s`, caching the last verdict in between.

    `on_call_tool` calls this on every tool call (issue #408 review: a
    one-time check computed at server startup can never notice an upgrade
    that lands after the server is already serving), but spawning a real
    `--version` subprocess on every single call would be wasteful - this
    bounds that cost to roughly once per interval regardless of call volume.

    Each call now runs off the event-loop thread via `asyncio.to_thread`
    (PR #409 review), so overlapping calls after the interval expires can
    race the cache-check/probe/update sequence below from separate OS
    threads - a lock serializes it, so at most one `--version` subprocess is
    ever in flight at a time (PR #409 review, second pass).
    """
    state: dict[str, Any] = {"checked_at": None, "error": None}
    lock = threading.Lock()

    def _check() -> ServerOutdatedError | None:
        with lock:
            now = time.monotonic()
            checked_at = state["checked_at"]
            # `checked_at is None` (never probed) always re-checks regardless
            # of `min_interval_s` - a host whose monotonic clock starts near 0
            # (low uptime) would otherwise let `now - 0.0 >= min_interval_s`
            # stay false forever on the very first call, dispatching a stale
            # server's first tool call unchecked (PR #409 review).
            if checked_at is None or now - checked_at >= min_interval_s:
                state["error"] = _stale_server_check(running_build)
                # Stamped *after* the probe returns, not `now` from before it
                # started - `_stale_server_check` can itself take up to the
                # subprocess's 30s timeout, and starting the interval early
                # would let the very next waiting call immediately trigger
                # another full-length probe instead of actually waiting out
                # `min_interval_s` (PR #409 review, third pass).
                state["checked_at"] = time.monotonic()
            return state["error"]

    return _check


def _tool_arg_key(name: str) -> str:
    return name.lstrip("-").replace("-", "_")


def _show_name(name: str) -> str:
    """An argument name made safe to echo: printable, no backticks, at most 40 characters."""
    cleaned = "".join(ch if ch.isprintable() and ch != "`" else "?" for ch in name)
    return cleaned if len(cleaned) <= 40 else cleaned[:40] + "..."


def _unknown_argument_error(
    tool: str,
    unknown: list[str],
    known: set[str],
    *,
    tool_id: str | None = None,
    rewrite: Callable[[str], str] = lambda text: text,
) -> UnknownArgumentError:
    """The usage error for `unknown` argument names: specific hints, then near misses.

    ``tool`` is the name the client called; ``tool_id`` (default: the same) keys the known wrong
    guesses, and ``rewrite`` words the ids those fixed hints name the way this client calls them.
    """
    shown = ", ".join(f"`{_show_name(name)}`" for name in unknown[:5])
    if len(unknown) > 5:
        shown += f" and {len(unknown) - 5} more"
    hints: list[str] = []
    for name in unknown[:5]:
        specific = _ARGUMENT_HINTS.get((tool_id or tool, name))
        if specific is not None:
            hints.append(rewrite(specific))
            continue
        close = difflib.get_close_matches(name, sorted(known), n=1, cutoff=0.6)
        if close:
            hints.append(f"did you mean `{close[0]}` instead of `{_show_name(name)}`?")
    hints.append(f"valid arguments for {tool}: {', '.join(sorted(known)) or '(none)'}")
    return UnknownArgumentError(
        f"{tool} does not take the argument(s) {shown}; nothing was done", hint="; ".join(hints)
    )


def _unknown_arguments(args: dict[str, Any], known: set[str]) -> list[str]:
    """Argument names the call sent that the tool's schema does not advertise, sorted."""
    return sorted(name for name in args if name not in known)
