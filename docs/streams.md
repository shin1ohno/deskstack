# Path ownership and shared interfaces

Every tracked path has exactly one owner. `contracts/ownership.json` is the
single source of that map, and `tools/check_ownership.py` checks it. The owner
names come from the first version, which three streams (A, B, and C) built in
parallel on top of a shared bootstrap. The streams are merged. The names now
only group the paths.

| Owner | Scope |
| --- | --- |
| bootstrap | Contracts, shared modules (`contracts`, `clock`, `ids`, `store`, `notices`, `outbound`, connector interface), CLI dispatch, privacy and ownership checks, CI, plugin manifests |
| A | Routing, decision log, journal, status board, setup, guardrail settings, A's eval drivers and metrics |
| B | Loop L1 (meeting briefs) from trigger to notice, digest flush, `meeting-prep` skill, B's eval drivers |
| C | Sample Co. fixtures, fake connector, fake MCP server, eval runner, graders, 50 case files, real-run dry plan |
| cos | Chief of Staff skill (`skills/chief-of-staff/`), retro skill (`skills/retro/`), `agents/`, ledger modules (`lib/deskstack/ledger.py`, `lib/deskstack/cos_reader.py`, `lib/deskstack/commands/ledger.py`), `tests/cos/`, `vendor/pstack/`, and the cos CI workflow `.github/workflows/cos.yml` |

## Branches

A branch starts from `main` and reaches `main` through a pull request. Its name
has no required prefix. One branch may change paths of several owners.

## Ownership check

```
python3 tools/check_ownership.py
```

The check reads the tracked files and `contracts/ownership.json`. It fails in
these cases:

- A tracked file matches no entry. Add an owner entry in the change that adds
  the file.
- A tracked file matches the entries of two owners.
- The entries of two owners overlap.

CI runs the check on every push and every pull request.

## Changing a contract

One pull request updates `contracts/` and every test that the change affects.

## Interfaces fixed by bootstrap

- `deskstack.contracts.validate(instance, schema) -> list[str]`,
  `load_schema(name)`, `check_schema(schema)`, `SchemaError`.
- `deskstack.clock.now()`, `parse(text)`, `stamp(moment=None)`, `FIXTURE_NOW`.
- `deskstack.ids.new(prefix, moment=None)` (seeded by `DESKSTACK_SEED`;
  `ids.reset()` re-reads it).
- `deskstack.store.append(name, obj)`, `read_all(name)`, `home()`, `path(name)`
  for `ledger`, `decisions`, `journal`, `notices`, `queue`. There is no rewrite
  or delete.
- `deskstack.notices.state_hash(facts)`, `should_notify(key, hash)`,
  `record(...)`, `enqueue(..., recheck)`, `pending()`, `mark_flushed(entry, dropped_reason=None)`.
- `deskstack.outbound.classify(action, arguments)`, `propose(action, target,
  payload, reason, source)`, `mark(draft_id, status)`, `refusal(action)`,
  `Refused` (exit code 3, `gate`, `message`), `find_send_paths(root)`.
  Unknown actions classify as `hard_deny`.
- `deskstack.connectors.open_connector(store, config)` with config keys
  `connector` (`"harness"` or `"fake"`; `"live"` is reserved) and `sources`
  (available stores). `connector` has no default: without it every store is
  unavailable. Only tests and evals name `"fake"`, the Sample Co. fixtures. A connector class extends
  `deskstack.connectors.base.ReadOnlyConnector`, is constructed as
  `Class(store, config)`, and may define no public method besides `list` and
  `get` (refused at class creation, gate GT05).
- `bin/deskstack <command>` imports `deskstack.commands.<command>` and calls
  `main(argv) -> int`.

## Gates added by bootstrap

| Gate | Where | Test |
| --- | --- | --- |
| GT01 validate before append | `lib/deskstack/store.py` | `tests/test_store.py` |
| GT02 append only | `lib/deskstack/store.py` | `tests/test_store.py` |
| GT03 same notice once | `lib/deskstack/notices.py` | `tests/test_notices.py` |
| GT04 no send path | `lib/deskstack/outbound.py` (`find_send_paths`, `kernel_connections`) | `tests/test_outbound_gate.py` |
| GT05 connectors read only | `lib/deskstack/connectors/base.py` | `tests/test_connector_gate.py` |
| GT06 hard_deny refused with an alternative | `lib/deskstack/outbound.py` | `tests/test_outbound_gate.py` |
| GT07 no personal or company information | `tools/check_privacy.py` | `tests/test_privacy_gate.py` |
| GT08 one owner per path | `tools/check_ownership.py` | `tests/test_ownership_gate.py` |
