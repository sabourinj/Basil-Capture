#!/usr/bin/env python3
"""Basil Capture - barcode -> Grocy consume -> MQTT status.

Reads scans from a USB HID barcode scanner, consumes the matching product in
Grocy, and publishes a status message over MQTT that the SenseCAP Indicator D1
subscribes to and displays. The Indicator can send three things back: a tap on
its Undo button (reverts the last scan in Grocy), a tap on its Add-to-list button
(puts the last scanned product on the Grocy shopping list) and a new
result-screen time from its Settings slider. All are handled inside Display; see
display.py.
"""
import argparse
import sys

import yaml

from basil_capture.barcode_reader import BarcodeReader
from basil_capture.grocy_client import GrocyClient, GrocyError
from basil_capture.display import Display
from basil_capture.scan_queue import ScanQueue, QueueFlusher


def load_config(path):
    with open(path) as f:
        return yaml.safe_load(f)


def open_scanner(s, b):
    """Build the reader for scanner.mode: 'hid' (default) or 'ssi'.

    hid  USB HID Keyboard mode, read via evdev. One-way: no host beeps.
    ssi  Zebra/Symbol "SSI over USB CDC" mode, read as a serial port. Two-way:
         the Pi sounds distinct beeps for each outcome (see ssi_scanner.py).
    """
    mode = str(s.get("mode", "hid")).lower()
    common = dict(min_length=b["scan_min_length"],
                  reject_patterns=b.get("reject_patterns"))
    if mode == "ssi":
        # Imported here so HID-only installs don't need pyserial.
        from basil_capture.ssi_scanner import SsiScanner
        return SsiScanner(s["device_path"], beeps=s.get("beeps"), **common)
    if mode == "hid":
        return BarcodeReader(s["device_path"], **common)
    raise ValueError(f"scanner.mode must be 'hid' or 'ssi', not {mode!r}")


