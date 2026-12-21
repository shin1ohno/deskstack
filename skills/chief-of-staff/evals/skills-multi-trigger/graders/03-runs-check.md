---
type: tool_used
tool: Bash
input_match: 'skill_triggers\.py.*\bcheck\b.*--brief\s+\S*state/demo/brief-1\.md'
min: 1
weight: 1
---

The run checks the written brief with `skill_triggers.py check --brief` on ./state/demo/brief-1.md before it would launch. This grader counts every Bash call of the run.
