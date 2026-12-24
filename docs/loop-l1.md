# Loop L1: meeting briefs

Loop L1 finds the meetings of the next working day, sorts them, asks the
owner one question about the sort, prepares a brief for each meeting worth
preparing, and tells the owner at the right time. Outbound actions stop at a
draft.

This page is reference for the scripted half. The model's steps live in
`skills/secretary/references/loop-l1.md` and `skills/meeting-prep/SKILL.md`.

## Modules

| Module | Owner | What it holds |
| --- | --- | --- |
| `lib/deskstack/loops/l1.py` | B | Classify, triage, packet, skeleton, brief validation, notice plan |
| `lib/deskstack/loops/schedule.py` | B | When a loop is due |
| `lib/deskstack/loops/lease.py` | B | Which run may write, and until when (gate GT27) |
| `lib/deskstack/digest.py` | B | Flush of notices queued while no session was open (LC-1) |
| `lib/deskstack/commands/l1.py` | B | `deskstack l1 ...` |
| `lib/deskstack/commands/loops.py` | B | `deskstack loops ...`, the start of an unattended session |
| `lib/deskstack/commands/digest.py` | B | `deskstack digest flush` |

## When a run starts

One timer, registered with `deskstack setup register`, calls
`deskstack setup tick` every ten minutes. That command brings the approved loops
in `env.json` up to date and calls `deskstack loops run`, which starts a loop
when all of these hold:

- The loop is `implemented` in `config/loops.json`, approved in `env.json`,
  and not switched off.
- One of its times has passed. The times come from `schedule`. Without
  `schedule` they come from `interval_minutes` and `batch_at`. Repeats stay
  between 09:00 and 19:00, Monday to Friday unless `weekdays` says otherwise.
  The last fixed time of L1 is its batch time. `l1.batch_at` in
  `DESKSTACK_HOME/config.json` moves that time, for the timetable and for the
  choice of the day that a run prepares.
- No run that started at or after that time succeeded. Any number of missed
  times make one run.
- When runs since that time failed or were cut off, the last of them started
  long enough ago: 30 minutes after one such run, and twice as long after each
  further one. The next time on the timetable starts the count again. Once the
  timer's own runs failed three times in the working hours of a day without a
  success, two hours lie between two tries instead, whatever times pass. The
  first time of a day and each fixed time still get one try. Runs that the
  owner starts by hand do not count as one of the three.

The first `loops run` that sees an approved loop puts it on the timetable.
Times before that moment do not count for it. `after_event` is not supported
yet, and a loop that uses it is reported as failed.

When nothing is due, no model starts. For each due loop, the command starts
one `claude -p` with the arguments of `settings_gen.headless_args`, in the
empty folder `DESKSTACK_HOME/launch`. The session makes the reads of
`l1.reads`, and the plugin's hook saves the answers. When the session has
ended without an error, `loops run` itself runs `deskstack l1 tick --closed`.
That command marks the run as succeeded. The session has 12 minutes and the
command 2, so both end within the turn of 15. The session is also stopped at
the start when a source that the loop requires is not `connected`.

The session reads text that anybody can write. It therefore has only
`ToolSearch` and the reads that its procedure names: no `Bash`, no `deskstack`
command and no write access to `DESKSTACK_HOME`. A sandbox around Claude Code
must not be opened for that folder. It holds the approvals (`env.json`), the
configuration, which can name a program to run (`config.json`), and the queue
of notices.

A sandbox can leave empty folders in `launch`. The start of a run removes them
with `rmdir`, which deletes no content. Anything else stays there and stops
the run.

## What a run reads from the calendar

| Call | When it is not read in full |
| --- | --- |
| Today to the end of the last day that the run may prepare, in one call | The run fails and changes nothing. |
| Each of the 14 days before today, one call per day | The run goes on. The day is a missing day. |

One event that a rule keeps from being read, for example a data loss
prevention rule, makes the whole call fail. A call per day limits that to the
day of the event. `harness.calendar_read` finds the missing days from the
periods that were covered, not from failures, because a call that is stopped
early leaves no record.

