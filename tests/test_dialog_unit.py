"""The shared confirmation dialogs (issue #1028): layout, colour rules, the yes/no answer."""

from __future__ import annotations

import io
from collections.abc import Callable

import pytest

from blumkin import dialog


class _Stream(io.StringIO):
    def __init__(self, tty: bool) -> None:
        super().__init__()
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty


def _script(*answers: str) -> tuple[list[str], list[str], Callable[[str], str]]:
    prompts: list[str] = []
    queue = list(answers)

    def ask(prompt: str) -> str:
        prompts.append(prompt)
        if not queue:
            raise EOFError
        return queue.pop(0)

    return prompts, queue, ask


@pytest.mark.parametrize(
    ("answer", "default", "expected"),
    [
        ("", False, False),
        ("", True, True),
        ("y", False, True),
        ("Y", False, True),
        ("yes", False, True),
        (" YES ", False, True),
        ("n", True, False),
        ("No", True, False),
        ("nope", True, None),
        ("yep", False, None),
        ("1", True, None),
    ],
)
def test_parse_yes_no_takes_enter_for_the_default_and_rejects_junk(
    answer: str, default: bool, expected: bool | None
) -> None:
    assert dialog.parse_yes_no(answer, default=default) is expected


def test_the_prompt_marks_the_default_with_a_capital_letter() -> None:
    assert dialog.yes_no_hint(default=False) == "[y/N]"
    assert dialog.yes_no_hint(default=True) == "[Y/n]"


def test_confirm_defaults_to_the_safe_answer_on_enter() -> None:
    prompts, _, ask = _script("")

    assert dialog.confirm(ask, "Create this item?", enabled=False) is False
    assert prompts == ["Create this item? [y/N]: "]


@pytest.mark.parametrize(("answer", "expected"), [("y", True), ("yes", True), ("n", False)])
def test_confirm_reads_yes_and_no(answer: str, expected: bool) -> None:
    _, _, ask = _script(answer)

    assert dialog.confirm(ask, "Go?", enabled=False) is expected


def test_confirm_asks_again_on_junk_then_gives_up_as_no() -> None:
    prompts, _, ask = _script("maybe", "what", "huh")

    assert dialog.confirm(ask, "Go?", default=True, enabled=False) is False
    assert len(prompts) == 3
    assert prompts[1].startswith("Please answer y or n")


def test_confirm_takes_a_good_answer_after_junk() -> None:
    _, _, ask = _script("maybe", "y")

    assert dialog.confirm(ask, "Go?", enabled=False) is True


@pytest.mark.parametrize("default", [True, False])
def test_end_of_input_is_no_whatever_the_default(default: bool) -> None:
    _, _, ask = _script()

    assert dialog.confirm(ask, "Go?", default=default, enabled=False) is False


def test_a_typed_confirmation_needs_exactly_the_word() -> None:
    _, _, ask = _script("anyone")
    assert dialog.confirm_typed(ask, "anyone", "Type anyone to confirm", enabled=False)
    for wrong in ("", "any", "ANYONE ", "anyone please", "yes"):
        _, _, ask = _script(wrong)
        assert not dialog.confirm_typed(ask, "anyone", "Type anyone to confirm", enabled=False)


def test_a_typed_confirmation_can_ignore_case_and_end_of_input_is_no() -> None:
    _, _, ask = _script("Alex@Example.com")
    assert dialog.confirm_typed(
        ask, "alex@example.com", "Type the email", casefold=True, enabled=False
    )
    _, _, ask = _script()
    assert not dialog.confirm_typed(ask, "x", "Type x", enabled=False)


def test_a_summary_aligns_the_labels_and_keeps_plain_text_readable() -> None:
    lines = dialog.summary_lines(
        "About to create a NEW 1Password item",
        [("vault", "blumkin-test"), ("title", "x"), ("category", "password")],
        enabled=False,
    )

    assert lines == [
        "About to create a NEW 1Password item",
        "  vault:    blumkin-test",
        "  title:    x",
        "  category: password",
    ]


def test_a_summary_marks_a_risky_row_with_words_even_without_colour() -> None:
    lines = dialog.summary_lines(
        "About to share",
        [("recipients", "ANYONE who has the link", "danger")],
        tone="danger",
        enabled=False,
    )

    assert lines[1] == "  recipients: ANYONE who has the link"


def test_colour_is_added_only_when_enabled() -> None:
    plain = dialog.paint("hi", "bold", enabled=False)
    coloured = dialog.paint("hi", "bold", "red", enabled=True)

    assert plain == "hi"
    assert coloured.startswith("\x1b[") and coloured.endswith("\x1b[0m") and "hi" in coloured
    assert dialog.paint("hi", enabled=True) == "hi"


