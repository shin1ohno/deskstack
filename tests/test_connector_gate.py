"""GT05: connectors are read-only (store, list, get only)."""

import os
import unittest
from unittest import mock

from tests import REPO_ROOT  # noqa: F401
from deskstack import connectors
from deskstack.connectors.base import PUBLIC_METHODS, ReadOnlyConnector


class ConnectorGateTest(unittest.TestCase):
    def test_a_write_method_is_refused_at_class_creation(self):
        with self.assertRaises(TypeError):
            class Leaky(ReadOnlyConnector):  # noqa: F841
                def send(self, record):
                    return record

    def test_a_read_only_connector_is_accepted(self):
        class Reader(ReadOnlyConnector):
            store = "mail"

            def list(self, query):
                return []

            def get(self, record_id):
                return None

        self.assertEqual(Reader().list(connectors.Query()), [])

    def test_registered_connectors_expose_only_list_and_get(self):
        for kind in connectors.REGISTRY:
            try:
                cls = connectors.load_class(kind)
            except ImportError:
                continue  # stream C has not merged the fake connector yet
            public = {n for n in dir(cls) if not n.startswith("_") and callable(getattr(cls, n))}
            self.assertEqual(public, set(PUBLIC_METHODS), kind)

    def test_unconfigured_store_is_unavailable_not_empty(self):
        with self.assertRaises(connectors.ConnectorUnavailable) as caught:
            connectors.open_connector("calendar", {"sources": ["mail", "linear", "docs"]})
        self.assertEqual(caught.exception.store, "calendar")

    def test_live_connector_is_not_available_in_v1(self):
        with self.assertRaises(connectors.ConnectorUnavailable):
            connectors.open_connector("mail", {"connector": "live"})


if __name__ == "__main__":
    unittest.main()
