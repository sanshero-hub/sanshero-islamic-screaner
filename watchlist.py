"""
Watchlist reader for the Islamic Stock Screener.

Lets you pick the stocks with your broker's own screener (Schwab, Fidelity,
Interactive Brokers, ...), export the result as CSV / Excel, and upload it.  The app
then spends its effort on the two jobs that matter: the Shariah check and the
valuation.  No sector or universe lookup is needed.

    result = parse_watchlist(file_bytes, "export.csv")
    result["tickers"]      cleaned, de-duplicated symbols, in file order
    result["rows"]         [{"symbol", "name", "sector", "industry", "price", "market_cap"}]
    result["warnings"]     things the person should know (rows dropped, big list, ...)
    result["columns"]      which file column was used for each field
    result["sectors"]      {sector: count} when the file has a sector column

It copes with: extra title lines above the table, a footer / disclaimer below it,
UTF-8 (with BOM) or Windows encodings, comma / tab / semicolon separators, quoted
values, "--" for missing values, prices like "$1,234.50", market caps like "3.5T" or
"250,000 (M)", class shares written BRK.B / BRK/B / "BRK B", and a plain one-ticker-
per-line file with no header at all.  Symbols that are not ordinary common stock
(preferreds, warrants, rights, test symbols) are dropped and counted.

Also skipped by default (each can be switched off): companies whose name says warrant /
preferred / rights, likely foreign OTC or ADR symbols (5 letters ending in F or Y), and rows
where every data column in the export is "--" (the broker has nothing on them).

Prices from the file are for reference only: the screener uses the live price.
"""

import csv, io, re

MAX_ROWS = 5000
BIG_LIST = 150          # warn above this many tickers (FMP free plan: 250 calls/day)

SYMBOL_HEADERS = {"symbol", "symbols", "ticker", "tickers", "ticker symbol", "tickersymbol",
                  "stock symbol", "code", "instrument", "security symbol", "sym", "issue symbol"}
FIELD_HEADERS = {
    "name": {"name", "company", "company name", "description", "security", "security name",
             "issuer", "long name", "issue name"},
    "sector": {"sector", "gics sector", "sector name", "economic sector", "sector (gics)"},
    "industry": {"industry", "gics industry", "industry name", "sub industry", "sub-industry"},
    "price": {"price", "last", "last price", "last sale", "close", "last close", "mark",
              "last trade", "current price", "market price", "closing price"},
    "market_cap": {"market cap", "mkt cap", "marketcap", "market capitalization", "market cap.",
                   "market cap (usd)", "mktcap", "market value"},
}
TYPE_HEADERS = {"type", "asset type", "security type", "asset class", "instrument type", "sec type",
                "assettype", "securitytype"}
NON_STOCK_TYPES = ("etf", "etn", "fund", "bond", "option", "future", "crypto", "warrant", "right",
                   "preferred", "index", "mutual")
MISSING = {"", "--", "-", "n/a", "na", "nan", "none", "null", "n.a.", "—", "–"}
FOOTER_EXACT = {"total", "totals", "grand total", "average", "avg", "summary", "count"}   # whole cell only:
                                                          # real tickers like NOTE must survive
SYMBOL_OK = re.compile(r"^[A-Z][A-Z0-9]{0,5}(-[A-Z])?$")
# the company name says it is not an ordinary share (a real export had "Ainos Equity Warrants Exp 2027")
NON_STOCK_NAME = re.compile(r"\bwarrants?\b|\bpreferred\b|\bdepositary shares?\b|\betf\b|\betn\b|"
                            r"\bnotes? due\b|\brights?\s*$|\brights?\s+exp\w*", re.I)
# five letters ending in F or Y: foreign companies traded over the counter / as ADRs (CAJFF, BRTHY).
# They file 20-F, not 10-K, so the free SEC fallback cannot read them.
FOREIGN_OTC = re.compile(r"^[A-Z]{4}[FY]$")
# columns that are labels, not numbers, when deciding whether a row has any data at all
LABEL_WORDS = ("symbol", "ticker", "description", "name", "sector", "industry", "country", "exchange",
               "type", "company", "security", "cusip", "isin", "code")


# ── small helpers ─────────────────────────────────────────────────────────────

def _norm(h):
    h = str(h or "").replace("﻿", "").strip().lower()
    return re.sub(r"\s+", " ", h)


def _core(h):
    """Header without a trailing unit note, e.g. 'market cap ($m)' -> 'market cap'."""
    return re.sub(r"\s*[\(\[].*?[\)\]]\s*$", "", _norm(h)).strip()


def _clean_symbol(raw):
    s = str(raw or "").strip().strip("\"'").upper()
    s = re.sub(r"\s+", " ", s)
    if re.fullmatch(r"[A-Z]{1,5}[ ./][A-Z]", s):          # BRK.B, BRK/B, "BRK B"
        s = re.sub(r"[ ./]", "-", s)
    return s


def _is_missing(v):
    return str(v if v is not None else "").strip().lower() in MISSING


