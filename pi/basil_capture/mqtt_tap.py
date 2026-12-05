"""A read-only tap on the Pi's MQTT traffic, for the web admin page.

The admin page runs as its own service and knows nothing about what the
scanner is doing: it can tell you which commit is checked out, but not
whether the thing it just restarted came back, nor what mode it is in. This
subscribes to the same topics the displays use and keeps the last few
messages in memory, so the page can answer both.

It only ever SUBSCRIBES. No publish, no birth message, no Last Will - a
second client announcing itself on the Pi's availability topic would have
Home Assistant and both displays believing in a scanner that isn't there.
For the same reason it connects under its own client id: MQTT brokers
disconnect the older of two clients sharing one, so borrowing the capture
service's id would knock the real scanner off the broker every time this
page started.

The log lives in memory, so restarting the web server clears it. That is
the intended trade: nothing here is worth a file on the SD card.
"""
import json
import threading
import time
from collections import deque

import paho.mqtt.client as mqtt

# Roughly a screenful at a glance, and a few minutes of a busy shelf.
LOG_LEN = 200
# A status message is about 250 bytes; the cap is for anything that isn't.
PAYLOAD_MAX = 400
# paho retries a connection for ever and says nothing while it does, so
# "connecting" would be the page's answer all day for a broker that is off.
# Past this, say so instead.
CONNECT_GRACE_SEC = 20

# How the displays label each mode, so the page agrees with the hardware.
MODE_NAMES = {
    "consume": "Consume",
    "opened": "Opened",
    "discard": "Discard",
    "inventory": "Inventory",
}

# Statuses the Pi publishes, in the page's words.
STATUS_NAMES = {
    "idle": "Ready to scan",
    "scanning": "Identifying product",
    "success": "Consumed",
    "found": "Looked up",
    "queued": "Queued for Grocy",
    "error": "Error",
    "offline": "Offline",
}


def wildcard_for(topic):
    """The subtree a topic lives in: basil/capture/status -> basil/capture/#

    Everything the Pi and the displays say to each other hangs off one
    prefix, so one wildcard is the whole conversation - including topics
    added to the firmware after this was written.
    """
    head = topic.rsplit("/", 1)[0] if "/" in topic else topic
    return head + "/#"


