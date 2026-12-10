"""
Sector universe for the Islamic Stock Screener: which tickers to screen for a sector.

Instead of a hand-typed list per sector, the list is pulled from a data source:

  "us"     Every US company listed on NASDAQ, NYSE and AMEX (thousands of stocks),
           filtered to the sector, from Nasdaq's public screener list.  Free, no key,
           no FMP calls.  Use min_cap and limit: Technology alone is several hundred.
  "sp500"  Members of the S&P 500 in that GICS sector, from the free, daily-updated
           datasets/s-and-p-500-companies list on GitHub.  Needs no API key and no
           FMP calls (Technology = about 75 companies).  Share classes of the same
           company are counted once.
  "fmp"    Every US-listed company FMP files under that sector, from FMP's
           /stable/company-screener endpoint, largest market cap first.  This is a
           much bigger list (hundreds in Technology), so use min_cap and limit.
           Whether your FMP plan allows this endpoint is checked at run time.
  "list"   The hand-typed list in screener.py (last resort).

If the chosen source fails, a narrower source is tried and the reason is returned in
`notes`, so the app can show it.  A source never falls back to a BIGGER list than the
one asked for (that would silently multiply the run's cost).  Nothing here ever
returns an empty list silently.
"""

import csv, io, time
import requests

SP500_URL = ("https://raw.githubusercontent.com/datasets/"
             "s-and-p-500-companies/main/data/constituents.csv")
FMP_SCREENER = "https://financialmodelingprep.com/stable/company-screener"

# app sector name -> (GICS name in the S&P 500 list, sector name FMP uses)
SECTOR_MAP = {
    "Technology":             ("Information Technology", "Technology"),
    "Healthcare":             ("Health Care",            "Healthcare"),
    "Energy":                 ("Energy",                 "Energy"),
    "Industrials":            ("Industrials",            "Industrials"),
    "Consumer Discretionary": ("Consumer Discretionary", "Consumer Cyclical"),
    "Consumer Staples":       ("Consumer Staples",       "Consumer Defensive"),
    "Materials":              ("Materials",              "Basic Materials"),
    "Real Estate":            ("Real Estate",            "Real Estate"),
    "Utilities":              ("Utilities",              "Utilities"),
    "Communication Services": ("Communication Services", "Communication Services"),
}

NASDAQ_SCREENER = "https://api.nasdaq.com/api/screener/stocks"
NASDAQ_EXCHANGES = ("nasdaq", "nyse", "amex")
NASDAQ_HEADERS = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
                                "Chrome/124.0 Safari/537.36",
                  "Accept": "application/json, text/plain, */*",
                  "Accept-Language": "en-US,en;q=0.9"}
# app sector name -> the sector names Nasdaq's list uses for it (lower case)
NASDAQ_SECTORS = {
    "Technology":             {"technology"},
    "Healthcare":             {"health care", "healthcare"},
    "Energy":                 {"energy"},
    "Industrials":            {"industrials"},
    "Consumer Discretionary": {"consumer discretionary"},
    "Consumer Staples":       {"consumer staples"},
    "Materials":              {"basic materials", "materials"},
    "Real Estate":            {"real estate"},
    "Utilities":              {"utilities"},
    "Communication Services": {"telecommunications", "communication services"},
}

US_EXCHANGES = {"NASDAQ", "NYSE", "AMEX", "NYSE ARCA", "NYSE AMERICAN", "BATS", "CBOE"}
CACHE_TTL = 6 * 3600
_CACHE = {}          # key -> (timestamp, value)


def _cached(key):
    hit = _CACHE.get(key)
    if hit and time.time() - hit[0] < CACHE_TTL:
        return hit[1]
    return None


def _fmp_symbol(sym):
    """The S&P list writes class shares as BRK.B and Nasdaq as BRK/B; FMP writes BRK-B."""
    return (sym or "").strip().upper().replace(".", "-").replace("/", "-")


# ── S&P 500 by sector ─────────────────────────────────────────────────────────

