# pstack: vendored copy

The files under `upstream/` are a byte-for-byte copy of part of the upstream
pstack documents, pinned to one commit. They are MIT-licensed (see
`upstream/LICENSE`), unlike the rest of this repository. `cos/WORKER.md` is
this repository's worker adapter for them, and `cos/CONTROLLER.md` the
controller overlay that classifies each vendored skill and playbook (class,
events, description digest) for the chief-of-staff `scripts/skill_triggers.py`.

The recipe (`default.rb`) reads this file. The `Commit:`, `Adapter revision:`
and `Retired:` lines and the manifest lines below decide what it deploys; keep
their format.

Upstream: https://github.com/cursor/plugins (directory `pstack/`)
Commit: a0ddd1a6e4d568ff68fd6a7c3612192808f19c8e
Commit date: 2026-12-05T00:36:25Z
Upstream version: 0.15.51 (`pstack/plugin.json`)
pstack tree: defc4895e1ba72b7192d051a9560ee9d0c6ad363
Adapter revision: r6
Version directory: a0ddd1a6e4d5-r6

## Deployment

The recipe places every file below in `.agents/pstack/<version directory>/`
under the setup user's home: directories 755, files 644, owner and group the
setup user. `upstream/<path>` lands at `<path>`, and `cos/WORKER.md` and
`cos/CONTROLLER.md` at the same paths. `.agents/pstack/CURRENT` holds the version directory name and
is written after the files. Nothing here is a skill, a plugin or a command.

## Manifest

The output of `git ls-tree -r -l <commit> -- <path>...` for the vendored
paths, unchanged. Every other path under `pstack/` at this commit is not
vendored, and the files under `upstream/` must be exactly this list
(`bin/test-claude-distribution`).

