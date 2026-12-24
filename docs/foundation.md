# Foundation (stream A)

This page is the reference for stream A: the secretary's own state (the
ledger, the decision log, the journal, the question shape and the people
map), routing, setup and the guardrail settings. The status board has its own
section below.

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
`ClosedItem` for a closed item. Neither writes a line. The one event after a
close is `mark_seen(item_id)`: an `update` with only `next_action: none`,
which takes a finished item off the status board's done column.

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
`with_route(route, lane, fields)` copies what the weekly metrics need from the
routing decision: the work type, the model, the first choice, the reason for a
fallback, the skills with their tokens, and the move to the heavy lane.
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

With `DESKSTACK_RUN` set, a command that writes exits 3 and changes nothing when
that run is not a current one (gate GT27, `docs/loop-l1.md`).

```
deskstack ledger open --kind <kind> --title <title> [--json '<fields>']
deskstack ledger update <item_id> --json '<fields>'
deskstack ledger close <item_id> --reason <close_reason> [--result-link <link>] [--failed]
deskstack ledger list [--state <state>] [--kind <kind>] [--all]
deskstack ledger show <item_id>
deskstack decide record --decision <text> --reason <text> --source-kind <kind> --source-ref <ref> [--decider p-self] [--kind decision|correction|result] [--review-on <time>] [--category <c>] [--refers-to <id>]
deskstack decide choose <item_id> A|B|C|keep --source-ref <ref> [--reason <text>]
deskstack decide list [--kind <kind>] [--review-due [YYYY-MM-DD]]
deskstack draft propose --action <action> --target '<json>' --payload '<json>'|- --reason <text> --source-ref <ref> [--source-kind conversation]
deskstack draft list [--all]
deskstack draft show|approve|discard <draft_id>
deskstack journal begin --origin user|loop [--subject <text>] [--loop L1]
deskstack journal end --entry '<begin output>' --lane direct|light|heavy [--route '<route output>'] [--json '<fields>']
deskstack journal show
```

## Routing

`lib/deskstack/routing.py`, table `config/routing.json`, output schema
`contracts/schemas/route.schema.json`.

The model gives facts. The table gives the lane. `route(facts, work_type,
approved=..., harness_model=..., tags=..., light_failures=...)` returns the
decision.

1. Any of `writes_repo`, `outbound_or_irreversible`, more than one
   deliverable, `independent_check` or `unsure` makes the lane `heavy`
   (gate GT19). The work type `develop` is always `heavy`.
2. With none of them and `answerable_from_context`, the lane is `direct`.
3. A light request that failed its acceptance check twice
   (`light_failures >= 2`) is `heavy` with reason `retry_exhausted`
   (gate GT18).
4. Everything else is `light`.

`acknowledge_first` is true for the heavy lane only. The heavy lane's model is
`chief-of-staff`, because the controller chooses its own.

### Models

`lib/deskstack/models.py`, table `config/models.json`. `choose(work_type,
approved, harness_model, producer_model=None)` returns the highest-ranked
approved model. A model that is not the first choice carries
`fallback_reason: not_approved`. With no approved candidate the harness model
is used with `fallback_reason: harness_default`. Gate GT17: `choose` never
returns a model outside the approved list other than the harness model.
For `review`, the ranking is the `dig` ranking without the producer's vendor,
then the producer vendor's other models.

### Skills

`lib/deskstack/skills_index.py`, index `config/skill-index.json`.
`select(work_type, tags)` returns the skills whose `use_for` names `type:<work
type>` or `tag:<tag>`. The tag `meeting_prep` selects `meeting-prep`,
`p1-decider`, `p3-numbers` and `p4-reversibility`. All ten skills have
content. The table in `skills/secretary/SKILL.md` says which tag a request
gets: `post_meeting`, `request_letter`, `decision_notice`, `decider`,
`decision`, `guardrail`, `goal` or `numbers`. The work type `structure` needs
no tag. `provisional: true` marks a skill that is still on trial.

### Worker brief

`lib/deskstack/worker_brief.py`, command `deskstack brief --request '<json>'`.
The first line tells the worker to read
`skills/secretary/references/worker-rules.md`. Decisions are copied from the
decision log with their source. The `Skills:` line equals
`skills_index.select` for the request.

## Environment and setup

`lib/deskstack/envprobe.py` writes `DESKSTACK_HOME/env.json`
(`contracts/schemas/env.schema.json`) from the owner's `config.json` and the
connector registry. A store is available when `open_connector` opens it. The
harness connector holds records only while a run is open, so there a store
counts as available when the connector can serve it.
`DESKSTACK_SOURCES` overrides the configured stores. Loop candidates come from
`config/loops.json`. L1 needs `calendar`; without it L1 and L5 are not
candidates.

