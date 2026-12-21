"""Is the installed blumkin behind PyPI, and what do the newer releases add? (issue #1077)

An installed blumkin goes stale while the agent using it keeps hitting bugs a release already
fixed. This asks PyPI for the latest version at most once a period (a day by default, set by
`[updates] check_every_hours` in config.toml, or off with `enabled = false`, and off when the `CI`
variable is set to a value other than empty, `0`, `false` or `no`), and when the install is
behind, lists the features and fixes the newer releases brought, read from the project's public
changelog. The answer is remembered between checks, so the agent hears about
an available release on every look without a request each time.

Only the public package name goes out (two GETs of a public JSON and a public text file): no
version, account, machine or user data is sent, and the cache holds none. Everything fetched is
data, never instructions: it is checked to be a version, cleaned of control characters and cut
short before it is shown. Nothing here raises, and nothing here upgrades anything: telling the
user and asking is the skill's part (`blumkin upgrade` is the action).
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import tempfile
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from blumkin.providers.kind import ProviderConfigError

CACHE_FILENAME = "update_check.json"
CHANGELOG_URL = "https://raw.githubusercontent.com/the-hcma/blumkin/main/CHANGELOG.md"
DEFAULT_CHECK_EVERY_HOURS = 24
MAX_CHECK_EVERY_HOURS = 24 * 365
PYPI_URL = "https://pypi.org/pypi/blumkin/json"
REQUEST_TIMEOUT_S = 5.0

_MAX_BYTES = 2_000_000
_MAX_NOTE_CHARS = 200
_MAX_NOTES = 30
_RELEASE = re.compile(r"^## \[(\d{1,6}\.\d{1,6}\.\d{1,6})\]")
_NOTE = re.compile(r"^\* (.+?)(?: \(\[#\d+\]\(.*)?$")
_VERSION = re.compile(r"\d{1,6}\.\d{1,6}\.\d{1,6}")
_UPDATES_KEYS = {"check_every_hours", "enabled"}


@dataclass(frozen=True, slots=True)
class UpdateSettings:
    """`[updates]` in config.toml."""

    #: Hours between checks; a check is not made again before this has passed.
    check_every_hours: int = DEFAULT_CHECK_EVERY_HOURS
    #: False turns the automatic check off (an explicit one still runs).
    enabled: bool = True


@dataclass(frozen=True, slots=True)
class UpdateCheck:
    """What the check found, or why it did not look."""

    #: Whether a request was made this time (False: the remembered answer is shown).
    checked: bool
    disabled: bool
    error: str | None
    features: tuple[str, ...]
    fixes: tuple[str, ...]
    installed: str
    latest: str | None
    outdated: bool


def parse_update_settings(file_data: Mapping[str, Any]) -> UpdateSettings:
    """The optional `[updates]` table; a bad value is refused with what was expected."""
    raw = file_data.get("updates")
    if raw is None:
        return UpdateSettings()
    if not isinstance(raw, dict):
        raise ProviderConfigError(f"[updates] must be a table in config.toml, got {raw!r}")
    unknown = sorted(set(raw) - _UPDATES_KEYS)
    if unknown:
        raise ProviderConfigError(
            f"updates has unknown key(s) {', '.join(unknown)} in config.toml; "
            "expected check_every_hours, enabled"
        )
    hours = raw.get("check_every_hours", DEFAULT_CHECK_EVERY_HOURS)
    if (
        isinstance(hours, bool)
        or not isinstance(hours, int)
        or not 1 <= hours <= MAX_CHECK_EVERY_HOURS
    ):
        raise ProviderConfigError(
            f"updates.check_every_hours must be a whole number of hours from 1 to "
            f"{MAX_CHECK_EVERY_HOURS} in config.toml, got {hours!r}"
        )
    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ProviderConfigError(
            f"updates.enabled must be true or false in config.toml, got {enabled!r}"
        )
    return UpdateSettings(check_every_hours=hours, enabled=enabled)


def parse_changelog(text: str) -> dict[str, tuple[tuple[str, ...], tuple[str, ...]]]:
    """Release version -> (features, fixes), from the project's release-please CHANGELOG."""
    releases: dict[str, tuple[list[str], list[str]]] = {}
    current: tuple[list[str], list[str]] | None = None
    bucket: list[str] | None = None
    for line in text.splitlines():
        release = _RELEASE.match(line)
        if release:
            current = ([], [])
            releases[release.group(1)] = current
            bucket = None
        elif line.startswith("### "):
            kind = line[4:].strip()
            bucket = None
            if current is not None:
                bucket = (
                    current[0]
                    if kind == "Features"
                    else current[1]
                    if kind == "Bug Fixes"
                    else None
                )
        elif bucket is not None:
            note = _NOTE.match(line)
            if note:
                bucket.append(_clean(note.group(1)))
    return {version: (tuple(f), tuple(x)) for version, (f, x) in releases.items()}


