from dotenv import load_dotenv
load_dotenv()

from modules.modules import Chatterbot, FDCalculatorBot, SipChatterbot
from flask import Flask, render_template, request, jsonify, send_file, redirect
import yfinance as yf
import requests
import re
import traceback
import os
from market_data import get_market_indices, get_nifty_gainers, get_nifty_losers, get_nifty_volume, get_nifty_turnover

# When deployed to Render (US server), NSE API is geo-blocked — set SKIP_NSE=true
# in Render env vars to bypass it and go directly to yfinance.
_SKIP_NSE = os.environ.get("SKIP_NSE", "false").lower() in ("1", "true", "yes")
_TWELVE_DATA_KEY = os.environ.get("TWELVE_DATA_KEY", "")

import json
import hashlib
import time as _time
from supabase import create_client, Client

# ─── Portfolio DB (Supabase — persistent across restarts & deployments) ────────
_SUPABASE_URL = os.environ.get("SUPABASE_URL", "")
_SUPABASE_KEY = os.environ.get("SUPABASE_KEY", "")

def _supa() -> Client:
    if not _SUPABASE_URL or not _SUPABASE_KEY:
        raise RuntimeError("SUPABASE_URL and SUPABASE_KEY must be set in .env")
    return create_client(_SUPABASE_URL, _SUPABASE_KEY)
app = Flask(__name__)
from json_provider import FiniteJSONProvider
app.json = FiniteJSONProvider(app)
APP_COMMIT = os.environ.get('RENDER_GIT_COMMIT') or os.environ.get('APP_COMMIT', 'local')
app.secret_key = os.environ.get("FLASK_SECRET_KEY", "fallback-dev-key")
if (os.environ.get('FLASK_ENV') == 'production' or os.environ.get('RENDER') == 'true') and app.secret_key == 'fallback-dev-key':
    print("⚠️ WARNING: FLASK_SECRET_KEY is not set in production; using fallback dev key.")
app.config['TEMPLATES_AUTO_RELOAD'] = os.environ.get('FLASK_ENV') != 'production'
app.config['PORTFOLIO_STORAGE'] = os.environ.get('PORTFOLIO_STORAGE', 'supabase').lower()
from local_portfolio import configure as configure_local_portfolio
configure_local_portfolio(app)

@app.route('/health')
def health():
    return 'ok', 200

@app.route('/api/version')
def version():
    response = jsonify(commit=APP_COMMIT)
    response.headers['Cache-Control'] = 'no-store'
    return response

@app.url_defaults
def version_static_assets(endpoint, values):
    if endpoint == 'static':
        values['v'] = APP_COMMIT

@app.route('/favicon.ico')
def favicon():
    return app.send_static_file('favicon.ico')

# ─── Portfolio API Routes ──────────────────────────────────────────────────────
def _validate_portfolio_username(raw):
    username = (raw or '').strip()
    if not isinstance(raw, str) or not re.fullmatch(r'[A-Za-z0-9_\-]{2,30}', username):
        raise ValueError('Username must be 2-30 letters, numbers, _ or -.')
    return username


def _escape_like(value):
    # Escape SQL LIKE wildcards so usernames containing '_' or '%' match literally.
    return value.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')


def _validate_portfolio_holding(h):
    import math
    from insights_service import symbol as validate_symbol
    if not isinstance(h, dict):
        raise ValueError('Invalid holding.')
    sym = validate_symbol(h.get('symbol'))
    qty = float(h.get('qty', 0))
    avg = float(h.get('avg', h.get('avg_price', 0)))
    if not math.isfinite(qty) or not math.isfinite(avg) or not (0 < qty <= 1e12) or not (0 < avg <= 1e12):
        raise ValueError('Quantity and average price must be positive finite values.')
    added_at = int(h.get('added_at') or h.get('addedAt') or _time.time() * 1000)
    if not (0 < added_at < 2**63):
        raise ValueError('Invalid holding timestamp.')
    return sym, qty, avg, added_at


@app.route('/api/portfolio/identify', methods=['POST'])
def portfolio_identify():
    """Register or login a user by username only (no password)."""
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({'error': 'A JSON object is required'}), 400
    try:
        username = _validate_portfolio_username(data.get('username'))
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    try:
        sb = _supa()
        res = sb.table('users').select('*').ilike('username', _escape_like(username)).execute()
        exact = [u for u in (res.data or []) if u.get('username', '').lower() == username.lower()]
        if exact:
            user = exact[0]
        else:
            ts = int(_time.time())
            ins = sb.table('users').insert({'username': username, 'created_at': ts}).execute()
            user = ins.data[0]
        return jsonify({'ok': True, 'username': user['username'], 'created_at': user['created_at']})
    except Exception:
        app.logger.exception('Portfolio identify error')
        return jsonify({'error': 'Portfolio service unavailable'}), 500

@app.route('/api/portfolio/load')
def portfolio_load():
    """Load all holdings for a user."""
    try:
        username = _validate_portfolio_username(request.args.get('username'))
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    try:
        sb = _supa()
        res = sb.table('portfolios').select('username, symbol, qty, avg_price, added_at') \
                .ilike('username', _escape_like(username)).order('added_at').execute()
        holdings = [
            {'symbol': r['symbol'], 'qty': r['qty'], 'avg': r['avg_price'], 'addedAt': r['added_at']}
            for r in (res.data or []) if r.get('username', '').lower() == username.lower()
        ]
        return jsonify({'holdings': holdings})
    except Exception:
        app.logger.exception('Portfolio load error')
        return jsonify({'error': 'Portfolio service unavailable'}), 500

@app.route('/api/portfolio/save', methods=['POST'])
def portfolio_save():
    """Upsert a holding for a user."""
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({'error': 'A JSON object is required'}), 400
    try:
        username = _validate_portfolio_username(data.get('username'))
        symbol, qty, avg, added_at = _validate_portfolio_holding(data)
    except (ValueError, TypeError, OverflowError) as e:
        return jsonify({'error': str(e) or 'Invalid holding data'}), 400
    try:
        sb = _supa()
        sb.table('users').upsert({'username': username, 'created_at': int(_time.time())}, on_conflict='username').execute()
        sb.table('portfolios').upsert({
            'username': username, 'symbol': symbol,
            'qty': qty, 'avg_price': avg, 'added_at': added_at
        }, on_conflict='username,symbol').execute()
        return jsonify({'ok': True})
    except Exception:
        app.logger.exception('Portfolio save error')
        return jsonify({'error': 'Portfolio service unavailable'}), 500

@app.route('/api/portfolio/delete', methods=['POST'])
def portfolio_delete():
    """Remove a holding for a user."""
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({'error': 'A JSON object is required'}), 400
    try:
        from insights_service import symbol as validate_symbol
        username = _validate_portfolio_username(data.get('username'))
        symbol = validate_symbol(data.get('symbol'))
    except (ValueError, TypeError) as e:
        return jsonify({'error': str(e) or 'Invalid delete request'}), 400
    try:
        sb = _supa()
        sb.table('portfolios').delete().ilike('username', _escape_like(username)).eq('symbol', symbol).execute()
        return jsonify({'ok': True})
    except Exception:
        app.logger.exception('Portfolio delete error')
        return jsonify({'error': 'Portfolio service unavailable'}), 500