```text
100644 blob 6b5400237fdf6545be0b8fae370d6f2fcff8fb25    1067	pstack/LICENSE
100644 blob 0c1a1338ff46497bf9086abab9dd9c44d244cd66     722	pstack/skills/architect/SKILL.md
100644 blob d22dd320f0638ea7adc90cee58a3a0fa6e07201f    7270	pstack/skills/automate-me/SKILL.md
100644 blob 88546fa684c003625a13d61b975ced97b8fcb90e    4967	pstack/skills/benchmark-checklist/SKILL.md
100644 blob 1f5c95140597b8aa42fadf165e1aa0bca01639ff    3819	pstack/skills/blast-radius/SKILL.md
100644 blob b1701b778639c08bfc306291d70170c525c66a68     267	pstack/skills/bro/SKILL.md
100644 blob c45e06f48a0982ae19f92c6e83a8cd05988097a3    2478	pstack/skills/correct/SKILL.md
100644 blob 92f7aa4fa966b857dd7fcc994b3c59650767c878    5626	pstack/skills/create-formal-verification-skill/SKILL.md
100644 blob 140d033a001e8d27acd14b06004506c43053b199    6533	pstack/skills/create-verification-skill/SKILL.md
100644 blob fb64570cfab3bbe672fe80925651933ebd57aa33    2601	pstack/skills/create-verification-skill/references/feature-map-example/README.md
100644 blob 21357566b69223a503d6780a04fb90ce540eae22    2926	pstack/skills/create-verification-skill/references/feature-map-example/create-note.md
100644 blob 1f8e57d3aaf19cf27a9464d55fa72e46bcbc8b0f    3478	pstack/skills/create-verification-skill/references/feature-map-example/search.md
100644 blob 625a53c4d8be54dcca071952859aeaa1e0ccff9c    4084	pstack/skills/figure-it-out/SKILL.md
100644 blob dbddbecf2a911a5216c3a611f20bf95db809a938    1207	pstack/skills/how/SKILL.md
100644 blob 4b2a476a9017863032c8dba9d12f0a2026943292     315	pstack/skills/in-your-own-words/SKILL.md
100644 blob c0c614288dea9f413a418064d7e7d37791dd9e5e    3887	pstack/skills/ketchup-video/SKILL.md
100644 blob 9eef27f92f8029137a7bfa7378305b075df9dc4f    6426	pstack/skills/ketchup/SKILL.md
100644 blob 5d2f7f2228a3b771ca5b03124fc265ddfc53c5fc    7012	pstack/skills/maintain-formal-verification-skill/SKILL.md
100644 blob a2680b91fead45a0b4963d8c367a854956bea59d    4922	pstack/skills/maintain-verification-skill/SKILL.md
100644 blob 446342ca35a46af771271e0cd901354a61997589    4649	pstack/skills/make-bot-ui/SKILL.md
100644 blob fb8360ac759260d643a7e66bfb97d9ed2b7d07b4    4332	pstack/skills/no-prose/SKILL.md
100644 blob 8c5a55a44f5e95bba92f652da0ac87e941c49538     831	pstack/skills/poteto-mode/playbooks/authoring-a-skill.md
100644 blob 853f9ecad2531610c4df1d8caf3621cb29240d6d    1977	pstack/skills/poteto-mode/playbooks/autonomous-run.md
100644 blob be91d5ac4108da00f1a9626d7af9892b2a2361eb    6832	pstack/skills/poteto-mode/playbooks/autopilot-full.md
100644 blob 2cca41205ce59089b2a61f9691e0f46c572a0e04     854	pstack/skills/poteto-mode/playbooks/autopilot-stack.md
100644 blob 0685ac21d6a88edbc77d53dd2e5576ea2e3e6f8a    1798	pstack/skills/poteto-mode/playbooks/babysit.md
100644 blob 0e9e734ed6e940a7ac512befb73f03bb7e6a150c    2347	pstack/skills/poteto-mode/playbooks/bug-fix.md
100644 blob 89d25f58f342bdb36bff2d5921925463b30c22ae    4185	pstack/skills/poteto-mode/playbooks/eval.md
100644 blob 27d76a56eb074ed1d8910b289b318d1aa0b80c0a    2800	pstack/skills/poteto-mode/playbooks/feature.md
100644 blob dbcff8f923eab39976bb2e34b89b328d4385e825    4466	pstack/skills/poteto-mode/playbooks/hillclimb.md
100644 blob 854d56f69388e24d0d9262cb6b545e1484873ca1     920	pstack/skills/poteto-mode/playbooks/investigation.md
100644 blob 8ddcfc7aec9ab5fc5962b1037d58880e09ca7307    1539	pstack/skills/poteto-mode/playbooks/multi-phase-plan.md
100644 blob e7367ed4cc37c48caafcc1b20d1a66146e22976c     845	pstack/skills/poteto-mode/playbooks/opening-a-pr.md
100644 blob 9d1c5f8303976fff40de099f7f28185909430c11    1135	pstack/skills/poteto-mode/playbooks/pause-safely.md
100644 blob f5264c29516b7c6b63369369f58e07c8db5c0773    1539	pstack/skills/poteto-mode/playbooks/perf-issue.md
100644 blob 18bedc7e9249d180f9198d5b4b13e3817d41d281    2161	pstack/skills/poteto-mode/playbooks/prototype.md
100644 blob d4db06bb057f7b8a7df68d90896d9078a0656938    3243	pstack/skills/poteto-mode/playbooks/refactoring.md
100644 blob 8364ce4f1e7b0fd006f06c4bd0f70f68a902cdaf    1287	pstack/skills/poteto-mode/playbooks/runtime-forensics.md
100644 blob fcde2b226265e3597b9ca8681864aa7e0868e464    1755	pstack/skills/poteto-mode/playbooks/session-pickup.md
100644 blob 8f7e7b9ffbfce6eb81bd0a5eb363a086188d4223    4428	pstack/skills/poteto-mode/playbooks/shipping.md
100644 blob 2aec6f16451cc939348ac65fb90aaa77d431cefa    1840	pstack/skills/poteto-mode/playbooks/trace-forensics.md
100644 blob 248830ec74a593fc22143a842026388f92f1b9f4    1197	pstack/skills/poteto-mode/playbooks/visual-parity.md
100644 blob 5ea9079b61ffc258aa713eb571eda7c2932bd81c    2920	pstack/skills/poteto-mode/playbooks/worktree-cleanup.md
100644 blob 5ee25b02e701ca3e304122248a412d2372ab097c     958	pstack/skills/principle-attack-the-premise/SKILL.md
100644 blob 95b2209ce7d15ddbca7c2bf6ef3626ffdc8d595e     911	pstack/skills/principle-boundary-discipline/SKILL.md
100644 blob 8f9b5a931b10839ad5ef71ce43d5411c2c7a1f6b    1127	pstack/skills/principle-build-the-lever/SKILL.md
100644 blob 4a96f77fe70e36cb030f9c5efa142f66877bf58a     558	pstack/skills/principle-encode-lessons-in-structure/SKILL.md
100644 blob 395a0839126bb231430a9c9da02ebab5422557d5     395	pstack/skills/principle-exhaust-the-design-space/SKILL.md
100644 blob 5ea51741302cf3af4cc0b90ec70815bd3208dbf2    1184	pstack/skills/principle-experience-first/SKILL.md
100644 blob 7ff00fcf8805872cfb500308ed2bdf5fdd5d6b8b    1200	pstack/skills/principle-explain-the-number/SKILL.md
100644 blob b5e41168eb5944f583cf1d225e39552a48473dfe    1060	pstack/skills/principle-fix-root-causes/SKILL.md
100644 blob 4571b23e34a5037d44c152d966e37650450c9724     807	pstack/skills/principle-foundational-thinking/SKILL.md
100644 blob 0a1d3cfcf4539fe048887174000fecbf2fa40e81     519	pstack/skills/principle-guard-the-context-window/SKILL.md
100644 blob 016c3c7c8dfffd995c1a02135a62248e6625879b     552	pstack/skills/principle-laziness-protocol/SKILL.md
100644 blob 7c61fe4b203bfae1de7db570af4c57fd0ba0a3d3    1052	pstack/skills/principle-make-operations-idempotent/SKILL.md
100644 blob 57ddd7b27d06ba4ee9e2d3811880476a18b88df6     637	pstack/skills/principle-migrate-callers-then-delete-legacy-apis/SKILL.md
100644 blob 19dd4876d6e92c04caa2729d37ac87ac126d20ed    1004	pstack/skills/principle-minimize-reader-load/SKILL.md
100644 blob 88ba012f47bd51b2db0758c657610d56f871e1ba    1035	pstack/skills/principle-model-the-domain/SKILL.md
100644 blob 4f59bdc69f79d536b30b0014a563ed3be05b8b62     910	pstack/skills/principle-never-block-on-the-human/SKILL.md
100644 blob c49be0bc74783f0dee013101365ae09b2abb48a2    1078	pstack/skills/principle-outcome-oriented-execution/SKILL.md
100644 blob 1c293b3c3ad0f7cb021858b17e7588d30a0a1acb     768	pstack/skills/principle-prove-it-works/SKILL.md
100644 blob 5ca5246cbb0fa08884ce17b0d22c117ae1ad67b8     758	pstack/skills/principle-redesign-from-first-principles/SKILL.md
100644 blob 6a4c3b876b694097a12003996588f557d2b55d0e     947	pstack/skills/principle-separate-before-serializing-shared-state/SKILL.md
100644 blob 3998185a29f287f6f30f0909c98ac4e2af5ddb97     883	pstack/skills/principle-sequence-verifiable-units/SKILL.md
100644 blob b8740ba6f06922d8e7ef3b23f9fb16e0fc4a876f     909	pstack/skills/principle-subtract-before-you-add/SKILL.md
100644 blob 094b9427aa64294afd64d83e9495a5ee303631e0    1408	pstack/skills/principle-test-behavior-not-implementation/SKILL.md
100644 blob 852aab0340246c0d0dfd59ea6be962ce40a31272    1036	pstack/skills/principle-type-system-discipline/SKILL.md
100644 blob a4ce69d2516715d7205867072d3e00d399fb3419    5176	pstack/skills/recall/SKILL.md
100644 blob e7bcc3aa18174a4103fdafdf947c8098cc0d8e16    1396	pstack/skills/reflect/SKILL.md
100644 blob 57a219851a939cfb1ee46ed74b20a5196a983539    1330	pstack/skills/reframe/SKILL.md
100644 blob 2a03402b704012a626e9351b4db9c05cfd3afd20     816	pstack/skills/sharpen/SKILL.md
100644 blob bf64d5de06efce56152c4a6030a084213c69b228    6522	pstack/skills/show-me-your-work/SKILL.md
100644 blob db220376ecb8c582a6a4f6575a8f26469603a38d      38	pstack/skills/show-me-your-work/references/decision-log-template.tsv
100644 blob 700c456cc9d63e5dc29dcf25a9f1dfc4f9bccbd3   13297	pstack/skills/statechart/SKILL.md
100644 blob e7174ac7f68659caa1a0934010e4185d2f8af257    8525	pstack/skills/statechart/references/render.md
100644 blob ca6f24c963001d9d518db2936dfe3d12f29b4e94    3143	pstack/skills/tdd/SKILL.md
100644 blob 6146b65c4543af52c2693e844fc0ac4e4c010fae    5370	pstack/skills/teach/SKILL.md
100644 blob 6f53776d935064370738bebe79f9fc8f39987ade    4437	pstack/skills/technical-writing/SKILL.md
100644 blob e1e5aa7c97ed39c425d60d933a96424a3f14539e    2765	pstack/skills/typescript-best-practices/SKILL.md
100644 blob f8dd99b63ecb469a090b8fa0a7e235d3239cb9ec    9287	pstack/skills/typescript-best-practices/references/patterns.md
100644 blob 583fe48499c8f8f71bd2deef4228d1f0129c03c7    2380	pstack/skills/unslop/SKILL.md
100644 blob 99397830ddc11c8d7118272a4a3b2e59c8803891     551	pstack/skills/why/SKILL.md
```

