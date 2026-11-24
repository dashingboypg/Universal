#!/usr/bin/env python3
"""Grid recovery for UniversalBot-2.py. Works with ANY secret; UniversalBot-2.py itself is not modified.

  python3 UniversalRecovery.py <secret>            run the bot with grid protection (use instead of UniversalBot-2.py)
  python3 UniversalRecovery.py <secret> --audit    read-only grid report, safe to run while the bot is running
  --bot /path/UniversalBot-2.py                    bot file to use (default: same folder as this file)
  python3 UniversalRecovery.py ctl install         ONE-TIME: creates the short commands below
Short commands (after the one-time install):
  Start UniversalBot-2 <secret>      start the bot (creates its service the first time)
  Stop UniversalBot-2 <secret>       stop the bot (its orders stay on the exchange)
  Restart UniversalBot-2 <secret>    stop, cancel this bot's orders, reset its saved data, start fresh
  Status                             list every bot, its secret and whether it is running
NOTE: this file runs UniversalBot-2.py inside itself, so BOTH files must stay in the same folder.

What it fixes
  Every order belongs to one grid slot, identified by its "home" price (the level the slot started at).
  The home price is written into the order's client_order_id (e.g. ...-h216-... = home 2.16 at tick 0.01) and
  into the bot's state. After a fill, the opposite order is placed at the slot's exact grid price, NOT at the
  price the order happened to fill at. So when the market skips levels (2.15 -> 2.21) and orders fill at better
  prices, the grid keeps its sequence instead of stacking many orders on one price.
Recovery extras
  - an order the exchange cancels (not you) is placed again at the same price (max 3 times per hour per level)
  - every minute: a wider look-back for fills whose counter order was missed
  - after any fill the bot polls faster for 30 seconds
  - warns in the log if two live orders share a price
"""
import argparse, datetime, getpass, hashlib, importlib.util, json, os, re, shutil, subprocess, sys, time, uuid
from pathlib import Path

FAST_POLL = 1                     # seconds between checks right after a fill
FAST_FOR = 30                     # ...for this many seconds
HEAL_EVERY = 60                   # seconds between recovery checks
DEEP_WINDOW_US = 2 * 3600 * 1_000_000   # recovery look-back for missed fills (2 hours)
MAX_RECOVER = 3                   # re-placements of the same level per hour before giving up

UB = None                         # the loaded UniversalBot-2.py module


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


def make_bot_class():
    dec, txt, log = UB.dec, UB.txt, UB.log

    class RecoveryBot(UB.Bot):
        def __init__(self, secret):
            super().__init__(secret)
            self.last_heal, self.fast_until, self.heals = 0, 0, 0
            self.window_us = UB.SCAN_OVERLAP_US
            self.normal_poll = UB.POLL_SECONDS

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
                i["home"], changed = txt(self.home(i)), True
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

        def put(self, side, px, qty, role, home, seed):
            cid = self.tcid(home, seed)
            self.queue(side, px, qty, role, cid)
            if cid in self.state["pending"]:
                self.state["pending"][cid]["home"] = txt(home)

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
                log(f"FILL {info['side']} {qty} @ {f.get('price')} slot={txt(home)} -> {side} @ {txt(self.rnd(px))}")
            s["processed_fills"] = s["processed_fills"][-UB.KEEP_FILLS:]
            s["last_fill_scan_us"] = int(time.time() * 1e6)
            if time.time() - self.saved_at > UB.SAVE_EVERY:
                self.save()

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
                log(f"ORDER {oid} cancelled by exchange ({reason}): NOT re-placed")
                return
            s = self.state
            key = f"{info['side']}@{info['price']}"
            hist = [t for t in s.setdefault("recovered", {}).get(key, []) if time.time() - t < 3600]
            if len(hist) >= MAX_RECOVER:
                log(f"RECOVERY GAVE UP on {key}: cancelled {len(hist)} times in the last hour (reason={reason or 'unknown'})")
                return
            s["recovered"][key] = hist + [time.time()]
            try:
                self.put(info["side"], info["price"], left, info["role"], self.home(info), f"rec-{oid}")
                log(f"RECOVERY: re-placing {info['side']} {left} @ {info['price']} (reason={reason or 'unknown'})")
            except RuntimeError as e:
                log(f"RECOVERY FAILED for {oid}: {e}")

        # ---- loop hooks ----
        def submit(self, active):
            self.tag_pending()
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
            if self.heals % 5 == 1:
                log(f"GRID live={len(active)} queued={len(self.state['pending'])}")

        def run(self):
            log(f"GRID RECOVERY ON | slot tags in order ids, exact-level counter orders, auto re-place")
            super().run()

    return RecoveryBot


