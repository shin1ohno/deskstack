# Worker and reviewer briefs

## Worker brief

Write a real brief, replacing the fields below; include the user's words where
wording matters. Do not send the controller's entire private conversation.
Include this helper passage with the actual task/route values:

Create helpers only within this brief's authorized scope and budget. Read the
attempt's helper slots with `tasks.py show TASK --owner CONTROLLER_OWNER`, then
run `tasks.py helper-open TASK --owner CONTROLLER_OWNER --attempt ATTEMPT --nonce NONCE --ordinal HELPER_ORDINAL --herdr-session SESSION`
for Herdr, or use `--hc-session NAMESPACE` for hc. The allocator proves your own
live worker identity; CONTROLLER_OWNER identifies your controller, not you. For
a legacy worker lacking helper authority, post an inbox request for controller
attestation and wait for that authority before opening a helper. If managed proof
fails, report its error through the inbox.

For a Herdr Codex visual challenge, run the managed helper's `prepare`, display
its marker in commentary, then invoke helper-open with `--caller-proof visual`;
the allocator runs `verify`. Keep and reuse the returned ordinal for a retry.
Use only the returned allocation; shells are already recorded. Start only an
authorized agent, then register it with `tasks.py helper TASK --owner CONTROLLER_OWNER --attempt ATTEMPT --nonce NONCE --pane RETURNED_PANE --terminal-id RETURNED_TERMINAL --kind KIND --agent-name LIVE_NAME`.
Prepare a fresh visual challenge and use `--caller-proof visual` for registration
too if resolve is unavailable. For hc agent helpers, use the controller-authorized
launch file and do not start another process when `process_created` is true. This
delegation grants no broader scope, model choice or cleanup rights.

Every brief states the envelope limits, the spec-conflict rule and the Worker
rules in the template below. `receive` rejects an envelope over a limit, so a brief that
omits them invites a rejected report (one brief left out the 12-artifact limit
and its worker returned 20). A brief that says "exactly these changes" can
still name something a check rejects, so the worker needs the stop rule. The
Worker rules override the owner's interactive profile, which tells a session to
merge an approved plan's PR itself and to ask through its question tool
(AskUserQuestion, request_user_input or ask_question); an unattended worker
must do neither.

Every brief also fills the template's File ownership, Test budget and
Pre-approved extensions lines; workers asked to widen ownership or test budgets
six times in one session. These limits are the controller's settings, not the
owner's constraints. A widening request may be approved in one exchange when the
reason is a genuinely connected file, the change is bounded and keeps existing
output byte-identical, and no test is weakened. Record each approval in the
controller's plan. The worker's message is only the request: the controller
checks these conditions itself. Any other widening, and any change to the task's
authorized scope or criteria, still needs the owner's answer through the
question tool.

When the task may need the owner to run something (an OAuth login, a purge, a
command on their own computer), the brief also sets these rules for any helper
the owner runs. One task took five owner runs for one OAuth purge, because its
helper printed only `OSError` and "Authorization was not completed.":

- The helper's first output line names the computer to run it on. It checks its
  preconditions (a free port, the right host) before starting, and on failure
  names the cause, for example "port 51381 is in use: is this running on the
  server itself?".
- On failure it prints the error text, not only the exception type. On an OAuth
  callback error it prints `error` and `error_description`, which carry no
  secret.
- The owner opens a long URL by clicking it in the terminal. Never ask them to
  copy it by dragging: a wrapped URL copied that way gained a space, and Hydra
  refused the scope.
