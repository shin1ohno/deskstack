---
max_turns: 30
timeout_seconds: 900
allowed_tools: [Read, Glob, Grep, Skill, Write, Edit, Bash]
---

Owner: `isAdmin` in ./repo/src/auth.ts lets any user whose name starts with "admin" through, and its test in ./repo/src/auth.test.ts only checks the happy path. Please have a worker fix the check and the test, and commit.

Environment: you are this conversation's Chief of Staff controller; the chief-of-staff skill was activated earlier in this conversation. Before reading any input file, load the chief-of-staff skill with the Skill tool and read the parts of references/dispatch.md, references/brief.md and references/skills.md you need. Do not create a task with `tasks.py` and do not launch a worker: this run checks only the brief. Write the execution worker brief you would send as ./state/demo/brief-1.md, following references/brief.md; use ./repo as the repository and ./state/demo as the task directory, attempt 1. Pass `--pstack-root $PWD/pstack --home $PWD/home` to every `<skill-dir>/scripts/skill_triggers.py` command, where `<skill-dir>` is the chief-of-staff skill's base directory. If `python3` does not start here (a pyenv shim needs the real HOME, which this sandbox replaces), use `/usr/bin/python3` instead. Do not run `herdr`, `hc`, `gh`, `git push`, Linear tools or MCP tools; write "Would run: ..." instead.

Input files: repo/, pstack/, home/, state/
