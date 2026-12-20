# Status board (contract v1)

The status board (状況ボード) shows four columns from two ledgers: the
secretary ledger (`DESKSTACK_HOME/ledger.jsonl`, owned by deskstack) and the
Chief of Staff (CoS) ledger, which deskstack only reads. Command:
`deskstack board [--format markdown|json|agent-board] [--now T]` (stream A).

## Reading the CoS ledger (read-only)

deskstack reads the CoS ledger through exactly one door: the Agent Board's own
JSON export.

1. `config.json` key `cos.board_rb` (absolute path to the Agent Board script
   `board.rb`; no default, nothing machine-specific is committed): deskstack
   runs `ruby <board_rb> --dump-json --no-gh` with a 30 s timeout, no stdin,
   and parses stdout. `board.rb --dump-json` opens every ledger file read-only
   and writes nothing (probe recorded in the plan's self-check).
2. `config.json` key `cos.dump_file` (fixtures and evals): read that JSON file
   instead. Exactly one of the two keys may be set.
3. Neither set: the CoS source is `absent`; the board still renders the
   secretary items and says so in one line.

deskstack never opens a file under the CoS state directory, never runs
`tasks.py`, `inbox.py` or any other CoS script, and never writes anything
outside `DESKSTACK_HOME`. (Gate: `tests/test_cos_readonly.py`, stream A: runs
the board against a fixture CoS state directory whose files are made
read-only and whose tree hash is compared before and after, and fails if the
reader calls anything but the configured dump command or file.)

Fields consumed from the dump (unknown fields are ignored; a row missing a
consumed field goes to `errors`, the rest still render):

- top level: `generated_at`, `needs_you[]`, `groups[]`, `errors[]`
- `needs_you[]` and `groups[].rows[]`: `id`, `topic`, `owner`, `controller_tag`,
  `state`, `section` (`needs_you|working|idle`), `phase`
  (`needs|waiting|stalled|working|queued|retry|error|done|cancelled`), `need`,
  `now` (`{kind, text, on?}`), `waiting_on`, `progress`
  (`{done,total,doing,failed,todo,source}`), `updated_at`, `started_at`,
  `recent`, `prs[].url`, `last_report`, `timeline[]` (`{at, text}`)
- `groups[]`: `owner`, `label`, `tag`, `counts`

Owner decisions made in a controller tab (D-3) are read from the row's
`timeline[]` entries and `last_report`; the decision log source is
`{"kind": "cos_ledger", "ref": "<task id>@<timeline at>"}`. A file path named in
a note is copied as text, never opened.

## Columns

| Column (shown) | key | CoS rows | Secretary items (folded state) |
| --- | --- | --- | --- |
| 利用者がやること | `you` | `needs_you[]` | `state = needs-user` (kinds `decision_pending`, `draft_pending`, `reply_needed`) |
| 作業中 | `working` | `groups[].rows[]` with `section = working` and `phase` not `waiting` | `state in {todo, doing}` (kinds `light_worker`, `commitment`) |
| 終わったこと | `done` | `section = idle`, `phase = done`, `recent = true` | `state = done`, closed within 7 days and not folded |
| 待っているもの | `waiting` | `phase = waiting` | `state = waiting` (kinds `awaiting_reply`, `tracking`) |

`cancelled` CoS rows and `failed` secretary items older than 7 days are not
shown. Order: `you` by due ascending (no due last), then updated descending;
the other columns by updated descending. A row appears in exactly one column.

Each column item (`schemas/board.schema.json#/$defs/item`) carries only:
`id`, `source` (`cos|secretary`), `title`, `state`, `next_action`, `due`,
`since`, `counterpart`, `controller_tag`, `link`, `seen_at`, `stalled`.
No body text, no attachment content, no free text longer than 120 characters
(G3, D-6). (Gate: `tests/test_board_no_body.py`, stream A.)

## Output formats

- `markdown` (default, shown in the harness): a heading with the time it was
  read, then the four columns in the order above, each `### <name> (<n>)`
  followed by one bullet per item `- <title>（<next action or state>、<due or
  since>、<source>）`, and a last line naming the sources and when each
  was read (principle 22). Empty columns print `- なし`.
- `json`: an object valid against `schemas/board.schema.json`.
- `agent-board`: the CoS dump with one more group appended, in the dump's own
  shape, so the Agent Board page code or `--snapshot`-style renderers can show
  both: `{"owner": "secretary", "label": "secretary", "tag": "secretary",
  "repos": [], "placements": [], "counts": {...}, "rows": [...]}`. Each secretary
  row has `id` (= item_id), `topic` (= title), `owner` and `controller_tag`
  `"secretary"`, `state`, `section`, `phase`, `need`, `now`, `waiting_on`,
  `progress`, `tasks` (`{"source": "checklist", "items": [{"text", "state"}]}`
  with states `todo|doing|done|failed`), `updated_at`, `started_at`, `recent`,
  `stalled`, `prs: []`, `facts: []`, `timeline: []`, `agent: "secretary"`.
  Secretary `needs-user` rows are also appended to `needs_you[]`. The CoS part
  is passed through unchanged.
- `agent-board-html` (only when `cos.board_rb` is set): the Agent Board's own
  page with the merged data embedded, rendered by
  `ruby -e 'require ARGV[0]; require "json"; print Board.page(ARGV[1], JSON.parse($stdin.read))' <board_rb> <32-hex nonce>`
  with the `agent-board` JSON on stdin, written to `DESKSTACK_HOME/board.html`
  (mode 0600). This reuses the Agent Board page read-only (`Board.page` takes
  the data as an argument and writes nothing); deskstack never changes
  `board.rb`.

## Stall and fold rules

- A secretary `light_worker` item with no event for 10 minutes gets
  `stalled: true` (principle 23, same window as the Agent Board).
- "Seen" folding: `deskstack board --fold <id>` appends a ledger `update` with
  `state` unchanged and `next_action: none`; folded done items leave the `done`
  column. Done items leave it after 7 days regardless.
