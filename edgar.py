"""
Free SEC EDGAR data layer for the Islamic Stock Screener.

Used by screener.py when FMP's free plan refuses a symbol (HTTP 402).  Official
SEC data, no API key and no cost, but the SEC requires every request to carry a
User-Agent that identifies you.  Add this line to the TOP of your Streamlit
secrets (above any [SECTION] header):

    SEC_USER_AGENT = "Islamic Screener yourname@example.com"

Everything returned uses the same field names screener.py already reads from
FMP (revenue, interestIncome, longTermDebt, cashAndCashEquivalents, ...), so the
AAOIFI ratio screen and the valuation prompt need no changes.

Basis (USE_TTM = True, the default): income-statement and cash-flow items are
TRAILING TWELVE MONTHS = last fiscal year (10-K) + this year's year-to-date (latest
10-Q) - the same year-to-date period a year earlier.  The balance sheet comes from
the newest 10-K or 10-Q.  If the quarterly pieces needed for a figure are missing,
the code falls back to the last fiscal year and says so in `_basis` / `_notes`; it
never mixes bases silently.  With USE_TTM = False everything is fiscal-year / 10-K
only.  Values are US-GAAP XBRL facts without dimensions, in dollars.
"""

import os, time, datetime as dt
import requests

SEC_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SEC_FACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"

USE_TTM = True              # False = fiscal-year (10-K) figures only, as before
BALANCE_FORMS = ("10-K", "10-Q")   # filings the balance sheet may come from (10-K only when USE_TTM is off)
MAX_AGE_DAYS = 550          # a latest annual report older than this counts as "no data"
CACHE_TTL = 3600
CACHE_MAX = 12

# ── XBRL concept lists (first match wins unless noted) ────────────────────────
REVENUE = ["Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax",
           "RevenueFromContractWithCustomerIncludingAssessedTax", "SalesRevenueNet",
           "SalesRevenueGoodsNet", "SalesRevenueServicesNet", "RevenuesNetOfInterestExpense"]
NET_INCOME = ["NetIncomeLoss", "ProfitLoss", "NetIncomeLossAvailableToCommonStockholdersBasic"]
OP_INCOME = ["OperatingIncomeLoss"]
GROSS_PROFIT = ["GrossProfit"]
COST_OF_REVENUE = ["CostOfRevenue", "CostOfGoodsAndServicesSold", "CostOfGoodsSold"]
DEPRECIATION = ["DepreciationDepletionAndAmortization", "DepreciationAndAmortization",
                "DepreciationAmortizationAndAccretionNet", "DepreciationAmortizationAndOther"]
# Gross interest income only.  "InterestAndOtherIncome" is deliberately left out:
# it mixes in other income and would overstate impure income.
INTEREST_INCOME = ["InvestmentIncomeInterest", "InterestIncomeOther",
                   "InvestmentIncomeInterestAndDividend", "InterestAndDividendIncomeOperating",
                   "InterestIncomeOperating"]
INTEREST_NET = ["InterestIncomeExpenseNet"]     # last resort, used only when positive

ASSETS = ["Assets"]
LIABILITIES = ["Liabilities"]
EQUITY = ["StockholdersEquity",
          "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"]
CASH_COMBINED = ["CashCashEquivalentsAndShortTermInvestments"]
CASH = ["CashAndCashEquivalentsAtCarryingValue", "Cash",
        "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents"]
SHORT_INVEST = ["ShortTermInvestments", "MarketableSecuritiesCurrent",
                "AvailableForSaleSecuritiesDebtSecuritiesCurrent", "OtherShortTermInvestments"]

LT_NONCURRENT = ["LongTermDebtNoncurrent", "LongTermDebtAndCapitalLeaseObligations",
                 "ConvertibleNotesPayableNoncurrent", "ConvertibleDebtNoncurrent",
                 "SeniorNotesNoncurrent", "NotesPayableNoncurrent", "LongTermNotesPayable",
                 "LongTermLoansPayable"]
LT_COMBINED_WITH_LEASES = "LongTermDebtAndCapitalLeaseObligations"
LT_TOTAL = ["LongTermDebt"]                     # includes the current portion
DEBT_CURRENT = ["DebtCurrent"]                  # short-term borrowings + current portion
LT_CURRENT = ["LongTermDebtCurrent", "LongTermDebtAndCapitalLeaseObligationsCurrent",
              "ConvertibleNotesPayableCurrent", "NotesPayableCurrent"]
