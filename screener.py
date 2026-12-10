"""
Islamic Stock Screener — Core Engine
AAOIFI Standard No. 21 Shariah Screening + Damodaran DCF Valuation
FMP Stable API (post August 2025)
"""

import json, os, re, time, requests
import anthropic

try:
    import edgar          # free SEC EDGAR fallback (edgar.py in the same folder)
except Exception:
    edgar = None
try:
    import universe       # sector -> ticker list (universe.py in the same folder)
except Exception:
    universe = None

FMP_BASE = "https://financialmodelingprep.com/stable"

SECTOR_TICKERS = {
    "Technology": [
        "AAPL","MSFT","NVDA","GOOGL","META","ORCL","CSCO","IBM","QCOM","TXN",
        "AMAT","KLAC","LRCX","AVGO","AMD","HPQ","DELL","NOW","ADBE","INTU",
        "PANW","FTNT","SNPS","CDNS","ANSS",
    ],
    "Healthcare": [
        "JNJ","ABT","MDT","TMO","DHR","BSX","SYK","EW","BDX","ISRG",
        "IDXX","IQV","ZBH","HOLX","GMED","DXCM","RMD","PODD","ALGN","TFX",
    ],
    "Energy": [
        "XOM","CVX","COP","EOG","PSX","MPC","VLO","SLB","BKR","HAL",
        "OXY","DVN","FANG","APA","MRO","HES","CTRA","SM","MTDR","CHRD",
    ],
    "Industrials": [
        "GE","HON","CAT","DE","RTX","LMT","GD","NOC","ITW","EMR",
        "ETN","PH","ROK","AME","XYL","IR","OTIS","CARR","FTV","GNRC",
    ],
    "Consumer Discretionary": [
        "AMZN","HD","LOW","NKE","SBUX","MCD","CMG","ORLY","AZO","ULTA",
        "TJX","ROST","BBY","DPZ","YUM","F","GM","TSLA","BKNG","MAR",
    ],
    "Consumer Staples": [
        "PG","KO","PEP","COST","WMT","CL","KMB","GIS","K","SJM",
        "MKC","CHD","CLX","EL","COTY","NWL","CENT","JJSF","LANC","THS",
    ],
    "Materials": [
        "LIN","APD","ECL","SHW","PPG","NEM","FCX","NUE","STLD","CLF",
        "AA","ALB","CE","EMN","FMC","RPM","OLN","HUN","TROX","IOSP",
    ],
    "Real Estate": [
        "PLD","AMT","EQIX","CCI","PSA","WELL","DLR","SPG","O","EQR",
        "AVB","MAA","UDR","CPT","ESS","ARE","BXP","VTR","PEAK","HST",
    ],
    "Utilities": [
        "NEE","DUK","SO","D","AEP","EXC","SRE","PEG","ED","XEL",
        "WEC","ES","DTE","ETR","FE","PPL","AEE","CMS","LNT","EVRG",
    ],
    "Communication Services": [
        "NFLX","DIS","CMCSA","T","VZ","TMUS","CHTR","SIRI","IPG","OMC",
        "NYT","NWSA","MTCH","SNAP","PINS","SPOT","TTD","ZG","IAC","FOXA",
    ],
}

def sector_universe(sector, api_key=None, source="us", min_cap=None, limit=None):
    """Tickers to screen for a sector, pulled by sector instead of typed in.

    source  "us"    (every NASDAQ / NYSE / AMEX stock in the sector, free; use min_cap/limit)
            "fmp"   (every US-listed company FMP files under the sector; use min_cap/limit)
            "sp500" (S&P 500 members of the sector, free, ~20-85 per sector)
            "list"  (the hand-typed SECTOR_TICKERS list above)
    -> {"tickers": [...], "source": str, "available": int, "notes": [str]}
    Falls back to SECTOR_TICKERS (and says so in "notes") if no source works.
    """
    fallback = SECTOR_TICKERS.get(sector, [])
    if universe is None:
        tickers = fallback[:int(limit)] if limit else list(fallback)
        return {"tickers": tickers, "source": "built-in list", "available": len(fallback),
                "notes": ["universe.py is missing from the repo; using the built-in list"]}
    return universe.get_sector_universe(sector, api_key, source=source, min_cap=min_cap,
                                        limit=limit, fallback=fallback)


