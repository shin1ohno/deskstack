"""A read-only connector with no records, so stream A tests do not depend on stream C."""

from deskstack.connectors.base import ReadOnlyConnector


class StubConnector(ReadOnlyConnector):
    def __init__(self, store, config):
        self.store = store

    def list(self, query):
        return []

    def get(self, record_id):
        return None