## Why each file is here

| Path | Read by |
|---|---|
| `LICENSE` | Required with every copy (MIT) |
| `skills/poteto-mode/playbooks/bug-fix.md` | Event bug-fix (cos/CONTROLLER.md) |
| `skills/tdd/SKILL.md` | Event cheap-test-target; named by bug-fix |
| `skills/poteto-mode/playbooks/refactoring.md` | Event refactor |
| `skills/poteto-mode/playbooks/opening-a-pr.md` | Run at the end of bug-fix and refactoring |
| `skills/architect/SKILL.md` | Named by bug-fix and refactoring |
| `skills/why/SKILL.md` | Named by bug-fix and blast-radius |
| `skills/principle-sequence-verifiable-units/SKILL.md` | Named by bug-fix and refactoring; fires on its events in cos/CONTROLLER.md |
| `skills/principle-model-the-domain/SKILL.md` | Named by refactoring; fires on its events in cos/CONTROLLER.md |
| `skills/principle-foundational-thinking/SKILL.md` | Named by refactoring; fires on its events in cos/CONTROLLER.md |
| `skills/principle-redesign-from-first-principles/SKILL.md` | Named by refactoring; fires on its events in cos/CONTROLLER.md |
| `skills/principle-subtract-before-you-add/SKILL.md` | Named by refactoring; fires on its events in cos/CONTROLLER.md |
| `skills/principle-laziness-protocol/SKILL.md` | Named by refactoring; fires on its events in cos/CONTROLLER.md |
| `skills/principle-migrate-callers-then-delete-legacy-apis/SKILL.md` | Named by refactoring; fires on its events in cos/CONTROLLER.md |
| `skills/principle-prove-it-works/SKILL.md` | Named by refactoring; fires on its events in cos/CONTROLLER.md |
| `skills/principle-minimize-reader-load/SKILL.md` | Named by refactoring; fires on its events in cos/CONTROLLER.md |
| `skills/principle-attack-the-premise/SKILL.md` | Owner's choice to ship every principle; fires on its events in cos/CONTROLLER.md |
| `skills/principle-boundary-discipline/SKILL.md` | Owner's choice to ship every principle; fires on its events in cos/CONTROLLER.md |
| `skills/principle-build-the-lever/SKILL.md` | Owner's choice to ship every principle; fires on its events in cos/CONTROLLER.md |
| `skills/principle-encode-lessons-in-structure/SKILL.md` | Owner's choice to ship every principle; fires on its events in cos/CONTROLLER.md |
| `skills/principle-exhaust-the-design-space/SKILL.md` | Owner's choice to ship every principle; fires on its events in cos/CONTROLLER.md |
| `skills/principle-experience-first/SKILL.md` | Owner's choice to ship every principle; fires on its events in cos/CONTROLLER.md |
| `skills/principle-explain-the-number/SKILL.md` | Owner's choice to ship every principle; fires on its events in cos/CONTROLLER.md |
| `skills/principle-fix-root-causes/SKILL.md` | Owner's choice to ship every principle; fires on its events in cos/CONTROLLER.md |
| `skills/principle-guard-the-context-window/SKILL.md` | Owner's choice to ship every principle; fires on its events in cos/CONTROLLER.md |
| `skills/principle-make-operations-idempotent/SKILL.md` | Owner's choice to ship every principle; fires on its events in cos/CONTROLLER.md |
| `skills/principle-never-block-on-the-human/SKILL.md` | Owner's choice to ship every principle; fires on its events in cos/CONTROLLER.md |
| `skills/principle-outcome-oriented-execution/SKILL.md` | Owner's choice to ship every principle; fires on its events in cos/CONTROLLER.md |
| `skills/principle-separate-before-serializing-shared-state/SKILL.md` | Owner's choice to ship every principle; fires on its events in cos/CONTROLLER.md |
| `skills/principle-test-behavior-not-implementation/SKILL.md` | Owner's choice to ship every principle; fires on its events in cos/CONTROLLER.md |
| `skills/principle-type-system-discipline/SKILL.md` | Owner's choice to ship every principle; fires on its events in cos/CONTROLLER.md |
| `skills/blast-radius/SKILL.md` | Event review-diff: every reviewer brief |
| `skills/automate-me/SKILL.md` | Owner's choice to vendor non-entry, non-subagent pstack skills |
| `skills/benchmark-checklist/SKILL.md` | Named by principle-explain-the-number, perf-issue, hillclimb |
| `skills/bro/SKILL.md` | Owner's choice to vendor non-entry, non-subagent pstack skills |
| `skills/correct/SKILL.md` | Owner's choice to vendor non-entry, non-subagent pstack skills |
| `skills/create-formal-verification-skill/SKILL.md` | Owner's choice to vendor non-entry, non-subagent pstack skills |
| `skills/create-verification-skill/SKILL.md` | Owner's choice to vendor non-entry, non-subagent pstack skills |
| `skills/create-verification-skill/references/feature-map-example/README.md` | Cited by create-verification-skill step 3 |
| `skills/create-verification-skill/references/feature-map-example/create-note.md` | Cited by create-verification-skill/references/feature-map-example/README.md |
| `skills/create-verification-skill/references/feature-map-example/search.md` | Cited by create-verification-skill/references/feature-map-example/README.md |
| `skills/figure-it-out/SKILL.md` | Named by refactoring |
| `skills/how/SKILL.md` | Named by why and blast-radius |
| `skills/in-your-own-words/SKILL.md` | Owner's choice to vendor non-entry, non-subagent pstack skills |
| `skills/ketchup-video/SKILL.md` | Owner's choice to vendor non-entry, non-subagent pstack skills |
| `skills/ketchup/SKILL.md` | Owner's choice to vendor non-entry, non-subagent pstack skills |
| `skills/maintain-formal-verification-skill/SKILL.md` | Owner's choice to vendor non-entry, non-subagent pstack skills |
| `skills/maintain-verification-skill/SKILL.md` | Owner's choice to vendor non-entry, non-subagent pstack skills |
| `skills/make-bot-ui/SKILL.md` | Owner's choice to vendor non-entry, non-subagent pstack skills |
| `skills/no-prose/SKILL.md` | Owner's choice to vendor non-entry, non-subagent pstack skills |
| `skills/recall/SKILL.md` | Owner's choice to vendor non-entry, non-subagent pstack skills |
| `skills/reflect/SKILL.md` | Owner's choice to vendor non-entry, non-subagent pstack skills |
| `skills/reframe/SKILL.md` | Owner's choice to vendor non-entry, non-subagent pstack skills |
| `skills/sharpen/SKILL.md` | Owner's choice to vendor non-entry, non-subagent pstack skills |
| `skills/show-me-your-work/SKILL.md` | Owner's choice to vendor non-entry, non-subagent pstack skills |
| `skills/show-me-your-work/references/decision-log-template.tsv` | Cited by show-me-your-work (`scripts/log.sh` excluded) |
| `skills/statechart/SKILL.md` | Owner's choice to vendor non-entry, non-subagent pstack skills |
| `skills/statechart/references/render.md` | Cited by statechart (`scripts/**` excluded) |
| `skills/teach/SKILL.md` | Owner's choice to vendor non-entry, non-subagent pstack skills |
| `skills/technical-writing/SKILL.md` | Owner's choice to vendor non-entry, non-subagent pstack skills |
| `skills/typescript-best-practices/SKILL.md` | Named by principle-type-system-discipline |
| `skills/typescript-best-practices/references/patterns.md` | Cited by typescript-best-practices |
| `skills/unslop/SKILL.md` | Owner's choice to vendor non-entry, non-subagent pstack skills |
| `skills/poteto-mode/playbooks/authoring-a-skill.md` | Owner's choice to vendor non-entry, non-subagent pstack playbooks |
| `skills/poteto-mode/playbooks/autonomous-run.md` | Owner's choice to vendor non-entry, non-subagent pstack playbooks |
| `skills/poteto-mode/playbooks/autopilot-full.md` | Owner's choice to vendor non-entry, non-subagent pstack playbooks |
| `skills/poteto-mode/playbooks/autopilot-stack.md` | Owner's choice to vendor non-entry, non-subagent pstack playbooks |
| `skills/poteto-mode/playbooks/babysit.md` | Named by opening-a-pr (PR watching overridden by cos/WORKER.md) |
| `skills/poteto-mode/playbooks/eval.md` | Owner's choice to vendor non-entry, non-subagent pstack playbooks |
| `skills/poteto-mode/playbooks/feature.md` | Named by refactoring (out-of-scope routing overridden by cos/WORKER.md) |
| `skills/poteto-mode/playbooks/hillclimb.md` | Owner's choice to vendor non-entry, non-subagent pstack playbooks |
| `skills/poteto-mode/playbooks/investigation.md` | Owner's choice to vendor non-entry, non-subagent pstack playbooks |
| `skills/poteto-mode/playbooks/multi-phase-plan.md` | Owner's choice to vendor non-entry, non-subagent pstack playbooks |
| `skills/poteto-mode/playbooks/pause-safely.md` | Owner's choice to vendor non-entry, non-subagent pstack playbooks |
| `skills/poteto-mode/playbooks/perf-issue.md` | Owner's choice to vendor non-entry, non-subagent pstack playbooks |
| `skills/poteto-mode/playbooks/prototype.md` | Owner's choice to vendor non-entry, non-subagent pstack playbooks |
| `skills/poteto-mode/playbooks/runtime-forensics.md` | Owner's choice to vendor non-entry, non-subagent pstack playbooks |
| `skills/poteto-mode/playbooks/session-pickup.md` | Owner's choice to vendor non-entry, non-subagent pstack playbooks |
| `skills/poteto-mode/playbooks/shipping.md` | Owner's choice to vendor non-entry, non-subagent pstack playbooks |
| `skills/poteto-mode/playbooks/trace-forensics.md` | Owner's choice to vendor non-entry, non-subagent pstack playbooks |
| `skills/poteto-mode/playbooks/visual-parity.md` | Owner's choice to vendor non-entry, non-subagent pstack playbooks |
| `skills/poteto-mode/playbooks/worktree-cleanup.md` | Owner's choice to vendor non-entry, non-subagent pstack playbooks |

