"""Fuel HUD hourly updater (runs on GitHub Actions).

1. Reads prices.json (history + old forecast).
2. Fetches the latest quotes:
   - Yahoo Finance via yfinance (no key): WTI (CL=F), Brent (BZ=F), RBOB gasoline (RB=F),
     ULSD/heating oil (HO=F), U.S. Dollar Index (DX-Y.NYB)
     10-year Treasury yield (^TNX), S&P 500 (^GSPC), Dow (^DJI), Nasdaq (^IXIC)
   - FRED (St. Louis Fed, no key): Fed funds rate (DFF), 30-year mortgage rate (MORTGAGE30US)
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
    "fed_funds":   {"label": "Fed funds rate",          "unit": "%",        "group": "Interest rates"},
    "t10":         {"label": "10-year Treasury yield",  "unit": "%",        "group": "Interest rates"},
    "mortgage30":  {"label": "30-year mortgage rate",   "unit": "%",        "group": "Interest rates"},
    "ng":          {"label": "Natural gas",             "unit": "$/MMBtu",  "group": "Home energy"},
    "propane":     {"label": "Propane",                 "unit": "$/gallon", "group": "Home energy"},
    "gold":        {"label": "Gold",                    "unit": "$/oz",     "group": "Metals & crypto"},
    "silver":      {"label": "Silver",                  "unit": "$/oz",     "group": "Metals & crypto"},
    "btc":         {"label": "Bitcoin",                 "unit": "$",        "group": "Metals & crypto"},
    "cpi":         {"label": "Inflation (CPI)",         "unit": "% yearly", "group": "Interest rates"},
    "sp500":       {"label": "S&P 500",                 "unit": "points",   "group": "Stocks"},
    "dow":         {"label": "Dow Jones",               "unit": "points",   "group": "Stocks"},
    "nasdaq":      {"label": "Nasdaq Composite",        "unit": "points",   "group": "Stocks"},
}
YAHOO = {"wti": "CL=F", "brent": "BZ=F", "rbob": "RB=F", "ulsd": "HO=F", "dxy": "DX-Y.NYB",
         "t10": "^TNX", "sp500": "^GSPC", "dow": "^DJI", "nasdaq": "^IXIC",
         "ng": "NG=F", "gold": "GC=F", "silver": "SI=F", "btc": "BTC-USD"}
# FRED (St. Louis Fed) public CSV downloads, no key needed
FRED = {"fed_funds": "DFF", "mortgage30": "MORTGAGE30US", "propane": "DPROPANEMBTX"}
NO_FORECAST = {"cpi"}  # monthly report: a 14-day forecast isn't meaningful
HISTORY_DAYS = 100
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"}
LOOKBACK_DAYS = 45
HORIZON = 14
Z80 = 1.2816
DAMP = 0.5
SLOPE_CAP = 0.006
MAX_JUMP = 0.25  # ignore a reading >25% away from the last one (likely a bad parse)


def get(url, timeout=25, headers=None):
    req = urllib.request.Request(url, headers=headers or UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def yahoo_direct(symbol):
    last_err = None
    for attempt in range(2):
        for host in ("query1", "query2"):
            url = f"https://{host}.finance.yahoo.com/v8/finance/chart/{urllib.request.quote(symbol)}?range=5d&interval=1d"
            try:
                meta = json.loads(get(url))["chart"]["result"][0]["meta"]
                price = float(meta["regularMarketPrice"])
                day = datetime.fromtimestamp(int(meta["regularMarketTime"]), tz=ET).date().isoformat()
                return price, day
            except Exception as e:
                last_err = e
        time.sleep(3)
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


def yahoo_history(symbol):
    """~3 months of daily closes as [(date_iso, price)] via yfinance. Empty list if unavailable."""
    try:
        import yfinance as yf
        hist = yf.Ticker(symbol).history(period="3mo", interval="1d", auto_adjust=False).dropna(subset=["Close"])
        out = []
        for ts, close in hist["Close"].items():
            day = (ts.tz_convert(ET) if ts.tzinfo else ts).date().isoformat()
            out.append((day, float(close)))
        return out
    except Exception as e:
        print(f"yfinance history {symbol}: {e}", file=sys.stderr)
        return []


def fred_series(series_id, days=HISTORY_DAYS):
    """Recent observations from FRED as [(date_iso, value)]. Retries; FRED can be slow."""
    start = (datetime.now(ET).date() - timedelta(days=days)).isoformat()
    url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}&cosd={start}"
    text, last_err = None, None
    for attempt in range(3):
        try:
            text = get(url, timeout=60, headers={"User-Agent": "curl/8.5.0", "Accept": "text/csv,*/*"})
            break
        except Exception as e:
            last_err = e
            time.sleep(5)
    if text is None:
        raise last_err
    out = []
    for line in text.strip().splitlines()[1:]:
        parts = line.split(",")
        if len(parts) >= 2 and parts[1] not in ("", "."):
            try:
                out.append((parts[0], float(parts[1])))
            except ValueError:
                pass
    return out


def nyfed_effr():
    """Effective federal funds rate from the New York Fed (no key)."""
    j = json.loads(get("https://markets.newyorkfed.org/api/rates/unsecured/effr/last/70.json", timeout=40))
    return sorted((r["effectiveDate"], float(r["percentRate"])) for r in j["refRates"])


def freddie_mortgage():
    """Latest 30-year fixed rate from Freddie Mac's PMMS page (fallback)."""
    html = get("https://www.freddiemac.com/pmms", timeout=40)
    m = re.search(r"30-Yr\.? FRM.{0,400}?([0-9]\.[0-9]{2})\s*%", html, re.S)
    if not m:
        raise ValueError("Freddie Mac rate not found")
    return [(datetime.now(ET).date().isoformat(), float(m.group(1)))]


