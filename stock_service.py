"""
stock_service.py — yfinance backend with Twelve Data as primary quote source.

Key fixes (2026-04):
  - Twelve Data symbol format fixed: HDFCBANK.NS → HDFCBANK:NSE (Indian stocks)
  - _symbol_currency() infers USD/INR from symbol suffix — fixes US stocks showing ₹
  - get_quote() has 3-tier fallback: Twelve Data → yfinance .info → yfinance .history()
  - yfinance .history() is the most reliable tier — always works even when market is closed
  - ALL yf.Ticker().info calls consolidated via _get_ticker_data() (1 call, not 4)
  - Threading Event locks prevent duplicate concurrent fetches for the same symbol
  - Increased cache TTLs: quote 30s→120s, candles 60s→900s, news 300s→900s
"""

import time
import math
import threading
import os
import requests
from datetime import datetime, timezone
import yfinance as yf
from market_cache import cached, enabled as cache_enabled, note_error

# ── Cache ──────────────────────────────────────────────────────────────────────
_cache: dict = {}
_cache_lock = threading.Lock()
_td_rate_lock = threading.Lock()
_td_call_times: list = []
_TD_MAX_PER_MIN = 6  # Stay comfortably under Twelve Data's 8 credits/min free cap.


def _td_key():
    return os.environ.get("TWELVE_DATA_KEY", "").strip()


def providers_enabled():
    """Decoupled from cache_enabled() so local dev gets Finnhub/Yahoo crumb-free parity."""
    return os.environ.get("MARKET_PROVIDERS_ENABLED", "true").lower() not in {"false", "0", "no"}


def _truncate_words(text, limit=400):
    s = (text or "").strip()
    if len(s) <= limit:
        return s
    cut = s[:limit].rsplit(" ", 1)[0].rstrip(" ,.;:-")
    return (cut or s[:limit].rstrip()) + "…"


def _td_allow_call():
    now = time.time()
    with _td_rate_lock:
        _td_call_times[:] = [t for t in _td_call_times if now - t < 60]
        if len(_td_call_times) >= _TD_MAX_PER_MIN:
            note_error("rate_limited")
            return False
        _td_call_times.append(now)
        return True


def _get(key):
    if cache_enabled():
        return None
    with _cache_lock:
        e = _cache.get(key)
    return e["data"] if e and time.time() - e["ts"] < e["ttl"] else None

def _set(key, data, ttl):
    if cache_enabled():
        return
    with _cache_lock:
        _cache[key] = {"ts": time.time(), "data": data, "ttl": ttl}

def _safe(v, d=2):
    try:
        f = float(v)
        return round(f, d) if math.isfinite(f) else None
    except:
        return None


# ── Symbol helpers ─────────────────────────────────────────────────────────────

def _td_symbol(yf_symbol):
    """
    Convert yfinance symbol format to Twelve Data API format.
    HDFCBANK.NS  →  HDFCBANK:NSE   (Indian NSE stocks)
    TATASTEEL.BO →  TATASTEEL:BSE  (Indian BSE stocks)
    AAPL, MSFT   →  unchanged      (US stocks work as-is)
    """
    if yf_symbol.endswith('.NS'):
        return yf_symbol[:-3] + ':NSE'
    if yf_symbol.endswith('.BO'):
        return yf_symbol[:-3] + ':BSE'
    return yf_symbol


def _symbol_currency(symbol):
    """
    Infer currency from symbol suffix.
    Reliable fallback when yfinance .info doesn't return a currency field —
    which happens when the market is closed or the info dict is sparse.
    Fixes: US stocks (AAPL, MSFT) were showing ₹ instead of $.
    """
    if symbol.endswith('.NS') or symbol.endswith('.BO'):
        return 'INR'
    return 'USD'   # US, global stocks


# ── Twelve Data API ────────────────────────────────────────────────────────────
_TWELVE_DATA_KEY = os.environ.get("TWELVE_DATA_KEY", "")


def _is_indian_symbol(symbol):
    return symbol.endswith('.NS') or symbol.endswith('.BO')


def _twelve_data_quote_raw(symbol):
    """
    Fetch quote from Twelve Data API (free tier: 800 req/day, 8 credits/min).
    Skipped for Indian (.NS/.BO) and crypto symbols because the free tier restricts NSE/BSE.
    """
    api_key = _td_key()
    if not api_key or _is_indian_symbol(symbol):
        return None
    if not _td_allow_call():
        return None
    try:
        td_sym = _td_symbol(symbol)
        url = (
            f"https://api.twelvedata.com/quote"
            f"?symbol={td_sym}&apikey={api_key}"
        )
        r = requests.get(url, timeout=8)
        d = {}
        try:
            d = r.json()
        except Exception:
            pass
        if r.status_code != 200:
            note_error(f"{r.status_code} {d.get('message', '')}".strip())
            return None
        if "code" in d or ("status" in d and d.get("status") == "error"):
            note_error(f"{d.get('code', '')} {d.get('message', '')}".strip())
            return None
        cur  = _safe(d.get("close"))
        prev = _safe(d.get("previous_close"))
        if not cur or cur == 0:
            return None
        chg  = _safe((cur or 0) - (prev or 0))
        chgp = _safe(((chg / prev) * 100) if prev else 0)
        currency = d.get("currency") or _symbol_currency(symbol)
        return {
            "symbol":      symbol,
            "current":     cur,
            "change":      chg,
            "change_pct":  chgp,
            "high":        _safe(d.get("high")),
            "low":         _safe(d.get("low")),
            "open":        _safe(d.get("open")),
            "prev_close":  prev,
            "volume":      int(d.get("volume", 0) or 0),
            "avg_volume":  None,
            "currency":    currency,
            "_source":     "twelvedata",
            "_observation_date": str(d.get("datetime"))[:10] if d.get("datetime") else None,
        }
    except Exception as e:
        note_error(e)
        print(f"  ⚠ Twelve Data quote failed for {symbol}: {type(e).__name__}")
        return None


def _twelve_data_quote(symbol):
    from market_providers import classify_symbol
    if not _td_key() or classify_symbol(symbol) != "us":
        return None
    return _twelve_data_quote_cached(symbol)


# ── Deduplicating yf.Ticker().info fetch ──────────────────────────────────────
# Concurrent requests for the same symbol wait for the first fetch instead of
# all hitting Yahoo Finance simultaneously.
_inflight: dict = {}
_inflight_lock = threading.Lock()


def _get_ticker_data(symbol):
    """
    Fetch yf.Ticker info ONCE and cache for 120 s.
    Used by get_profile(), get_metrics(), get_analyst() so they all share 1 HTTP call.
    """
    cache_key = f"ticker_data:{symbol}"
    cached = _get(cache_key)
    if cached:
        return cached

    with _inflight_lock:
        if symbol in _inflight:
            event = _inflight[symbol]
            is_leader = False
        else:
            event = threading.Event()
            _inflight[symbol] = event
            is_leader = True

    if not is_leader:
        event.wait(timeout=20)
        result = _get(cache_key)
        return result if result else {"info": {}, "error": "timeout waiting for fetch"}

    try:
        t = yf.Ticker(symbol)
        info = t.info or {}
        meaningful = {k: v for k, v in info.items() if k != "trailingPegRatio" and v is not None}
        if not meaningful:
            # Signature of Yahoo quoteSummary failing silently (401 Invalid Crumb / datacenter IP block).
            note_error("permission_denied")
            return {"info": {}, "error": "Yahoo quoteSummary unavailable (401/blocked)"}
        data = {"info": info, "_ticker": symbol}
        _set(cache_key, data, 120)
        return data
    except Exception as e:
        note_error(e)
        return {"info": {}, "error": str(e)}
    finally:
        event.set()
        with _inflight_lock:
            _inflight.pop(symbol, None)


