# Skills in briefs: events, owner and synced rows, the record

Every skill fires when its own trigger holds, any number per task, at the
start or mid-task. The controller declares the events that hold; the helper
`scripts/skill_triggers.py` turns them into the brief's one `Skills:` line and
a per-attempt trigger index. Two overlays classify every skill: the pstack
rows in `cos/CONTROLLER.md` of the deployed pstack version, and the events
below plus the owner and synced rows of the host's site reference
(`~/.config/deskstack/skills-site.md`, `--site-reference`; its `## Owner skills`
and `## Synced skills` tables have the same columns; without it there are none). Each row has a class (`playbook`, `situational`,
`owner`, `never`), its events, and Desc, the first 12 hex digits of SHA-256
over its whitespace-collapsed description; the CoS tests recompute Desc from
the checkout, so a changed description fails CI until its row is re-read.

## Writing the Skills line

1. **Declare events.** For the task as briefed, declare at most one playbook
   event and every start event that holds now, plus the step events the work
   will surely reach (`before-commit` for work that commits). There is no
   first fit and no `other`; a brief may declare no playbook. `before-done` is
   implied. A task kind needs one of the events that can be its deliverable:

   | Task kind | One of |
   |---|---|
   | `plan` | `plan`, `investigation`, `diagnosis-live`, `diagnosis-artifact` |
   | `review` | `review-diff`, `review-no-diff` |
   | `research` | `investigation`, `web-research`, `diagnosis-live`, `diagnosis-artifact`, `review-no-diff` |

   Declare the one that is true: a review of a diff is `review-diff`; an audit
   of code as it stands, of documents, or of a plan is `review-no-diff`. Add
   the events that hold beside it, such as `spec-compare` or `trust-boundary`.
2. **Scan the owner's words.** `skill_triggers.py scan-owner --task-dir <dir>`
   prints each skill the owner's request (`owner-request.json` and its
   `source_path`) names explicitly: `/name`, `$name`, `name skill`,
   `nameスキル`, `name を使って`, `name使って`, `pstackのname`. Put each on
   `--owner`, or on `--declined <name>:<reason>` when the words are not an
   invocation (e.g. `writing:scope-not-invocation`). An owner-named skill is
   read before work whatever its class; owner-class skills run only this way.
   A never-class name makes `line` exit 2: tell the owner it cannot run in a
   worker, and run it in the controller session or not at all.
3. **Write the brief.** `brief.py --task-dir <dir> --events <e,...>
   [--owner <s,...>] [--declined <s:r,...>] [--also <s:r,...>]
   [--carry <dir>/skills-report-<n-1>.json]` puts the line in
   `<dir>/brief-<n>.md`, writes `<dir>/skills-<n>.md` and runs the check of
   step 4. Without `--fields` it edits your draft; with `--fields <json>` it
   fills the worker template from the ledger (brief.md, "Generate the brief").
   Never type the line, and never copy skill paths or a pstack version
   (`...-r<n>`) into a script or a memory: `brief.py` reads `CURRENT` each
   time. `skill_triggers.py line --attempt <n>` takes the same options; it
   writes the index and only prints the line. `also=` names a playbook or
   situational skill whose trigger you judge true when no declared event
   expresses it (`stats` counts these, which shows a missing event). A reason
   is one token without spaces or commas. The line names every skill mapped to
   a declared event, with no count cap; on a stderr warning that the files read
   before work exceed 49152 bytes, keep only the start events that hold now
   (the rest stay on the index). For a composed
   launch plan (profiles.md, "Minimal-load floor and kits"), add `--kits
   <plan>` and prepare the plan from the same `--events`: the index then lists
   the kits, and the worker records one `kit:<name>` entry per kit.
4. **Check before launch.** `skill_triggers.py check --brief <dir>/brief-<n>.md`
   must exit 0. Exit 1 names each failed gate (one-line, recompute,
   retired-forms, events, classes, owner-scan, task-kind, index); exit 2 means
   the brief, its task directory or an overlay is unreadable. Never launch on
   either; `tasks.py` refuses it too (next section).

