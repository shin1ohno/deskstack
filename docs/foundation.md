# Foundation (stream A)

This page is the reference for the secretary's own state: the ledger, the
decision log, the journal, the question shape and the people map. The
routing, setup and status board sections follow in later steps.

All state lives under `DESKSTACK_HOME` and is written only through
`deskstack.store`, which validates each line against its schema and appends
it. No line is ever rewritten.

## Ledger

`lib/deskstack/ledger.py`, file `ledger.jsonl`, schema
`contracts/schemas/ledger-item.schema.json`.

The ledger holds what the secretary keeps for the owner: commitments,
replies the owner waits for, pending decisions, tracked items, light workers,
drafts waiting for approval and replies the owner owes. Each line is one
event. The current state of an item is the fold of its events.

| Call | Event | Rule |
| --- | --- | --- |
| `open_item(kind, title, **fields)` | `open` | Returns a new `it-YYYYMMDD-xxxx` id that no earlier event uses. The state defaults by kind. |
| `update(item_id, **fields)` | `update` | The item must be open. `kind` cannot change. |
| `close(item_id, reason, result_link=None, state="done")` | `close` | The item must be open. Nothing follows a close. |
| `fold()` | none | `item_id` to the folded fields plus `opened_at`, `updated_at`, `closed` and `closed_at`. |
| `list_items(state, kind, include_closed)` | none | Due ascending, items without a due date last, then most recently updated first. |

`update` and `close` raise `UnknownItem` for an id that was never opened and
`ClosedItem` for a closed item. Neither writes a line.

Default states by kind:

| Kind | State | Next action |
| --- | --- | --- |
| `commitment` | `todo` | none |
| `awaiting_reply` | `waiting` | none |
| `decision_pending` | `needs-user` | `choose` |
| `tracking` | `waiting` | none |
| `light_worker` | `doing` | none |
| `draft_pending` | `needs-user` | `approve` |
| `reply_needed` | `needs-user` | `reply` |

### Gates

- GT20: a `decision_pending` item needs a decider and options that pass
  `questions.validate`. A failing item raises `LedgerError` with
  `gate == "GT20"` and writes nothing. The CLI exits 3.
- GT26: when the decider is not `p-self`, the owner is not asked to decide.
  `open_item` records a `reply_needed` item instead. Its state is `waiting`,
  its counterpart is the decider and its title starts with `依頼文の下書き`.
  A pending decision cannot be moved to another decider by `update`.

## Questions

`lib/deskstack/questions.py`. `validate(options)` returns every broken rule.
A question offers two or three options with keys `A`, `B` and `C`, one option
with key `keep` (leave things as they are), exactly one option with
`recommended: true`, and a non-empty `label` and `cost` on every option.
`summary(options)` gives the journal's `question` fields.

## Decision log

`lib/deskstack/decisions.py`, file `decisions.jsonl`, schema
`contracts/schemas/decision.schema.json`.

`record(decision, reason, decider, source, kind=..., ...)` appends one line.
The `kind` is `decision`, `correction` (needs `category`) or `result` (needs
`refers_to`). `due_for_review(day)` returns the decisions whose `review_on`
falls on that day.

Gate GT21: the source kind must be `conversation`, `cos_ledger` or
`decision_log`. Any other source, such as a document that lists options or a
mail record, raises `SourceRefused` and writes nothing. The CLI exits 3.

## Journal

`lib/deskstack/journal.py`, file `journal.jsonl`, schema
`contracts/schemas/journal.schema.json`.

`begin(origin, subject=..., loop=...)` returns an open entry and writes
nothing. `acknowledge(entry)` adds the time the receipt went back.
`end(entry, lane=..., **fields)` adds the return time and appends one line.
The journal holds subjects and classes only. The subject is cut to 120
characters.

## People map

`lib/deskstack/people.py`. `load(directory)` reads `people.json`,
`meetings.json` and `aliases.json` (default directory
`DESKSTACK_HOME/map`) and validates each entry against
`contracts/schemas/internal.schema.json`.

- `resolve(text)` returns every person the text can name: full name, family
  name, kana or alias, with or without an honorific. Two people with the same
  family name are both returned, so the caller asks which one.
- `meeting_by_alias(text)` returns the meeting series an alias or an exact
  title names, or `None`.

## Commands

All commands print JSON on stdout and messages on stderr. Exit codes follow
`contracts/conventions.md`: 0 ok, 1 check failed, 2 usage error, 3 refused by
a gate.

```
deskstack ledger open --kind <kind> --title <title> [--json '<fields>']
deskstack ledger update <item_id> --json '<fields>'
deskstack ledger close <item_id> --reason <close_reason> [--result-link <link>] [--failed]
deskstack ledger list [--state <state>] [--kind <kind>] [--all]
deskstack ledger show <item_id>
deskstack decide record --decision <text> --reason <text> --source-kind <kind> --source-ref <ref> [--decider p-self] [--kind decision|correction|result] [--review-on <time>] [--category <c>] [--refers-to <id>]
deskstack decide list [--kind <kind>] [--review-due [YYYY-MM-DD]]
deskstack journal begin --origin user|loop [--subject <text>] [--loop L1]
deskstack journal end --entry '<begin output>' --lane direct|light|heavy [--json '<fields>']
deskstack journal show
```
