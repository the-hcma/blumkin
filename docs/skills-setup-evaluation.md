# Evaluating the agent setups: flat, indexed and skills only

blumkin can be given to an agent in three ways: the flat MCP tool list (one tool per skill), the indexed MCP mode (`--tool-mode indexed`: search, describe, call), or the shipped skills with the CLI (an index skill plus one skill per domain). This page says how they are compared and what has been measured, so a later change can be compared with it.

## Method

- `evals/skills_setups_tasks.json` holds six read-only tasks, one skill each: draft a mail, find a free time, react to a chat message, read a receipt, list a domain's skills and search mail. Each names the skill ids that do the job, the queries an agent would type into `skills.search`, and the domain skill file that should show the command. No task notifies anyone.
- `evals/skills_setups.py` measures, with no network and no model, what each setup puts in front of the agent: the context in estimated tokens (characters divided by four, the same rule for every setup), whether the right skill is reachable, and the round trips the route takes. Run it with `uv run python evals/skills_setups.py` (add `--json` for the raw numbers).
- `score_run` in the same file scores a live run from the skill ids the agent used, in order: the first choice, whether it was right, the turns and the wrong choices. Those need an agent, so they are collected by hand and scored with it; the offline checks and their tests run in the hermetic suite (`tests/test_skills_setups_eval_unit.py`).

## What was measured (offline)

The flat tool list is 85 tools and about 13,600 estimated tokens; the three indexed tools are about 300. Per task, with the tokens the agent holds for that task:

| task | flat (tokens, trips) | indexed (tokens, trips) | skills only (tokens, trips) |
| --- | --- | --- | --- |
| draft a mail | 13625, 1 | 5247, 3 | 6337, 1 |
| find a free time | 13625, 1 | 833, 3 | 6952, 1 |
| react to a chat message | 13625, 1 | 909, 3 | 6335, 1 |
| read a receipt | 13625, 1 | 5259, 4 | 5142, 1 |
| list a domain's skills | not applicable | 621, 3 | 4095, 1 |
| search mail | 13625, 1 | 1572, 3 | 6337, 1 |

What the numbers say:

- Every task is reachable in every setup. The flat setup has no skill for the listing task because the tool list is the listing.
- The indexed setup holds the least context for most tasks, but not always: a query that matches many skills (`draft` matches every mail and chat draft skill) returns a large result, and a first query that finds nothing (`receipt` for reading a receipt) costs a fourth round trip. The route is three round trips at best (search, describe, call) against one for the other two.
- The skills-only setup holds about the same context whichever task it serves, because it always loads the index and one domain skill.

## Not measured

Whether an agent picks the right command more often, or in fewer turns, in one setup than in another is not measured: it needs live runs of a model on these tasks, scored with `score_run`. Until those exist, the context numbers above are the only comparison, and no setup should be called more reliable on this evidence.