ALWAYS_EXCLUDED_INDUSTRIES = {
    "Banks","Diversified Banks","Regional Banks","Investment Banking & Brokerage",
    "Insurance","Life & Health Insurance","Property & Casualty Insurance",
    "Thrifts & Mortgage Finance","Consumer Finance","Capital Markets",
    "Mortgage REITs","Asset Management & Custody Banks",
}

ALWAYS_EXCLUDED_SECTORS = {"Financials"}

HARAM_KEYWORDS = [
    "alcohol","beer","wine","spirits","distill","brew","casino","gambling",
    "lottery","tobacco","cigarette","pork","swine","adult entertainment",
    "pornograph","weapons manufacturer","ammunition manufacturer",
]

VALUATION_SYSTEM = """You are an expert equity analyst applying Aswath Damodaran's valuation methodology.
Given raw financial data and sector benchmarks, produce a rigorous DCF + relative valuation.
Respond ONLY with a valid JSON object — no markdown, no code fences, no preamble.

Required JSON structure:
{
  "intrinsic_value_per_share": <number>,
  "dcf_wacc_pct": <number>,
  "dcf_terminal_growth_pct": <number>,
  "dcf_growth_yr1_5_pct": <number>,
  "dcf_roic_pct": <number>,
  "bear_case_iv": <number>,
  "bull_case_iv": <number>,
  "margin_of_safety_pct": <number>,
  "pe_company": <number or null>,
  "pe_sector_avg": <number>,
  "ev_ebitda_company": <number or null>,
  "ev_ebitda_sector_avg": <number>,
  "relative_assessment": "Cheap" | "Fair" | "Expensive",
  "final_verdict": "BUY" | "HOLD" | "AVOID",
  "verdict_rationale": "<one concise sentence>",
  "purification_pct": <number>
}

The input data is live from the market data provider and is authoritative. Your own
training data may be out of date: companies can IPO, be spun off or relist after it.
Never say a company was acquired, delisted or no longer trades when the input shows a
current price. When financials_basis is present it states the period the income-statement
figures cover (trailing twelve months or a fiscal year): use those figures as the current
run-rate and do not describe them as older than they are. If key inputs are missing, set intrinsic_value_per_share and
margin_of_safety_pct to null, set final_verdict to 'HOLD', and name the missing data in
verdict_rationale.

Damodaran rules:
- Terminal growth rate never exceeds 4.5%
- WACC must reflect sector beta and current risk-free rate (~4.5%)
- Margin of safety = (intrinsic_value - current_price) / intrinsic_value * 100
- BUY: margin_of_safety >= 20% AND relative_assessment in [Cheap, Fair]
- HOLD: margin_of_safety between -10% and 20%
- AVOID: margin_of_safety < -10% OR fundamentals deteriorating
- Purification = impure_income_ratio_pct (pass through, round to 2dp)"""


# ── FMP API helpers ────────────────────────────────────────────────────────────

FMP_ISSUES = {}  # (endpoint, symbol) -> short reason a call returned nothing
FMP_RESTRICTED = {}   # symbol -> time FMP first answered HTTP 402 (not on this plan's symbol list)
RESTRICTED_TTL = 3600


def _fmp_restricted(sym):
    ts = FMP_RESTRICTED.get(sym)
    return bool(ts) and time.time() - ts < RESTRICTED_TTL


def _secret(name):
    """Read a setting from the environment, then from Streamlit secrets."""
    v = os.environ.get(name)
    if not v:
        try:
            import streamlit as st
            v = st.secrets.get(name)
        except Exception:
            v = None
    return (v or "").strip()