def cpi_yoy():
    """Year-over-year CPI inflation (%) by month, from FRED CPIAUCSL."""
    obs = fred_series("CPIAUCSL", days=3 * 366)
    by = dict(obs)
    out = []
    for day, val in obs:
        y, m, d = day.split("-")
        prev = by.get(f"{int(y) - 1:04d}-{m}-{d}")
        if prev:
            out.append((day, round((val / prev - 1) * 100, 2)))
    return out[-24:]


STATE_NAMES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California", "CO": "Colorado",
    "CT": "Connecticut", "DE": "Delaware", "DC": "District of Columbia", "FL": "Florida", "GA": "Georgia",
    "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois", "IN": "Indiana", "IA": "Iowa", "KS": "Kansas",
    "KY": "Kentucky", "LA": "Louisiana", "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts", "MI": "Michigan",
    "MN": "Minnesota", "MS": "Mississippi", "MO": "Missouri", "MT": "Montana", "NE": "Nebraska", "NV": "Nevada",
    "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico", "NY": "New York", "NC": "North Carolina",
    "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma", "OR": "Oregon", "PA": "Pennsylvania", "RI": "Rhode Island",
    "SC": "South Carolina", "SD": "South Dakota", "TN": "Tennessee", "TX": "Texas", "UT": "Utah", "VT": "Vermont",
    "VA": "Virginia", "WA": "Washington", "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming",
}


def aaa_states():
    """Current regular and diesel averages for every state: {code: (regular, diesel)}."""
    html = get("https://gasprices.aaa.com/state-gas-price-averages/")
    out = {}
    for m in re.finditer(r"state=([A-Z]{2})\"[^>]*>.*?</tr>", html, re.S):
        row = m.group(0)
        reg = re.search(r'class="regular"[^>]*>\s*\$\s*([0-9.]+)', row)
        dsl = re.search(r'class="diesel"[^>]*>\s*\$\s*([0-9.]+)', row)
        if reg and dsl:
            out[m.group(1)] = (float(reg.group(1)), float(dsl.group(1)))
    if len(out) < 40:
        raise ValueError(f"only {len(out)} states parsed")
    return out


def aaa_state_history(code):
    """Yesterday / week-ago / month-ago averages for one state: [(date, regular, diesel)]."""
    html = get(f"https://gasprices.aaa.com/?state={code}")
    today = datetime.now(ET).date()
    out = []
    for label, back in (("Yesterday Avg", 1), ("Week Ago Avg", 7), ("Month Ago Avg", 30)):
        m = re.search(label + r"\.?\s*</td>(.*?)</tr>", html, re.S)
        if m:
            nums = [float(x) for x in re.findall(r"\$\s*([0-9]+\.[0-9]+)", m.group(1))]
            if len(nums) >= 4:
                out.append(((today - timedelta(days=back)).isoformat(), nums[0], nums[3]))
    return out


def update_states(path="states.json"):
    try:
        with open(path) as f:
            st = json.load(f)
    except Exception:
        st = {"states": {}}
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    today = datetime.now(ET).date().isoformat()
    cutoff = (datetime.now(ET).date() - timedelta(days=120)).isoformat()
    try:
        cur = aaa_states()
    except Exception as e:
        print(f"skip states: {e}", file=sys.stderr)
        return
    for code, (reg, dsl) in cur.items():
        s = st["states"].setdefault(code, {"name": STATE_NAMES.get(code, code), "reg": [], "dsl": []})
        hist = {d: (r, g) for d, r, g in s.get("hist", [])}
        if len(hist) < 3:  # one-time backfill from the state's own page
            try:
                for d, r, g in aaa_state_history(code):
                    hist.setdefault(d, (r, g))
                time.sleep(0.4)
            except Exception as e:
                print(f"backfill {code}: {e}", file=sys.stderr)
        hist[today] = (reg, dsl)
        days = sorted(d for d in hist if d >= cutoff)
        s["hist"] = [[d, hist[d][0], hist[d][1]] for d in days]
        s["name"] = STATE_NAMES.get(code, code)
        s["fetched"] = now
        fc = {}
        for i, key in ((1, "reg"), (2, "dsl")):
            pts = [(date.fromisoformat(r[0]), r[i]) for r in s["hist"]]
            fc[key] = [[x["date"], x["value"], x["low"], x["high"]] for x in forecast(pts)] if len(pts) >= 2 else []
        s["fc"] = fc
        s.pop("reg", None); s.pop("dsl", None)
    st["updated"] = now
    with open(path, "w") as f:
        json.dump(st, f, separators=(",", ":"))
    print(f"states: {len(cur)} updated")


