"""The skill files, the registry domains and the index table stay in step (#1014)."""

from __future__ import annotations

import re
from pathlib import Path

from blumkin.skills import skill_domains

_ROOT = Path(__file__).resolve().parents[1]
_SKILLS = _ROOT / ".agents" / "skills"
_DOMAIN_SKILLS = {
    "blumkin-browser",
    "blumkin-calendar",
    "blumkin-channels",
    "blumkin-chat",
    "blumkin-files",
    "blumkin-loop",
    "blumkin-mail",
    "blumkin-people",
    "blumkin-secrets",
}
# Registry domains with no agent-facing skill file of their own: housekeeping the index covers.
_INDEX_ONLY = {"auth", "capabilities", "doctor", "mcp", "skills"}


def _index_table() -> str:
    text = (_SKILLS / "blumkin" / "SKILL.md").read_text(encoding="utf-8")
    return text.split("## Where each domain lives", 1)[1].split("\n## ", 1)[0]


def test_every_domain_skill_exists_has_a_symlink_and_is_in_the_index() -> None:
    table = _index_table()
    for name in _DOMAIN_SKILLS:
        assert (_SKILLS / name / "SKILL.md").is_file(), name
        assert (_ROOT / ".claude" / "skills" / name).is_symlink(), name
        assert f"`{name}`" in table, name


def test_every_registry_domain_is_named_in_the_index_or_is_housekeeping() -> None:
    table = _index_table()
    named = set(re.findall(r"`([a-z]+)`", table.split("|")[0])) | {
        word
        for row in table.splitlines()[2:]
        if row.startswith("|")
        for word in re.split(r"[ ,]+", row.split("|")[1].strip())
        if word
    }
    missing = {d["domain"] for d in skill_domains()} - named - _INDEX_ONLY
    assert missing == set(), f"domains the index table does not place: {sorted(missing)}"


def test_the_pi_package_ships_every_domain_skill() -> None:
    import json

    manifest = json.loads((_ROOT / "integrations" / "pi" / "package.json").read_text())
    shipped = {Path(p).name for p in manifest["pi"]["skills"]}
    assert shipped == _DOMAIN_SKILLS | {"blumkin"}


def test_the_personal_install_steps_take_every_domain_skill() -> None:
    guide = (_ROOT / "docs" / "agent-integration.md").read_text(encoding="utf-8")
    section = guide.split("### Personal skill (any repo)", 1)[1].split("\n---\n", 1)[0]
    assert "blumkin*" in section


_CLI_ONLY = ("auth", "browser", "loop", "onepassword", "receipts", "secret")
_MCP_DOMAINS = (
    "calendar",
    "channel",
    "chat",
    "docs",
    "drive",
    "mail",
    "meeting",
    "people",
    "tasks",
    "team",
)


def _no_mcp_paragraphs() -> tuple[str, str]:
    """The index skill's "No MCP tool ..." paragraph and the guide's section on it."""
    index = (_SKILLS / "blumkin" / "SKILL.md").read_text(encoding="utf-8")
    guide = (_ROOT / "docs" / "agent-integration.md").read_text(encoding="utf-8")
    paragraph = next(line for line in index.splitlines() if line.startswith("No MCP tool exists"))
    section = guide.split("### Domains with no MCP tool", 1)[1].split("\n### ", 1)[0]
    return paragraph, section


def test_the_index_and_the_integration_guide_name_the_domains_with_no_mcp_tool() -> None:
    paragraph, section = _no_mcp_paragraphs()

    for text in (paragraph, section):
        for domain in _CLI_ONLY:
            assert f"`{domain}`" in text, domain
    for domain in _MCP_DOMAINS:
        assert f"`{domain}`" in section, domain
        assert f"`{domain}`" not in paragraph, domain  # the paragraph is about the other ones


def test_the_documented_mcp_domains_are_the_ones_the_server_really_offers() -> None:
    """The lists above are checked against the tools the server builds, not the registry."""
    from blumkin.mcp_server import build_tools

    offered = {tool.name.split(".")[0] for tool in build_tools()} - {"profiles"}

    assert offered == set(_MCP_DOMAINS), sorted(offered ^ set(_MCP_DOMAINS))
    assert offered.isdisjoint(_CLI_ONLY), sorted(offered & set(_CLI_ONLY))
