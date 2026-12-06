"""Publishes scanner status to MQTT for the SenseCAP Indicator to display, and
listens for the things the Indicator sends back.

The Indicator D1 is a standalone Wi-Fi device that SUBSCRIBES to the status
topic; it is not attached to the Pi. Status goes out on `status_topic`, and the
Indicator talks back over the same broker on these topics:

  undo_topic        plain-text transaction id of the scan to undo. Sent when
                    the Undo button is tapped.
  list_topic        plain-text Grocy product id of the scan to add to the
                    shopping list. Sent when the cart button is tapped. Offered
                    for the same window as Undo.
  result_sec_topic  retained integer: how long a result screen stays up. Set by
                    the slider on the Indicator's Settings page. The Undo
                    button is offered for exactly this long, so one setting
                    covers both.

All topics have defaults (see __init__), so config.yaml needs no new keys.

Messages are retained so the Indicator shows the current state immediately on
(re)connect, and a Last-Will (LWT) marks the Pi offline if the service dies.

The one exception is `ready_topic`: a NOT-retained "ready", sent once the
scanner is open (and again whenever a display connects). A retained
"online" can be stale after a power cut, so the Indicator waits for this live
message before leaving its Starting Up screen.

Threading: paho runs its network loop on its own thread, and an undo request
needs a Grocy round-trip, so each one is handled on a short-lived worker
thread. Everything that decides "what is on screen right now" (the generation
counter, the undo offer, the post-undo hold) is guarded by one lock so a new
scan and an undo that finishes at the same moment can't publish out of order.
"""
import json
import threading
import time
from enum import Enum

import paho.mqtt.client as mqtt

# Bounds for the on-device slider. The Indicator enforces the same range; the
# Pi clamps again so a stray retained value can't set a zero or absurd timeout.
MIN_RESULT_SEC = 2   # matches the Indicator slider and the Basil app
MAX_RESULT_SEC = 10

# The Indicator hides the Undo button the instant its countdown ends, so a tap
# can reach the Pi a moment after the window closes. Honor taps for this long.
UNDO_GRACE_SEC = 1.0

# How many past transactions the Recent page offers. Five fits one screen on
# both displays without scrolling, and the point is "I just got that wrong",
# not a stock history - Grocy itself is the record.
HISTORY_LEN = 5

# What a scan does. Set from a display and shared over MQTT (retained), so two
# displays always agree and the mode survives a Pi restart.
#   consume  take it off the shelf (the default)
#   opened   mark stock opened, without consuming - Grocy's "opened" state
#   discard  consume it, flagged spoiled: thrown out rather than used
# "inventory" is the odd one out: it books nothing at all. A scan in that
# mode looks the product up and offers the shopping list and a label,
# which is why it sits apart from the other three on the displays too.
SCAN_MODES = ("consume", "opened", "discard", "inventory")
DEFAULT_SCAN_MODE = "consume"

# What idle says in each mode, for anything subscribed to the status topic.
# Note the two displays do NOT use it: their firmware draws its own "Ready to
# Scan" screen, and shows the mode as the coloured pill in the header instead.
# That pill is what makes a sticky discard visible at the shelf; this is the
# Pi's own description of the same state.
_IDLE_TEXT = {
    "consume": ("Ready", "Scan an item", ""),
    "opened": ("Ready", "Scan to mark opened", "Opened mode"),
    "discard": ("Ready", "Scan to discard", "Discard mode"),
    "inventory": ("Ready", "Scan to look up", "Inventory mode"),
}


class Status(Enum):
    IDLE = "idle"
    SCANNING = "scanning"
    SUCCESS = "success"
    ERROR = "error"
    # Grocy was unreachable, so the scan went to the on-disk queue instead of
    # being lost. Not an error: nothing is wrong with the item, and the consume
    # will still happen. Firmware older than this gives it the plain background
    # and still shows the title and body, which degrades acceptably.
    QUEUED = "queued"
    # Inventory mode: the product was looked up and nothing was booked. Its own
    # status rather than a success, so the displays can colour it neutrally -
    # green here would claim a change that did not happen.
    FOUND = "found"


