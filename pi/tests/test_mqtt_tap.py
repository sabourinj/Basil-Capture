"""Unit tests for the web admin's read-only MQTT tap.

Nothing here connects: MqttTap builds its paho client in __init__ but only
talks to a broker in start(), so the tests feed it messages through record()
- the same entry point its on_message callback uses - and read the snapshot
back.

Run from pi/:  python3 -m unittest discover -s tests
"""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from basil_capture.mqtt_tap import MqttTap, wildcard_for  # noqa: E402

CFG = {"host": "unused", "client_id": "basil-capture-pi",
       "status_topic": "basil/capture/status",
       "availability_topic": "basil/capture/availability"}

STATUS = "basil/capture/status"
MODE = "basil/capture/settings/scan_mode"
QUEUE = "basil/capture/queue_depth"
AVAIL = "basil/capture/availability"


def status_payload(**kw):
    base = {"status": "success", "title": "Consumed", "body": "Oat milk",
            "product": "Oat milk", "ts": 1700000000}
    base.update(kw)
    return json.dumps(base)


class WildcardTest(unittest.TestCase):
    def test_takes_the_subtree_of_the_status_topic(self):
        self.assertEqual(wildcard_for("basil/capture/status"),
                         "basil/capture/#")

    def test_a_topic_with_no_slash_still_gives_a_subtree(self):
        self.assertEqual(wildcard_for("status"), "status/#")


class TapTest(unittest.TestCase):
    def setUp(self):
        self.tap = MqttTap(CFG)

    def test_its_client_id_is_not_the_capture_services(self):
        # Sharing one would have the broker disconnect the real scanner.
        self.assertNotEqual(self.tap.client._client_id.decode(),
                            "basil-capture-pi")

    def test_knows_nothing_before_the_broker_answers(self):
        s = self.tap.snapshot()
        self.assertFalse(s["connected"])
        for key in ("mode", "status", "last", "queue", "available"):
            self.assertIsNone(s[key], key)

    def test_reads_mode_status_and_queue(self):
        self.tap.record(MODE, "inventory", retained=True)
        self.tap.record(STATUS, status_payload(status="found"), retained=True)
        self.tap.record(QUEUE, "3", retained=True)
        self.tap.record(AVAIL, "online", retained=True)
        s = self.tap.snapshot()
        self.assertEqual(s["mode"], "inventory")
        self.assertEqual(s["mode_name"], "Inventory")
        self.assertEqual(s["status_name"], "Looked up")
        self.assertEqual(s["last"], "Oat milk")
        self.assertEqual(s["queue"], 3)
        self.assertTrue(s["online"])

    def test_an_unknown_mode_is_shown_as_sent(self):
        # Firmware newer than this file is not an error.
        self.tap.record(MODE, "compost")
        self.assertEqual(self.tap.snapshot()["mode_name"], "compost")

    def test_a_payload_that_is_not_json_does_not_break_the_page(self):
        self.tap.record(STATUS, "<broker test>")
        s = self.tap.snapshot()
        self.assertIsNone(s["status"])
        self.assertIsNone(s["last"])

    def test_a_queue_depth_that_is_not_a_number_is_dropped(self):
        self.tap.record(QUEUE, "lots")
        self.assertIsNone(self.tap.snapshot()["queue"])

    def test_an_error_screen_is_reported_as_the_last_thing_that_happened(self):
        self.tap.record(STATUS, json.dumps({"status": "error",
                                            "body": "Unknown barcode"}))
        self.assertEqual(self.tap.snapshot()["last"], "Unknown barcode")

    def test_the_last_item_survives_the_screen_going_back_to_idle(self):
        self.tap.record(STATUS, status_payload(product="Oat milk"))
        self.tap.record(STATUS, json.dumps({"status": "idle", "title": "Ready",
                                            "body": "Scan to look up"}))
        s = self.tap.snapshot()
        self.assertEqual(s["status_name"], "Ready to scan")
        self.assertEqual(s["last"], "Oat milk")

    def test_an_error_after_a_good_scan_is_what_is_shown(self):
        self.tap.record(STATUS, status_payload(product="Oat milk"))
        self.tap.record(STATUS, json.dumps({"status": "error",
                                            "body": "Out of stock"}))
        self.assertEqual(self.tap.snapshot()["last"], "Out of stock")

    def test_the_timestamp_belongs_to_the_item_not_to_the_idle_screen(self):
        self.tap.record(STATUS, status_payload(product="Oat milk", ts=111))
        self.tap.record(STATUS, json.dumps({"status": "idle", "ts": 999}))
        self.assertEqual(self.tap.snapshot()["at"], 111)

    def test_the_log_is_newest_first(self):
        self.tap.record(MODE, "consume")
        self.tap.record(MODE, "discard")
        topics = [e["payload"] for e in self.tap.log()]
        self.assertEqual(topics, ["discard", "consume"])

    def test_the_log_is_capped(self):
        for i in range(self.tap.capacity + 25):
            self.tap.record(MODE, str(i))
        self.assertEqual(len(self.tap.log()), self.tap.capacity)
        self.assertEqual(self.tap.log()[0]["payload"],
                         str(self.tap.capacity + 24))

    def test_a_huge_payload_is_truncated(self):
        self.tap.record(STATUS, "x" * 5000)
        self.assertLessEqual(len(self.tap.log()[0]["payload"]), 400)

    def test_a_broker_that_never_answers_stops_saying_connecting(self):
        import time as _t
        from basil_capture import mqtt_tap
        self.tap._started = _t.monotonic() - mqtt_tap.CONNECT_GRACE_SEC - 1
        self.assertIn("no answer", self.tap.snapshot()["error"])

    def test_it_says_nothing_about_the_broker_before_it_is_started(self):
        self.assertIsNone(self.tap.snapshot()["error"])

    def test_the_latest_message_wins_not_the_first(self):
        self.tap.record(MODE, "consume", retained=True)
        self.tap.record(MODE, "opened")
        self.assertEqual(self.tap.snapshot()["mode"], "opened")


if __name__ == "__main__":
    unittest.main()
