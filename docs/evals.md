# Evaluation data and fake connector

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
| 1 | `01-clock-and-environments` | `clock.json`, `environments.json` | 3 | `internal#clock`, `internal#environment` |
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

The total is 195 records. Store 10 counts CoS tasks: the two dump files show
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
15 stores, 195 records, 0 errors; cases covered 50/50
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
