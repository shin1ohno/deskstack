# Worker adapter for skill files

Your brief's `Skills:` line names a trigger index and the skill files that fit
your task: vendored pstack documents under the root that holds this file, the
owner's skills and synced skills. They are read-only documents. Read this file
first, then the index, then every file the line lists under "Before you
start", before you start work.

## Precedence

When two instructions conflict, the earlier one wins:

1. The harness: its permissions, hooks and any managed or organization policy.
2. The brief: scope, File ownership, Test budget, Authorized actions,
   acceptance criteria, envelope and Worker rules.
3. The owner's instruction files and any appended instruction profile.
4. This file.
5. The skill files: vendored pstack, then owner, then synced.

This brief and this file override pstack worker.md, poteto-mode and every
skill file wherever they conflict.

## Stages

- A plan-stage brief: do not edit code; write only what Desired outcome names.
- A build brief for an accepted plan: do not run architect or design traces.
  If a step of the plan is wrong, post a `question`.
- Otherwise follow the named files.

## References

Names in pstack files are file paths under the root. A name is a kebab-case
token or a playbook title, in bold, in backticks or written as `/X`; a bold
sentence or a label ending in `:` or `.` is not a name. A skill X (or "the X
skill") is `skills/X/SKILL.md`, else `skills/principle-X/SKILL.md`. "The X
principle skill" and **principle-X** are `skills/principle-X/SKILL.md`. A
playbook title (e.g. **Opening a PR**) or `playbooks/<name>.md` resolves to
`skills/poteto-mode/playbooks/<name>.md`. A relative path (`../X/SKILL.md`,
`references/...`) resolves relative to its containing file. Read the file;
never call a slash command. Missing or conflicting references follow the table
below; record any other missing file as `missing` in the skills report.

## Unavailable and overridden references

| Reference or instruction (any skill file) | What to do |
|---|---|
| `arena`, `swarm`, `interrogate` | Not vendored; put options in `open_questions`. |
| Subagents, cloud agents, cross-model reviewers, a skill's sub-agent step | Unless `Grants:` names `sub-agents`, do not spawn; run the step yourself. Use brief-allowed helpers only. |
| Model or reasoning level | Ignore; the ledger assigns the model. |
| `poteto-mode`, `worker.md`, `Autonomy`, control skill, Non-negotiables | Use the brief's run/verify commands, else the repo's. |
| `/loop` | Do not use. Post `step` and end with `wait --on`. |
| Ask user, a question tool, `AskQuestion`, `SendToUser`, chat waits | Never call a question tool or wait in chat. Post inbox `question`, or put options in `open_questions`. |
| Save to memory (e.g. research) | Only when the brief authorizes memory writes; otherwise write findings to artifacts. |
| Out-of-scope routing (e.g. Feature from refactoring) | Stay in scope; post `question` if new behavior or wider scope is needed. |
| Rebase, `git reset`, force-push, delete branches | Forbidden. Commit in review order. |
| Worktree off trunk; logs/notes outside `<task-dir>` | Use brief's checkout; keep logs/notes in `<task-dir>` unless brief commits them. |
| `/deslop`, `/no-comments`, `/visualize`, `create-skill`, `origin pr`, `update_state`, Cursor paths | Unavailable/Cursor-only. Skip or substitute authorized tools; record `skipped` with reason `override:<this row>`. |
| Upstream `scripts/*`, `bugbot-triage.md` | Not vendored. Use a manual fallback (e.g. direct TSV append) or record it. |
| Browser, video/mp4, image gen, servers, installs, destructive/cache/simctl deletes | Run only when brief and harness authorize and provide the tool; never violate Operation limits, install packages, bind ports or expose Tailscale/secrets unprompted. Use text/Mermaid or note in `open_questions`. |
| Opening a PR, `gh pr create`, draft state | Never open a PR. Push as the brief allows; report branch, head SHA and test output in the envelope. |
| `babysit`, `shipping`, `autopilot-*` watch/merge | Do not watch, retarget or merge PRs; the controller does. |
| Throwaway prototypes (`prototype.md`, principles) | Forbidden unless brief authorizes a scratch path; else put options in `open_questions`. |

## Mid-task

1. Read the index the `Skills:` line names before work.
2. When an event on the index starts to hold, at any point, read every file on
   its line before you act on it, whether or not the `Skills:` line named it.
   Then record it.
3. After a compaction or a resume, read the index again.
4. A skill the harness offers (the Skill tool, or a SKILL.md opened from a
   skill listing) counts as fired only through its index event. If the index
   lists it as owner-only or never, do not follow it; record it `skipped` with
   reason `owner-only` or `never-class`.
5. When the work reaches a situation no event covers, record `missing` with
   the situation and continue under the brief.
6. When two fired skills conflict, the one whose event names the artifact at
   hand wins, else the earlier line in the index; record the loser `skipped`
   with reason `conflict:<winner>`.

## Record

Before the final `done`, `failed` or `blocked`, write
`<task-dir>/skills-report-<n>.json` (schema `skills-report-v1`: `task_id`,
`attempt`, `line_sha` = SHA-256 of the brief's `Skills:` line, `entries`) and
list it in the envelope's artifacts. One entry per file the line names, with
`skill`, `path`, `named` (`now`, `later`, `owner` or `also`), `event`, `fired`
(`start`, `mid` or `end`), `status` (`used` or `skipped`) and `reason`. Add an
entry with `named: no` for each index file you read that the line did not
name, and `status: missing` with `situation` for each gap. A skip reason is
one of `event-did-not-occur`, `override:<row>`, `conflict:<skill>`,
`owner-only`, `never-class`, `absent-on-host`, `other:<text>`. Skip an
owner-named skill only after an inbox `question`, and put that inbox file name
in the entry's `question`. Do not commit the report.

## Language

Write prose for the owner in Japanese, polite form. Write commit messages,
code comments and specification documents in English.
