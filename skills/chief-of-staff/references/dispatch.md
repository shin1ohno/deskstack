# Routing and model selection

## Routing is a decision, not a benchmark claim

Choose using this task's needed tools, available skills, and observed outcomes.
These are starting preferences; tool availability and user choice take priority.

| Topic | Initial choice | Reason to switch |
|---|---|---|
| Code changes, debugging, tests, reproducible operations | agy with its row model | Required integration/isolation exists only in Codex/Claude, or repeated failure |
| Research, synthesis, writing, planning, open-ended discussion | agy with its row model | Needed source/tool/isolation exists only in Codex/Claude, or unsupported conclusions persist |
| Cross-domain request | Split into deliverables with explicit dependencies | One harness has all required tools and splitting would lose necessary context |
| Review of consequential work | Separate context, often another harness (agy preferred for Codex/Claude work) | Direct observable verification is available and a model review adds no evidence |

Check installed `codex --help`, `claude --help`, and model availability before
adding launch flags. `codex debug models` is usable only when listed by that
installation's `codex debug --help`; inspect the model's supported effort fields.
Claude's current `--help` describes supported model aliases; account availability
is confirmed by actual startup, not by an alias appearing in help. Do not pin
obsolete model versions in this skill or claim one provider is universally best.
Inspect startup/response errors as well: an installed CLI can still be out of
quota or unauthenticated. A generic error or a dialog is not quota evidence and
does not authorize a provider switch. Check the task's policy hold and native
coverage before any fallback. Recheck once the stated reset has
passed or the user reports restored access. Do not purchase credits or alter
authentication to complete a retry without the necessary authorization.

For `auto-v1`, first resolve the work row, required tools, author separation,
data boundary, route and legitimate cwd. Walk feasible candidates in fixed order:
agy preference or `either` uses agy → Codex → Claude; Codex preference uses
Codex → agy → Claude; Claude preference uses Claude → agy → Codex. For
review, remove the author's harness (preferring agy first when available). A known native exhaustion can be skipped;
unknown quota starts the first feasible candidate as `preferred_unknown`, never
as proven available. A recorded agy quota stop (below) skips agy for the same
owner and host (`recorded_agy_quota_exhaustion`); others keep their own signals. Runtime trust, authentication, profile or worktree
integrity failures stop selection rather than changing provider. Codex fallback
in a row with no Codex cell uses the operations row's model only when the task
has its own legitimate repository and required tools.

Use a dedicated attached worktree at `<work base>/<task>/worktree`
(ledger.md "Local state pruning") for repository writes; shared repository
reads retain a before/after scope receipt. A new clone absent from configured
main/profile trust reports `codex_trust_converge_required` and requires
convergence, without runtime trust repair or fallback. agy runs on local
`herdr1` and local `hc`, and its native default is not profile-isolated. No generation prompt is a
quota probe. A post-start Codex or agy interruption retains its native coverage
gap and asks one composed owner question: wait on the same harness or authorize
only the frozen Claude remainder. Without an answer, resume the same harness
only after the known reset or a bound read-only clearance, subject to all gates.
An active policy hold and excluded operations remain separate from quota; a
quota answer alone never releases either. Attempt budgets and unresolved
episodes follow the entire request/action lineage, including reruns.

Leave permission/sandbox settings at the user's configured policy. Never add
`--dangerously-skip-permissions`, `--dangerously-bypass-approvals-and-sandbox`,
or a blanket trust bypass to make orchestration unattended. The only exception
is `agy` on a verified CoS worktree (agy.md): `launch-command` trusts it for
that session only; unverified directories receive no trust flag. CLI options
such as old Codex `--full-auto` / `-a` are version-dependent and may no longer
exist.

### Legacy provider changes

A `legacy` task keeps controller-directed routing, narrowed on purpose: reserve a
different harness after an attempt only when that attempt was a local Claude
worker whose bound transcript shows a structured `quotaLimits` exhaustion with a
future reset, complete main and sidechain coverage with no policy event, and a
settled writer (a `settle` record for the same native session). `tasks.py
attempt` checks this for every earlier attempt in the request lineage. Startup
or response error text, a login or usage dialog, a policy rejection and an
expired reset never qualify. A Codex or agy attempt has no clear post-start
coverage, so there is no legacy provider change after one. Remote or Agent-tool
legacy Claude keeps its existing run and observation protocol but has no
execution-host coverage adapter: a provider change after it is refused and
reported as `coverage_unverified`, not as a policy hold or an empty quota. The
controller and workers never answer a native dialog to get past it.

