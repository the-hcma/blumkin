"""The docs only name real `blumkin browser` and `blumkin receipts` commands and flags (#472)."""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import urlsplit

import click
import pytest
from cli_doc_commands import command_lines, unknown_parts

from blumkin.cli import main

_ROOT = Path(__file__).resolve().parents[1]
_GROUPS = ("browser", "receipts")
_README_GROUPS = frozenset(
    {"auth", "calendar", "mail", "chat", "browser", "docs", "meeting", "people", "receipts", "mcp"}
)
_ALLOWED_EXAMPLE_HOSTS = frozenset({"example.com", "erp.example.com", "playwright.dev"})
_DOCS = [
    "README.md",
    "docs/agent-integration.md",
    "docs/browser-tasks.md",
    "docs/DECISIONS.md",
    "docs/operator-config.md",
    "docs/SECURITY-AT-A-GLANCE.md",
    ".agents/skills/blumkin/SKILL.md",
    ".agents/skills/expense-report/SKILL.md",
    ".agents/skills/time-sheet/SKILL.md",
]


def _url_hosts(text: str) -> set[str]:
    """The hostname of every http(s) URL in `text`, as a URL parser reads it."""
    return {
        urlsplit(url.rstrip(".,;)")).hostname or ""
        for url in re.findall(r"https?://[^\s`'\"<>]+", text)
    }


def _text(relative: str) -> str:
    return (_ROOT / relative).read_text(encoding="utf-8")


@pytest.mark.parametrize("relative", _DOCS)
def test_every_documented_browser_and_receipts_command_and_flag_exists(relative: str) -> None:
    problems: list[str] = []
    for line in command_lines(_text(relative), _GROUPS):
        problems.extend(unknown_parts(line))
    assert problems == []


def test_the_guide_documents_every_browser_and_receipts_command() -> None:
    guide = _text("docs/browser-tasks.md")
    for group in _GROUPS:
        commands = main.commands[group].commands  # type: ignore[attr-defined]
        for name, command in commands.items():
            if hasattr(command, "commands"):
                for sub in command.commands:  # type: ignore[attr-defined]
                    assert f"blumkin {group} {name} {sub}" in guide, f"{group} {name} {sub}"
            else:
                assert f"blumkin {group} {name}" in guide, f"{group} {name}"


def test_the_readme_table_lists_the_browser_and_receipts_groups() -> None:
    rows = re.findall(r"^\| `([a-z]+)`[^|]*\|", _text("README.md"), re.MULTILINE)
    assert "browser" in rows
    assert "receipts" in rows


def test_every_group_in_the_readme_table_is_a_real_command() -> None:
    rows = re.findall(r"^\| `([a-z]+)`[^|]*\|", _text("README.md"), re.MULTILINE)
    assert rows
    assert _README_GROUPS <= set(rows)
    assert set(rows) <= set(main.commands)


def test_the_guide_and_security_page_state_the_no_submit_design_and_point_to_the_limits() -> None:
    guide = " ".join(_text("docs/browser-tasks.md").split())
    assert "has no submit command" in guide
    assert "the Limits section" in guide
    assert "never submits" not in guide
    security = _text("docs/SECURITY-AT-A-GLANCE.md")
    assert "Browser-assisted tasks" in security
    assert "loopback" in security


def test_the_guide_error_table_covers_every_error_the_commands_emit() -> None:
    guide = _text("docs/browser-tasks.md")
    cli_source = _text("src/blumkin/cli.py")
    emitted = set(re.findall(r'slug, code = "([a-z_]+)"', cli_source))
    emitted -= {"usage_error"}
    for slug in emitted:
        assert f"`{slug}`" in guide, slug


def test_no_example_in_the_guide_uses_a_real_site_or_address() -> None:
    guide = _text("docs/browser-tasks.md")
    hosts = _url_hosts(guide)
    assert hosts <= _ALLOWED_EXAMPLE_HOSTS, hosts - _ALLOWED_EXAMPLE_HOSTS
    assert "@" not in guide