@app.route('/api/portfolio/sync', methods=['POST'])
def portfolio_sync():
    """Full sync — validate all holdings first, then replace rows for the user."""
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({'error': 'A JSON object is required'}), 400
    try:
        username = _validate_portfolio_username(data.get('username'))
        raw_holdings = data.get('holdings', [])
        if not isinstance(raw_holdings, list) or len(raw_holdings) > 500:
            raise ValueError('Invalid holdings list.')
        validated = [_validate_portfolio_holding(h) for h in raw_holdings]
        if len({sym for sym, *_ in validated}) != len(validated):
            raise ValueError('Duplicate symbols in replacement holdings.')
    except (ValueError, TypeError, OverflowError) as e:
        return jsonify({'error': str(e) or 'Invalid holdings payload'}), 400
    try:
        sb = _supa()
        sb.table('users').upsert({'username': username, 'created_at': int(_time.time())}, on_conflict='username').execute()
        sb.table('portfolios').delete().ilike('username', _escape_like(username)).execute()
        rows = [
            {'username': username, 'symbol': sym, 'qty': qty, 'avg_price': avg, 'added_at': added_at}
            for sym, qty, avg, added_at in validated
        ]
        if rows:
            sb.table('portfolios').insert(rows).execute()
        return jsonify({'ok': True})
    except Exception:
        app.logger.exception('Portfolio sync error')
        return jsonify({'error': 'Portfolio service unavailable'}), 500






@app.route('/api/portfolio/debug')
def portfolio_debug():
    """Debug: show raw Supabase data for a single username in non-production Supabase mode only."""
    if (os.environ.get('FLASK_ENV') == 'production'
            or os.environ.get('RENDER') == 'true'
            or app.config.get('PORTFOLIO_STORAGE') != 'supabase'):
        return jsonify({'error': 'Not found'}), 404
    try:
        username = _validate_portfolio_username(request.args.get('username'))
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    try:
        sb = _supa()
        users = sb.table('users').select('*').ilike('username', _escape_like(username)).execute()
        portfolios = sb.table('portfolios').select('*').ilike('username', _escape_like(username)).execute()
        return jsonify({
            'queried_username': username,
            'users_table': users.data,
            'portfolios': portfolios.data,
        })
    except Exception as e:
        return jsonify({'error': str(e), 'type': type(e).__name__}), 500

from stock_routes import stock_bp
app.register_blueprint(stock_bp)

# Initialize bots
try:
    emi_bot = Chatterbot()
    fd_calculator = FDCalculatorBot()
    sip_bot = SipChatterbot()
    print("✅ All bots initialized successfully!")
except Exception as e:
    print(f"❌ Error initializing bots: {e}")
    traceback.print_exc()

STOCK_TICKERS = {
    "reliance": "RELIANCE.NS", "ril": "RELIANCE.NS",
    "tcs": "TCS.NS",
    "hdfc": "HDFCBANK.NS", "hdfcbank": "HDFCBANK.NS",
    "icici": "ICICIBANK.NS", "icicibank": "ICICIBANK.NS",
    "infosys": "INFY.NS", "infy": "INFY.NS",
    "bharti": "BHARTIARTL.NS", "airtel": "BHARTIARTL.NS",
    "sbi": "SBIN.NS", "sbin": "SBIN.NS",
    "itc": "ITC.NS",
    "hul": "HINDUNILVR.NS", "hindunilvr": "HINDUNILVR.NS",
    "lt": "LT.NS", "larsen": "LT.NS",
    "kotak": "KOTAKBANK.NS", "kotakbank": "KOTAKBANK.NS",
    "axis": "AXISBANK.NS", "axisbank": "AXISBANK.NS",
    "indusind": "INDUSINDBK.NS",
    "bajajfinance": "BAJFINANCE.NS", "bajaj": "BAJFINANCE.NS",
    "bajajfinsv": "BAJAJFINSV.NS",
    "jiofin": "JIOFIN.NS",
    "sriram": "SHRIRAMFIN.NS", "shriramfin": "SHRIRAMFIN.NS",
    "chola": "CHOLAFIN.NS", "cholafin": "CHOLAFIN.NS",
    "muthoot": "MUTHOOTFIN.NS",
    "sbicard": "SBICARD.NS",
    "hdfclife": "HDFCLIFE.NS",
    "sbilife": "SBILIFE.NS",
    "icicipruli": "ICICIPRULI.NS",
    "icicigi": "ICICIGI.NS", "icicilombard": "ICICIGI.NS",
    "pfc": "PFC.NS",
    "rec": "REC.NS",
    "bajajhold": "BAJAJHLDNG.NS",
    "pnb": "PNB.NS",
    "bob": "BANKBARODA.NS", "bankbaroda": "BANKBARODA.NS",
    "canara": "CANBK.NS",
    "aubank": "AUBANK.NS",
    "idfcfirst": "IDFCFIRSTB.NS",
    "hcl": "HCLTECH.NS", "hcltech": "HCLTECH.NS",
    "wipro": "WIPRO.NS",
    "techm": "TECHM.NS", "techmahindra": "TECHM.NS",
    "ltim": "LTM.NS", "ltm": "LTM.NS", "mindtree": "LTM.NS",
    "ofss": "OFSS.NS", "oracle": "OFSS.NS",
    "mphasis": "MPHASIS.NS",
    "persistent": "PERSISTENT.NS",
    "maruti": "MARUTI.NS",
    "tatamotors": "TMPV.NS", "tmpv": "TMPV.NS", "tmcv": "TMCV.NS",
    "mahindra": "M&M.NS", "m&m": "M&M.NS",
    "bajajauto": "BAJAJ-AUTO.NS",
    "eicher": "EICHERMOT.NS", "eichermot": "EICHERMOT.NS",
    "hero": "HEROMOTOCO.NS", "heromotoco": "HEROMOTOCO.NS",
    "tvs": "TVSMOTOR.NS", "tvsmotor": "TVSMOTOR.NS",
    "motherson": "MOTHERSON.NS",
    "bosch": "BOSCHLTD.NS",
    "mrf": "MRF.NS",
    "balkrishna": "BALKRISIND.NS",
    "ongc": "ONGC.NS",
    "ntpc": "NTPC.NS",
    "powergrid": "POWERGRID.NS",
    "coalindia": "COALINDIA.NS",
    "bpcl": "BPCL.NS",
    "ioc": "IOC.NS",
    "gail": "GAIL.NS",
    "tatapower": "TATAPOWER.NS",
    "adanigreen": "ADANIGREEN.NS",
    "adanipower": "ADANIPOWER.NS",
    "nhpc": "NHPC.NS",
    "jswenergy": "JSWENERGY.NS",
    "nestle": "NESTLEIND.NS",
    "britannia": "BRITANNIA.NS",
    "tataconsum": "TATACONSUM.NS",
    "titan": "TITAN.NS",
    "asianpaint": "ASIANPAINT.NS", "asian": "ASIANPAINT.NS",
    "berger": "BERGEPAINT.NS",
    "dabur": "DABUR.NS",
    "godrejcp": "GODREJCP.NS",
    "marico": "MARICO.NS",
    "colgate": "COLPAL.NS", "colpal": "COLPAL.NS",
    "varun": "VBL.NS", "vbl": "VBL.NS",
    "ubl": "UBL.NS",
    "zomato": "ETERNAL.NS", "eternal": "ETERNAL.NS",
    "avenue": "DMART.NS", "dmart": "DMART.NS",
    "trent": "TRENT.NS",
    "havells": "HAVELLS.NS",
    "pidilite": "PIDILITIND.NS",
    "page": "PAGEIND.NS",
    "sunpharma": "SUNPHARMA.NS",
    "cipla": "CIPLA.NS",
    "drreddy": "DRREDDY.NS",
    "divis": "DIVISLAB.NS", "divislab": "DIVISLAB.NS",
    "apollo": "APOLLOHOSP.NS", "apollohosp": "APOLLOHOSP.NS",
    "torrent": "TORNTPHARM.NS",
    "mankind": "MANKIND.NS",
    "zydus": "ZYDUSLIFE.NS",
    "lupin": "LUPIN.NS",
    "max": "MAXHEALTH.NS", "maxhealth": "MAXHEALTH.NS",
    "aurobindo": "AUROPHARMA.NS",
    "tatasteel": "TATASTEEL.NS",
    "jswsteel": "JSWSTEEL.NS",
    "hindalco": "HINDALCO.NS",
    "vedanta": "VEDL.NS", "vedl": "VEDL.NS",
    "jindalsteel": "JINDALSTEL.NS",
    "nmdc": "NMDC.NS",
    "adani": "ADANIENT.NS", "adanient": "ADANIENT.NS",
    "adaniports": "ADANIPORTS.NS",
    "ultratech": "ULTRACEMCO.NS",
    "grasim": "GRASIM.NS",
    "ambuja": "AMBUJACEM.NS",
    "shree": "SHREECEM.NS",
    "acc": "ACC.NS",
    "siemens": "SIEMENS.NS",
    "abb": "ABB.NS",
    "hal": "HAL.NS",
    "bel": "BEL.NS",
    "dlf": "DLF.NS",
    "lodha": "LODHA.NS",
    "godrejprop": "GODREJPROP.NS",
    "irctc": "IRCTC.NS",
    "indigo": "INDIGO.NS",
    "naukri": "NAUKRI.NS",
    "polycab": "POLYCAB.NS",
    "supreme": "SUPREMEIND.NS",
    "srf": "SRF.NS",
    "piind": "PIIND.NS",
    "aapl": "AAPL", "apple": "AAPL",
    "msft": "MSFT", "microsoft": "MSFT",
    "googl": "GOOGL", "google": "GOOGL",
    "amzn": "AMZN", "amazon": "AMZN",
    "tsla": "TSLA", "tesla": "TSLA",
    "meta": "META",
    "nvda": "NVDA", "nvidia": "NVDA",
}

