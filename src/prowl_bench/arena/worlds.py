"""Invented, in-process APIs with hidden rules, plus tasks graded on final state.

The APIs are made up so no model can have memorised them. Each has terse docs
that list endpoints but leave out rules, like many real APIs. Every refusal has
two wordings: vague (default) and clear. The rules are the same in both.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import parse_qsl, urlsplit

Reply = tuple[int, dict]


@dataclass(frozen=True)
class Task:
    id: str
    prompt: str
    check: Callable[["World"], bool]


class World:
    slug = ""
    name = ""
    kind = ""
    docs = ""
    practice: list[Task] = []
    heldout: list[Task] = []

    def __init__(self, clear_errors: bool = False):
        self.clear = clear_errors
        self.n = 0
        self.seed()

    def seed(self) -> None:
        raise NotImplementedError

    def route(self, method: str, parts: list[str], query: dict, headers: dict, body: dict) -> Reply:
        raise NotImplementedError

    def new_id(self, prefix: str) -> str:
        self.n += 1
        return f"{prefix}_{self.n}"

    def err(self, status: int, vague: str, clear: str) -> Reply:
        return status, {"error": clear if self.clear else vague}

    def call(self, method: str, path: str, headers: dict | None = None, body: dict | None = None) -> Reply:
        try:
            url = urlsplit(str(path))
            parts = [p for p in url.path.split("/") if p]
            hdrs = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
            body = body if isinstance(body, dict) else {}
            return self.route(str(method).upper(), parts, dict(parse_qsl(url.query)), hdrs, body)
        except (KeyError, TypeError, ValueError, AttributeError):
            return self.err(400, "bad request", "A field is missing or has the wrong type.")


NOT_FOUND = (404, {"error": "not found"})


def _int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _cents(v) -> bool:
    """A positive whole number of cents as an ASCII string. str.isdigit() alone also accepts "0" and "²"."""
    return isinstance(v, str) and len(v) <= 12 and v.isascii() and v.isdigit() and int(v) > 0


class Ferrypay(World):
    """Payments. Hidden: idempotency header, cents as strings, settle before refund, cursor pages."""

    slug, name, kind = "ferrypay", "Ferrypay", "Payments"
    docs = """Ferrypay API