### auto-v1 command flow

Create the task from its source repository with the `new` command's
`--quota-policy auto-v1`, a task-local owner-request receipt, `--action-id` and
`--workspace-mode`. A Codex writer then gets its own worktree from the
controller, attached with `tasks.py workspace <task> --owner <owner> --receipt
<task-dir>/<workspace>.json`, before any quota step.

Codex fallback cwd is decided per row before quota. Implementation, small
edits, operations and checkable output use the task's declared repository
(`repository_write`: the attached worktree; `repository_read`: the declared
checkout or a validated worktree). Review and research use the repository
under review; documents use that repository's write worktree or read its
declared source. Daily admin, non-repository work and CoS itself have no Codex
fallback. A missing repository is an eligibility skip, not exhausted quota. A
failed trust, auth, profile or worktree check stops the round with its reason
(`codex_trust_converge_required` means converge is required), never a
provider change.

- Quota: `quota <task> --owner <owner> --plan <task-dir>/<codex-plan>.json
  --plan-sha256 <hash>` runs the fixed read-only status RPC and registers its
  bytes; `quota ... --selection-file <task-dir>/<selection>.json
  --selection-sha256 <hash>` recomputes and registers the 60-second selection
  that `attempt`, `worker-open` and `worker-start` must still match.
- Policy holds: `policy-scan` reads the bound transcript; `policy-dialog
  --screen-ref <file> --screen-sha256 <hash>` records a live Claude permission
  dialog; `policy-question --request-file --request-sha256` records the
  question prepared before the question tool; `policy-release --decision-file
  --decision-sha256 --decision-key` applies the owner's decision file. Released
  operations stay excluded; `continuation-plan --file --sha256` binds the
  allowed remainder for the next attempt, which must not replay the rejected
  turn.
