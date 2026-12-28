"""Unit tests for free-source providers, Twelve Data field mappings, and symbol routing."""
from types import SimpleNamespace
import time

import pytest

import market_providers as mp
import stock_service as ss


def _resp(payload, status_code=200):
    return SimpleNamespace(
        status_code=status_code,
        json=lambda: payload,
        text=str(payload),
    )


@pytest.mark.parametrize("sym,expected", [
    ("RELIANCE.NS", "indian"),
    ("TCS.BO", "indian"),
    ("BTC-USD", "crypto"),
    ("ETH-INR", "crypto"),
    ("BRK-B", "us"),
    ("SPY", "us"),
    ("AAPL", "us"),
    ("^NSEI", "index"),
])
def test_classify_symbol(sym, expected):
    assert mp.classify_symbol(sym) == expected


def test_logo_does_not_append_ns_to_etfs_or_crypto():
    assert ss._get_logo("SPY") == "https://assets.parqet.com/logos/symbol/SPY"
    assert ss._get_logo("QQQ") == "https://assets.parqet.com/logos/symbol/QQQ"
    assert ss._get_logo("BTC-USD") == "https://assets.parqet.com/logos/symbol/BTC-USD"
    assert ss._get_logo("BRK-B") == "https://assets.parqet.com/logos/symbol/BRK-B"
    assert ss._get_logo("RELIANCE.NS") == "https://assets.parqet.com/logos/symbol/RELIANCE.NS"


def test_finnhub_metrics_and_recommendation_unit_conversions(monkeypatch):
    monkeypatch.setenv("FINNHUB_API_KEY", "test-key")

    def fake_get(url, params=None, **kw):
        if url.endswith("/stock/metric"):
            return _resp({
                "metric": {
                    "peTTM": 38.0,
                    "forwardPE": 32.5,
                    "epsTTM": 8.97,
                    "pbQuarterly": 44.06,
                    "evEbitdaTTM": 29.5,
                    "grossMarginTTM": 48.79,
                    "netProfitMarginTTM": 27.6,
                    "operatingMarginTTM": 33.01,
                    "roeTTM": 127.61,
                    "roaTTM": 34.37,
                    "beta": 1.09,
                    "totalDebt/totalEquityQuarterly": 0.7147,
                    "currentRatioQuarterly": 1.02,
                    "quickRatioQuarterly": 0.94,
                    "currentDividendYieldTTM": 0.313,
                    "52WeekHigh": 360.83,
                    "52WeekLow": 243.42,
                    "marketCapitalization": 5023339.5,
                }
            })
        if url.endswith("/stock/recommendation"):
            return _resp([
                {"period": "2026-11-01", "strongBuy": 1, "buy": 1, "hold": 1, "sell": 0, "strongSell": 0},
                {"period": "2026-12-01", "strongBuy": 12, "buy": 21, "hold": 13, "sell": 3, "strongSell": 2},
            ])
        raise AssertionError(url)

    monkeypatch.setattr(mp.requests, "get", fake_get)
    m = mp._fetch_finnhub_metrics("AAPL")
    assert m["roe"] == pytest.approx(1.2761)
    assert m["roa"] == pytest.approx(0.3437)
    assert m["gross_margins"] == pytest.approx(0.4879)
    assert m["profit_margins"] == pytest.approx(0.276)
    assert m["operating_margins"] == pytest.approx(0.3301)
    assert m["dividend_yield"] == pytest.approx(0.00313)
    assert m["debt_equity"] == pytest.approx(71.47)
    assert m["market_cap"] == pytest.approx(5023339.5 * 1_000_000)

    rec = mp._fetch_finnhub_recommendation("AAPL")
    assert rec["total"] == 51
    assert rec["analyst_count"] == 51
    assert rec["consensus"] == "Buy"
    assert rec["_observation_date"] == "2026-12-01"


def test_finnhub_skips_indian_stocks_without_network(monkeypatch):
    monkeypatch.setenv("FINNHUB_API_KEY", "test-key")
    monkeypatch.setattr(mp.requests, "get", lambda *a, **kw: pytest.fail("Should not call Finnhub for NSE"))
    assert mp.finnhub_quote("RELIANCE.NS") == {}
    assert mp.finnhub_profile("TCS.NS") == {}
    assert mp.finnhub_metrics("INFY.NS") == {}
    assert mp.finnhub_recommendation("HDFCBANK.NS") == {}


