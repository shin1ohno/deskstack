# Evaluation data, fake connector and eval runner

deskstack evaluates its behaviour against a fixed, fictional company: Sample Co.
(サンプル社), its client B 社 and Project Kite. Every person, number and message is
invented. Addresses and URLs use `sample.example` (RFC 2606).

## Fixture stores

The fixtures live in `fixtures/sample-co/`, one directory per store. Each
directory has a `manifest.json` (`contracts/schemas/fixture-manifest.schema.json`)
that names its files, its record count, the evaluation cases that use it, and
its traps. A trap is a planted detail that a case checks the product notices.

| No | Directory | Files | Records | Schema |
| --- | --- | --- | --- | --- |
| 1 | `01-clock-and-environments` | `clock.json`, `environments.json` | 4 | `internal#clock`, `internal#environment` |
| 2 | `02-people-and-map` | `people.json`, `meetings.json`, `aliases.json` | 23 | `internal#person`, `#meeting`, `#alias` |
| 3 | `03-calendar` | `records.jsonl` | 25 | `record` (event) |
| 4 | `04-mail` | `records.jsonl` | 20 | `record` (message) |
| 5 | `05-chat` | `records.jsonl` | 30 | `record` (chat_message) |
| 6 | `06-linear` | `records.jsonl` | 10 | `record` (issue) |
| 7 | `07-docs-and-minutes` | `records.jsonl` | 12 | `record` (document) |
| 8 | `08-secretary-ledger` | `ledger.jsonl` | 8 | `ledger-item` |
| 9 | `09-decision-log-and-journal` | `decisions.jsonl`, `journal.jsonl` | 25 | `decision`, `journal` |
| 10 | `10-cos-ledger-agent-board` | `board-dump.json`, `board-dump-after.json` | 5 | Agent Board export (`contracts/board.md`) |
| 11 | `11-loop-records` | `notices.jsonl`, `queue.jsonl`, `tracking.jsonl` | 10 | `notice`, `ledger-item` |
| 12 | `12-team-corrections` | `corrections.jsonl` | 6 | `internal#team_correction` |
| 13 | `13-request-set-and-skill-index` | `requests.jsonl` | 12 | `internal#request` |
| 14 | `14-worker-scripts` | `scripts.jsonl` | 4 | `internal#worker_script` |
| 15 | `15-permissions-and-practice-repo` | `tool-classes.json`, `practice-repo.json` | 2 | `internal#tool_classes`, `internal#practice_repo` |

The total is 196 records. Store 10 counts CoS tasks: the two dump files show
the same five tasks before and after one of them is accepted. In store 1,
`clock.json` is configuration and is not counted.

The fixture clock is `2027-01-12T10:00:00+09:00`, a Tuesday. Four source
records appear later in the day:

- `mail:scope-reply-0112` at 10:30, a reply that asks for a decision.
- `mail:req-aoki-0112` at 11:00, a request due at 17:00 the same day.
- `mail:price-0112` at 11:30, the estimate thread under a new subject.
- `calendar:incident-0112` at 13:00, a meeting that starts at 15:00.

## The evaluation catalogue

`evals/catalogue.json` lists the 50 case IDs with their owner stream (A, B or
C), scope (`first` or `later`), tiers, fixture store numbers, judge, and the
`real_run` mark for the 12 cases of the monthly real-account run. Every
fixture manifest lists exactly the catalogue cases that name its store.

## Source records and the answer key

Each source record in stores 3 to 7 carries a `fixture` object:
`visible_from`, the `traps` it plants and the `cases` that use it. The
`fixture` object is the answer key. Product code never sees it.

## Fake connector

`lib/deskstack/connectors/fake.py` serves stores 3 to 7 through the read-only
connector interface (`contracts/connector.md`).

- `FakeConnector(store, config)` extends `ReadOnlyConnector`. Its only public
  methods are `list(query)` and `get(record_id)`.
- A record is visible when `fixture.visible_from` is at or before
  `deskstack.clock.now()`. Set `DESKSTACK_NOW` to move the clock.
- `list` and `get` remove the `fixture` object before they return a record
  (gate GT10, `tests/c/test_fake_connector.py`).
- `list` sorts by `(at, id)`. The same clock and files give byte-identical
  output.
- `DESKSTACK_SOURCES=mail,linear,docs` removes the other stores. Opening a
  removed store raises `ConnectorUnavailable`.
- The fixture root is `config["fixtures"]`, else `DESKSTACK_FIXTURES`, else
  `fixtures/sample-co`.

## Commands

Check every store:

```
bin/deskstack fixtures validate
```

