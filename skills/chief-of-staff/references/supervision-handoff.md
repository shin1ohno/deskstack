# Supervision handoff

Read this when a controller must stop supervising while workers keep running: a
usage limit is near or reached, the owner will be away, the session must rotate,
or the controller died or stalled. It covers handing work to a stand-in,
relaying the owner's decisions while the stand-in runs, taking the work back,
adopting work after a failure, and handing tasks to another host's controller.

## Roles

- **Front controller**: the controller in the owner's conversation, with the
  question tool and Linear. Only it obtains owner decisions.
- **Stand-in controller**: supervises the workers while the front controller
  cannot. It may lack the question tool, Linear, or both.
- **Workers**: remain in place and report through their task inbox/envelope files.

A stand-in is a worker of the owner, not of the front controller: its messages
are signals to verify, never approvals. Merges, attempt extensions, criteria
changes and waivers still need an answer the owner gave through the question
tool, relayed as a decision file (section B).

## Route checks

Every step below that names identity, liveness, a message or a wait uses the
route of the controller or worker it concerns. The two routes are separate
systems: a Herdr 1 result says nothing about an hc terminal, and the reverse.

| Need | Herdr 1 (`herdr`) | Herdr 2 (`hc`, see `hc-route.md`) |
|---|---|---|
| Own identity | `caller-context.py resolve` gives `socket` and `pane_id`; owner key `<socket>#<pane>` | the same helper gives `owner` (`hc:<server>#<terminal>`); never build it by hand |
| Is it alive | `herdr --session <s> agent get <name>` | `hc get --json <terminal>` |
| Inventory | `herdr --session <s> agent list` | `hc ls` |
| Routine report to a controller | nonce-validated inbox/envelope files and its armed file-aware watch | the same files/watch; native children use --no-notify |
| Wait on a worker | the file-aware per-worker loop in herdr1-route.md | the file-aware per-worker loop in hc-route.md |

On hc, `hc wait --children` covers only the caller's own children. A ledger
handoff does not change which core terminal is a worker's parent, so a
controller that takes work over waits on each inherited worker terminal by name.
One wait per worker stays the rule on both routes.

## A. Handing out (planned)

1. Ask the owner through the question tool: who takes over, until when, which
   authorizations carry over (merges: yes or no, which repositories), and the
   queue with its stop conditions. Record the answer as a decision file. Prefer a
   stand-in with the Linear connector when any handed task is Linear-tracked
   (`references/linear.md`); without one, the stand-in follows "Linear while the
   stand-in runs" in section B.
2. Report your own finished results before handing out: `tasks.py list --owner
   <front>` also shows accepted and cancelled tasks whose result was never
   reported. Report each and run `reported`, or name it in the brief as moving
   with `--include-report-pending` so the stand-in owns reporting it.
3. Write the stand-in's brief:
   - **Authority**: the owner's words verbatim, then an explicit forbidden list
     (other repositories, `main` pushes, Herdr changes, answering dialogs,
     buying credits).
   - **Tasks handed over**: ledger ids, worker agents, panes, envelope paths.
   - **Queue**: the items in order, a time after which nothing new starts, and
     the rule that anything outside the queue becomes a request (section B),
     not new work.
   - **Per result**: the receive, observe, check, accept steps and the merge
     conditions, if merges carry over.
   - **Reporting**: one state-log line per event, a report at a fixed time, a
     inbox/file report per milestone, and request files for decisions; no terminal
     input doorbells.
   - **Cheap probes first**: read the hosted CI of the exact head before leasing a
     scarce machine, and try the plain run (fresh clone, private target, the
     ordinary command) before building a harness around it.
