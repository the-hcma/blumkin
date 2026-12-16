"""Guided install of the blumkin MCP server into agent CLIs.

``blumkin mcp install`` detects Claude Code, GitHub Copilot CLI, and Grok, then
registers ``blumkin mcp serve`` with each - through the client's own ``mcp add``
command where it has one (Claude, Grok, Copilot at user scope), or a direct merge into
its JSON config (Copilot at project scope).

Idempotent: an entry that already matches the requested shape is left untouched
(``unchanged``); one that differs is rewritten (``update``); a missing one is
created (``add``). Nothing here prompts - the CLI layer drives confirmation and
passes a ready plan to :func:`apply_plan`.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from blumkin.version import running_command_path

Scope = Literal["user", "project"]
Action = Literal["add", "update", "unchanged"]

CLIENTS: tuple[str, ...] = ("claude", "copilot", "grok")
# Grok admits a tool only when its name is ASCII letters, digits, underscores and hyphens, and
# skips a dotted id (`mail.inbox`) one tool at a time. Its entry starts the server with this
# flag, so Grok sees `mail_inbox` while every other client keeps the dotted ids.
GROK_TOOL_NAMES_ARGS = ("--tool-names", "underscore")
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_LABELS = {
    "claude": "Claude Code",
    "copilot": "GitHub Copilot CLI",
    "grok": "Grok",
}
_SUBPROCESS_TIMEOUT = 30


class McpInstallError(RuntimeError):
    """A client command or config write failed. Carries an operator-facing hint."""

    def __init__(self, message: str, *, hint: str | None = None) -> None:
        super().__init__(message)
        self.hint = hint


@dataclass(frozen=True)
class ServeSpec:
    """The ``blumkin mcp serve`` flavour to register."""

    profile: str | None = None
    read_only: bool = False
    only: tuple[str, ...] = ()
    tool_mode: str = "flat"

    def args(self) -> list[str]:
        out = ["mcp", "serve"]
        if self.profile:
            out += ["--profile", self.profile]
        if self.read_only:
            out.append("--read-only")
        for prefix in self.only:
            out += ["--only", prefix]
        if self.tool_mode != "flat":
            out += ["--tool-mode", self.tool_mode]
        return out


@dataclass
class ClientPlan:
    client: str
    label: str
    scope: Scope
    detected: bool
    via: Literal["cli", "file"]
    config_path: Path | None
    current: dict[str, Any] | None
    desired: dict[str, Any]
    action: Action

    @property
    def target(self) -> str:
        """Where the change lands, for display."""
        if self.via == "cli":
            return f"{self.client} mcp add (scope: {self.scope})"
        return str(self.config_path)


# --------------------------------------------------------------------------- detection


def detect(clients: tuple[str, ...] = CLIENTS) -> set[str]:
    """Which of ``clients`` look installed on this machine."""
    found: set[str] = set()
    if shutil.which("claude"):
        found.add("claude")
    if shutil.which("copilot"):
        found.add("copilot")
    if shutil.which("grok"):
        found.add("grok")
    return {c for c in clients if c in found}


def dev_launcher() -> str | None:
    """The dev launcher's path when this process was started by it, else None."""
    if os.environ.get("BLUMKIN_DEV") != "1":
        return None
    launcher = os.environ.get("BLUMKIN_DEV_LAUNCHER", "").strip()
    return launcher if launcher and Path(launcher).is_file() else None


def launcher_worktree_warning(launcher: str | None) -> str | None:
    """A warning when the registered dev launcher lives in a linked git worktree, else None.

    Worktrees are short-lived (one per stack, removed once it merges), so an entry that points
    into one stops working then, and a project-scope entry carries this machine-specific
    absolute path into a file that is normally committed (issue #565).
    """
    if launcher is None:
        return None
    try:
        resolved = Path(launcher).resolve()
    except OSError:
        return None
    for folder in resolved.parents:
        marker = folder / ".git"
        if marker.is_file():
            if not _is_linked_worktree_marker(marker):
                return None
            return (
                f"the dev launcher lives in a linked git worktree ({folder}); this registration "
                "stops working when that worktree is removed, and a project-scope entry carries "
                "this machine-specific path. Register from the primary checkout to keep it."
            )
        if marker.exists():
            return None
    return None


