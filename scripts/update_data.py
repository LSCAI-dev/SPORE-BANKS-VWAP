"""Fetch daily OHLCV for DBS, OCBC and UOB and update data.json.

Why not plain yfinance: on some runs yfinance's period="1y" request returned
data that stopped a few sessions short (e.g. ended 13 Nov while Yahoo already
had 16-17 Nov). This version:
  1. calls Yahoo's chart API directly for range=5y AND range=5d, and lets the
     fresher 5-day bars override the 1-year bars by date;
  2. falls back to yfinance with explicit start/end dates if the direct call fails;
  3. merges with the existing data.json so bars are never lost and the file
     never goes backwards in time.

Run locally:  python scripts/update_data.py
"""
import calendar
import json
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

CFG = Path(__file__).resolve().parent.parent / "config.json"
SYMBOLS = list(dict.fromkeys([b["sym"] for b in json.loads(CFG.read_text())["banks"]] + ["ES3.SI"]))  # stocks in config.json + SPDR STI ETF (market filter)
KEEP_DAYS = 1500                            # ~4 years + buffer kept in data.json (Regression tab needs 4 years)
OUT = Path(__file__).resolve().parent.parent / "data.json"
HOSTS = ["query1.finance.yahoo.com", "query2.finance.yahoo.com"]
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"


def day_ts(d):
    """00:00 UTC of a calendar date - the format index.html and scan.py expect."""
    return calendar.timegm((d.year, d.month, d.day, 0, 0, 0))


def chart(sym, rng):
    last_err = None
    for attempt in range(3):
        for host in HOSTS:
            url = f"https://{host}/v8/finance/chart/{sym}?range={rng}&interval=1d&includePrePost=false"
            try:
                req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
                with urllib.request.urlopen(req, timeout=20) as r:
                    j = json.load(r)
                res = j["chart"]["result"][0]
                return parse(res)
            except Exception as e:  # try the other host / retry
                last_err = e
        time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"{sym} {rng}: {last_err}")


def parse(res):
    off = res["meta"].get("gmtoffset", 28800)
    q = res["indicators"]["quote"][0]
    rows = {}
    for i, t in enumerate(res.get("timestamp") or []):
        vals = [q["open"][i], q["high"][i], q["low"][i], q["close"][i], q["volume"][i]]
        if any(v is None for v in vals):
            continue
        d = datetime.fromtimestamp(t + off, timezone.utc).date()  # exchange-local trading date
        rows[day_ts(d)] = [day_ts(d), round(vals[0], 3), round(vals[1], 3), round(vals[2], 3),
                           round(vals[3], 3), int(vals[4])]
    # Yahoo sometimes freezes the daily bar at an intraday snapshot (e.g. 18 Dec 2026:
    # DBS bar stuck at 10:29 SGT values, volume 1.7M) while meta carries the real
    # session numbers. If meta is for the same date, rebuild the last bar from it.
    m = res["meta"]
    mt, px = m.get("regularMarketTime"), m.get("regularMarketPrice")
    if mt and px:
        d = datetime.fromtimestamp(mt + off, timezone.utc).date()
        k = day_ts(d)
        bar = rows.get(k)
        hi, lo, vol = m.get("regularMarketDayHigh"), m.get("regularMarketDayLow"), m.get("regularMarketVolume")
        if bar and hi and lo and vol and (int(vol) > bar[5] or round(px, 3) != bar[4]):
            rows[k] = [k, bar[1], round(max(hi, bar[2]), 3), round(min(lo, bar[3]), 3), round(px, 3), int(vol)]
            print(f"  patched {d} from meta: C {bar[4]} -> {round(px, 3)}, vol {bar[5]} -> {int(vol)}", file=sys.stderr)
    return rows


def via_yfinance(sym):
    import yfinance as yf  # optional fallback
    end = (datetime.now(timezone.utc) + timedelta(days=2)).date()
    start = end - timedelta(days=KEEP_DAYS)
    df = yf.Ticker(sym).history(start=start.isoformat(), end=end.isoformat(), interval="1d",
                                auto_adjust=False, actions=False)
    rows = {}
    for idx, r in df.iterrows():
        v = [r["Open"], r["High"], r["Low"], r["Close"], r["Volume"]]
        if any(x != x for x in v):  # NaN
            continue
        ts = day_ts(idx.date())
        rows[ts] = [ts, round(float(v[0]), 3), round(float(v[1]), 3), round(float(v[2]), 3),
                    round(float(v[3]), 3), int(v[4])]
    return rows


SGX_URL = ("https://api.sgx.com/securities/v1.1?excludetypes=bonds"
           "&params=nc,lt,o,h,l,vl,trading_time")
