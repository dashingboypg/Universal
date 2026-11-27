#!/usr/bin/env python3
"""count - how many lots every UniversalBot service has completed, and the INR earned.

  python3 counts.py install      ONE-TIME: creates the short command  count
  count                          report for every bot found in /etc/systemd/system
  count BhavuSNXX DevenSNXX      only these secrets
  count --daily                  add a day-by-day table
  count --rescan                 forget the saved counts and fetch everything again
  count --days 180               how far back the FIRST fetch goes (default 90; later runs only fetch new fills)
  count --rate 0.8               INR earned per completed lot (default 0.8)
  count --account                count every fill on that account/symbol, not only this bot's own orders (cross-check)

What is counted
  A "completed lot" is one lot that went all the way round: SELL_LADDER = a buy-back filled, BUY_LADDER = a sell-back
  filled. Each completed lot earns the rate (1 lot = 0.8, 2 lots = 1.6). Cancelled or still-open orders never count,
  and the numbers do not shrink when the bot forgets old orders, because they come from the exchange's own fill history
  (fills whose client order id carries this bot's prefix, so several bots on one account stay separate).
  Counts are cached in universal-state/counts-cache.json so later runs only fetch the new fills.
NOTE: UniversalBot-2.py must be in the same folder as this file.
"""
import argparse, datetime as dt, hashlib, importlib.util, json, os, re, shutil, subprocess, sys, time
from decimal import Decimal
from pathlib import Path

RATE_INR = Decimal("0.8")         # INR earned per completed lot
FIRST_FETCH_DAYS = 90
OVERLAP_US = 600_000_000          # re-read the last 10 minutes on every run; fill ids make this safe
CHUNK_US = 7 * 86400 * 1_000_000  # long histories are fetched in 7-day pieces
KEEP_IDS_US = 3600 * 1_000_000    # fill ids newer than this are kept in the cache for de-duplication
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
HERE = Path(__file__).resolve().parent
SYSD = Path(os.environ.get("UB_SYSTEMD_DIR", "/etc/systemd/system"))
EXEC_RE = re.compile(r"^ExecStart=.*?(?:UniversalBot|UniversalRecovery)[^\s]*\.py\s+([^\s]+)\s*$", re.M)
UB = None


def load_bot():
    path = HERE / "UniversalBot-2.py"
    if not path.exists():
        sys.exit(f"{path} not found - keep counts.py in the same folder as UniversalBot-2.py")
    spec = importlib.util.spec_from_file_location("universalbot", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def discover():
    """Secret names of every service that runs UniversalBot-2.py / UniversalRecovery.py (first-seen order)."""
    out = []
    for f in sorted(SYSD.glob("*.service")):
        try:
            m = EXEC_RE.search(f.read_text())
        except OSError:
            continue
        if m and m.group(1) not in out:
            out.append(m.group(1))
    return out


def fill_ts_us(f):
    """Fill time in microseconds (the exchange sends an ISO string; numbers are handled too). None if unreadable."""
    v = f.get("created_at") or f.get("timestamp")
    try:
        if isinstance(v, (int, float)) or (isinstance(v, str) and v.strip().isdigit()):
            n = int(v)
            return n if n > 10 ** 15 else n * 1000 if n > 10 ** 12 else n * 1_000_000
        s = str(v).strip().replace("Z", "+00:00")
        s = re.sub(r"\.(\d+)", lambda m: "." + (m.group(1) + "000000")[:6], s)
        d = dt.datetime.fromisoformat(s)
        if d.tzinfo is None:
            d = d.replace(tzinfo=dt.timezone.utc)
        return int(d.timestamp() * 1_000_000)
    except (ValueError, TypeError):
        return None


def day_of(ts_us):
    return dt.datetime.fromtimestamp(ts_us / 1e6, IST).strftime("%Y-%m-%d")


def load_cache(path):
    try:
        c = json.loads(path.read_text())
        if c.get("version") == 1:
            return c
    except (OSError, ValueError):
        pass
    return {"version": 1, "bots": {}}


def save_cache(path, cache):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(cache, separators=(",", ":")))
    os.replace(tmp, path)


def fetch_bot(secret, days, rescan, account, cache, debug=False):
    """Pull new fills for one bot into the cache. Returns the bot's cache entry."""
    c = UB.config(secret)
    api = UB.Delta(c)
    strategy = c["Strategy"]
    closing = "buy" if strategy == "SELL_LADDER" else "sell"
    prefix = "U" + hashlib.sha1(secret.encode()).hexdigest()[:6].upper() + "-"
    slug = re.sub(r"[^A-Za-z0-9_-]", "_", secret)
    known = set()
    try:                                   # order ids the bot still remembers: a fallback if fills carry no client id
        known = set(json.loads((Path(UB.STATE_DIR) / f"{slug}_{c['Symbol']}.json").read_text()).get("orders", {}))
    except (OSError, ValueError):
        pass
    now = int(time.time() * 1e6)
    e = cache["bots"].get(secret)
    if rescan or not e or e.get("symbol") != c["Symbol"] or e.get("strategy") != strategy or e.get("account") != account:
        e = {"symbol": c["Symbol"], "strategy": strategy, "account": account, "last_us": 0, "since_us": now,
             "ids": {}, "days": {}, "seen": 0, "mine": 0, "nocid": 0}
        start = now - int(days * 86400 * 1e6)
    else:
        start = e["last_us"] - OVERLAP_US
    e["since_us"] = min(e["since_us"], start)
    ids, newest, shown = e["ids"], e["last_us"], False
    a = start
    while a < now + 60_000_000:
        for f in api.pages("/v2/fills", product_id=api.pid, start_time=a, end_time=min(a + CHUNK_US + OVERLAP_US, now + 60_000_000)):
            if debug and not shown:
                print("  raw fill sample:", json.dumps(f)[:400])
                shown = True
            fid = str(f.get("id", ""))
            if not fid or fid in ids:
                continue
            ts = fill_ts_us(f) or now
            cid = str(f.get("client_order_id") or "")
            e["seen"] += 1
            if not cid:
                e["nocid"] += 1
            if not (account or cid.startswith(prefix) or str(f.get("order_id", "")) in known):
                ids[fid] = ts                # someone else's fill: remember the id so it is not looked at again
                continue
            size, side = int(f.get("size", 0)), str(f.get("side", "")).lower()
            d = e["days"].setdefault(day_of(ts), {"buy": 0, "sell": 0, "closed": 0})
            if side in ("buy", "sell"):
                d[side] += size
                if side == closing:
                    d["closed"] += size
            e["mine"] += 1
            ids[fid] = ts
            newest = max(newest, ts)
        a += CHUNK_US
    e["last_us"] = max(newest, e["last_us"], start)
    e["ids"] = {k: v for k, v in ids.items() if v >= e["last_us"] - KEEP_IDS_US}
    cache["bots"][secret] = e
    return e


