# Controller overlay for the vendored pstack documents

For the Chief of Staff controller and its `scripts/skill_triggers.py`; workers
never read this file. The chief-of-staff skill's `references/skills.md` holds
the events, the owner's and the synced rows, and the procedure that writes a
brief's `Skills:` line. Where they differ, `dispatch.md` and `procedures.md`
win over this file.

One row per vendored skill directory and per playbook under
`skills/poteto-mode/playbooks/`. The helper reads the table below; keep its
five columns.

- Skill: the directory name under `skills/`, or `playbooks/<name>`.
- Class: `playbook` (a task-level procedure; a brief declares at most one
  playbook event), `situational` (fires whenever one of its events holds, at
  the start or mid-task, with any number of others), `owner` (read only when
  the owner names it) or `never` (a worker never follows it; Note says why).
- Events: the events in `references/skills.md` that fire the row, for
  playbook and situational rows only; `-` otherwise.
- Desc: the first 12 hex digits of SHA-256 over the whitespace-collapsed
  frontmatter description, or over the first three non-empty lines of a
  playbook. The CoS tests recompute it from the vendored file, so a
  description that changes fails CI until someone re-reads the trigger and
  confirms or changes the row.
- Note: why a row is owner or never, or how a row departs from its own
  description; `-` when the description says it all.

## Skills

