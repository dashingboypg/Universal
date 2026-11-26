#!/usr/bin/env python3
"""Grid protection + control commands for UniversalBot-2.py (which itself is NOT modified).

  python3 UniversalRecovery.py <secret>            run the bot with grid protection (the service uses this)
  python3 UniversalRecovery.py <secret> --audit    read-only grid report + what Repair would do (safe while running)
  python3 UniversalRecovery.py ctl install         ONE-TIME: creates the short commands below

Short commands (after the one-time install; <secret> is the AWS secret name):
  Start   UniversalBot-2 <secret>   start the bot (creates its service the first time)
  Stop    UniversalBot-2 <secret>   stop the bot; its orders stay on the exchange
  Repair  UniversalBot-2 <secret>   stop, fix the grid in place (add missing orders, remove duplicates), start
  Restart UniversalBot-2 <secret>   stop, cancel the bot's orders and place the SAME grid again from scratch
                                    (sold slots keep their buy-backs, gaps are filled, nothing is forgotten), start
  Reset   UniversalBot-2 <secret>   DESTRUCTIVE: cancel orders, wipe saved data, start a brand-new grid at today's price
  Pause   UniversalBot-2 [<secret>] no NEW orders are placed (open orders stay, fills are still tracked); no secret = all bots
  Resume  UniversalBot-2 [<secret>] undo Pause
  Status                            every bot, its secret, running / paused / recovery state
  flags: --yes (skip questions)  --levels N (tell Repair/Restart the grid size)  --lost holding|empty|auto
NOTE: UniversalBot-2.py and this file must stay in the same folder.

Safety added on top of the bot
  - the first ladder is anchored on best bid/ask / mark price (never the stale last trade) and placed post-only
  - counter orders are always placed before not-yet-placed first-ladder orders when the open-order limit is hit
  - changing Step / Counter_Step / Order_Size / Max_Position in the secret is refused (use Restart to apply it)
  - exchange-cancelled orders are re-placed; a level that gave up is retried after an hour and alerted
  - every ~10 minutes the grid is checked; an alert says when Repair is needed
  - state file has a rolling backup (.prev) and is restored automatically if it is ever corrupt
  - optional alerts to Telegram: add Telegram_Token and Telegram_Chat_Id to the secret
  - optional price band: Pause_Below / Pause_Above in the secret stop NEW orders while price is outside the band
  - config errors exit with code 78 and systemd does not restart-loop on them
Slot tags: each order's id carries its slot's home price (e.g. ...-h216-... = 2.16 at tick 0.01); the opposite order
after a fill goes to the slot's exact grid price, so skipped price levels never stack orders on one price.
"""
import argparse, collections, datetime, getpass, hashlib, importlib.util, json, os, re, shutil, signal, subprocess, sys, time, uuid
from pathlib import Path

FAST_POLL = 1                     # seconds between checks right after a fill
FAST_FOR = 30                     # ...for this many seconds
HEAL_EVERY = 60                   # seconds between recovery checks
DEEP_WINDOW_US = 2 * 3600 * 1_000_000   # look-back for missed fills (2 hours)
MAX_RECOVER = 3                   # re-placements of the same level per hour before it is parked
GIVE_UP_RETRY = 3600              # a parked level is tried again after this many seconds
BACKUP_EVERY = 300                # state backup (.prev) at most this often
GAP_CHECK_EVERY = 10              # grid consistency check every N recovery checks (~10 min)
ALERT_EVERY = 900                 # same alert at most this often
EXIT_CONFIG = 78                  # exit code meaning "fix the config, do not restart-loop"
FATAL_PREFIXES = ("State identity", "Missing secret fields", "Strategy must", "Order_Size must", "Max_Open_Orders must",
                  "Product is not operational", "Invalid tick size")

UB = None                         # the loaded UniversalBot-2.py module


class Fatal(RuntimeError):
    """Needs a human; the service must not restart-loop on it."""


class PlanError(RuntimeError):
    """The grid cannot be repaired automatically; nothing was changed."""


# ---------------------------------------------------------------- alerts + log hook
class Alerts:
    def __init__(self):
        self.token = self.chat = None
        self.name = ""
        self.last, self.errors, self.retries = {}, collections.deque(), collections.deque()

    def setup(self, c, name):
        self.token = str(c.get("Telegram_Token") or "").strip() or None
        self.chat = str(c.get("Telegram_Chat_Id") or "").strip() or None
        self.name = name

    def send(self, key, text, every=ALERT_EVERY):
        now = time.time()
        if now - self.last.get(key, 0) < every:
            return
        self.last[key] = now
        UB.log(f"ALERT {text}")
        if self.token and self.chat:
            try:
                UB.requests.post(f"https://api.telegram.org/bot{self.token}/sendMessage",
                                 json={"chat_id": self.chat, "text": f"[{self.name}] {text}"[:3500]}, timeout=5)
            except Exception:
                pass


ALERTS = Alerts()


def hook_log():
    """Wrap the bot's log() so repeated failures raise alerts without touching UniversalBot-2.py."""
    orig = UB.log

    def log(*a):
        orig(*a)
        msg = " ".join(str(x) for x in a)
        try:
            now = time.time()
            if msg.startswith("LOOP ERROR"):
                q = ALERTS.errors
                q.append(now)
                while q and now - q[0] > 120:
                    q.popleft()
                if len(q) >= 5:
                    ALERTS.send("loop", f"bot keeps failing: {msg[:200]}")
            elif msg.startswith("SUBMIT RETRY"):
                q = ALERTS.retries
                q.append(now)
                while q and now - q[0] > 600:
                    q.popleft()
                if len(q) >= 10:
                    ALERTS.send("submit", f"orders keep failing to place: {msg[:200]}", 3600)
            elif msg.startswith("OPEN ORDER LIMIT"):
                ALERTS.send("limit", msg, 3600)
        except Exception:
            pass
    UB.log = log