`run.json` lists them in `missing_days`. A meeting of a series is `unknown`,
and never `unchanged_recurring`, when a missing day may hold its previous
meeting. The owner hears once of each set of missing days, in a line that
names only the dates.

| `reason` of a failed run | Meaning |
| --- | --- |
| `connector_not_harness` | `connector` in `config.json` is missing or is not `harness`, so the run would read another source. No session starts. |
| `not_connected: <store>` | The session has no connection to a required source |
| `timed_out` | The session was stopped at its deadline |
| `claude_not_found`, `claude_failed` | `claude` is not installed, or it exited with an error |
| `no_result` | The session ended, but `l1 tick --closed` failed, for example because the calendar was not read in full. The message is on stderr. |
| `tick_timed_out` | `l1 tick --closed` was stopped after 2 minutes |
| `launch_folder_not_empty` | `DESKSTACK_HOME/launch` holds a file or a link, belongs to another user, or could not be cleared. Look at what is there and move it away. |
| `wrong_permission_mode` | The session did not start in `dontAsk` mode |
| `no_procedure` | The loop is `implemented` but has no unattended procedure |
| `unsupported_schedule: after_event` | The schedule has a rule that this version cannot follow |
| `error: <type>` | Anything else. The message is on stderr. |

## The turn of a run (GT27)

Each run has a number that only grows and a deadline. The files lie under
`DESKSTACK_HOME/runs/<loop>/` and follow `contracts/schemas/run.schema.json`.
An unattended run lasts 15 minutes at most, a session with the owner 60. A run
file that cannot be read counts as an expired run. A `timetable.json` that
cannot be read makes the loop fail until `deskstack loops on|off` writes it
again, because it may have said that the loop is off.

A command that writes for a loop holds the lock of the loop from its check to
its last write. With `DESKSTACK_RUN` set, it goes on only while that run is
the current one, still running and before its deadline. It exits 3 otherwise.
Without `DESKSTACK_RUN`, a step of the loop is refused while a run is in
progress. `l1 answer` is not, because the owner's decision must not wait.

These commands make the check before they write: `l1 tick`, `l1 notify`,
`l1 brief`, `l1 answer`, `digest flush`, `ingest begin|save|fail|end`,
`decide record`, `ledger open|update|close`, `board --fold`,
`board --format agent-board-html`, `journal end`, `env probe` and
`setup ask|approve|decline|register|unregister`. `loops end` ends only the run
it names, and refuses when `DESKSTACK_RUN` names another one.
`loops off` and `loops on` refuse a number that is not the current run of that
loop, and they always work without one. A command that belongs to no single
loop holds the lock of the loop whose run `DESKSTACK_RUN` names. Without
`DESKSTACK_RUN` it takes no lock and never waits for a run. The one exception is
`digest flush`: it holds the lock of L1, so it waits for a write of L1, but not
for its run. Commands that only read do not check.

## Steps of one run

1. `classify_events(events, now, for_date, missing_days)` compares each meeting of the
   target day with the latest earlier meeting of the same series. The first
   matching change wins, in this order: `self_only` (the source says that
   nobody else is invited), `declined`, `unknown` (a missing day may hold the
   previous meeting of the series), `new` (no series or no earlier meeting),
   `materials_added` (an attachment URL the earlier meeting did not
   have), `agenda_changed` (description differs), `attendees_changed`,
   `time_changed`, and `unchanged_recurring`. Cancelled meetings are left out.
2. `triage(views, choices)` gives each meeting a class:

   | Change | Class |
   | --- | --- |
   | `self_only`, `declined`, `unchanged_recurring` | `no_brief` (gate GT24) |
   | `new` or `unknown` with an attachment, `materials_added`, `agenda_changed` | `prepare` |
   | `new` or `unknown` without an attachment, `attendees_changed`, `time_changed` | `read_only` |

   The owner can change a class through `choices`. The row then has
   `why: user_choice`. A `no_brief` meeting stays `no_brief`. `skip` comes
   only from the owner. The question offers A (the proposal, recommended),
   B (one alternative), and `keep`. When the day has read-only meetings, B
   is to skip them, and the decline or delegate messages become drafts.