## References that are not vendored

Surveyed for r4 across all 80 worker-readable files above (every file except
`LICENSE` and `blast-radius`). Excluded from vendoring by design: entry/setup
(`poteto-mode/SKILL.md`, `poteto-help`, `setup-pstack`), sub-agent/coordination
(`poteto-mode/worker.md`, `arena`, `swarm`, `interrogate`, `no-comments`,
`agents/`, `automations/`, `docs/`), `poteto-mode/references/bugbot-triage.md`,
and all upstream `scripts/*` (`show-me-your-work/scripts/log.sh`,
`statechart/scripts/**`, `poteto-mode/scripts/*`).

Each unvendored reference and conflicting instruction has an override row in
`cos/WORKER.md` under "Unavailable and overridden references": `arena`, `swarm`,
`interrogate`; subagents, cloud agents and cross-model reviewers across
`bug-fix`, `refactoring`, `how`, `automate-me`, `figure-it-out`,
`maintain-verification-skill`, `recall`, `show-me-your-work`,
`autonomous-run`, `autopilot-full`, `eval`, `feature`, `hillclimb`, `perf-issue`,
`runtime-forensics`, `session-pickup`, `shipping`, `trace-forensics`,
`worktree-cleanup` and principles; model/reasoning selection; `poteto-mode`,
`worker.md`, `Autonomy`, control skill and Non-negotiables; `/loop`; human asks,
`AskQuestion`, `SendToUser` and chat waits; out-of-scope routing (`feature`);
rebasing, `git reset`, force-push and branch deletion; worktrees off trunk and
logs/notes outside `<task-dir>` (`pause-safely`); Cursor-only commands/paths
(`/deslop`, `/no-comments`, `/visualize`, `create-skill`, `origin pr`,
`update_state`, `~/.cursor/projects/...`, `.cursor/skills/`); upstream
`scripts/*` and `bugbot-triage.md`; browser, video/mp4, image generation,
local servers, package installs (`npm install pele`), Tailscale/secrets and
destructive deletes (`ketchup-video`, `ketchup`, `make-bot-ui`,
`statechart/references/render.md`, `teach`, `visual-parity`, `prototype`,
`runtime-forensics`, `create-verification-skill`,
`maintain-verification-skill`, `worktree-cleanup`); PR title/body/tool/`draft`
(`opening-a-pr`); PR watch/merge/retarget (`babysit`, `shipping`,
`autopilot-full`, `autopilot-stack`); and throwaway prototypes (`prototype.md`
and principles). Skill, principle, playbook (`playbooks/<name>.md`) and
relative `references/...` paths resolve by the rules in `cos/WORKER.md` under
"References". Reviewers read `cos/WORKER.md` too: every `Skills:` line names
it first, so it settles the `how`, arena and unslop references in
`blast-radius` as it does for any worker.