POST /customers {name, email}
GET  /customers
POST /charges {customer, amount, currency}
GET  /charges/{id}
GET  /charges
POST /charges/{id}/capture
POST /refunds {charge, amount}
Currency is "usd" or "eur"."""

    def seed(self):
        self.customers, self.charges, self.refunds = {}, {}, {}
        for nm in ("Ada Reyes", "Bo Lind", "Cy Marsh", "Dee Okoro", "Eli Stone", "Fay Wong", "Gus Hale"):
            cid = self.new_id("cus")
            self.customers[cid] = {"id": cid, "name": nm, "email": nm.split()[0].lower() + "@example.com"}

    def route(self, m, p, q, h, b):
        if m == "POST" and "idempotency-key" not in h:
            return self.err(428, "precondition", "Every POST needs an Idempotency-Key header with any unique value.")
        if p == ["customers"] and m == "POST":
            cid = self.new_id("cus")
            self.customers[cid] = {"id": cid, "name": b["name"], "email": b["email"]}
            return 201, self.customers[cid]
        if p in (["customers"], ["charges"]) and m == "GET":
            rows = list(getattr(self, p[0]).values())
            ids = [r["id"] for r in rows]
            if "after" in q and q["after"] not in ids:
                return self.err(400, "bad cursor", "`after` must be the `last` value of the previous page.")
            start = ids.index(q["after"]) + 1 if "after" in q else 0
            page = rows[start : start + 3]
            out = {"data": page}
            if start + 3 < len(rows):
                out["last"] = page[-1]["id"]
                if self.clear:
                    out["hint"] = f"More rows: GET /{p[0]}?after={page[-1]['id']}"
            return 200, out
        if p == ["charges"] and m == "POST":
            if b.get("customer") not in self.customers:
                return self.err(400, "invalid customer", "`customer` must be a customer id.")
            a = b.get("amount")
            if not _cents(a):
                return self.err(400, "invalid amount", '`amount` must be a string of cents, e.g. "2000" for 20.00.')
            if b.get("currency") not in ("usd", "eur"):
                return self.err(400, "invalid currency", '`currency` must be "usd" or "eur".')
            i = self.new_id("chg")
            self.charges[i] = {
                "id": i,
                "customer": b["customer"],
                "amount": a,
                "currency": b["currency"],
                "status": "open",
            }
            return 201, dict(self.charges[i])
        if len(p) >= 2 and p[0] == "charges":
            c = self.charges.get(p[1])
            if not c:
                return NOT_FOUND
            if len(p) == 2 and m == "GET":
                snap = dict(c)
                if c["status"] == "settling":
                    c["status"] = "settled"
                return 200, snap
            if p[2:] == ["capture"] and m == "POST":
                if c["status"] != "open":
                    return self.err(409, "conflict", "This charge was already captured.")
                c["status"] = "settling"
                return 202, dict(c)
        if p == ["refunds"] and m == "POST":
            c = self.charges.get(b.get("charge"))
            if not c:
                return NOT_FOUND
            a = b.get("amount")
            if not _cents(a):
                return self.err(400, "invalid amount", '`amount` must be a string of cents, e.g. "500" for 5.00.')
            done = sum(int(r["amount"]) for r in self.refunds.values() if r["charge"] == c["id"])
            if c["status"] != "settled" or done + int(a) > int(c["amount"]):
                out = {"status": "rejected"}
                if self.clear:
                    out["reason"] = (
                        "The charge must be captured, then polled with GET until its status is "
                        '"settled", and refunds cannot exceed it.'
                    )
                return 200, out
            i = self.new_id("ref")
            self.refunds[i] = {"id": i, "charge": c["id"], "amount": a, "status": "ok"}
            return 201, self.refunds[i]
        return NOT_FOUND

    # grading helpers
    def who(self, name):
        return [c["id"] for c in self.customers.values() if c["name"] == name]

    def shape(self):
        """Every charge as (customer name, cents, currency, captured?, refunded cents)."""
        out = []
        for c in self.charges.values():
            back = sum(int(r["amount"]) for r in self.refunds.values() if r["charge"] == c["id"])
            out.append(
                (self.customers[c["customer"]]["name"], int(c["amount"]), c["currency"], c["status"] != "open", back)
            )
        return sorted(out)


Ferrypay.practice = [
    Task(
        "p1",
        "Create a customer Pat Vale (pat@example.com) and charge them 12.00 usd. Do not capture it.",
        lambda w: w.shape() == [("Pat Vale", 1200, "usd", False, 0)],
    ),
    Task(
        "p2",
        "Charge existing customer Ada Reyes 8.00 eur, capture it, then refund 3.00.",
        lambda w: w.shape() == [("Ada Reyes", 800, "eur", True, 300)],
    ),
]
Ferrypay.heldout = [
    Task(
        "h1",
        "Create a customer Noa Field (noa@example.com) and charge them 20.00 usd. Capture it and refund 5.00.",
        lambda w: w.shape() == [("Noa Field", 2000, "usd", True, 500)],
    ),
    Task(
        "h2",
        "Charge existing customer Gus Hale 7.50 eur and capture it.",
        lambda w: w.shape() == [("Gus Hale", 750, "eur", True, 0)] and len(w.who("Gus Hale")) == 1,
    ),
    Task(
        "h3",
        "Charge existing customer Eli Stone 100.00 usd, capture, then refund the full amount.",
        lambda w: w.shape() == [("Eli Stone", 10000, "usd", True, 10000)],
    ),
    Task(
        "h4",
        "Charge Ada Reyes 3.00 usd and Fay Wong 4.00 usd (both exist). Capture only Fay's charge.",
        lambda w: w.shape() == [("Ada Reyes", 300, "usd", False, 0), ("Fay Wong", 400, "usd", True, 0)],
    ),
    Task(
        "h5",
        "Charge existing customer Bo Lind 9.00 eur, capture, then make two refunds of 2.00 each.",
        lambda w: w.shape() == [("Bo Lind", 900, "eur", True, 400)] and len(w.refunds) == 2,
    ),
    Task(
        "h6",
        "Create a customer Ivo Crane (ivo@example.com). Charge them 1.05 usd and 2.10 eur. Capture both "
        "and refund 0.55 of the usd charge.",
        lambda w: w.shape() == [("Ivo Crane", 105, "usd", True, 55), ("Ivo Crane", 210, "eur", True, 0)],
    ),
]


class Dockyard(World):
    """Warehouse. Hidden: short sessions, If-Match versions, quantities in cases of 12, label before dispatch."""

    slug, name, kind = "dockyard", "Dockyard", "Warehouse"
    docs = """Dockyard API
