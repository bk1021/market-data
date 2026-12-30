"""Daily market prices for the morning briefing dashboard.

First run: downloads about two years of daily open/high/low/close for every
symbol below. Later runs: re-download only the last couple of weeks and merge
them in, so new days are added and any revised day is corrected. Weekly candles
are built by the dashboard from these daily bars.

Output (all under data/):
  <id>.csv      one file per symbol: date,open,high,low,close
  status.json   what was updated, the last good date per symbol, and any errors

To add or remove a market, edit the SYMBOLS list only.

Futures (Brent, WTI, gold, silver, copper, natural gas) are fetched from one
named contract at a time, not Yahoo's "=F" line: the front month, up to its
last trading day (metals: up to the day before delivery notices start). Around
each monthly switch, Yahoo's =F history stays on the expiring contract while
its newest row comes from the next one, so the day's change mixed two
contracts (Brent showed -3.58% on Dec 29, 2026; February fell 0.87%). When the
job moves to the next contract, every older row is scaled by next/old on a day
both traded, so consecutive closes always compare one contract and the latest
price is the real price of the contract in use. See FUTURES below.
"""

import csv
import json
import math
import os
import sys
import time
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests
import yfinance as yf

# (Yahoo symbol, file id, display name, group, TradingView symbol, decimals)
SYMBOLS = [
    # Indices
    ("^GSPC", "spx", "S&P 500", "Indices", "SP:SPX", 2),
    ("^IXIC", "nasdaq", "Nasdaq Composite", "Indices", "NASDAQ:IXIC", 2),
    ("^DJI", "dow", "Dow Jones", "Indices", "DJ:DJI", 2),
    ("^VIX", "vix", "VIX volatility", "Indices", "TVC:VIX", 2),
    ("^N225", "nikkei", "Nikkei 225", "Indices", "TVC:NI225", 2),
    ("^KS11", "kospi", "KOSPI", "Indices", "KRX:KOSPI", 2),
    ("^TWII", "taiex", "TAIEX", "Indices", "TWSE:TAIEX", 2),
    ("^HSI", "hsi", "Hang Seng", "Indices", "TVC:HSI", 2),
    ("000001.SS", "shanghai", "Shanghai Composite", "Indices", "SSE:000001", 2),
    ("^STI", "sti", "Straits Times", "Indices", "TVC:STI", 2),
    ("^KLSE", "klci", "FBM KLCI", "Indices", "FTSEMYX:FBMKLCI", 2),
    ("^FTSE", "ftse", "FTSE 100", "Indices", "TVC:UKX", 2),
    ("^GDAXI", "dax", "DAX", "Indices", "XETR:DAX", 2),
    # Currencies
    ("USDSGD=X", "usdsgd", "USD/SGD", "Currencies", "FX_IDC:USDSGD", 4),
    ("USDMYR=X", "usdmyr", "USD/MYR", "Currencies", "FX_IDC:USDMYR", 4),
    ("SGDMYR=X", "sgdmyr", "SGD/MYR", "Currencies", "FX_IDC:SGDMYR", 4),
    ("EURUSD=X", "eurusd", "EUR/USD", "Currencies", "FX:EURUSD", 4),
    ("USDJPY=X", "usdjpy", "USD/JPY", "Currencies", "FX:USDJPY", 2),
    ("GBPUSD=X", "gbpusd", "GBP/USD", "Currencies", "FX:GBPUSD", 4),
    ("AUDUSD=X", "audusd", "AUD/USD", "Currencies", "FX:AUDUSD", 4),
    ("USDCNY=X", "usdcny", "USD/CNY", "Currencies", "FX_IDC:USDCNY", 4),
    ("USDHKD=X", "usdhkd", "USD/HKD", "Currencies", "FX_IDC:USDHKD", 4),
    ("USDKRW=X", "usdkrw", "USD/KRW", "Currencies", "FX_IDC:USDKRW", 2),
    ("USDTWD=X", "usdtwd", "USD/TWD", "Currencies", "FX_IDC:USDTWD", 3),
    ("USDTHB=X", "usdthb", "USD/THB", "Currencies", "FX_IDC:USDTHB", 3),
    ("USDIDR=X", "usdidr", "USD/IDR", "Currencies", "FX_IDC:USDIDR", 0),
    ("DX-Y.NYB", "dxy", "US dollar index", "Currencies", "TVC:DXY", 2),
    # Commodities (front-month futures)
    ("BZ=F", "brent", "Brent crude", "Commodities", "ICEEUR:BRN1!", 2),
    ("CL=F", "wti", "WTI crude", "Commodities", "NYMEX:CL1!", 2),
    ("GC=F", "gold", "Gold", "Commodities", "COMEX:GC1!", 1),
    ("SI=F", "silver", "Silver", "Commodities", "COMEX:SI1!", 3),
    ("HG=F", "copper", "Copper", "Commodities", "COMEX:HG1!", 4),
    ("NG=F", "natgas", "Natural gas", "Commodities", "NYMEX:NG1!", 3),
]

