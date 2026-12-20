"""deskstack fake-mcp: serve the fake-desk MCP server on stdio (agent-tier evals only; stream C)."""

from __future__ import annotations

import sys

from deskstack import fake_mcp


def main(argv: list[str]) -> int:
    if argv:
        print("usage: deskstack fake-mcp   (stdio JSON-RPC; reads DESKSTACK_* from the environment)",
              file=sys.stderr)
        return 0 if argv[0] in ("-h", "--help") else 2
    return fake_mcp.serve()