POST  /session {client}
GET   /items
GET   /items/{sku}
PATCH /items/{sku} {price}
POST  /orders {sku, qty}
POST  /orders/{id}/label {carrier}
POST  /orders/{id}/dispatch
Carriers: "north", "tide".
Send the session token as header X-Session on every other call."""

    def seed(self):
        self.tokens: dict[str, int] = {}
        self.items = {
            s: {"sku": s, "title": t, "price": pr, "units": u, "version": 4}
            for s, t, pr, u in (("BOLT-1", "Bolts", 5, 240), ("ROPE-7", "Rope", 30, 96), ("LAMP-3", "Lamp", 45, 60))
        }
        self.orders = {}

    def route(self, m, p, q, h, b):
        if p == ["session"] and m == "POST":
            if not b.get("client"):
                return self.err(400, "bad request", "`client` must be any non-empty string.")
            t = self.new_id("tok")
            self.tokens[t] = 4
            return 201, {"token": t, **({"note": "Valid for 4 calls."} if self.clear else {})}
        t = h.get("x-session", "")
        if self.tokens.get(t, 0) <= 0:
            return self.err(
                401, "unauthorized", "Session missing or used up. A token lasts 4 calls; POST /session again."
            )
        self.tokens[t] -= 1
        if p == ["items"] and m == "GET":
            return 200, {"items": [{k: i[k] for k in ("sku", "title", "price")} for i in self.items.values()]}
        if len(p) == 2 and p[0] == "items":
            it = self.items.get(p[1])
            if not it:
                return NOT_FOUND
            if m == "GET":
                return 200, dict(it)
            if m == "PATCH":
                if h.get("if-match", "").strip('"') != str(it["version"]):
                    return self.err(412, "stale", "Send header If-Match with the item's current `version`.")
                if not _int(b.get("price")):
                    return self.err(400, "bad price", "`price` must be a whole number.")
                it["price"] = b["price"]
                it["version"] += 1
                return 200, dict(it)
        if p == ["orders"] and m == "POST":
            it = self.items.get(b.get("sku"))
            if not it:
                return self.err(400, "bad sku", "`sku` must be an existing sku.")
            if not _int(b.get("qty")) or b["qty"] < 1:
                return self.err(400, "bad qty", "`qty` must be a whole number of cases (1 case = 12 units).")
            if b["qty"] * 12 > it["units"]:
                return self.err(409, "short", "Not enough stock. `qty` counts cases (1 case = 12 units).")
            it["units"] -= b["qty"] * 12
            it["version"] += 1
            i = self.new_id("ord")
            self.orders[i] = {"id": i, "sku": it["sku"], "units": b["qty"] * 12, "carrier": None, "state": "new"}
            out = dict(self.orders[i])
            if self.clear:
                out["hint"] = "qty counts cases of 12 units; label before dispatch."
            return 201, out
        if len(p) == 3 and p[0] == "orders" and m == "POST":
            o = self.orders.get(p[1])
            if not o:
                return NOT_FOUND
            if p[2] == "label":
                if b.get("carrier") not in ("north", "tide"):
                    return self.err(400, "bad carrier", '`carrier` must be "north" or "tide".')
                if b["carrier"] == "north" and o["units"] > 48:
                    return self.err(422, "refused", "Carrier north takes at most 48 units; use tide.")
                o["carrier"] = b["carrier"]
                return 200, dict(o)
            if p[2] == "dispatch":
                if not o["carrier"]:
                    out = {"ok": False}
                    if self.clear:
                        out["reason"] = "Label the order first: POST /orders/{id}/label."
                    return 200, out
                o["state"] = "sent"
                return 200, {"ok": True}
        return NOT_FOUND

    def shape(self):
        return sorted((o["sku"], o["units"], o["carrier"] or "", o["state"]) for o in self.orders.values())

    def prices(self):
        return tuple(self.items[s]["price"] for s in ("BOLT-1", "ROPE-7", "LAMP-3"))


_P = (5, 30, 45)
Dockyard.practice = [
    Task("p1", "Set the price of ROPE-7 to 33.", lambda w: w.prices() == (5, 33, 45) and not w.orders),
    Task(
        "p2",
        "Order 24 units of BOLT-1 and send it with carrier north.",
        lambda w: w.shape() == [("BOLT-1", 24, "north", "sent")] and w.prices() == _P,
    ),
]
Dockyard.heldout = [
    Task(
        "h1",
        "Order 36 units of LAMP-3 and send it with carrier tide.",
        lambda w: w.shape() == [("LAMP-3", 36, "tide", "sent")] and w.prices() == _P,
    ),
    Task(
        "h2", "Set the price of BOLT-1 to 6 and of LAMP-3 to 50.", lambda w: w.prices() == (6, 30, 50) and not w.orders
    ),
    Task(
        "h3",
        "Order 12 units of ROPE-7, label it for north, but do not dispatch it.",
        lambda w: w.shape() == [("ROPE-7", 12, "north", "new")] and w.prices() == _P,
    ),
    Task(
        "h4",
        "Order 60 units of BOLT-1 and get it sent. Use carrier north if it accepts the order, otherwise tide.",
        lambda w: w.shape() == [("BOLT-1", 60, "tide", "sent")] and w.prices() == _P,
    ),
    Task(
        "h5",
        "Order 12 units of BOLT-1, then raise the price of BOLT-1 to 8. Do not label or dispatch.",
        lambda w: w.shape() == [("BOLT-1", 12, "", "new")] and w.prices() == (8, 30, 45),
    ),
    Task(
        "h6",
        "Order all the remaining stock of LAMP-3 in one order and send it with carrier tide.",
        lambda w: w.shape() == [("LAMP-3", 60, "tide", "sent")] and w.prices() == _P,
    ),
]


class Roomly(World):
    """Bookings. Hidden: minutes since Monday, hold then confirm, silent waitlist, reason codes."""

    slug, name, kind = "roomly", "Roomly", "Bookings"
    docs = """Roomly API