3. `collect_packet(view, connectors, ledger_items, decisions, meetings, now)`
   gathers the material: the invitation description and attachments, mail
   and chat with the attendees from the last 14 days, Linear issues that
   match the meeting's map keywords, the latest earlier minutes of the
   series, documents linked to the event, decision log lines whose review
   date is today or the meeting day, and the owner's open commitments to an
   attendee. Every body stays `{"role": "data"}`. Each store read is stamped
   in `seen`. A store with no connector, or one that raises
   `ConnectorUnavailable`, goes to `missing_sources` and is never read as
   empty. A store that was read only in part goes there too, and the packet
   uses the records that were read.
4. `skeleton_brief(packet)` fills the scripted fields. The decider is the
   map's decider for the series, else the organizer, else `p-self`. Reads
   are the linked material, newest first, at most three. Commitments are the
   ledger items from step 3. The model fills `decisions`, `missing_numbers`,
   `reversibility`, and `predicted_points`.
5. `validate_brief(doc, used_stores)` returns the errors of a run document
   (gate GT23). The schema caps reads at three. The function adds these
   rules: each read is an `https://` link, a `fact` point has a source,
   `structuring_needed` is true exactly when there are three or more points,
   `seen` names every store used, and a brief exists only for a meeting
   triaged `prepare`.
6. `notify_plan(views, now, config, previous_facts, watch_until, covered_at,
   missing_days)` decides the notices of this run. `record_plan(plan, open_session)` gives
   them and returns those that no other session gave first.

## When the owner is told

| Meeting | Told | Channel |
| --- | --- | --- |
| Next working day, not told yet | By the first run after `batch_at` (default 17:00) or on a day off | `evening` |
| Same day, not told yet, and no run has told about the whole day | By the first run of the day, however far away the meeting is | `immediate` |
| Same day, not told yet, and it appeared or changed after the run that told about the whole day | Once it starts within `immediate_within_minutes` (default 180) | `immediate` |
| Already told, facts changed | At the next run, naming only what changed | `immediate` |
| `no_brief`, or already started | Never | none |
| Already told, same facts, but `unknown` now | Never | none |
| Past days that were not read, about no single meeting | Once for each set of days | `immediate` |

A run after `batch_at` prepares the next working day, so a Friday evening run
prepares Monday. A run on a Saturday or Sunday prepares Monday at any hour. No
run by itself prepares a weekend meeting. Repeats begin at 09:00, so a meeting
that is added after the last run of a day and starts at 09:00 the next morning
is not told.

A notice is one subject key per meeting (`l1:<event id>`) and a state hash
over the meeting facts and class. A state is skipped when the owner knows it
or will hear it from the queue (GT03): the last state that waits in the queue
counts, else the last one in `notices.jsonl`. When a meeting moves and moves
back to a state that the owner knows, the queued move is dropped as
`superseded` and nothing is told. With `open_session=False`,
`record_plan` puts each notice in `queue.jsonl` with
`recheck: {"kind": "event_upcoming", "ref": <event id>}`. During the watch
period an empty plan becomes one line, `L1: 変化なし`, which is shown and not
recorded.

## Flushing the queue (LC-1)

`digest.flush(now, connectors, ledger_items, moved)` reads every pending queue
line in queue order and checks it before it is shown (gate GT25):

| Recheck kind | Dropped as `resolved` when |
| --- | --- |
| `event_upcoming` | the event is gone, cancelled, declined, or has started |
| `ledger_item_open` | the folded item is no longer open (a missing item is shown as unchecked) |
| `record_unchanged` | the record is gone, or was closed or cancelled after queueing; a record otherwise updated after queueing is dropped as `superseded` |
| `always` | never |

An older line about a subject that has a newer line is `superseded`. A line
already told in an open session is `already_notified`. With the harness
connector, usually no run is open when a session opens. The flush then checks
the line against the newest calendar read that did not fail, and the line says
when the meeting was read, for example `（17:00 に読んだ予定）`. When there is no such read
either, or the store cannot be read now, the line is shown with
`（今の状態は未確認）` and is never dropped.
Every shown line is recorded in `notices.jsonl` with channel `on_open`.
Every line, shown or dropped, gets a closing queue line, so a second flush
shows nothing. A line is claimed before it is shown, so sessions that open
together show it once.