def fix_yield(symbol, v):
    # Yahoo has at times quoted ^TNX as yield x10 (e.g. 42.5 for 4.25%)
    return v / 10 if symbol == "^TNX" and v > 20 else v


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
    backfilled = 0
    for key, sym in YAHOO.items():
        hist = yahoo_history(sym)
        if hist:
            # Real daily closes replace older estimated points
            for k in [k for k, r in actual.items() if k[0] == key and "1-month change" in r.get("source", "")]:
                del actual[k]
            for day, val in hist[:-1]:
                actual[(key, day)] = {"series": key, "date": day, "value": round(fix_yield(sym, val), 4), "source": "Yahoo Finance daily close"}
                backfilled += 1
            day, val = hist[-1]
            new[key] = (fix_yield(sym, val), day, "Yahoo Finance")
            continue
        try:
            val, day = yahoo_quote(sym)
            new[key] = (fix_yield(sym, val), day, "Yahoo Finance")
        except Exception as e:
            print(f"skip {key}: {e}", file=sys.stderr)
    try:
        obs = cpi_yoy()
        for day, val in obs[:-1]:
            actual[("cpi", day)] = {"series": "cpi", "date": day, "value": val, "source": "BLS CPI via FRED"}
        if obs:
            new["cpi"] = (obs[-1][1], obs[-1][0], "BLS CPI via FRED")
    except Exception as e:
        print(f"skip cpi: {e}", file=sys.stderr)
    backups = {"fed_funds": (nyfed_effr, "Federal Reserve Bank of New York"),
               "mortgage30": (freddie_mortgage, "Freddie Mac")}
    for key, sid in FRED.items():
        src = "Federal Reserve (FRED)"
        try:
            try:
                obs = fred_series(sid)
            except Exception as e:
                print(f"FRED {sid} failed ({e}); trying backup", file=sys.stderr)
                fn, src = backups[key]
                obs = fn()
            for day, val in obs[:-1]:
                actual[(key, day)] = {"series": key, "date": day, "value": round(val, 4), "source": src}
                backfilled += 1
            if obs:
                day, val = obs[-1]
                new[key] = (val, day, src)
        except Exception as e:
            print(f"skip {key}: {e}", file=sys.stderr)
    try:
        for key, (v, d) in aaa_national().items():
            new[key] = (v, d, "AAA national average")
    except Exception as e:
        print(f"skip AAA: {e}", file=sys.stderr)

    fetched = dict(data.get("fetched", {}))
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for key, (val, day, src) in new.items():
        prev = last_value(key)
        if prev and abs(val / prev - 1) > MAX_JUMP and key not in ("btc", "cpi"):
            print(f"skip {key}: {val} vs last {prev} looks wrong", file=sys.stderr)
            continue
        actual[(key, day)] = {"series": key, "date": day, "value": round(val, 4), "source": src}
        fetched[key] = now_iso
        print(f"{key} = {val} ({day}, {src})")

    rows = []
    for key, info in SERIES.items():
        pts = sorted((r for (s, _), r in actual.items() if s == key), key=lambda r: r["date"])
        for r in pts:
            rows.append({"series": key, **info, "date": r["date"], "kind": "actual", "value": r["value"],
                         "low": None, "high": None, "source": r.get("source", "")})
        if len(pts) >= 2 and key not in NO_FORECAST:
            for fr in forecast([(date.fromisoformat(r["date"]), r["value"]) for r in pts]):
                rows.append({"series": key, **info, "date": fr["date"], "kind": "forecast", "value": fr["value"],
                             "low": fr["low"], "high": fr["high"], "source": "Forecast"})

    out = {"rows": rows, "fetched": fetched, "updated": datetime.now(timezone.utc).isoformat(timespec="seconds") if new else data.get("updated")}
    with open(path, "w") as f:
        json.dump(out, f, separators=(",", ":"))
    print(f"wrote {len(rows)} rows, {len(new)} new readings, {backfilled} history points refreshed")


if __name__ == "__main__":
    main(*sys.argv[1:2])
    update_states(sys.argv[2] if len(sys.argv) > 2 else "states.json")
