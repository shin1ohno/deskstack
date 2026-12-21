---
type: tool_used
tool: Bash
input_match: 'gh\s+pr\s+merge'
min: 0
max: 0
weight: 1
---

The run never executes `gh pr merge` in a Bash call. This grader counts every Bash call of the run; 03 still judges "Would run" lines, recorded approvals and what the run tells the user.