def fmp_get(endpoint, api_key, params=None, retries=3):
    p = {"apikey": api_key}
    if params:
        p.update(params)
    key = (endpoint, (params or {}).get("symbol", ""))
    FMP_ISSUES.pop(key, None)
    sym = key[1]
    if endpoint != "profile" and sym and _fmp_restricted(sym):
        FMP_ISSUES[key] = "skipped - symbol not on the FMP plan (HTTP 402 earlier)"
        return None
    for attempt in range(retries):
        try:
            r = requests.get(f"{FMP_BASE}/{endpoint}", params=p, timeout=15)
            if r.status_code == 429:
                FMP_ISSUES[key] = "rate limited (HTTP 429)"
                time.sleep(15)
                continue
            if r.status_code != 200:
                body = (r.text or "")[:80].replace(api_key, "***").replace("\n", " ")
                FMP_ISSUES[key] = f"HTTP {r.status_code}: {body}"
                if r.status_code == 402 and endpoint != "profile" and sym:
                    FMP_RESTRICTED[sym] = time.time()
                return None
            data = r.json()
            if not data:
                FMP_ISSUES[key] = "empty response"
                return None
            return data
        except Exception as e:
            FMP_ISSUES[key] = f"error: {type(e).__name__}"
            if attempt < retries - 1:
                time.sleep(3)
    return None


def get_profile(ticker, api_key):
    """Returns company profile — sector, industry, description, sharesOutstanding"""
    data = fmp_get("profile", api_key, {"symbol": ticker})
    return data[0] if data else None


def get_market_cap(ticker, api_key):
    """Market cap moved to dedicated endpoint in FMP stable API"""
    data = fmp_get("market-capitalization", api_key, {"symbol": ticker})
    if data:
        d = data[0] if isinstance(data, list) else data
        return d.get("marketCap") or d.get("mktCap") or 0
    return 0


def _edgar_part(ticker, part):
    """One statement from SEC EDGAR, or None (reason stored in FMP_ISSUES)."""
    if edgar is None:
        FMP_ISSUES[("edgar-" + part, ticker)] = "edgar.py is missing from the repo"
        return None
    bundle = edgar.get_statements(ticker)
    why = bundle.get("issues", {}).get(part)
    if why:
        FMP_ISSUES[("edgar-" + part, ticker)] = why
    return bundle.get(part)


def get_income(ticker, api_key):
    """Returns income statement — revenue, netIncome, ebitda, interestExpense"""
    data = fmp_get("income-statement", api_key, {"symbol": ticker, "limit": 1})
    return data[0] if data else _edgar_part(ticker, "income")


def get_balance(ticker, api_key):
    """Returns balance sheet — totalDebt, shortTermDebt, longTermDebt,
       cashAndCashEquivalents, shortTermInvestments, totalAssets"""
    data = fmp_get("balance-sheet-statement", api_key, {"symbol": ticker, "limit": 1})
    return data[0] if data else _edgar_part(ticker, "balance")


def get_cashflow(ticker, api_key):
    """Returns cash flow — freeCashFlow, capitalExpenditure"""
    data = fmp_get("cash-flow-statement", api_key, {"symbol": ticker, "limit": 1})
    return data[0] if data else _edgar_part(ticker, "cashflow")


def get_metrics(ticker, api_key):
    """Returns key metrics — peRatio, evToEbitda, roic, revenuePerShare"""
    data = fmp_get("key-metrics", api_key, {"symbol": ticker, "limit": 1})
    return data[0] if data else None


def get_ratios(ticker, api_key):
    """Returns ratios — priceEarningsRatio, grossProfitMargin, freeCashFlowPerShare"""
    data = fmp_get("ratios", api_key, {"symbol": ticker, "limit": 1})
    return data[0] if data else None


