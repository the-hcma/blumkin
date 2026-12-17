"""One look and one set of rules for every confirmation blumkin asks for (issue #1028).

A summary block says what is about to happen (a title, then aligned `label: value` rows). A
yes/no question shows its default, `[y/N]` or `[Y/n]`, takes a bare Enter as that default, and
reads end of input as no. A typed confirmation, for the steps that cannot be undone, says exactly
what to type. Colour carries meaning (bold for the action, cyan for what changes, yellow for a
warning, red for something public or destructive, green for success) and is only ever added
on top of text that is readable without it: it is off under `NO_COLOR`, `TERM=dumb`, when the
stream is not a terminal, and when `BLUMKIN_COLOR=never` (`always` forces it on).

The functions take the prompt callable (`ask(prompt) -> str`) and write text, so they work for
the secret prompts (`Tty`), `click` and the tests alike, and none of them reads or prints a
secret value.
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Callable, Sequence
from typing import TextIO

from blumkin.output import sanitize_terminal

#: The tones of a summary: what is about to change, a warning, and something public or destructive.
TONES = ("change", "danger", "warn")
#: How many times a muddled answer is asked again before it counts as no.
YES_NO_ATTEMPTS = 3

Row = tuple[str, str] | tuple[str, str, str]

_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_CODES = {
    "bold": "1",
    "cyan": "36",
    "dim": "2",
    "green": "32",
    "red": "31",
    "yellow": "33",
}
_TONE_COLOUR = {"change": "cyan", "danger": "red", "warn": "yellow"}


def choose(
    ask: Callable[[str], str],
    question: str,
    choices: Sequence[str],
    *,
    default: str,
    enabled: bool | None = None,
) -> str | None:
    """Ask for one of `choices`; Enter takes `default`, end of input or no valid answer is None.

    The choices are listed with the default in bold, as `(microsoft/google)
    [microsoft]`. An answer is matched without regard to case, and an unambiguous prefix is
    enough (`g` for `google`). A muddled answer is asked again (`YES_NO_ATTEMPTS` times in all).
    """
    if default not in choices:
        raise ValueError(f"default {default!r} is not one of {list(choices)}")
    on = color_enabled() if enabled is None else enabled
    options = "/".join(choices)
    hint = f"({options}) [{paint(default, 'bold', 'green', enabled=on)}]"
    prompt = f"{paint(question, 'bold', enabled=on)} {hint}: "
    for attempt in range(YES_NO_ATTEMPTS):
        try:
            answer = ask(prompt if attempt == 0 else f"Please pick one of {options} {hint}: ")
        except EOFError:
            return None
        matched = _match_choice(answer, choices, default)
        if matched is not None:
            return matched
    return None


def color_enabled(stream: TextIO | None = None) -> bool:
    """Whether colour may be used on `stream` (stderr, where the prompts go, by default)."""
    mode = os.environ.get("BLUMKIN_COLOR", "auto").strip().lower()
    if mode == "always":
        return True
    if mode == "never" or os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("TERM", "").strip().lower() == "dumb":
        return False
    target = stream if stream is not None else sys.stderr
    try:
        return bool(target.isatty())
    except AttributeError, ValueError:
        return False


def confirm(
    ask: Callable[[str], str],
    question: str,
    *,
    default: bool = False,
    enabled: bool | None = None,
) -> bool:
    """Ask a yes/no question and return the answer; Enter takes `default`, end of input is no.

    The default should be no for anything that writes, publishes or deletes. A muddled answer is
    asked again (`YES_NO_ATTEMPTS` times in all) and then counts as no.
    """
    on = color_enabled() if enabled is None else enabled
    hint = yes_no_hint(default=default)
    if on:
        hint = _emphasise_default(hint, default)
    prompt = f"{paint(question, 'bold', enabled=on)} {hint}: "
    for attempt in range(YES_NO_ATTEMPTS):
        try:
            answer = ask(prompt if attempt == 0 else f"Please answer y or n {hint}: ")
        except EOFError:
            return False
        parsed = parse_yes_no(answer, default=default)
        if parsed is not None:
            return parsed
    return False


def confirm_typed(
    ask: Callable[[str], str],
    expected: str,
    prompt: str,
    *,
    casefold: bool = False,
    enabled: bool | None = None,
) -> bool:
    """Whether the person typed `expected` back (`prompt` says what to type); else no."""
    on = color_enabled() if enabled is None else enabled
    try:
        typed = ask(f"{paint(prompt, 'bold', enabled=on)}: ").strip()
    except EOFError:
        return False
    if casefold:
        return typed.casefold() == expected.casefold()
    return typed == expected


def paint(text: str, *styles: str, enabled: bool | None = None) -> str:
    """`text` in the named styles (`bold`, `dim`, `red`, ...), or unchanged when colour is off."""
    on = color_enabled() if enabled is None else enabled
    codes = [_CODES[style] for style in styles if style in _CODES]
    if not on or not codes:
        return text
    return f"\x1b[{';'.join(codes)}m{text}\x1b[0m"


def parse_yes_no(answer: str, *, default: bool) -> bool | None:
    """True for y or yes, False for n or no, `default` for nothing, None for anything else."""
    word = answer.strip().lower()
    if not word:
        return default
    if word in {"y", "yes"}:
        return True
    if word in {"n", "no"}:
        return False
    return None


def strip_ansi(text: str) -> str:
    """`text` without colour codes."""
    return _ANSI.sub("", text)


def summary_lines(
    title: str,
    rows: Sequence[Row],
    *,
    tone: str = "change",
    enabled: bool | None = None,
) -> list[str]:
    """A title and aligned `label: value` rows, for the line writer of a prompt.

    A row may carry its own tone (`warn` or `danger`) to colour the value. Labels and values
    are cleaned of control characters first: a name from the account is data, not a terminal
    command.
    """
    on = color_enabled() if enabled is None else enabled
    colour = _TONE_COLOUR.get(tone, "cyan")
    cleaned = [(_one_line(row[0]), _one_line(row[1])) for row in rows]
    width = max((len(label) for label, _ in cleaned), default=0) + 1  # the labels as shown
    lines = [paint(_one_line(title), "bold", colour, enabled=on)]
    for row, (label, value) in zip(rows, cleaned, strict=True):
        if len(row) > 2 and row[2] in _TONE_COLOUR:
            value = paint(value, "bold", _TONE_COLOUR[row[2]], enabled=on)
        lines.append(
            f"  {paint(label + ':', 'dim', enabled=on)}{' ' * (width - len(label))}{value}"
        )
    return lines


def yes_no_hint(*, default: bool) -> str:
    """`[Y/n]` when yes is the default, `[y/N]` when no is."""
    return "[Y/n]" if default else "[y/N]"


def _emphasise_default(hint: str, default: bool) -> str:
    letter = "Y" if default else "N"
    return hint.replace(letter, paint(letter, "bold", "green" if default else "red", enabled=True))


def _match_choice(answer: str, choices: Sequence[str], default: str) -> str | None:
    """The choice `answer` names: blank is the default, else an exact or unique-prefix match."""
    typed = _one_line(answer).strip().casefold()
    if not typed:
        return default
    for choice in choices:
        if choice.casefold() == typed:
            return choice
    starting = [choice for choice in choices if choice.casefold().startswith(typed)]
    return starting[0] if len(starting) == 1 else None


def _one_line(text: str) -> str:
    """`text` as one printable line: other control characters are removed, and each run of tabs,
    carriage returns, line breaks and Unicode line or paragraph separators becomes one space.

    A remote name may hold a carriage return (overwrites the row shown) or a newline (adds a row
    that was never asked for); neither may change what a confirmation says. Ordinary spacing is
    kept as it is (`Q3  report.xlsx` stays two spaces), so the name shown is the name that exists.
    """
    return re.sub(r"[\t\r\n\u2028\u2029]+", " ", sanitize_terminal(text))
