---
name: blumkin-people
description: >-
  Resolve a name to an email address through the blumkin CLI before inviting or messaging someone: the operator's contact context, then the directory.
---
# Blumkin people

Part of the `blumkin` skill set: read the `blumkin` skill first for the cold start (binary, profiles, auth), the confirmation rule for anything that notifies someone, and the authoring style. Every command here is run as `blumkin ...` on `PATH`; add `--json` where the command takes it (`blumkin COMMAND --help` says; `secret run` and `secret copy` do not).

- People (names -> address): blumkin never turns a name into an address for you; `mail --to` / `--cc` / `--bcc` and `calendar --with` are email-only; `chat --with` takes a name and finds the chat itself.
  1. `blumkin people context --json` — the operator's `email-context.md` (name, aliases, email, notes). Fuzzy-match the user's phrasing against it yourself. An entry with `conflict: true` has clashing copies across files — ask the user, do not pick one.
  2. If nothing fits, `blumkin people resolve --name "Display Name" --json` (Microsoft: Graph directory, needs `wo1162425_scopes`; Google: contacts plus the Workspace directory, no flag needed).
  3. **Confirm the concrete recipient(s) with the user** ("draft to Sam — sam@example.com?") before you compose or invite.
  4. Call `mail draft` with the real address, or `calendar create` then `calendar update --with` the real address to invite them.
- People (Graph search on Microsoft; People API on Google, which needs no WO1162425 flag): `blumkin people resolve --name "Display Name" --json` (optional `--email` for reverse / exact filter). On Microsoft, requires `wo1162425_scopes` + Graph `People.Read` (on the augmented WO1162425 ask; whether the tenant has granted it varies, so check `blumkin doctor --json` and the active tenant's consent before turning the flag on, then wipe the cache and `auth login`). Uses Graph `/me/people`. On **exactly one** match, `person.email` is the address to use, and `person.phones` lists the contact's phone numbers when it has any (a lookup of a number is read-only; never copy one into a message to someone else). A single match with no email is refused with an error that says a match was found, not that nobody matched. On **zero** matches: exit `5` / `not_found`. On **multiple** matches: stdout carries `ambiguous: true` and the candidate list, exit `2` / `usage_error` — **ask the user which person** (or demand an exact email); never pick a winner and never compose/invite until confirmed.

- Narrowing: `blumkin people context --name "Sam" --json` shows one contact from the operator's context by name or alias, and `blumkin people resolve --name "Sam" --top 5 --json` limits how many directory results are considered (at most 50).