def sp500_sector(sector):
    """-> (list of {"symbol", "name"}, None) or (None, reason)"""
    if sector not in SECTOR_MAP:
        return None, f"unknown sector '{sector}'"
    gics = SECTOR_MAP[sector][0]
    rows = _cached("sp500")
    if rows is None:
        try:
            r = requests.get(SP500_URL, timeout=30)
            if r.status_code != 200:
                return None, f"S&P 500 list unavailable (HTTP {r.status_code})"
            rows = list(csv.DictReader(io.StringIO(r.text)))
        except Exception as e:
            return None, f"S&P 500 list unavailable ({type(e).__name__})"
        if not rows or "GICS Sector" not in rows[0] or "Symbol" not in rows[0]:
            return None, "S&P 500 list has an unexpected format"
        _CACHE["sp500"] = (time.time(), rows)

    out, seen = [], set()
    for row in rows:
        if (row.get("GICS Sector") or "").strip() != gics:
            continue
        key = (row.get("CIK") or "").strip() or row.get("Symbol")
        if key in seen:                      # GOOG / GOOGL and similar: one company, one run
            continue
        seen.add(key)
        sym = _fmp_symbol(row.get("Symbol"))
        if sym:
            out.append({"symbol": sym, "name": row.get("Security", "")})
    if not out:
        return None, f"no S&P 500 members found for {sector}"
    return out, None


# ── All US-listed stocks (Nasdaq's public screener list) ──────────────────────

def _num(x):
    try:
        return float(str(x).replace("$", "").replace(",", "").strip() or 0)
    except Exception:
        return 0.0


def _us_download():
    """All rows from the NASDAQ, NYSE and AMEX lists.  -> (rows, [problem, ...])"""
    hit = _cached("us-all")
    if hit is not None:
        return hit, []
    rows, problems = [], []
    for ex in NASDAQ_EXCHANGES:
        try:
            r = requests.get(NASDAQ_SCREENER, headers=NASDAQ_HEADERS, timeout=30,
                             params={"tableonly": "true", "limit": 10000,
                                     "exchange": ex, "download": "true"})
        except Exception as e:
            problems.append(f"{ex.upper()}: {type(e).__name__}")
            continue
        if r.status_code != 200:
            problems.append(f"{ex.upper()}: HTTP {r.status_code}")
            continue
        try:
            body = (r.json() or {}).get("data") or {}
            got = body.get("rows") or (body.get("table") or {}).get("rows") or []
        except Exception:
            got = []
        if not got:
            problems.append(f"{ex.upper()}: no rows returned")
            continue
        for g in got:
            g["_exchange"] = ex.upper()
        rows.extend(got)
    if rows and not problems:
        _CACHE["us-all"] = (time.time(), rows)
    return rows, problems


def us_sector(sector, min_cap=None, us_only=True):
    """Every NASDAQ / NYSE / AMEX stock in the sector, largest first.
    -> (rows, warning_or_None) or (None, reason).  A warning means part of the list
    (one exchange) could not be loaded."""
    if sector not in NASDAQ_SECTORS:
        return None, f"unknown sector '{sector}'"
    rows, problems = _us_download()
    if not rows:
        return None, "Nasdaq stock list unavailable (" + "; ".join(problems or ["no data"]) + ")"
    wanted = NASDAQ_SECTORS[sector]
    out, seen = [], set()
    for g in rows:
        if (g.get("sector") or "").strip().lower() not in wanted:
            continue
        raw = (g.get("symbol") or "").strip()
        if not raw or any(ch in raw for ch in "^~ "):        # preferreds, warrants, test symbols
            continue
        if us_only and (g.get("country") or "United States").strip() != "United States":
            continue
        cap = _num(g.get("marketCap"))
        if min_cap and cap < min_cap:
            continue
        sym = _fmp_symbol(raw)
        if sym in seen:
            continue
        seen.add(sym)
        out.append({"symbol": sym, "name": g.get("name", ""), "marketCap": cap,
                    "exchange": g.get("_exchange", "")})
    if not out:
        return None, f"no US-listed {sector} stocks found" + (
            f" above ${min_cap / 1e9:g}B" if min_cap else "")
    out.sort(key=lambda d: d["marketCap"], reverse=True)
    warn = None
    if problems:
        warn = "part of the Nasdaq list is missing (" + "; ".join(problems) + ")"
    return out, warn


# ── FMP company screener ──────────────────────────────────────────────────────

