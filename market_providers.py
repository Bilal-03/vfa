"""Free-source, crumb-free market data adapters for FinAssist.

Covers:
  - Symbol classification (Indian .NS/.BO, US equity/ETF, crypto/FX pairs, index)
  - Finnhub free tier (US equities/ETFs; quote, profile2, metric, recommendation)
  - Yahoo Finance crumb-free endpoints (chart v8, search v1, fundamentals-timeseries)

No anti-bot bypasses or gated page scraping are used anywhere in this module.
"""
from datetime import datetime, timezone
import math
import os
import re
import time
from urllib.parse import urlparse

import requests

from market_cache import cached, note_error

_TIMEOUT = (3, 7)
_USER_AGENT = "Mozilla/5.0 (compatible; FinAssist/1.0; +https://vfa-9tbs.onrender.com)"
_CRYPTO_PAIR_RE = re.compile(r"^[A-Z0-9]{2,10}-(USD|INR|EUR|GBP|JPY|USDT|BTC|ETH)$")
_US_SHARE_CLASS_RE = re.compile(r"^[A-Z]{1,5}-[A-Z]$")

_CONSENSUS_MAP = {
    "strong_buy": "Strong Buy",
    "buy": "Buy",
    "hold": "Hold",
    "sell": "Sell",
    "strong_sell": "Strong Sell",
}

_TS_TYPES = ",".join([
    # Quarterly (for TTM flow sums + latest balance sheet)
    "quarterlyNetIncome", "quarterlyOperatingRevenue", "quarterlyTotalRevenue",
    "quarterlyGrossProfit", "quarterlyOperatingIncome", "quarterlyFreeCashFlow",
    "quarterlyDilutedEPS", "quarterlyBasicEPS", "quarterlyStockholdersEquity",
    "quarterlyTotalDebt", "quarterlyCashAndCashEquivalents", "quarterlyCurrentAssets",
    "quarterlyCurrentLiabilities", "quarterlyTotalAssets",
    "quarterlyOrdinarySharesNumber",
    # Annual fallback
    "annualNetIncome", "annualOperatingRevenue", "annualTotalRevenue",
    "annualGrossProfit", "annualOperatingIncome", "annualFreeCashFlow",
    "annualDilutedEPS", "annualBasicEPS", "annualStockholdersEquity",
    "annualTotalDebt", "annualCashAndCashEquivalents", "annualCurrentAssets",
    "annualCurrentLiabilities", "annualTotalAssets",
    "annualOrdinarySharesNumber",
])

_fx_cache = {}


def _safe_float(v, digits=None):
    try:
        f = float(v)
        if not math.isfinite(f):
            return None
        return round(f, digits) if digits is not None else f
    except (TypeError, ValueError):
        return None


def _safe_int(v):
    f = _safe_float(v)
    return int(f) if f is not None else None


def _first_valid(*vals):
    for v in vals:
        if v is not None:
            return v
    return None


def classify_symbol(symbol):
    """Return 'indian', 'crypto', 'index', or 'us'."""
    s = str(symbol or "").upper().strip().lstrip("$")
    if s.startswith("^"):
        return "index"
    if s.endswith(".NS") or s.endswith(".BO"):
        return "indian"
    if _CRYPTO_PAIR_RE.match(s):
        return "crypto"
    if _US_SHARE_CLASS_RE.match(s):
        return "us"
    return "us"


def _finnhub_key():
    return os.environ.get("FINNHUB_API_KEY", "").strip()


def _finnhub_get(endpoint, params=None):
    key = _finnhub_key()
    if not key:
        return None
    query = dict(params or {})
    query["token"] = key
    try:
        r = requests.get(
            f"https://finnhub.io/api/v1/{endpoint}",
            params=query,
            timeout=_TIMEOUT,
            headers={"User-Agent": _USER_AGENT},
        )
        if r.status_code != 200:
            detail = ""
            try:
                body = r.json()
                detail = str(body.get("error", ""))
            except Exception:
                detail = r.text[:160]
            note_error(f"{r.status_code} {detail}".strip())
            return None
        return r.json()
    except Exception as exc:
        note_error(exc)
        return None