def test_the_docs_state_the_shared_host_limit_and_the_safety_net() -> None:
    guide = _text("docs/browser-tasks.md")
    security = _text("docs/SECURITY-AT-A-GLANCE.md")
    assert "machine you alone use" in guide
    assert "other user accounts" in guide
    assert "swallows every non-GET page navigation" in guide
    assert "machine you alone use" in security
    assert "released when it detaches" in security


def test_the_docs_explain_upload_dirs_and_the_limit_of_the_safety_net() -> None:
    guide = _text("docs/browser-tasks.md")
    security = _text("docs/SECURITY-AT-A-GLANCE.md")
    assert "upload_dirs" in guide
    assert "never shorten it" in guide
    assert "protects only while a command is attached" in guide
    assert "Uploads are default-deny" in security
    assert "not a hard guarantee" in security


_POLICY_KEYS = (
    "account",
    "allow_all_controls",
    "allowed_controls",
    "allowed_hosts",
    "allowed_links",
    "block_background_writes",
    "browser_args",
    "dialog_confirm",
    "dialog_confirm_in_form",
    "dialog_landmarks",
    "download_dirs",
    "draft_controls",
    "extra_deny_names",
    "form_url",
    "profile",
    "require_browser_account",
    "sign_in_account",
    "sign_in_hosts",
    "upload_dirs",
    "use_profile_address",
)


def test_the_documented_task_policy_keys_are_exactly_the_ones_the_config_accepts() -> None:
    from blumkin.config import _TASK_POLICY_KEYS

    assert set(_POLICY_KEYS) == set(_TASK_POLICY_KEYS)
    guide = _text("docs/browser-tasks.md")
    for key in _POLICY_KEYS:
        assert f"`{key}`" in guide or f"{key} = " in guide, key
    for relative in ("docs/browser-tasks.md", ".agents/skills/expense-report/SKILL.md"):
        mentioned = set(re.findall(r"\b([a-z]+_(?:controls|hosts|dirs|names))\b", _text(relative)))
        assert mentioned <= set(_TASK_POLICY_KEYS), (relative, mentioned - set(_TASK_POLICY_KEYS))


def test_every_error_slug_the_skills_name_is_one_the_commands_emit() -> None:
    emitted = set(re.findall(r'slug, code = "([a-z_]+)"', _text("src/blumkin/cli.py")))
    emitted |= {"usage_error"}
    for relative in (
        ".agents/skills/expense-report/SKILL.md",
        ".agents/skills/time-sheet/SKILL.md",
    ):
        named = set(re.findall(r"- `([a-z_]+)`(?: and `([a-z_]+)`)?:", _text(relative)))
        slugs = {slug for pair in named for slug in pair if slug}
        assert slugs <= emitted, (relative, slugs - emitted)


def test_the_exit_codes_in_the_guide_match_the_ones_the_commands_use() -> None:
    cli_source = _text("src/blumkin/cli.py")
    codes = {
        slug: code
        for slug, code in re.findall(r'slug, code = "([a-z_]+)", (EXIT_[A-Z_]+)', cli_source)
    }
    expected = {"EXIT_OTHER": "1", "EXIT_NOT_FOUND": "5", "EXIT_USAGE": "2"}
    for slug, name in codes.items():
        row = re.search(rf"\| `{slug}` \| (\d) \|", _text("docs/browser-tasks.md"))
        assert row, slug
        assert row.group(1) == expected[name], (slug, row.group(1), name)


def _flat(relative: str) -> str:
    return " ".join(_text(relative).split())


def test_the_guide_states_the_limits_of_the_guard_plainly() -> None:
    guide = _flat("docs/browser-tasks.md")
    assert "submitted by a GET request" in guide
    assert "A declared control that is not on the deny list is clicked" in guide
    assert "detective, not preventive" in guide
    assert "`goto` is not limited" in guide
    assert "no POST through" not in guide