SHORT_BORROW = ["ShortTermBorrowings", "CommercialPaper"]   # both counted if both present
FIN_LEASE_NC = ["FinanceLeaseLiabilityNoncurrent"]
FIN_LEASE_C = ["FinanceLeaseLiabilityCurrent"]

OP_CASH_FLOW = ["NetCashProvidedByUsedInOperatingActivities"]
CAPEX = ["PaymentsToAcquirePropertyPlantAndEquipment", "PaymentsToAcquireProductiveAssets"]


# ── HTTP ──────────────────────────────────────────────────────────────────────

def _user_agent():
    ua = os.environ.get("SEC_USER_AGENT")
    if not ua:
        try:
            import streamlit as st
            ua = st.secrets.get("SEC_USER_AGENT")
        except Exception:
            ua = None
    return (ua or "").strip()


_last_call = [0.0]


def _sec_get(url, ua, retries=3):
    """-> (json, None) or (None, reason).  Stays under the SEC's 10 requests/second."""
    err = "no response"
    for attempt in range(retries):
        gap = 0.12 - (time.time() - _last_call[0])
        if gap > 0:
            time.sleep(gap)
        _last_call[0] = time.time()
        try:
            r = requests.get(url, headers={"User-Agent": ua}, timeout=30)
            if r.status_code in (429, 503):
                err = f"HTTP {r.status_code} (rate limited)"
                time.sleep(2 * (attempt + 1))
                continue
            if r.status_code != 200:
                return None, f"HTTP {r.status_code}"
            return r.json(), None
        except Exception as e:
            err = f"error: {type(e).__name__}"
            time.sleep(2)
    return None, err


_TICKER_MAP = {}


def _cik_for(ticker, ua):
    if not _TICKER_MAP:
        data, err = _sec_get(SEC_TICKERS_URL, ua)
        if not data:
            return None, f"SEC ticker list unavailable ({err})"
        for v in data.values():
            _TICKER_MAP[str(v.get("ticker", "")).upper()] = int(v["cik_str"])
    t = ticker.upper().strip()
    for cand in (t, t.replace(".", "-"), t.replace("-", ".")):
        if cand in _TICKER_MAP:
            return _TICKER_MAP[cand], None
    return None, "ticker not found in the SEC company list"


# ── XBRL fact helpers ─────────────────────────────────────────────────────────

def _usd(facts, concept):
    try:
        return facts["facts"]["us-gaap"][concept]["units"]["USD"] or []
    except (KeyError, TypeError):
        return []


def _days(a, b):
    return (dt.date.fromisoformat(b) - dt.date.fromisoformat(a)).days


def _annual_facts(facts, concept):
    """Yield (end, filed, value) for full-year facts reported in a 10-K."""
    for f in _usd(facts, concept):
        try:
            if not str(f.get("form", "")).startswith("10-K"):
                continue
            if "start" not in f or "end" not in f or f.get("val") is None:
                continue
            if not 330 <= _days(f["start"], f["end"]) <= 400:
                continue
            yield f["end"], f.get("filed", ""), f["val"]
        except Exception:
            continue


def _qfacts(facts, concept):
    """Yield (start, end, filed, value) for duration facts reported in a 10-Q."""
    for f in _usd(facts, concept):
        if not str(f.get("form", "")).startswith("10-Q"):
            continue
        if "start" not in f or "end" not in f or f.get("val") is None:
            continue
        yield f["start"], f["end"], f.get("filed", ""), f["val"]


def _instant_facts(facts, concept):
    """Yield (end, filed, value) for point-in-time facts from the allowed forms."""
    forms = tuple(BALANCE_FORMS) if USE_TTM else ("10-K",)
    for f in _usd(facts, concept):
        if "start" in f or "end" not in f or f.get("val") is None:
            continue
        if not str(f.get("form", "")).startswith(forms):
            continue
        yield f["end"], f.get("filed", ""), f["val"]


def _latest(gen_fn, facts, concepts):
    """Among candidate concepts, the one reported for the most recent period.
    Ties on the period end go to the earlier concept in the list, then the later filing.
    -> (end, concept, value) or None"""
    best = None
    for rank, c in enumerate(concepts):
        for end, filed, val in gen_fn(facts, c):
            key = (end, -rank, filed)
            if best is None or key > best[0]:
                best = (key, c, end, val)
    return (best[2], best[1], best[3]) if best else None