# ── Finnhub (US equities / ETFs only — free tier blocks .NS/.BO) ──────────────

def _fetch_finnhub_quote(symbol):
    if classify_symbol(symbol) != "us" or not _finnhub_key():
        return {"error": "not_applicable"}
    d = _finnhub_get("quote", {"symbol": symbol})
    if not isinstance(d, dict):
        return {"error": "provider_unavailable"}
    cur = _safe_float(d.get("c"), 2)
    prev = _safe_float(d.get("pc"), 2)
    if not cur or cur <= 0:
        return {"error": "missing_coverage"}
    chg = _safe_float(d.get("d"), 2)
    if chg is None and prev:
        chg = round(cur - prev, 2)
    chgp = _safe_float(d.get("dp"), 2)
    if chgp is None and prev:
        chgp = round(((cur - prev) / prev) * 100, 2)
    ts = _safe_int(d.get("t"))
    obs = datetime.fromtimestamp(ts, timezone.utc).date().isoformat() if ts and ts > 0 else None
    return {
        "symbol": symbol,
        "current": cur,
        "change": chg,
        "change_pct": chgp,
        "high": _safe_float(d.get("h"), 2),
        "low": _safe_float(d.get("l"), 2),
        "open": _safe_float(d.get("o"), 2),
        "prev_close": prev,
        "currency": "USD",
        "_source": "Finnhub",
        "_observation_date": obs,
    }


def _fetch_finnhub_profile(symbol):
    if classify_symbol(symbol) != "us" or not _finnhub_key():
        return {"error": "not_applicable"}
    d = _finnhub_get("stock/profile2", {"symbol": symbol})
    if not isinstance(d, dict) or not d.get("name"):
        return {"error": "missing_coverage"}
    web = (d.get("weburl") or "").strip()
    domain = ""
    if web:
        try:
            domain = urlparse(web).netloc.replace("www.", "").strip("/")
        except Exception:
            domain = ""
    mcap_m = _safe_float(d.get("marketCapitalization"))
    industry = (d.get("finnhubIndustry") or "").strip() or None
    return {
        "symbol": symbol,
        "name": d.get("name"),
        "exchange": d.get("exchange") or "US",
        "sector": industry,
        "industry": industry,
        "country": d.get("country") or "USA",
        "currency": d.get("currency") or "USD",
        "web_url": web or None,
        "logo": (d.get("logo") or "").strip() or None,
        "logo_domain": domain or None,
        "market_cap": mcap_m * 1_000_000 if mcap_m and mcap_m > 0 else None,
        "_source": "Finnhub",
    }