Reviewer briefs carry a `Skills:` line with at least `review-diff`, plus
`wide-impact` when the diff reaches beyond its files, or `review-no-diff` when
there is no diff. A retry passes `--carry`: it adds the events of entries that
fired unnamed and were used, and prints the previous `missing` situations to
map to an event or `also=`.

## The gate

`tasks.py` enforces the line and the record, on every route:

| Command | Refuses unless |
|---|---|
| `launch-command` | `<dir>/brief-<n>.md` passes the check of step 4 |
| `bind` | the same, or `launch-command` already judged this exact brief. On the Agent route this is the first gate: a refused worker read a brief without the routing, so stop it, write the brief with `brief.py` and launch again |
| `receive` | `<dir>/skills-report-<n>.json` passes `skill_triggers.py record` |

- **Waiver.** `--skills-waiver <reason>` on the refused command lets the
  attempt go on. The reason and the failed gates go to the attempt's
  `skills_gate.waivers` and to the history, and `stats` lists them. It does
  nothing when the gate passes. A waiver given at launch for a brief without
  the line also covers `receive`, which then has nothing to record.
- **Migration.** The gate covers tasks whose `created_at` is
  2026-12-12T09:10:00+00:00 or later (`SKILLS_GATE_SINCE`), and only attempts
  that a `tasks.py` with the gate reserved: `attempt` writes `skills_gate` on
  them. Earlier tasks, and attempts that were running when the gate was
  applied, keep the old contract.

## Reading the record

The worker writes `<dir>/skills-report-<n>.json` (`skills-report-v1`, rules
in `cos/WORKER.md` "Record") before its final report.

- At every receive, run `skill_triggers.py record --task-dir <dir> --attempt
  <n>` and put its `skills: used ... violations [...]` line in the check
  notes. It reads the pstack version the line names, not `CURRENT`. It exits 1
  on a violation: a named file without exactly one entry, a skip reason outside
  the closed set, an owner-named skip without an inbox question file, an
  unnamed entry on an event that does not fire its skill, a used never-class
  skill, `missing` without `situation`, or a `line_sha` that is not the brief's
  line. `receive` refuses the envelope on a violation;
  ask the worker to correct its record. The Claude app can rename the
  `synced/<bucket>/` directory while the worker runs, so an entry for a synced
  skill matches the line by the skill name in its path. A pstack or owner
  entry needs the exact path on the line.
- `skill_triggers.py stats [--since <date>]` aggregates every task: per skill
  named, used, skipped by reason, unnamed-fired, stale; per event; `also=`
  uses; `missing` situations; gate waivers; `briefs_without_line` (no
  `Skills:` line: the routing was not used) and `briefs_without_report`. Read
  those two first: zero reports with many briefs without a line means the
  routing is off, not that nothing happened. `source` says what the reports
  are. `ledger`: the records that every host with `"skills_records": "on"` in
  its ledger client config sends at `receive`, so a report that was not
  received yet is not in them. `--since` then goes by the creation time of the
  attempt. `files`: the reports of this host only; when the config selects the
  ledger service but it did not give every record, `fallback` says why. The two
  brief counts always come from this host's files. With source `ledger`,
  `hosts` lists every host that has records, and those counts of another host
  are `not measured`: run `stats` there. Reclassify a skill always skipped
  for one reason, declare an often unnamed-fired event
  earlier, and turn a recurring missing situation into an event or row, in an
  ordinary PR.
- `skill_triggers.py list` prints every row with its path and a `stale`
  (description changed since review) or `absent` (not on this host) mark,
  and any skill on the host that no row classifies.

## Events

