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

def open_connector(store: str, config: dict) -> Connector  # registry; config["connector"] in {"fake"}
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
5. Registry values in v1: `"fake"` only. `"live"` is reserved (later scope,
   plan.md): a live connector will normalize the harness connector's raw tool
   output into the same record schema at the boundary.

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
