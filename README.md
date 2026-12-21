# blumkin

<img src="https://raw.githubusercontent.com/the-hcma/blumkin/main/docs/assets/blumkin-icon.png" alt="blumkin" width="120" align="right" />

[![PyPI version](https://img.shields.io/pypi/v/blumkin.svg)](https://pypi.org/project/blumkin/) [![Python 3.14+](https://img.shields.io/badge/python-3.14%2B-blue.svg)](https://pypi.org/project/blumkin/) [![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](https://github.com/the-hcma/blumkin/blob/main/LICENSE) [![CI](https://github.com/the-hcma/blumkin/actions/workflows/ci.yml/badge.svg)](https://github.com/the-hcma/blumkin/actions/workflows/ci.yml) [![Release Please](https://github.com/the-hcma/blumkin/actions/workflows/release-please.yml/badge.svg)](https://github.com/the-hcma/blumkin/actions/workflows/release-please.yml)

**Microsoft 365 and Google Workspace** skills CLI for work or personal accounts - named after [Rose "Mrs. B" Blumkin](https://en.wikipedia.org/wiki/Rose_Blumkin), Berkshire's legendary operator.

blumkin turns your own calendar, mail, chat, Teams channels, files and docs (plus 1Password secrets and browser-assisted chores) into **small, invokable skills** any coding agent (**Grok**, **GitHub Copilot**, **Claude**, …) — or a human — can run over the shell, instead of re-implementing OAuth and the Graph / Google API clients each time.

It acts **as the signed-in user** over **delegated** OAuth (public client + interactive browser). No server, no app-only permissions, no shared secret. `--json` on every command for agents.

## What it does

One config file, one or more **named profiles** (Microsoft, Google, or both), selected with `--profile` or a tag. `blumkin skills list --json` is the live catalog:

| Group | Skills |
|-------|--------|
| `auth` | `login`, `logout`, `refresh`, `status`, `setup`, `unlock`, `keychain`, `set-app-secret` |
| `agent` (macOS) | `status`, `lock`, `stop` - the background process that caches credentials behind a presence check |
| `calendar` | `today`, `view`, `get`, `list`, `freebusy`, `suggest`, `check`, `create`, `update`, `accept`, `tentative`, `decline`, `cancel`, `remove-cancelled` |
| `mail` | `inbox`, `list`, `search`, `get`, `thread`, `folders`, `move`, `mark`, `delete`, `draft`, `update-draft`, `delete-draft`, `send-draft`, `cancel-send`, `reply`, `forward`, `export`, `signature`, `auto-reply` (alias `oof`), `attachments` (+ `download`) |
| `chat` (Teams / Google Chat) | `find`, `last`, `watch`, `draft`, `edit-draft`, `send`, `edit`, `delete`, `react`, `attachments` (+ `download`) |
| `channel` (Teams, Microsoft) | `list`, `last`, `thread`, `watch`, `draft`, `edit-draft`, `send`, `edit`, `delete`, `react`, `attachments` (+ `download`), `create`, `members` (`add`, `list`, `remove`, `set-role`), `files` (`list`, `mkdir`); each group of them behind an opt-in scope toggle (see [Optional Microsoft scope add-ons](#optional-microsoft-scope-add-ons)) |
| `team` (Microsoft) | `list`, `members list` |
| `docs` | `create` (a Markdown subset to a real Google Doc, or a `.docx` in OneDrive), `read` (a local PDF, DOCX, XLSX or image), `update` |
| `drive` (Google Drive / OneDrive) | `list`, `get`, `read`, `download`, `export`, `mkdir`, `move`, `rename`, `upload` |
| `meeting` (Microsoft) | `get`, `transcription` |
| `people` | `resolve`, `context` |
| `receipts` | `find`, `read` (OCR with confidence per field), `check`, `summarize` (group receipts into trips), `to-pdf`, `rehome` (move or copy a confirmed receipt into a managed instance folder) |
| `secret` (optional, 1Password) | `run`, `put`, `copy`, `share`, `list` - never an agent skill, a value is never printed (see [1Password secrets](#1password-secrets-optional)) |
| `onepassword` (optional) | `users` (`list`, `get`, `suspend`, `reactivate`, `set-credentials`) |
| `tasks` | `list`, `show`, `create`, `update`, `delete` - named prompt templates kept as Markdown files |
| `loop` | `init`, `run`, `run-once`, `list`, `status`, `pause`, `resume`, `pending`, `finish`, `agent`, `install-service` - the unattended loop and cron runner (see [`docs/loop.md`](./docs/loop.md)) |
| `browser` | browser-assisted tasks that stop before the final submit: `profile` (`create`, `list`, `delete`, `share`), `init-task`, `launch`, `status`, `sign-in`, `goto`, `read`, `fill`, `select`, `pick`, `upload`, `click`, `press`, `verify`, `options`, `grid`, `card`, `cell`, `dialog`, `frames`, `inspect`, `download`, `screenshot`, `record` (`start`, `stop`, `clip`, `status`), `narrate`, `narration` (`setup`, `status`), `captures` (`list`, `clean`), `explore` (`observe`, `click`, `show`, `save`, `discard`, `forget`), `model` (`check`, `versions`, `diff`, `flow`, `flows`), `ledger` (`begin`, `stage`, `apply`, `verify`, `reconcile`, `handoff`, `record`, `report`, `status`, `list`, `decide`, `exclude`, `include`, `expect`, `close`, `submitted`, `discard`), `handoff`, `close`, `clear-cache`, `reset-session`, `raise`, `refresh-tab`, `endpoint`, `address`, `transcript` (see [Browser-assisted tasks](#browser-assisted-tasks)) |
| `mcp` | `serve`, `install`, `status` |

Plus `blumkin doctor` (setup check), `capabilities` (structured capability/status discovery), `skills` (`list`, `describe`) and `profiles` (`list`, `set-email`, `set-address`) for discovery, `upgrade` (self-update via pipx / uv tool / an editable checkout), `uninstall`, and `completion`.

Reads work with the base scope set. Anything that reaches another person (mail send, calendar invite, chat message) needs an explicit `--yes`. Google support is at near-parity with Microsoft — the **Google Workspace** section below has the exact verb list and the handful of provider differences.

## Install (`blumkin` on `PATH`)

```bash
pipx install blumkin
pipx ensurepath          # first pipx install only; opens a new shell
```

This always includes the MCP server (`mcp`) and, on macOS, `keyring` so tokens prefer OS Keychain storage over a plaintext file (`token_storage = "auto"` still falls back to the file if no real backend is reachable at runtime; `blumkin doctor` warns if that happens).

Then invoke the binary directly — **not** `uv run blumkin`:

```bash
blumkin --version                       # version, commit, and which binary answered
blumkin auth login                      # once per machine / when cache is cold
blumkin doctor                          # config, token cache, active scope set
blumkin skills list --json              # machine-readable catalog for agents
blumkin skills domains --json           # the domains, then `skills list --domain D` or `skills search TEXT`
blumkin calendar today --json
blumkin mail inbox --top 10 --json
blumkin chat last --with "Sam Rivera" --n 3 --json
blumkin chat watch --with "Sam Rivera" --timeout 120 --json   # exit 6 when nothing new arrives
```

`pipx` puts `blumkin` in its bin dir (usually `~/.local/bin`); `pipx ensurepath` makes sure that is on `PATH`.

On macOS, the wheel also bundles a small compiled `blumkin-agent` daemon (issue #328/#339 - an `ssh-agent`-style background process that can cache decrypted Microsoft/Google credentials behind a local presence check so re-verification happens roughly once per `token_reverify_after` window (default 24h) instead of on every command). The cache is best-effort and macOS-only: non-macOS platforms, `token_reverify_after = 0` / `"never"`, or an unavailable agent all fall back to the direct keychain/file backend. It ships as a prebuilt universal2 binary; installing from PyPI needs no Rust toolchain. Building from a clone does (see "From a clone" below) - without one, or on non-macOS platforms, `blumkin` still works fully, just without that feature (`blumkin agent status` reports it as unavailable).

One presence check is one grant for the whole device: for up to 15 minutes (never longer than a profile's own `token_reverify_after`) it lets any profile's new unlock through without another prompt. `blumkin agent status` shows whether the agent is running, which profiles it holds, and how often you were asked for Touch ID or your device password (`presence_prompts_24h` and `presence_prompts_7d`), with the last few prompts, the process that asked for each (by name and process id only) and why one was needed, so a prompt you did not expect can be traced to the program behind it.

`blumkin agent stop` shuts that agent down entirely (unlike `agent lock`, which only wipes its cached secrets and leaves it running); it respawns on next use, so run it after `blumkin upgrade` to retire an agent still running the previous build. `--all` also stops orphaned agents on legacy socket paths, and a stop with no agent running is a no-op, not an error.

### Upgrade

```bash
blumkin upgrade
```

`blumkin upgrade --check` only reports: whether PyPI has a newer release than the installed one and, if so, the features and fixes it adds, read from the public changelog (`--json` carries `installed`, `latest`, `outdated`, `features`, `fixes`, `disabled` and `error`; `--refresh` asks PyPI now). The answer is remembered in `update_check.json` in the config directory, so after a successful check PyPI is not asked again for a day by default (a look that failed, because PyPI or the changelog could not be reached, is remembered for nothing and tried again next time, each request gives up after 5 seconds without an answer; two commands started at the same moment can both ask), and the `blumkin` skill tells an agent to run it at the start of a session and ask before upgrading. Set the period, or turn the automatic check off, with an optional top-level table in `config.toml`:

```toml
[updates]
check_every_hours = 24   # whole hours from 1 to 8760, default 24
enabled = true           # false stops the automatic check (it is also off when the CI variable is set to anything but empty, 0, false or no)
```

Only the public package name is requested; no version, account or machine data leaves the machine.

Detects how `blumkin` is installed and acts to match: `pipx upgrade blumkin` for a pipx app, `uv tool upgrade blumkin` for a uv tool, and for an editable `-e <path>` install (or a bare source checkout) the `git pull --ff-only` plus `--force` reinstall a package upgrade cannot do — printed to run yourself, or run for you with `blumkin upgrade --yes`. `from:` / `to:` are the on-disk `blumkin --version` before and after; an unmanaged install is reported, not touched.

`blumkin uninstall` tears blumkin down in independent categories, each with its own confirm: `--agent`, `--mcp` (or one client at a time with `--mcp-claude`, `--mcp-copilot`, `--mcp-grok`), `--package`, `--config` and `--keyring`. (A Cursor registration written by an earlier version is not touched: delete the `blumkin` entry from `~/.cursor/mcp.json` by hand.) `--dry-run` lists what would be removed and removes nothing, and `--yes` only skips the prompts, it never implies removing everything.

### From a clone (developing blumkin)

```bash
uv sync --group dev
uv tool install -e .        # editable; `blumkin` now points at the checkout
```

`blumkin --version` reports the checkout's commit. `blumkin upgrade` recognises the editable install and prints (or, with `--yes`, runs) `git pull --ff-only` followed by `uv tool install -e . --force` to re-bake the metadata; `blumkin doctor` warns when a pull left the installed version stale. When a released install (pipx, uv tool) is used next to a checkout of the repository, `blumkin --version` adds a `note:` line if the checkout has commands this build lacks, and `blumkin doctor --json` reports the full comparison under `repository` (commits behind, missing commands), with a warning for missing commands. A release is always some commits behind `main`, so being behind alone is not flagged. The fix is a newer release (`blumkin upgrade`) or installing the checkout (`uv tool install -e <path>`; with a pipx install, `pipx install --editable <path> --force` instead, since uv refuses to overwrite an executable pipx put in the same bin directory - switch managers only with your approval). The checkout is the one in the working directory or its parents, or the one named by `BLUMKIN_REPOSITORY`; nothing is fetched.

### Run the checkout without installing (dev launcher)

```bash
scripts/dev/blumkin --version       # blumkin <version>+dev.<sha>.<date> (<commit>), -dirty when uncommitted
scripts/dev/blumkin mail inbox      # the in-repo code against your real config
```

`scripts/dev/blumkin` runs the checkout (or any worktree of it, from any directory) with `uv run --frozen`, so there is no install step and no way to run a stale copy by mistake. It uses your real config directory, keychain entries, token cache and agent state, with no separate namespace; set `BLUMKIN_CONFIG_DIR` to an empty directory for a throwaway setup. The launcher sets `BLUMKIN_DEV=1`, and `--version`, `doctor` and the MCP server then report a `+dev.<short sha>.<commit date>` marker (plus `-dirty` for uncommitted or untracked changes); a plain editable install (`uv tool install -e .`) keeps its normal version, so editing the checkout never makes a running `mcp serve` ask to restart, and `doctor` also shows the source tree, which setting chose the config directory, and (on macOS) warns when the bundled `blumkin-agent` binary is not built in the checkout or is older than the `rust-agent` sources; blumkin keeps working without it (secrets are then read straight from the keychain), and `uv sync --reinstall-package blumkin` rebuilds it. If the config directory has no `config.toml`, a terminal is offered the guided `auth setup` (which creates the directory with mode 0700 and a minimal config.toml with mode 0600, and removes both again if the setup does not finish), and anything else fails with a hint; nothing is created or overwritten unless you say yes. Agent sessions use the `blumkin-dev` skill ([`.agents/skills/blumkin-dev/SKILL.md`](./.agents/skills/blumkin-dev/SKILL.md)). An agent that has to get the checkout working from scratch (no config, no profiles, or a full setup, plus MCP registration) can be pointed at [`docs/agent-onboarding.md`](./docs/agent-onboarding.md).

On macOS, `uv sync`/`uv tool install` compile the `blumkin-agent` daemon (see [`rust-agent/README.md`](./rust-agent/README.md)) via a `hatchling` build hook (`hatch_build.py`) — a Rust toolchain (`brew install rust` or [rustup](https://rustup.rs)) must be on `PATH`. No toolchain, or a non-macOS platform, degrades gracefully: the install still succeeds, just without that binary.

To expose every skill as a typed **MCP tool** for MCP-aware agents, run **`blumkin mcp install`** — a guided setup that registers `blumkin mcp serve` with Claude Code, the GitHub Copilot CLI, and Grok, confirming each. `mcp` is a core dependency (no extra install step needed). See [`docs/agent-integration.md`](./docs/agent-integration.md#mcp-server).

To use blumkin from agent sessions in **other** repos (a personal skill, or Copilot CLI instructions), see [`docs/agent-integration.md`](./docs/agent-integration.md). For cutting a release, see [`docs/RELEASING.md`](./docs/RELEASING.md).

### Discovering commands

Every group and leaf command has `--help` with a description and worked examples:

```bash
blumkin --help                     # top-level map, common workflows, exit codes
blumkin calendar --help            # a group's commands + typical flows
blumkin calendar create --help     # one command: args, notes, example invocations
```

`blumkin skills list --json` is the machine-readable catalog for agents.

### 1Password secrets (optional)

`blumkin secret` uses 1Password through its official Python SDK (issue #957) on one rule: a secret value is never seen by an agent, never printed or logged, and never kept on this computer. So no command prints a value. It is the `onepassword` extra, so a blumkin without it still starts and the command names the install line for how blumkin was installed (`pipx install --force 'blumkin[onepassword]'`); `blumkin doctor` lists whether the extra is present.

- `blumkin secret run --env NAME=op://vault/item/field -- command args` gives a command its secrets. The references are resolved in memory and set only in that one command's environment (never its arguments, never a file), and everything the command prints is masked before it reaches the terminal or an agent, including a value split across output chunks and overlapping values. It returns the command's own exit status and does not pass blumkin's own sign-in on. Reads are not gated by a vault list.
- `blumkin secret put --vault V --title T [--field NAME]...` is typed by a person at a terminal. It shows the vault, title and field names (never a value), asks `Create this item? [y/N]` (Enter means no), then asks for each value twice without echo. It creates a new item and never overwrites one. A value is never read from an argument, a pipe or stdin, so an agent cannot run it and is told to ask you to run it yourself in your own terminal window (not through the agent's shell, and not with the `!` prefix, which gives no real terminal). The vault must be listed in `onepassword_vaults` (exact title or id, as typed); with the list absent every write is refused. `--from-file PATH` (with optional `--keep-file`) is the one place a value comes from a file: a private JSON object you made yourself, `{"field name": "value"}`, whose keys are the field names (so `--field` is refused with it). It is checked before anything is read or sent (a regular file you own with one name (not a hard link), mode 0600 or stricter and no access control list that grants anything (an ACL of only macOS `deny` entries, such as the default on the home, Downloads and Documents folders, is accepted), at most 64 KiB, not a symbolic link, pipe or device, in a folder you own that others cannot write to (create one with `mkdir -m 700` first; the same ACL rule applies) and outside every git work tree, non-empty string values, no repeated key), a refusal never quotes the file, the plan still shows names only and needs a `y` (or `yes`) answer, and the values are not asked for twice. After the item is created the file is overwritten with zeros and deleted (best effort: on APFS and SSDs the old bytes can survive elsewhere on disk); if the create fails the file is left in place and the message says so. The checks are best effort: the git work tree check looks for a repository from the file's folder upwards (it ignores `GIT_DIR` and `GIT_WORK_TREE`), the ACL check asks `ls` and fails closed, and a process that edits the file in place in the instant before it is overwritten would have that edit zeroed. This deliberately relaxes the earlier rule that no value ever comes from a file, because the values often already sit in short-lived local files and the clipboard route is error-prone; a person makes the file and runs the command, an agent never does.
- `blumkin secret copy op://vault/item/field [--clear-after SECONDS]` is for you to paste a secret into a login form. It needs a real terminal, so an agent cannot run it, and works on macOS only. It writes the value to the pasteboard through `osascript` (JavaScript for Automation, because no pyobjc is a dependency), with the value on that tool's stdin and never in an argument or a file, marked with the concealed and transient types (`org.nspasteboard.ConcealedType` and `org.nspasteboard.TransientType`) that clipboard managers honouring them skip. A helper that outlives the terminal clears it after 5 to 120 seconds (default 30; best effort, and only promised once the helper has confirmed it started, otherwise the command clears at once or tells you to), and only if the pasteboard's change count is still the one it wrote, so something you copied afterwards is never erased. It tells the helper the change count, never the value, and prints only the field name.
- `blumkin secret share --vault V --item ITEM --to person@example.com [--to ...] [--expires 1h|1d|7d|14d|30d] [--single-view]` creates a 1Password share link for an existing item, for you to hand to a person. It needs a real terminal, so an agent cannot run it. Recipients are verified by email: each must prove the address to open the link. It resolves the vault (id first, an ambiguous title refused) and item, checks the account's sharing policy (the account's default expiry is used when `--expires` is not given, never above its maximum; its view limit is applied and shown; allowed link and recipient types; its refusals are shown), shows the vault, item, recipients, expiry and view limit before asking `Create the link? [y/N]` (Enter means no), and prints the link on the terminal only: never as JSON, in a log or on the clipboard. The link is a capability, not the secret itself; no item value is displayed (the item is fetched in memory only because the SDK needs it to create the link, and error text is scrubbed of its field values and notes). What was confirmed is what is created: the vault and item are addressed by the confirmed ids, and if the policy, expiry, recipients or item (including an edit to its contents, which changes its revision) changed while the prompt was open, no link is made. If a share times out, the outcome is unknown: check the item's sharing history in 1Password before retrying, since a retry could leave two active links. A link anyone can open needs `--anyone` and a second typed confirmation. If the account policy turns a named address into a whole domain, the confirmation shows `everyone at <domain>`: read the audience before answering `y`, because the link then admits any verified address from that domain, not only the one you typed. The vault must be in `onepassword_vaults`, like `put`. A service account may not be allowed to create share links; if refused, use the desktop app sign-in.
- `blumkin secret list --vault V` shows titles, ids and categories only.

Sign in one of two ways, chosen without a prompt. A service account: set `OP_SERVICE_ACCOUNT_TOKEN` in the environment (headless; read from the environment only, never from `config.toml` or an argument, and never shown). Or the signed-in 1Password desktop app: set `onepassword_account` in the profile to the account's name, and 1Password asks for its own biometric or password. For the desktop app, first turn on the SDK integration once under Settings > Developer in the 1Password app (a service account does not need that). Each 1Password call waits at most 30 seconds, and a command gives up after 90 seconds in all (even if the SDK blocks), so it fails instead of hanging. A `put` that times out says the item may exist: run `secret list` before retrying, or it could be created twice.

What this does not promise. Python cannot wipe memory, so values are held in as few places as practical and dropped promptly, which is best effort, and the process disables core dumps. No value goes in a log, a `--json` field, an exception or `doctor`, and SDK errors are scrubbed. The masker in `secret run` sees the value as printed and its JSON-escaped and percent-encoded forms (with or without `/` escaped, a space as `%20` or `+`, upper or lower case hex); it cannot see a value the command transforms (base64, a hash, reversing, splitting over lines) or sends elsewhere, and output that a background process of the command writes more than 2 seconds after the command exits is dropped. `secret run` has no `--json` form, because the command's own output goes to stdout. While `secret run` runs, the command's environment is readable by your other processes. Any local process can read the pasteboard during the `copy` window, a clipboard manager that ignores the concealed markers may keep a copy, and Universal Clipboard and Handoff cannot be switched off from here (turn Handoff off if you need that). The human-only check for `put`, `copy` and `share` is that stdin and stdout are a real terminal, and for `put` and `share` also stderr, because their plan and prompts are written there. It stops an agent that runs a command by accident or in a pipe, but it is not a security boundary: a determined program can allocate a pseudo-terminal, so the real protection is what an agent is allowed to run at all (do not let one run `blumkin secret put`, `blumkin secret copy`, `blumkin secret share` or `pbpaste`). The `!` prefix of an agent shell gives no real terminal, so run these in your own terminal window. No `secret` command is a skill or an MCP tool, so a value does not pass through a model.

### 1Password users (optional)

`blumkin onepassword users` manages the people in a 1Password Business or Enterprise account through the OAuth Users API (no SDK extra; it uses the HTTP client blumkin already has).

- `blumkin onepassword users list [--state active|suspended] [--json]` and `blumkin onepassword users get EMAIL-OR-ID [--json]` read: email, name, state (`ACTIVE` or `SUSPENDED`) and id. `list` shows only active and suspended people: someone who has not finished joining, or is in account recovery, is not listed, so look them up with `get ID` (their state then reads `UNSPECIFIED`, and they cannot be suspended or reactivated). They need the `users.view` scope.
- `blumkin onepassword users suspend EMAIL-OR-ID` and `blumkin onepassword users reactivate EMAIL-OR-ID` change a person's access, so a person runs them at a terminal (an agent is refused). The user is looked up and checked first (already in the wanted state, or an email shared by two users, ends with no prompt), then you see the account, email, id and change and type the user's email. There is no `--yes` and no `--json`. They need the `users.view` scope as well as `users.suspend` or `users.reactivate` (the user is read before and again right before the change); the audit log shows the OAuth app as the actor.
- `blumkin onepassword users set-credentials` stores the OAuth app's client id and secret in the OS keychain from two hidden prompts (`--delete` removes them). It replaces the pair as a unit (the previous pair is put back if a write fails), but do not run it concurrently for the same profile.

Setup: an account owner creates an OAuth app (in 1Password: Developer > Directory > Integrations > security automation, or Integrations > OAuth Application, with the client credentials grant). Its scopes are fixed when it is created (give it `users.view`, `users.suspend` and `users.reactivate`, plus `audit-events.view` if you also want the audit log), and a call outside them gets a 403 that names the scope it needs (a 403 can also mean a wrong account id, the last owner, or automated provisioning; the hint lists them); the app's client id and secret are shown once. **Finding the account id.** The docs don't expose an "account id" and there is no endpoint that lists it. Open the 1Password web app while signed in, for example `https://<team>.1password.com/app#/ABCDEFGHIJKLMNOPQRSTUVWXYZ/AllItems`: the first path segment after `#/` is a 26-character id, and the Users API accepts it as the account (it is not a secret, so it is fine to paste to an agent, which will ask you for it when it is missing; it is not the same as the sign-in address). Set it as `onepassword_users_account_id` in the profile, and `onepassword_users_base_url` for a region other than `https://api.1password.com` (`https://api.1password.ca`, `https://api.1password.eu` or `https://api.ent.1password.com`; any other host is refused so the secret is never sent elsewhere). The client id and secret come from `OP_USERS_CLIENT_ID` and `OP_USERS_CLIENT_SECRET` in the environment, else from the keychain; they are never an argument, never in `config.toml`, never printed, never in `--json`, and every error text is fixed. To keep them in a 1Password vault instead of the keychain, run blumkin through `secret run` (for example `blumkin secret run --env OP_USERS_CLIENT_ID=op://V/I/client-id --env OP_USERS_CLIENT_SECRET=op://V/I/client-secret -- blumkin onepassword users list`). The 15-minute access token lives in memory only. Each request waits at most 30 seconds; each call is tried at most 3 times: reads retry transient failures, a `429` is retried after its `Retry-After` (up to 30 seconds), and a suspend or reactivate is never retried after a timeout or server error. Not available when the account uses automated provisioning: manage users in the identity provider.

### Shell completion

`blumkin completion <bash|zsh|fish>` prints a completion script. Let blumkin install it to the per-user completion dir (idempotent; `--force` to overwrite, `--json` reports the path):

```bash
blumkin completion bash --install
blumkin completion zsh --install    # then put its dir on $fpath before compinit
blumkin completion fish --install
```

Or place it yourself — bash-completion v2 lazy-loads this path (no rc edit):

```bash
blumkin completion bash > ~/.local/share/bash-completion/completions/blumkin.bash
blumkin completion fish > ~/.config/fish/completions/blumkin.fish
```

…or source it from your rc file:

```bash
blumkin completion bash > ~/.blumkin-complete.bash
echo 'source ~/.blumkin-complete.bash' >> ~/.bashrc
blumkin completion zsh > ~/.blumkin-complete.zsh
echo 'source ~/.blumkin-complete.zsh' >> ~/.zshrc
```

Open a new shell afterwards. The script calls back into `blumkin` for completions, so keep it on `PATH`. Besides commands and options, Tab completes values from your own files: waiting item ids for `blumkin loop finish`, trigger names for `loop pause`, `resume` and `run-once` and template names for `tasks show`, `update` and `delete --name`. These read local files only and complete nothing when the config is missing or broken. `drive upload --mime-type` separately completes a built-in list of common MIME types, which needs no config. `receipts rehome` completes `--task` and `--instance` like the browser commands and `--currency` from a built-in list of common ISO codes. `--voice` (every `browser` command that narrates) completes the voices of the installed Kokoro engine, else the ones macOS `say` lists. `--flow` of `browser ledger apply` and `browser ledger apply-batch` and the `NAME` of `browser model flows` complete the flows of the task's saved site model. `--vault` of the `secret` commands completes the vaults in the profile's `onepassword_vaults` (never an item or a value). `skills describe` completes its `SKILL_ID` and `skills list` and `skills search` their `--domain` (`skill_domain_names`) from the built-in catalog, also without config. The browser commands complete the `TASK` (every task with a `[browser.tasks.*]` policy or a profile; `browser profile share` completes its `TASKS` and `--keep` the same way), the ledger `INSTANCE` of the task already typed, the model `PAGE_ID` of that task's saved model or exploration draft, and `--role` for the command (clickable roles for `click`, field roles for `fill`, `pick`'s own four), `--within` (the container roles) and `--mask` (the element roles a screenshot can cover). `--profile` completes profile names and tags (names only for `loop init`, which takes no tags), `--tz` completes IANA time zone names, `--folder` of `mail list` the well-known folder names, and `--to`, `--cc`, `--bcc` (of `mail draft`, `forward` and `reply`) and `--with` (calendar) the addresses in your own `email-context.md`.

## Config (`~/.config/blumkin/`)

Create `~/.config/blumkin/config.toml` (mode `0600`). One file, **named profiles** — one per account, Microsoft or Google — selected with `--profile`, a `tags` entry, or `BLUMKIN_PROFILE` (see `blumkin profiles list --json`). With more than one profile, blumkin fails closed rather than guessing which account to act as.

```toml
default_profile = "work"

[profiles.work]
client_id = "<entra-public-client-id>"
tenant_id = "<your-entra-tenant>"
default_tz = "<IANA timezone, e.g. America/New_York>"
provider = "microsoft"
tags = ["@work", "work", "microsoft", "m365"]
token_storage = "auto"         # auto | keyring | file
keychain_unlock = "gui"        # gui | cli | off - macOS locked keychain (default "gui")
# login_browser = ["open", "-na", "Microsoft Edge", "--args", "--profile-directory=Profile 1", "{url}"]   # optional, see Sign-in browser
token_reverify_after = "24h"   # 30m, 24h, 7d, 1w; 0 / "never" disables agent-mode
onepassword_account = "<1Password desktop account name>"   # optional, for `secret` (see 1Password secrets)
onepassword_users_account_id = "<26-character account id>"   # optional, for `onepassword users`
onepassword_users_base_url = "https://api.1password.com"      # optional, the account's region host
onepassword_vaults = ["<vault title or id>"]               # optional allow-list for `secret put` and `secret share`; none = deny all; when two vaults share a title, list the vault id instead and pass that id in the command

[profiles.personal]
provider = "google"
default_tz = "<IANA timezone>"
google_oauth_client_file = "~/path/to/google-oauth-desktop-client.json"
tags = ["@personal", "personal", "google", "gmail"]
```

`config.toml` must use `[profiles.<name>]`; flat top-level keys are not supported (a config with none configures zero profiles rather than an implicit one).

A top-level `[preferences]` table sets `font_name` / `font_size` / `html_email` (default `true`) for every profile; `[profiles.<name>.preferences]` overrides one profile. A profile value that disagrees with the top-level one for the same key still wins, but blumkin warns about it on stderr. Every composed HTML mail is built in one effective font: `font_name` / `font_size` when set, else the built-in default, Calibri 11pt. A body that declares a different family or size is refused (rule `require_configured_mail_font`, see `docs/outbound-message-policy.md`); text with no font declaration is wrapped in the effective font, as is the signature, and quoted history in a reply or forward is left as it was:

```toml
[preferences]
font_name = "Calibri"
font_size = 11
html_email = true

[profiles.personal.preferences]
font_size = 13  # overrides just this key for this profile
```

`holidays` and `booking_exclusions` (set per profile, under `[profiles.<name>.preferences]`: a holiday list belongs to an employer) feed the booking guard that runs before `calendar create` and before a `calendar update` that moves an event or invites people. `holidays` lists the observed dates, each with an optional name; `booking_exclusions` lists weekly windows nothing may be booked in (`"thu 00:00-12:00"`, or a bare `"fri"` for the whole day). The guard refuses a weekend, a listed holiday, an excluded window, a slot outside anyone's working hours (read in their own time zone from `calendar freebusy`) and a slot anyone is busy in. A refusal is overridden one check at a time with `--allow weekend|holiday|exclusion|hours|busy`, only when the person says the slot is meant. A schedule it could not read (no working hours, freebusy returned nothing) is reported as a warning, never passed silently. All-day events are not checked, and a recurring series is checked at its first occurrence.

```toml
[profiles.work.preferences]
holidays = ["2026-11-11 Veterans Day", "2026-11-26 Thanksgiving Day", "2026-11-27"]
booking_exclusions = ["thu 00:00-12:00"]
```

Set `tenant_id`, `default_tz`, and `provider` in the profile table (there are no org-specific code defaults). `provider` defaults to `microsoft` when omitted. `token_storage` defaults to `"auto"`. `keychain_unlock` defaults to `"gui"` ([Keychain unlock](#keychain-unlock-macos)). `token_reverify_after` defaults to `"24h"` and accepts the same compact duration forms blumkin already uses elsewhere (`30m`, `24h`, `7d`, `1w`); `0` or `"never"` disables agent-mode for that profile entirely.

Interactive browser auth is public-client only (`client_id`; plus `tenant_id` for Microsoft). Do not set a client secret for these flows. Set `tenant_id` to your tenant's specific GUID or verified domain, never `common` / `organizations` / `consumers` - see the app-registration hardening checklist in [`docs/SECURITY-AT-A-GLANCE.md`](./docs/SECURITY-AT-A-GLANCE.md#microsoft-app-registration-hardening) before your first login.

`account_type` defaults to `"organizational"`. Set `account_type = "personal"` on a Microsoft profile that logs into a personal Microsoft account (`outlook.com` / `live.com` / `hotmail.com`, an MSA). blumkin never infers this from `tenant_id` - set it explicitly. Personal accounts cannot be granted Teams/People-directory Graph scopes, so blumkin drops `Chat.Read`, `Chat.ReadWrite`, `OnlineMeetings.ReadWrite`, and `People.Read` from the requested scope set for that profile, and `chat.*`, `meeting.*`, and `people.resolve` fail closed with a usage error explaining why. Calendar, mail, and mail auto-reply/signature skills are unaffected. A personal-account profile also needs `tenant_id = "consumers"` (or `"common"`) since personal accounts have no dedicated tenant GUID - that reopens the wider device-code-phishing surface the hardening checklist warns against for work/school tenants, so only set it for a profile you know is a personal account. Setting `account_type` and `tenant_id` alone is not enough: the Entra app registration's "Supported account types" also has to allow personal Microsoft accounts (either "Personal Microsoft accounts" only, or the multi-tenant + personal option) - the single-tenant "this organizational directory only" setting the hardening checklist recommends for work/school profiles will refuse a personal-account sign-in outright, regardless of `account_type` / `tenant_id`. Register a **separate** app for personal-account profiles rather than loosening a work/school registration's account-type setting. See [`docs/SECURITY-AT-A-GLANCE.md`](./docs/SECURITY-AT-A-GLANCE.md#microsoft-app-registration-hardening). For a full walkthrough starting from a bare personal Microsoft account with no Entra directory yet (Azure Free signup, app registration, first login, troubleshooting), see [`docs/microsoft-personal-setup.md`](./docs/microsoft-personal-setup.md).

Microsoft token cache files (under `profiles/<name>/`):

- `msal_token_cache.json`
- `auth_record.json`

`BLUMKIN_CONFIG_DIR` overrides the config **directory** (not a profile) — useful for an isolated setup or tests. Never commit anything under the config dir.

### Optional Microsoft scope add-ons

Some Microsoft features need Graph scopes beyond the base set. Each is an opt-in boolean key in the `[profiles.<name>]` table (default `false`), so a profile asks for nothing it does not use, and a command whose toggle is off fails closed with an error that names the key. For the `channel` and `team` commands that is a usage error (exit 2) before any Graph call. Three toggles behave differently: with `files_scopes` off, `chat attachments download` exits 4 with `missing_scope` and the share URL; with `channel_member_scopes` off, a mention of a guest is refused only after the directory lookup found no match, and the refusal says how to turn the toggle on; and `directory_scopes` is checked at the point a guest has to be looked up, so `chat draft --user-id` is refused up front but adding a guest by name to a group chat fails after the person lookup. After turning one on, run `blumkin auth login` once to consent to the new scopes. Google has no equivalent toggles: its consent covers what blumkin does.

| Key | Unlocks | Tenant admin consent |
|-----|---------|----------------------|
| `docs_scopes` | `docs create` / `docs update` as a `.docx` in OneDrive, and the `drive` verbs (`Files.ReadWrite`) | no |
| `files_scopes` | `chat attachments download` (`Files.Read`); listing attachments works without it | no |
| `channel_scopes` | the `channel` and `team` reads: `list`, `last`, `thread`, `watch`, `attachments` | yes (`ChannelMessage.Read.All`) |
| `channel_write_scopes` | `channel draft`, `send` and `react`; implies `channel_scopes` | yes, through the implied read scopes (`ChannelMessage.Send` alone needs none) |
| `channel_edit_scopes` | `channel edit`, `edit-draft` and `delete` of your own posts; implies `channel_scopes` | yes (`ChannelMessage.ReadWrite`) |
| `channel_files_scopes` | `channel files list` and `mkdir`; implies `channel_scopes` | yes, through the implied read scopes, and `Files.ReadWrite.All` may need it too |
| `channel_member_scopes` | mentioning a guest who is a member of the team or channel; implies `channel_scopes` | yes (`TeamMember.Read.All`, `ChannelMember.Read.All`) |
| `channel_manage_scopes` | `channel create` and `channel members`; implies `channel_scopes` | yes, through the implied read scopes, and the member scopes may need it too |
| `directory_scopes` | looking up a guest's directory object id so `chat draft --user-id` can start a chat with a guest (`User.ReadBasic.All`) | no |

`blumkin doctor` shows the active scope set, and a command whose toggle is off says which key to set. A personal Microsoft account (`account_type = "personal"`) cannot be granted the Teams scopes at all (see above).

### Sign-in browser

On a Microsoft profile, `auth login` opens the sign-in page in the system default browser, which may be signed in to the wrong tenant when you use one browser profile per tenant. It prints the sign-in address to stderr with the account it expects (`Sign-in page (sign in as you@example.com): https://...`), so you can paste it into the right profile. To have blumkin open it there itself, set `login_browser` in the `[profiles.<name>]` table to a command: a program, its arguments and exactly one element that is just `"{url}"` (for example `["open", "-na", "Microsoft Edge", "--args", "--profile-directory=Profile 1", "{url}"]` on macOS; Chromium browsers take the profile's directory name, not its display name). It is run without a shell, so the address is a single argument. A command that fails or is missing falls back to the default browser with a note. The same applies to the consent step after a scope change, whether it comes from `auth login` or from the silent token check that precedes it. A Google profile prints its own address and, with `login_browser` set, opens its consent page through the command too (a malformed value is refused when the config loads). `blumkin doctor` warns when the command's program cannot be found.

### Keychain unlock (macOS)

`keychain_unlock` is an optional key in a `[profiles.<name>]` table (next to `token_storage`) that controls how blumkin gets past a **locked** macOS login keychain. It only matters when the profile stores tokens in the keychain (`token_storage` is `"auto"` or `"keyring"`) and has no effect off macOS.

```toml
[profiles.work]
token_storage = "auto"
keychain_unlock = "cli"   # gui | cli | off
```

| Value | Behaviour |
| --- | --- |
| `"gui"` (default) | Leave a locked keychain to the macOS prompt. If no GUI is reachable (an SSH session, or no Aqua login session per `launchctl managername`), nobody could answer that prompt, so it behaves like `"cli"`. |
| `"cli"` | When the keychain is locked and stdin is a TTY, run `security unlock-keychain`, which prompts for the password itself. With no TTY, fail fast instead of hanging. |
| `"off"` | Never attempt an unlock, even without a display. |

**Default.** When the key is absent, or holds an unrecognized value, it is `"gui"`. On a normal desktop session that is exactly the previous behaviour; in a session with no reachable GUI (SSH, no Aqua login session) `"gui"` now behaves like `"cli"`, so a locked keychain fails fast instead of hanging. Set `"off"` to keep the old behaviour there too.

**Fail-fast behaviour.** This applies to the effective CLI mode: `"cli"`, and `"gui"` when no GUI is reachable. When the keychain is locked and cannot be unlocked from the session (no TTY), reads use the file copy of the token if there is one, and a write raises with the command to run (a file fallback could later lose to a stale keychain entry once unlocked). Run `blumkin auth unlock` (or `! blumkin auth unlock` from an agent session) in your own terminal, then retry. With `"off"` blumkin never checks the lock state, so a locked keychain behaves as it did before this setting existed: the macOS prompt, or the keyring's 5s timeout where nobody can answer it, with the existing read and write handling and no fail-fast promise.

**Diagnostics.** `blumkin doctor` reports `keychain_unlock` (the configured mode) and `keychain_locked` (`yes`, `no`, or `unknown` when this is not macOS, `security` is unavailable, or the profile uses `token_storage = "file"`), and warns when the keychain is locked; `--json` carries them under `keychain`. `blumkin auth unlock --json` returns `{"ok": true, "status": "unlocked" | "already_unlocked" | "not_macos"}`.

**Password handling.** blumkin never receives, passes on a command line, logs or stores the keychain password; `security` prompts for it on the terminal directly. An "Always Allow" dialog for a binary that has never touched the item is a separate access-list prompt, and unlocking does not clear it. On macOS every secret of a config directory (tokens, auth record, client id and secret, for all profiles) lives in one keychain item named `blumkin`, so that prompt appears once per binary instead of once per secret (issue #759). On macOS the keychain is reached through `blumkin-agent` whenever it is built (and not switched off), so a process with no terminal needs no keychain access of its own: it asks the agent, which checks Touch ID or your device password (a recent check is reused) and is the one program macOS sees, so a Python update no longer costs a prompt (issue #773); `blumkin doctor` then reports `keychain_access: via_agent` (what is configured: if the agent cannot be started, a process falls back to the keychain itself, behind the gate below), and `BLUMKIN_KEYCHAIN_VIA_AGENT=0` turns this off. Without the agent (a checkout where it is not built, for example) or when it cannot be started, a process talks to the keychain itself, and then: run `blumkin auth keychain` once in a terminal to go through that prompt on purpose, and choose Always Allow: it records this Python build as authorized, so a process with no terminal (an MCP server, an agent or cron run) is let through afterwards and, before that, is refused at once with this command in the error (`keychain_not_authorized`) instead of raising a dialog nobody answers. Choosing Allow alone is a temporary grant that blumkin cannot tell apart, so later unattended runs can still meet the dialog and fail with a timeout. A Homebrew Python update is a new binary, so run it again after one; `blumkin doctor` shows `keychain_access`. Set `BLUMKIN_KEYCHAIN_GATE=off` to disable the check. The first run after an upgrade can raise a keychain prompt; if the keychain does not answer in time while saving a token that was just refreshed, the command warns and carries on (the next one refreshes again), and for a write where the keychain did not respond, the error's hint points at the waiting prompt (issue #756).

### Google Workspace (`provider = "google"`)

**Full walkthrough:** [`docs/google-setup.md`](./docs/google-setup.md) (Console project, APIs, consent screen / test users, Desktop client JSON, named profile, login, smoke, troubleshooting).

Short form — point the profile at your Google Cloud **Desktop** OAuth client JSON (the Console download). That file holds `client_id` / `client_secret`; do not put the secret in toml or environment variables. **Download that JSON when you create the client** — the secret is shown once and Google will not let you re-download it later (recovery means Reset secret / a new client; see [`docs/google-setup.md`](./docs/google-setup.md) §A.4):

```toml
[profiles.personal]
provider = "google"
default_tz = "..."
google_oauth_client_file = "~/path/to/google-oauth-desktop-client.json"
tags = ["@personal", "personal", "google", "gmail"]
```

`blumkin auth login` records the signed-in address as `email = "..."` in that profile the first time (display only - it is never used to pick a profile, and never rewritten afterwards). `blumkin profiles list` shows it, so two profiles are tellable apart at a glance; `blumkin doctor` warns if the profile is later signed in as a different account.

`blumkin --profile NAME profiles set-email [--email ADDRESS]` records or corrects that address explicitly. Unlike the automatic fill, it overwrites an existing value, and with no `--email` it resolves the signed-in address; it is the way to fix the drift `blumkin doctor` reports. `blumkin --profile NAME profiles set-address` stores an optional physical address the same way for browser tasks that need one (see [docs/browser-tasks.md](docs/browser-tasks.md)); it is asked for at a hidden prompt (or read from standard input with `--stdin`; `--address TEXT` works but lands in shell history and `ps`, and `--clear` removes it), never printed back, and left out of every listing.

Optional: set `client_id` in toml as well; when omitted it is read from the JSON. Keep the client JSON mode `0600` and outside the repo.

Optional non-secret overrides (issue #368): `google_auth_uri`, `google_token_uri`, and `google_redirect_uris` may also be set in toml, each taking precedence over the same field in the Desktop client JSON, which in turn takes precedence over blumkin's own defaults (`https://accounts.google.com/o/oauth2/auth`, `https://oauth2.googleapis.com/token`, `["http://localhost"]`). Most setups never need these — they exist for non-standard endpoints/redirects. `blumkin auth setup` takes the same three as `--auth-uri`, `--token-uri` and `--redirect-uri` (repeatable), for a Google profile only.

**Optional: vault `client_secret` in the OS keychain instead of a file (issue #368).** `client_secret` is never accepted in toml, but it no longer has to live in the Desktop client JSON either. The guided path does both the ingest-and-split in one step:

```bash
blumkin --profile personal auth setup --yes \
  --from-file /path/to/google-oauth-desktop-client.json
```

For a client secret kept out of the file, `blumkin auth setup --stdin` reads it from standard input (Google only, without `--from-file`); `--from-file` reads the downloaded Desktop client JSON.

Or vault it directly with:

```bash
blumkin auth set-app-secret --kind google_client_secret --from-file /path/to/google-oauth-desktop-client.json
```

Once vaulted, it takes precedence over any `client_secret` still in the file, and `google_oauth_client_file` itself becomes optional: with `client_id` (and, if needed, `google_auth_uri` / `google_token_uri` / `google_redirect_uris`) set in toml, the profile no longer needs the Desktop JSON at all. `blumkin auth set-app-secret --kind google_client_secret --delete` removes the vaulted value (the Desktop JSON, if still configured, keeps working as before).

**Coverage.** Google runs `auth`, all of `calendar` (`update` attaches a Meet link instead of a Teams link; `create` takes the same `--repeat` recurrence flags), all of `mail` reads and writes, `people resolve` (own contacts, plus the Workspace directory on a Workspace account), `chat` `find` / `last` / `send` / `edit` / `delete` / `attachments`, and `docs create` (a native Google Doc via the Docs API; `--folder` targets a folder blumkin itself created). `meeting get` / `meeting transcription` are stubbed by design — Google Meet transcript access is deliberately not implemented ([`docs/DECISIONS.md` D8](./docs/DECISIONS.md)). A few option-level combinations also still fail closed on a Google profile: `mail list` / `mail inbox` `--importance` / `--has-attachments` / `--orderby`, and `calendar suggest --treat-tentative free`. Everything else fails closed with a clear error.

**Provider differences.**

- `mail folders` lists Gmail labels that act as folders; `mail list --folder` on Google accepts only `inbox`, `sentitems`, `drafts`, `deleteditems` and `junkemail`; `archive`, `outbox`, a folder id and a custom name are Microsoft only.
- Mail writes need the `gmail.compose` scope — re-run `blumkin auth login` once after upgrading or those calls exit `4` (`missing_scope`).
- Chat `attachments` are listed but Drive-backed files are not downloadable.
- A returned draft `id` is the Gmail draft id; `attachments[].id` is `null` (Gmail carries attachments inside the raw message).
- `mail attachments` and `mail get` list Gmail attachments by their stable MIME part id (Gmail's own attachment id changes on every fetch), so an id from one listing still downloads later; this holds when Gmail supplies a MIME part id, and a part without one is listed by Gmail's own id, which can change between fetches.
- A message sent from a Google profile goes out from the Gmail account's default send-as address, which can be an alias rather than the address you signed in with, unless the draft already names another From or a Reply-To (Gmail sends an existing draft as it is). On Google, `mail send-draft` returns `sent` (the draft id), `message_id` and `conversation_id` (the delivered message and its thread), so the sent message can be found afterwards.

**Token file** (written by `blumkin auth login`): `profiles/<name>/google_token.json`. `graph_timeout_seconds` in toml bounds Google HTTP and token-refresh calls too. Never commit any of these files.

**Drive files.** `blumkin drive upload --file ./avatar.png --folder "Profile" --yes` puts a local file in your Google Drive or OneDrive as a new file (`--name`, `--folder-id` and `--mime-type` are optional); `drive download --id ID --out ./downloads/` and `drive export --id ID --to ./doc.pdf` bring files down. An upload never replaces a file and refuses a name already taken in the folder (Google Drive has no create-if-absent, so a concurrent upload of the same name could still duplicate), notifies no one, and refuses a file that is a hard link, inside blumkin's own config directory (tokens), in `~/.ssh`, `~/.aws`, `~/.gnupg` or `~/.config/gcloud`, an `.env` file, `~/.netrc` or the Google OAuth client file. The file is opened once and that open file is what is sent. Downloads and exports are saved as new files with mode 0600 and never overwrite. Large files use the service's resumable upload (Google) or a chunked upload session that is retried when the service is busy (OneDrive). Microsoft needs the same `docs_scopes` grant (`Files.ReadWrite`) as the other `drive` verbs; Google needs no new consent. Tab completion covers the verbs, their options and common `--mime-type` values, and leaves paths to your shell.

**Local document reads.** `blumkin docs read --path ./file.pdf --json` reads a local PDF/DOCX/XLSX/image already on disk (for example from `drive download`, `drive export`, `mail attachments download`, or `chat attachments download`). It refuses files larger than 25 MB. PDF text extraction is built in. Two optional extras add more, and every missing-extra message names the command that matches how blumkin was installed (`pipx install --force 'blumkin[xlsx]'`, `uv tool install --force 'blumkin[xlsx]'`, or the editable form for a checkout); `blumkin doctor` lists which extras are present and what each unlocks (a third, `onepassword`, is described under 1Password secrets):

```bash
pipx install --force 'blumkin[xlsx,ocr]'
```

A forced reinstall keeps only the extras it names, so the hints list the ones already installed too. For an editable uv install it is `uv tool install -e '.[xlsx,ocr]' --force`, and from a source checkout `uv sync --extra xlsx --extra ocr`. The old `pdf` extra is kept as a no-op alias. A scanned PDF read with `--ocr` needs the `ocr` extra.

Images (`.png`/`.jpg`/`.jpeg`/`.tif`/`.tiff`/`.bmp`/`.webp`) are always OCR'd - there is no text layer to fall back to, so `--ocr` is implicit for them and cannot be passed. They only need the `ocr` extra (not `pdf`), and only the `tesseract` binary (not `poppler`, which is PDF-only):

```bash
pipx install --force 'blumkin[ocr]'
```

The `ocr` extra also needs system binaries on macOS - `tesseract` for both PDF and image OCR, `poppler` for PDF page rendering only (image OCR does not need `poppler`):

```bash
brew install tesseract poppler
```

A photo is prepared before it is read: turned upright by its EXIF orientation, shrunk when wider than 2400 pixels, straightened when the print runs a few degrees off level, and read both cleaned up and as it is. When both reads leave next to nothing (a shadow or a bed sheet behind the paper), it is retried with the background flattened and with other page-layout modes before giving up. A receipt photo that still reads empty is reported as `needs_manual` with `No text was detected in this photo after N OCR passes`, so an agent knows that a manual reading is needed rather than that the fields were merely doubtful.

**Prompt-injection flagging.** `docs read` and `mail get` scan extracted text/body content for common prompt-injection patterns (instruction-override phrasing, zero-width/bidi-override characters, link-label/URL mismatches, role-impersonation blocks, base64 blobs next to "decode/execute" triggers). Detection is heuristic and advisory only: it never blocks, redacts, or alters the returned content. A match adds an `injection_warning` field to the JSON payload (`null` when clean) and a `⚠️ POSSIBLE PROMPT INJECTION DETECTED` banner to human-formatted output, so the caller can decide whether to act on the content. See issue #282 for the full design and deferred scope (no LLM-based detection, no hard-block/confirmation wiring in v1).

## Browser-assisted tasks

For chores with no API, such as filing an expense report or filling in a time sheet, blumkin drives a browser **you** sign in to. You create a dedicated profile (`blumkin browser profile create expense-report`), launch it (`blumkin browser launch expense-report`) and sign in by hand; blumkin never sees your credentials. An agent then fills in the form and uploads your receipts over the Chrome DevTools Protocol (Playwright), and **stops before submitting**: the task ends by telling you what to review and which button to press.

Chrome, Edge and Chromium are supported; set `[browser] default = "edge"` in `config.toml` (Chrome is used when it is unset or not installed; a work or school account needs Edge), and declare what each task may click under `[browser.tasks.<task>]`. `blumkin browser init-task` writes a starting policy from a built-in template (`expense-report`, `time-sheet`, `teams-transcript` or `generic` for a plain web app). The ready-made skills are `expense-report`, `time-sheet` and `teams-transcript`.

What a task policy can say, beyond the allowed hosts and controls:

- `allowed_links` lets a task click record links that run script (a list of `Time Period *` rows), and `browser_args` adds switches to every launch (for example a DNS host-resolver rule or DNS-over-HTTPS); only an allow-list of switches is accepted, and a config with any other is refused when it loads.
- `require_browser_account` names the account the browser profile itself must be signed in to (the profile's own sign-in, not the web login). Every command that drives the page refuses with `browser_not_signed_in` until it is, `launch` and `status` print the account the profile holds, and `blumkin doctor` warns about a task whose profile lacks it. Pages of a site that needs the browser signed in render wrongly and lose saves otherwise.
- Tasks of one account can share one signed-in profile with `blumkin browser profile share`.
- A ledger tracks one trip or period across sessions (`browser ledger`), a recorded site model (`browser explore`, `browser model`) lets a later session check the page instead of rediscovering it, and `grid`, `card` and `cell` read Oracle data grids and time cards.
- `browser screenshot` and `browser record` capture what happened, with `--mask` to cover elements first, and `browser narrate` adds a spoken cue to a recording.

Setup, the command list, the receipt tools and what blumkin refuses are in [`docs/browser-tasks.md`](./docs/browser-tasks.md), and the threat model is in [`docs/SECURITY-AT-A-GLANCE.md`](./docs/SECURITY-AT-A-GLANCE.md).

## Loop and cron (unattended)

For recurring catch-up (mail receipts into an expense instance, end-of-day time sheet), configure `[loop.triggers.*]` and `[cron.*]` and run `blumkin loop` as a systemd user service (or `blumkin loop run` in the foreground). The runner polls allowlisted mailboxes, drains a local queue, fires due cron entries, journals outcomes, and can mail short notices when a run needs you. A mailed request that needs a model is queued for your own agent session (`blumkin loop pending`, then `blumkin loop finish`), which replies with the Drive link. It does not explore sites or submit forms. Operator guide: [`docs/loop.md`](./docs/loop.md).

## Tests

```bash
uv run pytest -m 'not live'                        # CI-equivalent (mocks / offline)
BLUMKIN_LIVE=1 uv run pytest -m live               # live Graph reads + silent refresh
BLUMKIN_LIVE_GOOGLE=1 uv run pytest -m live_google # live Google reads (Google profile)
BLUMKIN_LIVE_SANDBOX=1 BLUMKIN_LIVE_SANDBOX_TEAM_ID=<team id> BLUMKIN_LIVE_SANDBOX_CHANNEL_ID=<channel id> \
  uv run pytest tests/test_live_channel_sandbox.py   # posts, replies, edits and deletes in a throwaway channel
```

Live tests need `~/.config/blumkin/` by default (override with `BLUMKIN_CONFIG_DIR`): `config.toml`, token cache, auth record, and a usable refresh token. The `live_google` tests instead need a logged-in Google profile (`provider = "google"`). The sandbox test posts to a real channel, so it runs only when `BLUMKIN_LIVE_SANDBOX=1` and both ids of a team and channel made for testing are set (keep them in your shell, never in the repo). It needs a profile with `channel_write_scopes` and `channel_edit_scopes`. It makes one post, one reply and one edit, checks before each send that the draft's resolved team and channel are exactly the sandbox ones, and deletes every post it saw succeed at the end, even when a later step fails; a delete that fails is reported, and a send that raises (which may still have posted) names the run's tag so the leftover can be removed by hand. Never commit those files.

## Security

blumkin acts as **you** over delegated OAuth — no server, no shared secret, no one else's data. Auth and config live only under `~/.config/blumkin/` and are never committed.

- **[`docs/SECURITY-AT-A-GLANCE.md`](./docs/SECURITY-AT-A-GLANCE.md)** — one page: what it touches, the auth model, blast radius, how releases are trusted.
- [`SECURITY.md`](./SECURITY.md) — full policy, response targets, and private vulnerability reporting.

## Docs

- [`PLAN.md`](./PLAN.md) — original v1 CLI design (historical; open questions resolved in-place, current surface documented above and in `docs/DECISIONS.md`)  
- [`docs/DECISIONS.md`](./docs/DECISIONS.md) — standing decisions and the design-artifact index  
- [`CONTRIBUTING.md`](./CONTRIBUTING.md) — review model and the static-analysis / scanning toolchain  
- [`HANDOFF.md`](./HANDOFF.md) — open Identity/scope-grant follow-up (WO1162425) referenced from runtime scope errors  
- [`AGENTS.md`](./AGENTS.md) — contributor / agent ground rules  
- [`RETROSPECTIVE-M1.md`](./RETROSPECTIVE-M1.md) — M1 ship retrospective (#11)  
- [`docs/agent-onboarding.md`](./docs/agent-onboarding.md) — step-by-step for an agent to run blumkin from the source tree, from a clean machine or an existing config (profiles, sign-in, MCP registration)  
- [`docs/agent-integration.md`](./docs/agent-integration.md) — using blumkin from Grok / Pi / Copilot CLI, and the frozen `skills list --json` contract  
- [`docs/browser-tasks.md`](./docs/browser-tasks.md) - browser-assisted tasks: setup, commands, receipts, what is refused  
- [`docs/loop.md`](./docs/loop.md) — unattended loop / cron runner: config, systemd, notices, kill switch  
- [`docs/outbound-message-policy.md`](./docs/outbound-message-policy.md) — what blumkin refuses to send (bare links, fonts, recipients) and how to override  
- [`docs/microsoft-personal-setup.md`](./docs/microsoft-personal-setup.md) — a personal Microsoft account from scratch  
- [`docs/operator-config.md`](./docs/operator-config.md) — optional `~/.config/blumkin/*.md` operator-context files (`email-context.md`)  
- [`docs/RELEASING.md`](./docs/RELEASING.md) — release flow, PyPI trusted publishing, rollback  
- [`docs/google-setup.md`](./docs/google-setup.md) — Google Cloud Desktop OAuth + blumkin Google profile  
- [`.agents/skills/blumkin/SKILL.md`](./.agents/skills/blumkin/SKILL.md) — canonical Pi / agent skill (also consumed directly by [pi.dev](https://pi.dev) — see [`integrations/pi/`](./integrations/pi/))  

## License

MIT © 2026 Henrique Andrade ([GitHub's thehcma](https://github.com/thehcma)) — see [`LICENSE`](./LICENSE).
