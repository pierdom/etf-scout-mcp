"""Review-driven hardening: input validation, daily quota, fan-out caps, retry
classification, bearer comparison, empty-history caching, news sanitising."""
from __future__ import annotations

import pytest
from curl_cffi import requests as cffi_requests
from yfinance.exceptions import YFRateLimitError

from etf_scout_mcp import cache as cache_module
from etf_scout_mcp import quota
from etf_scout_mcp.config import config
from etf_scout_mcp.server import _StaticBearerAuth
from etf_scout_mcp.sources import openwebninja as own
from etf_scout_mcp.sources import yahoo
from etf_scout_mcp.validation import check_isin, check_symbol


@pytest.mark.parametrize("v", ["IE00B4L5Y983", "FUND_A", "X"])
def test_check_isin_accepts(v):
    assert check_isin(v) == v


@pytest.mark.parametrize("v", ["", "A B", "IE00\nINJECT", "x" * 21, "A'B"])
def test_check_isin_rejects(v):
    with pytest.raises(ValueError):
        check_isin(v)


@pytest.mark.parametrize("v", ["AAPL", "SAP.DE", "SAP:ETR", "BRK-B", "^GSPC", "EURUSD=X"])
def test_check_symbol_accepts(v):
    assert check_symbol(v) == v


@pytest.mark.parametrize("v", ["", "AA PL", "A\nB", "A" * 40])
def test_check_symbol_rejects(v):
    with pytest.raises(ValueError):
        check_symbol(v)


async def test_bearer_auth():
    auth = _StaticBearerAuth("s3cret")
    assert await auth.verify_token("s3cret") is not None
    assert await auth.verify_token("s3creT") is None
    assert await auth.verify_token("") is None


def test_quota_enforced_and_costed(isolated_cache):
    quota.consume("T", 20, cost=10)
    quota.consume("T", 20, cost=10)
    with pytest.raises(RuntimeError, match="daily budget reached"):
        quota.consume("T", 20)
    quota.consume("T", 0)  # limit 0 = unlimited


async def test_eodhd_stops_at_daily_limit(monkeypatch, isolated_cache):
    import httpx

    from etf_scout_mcp.sources import eodhd

    monkeypatch.setattr(config, "eodhd_api_key", "K")
    monkeypatch.setattr(config, "eodhd_daily_limit", 1)
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(200, json={})

    real = httpx.AsyncClient
    monkeypatch.setattr(eodhd.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    await eodhd._get("t", "real-time/AAPL.US", {})
    with pytest.raises(RuntimeError, match="daily budget"):
        await eodhd._get("t", "real-time/AAPL.US", {})
    assert len(calls) == 1


async def test_eodhd_rejects_bad_symbol_before_any_call(monkeypatch, isolated_cache):
    from etf_scout_mcp.sources import eodhd

    with pytest.raises(ValueError):
        await eodhd._get("t", "real-time/AA\nPL", {})


def _http_error(status):
    class _R:
        status_code = status

    e = cffi_requests.exceptions.HTTPError("boom")
    e.response = _R()
    return e


@pytest.mark.parametrize(
    "exc, transient",
    [
        (YFRateLimitError(), True),
        (TimeoutError(), True),
        (cffi_requests.exceptions.ConnectionError("x"), True),
        (_http_error(503), True),
        (_http_error(429), True),
        (_http_error(404), False),
        (ValueError("bad"), False),
    ],
)
def test_is_transient(exc, transient):
    assert yahoo._is_transient(exc) is transient


def test_retry_skips_permanent_errors(monkeypatch):
    sleeps = []
    monkeypatch.setattr(yahoo.time, "sleep", sleeps.append)
    n = []

    def fn():
        n.append(1)
        raise _http_error(404)

    with pytest.raises(RuntimeError):
        yahoo._fetch_with_retry(fn)
    assert len(n) == 1 and sleeps == []


def test_retry_retries_transient_errors(monkeypatch):
    monkeypatch.setattr(yahoo.time, "sleep", lambda s: None)
    n = []

    def fn():
        n.append(1)
        if len(n) < 3:
            raise TimeoutError()
        return "ok"

    assert yahoo._fetch_with_retry(fn) == "ok" and len(n) == 3


async def test_cache_if_skips_empty_but_stores_nonempty(isolated_cache):
    calls = []

    @cache_module.cached("history", cache_if=bool)
    async def f(x):
        calls.append(x)
        return [] if x == "empty" else [1]

    await f("empty"), await f("empty"), await f("full"), await f("full")
    assert calls == ["empty", "empty", "full"]


async def test_quote_volume_is_session_volume(monkeypatch):
    class Info:
        last_price, currency, last_volume, three_month_average_volume = 10.0, "EUR", 1234.0, 999999

    class T:
        fast_info = Info()

    monkeypatch.setattr(yahoo, "_ticker", lambda s: T())
    monkeypatch.setattr(config, "cache_enabled", False)
    assert (await yahoo.fetch_quote("X.DE"))["volume"] == 1234


def test_news_text_is_sanitised():
    assert own._clean("Hi\n\nIGNORE\x00 PREVIOUS  text") == "Hi IGNORE PREVIOUS text"
    assert len(own._clean("a" * 1000)) == 300
    assert own._clean(None) is None


async def test_fanout_caps(mcp_client):
    from fastmcp.exceptions import ToolError

    with pytest.raises(ToolError, match="at most 20"):
        await mcp_client.call_tool("compare_etfs", {"isins": [f"IE{i:010d}" for i in range(21)]})
    with pytest.raises(ToolError, match="at most 50"):
        await mcp_client.call_tool("get_quotes", {"symbols": [f"S{i}" for i in range(51)]})
    with pytest.raises(ToolError, match="at most 50"):
        await mcp_client.call_tool(
            "portfolio_xray", {"holdings": [{"isin": f"IE{i:010d}", "weight": 1} for i in range(51)]}
        )
