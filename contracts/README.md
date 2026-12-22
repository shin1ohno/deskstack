# deskstack contracts (draft v1)

These files are the shared contracts that streams A, B and C build against in
parallel. The bootstrap step copies this directory into the repository as
`contracts/` unchanged (apart from fixing typos found by its own validator
tests) and commits it before any stream starts. After that commit a contract
changes only through a pull request labelled `contract-change` that updates
every affected stream's tests in the same pull request (plan.md, "Contract
change rule").

All files are English, as specification documents. No file here may contain a
real person, company, host name, e-mail address or path from anyone's machine.
Every example uses the fictional company Sample Co. (サンプル社) and the
RFC 2606 domain `sample.example`.

| File | What it fixes | Producer | Consumers |
| --- | --- | --- | --- |
| `conventions.md` | Language, runtime, time zone, fixed clock, IDs, file encoding, schema subset, CLI dispatch | bootstrap | all |
| `schemas/record.schema.json` | Normalized source record (calendar, mail, chat, linear, docs) | C (fake connector), later live connectors | A, B |
| `schemas/fixture-record.schema.json` | The same record in a committed fixture file, limited to fictional Sample Co. data | C | C |
| `schemas/batch.schema.json` | One read of one source: run number, range, status, reason, count | bootstrap (ingest) | A, B |
| `connector.md` | Connector interface (read-only), fake connector behaviour, fake MCP tool names | bootstrap (interface), C (fake) | A, B, C |
| `outbound.md` + `schemas/draft.schema.json` | Draft-only rule for every outbound action, action classes, enforcement layers | bootstrap | A, B, C |
| `schemas/ledger-item.schema.json` | Secretary ledger events (commitments, awaiting replies, pending decisions, tracking, light workers, pending drafts) | A | A, B (read), C (fixtures) |
| `schemas/decision.schema.json` | Decision log line (principle 13) | A | A, C |
| `schemas/journal.schema.json` | Journal line, one per request or loop run (measurement) | A, B | A (metrics), C |
| `schemas/notice.schema.json` | Notice log and pending-digest queue (principle 25, delivery 2A/3A) | bootstrap (module), B | A, B, C |
| `board.md` + `schemas/board.schema.json` | Status board output: 4 columns and the Agent Board shaped JSON; how the Chief of Staff ledger is read | A | B (none), C |
| `schemas/brief.schema.json` | Meeting brief and triage proposal (loop L1) | B | C |
| `schemas/run.schema.json` | One run of one loop: run number, deadline, state | B | bootstrap (hooks, ingest), A (board) |
| `schemas/route.schema.json` | Routing decision (lane, work type, model, skills) | A | C |
| `schemas/env.schema.json` | Environment probe record (sources, models, CLIs) and loop candidates | A | B (reads), C (fixtures) |
| `evals.md` + `schemas/eval-case.schema.json` + `schemas/eval-result.schema.json` | Eval case spec, tiers, judges, drivers, result format | C | A, B |
| `schemas/fixture-manifest.schema.json` | Fixture store manifest (15 stores) | C | C |
| `schemas/internal.schema.json` | Clock, environments, people map, requests, worker scripts, team corrections, fake tool classes, practice repository, loops config | C (fixtures), A (`config/loops.json`) | A, B, C |
| `ownership.json` | Path to owner map used by `tools/check_ownership.py` | bootstrap | CI |
