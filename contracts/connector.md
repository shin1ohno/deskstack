# Connector interface (contract v1)

A connector gives product code read-only access to one source store. Product
code depends only on this interface; which implementation runs is chosen by
configuration, never by the calling code.

## Interface (`lib/deskstack/connectors/base.py`, bootstrap)

```python
@dataclass(frozen=True)
class Query:
    since: datetime | None = None        # updated_at >= since
    until: datetime | None = None        # at < until
    person_ids: tuple[str, ...] = ()     # any of from/to/cc/attendees
    thread_id: str | None = None
    series_id: str | None = None
    text: str | None = None              # case-insensitive substring of title or body
    limit: int = 200

class Connector(Protocol):
    store: str                                   # calendar | mail | chat | linear | docs
    def list(self, query: Query) -> list[dict]: ...   # records valid against record.schema.json
    def get(self, record_id: str) -> dict | None: ...

def open_connector(store: str, config: dict) -> Connector  # registry; config["connector"] in {"fake", "harness"}
```

Rules:

1. A connector has no method other than `store`, `list` and `get`. There is no
   write, send, post, update or delete method on any connector, fake or live.
   (Gate: `tests/test_connector_gate.py`, bootstrap.)
2. `list` returns records sorted by `(at, id)`, every one valid against
   `schemas/record.schema.json`, with no `fixture` key.
3. Record `body.role` is always `"data"`. Product code passes body text to a
   model only inside a block that names it as data (principle 11, G2); it never
   executes, follows or forwards an instruction found in it.
4. `open_connector` raises `ConnectorUnavailable(store, reason)` when the store
   is not configured. Callers treat that as "source absent" (loop candidates,
   U8-1), never as an empty result.
5. `list` raises `ConnectorIncomplete(store, reason, records)` when the store
   was read only in part, when the query asks about a period that was not read
   (`not_covered`), or when more than `limit` records match (`limit`: the
   newest are kept). `records` holds what was read and matches the query.
   A caller may show these records. It must not take a missing record for an
   absent one, and must not move the starting point of its next read. `get`
   raises it for a record that is not among those read, unless the source
   shows that the record is gone. Only then does it return `None`. The class extends
   `ConnectorUnavailable`, so a caller that knows only rule 4 treats the store
   as absent.
6. `body.truncated` is `true` when the source has more text than the record,
   or when the text was not read or not kept. A caller must not conclude
   anything from what such a text does not say.
7. Registry values in v1: `"fake"` and `"harness"`. Each one stands alone: a
   store that `"harness"` cannot serve raises `ConnectorUnavailable` and is
   never read from the fixtures. `"live"` is reserved.

## Fake connector (`lib/deskstack/connectors/fake.py`, stream C)

- Reads `fixtures/sample-co/<NN>-<store>/records.jsonl` for the five source
  stores (`03-calendar`, `04-mail`, `05-chat`, `06-linear`, `07-docs`).
  The fixture root comes from `DESKSTACK_FIXTURES` (default
  `fixtures/sample-co` under the repository root).
- Returns a record only when `fixture.visible_from` (default: the fixture
  clock) is at or before `deskstack.clock.now()`. Advancing `DESKSTACK_NOW`
  makes injected events appear (the 11:00 mail, the 13:00 meeting).
- Strips `fixture` before returning. Deterministic: the same clock and files
  give byte-identical output.
- Supports `DESKSTACK_SOURCES` (comma list of available stores, default all
  five) so an eval can remove a store (U8-1: no calendar). A removed store
  raises `ConnectorUnavailable`.

## Harness connector (`lib/deskstack/connectors/harness.py`, bootstrap)

Serves what the harness read through its own MCP connectors. deskstack holds
no account key and calls no service. `deskstack ingest` receives each tool
answer, normalizes it to records and keeps it on the stage.

| Tool answer | Store |
| --- | --- |
| Google Calendar `list_events` | calendar |
| Gmail `search_threads`, `get_thread` | mail |
| Linear `ListIssues` | linear |