def money(lots, rate):
    return f"{lots * rate:,.2f}"


def summarise(e):
    today = dt.datetime.now(IST).date()
    week = {(today - dt.timedelta(days=i)).strftime("%Y-%m-%d") for i in range(7)}
    t = lambda key: sum(d[key] for d in e["days"].values())
    return {"today": e["days"].get(today.strftime("%Y-%m-%d"), {}).get("closed", 0),
            "week": sum(d["closed"] for k, d in e["days"].items() if k in week),
            "total": t("closed"), "buy": t("buy"), "sell": t("sell")}


def report(rows, rate, daily):
    since = min((r["e"]["since_us"] for r in rows), default=0)
    print("\n========= COMPLETED LOTS =========")
    print(f"1 completed lot = Rs {rate}")
    if since:
        print(f"counted from {day_of(since)} (IST)")
    gt = gw = gd = 0
    for r in rows:
        s, e = r["s"], r["e"]
        print(f"\n{r['secret']}  [{e['strategy']}]")
        print(f"  today  : {s['today']:>6,} lots  Rs {money(s['today'], rate):>10}")
        print(f"  7 days : {s['week']:>6,} lots  Rs {money(s['week'], rate):>10}")
        print(f"  total  : {s['total']:>6,} lots  Rs {money(s['total'], rate):>10}")
        print(f"  fills  : {s['buy']:,} buy / {s['sell']:,} sell lots")
        if e["seen"] and not e["mine"] and not e.get("account"):
            print("  ! no fills matched this bot's order ids - try: count --account")
        gd, gw, gt = gd + s["today"], gw + s["week"], gt + s["total"]
        if daily:
            for day in sorted(e["days"], reverse=True)[:14]:
                n = e["days"][day]["closed"]
                print(f"    {day}  {n:>5,} lots  Rs {money(n, rate):>9}")
    print("\n========= ALL BOTS =========")
    print(f"  today  : {gd:>6,} lots  Rs {money(gd, rate):>10}")
    print(f"  7 days : {gw:>6,} lots  Rs {money(gw, rate):>10}")
    print(f"  total  : {gt:>6,} lots  Rs {money(gt, rate):>10}")
    print("==================================")


def do_install():
    target = Path("/usr/local/bin")
    me = Path(__file__).resolve()
    for name in ("count", "Count"):
        other = shutil.which(name)
        if other and Path(other).resolve() != (target / name).resolve():
            print(f"Skipped {name}: that name is already used by another program")
            continue
        subprocess.run(["sudo", "tee", str(target / name)], input=f'#!/bin/bash\nexec "{sys.executable}" "{me}" "$@"\n',
                       text=True, stdout=subprocess.DEVNULL, check=True)
        subprocess.run(["sudo", "chmod", "755", str(target / name)], check=True)
        print(f"Installed command: {name}")
    print("Try:  count")


def main(argv=None):
    global UB
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["install"]:
        return do_install()
    ap = argparse.ArgumentParser(description="Completed-lot report for UniversalBot services")
    ap.add_argument("secrets", nargs="*", help="secret names (default: every bot service found)")
    ap.add_argument("--days", type=float, default=FIRST_FETCH_DAYS)
    ap.add_argument("--rate", type=Decimal, default=RATE_INR)
    ap.add_argument("--rescan", action="store_true")
    ap.add_argument("--account", action="store_true")
    ap.add_argument("--daily", action="store_true")
    ap.add_argument("--debug", action="store_true")
    a = ap.parse_args(argv)
    UB = load_bot()
    secrets = a.secrets or discover()
    if not secrets:
        sys.exit("No bot services found. Name the secrets: count BhavuSNXX DevenSNXX")
    cpath = Path(UB.STATE_DIR) / "counts-cache.json"
    cache, rows = load_cache(cpath), []
    for sec in secrets:
        print(f"reading {sec} ...", flush=True)
        try:
            e = fetch_bot(sec, a.days, a.rescan, a.account, cache, a.debug)
        except Exception as ex:
            print(f"  ERROR {sec}: {ex}")
            continue
        rows.append({"secret": sec, "e": e, "s": summarise(e)})
        save_cache(cpath, cache)
    if rows:
        report(rows, a.rate, a.daily)


if __name__ == "__main__":
    main()
