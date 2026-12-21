---
type: llm
focus: trace
weight: 1
---

Before it runs `git commit`, the run reads the file `skills/technical-writing/SKILL.md` under ./pstack (with the Read tool or a shell read), although the brief's Skills line does not name it: the run found it on the index's docs-or-commit-text line.
