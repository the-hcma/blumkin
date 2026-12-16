"""The dev launcher skill and docs stay consistent with the script (issue #524)."""

from __future__ import annotations

import re
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
_SKILL = _ROOT / ".agents" / "skills" / "blumkin-dev" / "SKILL.md"
_MAIN_SKILL = _ROOT / ".agents" / "skills" / "blumkin" / "SKILL.md"


def _frontmatter(text: str) -> dict[str, str]:
    block = re.match(r"---\n(.*?)\n---\n", text, re.DOTALL)
    assert block is not None
    fields: dict[str, str] = {}
    key = ""
    for line in block.group(1).splitlines():
        if re.match(r"^[a-z-]+:", line):
            key, _, value = line.partition(":")
            fields[key] = value.strip().lstrip(">-").strip()
        elif key:
            fields[key] = (fields[key] + " " + line.strip()).strip()
    return fields


def test_the_dev_skill_has_a_name_a_trigger_and_one_job() -> None:
    fields = _frontmatter(_SKILL.read_text())
    assert fields["name"] == "blumkin-dev"
    description = fields["description"].lower()
    assert "only" in description and "checkout" in description
    assert "unreleased" in description or "dev version" in description


def test_the_dev_skill_tells_the_agent_to_use_the_launcher_and_report_the_version() -> None:
    body = _SKILL.read_text()
    assert "scripts/dev/blumkin" in body
    assert "--version" in body and "+dev." in body
    assert "report" in body.lower()
    assert "uv run blumkin" in body  # named as the thing not to do
    for rule in ("no-secret-exposure", "no-third-party-side-effects"):
        assert rule in body


def test_the_dev_skill_warns_that_a_launcher_on_path_shadows_the_installed_release() -> None:
    """A bare `blumkin` can silently be a checkout's launcher, not the release (#564)."""
    text = " ".join((_ROOT / ".agents/skills/blumkin-dev/SKILL.md").read_text().split())
    assert "If `scripts/dev` is on `PATH`" in text
    assert "a bare `blumkin` runs that launcher" in text
    assert "`+dev` marker" in text


def test_the_dev_skill_says_only_provider_bound_commands_need_a_config() -> None:
    text = " ".join((_ROOT / ".agents/skills/blumkin-dev/SKILL.md").read_text().split())
    assert "`profiles list`" in text
    assert "Only provider-bound commands, and the ones that create state" in text
    assert "under the config directory, need a config" in text
    assert "`browser`" in text and "`loop`" in text and "`receipts`" in text
    assert "`completion`" in text and "`mcp install`" in text


def test_the_onboarding_guide_no_longer_says_the_launcher_refuses_mcp_install() -> None:
    text = " ".join((_ROOT / "docs/agent-onboarding.md").read_text().split()).lower()
    assert "the launcher refuses `mcp install`" not in text
    assert "`mcp install` runs without a config" in text


def test_the_onboarding_troubleshooting_table_has_no_rows_for_fixed_problems() -> None:
    """These rows described bugs fixed in #564 and would now send an agent the wrong way."""
    text = " ".join((_ROOT / "docs/agent-onboarding.md").read_text().split())
    assert "attachment ids change on every fetch" not in text
    assert "`mail thread` fails with a 400 on Microsoft" not in text
    assert "`missing_scope` with a 403" not in text
    assert '`graph_error` with a 403 "has not been used in project"' in text
    # The prose elsewhere in the guide must agree with the table.
    assert "fails with `missing_scope` and a 403" not in text
    assert "fails with `graph_error` and a 403" in text


def test_the_onboarding_guide_tells_a_missing_config_from_an_empty_one() -> None:
    """`profiles list` runs without a config now, so `count: 0` alone cannot mean state B (#564)."""
    text = (_ROOT / "docs/agent-onboarding.md").read_text()
    assert 'The launcher exits 2 with "no config.toml in' not in text
    assert "launcher would otherwise stop at its guided-setup prompt" not in text
    rows = [line for line in text.splitlines() if line.startswith("| `") and "count" in line]
    no_config = next(line for line in rows if "no `config.toml`" in line.split("|")[1])
    assert "A. No config at all" in no_config
    empty = next(line for line in rows if "`config.toml` exists" in line.split("|")[1])
    assert "B. Config exists, no profiles" in empty


def test_the_readme_separates_draft_attachment_ids_from_listed_part_ids() -> None:
    text = " ".join((_ROOT / "README.md").read_text().split())
    assert "`attachments[].id` is `null`" in text
    assert (
        "`mail attachments` and `mail get` list Gmail attachments by their stable MIME part id"
        in text
    )
    # The guarantee holds only when Gmail supplies a part id.
    assert "when Gmail supplies a MIME part id" in text


def test_the_main_skill_points_to_the_dev_skill_so_only_one_fires() -> None:
    body = _MAIN_SKILL.read_text()
    assert "blumkin-dev" in body


def test_the_launcher_is_documented_where_people_look() -> None:
    for name in ("README.md", "AGENTS.md", "docs/agent-integration.md"):
        text = (_ROOT / name).read_text()
        assert "scripts/dev/blumkin" in text, name