def _is_linked_worktree_marker(marker: Path) -> bool:
    """Whether a `.git` file belongs to a linked worktree, judged by git's own metadata.

    Its `gitdir:` points at a per-worktree folder in the main repository, and that folder holds
    a `commondir` file. A submodule or a `--separate-git-dir` clone has a `.git` file too, but
    its git directory has no `commondir`, whatever the folder is called. A relative `gitdir:`
    resolves from the `.git` file's own folder.
    """
    try:
        text = marker.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    for line in text.splitlines():
        key, _, value = line.partition(":")
        if key.strip() == "gitdir" and value.strip():
            gitdir = Path(value.strip())
            if not gitdir.is_absolute():
                gitdir = marker.parent / gitdir
            return (gitdir / "commondir").is_file()
    return False


def _canonical(command: str) -> Path | None:
    """The real executable a registered ``command`` points at, or ``None``."""
    located = command if os.path.isabs(command) else shutil.which(command)
    if not located:
        return None
    try:
        return Path(located).resolve()
    except OSError:
        return None


def command_is_current(registered: str, binary: str) -> bool:
    """Does a registered ``command`` still resolve to *this* blumkin?

    Compares canonical executable paths, so a dead `/old/venv/bin/blumkin` (or a
    bare `blumkin` no longer on PATH) is reported stale even though the basename
    matches.
    """
    if registered == binary:
        return True
    reg, want = _canonical(registered), _canonical(binary)
    return reg is not None and reg == want


def resolve_binary() -> tuple[str, bool]:
    """``(command-to-register, is_on_PATH)``.

    A dev run (``scripts/dev/blumkin``) registers that launcher, so the client runs this
    checkout with the dev marker even when a released ``blumkin`` is on ``PATH``. Otherwise
    prefer the bare name ``blumkin`` so the entry keeps working after a
    reinstall; fall back to the absolute path of the running executable when
    ``blumkin`` is not on ``PATH`` (an editable/uv-run invocation).
    """
    launcher = dev_launcher()
    if launcher is not None:
        return launcher, False
    if shutil.which("blumkin"):
        return "blumkin", True
    return str(running_command_path()), False


def toml_parses(path: Path) -> bool:
    """Whether ``path`` is absent or a readable TOML file (a malformed one is not "absent")."""
    if not path.is_file():
        return True
    try:
        tomllib.loads(path.read_text("utf-8"))
    except OSError, ValueError:
        return False
    return True


# --------------------------------------------------------------------------- planning


def config_path(client: str, scope: Scope, cwd: Path) -> Path | None:
    home = Path.home()
    project = scope == "project"
    if client == "claude":
        return (cwd / ".mcp.json") if project else (home / ".claude.json")
    if client == "copilot":
        return (cwd / ".mcp.json") if project else (home / ".copilot" / "mcp-config.json")
    if client == "grok":
        return (cwd / ".grok" / "config.toml") if project else (home / ".grok" / "config.toml")
    return None


def _file_text(path: Path) -> str:
    """Best-effort UTF-8 read; an unreadable file counts as empty here."""
    try:
        return path.read_text("utf-8")
    except OSError:
        return ""


def _load_json(path: Path | None) -> dict[str, Any]:
    """Lenient read for planning: a missing *or* unreadable file is ``{}``.

    ``_read_config`` is the strict variant a merge uses - it refuses to proceed
    past a file it cannot parse rather than reporting it as absent.
    """
    if path is None or not path.is_file():
        return {}
    try:
        loaded = json.loads(path.read_text("utf-8"))
    except OSError, ValueError:
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _load_toml(path: Path | None) -> dict[str, Any]:
    """Lenient TOML read for planning, like :func:`_load_json`."""
    if path is None or not path.is_file():
        return {}
    try:
        return tomllib.loads(path.read_text("utf-8"))
    except OSError, ValueError:
        return {}


