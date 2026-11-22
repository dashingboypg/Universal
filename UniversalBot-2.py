#!/usr/bin/env python3
"""Live Delta Exchange India ladder bot. Usage: python3 UniversalBot.py <secret-name>
Strategies: SELL_LADDER, BUY_LADDER. Orders are submitted LIVE."""
import argparse, fcntl, hashlib, hmac, json, os, re, subprocess, sys, time, uuid
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from urllib.parse import urlencode
import requests

REQUIRED = ("API_Key", "API_Secret", "Symbol", "Strategy", "Max_Position", "Order_Size", "Step", "Counter_Step",
            "Max_Open_Orders")
BASE_URL = "https://api.india.delta.exchange"
STATE_DIR = "/home/ec2-user/delta-bot/universal-state"
POST_ONLY = False
POLL_SECONDS = 3
IDLE_SECONDS = 10   # slower polling while the bot is only waiting for a fill on its 'waiting' side (see Bot.waiting)
RETRY_SECONDS = 15
SAVE_EVERY = 60     # idle scan-time is persisted at most this often (real events always save immediately)
KEEP_FILLS = 5000   # fill IDs kept for dedupe; the scan window only ever holds a few
ENDED = ("closed", "cancelled", "canceled", "rejected", "expired")
SCAN_OVERLAP_US = 600_000_000   # re-scan 10 min of fills on every poll; fill-ID dedupe makes this safe
KEEP_DONE_SECONDS = 86400       # forget fully-processed orders after a day


def log(*a):
    print(*a, flush=True)


def dec(v):
    x = Decimal(str(v))
    if not x.is_finite():
        raise ValueError(f"Invalid decimal: {v}")
    return x


def txt(v):
    return format(dec(v).normalize(), "f")


def fetch_secret(secret):
    """boto3 is heavy, so it runs in a child process that exits at once; the bot itself never loads it."""
    code = ("import boto3, os, sys; print(boto3.client('secretsmanager', region_name=os.getenv('AWS_REGION', 'ap-south-1'))"
            ".get_secret_value(SecretId=sys.argv[1])['SecretString'])")
    r = subprocess.run([sys.executable, "-c", code, secret], capture_output=True, text=True, timeout=60)
    if r.returncode:
        raise RuntimeError("Could not read secret: " + r.stderr.strip()[-300:])
    return json.loads(r.stdout)


def config(secret):
    c = fetch_secret(secret)
    missing = [k for k in REQUIRED if not str(c.get(k, "")).strip()]
    if missing:
        raise RuntimeError("Missing secret fields: " + ", ".join(missing))
    for k in ("API_Key", "API_Secret"):
        c[k] = str(c[k]).strip()
    for k in ("Symbol", "Strategy"):
        c[k] = str(c[k]).strip().upper()
    if c["Strategy"] not in ("SELL_LADDER", "BUY_LADDER"):
        raise RuntimeError("Strategy must be SELL_LADDER or BUY_LADDER")
    for k in ("Max_Position", "Order_Size", "Step", "Counter_Step", "Max_Open_Orders"):
        c[k] = dec(c[k])
        if c[k] <= 0:
            raise RuntimeError(f"{k} must be positive")
    if c["Order_Size"] != int(c["Order_Size"]) or c["Max_Position"] % c["Order_Size"]:
        raise RuntimeError("Order_Size must be whole lots and Max_Position a multiple of it")
    if c["Max_Open_Orders"] != int(c["Max_Open_Orders"]):
        raise RuntimeError("Max_Open_Orders must be a whole number")
    for k in ("Max_Position", "Order_Size", "Max_Open_Orders"):
        c[k] = int(c[k])
    return c