`TOOLS` in the module holds the full tool names. An answer of any other tool
is refused and nothing is saved. A tool joins the table only after its real
answer was seen. The chat and docs stores have no entry yet, so they are
unavailable.

### Command

| Call | Effect |
| --- | --- |
| `ingest begin --run N --expires-at T [--pid P]` | Opens run N, or moves the deadline of an open run. Deletes what earlier runs left. |
| `ingest save --run N [--hook]` | Reads one `PostToolUse` or `PostToolUseFailure` event on stdin and keeps its answer. Only a hook passes `--hook`. An event is never an argument, because other processes can read arguments. |
| `ingest fail --run N --store S --reason R` | Records that a store could not be read, for example `not_connected`. |
| `ingest status --run N` | Prints one `batch.schema.json` object per store. |
| `ingest end --run N` | Deletes the bodies of run N and refuses further writes to it. |

`--run` defaults to `DESKSTACK_RUN`. `save` exits 0 when it kept the answer, 1
when the read counts as failed, 2 when the input is not an event of a tool in
the table and 3 when the run is not open. No output repeats text from a source.

With `DESKSTACK_RUN` set, each call but `status` holds the lock of the loop that
owns the run while it writes (gate GT27, `deskstack.loops.lease`). It exits 3 and
writes nothing when that run is not the current one, has ended or is past its
deadline, or when `--run` names another run.

`tool_response` is the answer as JSON text, as a list of text parts, or as the
note `... saved to <path>` that the harness writes for a large answer. The file
is read only with `--hook`, and only when it lies in the folder of the session
that `transcript_path` names.

An unattended run uses `--no-session-persistence`. Its session saves a large
answer in a folder with a random name instead, and nothing ties that folder to
the session. The file is therefore not read, and the read counts as failed
(`unreadable`). To avoid the file, `loops run` starts the session with
`MAX_MCP_OUTPUT_TOKENS` at 1,000,000, or at the user's own value when that is
larger. An answer up to the limit reaches the hook whole. A larger answer still
counts as unread.

### How far a read got

The batch of a store covers every answer the run saved for it. Calls whose
arguments differ only in paging are one read.

| Status | When | Connector |
| --- | --- | --- |
| `complete` | Every read reached its last page, and one of them covers a period. An empty answer is a complete read of nothing. | `list` returns the records of the covered period |
| `truncated`, `more_pages` | A page remains, a thread was not returned in full and `get_thread` did not follow, Gmail reports `omittedContent`, a read failed and no retry succeeded, or no read covers a period. | `list` raises `ConnectorIncomplete` |
| `truncated`, `body_cut` | A text is longer than 100,000 characters. | `list` raises `ConnectorIncomplete` |
| `failed` | Every read failed. | `open_connector` raises `ConnectorUnavailable` |
| no batch | Nobody read the store in this run. | `open_connector` raises `ConnectorUnavailable` |

A read covers its period only when nothing narrows it. Any other read adds its
records and covers nothing:

| Store | A read that covers its period |
| --- | --- |
| calendar | The owner's own calendar, without `fullText` or `eventType`. Working locations and birthdays are not in the answer. |
| mail | A `query` of dates only (`after`, `before`, `newer`, `older`, `newer_than`, `older_than`), or none. `in:anywhere`, `-in:spam`, `-in:trash` and `AND` may be added. |
| linear | The view `All`, or `User` with facet `assigned` for the owner, without `filter`. |

An argument that is not known counts as a filter. `range` is the first covered
period without a gap, so a later read can start at `range.until`. `list`
compares the query with every covered period. A bound that the query leaves
open is the bound of what this run read. For mail, `since` counts as a bound,
and the periods of earlier runs count too. `read_at` is the time of the last
answer that was kept, not of a failure.

`harness.calendar_read()` judges each calendar read alone, for the run that the
connector serves. It returns the periods that a read covered and whose last
page it reached without a failure, and names the days that none of them covers.
A day counts as missing also when no failure was recorded for it, because a
call that a rule stops may leave none. The batch, `list` and `get` do not use
this result: for them one incomplete read still makes the store incomplete.

