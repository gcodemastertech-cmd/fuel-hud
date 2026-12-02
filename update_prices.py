"""Fuel HUD hourly updater (runs on GitHub Actions).

1. Reads prices.json (history + old forecast).
2. Fetches the latest quotes:
   - Yahoo Finance via yfinance (no key): WTI (CL=F), Brent (BZ=F), RBOB gasoline (RB=F),
     ULSD/heating oil (HO=F), U.S. Dollar Index (DX-Y.NYB)
   - AAA national averages (gasprices.aaa.com): regular gas and diesel
3. Replaces today's reading for each series, rebuilds the 14-day forecast, writes prices.json.
If a source fails, that series simply keeps its previous data.

Forecast method (per series):
  - Uses actual readings from the last 45 days.
  - Trend: least-squares slope of log(price) per day, halved (damped), capped at +/-0.6%/day.
  - Spread: volatility per calendar day from changes between readings.
  - Band shown is ~80%: mid * exp(+/-1.2816 * vol * sqrt(days ahead)).
"""
import json
import math
import re
import sys
import time
import urllib.request
from datetime import date, datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
    ET = ZoneInfo("America/New_York")
except Exception:  # pragma: no cover
    ET = timezone(timedelta(hours=-5))

SERIES = {
    "wti":         {"label": "WTI crude oil",           "unit": "$/barrel", "group": "Crude oil"},
    "brent":       {"label": "Brent crude oil",         "unit": "$/barrel", "group": "Crude oil"},
    "pump_gas":    {"label": "Pump gas (regular)",      "unit": "$/gallon", "group": "Fuel"},
    "pump_diesel": {"label": "Pump diesel",             "unit": "$/gallon", "group": "Fuel"},
    "rbob":        {"label": "Gasoline futures (RBOB)", "unit": "$/gallon", "group": "Fuel"},
    "ulsd":        {"label": "Diesel futures (ULSD)",   "unit": "$/gallon", "group": "Fuel"},
    "dxy":         {"label": "U.S. Dollar Index",       "unit": "index",    "group": "Dollar"},
}
YAHOO = {"wti": "CL=F", "brent": "BZ=F", "rbob": "RB=F", "ulsd": "HO=F", "dxy": "DX-Y.NYB"}
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"}
LOOKBACK_DAYS = 45
HORIZON = 14
Z80 = 1.2816
DAMP = 0.5
SLOPE_CAP = 0.006
MAX_JUMP = 0.25  # ignore a reading >25% away from the last one (likely a bad parse)


def get(url, timeout=25):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def yahoo_direct(symbol):
    last_err = None
    for attempt in range(3):
        for host in ("query1", "query2"):
            url = f"https://{host}.finance.yahoo.com/v8/finance/chart/{urllib.request.quote(symbol)}?range=5d&interval=1d"
            try:
                meta = json.loads(get(url))["chart"]["result"][0]["meta"]
                price = float(meta["regularMarketPrice"])
                day = datetime.fromtimestamp(int(meta["regularMarketTime"]), tz=ET).date().isoformat()
                return price, day
            except Exception as e:
                last_err = e
        time.sleep(4 * (attempt + 1))
    raise last_err


def yahoo_quote(symbol):
    """Latest price for a Yahoo symbol. Uses yfinance (handles Yahoo's cookie/rate checks) when installed."""
    try:
        import yfinance as yf
        hist = yf.Ticker(symbol).history(period="5d", interval="1d", auto_adjust=False)
        hist = hist.dropna(subset=["Close"])
        if len(hist):
            ts = hist.index[-1]
            day = (ts.tz_convert(ET) if ts.tzinfo else ts).date().isoformat()
            return float(hist["Close"].iloc[-1]), day
    except Exception as e:
        print(f"yfinance {symbol}: {e}", file=sys.stderr)
    return yahoo_direct(symbol)