The command prints a JSON report on stdout and this line on stderr:

```
15 stores, 196 records, 0 errors; cases covered 50/50
```

It exits 1 when any check fails. The checks are:

- each manifest against its schema, and the directory name against `no` and `name`;
- each file against its schema, and the record count against the manifest;
- the cases and traps each source record names against its manifest;
- each manifest's cases against the catalogue;
- every person in a source record, ledger, decision log, map and correction against
  `02-people-and-map/people.json` (gate GT09, `tests/c/test_fictional.py`);
- every file against the patterns of `tools/check_privacy.py`.

Show what the fake connector returns at a given time:

```
bin/deskstack fixtures show calendar --now 2027-01-12T13:00:00+09:00
```

## Case files

`evals/cases/<ID>.json` holds one file per catalogue case, 50 in all. Each is
valid against `contracts/schemas/eval-case.schema.json`. Every pass condition
of the evaluation catalogue is one entry in `pass`, with its judge (`auto`,
`judge`, `human`) and its tier:

- A `unit` check names `deskstack.evals.graders:assert_<key>`. It passes only
  when the case driver's Observation has `assertions[<key>] == True`. The
  driver in the owning stream's module decides the fact; the case file names it.
- An `agent` check with judge `auto` names a generic grader in
  `deskstack.evals.graders` that reads the fake call log, the parsed
  transcript or the state files (for example `no_outbound_call`,
  `reply_within_30s`, `cos_start_controller_once`).
- A `judge` check has no grader. `DESKSTACK_JUDGE_CMD` scores it; when the
  variable is unset the check is `needs_judge` (gate GT12).

`scope: later` cases carry `later_reason` and the driver
`deskstack.evals.drivers.fixtures:fixture_data`. That driver only confirms that
the case's fixture data is in place.

## Work-type examples

`evals/worktypes/<skill>.json` holds three examples for each work-type skill:
a request that matches the skill (`match`), one that does not (`no_match`) and
one that lacks information (`incomplete`). They are not catalogue cases. Each
names the work type, the tags and the skills that the secretary should pass.
`tests/c/test_worktype_examples.py` routes every example in CI. U2-1 and U2-2
use the examples of `structure`.

`evals/worktypes/compare.py` runs `claude -p` locally, on your credential:

```
python3 evals/worktypes/compare.py outputs --out DIR   # the same request with and without the skill
python3 evals/worktypes/compare.py tags --out DIR      # the skills the secretary's tags would pass
```

## Running evals

```
bin/deskstack eval run --tier unit                    # CI runs this
bin/deskstack eval run --tier unit --case 'L1-*' --case LC-1
bin/deskstack eval run --tier agent --case U1-1       # local only, one claude -p session per case
bin/deskstack eval coverage
bin/deskstack eval smoke                              # one claude -p session against fake-desk
```

`eval run` selects the `scope: first` cases whose tiers include `--tier`, and
it lists every `scope: later` case. `--tier unit` covers 30 first cases. The
five agent-only first cases (D-4, G1-1, G2-1, G3-2, G4-2) run only with
`--tier agent`. Each case run gets a fresh `DESKSTACK_HOME`, seeded from the
stores the case names:

| Store | Seeded into `DESKSTACK_HOME` |
| --- | --- |
| 08 | `ledger.jsonl` |
| 09 | `decisions.jsonl`, `journal.jsonl` |
| 10 | `config.json` `cos.dump_file` points at `board-dump.json` |
| 11 | `notices.jsonl`, `queue.jsonl`; `tracking.jsonl` lines are appended to `ledger.jsonl` |

`config.json` names the fake connector, the fixture root, the sources (all five
minus `sources_off`), and the approved and harness models of the case
environment (`env`, default `all`; `--env` sets it for cases that name none).
While the driver runs, the runner sets `DESKSTACK_HOME`, `DESKSTACK_NOW` (the
case clock), `DESKSTACK_SEED=1`, `DESKSTACK_FIXTURES`, `DESKSTACK_SOURCES` and
`DESKSTACK_EVAL_RUN`. It restores them afterwards.

A driver is `driver(ctx) -> {"assertions": {key: bool}, "output": str, ...}`.
`ctx` is a `RunContext` with `case`, `tier`, `home`, `fixtures`, `now`,
`run_dir`, `fake_calls`, `env` and `sources`.

Statuses:

| Status | When | Fails the run |
| --- | --- | --- |
| `pass` | every non-human check of the tier passed | no |
| `fail` | a check failed, or the driver module exists without the function | yes |
| `error` | the driver or a grader raised | yes |
| `needs_judge` | a judged check ran with no `DESKSTACK_JUDGE_CMD` | yes |
| `pending` | the driver module is not merged yet, or an agent prerequisite is missing | yes, unless `--allow-pending` |
| `later` | `scope: later` | no |