def test_the_guide_describes_the_deny_rules_as_the_code_applies_them() -> None:
    guide = _flat("docs/browser-tasks.md")
    assert "an inline handler whose text mentions submit" in guide
    assert "any word in its name that starts with a finalizing word" in guide
    assert "even when it is listed in `allowed_controls`" in guide
    assert "Shift+Tab" in guide
    assert "every modifier combination" not in guide


def test_the_guide_lists_every_config_rule_the_loader_enforces() -> None:
    guide = _flat("docs/browser-tasks.md")
    assert "never `/`, the whole home directory or a path that climbs out of it" in guide
    assert "needs a dot after the star" in guide
    assert "public suffixes such as `co.uk` are not checked" in guide
    assert "`~user` paths are refused" in guide
    assert "a hard link is refused" in guide


def test_the_guide_narrows_what_is_checked_before_the_browser_is_touched() -> None:
    guide = _flat("docs/browser-tasks.md")
    assert "checks the file and the folder before the browser is touched" in guide
    assert "checks the page host once attached" in guide


def test_the_guide_documents_click_roles_and_the_ambiguous_errors() -> None:
    guide = _flat("docs/browser-tasks.md")
    assert "`--role link`" in guide
    assert "the task's browser is running or a launch for it is in progress" in guide
    assert "a file or folder the command named is missing" in guide


def test_the_security_page_and_agent_guide_do_not_overclaim() -> None:
    security = _flat("docs/SECURITY-AT-A-GLANCE.md")
    assert "A refused action never reaches the page" not in security
    assert "a GET request" in security
    assert "inline handlers whose text mentions submit" in security
    agent = _flat("docs/agent-integration.md")
    assert "nothing is sent; stop and hand over" not in agent
    assert "stop and hand over" in agent


def test_the_url_check_would_catch_a_host_that_only_starts_with_an_allowed_one() -> None:
    sample = (
        "see https://example.com.evil.test/x, https://example.com:443@evil.test/form "
        "and https://erp.example.com/ok"
    )
    assert _url_hosts(sample) - _ALLOWED_EXAMPLE_HOSTS == {"example.com.evil.test", "evil.test"}


@pytest.mark.parametrize(
    "line",
    [
        "blumkin browser --not-a-flag",
        "blumkin --bogus browser status",
        "blumkin browser profile --nope list",
        "blumkin browser status --nope",
        "blumkin --profile",
        "blumkin browser handoff expense-report --filled",
        "blumkin browser status -z",
        "blumkin -z browser status",
        "blumkin browser fill expense-report Adjustment -5",
    ],
)
def test_the_command_checker_rejects_an_unknown_option_at_any_level(line: str) -> None:
    assert unknown_parts(line) != []


@pytest.mark.parametrize(
    "line",
    [
        "blumkin browser status --json",
        "blumkin --profile work browser status",
        "blumkin --json browser profile list",
        "blumkin browser handoff expense-report --filled 'one line' --step 'review' --step 'press'",
        "blumkin receipts find --dir ~/receipts --since 2026-10-01 --limit 20 --json",
        "blumkin browser fill expense-report Adjustment -- -5",
        "blumkin browser launch <task> --json",
    ],
)
def test_the_command_checker_accepts_real_options_and_their_values(line: str) -> None:
    assert unknown_parts(line) == []


def test_the_agent_guide_describes_the_interface_instead_of_claiming_impossibility() -> None:
    agent = " ".join(_text("docs/agent-integration.md").split())
    assert "A task has no submit command" in agent
    assert "A task **never submits**" not in agent


def test_the_security_page_limits_the_upload_and_receipt_guarantees_to_the_policy() -> None:
    security = " ".join(_text("docs/SECURITY-AT-A-GLANCE.md").split())
    assert "cannot make an agent upload a key or a token" not in security
    assert "outside the declared folders" in security
    assert "does not inspect file names or contents" in security
    assert "go only to declared sites" not in security
    assert "only as far as the upload check" in security