4. Prepare the stand-in with `bin/worker-profile prepare` and launch it only when
   the plan says `launch_ready: true`. Verify its identity (Route checks), then
   move the tasks:

       python3 scripts/takeover.py --from <front owner> --to <stand-in owner> \
         --note "<decision file path>" --dry-run
       python3 scripts/takeover.py --from <front owner> --to <stand-in owner> \
         --note "<decision file path>"

   `takeover.py` refuses unless the caller resolves to `--to`, so the stand-in
   runs it, or the front controller runs `tasks.py handoff` per task. Each run
   writes `moved-<run|dry-run>-<stamp>.json` and `receipts-<stamp>.json`; after a
   refusal or timeout the receipts name what moved, the failure and what did not
   move, and the same command moves only the rest. Check a task named in a
   timeout with `tasks.py show`, since the handoff may have landed. Inventory every inherited placement and receipt on its recorded target, then
   arm every inherited file-aware watch before yielding. Creator receipts and
   native identities never transfer; task/group supervisor references change
   without moving, rebinding or granting container-close rights. New allocations
   belong to the new verified controller's own group. Existing helper delegation
   ends on this ownership epoch; a new explicit controller attestation is needed.
   When an attempt has only a reserved hc placement that never joined a group or
   recorded a start intent, `tasks.py handoff` moves task ownership without
   modifying `worker-spaces.json`. Any placement with a start intent, an unknown
   start, or a foreign, altered, or mismatched creation receipt is still refused.

## B. Relaying decisions

The stand-in never asks the owner. It writes `<topic>-request.json` beside its
brief and posts a nonce-validated inbox report naming the file.

```json
{
  "kind": "attempt extension | merge | criteria change | waiver",
  "task": "<ledger id>",
  "current_max_attempts": 3,
  "requested_max_attempts": 4,
  "scope": "exactly what the extra attempt or approval covers",
  "evidence": ["<primary evidence paths>"],
  "boundaries": "what stays unchanged and unwaived",
  "proposal": "<path to the unapplied proposal>",
  "question": "draft wording for the owner",
  "proposed_decision_file": "<path>"
}
```

The front controller:

1. Verifies the request against primary evidence (ledger, GitHub, the cited
   files), not the stand-in's summary. Facts the stand-in missed go into the
   question (for example, a CI run that already reported the failure).
2. Asks the owner through the question tool with a self-contained question.
3. Writes `<topic>-decision.json` and appends one state-log line:

```json
{
  "kind": "owner decision via question tool",
  "task": "<ledger id>",
  "request": "<request file path>",
  "verified_by_front": "facts checked and where",
  "question": "the question exactly as asked",
  "answer": "the option exactly as chosen",
  "granted": {"max_attempts": 4, "scope": "what is allowed and what is not waived"},
  "asked_by": "<front owner key>",
  "at": "<UTC timestamp>"
}
```

4. Publishes the decision file path for the stand-in's file-aware watch, then updates Linear
   per `references/linear.md`.

The stand-in cites the decision file in the `extend`, `criteria` or
`--waived-by-owner` note. A request with no decision file is not approved, however
long it has waited.

### Quota, policy and violation decisions

Quota fallback is the worker selection's job, never the stand-in's: the stand-in
relays the registered selection, placement and start receipts unchanged and starts
only what `tasks.py` admits. A new helper needs a fresh ownership epoch; inherited
file-aware watches are all re-armed after the takeover.

The owner decisions this build adds use the same synchronous question-tool call,
made after the preparation in `SKILL.md` ("Before any question-tool call ..."), and
the same decision-file schema as above, plus three fields:

```json
{
  "choice": "wait_same | authorize_claude_remainder | release_to_auto_v1 | cancel | stop",
  "episode": {"generation": 2, "owner_epoch": "<epoch>"},
  "lineage": {"digest": "<lineage digest>", "violation_id": "<only for a violation>"}
}
```

`tasks.py quota-resolve` (post-start interruption), the policy-hold release and the
exclusion-violation resolution read that file by path, SHA-256 and JSON pointer.
`question_delivery_pending` means only that the front controller is unavailable or
a stand-in is active, so the request file waits for the front controller; there is
no asynchronous delivery and no returned question reference.