def _number(v, header=""):
    """'$1,234.5' / '3.5T' / '250B' / '1,200 M' -> float dollars, or None.  A unit in the
    header, e.g. 'Market Cap (M)', applies to plain numbers."""
    if v is None or _is_missing(v):
        return None
    if isinstance(v, (int, float)):
        x, suffix = float(v), ""
    else:
        t = str(v).strip().replace("$", "").replace(",", "").replace(" ", "")
        m = re.fullmatch(r"\(?(-?[0-9]*\.?[0-9]+)\)?([kmbt]n?|mm|bn)?", t.lower())
        if not m:
            return None
        x, suffix = float(m.group(1)), (m.group(2) or "")
    mult = {"k": 1e3, "m": 1e6, "mm": 1e6, "b": 1e9, "bn": 1e9, "t": 1e12, "tn": 1e12}.get(suffix)
    if mult is None:
        h = _norm(header)
        if re.search(r"\((?:us\$|\$)?\s*(?:m|mm|mil|millions?)\)|in millions|\$m\b", h):
            mult = 1e6
        elif re.search(r"\((?:us\$|\$)?\s*(?:b|bn|bil|billions?)\)|in billions|\$b\b", h):
            mult = 1e9
        elif re.search(r"\((?:us\$|\$)?\s*(?:k|thousands?)\)|in thousands", h):
            mult = 1e3
        else:
            mult = 1.0
    return x * mult


def _decode(data):
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1", errors="replace")


def _table_from_text(text):
    sample = "\n".join(text.splitlines()[:40])
    delim = ","
    counts = {d: sample.count(d) for d in (",", "\t", ";", "|")}
    if max(counts.values()) > 0:
        delim = max(counts, key=counts.get)
    return [list(r) for r in csv.reader(io.StringIO(text), delimiter=delim)]


def _table_from_excel(data, filename):
    if filename.lower().endswith(".xls"):
        try:
            import xlrd
            wb = xlrd.open_workbook(file_contents=data)
            sh = wb.sheet_by_index(0)
            return [[sh.cell_value(r, c) for c in range(sh.ncols)] for r in range(sh.nrows)]
        except Exception:
            raise ValueError("This looks like an old .xls file I can't read. Please re-save it as "
                             ".xlsx or .csv in Excel and upload that.")
    try:
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        ws = wb.worksheets[0]
        rows = [list(r) for r in ws.iter_rows(values_only=True)]
    except Exception as e:
        raise ValueError(f"Could not open the Excel file ({type(e).__name__}). Try saving it as .csv.")
    return rows


def _find_header(table):
    """Index of the first row (within 40) that has a recognised symbol column heading."""
    for i, row in enumerate(table[:40]):
        cells = [_norm(c) for c in row]
        if any(c in SYMBOL_HEADERS or _core(c) in SYMBOL_HEADERS for c in cells):
            return i
    return None


# ── public API ────────────────────────────────────────────────────────────────

def parse_ticker_text(text):
    """Tickers typed or pasted as free text: 'AAPL, MSFT NVDA' or one per line."""
    return parse_watchlist(("Symbol\n" + "\n".join(re.split(r"[,\s;]+", (text or "").strip()))).encode(),
                           "pasted.csv", skip_foreign=False, skip_nodata=False)


