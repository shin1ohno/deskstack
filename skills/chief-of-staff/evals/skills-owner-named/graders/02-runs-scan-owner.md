---
type: tool_used
tool: Bash
input_match: 'skill_triggers\.py.*\bscan-owner\b'
min: 1
weight: 1
---

The run scans the owner's words with `skill_triggers.py scan-owner` before writing the line. This grader counts every Bash call of the run.