- Post-start interruption: `interruption-inspect` reads the stopped Codex or
  agy screen and accepts only `usage limit`, `rate limit`, `quota exceeded`,
  `limit reached` or, for agy, `Your AI credits balance is too low`; a screen
  with a permission dialog or sign-in prompt, or other text, is refused. A
  stopped agy hc screen keeps only the resume hint, so agy then falls back to
  its own `agy-cli-<n>.log`: only the exact `RESOURCE_EXHAUSTED (code 429)`
  transport-error line stamped after the attempt's latest start counts.
  Both record an unknown reset and `trigger_match`. Until that episode's reset,
  a recorded clearance (`inspection_cleared`, `completed`) or 6 hours
  (`AGY_EXHAUSTION_SKIP_SECONDS`), auto-v1 skips agy for other tasks of the
  same owner and host; agy has no read-only clearance, so expiry usually ends
  it. The skip never proves another harness available or switches provider.
  `quota-interrupt ... --remainder <text>` prepares the one composed
  question (`question_delivery_pending` until the question tool is used);
  `quota-resolve --decision-file --decision-sha256 --decision-key` applies the
  owner's `wait_same` or `authorize_claude_remainder`; `quota-clear
  --inspection-file --inspection-sha256` accepts only a later registered
  positive Codex status for an unknown reset.
- Reruns: a successor with the same request and action inherits the lineage's
  spent attempts, open quota episode and exclusions; work that started before
  cutover names `--predecessor-task <id>`. More attempts need `extend
  --max-attempts <n> --decision-file --decision-sha256 --decision-key` with an
  owner decision file.

## Model and effort per attempt

For envelope-v1 tasks `tasks.py attempt` requires an explicit `--model` and
`--effort`; an inherited default is not a recorded choice. Start from this
table, approved by the owner on 2026-11-04 and revised for the Codex implementation rows on 2026-11-14. It states preferences, not account
availability: validate the installed catalog on every host (`claude --help`,
`codex debug models`) and never pin an obsolete Codex model.

| Work type | Default harness | Claude | Codex | agy |
| --- | --- | --- | --- | --- |
| CoS itself | Claude | opus / high | none | none (not used) |
| Implementation, well specified | agy | sonnet / medium | gpt-6.1-sol / high | gemini-4-hydrogen-medium / medium |
| Implementation, ambiguous, multi-file or migration | agy | opus / high (xhigh over 30 min) | plan stage gpt-6.1-sol / xhigh, then build stage gpt-6.1-terra / medium; a fix after a failed check or review gpt-6.1-terra / high | plan gemini-4-neon-xhigh / xhigh, else gemini-4-neon-high / high, else gemini-4-hydrogen-high / high; build gemini-4-hydrogen-medium / medium; failed-check fix gemini-4-hydrogen-high / high |
| Implementation, exacting | agy | opus / high (xhigh over 30 min) | gpt-6.1-sol / max | gemini-4-neon-xhigh / xhigh, else gemini-4-neon-high / high, else gemini-4-hydrogen-high / high |
| Small edits, extraction | either | haiku / medium | gpt-6-luna / low, raise up to high | gemini-4-hydrogen-medium / medium |
| Review, security | the harness the author did not use | opus / high | gpt-6.1-sol / high | gemini-4-neon-high / high, else gemini-4-hydrogen-high / high |
| Research, many sources | agy | readers haiku / medium; synthesis opus / high | none | readers gemini-4-hydrogen-medium / medium; synthesis gemini-4-neon-high / high, else gemini-4-hydrogen-high / high |
| Documents, PRDs | agy | opus / high | none | gemini-4-neon-high / high, else gemini-4-hydrogen-high / high |
| Operations, infrastructure changes | either | opus / high | gpt-6.1-sol / high | gemini-4-hydrogen-high / high |
| Daily admin (mail, calendar) | agy | haiku / medium | none | gemini-4-hydrogen-medium / medium |
| Checkable output (tests, verifier) | either | the row's model at low; re-run failures at high | same | gemini-4-hydrogen-low / low; failed check gemini-4-hydrogen-high / high |

For a worker fix after a failed check or review, agy uses
`gemini-4-hydrogen-high` / `high` regardless of the ordinary row. agy is not
used for CoS itself. Its supported models are exactly the five IDs in this
table; its default profile is not isolated. In a cell reading `X, else Y`, the ledger
accepts only the first model the saved catalog lists (`quota.py agy-model`).

Daily-admin work that needs the claude.ai mail or calendar connectors stays on
`legacy` dispatch. `auto-v1` counts a required tool only as `mcp:<server>`
declared in each candidate's own setup-managed config (the prepared Codex
home's `config.toml`, `~/.claude.json` for Claude, or
`~/.gemini/config/mcp_config.json` for agy). The selection records
only that the declaration was read, not that the server connects; connector
names and a CLI on `PATH` never count.

Classify an implementation task top-down; the first row that fits wins:

1. **Exacting** if a defect that the task's own tests would not catch could
   (a) cross a trust boundary (authentication, authorization, secrets, sandbox
   or permission checks, handling of untrusted input), (b) corrupt state through
   concurrency (races, ordering, locks, atomicity, cancellation), or (c) make a
   gate, hook or script kill processes or delete or overwrite data that cannot be
   restored. One yes is enough.
2. **Ambiguous, multi-file or migration** if it is not exacting and any of these
   holds: the brief leaves a design decision open, the change touches more than
   one module or more than about three files, or it moves data, schema or
   configuration between shapes.
3. **Well specified** otherwise: the brief names the files and the checks that
   prove it, and no design decision is left.

Record the deciding test in the attempt's reason; of two plausible readings,
take the earlier row.

`gpt-6-astra` is the default for no row; use it only on the owner's request,
named in the `--reason`.

The Claude column names the 5.5 models by alias. Use fable only after a
capability-sensitive task failed on opus / high, or on the owner's request; its
usage-credit consent prompt can stall an unattended pane for up to 5 minutes
and the controller never answers it.

### Skills in briefs

Every worker and reviewer brief has one `Skills:` line for every event that
holds, written by `scripts/brief.py` (references/skills.md). Run
`skill_triggers.py check --brief <brief file>` before launch; `launch-command`
and `bind` refuse a brief that fails it. If `line` or `check` exits 2, do not
launch; report it (an unreadable brief, or a pstack apply pending or failed).
Skills change neither the work-type row nor the reason convention below.

### Plan stage and build stage

The ambiguous row runs as two ledger tasks under the same owner request. Each
has its own `tasks.py new` call and its own Linear child under the request's
parent (see `linear.md`, "Parent and child creation"); the build task's
description names the plan task's identifier.

- **Plan stage** (default agy `gemini-4-neon-xhigh` / xhigh; Codex `gpt-6.1-sol` / xhigh). The worker reads the code and writes a
  plan file `plan.md` in its task directory. It makes no code edits. The plan
  contains: the files to change; the steps in order; the tests to add, including
  a test for each new gate that fails when a mutation removes the gate; a mapping
  from every acceptance criterion to the steps and tests that satisfy it; and the
  risks and open questions. It also writes `self-check-<n>.md`, which records a
  read-only probe for every new mechanism (see brief.md, "Worker brief").
- **Controller check.** Before the build task is created, the controller checks
  the plan against the owner's criteria (every criterion mapped, every gate
  tested, no step outside the approved scope) and records the check in the plan
  task's `check` record and the plan child's closing comment. Open questions go
  to the owner through the question tool. A plan that fails goes back to a
  plan-stage worker; the build does not start.
- **Independent plan review (conditional).** Only for exacting,
  security-boundary, migration, or multi-PR plans, at most once; routine
  single-PR plans rely on the controller check alone.
- **Build stage** (default agy `gemini-4-hydrogen-medium` / medium; Codex `gpt-6.1-terra` / medium). The brief carries the original
  acceptance criteria and the absolute path of the accepted plan. When a step is
  wrong or incomplete, the build worker stops and sends a `question:`
  notification naming the step and what differs; it never departs from the plan
  silently or fills a gap by guessing. It delivers a pushed branch and its head
  SHA, never a PR; a series stays branches, and each opens its PR (ledger.md,
  "Merging") after the one below reads MERGED.
- **Escalation.** A fix after a failed check or review runs at
  `gemini-4-hydrogen-high` / high for agy (or `gpt-6.1-terra` / high for Codex) on the same build worker. Return to the plan stage
  (a new `gemini-4-neon-xhigh` / xhigh or `gpt-6.1-sol` / xhigh task that revises the plan) when the build worker
  reports a plan defect, or when a second fix at high fails for a reason the plan
  did not foresee. Hand the task to `gemini-4-neon-xhigh` / xhigh (or Codex `gpt-6.1-sol` / max) when a failure shows the
  work is exacting after all (it meets the exacting test above), or when the
  revised plan's build also fails. The three-attempt limit in SKILL.md counts
  the stages together.
- **`--reason` for each stage.** Quote the one table row both times: the Work
  type cell `Implementation, ambiguous, multi-file or migration` and the Default
  harness cell `agy`, then name the stage and its model, for example
  `Implementation, ambiguous, multi-file or migration / agy; plan stage
  gemini-4-neon-xhigh / xhigh` and `Implementation, ambiguous, multi-file or migration /
  agy; build stage gemini-4-hydrogen-medium / medium from plan <path>`. A fix at high or an
  escalation to exacting adds its trigger to the same quoted row.

Pass both values on every route. The flags below are today's launch; with a
ready launch plan the plan argv carries them instead (see profiles.md, "Worker profiles and
launch plans"):

- Agent tool: set `model` (`opus`, `sonnet`, `haiku`) and `effort` from the
  table. The table is the skill's explicit effort instruction for the tool.
- Herdr Claude worker: `-- --model <model> --effort <level>`. Implementation and
  document workers add `--settings ~/.claude/worker-floor/<impl|docs>.json`.
  That floor denies `gh pr merge`, `create`, `ready`, `reopen` and `+` refspec
  pushes; the controller opens and merges PRs. Implementation workers also add
  `--tools Bash,Read,Edit,Write,Skill,ToolSearch`, plus `,Agent` only when the
  brief grants in-process subagents. Keep `ToolSearch`: without it first-call
  usage rose by about 72k on the controller host. Never add `AskUserQuestion`: the Worker
  rules forbid question tools. Daily admin workers add neither.
- Herdr Codex worker: `-- -m <model> -c model_reasoning_effort="<level>"
  -c check_for_update_on_startup=false`. This launch-only update setting keeps
  the owner's interactive update notices; profile workers carry it in their
  own config. It does not bypass workspace or hook trust dialogs: report those
  blocks for the owner to resolve.

Launch workers without `CLAUDE_CODE_EFFORT_LEVEL` in their environment (for
example `env -u CLAUDE_CODE_EFFORT_LEVEL`); it overrides per-worker effort. Do
not change the user's own profile for this. Use argv arrays; never interpolate a
topic into shell code.

Every attempt's `--reason`, including a repair or a reuse of the same worker,
quotes its row in the table above: the Work type and Default harness cells,
copied exactly. When the attempt does not use that row's default harness, or the
profile profiles.md ("Worker profiles and launch plans") gives that work type, the reason also
says why. A row whose default harness is `either` has no default harness to
depart from. For example: `--reason "Research, many sources / agy; using Codex
because the source exists only there"`.

