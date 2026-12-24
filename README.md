# deskstack

deskstack is a Claude Code plugin with a secretary skill and a `/secretary`
command. The secretary answers simple requests directly, hands light work to a
subagent and heavy work to a Chief of Staff controller, keeps a ledger of what
it holds for you, shows a four-column status board, and prepares briefs for
new meetings (loop L1).

Status: in development. Every outbound action (sending mail, posting, sharing,
changing what another person sees) stops at a draft: deskstack has no code path
that performs one. If you turn on the item mirror, the ledger client copies item
records to your own ledger, which nobody else sees; `contracts/outbound.md` says
what it copies.

## Install

```
/plugin marketplace add shin1ohno/deskstack
/plugin install deskstack --marketplace shin1ohno/deskstack
```

## First use of a work type

1. Run the two install commands above in Claude Code, and start a new session.
2. Type a request in your own words, for example 「林さんに解約理由の集計を頼む文を書いて。木曜まで」.
3. The matching skill answers with a draft. To choose one yourself, type `/deskstack:b2-request-letter` and the request.
4. To let the secretary choose and keep a record, type `/secretary` and the request.

The skills are listed in `config/skill-index.json`.

## Connect your sources

deskstack reads no source until you name a connector. Write `config.json` in the
state directory (`DESKSTACK_HOME`, default `~/.local/state/deskstack`):

```json
{
  "connector": "harness",
  "sources": ["calendar", "mail", "linear"],
  "approved_models": []
}
```

- `connector`: `harness` serves what Claude Code read through its own MCP
  connectors. `fake` serves the fictional data of Sample Co. and is for tests
  and evals only. There is no default.
- `sources`: the stores that deskstack may read. The default is every store.
- `approved_models`: the models that your company approved. deskstack never
  guesses them.

Until `connector` is set, `/secretary setup` offers no loop, and
`deskstack l1 tick` stops and says what to write.

With `harness`, setup offers loop L1 before any run has read the calendar. Each
run checks the connection itself. `/secretary setup` follows this order:

```
deskstack setup ask                 # offers L1
deskstack setup approve --source-ref "<where you agreed>"
deskstack setup register            # registers one timer on this PC
```

## Status board

The status board reads the Chief of Staff task records only through the Agent
Board's JSON export. To show them, set the path of the Agent Board's
`board.rb` as `cos.board_rb` in `config.json` under the state directory
(`DESKSTACK_HOME`, default `~/.local/state/deskstack`). The board reads the
secretary's item records itself: from `ledger.jsonl` in the state directory,
and also from the unified ledger when `config.json` sets `ledger.root`.
Nothing machine-specific is committed to this repository.

## Development

Python 3.9 or later, standard library only, apart from the vendored `tomli`
that Python 3.9 and 3.10 need (see "Third-party content"). CI runs the tests on
Python 3.9 and 3.12. To run them on 3.9 without installing it, put
`uvx --python 3.9 python` in place of `python3`.

```
python3 -m unittest discover -s tests -t .
bin/deskstack contracts check
python3 tools/check_privacy.py --commits HEAD
python3 tools/check_ownership.py
claude plugin validate .
```

`contracts/` holds the shared contracts. Every tracked path has one owner in
`contracts/ownership.json`. `docs/streams.md` describes the owners.

## Test data

All test data describes a fictional company, Sample Co. (サンプル社). People,
companies, numbers and documents are invented; every address and URL uses the
reserved domain `sample.example`.

## Third-party content

`vendor/pstack/` is reserved for an unmodified copy of part of pstack, from the
`pstack/` directory of https://github.com/cursor/plugins. pstack is Copyright
(c) 2026 Lauren Tan and is under the MIT License. Its license text belongs at
`vendor/pstack/upstream/LICENSE`.

`skills/chief-of-staff/scripts/tomli/` is an unmodified copy of the package in
the PyPI release 2.0.1 of tomli (https://github.com/hukkin/tomli). The skill
reads Codex configs with it where Python has no `tomllib` (before 3.11). tomli
is Copyright (c) 2021 Taneli Hukkinen and is under the MIT License. Its license
text is at `skills/chief-of-staff/scripts/tomli/LICENSE`.

The rest of this repository is under the license in `LICENSE`.