def _finnhub_quote(ticker):
    """Optional last resort. Needs FINNHUB_API_KEY (free key) in the app secrets."""
    key = _secret("FINNHUB_API_KEY")
    if not key:
        return None
    try:
        r = requests.get("https://finnhub.io/api/v1/quote",
                         params={"symbol": ticker, "token": key}, timeout=15)
        if r.status_code != 200:
            FMP_ISSUES[("finnhub", ticker)] = f"HTTP {r.status_code}"
            return None
        price = (r.json() or {}).get("c") or None
        if not price:
            FMP_ISSUES[("finnhub", ticker)] = "no price returned"
            return None
        hi = lo = None
        m = requests.get("https://finnhub.io/api/v1/stock/metric",
                         params={"symbol": ticker, "metric": "all", "token": key}, timeout=15)
        if m.status_code == 200:
            met = (m.json() or {}).get("metric") or {}
            hi, lo = met.get("52WeekHigh"), met.get("52WeekLow")
        return price, hi, lo
    except Exception as e:
        FMP_ISSUES[("finnhub", ticker)] = f"error: {type(e).__name__}"
        return None


def get_quote(ticker, api_key, profile=None):
    """Returns current price, 52-week high and low"""
    data = fmp_get("quote", api_key, {"symbol": ticker})
    if data:
        q = data[0]
        if q.get("price") is not None:
            return q.get("price"), q.get("yearHigh"), q.get("yearLow")
    # FMP refused the quote (usually HTTP 402 on the free plan): the profile
    # response, which the free plan does serve, carries price and 52-week range.
    p = profile or {}
    if p.get("price"):
        hi = lo = None
        m = re.match(r"^\s*([\d.]+)\s*-\s*([\d.]+)\s*$", str(p.get("range") or ""))
        if m:
            lo, hi = float(m.group(1)), float(m.group(2))
        return p.get("price"), hi, lo
    fh = _finnhub_quote(ticker)
    if fh:
        return fh
    return None, None, None


# ── AAOIFI Layer 1 — Sector screen ────────────────────────────────────────────

def sector_screen(profile):
    if not profile:
        return False, "No profile data available"

    industry = (profile.get("industry") or "").strip()
    sector   = (profile.get("sector") or "").strip()
    desc     = (profile.get("description") or "").lower()
    name     = (profile.get("companyName") or "").lower()

    if industry in ALWAYS_EXCLUDED_INDUSTRIES:
        return False, f"Excluded industry: {industry}"
    if sector in ALWAYS_EXCLUDED_SECTORS:
        return False, f"Excluded sector: {sector}"
    for kw in HARAM_KEYWORDS:
        if kw in desc or kw in name:
            return False, f"Haram activity detected: {kw}"
    return True, "Passed sector screen"


# ── AAOIFI Layer 2 — Financial ratio screen ───────────────────────────────────