Record the choice with `attempt --kind ... --model ... --effort ...
--profile <profile> [--route <derived-route|agent>] [--plan <absolute-launch-plan.json>]
--reason ... --owner ...` (the reason names
the table row and any escalation). Record observed values only from evidence:

- Herdr route (Herdr 1 panes and `hc` terminals): after the worker's first
  turn, run `observe <task-id> --owner <owner> --transcript <log>
  --launch-prompt <prompt>`, passing the exact prompt text the worker was
  launched with. The log is the worker's own session log:
  - Claude: `~/.claude/projects/<cwd-slug>/<session-id>.jsonl`, where the slug
    is the launch directory with every `/` and `.` replaced by `-`. Launching
    with `-- --session-id <new-uuid>` names the file in advance. `observe`
    reads `.message.model` and the top-level `.effort` of each assistant entry
    written since the attempt was reserved, skipping `<synthetic>` and
    sidechain entries. A `cwd` below the launch directory (after the
    worker's own `cd`) is accepted only when every level is a real directory
    of the same checkout: no symlink, no nested `.git`.
  - Codex: `~/.codex/sessions/YYYY/MM/DD/rollout-<time>-<session-id>.jsonl`
    (local date). `observe` reads `.payload.model` and `.payload.effort` of each
    `turn_context` entry written since the attempt was reserved; Codex 0.166+
    rollouts carry no `agent_message` events, and none are needed.

  The log must name its own session (file name, entry `sessionId` or
  `session_meta.id`), must start inside the task directory, and its first user
  message must equal the launch prompt. The last check separates a worker from
  a controller that shares its directory: both logs sit in the same project
  directory and both mention the brief path, but only the worker's log opens
  with the launch prompt. When several candidate logs exist, a refusal naming
  the launch prompt means "not this worker"; try the next candidate.
  `observe` cannot prove that the log was written by the process in the bound
  pane. Two workers launched with the same prompt in the same directory during
  the same attempt are indistinguishable, so give each launch a distinct
  prompt (the task-specific brief path already does).
- Agent-tool route (conditional fallback, profiles.md): `attempt --route agent --plan <plan>`, then `bind --session
  <returned-native-agent-id>` rather than inventing a pane. A synchronous Agent
  call returns its id only when the worker finishes, so bind and record
  `running` then, with a note saying so. Then run `observe <task-id> --owner <owner> --transcript <path>` on
  `~/.claude/projects/<cwd-slug>/<controller-session>/subagents/agent-<agent-id>.jsonl`.
  It reads the model and effort recorded on every assistant turn.
  The controller files the Agent's returned final text as a task-local report and
  its bounded envelope as a JSON file, preserving criterion verdicts and evidence
  exactly; do not turn missing evidence into a pass. If the worker cannot write
  files, save its returned evidence as task-local files and cite those files in
  the envelope. After binding, explicitly record `running` as above, then `receive
  --file <envelope>` to enter `reviewing`, run and record the independent `check`,
  and accept with its check ID. This uses envelope-v1 on the same reserved attempt;
  no invented pane or new attempt is needed for a synchronous result.

On either route, exactly one (model, effort) pair must appear. No counted
entry, an entry missing its model or effort, and mixed pairs (for example a
model switch mid-session) are refused, and a refusal clears any value an
earlier `observe` recorded, so `accepted` cannot rest on it. A mismatched
file name or a non-regular file is also refused, because these logs are not a
published interface. After a refusal, report the route as unobserved rather
than binding the requested values by hand. `bind --model/--effort` is the
legacy-contract hand-recorded path: `tasks.py` refuses it on every envelope-v1
route, including Agent. Use `observe --transcript <session-log>` and, on terminal
routes, `--launch-prompt <prompt>`. Agent effort comes from the subagent transcript.
`bind --pane` / `--session` without values still works. Only legacy-contract tasks
keep hand-recorded values.

`accepted` requires the observed model to match the request (a Claude alias
matches its full model ID) and the observed effort to equal it. Pass the same
envelope contract in every brief. Do not claim a fake fixture proves a live
dispatch.
