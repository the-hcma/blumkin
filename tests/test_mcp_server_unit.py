"""Unit coverage for the stdio MCP adapter (``blumkin.mcp_server``).

Hermetic: the ``mcp`` extra is optional, so skip cleanly when it is absent, and
drive the low-level server with the in-memory legacy client (no subprocess, no
network). The provider is always mocked - these tests never touch Graph.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import threading
import tomllib
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from docx import Document

from blumkin.exit_codes import EXIT_USAGE
from blumkin.providers.kind import ProviderKind

pytest.importorskip("mcp")

from mcp.client import Client  # noqa: E402  (after importorskip)

from blumkin.mcp_server import build_server, build_tools, serve_streams  # noqa: E402

_CFG = SimpleNamespace(
    account_type="organizational",
    compose_state_path=Path(tempfile.mkdtemp(prefix="blumkin-mcp-test-")) / "compose_state.json",
    default_tz="UTC",
    preferences=SimpleNamespace(confirm_cooldown_seconds=20),
    provider=ProviderKind.MICROSOFT,
    wo1162425_scopes=True,
)


def _drive(coro_factory: Any) -> Any:
    async def _run() -> Any:
        async with Client(build_server(), mode="legacy") as client:
            return await coro_factory(client)

    return asyncio.run(_run())


def _drive_server(server: Any, coro_factory: Any) -> Any:
    async def _run() -> Any:
        async with Client(server, mode="legacy") as client:
            return await coro_factory(client)

    return asyncio.run(_run())


def _list_tools() -> dict[str, Any]:
    result = _drive(lambda c: c.list_tools())
    return {tool.name: tool for tool in result.tools}


def test_catalog_maps_to_tools_one_to_one() -> None:
    tools = _list_tools()
    # Bespoke (provider-less) skills must never be advertised - a call would only
    # ever return an error.
    for absent in (
        "auth.login",
        "auth.logout",
        "auth.refresh",
        "auth.status",
        "capabilities",
        "doctor",
        "mail.signature",
        "mcp.serve",
        "skills.describe",
        "skills.list",
    ):
        assert absent not in tools, absent
    # Tool name is the skill id verbatim, and every schema is a JSON object.
    for name, tool in tools.items():
        assert tool.input_schema["type"] == "object"
        assert tool.annotations.open_world_hint is True
        assert "." in name


def test_read_skill_annotations_and_schema() -> None:
    today = _list_tools()["calendar.today"]
    assert today.annotations.read_only_hint is True
    assert today.annotations.destructive_hint is False
    assert today.meta is None
    assert "confirm" not in today.input_schema["properties"]


def test_notifying_skill_carries_confirm_and_interaction_meta() -> None:
    update = _list_tools()["calendar.update"]
    assert update.annotations.read_only_hint is False
    assert update.annotations.destructive_hint is True
    assert update.meta == {"anthropic/requiresUserInteraction": True}
    props = update.input_schema["properties"]
    assert "confirm" in props and "yes" not in props
    assert "confirm" in update.input_schema["required"]


def test_read_round_trip_returns_structured_and_text() -> None:
    prov = SimpleNamespace(calendar_today=AsyncMock(return_value={"events": [{"id": "e1"}]}))
    with (
        patch("blumkin.mcp_server.load_config", return_value=_CFG),
        patch("blumkin.skills.dispatch.get_provider", return_value=prov),
    ):
        result = _drive(lambda c: c.call_tool("calendar.today", {}))
    assert result.is_error is False
    assert result.structured_content == {"events": [{"id": "e1"}]}
    assert result.content[0].text == '{"events": [{"id": "e1"}]}'
    assert prov.calendar_today.await_count == 1


def test_confirm_only_skills_require_confirm_in_schema() -> None:
    """The `_CONFIRM_SKILLS` branch of `_needs_confirm`: mutating-but-not-notifying
    tools whose consent is only satisfiable via the synthetic `confirm`."""
    tools = _list_tools()
    for sid in ("mail.auto-reply", "meeting.transcription"):
        tool = tools[sid]
        assert "confirm" in tool.input_schema["required"], sid
        assert tool.meta == {"anthropic/requiresUserInteraction": True}, sid


def test_required_yes_skills_expose_confirm_not_a_deadlock() -> None:
    """mail delete/mark/move are mutates:true, notifies_others:false, `--yes` required.
    Without a synthetic `confirm` a schema-following client could never call them."""
    tools = _list_tools()
    for sid in ("mail.delete", "mail.mark", "mail.move"):
        schema = tools[sid].input_schema
        assert "confirm" in schema["required"], sid
        assert "yes" not in schema["properties"], sid


def test_notifying_tool_without_confirm_is_a_domain_error() -> None:
    with patch("blumkin.mcp_server.load_config", return_value=_CFG):
        result = _drive(lambda c: c.call_tool("chat.send", {"draft_id": "d1"}))
    assert result.is_error is True
    assert result.structured_content["ok"] is False
    assert result.structured_content["error"] == "usage_error"
    assert "--yes is required" in result.structured_content["message"]


def test_confirm_true_passes_the_gate_and_is_not_forwarded() -> None:
    prov = SimpleNamespace(chat_send=AsyncMock(return_value={"sent": True}))
    with (
        patch("blumkin.mcp_server.load_config", return_value=_CFG),
        patch("blumkin.skills.dispatch.get_provider", return_value=prov),
    ):
        result = _drive(lambda c: c.call_tool("chat.send", {"draft_id": "d1", "confirm": True}))
    assert result.is_error is False
    assert result.structured_content == {"sent": True}
    prov.chat_send.assert_awaited_once()
    assert "confirm" not in prov.chat_send.await_args.kwargs
    assert "yes" not in prov.chat_send.await_args.kwargs


def test_non_boolean_bool_args_are_rejected_never_a_silent_flip() -> None:
    """Every schema-advertised boolean must arrive as a real JSON bool - `bool("false")`
    must never become a silent yes (`confirm`) or a flipped flag (`enable`)."""
    prov = SimpleNamespace(
        chat_send=AsyncMock(return_value={}),
        meeting_transcription=AsyncMock(return_value={}),
    )
    with (
        patch("blumkin.mcp_server.load_config", return_value=_CFG),
        patch("blumkin.skills.dispatch.get_provider", return_value=prov),
    ):
        bad_confirm = _drive(
            lambda c: c.call_tool("chat.send", {"draft_id": "d1", "confirm": "false"})
        )
        bad_flag = _drive(
            lambda c: c.call_tool(
                "meeting.transcription",
                {"event_id": "e1", "enable": "false", "confirm": True},
            )
        )
        smuggled_yes = _drive(
            lambda c: c.call_tool("chat.send", {"chat_id": "c1", "text": "hi", "yes": "false"})
        )
    for result in (bad_confirm, bad_flag, smuggled_yes):
        assert result.is_error is True
        assert result.structured_content["error"] == "usage_error"
    prov.chat_send.assert_not_awaited()
    prov.meeting_transcription.assert_not_awaited()


def test_auto_reply_on_off_collapse_round_trips_to_enable() -> None:
    prov = SimpleNamespace(mail_auto_reply=AsyncMock(return_value={"auto_reply": {}}))
    with (
        patch("blumkin.mcp_server.load_config", return_value=_CFG),
        patch("blumkin.skills.dispatch.get_provider", return_value=prov),
    ):
        _drive(
            lambda c: c.call_tool(
                "mail.auto-reply", {"on": True, "message": "brb", "confirm": True}
            )
        )
        assert prov.mail_auto_reply.await_args.kwargs["enable"] is True
        _drive(lambda c: c.call_tool("mail.auto-reply", {"on": False, "confirm": True}))
        assert prov.mail_auto_reply.await_args.kwargs["enable"] is False


def test_provider_exception_is_classified_into_structured_content() -> None:
    from blumkin.auth import MissingScopeError

    prov = SimpleNamespace(
        calendar_today=AsyncMock(
            side_effect=MissingScopeError(
                "missing Calendars.Read",
                current=frozenset(),
                missing=frozenset({"Calendars.Read"}),
            )
        )
    )
    with (
        patch("blumkin.mcp_server.load_config", return_value=_CFG),
        patch("blumkin.skills.dispatch.get_provider", return_value=prov),
    ):
        result = _drive(lambda c: c.call_tool("calendar.today", {}))
    assert result.is_error is True
    assert result.structured_content["error"] == "missing_scope"
    assert result.structured_content["hint"]


def test_emit_cooldown_surfaces_too_soon_with_agent_instructions(tmp_path) -> None:
    """A too-soon `mail.send-draft` (issue #365) must carry the directive fields,
    not just a slug - an agent must be told to confirm with the user, not retry."""
    from blumkin.config import load_config

    (tmp_path / "config.toml").write_text(
        '[profiles.default]\nclient_id = "abc"\n'
        "[profiles.default.preferences]\nconfirm_cooldown_seconds = 60\n"
    )
    with patch.dict("os.environ", {"BLUMKIN_CONFIG_DIR": str(tmp_path)}):
        cfg = load_config()
    cfg.compose_state_path.parent.mkdir(parents=True, exist_ok=True)
    now = datetime.now(UTC).isoformat()
    cfg.compose_state_path.write_text('{"d1": "' + now + '"}')
    prov = SimpleNamespace(mail_send_draft=AsyncMock(return_value={"ok": True}))
    with (
        patch("blumkin.mcp_server.load_config", return_value=cfg),
        patch("blumkin.skills.dispatch.get_provider", return_value=prov),
    ):
        result = _drive(lambda c: c.call_tool("mail.send-draft", {"id": "d1", "confirm": True}))
    assert result.is_error is True
    assert result.structured_content["error"] == "too_soon"
    assert result.structured_content["retry_after_seconds"] > 0
    assert "confirm" in result.structured_content["agent_instructions"].lower()
    prov.mail_send_draft.assert_not_awaited()


def test_cli_mcp_serve_passes_tool_names() -> None:
    from click.testing import CliRunner

    captured: dict[str, Any] = {}
    with patch("blumkin.mcp_server.serve", lambda **kw: captured.update(kw)):
        from blumkin.cli import main

        r = CliRunner().invoke(main, ["mcp", "serve", "--tool-names", "underscore"])
        assert r.exit_code == 0, r.output
        assert captured["tool_names"] == "underscore"
        default = CliRunner().invoke(main, ["mcp", "serve"])
        assert default.exit_code == 0, default.output
        assert captured["tool_names"] == "dotted"


def test_read_only_underscore_server_leaves_no_dotted_id_in_a_description() -> None:
    all_ids = {t.name for t in _list_tools().values()}
    server = build_server(read_only=True, tool_names="underscore")
    tools = _drive_server(server, lambda c: c.list_tools()).tools
    assert tools
    for tool in tools:
        text = tool.description or ""
        for tool_id in all_ids:
            if "." in tool_id:
                assert tool_id not in text, (tool.name, tool_id)


def test_rename_ids_leaves_an_email_that_starts_with_a_tool_id_alone() -> None:
    from blumkin.mcp_server import _rename_ids

    ids = ["mail.inbox"]
    assert _rename_ids("a mail.inbox@example.com and mail.inbox", ids, "underscore") == (
        "a mail.inbox@example.com and mail_inbox"
    )
    assert _rename_ids("x@mail.inbox", ids, "underscore") == "x@mail.inbox"


def test_rename_ids_never_half_renames_a_longer_id() -> None:
    from blumkin.mcp_server import _rename_ids

    ids = ["mail.attachments", "mail.inbox"]
    assert _rename_ids("see mail.attachments.download then mail.inbox.", ids, "underscore") == (
        "see mail.attachments.download then mail_inbox."
    )
    assert _rename_ids("x mail.attachments, y", ids, "underscore") == "x mail_attachments, y"


def test_the_default_names_stay_dotted() -> None:
    assert "mail.inbox" in _list_tools()
    assert "channel.attachments.download" in _list_tools()


def test_underscore_names_also_rewrite_ids_inside_array_item_notes() -> None:
    tools = _drive_server(build_server(tool_names="underscore"), lambda c: c.list_tools()).tools
    draft = next(t for t in tools if t.name == "chat_draft")
    attach = draft.input_schema["properties"]["attach"]
    assert "chat.send" not in str(attach)
    assert "chat_send" in attach["items"]["description"]


def test_underscore_names_also_rewrite_the_ids_inside_tool_descriptions() -> None:
    dotted = {t.name: t for t in _drive_server(build_server(), lambda c: c.list_tools()).tools}
    renamed = _drive_server(build_server(tool_names="underscore"), lambda c: c.list_tools()).tools
    assert any("calendar.get" in (t.description or "") for t in dotted.values())  # premise
    for tool in renamed:
        text = tool.description or ""
        for other in dotted:
            assert other not in text or other.replace(".", "_") == other, (tool.name, other)
    cancel = next(t for t in renamed if t.name == "calendar_cancel")
    assert "calendar_get" in (cancel.description or "")


def test_underscore_names_dispatch_to_the_same_skill() -> None:
    server = build_server(tool_names="underscore")
    with (
        patch("blumkin.mcp_server.load_config", return_value=_CFG),
        patch("blumkin.mcp_server.run_skill", new=AsyncMock(return_value={"ok": True})) as run,
    ):
        ok = _drive_server(server, lambda c: c.call_tool("mail_inbox", {}))
        dotted = _drive_server(server, lambda c: c.call_tool("mail.inbox", {}))
    assert ok.is_error is not True
    assert run.await_args is not None
    assert run.await_args.args[0] == "mail.inbox"  # the skill id, not the renamed tool
    assert dotted.is_error is True  # this server only lists the underscore names
    assert dotted.structured_content["error"] == "not_found"
    assert "mail.inbox" in dotted.structured_content["message"]  # the name it sent, unchanged


def test_underscore_names_list_every_tool_with_a_name_grok_admits() -> None:
    import re

    server = build_server(tool_names="underscore")
    listed = {t.name for t in _drive_server(server, lambda c: c.list_tools()).tools}
    dotted = {t.name for t in _list_tools().values()}
    assert len(listed) == len(dotted)  # no two tools collapse into one name
    assert all(re.fullmatch(r"[A-Za-z0-9_-]+", name) for name in listed)
    assert "mail_inbox" in listed
    assert "mail.inbox" not in listed
    assert {name.replace(".", "_") for name in dotted} == listed


def test_underscore_names_never_rewrite_profile_names() -> None:
    profiles = [
        {"name": "mail.inbox", "provider": "google", "email": "m@x.y", "tags": [], "is_default": 0},
        {"name": "work", "provider": "microsoft", "email": "w@x.y", "tags": [], "is_default": 1},
    ]
    with (
        patch("blumkin.mcp_server._safe_list_profiles", return_value=profiles),
        patch("blumkin.mcp_server.load_config", return_value=_CFG),
    ):
        server = build_server(tool_names="underscore")
        tools = _drive_server(server, lambda c: c.list_tools()).tools
        missing = _drive_server(server, lambda c: c.call_tool("mail_inbox", {}))
    assert "mail.inbox (google" in (server.instructions or "")
    assert "`profiles_list`" in (server.instructions or "")
    inbox = next(t for t in tools if t.name == "mail_inbox")
    assert "mail.inbox (google" in inbox.input_schema["properties"]["profile"]["description"]
    assert "mail.inbox" in missing.structured_content["message"]  # the profile, listed as given
    assert "profiles_list" in missing.structured_content["message"]


def test_underscore_names_word_instructions_and_errors_with_the_names_the_client_calls() -> None:
    profiles = [
        {"name": "a", "provider": "google", "email": "a@x.y", "tags": [], "is_default": False},
        {"name": "b", "provider": "microsoft", "email": "b@x.y", "tags": [], "is_default": True},
    ]
    with patch("blumkin.mcp_server._safe_list_profiles", return_value=profiles):
        server = build_server(tool_names="underscore")
        dotted = build_server()
    assert "`profiles.list`" in (dotted.instructions or "")
    text = server.instructions or ""
    assert "`profiles_list`" in text
    assert "profiles.list" not in text

    with (
        patch("blumkin.mcp_server._safe_list_profiles", return_value=profiles),
        patch("blumkin.mcp_server.load_config", return_value=_CFG),
    ):
        missing = _drive_server(server, lambda c: c.call_tool("mail_inbox", {}))
        wrong = _drive_server(
            server, lambda c: c.call_tool("calendar_create", {"profile": "a", "attendees": ["x"]})
        )
    assert "profiles_list" in missing.structured_content["message"]
    assert "profiles.list" not in missing.structured_content["message"]
    assert "calendar_update" in wrong.structured_content["hint"]
    assert "calendar.update" not in wrong.structured_content["hint"]
    assert wrong.structured_content["message"].startswith("calendar_create ")


def test_unknown_tool_is_a_domain_error() -> None:
    with patch("blumkin.mcp_server.load_config", return_value=_CFG):
        result = _drive(lambda c: c.call_tool("calendar.telepathy", {}))
    assert result.is_error is True
    assert result.structured_content["error"] == "not_found"


def test_read_only_filter_drops_mutating_tools() -> None:
    server = build_server(read_only=True)
    tools = _drive_server(server, lambda c: c.list_tools())
    names = {tool.name for tool in tools.tools}
    assert "calendar.today" in names
    assert "calendar.create" not in names
    assert "chat.send" not in names


def test_only_prefix_filter_keeps_one_family() -> None:
    server = build_server(only=("mail",))
    tools = _drive_server(server, lambda c: c.list_tools())
    names = {tool.name for tool in tools.tools}
    assert names
    assert all(name == "mail" or name.startswith("mail.") for name in names)


def test_every_exposed_schema_is_a_valid_object_schema() -> None:
    for tool in build_tools():
        schema = tool.input_schema
        assert schema["type"] == "object"
        assert isinstance(schema["properties"], dict)
        for prop in schema["properties"].values():
            assert prop["type"] in {"string", "integer", "boolean", "array"}
            if prop["type"] == "array":
                assert prop["items"]["type"] in {"string", "integer", "boolean"}
        assert set(schema.get("required", [])) <= set(schema["properties"])


@contextmanager
def _reimport_mcp_server_with(sys_module_overrides: dict[str, Any | None]) -> Any:
    """Drop the cached ``blumkin.mcp_server`` so the lazy import re-runs its body
    under the given ``sys.modules`` overrides, then restore everything."""
    import blumkin

    saved_attr = getattr(blumkin, "mcp_server", None)
    saved_mod = sys.modules.pop("blumkin.mcp_server", None)
    if hasattr(blumkin, "mcp_server"):
        delattr(blumkin, "mcp_server")
    try:
        with patch.dict(sys.modules, sys_module_overrides):
            yield
    finally:
        if saved_mod is not None:
            sys.modules["blumkin.mcp_server"] = saved_mod
        if saved_attr is not None:
            setattr(blumkin, "mcp_server", saved_attr)  # noqa: B010


def test_cli_guard_when_the_mcp_extra_is_absent() -> None:
    from click.testing import CliRunner

    from blumkin.cli import main

    # `mcp` and every submodule mcp_server.py imports must be unavailable, so its
    # module body raises and is re-wrapped as a name=None ModuleNotFoundError.
    missing: dict[str, Any | None] = dict.fromkeys(
        ["mcp", "mcp.types", "mcp.server", "mcp.server.lowlevel", "mcp.server.stdio"], None
    )
    with _reimport_mcp_server_with(missing):
        result = CliRunner().invoke(main, ["mcp", "serve"])
    assert result.exit_code == EXIT_USAGE
    assert "pipx install --force blumkin" in result.output


def test_cli_guard_does_not_swallow_an_unrelated_import_error() -> None:
    from click.testing import CliRunner

    from blumkin.cli import main

    # A genuinely missing non-`mcp` module (name set, not "mcp"/"mcp.*") is a real
    # bug - it must propagate, not be reported as a missing optional extra.
    with _reimport_mcp_server_with({"blumkin.mcp_server": None}):
        result = CliRunner().invoke(main, ["mcp", "serve"], catch_exceptions=True)
    assert isinstance(result.exception, ModuleNotFoundError)
    assert result.exception.name == "blumkin.mcp_server"


def test_cli_mcp_serve_honours_the_global_profile() -> None:
    from click.testing import CliRunner

    captured: dict[str, Any] = {}

    def _fake_serve(**kwargs: Any) -> None:
        captured.update(kwargs)

    with patch("blumkin.mcp_server.serve", _fake_serve):
        from blumkin.cli import main

        r1 = CliRunner().invoke(main, ["--profile", "work", "mcp", "serve"])
        assert r1.exit_code == 0, r1.output
        assert captured["profile"] == "work"
        CliRunner().invoke(main, ["--profile", "work", "mcp", "serve", "--profile", "home"])
        assert captured["profile"] == "home"  # command-level wins


# ------------------------------------------------------------------ per-call profile (#227)

_TWO_PROFILES = [
    {
        "name": "personal",
        "provider": "google",
        "email": "me@gmail.com",
        "tags": [],
        "is_default": False,
    },
    {
        "name": "work",
        "provider": "microsoft",
        "email": "me@corp.com",
        "tags": ["corp"],
        "is_default": True,
    },
]


@contextmanager
def _profiles(items: list[dict[str, Any]]) -> Any:
    with patch("blumkin.mcp_server.list_profiles", return_value=items):
        yield


def test_multi_account_schema_requires_profile_and_exposes_profiles_list() -> None:
    tools = {tool.name: tool for tool in build_tools(profiles=_TWO_PROFILES)}
    schema = tools["calendar.today"].input_schema
    assert schema["properties"]["profile"]["enum"] == ["personal", "work"]
    assert "profile" in schema["required"]
    assert "ask them" in schema["properties"]["profile"]["description"]
    profiles_list = tools["profiles.list"]
    assert profiles_list.input_schema["properties"] == {}
    assert profiles_list.annotations is not None
    assert profiles_list.annotations.read_only_hint is True


def test_single_account_and_pinned_servers_have_no_profile_arg() -> None:
    single = {tool.name: tool for tool in build_tools(profiles=_TWO_PROFILES[:1])}
    pinned = {tool.name: tool for tool in build_tools(profiles=_TWO_PROFILES, pinned=True)}
    assert "profile" not in single["calendar.today"].input_schema["properties"]
    assert "profile" not in pinned["calendar.today"].input_schema["properties"]


def test_multi_account_call_without_profile_is_a_usage_error_listing_names() -> None:
    with _profiles(_TWO_PROFILES):
        result = _drive(lambda c: c.call_tool("calendar.today", {}))
    assert result.is_error is True
    assert result.structured_content["error"] == "usage_error"
    assert "personal" in result.structured_content["message"]
    assert "work" in result.structured_content["message"]


def test_multi_account_call_with_profile_loads_that_config_and_strips_the_arg() -> None:
    prov = SimpleNamespace(calendar_today=AsyncMock(return_value={"events": []}))
    captured: dict[str, Any] = {}

    def _fake_load_config(*, profile: str | None = None) -> Any:
        captured["profile"] = profile
        return _CFG

    with (
        _profiles(_TWO_PROFILES),
        patch("blumkin.mcp_server.load_config", side_effect=_fake_load_config),
        patch("blumkin.skills.dispatch.get_provider", return_value=prov),
    ):
        result = _drive(lambda c: c.call_tool("calendar.today", {"profile": "work"}))
    assert result.is_error is False
    assert captured["profile"] == "work"
    assert "profile" not in prov.calendar_today.await_args.kwargs


def test_pinned_server_rejects_any_explicit_profile_argument() -> None:
    # Rejected whether it names a different account or the pin itself - the arg is
    # not in the pinned schema at all.
    for sent in ("personal", "work"):
        with _profiles(_TWO_PROFILES):
            server = build_server(profile="work")
            result = _drive_server(
                server, lambda c, s=sent: c.call_tool("calendar.today", {"profile": s})
            )
        assert result.is_error is True, sent
        assert result.structured_content["error"] == "usage_error"
        assert "pinned" in result.structured_content["message"]


def test_unreadable_config_does_not_stop_the_server_from_starting() -> None:
    """A malformed config.toml raises TOMLDecodeError from list_profiles; the
    server must still build (schema falls back to no `profile` arg)."""
    with patch(
        "blumkin.mcp_server.list_profiles",
        side_effect=tomllib.TOMLDecodeError("bad toml", "x", 0),
    ):
        server = build_server()
        tools = _drive_server(server, lambda c: c.list_tools())
    names = {tool.name for tool in tools.tools}
    assert "calendar.today" in names
    today = next(t for t in tools.tools if t.name == "calendar.today")
    assert "profile" not in today.input_schema["properties"]


def test_profiles_list_tool_returns_the_safe_summary() -> None:
    with _profiles(_TWO_PROFILES):
        result = _drive(lambda c: c.call_tool("profiles.list", {}))
    assert result.is_error is False
    body = result.structured_content
    assert [p["name"] for p in body["profiles"]] == ["personal", "work"]
    assert body["profiles"][1] == {
        "name": "work",
        "provider": "microsoft",
        "email": "me@corp.com",
        "tags": ["corp"],
        "is_default": True,
    }
    assert body["pinned_profile"] is None


def test_server_instructions_name_every_profile_and_say_to_ask() -> None:
    with _profiles(_TWO_PROFILES):
        instructions = build_server().instructions
    assert instructions is not None
    assert "personal" in instructions
    assert "work" in instructions
    assert "ask them which account" in instructions


def test_pinned_server_instructions_name_the_pin() -> None:
    with _profiles(_TWO_PROFILES):
        instructions = build_server(profile="work").instructions
    assert instructions is not None
    assert "pinned to profile 'work'" in instructions


def test_provider_capability_mismatch_surfaces_as_usage_error() -> None:
    """A verb with no backend for the selected provider must fail at call time with
    a usage_error, never a bare 500 (issue #227 point 4). The provider's own
    "not supported for provider=X" ValueError already classifies that way; this
    pins it for the per-call `profile` path."""
    prov = SimpleNamespace(
        drive_read=AsyncMock(
            side_effect=ValueError("drive read is not supported for provider=microsoft")
        )
    )
    cfg = SimpleNamespace(
        default_tz="UTC", provider=ProviderKind.MICROSOFT, wo1162425_scopes=True, docs_scopes=True
    )
    with (
        _profiles(_TWO_PROFILES),
        patch("blumkin.mcp_server.load_config", return_value=cfg),
        patch("blumkin.skills.dispatch.get_provider", return_value=prov),
    ):
        result = _drive(lambda c: c.call_tool("drive.read", {"id": "01ABC", "profile": "work"}))
    assert result.is_error is True
    assert result.structured_content["error"] == "usage_error"
    assert "not supported" in result.structured_content["message"]


def test_config_skill_people_context_is_a_tool_and_needs_no_provider(tmp_path) -> None:
    """`people.context` (CONFIG_SKILLS) is auto-exposed like a read skill, takes the
    `profile` arg under a multi-profile config, and dispatches with no provider."""
    (tmp_path / "email-context.md").write_text(
        "- Sam <sam@example.com> - colleague\n", encoding="utf-8"
    )
    cfg = SimpleNamespace(
        config_dir=tmp_path,
        profile_dir=tmp_path / "profiles" / "work",
        profile="work",
        default_tz="UTC",
        provider=ProviderKind.MICROSOFT,
        wo1162425_scopes=True,
    )
    with _profiles(_TWO_PROFILES):
        tools = {t.name: t for t in build_tools(profiles=_TWO_PROFILES)}
        assert "profile" in tools["people.context"].input_schema["required"]
        assert tools["people.context"].annotations is not None
        assert tools["people.context"].annotations.read_only_hint is True
        with patch("blumkin.mcp_server.load_config", return_value=cfg):
            result = _drive(lambda c: c.call_tool("people.context", {"profile": "work"}))
    assert result.is_error is False
    assert [x["name"] for x in result.structured_content["contacts"]] == ["Sam"]


def test_config_skill_docs_read_is_a_tool_and_dispatches_locally(tmp_path) -> None:
    path = tmp_path / "brief.docx"
    document = Document()
    document.add_paragraph("Quarterly agenda")
    document.save(str(path))
    cfg = SimpleNamespace(
        config_dir=tmp_path,
        profile_dir=tmp_path / "profiles" / "work",
        profile="work",
        default_tz="UTC",
        provider=ProviderKind.MICROSOFT,
        wo1162425_scopes=True,
    )
    with _profiles(_TWO_PROFILES):
        tools = {t.name: t for t in build_tools(profiles=_TWO_PROFILES)}
        assert "docs.read" in tools
        assert "profile" in tools["docs.read"].input_schema["required"]
        assert tools["docs.read"].annotations is not None
        assert tools["docs.read"].annotations.read_only_hint is True
        with patch("blumkin.mcp_server.load_config", return_value=cfg):
            result = _drive(
                lambda c: c.call_tool("docs.read", {"path": str(path), "profile": "work"})
            )
    assert result.is_error is False
    assert result.structured_content["kind"] == "docx"
    assert result.structured_content["pages"][0]["text"] == "Quarterly agenda"


def test_config_skill_tasks_are_tools_and_dispatch_locally(tmp_path) -> None:
    (tmp_path / "tasks").mkdir()
    (tmp_path / "tasks" / "weekly.md").write_text(
        "# Weekly\n**Trigger:** wk\n\n**Prompt:**\n\n> do it\n", encoding="utf-8"
    )
    cfg = SimpleNamespace(
        config_dir=tmp_path,
        profile_dir=tmp_path / "profiles" / "work",
        profile="work",
        default_tz="UTC",
        provider=ProviderKind.MICROSOFT,
        wo1162425_scopes=True,
    )
    with _profiles(_TWO_PROFILES):
        tools = {t.name: t for t in build_tools(profiles=_TWO_PROFILES)}
        assert {"tasks.list", "tasks.show"} <= set(tools)
        assert "profile" in tools["tasks.show"].input_schema["required"]
        with patch("blumkin.mcp_server.load_config", return_value=cfg):
            listed = _drive(lambda c: c.call_tool("tasks.list", {"profile": "work"}))
            shown = _drive(
                lambda c: c.call_tool("tasks.show", {"name": "weekly", "profile": "work"})
            )
    assert [t["name"] for t in listed.structured_content["tasks"]] == ["weekly"]
    assert shown.structured_content["task"]["prompt"] == "do it"


# ------------------------------------------------------------------ stale server (#408)


def test_stale_check_short_circuits_every_tool_call_before_dispatch() -> None:
    from blumkin.skills.errors import ServerOutdatedError

    stale = ServerOutdatedError("this MCP server is running blumkin 1.0.0, but 1.1.0 is installed")
    server = build_server(stale_check=lambda: stale)
    prov = SimpleNamespace(calendar_today=AsyncMock(return_value={"events": []}))
    with (
        patch("blumkin.mcp_server.load_config", return_value=_CFG),
        patch("blumkin.skills.dispatch.get_provider", return_value=prov),
    ):
        result = _drive_server(server, lambda c: c.call_tool("calendar.today", {}))
    assert result.is_error is True
    assert result.structured_content["error"] == "server_outdated"
    assert "1.1.0" in result.structured_content["message"]
    assert prov.calendar_today.await_count == 0


def test_stale_check_is_re_evaluated_on_every_tool_call() -> None:
    """A server that started fresh but goes stale mid-session (an upgrade
    landed while it kept serving) must notice on a later call, not just at
    construction time (PR #409 review)."""
    from blumkin.skills.errors import ServerOutdatedError

    verdicts = iter([None, ServerOutdatedError("now stale")])
    server = build_server(stale_check=lambda: next(verdicts))
    prov = SimpleNamespace(calendar_today=AsyncMock(return_value={"events": []}))
    with (
        patch("blumkin.mcp_server.load_config", return_value=_CFG),
        patch("blumkin.skills.dispatch.get_provider", return_value=prov),
    ):
        first = _drive_server(server, lambda c: c.call_tool("calendar.today", {}))
        second = _drive_server(server, lambda c: c.call_tool("calendar.today", {}))
    assert first.is_error is False
    assert second.is_error is True
    assert second.structured_content["error"] == "server_outdated"


def test_no_stale_check_by_default_dispatches_normally() -> None:
    prov = SimpleNamespace(calendar_today=AsyncMock(return_value={"events": []}))
    server = build_server()
    with (
        patch("blumkin.mcp_server.load_config", return_value=_CFG),
        patch("blumkin.skills.dispatch.get_provider", return_value=prov),
    ):
        result = _drive_server(server, lambda c: c.call_tool("calendar.today", {}))
    assert result.is_error is False
    assert prov.calendar_today.await_count == 1


def test_stale_server_check_returns_none_when_versions_match() -> None:
    from blumkin.mcp_server import _stale_server_check

    with patch("blumkin.mcp_server.read_installed_version", return_value="1.0.0"):
        assert _stale_server_check("1.0.0") is None


def test_stale_server_check_returns_none_when_installed_version_is_unknown() -> None:
    from blumkin.mcp_server import _stale_server_check

    with patch("blumkin.mcp_server.read_installed_version", return_value=None):
        assert _stale_server_check("1.0.0") is None


def test_stale_server_check_flags_a_version_mismatch() -> None:
    from blumkin.mcp_server import _stale_server_check
    from blumkin.skills.errors import ServerOutdatedError

    with patch("blumkin.mcp_server.read_installed_version", return_value="1.1.0"):
        error = _stale_server_check("1.0.0")
    assert isinstance(error, ServerOutdatedError)
    assert "1.0.0" in str(error)
    assert "1.1.0" in str(error)


def test_stale_server_check_passes_running_command_not_just_the_path() -> None:
    """`read_installed_version` must be probed with `running_command()`'s full
    argv (needed for a `python -m blumkin` launch), not the bare
    `running_command_path()` (PR #409 review). Asserts the exact value
    `running_command()` returns is what gets passed through - not merely
    `isinstance(..., tuple)`, which would still hold for a regression back
    to `(str(running_command_path()),)` (PR #409 review follow-up)."""
    from blumkin.mcp_server import _stale_server_check

    sentinel = ("sentinel-python", "-m", "blumkin")
    with (
        patch("blumkin.mcp_server.running_command", return_value=sentinel),
        patch("blumkin.mcp_server.read_installed_version", return_value="1.0.0") as read_installed,
    ):
        _stale_server_check("1.0.0")
    read_installed.assert_called_once_with(sentinel)


def test_stale_server_checker_caches_within_the_interval() -> None:
    from blumkin.mcp_server import _stale_server_checker

    with patch("blumkin.mcp_server.read_installed_version", return_value="1.0.0") as read_installed:
        checker = _stale_server_checker("1.0.0", min_interval_s=60.0)
        assert checker() is None
        assert checker() is None
    assert read_installed.call_count == 1


def test_stale_server_checker_re_probes_after_the_interval(monkeypatch) -> None:
    from blumkin import mcp_server
    from blumkin.mcp_server import _stale_server_checker

    clock = iter([100.0, 100.0, 200.0, 200.0])
    monkeypatch.setattr(mcp_server.time, "monotonic", lambda: next(clock))
    with patch("blumkin.mcp_server.read_installed_version", return_value="1.0.0") as read_installed:
        checker = _stale_server_checker("1.0.0", min_interval_s=30.0)
        checker()
        checker()
    assert read_installed.call_count == 2


def test_stale_server_checker_starts_the_interval_after_the_probe_returns(monkeypatch) -> None:
    """`checked_at` must be stamped *after* `_stale_server_check` returns, not
    from before it started - otherwise a probe that itself takes close to
    `min_interval_s` (the subprocess's own timeout) would let the very next
    waiting call immediately re-probe instead of actually waiting out the
    interval (PR #409 review, third pass)."""
    from blumkin import mcp_server
    from blumkin.mcp_server import _stale_server_checker

    # Probe starts at t=100, but by the time it returns the clock reads
    # t=125 - simulating a slow `--version` subprocess.
    clock = iter([100.0, 125.0, 130.0])
    monkeypatch.setattr(mcp_server.time, "monotonic", lambda: next(clock))
    with patch("blumkin.mcp_server.read_installed_version", return_value="1.0.0") as read_installed:
        checker = _stale_server_checker("1.0.0", min_interval_s=30.0)
        checker()
        # t=130 is only 5s after the probe *returned* (t=125), well inside
        # min_interval_s=30 - must not re-probe.
        checker()
    assert read_installed.call_count == 1


def test_stale_server_checker_serializes_concurrent_probes() -> None:
    """`on_call_tool` now calls the checker via `asyncio.to_thread`, so two
    tool calls can race the cache-check/probe/update sequence from separate
    OS threads once the interval expires - the lock must ensure only one
    `--version` subprocess is ever in flight (PR #409 review, second
    pass)."""
    import threading

    from blumkin.mcp_server import _stale_server_checker

    entered = threading.Event()
    release = threading.Event()

    def _blocking_read(_command):
        entered.set()
        release.wait(timeout=5)
        return "1.0.0"

    with patch("blumkin.mcp_server.read_installed_version", side_effect=_blocking_read):
        checker = _stale_server_checker("1.0.0", min_interval_s=60.0)
        first = threading.Thread(target=checker)
        first.start()
        assert entered.wait(timeout=5)
        # The first call is blocked inside the probe holding the lock - a
        # second call must wait for it rather than starting its own probe.
        second = threading.Thread(target=checker)
        second.start()
        second.join(timeout=0.2)
        assert second.is_alive()  # still blocked waiting on the lock
        release.set()
        first.join(timeout=5)
        second.join(timeout=5)
        assert not second.is_alive()


def _unknown_arguments_call(tool: str, arguments: dict[str, Any]) -> tuple[Any, AsyncMock]:
    provider_call = AsyncMock(return_value={"event": {"id": "e1"}})
    prov = SimpleNamespace(
        calendar_create=provider_call,
        calendar_update=provider_call,
        calendar_today=provider_call,
        mail_list=provider_call,
    )
    with (
        patch("blumkin.mcp_server.load_config", return_value=_CFG),
        patch("blumkin.skills.dispatch.get_provider", return_value=prov),
        # These tests are about the argument check; the booking guard (#716) has its own.
        patch("blumkin.skills.dispatch.check_booking", AsyncMock(return_value=None)),
    ):
        return _drive(lambda c: c.call_tool(tool, arguments)), provider_call


def test_an_unknown_argument_is_a_usage_error_not_silently_dropped() -> None:
    result, provider_call = _unknown_arguments_call(
        "calendar.create",
        {
            "subject": "Sync",
            "start": "2026-10-23T14:30:00",
            "attendees": "someone@example.com",
            "end": "2026-10-23T14:45:00",
            "teams": True,
        },
    )
    assert result.is_error is True
    body = result.structured_content
    assert body["error"] == "usage_error"
    for name in ("attendees", "end", "teams"):
        assert name in body["message"]
    assert provider_call.await_count == 0


def test_the_hint_for_a_known_mistake_names_the_right_argument() -> None:
    result, _ = _unknown_arguments_call(
        "calendar.create",
        {
            "subject": "Sync",
            "start": "2026-10-23T14:30:00",
            "attendees": "a@example.com",
            "end": "2026-10-23T14:45:00",
            "teams": True,
        },
    )
    hint = result.structured_content["hint"]
    assert "calendar.create has no attendees" in hint
    assert "takes duration" in hint and "not end" in hint
    assert "pass no_teams=true" in hint


def test_a_near_miss_suggests_the_closest_argument() -> None:
    result, _ = _unknown_arguments_call(
        "calendar.create", {"subject": "S", "start": "x", "durration": "30"}
    )
    assert "did you mean `duration`" in result.structured_content["hint"]


def test_the_message_lists_the_valid_arguments_without_echoing_values() -> None:
    result, _ = _unknown_arguments_call(
        "calendar.create", {"subject": "S", "start": "x", "bogus": "SENTINEL-value-1234"}
    )
    body = result.structured_content
    assert "SENTINEL-value-1234" not in json.dumps(body)
    assert "valid arguments for calendar.create: " in body["hint"]
    assert "`bogus`" in body["message"]


def test_a_key_that_looks_like_an_auth_error_is_still_a_usage_error() -> None:
    result, _ = _unknown_arguments_call("calendar.today", {"client_id": "x", "Missing": "y"})
    assert result.structured_content["error"] == "usage_error"


def test_known_arguments_and_the_synthetic_ones_still_work() -> None:
    result, provider_call = _unknown_arguments_call(
        "calendar.update",
        {"event_id": "e1", "subject": "New", "with": ["a@example.com"], "confirm": True},
    )
    assert result.is_error is False
    assert provider_call.await_count == 1


def test_key_names_are_shown_safely_and_extra_ones_are_counted() -> None:
    many = {f"bogus{n}": 1 for n in range(7)}
    many["it's `odd`\nname" + "x" * 80] = 1
    result, _ = _unknown_arguments_call("calendar.today", many)
    message = result.structured_content["message"]
    assert "\n" not in message
    assert "and 3 more" in message
    assert len(message) < 400


def test_every_advertised_property_gets_past_the_unknown_check_on_the_real_server() -> None:
    """Send each tool all of its own advertised properties through `on_call_tool`."""
    refused: list[str] = []
    for name, tool in _list_tools().items():
        if name == "profiles.list":
            continue
        arguments: dict[str, Any] = {}
        for key, spec in tool.input_schema["properties"].items():
            kind = spec.get("type")
            arguments[key] = [] if kind == "array" else False if kind == "boolean" else "x"
        with patch("blumkin.mcp_server.load_config", return_value=_CFG):
            result = _drive(lambda c: c.call_tool(name, arguments))
        body = result.structured_content or {}
        if "does not take the argument" in str(body.get("message", "")):
            refused.append(name)
    assert refused == []


def test_yes_is_still_refused_before_the_unknown_check() -> None:
    result, _ = _unknown_arguments_call("calendar.today", {"yes": True, "bogus": 1})
    assert "pass `confirm`, not `yes`" in result.structured_content["message"]


def test_tasks_delete_dry_run_needs_no_confirm_and_on_is_accepted(tmp_path: Path) -> None:
    prov = SimpleNamespace(mail_auto_reply=AsyncMock(return_value={"ok": True}))
    with (
        patch("blumkin.mcp_server.load_config", return_value=_CFG),
        patch("blumkin.skills.dispatch.get_provider", return_value=prov),
    ):
        refused = _drive(lambda c: c.call_tool("mail.auto-reply", {"on": False, "confirm": True}))
    assert "does not take" not in str((refused.structured_content or {}).get("message", ""))


def test_a_multi_account_server_still_accepts_profile_next_to_real_arguments() -> None:
    prov = SimpleNamespace(calendar_today=AsyncMock(return_value={"events": []}))
    cfg = SimpleNamespace(default_tz="UTC", provider=ProviderKind.MICROSOFT, wo1162425_scopes=True)
    with (
        _profiles(_TWO_PROFILES),
        patch("blumkin.mcp_server.load_config", return_value=cfg),
        patch("blumkin.skills.dispatch.get_provider", return_value=prov),
    ):
        result = _drive_server(
            build_server(), lambda c: c.call_tool("calendar.today", {"profile": "work"})
        )
        bad = _drive_server(
            build_server(), lambda c: c.call_tool("calendar.today", {"profile": "work", "bogus": 1})
        )
    assert result.is_error is False
    assert bad.structured_content["error"] == "usage_error"


def test_profiles_list_refuses_arguments_it_does_not_take_but_works_without() -> None:
    with _profiles(_TWO_PROFILES), patch("blumkin.mcp_server.load_config", return_value=_CFG):
        server = build_server()
        plain = _drive_server(server, lambda c: c.call_tool("profiles.list", {}))
        extra = _drive_server(server, lambda c: c.call_tool("profiles.list", {"bogus": 1}))
    assert plain.is_error is False
    assert extra.is_error is True
    assert extra.structured_content["error"] == "usage_error"
    assert "bogus" in extra.structured_content["message"]


def test_the_teams_hint_says_which_provider_attaches_a_meeting() -> None:
    result, _ = _unknown_arguments_call(
        "calendar.create", {"subject": "S", "start": "x", "teams": True}
    )
    hint = result.structured_content["hint"]
    assert "Microsoft" in hint and "pass no_teams=true" in hint
    assert "Google" in hint


def test_a_client_that_probes_with_the_2026_envelope_can_still_initialize() -> None:
    """Copilot CLI sends an enveloped request first, then falls back to `initialize` (#563).

    The SDK's dual-era loop locks the connection to the 2026-07-28 era on that first request
    and then refuses `initialize` with -32022. Over stdio there is no second connection to
    retry on, so blumkin serves the handshake era only.
    """
    import anyio
    from mcp.shared.message import SessionMessage
    from mcp.types import JSONRPCError, JSONRPCNotification, JSONRPCRequest, JSONRPCResponse

    envelope = {"_meta": {"io.modelcontextprotocol/protocolVersion": "2026-07-28"}}
    initialize = {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "probe-client", "version": "1"},
    }

    async def _run() -> tuple[Any, Any, Any]:
        to_server_send, to_server_recv = anyio.create_memory_object_stream[SessionMessage](8)
        to_client_send, to_client_recv = anyio.create_memory_object_stream[SessionMessage](8)

        async def _ask(request_id: int, method: str, params: dict[str, Any]) -> Any:
            request = JSONRPCRequest(jsonrpc="2.0", id=request_id, method=method, params=params)
            await to_server_send.send(SessionMessage(request))
            while True:
                reply = (await to_client_recv.receive()).message
                if isinstance(reply, JSONRPCResponse | JSONRPCError) and reply.id == request_id:
                    return reply

        async with to_server_send, to_client_recv:
            with anyio.fail_after(15):
                async with anyio.create_task_group() as tg:
                    tg.start_soon(serve_streams, build_server(), to_server_recv, to_client_send)
                    probe = await _ask(1, "tools/list", envelope)
                    handshake = await _ask(2, "initialize", initialize)
                    await to_server_send.send(
                        SessionMessage(
                            JSONRPCNotification(jsonrpc="2.0", method="notifications/initialized")
                        )
                    )
                    listing = await _ask(3, "tools/list", {})
                    # The client leaves: the server must stop on its own (the task group only
                    # exits once `serve_streams` returns) and close what it writes to.
                    await to_server_send.aclose()
                    with pytest.raises(anyio.EndOfStream):
                        await to_client_recv.receive()
        return probe, handshake, listing

    probe, handshake, listing = asyncio.run(_run())
    assert not isinstance(handshake, JSONRPCError), handshake
    assert handshake.result["serverInfo"]["name"]
    assert isinstance(listing, JSONRPCResponse)
    assert listing.result["tools"]
    assert isinstance(probe, JSONRPCError)


def test_blumkin_mcp_serve_over_stdio_accepts_initialize_after_an_enveloped_probe(
    tmp_path: Path,
) -> None:
    """The same sequence through the real `blumkin mcp serve` process, stdin to stdout (#563)."""
    import subprocess

    envelope = {"_meta": {"io.modelcontextprotocol/protocolVersion": "2026-07-28"}}
    initialize = {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "probe-client", "version": "1"},
    }
    frames = [
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": envelope},
        {"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": initialize},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}},
    ]
    env = {
        "BLUMKIN_CONFIG_DIR": str(tmp_path),
        "HOME": str(tmp_path),
        "PATH": os.environ.get("PATH", ""),
    }
    proc = subprocess.Popen(
        [sys.executable, "-m", "blumkin", "mcp", "serve"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    assert proc.stdin is not None and proc.stdout is not None
    watchdog = threading.Timer(60, proc.kill)
    watchdog.start()
    replies: dict[int, dict[str, Any]] = {}
    try:
        for frame in frames:
            proc.stdin.write(json.dumps(frame) + "\n")
            proc.stdin.flush()
        # A real client keeps the pipe open until it has its answers.
        while 3 not in replies:
            line = proc.stdout.readline()
            if not line:
                break
            reply = json.loads(line)
            if "id" in reply:
                replies[reply["id"]] = reply
        proc.stdin.close()
        returncode = proc.wait(timeout=30)
        stderr = proc.stderr.read() if proc.stderr else ""
    finally:
        watchdog.cancel()
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        for pipe in (proc.stdout, proc.stderr):
            if pipe:
                pipe.close()
    assert returncode == 0, stderr
    assert "error" in replies[1]
    assert "error" not in replies[2], replies[2]
    assert replies[2]["result"]["serverInfo"]["name"]
    assert replies[3]["result"]["tools"]


def _indexed_tools(**kwargs: Any) -> dict[str, Any]:
    server = build_server(tool_mode="indexed", **kwargs)
    return {t.name: t for t in _drive_server(server, lambda c: c.list_tools()).tools}


def _indexed_call(name: str, arguments: dict[str, Any], **kwargs: Any) -> Any:
    server = build_server(tool_mode="indexed", **kwargs)
    return _drive_server(server, lambda c: c.call_tool(name, arguments))


def test_indexed_mode_lists_only_the_index_tools_and_profiles() -> None:
    tools = _indexed_tools()
    assert set(tools) == {"skills.call", "skills.describe", "skills.search", "profiles.list"}
    assert tools["skills.search"].annotations.read_only_hint is True
    assert tools["skills.describe"].annotations.read_only_hint is True
    # the generic call cannot know whether it mutates or notifies: say so, never claim read-only
    assert tools["skills.call"].annotations.read_only_hint is False
    assert tools["skills.call"].annotations.destructive_hint is True


def test_indexed_instructions_carry_the_domain_index() -> None:
    server = build_server(tool_mode="indexed")
    text = server.instructions or ""
    assert "skills.search" in text and "mail" in text and "calendar" in text


def test_indexed_search_finds_skills_and_respects_the_domain() -> None:
    result = _indexed_call("skills.search", {"query": "draft", "domain": "mail"})
    ids = [s["id"] for s in result.structured_content["skills"]]
    assert "mail.draft" in ids and all(i.startswith("mail.") for i in ids)
    listing = _indexed_call("skills.search", {})
    assert listing.structured_content["domains"]


def test_indexed_search_hides_what_read_only_cannot_call() -> None:
    result = _indexed_call("skills.search", {"query": "send"}, read_only=True)
    ids = [s["id"] for s in result.structured_content["skills"]]
    assert "mail.send-draft" not in ids


def test_indexed_describe_returns_the_input_schema() -> None:
    result = _indexed_call("skills.describe", {"skill": "calendar.today"})
    body = result.structured_content
    assert body["id"] == "calendar.today"
    assert body["input_schema"]["type"] == "object"
    assert body["mutates"] is False
    missing = _indexed_call("skills.describe", {"skill": "nope.nope"})
    assert missing.is_error


def test_indexed_call_dispatches_like_the_flat_tool() -> None:
    prov = SimpleNamespace(calendar_today=AsyncMock(return_value={"events": []}))
    with (
        patch("blumkin.mcp_server.load_config", return_value=_CFG),
        patch("blumkin.skills.dispatch.get_provider", return_value=prov),
    ):
        result = _indexed_call("skills.call", {"skill": "calendar.today", "arguments": {}})
    assert result.is_error is False
    assert result.structured_content == {"events": []}
    assert prov.calendar_today.await_count == 1


def test_indexed_call_keeps_the_consent_gate_and_unknown_checks() -> None:
    with patch("blumkin.mcp_server.load_config", return_value=_CFG):
        gated = _indexed_call(
            "skills.call", {"skill": "chat.send", "arguments": {"draft_id": "d1"}}
        )
    assert gated.is_error is True
    assert gated.structured_content["error"] == "usage_error"
    assert "--yes is required" in gated.structured_content["message"]
    unknown = _indexed_call("skills.call", {"skill": "no.such", "arguments": {}})
    assert unknown.is_error
    bad_arg = _indexed_call("skills.call", {"skill": "calendar.today", "arguments": {"zzz": 1}})
    assert bad_arg.is_error


def test_indexed_call_refuses_a_skill_the_flat_server_would_not_list() -> None:
    result = _indexed_call(
        "skills.call", {"skill": "mail.send-draft", "arguments": {"confirm": True}}, read_only=True
    )
    assert result.is_error


def test_the_default_mode_is_still_flat() -> None:
    assert "skills.search" not in _list_tools()


def test_cli_mcp_serve_passes_tool_mode() -> None:
    from click.testing import CliRunner

    from blumkin.cli import main

    captured: dict[str, Any] = {}
    with patch("blumkin.mcp_server.serve", lambda **kw: captured.update(kw)):
        r = CliRunner().invoke(main, ["mcp", "serve", "--tool-mode", "indexed"])
        assert r.exit_code == 0, r.output
        assert captured["tool_mode"] == "indexed"
        CliRunner().invoke(main, ["mcp", "serve"])
        assert captured["tool_mode"] == "flat"


def test_indexed_call_refuses_a_stray_wrapper_argument() -> None:
    result = _indexed_call(
        "skills.call", {"skill": "calendar.today", "arguments": {}, "tz": "Pacific/Honolulu"}
    )
    assert result.is_error


def test_indexed_underscore_names_keep_skill_ids_dotted_in_hints() -> None:
    server = build_server(tool_mode="indexed", tool_names="underscore")
    tools = {t.name: t for t in _drive_server(server, lambda c: c.list_tools()).tools}
    assert set(tools) == {"skills_call", "skills_describe", "skills_search", "profiles_list"}
    result = _drive_server(
        server,
        lambda c: c.call_tool(
            "skills_call", {"skill": "calendar.create", "arguments": {"attendees": ["a@b.c"]}}
        ),
    )
    assert result.is_error
    assert "calendar.update" in result.content[0].text


def test_indexed_search_tolerates_profile_and_hints_use_the_wire_name() -> None:
    ok = _indexed_call("skills.search", {"query": "draft", "profile": "work"})
    assert not ok.is_error
    server = build_server(tool_mode="indexed", tool_names="underscore")
    bad = _drive_server(server, lambda c: c.call_tool("skills_describe", {"skill": "no.such"}))
    text = bad.content[0].text
    assert "skills_search" in text and "skills.search" not in text


def test_indexed_call_requires_interaction_like_the_confirming_flat_tools() -> None:
    tools = _indexed_tools()
    assert tools["skills.call"].meta == {"anthropic/requiresUserInteraction": True}


def test_indexed_describe_leaves_the_account_choice_to_the_call_wrapper() -> None:
    with _profiles(_TWO_PROFILES):
        server = build_server(tool_mode="indexed")
        tools = {t.name: t for t in _drive_server(server, lambda c: c.list_tools()).tools}
        described = _drive_server(
            server, lambda c: c.call_tool("skills.describe", {"skill": "calendar.today"})
        )
    assert "profile" in tools["skills.call"].input_schema["required"]
    assert "profile" not in described.structured_content["input_schema"]["properties"]
    assert "profile" not in described.structured_content["input_schema"].get("required", [])


def test_indexed_call_routes_the_outer_profile_and_requires_it_for_many_accounts() -> None:
    prov = SimpleNamespace(calendar_today=AsyncMock(return_value={"events": []}))
    captured: dict[str, Any] = {}

    def _fake_load_config(*, profile: str | None = None) -> Any:
        captured["profile"] = profile
        return _CFG

    with (
        _profiles(_TWO_PROFILES),
        patch("blumkin.mcp_server.load_config", side_effect=_fake_load_config),
        patch("blumkin.skills.dispatch.get_provider", return_value=prov),
    ):
        server = build_server(tool_mode="indexed")
        ok = _drive_server(
            server,
            lambda c: c.call_tool(
                "skills.call", {"skill": "calendar.today", "arguments": {}, "profile": "work"}
            ),
        )
        missing = _drive_server(
            server,
            lambda c: c.call_tool("skills.call", {"skill": "calendar.today", "arguments": {}}),
        )
        inside = _drive_server(
            server,
            lambda c: c.call_tool(
                "skills.call", {"skill": "calendar.today", "arguments": {"profile": "work"}}
            ),
        )
    assert ok.is_error is False and captured["profile"] == "work"
    assert missing.is_error is True
    assert "personal" in missing.structured_content["message"]
    assert inside.is_error is True


def test_indexed_pinned_server_rejects_an_explicit_profile() -> None:
    with _profiles(_TWO_PROFILES):
        server = build_server(profile="work", tool_mode="indexed")
        result = _drive_server(
            server,
            lambda c: c.call_tool(
                "skills.call", {"skill": "calendar.today", "arguments": {}, "profile": "personal"}
            ),
        )
    assert result.is_error is True
    assert "pinned" in result.structured_content["message"]


def test_indexed_call_annotations_follow_the_callable_skills() -> None:
    flat_all = _indexed_tools()["skills.call"]
    assert flat_all.annotations.read_only_hint is False
    assert flat_all.annotations.destructive_hint is True
    assert flat_all.meta == {"anthropic/requiresUserInteraction": True}
    reads = _indexed_tools(read_only=True)["skills.call"]
    assert reads.annotations.read_only_hint is True
    assert reads.annotations.destructive_hint is False
    assert reads.meta is None


def test_indexed_instructions_do_not_demand_profile_of_a_pinned_server() -> None:
    with _profiles(_TWO_PROFILES):
        pinned = build_server(profile="work", tool_mode="indexed").instructions or ""
        many = build_server(tool_mode="indexed").instructions or ""
    assert "pinned" in pinned and "needs `profile`" not in pinned
    assert "no `profile`" in pinned  # search and describe need none
    assert "must set `profile`" in many
