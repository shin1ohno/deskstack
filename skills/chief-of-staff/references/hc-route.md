# Herdr 2 (`hc`) route

Load when the controller runs in a Herdr 2 (`hc` / `herdr-core`) terminal.
Everything below was observed on the controller host on 2026-11-07. Check the
installed `hc --help` and the `herdr-core` skill before relying on any flag.

For `agy` controllers and `agy` workers on local `hc` (start constraints,
caller `harness`, Stop guard, worker state hooks, `VARIANTS`, launch and
retirement), see [references/agy.md](agy.md).

## Route and identity

The route is derived, never chosen or asked. A controller verified as
`hc-foreground-ancestry` uses `hc`; one verified in a Herdr 1 pane uses
`herdr1`. If verification fails, dispatch is blocked. Never switch between
`hc` and `herdr1` as a fallback. Order and stops: profiles.md ("Route derivation").

Herdr 1 panes and Herdr 2 terminals are separate systems: a pane ID is not a
terminal ID, and neither CLI controls the other's processes. A session running
under `herdr-core hold` has `HC_TERMINAL_ID` set and no `HERDR_*` variables.
Inside that controller terminal, run
`python3 ~/.agents/skills/herdr/caller-context.py resolve` (Codex must run
with `--no-daemon` so its tools retain terminal ancestry). The helper uses
`hc get --json <terminal>` to check that the local terminal is live and both
its root PID and foreground PID are caller ancestors, then rechecks them for
replacement. `HC_TERMINAL_ID` alone is not proof. An active Herdr 1 environment
keeps the existing Herdr 1 verification route.

Require `verified: true` and use the returned `owner` as the ledger's
`--owner`: `hc:<server>#<terminal>`. Here `<server>` is the hc CLI's session
namespace from `HC_SESSION` (trimmed, `default` when empty/unset), not a
session name attested by the core. The installed hc exposes a permanent core
ID and display hostname, but not its session namespace. The helper therefore
rejects hc verification whenever `HC_SOCKET` is set, since it can redirect
that namespace to a different core. Never hand-build the key. If hc is
unavailable, the terminal is absent/finished, process evidence is unavailable, ancestry does not match,
or processes change during verification, hc proof fails. A daemon may have
inherited a stale `HC_TERMINAL_ID`; only when `CODEX_SESSION_ID` is a canonical
UUID does the helper then attempt the independent Herdr 1 Codex resume-session
proof, including its live-process recheck. It never falls back to the Herdr 1
inherited-environment route. A successful resume proof returns Herdr 1
session/socket/pane fields, so use that route's owner key. If both proofs fail,
dispatch is blocked and the error retains the hc reason. Report that error
without selecting another terminal. `prepare`/`verify`
require a canonical UUID `CODEX_SESSION_ID` and implement Herdr 1 Codex visual
proof; they cannot verify hc controllers.

## Launch and placement

Keep the verified namespace and actual `hc server status --json` core ID.
`HC_SESSION` chooses a core, not a UI space. The allocator uses one recorded
named `herdr-app` space per controller/target and one tab per worker/helper,
reviewer or resumed allocation. It never splits a controller or existing worker,
selects/restores focus, starts another core or invents `hc tab/workspace` commands.

### Where a worker is placed

The rule below decides the space, tab and pane of every worker the allocator
opens. Yebisu and the official app read the same `herdr-app` document
(yebisu `docs/herdr-app-document.md`, H-1 to H-8). They draw a space, a tab and a
pane only when the document's tree holds them. A terminal that has
`herdr.space`/`herdr.tab` labels but no leaf in the tree shows in no tab.

- **Space.** Each controller gets one dedicated space per target, which is the
  allocation group's space. Its id stays `cos-workers-<group key>-g<generation>`.
  A new generation gets a new id only when the old space is gone. A new group's
  space is named `Workers · <controller title>`, where the title is the
  controller terminal's `title` from `hc get --json <controller>`. Leading
  status glyphs are dropped and whitespace is collapsed. The title part is cut
  at a word boundary to at most 40 characters. When the title is empty, the
  name is `Workers · <controller address>`, for example `Workers · t4x`. A
  group created before this rule keeps its `cos-workers-<hash12>` name:
  nothing is renamed.