def fmp_sector(sector, api_key, min_cap=None, max_pages=10, page_size=1000):
    """-> (list of {"symbol", "name", "marketCap"} largest first, None) or (None, reason)"""
    if sector not in SECTOR_MAP:
        return None, f"unknown sector '{sector}'"
    if not api_key:
        return None, "no FMP API key"
    base = {"sector": SECTOR_MAP[sector][1], "country": "US", "isEtf": "false",
            "isFund": "false", "isActivelyTrading": "true", "limit": page_size,
            "apikey": api_key}
    if min_cap:
        base["marketCapMoreThan"] = int(min_cap)

    found, seen = [], set()
    for page in range(max_pages):
        params = dict(base)
        if page:
            params["page"] = page
        try:
            r = requests.get(FMP_SCREENER, params=params, timeout=30)
        except Exception as e:
            if found:
                break
            return None, f"FMP screener error ({type(e).__name__})"
        if r.status_code != 200:
            body = (r.text or "")[:80].replace(api_key, "***").replace("\n", " ")
            if found:
                break
            return None, f"FMP screener refused: HTTP {r.status_code} {body}".strip()
        try:
            data = r.json()
        except Exception:
            data = None
        if not isinstance(data, list):
            if found:
                break
            return None, "FMP screener returned an unexpected response"
        new = 0
        for d in data:
            sym = _fmp_symbol(d.get("symbol"))
            if not sym or sym in seen:
                continue
            seen.add(sym)
            new += 1
            found.append({"symbol": sym, "name": d.get("companyName", ""),
                          "marketCap": d.get("marketCap") or 0,
                          "exchange": (d.get("exchangeShortName") or d.get("exchange") or "").upper()})
        if not new:            # empty page, or the plan ignores `page` and repeats itself
            break

    if not found:
        return None, "FMP screener returned no companies for this sector"
    listed = [f for f in found if f["exchange"] in US_EXCHANGES]
    if listed:                 # drop OTC / foreign listings when the exchange is reported
        found = listed
    found.sort(key=lambda d: d["marketCap"], reverse=True)
    return found, None


# ── Public entry point ────────────────────────────────────────────────────────

def get_sector_universe(sector, api_key=None, source="us", min_cap=None, limit=None,
                        fallback=None):
    """Tickers to screen for a sector.

    source   "us" | "fmp" | "sp500" | "list"   (a narrower one is tried if this one fails)
    min_cap  smallest market cap in dollars ("us" and "fmp" sources)
    limit    keep only this many (largest first for "fmp"; list order otherwise)
    fallback the hand-typed list from screener.py, used when every source fails

    -> {"tickers": [...], "source": str, "available": int, "notes": [str]}
    """
    # a source only falls back to a narrower list, never a bigger one
    order = {"us": ["us", "fmp", "sp500"], "fmp": ["fmp", "us", "sp500"],
             "sp500": ["sp500"], "list": []}.get(source, ["sp500"])
    cap_txt = f" (market cap over ${min_cap / 1e9:g}B)" if min_cap else ""
    names = {"us": "Nasdaq stock list", "fmp": "FMP screener", "sp500": "S&P 500 list"}
    notes = []
    for src in order:
        warn = None
        if src == "sp500":
            rows, why = sp500_sector(sector)
            label = f"S&P 500 members in {sector}"
        elif src == "us":
            rows, why = us_sector(sector, min_cap=min_cap)
            warn, why = (why, None) if rows else (None, why)
            label = f"all NASDAQ/NYSE/AMEX {sector} stocks{cap_txt}"
        else:
            rows, why = fmp_sector(sector, api_key, min_cap=min_cap)
            label = f"all US-listed {sector} companies from FMP{cap_txt}"
        if rows:
            if warn:
                notes.append(warn)
            tickers = [r["symbol"] for r in rows]
            available = len(tickers)
            if limit and limit > 0:
                tickers = tickers[:int(limit)]
                if available > len(tickers):
                    label += f", first {len(tickers)} of {available}"
            if notes:
                notes.append(f"using {label}")
            return {"tickers": tickers, "source": label, "available": available, "notes": notes}
        notes.append(f"{names[src]} not used: {why}")

    tickers = list(fallback or [])
    if limit and limit > 0:
        tickers = tickers[:int(limit)]
    notes.append("using the built-in hand-typed list (it can contain outdated tickers)"
                 if tickers else "no tickers available for this sector")
    return {"tickers": tickers, "source": "built-in list", "available": len(fallback or []),
            "notes": notes}