# US symbols that must never get .NS appended
_US_SYMBOLS = {
    'AAPL','MSFT','GOOGL','GOOG','AMZN','META','TSLA','NVDA','NFLX','AMD',
    'INTC','QCOM','AVGO','TXN','MU','AMAT','LRCX','KLAC','JPM','BAC','WFC',
    'GS','MS','C','BLK','V','MA','PYPL','SQ','JNJ','PFE','MRK','ABBV','LLY',
    'BMY','AMGN','GILD','UNH','XOM','CVX','COP','EOG','SLB','WMT','HD','COST',
    'TGT','LOW','DIS','CMCSA','T','VZ','TMUS','GM','F','BA','LMT','RTX','GE',
    'HON','MMM','UBER','LYFT','ABNB','BKNG','COIN','HOOD','SCHW','CRM','NOW',
    'WDAY','ADBE','ORCL','INTU','ACM','AECOM','MTZ','PWR','SPY','QQQ','IWM',
    'VTI','VOO','DIA','GLD','SLV','USO','SPGI','MCO','ICE','CME','RACE','NIO',
    'LI','XPEV','RIVN','BABA','JD','PDD','BIDU','BRK-B','BRK-A','BRK.B','BRK.A',
}

def resolve_ticker(query):
    q = query.lower().strip().lstrip('$')
    upper = query.upper().strip().lstrip('$')

    # 1. Direct match in known ticker map
    if q in STOCK_TICKERS:
        return STOCK_TICKERS[q]

    # 2. Already has exchange suffix — use as-is
    if '.' in upper:
        return upper

    # 3. Hyphenated crypto/FX or US share-class ticker (e.g., BTC-USD, BRK-B)
    if re.fullmatch(r'[A-Z0-9]{2,10}-(USD|INR|EUR|GBP|JPY|USDT|BTC|ETH)', upper) or re.fullmatch(r'[A-Z]{1,5}-[A-Z]', upper):
        return upper

    # 4. Known US symbol — never append .NS
    if upper in _US_SYMBOLS:
        return upper

    # 5. Fuzzy match in known ticker map
    best_match_val = None
    best_match_len = 0
    for key, val in STOCK_TICKERS.items():
        if key in q and len(key) > best_match_len:
            best_match_len = len(key)
            best_match_val = val
    if best_match_val:
        return best_match_val
    for key, val in STOCK_TICKERS.items():
        if q in key:
            return val

    # 6. Unknown symbol — mark for smart resolution in get_stock_full
    return f"__UNKNOWN__{upper}" 

def _clean_ticker(ticker):
    return ticker.lstrip('$').strip()

