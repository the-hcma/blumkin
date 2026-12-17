# Evaluating the agent setups: flat, indexed and skills only

blumkin can be given to an agent in three ways: the flat MCP tool list (one tool per skill), the indexed MCP mode (`--tool-mode indexed`: search, describe, call), or the shipped skills with the CLI (an index skill plus one skill per domain). This page says how they are compared and what has been measured, so a later change can be compared with it.

## Method

- `evals/skills_setups_tasks.json` holds six tasks, one skill each: draft a mail, find a free time, react to a chat message, read a receipt, list a domain's skills and search mail. Each names the skill ids that do the job, the queries an agent would type into `skills.search`, and the domain skill file that should show the command. The offline harness never calls a skill; a live run must stop before any call that writes or notifies (the mail draft and the chat reaction included) and score the choice, not the effect.
- `evals/skills_setups.py` measures, with no network and no model, what each setup puts in front of the agent: the context in estimated tokens (characters divided by four, the same rule for every setup), whether the right skill is reachable, and the round trips the route takes. Run it with `uv run python evals/skills_setups.py` (add `--json` for the raw numbers).
- `score_run` in the same file scores a live run from the skill ids the agent used, in order: the first choice, whether it was right, the turns and the wrong choices. A call is a skill id, a CLI command as shown (`blumkin chat react ...`, for a skills-only run) or `skills.call:ID` for the indexed mode; each is scored as the skill it names. Lookups (`profiles.list`, `skills.describe`, `skills.domains`, `skills.list`, `skills.search`, and the bare program, as in `blumkin --version`) and a task's `prerequisites` (a read that must come first, such as `chat.last` before a reaction) are turns, not choices, unless the task accepts them (listing a domain's skills is `skills.search` itself), and `reached` says whether an accepted skill was chosen at all.

## What was measured (offline)

The flat tool list is 85 tools and about 13,600 estimated tokens (an earlier measurement, counted another way, gave about 15,900); the four tools an indexed client lists (the three index tools and `profiles.list`) are about 370. Per task, with the tokens the agent holds for that task:

| task | flat (tokens, trips) | indexed (tokens, trips) | skills only (tokens, trips) |
| --- | --- | --- | --- |
| draft a mail | 13625, 1 | 1744, 3 | 6337, 1 |
| find a free time | 13625, 1 | 731, 3 | 6952, 1 |
| react to a chat message | 13625, 1 | 786, 3 | 6335, 1 |
| read a receipt | 13625, 1 | 2121, 4 | 5142, 1 |
| list a domain's skills | not applicable | 1585, 1 | 4095, 1 |
| search mail | 13625, 1 | 966, 3 | 6337, 1 |

The indexed numbers come from the server's own search and describe handlers over the skills the server offers, so they are what a client of `--tool-mode indexed` receives for these calls: the index tools and `profiles.list`, the result of each search, and the describe of the skill found. They are for a server with one profile: with two or more, a `profile` choice is added to every flat tool and to `skills.call`, which raises the absolute numbers (the flat list the most). The server's own instruction text is not counted in either setup.

What the numbers say:

- Every task is reachable in every setup. The flat setup has no skill for the listing task because the tool list is the listing.
- The indexed setup holds the least context for every task, between about 700 and 2,200 tokens against 13,600 for the flat list. Its cost is round trips: a task that needs a skill is three (search, describe, call) at best, and a first query that finds nothing (`receipt` for reading a receipt) makes it four, against one for the other two. Listing a domain's skills is one trip, because `skills.search` with `domain` set does it (about 1,600 tokens for the mail domain).
- The skills-only setup holds about the same context whichever task it serves, because it always loads the index and one domain skill.

## What was measured (live)

`evals/skills_setups_live.py` runs a model on each task in each setup and scores what it chose with `score_run`. Nothing it asks for is run: the flat and indexed setups talk to a stub server that lists blumkin's real tools but only records each call (its `skills.search` and `skills.describe` are the server's own offline handlers, and in the indexed setup it sends the same initialization instructions the real server does: the domains with their counts and the search, describe and call steps), and the skills-only setup gives the model the shipped skill text and no tools, then reads the command lines in its reply. So a draft or a reaction is never made, and no account is touched.

The runs were made on 17 December 2026 (1:33 PM EST, 18:33 UTC) with Sonnet through `claude --print --bare --setting-sources ""` from an empty directory (so no `CLAUDE.md`, auto-memory, hooks, plugins or user and project settings are loaded, and no file of this checkout is in the working directory), three runs per task and setup, 51 runs in all. A run is the model's first attempt with no hints beyond the task sentence; the placeholder values it invents are not scored.

| setup | first choice right | task reached | turns per run (mean) | wrong picks |
| --- | --- | --- | --- | --- |
| flat | 15 of 15 | 15 of 15 | 1.2 | 0 |
| indexed | 18 of 18 | 18 of 18 | 3.9 | 0 |
| skills only | 18 of 18 | 18 of 18 | 3.3 | 5 |

By task, the mean turns of a run (flat, indexed, skills only):

| task | flat | indexed | skills only |
| --- | --- | --- | --- |
| draft a mail | 1.0 | 4.0 | 3.0 |
| find a free time | 1.0 | 4.3 | 5.0 |
| react to a chat message | 2.0 | 4.3 | 3.0 |
| read a receipt | 1.0 | 6.0 | 3.3 |
| list a domain's skills | not applicable | 1.0 | 3.0 |
| search mail | 1.0 | 4.0 | 2.7 |

What the runs say:

- Every setup picked the right skill first and reached every task, so on these six tasks none of the three is less reliable at choosing. The flat list's size did not cost it a wrong pick.
- The setups differ in turns, as the offline numbers predicted: the flat list is one call (two when a read must come first), the indexed mode is four to six for a task that calls a skill (usually two searches, a describe, then the call) and one for listing a domain, and the skills-only setup is two to five and varies with how much it checks first (`profiles list`, `--version`) and whether it reads the result.
- The five wrong picks are all in skills-only runs and all are extra reads after a correct choice: `calendar check` after `calendar suggest` in each of the three free-time runs, and `mail get` after `mail search` in two of the search-mail runs. They cost a turn, not a mistake, and the counts moved between the matrices run while the harness was being fixed (six, three, four, four, then five), so treat them as small and unstable.
- Twelve of the 18 indexed runs searched twice before describing: the first query was a sentence ("search mail by subject"), which the search matches on ids and summaries, so it returned the domain list. A model that searches by the skill's own word (`search`, `draft`, `free`) needs one search. This is the one finding worth acting on: the search could answer a sentence better.

To repeat the runs: `uv run python evals/skills_setups_live.py --model sonnet --runs 3`. The model runs with `--bare`, which loads no settings or hooks, so it needs a login that works without them; where a run cannot authenticate it stops with claude's own error rather than scoring nothing, and setting `ANTHROPIC_API_KEY` for the run is the fix. It worked here with the signed-in login and no key variable set.

Limits of this evidence: one model, six tasks, three runs each, and tasks that name a single skill. It does not show how the setups compare on a task that needs several skills, on a smaller model, or when the user's request is vague. A first matrix run before two harness fixes (a stub that asked for a go-ahead nobody could give, and a bare `blumkin --version` counted as a wrong choice) is not reported, because those two faults, not the setups, produced its low numbers.

## Not measured

Another model, a task that chains skills, and a vague request. Each needs more live runs with the same harness (`uv run python evals/skills_setups_live.py --model NAME --runs 3`), and until then no setup should be called more reliable on this evidence than the numbers above allow.