# ── Logo helper ────────────────────────────────────────────────────────────────
KNOWN_DOMAINS = {
    "RELIANCE": "ril.com",        "RELIANCE.NS": "ril.com",
    "TCS":      "tcs.com",        "TCS.NS":      "tcs.com",
    "HDFCBANK": "hdfcbank.com",   "HDFCBANK.NS": "hdfcbank.com",
    "INFY":     "infosys.com",    "INFY.NS":     "infosys.com",
    "ICICIBANK":"icicibank.com",  "ICICIBANK.NS":"icicibank.com",
    "HINDUNILVR":"hul.co.in",     "HINDUNILVR.NS":"hul.co.in",
    "SBIN":     "sbi.co.in",      "SBIN.NS":     "sbi.co.in",
    "BHARTIARTL":"airtel.com",    "BHARTIARTL.NS":"airtel.com",
    "BAJFINANCE":"bajajfinserv.in","BAJFINANCE.NS":"bajajfinserv.in",
    "ASIANPAINT":"asianpaints.com","ASIANPAINT.NS":"asianpaints.com",
    "MARUTI":   "marutisuzuki.com","MARUTI.NS":  "marutisuzuki.com",
    "KOTAKBANK":"kotak.com",      "KOTAKBANK.NS":"kotak.com",
    "LT":       "larsentoubro.com","LT.NS":       "larsentoubro.com",
    "AXISBANK": "axisbank.com",   "AXISBANK.NS": "axisbank.com",
    "TITAN":    "titancompany.in","TITAN.NS":    "titancompany.in",
    "SUNPHARMA":"sunpharma.com",  "SUNPHARMA.NS":"sunpharma.com",
    "WIPRO":    "wipro.com",      "WIPRO.NS":    "wipro.com",
    "HCLTECH":  "hcltech.com",    "HCLTECH.NS":  "hcltech.com",
    "TMPV":     "tatamotors.com", "TMPV.NS":     "tatamotors.com",
    "TMCV":     "tatamotors.com", "TMCV.NS":     "tatamotors.com",
    "LTM":      "ltimindtree.com","LTM.NS":      "ltimindtree.com",
    "ONGC":     "ongcindia.com",  "ONGC.NS":     "ongcindia.com",
    "NTPC":     "ntpc.co.in",     "NTPC.NS":     "ntpc.co.in",
    "POWERGRID":"powergridindia.com","POWERGRID.NS":"powergridindia.com",
    "JSWSTEEL": "jsw.in",         "JSWSTEEL.NS": "jsw.in",
    "ADANIENT": "adani.com",      "ADANIENT.NS": "adani.com",
    "ADANIPORTS":"adaniports.com","ADANIPORTS.NS":"adaniports.com",
    "COALINDIA":"coalindia.in",   "COALINDIA.NS":"coalindia.in",
    "TECHM":    "techmahindra.com","TECHM.NS":   "techmahindra.com",
    "TATASTEEL":"tatasteel.com",  "TATASTEEL.NS":"tatasteel.com",
    "HINDALCO": "hindalco.com",   "HINDALCO.NS": "hindalco.com",
    "CIPLA":    "cipla.com",      "CIPLA.NS":    "cipla.com",
    "DRREDDY":  "drreddys.com",   "DRREDDY.NS":  "drreddys.com",
    "BRITANNIA":"britannia.co.in","BRITANNIA.NS":"britannia.co.in",
    "APOLLOHOSP":"apollohospitals.com","APOLLOHOSP.NS":"apollohospitals.com",
    "SBILIFE":  "sbilife.co.in",  "SBILIFE.NS":  "sbilife.co.in",
    "HEROMOTOCO":"heromotocorp.com","HEROMOTOCO.NS":"heromotocorp.com",
    "BPCL":     "bharatpetroleum.com","BPCL.NS": "bharatpetroleum.com",
    "SUZLON":   "suzlon.com",     "SUZLON.NS":   "suzlon.com",
    "ETERNAL":  "eternal.com",    "ETERNAL.NS":  "eternal.com",
    "PAYTM":    "paytm.com",      "PAYTM.NS":    "paytm.com",
    "NYKAA":    "nykaa.com",      "NYKAA.NS":    "nykaa.com",
    "DLF":      "dlf.in",         "DLF.NS":      "dlf.in",
    "DMART":    "dmartindia.com", "DMART.NS":    "dmartindia.com",
    "IRCTC":    "irctc.co.in",    "IRCTC.NS":    "irctc.co.in",
    "HAL":      "hal-india.co.in","HAL.NS":      "hal-india.co.in",
    "IRFC":     "irfc.nic.in",    "IRFC.NS":     "irfc.nic.in",
    "LUPIN":    "lupin.com",      "LUPIN.NS":    "lupin.com",
    "AUROPHARMA":"aurobindo.com", "AUROPHARMA.NS":"aurobindo.com",
    "HAVELLS":  "havells.com",    "HAVELLS.NS":  "havells.com",
    "VOLTAS":   "voltas.com",     "VOLTAS.NS":   "voltas.com",
    "JUBLFOOD": "jubilantfoodworks.com","JUBLFOOD.NS":"jubilantfoodworks.com",
    "ITC":      "itcportal.com",  "ITC.NS":      "itcportal.com",
    "AAPL":     "apple.com",      "MSFT":        "microsoft.com",
    "GOOGL":    "google.com",     "GOOG":        "google.com",
    "AMZN":     "amazon.com",     "META":        "meta.com",
    "TSLA":     "tesla.com",      "NVDA":        "nvidia.com",
    "NFLX":     "netflix.com",    "AMD":         "amd.com",
    "INTC":     "intel.com",      "JPM":         "jpmorganchase.com",
    "BAC":      "bankofamerica.com", "V":        "visa.com",
    "WMT":      "walmart.com",    "DIS":         "thewaltdisneycompany.com",
}

US_KNOWN_TICKERS = {
    "AAPL", "MSFT", "GOOGL", "GOOG", "AMZN", "META", "TSLA", "NVDA", "NFLX", "AMD",
    "INTC", "QCOM", "AVGO", "TXN", "MU", "AMAT", "LRCX", "KLAC", "JPM", "BAC",
    "V", "MA", "WMT", "DIS", "UBER", "LYFT", "SNAP", "IBM", "ORCL", "CRM",
    "ADBE", "NOW", "PYPL", "SQ", "COIN", "HOOD", "SHOP", "SPOT", "ZM", "DOCU",
    "PLTR", "RBLX", "ABNB", "DASH", "RIVN", "LCID", "F", "GM", "GE", "BA",
    "CAT", "MMM", "XOM", "CVX", "COP", "EOG", "SLB", "PFE", "JNJ", "MRK",
    "ABBV", "LLY", "UNH", "BMY", "AMGN", "GILD", "BIIB", "MRNA", "GS", "MS",
    "C", "WFC", "USB", "PNC", "AXP", "COF", "SCHW", "BLK", "SPGI", "MCO",
    "ICE", "CME", "KO", "PEP", "MCD", "SBUX", "YUM", "CMG", "NKE", "LULU",
    "TGT", "HD", "LOW", "COST", "TJX", "ETSY", "EBAY", "CMCSA", "T", "VZ",
    "TMUS", "LMT", "RTX", "HON", "BKNG", "INTU", "WDAY", "BABA", "JD", "PDD",
    "NIO", "XPEV", "LI", "BIDU", "RACE", "AMC", "GME", "BB", "NOK",
    "SPY", "QQQ", "VTI", "VOO", "IWM", "DIA", "GLD", "SLV", "USO",
    "BRK-B", "BRK-A", "BRK.B", "BRK.A",
}

