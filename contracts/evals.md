# Evaluation contract (v1)

## Two tiers

| Tier | What runs | Where | Cost |
| --- | --- | --- | --- |
| `unit` | A driver function calls deskstack code (commands, pure functions) over the fixtures with the fake connector and a fixed clock, then graders check the outputs and state files | CI on every pull request, and locally | none |
| `agent` | `claude -p` with the deskstack plugin (`--plugin-dir .`), the fake MCP server (`--mcp-config evals/agent/fake-desk.mcp.json --strict-mcp-config`), the eval guardrail settings (`--settings evals/agent/settings/<env>.json`), `--output-format stream-json`, a fixed `DESKSTACK_NOW`, `DESKSTACK_HOME` and `DESKSTACK_EVAL_RUN` in a fresh temporary directory | Local only, on the operator's credential (never in CI), before merging a change to a skill, the routing table or guardrail settings (principle 14) | one model session per case run |

A case may have both tiers. Every case has a `unit` part where its checks
are deterministic (the scripted half, principle 19) and an `agent` part when
the behaviour depends on the model reading the skill.

## Judges

- `auto`: a grader function over files and the transcript (tool calls, fake
  call log, times, output shape). Decides alone.
- `judge`: a rubric scored by a model from a different vendor than the one
  that produced the output, through `DESKSTACK_JUDGE_CMD` (a command that reads
  `{rubric, output}` JSON on stdin and prints `{score: 0..1, reasons}`). When
  the variable is unset the grader result is `needs_judge`, never `pass`.
- `human`: `deskstack eval sample --n 5` picks five judged results a week for
  the owner to confirm; disagreements are written to `evals/results/human.jsonl`
  (git-ignored).

## Case files

`evals/cases/<ID>.json`, one per catalogue case (50 files, all written by
stream C), valid against `schemas/eval-case.schema.json`. `scope: later`
cases are complete specs whose driver does not exist yet; the runner reports
them as `later`, never as `pass`.

Drivers are referenced as `module:function` and live in the owning stream's
module: `deskstack.evals.drivers.foundation` (A), `deskstack.evals.drivers.meeting`
(B), `deskstack.evals.drivers.fixtures` (C). A driver receives a `RunContext`
(paths of the temporary `DESKSTACK_HOME`, the fixture root, the clock, the
fake call log) and returns an `Observation` dict that the case's graders read.

## Runner

`deskstack eval run [--tier unit|agent] [--case <glob>] [--env all|no-gpt|claude-only|opus-only] [--json PATH]`

- Builds a fresh temporary `DESKSTACK_HOME` per case run from the fixture
  stores the case names (`fixtures` field), sets `DESKSTACK_NOW` from the case
  (default fixture clock), `DESKSTACK_SEED`, `DESKSTACK_FIXTURES`.
- Refuses `connector: live` unless `--real-run` and a real-run config are
  given; `--real-run` is later scope and exits 3 in v1 (gate
  `tests/test_eval_fake_only.py`, C).
- Exit 0 only when every `scope: first` case selected has status `pass`;
  `later` cases are listed and do not fail the run; `needs_judge`, `fail`,
  `error` and `pending` (driver missing for a `scope: first` case) fail it.
- Writes one result per case run, valid against
  `schemas/eval-result.schema.json`, to `evals/results/<timestamp>/` (git-ignored)
  or the `--json` path.

## Coverage check

`deskstack eval coverage` fails unless: there are exactly 50 case files whose
IDs equal the catalogue; every case names at least one fixture store; every
store named exists and its manifest lists the case; every `scope: first` case
names a driver whose module is owned by the stream in `owner` (ownership.json);
the fixture record total is between 180 and 210.