## Replacing this version

1. Bump only when no running task names the current version directory.
2. In a clone of the upstream repository outside this repository, compare
   `git rev-parse <new commit>:pstack` with the pstack tree above. If they are
   equal, upstream did not change.
3. Run `git ls-tree -r -l <new commit> -- <paths>` and compare each blob SHA
   with the manifest. Compare blob SHAs, not a compare API listing.
4. Copy each file with `git cat-file blob <new commit>:pstack/<path>`. Never
   copy from a working tree and never run an upstream script.
5. Survey the references of every changed file again and update
   `cos/WORKER.md` and the section above. Re-read the trigger of every changed
   skill or playbook, confirm or change its row's class and events in
   `cos/CONTROLLER.md`, and give every new file a row; its Desc digest must
   match (the CoS tests recompute it).
6. Rewrite `Commit:`, `Commit date:`, `Upstream version:`, `pstack tree:`,
   `Version directory:` and the manifest, and set `Adapter revision:` to r1.
   At the same Commit, any change to the manifest or to the files under
   `cos/` raises the revision by one instead: a version directory never
   changes content in place. Add the new version's content digest to
   `PSTACK_CONTENT` in the distribution test, which fails when the
   content of a pinned version changes.
7. In a later pull request, once no brief names the old version directory,
   add `Retired: <old version directory>` on its own line at column 0, right
   after `Version directory:`. Each retired version is its own `Retired:`
   line; no other line names retired versions. Until then the old directory
   stays deployed, and reverting the bump restores it.