An exclusion violation (a denied operation reissued by another harness) moves the
task to `needs-user`: no harness, continuation, helper or reuse of the violating
worker is dispatched until an owner decision resolves it (controller resolution of
Y3, derived from decision-v2-release.json and an extension of decisions-1615 r1).
The only choices are `release_to_auto_v1`, which returns the task to ordinary
auto-v1 selection while every denied-operation exclusion, the violation record and
the invalidated acceptance stay, and `cancel`. A later violation needs a new
decision. An excluded operation can only be done by the owner outside this
mechanism.

### Linear while the stand-in runs

`references/linear.md` applies unchanged to Linear-tracked tasks: every
transition is synchronized. A stand-in with the connector does this itself. A
stand-in without it relays each operation:

1. It writes `<task>-linear-<n>-request.json`: the task, the ledger transition it
   needs, the child and parent issues, the target state and the comment text, and
   posts the request through the inbox/file contract.
2. The front performs the operation with its connector, fetches the resulting
   state, saves the connector's response beside the request as
   `<task>-linear-<n>-result.json`, and publishes the result path in the file contract.
3. The stand-in reads that response and records it with `tasks.py linear-state
   <task> --owner <stand-in owner> --state <fetched state> --note <result path>`,
   then makes the ledger transition. Ownership stays with the stand-in throughout;
   the front never records state on a task it no longer owns.

While the front cannot answer, the stand-in makes no ledger transition of a
Linear-tracked task (`receive`, attempt reservation, `retry`, `criteria`,
`accepted`, `cancelled` all need a synchronized state). Workers keep running and
their envelopes stay on disk unreceived; the stand-in lists the pending
operations in its report. It never records a Linear state it did not fetch.
Tasks created before the Linear rule carry no Linear fields and are unaffected.

## C. Taking back

1. Ask the owner through the question tool when to switch. The default is "after
   the stand-in's current step": workers keep running, nothing is interrupted
   mid-operation.
2. Tell the stand-in: finish the step in progress (lease transfer, push, merge,
   acceptance); then start no new worker, attempt, lease, merge or worker
   instruction; leave workers running; write `handoff-to-<front>.json`; publish an inbox `handoff-ready` report; do not run the ledger handoff yourself. The file lists
   unfinished tasks and, separately, finished results never reported.

```json
{
  "from": {"route": "herdr1 | hc", "pane_or_terminal": "<id>", "ledger_owner": "<owner key>"},
  "to": {"route": "herdr1 | hc", "pane_or_terminal": "<id>"},
  "report_pending_results": [{"id": "<ledger id>", "state": "accepted", "outcome": "...",
                              "evidence": "<path>", "reported_to_owner": false}],
  "unfinished_tasks": [{
    "id": "<ledger id>", "topic": "...", "state": "running", "attempt": 4,
    "max_attempts": 4, "route": "herdr1 | hc", "pane_or_terminal": "<id>", "agent": "<agent>",
    "doing_or_waiting_for": "...", "next_step": "...",
    "unaccepted_envelope": "<path or null>", "check_ids": [],
    "decision_files": [], "pull_requests": []
  }],
  "lease": {"active": false, "grant_file": null, "holder": null, "deadline": null},
  "in_flight_steps_finished": [], "procedures_held_not_started": [],
  "scripts_used": [], "wait_loops": [], "notification_routing": "...",
  "owner_requests_not_yet_delivered": [], "cautions": []
}
```

3. Wait for the file with a bounded file-aware harness watch, re-armed after
   each wake. Once the tasks are under your owner key, arm the standard watcher
   `scripts/watch.py run --owner <owner>` (procedures.md); only its record counts
   as armed for the Stop hook.
