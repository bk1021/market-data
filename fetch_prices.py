"""Daily market prices for the morning briefing dashboard.

First run: downloads about two years of daily open/high/low/close for every
symbol below. Later runs: re-download only the last couple of weeks and merge
them in, so new days are added and any revised day is corrected. Weekly candles
are built by the dashboard from these daily bars.

Output (all under data/):
  <id>.csv      one file per symbol: date,open,high,low,close
  status.json   what was updated, the last good date per symbol, and any errors

To add or remove a market, edit the SYMBOLS list only.
"""

import csv
import json
import math
import os
import sys
import time
from datetime import date, datetime, timedelta, timezone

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

DATA_DIR = "data"
BACKFILL_DAYS = 2 * 366     # first run
OVERLAP_DAYS = 14           # later runs re-fetch this many days
KEEP_DAYS = 3 * 366         # older bars are trimmed to keep files small
RETRIES = 4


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


def fetch(symbol, start):
    """Daily bars from `start` (a date) to now, as {date: [o, h, l, c]}."""
    # Ask for bars up to two days ahead. With no end date, yfinance stops at
    # "now" and drops the newest Asian bar after Asia's midnight, so Asian
    # indices came in a day behind.
    end = date.today() + timedelta(days=2)
    last_err = None
    for attempt in range(RETRIES):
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
            new = fetch(sym, start)
            rows.update(new)
            cutoff = (today - timedelta(days=KEEP_DAYS)).isoformat()
            rows = {d: v for d, v in rows.items() if d >= cutoff}
            write_csv(path, rows, dec)
            entry.update(ok=True, error=None, last_ok_run=now)
            print(f"ok   {sym:10} {len(rows):4} bars, last {max(rows)}")
        except Exception as e:
            failures += 1
            prev = old.get(sid, {})
            entry.update(ok=False, error=str(e)[:200], last_ok_run=prev.get("last_ok_run"))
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