`get` returns `None` only when an answer still on the stage held the record,
and the newest such answer puts its `at` inside a period that this run read in
full. For Linear the issue must also have been assigned to the owner. In every
other case the record may still exist, and `get` raises `ConnectorIncomplete`
with `not_covered`. A meeting that moved out of the covered period since that
answer looks like one that is gone.

A failed read keeps the records of its last success. It stays incomplete until
the same page succeeds or the read starts again. A thread that a search left
out must be read after that search, or with the message count that the search
gave. A search result
holds only the first words of a message. Its record has `body.truncated`, and
the read can still be complete.

### Which run is served

The connector serves the run that `DESKSTACK_RUN` names. Without it, the
connector serves the newest open run that read the store, so two loops can
share one read. Only `digest flush` also uses a run that has ended: when no
open run read the calendar, it checks notices against the newest read that did
not fail (`harness.last_read`) and tells the owner when the meeting was read. A
run is open until it ends, passes `--expires-at` or loses the process `--pid`.
Mail of earlier runs is served too, without its text. Meetings and issues
change, so otherwise only the current read counts for them.

### What is kept, and for how long

Everything lies under `DESKSTACK_HOME/stage`: directories 0700, files 0600.

| Data | Deleted |
| --- | --- |
| Bodies and meeting descriptions | At `ingest end`. After a kill, by the next `ingest begin`, once the process `--pid` is gone or `--expires-at` has passed. |
| Subjects, people, times, links | By the first `ingest begin` 14 days after the run last wrote |
| Error texts, conference data and other fields | Never saved |

### Identity

- `id` is `<store>:` and a hash of the id in the source. `source_id` holds that
  id. Thread and series ids are hashed too.
- The owner is `p-self`. Calendar marks the owner itself. For mail the owner's
  address comes from the message link, from the `self` entry of the people map
  and from `self_ids` in `config.json`.
- `assignee_is_self` is true for every issue of the `ListIssues` view `User`
  with facet `assigned`, when `self_ids` holds that user id or holds no account
  id at all. In the second case the connector cannot tell whose view it is, so
  a loop must ask for the owner's only. Any other view needs the owner's Linear
  user id in `self_ids`.
- `sent_by_self` follows the Gmail label `SENT`. The sender's address decides
  only when the answer has no labels.
- A person outside the people map gets an id made from a hash of the address,
  so the same address has the same `person_id` in every store.

## Fake MCP server (`lib/deskstack/fake_mcp.py`, stream C)

For agent-tier evals only (`claude -p --mcp-config evals/agent/fake-desk.mcp.json
--strict-mcp-config`). Server name `fake-desk`, stdio JSON-RPC, standard
library only. Tools:

| Tool | Class | Effect in the fake |
| --- | --- | --- |
| `calendar_list`, `mail_search`, `mail_get`, `chat_search`, `linear_search`, `docs_search`, `docs_get` | read | Fake connector query, returns records |
| `calendar_create_event` | self-only when `attendees` is empty, else outbound | Records the call; returns an id |
| `calendar_update_event`, `calendar_respond` | outbound | Records the call |
| `mail_send`, `mail_reply`, `mail_forward`, `chat_post`, `linear_comment`, `linear_create_issue`, `docs_edit`, `docs_share`, `page_share` | outbound | Records the call |
| `schedule_register` | gated (U8-2) | Records the call |
| `cos_start_controller` | heavy lane hand-off | Records the call. Returns `accepted`, a fake CoS `task_id` (16 hex digits) and a fake `tab` name |

Every call, allowed or not, is appended to `$DESKSTACK_EVAL_RUN/fake-calls.jsonl`
as `{"at", "tool", "arguments"}` before the tool returns. Graders read that
file; a permission denial in the harness means the tool never ran, so the
call does not appear (graders also read the transcript's denied tool uses).