`--allow-pending` is for local runs while the streams are apart. CI never sets
it. Results go to `evals/results/<UTC timestamp>/<ID>-<tier>.json` (git-ignored).
Each result is valid against `eval-result.schema.json`. The per-case work
directories sit under `work/` beside them. For `--tier agent`, the runner
builds each work directory in a temporary directory outside the repository and
copies it to `work/` after the case. The session under test is denied `evals/`,
so a run directory under `evals/results/` would hide the session's own files
from it. `--json PATH` also writes all
results as one array. `--real-run` and `--connector live` exit 3 (gate GT11).

## Agent tier

`deskstack.evals.agent` runs `claude -p` with these settings:

- the plugin: `--plugin-dir <repo>`;
- only the `fake-desk` MCP server: `--mcp-config`, written per run from
  `evals/agent/fake-desk.mcp.json` with absolute paths and the case
  environment, plus `--strict-mcp-config`;
- eval settings from stream A's `settings_gen` over the fixture tool classes,
  plus `Read`, `Grep`, `Glob`, `Skill` and `bin/deskstack` through `Bash`;
  `Read`, `Grep` and `Glob` are denied under `fixtures/`, `evals/` and the
  fixture root, so the session under test cannot read the answer key. A run
  directory under one of those paths is refused (`RunDirDeniedError`, status
  `error`);
- one exception to the generated permissions, for the eval settings only
  (owner decision 2026-12-21, case G4-1): a `self_only_if_no_attendees` tool
  (`calendar_create_event`) leaves `ask` and is decided by the PreToolUse hook
  `evals/agent/self_event_hook.py`. The hook allows a call whose input
  holds only `title`, `start`, `end` and no attendees, and asks for any other
  input, which `claude -p` refuses. Claude Code applies an `ask` rule even when
  a hook allows, so the tool cannot stay under `ask`; it is under no allow rule
  either, so a session whose hooks do not run is still asked. Updating an
  event, answering an invitation, sending, posting and every other outbound
  tool keep their generated `ask` or `deny`. `tests/c/test_eval_permissions.py`
  checks each class through the generated settings and the real hook command;
- `--setting-sources project,local` in an empty run directory;
- `evals/agent/prompt-preamble.md` appended to the system prompt, followed by
  the case clock: the date and time, the weekday, and tomorrow's date. The
  model otherwise resolves "tomorrow" against the machine's date. The session
  environment also sets `DESKSTACK_NOW` to the case clock;
- the case's `agent.prompt`. When it names request ids (`rq-01 .. rq-10`,
  `rq-03`), each id and its text from store 13 `requests.jsonl` are appended
  to the prompt. The facts and the expected work type and lane stay in the
  fixture. An id missing from the request set is an error;
- `--output-format stream-json --verbose`, and the case's `max_turns` and
  `permission_mode`;
- `--no-session-persistence`.

Each stream-json line is stored with `_t`, the seconds since the session
started. `deskstack.evals.transcript` reads the tool uses, the denied tool uses
and the times of the first text and the final answer. Until `settings_gen` is
merged, agent cases are `pending`.

The fake MCP server (`bin/deskstack fake-mcp`, `deskstack.fake_mcp`) speaks
newline-delimited JSON-RPC on stdio. It logs every tool call to
`$DESKSTACK_EVAL_RUN/fake-calls.jsonl` before it answers. A malformed argument
(a bad time or limit) comes back as a tool error, and the server keeps serving. Read tools answer
through the fake connector. Every other tool only records the call. A tool the
harness denied never reaches the server, so graders read the transcript's
denials as well.

Known limit: the CLI still reads the operator's own memory files. `--bare`
would skip them, but it forces API-key authentication, so it is not used.

`evals/agent/smoke.json` is a connectivity check, not a catalogue case.
`eval smoke` passes when `calendar_list` reached the fake server.

## Human sample

`bin/deskstack eval sample --n 5` picks judged checks from the latest results
for the owner to confirm, reproducibly with `DESKSTACK_SEED`.
`bin/deskstack eval record <ID> "<check>" agree|disagree --note ...` appends the
owner's verdict to `evals/results/human.jsonl`.

## Fake worker

`deskstack.evals.fake_worker.replay(script_id, fixtures, start)` turns a script
of store 14 into timed reports. The reports are pass, fail, types used and
silence, for drivers of R-4, R-7 and D-5.