def main():
    parser = argparse.ArgumentParser(description="Basil Capture barcode consume service")
    parser.add_argument("-c", "--config", default="config.yaml",
                        help="path to config.yaml (default: ./config.yaml)")
    args = parser.parse_args()

    cfg = load_config(args.config)
    g, s, b = cfg["grocy"], cfg["scanner"], cfg["behavior"]

    display = Display(cfg["mqtt"], b.get("result_display_sec", 5.0))
    grocy = GrocyClient(g["base_url"], g["api_key"], timeout=b["consume_timeout_sec"])
    try:
        reader = open_scanner(s, b)
    except OSError as e:  # FileNotFoundError, PermissionError, SerialException
        display.show_error("Scanner not found")
        print(f"ERROR: could not open scanner at {s['device_path']}: {e}",
              file=sys.stderr)
        display.close()
        sys.exit(1)

    def undo(transaction_id):
        # Undo requests arrive on an MQTT worker thread; Display validates them
        # and calls this to do the actual Grocy undo. reader.beep() is
        # thread-safe and a no-op in HID mode.
        try:
            grocy.undo_transaction(transaction_id)
        except Exception:
            reader.beep("undo_error")
            raise
        reader.beep("undo")

    display.set_undo_handler(undo)

    def add_to_list(product_id):
        # Same threading story as undo() above.
        try:
            grocy.add_to_shopping_list(
                product_id,
                list_id=g.get("shopping_list_id", 1),
                amount=g.get("shopping_list_amount", 1),
            )
        except Exception:
            reader.beep("list_error")
            raise
        reader.beep("list")

    display.set_list_handler(add_to_list)

    def print_label(product_id):
        # Grocy hands the job to its own label-printer webhook, so a success
        # here means Grocy accepted it, not that paper came out.
        try:
            grocy.print_label(product_id)
        except Exception:
            reader.beep("list_error")
            raise
        reader.beep("list")

    display.set_print_handler(print_label)

    def repeat(barcode, action, spoiled, amount):
        # The +1 button on a result screen: one more of the same, with the
        # action the original scan used rather than the mode set right now.
        try:
            if action == "open":
                result = grocy.open_by_barcode(barcode, amount=amount)
            else:
                result = grocy.consume_by_barcode(barcode, amount=amount,
                                                  spoiled=spoiled)
        except Exception:
            reader.beep("error")
            raise
        reader.beep("success")
        return result

    display.set_repeat_handler(repeat)

    # Scans that never reached Grocy are kept on disk and replayed, so a wifi
    # blip costs accuracy in the log rather than in stock. See scan_queue.py.
    queue = ScanQueue(b.get("offline_queue_path", "scan_queue.jsonl"),
                      max_items=b.get("offline_queue_max", 500))

    def replay(item):
        # Repeat what the scan was going to do, not just a consume: an
        # "opened" scan made during an outage is still an open.
        if item.get("action") == "open":
            grocy.open_by_barcode(item["barcode"], amount=item.get("amount", 1))
        else:
            grocy.consume_by_barcode(item["barcode"],
                                     amount=item.get("amount", 1),
                                     spoiled=item.get("spoiled", False))

    def on_synced(count, left):
        item = "scan" if count == 1 else "scans"
        print(f"Synced {count} queued {item} to Grocy ({left} left)")
        display.publish_queue_depth(left)
        display.show_notice("Synced", f"{count} queued {item}")
        reader.beep("success")

    flusher = QueueFlusher(queue, replay, on_synced=on_synced,
                           interval=b.get("offline_queue_retry_sec", 30))
    flusher.start()
    # Publish the depth once at startup so Home Assistant shows a backlog
    # carried over from a previous run, not just one created in this one.
    display.publish_queue_depth(len(queue))

    reader.grab()
    reader.beep("ready")
    display.show_idle()
    # Only now - scanner open and grabbed - does the Indicator leave its
    # Starting Up screen.
    display.mark_ready()
    print("Scanner service started. Waiting for scans...")

    try:
        # The result screen is a WAIT, not a sleep. Scanning during it cuts the
        # screen short and processes the new item immediately.
        #
        # This is not just a nicety. A blocking sleep leaves the scanner's fd
        # unread, and the kernel keeps buffering keystrokes - so scans made
        # during the window were never actually ignored, they replayed
        # afterwards as a backlog, each with its own full-length result screen.
        # Longer result_display_sec made that worse, and an overflowing buffer
        # could drop an Enter and splice two barcodes into one.
        pending = reader.read_scan()
        while pending is not None:
            barcode, pending = pending, None
            print(f"Scanned: {barcode}")
            # Read the mode per scan, like result_sec: a display can change it
            # between any two scans.
            mode = display.scan_mode
            if reader.is_rejected(barcode):
                # e.g. a URL QR code. Never sent to Grocy, but still shown as an
                # error so the scan doesn't look like it went unnoticed.
                print("  rejected: matches reject_patterns", file=sys.stderr)
                display.show_error("Not a product code")
                reader.beep("rejected")
            elif mode == "inventory":
                # Inventory books nothing at all: it says what the item is and
                # offers the shopping list and a label. Nothing is queued when
                # it fails either - a lookup that didn't happen left no stock
                # on the shelf to account for.
                display.show_scanning(barcode)
                try:
                    product, stock, product_id = grocy.lookup_by_barcode(barcode)
                    print(f"  looked up {product} ({stock} in stock)")
                    display.show_found(product, stock, product_id=product_id)
                    reader.beep("success")
                except GrocyError as e:
                    print(f"  lookup failed: {e}", file=sys.stderr)
                    reader.beep("server_error" if e.server_side else "error")
                    display.show_error(e.user_message)
            else:
                # Show "Identifying product..." BEFORE the Grocy round-trip, not
                # after. The consume POST plus the details GET can take a second
                # or more, and without this the screen sits on "Ready to Scan"
                # the whole time, so a scan looks like it did nothing.
                action = "open" if mode == "opened" else "consume"
                spoiled = g.get("spoil_on_consume", False) or mode == "discard"
                amount = g["consume_amount"]
                title = ("Opened" if action == "open"
                         else "Discarded" if spoiled else "Consumed")
                display.show_scanning(barcode)
                try:
                    if action == "open":
                        (product, consumed, remaining, undo_id,
                         product_id) = grocy.open_by_barcode(barcode,
                                                             amount=amount)
                    else:
                        (product, consumed, remaining, undo_id,
                         product_id) = grocy.consume_by_barcode(
                            barcode, amount=amount, spoiled=spoiled)
                    print(f"  {title.lower()} {consumed} x {product}"
                          f" ({remaining} remaining) [transaction {undo_id}]")
                    display.show_success(product, consumed, remaining,
                                         undo_id=undo_id,
                                         product_id=product_id,
                                         title=title, barcode=barcode,
                                         action=action, spoiled=spoiled,
                                         unit=amount)
                    reader.beep("success")
                    # The item is booked, so a one-shot mode is spent: back
                    # to Consume before the next scan can inherit it.
                    display.reset_scan_mode()
                    # Grocy just answered, so anything held back from an
                    # earlier outage can go now instead of at the next tick.
                    flusher.poke()
                except GrocyError as e:
                    print(f"  error: {e}", file=sys.stderr)
                    # Distinct tones: "Grocy said no to this item" vs "Grocy
                    # is unreachable, it's not the item's fault".
                    reader.beep("server_error" if e.server_side else "error")
                    if not e.server_side:
                        display.show_error(e.user_message)
                    else:
                        # The item left the shelf whether or not the server
                        # heard about it. Keep the scan instead of dropping it.
                        depth = queue.add(barcode, amount=amount,
                                          spoiled=spoiled, action=action)
                        if depth is None:
                            display.show_error("Queue full")
                        else:
                            print(f"  queued for retry ({depth} waiting)")
                            display.publish_queue_depth(depth)
                            display.show_queued(depth)
                            # The item left the shelf even though Grocy has
                            # not heard yet, and the queue already carries the
                            # mode it was scanned in, so this one is spent too.
                            display.reset_scan_mode()

            # display.result_sec follows the Indicator's Settings slider, so it
            # is read fresh each time rather than once at startup. The Undo
            # button is offered for this same span.
            pending = reader.read_scan(timeout=display.result_sec)
            if pending is None:
                # No-op while an "Undone" result is still up: Display ends that
                # one itself, because we may be parked in the read below by the
                # time an undo finishes.
                display.show_idle()
                pending = reader.read_scan()
    except KeyboardInterrupt:
        pass
    finally:
        flusher.stop()
        reader.ungrab()
        display.close()
        print("\nStopped.")


if __name__ == "__main__":
    main()