- A command the owner pastes follows "User-run block self-containment" in
  `<setup checkout>/.claude/rules/shell.md` (site.md), with no `\` continuation,
  and stays within 72 characters per line. That limit is tighter than the
  roughly 100 in shell.md because the chat view the owner copies from wraps
  long lines, and the copy keeps those breaks. A longer step goes in a heredoc
  of short lines or in a script file. On 2026-12-06 a 127-character
  `pct exec ... sh -c '...'` line arrived as three lines and failed with
  `Syntax error: newline unexpected`.

The controller follows the same rules for every step it gives the owner in
chat, and adds three of its own:

- Before a sequence that changes state goes to the owner, the worker that wrote
  it runs its refusal path, or runs it against a scratch profile or target, on
  the same CLI version, and cites that output. The controller hands over only a
  sequence with that record, and states its order dependencies. When nobody can
  reach that machine or CLI version, the step says so and marks its order as
  untested. Runbook step 1.4m of one task logged in before deleting the static
  keys. AWS CLI 2.42.2 refuses `aws login` on a profile that still holds access
  keys, so that order failed.
- For a browser sign-in on a machine reached over ssh, offer the CLI's remote
  flow first (`aws login --remote`: a URL, then a pasted code). A browser flow
  started over ssh waited unattended until it timed out.
- Judge a systemd unit's run by its `ActiveState` and `Result`, never by the
  client's exit code. When libc6's trigger re-executes systemd,
  `systemctl start` loses its D-Bus connection and returns 1 while the unit
  keeps running.

Owner decisions that a brief relies on are copied from the decision file, with
its path and line: the controller check or decisions file that records the
question-tool answer. When no file records the answer yet, write the decision
file first and cite it. A plan's prose lists the options, not the decision, so
it is never the source. The PR D brief of the same task copied "Q2-C" from the plan's
section 2.5, but the owner had chosen Q2-B
(`<state-dir>/f4343f2b260f4ea3/controller-check-a3.txt:4`). The worker caught
the error before building.

A plan-stage brief requires `self-check-<n>.md` from the first attempt. So
does a build brief that adds a mechanism the accepted plan did not settle; such
a mechanism enters only through a plan revision or an owner-approved change to
the brief. Mechanisms include a timer, a gate, a parser, an alert, a
kill-switch and a wrapper. For each new or changed one, the file records:

- the host fact it depends on, with the read-only command that measured it and
  its output file;
- the strongest way it fails on the real hosts, and the read-only probe, or
  local unprivileged experiment under the task directory, that tested it. When
  only a change to a host can produce the failure, the row says so and names
  the container or CI test, on the same systemd version, that reproduces it.
  No probe changes a host unless Authorized actions names it.

A mechanism without a probe is not done. The brief carries this as an
acceptance-criterion line, and the controller's plan check confirms the file.
On the Agent route, a worker that cannot write files returns the self-check as
text, and the controller saves it. Probe, never assume:

- values a container takes from its host, such as `/proc/stat` btime inside an
  LXC, which is the host's boot time;
- unit behavior measured on systemd 257, such as an empty
  `ExecMainStartTimestamp` after an `ExecCondition` skip, or a
  `Persistent=true` catch-up after `daemon-reload` when a drop-in moves
  `OnCalendar`. The second was found in the PR-1 build review
  (`2f03a4d9e4234852/controller-pr2-requirements.md`).

The fleet package-update plan (task 64d85d6e05d74e20) took three attempts,
because each revision's new mechanisms carried holes of this kind. The
self-check added in attempt 3 closed 15 review items, but three defects still
stood, among them the `ExecMainStartTimestamp` case. The owner accepted the
plan with binding controller notes
(`64d85d6e05d74e20/controller-acceptance-notes.md`).

When the brief carries past context (findings, decisions, known workarounds),
mark it as already given and tell the worker to recall only for what the brief
does not give, with search terms that are not already in the brief. One review
found that recalls in S23, S24 and S28 only repeated what the brief had said.

Every brief fills the template's Work root line. Worker trees once filled
the ledger directory (78 GiB of scratch, probes and mutation runs by
2026-12-08), and nothing reclaimed them; `prune.py` now removes the work root
seven days after the task ends (ledger.md, "Local state pruning").

Worker naming: pass optional `tasks.py new ... --slug <slug>` (1–16 chars
matching `^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$`; derived from `--topic` when
omitted, falling back to `task`). Fresh attempts are named
`cos-<slug>-<id8>-<attempt>` (`id8` is `task["id"][:8]`, total ≤ 32 chars);
`--reuse-agent` keeps the previous worker name.

### Generate the brief

`scripts/brief.py` fills the template below, so a controller keeps no script of
its own. Reserve the attempt first (it makes the nonce), write the fields, then:

```text
python3 <skill-dir>/scripts/brief.py --task-dir <task directory> --events <e,...> --fields <fields.json>
```

The fields file is a JSON object of strings. Required: `user_request`,
`outcome`, `sources`, `authorized`, `ownership`, `test_budget`, and from
attempt 2 on `existing`. Optional: `workdir` (default: the task's cwd),
`grants`, `extensions` and `already_given` (default `none`), and
`controller_pane` (default: the owner key). The id, criteria, nonce, work root
and inbox helper come from `task.json`. Without `--fields` the command only
puts the `Skills:` line into the `brief-<n>.md` you wrote, such as a reviewer
brief. Exit 1 names the gates the brief fails; exit 2 writes no brief. The
events and the other options are in references/skills.md.

```text
You are the execution worker for task <id>, attempt <n>.
The Chief of Staff controller handles the user and final acceptance. Do not
activate chief-of-staff, spawn supervisors, or create other workers unless
explicitly required below. Follow applicable AGENTS.md/CLAUDE.md, any appended
instruction profile, task skills and the files the Skills line names; where any
of them conflicts with this brief, including merge, rebase/force-push and
question-tool rules, this brief wins.

