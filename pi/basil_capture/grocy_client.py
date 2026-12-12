"""Thin Grocy REST client for barcode-based stock consumption and its undo.

Verified against the Grocy 4.6.0 OpenAPI spec:
  POST /stock/products/by-barcode/{barcode}/consume
    body: {"amount": <num>, "transaction_type": "consume", "spoiled": <bool>}
    200 -> JSON ARRAY of booking objects
    400 -> {"error_message": "..."}  (unknown barcode, amount > stock, etc.)
  GET  /stock/products/by-barcode/{barcode}  -> {"product": {"name": ...}, ...}

Added for undo (endpoint is listed in Grocy's OpenAPI spec; NOT yet exercised
against a live 4.6.0 instance, so these two points still need a real test):
  POST /stock/transactions/{transactionId}/undo
    reverts every booking in the transaction at once. A single consume can span
    several stock entries, which makes several bookings, so undoing the
    transaction is the one call that puts everything back.
  The consume response's booking objects are expected to carry `transaction_id`.
  If they don't, consume_by_barcode returns None for it and the Indicator never
  shows an Undo button (it fails closed rather than offering a dead button).

Added for the "add to shopping list" button:
  POST /stock/shoppinglist/add-product
    body: {"product_id": <int>, "list_id": <int>, "product_amount": <num>}
    204 -> added (if the product is already on the list Grocy bumps its amount)
  The product id comes from the same GET by-barcode call that supplies the name
  (`product.id`). If that lookup fails there is no id, and the Indicator never
  shows the button.

Added for leftovers (Basil's Scan screen creates them, one product each,
flagged with the `leftover` checkbox userfield on products):
  GET    /userfields/products/{productId}  -> {"leftover": "1", ...}
  DELETE /objects/products/{productId}     -> 204
  When a consume takes the last of a flagged product, the product is deleted
  quietly. That consume then offers no Undo (there is nothing left to put the
  stock back on) and no "add to shopping list" (nobody buys leftovers).

Thread safety: the undo runs on an MQTT worker thread while the main loop may be
consuming, and requests.Session isn't documented as thread-safe, so every HTTP
call goes through one lock.
"""
import sys
import threading
from urllib.parse import quote

import requests


class GrocyError(Exception):
    """Raised on a 400 or network failure. `.user_message` is display-safe.

    `.server_side` is True when Grocy couldn't be reached or failed itself
    (timeout, network, non-400 status) rather than refusing the request (400:
    unknown barcode, out of stock). The scanner beeps differently for each, so
    "try again later" never sounds like "this item is wrong".
    """
    def __init__(self, message, user_message=None, server_side=False):
        super().__init__(message)
        self.user_message = user_message or message
        self.server_side = server_side