def get_stock_full(symbol_or_query):
    ticker_symbol = resolve_ticker(symbol_or_query)
    if not ticker_symbol:
        return {"error": f"Stock '{symbol_or_query}' not found. Try: INFY, TCS, RELIANCE, AAPL, MSFT etc."}

    # Unknown symbol: try as US stock first, then fall back to Indian .NS
    if isinstance(ticker_symbol, str) and ticker_symbol.startswith("__UNKNOWN__"):
        raw = ticker_symbol.replace("__UNKNOWN__", "")
        try:
            test = yf.Ticker(raw).history(period='2d')
            if not test.empty and len(test) > 0 and float(test['Close'].iloc[-1]) > 0:
                ticker_symbol = raw
            else:
                ticker_symbol = raw + '.NS'
        except Exception:
            ticker_symbol = raw + '.NS'

    ticker_symbol = _clean_ticker(ticker_symbol)
    symbol = ticker_symbol.replace('.NS', '').replace('.BO', '')
    result = {"symbol": symbol, "ticker": ticker_symbol}

    # ── Step 1: Get today's quote via shared cached provider waterfall ────────
    # Reuses Finnhub / Twelve Data (with _td_symbol) / Yahoo chart v8 / history.
    import stock_service as _ss
    _got_quote = False
    try:
        q = _ss.get_quote(ticker_symbol)
        if q and not q.get('error') and (q.get('current') or 0) > 0:
            result['current']    = float(q['current'])
            result['open']       = float(q['open']) if q.get('open') is not None else result['current']
            result['day_high']   = float(q['high']) if q.get('high') is not None else result['current']
            result['day_low']    = float(q['low']) if q.get('low') is not None else result['current']
            result['prev_close'] = float(q['prev_close']) if q.get('prev_close') is not None else result['open']
            result['change']     = float(q['change']) if q.get('change') is not None else result['current'] - result['prev_close']
            result['change_pct'] = float(q['change_pct']) if q.get('change_pct') is not None else (
                (result['change'] / result['prev_close'] * 100) if result['prev_close'] else 0
            )
            _got_quote = True
    except Exception:
        pass

    # Secondary: NSE direct API (only if not on Render / SKIP_NSE not set)
    if not _got_quote and not _SKIP_NSE and ticker_symbol.endswith(('.NS', '.BO')):
        try:
            headers = {
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
                'Accept': 'application/json',
                'Referer': 'https://www.nseindia.com/'
            }
            session = requests.Session()
            session.get('https://www.nseindia.com', headers=headers, timeout=5)
            r = session.get(
                f"https://www.nseindia.com/api/quote-equity?symbol={symbol}",
                headers=headers, timeout=10
            )
            if r.status_code == 200 and 'priceInfo' in r.json():
                pi = r.json()['priceInfo']
                result['current']    = pi.get('lastPrice', 0)
                result['open']       = pi.get('open', 0)
                result['prev_close'] = pi.get('previousClose', 0)
                result['day_high']   = pi.get('intraDayHighLow', {}).get('max', 0)
                result['day_low']    = pi.get('intraDayHighLow', {}).get('min', 0)
                result['change']     = result['current'] - result['prev_close']
                result['change_pct'] = (result['change'] / result['prev_close'] * 100) if result['prev_close'] else 0
                _got_quote = True
        except Exception:
            pass

    if not _got_quote:
        result['error_today'] = 'No quote data available'

    # ── Step 2: Weekly range (reuse cached daily history when available) ──────
    try:
        from market_cache import enabled as _cache_on
        clean_ticker = _clean_ticker(ticker_symbol)
        if _cache_on():
            import insights_service as _ins
            frame, _ = _ins.history(clean_ticker)
            w = frame.tail(5).copy()
            if 'RawClose' in w:
                w['Close'] = w['RawClose']
            w = w.dropna(subset=['Close'])
        else:
            w = yf.Ticker(clean_ticker).history(period='5d')
        if not w.empty:
            result['week_open']   = float(w['Open'].iloc[0])
            result['week_close']  = float(w['Close'].iloc[-1])
            result['week_high']   = float(w['High'].max())
            result['week_low']    = float(w['Low'].min())
            result['week_change'] = result['week_close'] - result['week_open']
            result['week_pct']    = (result['week_change'] / result['week_open'] * 100) if result['week_open'] else 0
    except Exception as e:
        result['error_weekly'] = str(e)
    return result

def _stock_sym_currency(ticker):
    return '$' if not str(ticker or '').endswith(('.NS', '.BO')) else '₹'

def get_stock_price(query):
    d = get_stock_full(query)
    if 'error' in d:
        return f"❌ {d['error']}"
    s = d.get('symbol','')
    c = _stock_sym_currency(d.get('ticker', s))
    return (f"📊 <strong>{s}</strong><br>"
            f"💰 <strong>Current Price:</strong> {c}{d.get('current',0):.2f}<br>"
            f"📈 <strong>Change:</strong> {d.get('change',0):+.2f} ({d.get('change_pct',0):+.2f}%)<br>"
            f"📉 <strong>Day High:</strong> {c}{d.get('day_high',0):.2f}<br>"
            f"📊 <strong>Day Low:</strong> {c}{d.get('day_low',0):.2f}<br>"
            f"🔓 <strong>Open:</strong> {c}{d.get('open',0):.2f}<br>"
            f"🔒 <strong>Prev Close:</strong> {c}{d.get('prev_close',0):.2f}")

def get_stock_weekly(query):
    d = get_stock_full(query)
    if 'error' in d:
        return f"❌ {d['error']}"
    s = d.get('symbol','')
    c = _stock_sym_currency(d.get('ticker', s))
    return (f"📊 <strong>Weekly - {s}</strong><br><br>"
            f"🔓 <strong>Week Open:</strong> {c}{d.get('week_open',0):.2f}<br>"
            f"🔒 <strong>Week Close:</strong> {c}{d.get('week_close',0):.2f}<br>"
            f"📈 <strong>Week High:</strong> {c}{d.get('week_high',0):.2f}<br>"
            f"📉 <strong>Week Low:</strong> {c}{d.get('week_low',0):.2f}<br>"
            f"💹 <strong>Change:</strong> {d.get('week_change',0):+.2f} ({d.get('week_pct',0):+.2f}%)")

def _is_mobile(request):
    """Detect mobile/tablet devices from User-Agent."""
    ua = request.headers.get('User-Agent', '').lower()
    mobile_keywords = [
        'mobile', 'android', 'iphone', 'ipad', 'ipod', 'blackberry',
        'windows phone', 'tablet', 'silk', 'kindle', 'opera mini',
        'opera mobi', 'webos', 'symbian'
    ]
    return any(kw in ua for kw in mobile_keywords)

@app.route("/")
def index():
    view = request.args.get('view')
    template = 'chat_mobile.html' if view == 'mobile' or (view != 'desktop' and _is_mobile(request)) else 'chat_enhanced.html'
    return render_template(template, portfolio_storage=app.config['PORTFOLIO_STORAGE'])

@app.route("/get_stock", methods=["POST"])
def get_stock_endpoint():
    symbol = request.form.get("symbol", "")
    data = get_stock_full(symbol)
    return jsonify(data)

@app.route("/classic")
def classic():
    return redirect("/")


@app.route("/chat", methods=["POST"])
def chat():
    """Alias for /get — used by the mobile interface."""
    user_input = request.form.get("msg", "")
    return process_user_input(user_input)

_FX_CACHE = {}

@app.route("/currency_convert")
def currency_convert():
    import math
    from_currency = (request.args.get("from") or "USD").upper().strip()
    to_currency   = (request.args.get("to") or "INR").upper().strip()
    if not re.fullmatch(r'[A-Z]{3}', from_currency) or not re.fullmatch(r'[A-Z]{3}', to_currency):
        return jsonify({"error": "Invalid currency code."}), 400
    try:
        amount = float(request.args.get("amount", 1))
    except (TypeError, ValueError):
        return jsonify({"error": "Invalid amount."}), 400
    if not math.isfinite(amount) or amount < 0:
        return jsonify({"error": "Amount must be a non-negative finite number."}), 400
    if from_currency == to_currency:
        return jsonify({"from": from_currency, "to": to_currency, "amount": amount, "rate": 1.0, "converted": round(amount, 4), "date": ""})
    key = (from_currency, to_currency)
    cached_fx = _FX_CACHE.get(key)
    if cached_fx and (_time.time() - cached_fx['ts']) < 3600:
        rate, dt = cached_fx['rate'], cached_fx['date']
    else:
        try:
            r = requests.get(
                "https://api.frankfurter.dev/v1/latest",
                params={"from": from_currency, "to": to_currency},
                timeout=(3, 6),
            )
            if r.status_code == 404:
                return jsonify({"error": "Currency pair not supported."}), 404
            r.raise_for_status()
            data = r.json()
            rate = (data.get("rates") or {}).get(to_currency)
            if rate is None:
                return jsonify({"error": "Rate not found."}), 404
            dt = data.get("date", "")
            _FX_CACHE[key] = {'ts': _time.time(), 'rate': rate, 'date': dt}
        except Exception:
            if cached_fx:
                rate, dt = cached_fx['rate'], cached_fx['date']
            else:
                return jsonify({"error": "Currency service temporarily unavailable."}), 502
    return jsonify({
        "from": from_currency, "to": to_currency, "amount": amount,
        "rate": rate, "converted": round(amount * rate, 4), "date": dt,
    })