class Display:
    def __init__(self, cfg, result_display_sec=5.0):
        self.topic = cfg["status_topic"]
        self.avail = cfg["availability_topic"]
        self.undo_topic = cfg.get("undo_topic", "basil/capture/undo")
        self.list_topic = cfg.get("list_topic", "basil/capture/shopping_list")
        self.setting_topic = cfg.get("result_sec_topic",
                                     "basil/capture/settings/result_sec")
        self.scan_mode_topic = cfg.get("scan_mode_topic",
                                       "basil/capture/settings/scan_mode")
        self.repeat_topic = cfg.get("repeat_topic", "basil/capture/repeat")
        self.print_topic = cfg.get("print_topic", "basil/capture/print_label")
        # Depth of the offline queue, retained so Home Assistant shows the
        # real figure after a restart instead of "unknown".
        self.queue_topic = cfg.get("queue_topic", "basil/capture/queue_depth")
        # The Recent page's rows, retained so a display that boots later still
        # gets them.
        self.history_topic = cfg.get("history_topic", "basil/capture/history")
        self._discovery_prefix = cfg.get("discovery_prefix", "homeassistant")
        self._discovery = bool(cfg.get("discovery", True))
        self._node_id = cfg.get("client_id", "basil-capture-pi").replace("-", "_")
        # Read fresh by main.py for every scan, exactly like result_sec.
        self.scan_mode = DEFAULT_SCAN_MODE
        # Status of the screen now showing, so a mode change can repaint idle
        # without stomping on a result that is still up.
        self._status = Status.IDLE
        # Live "I'm ready" signal: NOT retained, so receiving it proves the Pi
        # is running right now with its scanner open. The retained
        # availability topic can't prove that - after a power cut it still
        # says "online" until the broker's keepalive check expires.
        self.ready_topic = cfg.get("ready_topic", "basil/capture/ready")
        # Every display's birth/LWT topic. When any of them (re)connects we
        # answer with a fresh ready so a freshly booted display doesn't have to
        # wait. `display_availability_topics` lists them; without it, the old
        # single `indicator_availability_topic` key (or its default) plus the
        # reTerminal's default topic are used, so existing configs keep working.
        topics = cfg.get("display_availability_topics")
        if not topics:
            topics = [
                cfg.get("indicator_availability_topic",
                        "basil/capture/indicator/availability"),
                "basil/capture/reterminal/availability",
            ]
        self.display_avail = list(dict.fromkeys(topics))
        # Set by mark_ready() once the scanner is open. Until then the Pi does
        # not announce itself "online" at all.
        self._ready = False

        # How long a result is left on screen before idle. config.yaml's
        # result_display_sec is only the starting value: once the Indicator
        # publishes its slider setting, that wins (see _apply_setting). It is
        # also how long Undo stays available, and it is sent with every result
        # so the Indicator's countdown bar drains over exactly that span.
        self.result_sec = float(result_display_sec)

        self._lock = threading.Lock()
        # Bumped whenever a new scan takes over the screen. Anything scheduled
        # for an earlier screen (an undo that finishes late, the timer that
        # returns to idle after "Undone") checks it and stands down.
        self._gen = 0
        # ([transaction_id, ...], product, expires_monotonic) for the scan that
        # can currently be undone, or None. A LIST because the +1 button can
        # add several Grocy transactions to one result screen, and undo has to
        # take back everything the screen is claiming - not just the last one.
        self._undo = None
        # (token, barcode, action, spoiled, amount, product, expires) for the
        # result now on screen, so +1 can repeat it. None when nothing can be
        # repeated. The token is the generation counter, which makes a tap
        # from a screen that has already been replaced easy to reject.
        self._repeat = None
        # Set while a +1 is in flight, so a double tap adds one, not two.
        self._repeat_busy = False
        # Recent rows whose undo is in flight. A row is removed from history
        # only once Grocy confirms; until then this is what stops a second
        # tap starting the same undo twice. Removing it optimistically would
        # lose the row for good when the undo fails, leaving a transaction
        # that still exists in Grocy with no way back to it.
        self._undo_inflight = set()
        # Recent transactions, newest first: [{"id": tid, "name": product}].
        # Undoable past the result window, which is the whole point - the
        # "wait, that was wrong" usually lands a few seconds too late.
        self._history = []
        # Running total shown on the current result screen, and the word that
        # titles it, so a +1 republishes the same screen rather than a new one.
        self._total = 0
        self._title = "Consumed"
        # (product_id, product, expires_monotonic) for the one scan that can
        # currently be added to the shopping list, or None. Same window as undo.
        self._list_offer = None
        # (product_id, product, expires_monotonic) for the Inventory result on
        # screen, or None: the label the print button would print.
        self._print_offer = None
        # While a timed result that main.py doesn't know about ("Undone") is
        # up, show_idle() is a no-op until this passes; the timer below ends it.
        self._hold_until = 0.0
        self._undo_handler = None
        self._list_handler = None
        self._print_handler = None
        self._repeat_handler = None

        self.client = mqtt.Client(
            client_id=cfg.get("client_id", "basil-capture-pi"),
            protocol=mqtt.MQTTv311,
        )
        if cfg.get("username"):
            self.client.username_pw_set(cfg["username"], cfg.get("password", ""))

        # LWT: broker publishes "offline" if the Pi drops unexpectedly.
        self.client.will_set(self.avail, "offline", qos=1, retain=True)
        self.client.on_connect = self._on_connect
        self.client.on_message = self._on_message

        self.client.connect(cfg["host"], cfg.get("port", 1883), keepalive=30)
        self.client.loop_start()

    @property
    def result_ms(self):
        return int(self.result_sec * 1000)

    def set_undo_handler(self, handler):
        """handler(transaction_id) performs the Grocy undo.

        It should raise on failure; if the exception has a `user_message`
        (GrocyError does) that text is shown on the Indicator.
        """
        self._undo_handler = handler

    def set_list_handler(self, handler):
        """handler(product_id) adds the product to the Grocy shopping list.

        Same contract as set_undo_handler: raise on failure, ideally with a
        `user_message`.
        """
        self._list_handler = handler

    def set_print_handler(self, handler):
        """handler(product_id) asks Grocy to print that product's label.

        Same contract as set_list_handler: raise on failure, ideally with a
        `user_message`.
        """
        self._print_handler = handler

    def set_repeat_handler(self, handler):
        """handler(barcode, action, spoiled, amount) repeats the last scan.

        Returns the same 5-tuple as the Grocy consume/open calls. Same failure
        contract as the handlers above: raise, ideally with a `user_message`.
        """
        self._repeat_handler = handler

    # ------------------------------------------------------------------ MQTT

    def _on_connect(self, client, userdata, flags, rc):
        """Announce "online" and (re)subscribe on EVERY connect, not just the first.

        After an ungraceful drop (wifi blip, broker restart, missed keepalive)
        the broker has already published our retained LWT "offline", and paho
        reconnects silently underneath us. Publishing the birth message only
        once at startup would leave that retained "offline" in place forever -
        status messages keep flowing but the Indicator stays stuck on its
        offline screen until the service is restarted.

        Subscriptions need the same treatment: with a clean session the broker
        forgets them on disconnect.

        "online" and ready are only sent once the scanner is open (see
        mark_ready). Connecting to the broker alone doesn't mean scans work.
        """
        if rc == 0:
            client.subscribe([(self.undo_topic, 1), (self.list_topic, 1),
                              (self.setting_topic, 1),
                              (self.scan_mode_topic, 1),
                              (self.repeat_topic, 1),
                              (self.print_topic, 1)] +
                             [(t, 1) for t in self.display_avail])
            if self._ready:
                self._announce_ready()

    def _publish_history_locked(self):
        self.client.publish(self.history_topic,
                            json.dumps({"items": self._history}),
                            qos=1, retain=True)

    def _remember_locked(self, tid, product):
        """Put a transaction at the top of the Recent list."""
        self._history = ([{"id": str(tid), "name": product}] +
                         [h for h in self._history if h["id"] != str(tid)])
        del self._history[HISTORY_LEN:]
        self._publish_history_locked()

    def _forget_locked(self, tids):
        """Drop transactions that have just been undone."""
        gone = {str(t) for t in tids}
        kept = [h for h in self._history if h["id"] not in gone]
        if len(kept) != len(self._history):
            self._history = kept
            self._publish_history_locked()

    def publish_queue_depth(self, depth):
        """How many scans are waiting for Grocy. Retained: it is state."""
        self.client.publish(self.queue_topic, str(int(depth)), qos=1,
                            retain=True)

    def reset_scan_mode(self):
        """Put the mode back to Consume after a scan has booked something.

        Opened and Discard are one-shot on purpose. They are chosen for a
        particular item, and leaving one in force is how the shelf ends up
        with the next scan marked thrown out by someone who never knew the
        mode was set. So the scan that uses one also spends it.

        Only the Pi can do this honestly: it is the thing that knows a scan
        completed, and doing it here means the rule is written once instead
        of once per display. The publish is retained, so both screens and
        Home Assistant follow, and a display that was asleep for the scan
        still comes back to the right mode.

        Called only where a scan actually changed stock. A Grocy error leaves
        the mode alone so the retry is in the mode you meant, and Inventory
        books nothing at all, so there is nothing to spend. Returns True if
        the mode actually moved.
        """
        with self._lock:
            if self.scan_mode == DEFAULT_SCAN_MODE:
                return False
            self.scan_mode = DEFAULT_SCAN_MODE
        print(f"Scan mode back to {DEFAULT_SCAN_MODE} after the scan")
        # Outside the lock: this comes straight back to _apply_mode on our own
        # subscription, which takes the same lock. It is a no-op there - the
        # value already matches - but only if we are not still holding it.
        self.client.publish(self.scan_mode_topic, DEFAULT_SCAN_MODE, qos=1,
                            retain=True)
        return True

    def _publish_discovery(self):
        """Announce four entities to Home Assistant, retained.

        Retained is what makes these survive an HA restart without the Pi
        having to be running at that moment. Everything here reads topics the
        Pi already publishes; nothing new is sent on the Pi's account.
        """
        device = {
            "identifiers": [self._node_id],
            "name": "Basil Capture",
            "model": "Barcode consume for Grocy",
            "manufacturer": "Basil",
        }
        avail = [{"topic": self.avail,
                  "payload_available": "online",
                  "payload_not_available": "offline"}]

        entities = [
            ("sensor", "last_item", {
                "name": "Last item",
                "state_topic": self.topic,
                "value_template": "{{ value_json.product }}",
                "json_attributes_topic": self.topic,
                "icon": "mdi:barcode-scan",
                "availability": avail,
            }),
            ("sensor", "status", {
                "name": "Status",
                "state_topic": self.topic,
                "value_template": "{{ value_json.status }}",
                "icon": "mdi:check-decagram",
                "availability": avail,
            }),
            ("sensor", "queued_scans", {
                "name": "Queued scans",
                "state_topic": self.queue_topic,
                "unit_of_measurement": "scans",
                "state_class": "measurement",
                "icon": "mdi:tray-full",
                # Deliberately no availability: the backlog is worth seeing
                # precisely when the Pi has gone away.
            }),
            ("sensor", "scan_mode", {
                "name": "Scan mode",
                "state_topic": self.scan_mode_topic,
                "icon": "mdi:cart-arrow-down",
                "availability": avail,
            }),
        ]
        for component, object_id, config in entities:
            config["unique_id"] = f"{self._node_id}_{object_id}"
            config["device"] = device
            topic = (f"{self._discovery_prefix}/{component}/"
                     f"{self._node_id}/{object_id}/config")
            self.client.publish(topic, json.dumps(config), qos=1, retain=True)
        print(f"Published Home Assistant discovery for {len(entities)} entities")

    def mark_ready(self):
        """The scanner is open and listening: tell the Indicator.

        Call once at startup, after the scanner is initialized. Reconnects
        re-announce on their own (see _on_connect).
        """
        self._ready = True
        self._announce_ready()
        if self._discovery:
            self._publish_discovery()

    def _announce_ready(self):
        self.client.publish(self.avail, "online", qos=1, retain=True)
        self.client.publish(self.ready_topic, "ready", qos=1, retain=False)

    def _on_message(self, client, userdata, msg):
        payload = msg.payload.decode("utf-8", errors="replace").strip()
        if msg.topic in self.display_avail:
            # A display just (re)booted or reconnected and is waiting on its
            # Starting Up screen. The retained copy of its last birth message
            # arrives here too; answering it is harmless.
            if payload == "online" and self._ready:
                self.client.publish(self.ready_topic, "ready", qos=1,
                                    retain=False)
        elif msg.topic == self.setting_topic:
            self._apply_setting(payload)
        elif msg.topic == self.scan_mode_topic:
            self._apply_mode(payload)
        elif msg.topic == self.undo_topic:
            # An undo is an action, never state. A retained one would replay on
            # every reconnect, so refuse it outright.
            if msg.retain:
                print("Ignoring retained undo message")
                return
            threading.Thread(target=self._handle_undo, args=(payload,),
                             daemon=True).start()
        elif msg.topic == self.repeat_topic:
            # An action, like undo and the shopping list: never replay it.
            if msg.retain:
                print("Ignoring retained repeat message")
                return
            threading.Thread(target=self._handle_repeat, args=(payload,),
                             daemon=True).start()
        elif msg.topic == self.print_topic:
            # An action, like the rest: never replay a retained one.
            if msg.retain:
                print("Ignoring retained print message")
                return
            threading.Thread(target=self._handle_print, args=(payload,),
                             daemon=True).start()
        elif msg.topic == self.list_topic:
            # Same reasoning as undo: an action, so never replay a retained one.
            if msg.retain:
                print("Ignoring retained shopping-list message")
                return
            threading.Thread(target=self._handle_list, args=(payload,),
                             daemon=True).start()

    def _apply_setting(self, payload):
        try:
            sec = float(payload)
        except ValueError:
            print(f"Ignoring bad result_sec setting: {payload!r}")
            return
        sec = max(MIN_RESULT_SEC, min(MAX_RESULT_SEC, sec))
        self.result_sec = sec
        print(f"Result screen time is now {sec:g}s (undo window matches)")

    def _apply_mode(self, payload):
        mode = payload.lower()
        if mode not in SCAN_MODES:
            print(f"Ignoring unknown scan mode: {payload!r}")
            return
        with self._lock:
            if mode == self.scan_mode:
                return
            self.scan_mode = mode
            print(f"Scan mode is now {mode}")
            # Repaint idle at once, or a mode changed while nothing is
            # happening wouldn't show until after the next scan. A result
            # still on screen is left alone; it repaints when it ends.
            if self._status is Status.IDLE:
                self._publish_idle_locked()

    def _publish(self, status, title, body, badge="", timeout_ms=0, undo_id="",
                 list_id="", repeat_id="", product="", print_id=""):
        # "badge", "timeout_ms", "undo_id" and "list_id" are always present, even when
        # empty/zero. The Indicator reads them with defaulting accessors anyway,
        # but emitting them unconditionally keeps retained messages from older
        # builds from being the only shape the firmware ever has to cope with.
        #
        # timeout_ms is 0 on screens that don't time out (idle, scanning), which
        # is what hides the countdown bar rather than a separate flag.
        #
        # undo_id is a STRING ("" when nothing can be undone): Grocy's
        # transaction ids are strings, and the firmware's `| ""` accessor only
        # returns string fields. list_id (the Grocy product id the cart button
        # sends back, "" to hide the button) is a string for the same reason.
        self._status = status
        payload = json.dumps({
            "status": status.value,
            "title": title,
            "body": body,
            "badge": badge,
            "timeout_ms": timeout_ms,
            "undo_id": undo_id,
            "list_id": list_id,
            # Token the +1 button sends back. "" hides the button - on any
            # screen that isn't a repeatable result, and once the window ends.
            "repeat_id": repeat_id,
            # The product name on its own, with no "x N" suffix. The displays
            # use `body`; this is for Home Assistant, which would otherwise
            # have to dig the name back out of the body in a template.
            "product": product,
            # Product id the print button sends back, "" to hide it. Only
            # Inventory results carry one.
            "print_id": print_id,
            "ts": int(time.time()),
        })
        self.client.publish(self.topic, payload, qos=1, retain=True)

    # ------------------------------------------------------------ screens
    # Callers of _publish below hold self._lock, so the check-then-publish in
    # each is atomic with respect to the undo worker thread.

    def _supersede(self):
        """A new scan began: drop any undo/list offer and any pending hold."""
        self._gen += 1
        self._undo = None
        self._list_offer = None
        self._print_offer = None
        self._repeat = None
        self._total = 0
        self._hold_until = 0.0

    def _publish_idle_locked(self):
        """The idle screen, worded for the current scan mode."""
        title, body, badge = _IDLE_TEXT.get(self.scan_mode,
                                            _IDLE_TEXT[DEFAULT_SCAN_MODE])
        self._publish(Status.IDLE, title, body, badge=badge)

    def show_idle(self):
        with self._lock:
            if time.monotonic() < self._hold_until:
                # An "Undone" (or undo error) result is still up. main.py's own
                # result timer ran out first; the hold timer ends it instead.
                return
            self._publish_idle_locked()

    def show_scanning(self, barcode):
        # The barcode is deliberately not shown - the screen just states what
        # is happening, matching the wording used elsewhere in the app. It is
        # still logged by main.py, which is where you'd want it for debugging.
        with self._lock:
            self._supersede()
            self._publish(Status.SCANNING, "Identifying product...", "")

    def show_success(self, product, amount, remaining=None, undo_id=None,
                     product_id=None, title="Consumed", barcode=None,
                     action="consume", spoiled=False, unit=1):
        """`title` says which action happened: Consumed, Opened or Discarded.

        The rest of the screen is identical in all three, undo included, so
        the word is the only thing that varies.

        `barcode`, `action`, `spoiled` and `unit` are what the +1 button needs
        to repeat this exact scan. They are captured here rather than read at
        tap time because the scan mode can change in between, and +1 means
        "one more of what I just did", not "one more of whatever is set now".
        """
        with self._lock:
            expires = time.monotonic() + self.result_sec + UNDO_GRACE_SEC
            self._total = amount
            self._title = title
            self._undo = ([str(undo_id)], product, expires) if undo_id else None
            self._list_offer = ((str(product_id), product, expires)
                                if product_id else None)
            self._repeat = ((str(self._gen), barcode, action, bool(spoiled),
                             unit, product, expires) if barcode else None)
            if undo_id:
                self._remember_locked(undo_id, product)
            self._publish_result_locked(title, product, remaining)

    def _publish_result_locked(self, title, product, remaining):
        """Publish the result screen from the current offers and total.

        Shared by the first scan and every +1 after it, so the three buttons
        and the running count can never disagree with what the Pi will accept.
        """
        total = self._total
        total = int(total) if total == int(total) else total
        body = product if total == 1 else f"{product}\nx {total}"
        self._publish(Status.SUCCESS, title, body,
                      badge=self._stock_badge(remaining),
                      timeout_ms=self.result_ms,
                      undo_id=self._undo[0][-1] if self._undo else "",
                      list_id=self._list_offer[0] if self._list_offer else "",
                      repeat_id=self._repeat[0] if self._repeat else "",
                      product=product)

    def show_found(self, product, remaining=None, product_id=None):
        """Inventory mode's result: what this is and how many are on the shelf.

        Nothing has been booked - this is a lookup. The screen offers the two
        things the Basil app offers here: put it on the shopping list, or
        print its label.
        """
        with self._lock:
            self._supersede()
            expires = time.monotonic() + self.result_sec + UNDO_GRACE_SEC
            self._title = "Found"
            offer = (str(product_id), product, expires) if product_id else None
            self._list_offer = offer
            self._print_offer = offer
            self._publish(Status.FOUND, "Found", product,
                          badge=self._in_stock_badge(remaining),
                          timeout_ms=self.result_ms,
                          list_id=offer[0] if offer else "",
                          print_id=offer[0] if offer else "",
                          product=product)

    @staticmethod
    def _in_stock_badge(remaining):
        """The stock pill for a lookup, worded for a shelf nobody just took
        from: "Last available" would be a non sequitur here, and 0 means the
        shelf is empty right now rather than emptied by this scan.
        """
        if remaining is None:
            return ""
        if remaining <= 0:
            return "None in stock"
        remaining = int(remaining) if remaining == int(remaining) else remaining
        return f"{remaining} in stock"

    @staticmethod
    def _stock_badge(remaining):
        """Text for the stock pill: a count, or the emptied-shelf note.

        The pill sizes to its content, so both cases fit in the one widget and
        there is no separate note row to keep aligned.

        "" when the lookup failed, which hides the pill entirely - claiming a
        count we don't have is worse than showing nothing. That is why None and
        0 stay distinct all the way from grocy_client to here.
        """
        if remaining is None:
            return ""
        if remaining <= 0:
            return "Last available"
        remaining = int(remaining) if remaining == int(remaining) else remaining
        return f"{remaining} remaining"

    def show_error(self, message):
        with self._lock:
            self._supersede()
            self._publish(Status.ERROR, "Error", message,
                          timeout_ms=self.result_ms)

    def show_queued(self, depth):
        """Grocy couldn't be reached; the scan is saved and will be replayed.

        No undo is offered: there is no transaction to undo yet. The badge
        carries the backlog depth so a long outage is visible at the shelf
        rather than only in the log.
        """
        with self._lock:
            self._supersede()
            badge = "1 waiting" if depth == 1 else f"{depth} waiting"
            self._publish(Status.QUEUED, "Saved for later",
                          "Can't reach Grocy", badge=badge,
                          timeout_ms=self.result_ms)

    def show_notice(self, title, body, status=Status.SUCCESS):
        """A screen the scan loop doesn't know about, shown then cleared.

        Used by the queue flusher, which runs on its own thread and can finish
        at any moment - including while main.py is parked in read_scan().
        """
        with self._lock:
            self._show_timed_locked(status, title, body, self._gen)

    # --------------------------------------------------------------- undo

    def _handle_undo(self, tid):
        with self._lock:
            cur = self._undo
            if (cur is not None and cur[0][-1] == tid
                    and time.monotonic() <= cur[2]):
                # The live offer on the result screen. Claim it before the
                # slow Grocy call so a second tap can't undo it twice, and
                # take back every transaction that screen is claiming - a +1
                # may have booked several. The "Undone" screen replaces the
                # result, so the other offers go with it.
                self._undo = None
                self._list_offer = None
                self._repeat = None
                tids = list(cur[0])
                product = cur[1]
            else:
                # A row from the Recent page. Allowed well past the result
                # window - that is the whole point of the page - but still
                # only for ids the Pi itself published, never an arbitrary
                # one, and the row is claimed here so a double tap undoes it
                # once.
                row = next((h for h in self._history
                            if h["id"] == str(tid)), None)
                if row is None:
                    print(f"Undo ignored (stale or expired): {tid!r}")
                    return
                if str(tid) in self._undo_inflight:
                    print(f"Undo ignored (already running): {tid!r}")
                    return
                self._undo_inflight.add(str(tid))
                tids = [str(tid)]
                product = row["name"]
            gen = self._gen

        error = None
        undone = []
        handler = self._undo_handler
        if handler is None:
            error = "Undo unavailable"
        else:
            # Newest first, so a partial failure leaves the oldest bookings
            # standing rather than a hole in the middle of the history.
            for one in reversed(tids):
                try:
                    handler(one)
                    undone.append(one)
                    print(f"Undid transaction {one} ({product})")
                except Exception as e:  # GrocyError has a display-safe message
                    error = getattr(e, "user_message", None) or "Undo failed"
                    print(f"Undo failed for {one}: {e}")
                    break

        with self._lock:
            self._undo_inflight.difference_update(str(t) for t in tids)
            # Drop only what actually went back, whoever owns the screen now.
            # A row whose undo failed stays put so it can be tried again.
            self._forget_locked(undone)
            if gen != self._gen:
                # A new scan took over the screen while Grocy was working. The
                # undo itself went through (or failed) and is logged above, but
                # showing it now would clobber the scan in progress.
                return
            if error:
                self._show_timed_locked(Status.ERROR, "Undo failed", error, gen)
            else:
                self._show_timed_locked(Status.SUCCESS, "Undone", product, gen)

    # ------------------------------------------------------- shopping list

    def _handle_list(self, product_id):
        with self._lock:
            cur = self._list_offer
            if cur is None or cur[0] != product_id or time.monotonic() > cur[2]:
                print(f"Add to list ignored (stale or expired): {product_id!r}")
                return
            # Claim it so a double tap adds once. The confirmation screen
            # replaces the result, so the undo offer goes too - undoing a
            # consume after putting it on the list is the rare case, and the
            # list entry would be left behind anyway.
            self._list_offer = None
            self._print_offer = None
            self._undo = None
            self._repeat = None
            product = cur[1]
            gen = self._gen

        error = None
        handler = self._list_handler
        if handler is None:
            error = "Shopping list unavailable"
        else:
            try:
                handler(product_id)
                print(f"Added product {product_id} ({product}) to shopping list")
            except Exception as e:
                error = getattr(e, "user_message", None) or "Couldn't add to list"
                print(f"Add to list failed for {product_id}: {e}")

        with self._lock:
            if gen != self._gen:
                return  # a newer scan owns the screen now
            if error:
                self._show_timed_locked(Status.ERROR, "Not added", error, gen)
            else:
                self._show_timed_locked(Status.SUCCESS, "Added to list",
                                        product, gen)

    def _handle_print(self, product_id):
        """Print this product's label. Same shape as _handle_list: claim the
        offer first so a double tap prints once, then replace the screen with
        what happened.
        """
        with self._lock:
            cur = self._print_offer
            if cur is None or cur[0] != product_id or time.monotonic() > cur[2]:
                print(f"Print ignored (stale or expired): {product_id!r}")
                return
            self._print_offer = None
            self._list_offer = None
            product = cur[1]
            gen = self._gen

        error = None
        handler = self._print_handler
        if handler is None:
            error = "Printing unavailable"
        else:
            try:
                handler(product_id)
                print(f"Printed a label for product {product_id} ({product})")
            except Exception as e:
                error = getattr(e, "user_message", None) or "Couldn't print"
                print(f"Print failed for {product_id}: {e}")

        with self._lock:
            if gen != self._gen:
                return  # a newer scan owns the screen now
            if error:
                self._show_timed_locked(Status.ERROR, "Not printed", error, gen)
            else:
                self._show_timed_locked(Status.SUCCESS, "Label printed",
                                        product, gen)

    # ------------------------------------------------------------- repeat

    def _handle_repeat(self, token):
        """+1: do the same thing again and fold it into the screen on show."""
        with self._lock:
            cur = self._repeat
            if cur is None or cur[0] != token or time.monotonic() > cur[6]:
                print(f"Repeat ignored (stale or expired): {token!r}")
                return
            if self._repeat_busy:
                # Two taps landing together must add one, not two.
                print("Repeat ignored (one already in flight)")
                return
            self._repeat_busy = True
            _, barcode, action, spoiled, unit, product, _ = cur
            gen = self._gen
            title = self._title

        error = None
        result = None
        handler = self._repeat_handler
        if handler is None:
            error = "Repeat unavailable"
        else:
            try:
                result = handler(barcode, action, spoiled, unit)
            except Exception as e:
                error = getattr(e, "user_message", None) or "Couldn't add one"
                print(f"Repeat failed for {barcode}: {e}")

        with self._lock:
            self._repeat_busy = False
            if gen != self._gen:
                # A new scan owns the screen. The extra consume went through
                # and is logged, but showing it now would clobber that scan.
                return
            if error:
                self._show_timed_locked(Status.ERROR, "Not added", error, gen)
                return
            _, consumed, remaining, tid, _ = result
            self._total += consumed
            print(f"Repeated {barcode}: {self._total} total")
            # Every offer's window restarts, so the extra unit gets the same
            # chance to be undone as the first one did.
            expires = time.monotonic() + self.result_sec + UNDO_GRACE_SEC
            if tid:
                self._remember_locked(tid, product)
            if self._undo and tid:
                self._undo = (self._undo[0] + [str(tid)], product, expires)
            elif tid:
                self._undo = ([str(tid)], product, expires)
            elif self._undo:
                self._undo = (self._undo[0], product, expires)
            if self._list_offer:
                self._list_offer = (self._list_offer[0], product, expires)
            if self._repeat:
                self._repeat = cur[:6] + (expires,)
            self._publish_result_locked(title, product, remaining)

    def _show_timed_locked(self, status, title, body, gen):
        """Show a result main.py doesn't know about, then return to idle.

        main.py is usually parked in read_scan() by the time an undo finishes,
        so it can't be the one to publish idle afterwards. This screen owns its
        own timer; show_idle() stays quiet until the hold ends.
        """
        self._hold_until = time.monotonic() + self.result_sec
        self._publish(status, title, body, timeout_ms=self.result_ms)
        timer = threading.Timer(self.result_sec, self._finish_hold, args=(gen,))
        timer.daemon = True
        timer.start()

    def _finish_hold(self, gen):
        with self._lock:
            if gen != self._gen:
                return  # a newer scan owns the screen now
            self._hold_until = 0.0
            self._publish_idle_locked()

    def close(self):
        try:
            self.client.publish(self.avail, "offline", qos=1, retain=True)
            self.client.loop_stop()
            self.client.disconnect()
        except Exception:
            pass