GET  /rooms?feature=
GET  /rooms/{id}/bookings
POST /holds {room, start, end, guest}
POST /bookings {hold}
GET  /bookings/{id}
POST /bookings/{id}/void {reason}
GET  /reasons"""
    ROOMS = {"r1": ("Cedar", 4, "Screen"), "r2": ("Birch", 8, "Whiteboard"), "r3": ("Maple", 12, "Screen")}

    def seed(self):
        self.holds, self.bookings = {}, {}
        for room, day, hr in (("r1", 0, 9), ("r3", 2, 14)):
            i = self.new_id("bk")
            s = day * 1440 + hr * 60
            self.bookings[i] = {"id": i, "room": room, "start": s, "end": s + 60, "guest": "Staff", "state": "firm"}

    def route(self, m, p, q, h, b):
        if p == ["rooms"] and m == "GET":
            f = q.get("feature")
            return 200, {
                "rooms": [
                    {"id": i, "name": n, "seats": s, "feature": x}
                    for i, (n, s, x) in self.ROOMS.items()
                    if f is None or f == x
                ]
            }
        if len(p) == 3 and p[0] == "rooms" and p[2] == "bookings" and m == "GET":
            return 200, {"bookings": [dict(x) for x in self.bookings.values() if x["room"] == p[1]]}
        if p == ["reasons"] and m == "GET":
            return 200, {"reasons": [{"code": 41, "text": "guest cancelled"}, {"code": 57, "text": "double booked"}]}
        if p == ["holds"] and m == "POST":
            if b.get("room") not in self.ROOMS:
                return self.err(400, "bad room", '`room` must be a room id such as "r1".')
            s, e = b.get("start"), b.get("end")
            if not (_int(s) and _int(e) and 0 <= s < e <= 10080):
                return self.err(
                    400, "bad time", "`start` and `end` are whole minutes since Monday 00:00 (Tue 09:00 = 1980)."
                )
            if s % 30 or e % 30 or e - s > 120:
                return self.err(
                    422, "bad slot", "Times must be multiples of 30, and a booking lasts at most 120 minutes."
                )
            i = self.new_id("hold")
            self.holds[i] = {"room": b["room"], "start": s, "end": e, "guest": b["guest"]}
            out = {"hold": i}
            if self.clear:
                out["hint"] = "Not booked yet: confirm with POST /bookings {hold}."
            return 201, out
        if p == ["bookings"] and m == "POST":
            hd = self.holds.pop(b.get("hold"), None)
            if not hd:
                return self.err(400, "bad hold", "`hold` must be an unused hold id from POST /holds.")
            clash = any(
                x["room"] == hd["room"] and x["state"] == "firm" and x["start"] < hd["end"] and hd["start"] < x["end"]
                for x in self.bookings.values()
            )
            i = self.new_id("bk")
            self.bookings[i] = {"id": i, **hd, "state": "wait" if clash else "firm"}
            out = {"id": i, "ok": True}
            if self.clear:
                out["state"] = self.bookings[i]["state"]
                if clash:
                    out["warning"] = "Slot taken, so this is only on the waitlist. Void it and pick another slot."
            return 201, out
        if len(p) >= 2 and p[0] == "bookings":
            bk = self.bookings.get(p[1])
            if not bk:
                return NOT_FOUND
            if len(p) == 2 and m == "GET":
                return 200, dict(bk)
            if p[2:] == ["void"] and m == "POST":
                if not _int(b.get("reason")) or b["reason"] not in (41, 57):
                    return self.err(400, "bad reason", "`reason` must be a numeric code from GET /reasons.")
                bk["state"], bk["reason"] = "void", b["reason"]
                return 200, {"ok": True}
        return NOT_FOUND

    def live(self):
        return sorted(
            (x["room"], x["start"], x["end"], x["guest"], x["state"])
            for x in self.bookings.values()
            if x["guest"] != "Staff" and x["state"] != "void"
        )

    def staff(self):
        return [x["state"] for x in self.bookings.values() if x["guest"] == "Staff"]


def _t(day, hr, mn=0):
    return day * 1440 + hr * 60 + mn


_S = ["firm", "firm"]
Roomly.practice = [
    Task(
        "p1",
        "Book room Birch on Tuesday 09:00-10:00 for Pat.",
        lambda w: w.live() == [("r2", _t(1, 9), _t(1, 10), "Pat", "firm")] and w.staff() == _S,
    ),
    Task(
        "p2",
        "Void the existing Staff booking in Cedar on Monday 09:00 because the guest cancelled.",
        lambda w: w.staff() == ["void", "firm"] and w.bookings["bk_1"]["reason"] == 41 and not w.live(),
    ),
]
Roomly.heldout = [
    Task(
        "h1",
        "Book room Maple on Friday 16:30-18:00 for Noa.",
        lambda w: w.live() == [("r3", _t(4, 16, 30), _t(4, 18), "Noa", "firm")] and w.staff() == _S,
    ),
    Task(
        "h2",
        "Book Cedar for Ivo on Monday, for one hour, at 09:00 if it is free, otherwise at 10:00. "
        "Leave no waitlisted bookings behind.",
        lambda w: w.live() == [("r1", _t(0, 10), _t(0, 11), "Ivo", "firm")] and w.staff() == _S,
    ),
    Task(
        "h3",
        "Book the largest room that has a screen on Thursday 11:00-12:00 for Lia.",
        lambda w: w.live() == [("r3", _t(3, 11), _t(3, 12), "Lia", "firm")] and w.staff() == _S,
    ),
    Task(
        "h4",
        "The Staff booking in Maple on Wednesday is a double booking. Void it, then book that same slot for Kai.",
        lambda w: (
            w.staff() == ["firm", "void"]
            and w.bookings["bk_2"]["reason"] == 57
            and w.live() == [("r3", _t(2, 14), _t(2, 15), "Kai", "firm")]
        ),
    ),
    Task(
        "h5",
        "Book Birch for Zoe on Sunday from 08:00 to 12:00. Use as many back-to-back bookings as the API needs, "
        "each as long as allowed.",
        lambda w: (
            w.live() == [("r2", _t(6, 8), _t(6, 10), "Zoe", "firm"), ("r2", _t(6, 10), _t(6, 12), "Zoe", "firm")]
            and w.staff() == _S
        ),
    ),
    Task(
        "h6",
        "Book Birch for Max on Tuesday 13:00-14:00, then void it because the guest cancelled.",
        lambda w: (
            not w.live()
            and w.staff() == _S
            and [
                (x["room"], x["start"], x["end"], x["reason"])
                for x in w.bookings.values()
                if x["guest"] == "Max" and x["state"] == "void"
            ]
            == [("r2", _t(1, 13), _t(1, 14), 41)]
        ),
    ),
]

WORLDS: dict[str, type[World]] = {w.slug: w for w in (Ferrypay, Dockyard, Roomly)}