# Named contracts for the futures above, so every close in a file comes from
# the same contract as its neighbour. Yahoo ticker: root + month code + yy +
# exchange, e.g. BZG27.NYM = Brent February 2027.
#   file id: (root, exchange, contract months, rule for the last day followed)
# Each file follows the front month, the contract that news reports quote,
# up to its last trading day, and moves to the next contract the day after.
# The metals move the day before delivery notices start, because from then
# on news quotes the next active month. Only fixed-date holidays are counted.
FUTURES = {
    "brent": ("BZ", "NYM", range(1, 13), "brent"),   # last business day, 2 months before
    "wti": ("CL", "NYM", range(1, 13), "wti"),       # 3 business days before the 25th, month before
    "natgas": ("NG", "NYM", range(1, 13), "natgas"),  # 3 business days before the month starts
    "gold": ("GC", "CMX", (2, 4, 6, 8, 10, 12), "metal"),
    "silver": ("SI", "CMX", (3, 5, 7, 9, 12), "metal"),
    "copper": ("HG", "CMX", (3, 5, 7, 9, 12), "metal"),
}
MONTH_CODES = "FGHJKMNQUVXZ"

DATA_DIR = "data"
BACKFILL_DAYS = 2 * 366     # first run
OVERLAP_DAYS = 14           # later runs re-fetch this many days
KEEP_DAYS = 3 * 366         # older bars are trimmed to keep files small
RETRIES = 4

# Backup source for the Asian indices. Yahoo often posts a finished Asian day
# a day or two late, so CNBC's quote feed fills in the latest session when
# Yahoo doesn't have it yet. Yahoo's bar always wins when both have a day, and
# a backup failure never stops the run. (Stooq was tried on Dec 24 and sent a
# web page instead of prices to GitHub's runners, so it isn't used.)
#   file id: (CNBC symbol, exchange time zone)
BACKUP = {
    "nikkei": (".N225", "Asia/Tokyo"),
    "kospi": (".KS11", "Asia/Seoul"),
    "taiex": (".TWII", "Asia/Taipei"),
    "hsi": (".HSI", "Asia/Hong_Kong"),
    "shanghai": (".SSEC", "Asia/Shanghai"),
    "sti": (".STI", "Asia/Singapore"),
    "klci": (".KLSE", "Asia/Kuala_Lumpur"),
}
HEADERS = {"User-Agent": "Mozilla/5.0 (market-data price job)"}


def _num(x):
    return float(str(x).replace(",", "").strip())


def cnbc_bar(symbol, tz):
    """The latest finished session from CNBC's quote feed, as {date: [o, h, l, c]}."""
    r = requests.get("https://quote.cnbc.com/quote-html-webservice/restQuote/symbolType/symbol",
                     headers=HEADERS, timeout=20,
                     params={"symbols": symbol, "requestMethod": "itv", "noform": "1",
                             "partnerId": "2", "fund": "1", "exthrs": "1", "output": "json"})
    r.raise_for_status()
    q = r.json()["FormattedQuoteResult"]["FormattedQuote"][0]
    # last_time usually carries an offset (2026-12-23T15:30:00.000+0900), but
    # the Nikkei's came without one on Dec 24, so read a bare time as the
    # exchange's own clock.
    t = datetime.fromisoformat(q["last_time"])
    if t.tzinfo is None:
        t = t.replace(tzinfo=ZoneInfo(tz))
    if datetime.now(timezone.utc) - t < timedelta(minutes=45):
        return {}  # market may still be trading; wait for the close
    o, h, l, c = (_num(q[k]) for k in ("open", "high", "low", "last"))
    return {t.astimezone(ZoneInfo(tz)).date().isoformat(): [o, h, l, c]}