def _get_logo(symbol, website=None):
    from market_providers import classify_symbol
    clean = symbol.upper().strip()
    if clean.endswith(".BO"):
        parqet_sym = clean.replace(".BO", ".NS")
    elif clean.endswith(".NS"):
        parqet_sym = clean
    elif classify_symbol(clean) == "crypto":
        parqet_sym = clean
    elif clean in US_KNOWN_TICKERS or classify_symbol(clean) == "us" and "-" in clean:
        parqet_sym = clean
    else:
        # Default Indian stock without suffix
        parqet_sym = f"{clean}.NS"

    return f"https://assets.parqet.com/logos/symbol/{parqet_sym}"


# ── Public API ─────────────────────────────────────────────────────────────────

def get_profile(symbol):
    k = f"profile:{symbol}"
    c = _get(k)
    if c:
        return c
    from urllib.parse import urlparse
    import market_providers as mp

    fh = mp.finnhub_profile(symbol) if providers_enabled() and mp.classify_symbol(symbol) == "us" else {}
    ys = mp.yahoo_search(symbol) if providers_enabled() else {}
    yc = mp.yahoo_chart(symbol) if providers_enabled() else {}
    td = _get_ticker_data(symbol)
    info = td.get("info", {})

    def pick_profile(field, *candidates):
        for source_name, value in candidates:
            if isinstance(value, str):
                if value.strip() and value.strip().upper() not in {"N/A", "NONE", "UNKNOWN"}:
                    return value.strip(), source_name
            elif value is not None:
                return value, source_name
        return None, None

    website, web_src = pick_profile("web_url", ("fh", fh.get("web_url")), ("info", info.get("website")))
    website = website or ""
    logo_domain = fh.get("logo_domain")
    if not logo_domain and website:
        try:
            logo_domain = urlparse(website).netloc.replace("www.", "").strip("/")
        except Exception:
            pass
    if not logo_domain:
        clean_key = symbol.upper().replace(".BO", "").replace(".NS", "")
        logo_domain = KNOWN_DOMAINS.get(clean_key) or KNOWN_DOMAINS.get(symbol.upper())

    currency = fh.get("currency") or yc.get("currency") or info.get("currency") or _symbol_currency(symbol)
    default_country = "India" if currency == "INR" else "USA"
    default_exchange = "NSE" if symbol.endswith(".NS") else ("BSE" if symbol.endswith(".BO") else "NASDAQ")

    name, name_src = pick_profile(
        "name",
        ("fh", fh.get("name")),
        ("ys", ys.get("name")),
        ("yc", yc.get("name")),
        ("info", info.get("longName") or info.get("shortName")),
    )
    exchange, ex_src = pick_profile(
        "exchange",
        ("fh", fh.get("exchange")),
        ("ys", ys.get("exchange")),
        ("yc", yc.get("exchange")),
        ("info", info.get("exchange")),
    )
    sector, sec_src = pick_profile(
        "sector",
        ("ys", ys.get("sector")),
        ("info", info.get("sector")),
        ("fh", fh.get("sector")),
    )
    industry, ind_src = pick_profile(
        "industry",
        ("ys", ys.get("industry")),
        ("info", info.get("industry")),
        ("fh", fh.get("industry")),
    )
    country, cty_src = pick_profile("country", ("fh", fh.get("country")), ("info", info.get("country")))
    desc = _truncate_words(info.get("longBusinessSummary"), 400) or None
    employees = info.get("fullTimeEmployees")
    mcap, mcap_src = pick_profile("market_cap", ("fh", fh.get("market_cap")), ("info", info.get("marketCap")))
    logo = info.get("logo_url") or fh.get("logo") or _get_logo(symbol, website)

    data = {
        "symbol":      info.get("symbol", symbol),
        "name":        name or symbol,
        "logo":        logo,
        "logo_domain": logo_domain or "",
        "exchange":    exchange or default_exchange,
        "industry":    industry or "N/A",
        "sector":      sector or "N/A",
        "country":     country or default_country,
        "currency":    currency,
        "web_url":     website,
        "description": desc or "",
        "employees":   employees,
        "market_cap":  mcap,
    }
    quality_map = {
        "fh": fh.get("data_quality", {}).get("fields", {}),
        "ys": ys.get("data_quality", {}).get("fields", {}),
        "yc": yc.get("data_quality", {}).get("fields", {}),
        "info": td.get("data_quality", {}).get("fields", {}),
    }
    field_sources = {}
    info_key_map = {
        "name": "longName" if info.get("longName") else "shortName",
        "exchange": "exchange", "industry": "industry", "sector": "sector",
        "country": "country", "web_url": "website", "description": "longBusinessSummary",
        "employees": "fullTimeEmployees", "market_cap": "marketCap",
    }
    for field, src_key in (
        ("name", name_src), ("exchange", ex_src), ("sector", sec_src),
        ("industry", ind_src), ("country", cty_src), ("web_url", web_src),
        ("market_cap", mcap_src),
    ):
        if src_key:
            q_key = "info." + info_key_map[field] if src_key == "info" else field
            meta = quality_map[src_key].get(q_key)
            if meta:
                field_sources[field] = meta
    if desc and "info.longBusinessSummary" in quality_map["info"]:
        field_sources["description"] = quality_map["info"]["info.longBusinessSummary"]
    if employees and "info.fullTimeEmployees" in quality_map["info"]:
        field_sources["employees"] = quality_map["info"]["info.fullTimeEmployees"]
    data["_field_sources"] = field_sources
    if "error" in td and not name and not sector and not industry:
        data["error"] = td["error"]
    _set(k, data, 86400)
    return data


