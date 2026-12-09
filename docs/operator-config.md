# Operator context (`~/.config/blumkin/*.md`)

Optional plain-markdown files that let blumkin (and an agent driving it) act with more of *your* context. They live next to `config.toml` and the token cache. `email-context.md` is **never written or committed by blumkin**; `tasks/<name>.md` templates are read-only unless you use `blumkin tasks create` / `update` / `delete`. Both are absent by default - nothing here changes behaviour until you add a file.

| File / dir | Purpose | Skill |
|------------|---------|-------|
| `email-context.md` | name / alias → address + relationship notes | `blumkin people context` |
| `tasks/<name>.md` | named reusable prompt templates | `blumkin tasks list` / `show` / `create` / `update` / `delete` |

## Location and precedence

Each file is looked up in two places and their entries **combined**:

1. `$BLUMKIN_CONFIG_DIR/<file>` (else `~/.config/blumkin/<file>`)
2. `<config-dir>/profiles/<active-profile>/<file>`

Entries for the same key that **agree** (an address matches; a note fills a blank or is identical) are merged into one. Entries that **clash** - a different address, or two different non-empty notes for one name - are **not** merged: blumkin surfaces each, every one flagged `conflict: true` with its own `sources`, so you (or an agent) can see both and reconcile the files. blumkin never picks a winner. It never edits `email-context.md`; task templates are only written by `tasks create` / `update` / `delete`.

`email-context.md` is in this repo's `.gitignore`, so a config dir that happens to sit inside a working tree will not have it committed by accident. Keep it under version control in your own **private** dotfiles repo if you want history.

## `email-context.md`

A list of people you correspond with. blumkin **does not** turn a name into an address on its own — `--to`, `--cc`, `--with` stay email-only. This file is a lookup surface: `blumkin people context` (and the MCP `people.context` tool) lists it; an agent fuzzy-matches your phrasing against it, **confirms the recipient with you**, then calls `mail draft` / `calendar create` with the real address.

Two row forms are read, and may be mixed in one file:

### Table (documented default)

```markdown
| Name | Aliases  | Email           | Notes                          |
|------|----------|-----------------|--------------------------------|
| Sam  | sammy, S | sam@example.com | Colleague on the Foo project.  |
| Alex |          | alex@example.com | Friend; keep it casual.       |
```

`Name` and `Email` are required; `Aliases` (comma- or `;`-separated) and `Notes` are optional; extra columns are ignored; the header is matched case-insensitively.

### Bullet

```markdown
- Sam (sammy, S) <sam@example.com> - colleague on the Foo project
- Alex <alex@example.com> - friend; keep it casual
```

`- Name (aliases) <email> - notes`. The `(aliases)` group and the `- notes` tail are optional.

A row with no valid email is skipped with a warning; the rest of the file still loads.

### What `notes` is for

`notes` is surfaced verbatim to whoever calls `people context`. It is where tone and relationship context lives ("my manager", "prefers bullet points", "kids — keep it playful") so an agent can pick the right register without you re-explaining each time. It is **not** a secret store — addresses and free text only.

## `tasks/<name>.md`

One markdown file per template under `tasks/`, so each is easy to diff and share. The filename stem is the template name (`tasks/weekly-report.md` → `weekly-report`). `<config-dir>/tasks/` and the active profile's `profiles/<name>/tasks/` are both read. A template that exists in both with any **different** field - title, trigger, input, output, or prompt - is flagged `conflict: true` (with both `sources`), and `tasks show` / `update` / `delete` refuse it until you reconcile. `blumkin tasks create` writes a new file into the profile `tasks/` directory when that directory already exists, otherwise into `<config-dir>/tasks/` (pass `--force` to overwrite). `tasks update --name <n>` changes any of `--title` / `--trigger` / `--input` / `--output` / `--prompt` in place (unspecified fields are preserved). A small change to a long prompt does not need the whole prompt again: `--append-prompt TEXT` adds text after it, and `--replace-old OLD --replace-new NEW` changes one passage (it fails, changing nothing, unless OLD matches exactly once, counting overlapping matches; a `--replace-new` of `""` deletes it); only one of `--prompt`, `--append-prompt` and the replace pair is allowed per call. The result's `path` is the one `tasks list` shows, `real_path` is set when that file is reached through a symlink, and `in_git_repository` says when it sits inside a git repository, so you know to commit it; it refuses a file that holds anything beyond a title, the three one-line fields and the Prompt blockquote (notes, extra headings, a second blockquote set apart from the first by other text; two blockquotes separated only by a blank line are read as one and rewritten as one), because rewriting would drop it, so edit such a file by hand. Files are written atomically and kept private (mode `0600`, new `tasks/` directory `0700`). `tasks delete --name <n> --yes` removes the file and needs the exact template name (`--dry-run` prints the path only and accepts a unique prefix).

```markdown
# Weekly status report

**Trigger:** "weekly report", "status update"
**Input:** the latest thread in the Reports folder
**Output:** five bullets, mailed to the team

**Prompt:**

> Summarise the input as exactly five bullets, most important first.
> Keep each bullet under 20 words.
```

- The leading `# Title` line is optional (defaults to the name).
- `**Trigger:**`, `**Input:**`, `**Output:**` are one-line fields, all optional.
- Everything in the `>` blockquote after `**Prompt:**` is the prompt body.
- A file with no `**Prompt:**` blockquote still lists, with a warning on stderr. One whose blockquote is empty lists without that warning. Either way `tasks list --json` carries a `problems` entry (`missing_prompt` or `empty_prompt`), so one malformed file never hides the others. `tasks show` refuses both with a usage error that names the file and the format instead of returning an empty prompt, so an agent cannot take a task with missing instructions for a success. `tasks list` and `tasks show` never rewrite a file. To fix one, add the `**Prompt:**` line and a `>` blockquote by hand; `tasks update --prompt` also works on a file that holds only the template fields (the title, `Trigger:`, `Input:`, `Output:`), with a missing `**Prompt:**` line or an empty blockquote, and adds the block, and it refuses a file that holds anything else, so a hand-written workflow with headings and steps is never dropped.

### Browser tasks keep your own values here

A task that drives a browser (`expense-report`, `time-sheet`; see [`browser-tasks.md`](./browser-tasks.md)) keeps everything personal in its `tasks/<name>.md` file: the form URL, the receipts folder, expense categories, policy limits and default weekly hours. The `[browser]` and `[browser.tasks.<task>]` tables in `config.toml` hold the browser choice and each task's policy (`allowed_controls`, `allowed_hosts`, `block_background_writes`, `extra_deny_names` and `upload_dirs`); everything personal stays in the task file.

### `Trigger:` is a hint, not a matcher

blumkin does **nothing** with `Trigger:` beyond showing it. `tasks list` gives an agent the triggers; the agent matches the user's request to one, **confirms the choice with the user**, calls `tasks show --name <it>`, and runs the prompt itself against whatever input the request implies. blumkin never selects a template, never resolves the input, and never calls a model.