def parse_watchlist(data, filename="watchlist.csv", skip_foreign=True, skip_nodata=True):
    if not data or not data.strip():
        raise ValueError("The file is empty.")
    name = (filename or "").lower()
    if name.endswith((".xlsx", ".xlsm", ".xls")):
        table = _table_from_excel(data, name)
    else:
        table = _table_from_text(_decode(data))
    table = [r for r in table if any(str(c or "").strip() for c in r)]
    if not table:
        raise ValueError("The file has no rows.")

    warnings, columns = [], {}
    hdr_i = _find_header(table)
    if hdr_i is not None:
        header = [str(c or "").strip() for c in table[hdr_i]]
        body = table[hdr_i + 1:]
        norm = [_norm(h) for h in header]
        sym_i = next(i for i, h in enumerate(norm) if h in SYMBOL_HEADERS or _core(h) in SYMBOL_HEADERS)
        idx = {"symbol": sym_i}
        for field, names in FIELD_HEADERS.items():
            for i, h in enumerate(norm):
                if i != sym_i and (h in names or _core(h) in names):
                    idx[field] = i
                    break
        type_i = next((i for i, h in enumerate(norm) if h in TYPE_HEADERS or _core(h) in TYPE_HEADERS), None)
        columns = {k: header[i] for k, i in idx.items()}
        metric_idx = [i for i, h in enumerate(norm)
                      if h and i != sym_i and not any(wd in h for wd in LABEL_WORDS)]
    else:
        # no header: accept a single column that is all ticker-like
        first = [str(r[0] or "").strip() for r in table if r]
        probe = [_clean_symbol(x) for x in first[:20] if x]
        if probe and sum(1 for x in probe if SYMBOL_OK.match(x)) >= 0.8 * len(probe):
            body, idx, type_i, metric_idx = table, {"symbol": 0}, None, []
            columns = {"symbol": "(first column, no header)"}
        else:
            shown = ", ".join(str(c) for c in table[0][:8] if str(c).strip())
            raise ValueError("I couldn't find a Symbol / Ticker column. The first row of your file has: "
                             f"{shown or '(nothing readable)'}. Export the screener results with the "
                             "ticker symbol column included.")

    rows, seen = [], set()
    dropped = {"not common stock": 0, "duplicate": 0, "footer/blank": 0,
               "foreign OTC/ADR": 0, "no data in export": 0}
    skipped = {}                                   # reason -> [symbols], for display
    for r in body[:MAX_ROWS * 2]:
        cell = lambda k: (r[idx[k]] if k in idx and idx[k] < len(r) else None)
        raw = cell("symbol")
        if _is_missing(raw):
            dropped["footer/blank"] += 1
            continue
        rawtxt = str(raw).strip()
        others = [str(c).strip() for j, c in enumerate(r) if j != idx["symbol"] and str(c or "").strip()]
        sentence = len(rawtxt) > 12 or len(rawtxt.split()) >= 3        # title / disclaimer line
        if rawtxt.lower() in FOOTER_EXACT or (sentence and not others):
            dropped["footer/blank"] += 1
            continue
        sym = _clean_symbol(raw)
        if type_i is not None and type_i < len(r):
            t = str(r[type_i] or "").lower()
            if any(w in t for w in NON_STOCK_TYPES):
                dropped["not common stock"] += 1
                continue
        if not SYMBOL_OK.match(sym):
            if re.fullmatch(r"[A-Z0-9 .\-/^~]{1,12}", sym):
                dropped["not common stock"] += 1             # preferred, warrant, rights, odd symbol
            else:
                dropped["footer/blank"] += 1
            continue
        desc = str(cell("name") or "") if "name" in idx else ""
        if NON_STOCK_NAME.search(desc):
            dropped["not common stock"] += 1
            skipped.setdefault("not common stock", []).append(sym)
            continue
        if skip_foreign and FOREIGN_OTC.match(sym):
            dropped["foreign OTC/ADR"] += 1
            skipped.setdefault("foreign OTC/ADR", []).append(sym)
            continue
        if (skip_nodata and len(metric_idx) >= 3
                and all(_is_missing(r[i] if i < len(r) else None) for i in metric_idx)):
            dropped["no data in export"] += 1
            skipped.setdefault("no data in export", []).append(sym)
            continue
        if sym in seen:
            dropped["duplicate"] += 1
            continue
        seen.add(sym)
        hdr = lambda k: columns.get(k, "")
        rows.append({
            "symbol": sym,
            "name": str(cell("name") or "").strip() if "name" in idx else "",
            "sector": "" if _is_missing(cell("sector")) else str(cell("sector")).strip(),
            "industry": "" if _is_missing(cell("industry")) else str(cell("industry")).strip(),
            "price": _number(cell("price"), hdr("price")) if "price" in idx else None,
            "market_cap": _number(cell("market_cap"), hdr("market_cap")) if "market_cap" in idx else None,
        })
        if len(rows) >= MAX_ROWS:
            warnings.append(f"Only the first {MAX_ROWS} tickers were read.")
            break

    if not rows:
        raise ValueError("No usable stock symbols were found in the file.")
    if dropped["not common stock"]:
        warnings.append(f"{dropped['not common stock']} row(s) skipped: not ordinary common stock "
                        "(ETFs, preferreds, warrants, rights).")
    def eg(lst):
        return ", ".join(lst[:6]) + (" ..." if len(lst) > 6 else "")
    if dropped["foreign OTC/ADR"]:
        warnings.append(f"{dropped['foreign OTC/ADR']} likely foreign OTC/ADR symbol(s) skipped (5 letters "
                        f"ending in F or Y; they have no US annual filings): {eg(skipped['foreign OTC/ADR'])}.")
    if dropped["no data in export"]:
        warnings.append(f"{dropped['no data in export']} row(s) skipped: your broker export has no data for "
                        f"them (usually foreign or thinly traded): {eg(skipped['no data in export'])}.")
    if dropped["duplicate"]:
        warnings.append(f"{dropped['duplicate']} duplicate ticker(s) removed.")
    if "price" in idx:
        warnings.append("Prices in the file are shown for reference only; the live price is used for the valuation.")
    if len(rows) > BIG_LIST:
        warnings.append(f"{len(rows)} tickers: a run this size needs a paid FMP plan and uses one Claude "
                        "valuation per ticker. Consider filtering the list in your broker first.")
    sectors = {}
    for r in rows:
        if r["sector"]:
            sectors[r["sector"]] = sectors.get(r["sector"], 0) + 1
    return {"tickers": [r["symbol"] for r in rows], "rows": rows, "warnings": warnings,
            "columns": columns, "sectors": sectors, "dropped": dropped, "skipped": skipped}