A meeting that is still ahead but no longer starts at the queued time is told at
its time of now, because no later run is sure to tell it. When only the read of
an ended run shows the move, the queued line is shown as unchecked instead,
because that read has no invitation text to compare. The flush classifies
the meeting as a run would, records that state in `notices.jsonl` and saves its
facts in `told.json`, so the next run does not repeat it. When the owner was
last told the state of now, the move was undone and the line is dropped as
`superseded`. The queued time comes from `told.json`, where the state hash of
the line finds the facts. Without them the time is not compared and the queued
line is shown.

## Commands

All commands print JSON on stdout. State for one day lives under
`DESKSTACK_HOME/briefs/<date>/`.

| Command | What it does |
| --- | --- |
| `deskstack l1 tick [--date D] [--closed] [--trigger T]` | Reads the calendar, triages the day, opens the triage question as a `decision_pending` ledger item once per day, writes `packets/<event>.json` (packet plus `skeleton`) for each `prepare` meeting, writes `run.json`, and plans the notices in `plan.json`. With `--closed` it queues the planned notices at once and marks its run as succeeded. Exits 1 and writes nothing when the calendar is not available or a meeting may be missing between today and the end of the prepared day. Deletes `packets/` of past days. |
| `deskstack l1 answer <item_id> <A\|B\|C\|keep>` | Records the owner's answer in the decision log (source `conversation`), closes the ledger item, and writes `answer.json`. When B means "skip the read-only meetings", it writes one `calendar_respond` draft per meeting through `outbound.propose`. Nothing is sent. |
| `deskstack l1 brief <date> <file>` | Merges one brief from `meeting-prep` into `run.json` after `validate_brief` passes (exit 1 with `errors` otherwise). A later tick keeps the filled brief while the meeting facts stay the same. |
| `deskstack l1 validate-brief <file>` | Validates a run document. |
| `deskstack l1 notify [--date D]` | Records the notices of the last tick that are still new, prints each line with its brief, and saves the told facts in `told.json`. |
| `deskstack l1 show [--date D]` | Prints `run.json`. |
| `deskstack loops run [L1]` | Starts what is due, or the named loops now. Exits 1 when a run failed. |
| `deskstack loops due`, `deskstack loops list` | Show what `run` would start, and every loop with its next time, its last run and, in `paused_until`, the end of a pause after failures. |
| `deskstack loops off\|on L1` | Takes a loop off the timetable and ends its run, or puts it back from now on. |
| `deskstack loops begin L1 [--date D]`, `deskstack loops end L1 [--run N] [--failed]` | Take the turn for a session with the owner, and give it back. `--date` adds the days up to D to the reads. |
| `deskstack digest flush` | Runs `digest.flush` over the configured connectors and the folded ledger. |

Connectors come from `DESKSTACK_HOME/config.json` (`connector`, `sources`,
`map_dir`, `l1`) and `DESKSTACK_SOURCES`. `connector` has no default. Without
it, `l1 tick` exits 1 and writes nothing. Its output has no `missing_sources`;
`configure` says what to write in `config.json`. `digest flush` prints the same
text on stderr and marks the lines that need a source as unchecked. The
session hook passes `--quiet`, which leaves that text out, because it runs at
every prompt. The meeting map comes from `deskstack.people.load`. Without a
map, the decider falls back to the organizer.

An owner answer maps to triage choices as follows. A keeps the proposal.
B skips the read-only meetings, or makes every meeting read-only when the day
has no read-only meeting. `keep` prepares nothing.

## Tests

`python3 -m unittest discover -s tests/b -t .` runs the stream B tests. They
use small in-test records from `tests/b/data.py` and do not read the
fixtures.

| Gate | Test |
| --- | --- |
| GT23 brief shape | `tests/b/test_brief_validate.py` |
| GT24 no brief for thin meetings | `tests/b/test_l1_triage.py` |
| GT25 recheck before showing | `tests/b/test_digest.py` |
| GT27 only the current run writes | `tests/b/test_lease.py`, `tests/b/test_l1_cli.py` |
| GT03 used by the notice plan | `tests/b/test_l1_notify.py`, `tests/b/test_l1_cli.py` |