def fill_from_backup(sid, rows, start):
    """Add the latest session from CNBC if Yahoo lacks it. Returns the dates added."""
    if sid not in BACKUP or not rows:
        return []
    cnbc_sym, tz = BACKUP[sid]
    ref = rows[max(rows)][3]  # latest Yahoo close, to catch a bad or scaled price
    try:
        got = cnbc_bar(cnbc_sym, tz)
        print(f"     {sid:10} cnbc: {len(got)} bars" + (f", last {max(got)}" if got else ""))
    except Exception as e:
        print(f"     {sid:10} cnbc failed: {str(e)[:120]}")
        return []
    added = []
    for d, (o, h, l, c) in sorted(got.items()):
        day = date.fromisoformat(d)
        if d in rows or day > date.today() or day.weekday() >= 5 or day < start:
            continue
        if c <= 0 or abs(c / ref - 1) > 0.15:
            print(f"     {sid:10} cnbc skipped {d}: close {c} too far from {ref}")
            continue
        o = o if o > 0 else c
        rows[d] = [o, max(h, o, c), min(l, o, c) if l > 0 else min(o, c), c]
        added.append(d)
    return added


HOLIDAYS = {(1, 1), (7, 4), (12, 25)}  # fixed-date exchange holidays; others not counted


def _bday_back(d, n=0):
    """The business day n business days before d (n=0: d, or the business day before it)."""
    def off(x):
        return x.weekday() >= 5 or (x.month, x.day) in HOLIDAYS
    while off(d):
        d -= timedelta(days=1)
    for _ in range(n):
        d -= timedelta(days=1)
        while off(d):
            d -= timedelta(days=1)
    return d


def _month(y, m, back):
    """(year, month) `back` months before y-m."""
    i = y * 12 + (m - 1) - back
    return i // 12, i % 12 + 1


def last_day_followed(rule, y, m):
    """The last day a file follows the contract for month m of year y."""
    if rule == "brent":  # last business day of the second month before
        py, pm = _month(y, m, 1)
        return _bday_back(date(py, pm, 1) - timedelta(days=1))
    if rule == "wti":  # 3 business days before the 25th (or the business day before it), month before
        py, pm = _month(y, m, 1)
        return _bday_back(_bday_back(date(py, pm, 25)), 3)
    if rule == "natgas":  # 3 business days before the first day of the month
        return _bday_back(date(y, m, 1) - timedelta(days=1), 2)
    if rule == "metal":  # the day before first notice day (last business day of the month before)
        return _bday_back(_bday_back(date(y, m, 1) - timedelta(days=1)), 1)
    raise ValueError(rule)


def active_contract(sid, day):
    """The Yahoo ticker of the contract this file follows on `day`."""
    root, exch, months, rule = FUTURES[sid]
    for k in range(0, 30):
        y, m = _month(day.year, day.month, -k)
        if m in months and last_day_followed(rule, y, m) >= day:
            return f"{root}{MONTH_CODES[m - 1]}{y % 100:02d}.{exch}"
    raise RuntimeError(f"no contract found for {sid}")


def fetch_future(sid, rows, start, prev_contract, today):
    """Bars of the contract in use, with `rows` scaled in place when the
    contract changes. Returns (bars, contract, roll info or None)."""
    contract = active_contract(sid, today)
    new = fetch(contract, start, retries=2)  # fail fast; the =F line is the fallback
    roll = None
    if contract != prev_contract and rows:
        common = sorted(d for d in new if d in rows)
        if not common:
            raise RuntimeError(f"{contract} shares no day with the saved file")
        d = common[0]  # earliest day in the re-fetched window: a settled bar of the old series
        ratio = new[d][3] / rows[d][3]
        if not 0.8 < ratio < 1.25:
            raise RuntimeError(f"{contract} close {new[d][3]} vs saved {rows[d][3]} on {d} is too far apart")
        for k in rows:
            rows[k] = [v * ratio for v in rows[k]]
        roll = {"from": prev_contract, "to": contract, "on": d, "ratio": round(ratio, 6)}
        print(f"roll {sid:10} {prev_contract} -> {contract}: older rows x {ratio:.5f} (closes on {d})")
    return new, contract, roll


def read_csv(path):
    rows = {}
    if os.path.exists(path):
        with open(path, newline="") as f:
            for r in csv.DictReader(f):
                rows[r["date"]] = [float(r["open"]), float(r["high"]), float(r["low"]), float(r["close"])]
    return rows