def get_quote(symbol):
    """
    Multi-tier quote lookup; return unavailable if no usable price is found:
      1. Finnhub /quote (US equities/ETFs, 60 req/min free tier)
      2. Twelve Data /quote (US fallback only; skipped for .NS/.BO)
      3. Yahoo Finance /v8/finance/chart (crumb-free; works on Render for US, .NS/.BO, ETFs, crypto)
      4. yfinance .info (best-effort local enrichment)
      5. yfinance .history() (final fallback)
    """
    k = f"quote:{symbol}"
    c = _get(k)
    if c:
        return c

    import market_providers as mp
    is_us = mp.classify_symbol(symbol) == "us"

    # ── Tier 1: Finnhub (US only, when FINNHUB_API_KEY is configured) ──────────
    if providers_enabled() and is_us:
        fh_q = mp.finnhub_quote(symbol)
        if fh_q and (fh_q.get("current") or 0) > 0 and not fh_q.get("error"):
            fh_q = dict(fh_q)
            fh_fields = dict(fh_q.get("data_quality", {}).get("fields", {}))
            # Finnhub /quote omits share volume; enrich from crumb-free Yahoo chart if available.
            yc = mp.yahoo_chart(symbol)
            if yc and yc.get("volume") is not None:
                fh_q["volume"] = yc["volume"]
                yc_vol = yc.get("data_quality", {}).get("fields", {}).get("volume")
                if yc_vol:
                    fh_fields["volume"] = yc_vol
            fh_q["_field_sources"] = fh_fields
            fh_q["_source"] = "Finnhub"
            _set(k, fh_q, 120)
            return fh_q

    # ── Tier 2: Twelve Data (US fallback only; skipped for .NS/.BO) ────────────
    td_quote = _twelve_data_quote(symbol)
    if td_quote and (td_quote.get("current") or 0) > 0 and not td_quote.get("data_quality", {}).get("last_error"):
        td_quote = dict(td_quote)
        td_quote['_field_sources'] = td_quote.get('data_quality', {}).get('fields', {})
        _set(k, td_quote, 120)
        return td_quote

    # ── Tier 3: Yahoo crumb-free chart v8 (works on Render & locally) ──────────
    if providers_enabled():
        yc = mp.yahoo_chart(symbol)
        if yc and (yc.get("current") or 0) > 0 and not yc.get("error"):
            data = {
                "symbol":     symbol,
                "current":    yc.get("current"),
                "change":     yc.get("change"),
                "change_pct": yc.get("change_pct"),
                "high":       yc.get("high"),
                "low":        yc.get("low"),
                "open":       yc.get("open"),
                "prev_close": yc.get("prev_close"),
                "volume":     yc.get("volume"),
                "avg_volume": None,
                "currency":   yc.get("currency") or _symbol_currency(symbol),
                "_source":    "Yahoo Finance chart",
                "_observation_date": (yc.get("data_quality", {}).get("fields", {}).get("current") or {}).get("observation_date"),
                "_field_sources": dict(yc.get("data_quality", {}).get("fields", {})),
            }
            _set(k, data, 120)
            return data

    # ── Tier 4: yfinance .info (from shared cache — no extra HTTP call) ───────
    try:
        td   = _get_ticker_data(symbol)
        info = td.get("info", {})
        cur  = _safe(info.get("currentPrice") or info.get("regularMarketPrice"))
        prev = _safe(info.get("previousClose") or info.get("regularMarketPreviousClose"))
        if cur and cur > 0:
            chg  = _safe((cur or 0) - (prev or 0))
            chgp = _safe(((chg / prev) * 100) if prev else 0)
            data = {
                "symbol":     symbol,
                "current":    cur,
                "change":     chg,
                "change_pct": chgp,
                "high":       _safe(info.get("dayHigh") or info.get("regularMarketDayHigh")),
                "low":        _safe(info.get("dayLow")  or info.get("regularMarketDayLow")),
                "open":       _safe(info.get("open")    or info.get("regularMarketOpen")),
                "prev_close": prev,
                "volume":     info.get("volume", 0),
                "avg_volume": info.get("averageVolume"),
                "currency":   info.get("currency") or _symbol_currency(symbol),
                "_source":    "yfinance_info",
            }
            raw_quality = td.get('data_quality', {}).get('fields', {})
            base_quality = dict(raw_quality.get('info.currentPrice') or raw_quality.get('info.regularMarketPrice') or {})
            market_time = _safe(info.get('regularMarketTime'), 0)
            if base_quality and market_time and market_time > 0:
                base_quality['observation_date'] = datetime.fromtimestamp(market_time, timezone.utc).date().isoformat()
            if base_quality:
                data['_field_sources'] = {field: base_quality for field in data if field not in {'symbol', 'currency', '_source'}}
            _set(k, data, 120)
            return data
    except Exception:
        pass

    # ── Tier 3: latest usable yfinance history row ────────────────────────────
    try:
        from market_cache import enabled
        if enabled():
            import insights_service
            frame, _ = insights_service.history(symbol)
            hist = frame.copy()
            hist['Close'] = frame['RawClose']
        else:
            hist = yf.Ticker(symbol).history(period='5d')
        if not hist.empty:
            hist = hist.loc[hist['Close'].map(lambda v: (_safe(v, 8) or 0) > 0)].sort_index()
        if not hist.empty and len(hist) >= 1:
            cur  = round(float(hist['Close'].iloc[-1]), 2)
            prev = round(float(hist['Close'].iloc[-2]), 2) if len(hist) >= 2 else cur
            chg  = round(cur - prev, 2)
            chgp = round((chg / prev * 100) if prev else 0, 2)
            vol  = hist['Volume'].iloc[-1]
            data = {
                "symbol":     symbol,
                "current":    cur,
                "change":     chg,
                "change_pct": chgp,
                "high":       _safe(hist['High'].iloc[-1]),
                "low":        _safe(hist['Low'].iloc[-1]),
                "open":       _safe(hist['Open'].iloc[-1]),
                "prev_close": prev,
                "volume":     int(vol) if _safe(vol) is not None else None,
                "avg_volume": None,
                "currency":   _symbol_currency(symbol),
                "_source":    "yfinance_history",
                "_observation_date": str(hist.index[-1].date()),
            }
            _set(k, data, 120)
            return data
    except Exception as e:
        if td_quote and (td_quote.get("current") or 0) > 0:
            return td_quote
        return {"error": str(e)}

    if td_quote and (td_quote.get("current") or 0) > 0:
        return td_quote
    return {"error": f"No price data available for {symbol}"}

