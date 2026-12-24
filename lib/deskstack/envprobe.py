"""Environment probe (use case 8, principle 35): what this environment offers.

Reads the owner's `DESKSTACK_HOME/config.json` (never committed) and the
connector registry, and writes `DESKSTACK_HOME/env.json`
(contracts/schemas/env.schema.json). Approved models come from config only
(G3); deskstack never guesses them.

config.json keys read here: `connector` (no default: without it no store is
available), `sources` (list of stores, default all; `DESKSTACK_SOURCES` overrides it), `extra_sources` (non-connector
sources such as `minutes` and `team_share`), `approved_models`,
`harness_model` (`DESKSTACK_HARNESS_MODEL` overrides it), `clis`.
"""

from __future__ import annotations

import json
import os
import sys
from functools import lru_cache

from deskstack import clock, contracts, store
from deskstack.connectors import CONFIGURE, STORES, ConnectorUnavailable, harness, open_connector
from deskstack.contracts import REPO_ROOT

EXTRA_SOURCES = ("minutes", "team_share")


def user_config() -> dict:
    """The owner's config.json, or an empty config when there is none."""
    target = store.home() / "config.json"
    if not target.exists():
        return {}
    data = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("config.json must hold an object")
    return data


def connector_config(config: dict | None = None) -> dict:
    """The config passed to open_connector, with DESKSTACK_SOURCES applied. `connector` is None when none is named."""
    config = user_config() if config is None else config
    sources = config.get("sources", list(STORES))
    if os.environ.get("DESKSTACK_SOURCES") is not None:
        sources = [s.strip() for s in os.environ["DESKSTACK_SOURCES"].split(",") if s.strip()]
    return {**config, "connector": config.get("connector") or None, "sources": sources}


@lru_cache(maxsize=None)
def loops_config() -> dict:
    data = json.loads((REPO_ROOT / "config" / "loops.json").read_text(encoding="utf-8"))
    schema = contracts.load_schema("internal")
    errors = contracts.validate(data, schema["$defs"]["loops_config"], root=schema)
    if errors:
        raise contracts.SchemaError(errors)
    return data


def loop_candidates(sources: dict[str, bool]) -> list[dict]:
    """Per loop: candidate or not, the sources it misses, interval, implemented."""
    result = []
    for loop in loops_config()["loops"]:
        missing = [s for s in loop["requires_all"] if not sources.get(s)]
        if loop["requires_any"] and not any(sources.get(s) for s in loop["requires_any"]):
            missing.append("|".join(loop["requires_any"]))
        result.append({"loop": loop["loop"], "candidate": not missing, "missing": missing,
                       "interval_minutes": loop["interval_minutes"],
                       "implemented": loop["implemented"]})
    return result


def _available(store_name: str, conn: dict) -> bool:
    """Whether a run can read this store.

    The harness connector holds records only while a run is open, so here it counts what the connector can
    serve. Each run checks the connection itself when it starts (`not_connected`).
    """
    if conn["connector"] == "harness":
        return store_name in conn["sources"] and any(store_name == served for served, _ in harness.TOOLS.values())
    try:
        open_connector(store_name, conn)
    except ConnectorUnavailable:
        return False
    return True


def probe(config: dict | None = None) -> dict:
    """A fresh env record. Keeps the approval and watch period of the last one."""
    config = user_config() if config is None else config
    conn = connector_config(config)
    if conn["connector"] is None:
        print(f"deskstack: {CONFIGURE}", file=sys.stderr)
    sources = {name: _available(name, conn) for name in STORES}
    for name in EXTRA_SOURCES:
        sources[name] = name in config.get("extra_sources", [])
    env = {
        "v": 1, "probed_at": clock.stamp(), "sources": sources,
        "approved_models": list(config.get("approved_models", [])),
        "harness_model": os.environ.get("DESKSTACK_HARNESS_MODEL")
        or config.get("harness_model", "harness"),
        "clis": list(config.get("clis", [])),
        "loops": loop_candidates(sources),
    }
    previous = read()
    if previous:
        for key in ("approval", "watch_until"):
            if key in previous:
                env[key] = previous[key]
    return env


def read() -> dict | None:
    target = store.home() / "env.json"
    if not target.exists():
        return None
    return json.loads(target.read_text(encoding="utf-8"))


def write(env: dict) -> dict:
    """Validate and replace env.json atomically (a snapshot, not a log)."""
    errors = contracts.validate(env, contracts.load_schema("env"))
    if errors:
        raise contracts.SchemaError(errors)
    target = store.home() / "env.json"
    temp = target.with_suffix(".json.tmp")
    temp.write_text(json.dumps(env, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.chmod(temp, 0o600)
    os.replace(temp, target)
    return env