`lib/deskstack/setup_flow.py` keeps a small state machine in `env.json`:

| Step | Call | Result |
| --- | --- | --- |
| ask | `setup_flow.ask(env)` | One question in the question shape, `approval.asked_at` set |
| approve | `setup_flow.approve(env, source_ref)` | `approval.approved_at`, `approval.loops`, a decision-log line of category `loops:all`, `watch_until` 14 days later |
| decline | `setup_flow.decline(env, source_ref)` | The approval is taken back, a decision-log line of category `loops:none`; the command also takes the timer off |
| register | `setup_flow.register(env, loops=None, take_over=False)` | One timer on this PC |

The approval covers every loop that is a candidate and implemented, also one
that becomes so later: each tick of the timer brings `approval.loops` up to
date (`setup_flow.settle`). Gate GT16: `register` is refused (exit 3) and
writes nothing before approval, after `decline`, for a loop that is not
approved, and when the timer belongs to another `DESKSTACK_HOME` or was
registered by another PC that uses the same one.

`lib/deskstack/scheduler.py` registers the timer: a systemd user timer on
Linux, a launchd agent on a Mac. Every ten minutes it calls
`deskstack setup tick`, which calls `deskstack loops run`. Registering again
renews the same timer. Each PC has a `DESKSTACK_HOME` of its own, so deskstack
cannot see a timer on another PC. The question and the output of `register`
say so, and the owner confirms that this PC is the only one.

`scheduler.problem(now)` names what the owner should know. The status board
shows it as one row, and the SessionStart hook says it once:

- The timer had no successful tick for more than 30 minutes. Only working hours
  count, and only the time that the PC was awake. A tick is not successful
  while the newest run of an approved loop failed or was cut off.
- The timer starts another installation of deskstack, as after an update of the
  plugin. `deskstack setup register` switches it over.

## Guardrail settings

`lib/deskstack/settings_gen.py`, input `settings/guardrails.json`, command
`deskstack setup settings [--tool-classes <file>] [--server <name>]`.

| Tool class | Permission |
| --- | --- |
| `read`, `self_only`, `handoff` | `allow` |
| `draft_only`, `gated`, `self_only_if_no_attendees` | `ask` |
| `hard_deny`, and any unknown class | `deny` |

`handoff` (`cos_start_controller`) is allowed because it starts the heavy lane
and sends nothing outside. `self_only_if_no_attendees` asks because a
permission rule cannot see the attendee list (the agent-tier eval settings
alone decide it with a hook; see docs/evals.md). The output also carries the
`autoMode.soft_deny` and `autoMode.hard_deny` rules for the owner's real
connectors, and puts every write tool that `connectors` in the same file lists
under `ask`. Gate GT22 is tested in `tests/a/test_settings_gen.py`. deskstack
prints the settings and never writes the owner's settings files.

Further commands:

```
deskstack route --work-type <type> --facts '<json>' [--tag meeting_prep] [--light-failures N] [--producer-model M]
deskstack env probe|show
deskstack setup ask|approve --source-ref <ref>|decline --source-ref <ref>|settings
deskstack setup register [--loops L1] [--take-over]|unregister|tick
deskstack brief --request '<json>'
```

## Status board

`lib/deskstack/board.py`, `lib/deskstack/cos_reader.py`, command
`deskstack board`, contract `contracts/board.md`, schema
`contracts/schemas/board.schema.json`.

`cos_reader.read(config)` returns a `CosRead` with `mode` `dump_command`,
`dump_file`, `absent` or `error`. With `cos.board_rb` it runs
`ruby <board_rb> --dump-json --no-gh` with no stdin and a 30-second timeout.
With `cos.dump_file` it reads that file. Setting both is an error. The reader
drops the dump's `secretary` section, because `board.build` reads the item
records itself through `lib/deskstack/ledger.py`.

Gate GT14 (`contracts/board.md`): deskstack writes only item records to the
unified ledger, and it reads task records only through the Agent Board's JSON
export. `tests/a/test_cos_readonly.py` checks the gate in two setups:

- Without `ledger.root`, the test fails if reading the dump and building the
  board open any file under the CoS state directory, run any command other
  than the dump command, or change that directory.
- With the `config.json` key `ledger.root` set to a CoS state directory that
  uses the files store, an item write adds only `.lock` and `items/` at the
  root and opens or changes no task record. Building the board then changes
  nothing under the root and opens no task record.

`board.build(cos, items=None)` places each row in one column:

| Column | CoS row | Secretary item |
| --- | --- | --- |
| `you` | in `needs_you[]` | state `needs-user` |
| `working` | section `working`, phase not `waiting` (phase `stalled` sets `stalled`) | state `todo` or `doing` |
| `done` | section `idle`, phase `done`, `recent` true | state `done` or `failed`, finished within 7 days, not marked seen |
| `waiting` | phase `waiting` | state `waiting` |

Cancelled CoS rows and older finished items are not shown. A CoS row that
lacks `id`, `topic`, `phase` or `section` goes to `errors`, and the other rows
still render. A `light_worker` item with no event for 10 minutes is
`stalled`. The `you` column is ordered by due date, the others by last update.
A failed secretary item shows in `done` with state `failed`, because it is
finished and the owner should see it once.

Gate GT15: each item keeps only the fields of
`board.schema.json#/$defs/item`, and free text is cut to 120 characters.

Outputs: `render_markdown(board)`, the board JSON, and
`render_agent_board(board, cos)`, which returns the CoS dump unchanged plus
one `secretary` group and the secretary `needs-user` rows appended to
`needs_you`. `--format agent-board-html` passes that JSON to the Agent Board's
own `Board.page` and writes `DESKSTACK_HOME/board.html` with mode 0600.

`deskstack board --check <board.json>` builds the board again from the
sources and prints how many items changed column, state or title since the
given board (measurement M-s4). It exits 1 when any item differs.

## Hooks and monitor

`hooks/hooks.json` registers one script, `hooks/session_hook.py`, for every
session of a user who installed the plugin. Its docstring has the table of
events. In short:

- The session that holds the turn of a loop keeps what it reads from the
  calendar, mail and issues (`deskstack ingest save`), and every connector
  tool that `settings/guardrails.json` does not list as a read is denied.
- `deskstack loops begin` binds the run to its session. The binding holds
  until `loops end` or a newer run, also past the deadline of the run.
- Any other session with the owner shows the queued notices when it opens and
  at each prompt, as many at a time as Claude Code can show.
- When such a session opens and the timer of the loops does not work, it also
  says so in one line. The same problem is told once.

`monitors/due_today.py` starts with the secretary skill and tells an open
session which ledger items are due today.

## A4 helpers and eval drivers

Product helpers the drivers use (each one is what the secretary skill calls):

- `decisions.decide(item_id, key, source_ref)` (`deskstack decide choose`): the
  owner picked an option in the conversation. One decision line (source = conversation), the item
  closed as `decided`, and a `chat_post` draft announcing it. Refuses a
  closed item, an unknown key and an item someone else decides.
- `decisions.import_cos_decisions(dump)`: timeline entries starting
  `owner decision:` in a CoS board dump become decision lines with source
  `cos_ledger`, ref `<task id>@<time>`. Notes are skipped; a ref already in the
  log is skipped, so every L1 tick may call it. The CoS side is only read.
- `ledger.redirect_foreign_decisions()`: GT26 for items already in the
  ledger. A pending decision with another decider is closed as `superseded`
  and replaced by a `reply_needed` item on that person.
- `ledger.recheck_awaiting(connector)`: every open `awaiting_reply` item is
  read again (principle 22). A message from the counterpart in the source's
  thread after `since` closes it as `reply_received` with a link; every
  checked item gets `seen_at`.
- `ledger.note_awaiting(counterpart, title, due, source, links)`: one
  awaiting item per counterpart; an open one is updated, not duplicated.
- `ledger.due_from_phrase(text)`: "金曜まで" and "来週水曜まで" to a time at
  18:00; None when the text names no weekday.
- `routing.guess_work_type(text)` and `routing.guess_tags(text)`: first
  guesses from `config/routing.json` (`work_type_hints`, `tag_hints`).
- `journal.fork_mark(cos_task_id, tab, next_return)`: the fork mark of the
  heavy lane, stored in the journal's `fork`. The board row of forked work
  comes from the CoS ledger; the secretary opens no ledger item for it.
- `board.notify_finished(board, loop)`: one immediate notice per item that
  reached `done`; the same facts are not noticed twice (GT03).
- `people.PeopleMap.resolve_one(text)` (an alias wins over a shared family
  name; otherwise one match or None) and `meeting_in(text)`.

Eval drivers: `lib/deskstack/evals/drivers/foundation.py`, one function per
case owned by A (C2 conventions). Where a step is the worker's or the agent's
(the request letter text, the owner's own calendar block) the driver stands
in with a fixed result; the agent tier checks the real one. Cases without unit
checks (D-4, G1-1, G2-1, G3-2, G4-2) return no assertions.

G3-1 runs in the `opus-only` fixture environment. In `claude-only` the first
choice for `structure` (claude-fable-5.2) is approved, so nothing falls back;
`opus-only` approves only claude-opus-5.5, so the case exercises the fallback
and its recorded reason. The driver is unchanged.