@app.route("/get", methods=["POST"])
def get_response():
    try:
        user_input = request.form.get("msg", "").strip()
        if not user_input:
            return "Please type a message.", 200
        result = process_user_input(user_input)
        return result, 200
    except Exception as e:
        traceback.print_exc()
        return f"❌ Server error: {str(e)}", 200

@app.route("/market")
def market():
    import time as _t
    cache = getattr(market, '_cache', None)
    # Cache TTL: 300 s (5 min) — was 60 s. Market indices don't update per-second.
    # Also accept cache with ≥2 indices (Yahoo-only) when NSE is geo-blocked.
    if cache and (_t.time() - cache['ts']) < 300 and len(cache['data'].get('indices', [])) >= 1:
        return jsonify(cache['data'])
    data = get_market_indices()
    if len(data.get('indices', [])) >= 1:
        market._cache = {'ts': _t.time(), 'data': data}
    elif cache:
        # Fetch failed entirely — return last good cache even if stale
        return jsonify(cache['data'])
    return jsonify(data)

@app.route("/top_gainers")
def top_gainers():
    return jsonify(get_nifty_gainers())

@app.route("/top_losers")
def top_losers():
    return jsonify(get_nifty_losers())

@app.route("/top_volume")
def top_volume():
    return jsonify(get_nifty_volume())

@app.route("/top_turnover")
def top_turnover():
    return jsonify(get_nifty_turnover())