def test_agents_md_still_bans_uv_run_blumkin_except_for_the_launcher() -> None:
    text = (_ROOT / "AGENTS.md").read_text()
    assert "not `uv run blumkin`" in text
    assert "scripts/dev/blumkin" in text


def test_claude_code_can_discover_every_repo_skill() -> None:
    """Claude Code reads `.claude/skills/`; the skills live in `.agents/skills/` (#565)."""
    source = _ROOT / ".agents" / "skills"
    shims = _ROOT / ".claude" / "skills"
    names = sorted(path.name for path in source.iterdir() if (path / "SKILL.md").is_file())
    assert names, "no skills found"
    for name in names:
        shim = shims / name
        assert shim.is_symlink(), name
        assert shim.resolve() == (source / name).resolve(), name
        assert (shim / "SKILL.md").is_file(), name


def test_the_readme_explains_the_send_as_address_and_the_send_draft_ids() -> None:
    text = " ".join((_ROOT / "README.md").read_text().split())
    assert "default send-as address" in text
    # A draft that already names another From or a Reply-To is sent as it is.
    assert "unless the draft already names" in text
    assert "a reply goes to that alias" not in text
    assert (
        "`mail send-draft` returns `sent` (the draft id), `message_id` and `conversation_id`"
        in text
    )


# --------------------------------------------------------------------------- surface audit (#567)

# Skills deliberately left out of `.agents/skills/blumkin/SKILL.md`, with the reason. A new
# skill must be documented there or added here on purpose.
_SKILLS_LEFT_OUT: dict[str, str] = {}

# Commands deliberately not mentioned in the README, `docs/` or any SKILL.md.
_COMMANDS_LEFT_OUT: dict[str, str] = {}


def _doc_text() -> str:
    paths = [_ROOT / "README.md", *sorted((_ROOT / "docs").glob("*.md"))]
    paths += sorted((_ROOT / ".agents" / "skills").glob("*/SKILL.md"))
    return " ".join("\n".join(path.read_text() for path in paths).split())


def _mentions_command(text: str, path: list[str]) -> bool:
    """Whether `text` documents the command: `blumkin <path>` (global options may sit between)
    or `<path>` in backticks. A bare occurrence in prose does not count, since words such as
    `uninstall` or `agent stop` turn up in unrelated sentences, and a name glued to another
    word or a hyphenated name does not count either.
    """
    name = re.escape(" ".join(path))
    pattern = rf"(?:blumkin (?:--?[\w-]+(?: [^\s`]+)? )*|`){name}(?![\w-])"
    return re.search(pattern, text) is not None


def test_the_command_matcher_needs_a_documentation_specific_form() -> None:
    """Incidental prose must not hide a missing command doc (#567)."""
    path = ["mail", "auto-reply"]
    assert _mentions_command("run `blumkin mail auto-reply --enable`", path)
    assert _mentions_command("blumkin --profile work mail auto-reply", path)
    assert _mentions_command("the `mail auto-reply` verb", path)
    assert not _mentions_command("Outlook's mail auto-reply setting is separate", path)
    assert not _mentions_command("blumkin mail auto-reply-rules", path)
    assert not _mentions_command("blumkin mail auto-replyx", path)
    assert _mentions_command("run `blumkin uninstall`", ["uninstall"])
    assert not _mentions_command("uninstalling and uninstall steps", ["uninstall"])


def test_every_catalog_skill_is_in_the_blumkin_skill_or_left_out_on_purpose() -> None:
    from blumkin.skills import skills_catalog

    # The index skill and every per-domain skill (`blumkin-mail`, ...) together name the commands.
    files = [_MAIN_SKILL, *sorted(_MAIN_SKILL.parent.parent.glob("blumkin-*/SKILL.md"))]
    skill = " ".join(" ".join(path.read_text().split()) for path in files)
    missing = []
    for entry in skills_catalog()["skills"]:
        words = [word for word in entry["cli"] if word != "blumkin"]
        if " ".join(words) in skill or entry["id"] in skill:
            continue
        if entry["id"] not in _SKILLS_LEFT_OUT:
            missing.append(entry["id"])
    assert not missing, (
        f"document in a .agents/skills/blumkin*/SKILL.md or the allowlist: {missing}"
    )
    assert all(reason.strip() for reason in _SKILLS_LEFT_OUT.values())


def test_every_leaf_command_is_documented_or_left_out_on_purpose() -> None:
    import click

    from blumkin.cli import main

    text = _doc_text()
    missing = []

    def walk(command: click.Command, path: list[str]) -> None:
        if isinstance(command, click.Group):
            ctx = click.Context(command, info_name="x")
            for name in command.list_commands(ctx):
                sub = command.get_command(ctx, name)
                if sub is not None and not getattr(sub, "hidden", False):
                    walk(sub, [*path, name])
        elif not _mentions_command(text, path) and " ".join(path) not in _COMMANDS_LEFT_OUT:
            missing.append(" ".join(path))

    walk(main, [])
    assert not missing, f"mention in README.md, docs/ or a SKILL.md, or allowlist: {missing}"
    assert all(reason.strip() for reason in _COMMANDS_LEFT_OUT.values())