def _at(gen_fn, facts, concepts, end):
    """First concept (in list order) with a fact for exactly this period end.
    -> (concept, value) or (None, None)"""
    for c in concepts:
        best = None
        for e, filed, val in gen_fn(facts, c):
            if e == end and (best is None or filed >= best[0]):
                best = (filed, val)
        if best:
            return c, best[1]
    return None, None


def _sum_at(gen_fn, facts, concepts, end):
    """Sum of every listed concept that has a fact at this period end (None if none do)."""
    vals = [_at(gen_fn, facts, [c], end)[1] for c in concepts]
    vals = [v for v in vals if v is not None]
    return sum(vals) if vals else None


# ── Trailing twelve months ────────────────────────────────────────────────────
# 10-Q income and cash-flow facts are year-to-date: Q1 = 3 months, Q2 = 6, Q3 = 9.
# TTM = last fiscal year + current year-to-date - the same year-to-date a year ago.

def _latest_ytd(facts, concepts, fy_end):
    """Newest year-to-date period in a 10-Q that starts right after the last fiscal
    year end.  -> (start, end) or None"""
    best = None
    for rank, c in enumerate(concepts):
        for start, end, filed, _ in _qfacts(facts, c):
            try:
                gap, dur, after = _days(fy_end, start), _days(start, end), _days(fy_end, end)
            except Exception:
                continue
            if not (0 <= gap <= 10 and 60 <= dur <= 290 and after > 0):
                continue
            key = (end, -rank, filed)
            if best is None or key > best[0]:
                best = (key, start, end)
    return (best[1], best[2]) if best else None


def _ytd_at(facts, concepts, ytd):
    """Value for exactly this year-to-date period (first concept that has it)."""
    s, e = ytd
    for c in concepts:
        best = None
        for fs, fe, filed, val in _qfacts(facts, c):
            if fs == s and fe == e and (best is None or filed >= best[0]):
                best = (filed, val)
        if best:
            return best[1]
    return None


def _prior_ytd_at(facts, concepts, ytd):
    """Value for the same year-to-date period one year earlier, as reported in a 10-Q
    (the comparative column).  The latest filing wins, so restatements are respected."""
    s, e = ytd
    try:
        dur = _days(s, e)
    except Exception:
        return None
    for c in concepts:
        best = None
        for fs, fe, filed, val in _qfacts(facts, c):
            try:
                if (abs(_days(fs, s) - 364) <= 10 and abs(_days(fe, e) - 364) <= 10
                        and abs(_days(fs, fe) - dur) <= 10):
                    if best is None or filed >= best[0]:
                        best = (filed, val)
            except Exception:
                continue
        if best:
            return best[1]
    return None


def _ttm(facts, concepts, fy_end, ytd):
    """-> (value, ok).
    ok=True : value is the TTM figure (or the fiscal-year figure when ytd is None),
              or None because the concept is simply not tagged.
    ok=False: quarterly pieces are incomplete; value is the fiscal-year figure (or None)
              and must not be presented as TTM."""
    if not ytd:
        return _at(_annual_facts, facts, concepts, fy_end)[1], True
    # prefer one concept for all three pieces; then allow a tag change between filings
    for cs in [[c] for c in concepts] + [list(concepts)]:
        fy = _at(_annual_facts, facts, cs, fy_end)[1]
        cur = _ytd_at(facts, cs, ytd)
        prior = _prior_ytd_at(facts, cs, ytd)
        if fy is not None and cur is not None and prior is not None:
            return fy + cur - prior, True
    fy = _at(_annual_facts, facts, concepts, fy_end)[1]
    if fy is None and _ytd_at(facts, concepts, ytd) is None and _prior_ytd_at(facts, concepts, ytd) is None:
        return None, True
    return fy, False


# ── Statement builders ────────────────────────────────────────────────────────