def audit(secret):
    """Read-only grid report. Never places or cancels anything."""
    c = UB.config(secret)
    api = UB.Delta(c)
    slug = re.sub(r"[^A-Za-z0-9_-]", "_", secret)
    path = Path(UB.STATE_DIR) / f"{slug}_{c['Symbol']}.json"
    st = json.loads(path.read_text()) if path.exists() else {}
    prefix = "U" + hashlib.sha1(secret.encode()).hexdigest()[:6].upper() + "-"
    known = st.get("orders", {})
    live = [o for o in api.active() if str(o["id"]) in known or str(o.get("client_order_id") or "").startswith(prefix)]
    queued = list(st.get("pending", {}).values())
    tick, dec = api.tick, UB.dec

    def rnd(v):
        return (dec(v) / tick).to_integral_value(rounding=UB.ROUND_HALF_UP) * tick

    rows = []   # (side, price, qty, home)
    for o in live:
        info = known.get(str(o["id"])) or {"side": o.get("side"), "price": o.get("limit_price")}
        m = re.search(r"-h(\d+)-", str(o.get("client_order_id") or ""))
        home = rnd(dec(m.group(1)) * tick) if m else rnd(home_of(c, {**info, "home": info.get("home")}))
        rows.append((o.get("side"), rnd(o.get("limit_price") or info["price"]), int(o.get("unfilled_size") or 0), home))
    for i in queued:
        rows.append((i["side"], rnd(i["price"]), int(i["size"]), rnd(home_of(c, i))))

    print(f"Grid audit | secret={secret} {c['Symbol']} {c['Strategy']}")
    print(f"Live orders: {len(live)}   queued (not placed yet): {len(queued)}")
    for side, px, qty, home in sorted(rows, key=lambda r: r[1], reverse=True):
        print(f"  {side:<4} {txt(px):>10}  x{qty}   slot {txt(home)}")
    price_dups = {}
    for side, px, qty, home in rows:
        price_dups[(side, px)] = price_dups.get((side, px), 0) + 1
    dups = [f"{s} {txt(p)} x{n}" for (s, p), n in price_dups.items() if n > 1]
    print("Same-price duplicates: " + (", ".join(dups) if dups else "none"))
    missing, off = [], []
    anchor = st.get("anchor")
    if anchor:
        sign = 1 if c["Strategy"] == "SELL_LADDER" else -1
        cap = c["Max_Position"] // c["Order_Size"]
        grid = {k: rnd(dec(anchor) + sign * c["Step"] * k) for k in range(1, cap + 1)}
        homes = {h for *_, h in rows}
        top = max([k for k, v in grid.items() if v in homes] or [cap])
        missing = [txt(grid[k]) for k in range(1, top + 1) if grid[k] not in homes]
        off = sorted(txt(h) for h in homes if h not in grid.values())
        print("Missing grid levels: " + (", ".join(missing) if missing else "none"))
        print("Off-grid slots: " + (", ".join(off) if off else "none"))
    else:
        print("(no starting price saved in state, so gaps cannot be checked)")
    print("VERDICT: " + ("GRID OK" if not (dups or missing or off) else "GRID BROKEN - see above; a fresh restart rebuilds it"))


def txt(v):
    return UB.txt(v)


# ---------------------------------------------------------------- start / stop / restart commands
VERBS = ("start", "stop", "restart", "status", "install")
SYSD = Path(os.environ.get("UB_SYSTEMD_DIR", "/etc/systemd/system"))
HERE = Path(__file__).resolve().parent
EXEC_RE = re.compile(r"^ExecStart=.*?(?:UniversalBot|UniversalRecovery)[^\s]*\.py\s+([^\s]+)\s*$", re.M)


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
    return dropin.exists() or "UniversalRecovery.py" in (SYSD / f"{unit}.service").read_text()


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

