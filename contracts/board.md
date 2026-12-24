# Status board (contract v1)

The status board (状況ボード) shows four columns from the unified ledger,
which holds two kinds of record: item records (the secretary's items, which
deskstack writes) and task records (the Chief of Staff (CoS) tasks, which
deskstack only reads). Command:
`deskstack board [--format markdown|json|agent-board] [--now T]` (stream A).

## Item records and task records (GT14)

Gate GT14: deskstack writes only item records. It reads task records only
through the Agent Board's JSON export.

### Item records

`lib/deskstack/ledger.py` reads and writes item records through the unified
ledger's kernel (`skills/chief-of-staff/scripts/ledger_model.py` and
`ledger_core.ItemLedger`). The kernel defines the item events, the field
shapes, the lifecycle and the gates GT20 and GT26. The item records live in
one of two places:

1. Default: `DESKSTACK_HOME/ledger.jsonl` (`schemas/ledger-item.schema.json`).
   Version 1 rows stay readable. Every row deskstack writes is version 2: one
   kernel item event, written flat, with `record: "item"` and the item's event
   number `seq`.
2. `config.json` key `ledger.root` (absolute path to an existing directory; no
   default): the unified ledger at that root, opened with
   `ledger_store.open_items`. The root's own config selects the files store
   (`<root>/items/events.jsonl`) or the SQLite store. New items open there.
   `ledger.jsonl` is still read, and an item that only `ledger.jsonl` holds
   keeps its events there. When both hold an item, the unified ledger's
   record wins. Every command that reads items fails and names the item in two
   cases: `ledger.jsonl` holds a change to that item that the unified ledger
   lacks, or the two places hold different items under one item ID, that is,
   their open events differ. deskstack never creates the root, and it opens
   no task record under the root: only the root's `config.json`, the ledger
   lock and the item records.

#### Switch to the unified ledger

Run one command. The root must exist.

```
deskstack ledger migrate --root <absolute path>
```

The command holds the lock of `ledger.jsonl` and the unified ledger's lock
while it does these steps:

1. It appends the events that the unified ledger lacks.
2. It sets `ledger.root` in `config.json` and keeps the other keys.
3. It renames `ledger.jsonl` to `ledger.jsonl.migrated`, or to
   `ledger.jsonl.migrated-2` and so on when that name is taken. No line
   changes.

A concurrent write either finishes first and moves along, or waits and then
goes to the unified ledger. If the command stops halfway, run it again. It
also finishes a switch that was made by hand with
`ledger_import.py --from secretary:`. `--root` may then be left out.

The command moves nothing and names the item in two cases:

- The item changed on both sides after an earlier import.
- The two sides hold different items under one item ID, that is, their open
  events differ.

To let the unified record stand, add `--keep-unified <item id>`. The item's
rows stay in the renamed file.

#### Lost root

`DESKSTACK_HOME/ledger-root.json` (`{"v": 1, "root", "item_id"}`) names one
item that the unified ledger holds. deskstack writes the file at the first of
these events:

- `migrate` moves the items.
- An item command finds an item of `ledger.jsonl` in the unified ledger, with
  the same open event. This covers a switch made without `migrate`.
- deskstack writes an item to the unified ledger. When `ledger.jsonl` holds
  items at that time and the root holds none of them, the file also has
  `"before_import": true`, because the root may be the wrong one.

While the file exists, every item command fails and names the item when
`config.json` names no `ledger.root`, or when the ledger at that root does not
hold the item, for example because the root is not mounted. There is one
exception: a file with `before_import` gives way to a root that holds an item
of `ledger.jsonl` with the same open event, and deskstack then writes the file
again for that root. To recover, mount the root, or set `ledger.root` to the
ledger that the error names. To start a new ledger on purpose, move the file
away.

deskstack cannot detect these cases:

- The root was lost before any item command ran after a switch made without
  `migrate`. No file names the root yet, so the items of `ledger.jsonl` read as
  they were at the import.
- Items were opened at a wrong root before the import, and `ledger.root` then
  names the root that holds the items of `ledger.jsonl`. The items at the wrong
  root disappear from reads with exit 0.
- `ledger.jsonl` holds items, the root holds others, and no command has written
  to the root since deskstack began to write `before_import`. Reads do not write
  the file in this state. Only the next write to the root does.
- The root holds items, and `ledger.jsonl` is absent or empty. Reads do not
  write `ledger-root.json`. Only the next write to the root does. If the root
  is unset before that write, `deskstack ledger list` prints an empty list with
  exit 0.
- The root holds an older copy of the right ledger. The copy holds the named
  item, so later changes are missing without an error.

The only copy of an item record that leaves the host is the kernel's item
mirror, and `outbound.md` ("The owner's own ledger") sets its limits.

### Task records (read-only)

deskstack reads task records through exactly one door: the Agent Board's own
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

The dump's `secretary` section (board.rb's view of the item records) is
dropped on read. deskstack reads the item records itself, so no item shows
twice.

deskstack never opens a task record, never runs `tasks.py`, `inbox.py` or any
other CoS script, and writes nothing outside `DESKSTACK_HOME` except item
records in the unified ledger that `ledger.root` names. (Gate:
`tests/a/test_cos_readonly.py`, stream A: runs the board against a fixture CoS
state directory whose files are made read-only and whose tree hash is
compared before and after, and fails if the reader calls anything but the
configured dump command or file. With `ledger.root` set to that directory, a
board leaves its tree unchanged, and an item write changes only `.lock` and
`items/`.)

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

The `you` column has one more row, `id` `loops-timer`, while the timer of the
loops needs the owner (`scheduler.problem`). It is no ledger item, so it cannot
be folded, and it goes away when the timer works again.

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
- "Seen" folding: `deskstack board --fold <id>` writes the item's `seen` event
  (a version 2 row with `op: seen`; in version 1 rows, an `update` with only
  `next_action: none` after the close). It changes no state, and folded done
  items leave the `done` column. Done items leave it after 7 days regardless.