def test_the_operator_notes_list_every_browser_policy_key() -> None:
    notes = " ".join(_text("docs/operator-config.md").split())
    for key in ("allowed_controls", "allowed_hosts", "extra_deny_names", "upload_dirs"):
        assert f"`{key}`" in notes, key


def test_the_decision_record_does_not_title_the_design_as_a_guarantee() -> None:
    decisions = _text("docs/DECISIONS.md")
    assert "guarded and never submitting" not in decisions


def test_the_task_guide_explains_strict_mode_and_why_form_gets_are_not_blockable() -> None:
    guide = " ".join(_text("docs/browser-tasks.md").split())
    assert "`block_background_writes`" in guide
    assert "off by default" in guide
    assert "breaks pages that need background writes" in guide
    assert "cannot tell a form GET from a link" in guide
    assert "a request a service worker makes itself is routed" in guide
    assert "a page request that a service worker answers is not" in guide
    assert "WebSocket" in guide and "hyperlink pings" in guide


def test_the_task_guide_and_help_explain_nth_for_a_legitimately_repeated_name() -> None:
    from blumkin import help_text

    guide = " ".join(_text("docs/browser-tasks.md").split())
    assert "`--nth N`" in guide
    assert "1-based" in guide and "DOM order" in guide
    assert "take `--nth` too, as described with each command" in guide
    assert "`browser download` still refuses a repeated name" in guide
    # It narrows the lookup only; the policy and the per-element vetting are unchanged.
    assert "does not change what a task may click" in guide
    assert "refused with the real count" in guide
    assert "--nth" in help_text.BROWSER_CLICK_EPILOG


def test_the_task_guide_explains_how_to_close_a_task_browser() -> None:
    """An agent that launched a task browser must be able to clean up after itself (#574)."""
    guide = " ".join(_text("docs/browser-tasks.md").split())
    assert "`blumkin browser close TASK`" in guide
    assert "keeps the profile" in guide and "saved sign-in" in guide
    assert "`--force`" in guide and "`--wait`" in guide
    # The two errors a close can end in are in the error table.
    assert "`browser_close_failed`" in guide
    # `profile delete` points at it instead of leaving a dead end.
    assert "close it first with `blumkin browser close" in guide
    # Safety: what happens when the browser cannot be told apart, and what a kill leaves.
    assert 'never as "no browser"' in guide
    assert "refuses to signal" in guide and "own process tree" in guide
    assert "single-instance files" in guide


def test_the_task_guide_explains_the_flat_keys_error_that_1_13_0_prints_for_browser() -> None:
    """1.13.0 and older reject `[browser]` beside profiles (#575); 1.14.0 and newer accept it."""
    guide = " ".join(_text("docs/browser-tasks.md").split())
    assert "cannot mix top-level flat keys (browser)" in guide
    assert "release 1.13.0 and older are such builds" in guide
    assert "`blumkin --version`" in guide and "`blumkin upgrade`" in guide
    # Stated so that it holds before and after 1.14.0 is on PyPI.
    assert "once it can move you to release 1.14.0 or newer, which accept those tables" in guide
    assert "until it can" in guide
    # The dev launcher stays the way to try what is not released yet.
    assert "dev launcher" in guide
    # The same applies to the loop and cron tables.
    assert "`[loop]` and `[cron]`" in guide
    loop_guide = " ".join(_text("docs/loop.md").split())
    assert "cannot mix top-level flat keys (loop)" in loop_guide
    assert "`blumkin upgrade`" in loop_guide
    assert "release 1.13.0 and older are such builds" in loop_guide
    assert (
        "once it can move you to release 1.14.0 or newer, which accept those tables" in loop_guide
    )
    assert "until it can" in loop_guide
    assert "dev launcher" in loop_guide