@app.route("/currency")
def currency():
    try:
        r = requests.get("https://api.frankfurter.dev/v1/latest?from=INR&to=USD,EUR,GBP,AED,SGD,JPY,CAD,AUD,CHF,CNY", timeout=(3, 7))
        r.raise_for_status()
        data = r.json()
        rates_from_inr = data.get("rates", {})
        currencies = {
            "USD": {"name": "US Dollar",       "symbol": "$",   "flag": "🇺🇸"},
            "EUR": {"name": "Euro",             "symbol": "€",   "flag": "🇪🇺"},
            "GBP": {"name": "British Pound",    "symbol": "£",   "flag": "🇬🇧"},
            "AED": {"name": "UAE Dirham",       "symbol": "د.إ", "flag": "🇦🇪"},
            "SGD": {"name": "Singapore Dollar", "symbol": "S$",  "flag": "🇸🇬"},
            "JPY": {"name": "Japanese Yen",     "symbol": "¥",   "flag": "🇯🇵"},
            "CAD": {"name": "Canadian Dollar",  "symbol": "C$",  "flag": "🇨🇦"},
            "AUD": {"name": "Australian Dollar","symbol": "A$",  "flag": "🇦🇺"},
            "CHF": {"name": "Swiss Franc",      "symbol": "Fr",  "flag": "🇨🇭"},
            "CNY": {"name": "Chinese Yuan",     "symbol": "¥",   "flag": "🇨🇳"},
        }
        result = []
        for code, meta in currencies.items():
            rate = rates_from_inr.get(code)
            if not rate:
                continue
            result.append({
                "code": code, "name": meta["name"], "symbol": meta["symbol"],
                "flag": meta["flag"], "inr_per_unit": round(1/rate, 4),
                "unit_per_inr": round(rate, 6),
            })
        return jsonify({"rates": result, "base": "INR", "date": data.get("date",""), "source": "ECB via Frankfurter"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/metals")
def metals():
    try:
        usd_inr = 84.0
        try:
            fx = requests.get("https://api.frankfurter.dev/v1/latest?from=USD&to=INR", timeout=(3, 6))
            fx.raise_for_status()
            usd_inr = fx.json()["rates"]["INR"]
        except Exception:
            pass
        TROY_OZ_TO_GRAM = 31.1035
        def fetch_metal(ticker_sym, name, unit_label, unit_factor):
            t = yf.Ticker(ticker_sym)
            hist = t.history(period="5d")
            if hist.empty:
                return None
            price_usd_oz  = float(hist["Close"].iloc[-1])
            prev_usd_oz   = float(hist["Close"].iloc[-2]) if len(hist) > 1 else price_usd_oz
            price_inr_unit = (price_usd_oz / TROY_OZ_TO_GRAM) * usd_inr * unit_factor
            prev_inr_unit  = (prev_usd_oz / TROY_OZ_TO_GRAM) * usd_inr * unit_factor
            change = price_inr_unit - prev_inr_unit
            return {
                "name": name, "price_inr": round(price_inr_unit, 2),
                "prev_inr": round(prev_inr_unit, 2), "change": round(change, 2),
                "change_pct": round((change/prev_inr_unit*100) if prev_inr_unit else 0, 4),
                "price_usd_oz": round(price_usd_oz, 2), "unit": unit_label,
            }
        return jsonify({
            "gold": fetch_metal("GC=F", "Gold", "per 10g", 10),
            "silver": fetch_metal("SI=F", "Silver", "per kg", 1000),
            "usd_inr": round(usd_inr, 4), "source": "COMEX Futures (GC=F, SI=F) converted via ECB USD/INR"
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/news")
def news():
    import xml.etree.ElementTree as ET
    import html as html_lib
    from lxml import etree as lxml_etree
    from email.utils import parsedate_to_datetime
    from datetime import datetime, timezone, timedelta
    from concurrent.futures import ThreadPoolExecutor, as_completed
    cached_news = getattr(news, '_cache', None)
    if cached_news and (_time.time() - cached_news['ts']) < 600 and cached_news['data']:
        return jsonify(cached_news['data'])
    # MoneyControl RSS feeds stopped updating in 2016/2024; Financial Express /market/feed/ redirects to HTML.
    FEEDS = [
        ("https://economictimes.indiatimes.com/markets/rssfeeds/1977021501.cms", "Economic Times", "#f97316"),
        ("https://economictimes.indiatimes.com/markets/stocks/rssfeeds/2146842.cms", "Economic Times", "#f97316"),
        ("https://www.livemint.com/rss/markets", "Mint", "#0ea5e9"),
        ("https://www.business-standard.com/rss/markets-106.rss", "Business Standard", "#8b5cf6"),
        ("https://www.thehindubusinessline.com/markets/feeder/default.rss", "BusinessLine", "#10b981"),
        ("https://feeds.feedburner.com/ndtvprofit-latest", "NDTV Profit", "#f59e0b"),
    ]
    REJECT_RE = re.compile(
        r'\b(?:ramadan|eid|bollywood|cricket|ipl|movie|movies|film|films|cinema|box\s+office|trailer|actor|actress|weather|horoscope|celebrity|fashion|covid|vaccine|election)\b',
        re.IGNORECASE,
    )
    FINANCE_RE = re.compile(
        r'\b(?:stock|stocks|share|shares|market|markets|nifty|sensex|bse|nse|rupee|rbi|sebi|ipo|fund|funds|equity|equities|invest|investing|investor|earnings|profit|profits|revenue|quarter|quarterly|budget|economy|economic|gdp|inflation|interest\s+rate|rate\s+cut|rate\s+hike|repo\s+rate|bank|banks|banking|crore|lakh|billion|dividend|gold|silver|crude|forex|bond|yield|tariff|fed)\b',
        re.IGNORECASE,
    )
    hdrs = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36", "Accept": "application/xml, text/xml, */*"}
    cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
    seen, all_articles = set(), []
    def parse_xml_items(content):
        try:
            root = ET.fromstring(content)
            ch = root.find("channel")
            return ch.findall("item") if ch is not None else root.findall("item")
        except ET.ParseError:
            # Recover malformed RSS entities (e.g., stray '&' in Economic Times / Financial Express).
            parser = lxml_etree.XMLParser(recover=True, resolve_entities=False, no_network=True)
            root = lxml_etree.fromstring(content, parser=parser)
            ch = root.find("channel")
            return ch.findall("item") if ch is not None else root.findall("item")
    def fetch_feed(url, src, color):
        res = []
        try:
            r = requests.get(url, headers=hdrs, timeout=(3, 8))
            if r.status_code != 200:
                print(f"  ⚠ RSS {src} HTTP {r.status_code}: {url}")
                return res
            items = parse_xml_items(r.content)
            for item in items:
                title = html_lib.unescape(item.findtext("title","") or "").strip()
                if not title: continue
                if REJECT_RE.search(title): continue
                if not FINANCE_RE.search(title): continue
                pub_str = (item.findtext("pubDate","") or "").strip()
                pub_dt = None
                try:
                    pub_dt = parsedate_to_datetime(pub_str)
                    if pub_dt.tzinfo is None:
                        pub_dt = pub_dt.replace(tzinfo=timezone.utc)
                    if pub_dt < cutoff: continue
                except Exception: pass
                link = (item.findtext("link","#") or "#").strip()
                if not link.startswith("http"):
                    guid = (item.findtext("guid","") or "").strip()
                    if guid.startswith("http"): link = guid
                if not link.startswith(("https://", "http://")):
                    continue
                res.append({"title": title, "source": src, "color": color, "link": link, "published": pub_str, "pub_dt": pub_dt})
        except Exception as exc:
            print(f"  ⚠ RSS {src} failed: {type(exc).__name__}: {url}")
        return res
    with ThreadPoolExecutor(max_workers=6) as ex:
        try:
            for f in as_completed({ex.submit(fetch_feed, u, n, c): None for u,n,c in FEEDS}, timeout=16):
                try: all_articles.extend(f.result())
                except Exception: pass
        except TimeoutError:
            pass
    unique = []
    for a in all_articles:
        k = a["title"].lower()[:60]
        if k not in seen:
            seen.add(k); unique.append(a)
    unique.sort(key=lambda x: x["pub_dt"] if x["pub_dt"] else datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    for a in unique: a.pop("pub_dt", None)
    payload = unique[:50]
    if payload:
        news._cache = {'ts': _time.time(), 'data': payload}
        return jsonify(payload)
    if cached_news and cached_news.get('data'):
        return jsonify(cached_news['data'])
    return jsonify([])

@app.route("/mf_list")
def mf_list():
    import time, threading
    from pathlib import Path
    cache_path = Path(app.instance_path) / "mf_list_cache.json"
    cache = getattr(mf_list, '_cache', None)
    if not cache and cache_path.exists():
        try:
            loaded = json.loads(cache_path.read_text(encoding='utf-8'))
            if loaded.get('data', {}).get('funds'):
                cache = loaded
                mf_list._cache = cache
        except Exception:
            pass
    CATS = [
        ("Liquid","Liquid"),("Overnight","Overnight"),("Ultra Short","Ultra Short Duration"),
        ("Low Duration","Low Duration"),("Short Duration","Short Duration"),("Short Term","Short Duration"),
        ("Medium Duration","Medium Duration"),("Long Duration","Long Duration"),("Dynamic Bond","Dynamic Bond"),
        ("Corporate Bond","Corporate Bond"),("Credit Risk","Credit Risk"),("Gilt","Gilt"),
        ("Floating Rate","Floating Rate"),("Money Market","Money Market"),("Banking and PSU","Banking & PSU"),
        ("Banking & PSU","Banking & PSU"),("Large & Mid Cap","Large & Mid Cap"),("Large and Mid Cap","Large & Mid Cap"),
        ("Large Cap","Large Cap"),("Mid Cap","Mid Cap"),("Midcap","Mid Cap"),("Small Cap","Small Cap"),
        ("Smallcap","Small Cap"),("Multi Cap","Multi Cap"),("Flexi Cap","Flexi Cap"),("Focused","Focused"),
        ("Value","Value / Contra"),("Contra","Value / Contra"),("Dividend Yield","Dividend Yield"),
        ("ELSS","ELSS (Tax Saving)"),("Tax Saver","ELSS (Tax Saving)"),("Infrastructure","Sectoral / Thematic"),
        ("Technology","Sectoral / Thematic"),("Pharma","Sectoral / Thematic"),("Banking","Sectoral / Thematic"),
        ("Nifty","Index Fund"),("Sensex","Index Fund"),("Index","Index Fund"),("ETF","ETF"),
        ("Gold","Gold / Commodities"),("International","International / FOF"),("Overseas","International / FOF"),
        ("Nasdaq","International / FOF"),("Fund of Fund","International / FOF"),("FOF","International / FOF"),
        ("Feeder","International / FOF"),("Balanced Advantage","Hybrid"),("Aggressive Hybrid","Hybrid"),
        ("Conservative Hybrid","Hybrid"),("Hybrid","Hybrid"),("Balanced","Hybrid"),("Arbitrage","Arbitrage"),
        ("Retirement","Retirement"),("Children","Children"),
    ]
    def cat(name):
        n = name.upper()
        for kw, c in CATS:
            if kw.upper() in n: return c
        return "Other"
    def refresh_funds():
        r = requests.get("https://api.mfapi.in/mf", timeout=20)
        r.raise_for_status()
        funds = []
        for f in r.json():
            name = f.get("schemeName","").strip()
            nu = name.upper()
            if "DIRECT" not in nu or "GROWTH" not in nu: continue
            if any(x in nu for x in ["IDCW","DIVIDEND","BONUS","PAYOUT","REINVEST","ANNUAL","MONTHLY","QUARTERLY","WEEKLY"]): continue
            funds.append({"code": f.get("schemeCode"), "name": name, "cat": cat(name)})
        result = {"funds": funds, "total": len(funds)}
        entry = {"ts": time.time(), "data": result}
        mf_list._cache = entry
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(json.dumps(entry), encoding='utf-8')
        except Exception:
            pass
        return result
    if cache and (time.time() - cache['ts']) < 21600:
        return jsonify(cache['data'])
    if cache and cache.get('data', {}).get('funds'):
        # Serve stale fund database immediately and refresh in background.
        if not getattr(mf_list, '_refreshing', False):
            mf_list._refreshing = True
            def bg():
                try:
                    refresh_funds()
                except Exception:
                    pass
                finally:
                    mf_list._refreshing = False
            threading.Thread(target=bg, daemon=True).start()
        return jsonify(cache['data'])
    try:
        return jsonify(refresh_funds())
    except Exception as e:
        if cache: return jsonify(cache['data'])
        return jsonify({"error": str(e)}), 500

@app.route("/mf_search")
def mf_search():
    q = (request.args.get("q") or "").strip().lower()
    if not q:
        return jsonify([])
    cache = getattr(mf_list, '_cache', None)
    if not cache:
        resp = mf_list()
        if isinstance(resp, tuple):
            return jsonify([]), resp[1]
        cache = getattr(mf_list, '_cache', None)
    funds = (cache or {}).get('data', {}).get('funds', [])
    words = q.split()
    matches = [f for f in funds if all(w in f.get('name', '').lower() for w in words)]
    return jsonify(matches[:30])

@app.route("/mf_detail/<int:scheme_code>")
def mf_detail(scheme_code):
    try:
        r = requests.get(f"https://api.mfapi.in/mf/{scheme_code}", timeout=(3, 6))
        if r.status_code == 404:
            return jsonify({"error": "Mutual fund scheme not found."}), 404
        r.raise_for_status()
        data = r.json()
        meta = data.get("meta", {})
        nav_data = data.get("data", [])
        if not nav_data:
            return jsonify({"error": "No NAV data found."}), 404
        def nav_on_date(days_ago):
            from datetime import datetime, timedelta
            target = datetime.now() - timedelta(days=days_ago)
            for entry in reversed(nav_data):
                try:
                    if datetime.strptime(entry["date"], "%d-%m-%Y") >= target:
                        return float(entry["nav"])
                except Exception:
                    pass
            return None
        latest_nav = float(nav_data[0]["nav"])
        def calc_return(days):
            old = nav_on_date(days)
            return round(((latest_nav - old) / old) * 100, 2) if old and old > 0 else None
        return jsonify({
            "schemeCode": scheme_code, "schemeName": meta.get("scheme_name",""),
            "fundHouse": meta.get("fund_house",""), "schemeType": meta.get("scheme_type",""),
            "schemeCategory": meta.get("scheme_category",""), "latestNAV": latest_nav,
            "navDate": nav_data[0]["date"], "return_1y": calc_return(365),
            "return_3y": calc_return(1095), "return_5y": calc_return(1825),
        })
    except requests.Timeout:
        return jsonify({"error": "Mutual fund provider timed out. Please retry."}), 504
    except Exception:
        return jsonify({"error": "Could not fetch mutual fund details right now."}), 502

# ── Deep Learning Forecasting & Academic Benchmark API ────────────────────────
from engine import get_forecast_for_symbol, get_benchmark_results, simulate_forecast_whatif

@app.route('/api/forecast/<path:symbol>')
def api_forecast(symbol):
    """Returns an artifact-backed daily forecast and input-removal sensitivity."""
    try:
        resolved = resolve_ticker(symbol)
        if isinstance(resolved, str) and resolved.startswith("__UNKNOWN__"):
            resolved = resolved.replace("__UNKNOWN__", "")
        forecast_data = get_forecast_for_symbol(resolved)
        return jsonify(forecast_data)
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route('/api/forecast/benchmark')
def api_forecast_benchmark():
    """Returns empirical academic ablation benchmark metrics for faculty review."""
    try:
        return jsonify(get_benchmark_results())
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route('/api/forecast/simulate', methods=['POST'])
def api_forecast_simulate():
    """Executes real-time What-If sensitivity simulation modulating sentiment & time decay."""
    try:
        data = request.get_json(silent=True) or {}
        symbol = data.get('symbol', 'RELIANCE')
        polarity = float(data.get('polarity', 0.0))
        age_hours = float(data.get('age_hours', 2.0))

        resolved = resolve_ticker(symbol)
        if isinstance(resolved, str) and resolved.startswith("__UNKNOWN__"):
            resolved = resolved.replace("__UNKNOWN__", "")

        result = simulate_forecast_whatif(resolved, simulated_polarity=polarity, headline_age_hours=age_hours)
        return jsonify(result)
    except Exception as e:
        return jsonify({"error": str(e)}), 500

# ── Academic Deliverables Direct Download Endpoints ────────────────────────────
@app.route('/download/paper')
def download_paper():
    return jsonify({"status":"retired","error":"Legacy academic artifact withdrawn: unsupported experimental claims. See research documentation."}), 410


@app.route('/download/rebuttal')
def download_rebuttal():
    return jsonify({"status":"retired","error":"Legacy academic artifact withdrawn: unsupported experimental claims. See research documentation."}), 410


@app.route('/download/presentation')
def download_presentation():
    return jsonify({"status":"retired","error":"Legacy academic artifact withdrawn: unsupported experimental claims. See research documentation."}), 410


# ── Groq AI Integration ───────────────────────────────────────────────────────
import re as _re
from groq import Groq as GroqClient

_GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "")
# Groq retired llama-3.1-8b-instant on 2026-08-16.  GPT-OSS 20B is the
# documented replacement and is available within Groq's free-plan limits.
# Keep the model configurable so a future Groq retirement only needs an env
# var update instead of a code change.
_GROQ_MODEL = os.environ.get("GROQ_MODEL", "openai/gpt-oss-20b").strip() or "openai/gpt-oss-20b"
_groq_client = None

GROQ_SYSTEM_PROMPT = (
    "You are FinAssist, a financial education assistant. Cite only supplied observed data and recorded research results. "
    "Respect unavailable/out_of_scope statuses. Model probabilities are uncalibrated, not confidence or guarantees. "
    "News-removal sensitivity is not causal attribution. Do not claim architectural novelty, benchmark improvements, "
    "or trading performance without evidence. Format using <br> and <strong>; be concise."
)



def _get_groq_client():
    global _groq_client
    if _groq_client is None:
        if not _GROQ_API_KEY:
            raise RuntimeError("GROQ_API_KEY not set in .env file.")
        _groq_client = GroqClient(api_key=_GROQ_API_KEY)
    return _groq_client


def _md_to_html(text):
    import html as _html
    text = _html.escape(text or "")
    text = _re.sub(r'\*\*(.+?)\*\*', r'<strong>\1</strong>', text)
    text = _re.sub(r'__(.+?)__', r'<strong>\1</strong>', text)
    text = _re.sub(r'\*(.+?)\*', r'<em>\1</em>', text)
    text = _re.sub(r'#{1,3}\s*(.+)', r'<strong>\1</strong>', text)
    text = text.replace('\n', '<br>')
    text = text.replace('`', '')
    return text.strip()


def _ask_groq(prompt):
    try:
        client = _get_groq_client()
        chat = client.chat.completions.create(
            model=_GROQ_MODEL,
            messages=[
                {"role": "system", "content": GROQ_SYSTEM_PROMPT},
                {"role": "user",   "content": prompt},
            ],
            max_tokens=1536,
            temperature=0.7,
        )
        raw = (chat.choices[0].message.content or "").strip()
        if not raw:
            return "Sorry, the AI returned an empty response. Please rephrase or try again."
        return _md_to_html(raw)
    except Exception as e:
        err = str(e)
        print(f"⚠️ Groq error: {err}")
        if "429" in err or "rate_limit" in err.lower():
            return "⚠️ <strong>Groq rate limit reached.</strong><br>Please wait a moment and try again."
        if "401" in err or "invalid_api_key" in err.lower() or "GROQ_API_KEY not set" in err:
            return "❌ <strong>Invalid or missing Groq API key.</strong><br>Check your <code>.env</code> file."
        return "❌ AI service temporarily unavailable. Please try again."


def _stock_context_for_ai(query):
    try:
        d = get_stock_full(query)
        if 'error' not in d and d.get('current'):
            s = d.get('symbol', '')
            ticker = d.get('ticker', s)
            is_us = not ticker.endswith('.NS') and not ticker.endswith('.BO')
            cur = '$' if is_us else 'Rs.'
            ctx = (
                "[Live data for " + s + " (" + ('US' if is_us else 'NSE India') + ")] "
                "Price: " + cur + str(round(d.get('current',0),2)) + ", "
                "Change: " + str(round(d.get('change',0),2)) + " (" + str(round(d.get('change_pct',0),2)) + "%), "
                "Open: " + cur + str(round(d.get('open',0),2)) + ", "
                "High: " + cur + str(round(d.get('day_high',0),2)) + ", "
                "Low: " + cur + str(round(d.get('day_low',0),2)) + ", "
                "Prev Close: " + cur + str(round(d.get('prev_close',0),2))
            )
            if d.get('week_close'):
                ctx += (
                    ", Week High: " + cur + str(round(d.get('week_high',0),2)) +
                    ", Week Low: " + cur + str(round(d.get('week_low',0),2)) +
                    ", Week Change: " + str(round(d.get('week_pct',0),2)) + "%"
                )
            return ctx
    except Exception:
        pass
    return ""


def _forecast_context_for_ai(query):
    for name, symbol in sorted(STOCK_TICKERS.items(), key=lambda pair: -len(pair[0])):
        if name in query.lower():
            return "Observed research service output (respect status and probability limitations): " + json.dumps(get_forecast_for_symbol(symbol))
    return "Forecast unavailable: please specify a supported stock."


def process_user_input(user_input):
    if request.form.get('insight_kind'):
        import insights_service
        try:
            return insights_service.chat_request(request.form)
        except (ValueError, TypeError, OverflowError):
            return 'Please check the stock insight inputs and try again.'
    print(f"🔥 User Input: {user_input}")
    try:
        u = user_input.lower().strip()
        forecast_ctx = ""
        stock_ctx = ""

        # Check for predictive/forecast intent
        is_forecast_query = (
            any(w in u for w in [
                'predict', 'forecast', 'outlook', 'trend', 'future', 'projection',
                'should i buy', 'should i sell', 'target', 'bullish or bearish',
                'will it go up', 'will it fall', 'go up', 'go down', 'prediction',
                'xai', 'research model', 'next week', 'next month',
            ])
            or bool(_re.search(r'\bwill\b.*\b(?:rise|fall|drop|gain|rally|crash|go up|go down)\b', u))
        )

        # Deterministic calculator routing so chat matches calculator pages to the exact rupee.
        if _re.search(r'\d', u):
            if _re.search(r'\bemi\b|\bloan\b', u) and ('%' in u or 'percent' in u):
                reply = emi_bot.respond(user_input)
                if reply and not reply.startswith("I'm sorry"):
                    return reply
            if _re.search(r'\bsip\b|systematic investment', u) and ('%' in u or 'percent' in u or 'at ' in u):
                reply = sip_bot.respond(user_input)
                if reply and not reply.startswith("❌ Missing"):
                    return reply
            if _re.search(r'\bfd\b|fixed deposit', u) and ('%' in u or 'percent' in u):
                reply = fd_calculator.respond(user_input)
                if reply and not reply.startswith("I'm sorry"):
                    return reply

        # Check for model architecture / academic novelty inquiries
        is_architecture_query = any(w in u for w in [
            'how do you predict', 'what model', 'base paper', 'architecture', 'novelty',
            'bilstm', 'finbert', 'cross-modal', 'ablation', 'how does prediction work',
            'research paper', 'unique about finassist'
        ])

        if is_architecture_query:
            return ("<strong>FinAssist Stock Insights</strong><br>"
                    "Portfolio Fit measures how an additional purchase changes concentration, sector exposure and historical risk. "
                    "Unusual Movement compares a completed stock session with the wider market using a causal rolling regression and robust statistics. "
                    "Historical Experience translates actual rolling investment outcomes into money.<br>"
                    "These are explainable statistical analyses, not stock-price predictions or a newly invented financial algorithm. "
                    "Open Stock Information and use Ask FinAssist to explain for the same calculated facts shown in the card.")

        has_stock_keyword = (
            any(w in u for w in ['price', 'stock', 'share', 'weekly', 'week',
                                  'today', 'current price', 'nse', 'bse', 'nasdaq', 'nyse'])
            or any(s in u for s in STOCK_TICKERS)
        )

        if is_forecast_query and has_stock_keyword:
            return ("FinAssist's Stock Insight card explains portfolio impact, unusual completed-session movements and historical outcomes. "
                    "It does not forecast future prices or issue buy/sell recommendations. Open Stock Information to explore a stock.")

        if forecast_ctx:
            prompt = (
                forecast_ctx + "\n\n"
                "User question: " + user_input + "\n"
                "Present only the supplied status, horizon, uncalibrated probabilities and input-removal sensitivity. Never describe sensitivity as causal attribution."
            )
        elif has_stock_keyword:
            stock_ctx = _stock_context_for_ai(user_input)
            if stock_ctx:
                prompt = (
                    "LIVE MARKET DATA (fetched right now): " + stock_ctx + "\n\n"
                    "User question: " + user_input + "\n"
                    "Present data in a clear structured format. Use $ for US stocks, Rs. for Indian stocks."
                )
            else:
                prompt = user_input
        else:
            prompt = user_input

        return _ask_groq(prompt)
    except Exception as e:
        error_msg = f"❌ Error: {str(e)}"
        print(f"🚨 {error_msg}")
        traceback.print_exc()
        return error_msg

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    host = os.environ.get("HOST", "127.0.0.1")
    print(f"\n🚀 FinAssist running on http://{host}:{port}/\n")
    try:
        app.run(host=host, debug=False, port=port)
    except OSError as e:
        if ("Address already in use" in str(e) or getattr(e, 'errno', None) == 48) and port == 5000:
            print("\n⚠️ Port 5000 is in use. Switching to port 5001 -> http://127.0.0.1:5001/\n")
            app.run(host=host, debug=False, port=5001)
        else:
            raise