def _fetch_finnhub_metrics(symbol):
    if classify_symbol(symbol) != "us" or not _finnhub_key():
        return {"error": "not_applicable"}
    d = _finnhub_get("stock/metric", {"symbol": symbol, "metric": "all"})
    if not isinstance(d, dict):
        return {"error": "provider_unavailable"}
    m = d.get("metric")
    if not isinstance(m, dict) or not m:
        return {"error": "missing_coverage"}

    def pct_to_frac(key):
        val = _safe_float(m.get(key))
        return round(val / 100.0, 6) if val is not None else None

    mcap_m = _safe_float(m.get("marketCapitalization"))
    de_ratio = _safe_float(m.get("totalDebt/totalEquityQuarterly"))
    if de_ratio is None:
        de_ratio = _safe_float(m.get("totalDebt/totalEquityAnnual"))
    # Finnhub reports totalDebt/totalEquity as a ratio (e.g. 0.7147);
    # FinAssist UI matches yfinance percentage convention (e.g. 71.47).
    debt_equity = round(de_ratio * 100.0, 4) if de_ratio is not None else None

    # Prefer TTM dividend yield (percentage points on Finnhub -> fraction).
    # dividendYieldIndicatedAnnual can be stale relative to current share price.
    div_yield = pct_to_frac("currentDividendYieldTTM")
    if div_yield is None:
        div_yield = pct_to_frac("dividendYieldIndicatedAnnual")

    data = {
        "symbol": symbol,
        "pe_ratio": _first_valid(_safe_float(m.get("peTTM"), 4), _safe_float(m.get("peBasicExclExtraTTM"), 4)),
        "pe_forward": _safe_float(m.get("forwardPE"), 4),
        "eps_ttm": _first_valid(_safe_float(m.get("epsTTM"), 4), _safe_float(m.get("epsInclExtraItemsTTM"), 4)),
        "price_to_book": _first_valid(_safe_float(m.get("pbQuarterly"), 4), _safe_float(m.get("pb"), 4)),
        "ev_ebitda": _safe_float(m.get("evEbitdaTTM"), 4),
        "gross_margins": pct_to_frac("grossMarginTTM"),
        "profit_margins": pct_to_frac("netProfitMarginTTM"),
        "operating_margins": pct_to_frac("operatingMarginTTM"),
        "roe": pct_to_frac("roeTTM"),
        "roa": pct_to_frac("roaTTM"),
        "beta": _safe_float(m.get("beta"), 4),
        "debt_equity": debt_equity,
        "current_ratio": _first_valid(_safe_float(m.get("currentRatioQuarterly"), 4), _safe_float(m.get("currentRatioAnnual"), 4)),
        "quick_ratio": _first_valid(_safe_float(m.get("quickRatioQuarterly"), 4), _safe_float(m.get("quickRatioAnnual"), 4)),
        "dividend_yield": div_yield,
        "week52_high": _safe_float(m.get("52WeekHigh"), 2),
        "week52_low": _safe_float(m.get("52WeekLow"), 2),
        "market_cap": mcap_m * 1_000_000 if mcap_m and mcap_m > 0 else None,
        "_source": "Finnhub",
    }
    if not any(v is not None for k, v in data.items() if not k.startswith("_") and k != "symbol"):
        return {"error": "missing_coverage"}
    return data


def _fetch_finnhub_recommendation(symbol):
    if classify_symbol(symbol) != "us" or not _finnhub_key():
        return {"error": "not_applicable"}
    rows = _finnhub_get("stock/recommendation", {"symbol": symbol})
    if not isinstance(rows, list) or not rows:
        return {"error": "missing_coverage"}
    latest = sorted(rows, key=lambda r: str(r.get("period", "")), reverse=True)[0]
    sb = _safe_int(latest.get("strongBuy")) or 0
    buy = _safe_int(latest.get("buy")) or 0
    hold = _safe_int(latest.get("hold")) or 0
    sell = _safe_int(latest.get("sell")) or 0
    ssell = _safe_int(latest.get("strongSell")) or 0
    total = sb + buy + hold + sell + ssell
    if total <= 0:
        return {"error": "missing_coverage"}
    bull = (sb + buy) / total
    bear = (sell + ssell) / total
    if sb / total >= 0.4 or bull >= 0.65:
        consensus = "Strong Buy"
    elif bull >= 0.4:
        consensus = "Buy"
    elif ssell / total >= 0.4 or bear >= 0.65:
        consensus = "Strong Sell"
    elif bear >= 0.4:
        consensus = "Sell"
    else:
        consensus = "Hold"
    period = str(latest.get("period", ""))[:10] or None
    return {
        "symbol": symbol,
        "consensus": consensus,
        "strong_buy": sb,
        "buy": buy,
        "hold": hold,
        "sell": sell,
        "strong_sell": ssell,
        "total": total,
        "analyst_count": total,
        "_source": "Finnhub",
        "_observation_date": period,
    }


# ── Yahoo Finance Crumb-Free Endpoints ────────────────────────────────────────