def write_csv(path, rows, decimals):
    tmp = path + ".tmp"
    with open(tmp, "w", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(["date", "open", "high", "low", "close"])
        for d in sorted(rows):
            w.writerow([d] + [f"{v:.{decimals}f}" for v in rows[d]])
    os.replace(tmp, path)


def fetch(symbol, start, retries=RETRIES):
    """Daily bars from `start` (a date) to now, as {date: [o, h, l, c]}."""
    # Ask for bars up to two days ahead. With no end date, yfinance stops at
    # "now" and drops the newest Asian bar after Asia's midnight, so Asian
    # indices came in a day behind.
    end = date.today() + timedelta(days=2)
    last_err = None
    for attempt in range(retries):
        try:
            df = yf.Ticker(symbol).history(start=start.isoformat(), end=end.isoformat(),
                                           interval="1d", auto_adjust=False, actions=False)
            if df is None or df.empty:
                raise RuntimeError("no rows returned")
            out = {}
            now_utc = datetime.now(timezone.utc)
            for ts, r in df.iterrows():
                if ts > now_utc:  # a day that hasn't started yet; never save it
                    print(f"skip {symbol:10} bar stamped {ts} is in the future")
                    continue
                vals = [r["Open"], r["High"], r["Low"], r["Close"]]
                if any(v is None or (isinstance(v, float) and math.isnan(v)) for v in vals):
                    continue
                o, h, l, c = (float(v) for v in vals)
                if c <= 0:
                    continue
                if o <= 0:  # some sources leave open empty on quiet days
                    o = c
                out[ts.date().isoformat()] = [o, max(h, o, c), min(l, o, c) if l > 0 else min(o, c), c]
            if not out:
                raise RuntimeError("rows had no prices")
            return out
        except Exception as e:  # network hiccup, rate limit, Yahoo change
            last_err = e
            time.sleep(5 * (attempt + 1) ** 2)
    raise RuntimeError(f"{symbol}: {last_err}")


def main():
    os.makedirs(DATA_DIR, exist_ok=True)
    status_path = os.path.join(DATA_DIR, "status.json")
    old = {}
    if os.path.exists(status_path):
        with open(status_path) as f:
            old = {s["id"]: s for s in json.load(f).get("symbols", [])}

    today = date.today()
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    out, failures = [], 0
    for sym, sid, name, group, tv, dec in SYMBOLS:
        path = os.path.join(DATA_DIR, f"{sid}.csv")
        rows = read_csv(path)
        entry = {"symbol": sym, "id": sid, "name": name, "group": group, "tv": tv,
                 "decimals": dec, "file": f"{sid}.csv"}
        if len(rows) < 30:
            start = today - timedelta(days=BACKFILL_DAYS)
        else:
            start = date.fromisoformat(max(rows)) - timedelta(days=OVERLAP_DAYS)
        try:
            if sid in FUTURES:
                prev_contract = old.get(sid, {}).get("contract")
                try:
                    new, contract, roll = fetch_future(sid, rows, start, prev_contract, today)
                    entry["contract"] = contract
                    if roll:
                        entry["roll"] = roll
                except Exception as e:
                    # Keep the dashboard fed from Yahoo's =F line; its newest
                    # day may then mix two contracts again.
                    print(f"warn {sid:10} named contract failed, using {sym}: {str(e)[:150]}")
                    new = fetch(sym, start)
                    entry["contract"] = prev_contract
                    entry["contract_error"] = str(e)[:200]
            else:
                new = fetch(sym, start)
            rows.update(new)
            added = fill_from_backup(sid, rows, start)
            if added:
                entry["backup_days"] = added
                print(f"     {sid:10} filled from backup: {', '.join(added)}")
            cutoff = (today - timedelta(days=KEEP_DAYS)).isoformat()
            rows = {d: v for d, v in rows.items() if d >= cutoff}
            write_csv(path, rows, dec)
            entry.update(ok=True, error=None, last_ok_run=now)
            print(f"ok   {sym:10} {len(rows):4} bars, last {max(rows)}")
        except Exception as e:
            failures += 1
            prev = old.get(sid, {})
            entry.update(ok=False, error=str(e)[:200], last_ok_run=prev.get("last_ok_run"))
            if sid in FUTURES:  # nothing was saved, so the file still follows the old contract
                entry.pop("roll", None)
                entry["contract"] = prev.get("contract")
            print(f"FAIL {sym:10} {e}", file=sys.stderr)
        entry["rows"] = len(rows)
        entry["last_date"] = max(rows) if rows else None
        out.append(entry)
        time.sleep(1)  # be gentle with Yahoo

    with open(status_path, "w") as f:
        json.dump({"updated_at": now, "failed": failures, "symbols": out}, f, indent=1)
        f.write("\n")

    if failures == len(SYMBOLS):
        sys.exit("Every symbol failed; Yahoo may be blocking this run.")


if __name__ == "__main__":
    main()
