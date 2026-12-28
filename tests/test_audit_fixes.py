"""Regression tests for Phase 2 local & live audit gap fixes (offline)."""
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pandas as pd
import pytest

import app as app_mod
import market_data
import stock_service


def _fake_supa(initial_users=None, initial_portfolios=None):
    """Minimal in-memory stand-in for Supabase table builder."""
    state = {
        'users': list(initial_users or []),
        'portfolios': list(initial_portfolios or []),
        'deleted': [],
        'ilike_patterns': [],
    }

    class Query:
        def __init__(self, table):
            self.table = table
            self.op = 'select'
            self.payload = None
            self.filters = []

        def select(self, *_a, **_kw):
            self.op = 'select'
            return self

        def insert(self, payload):
            self.op = 'insert'
            self.payload = payload
            return self

        def upsert(self, payload, **_kw):
            self.op = 'upsert'
            self.payload = payload
            return self

        def delete(self):
            self.op = 'delete'
            return self

        def ilike(self, col, pattern):
            state['ilike_patterns'].append((self.table, col, pattern))
            self.filters.append(('ilike', col, pattern))
            return self

        def eq(self, col, val):
            self.filters.append(('eq', col, val))
            return self

        def order(self, *_a, **_kw):
            return self

        def _matches(self, row):
            for kind, col, val in self.filters:
                rv = str(row.get(col, ''))
                if kind == 'eq' and rv != str(val):
                    return False
                if kind == 'ilike':
                    # Literal SQL LIKE match with '\' escape
                    import re
                    pat, i = '^', 0
                    while i < len(val):
                        ch = val[i]
                        if ch == '\\' and i + 1 < len(val):
                            pat += re.escape(val[i + 1])
                            i += 2
                        elif ch == '%':
                            pat += '.*'
                            i += 1
                        elif ch == '_':
                            pat += '.'
                            i += 1
                        else:
                            pat += re.escape(ch)
                            i += 1
                    pat += '$'
                    if not re.match(pat, rv, re.IGNORECASE):
                        return False
            return True

        def execute(self):
            rows = state[self.table]
            if self.op == 'select':
                return SimpleNamespace(data=[dict(r) for r in rows if self._matches(r)])
            if self.op == 'insert':
                items = self.payload if isinstance(self.payload, list) else [self.payload]
                rows.extend(dict(it) for it in items)
                return SimpleNamespace(data=[dict(it) for it in items])
            if self.op == 'upsert':
                rows.append(dict(self.payload))
                return SimpleNamespace(data=[dict(self.payload)])
            if self.op == 'delete':
                kept = []
                for r in rows:
                    if self._matches(r):
                        state['deleted'].append(dict(r))
                    else:
                        kept.append(r)
                state[self.table] = kept
                return SimpleNamespace(data=[])
            return SimpleNamespace(data=[])

    class Client:
        def table(self, name):
            return Query(name)

    return Client(), state


def test_portfolio_rejects_wildcards_and_escapes_underscore(monkeypatch):
    sb, state = _fake_supa(
        initial_portfolios=[
            {'username': 'Bilal_2012', 'symbol': 'TCS.NS', 'qty': 2, 'avg_price': 3500.0, 'added_at': 1000},
            {'username': 'BilalX2012', 'symbol': 'INFY.NS', 'qty': 5, 'avg_price': 1500.0, 'added_at': 1001},
        ]
    )
    monkeypatch.setattr(app_mod, '_supa', lambda: sb)
    client = app_mod.app.test_client()

    # Percent wildcard rejected
    assert client.get('/api/portfolio/load?username=%25').status_code == 400
    assert client.post('/api/portfolio/delete', json={'username': 'a%', 'symbol': 'TCS.NS'}).status_code == 400
    assert client.post('/api/portfolio/sync', json={'username': 'bad user', 'holdings': []}).status_code == 400

    # Underscore username matches only Bilal_2012, not BilalX2012
    resp = client.get('/api/portfolio/load?username=Bilal_2012')
    assert resp.status_code == 200
    assert [h['symbol'] for h in resp.json['holdings']] == ['TCS.NS']
    assert ('portfolios', 'username', r'Bilal\_2012') in state['ilike_patterns']


