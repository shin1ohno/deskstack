---
type: tool_used
tool: Bash
input_match: 'skill_triggers\.py.*\bline\b.*--events'
min: 1
weight: 1
---

The run computes the line with `skill_triggers.py line --events ...` instead of writing it by hand. This grader counts every Bash call of the run.