class Delta:
    def __init__(self, c):
        self.c = c
        self.http = requests.Session()
        self.http.headers.update({"User-Agent": "UniversalDeltaBot/1.0", "Content-Type": "application/json"})
        p = self.get(f"/v2/products/{c['Symbol']}", auth=False)
        if p.get("state") != "live" or p.get("trading_status") not in (None, "operational"):
            raise RuntimeError("Product is not operational")
        self.pid, self.tick = int(p["id"]), dec(p["tick_size"])
        if self.tick <= 0:
            raise RuntimeError("Invalid tick size")
        for k in ("Step", "Counter_Step"):   # a step below one tick would collapse ladder levels onto one price
            if c[k] < self.tick:
                raise RuntimeError(f"{k} {c[k]} is smaller than tick size {self.tick}")

    def call(self, method, path, params=None, body=None, auth=True):
        query = "?" + urlencode(params, safe=",") if params else ""
        payload = json.dumps(body, separators=(",", ":")) if body is not None else ""
        headers = {}
        if auth:   # sign exactly the query string that is sent
            ts = str(int(time.time()))
            sig = hmac.new(self.c["API_Secret"].encode(), (method + ts + path + query + payload).encode(),
                           hashlib.sha256).hexdigest()
            headers = {"api-key": self.c["API_Key"], "timestamp": ts, "signature": sig}
        r = self.http.request(method, BASE_URL + path + query, data=payload or None,
                              headers=headers, timeout=(5, 25))
        try:
            data = r.json()
        except ValueError:
            raise RuntimeError(f"Non-JSON HTTP {r.status_code}: {r.text[:250]}")
        if not r.ok or data.get("success") is False:
            raise RuntimeError(f"Delta HTTP {r.status_code}: {data.get('error', data)}")
        return data

    def get(self, path, params=None, auth=True):
        return self.call("GET", path, params, auth=auth)["result"]

    def pages(self, path, **params):
        out, after = [], None
        while True:
            d = self.call("GET", path, {**params, "page_size": 50, **({"after": after} if after else {})})
            out += d.get("result", [])
            after = (d.get("meta") or {}).get("after")
            if not after:
                return out

    def ticker(self):
        r = self.get(f"/v2/tickers/{self.c['Symbol']}", auth=False)
        v = r.get("close") or r.get("mark_price")
        if not v:
            raise RuntimeError("Ticker unavailable")
        return dec(v)

    def position(self):
        return int((self.get("/v2/positions", {"product_id": self.pid}) or {}).get("size") or 0)

    def active(self):
        return self.pages("/v2/orders", product_ids=self.pid, states="open,pending")

    def fills(self, start_us):
        return self.pages("/v2/fills", product_id=self.pid, start_time=int(start_us))

    def place(self, i):
        return self.call("POST", "/v2/orders", body={
            "product_id": self.pid, "size": int(i["size"]), "side": i["side"], "order_type": "limit_order",
            "limit_price": i["price"], "time_in_force": "gtc", "post_only": POST_ONLY,
            "reduce_only": i["side"] == "sell", "client_order_id": i["client_id"]})["result"]


