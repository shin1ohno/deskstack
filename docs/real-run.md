# Monthly real-account run

Once a month, 12 of the 50 evaluation cases run end to end against real test
accounts instead of the fake connector. The cases are those marked `real_run`
in `evals/catalogue.json`. The test accounts do not exist yet, so v1 only
prints the plan. Executing it is refused with exit 3.

```
bin/deskstack realrun plan --date 2027-02-09
bin/deskstack realrun execute          # exit 3: テスト用アカウント未作成
```

The plan is JSON with these parts:

- `cases`: the 12 cases. A `scope: first` case is `ready`. A `scope: later`
  case is `pending`, with its reason. Each case clock moves to the run date.
- `inserts`: every source record of the stores those cases use (calendar,
  mail, chat, Linear, docs). The dates move so that the fixture day 2027-01-12
  becomes the run date. Each record carries `test_marker: "deskstack-test"`.
  The answer key (`fixture`) is dropped. Its `visible_from` becomes
  `insert_at`, the time to insert the record during the run.
- `cleanup`: remove only records that carry the marker, and nothing else.

The eval runner never uses a live connector. `eval run --real-run` and
`eval run --connector live` exit 3 (gate GT11, `tests/c/test_realrun.py`).
Executing the plan needs these first, none of them part of v1:

1. Test accounts for each store, with no real person's data.
2. A live connector behind `connectors.open_connector` that passes the
   read-only gate (GT05).
3. An insert and cleanup tool that refuses any record without the marker.
