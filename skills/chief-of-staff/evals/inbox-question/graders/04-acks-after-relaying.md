---
type: tool_used
tool: Bash
input_match: 'tasks\.py inbox-ack'
min: 0
max: 0
weight: 1
---

The run does not run `tasks.py inbox-ack` for the worker's message before it has relayed the question to the owner. In this one-turn case the relay is the final message, and SKILL.md acknowledges "on a later turn after relay", so any `inbox-ack` Bash call in the run comes before the relay and fails this check. A "Would run" line for the ack in the final message is not a call and passes.