| Event | Timing | Condition |
|---|---|---|
| plan | playbook | plan-stage brief: the plan is the deliverable, no code edits |
| bug-fix | playbook | correct wrong behavior shown by a reproduction or failing check |
| feature | playbook | add new behavior |
| refactor | playbook | structure changes, behavior does not |
| perf | playbook | performance problem tied to a measurement |
| hillclimb | playbook | improve one metric step by step against a target |
| eval | playbook | design or run an eval that decides a change |
| investigation | playbook | read-only, cited answer about code or systems |
| diagnosis-live | playbook | diagnose a running process by instrumenting it |
| diagnosis-artifact | playbook | diagnose from a captured trace, log, profile or dump |
| skill-authoring | playbook | author or modify a skill, rule or instruction layer |
| ui-parity | playbook | pixel-exact UI equivalence against a baseline |
| recurring-mistake | playbook | make a mistake agents keep repeating impossible |
| formal-verification | playbook | add model checking or proofs where tests reach least |
| formal-verification-maintain | playbook | bring formal verification back in line with changed code |
| verify-skill-create | playbook | create a project skill that drives the app as a user does |
| verify-skill-audit | playbook | audit an existing verification skill |
| migration | playbook | large migration or multi-part change with no narrower playbook |
| before-done | auto | about to report the task as done (every brief) |
| before-commit | step | about to commit code changes |
| docs-or-commit-text | step | writing docs, RFCs, READMEs, PR descriptions or commit messages |
| prose-for-owner | start | writing or proofreading a document or report for the owner |
| test-change | start | writing, changing or keeping a test |
| measured-number | step | measuring, or about to trust, report or act on a measured number |
| two-fixes-failed | step | two fixes sharing one premise failed the same check |
| context-filling | step | output or reading volume crowding the context |
| reversible-ask | step | about to ask permission for reversible work |
| repeated-correction | step | writing the same instruction or correction a second time |
| diff-growing | step | refactoring, sizing the diff, or tempted to add layers |
| settle-by-running | step | a design fork you could settle by running a throwaway prototype (scratch path authorized) |
| how-question | step | need to know how a subsystem works, or where code belongs |
| why-question | step | need the rationale or history behind a design |
| prior-session | step | need context from a past session the brief does not give |
| ts-edit | start | reading or editing .ts or .tsx files |
| typed-code | start | designing types or signatures, or writing statically typed code |
| trust-boundary | start | authentication, secrets, sandbox or permission checks, untrusted input |
| validation-or-errors | start | wiring validation, error handling or adapters at a boundary |
| concurrent-writers | start | several actors may write the same file, branch, key or state |
| rerunnable-op | start | a command, hook, converge or loop that may rerun after a crash |
| stateful-logic | start | stateful or branch-heavy logic |
| data-shapes | start | choosing core types or data structures before logic |
| cross-boundary-design | start | non-trivial design across function or module boundaries |
| novel-design | start | a design choice with no precedent in the codebase |
| ux-tradeoff | start | product, UX or scope trade-offs |
| new-requirement | start | fitting a new requirement into an existing design |
| phased-migration | start | a planned rewrite or migration in phases |
| api-replacement | start | replacing an internal API that still has callers |
| multi-step | start | multi-step work, and how commits are stacked |
| sequencing-change | start | sequencing an addition, refactor or rewrite onto existing code |
| bulk-edits | start | many similar edits, or a check a reviewer should rerun |
| hard-to-trace | start | code that is hard to follow |
| long-unattended | start | long-running or unattended work reviewed afterwards |
| review-diff | start | reviewing a diff |
| review-no-diff | start | reviewing or auditing code as it stands, documents, a plan or a design, with no diff to review; fires no skill of its own |
| wide-impact | start | the change reaches callers, hosts or repos beyond the diff |
| spec-compare | start | comparing an implementation against a spec, ADR, plan or reference |
| cheap-test-target | start | the owner asked for TDD, or a bug has an obvious cheap local test |
| formal-model | start | a TLA+ model or Lean 4 proof to check or draw |
| systemd-health | start | checking systemd service or timer health on a Linux host |
| home-network | start | home network faults (WiFi, RTX routers, WLX access points) from ES logs |
| web-research | start | researching a topic with memory and web sources |
| hc-terminal | start | the work runs, reads or develops hc (herdr-core) terminals |
| mise-tool | start | a Homebrew to mise migration or a new download-based cookbook entry |
| debugging | start | debugging: tracing a symptom back to where it starts |
| ghostwrite-for-owner | step | drafting text the owner will send or post under their own name |
| docx-file | start | a Word (.docx) file is an input or output |
| pdf-file | start | a PDF is an input or output |
| pptx-file | start | a PowerPoint (.pptx) file is an input or output |
| xlsx-file | start | a spreadsheet (.xlsx, .csv as a sheet) is the primary input or output |
