"""Disk-backed queue for scans Grocy never got.

There are two kinds of failed scan, and they deserve opposite treatment:

  Grocy answered and said no (unknown barcode, nothing in stock). That is a
  real answer. It goes on screen and is forgotten.

  Grocy was never reached at all (wifi blip, broker down, server restarting,
  timeout). The item is still gone from the shelf, so forgetting the scan
  leaves stock drifting upward with no trace of why. Those are appended here
  and replayed, oldest first, once Grocy answers again.

GrocyError.server_side is what tells the two apart, so the split costs nothing
new: grocy_client already makes exactly this distinction for the scanner's
beeps.

The file is JSON Lines, rewritten whole on every change and swapped into place
with os.replace, so a power cut leaves either the old queue or the new one and
never a half-written mix. A torn line from an older crash is skipped on load
rather than failing the service: one lost scan beats a Pi that won't start.
"""
import json
import os
import sys
import threading
import time

# A queue this deep means Grocy has been unreachable for a very long time.
# Past it, new scans are refused loudly rather than growing the file forever.
DEFAULT_MAX_ITEMS = 500


class ScanQueue:
    """FIFO of pending consumes, persisted to `path`.

    Safe to use from several threads: the scan loop appends, the flusher pops.
    """

    def __init__(self, path, max_items=DEFAULT_MAX_ITEMS):
        self.path = path
        self.max_items = int(max_items)
        self._lock = threading.Lock()
        self._items = self._load()
        if self._items:
            print(f"Scan queue: {len(self._items)} scan(s) waiting for Grocy")

    def __len__(self):
        with self._lock:
            return len(self._items)

    # ----------------------------------------------------------- persistence

    def _load(self):
        try:
            with open(self.path) as f:
                items = []
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except ValueError:
                        # Torn last line from a crash mid-write. Everything
                        # before it is still good.
                        print(f"Scan queue: skipping unreadable entry in {self.path}",
                              file=sys.stderr)
                        continue
                    if isinstance(obj, dict) and obj.get("barcode"):
                        items.append(obj)
                return items
        except FileNotFoundError:
            return []
        except OSError as e:
            print(f"Scan queue: cannot read {self.path}: {e}", file=sys.stderr)
            return []

    def _save_locked(self):
        """Rewrite the file atomically. Caller holds the lock."""
        directory = os.path.dirname(os.path.abspath(self.path))
        tmp = f"{self.path}.tmp"
        try:
            os.makedirs(directory, exist_ok=True)
            with open(tmp, "w") as f:
                for item in self._items:
                    f.write(json.dumps(item) + "\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
        except OSError as e:
            # The in-memory queue is still correct, so the current run keeps
            # working; only a reboot would lose it.
            print(f"Scan queue: cannot write {self.path}: {e}", file=sys.stderr)

    # ---------------------------------------------------------------- access

    def add(self, barcode, amount=1, spoiled=False, action="consume"):
        """Append a scan.

        `action` is what the scan was going to do ("consume" or "open"), so a
        replay repeats the user's intent rather than assuming a consume.

        Returns the new queue depth, or None if the queue is full and the scan
        was refused.
        """
        with self._lock:
            if len(self._items) >= self.max_items:
                print(f"Scan queue: full at {self.max_items}, dropping {barcode}",
                      file=sys.stderr)
                return None
            self._items.append({
                "barcode": barcode,
                "amount": amount,
                "spoiled": bool(spoiled),
                "action": action,
                "ts": int(time.time()),
            })
            self._save_locked()
            return len(self._items)

    def peek(self):
        """The oldest pending scan as a plain dict, or None."""
        with self._lock:
            return dict(self._items[0]) if self._items else None

    def done(self, item):
        """Drop `item` from the head, if it is still there.

        Matching on contents rather than trusting position keeps a replay from
        eating a scan that arrived while Grocy was being called.
        """
        with self._lock:
            if (self._items
                    and self._items[0].get("ts") == item.get("ts")
                    and self._items[0].get("barcode") == item.get("barcode")):
                self._items.pop(0)
                self._save_locked()
            return len(self._items)


class QueueFlusher(threading.Thread):
    """Replays queued scans whenever Grocy looks reachable again.

    Wakes on a timer, or immediately when poke() is called - a successful live
    scan is the best possible evidence that the backlog can go through now, so
    main.py pokes after each one instead of waiting out the interval.
    """

    def __init__(self, queue, replay, on_synced=None, interval=30.0):
        """`replay(item)` repeats one queued scan and raises on failure.

        It is handed the whole item rather than unpacked arguments so a new
        field (a new action, say) doesn't change this signature.
        """
        super().__init__(daemon=True)
        self.queue = queue
        self.replay = replay
        self.on_synced = on_synced
        self.interval = float(interval)
        self._wake = threading.Event()
        self._stopping = threading.Event()

    def poke(self):
        """Try the backlog now rather than at the next tick."""
        self._wake.set()

    def stop(self):
        self._stopping.set()
        self._wake.set()

    def run(self):
        while not self._stopping.is_set():
            self._wake.wait(self.interval)
            self._wake.clear()
            if self._stopping.is_set():
                return
            self._drain()

    def _drain(self):
        synced = 0
        while not self._stopping.is_set():
            item = self.queue.peek()
            if item is None:
                break
            try:
                self.replay(item)
            except Exception as e:
                if getattr(e, "server_side", False):
                    # Still unreachable. Leave the backlog alone and let the
                    # next tick try again; order is preserved either way.
                    break
                # Grocy answered and refused it. Replaying forever won't change
                # that answer, so drop it rather than block everything behind.
                print(f"Scan queue: dropping {item['barcode']}: {e}",
                      file=sys.stderr)
                self.queue.done(item)
                continue
            depth = self.queue.done(item)
            synced += 1
            print(f"Scan queue: replayed {item['barcode']} ({depth} left)")
        if synced and self.on_synced:
            self.on_synced(synced, len(self.queue))
