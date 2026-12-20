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
| `lib/deskstack/digest.py` | B | Flush of notices queued while no session was open (LC-1) |
| `lib/deskstack/commands/l1.py` | B | `deskstack l1 ...` (step B2) |
| `lib/deskstack/commands/digest.py` | B | `deskstack digest flush` (step B2) |

## Steps of one run

1. `classify_events(events, now, for_date)` compares each meeting of the
   target day with the latest earlier meeting of the same series. The first
   matching change wins, in this order: `self_only` (no other attendee),
   `declined`, `new` (no series or no earlier meeting), `materials_added` (an
   attachment URL the earlier meeting did not have), `agenda_changed`
   (description differs), `attendees_changed`, `time_changed`, and
   `unchanged_recurring`. Cancelled meetings are left out.
2. `triage(views, choices)` gives each meeting a class:

   | Change | Class |
   | --- | --- |
   | `self_only`, `declined`, `unchanged_recurring` | `no_brief` (gate GT24) |
   | `new` with an attachment, `materials_added`, `agenda_changed` | `prepare` |
   | `new` without an attachment, `attendees_changed`, `time_changed` | `read_only` |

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
   empty.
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
6. `notify_plan(views, now, config, previous_facts, watch_until)` decides
   the notices of this run. `record_plan(plan, open_session)` writes them.

## When the owner is told

| Meeting | Told | Channel |
| --- | --- | --- |
| Next day, not told yet | In the batch run only (`batch_at`, default 17:00, for one interval) | `evening` |
| Same day, not told yet | Once it starts within `immediate_within_minutes` (default 180) | `immediate` |
| Already told, facts changed | At the next run, naming only what changed | `immediate` |
| `no_brief`, or already started | Never | none |

A notice is one subject key per meeting (`l1:<event id>`) and a state hash
over the meeting facts and class. A state already in `notices.jsonl`, or
already waiting in the queue, is skipped (GT03). With `open_session=False`,
`record_plan` puts each notice in `queue.jsonl` with
`recheck: {"kind": "event_upcoming", "ref": <event id>}`. During the watch
period an empty plan becomes one line, `L1: 変化なし`, which is shown and not
recorded.

## Flushing the queue (LC-1)

`digest.flush(now, connectors, ledger_items)` reads every pending queue line
in queue order and checks it before it is shown (gate GT25):

| Recheck kind | Dropped as `resolved` when |
| --- | --- |
| `event_upcoming` | the event is gone, cancelled, declined, or has started |
| `ledger_item_open` | the folded item is missing or no longer open |
| `record_unchanged` | the record is gone; a record updated after queueing is dropped as `superseded` |
| `always` | never |

An older line about a subject that has a newer line is `superseded`. A line
already told in an open session is `already_notified`. When the store cannot
be read now, the line is shown with `（今の状態は未確認）` and is never dropped.
Every shown line is recorded in `notices.jsonl` with channel `on_open`.
Every line, shown or dropped, gets a closing queue line, so a second flush
shows nothing.

## Tests

`python3 -m unittest discover -s tests/b -t .` runs the stream B tests. They
use small in-test records from `tests/b/data.py` and do not read the
fixtures.

| Gate | Test |
| --- | --- |
| GT23 brief shape | `tests/b/test_brief_validate.py` |
| GT24 no brief for thin meetings | `tests/b/test_l1_triage.py` |
| GT25 recheck before showing | `tests/b/test_digest.py` |
| GT03 used by the notice plan | `tests/b/test_l1_notify.py` |