- **Tab.** Each worker, helper, reviewer or resumed allocation gets its own tab
  with one pane. The allocator never splits a pane, so a tab never holds a
  second pane. The tab name is `<Linear ID> <short title> · <role>`, for example
  `ABC-663 readable Workers space and tab · build`. The Linear ID is the task's
  Linear child, or the first 8 characters of the task id when the task has none.
  The short title is the task topic without a leading kind word (`Build:`) or
  the Linear ID. It is cut at a word boundary to at most 30 characters. The role
  is `helper` for `helper-open`; the second and later helper tabs of one task,
  counted over all its attempts, end in ` #<n>` (`... · helper #2`).
  Otherwise it is `review` or `plan` from the task's `--task-kind`, and
  `build` for every other kind (build, ops, research or none). The group's first tab is the anchor shell `Workers`. Existing tabs
  keep their names.
- **Identity.** Names are for display only. The allocation is identified by the
  terminal labels: `herdr.space`, `herdr.tab`, `cos.owner`, `cos.allocation`
  and, for allocations opened under this rule, `cos.task=<task id>`.
- **Visibility check.** After worker-open publishes the tab, it reads the
  document again (`doc.get`, the allocator's own reader). It requires the space
  id, the tab id and the terminal's pane. If one is missing, worker-open fails
  closed with `herdr-app document readback lacks ...`. The terminal, its
  receipts and its binding stay recorded, so arm the watcher on the recorded
  address, as for any publication failure.
- **Report.** `tasks.py group-reconcile --report --owner <owner> --hc-session <s>`
  is read-only: `hc ls`/`hc get` and one `doc.get`. For every group whose
  verified creator is `<owner>` on this core, it lists whether the space is in
  the document and, for each member, its terminal state and whether its tab
  and pane are present. Live members that cannot be seen are listed under
  `missing`. It writes nothing and lists no other controller's group.
- **Recovery.** For a `ready` group whose space, a live member's tab or only
  that tab's pane is missing from the document, run
  `tasks.py group-reconcile --owner <owner> --hc-session <s> --group-key <key> --generation <n> --evidence <file>`.
  It republishes the missing space and tabs through the same write gates as
  worker-open: a version-checked `doc.set` that rereads up to three times on a
  conflict, a readback, an exact native identity check of every terminal, the
  controller-space exclusion and the refusal of foreign tabs. The anchor is
  republished first. The command runs, kills and moves nothing. It skips
  terminals that are finished or removed and allocations whose publication is
  unresolved (finish those with worker-open or `recover-start`). It refuses a
  terminal that was moved to another space or tab. It saves
  `worker-spaces/<key>/g<n>/republished-<id>.json`. A tab that kept its id but
  lost its pane gets the pane back in the same tab; while it is empty, every
  worker-open in the group refuses and names this command (or, when that
  terminal has ended, says to remove the empty tab in the app).
  A worker-open that finds the space gone while members are live marks the
  group `displaced` with `drift` `{reason: layout-absent}` and names this
  command. group-reconcile republishes such a group like a ready one and
  returns it to `ready` only after every worker-open group check passes again.
  After a failed worker-open of a legacy-policy task, run worker-open again:
  it returns `already_open`. An `auto-v1` task is different: the failure
  records an unknown start (`start_unknown`, `ambiguous_start`), and
  worker-open refuses it. Run `recover-start` (see "Recover an interrupted
  start" below). If that refuses, run
  group-reconcile so Yebisu shows the worker, arm the watcher on the recorded
  address, and set the task `needs-user` for an owner decision
  (`tasks.py update <task> --owner <owner> --state needs-user --note <why>`).
  Any other displaced group still goes through the displaced-group
  reconciliation under Cleanup. Yebisu removes the pane of a terminal that has ended, then a tab or space left empty
  ("Ended terminals leave the document" in the Yebisu document), so a space
  whose terminals all ended does not come back. The next worker-open opens a
  new generation.

Prepare the task's launch-command JSON in the controller with its actual PATH,
then open it through the ledger. The file must be a regular contained task
artifact; the allocator uses argv/env_set/env_unset/cwd, never its command string.
For `auto-v1`, register the current quota selection first. The allocator writes
an allocation-linked start intent before `hc run`, then binds its creation
receipt and two live foreground/process readbacks to the same intent and frozen
recipe before `bind` or `observe`. A lost response is `start_unknown`: do not
retry or write a receipt by hand. See "Recover an interrupted start" below.

The 60-second selection lease must hold when the start intent is journaled.
If it ends while `hc run` is still creating that worker, worker-open finishes
the same start (publication, readback, start receipt) and keeps the
reservation, but the expired lease authorizes nothing else: renew it with
`tasks.py quota --selection-file` before `bind`. A live hc terminal without a
tab in the document has not moved; it does not displace its group.

Right after `hc run`, worker-open saves which process it started (PID, start
time, executable) as `placement-<n>/<allocation>.process.json`. The start receipt
and any recovery must match that process: the terminal can later show another one
with the same binary and arguments.

### Recover an interrupted start

worker-open can stop between its start intent and its start receipt: a lost
`hc run` answer, a refused or timed-out publication, a crash, or a kill. The
attempt is then an intent or `start_unknown`, and worker-open refuses it. Run
these from the controller, with the PATH that opened the worker:

```text
python3 <skill>/scripts/tasks.py reconcile-start <task> --owner <owner>   # after a kill
python3 <skill>/scripts/tasks.py recover-start <task> --owner <owner>
```

1. If worker-open was killed, run reconcile-start first. A kill leaves the plain
   intent, which reconcile-start records as `start_unknown`. It refuses for 60
   seconds after the intent, while the process that ran worker-open lives, and on
   another host. It inspects the terminal, writes `hc-reconciliation-*.json`, sets
   `needs-user` and adopts nothing. If it refuses with `lost creation response`,
   the ledger already has the creation receipt: go on to step 2.
2. Register the same selection request again with `quota` if it is gone.
3. Run recover-start. It runs, kills and moves nothing.

It refuses unless the start intent, its lineage order, the creation receipt, the
registry entry, the frozen recipe and the exact hc terminal identity all match,
and any group displacement is exactly this unpublished terminal. A live worker
whose hc status is `idle`, `done` or `working` must also pass the native process
readback against the intent's executable and boot ticks, and be the saved process.

Without a creation receipt it first requires a `ready` group with this member, the
journaled intent and lost start, and exactly one terminal, live or finished, with
the allocation's labels; that terminal must match the request and not predate the
intent. Its foreground must pass the same readback and have the terminal's own
`pid`, the process `hc run` started. It then saves the creation receipt and process
proof (`creation: attested`) and goes on; if it stops there, run it again. A refusal
before that saves nothing; a finished terminal is refused.

A kill can also leave the creation receipt file `placement-<n>/<allocation>.json`
on disk while the task or the registry does not name it. After the same proof
recover-start adopts that file unchanged (`creation: receipted`), if it cites this
start intent and names the attested terminal. It refuses any other file there with
`a stopped recovery left a different receipt`. Do not edit or remove the file; the
owner decides.

The `outcome` field says:

- `started`: the worker has its start receipt and `start` journal entry, and gets
  the reservation back when the registered request is unchanged. An unpublished
  worker gets its reserved tab. A publication that timed out is never
  repeated: `layout` is `placed` if the write arrived, otherwise `absent`, and the
  worker runs on without a tab.
- `unproven`: the worker has a creation receipt but no saved process, as under an
  older ledger. Nothing is adopted, published or released; the task becomes
  `needs-user`. If the group is displaced, see `group-restore` under Cleanup.
- `finished`: the terminal ended unpublished. Only its group returns to ready; the
  attempt stays `start_unknown` and the task becomes `needs-user`.

Each writes `hc-start-recovery-*.json` in the task directory. A `blocked` terminal
is refused; retry later. After `started`, run `update --state running --evidence <receipt>`, then `observe` and `receive`; the
attempt keeps the pane that worker-open recorded, so it needs neither a selection
renewal nor a `bind`. If recover-start stops partway, a second run never repeats
the document write or the start receipt. It refuses once the publication was
confirmed or a start receipt exists, and the attempt stays `start_unknown` for an
owner decision.

A native installer may re-point the recipe program (`claude` on PATH) while
started workers still run the old binary. Their checks then use the binary their
start receipt proved, and the process must still run exactly that file; a
selection registered after the update may name the binary the program resolves
to now. New starts always use the current resolution.
A missing ready profile retains the documented `source: legacy-native` fallback:
record its reason, kind/model/effort/profile, explicit native flags, cwd and the
same four launch fields. That fallback cannot satisfy a profile-isolation criterion.

```bash
# placement-phase: hc-worker
set -euo pipefail
python3 "$skill/scripts/tasks.py" launch-command "$task" --owner "$owner" --prompt "$launch_prompt" > "$launch_file"
allocation=$(python3 "$skill/scripts/tasks.py" worker-open "$task" --owner "$owner" --hc-session "$s" --launch-file "$launch_file")
printf '%s\n' "$allocation" > "$open_result"
terminal=$(printf '%s' "$allocation" | jq -er '.placement.pane')
if [ "$(printf '%s' "$allocation" | jq -r '.already_open')" = true ]; then
  echo 'Existing process verified; monitor it without another run.'
  exit 0
fi
python3 "$skill/scripts/tasks.py" bind "$task" --owner "$owner" --pane "$terminal" \
  --terminal-id "$(printf '%s' "$allocation" | jq -er '.placement.terminal_id')"
# Observe the actual native session/model/effort, then arm the per-worker watch.
```

The native process command remains an argv array, with the controller as parent:

```text
hc run --json --bg --name <reserved-name> --cwd <task-cwd> --parent <controller-address> \
  --outlive-parent --no-notify --label herdr.space=<owned-space-id> --label herdr.tab=<allocation-tab-id> \
  --label cos.owner=<full-group-key> --label cos.allocation=<allocation-id> \
  --label cos.task=<task-id> -- /usr/bin/env \
  -u <env_unset> [...] PATH=<controller-PATH> <env_set> [...] <native-argv> <prompt> <route-options>
```

Codex includes `--no-daemon`. The allocator strips inherited/profile controller
notification variables before applying env_unset, then supplies its own reserved
worker metadata. `run --json` returns top-level address/created_ms/labels/argv/cwd/
state/parent/notify. Fresh get verifies the core, full native creation identity,
exact placement labels/name/parent and notify=false. For a managed start the
foreground PID, start time, executable hash and full argv are checked twice and
bound to the receipt; a PID alone is not proof.
One raw-shell anchor uses run with no ARGV, cos.role=anchor, outlive-parent and
no-notify. It is never a worker or a place to start a harness.

Names/structure are published through bounded newline JSON-RPC on
`hc connect --session <verified-namespace>`, using hello, terminal.get of the
controller and versioned doc.get/doc.set(name=herdr-app). The adapter appends only
its owned space/tab/name to the latest raw JSON. Unknown fields, array order,
owner/controller trees and selection/focus/zoom/seen fields stay unchanged. An
already adopted exact terminal reuses its actual pane leaf. Foreign IDs, duplicate
terminals, unsupported owned trees or unavailable/oversize layouts refuse. A
conflict rereads/reapplies the same intent, at most three times. A timeout reads
back before resolution; transport failure never causes another native run.
Started terminals/receipts remain recorded and require a watcher even when
publication fails: read tasks.py show and arm that recorded address immediately.

The layout shows a terminal; it does not identify one. A terminal whose leaf was
never published or was dropped by the app keeps its binding, and its exact hc
identity is enough to verify, settle or interrupt it. Only a leaf in another
space or tab means that the worker moved. For `auto-v1`, `update --state running`
and `reviewing` need the live worker. `accepted` needs the passing check, the
verified controller as caller and the recorded start; the worker may have finished.

An attached consuming UI is required to verify placement/geometry/focus. Labels
or a terminal-list exit code alone are synthetic/API evidence, never UI proof.
A namespace without a consuming UI stays unverified; do not switch cores or use
the controller tab as a fallback. A first prompt may still sit behind the native
trust dialog; inspect it and preserve the existing first-prompt/observe gates.

### On macOS

Only the hc route, on arm64 only: Intel and Rosetta refuse every process read.
`scripts/procid.py` reads processes; its docstring lists the measured facts.
The documents are unchanged and carry no platform field.

- Start order: the intent records `mach_absolute_time()` ticks; a process's
  start is `ri_proc_start_abstime` of `proc_pid_rusage`, set at fork (`exec`
  keeps it). Records are not bound to a boot (owner decision), and a start order
  is compared only after the target check.
- Executable: the vnode and stat of the first mapped region, whose path must
  equal `proc_pidpath`, plus the image UUID when the arm64 slice has a nonzero
  `LC_UUID` (agy's is all zero). A deleted or replaced binary is refused.
- Settlement: one `KERN_PROC_ALL` snapshot; a same-user process it cannot read
  refuses it. A zombie's session is unreadable, so it occupies the worker's
  group directly and the worker's session only through its parent.
- Sandbox: inside the Claude Code sandbox libproc reads only processes the
  command started. Run worker-open, recover-start, reconcile-start and
  settlement outside it.
- Refused until live-verified: the herdr1 route and managed codex.

## Helper authority

Controllers keep the original allocation path. A current local worker may use
helper-open/helper only with its explicit attempt, nonce and helper ordinal.
The fixed managed helper proves that worker; the allocation authority separately
attests the live controller and exact core/namespace/address/created_ms, recorded
name/harness/labels, original receipts and ownership epoch. Reads straddle proof
and repeat before each native mutation. Native hc has no invented kind field:
harness evidence comes from the actual launch/foreground program. `--parent`
remains the controller, including delegated helpers.

A legacy or inherited worker first requests controller-only helper-delegate.
It records current native identity/authority without changing old placement or
fabricating a creation receipt. Handoff (including away-and-back), settlement,
new nonce/attempt, replacement or a changed active authority invalidates the
old grant. There is no extra wall-clock expiry. hc accepts ancestry proof only;
no visual proof or remote worker proof forwarding is added. A missing native
identity is an inbox request, never a guessed target. For hc agent helpers the
controller records the approved launch-file path/hash, ordinal, kind and name
with helper-delegate; the worker uses that exact recipe. A shell needs no recipe.
Reusing an ordinal reauthenticates and never starts twice; changed payloads refuse.

## Waiting and messages

New attempts use `notification_mode: inbox-only`. Workers post nonce-validated
inbox/checklist files and atomically publish their envelope. Neither the brief
nor the Stop hook sends controller input. Remove `COS_CONTROLLER_PANE` and
`COS_CONTROLLER_SESSION` from inherited environments and from profile env_set
before applying env_unset. Every native child uses `--no-notify`; leave unrelated
global notification settings alone.

Arm the standard watcher, `scripts/watch.py run --owner <owner>` in the
background (procedures.md). It covers every active and inherited hc worker of the
owner, including workers whose parent is the previous controller, and its record
is the only watcher the Stop hook counts as armed. To also wake on an idle or
error state, or for a worker on another verified namespace, run this per-worker
loop through the harness's background-job facility after setting `s`, `worker`
(address), and `envelope`. If the harness cannot wake on job completion, use
bounded foreground waits and record that limitation. A children-only wait can
miss a file posted while idle.

```bash
# watch-route: hc
end=$((SECONDS+600)); why=timeout; idle=0; next_idle=0
reports_ready() {
  [ -f "$envelope" ] && [ ! -L "$envelope" ] && { why=envelope; return 0; }
  if find "${envelope%/*}/inbox" -maxdepth 1 -type f -name '*.json' 2>/dev/null | sed 's#.*/##' \
    | grep -Eq '^[1-9][0-9]{0,2}-[0-9]+-[0-9a-f]{8,}\.json$'; then why=inbox; return 0; fi
  return 1
}
while [ $SECONDS -lt $end ]; do
  reports_ready && break
  st=$(HC_SESSION="$s" hc get --json "$worker" 2>&1); rc=$?
  if [ "$rc" != 0 ]; then
    case "$(printf '%s' "$st" | jq -r '.error.kind // empty' 2>/dev/null)" in
      not_found|finished) why=gone ;; *) why=transport ;;
    esac
    break
  fi
  state=$(printf '%s' "$st" | jq -er '.state' 2>/dev/null) || { why=transport; break; }
  [ "$state" = finished ] && { why=gone; break; }
  [ "$state" = live ] || { why=transport; break; }
  status=$(printf '%s' "$st" | jq -r '.status.state // "unknown"' 2>/dev/null)
  case "$status" in
    blocked) why=blocked; break ;;
    error) why=error; break ;;
    idle) if [ "$SECONDS" -ge "$next_idle" ]; then idle=$((idle+1)); next_idle=$((SECONDS+30)); fi ;;
    *) idle=0; next_idle=0 ;;
  esac
  [ "$idle" -ge 3 ] && { why=idle; break; }
  before=$SECONDS
  result=$(HC_SESSION="$s" hc wait --json "$worker" --timeout 15 2>&1); rc=$?
  reports_ready && break
  case "$rc" in
    0|124) ;; 3|11) why=gone; break ;; 9) why=blocked; break ;; *) why=transport; break ;;
  esac
  [ "$SECONDS" -gt "$before" ] || sleep 1
done
echo "reason=$why"
```

Use the reason table in herdr1-route.md. `reason=error` requires reading the worker's
state/digest and native error before any retry. A valid file wake is a cue to
revalidate the nonce/envelope and current terminal identity, then act on the
untrusted report. Acknowledge messages on a later turn after relay and re-arm
before yielding. `inbox-ack` is its own Bash call, issued on a later wake after
the message was relayed or acted on. Never put `inbox-ack` in a script that also
retires a worker, accepts a task or runs the relay. Ack only message ids named
in an earlier report. A blocked worker remains under a bounded watch until the
owner answers; never answer its dialog through terminal input.

Dispatch is complete only after allocation, started/observed execution and an
armed watcher. The controller must not end its turn with an unwatched active
worker. Files remain durable when its harness is absent; no independent daemon
promises autonomous wake then. Handoff arms successor watches before yielding.

## Cleanup

`tasks.py retirable --owner OWNER --hc-session NAMESPACE` is the read-only list
of what to retire. It reads `hc ls --all --json`, one `hc get --json` per
`cos-*` terminal and only the task that terminal's argv names
(`COS_STATE_DIR` inside `~/.local/state/`, `COS_WORKER_TASK_ID`); it takes no
lock and fails closed on any hc error. Each terminal gets one class (procedures.md,
pane-closing checklist) and the exact next command. The retirement gate is the
one `placement-prune` applies. Before it prints a `retire-worker.sh` command, it
also runs the read-only part of `placement-prune` on that worker, with the same
placement.py code (`prune_preconditions`, then the terminal and tab checks of
`prune_finished`): the receipts, the root's group registry and generation, the
anchor, the controller spaces (the owner of every task.json in that root) and
the herdr-app document from one `hc connect` `doc.get`. Any refusal makes the row
`gate-blocked:prune` with the refusal in `prune_refusal`, so the Stop hook never
asks for a retirement that `placement-prune` would stop.

Retire individual workers only after the existing envelope/receive/observe or
explicit needs-user settlement/no-background-work/native-UUID gates and a fresh
exact core/address/created_ms/name/harness check. A live working/blocked/unknown
or moved worker is ineligible. Another live controller's terminal is never an
orphan: its owner must actually be absent on that same target. Helpers retain
their allocator receipt and get the same individual checks.

After killing an eligible owned worker, re-read it until state=finished. While
that creation identity is still readable, run `tasks.py placement-prune TASK
--owner OWNER --hc-session NAMESPACE` (or `--ordinal N` for its helper), then
`hc rm ADDRESS`. Pruning uses document CAS, removes only the exact finished
allocation leaf/tab, preserves every foreign field/tab and refuses a moved or
shared tree. It never kills anything. Save/read its receipt before considering
retirement complete. Never kill an anchor or run server.stop.

If `placement-prune` refuses or fails, stop: do not run `hc rm`. A removed
terminal with an unpruned allocation leaves a stale tab, so the next
`worker-open` dies on `hc get <address>` not_found and a retry then refuses with
'publication remains ambiguous'. Fix the refusal first (a failed `receive`
leaves the task outside reviewing, needs-user, accepted and cancelled; repair
the envelope or record `settle`), keep the terminal `finished`, then prune, then
`hc rm`. Use `scripts/retire-worker.sh`, run as
`bash <skill>/scripts/retire-worker.sh TASK OWNER NAMESPACE ADDRESS`: it refuses
a terminal that is not settled or not named `cos-TASK-`, asks
`retirable --address` for class `retire-now` or `retire-finished` of TASK,
re-reads the terminal right before `hc kill` (same created_ms and name, still
done, idle or finished), prunes with the ledger root `retirable` read, and stops
before `hc rm` when the prune fails. hc has no compare-and-kill: input typed into
the worker between that re-read and `hc kill` is not detected. Never join kill, prune and rm with `;` or a pipe
that discards the prune exit status.

`closable --containers --owner OWNER --hc-session NAMESPACE` is read-only. Every
live agent in any state, controller, foreign/unreceipted/mod object, non-anchor
live occupant, unknown foreground or incomplete discovery refuses eligibility.
The positive empty anchor-only group is retained with
`conditional_container_close_unavailable`, with no bulk-close apply. Missing
and displaced groups preserve all bindings/receipts; explicit group-reconcile,
group-settle for an ambiguous creation that left nothing, and subsequent new
generations follow herdr1-route.md. Old active allocations do
not restart automatically.

A displaced group whose `drift` in `worker-spaces.json` has a null `workspace_id`
and `tab_id` did not move: an earlier version recorded a live worker without a
leaf this way. Its verified creator returns it to service with:

```text
python3 <skill>/scripts/tasks.py group-restore --owner <verified-owner> --hc-session <s> \
  --group-key <full-key> --generation <n>
```

This repeats every group check on a fresh inventory, changes no terminal or
layout, and keeps the old record under `restorations`. It refuses any other
displacement; use group-reconcile for those.

An auto-v1 worker-open that stops before it calls `hc run` returns the member
to `reserved`. A start intent it had already journaled is voided by a
`start_intent_released` lineage entry, and its receipt is renamed to
`<allocation>.released-<random>.json`. Register the selection again with
`quota`, then repeat `worker-open`. A member left `creating` without that
release (every later worker-open in the group refuses with
`ambiguous member creation intent`) is settled by the group's verified creator
(helpers and herdr1 workers: see herdr1-route.md):

```text
python3 <skill>/scripts/tasks.py group-settle --owner <verified-owner> --hc-session <s> \
  --group-key <full-key> --generation <n> --allocation-id <id> --evidence <absolute-file-under-ledger-root>
```

`hc run` is reachable only after both the task and the registry record the start
intent. So a journaled intent that neither record names, with a task lineage
checkpoint older than it, proves no native call, and group-settle releases it.
A `start_intent_released` entry is written only before `hc run`, so group-settle
also finishes an interrupted release or settlement: a record or leftover intent
file that matches the released receipt hash is void.
It refuses when a saved record names a start intent that no release covers, when
the journal holds a start or unknown start, when the intent file differs from its
journal entry, when a receipt, native file, terminal or tab of that allocation
exists, and for a legacy hc worker or a
member whose worker-open was killed between writing the intent file and
journaling it, because no journal entry can prove that file.

A `worker-open` that the displaced group refused has created nothing. Register
its same selection file again with `quota`, then repeat `worker-open`.

A later correction reserves `attempt --reuse-agent` with the same recorded
harness/model/effort/profile/route and creates a new terminal. Resume the recorded
session using `claude --resume <id>` or `codex resume <id>`, preserving the plan's
environment and options (including Codex `--no-daemon`) and the controller's
PATH. The `launch-command` recipe in herdr1-route.md returns this command for hc
plans too. Bind the new terminal and observe the same session's new turns with
the original launch prompt; do not treat stale prior turns as new evidence.

`launch-command` prefixes `/usr/bin/env` and explicitly injects the calling
controller's PATH for hc, for fresh launches and resumes alike. Generate the
command in the controller, never inside the core's minimal-PATH terminal.
A supervision-paused needs-user worker is not retired merely because hc shows
an idle prompt: confirm it has no outstanding work and record `settle` with its
native session UUID first, or resume monitoring the still-live worker directly.

### Outside the ledger

A worker started with plain `hc run` for a review or a quick fix has no ledger
task. Start it from your terminal (its parent by default) with
`hc run --label cos.ledger=outside --label cos.task=<id or note>`, without
`cos.allocation`, `herdr.tab` or `cos.role` labels. While it has no outcome,
`retirable` lists it as `outside-open` and `reconcile-scan.py` reports it after
six hours. When you
accept or drop its result, label the outcome with
`HC_SESSION=NAMESPACE hc label ADDRESS cos.outcome=accepted` (or `cancelled`);
`retirable` then lists it as `retire-outside` and the Stop hook blocks until you
run `bash <skill>/scripts/retire-worker.sh --outside OWNER NAMESPACE ADDRESS`.
That checks the class, the parent (your terminal), the outcome and the absence
of allocation labels, then runs kill, the wait for `finished`, `hc rm` and the
`not_found` check, and writes no ledger record. Another controller's outside
worker is `foreign`; one whose parent is gone is an `orphan` with no takeover
path: inspect it and ask the owner.

## Never run

`hc update`, `hc server stop` and `herdr update`. These change the shared
terminal service itself, which is outside any task's scope.