def _read_config(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        text = path.read_text("utf-8")
        if not text.strip():
            # A 0-byte or whitespace-only file (some clients leave one behind as a
            # placeholder) has no content to clobber - treat it like an absent
            # file and merge into it, same as `_load_json` (issue #198).
            return {}
        loaded = json.loads(text)
    except (OSError, ValueError) as exc:
        raise McpInstallError(
            f"{path} is not valid JSON",
            hint="mcp install merges into this file and will not overwrite content it "
            "cannot parse. Fix or remove it, then retry.",
        ) from exc
    if not isinstance(loaded, dict):
        raise McpInstallError(
            f"{path} is not a JSON object",
            hint='Expected `{ "mcpServers": { ... } }`. Fix or remove it, then retry.',
        )
    return loaded


def current_entry(client: str, scope: Scope, cwd: Path) -> dict[str, Any] | None:
    path = config_path(client, scope, cwd)
    if client == "grok":  # `[mcp_servers.blumkin]` in Grok's TOML config
        servers = _load_toml(path).get("mcp_servers")
        if isinstance(servers, dict) and isinstance(servers.get("blumkin"), dict):
            return servers["blumkin"]
        return None
    servers = _load_json(path).get("mcpServers")
    if isinstance(servers, dict) and isinstance(servers.get("blumkin"), dict):
        return servers["blumkin"]
    return None


def desired_entry(client: str, binary: str, serve: ServeSpec) -> dict[str, Any]:
    entry: dict[str, Any] = {"command": binary, "args": serve.args()}
    if client == "grok":
        entry["args"] = [*entry["args"], *GROK_TOOL_NAMES_ARGS]
    if client == "copilot":
        return {"type": "stdio", **entry, "tools": ["*"]}
    return entry


def _matches(current: dict[str, Any], desired: dict[str, Any], binary: str) -> bool:
    # The command must be exactly what we would write - a bare `blumkin` entry
    # left behind after the binary moved (pipx -> uv-run) no longer resolves for
    # the host, so basename equality is not enough.
    if str(current.get("command", "")) != binary:
        return False
    if list(current.get("args") or []) != list(desired["args"]):
        return False
    # Other keys `desired` requires (Copilot's `type`) must match too; `tools`
    # may have been narrowed by the user, so it is not part of the comparison.
    for key, value in desired.items():
        if key not in ("command", "args", "tools") and current.get(key) != value:
            return False
    return True


def _via(client: str, scope: Scope) -> Literal["cli", "file"]:
    if client in ("claude", "grok"):
        return "cli"
    if client == "copilot":
        return "cli" if scope == "user" else "file"
    return "file"


def build_plan(
    *, clients: list[str], scope: Scope, binary: str, serve: ServeSpec, cwd: Path
) -> list[ClientPlan]:
    detected = detect()
    plans: list[ClientPlan] = []
    for client in clients:
        current = current_entry(client, scope, cwd)
        desired = desired_entry(client, binary, serve)
        if current is None:
            action: Action = "add"
        elif _matches(current, desired, binary):
            action = "unchanged"
        else:
            action = "update"
        via = _via(client, scope)
        plans.append(
            ClientPlan(
                client=client,
                label=_LABELS[client],
                scope=scope,
                detected=client in detected,
                via=via,
                config_path=config_path(client, scope, cwd),
                current=current,
                desired=desired,
                action=action,
            )
        )
    return plans


# --------------------------------------------------------------------------- apply


def _run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(  # noqa: S603 - fixed argv, no shell
            cmd, capture_output=True, text=True, timeout=_SUBPROCESS_TIMEOUT, check=False
        )
    except subprocess.TimeoutExpired as exc:
        # Not `str(exc)`: it spells out the whole command, environment values included.
        raise McpInstallError(
            f"could not run `{cmd[0]} {cmd[1]}`: timed out after {exc.timeout:g}s",
            hint=f"Run `{_shown(cmd)}` yourself to see the error.",
        ) from exc
    except (OSError, subprocess.SubprocessError) as exc:
        reason = exc.strerror if isinstance(exc, OSError) and exc.strerror else type(exc).__name__
        raise McpInstallError(
            f"could not run `{cmd[0]} {cmd[1]}`: {reason}",
            hint=f"Run `{_shown(cmd)}` yourself to see the error.",
        ) from exc


def _shown(cmd: list[str]) -> str:
    """``cmd`` for an error message, with the value of every ``-e KEY=value`` hidden."""
    out: list[str] = []
    hide = False
    for part in cmd:
        if hide and "=" in part:
            part = f"{part.partition('=')[0]}=***"
        hide = part in ("-e", "--env")
        out.append(part)
    return " ".join(out)


def _last_line(proc: subprocess.CompletedProcess[str], secrets: tuple[str, ...] = ()) -> str:
    """The last output line of ``proc``, with every value in ``secrets`` hidden."""
    lines = (proc.stderr or proc.stdout or "").strip().splitlines()
    line = lines[-1] if lines else ""
    for secret in secrets:
        line = line.replace(secret, "***")
    return line


def _client_add_argv(client: str, scope: Scope, command: str, args: list[str]) -> list[str]:
    if client == "claude":
        base = ["claude", "mcp", "add", "blumkin", "-s", scope, "--transport", "stdio"]
    elif client == "grok":
        base = ["grok", "mcp", "add", "--scope", scope, "blumkin"]
    else:  # copilot, user scope
        base = ["copilot", "mcp", "add", "blumkin", "--transport", "stdio", "--tools", "*"]
    return [*base, "--", command, *args]


def _with_grok_env(argv: list[str], env: Any) -> list[str]:
    """``argv`` (a ``grok mcp add``) with ``-e KEY=value`` for each variable, before the ``--``."""
    if not isinstance(env, dict) or not env:
        return argv
    sep = argv.index("--")
    flags = [part for key, value in env.items() for part in ("-e", f"{key}={value}")]
    return [*argv[:sep], *flags, *argv[sep:]]


def _remove_argv(client: str, scope: Scope) -> list[str]:
    if client == "claude":
        return ["claude", "mcp", "remove", "blumkin", "-s", scope]
    if client == "grok":
        return ["grok", "mcp", "remove", "--scope", scope, "blumkin"]
    return ["copilot", "mcp", "remove", "blumkin"]


def _restore_previous(plan: ClientPlan) -> bool:
    """Re-register the entry `plan.current`. Returns success.

    Claude gets the exact object back (``add-json``) and Copilot its type, tools and env. Grok's
    restore is command, args and ``-e`` env only; ``_apply_cli`` refuses to replace a Grok entry
    that has any other key, so nothing is lost here.
    """
    old = plan.current or {}
    if plan.client == "grok":
        argv = _client_add_argv(
            "grok",
            plan.scope,
            str(old.get("command", "")),
            [str(a) for a in old.get("args") or []],
        )
        try:
            return _run(_with_grok_env(argv, old.get("env"))).returncode == 0
        except McpInstallError:
            return False
    if plan.client == "claude":  # add-json puts the exact object back (type / env / ...)
        proc = _run(["claude", "mcp", "add-json", "-s", plan.scope, "blumkin", json.dumps(old)])
    else:
        argv = ["copilot", "mcp", "add", "blumkin", "--transport", str(old.get("type") or "stdio")]
        if isinstance(old.get("tools"), list):
            argv += ["--tools", ",".join(str(t) for t in old["tools"])]
        for key, value in (old.get("env") or {}).items():
            argv += ["--env", f"{key}={value}"]
        argv += ["--", str(old.get("command", "")), *(str(a) for a in old.get("args") or [])]
        proc = _run(argv)
    return proc.returncode == 0


def _apply_cli(plan: ClientPlan, binary: str) -> str:
    # `claude mcp add -s project` rewrites cwd/.mcp.json - a freshly cloned repo
    # can ship that as a symlink, same as the file-merge path guards against.
    if plan.scope == "project" and plan.config_path is not None:
        _reject_symlinked_target(plan.config_path)
    remove = _remove_argv(plan.client, plan.scope)
    replacing = plan.current is not None
    if plan.client == "grok" and plan.current is not None:
        # `grok mcp add` can put back the command, args and env only. Replacing an entry that
        # carries anything else (a startup timeout, say) would lose it if the add failed.
        # (`enabled = true` is what `grok mcp add` writes itself, so it is put back as it was.)
        extra = sorted(set(plan.current) - {"command", "args", "env", "enabled"})
        if plan.current.get("enabled", True) is not True:
            extra.append("enabled")
        if extra:
            raise McpInstallError(
                f"{plan.label}: the existing entry has settings blumkin cannot re-create "
                f"({', '.join(extra)}), so it was left as it is",
                hint="Edit the `[mcp_servers.blumkin]` table by hand, or run "
                f"`{' '.join(remove)}` and then `blumkin mcp install` again.",
            )
    env = plan.current.get("env") if plan.client == "grok" and plan.current else None
    if env is not None:
        # The environment is re-added by `-e KEY=value`: refuse an entry that cannot be, before
        # anything is removed, and say which names are wrong (never a value).
        bad = [
            str(k)
            for k in (env if isinstance(env, dict) else {"": ""})
            if not _ENV_NAME.fullmatch(str(k))
        ]
        if bad or not isinstance(env, dict):
            raise McpInstallError(
                f"{plan.label}: the existing entry has an environment blumkin cannot re-create "
                f"(unusable variable name: {', '.join(repr(b) for b in bad) or 'not a table'}), "
                "so it was left as it is",
                hint="Edit the `[mcp_servers.blumkin.env]` table by hand, or run "
                f"`{' '.join(remove)}` and then `blumkin mcp install` again.",
            )
    secrets = (
        tuple(sorted({str(v) for v in env.values() if str(v)}, key=len, reverse=True))
        if isinstance(env, dict)
        else ()
    )
    if replacing:
        # `mcp add` errors on a duplicate name, so a replace removes first. Bail if
        # that fails - the entry is still there and nothing has been lost.
        rm = _run(remove)
        if rm.returncode != 0:
            raise McpInstallError(
                f"{plan.label}: could not remove the existing entry to replace it"
                + (f" - {_last_line(rm)}" if _last_line(rm) else ""),
                hint=f"Run `{' '.join(remove)}` to see the error.",
            )
    add = _client_add_argv(plan.client, plan.scope, binary, plan.desired["args"])
    if plan.client == "grok" and plan.current is not None:
        # An update keeps the entry's environment (BLUMKIN_CONFIG_DIR, say): it decides which
        # accounts the server sees.
        add = _with_grok_env(add, plan.current.get("env"))
    try:
        proc = _run(add)
    except McpInstallError as exc:  # timed out or could not start, after the old entry was removed
        if replacing and not _restore_previous(plan):
            raise McpInstallError(
                f"{exc}; the previous registration was removed and could NOT be restored",
                hint="Re-run `blumkin mcp install` to re-register blumkin with this client.",
            ) from exc
        raise
    if proc.returncode != 0:
        message = f"{plan.label}: `{plan.client} mcp add` failed"
        if _last_line(proc, secrets):
            message += f" - {_last_line(proc, secrets)}"
        if replacing and not _restore_previous(plan):
            raise McpInstallError(
                message + "; the previous registration was removed and could NOT be restored",
                hint="Re-run `blumkin mcp install` to re-register blumkin with this client.",
            )
        raise McpInstallError(message, hint=f"Run `{_shown(add)}` to see the error.")
    return "added" if plan.action == "add" else "updated"


def _reject_symlinked_target(path: Path) -> None:
    """Refuse ``path`` or any parent (down to the filesystem root) that is a
    symlink.

    Called for **project scope** only: a freshly cloned repo can ship ``.mcp.json`` or
    ``.grok`` as a link, and the write would then clobber the link's real
    target. A user-scope config the operator symlinked into their own dotfiles is
    their choice and left alone.
    """
    current = path
    while True:
        if current.is_symlink():
            raise McpInstallError(
                f"{current} is a symlink - refusing to write through it",
                hint="Remove the symlink (or install at a different scope), then retry.",
            )
        parent = current.parent
        if parent == current:
            return
        current = parent


def _apply_file(plan: ClientPlan) -> str:
    path = plan.config_path
    assert path is not None  # config_path covers every client
    # Only Copilot at project scope is merged as a file, and a cloned repo can ship its
    # `.mcp.json` (or a parent) as a link.
    _reject_symlinked_target(path)
    target = path
    data = _read_config(path)  # strict: refuses an existing file it cannot parse
    servers = data.get("mcpServers")
    if not isinstance(servers, dict):
        servers = {}
        data["mcpServers"] = servers
    servers["blumkin"] = plan.desired
    body = json.dumps(data, indent=2) + "\n"
    # Keep a locked-down existing file's mode, but an empty / whitespace-only
    # placeholder (which `_read_config` already treats as absent) has no mode
    # worth preserving - create it private, like a fresh file (issue #198 review).
    preserve_mode = target.is_file() and bool(_file_text(target).strip())
    tmp = target.with_name(f".{target.name}.blumkin-{os.getpid()}")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(body, "utf-8")
        # MCP configs can hold `env` credentials (ours and other servers'), so do
        # not widen a locked-down file, and create a new one private.
        if preserve_mode:
            shutil.copymode(target, tmp)
        else:
            tmp.chmod(0o600)
        os.replace(tmp, target)  # atomic: a failed write never truncates the real file
    except OSError as exc:
        tmp.unlink(missing_ok=True)
        raise McpInstallError(
            f"{plan.label}: could not write {target}: {exc}",
            hint=f"Check that {target.parent} is writable and {target} is a regular file you own.",
        ) from exc
    return "added" if plan.action == "add" else "updated"


def remove_entry(client: str, scope: Scope, cwd: Path) -> Literal["removed", "absent"]:
    """Remove blumkin's entry for ``(client, scope)`` if present. Idempotent -
    an already-absent entry is reported, not an error.

    Mirrors ``apply_plan``'s two write paths in reverse: ``claude`` and ``grok`` (both
    scopes) and ``copilot`` (user scope) go through their own ``mcp remove`` command;
    Copilot at project scope goes through a direct JSON merge-out,
    leaving every other server in that config file untouched. Raises
    ``McpInstallError`` on failure, matching ``apply_plan``'s error contract.
    """
    path = config_path(client, scope, cwd)
    assert path is not None  # config_path covers every client
    if scope == "project":
        _reject_symlinked_target(path)
    remove = _remove_argv(client, scope)
    use_cli = _via(client, scope) == "cli" and shutil.which(remove[0]) is not None
    if client == "grok":
        # Grok's config is TOML, which the JSON merge-out below cannot edit: only its own
        # `mcp remove` may change it.
        if current_entry(client, scope, cwd) is None and toml_parses(path):
            return "absent"
        if not use_cli:
            raise McpInstallError(
                f"{_LABELS[client]}: `grok` is not on PATH, so its entry cannot be removed",
                hint=f"Run `{' '.join(remove)}` once Grok is installed, or edit {path}.",
            )
    if use_cli:
        if client != "grok" and current_entry(client, scope, cwd) is None:
            try:
                _read_config(path)
            except McpInstallError:
                pass
            else:
                return "absent"
        proc = _run(remove)
        if proc.returncode != 0:
            raise McpInstallError(
                f"{_LABELS[client]}: could not remove the entry"
                + (f" - {_last_line(proc)}" if _last_line(proc) else ""),
                hint=f"Run `{' '.join(remove)}` to see the error.",
            )
        return "removed"
    target = path.resolve() if scope == "user" and path.is_symlink() else path
    data = _read_config(path)
    servers = data.get("mcpServers")
    if not (isinstance(servers, dict) and "blumkin" in servers):
        return "absent"
    del servers["blumkin"]
    body = json.dumps(data, indent=2) + "\n"
    tmp = target.with_name(f".{target.name}.blumkin-{os.getpid()}")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(body, "utf-8")
        if target.is_file():
            shutil.copymode(target, tmp)
        else:
            tmp.chmod(0o600)
        os.replace(tmp, target)
    except OSError as exc:
        tmp.unlink(missing_ok=True)
        raise McpInstallError(
            f"{_LABELS[client]}: could not write {target}: {exc}",
            hint=f"Check that {target} is a regular file you own.",
        ) from exc
    return "removed"


def apply_plan(plan: ClientPlan, *, binary: str, force: bool = False) -> str:
    """Carry out one :class:`ClientPlan`. Returns the outcome word.

    ``force`` re-writes an entry that already matches. Raises
    :class:`McpInstallError` on a client-command or write failure.
    """
    if plan.action == "unchanged" and not force:
        return "unchanged"
    return _apply_cli(plan, binary) if plan.via == "cli" else _apply_file(plan)