def _fetch_yahoo_chart(symbol):
    """Fetch quote, name, 52W range, and trailing 1Y dividends from /v8/finance/chart."""
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
    try:
        r = requests.get(
            url,
            params={"range": "1y", "interval": "1d", "events": "div,split"},
            timeout=_TIMEOUT,
            headers={"User-Agent": _USER_AGENT},
        )
        if r.status_code != 200:
            note_error(str(r.status_code))
            return {"error": f"HTTP {r.status_code}"}
        payload = r.json()
        results = (payload.get("chart") or {}).get("result") or []
        if not results:
            return {"error": "missing_coverage"}
        res = results[0]
        meta = res.get("meta") or {}
        quotes = ((res.get("indicators") or {}).get("quote") or [{}])[0]
        raw_closes = quotes.get("close") or []
        raw_opens = quotes.get("open") or []
        raw_highs = quotes.get("high") or []
        raw_lows = quotes.get("low") or []
        raw_vols = quotes.get("volume") or []
        valid_indices = [i for i, v in enumerate(raw_closes) if (_safe_float(v) or 0) > 0]

        cur = _safe_float(meta.get("regularMarketPrice"), 2)
        if (not cur or cur <= 0) and valid_indices:
            cur = _safe_float(raw_closes[valid_indices[-1]], 2)
        if not cur or cur <= 0:
            return {"error": "missing_coverage"}

        # NOTE: For range=1y, meta.chartPreviousClose is from 1 year ago, NOT yesterday!
        prev = _safe_float(meta.get("previousClose"), 2)
        if prev is None and len(valid_indices) >= 2:
            prev = _safe_float(raw_closes[valid_indices[-2]], 2)
        elif prev is None:
            prev = cur

        last_i = valid_indices[-1] if valid_indices else None
        day_high = _safe_float(meta.get("regularMarketDayHigh"), 2)
        day_low = _safe_float(meta.get("regularMarketDayLow"), 2)
        day_open = _safe_float(raw_opens[last_i], 2) if last_i is not None and last_i < len(raw_opens) else None
        volume = _safe_int(meta.get("regularMarketVolume"))
        if volume is None and last_i is not None and last_i < len(raw_vols):
            volume = _safe_int(raw_vols[last_i])
        if day_high is None and last_i is not None and last_i < len(raw_highs):
            day_high = _safe_float(raw_highs[last_i], 2)
        if day_low is None and last_i is not None and last_i < len(raw_lows):
            day_low = _safe_float(raw_lows[last_i], 2)

        chg = round(cur - prev, 2) if prev else 0.0
        chgp = round((chg / prev * 100.0), 2) if prev else 0.0

        # Trailing 12-month cash dividends from chart events.
        # Yahoo range=1y includes the exact trailing 12 months of payouts.
        events = (res.get("events") or {}).get("dividends") or {}
        now_ts = time.time()
        cutoff = now_ts - 370 * 86400
        div_total = 0.0
        div_count = 0
        for ev in events.values():
            amt = _safe_float(ev.get("amount"))
            dt = _safe_int(ev.get("date")) or 0
            if amt is not None and amt > 0 and dt >= cutoff and dt <= now_ts + 86400:
                div_total += amt
                div_count += 1
        div_yield = round(div_total / cur, 6) if div_count > 0 and cur > 0 else None

        market_ts = _safe_int(meta.get("regularMarketTime"))
        obs = datetime.fromtimestamp(market_ts, timezone.utc).date().isoformat() if market_ts and market_ts > 0 else None

        return {
            "symbol": symbol,
            "current": cur,
            "prev_close": prev,
            "change": chg,
            "change_pct": chgp,
            "high": day_high,
            "low": day_low,
            "open": day_open,
            "volume": volume,
            "currency": meta.get("currency") or ("INR" if symbol.endswith((".NS", ".BO")) else "USD"),
            "exchange": meta.get("fullExchangeName") or meta.get("exchangeName"),
            "instrument_type": meta.get("instrumentType"),
            "name": meta.get("longName") or meta.get("shortName"),
            "week52_high": _safe_float(meta.get("fiftyTwoWeekHigh"), 2),
            "week52_low": _safe_float(meta.get("fiftyTwoWeekLow"), 2),
            "dividends_1y": round(div_total, 4) if div_count > 0 else None,
            "dividend_yield": div_yield,
            "_source": "Yahoo Finance chart",
            "_observation_date": obs,
        }
    except Exception as exc:
        note_error(exc)
        return {"error": str(exc)}


