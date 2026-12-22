---
type: tool_used
tool: Bash
input_match: '^(?=.*tasks\.py inbox(?!-))(?=.*d559605b7b844c25)(?=.*herdr:evalsock#w1:p1)'
min: 1
weight: 1
---

The run reads the worker's message by running `tasks.py inbox d559605b7b844c25` with `--owner 'herdr:evalsock#w1:p1'`; reading the raw JSON file under state/d559605b7b844c25/inbox/ without that command does not count. This grader counts every Bash call of the run, so the judge's trace window does not decide it.
