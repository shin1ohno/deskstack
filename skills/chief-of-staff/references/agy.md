# agy controller and workers

## agy controller

Invoke this skill in Antigravity CLI (`agy`) with `/chief-of-staff`. The routing
table in `references/dispatch.md` keeps the `CoS itself` / `agy` cell as
`none (not used)` (owner decision OQ2), while running a Chief of Staff
controller in `agy` is supported under the constraints below.

- **Start constraints.** Start an `agy` controller inside a local `hc` (or
  Herdr 1) terminal **without** `--remote-control` or `--remote-agent`. Tool
  commands must run as direct child processes of the foreground `agy` process so
  `caller-context.py resolve` can prove local terminal ancestry.
- **Caller identity and `harness`.** `python3 ~/.agents/skills/herdr/caller-context.py resolve`
  verifies live terminal process ancestry and reports `"harness": "agy"` from
  verified foreground process evidence (`hc get` foreground `name`/`argv[0]`
  basename, or Herdr 1 foreground `argv[0]` cross-checked with `agent`).
  Environment variables (`ANTIGRAVITY_*`, `CLAUDE_CODE_*`, `CODEX_*`) never set
  `harness`.
- **Controller Stop guard.** Once `~/.gemini/config/hooks.json` is deployed by
  `cookbooks/claude-code/agy-hooks.rb`, `cos-controller-watch` invokes
  `~/.claude/hooks/agy-cos-hook.rb --event stop --role controller` (reusing
  `cos-watch-status.rb` with a 5 s internal timeout). When live unguarded `hc`
  or Herdr 1 worker attempts exist and no `watch.py` watcher is armed, it emits
  `{"decision":"continue","reason":...}` with the exact `watch.py run --owner`
  arm command. It prints `{}` when `continuationActive` is true, when armed, for
  worker sessions (`COS_WORKER_TASK_ID` set), for non-CoS sessions, and on any
  error or timeout.
- **Worker state hooks.** With `~/.gemini/config/hooks.json` deployed,
  `cos-worker-state` invokes `~/.claude/hooks/agy-cos-hook.rb` on `Stop` and
  `PostToolUse` (`run_command`), writing `<task-dir>/state-<n>.json`
  (`harness: "agy"`) and `events-<n>.jsonl` under the same task/attempt regexes,
  sanitization, 300-byte field cap and 256 KiB event-log cap. Because `agy`
  hooks receive no tool stdout, `git commit` and `gh pr create` are recorded as
  `command issued` milestones; `digest-<n>.json` remains out of scope.
- **Model `VARIANTS` limit.** `scripts/agy.py` `VARIANTS` accepts exactly 5
  owner-approved `(model, effort)` pairs (OQ6):
  - `gemini-4-hydrogen-low` / `low`
  - `gemini-4-hydrogen-medium` / `medium`
  - `gemini-4-hydrogen-high` / `high`
  - `gemini-4-neon-high` / `high`
  - `gemini-4-neon-xhigh` / `xhigh`
  Native `agy` models outside this set (such as `gemini-4-neon-medium`,
  `gemini-4-neon-low`, and `gemini-4-hydrogen-xhigh`) are refused by the ledger.
- **Secret handling.** Never log, echo, paste, or commit `ANTIGRAVITY_*`
  environment variable values: `ANTIGRAVITY_CSRF_TOKEN` is a live local session
  secret. Inspect environment variables by key name only.

### agy workers

agy runs as an `auto-v1` worker on local `herdr1` or local `hc`, with one of
the five model IDs in the model table (dispatch.md) and the matching effort. Its native
default is not profile-isolated (`profile_isolated: false`). `quota.py
agy-model --work-type <row> [--stage <stage>] [--failed-check] --catalog
<saved catalog>` prints the model and effort the ledger accepts for the
attempt's saved native catalog. Prepare the task-local default plan with
`worker-profile prepare --harness agy --route <hc|herdr1> --catalog <saved
catalog> --model <printed model> --effort <printed effort>`, register the
quota selection, then reserve with `tasks.py attempt <task> --owner <owner>
--kind agy --route <hc|herdr1> --default-plan <task-dir>/<plan>.json --model
<printed model> --effort <printed effort>`.

On `herdr1`, start it through the ledger in this order:

1. `launch-command --prompt <launch-prompt>` freezes the first request; the
   prompt is in the frozen argv once.
2. `worker-open --herdr-session <s> --launch-file <task-dir>/<launch>.json`
   allocates a shell tab only.
3. `bind --pane <id> --terminal-id <id>` records the allocation as
   `allocated_not_started`.
4. `worker-start` journals the start intent, starts the frozen argv and reads
   back the live argv and executable.
5. `observe` reads the native transcript and cache (hydrating truncated prompts
   from sibling `transcript_full.jsonl` under the same regular-file guards when
   compact `transcript.jsonl` truncates a long prompt); only a completed model
   response counts.

On `hc`, `launch-command` includes the controller `PATH`, `worker-open
--hc-session <s> --launch-file <task-dir>/<launch>.json` starts `agy` directly
via `/usr/bin/env`, then `bind` and `observe` run in order (no `worker-start`).
When the attempt's `execution_cwd` passes `placement.verified_cos_worktree`
(a dedicated worktree under `COS_WORK_ROOT` backed by a `<repository root>/<repo>` (site.md names the root)
repository), `launch-command` and `launch_recipe` pass `--settings
'{"trustedWorkspaces":["<worktree>"]}'` for that session only (never saved to
disk), because `agy` does not inherit `trustedWorkspaces` from parent
directories; unverified directories receive no trust flag.
On `hc`, `agy` reports OSC 7501 `idle`, `working`, `done`, and `blocked`, exits
cleanly on `hc kill` with an empty process group, and resumes via
`--conversation`.

Never send the prompt again with `agent prompt` and never type into the pane.
(On `hc`, never use `hc send`.)
A resumed agy worker (`attempt --reuse-agent`) keeps the same conversation UUID
in a new tab and freezes a new turn request; `settle --session-id <uuid>` comes
first. The `herdr1` watch block (`# watch-route: herdr1` in `herdr1-route.md`) or `hc` watch block
(`# watch-route: hc` in `hc-route.md`) applies unchanged. Once `~/.gemini/config/hooks.json`
is deployed, `agy-cos-hook.rb` writes `state-<n>.json` (`harness: "agy"`) and
`events-<n>.jsonl` for agy workers while `digest-<n>.json` stays absent; without
deployed agy hooks, there is no `state-<n>.json` or `digest-<n>.json`: on
`reason=blocked` read the dialog with `agent read` and report it; never answer
it. (On `hc`, read it with `hc read`.) Reports arrive only through the inbox and the envelope; after acting on an
inbox message run `inbox-ack` and re-arm the watch. After a stop, a quota or
usage screen goes through `interruption-inspect` and the owner question with
quota unknown, never a fallback; agy has no read-only status, so only a known
reset or the owner's answer ends that wait. An `auto-v1` agy task has no
helpers.