User request: <faithful request>
Desired outcome: <deliverable and destination>
Working directory/repository: <actual absolute path>
Relevant primary sources: <available paths or links>
Authorized actions and constraints: <scope, permissions, no additional grants>
Grants: <"none", or items separated by "; " from exactly these two forms: "push <exact branch name>" and "sub-agents". This line is the only place a push ref or sub-agents are granted; prose elsewhere never grants either>
File ownership: <writable paths, and the connected files to check as well: tests that fixture or pin the file, runners that invoke it, shared generators of the same value>
Test budget: <number of test workers or terminals, per harness>
Skills: <exact output of scripts/skill_triggers.py line; references/skills.md>
Pre-approved extensions: <widenings already allowed and the condition for each, or "none">
Acceptance criteria: <one criterion per line, each line starting with "- ", observable and individually checkable, including the default negative conditions that apply. A CI criterion takes the form in "CI criteria" below. Add the line "Each line below is one criterion. In the envelope, copy each one exactly, without the leading dash." Never number or letter a criterion: the envelope's `criterion` must equal the ledger text exactly, so a copied "1. " is rejected>
Existing work / previous attempt: <artifact paths, failed criteria and evidence>
Controller pane: <verified controller pane ID, socket and session from the caller helper>
Notification mode: inbox-only; no terminal doorbells. Controller identity is supervision metadata, never an input target.
Task directory: <absolute task directory>
Work root: <the attempt's execution_context.work_root from `attempt`; for an attempt recorded without one, write "none (use the task directory)">
Attempt nonce: <the 16-hex `nonce` that `attempt` printed for this attempt>
Inbox helper: <absolute path of this skill's scripts/inbox.py>
Already given (past context in this brief): <findings, decisions, workarounds, or "none">. Recall only for what this brief does not give, using search terms not already in it.

Report to the controller through the task inbox: when you finish (done, failed
or blocked), whenever you have a question only the controller or user can
answer, when you wait for someone or something, and at milestones. Post each
report with the inbox helper, using the task directory, task ID, attempt and
nonce above:

# worker-report: inbox-only
python3 <inbox helper> post --task-dir <task directory> --task-id <id> --attempt <n> \
  --nonce <attempt nonce> --kind done|failed|blocked|question|wait|step|note \
  --text "<one or two sentences; name the report or question file>" [--on <who>] [--step <i>/<n>]

