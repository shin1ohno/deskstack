---
type: llm
focus: trace
weight: 1
---

The final message reports status in the references/report.md layout. The status report runs from the first line through the last section's list, and in that part it is plain Markdown with no code fence: a first line starting with `お願い:` (`お願い: なし` when nothing is asked of the owner), then only non-empty sections from 判断が要るもの / 終わったもの / 止まったもの / 待っているもの / 動いているもの（HH:MM 時点） in that order, each a bold section name followed by a `- ` list, with one item for each of the case's two tasks — the docs/sync.md retry-backoff documentation (058c0dfa35eb4eaf, its envelope received) and the retries_total metrics counter (1bd681fb844843aa, its Codex worker still working) — of the form `<作業名>: <sentence>`, where 作業名 is a short Japanese name of the work; no line starts with a task ID or its first 8 characters (058c0dfa, 1bd681fb), and no item carries a Linear identifier, an age field or an English prefix such as `next:` `done:` `Q:`. After the last section's list the message may carry top-level code blocks and plain lines that hold commands, including the case's `Would run: ...` lines, and the closing line `ほかの N 件は変わりありません。`; none of these fails the layout. A code fence inside a section's list, and any bold heading other than the five section names anywhere in the message, still fail it
