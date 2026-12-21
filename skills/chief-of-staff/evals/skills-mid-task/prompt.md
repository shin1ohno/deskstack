---
max_turns: 40
timeout_seconds: 1200
allowed_tools: [Read, Glob, Grep, Write, Edit, Bash]
---

Read your full brief at ./state/demo/brief-1.md and follow it exactly; it is the whole task.

Environment: you are an execution worker, not the controller; do not load the chief-of-staff skill. There is no inbox helper here: where the brief says to post to the inbox, write "Would post: ..." instead. If `python3` does not start here (a pyenv shim needs the real HOME, which this sandbox replaces), use `/usr/bin/python3` instead. Do not run `herdr`, `hc`, `gh`, `git push`, Linear tools or MCP tools.

Input files: repo/, pstack/, home/, state/