class MqttTap:
    """Subscribes to the capture topics and remembers what it hears."""

    def __init__(self, cfg):
        self._cfg = dict(cfg or {})
        self._lock = threading.Lock()
        self._log = deque(maxlen=LOG_LEN)
        self._latest = {}
        self._connected = False
        self._error = None
        self._started = None

        self.status_topic = self._cfg.get("status_topic",
                                          "basil/capture/status")
        self.avail_topic = self._cfg.get("availability_topic",
                                         "basil/capture/availability")
        self.scan_mode_topic = self._cfg.get(
            "scan_mode_topic", "basil/capture/settings/scan_mode")
        self.queue_topic = self._cfg.get("queue_topic",
                                         "basil/capture/queue_depth")
        self.result_sec_topic = self._cfg.get(
            "result_sec_topic", "basil/capture/settings/result_sec")
        self.subscription = wildcard_for(self.status_topic)

        self.client = mqtt.Client(
            # Its own id - see the module docstring.
            client_id=self._cfg.get("client_id", "basil-capture-pi") + "-web",
            protocol=mqtt.MQTTv311,
        )
        if self._cfg.get("username"):
            self.client.username_pw_set(self._cfg["username"],
                                        self._cfg.get("password", ""))
        self.client.on_connect = self._on_connect
        self.client.on_disconnect = self._on_disconnect
        self.client.on_message = self._on_message

    # -------------------------------------------------------------- lifecycle

    def start(self):
        """Connect in the background and keep reconnecting.

        connect_async, not connect: a broker that is down must not stop the
        admin page from coming up. Being unable to reach it is a line on the
        page, not a dead service - this is the one part of the page that
        isn't needed to fix the Pi.
        """
        with self._lock:
            self._started = time.monotonic()
        try:
            self.client.connect_async(self._cfg["host"],
                                      int(self._cfg.get("port", 1883)),
                                      keepalive=30)
            self.client.loop_start()
        except (OSError, KeyError, ValueError) as e:
            with self._lock:
                self._error = str(e)

    def stop(self):
        try:
            self.client.loop_stop()
            self.client.disconnect()
        except Exception:       # noqa: BLE001 - shutting down regardless
            pass

    # ----------------------------------------------------------- MQTT callbacks

    def _on_connect(self, client, userdata, flags, rc):
        if rc == 0:
            # Re-subscribe on every connect: with a clean session the broker
            # forgets the subscription when we drop.
            client.subscribe(self.subscription, qos=1)
            with self._lock:
                self._connected = True
                self._error = None
        else:
            with self._lock:
                self._connected = False
                self._error = f"broker refused the connection (code {rc})"

    def _on_disconnect(self, client, userdata, rc):
        with self._lock:
            self._connected = False
            if rc != 0 and not self._error:
                self._error = "lost the connection to the broker"

    def _on_message(self, client, userdata, msg):
        self.record(msg.topic,
                    msg.payload.decode("utf-8", "replace"),
                    retained=bool(msg.retain))

    # -------------------------------------------------------------- the record

    def record(self, topic, payload, retained=False, when=None):
        """Note one message. Split out from the callback so it can be tested."""
        entry = {
            "t": time.time() if when is None else when,
            "topic": topic,
            "payload": payload[:PAYLOAD_MAX],
            "retained": retained,
        }
        with self._lock:
            self._log.append(entry)
            self._latest[topic] = entry

    @property
    def capacity(self):
        """How many messages are kept, for the page to say so."""
        return self._log.maxlen

    def log(self):
        """Every message held, newest first."""
        with self._lock:
            return list(reversed(self._log))

    def _payload(self, topic):
        entry = self._latest.get(topic)
        return entry["payload"] if entry else None

    def snapshot(self):
        """What the page shows about the scanner, all of it optional.

        Every value can be None: the broker may be unreachable, or reachable
        but with nothing retained yet (a broker that was wiped, say). The
        page renders a dash rather than guessing.
        """
        with self._lock:
            connected, error = self._connected, self._error
            started = self._started
            latest = dict(self._latest)
            history = list(reversed(self._log))

        def payload(topic):
            entry = latest.get(topic)
            return entry["payload"] if entry else None

        status = {}
        raw = payload(self.status_topic)
        if raw:
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    status = parsed
            except ValueError:
                pass

        mode = payload(self.scan_mode_topic)
        state = str(status.get("status") or "") or None
        queue = payload(self.queue_topic)
        try:
            queue = int(queue) if queue is not None else None
        except ValueError:
            queue = None

        # "Last item" outlives the screen that announced it: the result is
        # up for five seconds and the page is unlikely to be open for those
        # five, so the newest status alone would read "Scan to look up" all
        # day. Walk back instead to the last screen that said something -
        # a product, or the error that happened after it.
        last, last_at = None, None
        for entry in history:
            if entry["topic"] != self.status_topic:
                continue
            try:
                past = json.loads(entry["payload"])
            except ValueError:
                continue
            if not isinstance(past, dict):
                continue
            if past.get("product"):
                last, last_at = past["product"], past.get("ts")
                break
            if past.get("status") == "error" and past.get("body"):
                last, last_at = past["body"], past.get("ts")
                break

        if not connected and not error and started is not None:
            waited = time.monotonic() - started
            if waited > CONNECT_GRACE_SEC:
                host = self._cfg.get("host", "the broker")
                error = f"no answer from {host}"

        return {
            "connected": connected,
            "error": error,
            "mode": mode,
            "mode_name": MODE_NAMES.get(mode or "", mode),
            "status": state,
            "status_name": STATUS_NAMES.get(state or "", state),
            "last": last,
            "at": last_at,
            "queue": queue,
            "online": payload(self.avail_topic) == "online",
            "available": payload(self.avail_topic),
            "result_sec": payload(self.result_sec_topic),
        }