def _build_income(facts):
    """-> (income_dict | None, issue | None)"""
    ref = _latest(_annual_facts, facts, REVENUE) or _latest(_annual_facts, facts, NET_INCOME)
    if not ref:
        return None, "no annual revenue or net income facts in the 10-K filings"
    fy_end = ref[0]
    if (dt.date.today() - dt.date.fromisoformat(fy_end)).days > MAX_AGE_DAYS:
        return None, f"latest annual report is stale (fiscal year ended {fy_end})"

    notes = []

    # Decide the basis once, from revenue (net income if the company reports no revenue),
    # so every figure on the page is on the same footing.
    ytd = None
    if USE_TTM:
        anchor = REVENUE if _at(_annual_facts, facts, REVENUE, fy_end)[1] is not None else NET_INCOME
        ytd = _latest_ytd(facts, anchor, fy_end)
        if ytd and not _ttm(facts, anchor, fy_end, ytd)[1]:
            notes.append(f"quarterly figures through {ytd[1]} incomplete for a trailing-twelve-month "
                         f"basis; used fiscal year ended {fy_end}")
            ytd = None

    lacking = []

    def get(name, concepts):
        v, ok = _ttm(facts, concepts, fy_end, ytd)
        if not ok:
            lacking.append(name)
            return None
        return v

    rev = get("revenue", REVENUE)
    net = get("net income", NET_INCOME)
    op = get("operating income", OP_INCOME)
    da = get("depreciation", DEPRECIATION)
    gross = get("gross profit", GROSS_PROFIT)
    if gross is None and rev is not None:
        cost, ok = _ttm(facts, COST_OF_REVENUE, fy_end, ytd)
        if cost is not None and ok:
            gross = rev - cost
        elif not ok:
            lacking.append("cost of revenue")

    # Interest income: TTM if the quarters are tagged; otherwise the fiscal-year figure,
    # compared against fiscal-year revenue so the 5% test is not apples to oranges.
    def interest(concepts):
        for c in concepts:
            v, ok = _ttm(facts, [c], fy_end, ytd)
            if v is not None and ok:
                return v, False
        if ytd:
            v = _at(_annual_facts, facts, concepts, fy_end)[1]
            if v is not None:
                return v, True
        return None, False

    ii, ii_fy = interest(INTEREST_INCOME)
    if ii is None:
        net_ii, net_fy = interest(INTEREST_NET)
        if net_ii is not None and net_ii > 0:
            ii, ii_fy = net_ii, net_fy
            notes.append("interest income is net of interest expense (gross not tagged)")
    if ii is None:
        notes.append("interest income not tagged in the filing (assumed 0 - verify)")
    ii_base = None
    if ii is not None and ii_fy:
        ii_base = _at(_annual_facts, facts, REVENUE, fy_end)[1]
        notes.append(f"interest income is for the fiscal year ended {fy_end} (quarterly figure not "
                     "tagged); the impure-income ratio uses that year's revenue")
    if lacking:
        notes.append("not available on a trailing-twelve-month basis (left blank): " + ", ".join(lacking))

    return {
        "date": ytd[1] if ytd else fy_end,
        "revenue": rev,
        "netIncome": net,
        "operatingIncome": op,
        "grossProfit": gross,
        "ebitda": (op + da) if (op is not None and da is not None) else None,
        "interestIncome": ii,
        "interestIncomeRevenueBase": ii_base,
        "_basis": f"TTM to {ytd[1]}" if ytd else f"fiscal year ending {fy_end}",
        "_fy_end": fy_end,
        "_ytd": ytd,
        "_source": "SEC EDGAR",
        "_notes": notes,
    }, None


def _build_balance(facts):
    """-> (balance_dict | None, issue | None)"""
    ref = _latest(_instant_facts, facts, ASSETS)
    if not ref:
        return None, "no balance sheet (total assets) facts in the allowed filings"
    end, _, assets = ref
    if (dt.date.today() - dt.date.fromisoformat(end)).days > MAX_AGE_DAYS:
        return None, f"latest balance sheet is stale (as of {end})"

    notes = []
    g = _instant_facts

    # ── cash and short-term investments ──
    comb = _at(g, facts, CASH_COMBINED, end)[1]
    if comb is not None:
        cash, sti = comb, 0
    else:
        cash = _at(g, facts, CASH, end)[1] or 0
        sti = _at(g, facts, SHORT_INVEST, end)[1] or 0

    # ── interest-bearing debt (avoid double counting overlapping tags) ──
    nc_c, nc = _at(g, facts, LT_NONCURRENT, end)
    lt_c, lt_total = _at(g, facts, LT_TOTAL, end)
    short_borrow = _sum_at(g, facts, SHORT_BORROW, end)
    if nc is not None:
        long_term = nc
        current = _at(g, facts, DEBT_CURRENT, end)[1]
        if current is None:
            current = (_at(g, facts, LT_CURRENT, end)[1] or 0) + (short_borrow or 0)
    elif lt_total is not None:
        long_term = lt_total              # already includes the current portion
        current = short_borrow or 0
    else:
        long_term = 0
        current = _at(g, facts, DEBT_CURRENT, end)[1]
        if current is None:
            current = (_at(g, facts, LT_CURRENT, end)[1] or 0) + (short_borrow or 0)
    leases_nc = leases_c = 0
    if nc_c != LT_COMBINED_WITH_LEASES:   # that tag already contains finance leases
        leases_nc = _at(g, facts, FIN_LEASE_NC, end)[1] or 0
        leases_c = _at(g, facts, FIN_LEASE_C, end)[1] or 0
    long_term += leases_nc
    current += leases_c
    if nc is None and lt_total is None and not current:
        notes.append("no debt tagged in the filing (assumed 0 - verify)")

    return {
        "date": end,
        "totalAssets": assets,
        "totalLiabilities": _at(g, facts, LIABILITIES, end)[1],
        "totalStockholdersEquity": _at(g, facts, EQUITY, end)[1],
        "cashAndCashEquivalents": cash,
        "shortTermInvestments": sti,
        "shortTermDebt": current,
        "longTermDebt": long_term,
        "totalDebt": current + long_term,
        "_source": "SEC EDGAR",
        "_notes": notes,
    }, None


