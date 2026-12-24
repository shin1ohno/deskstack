# Conventions (contract v1)

## Runtime and language

- Python 3.9 or later, standard library only. No third-party package at runtime
  or in tests, with one exception: `skills/chief-of-staff/scripts/tomli/` is an
  unmodified copy of tomli 2.0.1, used only where Python has no `tomllib`
  (before 3.11). Tests run with
  `python3 -m unittest discover -s tests -t .` from the repository root.
- CI runs every test suite on Python 3.9, because the loop host has 3.9.6, and
  on 3.12. A file that writes a type as `X | None` starts with
  `from __future__ import annotations`. Use `deskstack.clock` to read a
  timestamp: before Python 3.11, `datetime.fromisoformat` rejects a trailing `Z`
  and a fraction that does not have 3 or 6 digits.
- Package `deskstack` lives in `lib/deskstack/`. Every entry point puts `lib/`
  on `sys.path` itself; nothing is installed.
- Code, comments, commit messages and specification documents are English.
  Text the product shows to the user (board, briefs, notices, question
  options) is Japanese. Fixture content is Japanese.
- Files are UTF-8, LF line endings, JSON with two-space indent; JSON Lines
  (`.jsonl`) has one compact object per line, keys in schema order.

## Time

- All timestamps are RFC 3339 with an explicit offset. Product code never calls
  `datetime.now()` directly: it calls `deskstack.clock.now()`, which returns
  `DESKSTACK_NOW` when set (RFC 3339, must carry an offset) and the system clock
  otherwise.
- The fixture clock is `2027-01-12T10:00:00+09:00` (Tuesday). Fixture time zone
  is `+09:00`. Working hours default to weekdays 09:00-19:00, configurable.
- "Business days" skip Saturday and Sunday only (no holiday calendar in v1).

## State directory

- `DESKSTACK_HOME` (default `~/.local/state/deskstack`, created 0700) holds all
  product state: `ledger.jsonl`, `decisions.jsonl`, `journal.jsonl`,
  `notices.jsonl`, `queue.jsonl`, `drafts/`, `briefs/`, `runs/`, `sessions/`,
  `stage/`, `env.json`, `config.json`, `schedule.json`, `heartbeat.json`,
  `timer.log`, `ledger-root.json`, `ledger.jsonl.migrated`.
  `sessions/<run>.json` names the session that took a
  run with `deskstack loops begin`. The command writes it before the run, and
  the plugin's hooks read it. `ledger-root.json` and `ledger.jsonl.migrated`
  come with the switch to the unified ledger (`board.md`, "Lost root" and
  "Switch to the unified ledger"). Tests always set `DESKSTACK_HOME` to a
  temporary directory.
- `schedule.json` names the PC that holds the timer of the loops and the program
  it starts. `heartbeat.json` holds the time of the last successful tick. Both
  also hold a reading of a clock that stops during sleep, so they mean something
  only on the PC that wrote them. `deskstack setup register|unregister|tick`
  write them. `timer.log` is the output of the timer on a Mac.
- Append-only files are only ever appended to through `deskstack.store`
  (validate against the schema, then one `write` of one line with `O_APPEND`).
  Nothing rewrites or deletes a line. Current state is a fold over the events.

## Identifiers

- Person IDs `p-<slug>` (`p-aoki`, `p-mori-ken`, `p-mori-mayu`, `p-ogawa`,
  `p-self`, ...). Meeting series `s-<slug>`. Source record IDs
  `<store>:<local-id>`. Ledger items `it-<YYYYMMDD>-<4 hex>`. Drafts
  `dr-<YYYYMMDD>-<4 hex>`. Eval cases use the IDs of the evaluation catalogue
  verbatim (`U1-1` ... `G4-2`, `LC-1`).
- Random parts come from `deskstack.ids.new(prefix)`, which is seeded by
  `DESKSTACK_SEED` when set (tests and evals set it) so runs are reproducible.

## Schema subset

`deskstack.contracts.validate(instance, schema)` implements this JSON Schema
subset and nothing else; schemas must not use other keywords:
`type`, `required`, `properties`, `additionalProperties` (boolean or schema),
`enum`, `const`, `items`, `minItems`, `maxItems`, `minLength`, `maxLength`,
`pattern`, `minimum`, `maximum`, `format: date-time`, local `$ref`
(`#/$defs/...`) and the extension `x-discriminator`
(`{"property": "kind", "mapping": {"<value>": "#/$defs/<name>"}}`), which
validates the object additionally against the mapped definition.
`validate` returns a list of error strings; empty means valid.

## CLI

- `bin/deskstack <command> [args]` imports `deskstack.commands.<command>` (a
  `-` in the command name becomes `_`) and calls its `main(argv) -> int`; an
  unknown command exits 2 and lists the modules present. A command module has exactly one
  owner (`ownership.json`). Output for machines is JSON on stdout; messages for people
  go to stderr. Exit codes: 0 ok, 1 check failed, 2 usage error, 3 refused by a
  gate (the refusal names the gate and what to do instead).
- Command names in v1: bootstrap `contracts`; A `route`, `ledger`, `decide`,
  `board`, `env`, `setup`, `brief`, `journal`, `metrics`; B `l1`, `digest`;
  C `eval`, `fixtures`, `fake-mcp`, `realrun`.

## Privacy

- The repository is public. No real person, company, customer, host name,
  e-mail address, IP address, home path or verbatim copy of a private document
  may be committed, except the exact values listed below. Fixture people,
  companies and numbers are fictional; URLs and addresses use
  `sample.example` (RFC 2606). `tools/check_privacy.py` enforces the
  generic patterns in CI; a local, uncommitted deny-list
  (`DESKSTACK_PRIVATE_DENYLIST`, one literal per line) adds personal terms in
  the pre-push run.
- `tools/check_privacy.py` lets through only the values in its constants, in
  every file and commit message, and only a pull request that changes `tools/`
  can add one:
  - `PUBLIC_HOSTS`: the URL hosts `github.com`, `api2.cursor.sh`,
    `tailscale.com` and `pele.run`. The last three are in the pstack documents
    for `vendor/pstack/`.
  - `LOOPBACK_HOSTS`: `127.0.0.1` and `localhost`.
  - `UNSPECIFIED_IPV4`: `0.0.0.0`, bare or as a URL host.
  - `PLACEHOLDER_HOME`: `/Users/you`, alone or with a path below it that has no
    `..` segment.

  A subdomain, another address or another home path stays a finding.
- In commit messages only, the check also lets through a GitHub no-reply
  address: `<digits>+<login>` or `<login>` at exactly
  `users.noreply.github.com`. A squash merge writes this form into its `Co-authored-by` trailer.