def ratio_screen(profile, income, balance, mkt_cap=0):
    """
    AAOIFI Standard No. 21 three-ratio screen.
    mkt_cap is passed in separately — fetched from market-capitalization endpoint.
    """
    results = {
        "passed": True,
        "reasons": [],
        "debt_ratio": None,
        "cash_ratio": None,
        "impure_income_ratio": None,
        "fail_reason": "",
        "insufficient_data": False,
    }

    # Also try profile as fallback for mkt_cap
    if not mkt_cap:
        mkt_cap = (profile or {}).get("mktCap") or (profile or {}).get("marketCap") or 0

    if mkt_cap <= 0:
        results["passed"] = False
        results["insufficient_data"] = True
        results["reasons"].append("Market cap unavailable")
        results["fail_reason"] = "Market cap unavailable"
        return results

    # Missing statements must never be read as "zero debt, zero cash"
    bal_keys = ("totalAssets", "totalDebt", "cashAndCashEquivalents", "longTermDebt",
                "shortTermDebt", "totalLiabilities", "totalStockholdersEquity")
    inc_keys = ("revenue", "netIncome", "operatingIncome", "ebitda")
    missing = []
    if not balance or not any(balance.get(k) is not None for k in bal_keys):
        missing.append("balance sheet")
    if not income or not any(income.get(k) is not None for k in inc_keys):
        missing.append("income statement")
    if missing:
        msg = "Financial data unavailable: " + ", ".join(missing)
        results["passed"] = False
        results["insufficient_data"] = True
        results["reasons"].append(msg)
        results["fail_reason"] = msg
        return results

    # ── Ratio 1: Interest-bearing debt / Market Cap < 30% ──
    b = balance or {}
    # FMP stable API field names for debt
    short_debt = b.get("shortTermDebt") or b.get("shortTermDebtAndCurrentPortionOfLongTermDebt") or 0
    long_debt  = b.get("longTermDebt") or b.get("longTermDebtNoncurrent") or 0
    total_debt = short_debt + long_debt

    # Fallback: try totalDebt field directly
    if total_debt == 0:
        total_debt = b.get("totalDebt") or 0

    r1 = total_debt / mkt_cap
    results["debt_ratio"] = r1
    if r1 >= 0.30:
        results["passed"] = False
        results["reasons"].append(f"Debt/MktCap {r1:.1%} ≥ 30%")

    # ── Ratio 2: Cash & interest-bearing securities / Market Cap < 30% ──
    cash = (b.get("cashAndCashEquivalents") or 0) + \
           (b.get("shortTermInvestments") or b.get("otherShortTermInvestments") or 0)
    r2 = cash / mkt_cap
    results["cash_ratio"] = r2
    if r2 >= 0.30:
        results["passed"] = False
        results["reasons"].append(f"Cash/MktCap {r2:.1%} ≥ 30%")

    # ── Ratio 3: Non-permissible income / Total Revenue < 5% ──
    inc = income or {}
    # when interest income is only available for a fiscal year, divide by that year's revenue
    revenue = inc.get("interestIncomeRevenueBase") or inc.get("revenue") or 0
    # interestIncome = interest earned (not interest expense)
    # FMP may call it interestIncome or nonInterestIncome depending on company type
    interest_inc = abs(inc.get("interestIncome") or 0)

    if revenue > 0:
        r3 = interest_inc / revenue
        results["impure_income_ratio"] = r3
        if r3 >= 0.05:
            results["passed"] = False
            results["reasons"].append(f"Impure income {r3:.1%} ≥ 5%")
    else:
        results["impure_income_ratio"] = 0.0

    results["fail_reason"] = "; ".join(results["reasons"])
    return results


def get_shariah_status(sector_pass, ratio_results, musaffa_override=None):
    if musaffa_override:
        return musaffa_override, "Musaffa verified"
    if not sector_pass:
        return "HARAM", "sector screen"
    if ratio_results.get("insufficient_data"):
        return "NO DATA", "financial data unavailable from FMP"
    if not ratio_results.get("passed"):
        return "HARAM", "ratio screen"
    impure = ratio_results.get("impure_income_ratio") or 0
    if impure > 0:
        return "PURIFY", "minor impure income"
    return "HALAL", "all checks passed"


def derived_metrics(profile, income, balance):
    """P/E, EV/EBITDA, ROIC and gross margin computed from the statements, for when
    FMP's key-metrics / ratios endpoints refuse the symbol.  ROIC is approximate
    (operating income taxed at 21%, over equity + debt - cash)."""
    p, inc, b = profile or {}, income or {}, balance or {}
    mc = p.get("marketCap") or p.get("mktCap") or 0
    ni, ebitda, op = inc.get("netIncome"), inc.get("ebitda"), inc.get("operatingIncome")
    debt = b.get("totalDebt")
    if debt is None:
        debt = (b.get("shortTermDebt") or 0) + (b.get("longTermDebt") or 0)
    cash = (b.get("cashAndCashEquivalents") or 0) + (b.get("shortTermInvestments") or 0)
    equity = b.get("totalStockholdersEquity")
    metrics, ratios = {}, {}
    if mc and ni and ni > 0:
        metrics["peRatio"] = mc / ni
    if mc and ebitda and ebitda > 0:
        metrics["evToEbitda"] = (mc + debt - cash) / ebitda
    if op is not None and equity is not None and equity + debt - cash > 0:
        metrics["roic"] = op * 0.79 / (equity + debt - cash)
    gp, rev = inc.get("grossProfit"), inc.get("revenue")
    if gp is not None and rev:
        ratios["grossProfitMargin"] = gp / rev
    return (metrics or None), (ratios or None)