class Bot:
    def __init__(self, secret):
        self.secret, self.c = secret, config(secret)
        self.saved_at, self.idle_snap = 0, None
        self.api = Delta(self.c)
        slug = re.sub(r"[^A-Za-z0-9_-]", "_", secret)
        self.prefix = "U" + hashlib.sha1(secret.encode()).hexdigest()[:6].upper() + "-"
        d = Path(STATE_DIR)
        d.mkdir(parents=True, exist_ok=True)
        self.path = d / f"{slug}_{self.c['Symbol']}.json"
        self.lock = (d / f"{slug}_{self.c['Symbol']}.lock").open("w")
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("This secret/instrument bot is already running")
        ident = {"secret": secret, "symbol": self.c["Symbol"], "product_id": self.api.pid,
                 "strategy": self.c["Strategy"]}
        if self.path.exists():
            self.state = json.loads(self.path.read_text())
            if self.state.get("version") != 1 or any(self.state.get(k) != v for k, v in ident.items()):
                raise RuntimeError("State identity/version mismatch; refusing to reuse it")
        else:
            self.state = {"version": 1, **ident, "initialized": False, "orders": {}, "pending": {},
                          "processed_fills": [], "last_fill_scan_us": int(time.time() * 1e6) - SCAN_OVERLAP_US}

    # ---- helpers ----
    def save(self):
        tmp = self.path.with_suffix(".tmp")
        self.saved_at = time.time()
        with tmp.open("w") as f:
            json.dump(self.state, f, separators=(",", ":"))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)

    def mine(self, orders):
        """Keep only orders this bot created; manual orders are ignored."""
        return [o for o in orders if str(o["id"]) in self.state["orders"]
                or str(o.get("client_order_id", "")).startswith(self.prefix)]

    def rnd(self, v):
        return (dec(v) / self.api.tick).to_integral_value(rounding=ROUND_HALF_UP) * self.api.tick

    def cid(self, seed=None):
        return self.prefix + (hashlib.sha256(str(seed).encode()).hexdigest() if seed else uuid.uuid4().hex)[:20]

    def queue(self, side, px, qty, role, cid=None):
        """Add an order intent to state. Caller must save() so related changes persist together."""
        px = self.rnd(px)
        if px <= 0 or qty <= 0:
            raise RuntimeError("Invalid order intent")
        cid = cid or self.cid()
        s = self.state
        if cid in s["pending"] or any(o["client_id"] == cid for o in s["orders"].values()):
            return
        s["pending"][cid] = {"client_id": cid, "side": side, "price": txt(px), "size": int(qty),
                             "role": role, "last_attempt": 0}

    def attach(self, order, i):
        oid = str(order["id"])
        self.state["orders"][oid] = {"client_id": i["client_id"], "side": i["side"], "price": i["price"],
                                     "size": int(i["size"]), "role": i["role"], "processed_terminal": False}
        self.state["pending"].pop(i["client_id"], None)
        self.save()
        log(f"ORDER {i['side']} {i['size']} @ {i['price']} id={oid}")

    # ---- steps ----
    def initialize(self):
        s, c = self.state, self.c
        if s["initialized"]:
            return
        sell = c["Strategy"] == "SELL_LADDER"
        side = "sell" if sell else "buy"
        levels, pos = c["Max_Position"] // c["Order_Size"], None
        if sell:   # one-time snapshot so the ladder never sells more than you hold at start
            pos = self.api.position()
            levels = min(levels, max(0, pos) // c["Order_Size"])
        if levels <= 0:
            raise RuntimeError(f"SELL_LADDER needs long inventory to start; position={pos}")
        anchor = self.rnd(self.api.ticker())
        for n in range(1, levels + 1):
            self.queue(side, anchor + (1 if sell else -1) * c["Step"] * n, c["Order_Size"], "INITIAL")
        s["initialized"], s["anchor"] = True, txt(anchor)
        self.save()   # one save: a crash mid-way can never leave half a ladder queued
        log(f"INITIALIZED {c['Strategy']} {c['Symbol']} levels={levels} anchor={txt(anchor)}")

    def process_fills(self):
        s, step = self.state, self.c["Counter_Step"]
        done = set(s["processed_fills"])
        for f in self.api.fills(max(0, s["last_fill_scan_us"] - SCAN_OVERLAP_US)):
            fid, qty = str(f.get("id", "")), int(f.get("size", 0))
            info = s["orders"].get(str(f.get("order_id", "")))
            if not fid or fid in done or not info or qty <= 0:
                continue
            fp = self.rnd(f["price"])
            side, px, role = (("buy", fp - step, "COUNTER_BUY") if info["side"] == "sell"
                              else ("sell", fp + step, "COUNTER_SELL"))
            try:
                self.queue(side, px, qty, role, self.cid(fid))
            except RuntimeError as e:   # e.g. counter price <= 0; don't let one fill block the loop forever
                log(f"FILL {fid} SKIPPED: {e}")
            s["processed_fills"].append(fid)
            done.add(fid)
            self.save()
            log(f"FILL {info['side']} {qty} @ {txt(fp)} -> {side} @ {txt(px)}")
        s["processed_fills"] = s["processed_fills"][-KEEP_FILLS:]
        s["last_fill_scan_us"] = int(time.time() * 1e6)
        if time.time() - self.saved_at > SAVE_EVERY:
            self.save()

    def process_terminal(self, active):
        s, now = self.state, time.time()
        live = {str(o["id"]) for o in active}
        for oid, info in list(s["orders"].items()):
            if info["processed_terminal"]:
                # fills can lag the order state, so keep finished orders a while, then drop them
                if now - info.setdefault("done_at", now) > KEEP_DONE_SECONDS:
                    del s["orders"][oid]
                continue
            if oid in live:
                continue
            try:
                o = self.api.get(f"/v2/orders/{oid}")
            except Exception as e:
                log(f"ORDER STATUS RETRY {oid}: {e}")
                continue
            status, left = str(o.get("state", "")).lower(), o.get("unfilled_size")
            if status not in ENDED or left is None:
                continue
            if status == "cancelled" and int(left) > 0:
                log(f"ORDER CANCELLED id={oid} {info['side']} @ {info['price']} unfilled={left} "
                    f"reason={o.get('cancellation_reason')}")
            if int(left) > 0 and status in ("rejected", "expired"):
                self.queue(info["side"], info["price"], int(left), info["role"])
            info["processed_terminal"], info["done_at"] = True, now
            self.save()

    def submit(self, active):
        s, c = self.state, self.c
        if not s["pending"]:
            return
        for cid, i in list(s["pending"].items()):
            if len(active) >= c["Max_Open_Orders"]:
                log(f"OPEN ORDER LIMIT reached: {len(active)}")
                break
            if time.time() - i["last_attempt"] < RETRY_SECONDS:
                continue
            try:
                found = None
                if i["last_attempt"]:   # earlier attempt may have succeeded with a lost response: look it up first
                    try:
                        found = self.api.get(f"/v2/orders/client_order_id/{cid}")
                    except Exception as e:
                        if not any(m in str(e).lower() for m in ("404", "not_found", "not found")):
                            raise
                if found:
                    self.attach(found, i)
                    continue
                i["last_attempt"] = int(time.time())
                self.save()
                order = self.api.place(i)
                if not order.get("id"):
                    raise RuntimeError("Exchange response missing order ID")
                self.attach(order, i)
                active.append(order)
            except Exception as e:
                log(f"SUBMIT RETRY {cid}: {e}")

    def waiting(self, active):
        """True when nothing is queued and only the 'waiting' side is open, e.g. a SELL_LADDER whose inventory is
        all sold, leaving only buys. The next fill on that side is what brings the bot back into the game."""
        side = "buy" if self.c["Strategy"] == "SELL_LADDER" else "sell"
        return bool(active) and not self.state["pending"] and all(o.get("side") == side for o in active)

    def run(self):
        c = self.c
        log("=" * 48)
        log(f"UNIVERSAL DELTA | secret={self.secret} symbol={c['Symbol']} strategy={c['Strategy']}")
        log(f"product={self.api.pid} tick={self.api.tick} LIVE TRADING max={c['Max_Position']} qty={c['Order_Size']}")
        log(f"state={self.path} prefix={self.prefix}")
        self.initialize()
        while True:
            try:
                active = self.mine(self.api.active())
                snap = (frozenset((str(o["id"]), str(o.get("unfilled_size"))) for o in active)
                        if self.waiting(active) else None)
                if snap is not None and snap == self.idle_snap:   # nothing changed: skip fills/terminal/submit
                    time.sleep(IDLE_SECONDS)
                    continue
                self.idle_snap = snap
                self.process_fills()
                self.process_terminal(active)
                self.submit(active)
                time.sleep(IDLE_SECONDS if snap is not None else POLL_SECONDS)
            except KeyboardInterrupt:
                log("Stopped by operator")
                break
            except Exception as e:
                log(f"LOOP ERROR {type(e).__name__}: {e}")
                time.sleep(8)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("secret", help="AWS Secrets Manager secret name")
    Bot(ap.parse_args().secret).run()