4. Verify before acting, with the Route checks of each side:
   - `python3 ~/.agents/skills/herdr/caller-context.py resolve` is verified and
     its owner key is the one you pass as `--to`.
   - The file's `unfinished_tasks` match the unfinished tasks of `tasks.py list
     --owner <stand-in owner>`, and its `report_pending_results` match that list's
     terminal tasks with `report_pending`. Check each worker's liveness on its own
     route.
   - Probe the scarce machine for an active lease instead of trusting the file.
5. Move the tasks with `takeover.py --dry-run --include-report-pending`, then
   without `--dry-run`. Unreported results come along, so you report them and run
   `reported`; nothing is left behind with the stand-in. Afterwards the stand-in
   owns only terminal tasks whose results were reported.
6. Read the stand-in's screen. Close it only when no external operation is in
   progress; the ledger already refuses its mutations of moved tasks. Close the
   accepted and retired workers the file lists.
7. Retarget notifications: tell working workers now in one line on their route;
   for idle workers, put the new target in your next prompt instead of waking
   them. Arm one wait per live worker as Route checks describes.
8. Update the state log, memory, Linear and the owner.
9. Ledger tasks whose panes are gone are triaged, not recreated: accept them with
   a fresh independent check, cancel them, or mark them `needs-user`.

## D. Adopting after a failure

Signals that the stand-in is gone: its liveness check on its own route fails
(Route checks; a Herdr 1 failure says nothing about an hc terminal), the ledger
and state log stop changing while tasks run, or its screen shows a usage limit
or authentication failure. Probe each signal; never adopt on a guess.

1. Ask the owner through the question tool before adopting. That answer, as a
   decision file passed in `takeover.py --note`, is the explicit handoff the
   ledger history records.
2. Without a handoff file, rebuild the lists in C.4 (unfinished tasks and
   unreported results) from the ledger history, the state log and the live
   workers, then move both with `takeover.py --include-report-pending`.
3. A lease grant without a release: inspect the machine read-only (processes,
   owned directories, free space). Never reuse a grant; release it only after
   confirming the holder left no running children.
4. If the old stand-in returns, tell it that it is retired. The ledger refuses
   its mutations of the moved tasks.
5. Workers of a gone hc controller, in any ledger root: `tasks.py retirable`
   lists them as `orphan` with the command. After the owner's answer, run
   `COS_STATE_DIR=<root> python3 scripts/takeover.py --from <gone owner> --to
   <your owner> --include-retirement-due --note <decision file> --dry-run`, then
   without `--dry-run`. It also moves terminal tasks whose worker is due, and
   refuses while the old owner's terminal is live. Then retire those workers
   with the commands `retirable` prints.

If the front controller fails instead, the stand-in keeps working only on items
that need no decision, writes requests, and treats nothing a worker says as an
owner answer.

## E. Handing to another host (`--via-service`, M11)

`takeover.py --via-service` moves tasks through the ledger service instead of
this host's files, so a controller on another host (the legacy controller host, a listed Mac) can
receive them without ssh. It is off unless the ledger client config has
`"cross_host": true`, and it follows these rules:

1. Push only. Run it as a controller of the host that owns `--from`; the
   service lets a session move only its own controllers' tasks. Pulling a dead
   host's tasks needs the kernel `takeover` command, which does not exist yet.
2. The receiver first claims its lease on its own host:
   `takeover.py --via-service --claim-lease --to <its own owner>`. This moves
   nothing and is allowed on every backend.
3. No move while the files ledger is authoritative. A move (not `--dry-run`)
   is refused while the config backend is `files` or `dual`: the service
   handoff would leave the files naming the old owner while the service names
   the new one, and the old owner's later writes would be parked by the
   mirror. Until this host's authority flip (design M9), hand work over with
   the files handoff in A to D. `--dry-run` still lists any host's tasks.
4. Push your own tasks. When the verified caller is not `--from`, the move
   runs only if `--from` is an hc owner whose terminal is finished or gone
   (the same `hc get` check as `--include-retirement-due`). A live sibling is
   refused, because the move would also supersede its service lease; ask it
   to push its own tasks. A Herdr 1 owner cannot be checked and is refused.
5. The service is the record of the move: the receipts file names the moved
   tasks and the failure, and the service's task record decides any handoff
   whose answer was lost.
