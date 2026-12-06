"""Unit tests for Display, against a stub MQTT client.

Nothing here touches a broker, Grocy or a screen: the stub records what would
have been published, and the tests read it back. That covers the parts with
real logic in them - the scan-mode wording, the +1 that folds into a running
total, undo across several transactions, and the Recent list.

Run from pi/:  python3 -m unittest discover -s tests
"""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import basil_capture.display as display_module  # noqa: E402
from basil_capture.display import Display, HISTORY_LEN  # noqa: E402

STATUS_TOPIC = "basil/capture/status"
CFG = {"host": "unused", "status_topic": STATUS_TOPIC,
       "availability_topic": "basil/capture/availability"}


class FakeClient:
    """Records publishes; every other paho call is a no-op."""

    def __init__(self, *args, **kwargs):
        self.sent = []

    def username_pw_set(self, *a, **k):
        pass

    def will_set(self, *a, **k):
        pass

    def connect(self, *a, **k):
        pass

    def loop_start(self):
        pass

    def loop_stop(self):
        pass

    def disconnect(self):
        pass

    def subscribe(self, *a, **k):
        pass

    def publish(self, topic, payload, qos=0, retain=False):
        self.sent.append((topic, payload, retain))


class DisplayTestCase(unittest.TestCase):
    def setUp(self):
        self._real_client = display_module.mqtt.Client
        display_module.mqtt.Client = FakeClient
        self.addCleanup(setattr, display_module.mqtt, "Client", self._real_client)
        self.d = Display(CFG, 5.0)
        self.sent = self.d.client.sent

    def status(self):
        for topic, payload, _ in reversed(self.sent):
            if topic == STATUS_TOPIC:
                return json.loads(payload)
        self.fail("nothing was published to the status topic")

    def history(self):
        for topic, payload, retain in reversed(self.sent):
            if topic == self.d.history_topic:
                self.assertTrue(retain, "history must be retained")
                return json.loads(payload)["items"]
        return []

    def scan(self, product, barcode, tid, **kw):
        self.d.show_scanning(barcode)
        self.d.show_success(product, 1, undo_id=tid, barcode=barcode, **kw)


class IdleWordingTest(DisplayTestCase):
    def test_idle_names_the_mode_so_a_sticky_discard_is_visible(self):
        self.d.show_idle()
        self.assertEqual(self.status()["badge"], "")
        self.d._apply_mode("discard")
        self.assertEqual(self.d.scan_mode, "discard")
        self.assertEqual(self.status()["badge"], "Discard mode")

    def test_an_unknown_mode_is_ignored(self):
        self.d._apply_mode("discard")
        self.d._apply_mode("nonsense")
        self.assertEqual(self.d.scan_mode, "discard")

class ModeResetTest(DisplayTestCase):
    """reset_scan_mode: a one-shot mode is spent by the scan that uses it."""

    def mode_publishes(self):
        return [(payload, retain) for topic, payload, retain in self.sent
                if topic == self.d.scan_mode_topic]

    def test_discard_goes_back_to_consume(self):
        self.d._apply_mode("discard")
        self.assertTrue(self.d.reset_scan_mode())
        self.assertEqual(self.d.scan_mode, "consume")

    def test_it_tells_everyone_else_retained(self):
        # Retained, or a display that was asleep for the scan comes back
        # still showing Discard.
        self.d._apply_mode("opened")
        self.d.reset_scan_mode()
        self.assertEqual(self.mode_publishes(), [("consume", True)])

    def test_consume_is_already_consume_so_nothing_is_said(self):
        # Every booked scan calls this; only the ones that moved should talk.
        self.assertFalse(self.d.reset_scan_mode())
        self.assertEqual(self.mode_publishes(), [])

    def test_the_echo_of_our_own_publish_is_a_no_op(self):
        # The retained publish comes straight back on our own subscription.
        self.d._apply_mode("discard")
        self.d.reset_scan_mode()
        self.d._apply_mode("consume")
        self.assertEqual(self.d.scan_mode, "consume")
        self.assertEqual(len(self.mode_publishes()), 1)

    def test_the_idle_screen_stops_saying_discard_mode(self):
        self.d._apply_mode("discard")
        self.d.reset_scan_mode()
        self.d.show_idle()
        self.assertEqual(self.status()["badge"], "")

    def test_inventory_is_reset_too_if_it_is_ever_asked_to_be(self):
        # Nothing calls it from an Inventory scan - that books nothing, so
        # there is nothing to spend - but the method itself is not choosy.
        self.d._apply_mode("inventory")
        self.assertTrue(self.d.reset_scan_mode())
        self.assertEqual(self.d.scan_mode, "consume")


    def test_a_mode_change_leaves_a_result_on_screen_alone(self):
        self.scan("Milk", "a", "t1")
        self.d._apply_mode("discard")
        self.assertEqual(self.status()["title"], "Consumed")