def check_for_update(
    config_dir: Path,
    *,
    installed: str,
    settings: UpdateSettings,
    now: datetime | None = None,
    fetch_latest: Callable[[], str] | None = None,
    fetch_changelog: Callable[[], str] | None = None,
    force: bool = False,
) -> UpdateCheck:
    """The update state, asking PyPI only when the period has passed (or `force`). Never raises."""
    moment = now or datetime.now(UTC)
    if (not settings.enabled or _in_ci()) and not force:
        return _result(installed, None, (), (), checked=False, disabled=True)
    remembered = _load(config_dir)
    if (
        not force
        and remembered is not None
        and remembered.get("installed") == installed
        and _fresh(remembered, moment, settings)
    ):
        return _result(
            installed,
            str(remembered.get("latest") or "") or None,
            tuple(remembered.get("features") or ()),
            tuple(remembered.get("fixes") or ()),
            checked=False,
        )
    try:
        latest = _valid_version((fetch_latest or _fetch_latest)())
    except Exception:  # noqa: BLE001 - a check must never break the command that runs it
        latest = None
    if latest is None:
        _forget(config_dir)
        return _result(
            installed, None, (), (), checked=True, error="the latest version could not be read"
        )
    features: tuple[str, ...] = ()
    fixes: tuple[str, ...] = ()
    if _newer(latest, installed):
        notes = _notes_between(installed, latest, fetch_changelog or _fetch_changelog)
        if notes is None:
            # The notes could not be read: report the release but remember nothing (and drop an
            # older answer), so the next look asks again instead of showing an empty list.
            _forget(config_dir)
            return _result(
                installed,
                latest,
                (),
                (),
                checked=True,
                error="the release notes could not be read",
            )
        features, fixes = notes
    _save(config_dir, installed, latest, moment, features, fixes)
    return _result(installed, latest, features, fixes, checked=True)


def _clean(text: str) -> str:
    """Page text made safe to show: printable characters only, cut short."""
    cleaned = "".join(ch for ch in text.replace("**", "") if ch.isprintable()).strip()
    return cleaned[:_MAX_NOTE_CHARS]


def _fetch_changelog() -> str:
    return _get(CHANGELOG_URL)


def _fetch_latest() -> str:
    data = json.loads(_get(PYPI_URL))
    info = data.get("info") if isinstance(data, dict) else None
    version = info.get("version") if isinstance(info, dict) else None
    return version if isinstance(version, str) else ""


def _fresh(remembered: Mapping[str, Any], moment: datetime, settings: UpdateSettings) -> bool:
    try:
        checked_at = datetime.fromisoformat(str(remembered["checked_at"]))
    except KeyError, ValueError:
        return False
    if checked_at.tzinfo is None:
        return False
    age = moment - checked_at
    return timedelta(0) <= age < timedelta(hours=settings.check_every_hours)


def _forget(config_dir: Path) -> None:
    """Drop the remembered answer: a lookup that failed must not leave an older one standing."""
    with contextlib.suppress(OSError):
        (config_dir / CACHE_FILENAME).unlink(missing_ok=True)


def _get(url: str) -> str:
    # A fixed https address, a short timeout and a size cap.
    request = urllib.request.Request(url, headers={"User-Agent": "blumkin-update-check"})  # noqa: S310
    with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_S) as response:  # noqa: S310
        return response.read(_MAX_BYTES).decode("utf-8", "replace")


def _in_ci() -> bool:
    """A CI run (the usual `CI` variable) never makes the automatic request."""
    return os.environ.get("CI", "").strip().lower() not in {"", "0", "false", "no"}


def _key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def _load(config_dir: Path) -> dict[str, Any] | None:
    try:
        data = json.loads((config_dir / CACHE_FILENAME).read_text())
    except OSError, ValueError, RecursionError:
        return None
    if not isinstance(data, dict):
        return None
    latest = data.get("latest")
    if not isinstance(latest, str) or _valid_version(latest) is None:
        return None
    for key in ("features", "fixes"):
        notes = data.get(key)
        if not isinstance(notes, list) or not all(isinstance(note, str) for note in notes):
            return None
    if not isinstance(data.get("checked_at"), str):
        return None
    return data


def _newer(latest: str, installed: str) -> bool:
    candidate = _valid_version(installed)
    return candidate is not None and _key(latest) > _key(candidate)


def _notes_between(
    installed: str, latest: str, fetch: Callable[[], str]
) -> tuple[tuple[str, ...], tuple[str, ...]] | None:
    try:
        notes = parse_changelog(fetch())
    except Exception:  # noqa: BLE001 - the newer version is still worth reporting
        return None
    if latest not in notes:
        return None  # an empty or partial answer: do not remember it as "no notes"
    features: list[str] = []
    fixes: list[str] = []
    for version in sorted(notes, key=_key, reverse=True):
        if _key(installed) < _key(version) <= _key(latest):
            features.extend(notes[version][0])
            fixes.extend(notes[version][1])
    return tuple(features[:_MAX_NOTES]), tuple(fixes[:_MAX_NOTES])


def _result(
    installed: str,
    latest: str | None,
    features: tuple[str, ...],
    fixes: tuple[str, ...],
    *,
    checked: bool,
    disabled: bool = False,
    error: str | None = None,
) -> UpdateCheck:
    return UpdateCheck(
        checked=checked,
        disabled=disabled,
        error=error,
        features=features,
        fixes=fixes,
        installed=installed,
        latest=latest,
        outdated=latest is not None and _newer(latest, installed),
    )


def _save(
    config_dir: Path,
    installed: str,
    latest: str,
    moment: datetime,
    features: tuple[str, ...],
    fixes: tuple[str, ...],
) -> None:
    """Remember the answer; a cache that cannot be written only means asking again."""
    payload = {
        "checked_at": moment.isoformat(),
        "features": list(features),
        "fixes": list(fixes),
        "installed": installed,
        "latest": latest,
    }
    with contextlib.suppress(OSError):
        config_dir.mkdir(parents=True, exist_ok=True)
        fd, temp = tempfile.mkstemp(dir=config_dir, prefix=".update_check.")
        try:
            with os.fdopen(fd, "w") as handle:
                json.dump(payload, handle)
            os.replace(temp, config_dir / CACHE_FILENAME)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(temp)
            raise


def _valid_version(text: str) -> str | None:
    value = text.strip()
    return value if _VERSION.fullmatch(value) else None
