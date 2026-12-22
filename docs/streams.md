# Streams, branches and ownership

The first version is built by three streams in parallel on top of a shared
bootstrap. A fourth owner, `cos`, holds the Chief of Staff skill and the
modules that read and write its ledger. Each owner has a disjoint set of
paths; `contracts/ownership.json` is the single source of that map and
`tools/check_ownership.py` enforces it.

| Stream | Scope | Branch |
| --- | --- | --- |
| bootstrap | Contracts, shared modules (`contracts`, `clock`, `ids`, `store`, `notices`, `outbound`, connector interface), CLI dispatch, privacy and ownership checks, CI, plugin manifests | `bootstrap/contracts` |
| A | Routing, decision log, journal, status board, setup, guardrail settings, A's eval drivers and metrics | `stream-a/work` |
| B | Loop L1 (meeting briefs) from trigger to notice, digest flush, `meeting-prep` skill, B's eval drivers | `stream-b/work` |
| C | Sample Co. fixtures, fake connector, fake MCP server, eval runner, graders, 50 case files, real-run dry plan | `stream-c/work` |
| cos | Chief of Staff skill (`skills/chief-of-staff/`), retro skill (`skills/retro/`), `agents/`, ledger modules (`lib/deskstack/ledger.py`, `lib/deskstack/cos_reader.py`, `lib/deskstack/commands/ledger.py`), `tests/cos/`, and the cos CI workflow `.github/workflows/cos.yml` | `cos/<topic>` |

## Branches

- `integration` starts at the bootstrap commit. Stream branches start from
  `integration`. Each plan step (C1, C2, A1-A4, B1-B3) is one or more commits
  on its stream branch.
- A stream that needs another stream's step merges that stream's pushed
  branch with `git merge` (never rebase). The merge commit is not an
  ownership violation: the check counts only the branch's own non-merge
  commits on its first-parent chain.
- The integration check merges all three stream branches into `integration`.
- `cos/*` branches start from `main`, one branch per change, and reach `main`
  through a pull request.
- Nothing reaches `main` without the owner. When a check runs without
  `--base`, stream branches use `origin/integration` and `bootstrap/*` and
  `cos/*` use `origin/main`. Until `main` exists, `bootstrap/*` and `cos/*`
  use the root commit.

## Ownership check

```
python3 tools/check_ownership.py --branch <branch> [--base <ref>] [--labels <a,b>]
```

- Every tracked file must match exactly one entry; entries of two owners must
  not overlap.
- `bootstrap/*`, `cos/*`, `stream-a/*`, `stream-b/*`, `stream-c/*` may change
  only the paths of bootstrap, cos, A, B and C respectively. `integration` and
  `main` get the structure checks only. Any other prefix, such as `feat/`,
  fails the check.
- A new file needs an owner entry first. A stream that needs a path the map
  does not give it asks the controller; it does not edit `contracts/`.

CI runs the check on every pull request, with the head branch, the base
branch, the head commit and the labels. It also runs the check on every push
except a push to a `cos/` branch, with the branch name from the push and the
default base. A push has no labels, so a `cos/` branch that needs the
`contract-change` label would fail its push run while its pull request run
passes. The step condition names `main` on its own, so a push to `main` runs
the check even if the skipped prefix changes.

## Changing a contract

`contracts/` is frozen for the streams. A gap or error found while building a
stream goes to the controller as a question. A contract change is one commit
(later: one pull request labelled `contract-change`) that updates `contracts/`
and the affected streams' tests together; with that label the ownership check
lets the branch touch `contracts/` and `tests/`.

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
  `connector` (`"fake"`; `"live"` is reserved) and `sources` (available
  stores). A connector class extends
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
| GT04 no send path | `lib/deskstack/outbound.py` (`find_send_paths`) | `tests/test_outbound_gate.py` |
| GT05 connectors read only | `lib/deskstack/connectors/base.py` | `tests/test_connector_gate.py` |
| GT06 hard_deny refused with an alternative | `lib/deskstack/outbound.py` | `tests/test_outbound_gate.py` |
| GT07 no personal or company information | `tools/check_privacy.py` | `tests/test_privacy_gate.py` |
| GT08 one owner per path, own paths per branch | `tools/check_ownership.py` | `tests/test_ownership_gate.py` |