def test_twelve_data_statistics_reads_correct_nested_paths(monkeypatch):
    monkeypatch.setenv("TWELVE_DATA_KEY", "test-key")
    monkeypatch.setattr(ss, "_cache", {})
    monkeypatch.setattr(ss, "_td_call_times", [])
    payload = {
        "statistics": {
            "valuations_metrics": {
                "market_capitalization": 5000000,
                "trailing_pe": 38.49,
                "forward_pe": 32.69,
                "price_to_book_mrq": 44.82,
                "enterprise_to_ebitda": 29.51,
            },
            "financials": {
                "gross_margin": 0.4789,
                "profit_margin": 0.276,
                "operating_margin": 0.3301,
                "return_on_assets_ttm": 0.2587,
                "return_on_equity_ttm": 1.4226,
                "income_statement": {"diluted_eps_ttm": 8.98},
                "balance_sheet": {
                    "total_cash_mrq": 100,
                    "total_debt_mrq": 200,
                    "total_debt_to_equity_mrq": 84.29,
                    "current_ratio_mrq": 1.02,
                },
                "cash_flow": {"levered_free_cash_flow_ttm": 50},
            },
            "stock_statistics": {},
            "stock_price_summary": {
                "fifty_two_week_low": 243.42,
                "fifty_two_week_high": 360.83,
                "beta": 1.071,
            },
            "dividends_and_splits": {
                "forward_annual_dividend_yield": 0.00312,
                "trailing_annual_dividend_yield": 0.00309,
            },
        }
    }
    monkeypatch.setattr(ss.requests, "get", lambda *a, **kw: _resp(payload))
    stats = ss._twelve_data_statistics_raw("AAPL")
    assert stats["gross_margins"] == pytest.approx(0.4789)
    assert stats["profit_margins"] == pytest.approx(0.276)
    assert stats["operating_margins"] == pytest.approx(0.3301)
    assert stats["roa"] == pytest.approx(0.2587)
    assert stats["roe"] == pytest.approx(1.4226)
    assert stats["eps_ttm"] == pytest.approx(8.98)
    assert stats["beta"] == pytest.approx(1.071)
    assert stats["week52_high"] == pytest.approx(360.83)
    assert stats["week52_low"] == pytest.approx(243.42)
    assert stats["dividend_yield"] == pytest.approx(0.00312)


def test_twelve_data_skips_indian_stocks_without_network(monkeypatch):
    monkeypatch.setenv("TWELVE_DATA_KEY", "test-key")
    monkeypatch.setattr(ss.requests, "get", lambda *a, **kw: pytest.fail("Should not call Twelve Data for NSE"))
    assert ss._twelve_data_quote("RELIANCE.NS") is None
    assert ss._twelve_data_quote("INFY.NS") is None
    assert ss._twelve_data_statistics("TCS.NS") == {}


def test_yahoo_chart_uses_penultimate_close_and_dividends(monkeypatch):
    now = int(time.time())
    payload = {
        "chart": {
            "result": [{
                "meta": {
                    "symbol": "RELIANCE.NS",
                    "currency": "INR",
                    "fullExchangeName": "NSE",
                    "longName": "Reliance Industries Limited",
                    "regularMarketPrice": 1200.0,
                    "chartPreviousClose": 999.0,  # 1Y ago close — must NOT be used!
                    "previousClose": None,
                    "fiftyTwoWeekHigh": 1600.0,
                    "fiftyTwoWeekLow": 1100.0,
                    "regularMarketVolume": 5000000,
                    "regularMarketTime": now,
                },
                "indicators": {
                    "quote": [{
                        "open": [1180.0, 1190.0],
                        "high": [1195.0, 1210.0],
                        "low": [1170.0, 1185.0],
                        "close": [1190.0, None, 1200.0],
                        "volume": [4000000, 0, 5000000],
                    }]
                },
                "events": {
                    "dividends": {
                        "1": {"amount": 6.0, "date": now - 60 * 86400},
                        "2": {"amount": 5.0, "date": now - 500 * 86400},  # older than 1Y
                    }
                },
            }]
        }
    }
    monkeypatch.setattr(mp.requests, "get", lambda *a, **kw: _resp(payload))
    q = mp._fetch_yahoo_chart("RELIANCE.NS")
    assert q["current"] == 1200.0
    assert q["prev_close"] == 1190.0
    assert q["change"] == 10.0
    assert q["dividends_1y"] == 6.0
    assert q["dividend_yield"] == pytest.approx(0.005)
    assert q["name"] == "Reliance Industries Limited"