OVR = Path(__file__).resolve().parent.parent / "overrides.json"


def sgx_today():
    """Latest session O/H/L/last/volume for every SGX counter, straight from SGX's
    public securities feed (the one sgx.com's own price pages use). Used to repair
    Yahoo bars that froze intraday. Returns {code: [day_ts, o, h, l, c, vol]}."""
    req = urllib.request.Request(SGX_URL, headers={"User-Agent": UA, "Accept": "application/json",
                                                   "Origin": "https://www.sgx.com", "Referer": "https://www.sgx.com/"})
    with urllib.request.urlopen(req, timeout=25) as r:
        j = json.load(r)
    rows = j.get("data", {}).get("prices") or j.get("data") or []
    out = {}
    for x in rows if isinstance(rows, list) else []:
        try:
            code, tt = x.get("nc"), str(x.get("trading_time") or "")
            o, h, l, c, v = (float(x[k]) for k in ("o", "h", "l", "lt", "vl"))
            if not code or not tt or min(o, h, l, c) <= 0:
                continue
            d = datetime.strptime(tt[:8], "%Y%m%d").date() if tt[:8].isdigit() else datetime.fromisoformat(tt[:10]).date()
            out[code] = [day_ts(d), round(o, 3), round(h, 3), round(l, 3), round(c, 3), int(round(v * 1000))]
        except Exception:
            continue
    return out


def overrides():
    """Manual corrections: {"D05.SI": {"2026-12-18": [O, H, L, C, Volume]}} - applied last."""
    if not OVR.exists():
        return {}
    out = {}
    for sym, days in json.loads(OVR.read_text()).items():
        if sym.startswith("_"):
            continue
        for ds, v in days.items():
            d = datetime.fromisoformat(ds).date()
            out.setdefault(sym, {})[day_ts(d)] = [day_ts(d)] + [float(a) for a in v[:4]] + [int(v[4])]
    return out


def main():
    old = json.loads(OUT.read_text())["symbols"] if OUT.exists() else {}
    out = {"updated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
           "source": "Yahoo Finance chart API", "symbols": {}}
    cutoff = day_ts((datetime.now(timezone.utc) - timedelta(days=KEEP_DAYS)).date())
    failures = 0
    try:
        sgx = sgx_today(); print(f"SGX feed: {len(sgx)} counters")
    except Exception as e:
        sgx = {}; print(f"SGX feed unavailable ({e}); Yahoo only", file=sys.stderr)
    ovr = overrides()
    for s in SYMBOLS:
        merged = {r[0]: r for r in old.get(s, [])}        # 1) keep what we already have
        try:
            merged.update(chart(s, "5y"))                   # 2) 5-year history
            merged.update(chart(s, "5d"))                   # 3) freshest bars win
            src = "chart API"
        except Exception as e:
            print(f"{s}: direct API failed ({e}); trying yfinance", file=sys.stderr)
            try:
                merged.update(via_yfinance(s)); src = "yfinance"
            except Exception as e2:
                print(f"{s}: yfinance failed too ({e2}); keeping existing bars", file=sys.stderr)
                failures += 1; src = "unchanged"
        g = sgx.get(s.split(".")[0])
        if g:
            y = merged.get(g[0])
            if (y is None and g[0] > max(merged, default=0)) or (y and (g[5] > y[5] or g[4] != y[4])):
                print(f"  {s} {datetime.fromtimestamp(g[0], timezone.utc).date()}: SGX bar used "
                      f"(C {y[4] if y else '-'} -> {g[4]}, vol {y[5] if y else '-'} -> {g[5]})")
                merged[g[0]] = g
        for k, r in ovr.get(s, {}).items():
            print(f"  {s} {datetime.fromtimestamp(k, timezone.utc).date()}: manual override C {r[4]}")
            merged[k] = r
        rows = sorted((r for r in merged.values() if r[0] >= cutoff), key=lambda r: r[0])
        out["symbols"][s] = rows
        prev_last = old.get(s, [[0]])[-1][0] if old.get(s) else 0
        last = rows[-1]
        print(f"{s}: {len(rows)} bars via {src}; last {datetime.fromtimestamp(last[0], timezone.utc).date()} "
              f"O {last[1]} H {last[2]} L {last[3]} C {last[4]}"
              + ("" if last[0] > prev_last else "  (no new bar)"))
    OUT.write_text(json.dumps(out, separators=(",", ":")))
    print(f"Wrote {OUT}")
    if failures == len(SYMBOLS):
        sys.exit(1)


if __name__ == "__main__":
    main()
