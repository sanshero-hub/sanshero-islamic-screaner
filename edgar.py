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

Basis: income-statement items come from the latest fiscal year (10-K).  Balance
sheet items come from the filing in BALANCE_FORMS at the latest balance-sheet
date.  Values are US-GAAP XBRL facts without dimensions, in dollars.
"""

import os, time, datetime as dt
import requests

SEC_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SEC_FACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"

BALANCE_FORMS = ("10-K",)   # add "10-Q" to use the most recent quarter's balance sheet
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


def _instant_facts(facts, concept):
    """Yield (end, filed, value) for point-in-time facts from the allowed forms."""
    for f in _usd(facts, concept):
        if "start" in f or "end" not in f or f.get("val") is None:
            continue
        if not str(f.get("form", "")).startswith(tuple(BALANCE_FORMS)):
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


# ── Statement builders ────────────────────────────────────────────────────────

def _build_income(facts):
    """-> (income_dict | None, issue | None)"""
    ref = _latest(_annual_facts, facts, REVENUE) or _latest(_annual_facts, facts, NET_INCOME)
    if not ref:
        return None, "no annual revenue or net income facts in the 10-K filings"
    end = ref[0]
    if (dt.date.today() - dt.date.fromisoformat(end)).days > MAX_AGE_DAYS:
        return None, f"latest annual report is stale (fiscal year ended {end})"

    notes = []
    rev = _at(_annual_facts, facts, REVENUE, end)[1]
    net = _at(_annual_facts, facts, NET_INCOME, end)[1]
    op = _at(_annual_facts, facts, OP_INCOME, end)[1]
    da = _at(_annual_facts, facts, DEPRECIATION, end)[1]
    gross = _at(_annual_facts, facts, GROSS_PROFIT, end)[1]
    if gross is None and rev is not None:
        cost = _at(_annual_facts, facts, COST_OF_REVENUE, end)[1]
        gross = (rev - cost) if cost is not None else None
    ii_c, ii = _at(_annual_facts, facts, INTEREST_INCOME, end)
    if ii is None:
        _, net_ii = _at(_annual_facts, facts, INTEREST_NET, end)
        if net_ii is not None and net_ii > 0:
            ii = net_ii
            notes.append("interest income is net of interest expense (gross not tagged)")
    if ii is None:
        notes.append("interest income not tagged in the filing (assumed 0 - verify)")

    return {
        "date": end,
        "revenue": rev,
        "netIncome": net,
        "operatingIncome": op,
        "grossProfit": gross,
        "ebitda": (op + da) if (op is not None and da is not None) else None,
        "interestIncome": ii,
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


def _build_cashflow(facts, income_end):
    if not income_end:
        return None, "no fiscal year found"
    op = _at(_annual_facts, facts, OP_CASH_FLOW, income_end)[1]
    capex = _at(_annual_facts, facts, CAPEX, income_end)[1]
    if op is None:
        return None, "operating cash flow not tagged in the 10-K"
    return {
        "date": income_end,
        "operatingCashFlow": op,
        "capitalExpenditure": -abs(capex) if capex is not None else None,
        "freeCashFlow": op - abs(capex) if capex is not None else op,
        "_source": "SEC EDGAR",
        "_notes": [],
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
    bundle["cashflow"], issue = _build_cashflow(
        facts, (bundle["income"] or {}).get("date"))
    if issue:
        bundle["issues"]["cashflow"] = issue

    if len(_BUNDLES) >= CACHE_MAX:
        _BUNDLES.clear()
    _BUNDLES[ticker] = (now, bundle)
    return bundle