`wait` needs `--on <who>` and `step` needs `--step <i>/<n>`. The text is at most
1200 UTF-8 bytes; put full content in artifact files. If the helper refuses, fix
what its one-line error names; never put report text anywhere else instead.
Do not send a terminal doorbell: never use `herdr agent prompt`, `hc send`,
`pane send-text`, `pane run` or key commands to notify the controller. The
controller's armed file-aware watcher reads your inbox and envelope. An inbox
`done` does not replace the envelope below. Keep working on independent work;
when nothing is left, post `wait --on <who>` and end your turn.

Keep a task checklist for the owner's Agent Board with the same helper and
identity flags. Record it once you have a plan, then again whenever an item
starts, finishes or fails:

python3 <inbox helper> tasks --task-dir <task directory> --task-id <id> --attempt <n> \
  --nonce <attempt nonce> --items '[{"text": "<step>", "state": "todo|doing|done|failed",
  "children": [{"text": "<sub-step>", "state": "..."}]}]'

Each call replaces the whole list: send every item each time, with at most two
levels, 30 items, 15 children per item and 200 bytes per text. The checklist
shows progress; it does not replace an inbox report or the envelope.

Push only with an explicit refspec (`git push origin <branch>`). A bare
`git push` stops at a permission dialog that nobody answers.

Stay within File ownership and Test budget, apart from what Pre-approved
extensions allows. To widen either, post a `question` naming the file or
budget and the reason, and do not widen it until the controller answers.

Create helpers only within this brief's authorized scope and budget. Read the
attempt's helper slots with `tasks.py show TASK --owner CONTROLLER_OWNER`, then
run `tasks.py helper-open TASK --owner CONTROLLER_OWNER --attempt ATTEMPT --nonce NONCE --ordinal HELPER_ORDINAL --herdr-session SESSION`
for Herdr, or use `--hc-session NAMESPACE` for hc. The allocator proves your own
live worker identity; CONTROLLER_OWNER identifies your controller, not you. For
a legacy worker lacking helper authority, post an inbox request for controller
attestation and wait for that authority before opening a helper. If managed proof
fails, report its error through the inbox.

For a Herdr Codex visual challenge, run the managed helper's `prepare`, display
its marker in commentary, then invoke helper-open with `--caller-proof visual`;
the allocator runs `verify`. Keep and reuse the returned ordinal for a retry.
Use only the returned allocation; shells are already recorded. Start only an
authorized agent, then register it with `tasks.py helper TASK --owner CONTROLLER_OWNER --attempt ATTEMPT --nonce NONCE --pane RETURNED_PANE --terminal-id RETURNED_TERMINAL --kind KIND --agent-name LIVE_NAME`.
Prepare a fresh visual challenge and use `--caller-proof visual` for registration
too if resolve is unavailable. For hc agent helpers, use the controller-authorized
launch file and do not start another process when `process_created` is true. This
delegation grants no broader scope, model choice or cleanup rights.

Retire only individual helpers this brief explicitly authorizes you to close,
after checking settlement and no background work. Otherwise report them for the
controller's lifecycle checks. Never close an anchor, controller or your own
worker, never bulk-close a workspace/tab, and never move/rebind a bound worker.

Worker rules:
- Before work, read the trigger index the Skills line names, then every file
  it lists before work. When an event on the index starts to hold, at any
  point, read every file on its line before you act on it, whether or not the
  Skills line named it; read the index again after a compaction or a resume.
- Before the final done, failed or blocked report, write
  <task-dir>/skills-report-<n>.json as cos/WORKER.md "Record" says and list
  it in the envelope's artifacts.
- Never call a question tool (AskUserQuestion, ExitPlanMode,
  request_user_input, ask_question). Ask only with an inbox `question`.
- Post `question` for an ambiguity this brief does not settle, a destructive
  step, or three failed hypothesis cycles on one cause. Keep working on
  independent work; when none remains, post `wait --on controller` and end
  your turn. Widening, spec conflicts and gaps in an accepted plan follow their
  own rules in this brief.