class GrocyClient:
    def __init__(self, base_url, api_key, timeout=5):
        self.base_url = base_url.rstrip("/")
        self.session = requests.Session()
        self.session.headers.update({
            "GROCY-API-KEY": api_key,
            "Content-Type": "application/json",
        })
        self.timeout = timeout
        self._lock = threading.Lock()

    def consume_by_barcode(self, barcode, amount=1, spoiled=False):
        """Consume stock by barcode.

        Returns (product_name, consumed_amount, remaining, transaction_id,
        product_id) on success, where `remaining` is the stock left AFTER this
        consume, or None if the stock lookup failed. None and 0 mean different
        things - see _product_details. `transaction_id` is a string, or None if
        Grocy's response didn't include one (no undo is offered in that case).
        `product_id` is a string, or None if the lookup failed (no "add to
        shopping list" is offered in that case).

        Raises GrocyError on failure.
        """
        url = f"{self.base_url}/stock/products/by-barcode/{barcode}/consume"
        payload = {
            "amount": amount,
            "transaction_type": "consume",
            "spoiled": spoiled,
        }
        try:
            with self._lock:
                r = self.session.post(url, json=payload, timeout=self.timeout)
        except requests.Timeout:
            raise GrocyError("Timeout", "Server timeout", server_side=True)
        except requests.RequestException as e:
            raise GrocyError(f"Network error: {e}", "Network error", server_side=True)

        if r.status_code == 200:
            # 200 body is an ARRAY of booking objects.
            try:
                bookings = r.json()
            except ValueError:
                bookings = []
            consumed = sum(abs(b.get("amount", 0)) for b in bookings) or amount
            transaction_id = self._transaction_id(bookings)
            if transaction_id is None:
                print("  warning: consume response had no transaction_id; "
                      "no undo will be offered for this scan", file=sys.stderr)
            name, remaining, product_id = self._product_details(barcode)
            if remaining == 0 and product_id and self._delete_if_leftover(product_id):
                transaction_id, product_id = None, None
            return name, consumed, remaining, transaction_id, product_id

        if r.status_code == 400:
            msg = self._err(r)
            raise GrocyError(msg, self._friendly_400(msg))

        raise GrocyError(f"HTTP {r.status_code}", f"Error {r.status_code}",
                         server_side=True)

    def undo_transaction(self, transaction_id):
        """POST /stock/transactions/{id}/undo - revert a whole consume.

        Raises GrocyError on failure (already undone, unknown id, network).
        """
        url = (f"{self.base_url}/stock/transactions/"
               f"{quote(str(transaction_id), safe='')}/undo")
        try:
            with self._lock:
                r = self.session.post(url, timeout=self.timeout)
        except requests.Timeout:
            raise GrocyError("Timeout", "Server timeout", server_side=True)
        except requests.RequestException as e:
            raise GrocyError(f"Network error: {e}", "Network error", server_side=True)

        # Grocy answers a successful undo with an empty body; accept 200 or 204.
        if r.status_code in (200, 204):
            return

        if r.status_code == 400:
            msg = self._err(r)
            raise GrocyError(msg, self._friendly_undo_400(msg))

        raise GrocyError(f"HTTP {r.status_code}", f"Error {r.status_code}",
                         server_side=True)

    def open_by_barcode(self, barcode, amount=1):
        """POST /stock/products/{id}/open - mark stock opened, without consuming.

        Returns the same 5-tuple as consume_by_barcode - (name, amount,
        remaining, transaction_id, product_id) - so the scan loop can treat
        opening and consuming identically, Undo included: Grocy records an
        open as a transaction like any other.

        Raises GrocyError. Unlike _product_details, the barcode lookup here
        raises rather than falling back: opening the wrong thing because we
        couldn't identify it would be worse than refusing.
        """
        name, product_id = self._lookup_product(barcode)
        url = (f"{self.base_url}/stock/products/"
               f"{quote(str(product_id), safe='')}/open")
        try:
            with self._lock:
                r = self.session.post(url, json={"amount": amount},
                                      timeout=self.timeout)
        except requests.Timeout:
            raise GrocyError("Timeout", "Server timeout", server_side=True)
        except requests.RequestException as e:
            raise GrocyError(f"Network error: {e}", "Network error", server_side=True)

        if r.status_code in (200, 204):
            try:
                bookings = r.json()
            except ValueError:
                bookings = []
            if not isinstance(bookings, list):
                bookings = []
            transaction_id = self._transaction_id(bookings)
            _, remaining, _ = self._product_details(barcode)
            return name, amount, remaining, transaction_id, product_id

        if r.status_code == 400:
            msg = self._err(r)
            # Grocy refuses an open when the product doesn't track opened
            # state or has nothing in stock. Both are about this item, so
            # neither is server_side: retrying would give the same answer.
            raise GrocyError(msg, self._friendly_open_400(msg))

        raise GrocyError(f"HTTP {r.status_code}", f"Error {r.status_code}",
                         server_side=True)

    def _lookup_product(self, barcode):
        """(name, product_id) for a barcode, raising rather than guessing."""
        data = self._fetch_by_barcode(barcode)
        product = (data.get("product") or {}) if isinstance(data, dict) else {}
        pid = product.get("id")
        if pid is None:
            raise GrocyError("No product id", "Unknown barcode")
        return product.get("name", barcode), str(pid)

    def lookup_by_barcode(self, barcode):
        """(name, stock_amount, product_id) - a look, and nothing booked.

        Inventory mode's whole job. Unlike _product_details this raises on a
        barcode Grocy doesn't know: here the lookup IS the result, so falling
        back to the raw barcode would draw a screen that looks like a find.
        """
        data = self._fetch_by_barcode(barcode)
        product = (data.get("product") or {}) if isinstance(data, dict) else {}
        pid = product.get("id")
        if pid is None:
            raise GrocyError("No product id", "Unknown barcode")
        return (product.get("name", barcode),
                self._to_number(data.get("stock_amount")), str(pid))

    def print_label(self, product_id):
        """GET /stock/products/{id}/printlabel - ask Grocy to print a label.

        Grocy hands the job to whatever LABEL_PRINTER_WEBHOOK it is configured
        with, so all we learn is whether Grocy accepted it. Needs
        FEATURE_FLAG_LABELPRINTER on the Grocy side; without it this 400s and
        the display says so.
        """
        url = f"{self.base_url}/stock/products/{int(product_id)}/printlabel"
        try:
            with self._lock:
                r = self.session.get(url, timeout=self.timeout)
        except requests.Timeout:
            raise GrocyError("Timeout", "Server timeout", server_side=True)
        except requests.RequestException as e:
            raise GrocyError(f"Network error: {e}", "Network error", server_side=True)

        if r.status_code in (200, 204):
            return
        if r.status_code in (400, 404):
            raise GrocyError(f"HTTP {r.status_code}: {self._err(r)}",
                             "No label printer")
        raise GrocyError(f"HTTP {r.status_code}", f"Error {r.status_code}",
                         server_side=True)

    def _fetch_by_barcode(self, barcode):
        """The by-barcode GET, raising a friendly GrocyError on anything but
        a product. Shared by every path that must not guess at the answer."""
        url = f"{self.base_url}/stock/products/by-barcode/{barcode}"
        try:
            with self._lock:
                r = self.session.get(url, timeout=self.timeout)
        except requests.Timeout:
            raise GrocyError("Timeout", "Server timeout", server_side=True)
        except requests.RequestException as e:
            raise GrocyError(f"Network error: {e}", "Network error", server_side=True)

        if r.status_code == 200:
            try:
                return r.json()
            except ValueError:
                raise GrocyError("Bad lookup response", "Unknown barcode")

        if r.status_code in (400, 404):
            raise GrocyError(f"HTTP {r.status_code}", "Unknown barcode")

        raise GrocyError(f"HTTP {r.status_code}", f"Error {r.status_code}",
                         server_side=True)

    @staticmethod
    def _friendly_open_400(msg):
        low = (msg or "").lower()
        if "stock" in low:
            return "None in stock"
        if "opened" in low or "tare" in low:
            return "Can't be opened"
        return (msg or "Couldn't open")[:40]

    def add_to_shopping_list(self, product_id, list_id=1, amount=1):
        """POST /stock/shoppinglist/add-product - put a product on a list.

        Raises GrocyError on failure (unknown product or list, network).
        """
        url = f"{self.base_url}/stock/shoppinglist/add-product"
        payload = {
            "product_id": int(product_id),
            "list_id": int(list_id),
            "product_amount": amount,
        }
        try:
            with self._lock:
                r = self.session.post(url, json=payload, timeout=self.timeout)
        except requests.Timeout:
            raise GrocyError("Timeout", "Server timeout", server_side=True)
        except requests.RequestException as e:
            raise GrocyError(f"Network error: {e}", "Network error", server_side=True)

        if r.status_code in (200, 204):
            return

        if r.status_code == 400:
            msg = self._err(r)
            raise GrocyError(msg, msg[:40])

        raise GrocyError(f"HTTP {r.status_code}", f"Error {r.status_code}",
                         server_side=True)

    def _delete_if_leftover(self, product_id):
        """Delete a product flagged `leftover` once it's eaten; True if it went.

        Best effort and silent: any failure leaves the product in place (Basil
        sweeps up eaten leftovers on its next sync anyway).
        """
        pid = quote(str(product_id), safe="")
        try:
            with self._lock:
                r = self.session.get(f"{self.base_url}/userfields/products/{pid}",
                                     timeout=self.timeout)
            if r.status_code != 200:
                return False
            flag = str((r.json() or {}).get("leftover") or "").strip().lower()
            if flag not in ("1", "1.0", "true"):
                return False
            with self._lock:
                r = self.session.delete(f"{self.base_url}/objects/products/{pid}",
                                        timeout=self.timeout)
            if r.status_code in (200, 204):
                print(f"  leftover product {product_id} finished; deleted it")
                return True
            print(f"  warning: couldn't delete finished leftover {product_id}: "
                  f"HTTP {r.status_code}", file=sys.stderr)
        except (requests.RequestException, ValueError, AttributeError) as e:
            print(f"  warning: couldn't check leftover {product_id}: {e}",
                  file=sys.stderr)
        return False

    @staticmethod
    def _transaction_id(bookings):
        """First transaction_id found in the booking objects, as a string."""
        for b in bookings:
            tid = b.get("transaction_id") if isinstance(b, dict) else None
            if tid:
                return str(tid)
        return None

    def _product_details(self, barcode):
        """GET /stock/products/by-barcode/{barcode}
        -> (product.name, stock_amount, product.id)

        Called AFTER the consume POST, so stock_amount is what's left rather
        than what was there before.

        Falls back to (barcode, None, None) on any failure. None is deliberately
        distinct from 0: 0 means "you just took the last one", None means "we
        couldn't find out", and the display shows nothing at all for None
        rather than claiming the shelf is empty.
        """
        try:
            url = f"{self.base_url}/stock/products/by-barcode/{barcode}"
            with self._lock:
                r = self.session.get(url, timeout=self.timeout)
            if r.status_code == 200:
                data = r.json()
                product = data.get("product") or {}
                name = product.get("name", barcode)
                pid = product.get("id")
                return (name, self._to_number(data.get("stock_amount")),
                        str(pid) if pid is not None else None)
        except (requests.RequestException, ValueError):
            pass
        return barcode, None, None

    @staticmethod
    def _to_number(raw):
        """Grocy returns stock amounts as strings ("3", "1.5"). None on junk."""
        if raw is None:
            return None
        try:
            return float(raw)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _err(response):
        try:
            return response.json().get("error_message", "Bad request")
        except ValueError:
            return "Bad request"

    @staticmethod
    def _friendly_400(msg):
        low = msg.lower()
        if "amount" in low and "stock" in low:
            return "Out of stock"
        if "not existing" in low or "no product" in low:
            return "Unknown barcode"
        return msg[:40]

    @staticmethod
    def _friendly_undo_400(msg):
        low = msg.lower()
        if "undone" in low:
            return "Already undone"
        return msg[:40]