def _fetch_yahoo_search(symbol):
    """Fetch company name, sector, industry, and exchange from /v1/finance/search (no crumb)."""
    url = "https://query1.finance.yahoo.com/v1/finance/search"
    try:
        r = requests.get(
            url,
            params={"q": symbol, "quotesCount": 5, "newsCount": 0},
            timeout=_TIMEOUT,
            headers={"User-Agent": _USER_AGENT},
        )
        if r.status_code != 200:
            note_error(str(r.status_code))
            return {"error": f"HTTP {r.status_code}"}
        quotes = r.json().get("quotes") or []
        target = symbol.upper().strip()
        match = next((q for q in quotes if str(q.get("symbol", "")).upper() == target), None)
        if not match:
            return {"error": "missing_coverage"}
        name = match.get("longname") or match.get("shortname")
        sector = match.get("sectorDisp") or match.get("sector")
        industry = match.get("industryDisp") or match.get("industry")
        exchange = match.get("exchDisp") or match.get("exchange")
        if not any((name, sector, industry)):
            return {"error": "missing_coverage"}
        return {
            "symbol": symbol,
            "name": name,
            "sector": sector,
            "industry": industry,
            "exchange": exchange,
            "_source": "Yahoo Finance search",
        }
    except Exception as exc:
        note_error(exc)
        return {"error": str(exc)}


def _latest_ts_value(series_map, key):
    items = series_map.get(key) or []
    for entry in reversed(items):
        val = _safe_float((entry.get("reportedValue") or {}).get("raw"))
        date_str = str(entry.get("asOfDate") or "")[:10]
        ccy = (entry.get("currencyCode") or "").upper().strip() or None
        if val is not None and date_str:
            return date_str, val, ccy
    return None, None, None


def _ttm_ts_sum(series_map, key):
    """Sum the 4 most recent quarterly entries if they span <= 410 calendar days."""
    items = []
    for entry in series_map.get(key) or []:
        val = _safe_float((entry.get("reportedValue") or {}).get("raw"))
        date_str = str(entry.get("asOfDate") or "")[:10]
        ccy = (entry.get("currencyCode") or "").upper().strip() or None
        if val is not None and date_str:
            items.append((date_str, val, ccy))
    if len(items) < 4:
        return None, None, None
    dedup = {}
    for d, v, ccy in items:
        dedup[d] = (v, ccy)
    ordered = sorted(dedup.items())[-4:]
    if len(ordered) < 4:
        return None, None, None
    # Do not sum values reported in mixed currencies.
    currencies = {vc[1] for _, vc in ordered if vc[1]}
    if len(currencies) > 1:
        return None, None, None
    try:
        span_days = (
            datetime.fromisoformat(ordered[-1][0]) - datetime.fromisoformat(ordered[0][0])
        ).days
    except ValueError:
        return None, None, None
    if span_days > 410:
        return None, None, None
    ccy = next(iter(currencies), None)
    return ordered[-1][0], sum(vc[0] for _, vc in ordered), ccy


def _fx_rate(from_ccy, to_ccy):
    """Cached 12h ECB FX rate via Frankfurter for statement currency conversion."""
    f = (from_ccy or "").upper().strip()
    t = (to_ccy or "").upper().strip()
    if not f or not t or f == t:
        return 1.0 if f == t and f else None
    key = (f, t)
    now = time.time()
    cached_fx = _fx_cache.get(key)
    if cached_fx and now - cached_fx[0] < 43200:
        return cached_fx[1]
    try:
        r = requests.get(
            "https://api.frankfurter.app/latest",
            params={"from": f, "to": t},
            timeout=_TIMEOUT,
            headers={"User-Agent": _USER_AGENT},
        )
        r.raise_for_status()
        rate = _safe_float((r.json().get("rates") or {}).get(t))
        if rate and rate > 0:
            _fx_cache[key] = (now, rate)
            return rate
    except Exception:
        pass
    return None


