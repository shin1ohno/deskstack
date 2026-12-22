# evals

| Path | What |
| --- | --- |
| `catalogue.json` | The 50 evaluation cases: group, owner stream, scope, tiers, fixture stores, judge, real-run mark |
| `cases/<ID>.json` | One case spec per catalogue case (`contracts/schemas/eval-case.schema.json`) |
| `worktypes/<skill>.json`, `worktypes/compare.py` | Three examples per work-type skill, and the local comparison with and without the skill |
| `agent/fake-desk.mcp.json` | MCP config template for the fake server; the runner writes an absolute copy per run |
| `agent/prompt-preamble.md` | Appended to the system prompt of every agent-tier session |
| `agent/smoke.json`, `agent/settings/smoke.json` | Connectivity check for the agent tier (not a case) |
| `results/` | Run output, git-ignored |

How to run, the statuses and the agent tier: `docs/evals.md`. The monthly
real-account run: `docs/real-run.md`.