def aaa_national():
    html = get("https://gasprices.aaa.com/")
    m = re.search(r"Current Avg\.?\s*</td>(.*?)</tr>", html, re.S | re.I)
    if not m:
        raise ValueError("AAA table not found")
    nums = [float(x) for x in re.findall(r"\$\s*([0-9]+\.[0-9]+)", m.group(1))]
    if len(nums) < 4:
        raise ValueError("AAA row incomplete")
    today = datetime.now(ET).date().isoformat()
    # Columns: Regular, Mid-Grade, Premium, Diesel, E85
    return {"pump_gas": (nums[0], today), "pump_diesel": (nums[3], today)}


def forecast(points):
    last_day, last_val = points[-1]
    recent = [(dt, v) for dt, v in points if (last_day - dt).days <= LOOKBACK_DAYS and v > 0]
    if len(recent) < 2:
        recent = points[-2:]
    xs = [(dt - last_day).days for dt, _ in recent]
    ys = [math.log(v) for _, v in recent]
    n = len(xs)
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx if sxx else 0.0
    slope = max(-SLOPE_CAP, min(SLOPE_CAP, slope * DAMP))
    num = den = 0.0
    for (d0, v0), (d1, v1) in zip(recent, recent[1:]):
        gap = (d1 - d0).days
        if gap > 0:
            num += math.log(v1 / v0) ** 2
            den += gap
    vol = math.sqrt(num / den) if den else 0.01
    out = []
    for k in range(1, HORIZON + 1):
        mid = last_val * math.exp(slope * k)
        spread = Z80 * vol * math.sqrt(k)
        out.append({"date": (last_day + timedelta(days=k)).isoformat(), "value": round(mid, 4),
                    "low": round(mid * math.exp(-spread), 4), "high": round(mid * math.exp(spread), 4)})
    return out


def main(path="prices.json"):
    with open(path) as f:
        data = json.load(f)
    actual = {}
    for r in data["rows"]:
        if r.get("kind") == "actual":
            actual[(r["series"], r["date"])] = r

    def last_value(key):
        pts = sorted((r for (s, _), r in actual.items() if s == key), key=lambda r: r["date"])
        return pts[-1]["value"] if pts else None

    new = {}
    for key, sym in YAHOO.items():
        try:
            new[key] = (*yahoo_quote(sym), "Yahoo Finance")
        except Exception as e:
            print(f"skip {key}: {e}", file=sys.stderr)
    try:
        for key, (v, d) in aaa_national().items():
            new[key] = (v, d, "AAA national average")
    except Exception as e:
        print(f"skip AAA: {e}", file=sys.stderr)

    for key, (val, day, src) in new.items():
        prev = last_value(key)
        if prev and abs(val / prev - 1) > MAX_JUMP:
            print(f"skip {key}: {val} vs last {prev} looks wrong", file=sys.stderr)
            continue
        actual[(key, day)] = {"series": key, "date": day, "value": round(val, 4), "source": src}
        print(f"{key} = {val} ({day}, {src})")

    rows = []
    for key, info in SERIES.items():
        pts = sorted((r for (s, _), r in actual.items() if s == key), key=lambda r: r["date"])
        for r in pts:
            rows.append({"series": key, **info, "date": r["date"], "kind": "actual", "value": r["value"],
                         "low": None, "high": None, "source": r.get("source", "")})
        if len(pts) >= 2:
            for fr in forecast([(date.fromisoformat(r["date"]), r["value"]) for r in pts]):
                rows.append({"series": key, **info, "date": fr["date"], "kind": "forecast", "value": fr["value"],
                             "low": fr["low"], "high": fr["high"], "source": "Forecast"})

    out = {"rows": rows, "updated": datetime.now(timezone.utc).isoformat(timespec="seconds") if new else data.get("updated")}
    with open(path, "w") as f:
        json.dump(out, f, separators=(",", ":"))
    print(f"wrote {len(rows)} rows, {len(new)} new readings")


if __name__ == "__main__":
    main(*sys.argv[1:])