def _twelve_data_statistics_raw(symbol):
    """
    Fetch fundamental statistics from Twelve Data API (US fallback only).
    Skips Indian (.NS/.BO) stocks because free tier returns HTTP 403 on NSE/BSE /statistics.
    Reads all nested groups accurately: valuations_metrics, financials, stock_statistics,
    stock_price_summary, and dividends_and_splits.
    """
    api_key = _td_key()
    if not api_key or _is_indian_symbol(symbol):
        return {}
    if not _td_allow_call():
        return {}
    cache_key = f"td_stats:{symbol}"
    cached_val = _get(cache_key)
    if cached_val:
        return cached_val
    try:
        td_sym = _td_symbol(symbol)
        url = (
            f"https://api.twelvedata.com/statistics"
            f"?symbol={td_sym}&apikey={api_key}"
        )
        r = requests.get(url, timeout=12)
        d = {}
        try:
            d = r.json()
        except Exception:
            pass
        if r.status_code != 200:
            note_error(f"{r.status_code} {d.get('message', '')}".strip())
            return {}
        if "code" in d or ("status" in d and d.get("status") == "error"):
            note_error(f"{d.get('code', '')} {d.get('message', '')}".strip())
            return {}

        stats = d.get("statistics", {})
        vm    = stats.get("valuations_metrics", {})
        ss    = stats.get("stock_statistics", {})
        ps    = stats.get("stock_price_summary", {})
        ds    = stats.get("dividends_and_splits", {})
        fi    = stats.get("financials", {})
        inc   = fi.get("income_statement", {})
        bal   = fi.get("balance_sheet", {})
        cf    = fi.get("cash_flow", {})

        def sf(*vals):
            for v in vals:
                res = _safe(v, 6)
                if res is not None:
                    return res
            return None

        result = {
            "market_cap":        sf(vm.get("market_capitalization")),
            "pe_ratio":          sf(vm.get("trailing_pe")),
            "pe_forward":        sf(vm.get("forward_pe")),
            "price_to_book":     sf(vm.get("price_to_book_mrq")),
            "ev_ebitda":         sf(vm.get("enterprise_to_ebitda")),
            "eps_ttm":           sf(inc.get("diluted_eps_ttm"), inc.get("eps_diluted_ttm"), ss.get("diluted_eps_ttm")),
            "beta":              sf(ps.get("beta"), ss.get("beta")),
            "week52_high":       sf(ps.get("fifty_two_week_high"), ss.get("52_week_high")),
            "week52_low":        sf(ps.get("fifty_two_week_low"), ss.get("52_week_low")),
            "current_ratio":     sf(bal.get("current_ratio_mrq"), ss.get("current_ratio_mrq")),
            "debt_equity":       sf(bal.get("total_debt_to_equity_mrq"), ss.get("total_debt_to_equity_mrq")),
            "gross_margins":     sf(fi.get("gross_margin"), ss.get("gross_margin")),
            "profit_margins":    sf(fi.get("profit_margin"), ss.get("profit_margin")),
            "operating_margins": sf(fi.get("operating_margin"), ss.get("operating_margin_ttm")),
            "roe":               sf(fi.get("return_on_equity_ttm"), ss.get("return_on_equity_ttm")),
            "roa":               sf(fi.get("return_on_assets_ttm"), ss.get("return_on_assets_ttm")),
            "dividend_yield":    sf(
                ds.get("forward_annual_dividend_yield"),
                ds.get("trailing_annual_dividend_yield"),
                ss.get("forward_annual_dividend_yield"),
                ss.get("trailing_annual_dividend_yield"),
            ),
            "total_cash":        sf(bal.get("total_cash_mrq"), ss.get("total_cash_mrq")),
            "total_debt":        sf(bal.get("total_debt_mrq"), ss.get("total_debt_mrq")),
            "free_cashflow":     sf(
                cf.get("levered_free_cash_flow_ttm"),
                ss.get("levered_free_cash_flow_ttm"),
            ),
            "_source": "Twelve Data",
        }
        _set(cache_key, result, 3600)
        return result
    except Exception as e:
        note_error(e)
        print(f"  ⚠ Twelve Data statistics failed for {symbol}: {type(e).__name__}")
        return {}


def _twelve_data_statistics(symbol):
    from market_providers import classify_symbol
    if not _td_key() or classify_symbol(symbol) != "us":
        return {}
    return _twelve_data_statistics_cached(symbol)