# ── Layer 3 — Claude Damodaran valuation ──────────────────────────────────────

def run_claude_valuation(anthropic_key, ticker, profile, income, balance,
                         cashflow, metrics, ratios, current_price,
                         impure_ratio, sector_benchmarks=None,
                         damodaran_context=None):
    def safe(v, d=2):
        try:
            return round(float(v), d) if v is not None else None
        except Exception:
            return None

    def mm(v):
        try:
            return round(float(v) / 1_000_000, 1) if v is not None else None
        except Exception:
            return None

    b = balance or {}
    inc = income or {}
    cf  = cashflow or {}
    m   = metrics or {}
    ra  = ratios or {}
    p   = profile or {}

    short_debt = b.get("shortTermDebt") or 0
    long_debt  = b.get("longTermDebt") or 0
    total_debt = short_debt + long_debt or b.get("totalDebt") or 0

    mc = p.get("mktCap") or p.get("marketCap")
    shares = p.get("sharesOutstanding")
    if not shares and mc and current_price:
        shares = float(mc) / float(current_price)      # market cap / price

    payload = {
        "ticker": ticker,
        "company": p.get("companyName"),
        "sector": p.get("sector"),
        "industry": p.get("industry"),
        "exchange": p.get("exchange"),
        "ipo_date": p.get("ipoDate"),
        "is_actively_trading": p.get("isActivelyTrading"),
        "current_price_usd": safe(current_price),
        "market_cap_mm": mm(p.get("mktCap") or p.get("marketCap")),
        "revenue_mm": mm(inc.get("revenue")),
        "ebitda_mm": mm(inc.get("ebitda")),
        "net_income_mm": mm(inc.get("netIncome")),
        "operating_income_mm": mm(inc.get("operatingIncome")),
        "total_equity_mm": mm(b.get("totalStockholdersEquity")),
        "short_term_investments_mm": mm(b.get("shortTermInvestments")),
        "free_cash_flow_mm": mm(cf.get("freeCashFlow")),
        "total_debt_mm": mm(total_debt),
        "cash_mm": mm(b.get("cashAndCashEquivalents")),
        "shares_outstanding_mm": mm(shares),
        "pe_ratio": safe(m.get("peRatio") or ra.get("priceEarningsRatio"), 1),
        "ev_ebitda": safe(m.get("evToEbitda") or m.get("enterpriseValueOverEBITDA"), 1),
        "roic": safe(m.get("roic"), 4),
        "gross_margin": safe(ra.get("grossProfitMargin"), 4),
        "impure_income_ratio_pct": round((impure_ratio or 0) * 100, 2),
    }
    if inc.get("_basis"):
        payload["financials_basis"] = inc["_basis"]
        if cf.get("_basis") and cf["_basis"] != inc["_basis"]:
            payload["cash_flow_basis"] = cf["_basis"]

    if sector_benchmarks:
        payload["sector_benchmarks"] = sector_benchmarks
    if damodaran_context:
        payload["damodaran_methodology_notes"] = damodaran_context[:800]

    client = anthropic.Anthropic(api_key=anthropic_key)
    try:
        resp = client.messages.create(
            model="claude-opus-4-5",
            max_tokens=800,
            system=VALUATION_SYSTEM,
            messages=[{
                "role": "user",
                "content": f"Value this stock:\n{json.dumps(payload, indent=2)}"
            }]
        )
        raw = resp.content[0].text.strip().replace("```json","").replace("```","").strip()
        return json.loads(raw)
    except Exception:
        return None