def _build_cashflow(facts, income):
    """Cash flow on the same basis as the income statement (TTM or fiscal year)."""
    if not income:
        return None, "no fiscal year found"
    fy_end = income.get("_fy_end") or income.get("date")
    ytd = income.get("_ytd")
    notes = []

    op, op_ok = _ttm(facts, OP_CASH_FLOW, fy_end, ytd)
    capex, capex_ok = _ttm(facts, CAPEX, fy_end, ytd)
    if ytd and not op_ok:
        # no usable quarterly cash flow: use the last fiscal year for both figures
        ytd = None
        op, _ = _ttm(facts, OP_CASH_FLOW, fy_end, None)
        capex, capex_ok = _ttm(facts, CAPEX, fy_end, None)
        notes.append(f"cash flow is for the fiscal year ended {fy_end} (quarterly cash flow not "
                     "available for a trailing-twelve-month figure)")
    elif ytd and not capex_ok:
        capex = None
        notes.append("capital expenditure not available on a trailing-twelve-month basis "
                     "(free cash flow shown before capex)")
    if op is None:
        return None, "operating cash flow not tagged in the 10-K"
    if capex is None and not notes:
        notes.append("capital expenditure not tagged (free cash flow shown before capex)")

    return {
        "date": ytd[1] if ytd else fy_end,
        "operatingCashFlow": op,
        "capitalExpenditure": -abs(capex) if capex is not None else None,
        "freeCashFlow": op - abs(capex) if capex is not None else op,
        "_basis": f"TTM to {ytd[1]}" if ytd else f"fiscal year ending {fy_end}",
        "_source": "SEC EDGAR",
        "_notes": notes,
    }, None


# ── Public entry point ────────────────────────────────────────────────────────

_BUNDLES = {}   # ticker -> (timestamp, bundle)


def get_statements(ticker):
    """-> {"income", "balance", "cashflow": dict | None, "issues": {part: reason}}"""
    now = time.time()
    hit = _BUNDLES.get(ticker)
    if hit and now - hit[0] < CACHE_TTL:
        return hit[1]

    bundle = {"income": None, "balance": None, "cashflow": None, "issues": {}}

    def fail(msg):
        for part in ("income", "balance", "cashflow"):
            bundle["issues"][part] = msg
        # remember the failure for a minute so the three get_* calls don't each retry the SEC
        _BUNDLES[ticker] = (now - CACHE_TTL + 60, bundle)
        return bundle

    ua = _user_agent()
    if not ua:
        return fail("SEC_USER_AGENT is not set in the app secrets")
    if "@" not in ua:
        return fail("SEC_USER_AGENT must include your email, e.g. 'Islamic Screener you@example.com'")

    cik, err = _cik_for(ticker, ua)
    if cik is None:
        return fail(err)
    facts, err = _sec_get(SEC_FACTS_URL.format(cik=cik), ua)
    if not facts:
        return fail(f"company facts unavailable ({err})")

    bundle["income"], issue = _build_income(facts)
    if issue:
        bundle["issues"]["income"] = issue
    bundle["balance"], issue = _build_balance(facts)
    if issue:
        bundle["issues"]["balance"] = issue
    bundle["cashflow"], issue = _build_cashflow(facts, bundle["income"])
    if issue:
        bundle["issues"]["cashflow"] = issue

    if len(_BUNDLES) >= CACHE_MAX:
        _BUNDLES.clear()
    _BUNDLES[ticker] = (now, bundle)
    return bundle