def get_metrics(symbol):
    """
    Key fundamentals with non-poisoning free-source waterfall:
      1. Finnhub stock/metric (US equities/ETFs, 60 req/min)
      2. Twelve Data /statistics (US fallback only; skipped for .NS/.BO)
      3. Yahoo fundamentals-timeseries (crumb-free; works on Render for Indian & US stocks)
      4. Yahoo chart v8 (52W range & trailing 12M dividends)
      5. yfinance fast_info (market_cap, 52W range)
      6. yfinance .info (best-effort local enrichment)
      7. Calculated ROE from yfinance balance_sheet + financials (fallback)
    """
    k = f"metrics:{symbol}"
    c = _get(k)
    if c:
        return c
    try:
        import market_providers as mp
        is_us = mp.classify_symbol(symbol) == "us"

        fhm = mp.finnhub_metrics(symbol) if providers_enabled() and is_us else {}
        tds = _twelve_data_statistics(symbol)
        yc = mp.yahoo_chart(symbol) if providers_enabled() else {}
        yst = mp.yahoo_statements(symbol) if providers_enabled() else {}

        # Derive PE & P/B from statement EPS/BVPS + latest chart price (converting FX if needed)
        cur_price = (yc or {}).get("current")
        quote_ccy = (yc or {}).get("currency") or _symbol_currency(symbol)
        stmt_val, stmt_val_sources = mp.compute_valuation_from_statements(yst, cur_price, quote_currency=quote_ccy)

        # Lightweight fast_info (uses chart endpoint, works on Render)
        fi_data = {}
        try:
            fi = yf.Ticker(symbol).fast_info
            fi_data = {
                "market_cap":  getattr(fi, "market_cap",  None),
                "week52_high": getattr(fi, "year_high",   None),
                "week52_low":  getattr(fi, "year_low",    None),
            }
        except Exception:
            pass

        # Best-effort yfinance .info (shared cache — isolated from parent errors)
        td   = _get_ticker_data(symbol)
        info = td.get("info", {})

        def first_src(*pairs):
            for src_key, val in pairs:
                r = val if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val) else _safe(val, 6)
                if r is not None:
                    return r, src_key
            return None, None

        # Derive a fractional yield from explicit annual cash dividend and price.
        annual_dividend = _safe(info.get("dividendRate"), 6)
        dividend_price = _safe(info.get("currentPrice") or info.get("regularMarketPrice"), 6)
        derived_yield = annual_dividend / dividend_price if annual_dividend is not None and dividend_price and dividend_price > 0 else None

        field_specs = {
            "pe_ratio":          [("fhm", fhm.get("pe_ratio")), ("tds", tds.get("pe_ratio")), ("info", info.get("trailingPE")), ("stmtv", stmt_val.get("pe_ratio"))],
            "pe_forward":        [("fhm", fhm.get("pe_forward")), ("tds", tds.get("pe_forward")), ("info", info.get("forwardPE"))],
            "eps_ttm":           [("fhm", fhm.get("eps_ttm")), ("tds", tds.get("eps_ttm")), ("info", info.get("trailingEps")), ("yst", yst.get("eps_ttm"))],
            "eps_forward":       [("info", info.get("forwardEps"))],
            "price_to_book":     [("fhm", fhm.get("price_to_book")), ("tds", tds.get("price_to_book")), ("info", info.get("priceToBook")), ("stmtv", stmt_val.get("price_to_book"))],
            "ev_ebitda":         [("fhm", fhm.get("ev_ebitda")), ("tds", tds.get("ev_ebitda")), ("info", info.get("enterpriseToEbitda"))],
            "gross_margins":     [("fhm", fhm.get("gross_margins")), ("tds", tds.get("gross_margins")), ("info", _safe(info.get("grossMargins"), 6)), ("yst", yst.get("gross_margins"))],
            "profit_margins":    [("fhm", fhm.get("profit_margins")), ("tds", tds.get("profit_margins")), ("info", _safe(info.get("profitMargins"), 6)), ("yst", yst.get("profit_margins"))],
            "operating_margins": [("fhm", fhm.get("operating_margins")), ("tds", tds.get("operating_margins")), ("info", _safe(info.get("operatingMargins"), 6)), ("yst", yst.get("operating_margins"))],
            "roe":               [("fhm", fhm.get("roe")), ("tds", tds.get("roe")), ("info", _safe(info.get("returnOnEquity"), 6)), ("yst", yst.get("roe"))],
            "roa":               [("fhm", fhm.get("roa")), ("tds", tds.get("roa")), ("info", _safe(info.get("returnOnAssets"), 6)), ("yst", yst.get("roa"))],
            "beta":              [("fhm", fhm.get("beta")), ("tds", tds.get("beta")), ("info", info.get("beta"))],
            "debt_equity":       [("fhm", fhm.get("debt_equity")), ("tds", tds.get("debt_equity")), ("info", info.get("debtToEquity")), ("yst", yst.get("debt_equity"))],
            "current_ratio":     [("fhm", fhm.get("current_ratio")), ("tds", tds.get("current_ratio")), ("info", info.get("currentRatio")), ("yst", yst.get("current_ratio"))],
            "quick_ratio":       [("fhm", fhm.get("quick_ratio")), ("info", info.get("quickRatio"))],
            "dividend_yield":    [("fhm", fhm.get("dividend_yield")), ("info", derived_yield), ("info", _safe(info.get("trailingAnnualDividendYield"), 6)), ("tds", tds.get("dividend_yield")), ("yc", yc.get("dividend_yield"))],
            "week52_high":       [("fhm", fhm.get("week52_high")), ("tds", tds.get("week52_high")), ("yc", yc.get("week52_high")), ("fi", fi_data.get("week52_high")), ("info", info.get("fiftyTwoWeekHigh"))],
            "week52_low":        [("fhm", fhm.get("week52_low")), ("tds", tds.get("week52_low")), ("yc", yc.get("week52_low")), ("fi", fi_data.get("week52_low")), ("info", info.get("fiftyTwoWeekLow"))],
            "market_cap":        [("fhm", fhm.get("market_cap")), ("tds", tds.get("market_cap")), ("fi", fi_data.get("market_cap")), ("info", info.get("marketCap"))],
            "free_cashflow":     [("tds", tds.get("free_cashflow")), ("info", info.get("freeCashflow")), ("yst", yst.get("free_cashflow"))],
            "total_cash":        [("tds", tds.get("total_cash")), ("info", info.get("totalCash")), ("yst", yst.get("total_cash"))],
            "total_debt":        [("tds", tds.get("total_debt")), ("info", info.get("totalDebt")), ("yst", yst.get("total_debt"))],
        }

        data = {"symbol": symbol}
        chosen = {}
        for field, candidates in field_specs.items():
            val, src_key = first_src(*candidates)
            data[field] = val
            if src_key:
                chosen[field] = src_key

        # Fallback ROE from yfinance balance_sheet + financials if still missing
        roe_period = None
        if data["roe"] is None:
            try:
                t   = yf.Ticker(symbol)
                bs  = t.balance_sheet
                inc = t.financials
                if bs is not None and not bs.empty and inc is not None and not inc.empty:
                    eq_keys = [row_k for row_k in bs.index if "Stockholders" in row_k or "equity" in row_k.lower() or "Equity" in row_k]
                    ni_keys = [row_k for row_k in inc.index if "Net Income" in row_k or "NetIncome" in row_k]
                    if eq_keys and ni_keys:
                        common = bs.columns.intersection(inc.columns)
                        if len(common):
                            period = max(common)
                            equity = float(bs.loc[eq_keys[0], period])
                            net_income = float(inc.loc[ni_keys[0], period])
                            if math.isfinite(equity) and math.isfinite(net_income) and equity != 0:
                                data["roe"] = round(net_income / equity, 4)
                                roe_period = str(period.date())
            except Exception:
                pass

        metric_keys = {
            'market_cap':'marketCap','pe_ratio':'trailingPE','pe_forward':'forwardPE',
            'eps_ttm':'trailingEps','eps_forward':'forwardEps','price_to_book':'priceToBook',
            'ev_ebitda':'enterpriseToEbitda','gross_margins':'grossMargins',
            'profit_margins':'profitMargins','operating_margins':'operatingMargins',
            'roe':'returnOnEquity','roa':'returnOnAssets','beta':'beta',
            'debt_equity':'debtToEquity','current_ratio':'currentRatio','quick_ratio':'quickRatio',
            'dividend_yield':'dividendRate' if derived_yield is not None else 'trailingAnnualDividendYield',
            'free_cashflow':'freeCashflow','total_cash':'totalCash','total_debt':'totalDebt',
        }
        quality_by_src = {
            'fhm': fhm.get('data_quality', {}).get('fields', {}),
            'tds': tds.get('data_quality', {}).get('fields', {}),
            'yst': yst.get('data_quality', {}).get('fields', {}),
            'yc': yc.get('data_quality', {}).get('fields', {}),
            'info': td.get('data_quality', {}).get('fields', {}),
            'stmtv': stmt_val_sources,
        }
        source_labels = {
            'fhm': 'Finnhub', 'tds': 'Twelve Data',
            'yst': 'Calculated from Yahoo financial statements',
            'yc': 'Yahoo Finance chart', 'fi': 'Yahoo Finance',
            'info': 'Yahoo Finance', 'stmtv': 'Calculated from Yahoo price and financial statements',
        }
        field_sources = {}
        for field, src_key in chosen.items():
            meta = {'source': source_labels.get(src_key, 'Provider')}
            q_key = 'info.' + metric_keys.get(field, '') if src_key == 'info' else field
            provenance = quality_by_src.get(src_key, {}).get(q_key)
            if provenance:
                meta.update(provenance)
            field_sources[field] = meta
        if roe_period:
            field_sources['roe'] = {
                'source': 'Calculated from Yahoo financial statements',
                'observation_date': roe_period,
                'observation_kind': 'financial_statement',
                'calculation': 'Net income / ending shareholder equity, matching reporting date',
            }
        data['_field_sources'] = field_sources
        _set(k, data, 3600)
        return data
    except Exception as e:
        return {"error": str(e)}



def _yahoo_recommendations_raw(symbol):
    sb = buy = hold = sell = ssell = 0
    try:
        t = yf.Ticker(symbol)
        rdf = t.recommendations
        if rdf is not None and not rdf.empty:
            for _, row in rdf.tail(10).iterrows():
                g = str(row.get("To Grade", row.get("Action", ""))).lower()
                if "strong buy" in g:                                          sb    += 1
                elif any(x in g for x in ["buy","outperform","overweight"]):   buy   += 1
                elif any(x in g for x in ["hold","neutral","equal"]):          hold  += 1
                elif any(x in g for x in ["strong sell","underperform","underweight"]): ssell += 1
                elif "sell" in g:                                              sell  += 1
    except Exception as exc:
        note_error(exc)
    total = sb + buy + hold + sell + ssell
    if total == 0:
        return {"error": "missing_coverage"}
    return {"strong_buy": sb, "buy": buy, "hold": hold, "sell": sell, "strong_sell": ssell, "total": total, "_source": "Yahoo Finance"}


