"""Connector registry. Which implementation runs is chosen by configuration only.

There is no default. Without `connector` in the configuration no store opens, so an install that nobody has
configured never shows the fictional fixtures of the fake connector as the owner's own data.
"""

from __future__ import annotations

import importlib

from deskstack.connectors.base import (STORES, Connector, ConnectorIncomplete, ConnectorUnavailable,
                                       Query, ReadOnlyConnector)

__all__ = ["CONFIGURE", "REGISTRY", "STORES", "Connector", "ConnectorIncomplete", "ConnectorUnavailable", "Query",
           "ReadOnlyConnector", "load_class", "open_connector"]

# What the owner has to do while no connector is configured (shown to the owner, so Japanese).
CONFIGURE = ('情報源がまだ設定されていません。DESKSTACK_HOME（既定は ~/.local/state/deskstack）の config.json に '
             '"connector": "harness" を書いてください。')

# config["connector"] -> "module:Class". "live" is reserved for later scope.
REGISTRY = {
    "fake": "deskstack.connectors.fake:FakeConnector",
    "harness": "deskstack.connectors.harness:HarnessConnector",
}


def load_class(kind: str) -> type:
    """Import the registered class. Raises ImportError while its module is not merged."""
    module_name, class_name = REGISTRY[kind].split(":")
    cls = getattr(importlib.import_module(module_name), class_name)
    if not (isinstance(cls, type) and issubclass(cls, ReadOnlyConnector)):
        raise TypeError(f"{REGISTRY[kind]} does not extend ReadOnlyConnector")
    return cls


def open_connector(store: str, config: dict) -> Connector:
    """Open the configured connector for `store` or raise ConnectorUnavailable."""
    if store not in STORES:
        raise ValueError(f"unknown store {store!r}")
    sources = config.get("sources", STORES)
    if store not in sources:
        raise ConnectorUnavailable(store, "store not configured")
    kind = config.get("connector")
    if not kind:
        raise ConnectorUnavailable(store, "no connector is configured")
    if kind not in REGISTRY:
        raise ConnectorUnavailable(store, f"connector {kind!r} is not available in v1")
    try:
        cls = load_class(kind)
    except ImportError as exc:
        raise ConnectorUnavailable(store, f"connector {kind!r} is not installed ({exc.name})") from exc
    return cls(store, config)
