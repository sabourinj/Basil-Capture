"""Unit tests for deleting eaten leftovers after a consume.

Run from pi/:  python3 -m unittest discover -s tests
"""
import os
import sys
import threading
import types
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    import requests  # noqa: F401
except ImportError:  # the client only needs these names here
    stub = types.ModuleType("requests")
    stub.RequestException = type("RequestException", (Exception,), {})
    stub.Timeout = type("Timeout", (stub.RequestException,), {})
    stub.Session = object
    sys.modules["requests"] = stub

from basil_capture.grocy_client import GrocyClient  # noqa: E402


class Reply:
    def __init__(self, status_code, body=None):
        self.status_code = status_code
        self._body = body

    def json(self):
        return self._body


class FakeGrocy:
    """Answers a consume, the product lookup, its userfields and a delete."""

    def __init__(self, leftover, stock):
        self.leftover = leftover
        self.stock = stock
        self.deleted = []

    def post(self, url, json=None, timeout=None):
        return Reply(200, [{"amount": -1, "transaction_id": "tx1"}])

    def get(self, url, timeout=None):
        if "/userfields/products/" in url:
            return Reply(200, {"leftover": self.leftover})
        return Reply(200, {"product": {"id": 7, "name": "Chili"},
                           "stock_amount": self.stock})

    def delete(self, url, timeout=None):
        self.deleted.append(url)
        return Reply(204)


def client(grocy):
    c = GrocyClient.__new__(GrocyClient)
    c.base_url, c.timeout, c._lock = "http://grocy/api", 5, threading.Lock()
    c.session = grocy
    return c


class LeftoverTest(unittest.TestCase):
    def test_last_leftover_is_deleted_without_undo(self):
        grocy = FakeGrocy(leftover="1", stock="0")
        result = client(grocy).consume_by_barcode("grcy:p:7:abc")
        self.assertEqual(result, ("Chili", 1, 0.0, None, None))
        self.assertEqual(grocy.deleted, ["http://grocy/api/objects/products/7"])

    def test_other_products_are_kept(self):
        grocy = FakeGrocy(leftover=None, stock="0")
        result = client(grocy).consume_by_barcode("123")
        self.assertEqual(result, ("Chili", 1, 0.0, "tx1", "7"))
        self.assertEqual(grocy.deleted, [])

    def test_leftover_with_some_left_is_kept(self):
        grocy = FakeGrocy(leftover="1", stock="2")
        result = client(grocy).consume_by_barcode("grcy:p:7:abc")
        self.assertEqual(result, ("Chili", 1, 2.0, "tx1", "7"))
        self.assertEqual(grocy.deleted, [])


if __name__ == "__main__":
    unittest.main()