def get_analyst(symbol):
    """Finnhub recommendations for US equities, with Yahoo .info/recommendations fallback."""
    k = f"analyst:{symbol}"
    c = _get(k)
    if c:
        return c
    try:
        import market_providers as mp
        fhr = mp.finnhub_recommendation(symbol) if providers_enabled() and mp.classify_symbol(symbol) == "us" else {}
        td   = _get_ticker_data(symbol)
        info = td.get("info", {})

        if fhr and fhr.get("total"):
            data = {
                "symbol":        symbol,
                "consensus":     fhr["consensus"],
                "strong_buy":    fhr.get("strong_buy", 0),
                "buy":           fhr.get("buy", 0),
                "hold":          fhr.get("hold", 0),
                "sell":          fhr.get("sell", 0),
                "strong_sell":   fhr.get("strong_sell", 0),
                "total":         fhr.get("total", 0),
                "target_mean":   _safe(info.get("targetMeanPrice")),
                "target_high":   _safe(info.get("targetHighPrice")),
                "target_low":    _safe(info.get("targetLowPrice")),
                "analyst_count": fhr.get("analyst_count") or fhr.get("total", 0),
                "_source":       "Finnhub",
            }
            fh_fields = dict(fhr.get("data_quality", {}).get("fields", {}))
            info_q = td.get("data_quality", {}).get("fields", {})
            for tf, tk in (("target_mean", "targetMeanPrice"), ("target_high", "targetHighPrice"), ("target_low", "targetLowPrice")):
                if data[tf] is not None and "info." + tk in info_q:
                    fh_fields[tf] = info_q["info." + tk]
            data["_field_sources"] = fh_fields
            _set(k, data, 3600)
            return data

        yrec = _yahoo_recommendations(symbol) if cache_enabled() else _yahoo_recommendations_raw(symbol)
        sb = int(yrec.get("strong_buy", 0) or 0)
        buy = int(yrec.get("buy", 0) or 0)
        hold = int(yrec.get("hold", 0) or 0)
        sell = int(yrec.get("sell", 0) or 0)
        ssell = int(yrec.get("strong_sell", 0) or 0)
        total = sb + buy + hold + sell + ssell
        ck        = info.get("recommendationKey", "").lower()
        cm        = {"strong_buy":"Strong Buy","buy":"Buy","hold":"Hold","sell":"Sell","strong_sell":"Strong Sell"}
        consensus = cm.get(ck, "N/A")
        if consensus == "N/A" and total > 0:
            bull = (sb + buy) / total
            bear = (sell + ssell) / total
            consensus = "Strong Buy" if bull >= 0.6 else "Buy" if bull >= 0.4 else "Sell" if bear >= 0.4 else "Hold"

        data = {
            "symbol":        symbol,
            "consensus":     consensus,
            "strong_buy":    sb,
            "buy":           buy,
            "hold":          hold,
            "sell":          sell,
            "strong_sell":   ssell,
            "total":         total,
            "target_mean":   _safe(info.get("targetMeanPrice")),
            "target_high":   _safe(info.get("targetHighPrice")),
            "target_low":    _safe(info.get("targetLowPrice")),
            "analyst_count": info.get("numberOfAnalystOpinions", 0),
        }
        info_quality = td.get('data_quality', {}).get('fields', {})
        mappings = {'consensus':'recommendationKey','analyst_count':'numberOfAnalystOpinions','target_mean':'targetMeanPrice','target_high':'targetHighPrice','target_low':'targetLowPrice'}
        data['_field_sources'] = {field: info_quality['info.'+key] for field,key in mappings.items() if 'info.'+key in info_quality}
        _set(k, data, 3600)
        return data
    except Exception as e:
        return {"error": str(e)}


def _parse_yahoo_news(raw):
    articles = []
    for a in raw[:12]:
        try:
            if "content" in a:
                content  = a["content"]
                headline = content.get("title", "") or a.get("title", "")
                pub      = content.get("provider", {})
                source   = pub.get("displayName", pub.get("name", "")) if isinstance(pub, dict) else str(pub)
                canonical = content.get("canonicalUrl", {})
                url  = canonical.get("url", "") if isinstance(canonical, dict) else content.get("url", "")
                if not url:
                    url = a.get("link", "")
                pub_date = content.get("pubDate", "") or content.get("publishedAt", "")
                if pub_date:
                    try:
                        from datetime import datetime as _dt
                        unix_time = int(_dt.fromisoformat(pub_date.replace("Z", "+00:00")).timestamp())
                    except:
                        unix_time = 0
                else:
                    unix_time = 0
                summary = content.get("summary", "") or content.get("description", "")
            else:
                headline  = a.get("title", "")
                source    = a.get("publisher", "")
                url       = a.get("link", "")
                unix_time = a.get("providerPublishTime", 0)
                summary   = a.get("summary", "")

            if headline:
                articles.append({"headline": headline, "source": source,
                                 "url": url, "datetime": unix_time, "summary": summary})
        except Exception:
            continue

    return articles


def _google_stock_news(symbol):
    """Company-specific RSS search; only dated links from the preceding seven days."""
    import re
    import xml.etree.ElementTree as ET
    from email.utils import parsedate_to_datetime
    names = {'TCS': 'Tata Consultancy Services', 'INFY': 'Infosys',
             'SBIN': 'State Bank of India', 'AAPL': 'Apple',
             'MSFT': 'Microsoft', 'NVDA': 'Nvidia'}
    ticker = symbol.removesuffix('.NS').removesuffix('.BO')
    profile = _get(f'profile:{symbol}') or {}
    info = (_get(f'ticker_data:{symbol}') or {}).get('info', {})
    name = names.get(ticker) or profile.get('name') or info.get('longName') or ticker
    name = re.sub(r'\b(Limited|Ltd\.?|Inc\.?|Corporation|Corp\.?)\b', '', name, flags=re.I).strip(' ,.')
    india = _symbol_currency(symbol) == 'INR'
    response = requests.get('https://news.google.com/rss/search', params={
        'q': f'"{name}" stock when:7d', 'hl': 'en-IN' if india else 'en-US',
        'gl': 'IN' if india else 'US', 'ceid': 'IN:en' if india else 'US:en',
    }, timeout=6, headers={'User-Agent': 'FinAssist/1.0'})
    response.raise_for_status()
    if len(response.content) > 2_000_000:
        raise ValueError('News response exceeds size limit')
    articles = []
    for item in ET.fromstring(response.content).findall('./channel/item'):
        try:
            stamp = int(parsedate_to_datetime(item.findtext('pubDate', '')).timestamp())
            title = item.findtext('title', '').strip()
            url = item.findtext('link', '').strip()
            source = item.findtext('source', '').strip()
            if source and title.endswith(' - '+source):
                title = title[:-len(source)-3]
            aliases = [name, ticker] + ({'TCS': ['Tata Consultancy'], 'SBIN': ['SBI', 'State Bank'], 'AAPL': ['Apple'], 'MSFT': ['Microsoft']}.get(ticker, []))
            relevant = any(re.search(r'(?<![a-z0-9])'+re.escape(alias.lower())+r'(?![a-z0-9])', title.lower()) for alias in aliases if len(alias)>1)
            if title and relevant and url.startswith(('https://', 'http://')) and time.time()-7*86400 <= stamp <= time.time():
                articles.append(dict(headline=title, source=source, url=url, datetime=stamp, summary=''))
        except (ValueError, TypeError, OverflowError):
            continue
    return articles


def get_news(symbol):
    import re
    """Yahoo company news with an independently retrieved RSS fallback."""
    k = f'news:{symbol}'
    cached = _get(k)
    if cached is not None:
        return cached
    failed = False
    try:
        articles = _parse_yahoo_news(yf.Ticker(symbol).get_news(count=12, tab='news') or [])
        articles = [a for a in articles if a['url'].startswith(('https://', 'http://'))
                    and isinstance(a['datetime'], (int, float))
                    and time.time()-7*86400 <= a['datetime'] <= time.time()]
    except Exception:
        articles = []
        failed = True
    provider = 'Yahoo Finance'
    if not articles:
        try:
            articles = _google_stock_news(symbol)
            provider = 'Google News RSS'
            failed = False
        except Exception:
            failed = True
    unique = {}
    for article in articles:
        normalized = re.sub(r'[^a-z0-9]+', ' ', article['headline'].casefold()).strip()
        unique.setdefault(normalized, article)
    articles = sorted(unique.values(), key=lambda a: a['datetime'], reverse=True)[:12]
    status = 'ready' if articles else 'unavailable' if failed else 'empty'
    data = dict(symbol=symbol, articles=articles, count=len(articles), status=status,
                provider=provider, fetched_at=datetime.now(timezone.utc).isoformat())
    if status == 'unavailable':
        note_error('provider_unavailable')
        data['message'] = 'News providers are temporarily unavailable. Please retry shortly.'
    _set(k, data, 900 if articles else 60)
    return data