| Skill | Class | Events | Desc | Note |
|---|---|---|---|---|
| playbooks/bug-fix | playbook | bug-fix | bad4113eb6f9 | task-level procedure; one playbook per brief (upstream poteto-mode "Match the task to a playbook") |
| playbooks/feature | playbook | feature | 23e9a6e1c003 | task-level procedure |
| playbooks/refactoring | playbook | refactor | bbeff7e47567 | task-level procedure |
| playbooks/perf-issue | playbook | perf | b101b2885e79 | task-level procedure |
| playbooks/hillclimb | playbook | hillclimb | 1c606a4d1c0e | task-level procedure |
| playbooks/eval | playbook | eval | da83af7dfb71 | task-level procedure |
| playbooks/investigation | playbook | investigation | 45fc5ca16d18 | task-level procedure |
| playbooks/multi-phase-plan | playbook | plan | c3769bd7037e | task-level procedure; the plan is the deliverable |
| playbooks/runtime-forensics | playbook | diagnosis-live | 147611040e48 | task-level procedure |
| playbooks/trace-forensics | playbook | diagnosis-artifact | fc189487b808 | task-level procedure |
| playbooks/authoring-a-skill | playbook | skill-authoring | 0e8497cc8276 | task-level procedure; its Cursor create-skill step is overridden by cos/WORKER.md |
| playbooks/visual-parity | playbook | ui-parity | 32089d7dca66 | task-level procedure |
| playbooks/prototype | situational | settle-by-running | d8f9acf7615c | upstream trigger "A fork you could settle by running something"; only with a brief-authorized scratch path |
| playbooks/autonomous-run | never | - | 6b452a90eb1c | /loop and unattended exit conditions belong to the controller |
| playbooks/autopilot-full | never | - | e4de2310a286 | swarm and merging; workers never merge |
| playbooks/autopilot-stack | never | - | f7e80efffcb2 | swarm and stacked PRs; workers never open PRs |
| playbooks/babysit | never | - | 04c605b54fea | watching and merging PRs is the controller's |
| playbooks/shipping | never | - | 96c3c2449fa5 | landing PRs is the controller's |
| playbooks/opening-a-pr | never | - | 07df14e7224e | workers never open PRs (worker floor denies gh pr create) |
| playbooks/pause-safely | never | - | 78d44bd357a0 | pause is a controller and ledger decision |
| playbooks/session-pickup | never | - | 0ae453928d64 | reads Cursor transcripts; the brief carries the prior trail |
| playbooks/worktree-cleanup | never | - | c7eceb474cef | deletes worktrees and caches; Operation limits forbid it |
| poteto-mode | never | - | - | container only: its SKILL.md is not vendored; cos/WORKER.md and the trigger index replace it |
| architect | situational | cross-boundary-design | 0099a63aeda4 | - |
| automate-me | never | - | e869d3573c45 | rewrites the user's personal skill with Cursor create-skill |
| benchmark-checklist | situational | measured-number | e73e996724f9 | - |
| blast-radius | situational | review-diff,wide-impact | 1ea5d70e949e | - |
| bro | never | - | ee9fcc0440aa | chat restatement of the last message; the controller owns owner wording |
| correct | playbook | recurring-mistake | 1cd54fca295e | task-level procedure: make a repeated agent mistake impossible |
| create-formal-verification-skill | playbook | formal-verification | 57678443bccc | task-level procedure |
| create-verification-skill | playbook | verify-skill-create | f190a24993bb | task-level procedure |
| figure-it-out | playbook | migration | 9eed81e1781d | task-level procedure when no narrower playbook fits |
| how | situational | how-question | cc5583d6f08d | - |
| in-your-own-words | never | - | 90d148518644 | chat restatement; the brief states the goal |
| ketchup | never | - | 32ff448e266f | owner catch-up is the controller's report |
| ketchup-video | never | - | a8ae2ec6181d | owner catch-up with video generation |
| maintain-formal-verification-skill | playbook | formal-verification-maintain | 6e78daa14e98 | task-level procedure |
| maintain-verification-skill | playbook | verify-skill-audit | f45526e16ad4 | task-level procedure |
| make-bot-ui | never | - | fcd71cf24f93 | webhook UI exposed on Tailscale with sender keys |
| no-prose | owner | - | b7f73997cf0c | - |
| principle-attack-the-premise | situational | two-fixes-failed | 409bff04155c | - |
| principle-boundary-discipline | situational | validation-or-errors,trust-boundary | d8cd1ddfdece | - |
| principle-build-the-lever | situational | bulk-edits | 64b883b29d99 | - |
| principle-encode-lessons-in-structure | situational | repeated-correction | 0903e88fac77 | - |
| principle-exhaust-the-design-space | situational | novel-design | bb7b5d5c1d3d | - |
| principle-experience-first | situational | ux-tradeoff | 8ac7758c4a94 | - |
| principle-explain-the-number | situational | measured-number | 246e62a3c799 | - |
| principle-fix-root-causes | situational | debugging | 1bed9bf9a66f | - |
| principle-foundational-thinking | situational | data-shapes | 0ab62e059c5c | - |
| principle-guard-the-context-window | situational | context-filling | efcd9ae4cde6 | - |
| principle-laziness-protocol | situational | diff-growing | 5a67babe4dd8 | - |
| principle-make-operations-idempotent | situational | rerunnable-op | 4bb9a96d2c1f | - |
| principle-migrate-callers-then-delete-legacy-apis | situational | api-replacement | 729e129c75b6 | - |
| principle-minimize-reader-load | situational | hard-to-trace,review-diff | 2e56c73c7844 | - |
| principle-model-the-domain | situational | stateful-logic | ec9a90af6dca | - |
| principle-never-block-on-the-human | situational | reversible-ask | 450e2773ac95 | - |
| principle-outcome-oriented-execution | situational | phased-migration | a315bf51a547 | - |
| principle-prove-it-works | situational | before-done | 5138fb81dd31 | - |
| principle-redesign-from-first-principles | situational | new-requirement | 2ee0d35302fd | - |
| principle-separate-before-serializing-shared-state | situational | concurrent-writers | 4f7db82b7cc3 | - |
| principle-sequence-verifiable-units | situational | multi-step | 52ef2e8b2104 | - |
| principle-subtract-before-you-add | situational | sequencing-change | 753756ce113d | - |
| principle-test-behavior-not-implementation | situational | test-change | 0c1eab0c5027 | - |
| principle-type-system-discipline | situational | typed-code | e3168831dedf | - |
| recall | never | - | ee2ce4a12893 | mines Cursor transcripts with parallel subagents; the brief carries prior context |
| reflect | never | - | ed38a40c4297 | edits skills from the chat transcript after chat approval |
| reframe | owner | - | 2e566d5cb7f8 | - |
| sharpen | never | - | f807ca9e924b | rewrites the requester's prompt; in CoS that prompt is the brief the controller writes |
| show-me-your-work | situational | long-unattended | d353bbd66eb0 | - |
| statechart | situational | formal-model | c7b2f9d295ab | - |
| tdd | situational | cheap-test-target | 64b0c222a5bd | - |
| teach | owner | - | 8be0f75107b4 | - |
| technical-writing | situational | docs-or-commit-text | 45bec9c8b3cd | - |
| typescript-best-practices | situational | ts-edit | 9d42a17f4660 | - |
| unslop | situational | docs-or-commit-text,prose-for-owner | 32a8cbdc8b7a | - |
| why | situational | why-question | b24c238d219e | - |