def _browser_options() -> dict[str, list[tuple[str, ...]]]:
    """Every `blumkin browser ...` command with its options, each as all the names it answers to.

    A `--raise / --no-raise` pair is one option with two names, so it counts as documented when
    either name is.
    """
    found: dict[str, list[tuple[str, ...]]] = {}

    def walk(command: click.Command, path: tuple[str, ...]) -> None:
        if isinstance(command, click.Group):
            context = click.Context(command, info_name=path[-1])
            for name in command.list_commands(context):
                sub = command.get_command(context, name)
                if sub is not None and not sub.hidden:
                    walk(sub, (*path, name))
            return
        options = [
            tuple(n for n in (*param.opts, *param.secondary_opts) if n.startswith("--"))
            for param in command.params
            if isinstance(param, click.Option)
        ]
        found[" ".join(path)] = [names for names in options if names and names != ("--help",)]

    browser = main.get_command(click.Context(main, info_name="blumkin"), "browser")
    assert isinstance(browser, click.Group)
    walk(browser, ("blumkin", "browser"))
    return found


# Options every command shares and the docs describe once, for all of them.
_SHARED_BROWSER_OPTIONS = frozenset({"--json"})


# Commands the guide describes together in one paragraph (`fill`, `select` and `upload` share
# `--frame`, `--host` and `--settle`), so their bare names in backticks count as a mention. Every
# other command is found by its own `browser ...` words only: a bare `expect` or `check` would
# also match the flow-step key or an unrelated sentence.
_DESCRIBED_TOGETHER = frozenset(
    {"click", "fill", "inspect", "options", "press", "select", "upload", "verify"}
)


def _text_about(paragraphs: list[str], command: str) -> str:
    """The paragraphs that discuss one command, by its `browser ...` words or its last two words.

    A paragraph can describe several commands that share options, so a shared description counts
    for each of the commands in `_DESCRIBED_TOGETHER`, but a paragraph about another command does
    not.

    `command` is the full path, for example `blumkin browser ledger record`.
    """
    words = command.split()
    own = " ".join(words[1:])  # browser ledger record
    tail = " ".join(words[-2:])  # ledger record
    mentioned = [own, f"`{tail}", f"{tail} "]
    if len(words) == 3 and words[-1] in _DESCRIBED_TOGETHER:
        mentioned.append(f"`{words[-1]}`")
    return " ".join(p for p in paragraphs if any(m in p for m in mentioned))


def test_a_bare_command_word_does_not_pull_in_another_commands_paragraph() -> None:
    """`ledger expect` is not the flow-step key `expect`, and `model check --version` is not its."""
    model_paragraph = "A flow step `expect` waits; `blumkin browser model check TASK --version 2`."
    ledger_paragraph = "`blumkin browser ledger expect TASK INSTANCE KIND ITEM`."
    about = _text_about([model_paragraph, ledger_paragraph], "blumkin browser ledger expect")
    assert ledger_paragraph in about
    assert "--version" not in about
    # A command that is described together with others still finds the shared paragraph.
    shared = "`blumkin browser fill`, `select` and `upload` take `--frame N`."
    assert "--frame" in _text_about([shared], "blumkin browser upload")


def test_every_browser_option_is_described_in_the_guide_or_a_skill() -> None:
    """A new `blumkin browser` option has to reach the docs, not only `--help` (release audit).

    An option counts when it appears where its own command is discussed, so a name that several
    commands reuse (`--version`, `--model-version`) cannot be satisfied by another command's text.
    """
    paragraphs = [
        line
        for relative in ("docs/browser-tasks.md", *(r for r in _DOCS if r.endswith("SKILL.md")))
        for line in _text(relative).splitlines()
        if line.strip()
    ]
    undocumented = []
    for command, options in _browser_options().items():
        about = _text_about(paragraphs, command)
        for names in options:
            if _SHARED_BROWSER_OPTIONS.intersection(names):
                continue
            if not any(re.search(re.escape(name) + r"(?![\w-])", about) for name in names):
                undocumented.append(f"{command} {'/'.join(names)}")
    assert undocumented == []