# ── Candle helpers ─────────────────────────────────────────────────────────────
_TF_INTERVAL = {
    "1D":  "5m",
    "1W":  "15m",
    "1M":  "1h",
    "3M":  "1d",
    "6M":  "1d",
    "1Y":  "1d",
    "5Y":  "1wk",
    "MAX": "1mo",
}

def _tf_dates(tf):
    from datetime import date, timedelta
    today = date.today()
    end   = today + timedelta(days=1)
    delta = {
        "1D":  timedelta(days=2),
        "1W":  timedelta(days=7),
        "1M":  timedelta(days=31),
        "3M":  timedelta(days=92),
        "6M":  timedelta(days=183),
        "1Y":  timedelta(days=366),
        "5Y":  timedelta(days=365*5+2),
        "MAX": None,
    }.get(tf)
    if delta is None:
        return None, None
    return str(today - delta), str(end)


def get_candles(symbol, tf="3M"):
    """
    TTL: intraday (1D/1W) = 300 s, longer timeframes = 900 s.
    Was 60 s for all — massive reduction in Yahoo calls.
    """
    k = f"candle:{symbol}:{tf}"
    c = _get(k)
    if c:
        return c
    try:
        interval = _TF_INTERVAL.get(tf, "1d")
        start, end = _tf_dates(tf)
        ticker = yf.Ticker(symbol)
        if tf == "1D":
            # Fetch 5 calendar days so weekends/long holidays always yield the latest trading session.
            hist = ticker.history(period="5d", interval="5m")
            if not hist.empty:
                hist = hist.dropna(subset=["Open", "High", "Low", "Close"])
                if not hist.empty:
                    import pandas as _pd
                    from market_providers import classify_symbol
                    if classify_symbol(symbol) == "crypto":
                        hist = hist.loc[hist.index >= hist.index[-1] - _pd.Timedelta(hours=24)]
                    else:
                        hist = hist.loc[hist.index.date == hist.index[-1].date()]
        elif tf == "1W":
            hist = ticker.history(period="1mo", interval="15m")
            if not hist.empty:
                hist = hist.dropna(subset=["Open", "High", "Low", "Close"])
                if not hist.empty:
                    import pandas as _pd
                    hist = hist.loc[hist.index >= hist.index[-1] - _pd.Timedelta(days=7)]
        elif tf == "5Y":
            hist = ticker.history(period="5y", interval="1wk")
        elif tf == "MAX":
            hist = ticker.history(period="max", interval="1mo")
        else:
            hist = ticker.history(period="max", interval=interval) if start is None \
                   else ticker.history(start=start, end=end, interval=interval)

        if hist.empty:
            return {"error": "No chart data"}

        # Drop any rows with NaN in core price series
        hist = hist.dropna(subset=["Open", "High", "Low", "Close"])
        if hist.empty:
            return {"error": "No chart data"}

        import math
        candles = []
        for ts, row in hist.iterrows():
            try:
                c = float(row["Close"])
                o = float(row["Open"])
                h = float(row["High"])
                l = float(row["Low"])
                if not all(math.isfinite(v) and v > 0 for v in (c, o, h, l)):
                    continue
                unix = int(ts.timestamp()) if hasattr(ts, "timestamp") else int(ts.value // 1_000_000_000)
                v = row.get("Volume", 0)
                vol = int(v) if math.isfinite(float(v)) else 0
                candles.append({
                    "time":   unix,
                    "open":   round(o, 2),
                    "high":   round(h, 2),
                    "low":    round(l, 2),
                    "close":  round(c, 2),
                    "volume": vol,
                })
            except Exception:
                pass

        data = {"symbol": symbol, "timeframe": tf, "candles": candles, "count": len(candles)}
        candle_ttl = 300 if tf in ("1D", "1W") else 900
        _set(k, data, candle_ttl)
        return data
    except Exception as e:
        return {"error": str(e)}


# ── Dashboard composite ────────────────────────────────────────────────────────
def get_full_dashboard(symbol):
    """Fetch profile, quote, metrics, and analyst sections concurrently."""
    from concurrent.futures import ThreadPoolExecutor
    import contextvars

    tasks = {
        "profile": get_profile,
        "quote": get_quote,
        "metrics": get_metrics,
        "analyst": get_analyst,
    }
    results = {}
    with ThreadPoolExecutor(max_workers=4, thread_name_prefix="si-dash") as pool:
        futures = {
            name: pool.submit(contextvars.copy_context().run, fn, symbol)
            for name, fn in tasks.items()
        }
        for name, fut in futures.items():
            try:
                results[name] = fut.result(timeout=30)
            except Exception as exc:
                results[name] = {"error": str(exc)}
    data = {
        "symbol": symbol,
        **results,
        "fetched_at": datetime.now(timezone.utc).isoformat(),
    }
    data["data_quality"] = {key: data[key].get("data_quality", {}) for key in ("profile", "quote", "metrics", "analyst")}
    return data


# ── Cache utilities ────────────────────────────────────────────────────────────
def clear_cache(symbol=None):
    global _cache
    with _cache_lock:
        if symbol:
            keys = [k for k in _cache if f":{symbol}" in k]
            for k in keys:
                del _cache[k]
            return {"cleared": keys}
        n = len(_cache)
        _cache = {}
        return {"cleared_all": n}


def cache_stats():
    now = time.time()
    with _cache_lock:
        entries = [
            {"key": k, "age_sec": round(now - v["ts"]), "ttl": v["ttl"]}
            for k, v in _cache.items()
        ]
    return {"entries": len(entries), "keys": entries}


_twelve_data_quote_cached = cached('twelve_quote', 900, propagate_errors=False)(_twelve_data_quote_raw)
_get_ticker_data = cached('yahoo_info', propagate_errors=False)(_get_ticker_data)
_twelve_data_statistics_cached = cached('twelve_statistics', propagate_errors=False)(_twelve_data_statistics_raw)
_yahoo_recommendations = cached('yahoo_recommendations', 86400, propagate_errors=False)(_yahoo_recommendations_raw)
get_profile = cached('profile')(get_profile)
get_quote = cached('quote')(get_quote)
get_metrics = cached('metrics')(get_metrics)
get_analyst = cached('analyst')(get_analyst)
get_news = cached('news')(get_news)

_legacy_candles = get_candles

def get_candles(symbol, tf='3M'):
    from market_cache import cache, enabled
    if not enabled():
        return _legacy_candles(symbol, tf)
    def fetch():
        if tf in {'3M','6M','1Y'}:
            from market_metrics import daily_candles
            return daily_candles(symbol, tf)
        data = _legacy_candles(symbol, tf)
        if data.get('candles'):
            data['_observation_date'] = datetime.fromtimestamp(data['candles'][-1]['time'],timezone.utc).date().isoformat()
        return data
    return cache.get(symbol, 'candle_'+tf, fetch, 900)