def load_bot(path):
    spec = importlib.util.spec_from_file_location("universalbot", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    for need in ("Bot", "Delta", "config", "STATE_DIR", "SCAN_OVERLAP_US", "ENDED"):
        if not hasattr(mod, need):
            sys.exit(f"{path} is not a compatible UniversalBot file (missing {need})")
    if not hasattr(mod.Bot, "mine"):
        sys.exit(f"{path} is too old: it has no Bot.mine()")
    return mod


def slug(secret):
    return re.sub(r"[^A-Za-z0-9_-]", "_", secret)


def txt(v):
    return UB.txt(v)


# ---------------------------------------------------------------- grid maths (pure, testable)
def home_of(c, info):
    """Home (starting) price of the grid slot an order belongs to."""
    dec = UB.dec
    if info.get("home"):
        return dec(info["home"])
    px, cs = dec(info["price"]), c["Counter_Step"]
    sell_grid = c["Strategy"] == "SELL_LADDER"
    if info["side"] == ("sell" if sell_grid else "buy"):
        return px                                   # the slot's own level
    return px + cs if sell_grid else px - cs        # the slot's counter leg


def legs(c, home):
    """(sell price, buy price) of one grid slot."""
    cs = c["Counter_Step"]
    return (home, home - cs) if c["Strategy"] == "SELL_LADDER" else (home + cs, home)


def slot_index(c, anchor, home):
    """Grid level number (1, 2, ...) a home price belongs to, or None when it is off the grid."""
    sign = 1 if c["Strategy"] == "SELL_LADDER" else -1
    k = int(((home - anchor) / (sign * c["Step"])).to_integral_value())
    if k < 1 or abs(home - (anchor + sign * c["Step"] * k)) * 2 >= c["Step"]:
        return None
    return k


def collect(c, api, state, prefix):
    """Every order the bot owns right now: live on the exchange plus queued-but-not-placed. One 'lot' per order."""
    tick, dec = api.tick, UB.dec

    def rnd(v):
        return (dec(v) / tick).to_integral_value(rounding=UB.ROUND_HALF_UP) * tick
    known, lots, seen = state.get("orders", {}), [], set()
    for o in api.active():
        cid = str(o.get("client_order_id") or "")
        if str(o["id"]) not in known and not cid.startswith(prefix):
            continue
        info = known.get(str(o["id"])) or {}
        m = re.search(r"-h(\d+)-", cid)
        home = rnd(dec(m.group(1)) * tick) if m else (dec(info["home"]) if info.get("home") else None)
        lots.append({"kind": "live", "key": str(o["id"]), "cid": cid, "side": o["side"], "price": rnd(o["limit_price"]),
                     "size": int(o.get("unfilled_size") or o.get("size") or 0), "home": home})
        seen.add(cid)
    for cid, i in state.get("pending", {}).items():
        if cid in seen:
            continue
        lots.append({"kind": "pending", "key": cid, "cid": cid, "side": i["side"], "price": rnd(i["price"]),
                     "size": int(i["size"]), "home": dec(i["home"]) if i.get("home") else None})
    return lots


def plan_grid(c, tick, anchor, levels, lots, position, rebuild=False, lost_mode="auto"):
    """Decide what the grid SHOULD look like and compare it with what exists.

    One lot = one grid slot. Lots in the counter leg (sold slots of a SELL_LADDER / bought slots of a BUY_LADDER)
    are always the slots nearest the anchor, because price reaches those first. Orders that are missing
    ('lost' lots) are assumed to still hold their stock if the position says so (or as --lost says).
    Returns keep / drop / place lists; rebuild=True keeps nothing and places the whole grid again."""
    dec = UB.dec
    sell_grid = c["Strategy"] == "SELL_LADDER"
    sign, size = (1 if sell_grid else -1), c["Order_Size"]
    cap = c["Max_Position"] // size

    def rnd(v):
        return (dec(v) / tick).to_integral_value(rounding=UB.ROUND_HALF_UP) * tick
    odd = [l for l in lots if l["size"] != size]
    if odd:
        raise PlanError(f"{len(odd)} order(s) are not exactly Order_Size={size} (e.g. {odd[0]['side']} {odd[0]['size']} @ "
                        f"{txt(odd[0]['price'])}); a part-filled order must finish first. Nothing was changed.")
    primary, total = ("sell" if sell_grid else "buy"), len(lots)
    inferred = levels is None
    if inferred:
        ks = [slot_index(c, anchor, l["home"] or home_of(c, l)) for l in lots]
        levels = max([total] + [k for k in ks if k])
    if levels > cap:
        raise PlanError(f"grid size {levels} is more than Max_Position/Order_Size = {cap}. Nothing was changed.")
    if total > levels:
        raise PlanError(f"{total} orders exist but the grid has only {levels} slots. If the grid is really bigger, "
                        f"pass --levels N. Nothing was changed.")
    n_pri = sum(1 for l in lots if l["side"] == primary)
    n_cnt, lost, hold = total - n_pri, levels - total, 0
    if lost:
        if lost_mode == "holding":
            hold = lost
        elif lost_mode == "auto":
            sells = n_pri if sell_grid else n_cnt
            hold = min(lost, max(0, (position - sells * size) // size))
        if sell_grid:
            n_pri, n_cnt = n_pri + hold, n_cnt + lost - hold
        else:
            n_cnt, n_pri = n_cnt + hold, n_pri + lost - hold
    desired = []
    for k in range(1, levels + 1):
        home = rnd(anchor + sign * c["Step"] * k)
        sell_px, buy_px = legs(c, home)
        side = ("buy" if sell_grid else "sell") if k <= n_cnt else primary
        desired.append((k, side, rnd(buy_px if side == "buy" else sell_px), home))
    pool = {}
    for l in lots:
        pool.setdefault((l["side"], l["price"]), []).append(l)
    keep, place = [], []
    for k, side, px, home in desired:
        if not rebuild and pool.get((side, px)):
            keep.append(pool[(side, px)].pop(0))
        else:
            place.append((k, side, px, home))
    kept = {id(l) for l in keep}
    return {"levels": levels, "inferred": inferred, "lost": lost, "hold": hold, "n_cnt": n_cnt, "total": total,
            "keep": keep, "drop": [l for l in lots if id(l) not in kept], "place": place}


def describe(c, plan, rebuild=False):
    sell_grid = c["Strategy"] == "SELL_LADDER"
    back = "buy-back" if sell_grid else "sell-back"
    print(f"Grid: {plan['levels']} slots ({'inferred from orders' if plan['inferred'] else 'saved'}), "
          f"{plan['n_cnt']} waiting for a {back}, orders found: {plan['total']}")
    if plan["lost"]:
        print(f"  {plan['lost']} slot(s) have no order at all; {plan['hold']} assumed to still hold stock, "
              f"{plan['lost'] - plan['hold']} assumed already traded")
    print(f"  keep {len(plan['keep'])}   cancel/remove {len(plan['drop'])}   place {len(plan['place'])}"
          + ("   (full rebuild)" if rebuild else ""))
    for l in plan["drop"][:12]:
        print(f"    - {l['side']:<4} {txt(l['price']):>10}  ({'open' if l['kind'] == 'live' else 'queued'})")
    for k, side, px, home in plan["place"][:12]:
        print(f"    + {side:<4} {txt(px):>10}  slot {k}")
    extra = max(0, len(plan["drop"]) - 12) + max(0, len(plan["place"]) - 12)
    if extra:
        print(f"    ... and {extra} more")


def cancel_orders(bot, ids):
    """Cancel exchange orders by id and wait until they are gone; mark them finished in the saved state."""
    ids = {str(i) for i in ids}
    for _ in range(5):
        left = [o for o in bot.api.active() if str(o["id"]) in ids]
        if not left:
            break
        for k in range(0, len(left), 10):
            bot.api.call("DELETE", "/v2/orders/batch", body={"product_id": bot.api.pid,
                         "orders": [{"id": int(o["id"])} for o in left[k:k + 10]]})
        print(f"Cancel requested for {len(left)} order(s)", flush=True)
        time.sleep(2)
    else:
        raise RuntimeError("some orders are still open after 5 cancel attempts")
    now = time.time()
    for oid in ids:                       # our own cancels must never look like exchange cancels
        info = bot.state["orders"].get(oid)
        if info:
            info["processed_terminal"], info["done_at"] = True, now
    bot.save()


def apply_plan(bot, plan):
    s, c = bot.state, bot.c
    live = [l["key"] for l in plan["drop"] if l["kind"] == "live"]
    if live:
        cancel_orders(bot, live)
    for l in plan["drop"]:
        s["pending"].pop(l["key"] if l["kind"] == "pending" else l["cid"], None)
    stamp = int(time.time())
    for k, side, px, home in plan["place"]:
        try:
            bot.put(side, px, c["Order_Size"], "REPAIR", home, f"fix-{stamp}-{k}-{side}")
        except RuntimeError as e:
            print(f"  skipped slot {k}: {e}")
    s["levels"] = plan["levels"]
    bot.save()


def run_repair(bot, rebuild, yes, levels=None, lost_mode="auto"):
    """Repair (rebuild=False) or full same-grid rebuild (rebuild=True). The bot service must be stopped."""
    s = bot.state
    if not s.get("initialized") or not s.get("anchor"):
        raise PlanError("no saved grid for this bot yet. Use Start to build a new grid.")
    anchor = UB.dec(s["anchor"])
    for attempt in range(3):          # later passes are idempotent; they only mop up fills that raced a cancel
        bot.catch_up()
        lots = collect(bot.c, bot.api, s, bot.prefix)
        plan = plan_grid(bot.c, bot.api.tick, anchor, levels or s.get("levels"), lots, bot.api.position(),
                         rebuild and attempt == 0, lost_mode)
        if attempt == 0 or plan["drop"] or plan["place"]:
            describe(bot.c, plan, rebuild and attempt == 0)
        if not plan["drop"] and not plan["place"]:
            print("Grid is consistent." if attempt else "Nothing to do: the grid is already consistent.")
            s["levels"] = plan["levels"]
            bot.save()
            return
        if attempt == 0 and not yes:
            if not sys.stdin.isatty() or input("Proceed? [y/N] ").strip().lower() not in ("y", "yes"):
                sys.exit("Cancelled. Nothing was changed.")
        apply_plan(bot, plan)
    print("Grid still changing after 3 passes - run Repair again in a minute.")


# ---------------------------------------------------------------- the bot with grid protection
def heal_state_files(secret):
    """If this bot's state file is unreadable, restore the rolling backup; never starts from a broken file."""
    d = Path(UB.STATE_DIR)
    for f in d.glob(f"{slug(secret)}_*.json"):
        try:
            json.loads(f.read_text())
            continue
        except ValueError:
            pass
        prev = Path(str(f) + ".prev")
        try:
            json.loads(prev.read_text())
        except (OSError, ValueError):
            raise Fatal(f"state file {f.name} is corrupt and there is no usable backup. Use Reset (or restore it by hand).")
        shutil.copyfile(prev, f)
        ALERTS.send("restore", f"state file {f.name} was corrupt; restored from backup (at most ~5 min old). "
                    f"Run Repair to be safe.", 60)


def make_bot_class():
    dec, log = UB.dec, UB.log

    class RecoveryBot(UB.Bot):
        last_backup = 0

        def __init__(self, secret, accept_cfg=False):
            self.slug = slug(secret)
            self.last_heal, self.fast_until, self.heals = 0, 0, 0
            self.window_us, self.normal_poll = UB.SCAN_OVERLAP_US, UB.POLL_SECONDS
            self.gap_strikes, self.was_paused, self.band_hold = 0, False, False
            super().__init__(secret)
            self.api.place = self.place
            ALERTS.setup(self.c, secret)
            self.lo = dec(self.c["Pause_Below"]) if str(self.c.get("Pause_Below") or "").strip() else None
            self.hi = dec(self.c["Pause_Above"]) if str(self.c.get("Pause_Above") or "").strip() else None
            cfg = {k: UB.txt(self.c[k]) for k in ("Step", "Counter_Step", "Order_Size", "Max_Position")}
            old = self.state.get("cfg")
            if old and old != cfg:
                diff = ", ".join(f"{k} {old[k]} -> {cfg[k]}" for k in cfg if old.get(k) != cfg[k])
                if not accept_cfg:
                    raise Fatal(f"grid settings in the secret changed ({diff}). The running grid was built with the old "
                                f"values. Put the old values back, or run Restart to rebuild the grid with the new ones.")
                print(f"Settings changed ({diff}): the grid is rebuilt with the new values.")
            if old != cfg:
                self.state["cfg"] = cfg
                if self.state.get("initialized"):
                    self.save()

        # ---- state safety ----
        def save(self):
            super().save()
            now = time.time()
            if now - self.last_backup > BACKUP_EVERY:
                self.last_backup = now
                try:
                    tmp, prev = Path(str(self.path) + ".prevtmp"), Path(str(self.path) + ".prev")
                    shutil.copyfile(self.path, tmp)
                    os.replace(tmp, prev)
                except OSError as e:
                    log(f"BACKUP FAILED: {e}")

        # ---- market data ----
        def book(self):
            r = self.api.get(f"/v2/tickers/{self.c['Symbol']}", auth=False)
            q = r.get("quotes") or {}

            def d(v):
                try:
                    x = dec(v)
                    return x if x > 0 else None
                except Exception:
                    return None
            return d(q.get("best_bid")), d(q.get("best_ask")), d(r.get("mark_price")), d(r.get("close"))

        # ---- tagging ----
        def home(self, info):
            return self.rnd(home_of(self.c, info))

        def tcid(self, home, seed=None):
            """client_order_id carrying the slot's home price (in ticks); 32 characters at most."""
            ticks = int((dec(home) / self.api.tick).to_integral_value())
            head = f"{self.prefix}h{ticks}-"
            if len(head) > 26:
                return self.cid(seed)
            body = hashlib.sha256(str(seed).encode()).hexdigest() if seed else uuid.uuid4().hex
            return head + body[:min(14, 32 - len(head))]

        def tag_pending(self):
            p, changed = self.state["pending"], False
            for cid, i in list(p.items()):
                if i.get("home"):
                    continue
                i["home"], changed = UB.txt(self.home(i)), True
                if not i["last_attempt"] and cid.startswith(self.prefix) and "-h" not in cid:
                    new = self.tcid(i["home"])          # never sent yet, so its id can still be replaced
                    del p[cid]
                    i["client_id"] = new
                    p[new] = i
            if changed:
                self.save()

        def attach(self, order, i):
            super().attach(order, i)
            rec = self.state["orders"].get(str(order["id"]))
            if rec is not None and i.get("home") and not rec.get("home"):
                rec["home"] = i["home"]
                self.save()

        def put(self, side, px, qty, role, home, seed, post_only=None):
            cid = self.tcid(home, seed)
            self.queue(side, px, qty, role, cid)
            i = self.state["pending"].get(cid)
            if i is not None:
                i["home"] = UB.txt(home)
                if post_only is not None:
                    i["post_only"] = post_only
            return cid

        def place(self, i):
            """Like Delta.place, but post-only is per order, and a post-only order the exchange refuses is retried normally."""
            try:
                return self.api.call("POST", "/v2/orders", body={
                    "product_id": self.api.pid, "size": int(i["size"]), "side": i["side"], "order_type": "limit_order",
                    "limit_price": i["price"], "time_in_force": "gtc", "post_only": bool(i.get("post_only", UB.POST_ONLY)),
                    "reduce_only": i["side"] == "sell", "client_order_id": i["client_id"]})["result"]
            except Exception as e:
                if i.get("post_only") and "post" in str(e).lower():
                    i["post_only"] = False
                raise

        # ---- first ladder: anchored on the live book, post-only ----
        def initialize(self):
            s, c = self.state, self.c
            if s["initialized"]:
                return
            sell = c["Strategy"] == "SELL_LADDER"
            bid, ask, mark, _close = self.book()
            cands = [x for x in ((ask, mark) if sell else (bid, mark)) if x]
            if not cands:
                raise RuntimeError("No usable bid/ask/mark price; refusing to anchor on the last trade")
            anchor = self.rnd(max(cands) if sell else min(cands))
            levels = c["Max_Position"] // c["Order_Size"]
            pos = None
            if sell:
                pos = self.api.position()
                levels = min(levels, max(0, pos) // c["Order_Size"])
            if levels <= 0:
                raise RuntimeError(f"SELL_LADDER needs long inventory to start; position={pos}")
            for n in range(1, levels + 1):
                home = self.rnd(anchor + (1 if sell else -1) * c["Step"] * n)
                self.put("sell" if sell else "buy", home, c["Order_Size"], "INITIAL", home, None, post_only=True)
            s["initialized"], s["anchor"], s["levels"] = True, UB.txt(anchor), levels
            self.save()
            log(f"INITIALIZED {c['Strategy']} {c['Symbol']} levels={levels} anchor={UB.txt(anchor)}")

        # ---- fills: the opposite order goes to the slot's exact grid price ----
        def process_fills(self):
            s = self.state
            done = set(s["processed_fills"])
            for f in self.api.fills(max(0, s["last_fill_scan_us"] - self.window_us)):
                fid, qty = str(f.get("id", "")), int(f.get("size", 0))
                info = s["orders"].get(str(f.get("order_id", "")))
                if not fid or fid in done or not info or qty <= 0:
                    continue
                home = self.home(info)
                sell_px, buy_px = legs(self.c, home)
                side, px, role = (("buy", buy_px, "COUNTER_BUY") if info["side"] == "sell"
                                  else ("sell", sell_px, "COUNTER_SELL"))
                try:
                    self.put(side, px, qty, role, home, fid)
                except RuntimeError as e:
                    log(f"FILL {fid} SKIPPED: {e}")
                s["processed_fills"].append(fid)
                done.add(fid)
                self.save()
                self.fast_until = time.time() + FAST_FOR
                log(f"FILL {info['side']} {qty} @ {f.get('price')} slot={UB.txt(home)} -> {side} @ {UB.txt(self.rnd(px))}")
            s["processed_fills"] = s["processed_fills"][-UB.KEEP_FILLS:]
            s["last_fill_scan_us"] = int(time.time() * 1e6)
            if time.time() - self.saved_at > UB.SAVE_EVERY:
                self.save()

        def catch_up(self):
            """Bring the saved state up to date (used by Repair/Restart while the service is stopped)."""
            active = self.mine(self.api.active())
            self.window_us = DEEP_WINDOW_US
            try:
                self.process_fills()
            finally:
                self.window_us = UB.SCAN_OVERLAP_US
            self.process_terminal(active)

        # ---- orders the exchange cancelled: place them again ----
        def process_terminal(self, active):
            s, now = self.state, time.time()
            live = {str(o["id"]) for o in active}
            for oid, info in list(s["orders"].items()):
                if info["processed_terminal"]:
                    if now - info.setdefault("done_at", now) > UB.KEEP_DONE_SECONDS:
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
                if status not in UB.ENDED or left is None:
                    continue
                if status != "closed" and int(left) > 0:
                    self.recover(oid, info, int(left), str(o.get("cancellation_reason") or ""))
                info["processed_terminal"], info["done_at"] = True, now
                self.save()

        def recover(self, oid, info, left, reason):
            low = reason.lower()
            if "user" in low:
                log(f"ORDER {oid} {info['side']} @ {info['price']} was cancelled by user: left cancelled")
                return
            if "liquidat" in low or "deleverag" in low:
                ALERTS.send(f"liq{oid}", f"order {oid} {info['side']} @ {info['price']} cancelled by exchange ({reason}); NOT re-placed", 60)
                return
            s = self.state
            key = f"{info['side']}@{info['price']}"
            hist = [t for t in s.setdefault("recovered", {}).get(key, []) if time.time() - t < 3600]
            if len(hist) >= MAX_RECOVER:
                s.setdefault("gave_up", {})[key] = {"side": info["side"], "price": info["price"], "left": left,
                                                    "role": info["role"], "home": UB.txt(self.home(info)), "ts": time.time()}
                ALERTS.send(f"gaveup{key}", f"level {key} was cancelled {len(hist)} times in an hour "
                            f"(reason={reason or 'unknown'}); parked, will retry in an hour")
                return
            s["recovered"][key] = hist + [time.time()]
            try:
                self.put(info["side"], info["price"], left, info["role"], self.home(info), f"rec-{oid}", post_only=False)
                log(f"RECOVERY: re-placing {info['side']} {left} @ {info['price']} (reason={reason or 'unknown'})")
            except RuntimeError as e:
                log(f"RECOVERY FAILED for {oid}: {e}")

        def retry_gave_up(self):
            s, now = self.state, time.time()
            for key, g in list(s.get("gave_up", {}).items()):
                if now - g["ts"] < GIVE_UP_RETRY:
                    continue
                del s["gave_up"][key]
                try:
                    self.put(g["side"], g["price"], g["left"], g["role"], dec(g["home"]), f"retry-{int(now)}-{key}", post_only=False)
                    log(f"RECOVERY: retrying parked level {key}")
                except RuntimeError as e:
                    log(f"RECOVERY FAILED for parked {key}: {e}")
            self.save()

        # ---- pause switches ----
        def paused(self):
            d = Path(UB.STATE_DIR)
            return (d / f"{self.slug}.PAUSE").exists() or (d / "PAUSE_ALL").exists() or self.band_hold

        def band_check(self):
            if self.lo is None and self.hi is None:
                return
            try:
                _b, _a, mark, close = self.book()
            except Exception as e:
                log(f"BAND CHECK SKIPPED: {e}")
                return
            px = mark or close
            if not px:
                return
            out = (self.lo is not None and px < self.lo) or (self.hi is not None and px > self.hi)
            if out != self.band_hold:
                self.band_hold = out
                ALERTS.send("band", f"price {UB.txt(px)} is {'OUTSIDE' if out else 'back INSIDE'} the allowed band "
                            f"({self.lo or '-'} .. {self.hi or '-'}): new orders {'PAUSED' if out else 'resumed'}", 60)

        # ---- loop hooks ----
        def submit(self, active):
            self.tag_pending()
            s = self.state             # counters and repairs go before not-yet-placed first-ladder orders
            s["pending"] = dict(sorted(s["pending"].items(), key=lambda kv: kv[1].get("role") == "INITIAL"))
            p = self.paused()
            if p != self.was_paused:
                self.was_paused = p
                ALERTS.send("pause", "NEW ORDERS PAUSED (open orders stay)" if p else "new orders resumed", 30)
            if not p:
                super().submit(active)
            now = time.time()
            if now - self.last_heal >= HEAL_EVERY:
                self.heal(active)
            UB.POLL_SECONDS = FAST_POLL if now < self.fast_until else self.normal_poll

        def waiting(self, active):
            if time.time() - self.last_heal >= HEAL_EVERY:
                return False        # make sure the recovery checks still run while the bot is idle
            return super().waiting(active)

        def heal(self, active):
            self.last_heal = time.time()
            self.heals += 1
            self.window_us = DEEP_WINDOW_US
            try:
                self.process_fills()   # wide look-back: counter orders for any fill that was missed
            finally:
                self.window_us = UB.SCAN_OVERLAP_US
            count = {}
            for o in active:
                k = (o.get("side"), str(o.get("limit_price")))
                count[k] = count.get(k, 0) + 1
            for (side, px), n in count.items():
                if n > 1:
                    log(f"GRID WARNING: {n} live {side} orders at the same price {px}")
            self.band_check()
            self.retry_gave_up()
            if self.heals % GAP_CHECK_EVERY == 0:
                self.gap_check()
            if self.heals % 5 == 1:
                log(f"GRID live={len(active)} queued={len(self.state['pending'])}{' PAUSED' if self.paused() else ''}")

        def gap_check(self):
            s = self.state
            if not s.get("anchor") or s["pending"]:
                self.gap_strikes = 0
                return
            try:
                plan = plan_grid(self.c, self.api.tick, dec(s["anchor"]), s.get("levels"),
                                 collect(self.c, self.api, s, self.prefix), self.api.position())
            except Exception as e:
                log(f"GAP CHECK SKIPPED: {e}")
                return
            if plan["place"] or plan["drop"]:
                self.gap_strikes += 1
                if self.gap_strikes >= 2:
                    ALERTS.send("gap", f"grid needs repair: {len(plan['place'])} order(s) missing, {len(plan['drop'])} "
                                f"surplus/misplaced. Run: Repair UniversalBot-2 {self.secret}", 3600)
            else:
                self.gap_strikes = 0

        def run(self):
            log("GRID RECOVERY ON | slot tags, exact-level counters, auto re-place, repair checks, alerts"
                + (" (Telegram on)" if ALERTS.token else " (no Telegram configured)"))
            ALERTS.send("start", f"started {self.c['Symbol']} {self.c['Strategy']}", 30)
            super().run()

    return RecoveryBot


def audit(secret):
    """Read-only grid report. Never places or cancels anything."""
    c = UB.config(secret)
    api = UB.Delta(c)
    path = Path(UB.STATE_DIR) / f"{slug(secret)}_{c['Symbol']}.json"
    st = json.loads(path.read_text()) if path.exists() else {}
    prefix = "U" + hashlib.sha1(secret.encode()).hexdigest()[:6].upper() + "-"
    lots = collect(c, api, st, prefix)
    print(f"Grid audit | secret={secret} {c['Symbol']} {c['Strategy']}")
    print(f"Live orders: {sum(1 for l in lots if l['kind'] == 'live')}   queued (not placed yet): "
          f"{sum(1 for l in lots if l['kind'] == 'pending')}")
    for l in sorted(lots, key=lambda l: l["price"], reverse=True):
        print(f"  {l['side']:<4} {txt(l['price']):>10}  x{l['size']}  {'queued' if l['kind'] == 'pending' else ''}")
    dup = {}
    for l in lots:
        dup[(l["side"], l["price"])] = dup.get((l["side"], l["price"]), 0) + 1
    dups = [f"{s} {txt(p)} x{n}" for (s, p), n in dup.items() if n > 1]
    print("Same-price duplicates: " + (", ".join(dups) if dups else "none"))
    if not st.get("anchor"):
        print("(no starting price saved in state, so the grid cannot be checked)")
        return
    try:
        plan = plan_grid(c, api.tick, UB.dec(st["anchor"]), st.get("levels"), lots, api.position())
    except PlanError as e:
        print(f"VERDICT: CANNOT CHECK - {e}")
        return
    describe(c, plan)
    ok = not (plan["drop"] or plan["place"])
    print("VERDICT: " + ("GRID OK" if ok else f"GRID NEEDS REPAIR - run: Repair UniversalBot-2 {secret}"))


# ---------------------------------------------------------------- start / stop / restart commands
VERBS = ("start", "stop", "restart", "reset", "repair", "pause", "resume", "status", "install")
SYSD = Path(os.environ.get("UB_SYSTEMD_DIR", "/etc/systemd/system"))
HERE = Path(__file__).resolve().parent
EXEC_RE = re.compile(r"^ExecStart=.*?(?:UniversalBot|UniversalRecovery)[^\s]*\.py\s+([^\s]+)\s*$", re.M)
LIMITS = "StartLimitIntervalSec=600\nStartLimitBurst=10\n"
NORESTART = f"RestartPreventExitStatus={EXIT_CONFIG}\n"


def sudo(*cmd, check=True):
    return subprocess.run(["sudo", *cmd], check=check)


def write_root(path, text):
    subprocess.run(["sudo", "tee", str(path)], input=text, text=True, stdout=subprocess.DEVNULL, check=True)


def bot_units():
    """[(service name, secret)] for every service that runs UniversalBot-2.py / UniversalRecovery.py."""
    out = []
    for f in sorted(SYSD.glob("*.service")):
        try:
            m = EXEC_RE.search(f.read_text())
        except OSError:
            continue
        if m:
            out.append((f.stem, m.group(1)))
    return out


def find_unit(secret):
    hits = [u for u, sec in bot_units() if sec == secret]
    if len(hits) > 1:
        print(f"Note: several services use {secret}: {', '.join(hits)}. Using {hits[0]}.")
    return hits[0] if hits else None


def running(unit):
    return subprocess.run(["systemctl", "is-active", "--quiet", unit]).returncode == 0


def recovery_on(unit):
    dropin = SYSD / f"{unit}.service.d" / "recovery.conf"
    return dropin.exists() or "UniversalRecovery" in (SYSD / f"{unit}.service").read_text()


def exec_line(secret):
    return f"{sys.executable} {Path(__file__).resolve()} {secret}"


def ensure_unit(secret, unit):
    """Create the service (first time) or switch an existing one to grid recovery. Returns the service name."""
    if unit is None:
        unit = "ub2-" + re.sub(r"[^a-z0-9]+", "-", secret.lower()).strip("-")
        if (SYSD / f"{unit}.service").exists():
            sys.exit(f"{unit}.service already exists for a different secret - nothing was changed.")
        write_root(SYSD / f"{unit}.service", f"""[Unit]
Description=Universal Delta Bot - {secret}
After=network-online.target
Wants=network-online.target
{LIMITS}
[Service]
Type=simple
User={getpass.getuser()}
WorkingDirectory={HERE}
Environment=AWS_REGION={os.environ.get("AWS_REGION", "ap-south-1")}
ExecStart={exec_line(secret)}
Restart=always
RestartSec=10
{NORESTART}
[Install]
WantedBy=multi-user.target
""")
        sudo("systemctl", "daemon-reload")
        sudo("systemctl", "enable", unit)
        print(f"Created service {unit} for {secret}.")
    else:
        dropin = SYSD / f"{unit}.service.d" / "recovery.conf"
        if not recovery_on(unit) or (dropin.exists() and "RestartPreventExitStatus" not in dropin.read_text()):
            sudo("mkdir", "-p", str(SYSD / f"{unit}.service.d"))
            write_root(dropin, f"[Unit]\n{LIMITS}\n[Service]\nExecStart=\nExecStart={exec_line(secret)}\n{NORESTART}")
            sudo("systemctl", "daemon-reload")
            print(f"Grid recovery switched ON for {unit}.")
    return unit


def cancel_and_reset(secret):
    """Cancel this bot's own open orders (manual orders stay) and delete its saved data. Bot must be stopped."""
    c = UB.config(secret)
    state = Path(UB.STATE_DIR) / (slug(secret) + "_" + c["Symbol"] + ".json")
    backup = state.with_name(state.name + ".bak")
    old_ids = set()
    if state.exists():
        state.replace(backup)
        try:
            old_ids = set(json.loads(backup.read_text()).get("orders", {}))
        except Exception:
            pass
    try:
        bot = UB.Bot(secret)
        for _ in range(5):
            mine = [o for o in bot.api.active() if str(o["id"]) in old_ids or bot.mine([o])]
            if not mine:
                break
            for k in range(0, len(mine), 10):
                bot.api.call("DELETE", "/v2/orders/batch", body={"product_id": bot.api.pid,
                             "orders": [{"id": int(o["id"])} for o in mine[k:k + 10]]})
            print(f"Cancel requested for {len(mine)} order(s)", flush=True)
            time.sleep(2)
        else:
            raise RuntimeError("some of the bot's orders are still open")
    except BaseException:
        if backup.exists():
            backup.replace(state)
        raise
    bot.lock.close()                      # let the restarted bot take the lock
    backup.unlink(missing_ok=True)
    state.unlink(missing_ok=True)
    Path(str(state) + ".prev").unlink(missing_ok=True)
    print("All of this bot's orders are cancelled and its saved data is deleted.")


def show_start(unit, since):
    time.sleep(8)
    print(f"{unit}: {'RUNNING' if running(unit) else 'NOT RUNNING - check the log below'}")
    sudo("journalctl", "-u", unit, "--since", since, "-n", "15", "--no-pager", check=False)
    print(f"Watch it live: sudo journalctl -fu {unit}")


def do_status(secret=None):
    rows = [(u, s) for u, s in bot_units() if secret in (None, s)]
    if not rows:
        print("No bots found." if secret is None else f"No bot service found for {secret}.")
    d = Path(UB.STATE_DIR) if UB else None
    for u, s in rows:
        paused = bool(d) and ((d / f"{slug(s)}.PAUSE").exists() or (d / "PAUSE_ALL").exists())
        print(f"{u:<22} secret={s:<16} running={'yes' if running(u) else 'NO ':<3}  recovery={'ON' if recovery_on(u) else 'off'}"
              f"{'  PAUSED' if paused else ''}")


def do_install():
    bindir = Path(os.environ.get("UB_BIN_DIR", "/usr/local/bin"))
    me = Path(__file__).resolve()
    made, skipped = [], []
    names = [("Start", "start"), ("Stop", "stop"), ("Restart", "restart"), ("Reset", "reset"), ("Repair", "repair"),
             ("Pause", "pause"), ("Resume", "resume"), ("Status", "status"), ("UniversalBot-2", "auto")]
    for name, verb in names + [(n.lower(), v) for n, v in names[:-2]] + [("status", "status")]:
        target, other = bindir / name, shutil.which(name)
        if other and Path(other).resolve() != target.resolve():
            skipped.append(name)
            continue
        write_root(target, f'#!/bin/bash\nexec "{sys.executable}" "{me}" ctl {verb} "$@"\n')
        sudo("chmod", "755", str(target))
        made.append(name)
    print("Installed commands: " + ", ".join(made))
    if skipped:
        print("Skipped (name already used by another program): " + ", ".join(skipped))
    print("Try:  Status      or      Start UniversalBot-2 <secret>")


def ctl(args):
    global UB
    if not args or args[0].lower() not in VERBS + ("auto",):
        sys.exit("Use: Start|Stop|Repair|Restart|Reset UniversalBot-2 <secret>   Pause|Resume UniversalBot-2 [<secret>]   Status")
    verb = args[0].lower()
    ap = argparse.ArgumentParser(prog=verb, add_help=False)
    ap.add_argument("words", nargs="*")
    ap.add_argument("--yes", action="store_true")
    ap.add_argument("--levels", type=int)
    ap.add_argument("--lost", choices=("auto", "holding", "empty"), default="auto")
    ns = ap.parse_args(args[1:])
    rest = [a for a in ns.words if a.lower() != "universalbot-2"]
    if verb == "auto":                                  # "UniversalBot-2 <secret>" means start
        verb = rest.pop(0).lower() if rest and rest[0].lower() in VERBS else "start"
    if verb == "install":
        return do_install()
    try:
        UB = load_bot(str(HERE / "UniversalBot-2.py"))
    except SystemExit:
        if verb != "status":
            raise
    if verb == "status":
        return do_status(rest[0] if rest else None)
    if verb in ("pause", "resume") and not rest:        # no secret: every bot
        flag = Path(UB.STATE_DIR) / "PAUSE_ALL"
        flag.touch() if verb == "pause" else flag.unlink(missing_ok=True)
        print("ALL bots " + ("PAUSED: no new orders anywhere (open orders stay). Use: Resume UniversalBot-2"
                             if verb == "pause" else "resumed (a bot with its own Pause stays paused)."))
        return
    if len(rest) != 1 or not re.fullmatch(r"[A-Za-z0-9_.@-]+", rest[0]):
        sys.exit(f"Use: {verb.capitalize()} UniversalBot-2 <secret name>   (letters, numbers, _ - . only)")
    secret = rest[0]
    unit = find_unit(secret)
    since = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    if verb in ("pause", "resume"):
        flag = Path(UB.STATE_DIR) / f"{slug(secret)}.PAUSE"
        flag.parent.mkdir(parents=True, exist_ok=True)
        flag.touch() if verb == "pause" else flag.unlink(missing_ok=True)
        print(f"{secret}: " + ("PAUSED - no new orders (open orders stay, fills are still tracked). Resume to continue."
                              if verb == "pause" else "resumed (takes effect within a minute)."))
    elif verb == "start":
        if unit and running(unit):
            print(f"{secret} is already running ({unit}). Grid recovery: {'ON' if recovery_on(unit) else 'off - use Restart to switch it on'}.")
            return
        if unit is None:                                # never create a service for a secret that does not work
            try:
                UB.config(secret)
            except Exception as e:
                sys.exit(f"Cannot use secret {secret}: {e}\nNothing was created.")
        unit = ensure_unit(secret, unit)
        sudo("systemctl", "start", unit)
        show_start(unit, since)
    elif verb == "stop":
        if not unit:
            sys.exit(f"No service found for {secret}. Run Status to see all bots.")
        sudo("systemctl", "stop", unit)
        print(f"{secret} stopped ({unit}). Its open orders are STILL on the exchange. Start resumes, Repair/Restart fix the grid.")
    elif verb in ("repair", "restart"):
        rebuild = verb == "restart"
        print(f"1/4 Stopping {secret}...")
        if unit:
            sudo("systemctl", "stop", unit)
        print(f"2/4 {'Rebuilding the grid (same prices, nothing forgotten)' if rebuild else 'Checking and repairing the grid'}...")
        hook_log()
        try:
            heal_state_files(secret)
            bot = make_bot_class()(secret, accept_cfg=rebuild)
            run_repair(bot, rebuild, ns.yes, ns.levels, ns.lost)
            bot.lock.close()
        except (PlanError, Fatal, RuntimeError) as e:
            sys.exit(f"STOPPED: {e}\nThe bot is OFF and nothing was deleted. To resume as it was: Start UniversalBot-2 {secret}")
        print("3/4 Preparing the service...")
        unit = ensure_unit(secret, unit)
        print("4/4 Starting...")
        sudo("systemctl", "start", unit)
        show_start(unit, since)
    elif verb == "reset":
        print(f"1/4 Stopping {secret}...")
        if unit:
            sudo("systemctl", "stop", unit)
        c = UB.config(secret)
        sp = Path(UB.STATE_DIR) / f"{slug(secret)}_{c['Symbol']}.json"
        if sp.exists() and not ns.yes:
            try:
                st = json.loads(sp.read_text())
                opn = [o for o in st.get("orders", {}).values() if not o.get("processed_terminal")] + list(st.get("pending", {}).values())
                n = lambda side: sum(1 for o in opn if o["side"] == side)
                print(f"RESET forgets {n('sell')} sell and {n('buy')} buy order(s) and starts a NEW grid at today's price.")
                print("Use Restart instead if you want to keep them.")
            except Exception:
                pass
            if not sys.stdin.isatty() or input("Type RESET to continue: ").strip() != "RESET":
                sys.exit("Cancelled. Nothing was changed (the bot is OFF; Start resumes it).")
        print("2/4 Cancelling its orders and wiping its saved data...")
        try:
            cancel_and_reset(secret)
        except BaseException as e:
            sys.exit(f"STOPPED: {e}. The bot is OFF and its old data is kept. To resume the old grid run: Start UniversalBot-2 {secret}")
        print("3/4 Preparing the service...")
        unit = ensure_unit(secret, unit)
        print("4/4 Starting fresh...")
        sudo("systemctl", "start", unit)
        show_start(unit, since)


def main():
    global UB
    if len(sys.argv) > 1 and sys.argv[1] == "ctl":
        return ctl(sys.argv[2:])
    ap = argparse.ArgumentParser(description="Grid recovery wrapper for UniversalBot-2.py")
    ap.add_argument("secret", help="AWS Secrets Manager secret name")
    ap.add_argument("--bot", default=str(Path(__file__).resolve().with_name("UniversalBot-2.py")))
    ap.add_argument("--audit", action="store_true", help="read-only grid report")
    a = ap.parse_args()
    UB = load_bot(a.bot)
    if a.audit:
        return audit(a.secret)
    hook_log()

    def stop(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, stop)       # systemctl stop ends the loop cleanly
    try:
        heal_state_files(a.secret)
        make_bot_class()(a.secret).run()
    except Fatal as e:
        ALERTS.send("fatal", f"STOPPED, needs you: {e}", 60)
        UB.log(f"FATAL: {e}")
        sys.exit(EXIT_CONFIG)
    except RuntimeError as e:
        if str(e).startswith(FATAL_PREFIXES):
            ALERTS.send("fatal", f"STOPPED, needs you: {e}", 60)
            UB.log(f"FATAL: {e}")
            sys.exit(EXIT_CONFIG)
        raise


if __name__ == "__main__":
    main()