class ResultScreenTest(DisplayTestCase):
    def test_a_success_carries_every_button_token(self):
        self.d.show_scanning("123")
        self.d.show_success("Milk", 1, remaining=3, undo_id="t1",
                            product_id="p9", barcode="123")
        msg = self.status()
        self.assertEqual(msg["product"], "Milk")
        self.assertEqual(msg["body"], "Milk")
        self.assertEqual(msg["badge"], "3 remaining")
        self.assertEqual(msg["undo_id"], "t1")
        self.assertEqual(msg["list_id"], "p9")
        self.assertTrue(msg["repeat_id"])

    def test_queued_offers_no_buttons(self):
        self.d.show_queued(3)
        msg = self.status()
        self.assertEqual(msg["status"], "queued")
        self.assertEqual(msg["badge"], "3 waiting")
        self.assertEqual(msg["undo_id"], "")
        self.assertEqual(msg["repeat_id"], "")
        self.d.show_queued(1)
        self.assertEqual(self.status()["badge"], "1 waiting")


class RepeatTest(DisplayTestCase):
    def setUp(self):
        super().setUp()
        self.calls = []
        self.d.set_repeat_handler(self.handler)
        self.d.show_scanning("123")
        self.d.show_success("Milk", 1, remaining=3, undo_id="t1",
                            product_id="p9", barcode="123")

    def handler(self, barcode, action, spoiled, amount):
        self.calls.append((barcode, action, spoiled, amount))
        return ("Milk", 1, 2.0, f"t{len(self.calls) + 1}", "p9")

    def test_plus_one_grows_the_total_and_the_undo_list(self):
        self.d._handle_repeat(self.status()["repeat_id"])
        self.assertEqual(self.calls, [("123", "consume", False, 1)])
        self.assertEqual(self.status()["body"], "Milk\nx 2")
        self.assertEqual(self.status()["undo_id"], "t2")
        self.assertEqual(self.d._undo[0], ["t1", "t2"])

    def test_plus_one_repeats_the_original_action_not_the_current_mode(self):
        self.d._apply_mode("discard")
        self.d._handle_repeat(self.status()["repeat_id"])
        self.assertEqual(self.calls[0][1], "consume")
        self.assertIs(self.calls[0][2], False)

    def test_a_token_from_a_replaced_screen_is_refused(self):
        self.d._handle_repeat("not-a-token")
        self.assertEqual(self.calls, [])


class UndoTest(DisplayTestCase):
    def setUp(self):
        super().setUp()
        self.undone = []
        self.d.set_undo_handler(self.undone.append)

    def test_undo_takes_back_every_transaction_newest_first(self):
        self.d.set_repeat_handler(lambda *a: ("Milk", 1, 2.0, "t2", "p9"))
        self.scan("Milk", "a", "t1")
        self.d._handle_repeat(self.status()["repeat_id"])
        self.d._handle_undo("t2")
        self.assertEqual(self.undone, ["t2", "t1"])
        self.assertEqual(self.status()["title"], "Undone")

    def test_an_id_the_screen_is_not_claiming_is_refused(self):
        self.scan("Eggs", "b", "t7")
        self.d._handle_undo("some-other-id")
        self.assertEqual(self.undone, [])


class HistoryTest(DisplayTestCase):
    def setUp(self):
        super().setUp()
        self.undone = []
        self.d.set_undo_handler(self.undone.append)

    def test_newest_first_and_capped(self):
        for i in range(HISTORY_LEN + 3):
            self.scan(f"P{i}", f"x{i}", f"n{i}")
        names = [h["name"] for h in self.history()]
        self.assertEqual(len(names), HISTORY_LEN)
        self.assertEqual(names[0], f"P{HISTORY_LEN + 2}")

    def test_a_row_is_undoable_after_its_result_window_closed(self):
        self.scan("Milk", "a", "t1")
        self.scan("Eggs", "b", "t2")       # t1's window is over
        self.d._handle_undo("t1")
        self.assertEqual(self.undone, ["t1"])
        self.assertTrue(all(h["id"] != "t1" for h in self.history()))
        self.assertEqual(self.status()["body"], "Milk")

    def test_an_id_the_pi_never_published_is_refused(self):
        self.scan("Milk", "a", "t1")
        self.d._handle_undo("not-mine")
        self.assertEqual(self.undone, [])

    def test_a_failed_undo_leaves_the_row_to_try_again(self):
        class Refused(Exception):
            user_message = "Already undone"

        self.scan("Milk", "a", "t1")
        self.scan("Eggs", "b", "t2")
        self.d.set_undo_handler(
            lambda tid: (_ for _ in ()).throw(Refused()))
        self.d._handle_undo("t1")
        self.assertTrue(any(h["id"] == "t1" for h in self.history()),
                        "a row must survive an undo that failed")
        self.assertEqual(self.status()["title"], "Undo failed")