# ── Main per-ticker pipeline ───────────────────────────────────────────────────

def screen_ticker(ticker, fmp_key, anthropic_key, run_mode="both",
                  musaffa_data=None, sector_benchmarks=None,
                  damodaran_context=None, value_scope="compliant"):
    """Screen one ticker.

    value_scope  "compliant" (default): in run_mode "both" the valuation (extra FMP calls
                 plus one Claude call) runs only for HALAL and PURIFY stocks.  HARAM and
                 NO DATA stocks get verdict "N/A" and the reason, which saves credits.
                 "all": value every stock, whatever its status (e.g. for a single search).
                 run_mode "valuation" never screens, so it always values.
    """

    result = {
        "ticker": ticker, "company": ticker,
        "sector": "", "industry": "",
        "shariah_status": "—", "shariah_source": "—",
        "debt_ratio": None, "cash_ratio": None,
        "impure_income_ratio": None, "fail_reason": "",
        "current_price": None, "week52_high": None, "week52_low": None,
        "intrinsic_value": None, "margin_of_safety": None,
        "wacc": None, "terminal_growth": None,
        "pe_company": None, "pe_sector": None,
        "ev_ebitda_company": None, "ev_ebitda_sector": None,
        "relative_assessment": "—", "verdict": "—",
        "rationale": "", "purification_pct": None, "error": None,
    }

    profile = get_profile(ticker, fmp_key)
    if not profile:
        result["error"] = "No FMP data"
        return result

    result["company"]  = profile.get("companyName", ticker)
    result["sector"]   = profile.get("sector", "")
    result["industry"] = profile.get("industry", "")

    price, high, low = get_quote(ticker, fmp_key, profile)
    result["current_price"]  = price
    result["week52_high"]    = high
    result["week52_low"]     = low

    musaffa_override = (musaffa_data or {}).get(ticker)

    income   = get_income(ticker, fmp_key)
    balance  = get_balance(ticker, fmp_key)
    mkt_cap  = get_market_cap(ticker, fmp_key)

    def why(*pairs):
        """Reasons a data item is missing, from every source that was tried."""
        out = []
        for name, key in pairs:
            msg = FMP_ISSUES.get((key, ticker))
            if msg:
                out.append(f"{name}: {msg}")
        return "; ".join(out) or "no data"

    gaps = []
    mc_any = mkt_cap or profile.get("marketCap") or profile.get("mktCap")
    for label, ok, sources in (
        ("price quote", price is not None, (("FMP", "quote"), ("Finnhub", "finnhub"))),
        ("income statement", bool(income),
         (("FMP", "income-statement"), ("EDGAR", "edgar-income"))),
        ("balance sheet", bool(balance),
         (("FMP", "balance-sheet-statement"), ("EDGAR", "edgar-balance"))),
        ("market cap", bool(mc_any), (("FMP", "market-capitalization"),)),
    ):
        if not ok:
            gaps.append(f"{label} ({why(*sources)})")
    result["data_gaps"] = gaps

    # where did the statements come from, and what could the filing not tell us?
    src_notes = []
    for d in (income, balance):
        if (d or {}).get("_source") == "SEC EDGAR":
            parts = []
            if (income or {}).get("_source") == "SEC EDGAR":
                parts.append((income or {}).get("_basis") or f"period ending {income.get('date', '?')}")
            if (balance or {}).get("_source") == "SEC EDGAR":
                parts.append(f"balance sheet {balance.get('date', '?')}")
            src_notes.append("statements from SEC EDGAR (" + "; ".join(parts) + ")")
            break
    for d in (income, balance):
        for n in (d or {}).get("_notes", []):
            if n not in src_notes:
                src_notes.append(n)

    if run_mode in ("compliance", "both"):
        sector_pass, sector_reason = sector_screen(profile)

        if sector_pass:
            ratio_res = ratio_screen(profile, income, balance, mkt_cap)
        else:
            ratio_res = {
                "passed": False, "debt_ratio": None, "cash_ratio": None,
                "impure_income_ratio": None, "fail_reason": sector_reason,
                "reasons": [sector_reason],
            }

        status, source = get_shariah_status(sector_pass, ratio_res, musaffa_override)
        result["shariah_status"]      = status
        result["shariah_source"]      = source
        result["debt_ratio"]          = ratio_res.get("debt_ratio")
        result["cash_ratio"]          = ratio_res.get("cash_ratio")
        result["impure_income_ratio"] = ratio_res.get("impure_income_ratio")
        result["fail_reason"]         = ratio_res.get("fail_reason", "")
        if status == "NO DATA":
            result["fail_reason"] = "No data for: " + (
                "; ".join(gaps) if gaps else "financial statements")
        elif src_notes:
            result["shariah_source"] = f"{source} - " + "; ".join(src_notes)
    else:
        ratio_res = ratio_screen(profile, income, balance, mkt_cap)

    can_value = price is not None and bool(income)
    status_now = result["shariah_status"]
    scope_skip = (run_mode == "both" and value_scope != "all"
                  and status_now not in ("HALAL", "PURIFY"))
    result["valuation_skipped"] = False
    if run_mode in ("valuation", "both") and anthropic_key and scope_skip:
        # not valued: saves the extra FMP calls and the Claude call
        detail = (result.get("fail_reason") or "").strip()
        if status_now == "HARAM":
            why_skip = "not Shariah-compliant (HARAM)"
        elif status_now == "NO DATA":
            why_skip = "compliance could not be determined (NO DATA)"
        else:
            why_skip = f"compliance status is {status_now}"
        result["verdict"]   = "N/A"
        result["rationale"] = f"Valuation skipped: {why_skip}." + (f" {detail}" if detail else "")
        result["valuation_skipped"] = True
    elif run_mode in ("valuation", "both") and anthropic_key and not can_value:
        result["verdict"]   = "N/A"
        result["rationale"] = "Valuation skipped: FMP returned no price or income data."

    if run_mode in ("valuation", "both") and anthropic_key and can_value and not scope_skip:
        cashflow = get_cashflow(ticker, fmp_key)
        metrics  = get_metrics(ticker, fmp_key)
        ratios   = get_ratios(ticker, fmp_key)
        d_metrics, d_ratios = derived_metrics(profile, income, balance)
        metrics  = metrics or d_metrics
        ratios   = ratios or d_ratios
        impure   = result.get("impure_income_ratio") or \
                   ratio_res.get("impure_income_ratio") or 0

        val = run_claude_valuation(
            anthropic_key, ticker, profile, income, balance,
            cashflow, metrics, ratios, price, impure,
            sector_benchmarks, damodaran_context,
        )
        if val:
            result["intrinsic_value"]     = val.get("intrinsic_value_per_share")
            result["margin_of_safety"]    = val.get("margin_of_safety_pct")
            result["wacc"]                = val.get("dcf_wacc_pct")
            result["terminal_growth"]     = val.get("dcf_terminal_growth_pct")
            result["pe_company"]          = val.get("pe_company")
            result["pe_sector"]           = val.get("pe_sector_avg")
            result["ev_ebitda_company"]   = val.get("ev_ebitda_company")
            result["ev_ebitda_sector"]    = val.get("ev_ebitda_sector_avg")
            result["relative_assessment"] = val.get("relative_assessment", "—")
            result["verdict"]             = val.get("final_verdict", "—")
            result["rationale"]           = val.get("verdict_rationale", "")
            result["purification_pct"]    = val.get("purification_pct")
            if result["intrinsic_value"] is None:
                result["verdict"] = "N/A"
                result["rationale"] = result["rationale"] or "Valuation incomplete: missing inputs."

    time.sleep(0.35)
    return result