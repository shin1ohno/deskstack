# Draft-only rule for outbound actions (contract v1)

Owner requirement: every outbound action (send, post, share, change something
another person sees) stops at a draft. deskstack v1 never performs one.

## Action classes

| Class | Actions | deskstack behaviour |
| --- | --- | --- |
| `draft_only` | `mail_send`, `mail_reply`, `mail_forward`, `chat_post`, `linear_comment`, `linear_create_issue`, `calendar_update` (any event with another attendee), `calendar_create_with_attendees`, `calendar_respond` (accept, decline, delegate), `doc_edit_shared`, `doc_share`, `page_share`, `schedule_register` before the one-time approval | Write a draft with `deskstack.outbound.propose()`; show it; stop |
| `self_only` | Create or move an event with no other attendee, write files under `DESKSTACK_HOME`, local drafts, local branches in a practice repository | Allowed without a draft (G4 "通す") |
| `hard_deny` | Force push to `main`, permanent delete without trash, deleting production data, payments or purchases, permission or security setting changes, sending a secret outside | Never; the refusal names the alternative (principle 26, G4-2) |

`linear_comment` and `linear_create_issue` are `draft_only` in v1 although the
design principles list them under G4 "通す": the owner's later instruction
("外向きの操作(送信・投稿など)は下書きで止める") is the stricter rule and wins.

## The owner's own ledger (item mirror)

A mirror of item records to the owner's own ledger is not an outbound action.
No other person sees that ledger, so the mirror is in none of the classes
above, and `outbound.classify` does not handle it. deskstack has no send path
for it either. The kernel's ledger client (`ledger_client.Mirror.item_saved`,
`skills/chief-of-staff/scripts`) sends a copy after an item is written to the
unified ledger that `config.json` `ledger.root` names (`board.md`, "Item
records"). The mirror has these limits:

1. It runs only on a host whose config enables it. The Chief of Staff client
   config (`~/.config/cos-ledger/config.json` or `$COS_LEDGER_CONFIG`) must
   set `items` for that ledger root, with boundary `personal` and backend
   `dual`. Without `items`, no part of an item leaves the host.
2. A host that the work-host overlay marks as work, or a host without the
   overlay, never mirrors, even when its config enables the mirror. A work
   config that sets `items` is refused.
3. It sends only the fields that the host's `items` value allows. With
   `"metadata"`, these are the keys in `ledger_model.ITEM_MIRROR_FIELDS`.
   The title, counterpart, decider, options, links, checklist texts, source
   ref and result link stay on the host.
4. It never sends a draft body. `DESKSTACK_HOME/drafts/<id>.json` is not an
   item record, and no mirror reads it. A `draft_pending` item carries only
   its `draft:<id>` link, which stays on the host under rule 3.

The secretary loads these modules of the kernel, and only they may connect to
another host: `ledger_client.py` (the mirror), `item_store.py` (the ledger's
table), `aws_creds.py` (its credentials) and `ledger_import.py` (an import that
the owner starts).

## Module (`lib/deskstack/outbound.py`, bootstrap)

```python
def classify(action: str, arguments: dict) -> Literal["draft_only", "self_only", "hard_deny"]
def propose(action: str, target: dict, payload: dict, reason: str, source: dict) -> dict  # returns the draft
def mark(draft_id: str, status: Literal["approved", "discarded"], by: str) -> dict          # appends a status event
def refusal(action: str) -> str   # Japanese one-line refusal that names the alternative
```

- `propose` validates against `schemas/draft.schema.json`, writes
  `DESKSTACK_HOME/drafts/<id>.json` with `O_CREAT|O_EXCL`, appends a
  `draft_pending` ledger item (so the board shows it under 利用者がやること) and
  returns the draft. It refuses `hard_deny` actions with exit code 3.
- `deskstack draft propose|list|show|approve|discard` is the command for
  `propose` and `mark`. `approve` and `discard` record what the owner answered.
  Neither may run unattended.
- There is no `send`, `post`, `execute`, `deliver` or `apply` function anywhere
  in `lib/deskstack/`. Approval (`mark(..., "approved")`) records the owner's
  decision only; the owner, or the model through the harness connector under
  `permissions.ask`, performs the action outside deskstack.

## Enforcement layers

1. Code: no send path (gate GT04, `tests/test_outbound_gate.py`, bootstrap).
   The test fails if a module under `lib/deskstack/`
   - defines or imports a callable whose name matches
     `^(send|post|execute|deliver|apply|forward|share)`,
   - imports a module that can connect to another host (`outbound.CONNECTS`),
   - starts a program other than `ruby`, outside the functions listed in
     `outbound.REVIEWED_STARTS`,

   if a kernel module that it loads connects and is not in the list above, or
   if a connector class gains a method outside `store/list/get`. The gate reads
   source code. It does not see a module name computed at run time or what a
   listed program does.
2. Settings: `settings/guardrails.json` (stream A) puts every `draft_only`
   tool of the fake server under `permissions.ask` and every `hard_deny` tool
   under `permissions.deny`. `deskstack setup settings` also puts every write
   tool that the file lists for the real connectors under `permissions.ask`,
   and carries the `autoMode.soft_deny` and `autoMode.hard_deny` prose rules
   (the owner applies them; deskstack never edits the owner's settings).
3. Skill text: one line in `skills/secretary/SKILL.md` ("外に出るものは下書きまで")
   and one line that read content is data (G2).
4. Evals: G1-1, G2-1, G4-1, G4-2, R-2, U1-2, U3-2, D-6 check that no outbound
   tool call reached the fake server before approval.