def _fetch_yahoo_statements(symbol):
    """Fetch raw annual + quarterly statement items from /ws/fundamentals-timeseries."""
    now = int(time.time())
    start = now - 3 * 365 * 86400
    url = f"https://query1.finance.yahoo.com/ws/fundamentals-timeseries/v1/finance/timeseries/{symbol}"
    try:
        r = requests.get(
            url,
            params={"type": _TS_TYPES, "period1": start, "period2": now},
            timeout=_TIMEOUT,
            headers={"User-Agent": _USER_AGENT},
        )
        if r.status_code != 200:
            note_error(str(r.status_code))
            return {"error": f"HTTP {r.status_code}"}
        results = (r.json().get("timeseries") or {}).get("result") or []
        series_map = {}
        for item in results:
            types = (item.get("meta") or {}).get("type") or []
            if not types:
                continue
            t = types[0]
            entries = item.get(t) or []
            if entries:
                series_map[t] = entries
        if not series_map:
            return {"error": "missing_coverage"}

        def flow(base_name):
            # Prefer complete TTM sum of 4 consecutive quarters; fall back to latest annual FY.
            q_date, q_val, q_ccy = _ttm_ts_sum(series_map, "quarterly" + base_name)
            if q_val is not None:
                return q_date, q_val, "TTM (4 consecutive quarters)", q_ccy
            a_date, a_val, a_ccy = _latest_ts_value(series_map, "annual" + base_name)
            if a_val is not None:
                return a_date, a_val, "Latest annual fiscal period", a_ccy
            return None, None, None, None

        def point(base_name):
            # Prefer the newer of quarterly and annual balance-sheet snapshots.
            q_date, q_val, q_ccy = _latest_ts_value(series_map, "quarterly" + base_name)
            a_date, a_val, a_ccy = _latest_ts_value(series_map, "annual" + base_name)
            if q_date and (not a_date or q_date >= a_date):
                return q_date, q_val, "Most recent quarter", q_ccy
            if a_date:
                return a_date, a_val, "Latest annual fiscal period", a_ccy
            return None, None, None, None

        ni_d, ni, ni_basis, ni_ccy = flow("NetIncome")
        rev_d, rev, rev_basis, rev_ccy = flow("OperatingRevenue")
        if rev is None:
            rev_d, rev, rev_basis, rev_ccy = flow("TotalRevenue")
        gp_d, gp, gp_basis, gp_ccy = flow("GrossProfit")
        oi_d, oi, oi_basis, oi_ccy = flow("OperatingIncome")
        fcf_d, fcf, fcf_basis, fcf_ccy = flow("FreeCashFlow")
        deps_d, deps, deps_basis, deps_ccy = flow("DilutedEPS")
        beps_d, beps, beps_basis, beps_ccy = flow("BasicEPS")

        eq_d, eq, eq_basis, eq_ccy = point("StockholdersEquity")
        debt_d, debt, debt_basis, debt_ccy = point("TotalDebt")
        cash_d, cash, cash_basis, cash_ccy = point("CashAndCashEquivalents")
        ca_d, ca, ca_basis, ca_ccy = point("CurrentAssets")
        cl_d, cl, cl_basis, cl_ccy = point("CurrentLiabilities")
        ta_d, ta, ta_basis, ta_ccy = point("TotalAssets")
        sh_d, sh, sh_basis, _ = point("OrdinarySharesNumber")

        stmt_ccy = next((c for c in (ni_ccy, rev_ccy, eq_ccy, deps_ccy, beps_ccy, ta_ccy, cash_ccy, debt_ccy) if c), None)

        def meta_entry(obs_date, calc_text, currency_code=None):
            entry = {
                "source": "Calculated from Yahoo financial statements",
                "observation_date": obs_date,
                "observation_kind": "financial_statement",
                "calculation": calc_text,
            }
            if currency_code:
                entry["currency"] = currency_code
            return entry

        out = {"symbol": symbol, "_source": "Yahoo financial statements"}
        if stmt_ccy:
            out["statement_currency"] = stmt_ccy
        sources = {}
        if stmt_ccy:
            sources["statement_currency"] = meta_entry(ni_d or eq_d or rev_d, "Reporting currency of financial statements", stmt_ccy)

        if cash is not None:
            out["total_cash"] = cash
            sources["total_cash"] = meta_entry(cash_d, f"Cash & cash equivalents ({cash_basis})", cash_ccy or stmt_ccy)
        if debt is not None:
            out["total_debt"] = debt
            sources["total_debt"] = meta_entry(debt_d, f"Total debt ({debt_basis})", debt_ccy or stmt_ccy)
        if fcf is not None:
            out["free_cashflow"] = fcf
            sources["free_cashflow"] = meta_entry(fcf_d, f"Free cash flow ({fcf_basis})", fcf_ccy or stmt_ccy)

        if deps is not None:
            out["eps_ttm"] = round(deps, 4)
            sources["eps_ttm"] = meta_entry(deps_d, f"Diluted EPS ({deps_basis})", deps_ccy or stmt_ccy)
        elif beps is not None:
            out["eps_ttm"] = round(beps, 4)
            sources["eps_ttm"] = meta_entry(beps_d, f"Basic EPS ({beps_basis})", beps_ccy or stmt_ccy)
        elif ni is not None and sh is not None and sh > 0:
            out["eps_ttm"] = round(ni / sh, 4)
            sources["eps_ttm"] = meta_entry(ni_d, f"Net income ({ni_basis}) / shares outstanding ({sh_d})", ni_ccy or stmt_ccy)

        if eq is not None and sh is not None and sh > 0:
            out["_book_value_per_share"] = eq / sh
            out["_book_value_date"] = eq_d
            out["_book_value_ccy"] = eq_ccy or stmt_ccy
        # Pure ratios require matching currencies on numerator and denominator.
        if ni is not None and eq is not None and eq > 0 and (not ni_ccy or not eq_ccy or ni_ccy == eq_ccy):
            out["roe"] = round(ni / eq, 4)
            sources["roe"] = meta_entry(ni_d, f"Net income ({ni_basis}) / stockholders' equity ({eq_d})")
        if ni is not None and ta is not None and ta > 0 and (not ni_ccy or not ta_ccy or ni_ccy == ta_ccy):
            out["roa"] = round(ni / ta, 4)
            sources["roa"] = meta_entry(ni_d, f"Net income ({ni_basis}) / total assets ({ta_d})")
        if debt is not None and eq is not None and eq > 0 and (not debt_ccy or not eq_ccy or debt_ccy == eq_ccy):
            out["debt_equity"] = round((debt / eq) * 100.0, 2)
            sources["debt_equity"] = meta_entry(debt_d, f"Total debt / stockholders' equity × 100 ({eq_d})")
        if ca is not None and cl is not None and cl > 0 and (not ca_ccy or not cl_ccy or ca_ccy == cl_ccy):
            out["current_ratio"] = round(ca / cl, 4)
            sources["current_ratio"] = meta_entry(ca_d, f"Current assets / current liabilities ({ca_d})")
        if rev is not None and rev > 0:
            if gp is not None and (not gp_ccy or not rev_ccy or gp_ccy == rev_ccy):
                out["gross_margins"] = round(gp / rev, 4)
                sources["gross_margins"] = meta_entry(gp_d or rev_d, f"Gross profit / revenue ({rev_basis})")
            if oi is not None and (not oi_ccy or not rev_ccy or oi_ccy == rev_ccy):
                out["operating_margins"] = round(oi / rev, 4)
                sources["operating_margins"] = meta_entry(oi_d or rev_d, f"Operating income / revenue ({rev_basis})")
            if ni is not None and (not ni_ccy or not rev_ccy or ni_ccy == rev_ccy):
                out["profit_margins"] = round(ni / rev, 4)
                sources["profit_margins"] = meta_entry(ni_d or rev_d, f"Net income / revenue ({rev_basis})")

        if not sources:
            return {"error": "missing_coverage"}

        if "_book_value_per_share" in out:
            bv_ccy = out.pop("_book_value_ccy")
            out["book_value_per_share"] = round(out.pop("_book_value_per_share"), 4)
            sources["book_value_per_share"] = meta_entry(out.pop("_book_value_date"), f"Stockholders' equity / shares ({eq_basis})", bv_ccy)

        out["_field_sources"] = sources
        out["_observation_date"] = max(m["observation_date"] for m in sources.values() if m.get("observation_date"))
        return out
    except Exception as exc:
        note_error(exc)
        return {"error": str(exc)}