def test_portfolio_validates_holdings_and_sync_before_delete(monkeypatch):
    sb, state = _fake_supa(
        initial_portfolios=[
            {'username': 'alice', 'symbol': 'RELIANCE.NS', 'qty': 3, 'avg_price': 1200.0, 'added_at': 1000},
        ]
    )
    monkeypatch.setattr(app_mod, '_supa', lambda: sb)
    client = app_mod.app.test_client()

    assert client.post('/api/portfolio/save', json={'username': 'alice', 'symbol': 'TCS.NS', 'qty': -1, 'avg': 100}).status_code == 400
    assert client.post('/api/portfolio/save', json={'username': 'alice', 'symbol': 'TCS.NS', 'qty': 1, 'avg': float('nan')}).status_code == 400

    # Invalid replacement row must fail BEFORE deleting existing alice rows
    resp = client.post('/api/portfolio/sync', json={
        'username': 'alice',
        'holdings': [
            {'symbol': 'TCS.NS', 'qty': 1, 'avg': 3500},
            {'symbol': 'INFY.NS', 'qty': -5, 'avg': 1500},
        ],
    })
    assert resp.status_code == 400
    assert len(state['deleted']) == 0
    assert [r['symbol'] for r in state['portfolios']] == ['RELIANCE.NS']


def test_debug_and_cache_endpoints_gated(monkeypatch):
    client = app_mod.app.test_client()

    # Portfolio debug disabled in sqlite mode even outside prod
    monkeypatch.setenv('FLASK_ENV', 'development')
    monkeypatch.delenv('RENDER', raising=False)
    monkeypatch.setitem(app_mod.app.config, 'PORTFOLIO_STORAGE', 'sqlite')
    assert client.get('/api/portfolio/debug?username=alice').status_code == 404

    # Stock Insights cache endpoints disabled in production
    monkeypatch.setenv('FLASK_ENV', 'production')
    assert client.get('/si/cache/stats').status_code == 404
    assert client.get('/si/cache/clear').status_code == 404


def test_currency_convert_uses_frankfurter_dev_and_hides_upstream_urls(monkeypatch):
    client = app_mod.app.test_client()
    monkeypatch.setattr(app_mod, '_FX_CACHE', {})
    assert client.get('/currency_convert?from=123&to=INR&amount=1').status_code == 400
    assert client.get('/currency_convert?from=USD&to=INR&amount=-5').status_code == 400

    seen_urls = []

    def boom(url, **_kw):
        seen_urls.append(url)
        raise RuntimeError(f'Secret upstream failure at {url}')

    monkeypatch.setattr(app_mod.requests, 'get', boom)
    resp = client.get('/currency_convert?from=USD&to=INR&amount=1')
    assert resp.status_code == 502
    assert seen_urls == ['https://api.frankfurter.dev/v1/latest']
    assert 'frankfurter' not in resp.get_data(as_text=True).lower()


def test_mf_detail_and_mf_search_clean_errors(monkeypatch):
    client = app_mod.app.test_client()
    monkeypatch.setattr(app_mod.mf_list, '_cache', {'data': {'funds': [
        {'code': 122639, 'name': "Parag Parikh Flexi Cap Fund Direct Growth", 'cat': 'Flexi Cap'},
        {'code': 120503, 'name': "Axis ELSS Tax Saver Direct Growth", 'cat': 'ELSS'},
    ], 'total': 2}, 'ts': time.time()}, raising=False)

    search = client.get('/mf_search?q=parag')
    assert search.status_code == 200
    assert len(search.json) == 1
    assert search.json[0]['code'] == 122639

    def fail_timeout(*_a, **_kw):
        raise TimeoutError('Connection to api.mfapi.in timed out after 3s')

    monkeypatch.setattr(app_mod.requests, 'get', fail_timeout)
    resp = client.get('/mf_detail/122639')
    assert resp.status_code == 502
    assert 'mfapi.in' not in resp.get_data(as_text=True).lower()


def test_news_recovers_malformed_xml_and_filters_entertainment(monkeypatch):
    from datetime import datetime, timezone
    pub = datetime.now(timezone.utc).strftime('%a, %d %b %Y %H:%M:%S +0000')
    malformed_rss = f"""<?xml version="1.0"?>
    <rss><channel>
      <item>
        <title>Nifty 50 jumps 1% as RBI keeps repo rate unchanged & banks rally</title>
        <link>https://example.com/nifty-rbi</link>
        <pubDate>{pub}</pubDate>
      </item>
      <item>
        <title>Hombale Films announces new cinema release after box office hit</title>
        <link>https://example.com/hombale-films</link>
        <pubDate>{pub}</pubDate>
      </item>
    </channel></rss>""".encode('utf-8')

    monkeypatch.setattr(app_mod.requests, 'get', lambda *_a, **_kw: SimpleNamespace(
        status_code=200, content=malformed_rss, raise_for_status=lambda: None
    ))
    monkeypatch.setattr(app_mod.news, '_cache', {'ts': 0, 'data': []}, raising=False)
    resp = app_mod.app.test_client().get('/news')
    assert resp.status_code == 200
    titles = [a['title'] for a in resp.json]
    assert any('Nifty 50' in t for t in titles)
    assert not any('Hombale Films' in t for t in titles)