def test_yahoo_statements_ttm_and_annual_calculations(monkeypatch):
    def item(name, entries):
        return {"meta": {"type": [name]}, name: [{"asOfDate": d, "reportedValue": {"raw": v}} for d, v in entries]}

    payload = {
        "timeseries": {
            "result": [
                item("quarterlyNetIncome", [
                    ("2025-12-31", 100), ("2026-03-31", 100),
                    ("2026-06-30", 150), ("2026-09-30", 150),
                ]),
                item("annualTotalRevenue", [("2026-03-31", 2000)]),
                item("annualGrossProfit", [("2026-03-31", 1000)]),
                item("annualOperatingIncome", [("2026-03-31", 600)]),
                item("annualNetIncome", [("2026-03-31", 400)]),
                item("quarterlyStockholdersEquity", [("2026-09-30", 2500)]),
                item("annualTotalAssets", [("2026-03-31", 5000)]),
                item("quarterlyTotalDebt", [("2026-09-30", 500)]),
                item("annualOrdinarySharesNumber", [("2026-03-31", 100)]),
            ]
        }
    }
    monkeypatch.setattr(mp.requests, "get", lambda *a, **kw: _resp(payload))
    res = mp._fetch_yahoo_statements("RELIANCE.NS")
    assert res["roe"] == pytest.approx(500 / 2500)
    assert res["roa"] == pytest.approx(500 / 5000)
    assert res["debt_equity"] == pytest.approx(20.0)
    assert res["eps_ttm"] == pytest.approx(5.0)
    assert res["book_value_per_share"] == pytest.approx(25.0)
    assert res["gross_margins"] == pytest.approx(0.5)
    assert res["_field_sources"]["roe"]["observation_kind"] == "financial_statement"

    wrapped = {"data_quality": {"fields": res["_field_sources"]}, **res}
    val, vsrc = mp.compute_valuation_from_statements(wrapped, 100.0)
    assert val["pe_ratio"] == pytest.approx(20.0)
    assert val["price_to_book"] == pytest.approx(4.0)
    assert vsrc["pe_ratio"]["observation_kind"] == "financial_statement"


def test_cross_currency_statements_convert_or_skip_safely(monkeypatch):
    def item(name, entries, ccy="USD"):
        return {"meta": {"type": [name]}, name: [{"asOfDate": d, "currencyCode": ccy, "reportedValue": {"raw": v}} for d, v in entries]}

    payload = {
        "timeseries": {
            "result": [
                item("annualOperatingRevenue", [("2026-03-31", 1000)], "USD"),
                item("annualNetIncome", [("2026-03-31", 200)], "USD"),
                item("annualStockholdersEquity", [("2026-03-31", 1000)], "USD"),
                item("annualOrdinarySharesNumber", [("2026-03-31", 100)], "USD"),
            ]
        }
    }
    monkeypatch.setattr(mp.requests, "get", lambda *a, **kw: _resp(payload))
    res = mp._fetch_yahoo_statements("INFY.NS")
    assert res["statement_currency"] == "USD"
    assert res["profit_margins"] == pytest.approx(0.2)
    assert res["roe"] == pytest.approx(0.2)

    wrapped = {"data_quality": {"fields": res["_field_sources"]}, **res}
    # With FX rate 85 INR/USD: EPS = $2 * 85 = ₹170 -> PE at ₹1020 = 6.0; BVPS = $10 * 85 = ₹850 -> P/B = 1.2
    monkeypatch.setattr(mp, "_fx_rate", lambda f, t: 85.0 if (f, t) == ("USD", "INR") else None)
    val, vsrc = mp.compute_valuation_from_statements(wrapped, 1020.0, quote_currency="INR")
    assert val["pe_ratio"] == pytest.approx(6.0)
    assert val["price_to_book"] == pytest.approx(1.2)
    assert "USD→INR" in vsrc["pe_ratio"]["calculation"]

    # If FX lookup fails, never divide INR price by USD EPS!
    monkeypatch.setattr(mp, "_fx_rate", lambda f, t: None)
    val_none, _ = mp.compute_valuation_from_statements(wrapped, 1020.0, quote_currency="INR")
    assert val_none == {}
