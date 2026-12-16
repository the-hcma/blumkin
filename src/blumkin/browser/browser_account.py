"""The account a task's browser profile is signed in to, read from the profile itself (#1009).

Oracle Fusion saved unreliably in a profile whose browser (Edge or Chrome) was not signed in to
the work account, although the web page was (issue #873). The browser records the accounts it is
signed in to in `Default/Preferences` under `account_info`; this reads only the addresses from
there, never a token or any other field, and never writes. The file is read on every `launch`
and `status` (to show the accounts) and by the `require_browser_account` checks. Seen on Edge:
signing in on a website alone left `account_info` empty. Chrome may also list a Google account
that was signed in on the web only, so for Chrome a match is weaker.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from blumkin.browser.profiles import BrowserProfileError
from blumkin.config import ACCOUNT_ADDRESS_SYNTAX


class BrowserAccountError(BrowserProfileError):
    """The task's browser profile is not signed in to the account the task requires."""


def browser_accounts(profile_dir: Path) -> tuple[str, ...]:
    """The addresses the browser profile in `profile_dir` is signed in to, in file order.

    A missing, unreadable or corrupt file, or an entry without a well-formed address, gives
    nothing for it: no account is not an error here. Only the `email` text of each entry is
    returned.
    """
    try:
        data = json.loads((profile_dir / "Default" / "Preferences").read_text(encoding="utf-8"))
    except OSError, ValueError:
        return ()
    entries = data.get("account_info") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return ()
    found: list[str] = []
    for entry in entries:
        email = entry.get("email") if isinstance(entry, dict) else None
        # Only a well-formed address is kept: the value is printed in messages and warnings, and
        # the file is the browser's, so a crafted value must not reach a terminal.
        if isinstance(email, str) and ACCOUNT_ADDRESS_SYNTAX.fullmatch(email.strip()):
            found.append(email.strip())
    return tuple(found)


def require_browser_account(profile_dir: Path, task: str, required: str) -> None:
    """Raise `BrowserAccountError` unless the profile is signed in to `required` (any case).

    An empty `required` means the task does not ask for it and nothing is read.
    """
    if not required:
        return
    accounts = browser_accounts(profile_dir)
    if any(account.casefold() == required.casefold() for account in accounts):
        return
    signed = ", ".join(accounts) if accounts else "none"
    raise BrowserAccountError(
        f"Expected the browser profile of task {task!r} to be signed in to {required} "
        f"(require_browser_account), got {signed}: sign the browser in first (the profile "
        f"icon in its window, Sign in, {required}, MFA; signing in on the web page alone is not "
        "the browser's own sign-in), then run the command again"
    )


def require_task_signed_in(config: Any, task: str, profile: Any) -> None:
    """Apply the task's `require_browser_account`, if set, to the folder of `profile` (#1009).

    Called by the commands that drive the task's page, right after the profile is loaded and
    before anything is attached, on the very folder that is then attached. `launch`, `status`,
    `sign-in`, `where`, `clear-cache` and `reset-session` never call it: they are how the browser
    is signed in, diagnosed and recovered.
    """
    declared = config.browser.tasks.get(task)
    if declared is not None and declared.require_browser_account:
        require_browser_account(profile.path, task, declared.require_browser_account)