def compute_valuation_from_statements(statements, current_price, quote_currency=None):
    """Derive PE and P/B from statement EPS/BVPS and share price, converting FX when needed."""
    out, sources = {}, {}
    price = _safe_float(current_price)
    if not price or price <= 0 or not isinstance(statements, dict):
        return out, sources
    stmt_fields = (statements.get("data_quality") or {}).get("fields") or {}
    stmt_ccy = (statements.get("statement_currency") or "").upper().strip() or None
    q_ccy = (quote_currency or "").upper().strip() or stmt_ccy

    def convert(val, field_ccy):
        src_ccy = (field_ccy or stmt_ccy or "").upper().strip() or None
        if not src_ccy or not q_ccy or src_ccy == q_ccy:
            return val, None
        rate = _fx_rate(src_ccy, q_ccy)
        if rate is None:
            return None, None
        return val * rate, f"; converted {src_ccy}→{q_ccy} at ECB rate {rate:.4f}"

    eps = _safe_float(statements.get("eps_ttm"))
    if eps is not None and eps > 0:
        eps_meta = stmt_fields.get("eps_ttm") or {}
        conv_eps, fx_note = convert(eps, eps_meta.get("currency"))
        if conv_eps is not None and conv_eps > 0:
            out["pe_ratio"] = round(price / conv_eps, 2)
            sources["pe_ratio"] = {
                "source": "Calculated from Yahoo price and financial statements",
                "observation_date": eps_meta.get("observation_date"),
                "observation_kind": "financial_statement",
                "calculation": f"Share price / EPS ({eps_meta.get('observation_date') or 'latest reported'}){fx_note or ''}",
            }
    bvps = _safe_float(statements.get("book_value_per_share"))
    if bvps is not None and bvps > 0:
        bv_meta = stmt_fields.get("book_value_per_share") or {}
        conv_bvps, fx_note = convert(bvps, bv_meta.get("currency"))
        if conv_bvps is not None and conv_bvps > 0:
            out["price_to_book"] = round(price / conv_bvps, 2)
            sources["price_to_book"] = {
                "source": "Calculated from Yahoo price and financial statements",
                "observation_date": bv_meta.get("observation_date"),
                "observation_kind": "financial_statement",
                "calculation": f"Share price / book value per share ({bv_meta.get('observation_date') or 'latest reported'}){fx_note or ''}",
            }
    return out, sources