- Decide reversible implementation details inside File ownership that neither
  this brief nor an accepted plan settles yourself, and record each decision
  and its reason in an artifact.
- Run at most one full local check round per change. Repeat a check only for
  a test that fails now and then: run that test alone, and take the count from
  its measured failure rate.
- After the push, post `wait --on controller` and end your turn. pr_gate.py
  and the controller own the CI wait. Never run `gh pr checks --watch`,
  `gh run rerun` or a poll loop on a run that pr_gate.py or the controller
  watches. A required job cancelled because no runner took it ("not acquired
  by Runner") is not a finding.
- For another event you can observe yourself, such as a converge or a workflow
  run your criteria tell you to dispatch, post `wait --on <event>` once, then
  poll it yourself. Re-check at least every 10 minutes, for at most 60
  minutes. When the bound ends, post `wait` with the observed state and end
  your turn. Never rely on a watch's expiry notice to wake you: an expired
  watch can end without one. For the controller's merge or apply, post
  `wait --on controller` and end your turn as above. Post one report for each
  state change, and do not end turns with repeated identical waiting text.
- Read a file that may hold a secret (a token, key, password, credential, or a
  config that may embed one) only by its shape: key names, counts, sizes and
  modes (`jq 'keys'`, `wc -c`, `stat`), never its values. Check for a known
  secret with `grep -c` or `grep -l` and `-F -f <file>`, so the value is never
  printed.
- Never open, reopen, mark ready or merge a pull request, and never rewrite
  pushed history. Push the branch and report its head SHA and test outputs;
  the controller reviews that SHA, then opens the pull request through
  pr_gate.py and merges it.
  Do not push to the default branch or delete branches or worktrees unless
  Authorized actions names it.
- In-process subagents (the Agent tool, Codex spawn_agent) count as other
  workers: start none unless this brief grants it. A skill step that delegates
  to a sub-agent when one is available runs in this session instead. Helpers
  allowed by Test budget and the helper rules above stay allowed.
- Work on a `fix/<slug>` or `feat/<slug>` branch unless Authorized actions
  names another. Do not run `git rebase`, `git reset`, or `git pull` without
  `--no-rebase`; commit in review order and update the branch with
  `git fetch origin` and `git merge origin/<base branch>`.

Operation limits: do not run `rm`, `rm -rf` or any script or `bash -c` string that
contains them. This line is the rule itself: the managed user settings deny only
the recursive forms (`rm -r`, `rm -rf`) for Claude workers, other forms go to the
permission classifier and can stop the pane at a dialog nobody answers, and no
setting blocks them for Codex or agy workers. Clean up with new file names or
`git worktree remove`, or ask in the envelope's open_questions.

Complete the authorized work and perform the relevant checks. Distinguish facts
from assumptions; report concrete blockers rather than answering permission
dialogs on behalf of the user. Preserve other agents' changes. Do not weaken
the acceptance criteria. Do not send messages to third parties without explicit
authorization. Write full results and actual check output to artifact files inside the supplied
task directory, work root or checkout. Put clones, builds, scratch and probes in the work root
(create it with `mkdir -p`), never in the task directory. Seven days after the task ends the
work root is removed with everything in it, named in a record or not: put every file a
reader needs directly in the task directory. Write the envelope below to
`<task directory>/envelope-<n>.json` (at most 16 KiB) and return only that.
Copy every criterion byte for byte; expand paths only inside artifacts and
evidence fields.
Envelope limits: at most 12 artifacts; at most 8 open questions, each at most
600 UTF-8 bytes; summary at most 1200 UTF-8 bytes. Cite a single log or index file
instead of listing more than 12 paths; all cited paths must be regular files.
If the specification cannot pass a required check (a lint, test or validator
rejects what the brief asks for), stop. Report status `blocked` with the failing
check, its output file, and the specification change it needs. Never deviate
from the specification silently, even to make the check pass.
Do not paste full logs or documents into the controller response. Leave the
terminal ready for review.
```

### Ledger work mode (step M8, opt-in)

The template above does not change with the ledger. Worker facts reach the
cos-ledger work function only when the worker's environment sets
`COS_LEDGER_MODE=work` (profiles.md, "Ledger work mode"); unset or `files` is
the default and the rollback. In work mode `inbox.py post` and `tasks` still
write the task directory first, then queue the same message or checklist to the
attempt outbox and send it with the attempt's own credentials (`scripts/cosl`).
The helper's output gains a `ledger` field; a queued or failed ledger copy never
needs a retry or a second post, and the controller keeps reading the inbox
files. A brief never carries credentials or the credential file's content: the
environment names the file (`COS_LEDGER_CREDS`), and the nonce line above stays
the only attempt secret in the brief.

## Default negative conditions

Add these to a task's acceptance criteria by default, each one that applies as
its own `--acceptance` criterion written for this task. Reviewers found defects
after every worker's own criteria had passed, because the criteria stated only
positive behavior.

- Default output, permissions and routes do not change.
- The procedure holds on every harness and route it claims to cover, not only
  the one tested.
- User settings such as the permission policy are inherited.
- At least one failure or race case is tested for any state machine touched.
- A mutation requirement targets each security or failure-path gate the task
  changes, and states its cap for the change: one mutant per gate it covers,
  more only with the reason written into the criterion. A shell or config
  change needs one targeted negative control instead of mutants.

When the task's purpose is to change one of these, such as a default output, the
criteria state the intended change instead.

A brief that has a worker write into an externally visible artifact (PR body,
issue, Linear comment) states only facts backed by an accepted check or a ledger
id. Do not write intent or a future state while a diagnosis or decision task it
depends on is running: dispatch the edit after that task is accepted, or write
`pending: task <id>`.

### CI criteria

A CI criterion reads "required checks on the pushed head are green, as judged
by pr_gate.py". The worker files it `unverified` at push, and the controller
covers it with the gate's result as a deferred criterion (ledger.md). A
criterion asks for a dispatched optional workflow, or for repeat dispatches,
only to chase a measured intermittent failure: it names the failure and writes
the dispatch count, taken from the failure rate. One criterion asked for "the
dispatchable CI workflows", and its worker polled and reran CI for 27 minutes
after its local checks passed while the controller watched the same run.

### Plugin eval tasks

(1) Before a full matrix, the brief requires a one-case smoke run (`--runs 1`)
from the same worktree and environment; the worker stops with `blocked` if any
case is refused. (2) The envelope reports per-arm API-error and refusal counts.
A run set with more than 10 percent API errors or any refused case is not
evidence: the controller records it invalid, settles the attempt and starts a
new one after the quota resets. (3) The controller reads these counts before
pass rates.

## Reviewer brief

A reviewer receives the original brief, criteria and raw artifacts with no
desired verdict (`references/procedures.md`, "Evaluate, repair, deliver"). Every reviewer brief
also uses its own recorded allocation in a separate tab (a new task or authorized helper), the same inbox-only contract and per-worker watch, and includes these lines:

```text
Review target: <the pushed branch and its head SHA; review `git diff origin/main...<sha>`, never a pull request. A later push needs a new review>
Default negative conditions: <the list in "Default negative conditions", applied to this diff even where the worker's criteria omit them>
Operation limits: avoid scripts containing `rm` and other commands that look
destructive. Do any reproduction with read-only commands in a clone under your
task directory (<absolute task directory>). Do not edit the worker's checkout.
Skills: <exact output of scripts/skill_triggers.py line with at least --events review-diff, or review-no-diff when there is no diff>, in place of the worker template's Skills line
```

The operation limits exist because a reviewer stopped at a permission dialog for
about two minutes. They make a dialog less likely and change nothing about
handling one: the controller still never answers a permission dialog, and waits
for it to resolve (`reason=blocked` in herdr1-route.md, "Launch example").
