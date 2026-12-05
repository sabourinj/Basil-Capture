"""Unit tests for the offline scan queue.

Run from pi/:  python3 -m unittest discover -s tests
"""
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from basil_capture.scan_queue import ScanQueue, QueueFlusher  # noqa: E402


class Refused(Exception):
    """Stands in for GrocyError; server_side is all the flusher looks at."""

    def __init__(self, server_side):
        super().__init__("refused")
        self.server_side = server_side


class ScanQueueTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def path(self, name="q.jsonl"):
        return os.path.join(self.dir, "sub", name)

    def test_add_respects_max_items(self):
        q = ScanQueue(self.path(), max_items=2)
        self.assertEqual(q.add("111"), 1)
        self.assertEqual(q.add("222"), 2)
        self.assertIsNone(q.add("333"), "a full queue must refuse, not grow")
        self.assertEqual(len(q), 2)

    def test_survives_a_reload(self):
        q = ScanQueue(self.path())
        q.add("111", amount=2, spoiled=True, action="open")
        head = ScanQueue(self.path()).peek()
        self.assertEqual(head["barcode"], "111")
        self.assertEqual(head["amount"], 2)
        self.assertIs(head["spoiled"], True)
        self.assertEqual(head["action"], "open")

    def test_done_only_drops_a_matching_head(self):
        q = ScanQueue(self.path())
        q.add("111")
        q.add("222")
        self.assertEqual(q.done({"barcode": "999", "ts": 0}), 2)
        self.assertEqual(q.done(q.peek()), 1)
        self.assertEqual(ScanQueue(self.path()).peek()["barcode"], "222")

    def test_a_torn_last_line_does_not_lose_the_rest(self):
        q = ScanQueue(self.path())
        q.add("111")
        q.add("222")
        with open(self.path(), "a") as f:
            f.write('{"barcode": "tru')
        self.assertEqual(len(ScanQueue(self.path())), 2)


class QueueFlusherTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.queue = ScanQueue(os.path.join(self.dir, "q.jsonl"))
        self.seen = []
        self.synced = []

    def flusher(self, replay):
        return QueueFlusher(self.queue, replay,
                            on_synced=lambda n, left: self.synced.append((n, left)),
                            interval=0.05)

    def test_an_unreachable_grocy_stops_the_drain_and_keeps_order(self):
        for bc in ("a", "b", "c"):
            self.queue.add(bc)

        def replay(item):
            self.seen.append(item["barcode"])
            raise Refused(server_side=True)

        self.flusher(replay)._drain()
        self.assertEqual(self.seen, ["a"], "must stop at the first failure")
        self.assertEqual(len(self.queue), 3, "nothing may be dropped")
        self.assertEqual(self.synced, [])

    def test_a_refused_scan_is_dropped_rather_than_blocking_the_rest(self):
        for bc in ("a", "b", "c"):
            self.queue.add(bc)

        def replay(item):
            self.seen.append(item["barcode"])
            if item["barcode"] == "b":
                raise Refused(server_side=False)   # Grocy answered: no

        self.flusher(replay)._drain()
        self.assertEqual(self.seen, ["a", "b", "c"])
        self.assertEqual(len(self.queue), 0)
        self.assertEqual(self.synced, [(2, 0)], "the refused one isn't a sync")

    def test_replay_repeats_the_original_action(self):
        self.queue.add("a", amount=3, spoiled=True, action="open")
        self.flusher(lambda item: self.seen.append(item))._drain()
        self.assertEqual(self.seen[0]["action"], "open")
        self.assertEqual(self.seen[0]["amount"], 3)

    def test_poke_drains_without_waiting_for_the_interval(self):
        self.queue.add("z")
        f = QueueFlusher(self.queue, lambda item: None, interval=30)
        f.start()
        try:
            f.poke()
            for _ in range(100):
                if len(self.queue) == 0:
                    break
                time.sleep(0.02)
            self.assertEqual(len(self.queue), 0, "poke did not drain the queue")
        finally:
            f.stop()


if __name__ == "__main__":
    unittest.main()
