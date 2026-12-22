# Worker profiles, launch plans and fallback gates

## Worker profiles and launch plans

Profiles: implementation/review/operations use `dev` (common+dev); controller
uses `cos`; documents use `writing`; other research/admin uses `common`. Pass the
choice to every `attempt` as `--profile <profile>`; `tasks.py` has no default,
so the ledger always records it. Profiles apply only to workers the controller
launches. A session the owner opens directly keeps the full instruction set.

### Route derivation

The controller's own terminal decides the worker route. Run
`caller-context.py resolve` right before the reservation and use only its result,
never an environment variable, focus, an earlier ledger route or a user statement:

| `resolve` result | Route | `worker-open` session |
|---|---|---|
| `hc-foreground-ancestry` | `hc` | `--hc-session <server>` |
| `foreground-ancestry` or `foreground-resume-session` | `herdr1` | `--herdr-session <session>` |
| unverified, or any other method | none: dispatch stops | none |

`attempt` repeats this check itself. Omit `--route` to take the derived route; a
different terminal route, or a verified controller that is not the task owner, is
refused before an attempt is reserved. The attempt records `route_decision`
(method, owner, session, derived route, and `agent_reason` for a fallback).
A remote machine is a destination the request names, not a fallback: follow
remote.md from a Herdr 1 controller.

1. Use the derived route.
2. If it fails before a start, repair it on the same route: list again, or use
   `group-reconcile` / `group-settle` (herdr1-route.md).
3. If that does not help, use `--route agent` only when all of these hold, also
   when the owner asked for the Agent tool from the beginning:
   - the harness is Claude and the task is not `auto-v1`;
   - the `--route agent` plan says `launch_ready: true` and is passed as `--plan`;
   - no terminal start was attempted or is unknown in the request/action lineage;
   - the request needs neither a separate pane (`--fresh-worker`) nor a remote machine;
   - the controller is verified.

   Put the cause in `--reason` and name the switch in the next report. The ledger
   enforces these conditions except the remote one, which it cannot see: check
   that against the request, and check for a start made outside `worker-open`.
4. Otherwise stop and report the cause and the action it needs.

Never move between `hc` and `herdr1`, to another hc namespace or machine, or into
the controller's tab. These cases stop:

| Case | Action |
|---|---|
| Caller unverified, `HC_SOCKET` set, or processes changed during the check | Report the `resolve` error; `agent` is not allowed either |
| Verified owner differs from the task owner | Reserve nothing; resume after a proper handoff |
| hc core or Herdr socket was replaced | Keep the allocator's refusal |
| Start result unknown (`start_unknown`) | No restart or switch; use `reconcile-start`, or `recover-start` where hc-route.md or herdr1-route.md allows it |
| Inherited worker is on the other route | Do not reuse it. Confirm it ended, then start a fresh worker if attempts remain |
| `auto-v1`, Codex or agy without a usable terminal route | Stop; `agent` is not available |
| Profile isolation is a criterion and `launch_ready` is false | Stop |
| Remote machine unreachable, or its data boundary not approved | Stop; never substitute a local worker |
| hc controller to a saved Herdr 1 machine | Refused until it is tested on a real machine |
| Trust or permission dialog | Report it; never answer it |

### Prepare and read the plan

Before each fresh launch, select the harness, profile, model, effort and reason,
take the derived route, then prepare a plan with `bin/worker-profile` from a setup
checkout whose `main` matches the applied claude-code cookbook (the setup
checkout site.md names). Pass those selected values, the task cwd, a new
unique directory under the task directory, and that route:
`hc` for an hc terminal, `agent` for the Agent tool,
`herdr1` for a Herdr 1 pane. Every flag except `--catalog` is required; without
`--route` the plan always says `launch_ready: false`. Pass the call as an argv
array, never a shell string:

```text
python3 <setup-checkout>/bin/worker-profile prepare --harness <claude|codex> \
  --route <hc|agent|herdr1> --profile <profile> --model <model> \
  --effort <effort> --reason <attempt-reason> \
  --cwd <task-cwd> --directory <task-dir>/plan-<unique-launch-token> \
  [--catalog <task-dir>/codex-models.json]   # Codex: saved `codex debug models` output
```

`prepare` never launches anything. It refuses (exit 1, `{"error": ...}`) when the
deployed profile or Codex home is missing or differs from the rendered source,
and it writes `<task-dir>/plan-<unique-launch-token>/launch-plan.json` otherwise.
The directory identifies a preparation, not an attempt number that has yet to
be reserved. Keep the returned path for retries; never overwrite that directory.
Read that file and use the profile launch below **only when all of these hold**:

- `launch_ready` is exactly `true`;
- `harness`, `route`, `profile`, `model`, `effort` and `cwd` equal the selected values and task;
- `argv[0]` equals `harness`.

An existing preparation directory or a failed attempt reservation is a state
reconciliation problem, not a fallback condition. Follow the retry procedure
in ledger.md ("Ledger operations") and keep the saved plan. For an unavailable/stale deployed
profile, `launch_ready: false`, or a mismatch in the checks above, keep today's
launch exactly as described in herdr1-route.md ("Launch example") and dispatch.md ("Model and effort per
attempt", including the worker-floor settings and the `--tools` allowlist for
implementation workers, and do not call the worker profile-isolated. `launch_ready`
is true for claude×hc, claude×agent and codex×hc (2026-11-08), and claude×herdr1
and codex×herdr1 (2026-11-09 canary on the controller host). Codex on the Agent tool remains
unsupported. Prepare and validate the plan before reserving the attempt, then
pass the same selected values and `--plan <absolute-plan-file>` to `attempt`
only when launching from it. Check the returned attempt against the plan before
creating a pane. Reuse follows the ledger.md ("Ledger operations") procedure: no preparation,
no new launch, and inheritance of the original plan. Omit `--plan`
on a fresh fallback and record `launch_ready false: default launch` (or the actual
refusal/mismatch) in the `update --state running` note.

### Profile launch per route

Preserve the plan argv and profile snapshot. Strip the controller notification
pair from env_set and append it to env_unset even for old snapshots; the allocator
generates reserved COS metadata. Pass the resulting fields as argv arrays.
Never build a shell string from them. The route's own additions stay as today
and come after the plan argv: the prompt, then for implementation and document
Claude workers `--settings ~/.claude/worker-floor/<impl|docs>.json`, then for
implementation workers `--tools Bash,Read,Edit,Write,Skill,ToolSearch` (plus `,Agent` when the brief grants in-process subagents)
(last, because it is variadic). On hc and herdr1 `prepare` always records this
suffix as the plan's `worker_floor` (`--floor docs` for document workers), and
`tasks.py attempt` refuses a Claude terminal plan without it and stores it as the
attempt's `launch_options`; omit `--launch-options`. The plan argv already carries the model and
effort flags. After the first turn, run `observe --transcript <log>
--launch-prompt <prompt>` as on every Herdr route. The Claude session log
path depends on the cwd, as today. Codex writes rollouts under
`$CODEX_HOME/sessions`, so a profile worker's rollout is under the plan's
`codex_home`, not `~/.codex/sessions`; `observe` accepts it by file name.

- **Herdr 1, Claude or Codex.** The allocator passes one `--env <KEY>=<VALUE>` to the new worker tab
  per sanitized `env_set` entry. Herdr 1 has no unset option (`tab create --help` lists
  only `--env`), so before `agent start` clear `env_unset` in the new pane with
  `herdr pane run <returned-id> unset <NAME> ...`, after checking each name
  against `^[A-Z_][A-Z0-9_]*$`, and wait for its shell prompt (set `unset_cmd` to
  the typed `unset ...` text and the start step waits for the prompt line below
  it, then retries once on `agent_pane_busy`). `agent start
  --kind <harness>` runs the canonical executable, so pass `argv[1:]` after
  `--`:

  ```text
  python3 <skill>/scripts/tasks.py worker-open <task> --owner <verified-owner> --herdr-session <s>
  herdr --session <s> pane run <returned-id> unset <env_unset names>
  # Claude:
  herdr --session <s> agent start <reserved-agent-name> --kind claude --pane <returned-id> \
    -- <plan.argv[1:]> <launch-prompt> [route additions]
  herdr --session <s> agent wait <reserved-agent-name> --until working --until blocked --timeout 30000
  ```

  For Codex, run the Codex start step in herdr1-route.md ("Launch example") with `<plan.argv[1:]>`
  in place of its `-m` and `-c` options and the prompt still last. Do not send the
  first prompt with `agent prompt`: herdr1-route.md ("Launch example") explains why. Then start the
  background wait loop from that section.

  The allocator-generated worker variables arm state/digest hooks; the
  controller notification pair is always unset.

- **Herdr 2 (`hc`), Claude or Codex.** Wrap the plan argv in `/usr/bin/env`, one
  `-u <NAME>` per `env_unset` entry and one `<KEY>=<VALUE>` per `env_set` entry,
  plus the controller's PATH (see `hc-route.md`). `env` resolves `argv[0]`
  through that PATH; confirm it finds `~/.local/bin/claude` or `codex` first. For
  a Claude worker, add `COS_WORKER_TASK_ID=<task-id>`,
  `COS_WORKER_ATTEMPT=<attempt>` and `COS_STATE_DIR=<absolute state root>` as
  `<KEY>=<VALUE>` too; always unset the controller notification pair.

  ```text
  hc run --json --bg --name <name> --cwd <plan.cwd> --parent <verified-controller> --outlive-parent --no-notify \
    --label herdr.space=<recorded-space> --label herdr.tab=<allocation-tab> \
    --label cos.owner=<full-group-key> --label cos.allocation=<allocation-id> -- /usr/bin/env -u <NAME> [...] \
    <KEY>=<VALUE> [...] PATH=<controller PATH> <plan.argv...> <prompt> [route additions]
  ```

- **Agent tool (Claude only).** Prepare a Claude plan (`--harness claude --route agent`) for
  the gate above. The Agent tool takes no argv or environment: the definition
  `~/.claude/agents/profile-<profile>.md` (`omitClaudeMd: true`, deployed by
  `claude-code::worker-profiles`) carries the same rendered text. Confirm that
  the file exists and that the sha256 of its body after the front matter's
  closing `---` and blank line equals the plan's `instruction_sha256`. Then call
  the Agent tool with `subagent_type: "profile-<profile>"` and the attempt's
  `model` and `effort`. Record `attempt --route agent` and `observe` as in the
  Agent-tool bullet in dispatch.md ("Model and effort per attempt"). When the gate fails, do not use the
  Agent tool; stop as in "Route derivation".

A route that cannot carry the profile text, the model and the effort together
cannot meet a profile-isolated acceptance; report that blocker. The same rendered artifact supplies every route.

### Ledger work mode (step M8, opt-in)

Worker facts go to the cos-ledger work function only with
`COS_LEDGER_MODE=work` in the worker's environment; leave it unset (or `files`)
on every route by default, which is also the rollback. To opt a local attempt in
on a host whose `~/.config/cos-ledger/config.json` is personal and has the work
URL and worker role, open it with `tasks.py worker-open ... --ledger-mode work`:

1. worker-open issues the attempt's credentials: it assumes `cos-ledger-worker`
   as `w.<task16>.<n>` from the config's source profile and writes
   `~/.local/state/cos-ledger/creds/<task>.<n>.json` (0600, 1 h). It records the
   path and expiry on the attempt, never a key. A refusal (work boundary, no
   worker role, AWS error) fails worker-open; `--machine` refuses work mode.
2. Placement adds `COS_LEDGER_MODE=work`, `COS_LEDGER_CREDS` and
   `COS_LEDGER_STATE` (and `COS_LEDGER_CONFIG` when the controller has it) to
   the worker's `env_set` beside `COS_WORKER_TASK_ID` and `COS_WORKER_ATTEMPT`.
3. `watch.py run` renews the file within 15 minutes of its expiry while the
   attempt is live. Each tasks.py save deletes it once the attempt has ended
   (receive, accepted, retry, cancel, `--end-attempt` or a newer attempt).

`inbox.py`, `cos-worker-state.rb` (and `agy-cos-hook.rb` through it) and
`cos-worker-stop-notify.rb` then also queue MSG, CHK, HOOK, hook events, DIG and
the envelope in `~/.local/state/cos-ledger/worker/<task>.<n>/outbox/`, after the
task-directory files, which stay what the controller reads. The hooks spawn
`cosl drain` detached and never wait. Expired or missing credentials, an
offline host or a failing function leave the facts queued; `cosl observe
--task-id T --attempt N` shows the queue, parked entries and the credential
expiry, and `cosl drain` sends them after renewal. The work function takes the
attempt from the session name, so a fact naming another attempt is refused
(403) and parked.

### Minimal-load floor and kits

`prepare` with `--events`, `--task-kind`, `--scope` or `--kits name:reason,...`
(instead of `--profile`) composes the worker floor plus the kits that
`instructions/kits.json` selects; the plan records `kits`, `kit_reasons`,
`kits_sha`, `kit_delivery` and `kit_file`. Delivery per route:

- Claude hc/herdr1: push. `instructions.claude.md` (floor + kits) is the
  `--append-system-prompt-file`, with `CLAUDE_CODE_DISABLE_CLAUDE_MDS=1`.
- Codex: the `worker` home (its AGENTS.md is the floor) plus the kits as
  `-c developer_instructions=...`.
- Agent tool: `subagent_type: "profile-floor"` carries the floor; the kits are
  pulled from `kits.md`.
- agy: `~/.gemini/AGENTS.md` is the neutral floor; the kits are pulled from `kits.md`.

Pass the plan to `skill_triggers.py line --kits <plan>`: the attempt's index
then names the pull file, the at-trigger reads and one `kit:<name>` entry per
kit for `skills-report-<n>.json`. A composed plan stays `launch_ready false`
until its (harness, route) pair is in `KIT_CANARIED` in `bin/worker-profile`,
added only after `bin/kit-canary` passed on that route. The Agent route
switches from `profile-<profile>` to `profile-floor` behind the same gate;
until then the static `profile-*` agents and `--profile` presets stay the
default. `bin/cos-controller` starts a controller with the floor plus
core-controller, memory, delegation and ja-writing; use it only after a canary.

### Before any fallback

Before a quota step after a watch ends (`idle`, `gone`, `transport`, a worker
report of a stop) run this block with `skill`, `task`, `owner`, `selection` and
`selection_sha256` set. It scans the bound native transcript, including Claude
sidechains, before any quota selection; a policy hold or incomplete coverage
stops it. A Codex or agy attempt never returns clear coverage after it started:
use the post-start interruption question instead.

```bash
# failure-path: scan-before-quota
scan=$(python3 "$skill/scripts/tasks.py" policy-scan "$task" --owner "$owner") || { echo 'next=technical_stop'; exit 0; }
if [ "$(printf '%s' "$scan" | jq -r '.task.policy_hold.state // empty')" = active ]; then
  echo 'next=report_policy_hold'; exit 0
fi
case "$(printf '%s' "$scan" | jq -r '.policy_coverage.status // empty')" in
  coverage_clear|covered_with_released_denials) ;;
  *) echo 'next=technical_stop'; exit 0 ;;
esac
python3 "$skill/scripts/tasks.py" quota "$task" --owner "$owner" \
  --selection-file "$selection" --selection-sha256 "$selection_sha256" > /dev/null || { echo 'next=technical_stop'; exit 0; }
echo 'next=selection_registered'
```