[Service]
Type=simple
User={getpass.getuser()}
WorkingDirectory={HERE}
Environment=AWS_REGION={os.environ.get("AWS_REGION", "ap-south-1")}
ExecStart={exec_line(secret)}
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
""")
        sudo("systemctl", "daemon-reload")
        sudo("systemctl", "enable", unit)
        print(f"Created service {unit} for {secret}.")
    elif not recovery_on(unit):
        sudo("mkdir", "-p", str(SYSD / f"{unit}.service.d"))
        write_root(SYSD / f"{unit}.service.d" / "recovery.conf", f"[Service]\nExecStart=\nExecStart={exec_line(secret)}\n")
        sudo("systemctl", "daemon-reload")
        print(f"Grid recovery switched ON for {unit}.")
    return unit


def cancel_and_reset(secret):
    """Cancel this bot's own open orders (manual orders stay) and delete its saved data. Bot must be stopped."""
    c = UB.config(secret)
    state = Path(UB.STATE_DIR) / (re.sub(r"[^A-Za-z0-9_-]", "_", secret) + "_" + c["Symbol"] + ".json")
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
    for u, s in rows:
        print(f"{u:<22} secret={s:<16} running={'yes' if running(u) else 'NO ':<3}  grid recovery={'ON' if recovery_on(u) else 'off'}")


def do_install():
    bindir = Path(os.environ.get("UB_BIN_DIR", "/usr/local/bin"))
    me = Path(__file__).resolve()
    made, skipped = [], []
    for name, verb in [("Start", "start"), ("Stop", "stop"), ("Restart", "restart"), ("Status", "status"),
                       ("UniversalBot-2", "auto"), ("start", "start"), ("stop", "stop"),
                       ("restart", "restart"), ("status", "status")]:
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
        sys.exit("Use: Start|Stop|Restart UniversalBot-2 <secret>   or   Status")
    verb, rest = args[0].lower(), [a for a in args[1:] if a.lower() != "universalbot-2"]
    if verb == "auto":                                  # "UniversalBot-2 <secret>" means start
        verb = rest.pop(0).lower() if rest and rest[0].lower() in VERBS else "start"
    if verb == "install":
        return do_install()
    if verb == "status":
        return do_status(rest[0] if rest else None)
    if len(rest) != 1 or not re.fullmatch(r"[A-Za-z0-9_.@-]+", rest[0]):
        sys.exit(f"Use: {verb.capitalize()} UniversalBot-2 <secret name>   (letters, numbers, _ - . only)")
    secret = rest[0]
    unit = find_unit(secret)
    since = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    if verb == "start":
        if unit and running(unit):
            print(f"{secret} is already running ({unit}). Grid recovery: {'ON' if recovery_on(unit) else 'off - use Restart to switch it on'}.")
            return
        unit = ensure_unit(secret, unit)
        sudo("systemctl", "start", unit)
        show_start(unit, since)
    elif verb == "stop":
        if not unit:
            sys.exit(f"No service found for {secret}. Run Status to see all bots.")
        sudo("systemctl", "stop", unit)
        print(f"{secret} stopped ({unit}). Its open orders are STILL on the exchange - Restart cancels them and starts fresh.")
    elif verb == "restart":
        print(f"1/4 Stopping {secret}...")
        if unit:
            sudo("systemctl", "stop", unit)
        print("2/4 Cancelling its orders and resetting its saved data...")
        UB = load_bot(str(HERE / "UniversalBot-2.py"))
        try:
            cancel_and_reset(secret)
        except BaseException as e:
            sys.exit(f"STOPPED: {e}. The bot is OFF and its old data is kept. Nothing was deleted. "
                     f"To resume the old grid run: Start UniversalBot-2 {secret}")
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
    audit(a.secret) if a.audit else make_bot_class()(a.secret).run()


if __name__ == "__main__":
    main()