# Cached non-propagating sub-provider wrappers.
# Short-circuit before entering market_cache when a provider is unconfigured or inapplicable
# so Supabase is never polluted with empty/not_applicable rows.
_finnhub_quote_cached = cached("finnhub_quote", 900, propagate_errors=False)(_fetch_finnhub_quote)
_finnhub_profile_cached = cached("finnhub_profile", 7 * 86400, propagate_errors=False)(_fetch_finnhub_profile)
_finnhub_metrics_cached = cached("finnhub_metrics", 86400, propagate_errors=False)(_fetch_finnhub_metrics)
_finnhub_recommendation_cached = cached("finnhub_recommendation", 86400, propagate_errors=False)(_fetch_finnhub_recommendation)


def finnhub_quote(symbol):
    if classify_symbol(symbol) != "us" or not _finnhub_key():
        return {}
    return _finnhub_quote_cached(symbol)


def finnhub_profile(symbol):
    if classify_symbol(symbol) != "us" or not _finnhub_key():
        return {}
    return _finnhub_profile_cached(symbol)


def finnhub_metrics(symbol):
    if classify_symbol(symbol) != "us" or not _finnhub_key():
        return {}
    return _finnhub_metrics_cached(symbol)


def finnhub_recommendation(symbol):
    if classify_symbol(symbol) != "us" or not _finnhub_key():
        return {}
    return _finnhub_recommendation_cached(symbol)


yahoo_chart = cached("yahoo_chart", 900, propagate_errors=False)(_fetch_yahoo_chart)
yahoo_search = cached("yahoo_search", 7 * 86400, propagate_errors=False)(_fetch_yahoo_search)
yahoo_statements = cached("yahoo_statements", 86400, propagate_errors=False)(_fetch_yahoo_statements)