class InventoryTest(DisplayTestCase):
    """Inventory mode books nothing: it looks the item up and offers the two
    things you can do with it."""

    def setUp(self):
        super().setUp()
        self.printed = []
        self.d.set_print_handler(self.printed.append)

    def test_inventory_is_a_mode_and_idle_names_it(self):
        self.d._apply_mode("inventory")
        self.assertEqual(self.d.scan_mode, "inventory")
        self.assertEqual(self.status()["badge"], "Inventory mode")

    def test_a_lookup_offers_the_list_and_a_label_but_no_undo(self):
        self.d.show_scanning("123")
        self.d.show_found("Milk", 3, product_id="p9")
        msg = self.status()
        self.assertEqual(msg["status"], "found")
        self.assertEqual(msg["title"], "Found")
        self.assertEqual(msg["badge"], "3 in stock")
        self.assertEqual(msg["list_id"], "p9")
        self.assertEqual(msg["print_id"], "p9")
        self.assertEqual(msg["undo_id"], "", "a lookup books nothing to undo")
        self.assertEqual(msg["repeat_id"], "")

    def test_an_empty_shelf_is_not_reported_as_the_last_one(self):
        # "Last available" is a consume's wording: it means the scan took it.
        self.d.show_found("Milk", 0, product_id="p9")
        self.assertEqual(self.status()["badge"], "None in stock")

    def test_a_lookup_that_found_no_count_shows_no_pill(self):
        self.d.show_found("Milk", None, product_id="p9")
        self.assertEqual(self.status()["badge"], "")

    def test_print_runs_once_however_often_it_is_tapped(self):
        self.d.show_found("Milk", 3, product_id="p9")
        self.d._handle_print("p9")
        self.d._handle_print("p9")
        self.assertEqual(self.printed, ["p9"])
        self.assertEqual(self.status()["title"], "Label printed")

    def test_a_product_id_the_screen_is_not_claiming_is_refused(self):
        self.d.show_found("Milk", 3, product_id="p9")
        self.d._handle_print("p4")
        self.assertEqual(self.printed, [])

    def test_a_refused_print_says_so(self):
        class Refused(Exception):
            user_message = "No label printer"

        self.d.set_print_handler(
            lambda pid: (_ for _ in ()).throw(Refused()))
        self.d.show_found("Milk", 3, product_id="p9")
        self.d._handle_print("p9")
        msg = self.status()
        self.assertEqual(msg["title"], "Not printed")
        self.assertEqual(msg["body"], "No label printer")


class DiscoveryTest(DisplayTestCase):
    def configs(self):
        return [(t, json.loads(p), r) for t, p, r in self.sent
                if t.endswith("/config")]

    def test_four_retained_entities_under_one_device(self):
        self.d._publish_discovery()
        configs = self.configs()
        self.assertEqual(len(configs), 4)
        self.assertTrue(all(retain for _, _, retain in configs))
        self.assertEqual(len({c["unique_id"] for _, c, _ in configs}), 4)
        self.assertEqual({tuple(c["device"]["identifiers"]) for _, c, _ in configs},
                         {("basil_capture_pi",)})

    def test_the_last_item_template_reads_the_product_field(self):
        # It used to split the body on a newline, which a Jinja string
        # literal cannot hold.
        self.d._publish_discovery()
        template = next(c["value_template"] for _, c, _ in self.configs()
                        if c["unique_id"].endswith("last_item"))
        self.assertEqual(template, "{{ value_json.product }}")
        self.assertNotIn("\n", template)

    def test_queue_depth_is_retained_state(self):
        self.d.publish_queue_depth(4)
        self.assertIn((self.d.queue_topic, "4", True), self.sent)


if __name__ == "__main__":
    unittest.main()