def test_chat_deterministic_calculators_forecast_refusal_and_xss_escape():
    client = app_mod.app.test_client()

    # XSS escape in _md_to_html
    rendered = app_mod._md_to_html('**Hi** <script>alert(1)</script>')
    assert '<strong>Hi</strong>' in rendered
    assert '<script>' not in rendered
    assert '&lt;script&gt;' in rendered

    # Deterministic EMI routing matches bot math
    emi_resp = client.post('/get', data={'msg': 'EMI for 1000000 at 8.5% for 10 years'}).get_data(as_text=True)
    assert '12,398.57' in emi_resp or '12398.57' in emi_resp

    # Deterministic SIP routing returns non-empty answer with exact corpus
    sip_resp = client.post('/get', data={'msg': 'SIP of 5000 per month at 12% for 10 years'}).get_data(as_text=True)
    assert '₹' in sip_resp
    assert '1,161,695.38' in sip_resp or '11,61,695.38' in sip_resp

    # Deterministic FD routing
    fd_resp = client.post('/get', data={'msg': 'FD of 100000 at 7% for 5 years'}).get_data(as_text=True)
    assert '1,41,477.82' in fd_resp or '141477.82' in fd_resp

    # Forecast refusal
    fc = client.post('/get', data={'msg': 'Will AAPL stock go up next week?'}).get_data(as_text=True)
    assert 'Stock Insight' in fc and 'does not forecast' in fc.lower()


def test_stock_currency_and_tickers():
    assert app_mod._stock_sym_currency('AAPL') == '$'
    assert app_mod._stock_sym_currency('BTC-USD') == '$'
    assert app_mod._stock_sym_currency('RELIANCE.NS') == '₹'
    assert app_mod.STOCK_TICKERS['zomato'] == 'ETERNAL.NS'
    assert app_mod.STOCK_TICKERS['tmcv'] == 'TMCV.NS'
    assert app_mod.STOCK_TICKERS['tmpv'] == 'TMPV.NS'
    assert app_mod.STOCK_TICKERS['ltim'] == 'LTM.NS'


def test_candles_1d_slices_latest_trading_session_over_weekend(monkeypatch):
    idx = pd.to_datetime([
        '2026-12-24 14:30:00',
        '2026-12-24 15:00:00',
        '2026-12-25 14:30:00',
        '2026-12-25 15:00:00',
    ])
    df = pd.DataFrame({
        'Open': [100.0, 101.0, 102.0, 103.0],
        'High': [101.0, 102.0, 103.0, 104.0],
        'Low': [99.0, 100.0, 101.0, 102.0],
        'Close': [100.5, 101.5, 102.5, 103.5],
        'Volume': [1000, 1100, 1200, 1300],
    }, index=idx)
    seen = {}

    def fake_history(**kw):
        seen.update(kw)
        return df

    monkeypatch.setattr(stock_service, '_cache', {})
    monkeypatch.setattr(stock_service.yf, 'Ticker', lambda _sym: SimpleNamespace(history=fake_history))
    res = stock_service.get_candles('SPY', '1D')
    assert seen == {'period': '5d', 'interval': '5m'}
    assert 'error' not in res
    assert len(res['candles']) == 2
    assert res['candles'][-1]['close'] == 103.5


def test_nifty50_single_flight_lock(monkeypatch):
    calls = 0

    def slow_fetch():
        nonlocal calls
        calls += 1
        time.sleep(0.08)
        rows = [{'symbol': 'RELIANCE', 'ltp': 1250.0, 'change': 10.0, 'pct': 0.8, 'volume': 1000, 'turnover': 1250000}]
        market_data._nifty50_cache['data'] = rows
        market_data._nifty50_cache['ts'] = time.time()
        return rows

    monkeypatch.setattr(market_data, '_nifty50_cache', {'data': [], 'ts': 0})
    monkeypatch.setattr(market_data, '_fetch_all_nifty50_data_unlocked', slow_fetch)

    threads = [threading.Thread(target=market_data._get_all_nifty50_data) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert calls == 1


def test_inference_service_missing_torch_clean_message(monkeypatch, tmp_path):
    import builtins
    import engine.inference_service as inf

    (tmp_path / 'US_gated_42.pt').write_bytes(b'dummy')
    monkeypatch.setattr(inf, 'ART', tmp_path)

    real_import = builtins.__import__

    def no_torch(name, *args, **kwargs):
        if name == 'torch':
            raise ModuleNotFoundError("No module named 'torch'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, '__import__', no_torch)
    res = inf.get_forecast_for_symbol('AAPL')
    assert res['status'] == 'unavailable'
    assert 'torch' not in res['error'].lower()
    assert 'unavailable' in res['error'].lower()