def test_colour_rules_follow_the_terminal_and_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ("NO_COLOR", "BLUMKIN_COLOR", "TERM"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")

    assert dialog.color_enabled(_Stream(True)) is True
    assert dialog.color_enabled(_Stream(False)) is False  # not a terminal
    monkeypatch.setenv("NO_COLOR", "1")
    assert dialog.color_enabled(_Stream(True)) is False
    monkeypatch.delenv("NO_COLOR")
    monkeypatch.setenv("TERM", "dumb")
    assert dialog.color_enabled(_Stream(True)) is False
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.setenv("BLUMKIN_COLOR", "never")
    assert dialog.color_enabled(_Stream(True)) is False
    monkeypatch.setenv("BLUMKIN_COLOR", "always")
    assert dialog.color_enabled(_Stream(False)) is True


def test_a_coloured_prompt_still_ends_with_the_plain_hint_text() -> None:
    prompts, _, ask = _script("y")

    dialog.confirm(ask, "Go?", enabled=True)

    assert "Go?" in prompts[0]
    assert dialog.strip_ansi(prompts[0]) == "Go? [y/N]: "


def test_text_from_a_remote_name_cannot_inject_escape_sequences() -> None:
    lines = dialog.summary_lines("t", [("item", "evil\x1b[2Jname")], enabled=False)

    assert "\x1b" not in "".join(lines)


@pytest.mark.parametrize(
    ("typed", "default", "expected"),
    [("", False, False), ("", True, True), ("y", False, True), ("no", True, False)],
)
def test_the_cli_helper_asks_through_click_with_the_marked_default(
    monkeypatch: pytest.MonkeyPatch, typed: str, default: bool, expected: bool
) -> None:
    import click

    from blumkin import cli

    seen: list[str] = []

    def prompt(text: str, **_: object) -> str:
        seen.append(text)
        return typed

    monkeypatch.setattr(click, "prompt", prompt)

    assert cli._ask_yes_no("Proceed?", default=default) is expected
    assert dialog.strip_ansi(seen[0]) == f"Proceed? {dialog.yes_no_hint(default=default)}: "


def test_the_cli_helper_lets_an_aborted_prompt_abort_the_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ctrl+C at a question must not read as "no" and carry on to the next step."""
    import click

    from blumkin import cli

    def prompt(text: str, **_: object) -> str:
        raise click.Abort

    monkeypatch.setattr(click, "prompt", prompt)

    with pytest.raises(click.Abort):
        cli._ask_yes_no("Proceed?", default=True)


@pytest.mark.parametrize(("err", "tty_stream"), [(False, "stdout"), (True, "stderr")])
def test_the_cli_helper_colours_by_the_stream_the_prompt_goes_to(
    monkeypatch: pytest.MonkeyPatch, err: bool, tty_stream: str
) -> None:
    import sys

    import click

    from blumkin import cli

    for name in ("NO_COLOR", "BLUMKIN_COLOR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.setattr(sys, "stdout", _Stream(tty_stream == "stdout"))
    monkeypatch.setattr(sys, "stderr", _Stream(tty_stream == "stderr"))
    seen: list[str] = []

    def prompt(text: str, **_: object) -> str:
        seen.append(text)
        return "n"

    monkeypatch.setattr(click, "prompt", prompt)

    cli._ask_yes_no("Go?", err=err)  # the stream it writes to is the terminal: colour
    assert "\x1b[" in seen[0]
    seen.clear()
    cli._ask_yes_no("Go?", err=not err)  # the other stream is not a terminal: plain
    assert "\x1b[" not in seen[0]


@pytest.mark.parametrize("name", ["a\rb", "a\nb", "a\tb", "a\r\n  b", "a\x00b", "a\x1b[2Jb"])
def test_a_remote_name_stays_on_one_row_whatever_control_characters_it_holds(name: str) -> None:
    lines = dialog.summary_lines(name, [(name, name), ("other", "x")], enabled=False)

    assert len(lines) == 3
    assert all(not any(c in line for c in "\r\n\t\x1b\x00") for line in lines)
    assert lines[1].split(": ", 1)[0].strip().startswith("a")


def test_line_breaks_become_one_space_other_controls_are_removed_and_spacing_is_kept() -> None:
    rows = dialog.summary_lines(
        "t",
        [("k", "a\r\n\tb"), ("k2", "a\x00b\x1bc"), ("k3", "Q3  report.xlsx"), ("k4", " draft")],
        enabled=False,
    )

    assert rows[1].endswith("a b")
    assert rows[2].endswith("abc")
    assert rows[3].endswith(": Q3  report.xlsx")  # two spaces typed on purpose stay two
    assert rows[4].endswith(":  draft")  # a leading space stays


def test_the_value_column_is_sized_by_the_labels_as_shown_not_as_received() -> None:
    long_raw = "ab\r\n\r\n\r\n\r\ncd"  # 12 characters received, "ab cd" (5) shown
    rows = dialog.summary_lines(
        "t", [(long_raw, "one"), ("xy", "two"), ("abc", "three")], enabled=False
    )

    columns = {line.index(value) for line, value in zip(rows[1:], ("one", "two", "three"))}
    # two spaces of indent, the longest shown label (5), the colon and one space
    assert columns == {2 + 5 + 1 + 1}, rows


_PROVIDERS = ("microsoft", "google")


def test_choose_takes_the_default_on_enter_and_shows_the_choices() -> None:
    seen, _, ask = _script("")

    assert dialog.choose(ask, "Provider?", _PROVIDERS, default="microsoft", enabled=False) == (
        "microsoft"
    )
    assert seen == ["Provider? (microsoft/google) [microsoft]: "]


@pytest.mark.parametrize(
    ("answer", "expected"),
    [("google", "google"), ("GOOGLE", "google"), ("g", "google"), (" m ", "microsoft")],
)
def test_choose_matches_without_case_and_by_unique_prefix(answer: str, expected: str) -> None:
    _, _, ask = _script(answer)

    assert dialog.choose(ask, "Provider?", _PROVIDERS, default="microsoft", enabled=False) == (
        expected
    )


def test_choose_asks_again_on_junk_then_gives_up() -> None:
    seen, _, ask = _script("x", "y", "z")

    assert dialog.choose(ask, "Provider?", _PROVIDERS, default="microsoft", enabled=False) is None
    assert len(seen) == dialog.YES_NO_ATTEMPTS
    assert seen[1].startswith("Please pick one of microsoft/google")


def test_choose_takes_a_good_answer_after_junk() -> None:
    _, _, ask = _script("x", "google")

    assert dialog.choose(ask, "Provider?", _PROVIDERS, default="microsoft", enabled=False) == (
        "google"
    )


def test_choose_treats_an_ambiguous_prefix_as_junk() -> None:
    _, _, ask = _script("us", "")

    assert dialog.choose(ask, "Scope?", ("user", "usage"), default="user", enabled=False) == "user"


def test_choose_end_of_input_is_none_and_a_bad_default_is_a_bug() -> None:
    def eof(prompt: str) -> str:
        raise EOFError

    assert dialog.choose(eof, "Provider?", _PROVIDERS, default="microsoft", enabled=False) is None
    with pytest.raises(ValueError):
        dialog.choose(eof, "Provider?", _PROVIDERS, default="other", enabled=False)


def test_choose_marks_the_default_in_colour_and_keeps_the_text_readable() -> None:
    seen, _, ask = _script("")

    dialog.choose(ask, "Provider?", _PROVIDERS, default="microsoft", enabled=True)

    assert "\x1b[" in seen[0]
    assert dialog.strip_ansi(seen[0]) == "Provider? (microsoft/google) [microsoft]: "


def test_the_cli_choice_helper_takes_a_prefix_and_the_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import click

    from blumkin import cli

    answers = iter(["g", ""])
    seen: list[str] = []

    def prompt(text: str, **_: object) -> str:
        seen.append(text)
        return next(answers)

    monkeypatch.setattr(click, "prompt", prompt)
    kind = click.Choice(["microsoft", "google"])

    assert cli._prompt_choice("Provider?", type=kind, default="microsoft") == "google"
    assert cli._prompt_choice("Provider?", type=kind, default="microsoft") == "microsoft"
    assert dialog.strip_ansi(seen[0]) == "Provider? (microsoft/google) [microsoft]: "


def test_the_cli_choice_helper_gives_none_after_three_wrong_answers_and_aborts_on_ctrl_c(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import click

    from blumkin import cli

    monkeypatch.setattr(click, "prompt", lambda *a, **k: "nope")
    assert cli._ask_choice("Scope?", ["user", "project"], default="user") is None
    assert cli._refused_choice("Account type", ["personal", "work"]) == (
        "No valid answer to 'Account type': pick one of personal, work."
    )
    assert cli._refused_choice("Scope?", ["user"]).startswith("No valid answer to 'Scope':")

    def interrupt(*args: object, **kwargs: object) -> str:
        raise click.Abort

    monkeypatch.setattr(click, "prompt", interrupt)
    with pytest.raises(click.Abort):
        cli._ask_choice("Scope?", ["user", "project"], default="user")


def test_wrong_answers_to_the_mcp_scope_use_the_json_error_not_a_bare_usage_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:

    import click
    from click.testing import CliRunner

    from blumkin import cli

    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setattr(cli, "_stdio_is_tty", lambda: True)
    monkeypatch.setattr(click, "prompt", lambda *a, **k: "nope")

    result = CliRunner().invoke(cli.main, ["mcp", "install", "--client", "claude"], input="")

    assert result.exit_code == cli.EXIT_USAGE, result.output
    assert "No valid answer to 'Scope'" in result.output
    assert "Usage:" not in result.output
