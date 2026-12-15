"""Yahoo Finance source — wraps yfinance with retry and a real User-Agent session."""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import date
from logging.handlers import RotatingFileHandler
from typing import Any

import yfinance as yf
from yfinance.exceptions import YFRateLimitError
from curl_cffi import requests as cffi_requests

from etf_scout_mcp.cache import cached
from etf_scout_mcp.config import config
from etf_scout_mcp.validation import check_symbol

# ---------------------------------------------------------------------------
# Logging — rotating file so Tuesday's 429 trail survives a restart
# ---------------------------------------------------------------------------

_log = logging.getLogger("etf_scout_mcp.yahoo")


def _ensure_log_handler() -> None:
    if _log.handlers:
        return
    config.cache_path.parent.mkdir(parents=True, exist_ok=True)
    log_path = config.cache_path.parent / "calls.log"
    handler = RotatingFileHandler(log_path, maxBytes=5 * 1024 * 1024, backupCount=3)
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    )
    _log.addHandler(handler)
    _log.setLevel(config.log_level)


# ---------------------------------------------------------------------------
# Shared curl_cffi Session — browser impersonation keeps Yahoo happy
# ---------------------------------------------------------------------------

# yfinance ≥ 1.3 requires a curl_cffi session (not requests.Session) so it
# can set a matching TLS fingerprint. impersonate="firefox" mimics Firefox 128.
_SESSION: cffi_requests.Session | None = None

_RETRY_DELAYS = (1.0, 2.0, 4.0)  # seconds between attempts
_HTTP_TIMEOUT = 15  # per Yahoo request, seconds
_CALL_TIMEOUT = 45.0  # whole tool-level Yahoo call incl. retries, seconds
# Bound concurrent Yahoo worker threads so a big batch (compare_stocks, get_quotes)
# can't occupy the shared default thread pool while retries sleep.
_THREADS = asyncio.Semaphore(8)


def _is_transient(exc: Exception) -> bool:
    """Worth retrying? Rate limits, timeouts, connection errors and 5xx — not a
    404/invalid symbol or a parse error, which fail identically every time."""
    if isinstance(exc, (YFRateLimitError, TimeoutError)):
        return True
    if isinstance(exc, cffi_requests.exceptions.RequestException):
        status = getattr(getattr(exc, "response", None), "status_code", None)
        return status is None or status == 429 or status >= 500
    return False


async def _run(fn: Any) -> Any:
    """Run blocking *fn* in a worker thread, bounded in concurrency and time.
    On timeout the caller is released; the thread finishes on its own."""
    async with _THREADS:
        try:
            return await asyncio.wait_for(asyncio.to_thread(fn), timeout=_CALL_TIMEOUT)
        except asyncio.TimeoutError:
            raise RuntimeError(f"Yahoo Finance timed out after {_CALL_TIMEOUT:.0f}s") from None


def _round_money(value: Any) -> float | None:
    """Round a monetary/price field to 4 decimal places; pass through None as-is."""
    if value is None:
        return None
    try:
        return round(float(value), 4)
    except (TypeError, ValueError):
        return None


def _get_session() -> cffi_requests.Session:
    global _SESSION
    if _SESSION is None:
        _SESSION = cffi_requests.Session(impersonate="firefox", timeout=_HTTP_TIMEOUT)
    return _SESSION


def _ticker(symbol: str) -> yf.Ticker:
    check_symbol(symbol)
    return yf.Ticker(symbol, session=_get_session())


def _fetch_with_retry(fn: Any, *args: Any, **kwargs: Any) -> Any:
    """Call fn(*args, **kwargs), retrying on transient errors with backoff."""
    _ensure_log_handler()
    last_exc: Exception | None = None
    for attempt, delay in enumerate((*_RETRY_DELAYS, None), start=1):
        t0 = time.monotonic()
        try:
            result = fn(*args, **kwargs)
            latency = time.monotonic() - t0
            _log.info("ok attempt=%d latency=%.3fs fn=%s args=%r", attempt, latency, fn.__name__, args)
            return result
        except Exception as exc:
            latency = time.monotonic() - t0
            _log.warning(
                "error attempt=%d latency=%.3fs fn=%s args=%r error=%r",
                attempt, latency, fn.__name__, args, exc,
            )
            last_exc = exc
            if delay is None or not _is_transient(exc):
                break
            time.sleep(delay)
    raise RuntimeError(f"all retries exhausted for {fn.__name__}{args}") from last_exc


# ---------------------------------------------------------------------------
# Public async API (sync yfinance wrapped in asyncio.to_thread)
# ---------------------------------------------------------------------------


@cached(ttl_key="quote")
async def fetch_quote(symbol: str) -> dict[str, Any]:
    """Fetch latest quote fields for *symbol* from Yahoo Finance.

    Returns a flat dict with keys: symbol, currency, price, previous_close,
    open, day_high, day_low, volume, as_of (ISO date string).

    as_of is only set when a price was actually returned — callers must not
    fabricate a date when price is None. Raises on a hard fetch failure;
    a "resolved but empty" ticker instead comes back with price=None and
    currency=None (distinguishable from "resolved, but market closed", where
    currency is populated and price alone is None).
    """
    def _inner() -> dict[str, Any]:
        t = _ticker(symbol)
        info = _fetch_with_retry(lambda: t.fast_info)
        price = getattr(info, "last_price", None)
        return {
            "symbol": symbol,
            "currency": getattr(info, "currency", None),
            "price": _round_money(price),
            "previous_close": _round_money(getattr(info, "previous_close", None)),
            "open": _round_money(getattr(info, "open", None)),
            "day_high": _round_money(getattr(info, "day_high", None)),
            "day_low": _round_money(getattr(info, "day_low", None)),
            "volume": _int(getattr(info, "last_volume", None)),
            "as_of": date.today().isoformat() if price is not None else None,
        }

    return await _run(_inner)


@cached(ttl_key="quote")
async def fetch_quote_book(symbol: str) -> dict[str, Any]:
    """Fetch bid/ask/spread/market-state for *symbol* from Yahoo Finance.

    Separate from fetch_quote deliberately: this uses yfinance's full `.info`
    property, a second, heavier Yahoo request than `.fast_info` (not a free
    extra field) — only called when a caller opts in via include_book=True.
    Yahoo's Level-1 book data for European-listed ETFs has been observed
    stale/unreliable outside continuous auction windows (bid == ask while
    regularMarketPrice differs) — treat these fields accordingly.

    Returns a flat dict with keys: bid, ask, spread_bps, market_state. All
    nullable — never fabricated when Yahoo doesn't return a value.
    """
    def _inner() -> dict[str, Any]:
        t = _ticker(symbol)
        info = _fetch_with_retry(lambda: t.info)
        bid = _round_money(info.get("bid"))
        ask = _round_money(info.get("ask"))
        spread_bps = None
        if bid is not None and ask is not None and bid > 0:
            mid = (bid + ask) / 2
            if mid > 0:
                spread_bps = round((ask - bid) / mid * 10_000, 4)
        return {
            "bid": bid,
            "ask": ask,
            "spread_bps": spread_bps,
            "market_state": info.get("marketState"),
        }

    return await _run(_inner)


@cached(ttl_key="history", cache_if=bool)  # an empty series is never stored
async def fetch_history(
    symbol: str,
    period: str = "1y",
    interval: str = "1d",
) -> list[dict[str, Any]]:
    """Fetch OHLCV history for *symbol* from Yahoo Finance.

    period:   yfinance period string, e.g. "1y", "6mo", "5y"
    interval: yfinance interval string, e.g. "1d", "1wk", "1mo"

    Returns a list of dicts with keys: date, open, high, low, close, volume.
    Dates are ISO 8601 strings.
    """
    def _inner() -> list[dict[str, Any]]:
        t = _ticker(symbol)
        df = _fetch_with_retry(t.history, period=period, interval=interval)
        if df.empty:
            return []
        df = df.reset_index()
        # Timestamp index → string date
        date_col = df.columns[0]  # "Date" or "Datetime"
        rows = []
        for _, row in df.iterrows():
            # Skip the live/forming bar that yfinance appends during market hours:
            # it has NaN OHLC (→ None) but a non-zero partial volume, making it
            # look like a data gap rather than an in-progress session.
            if row["Close"] != row["Close"]:  # NaN check
                continue
            dt = row[date_col]
            rows.append({
                "date": dt.date().isoformat() if hasattr(dt, "date") else str(dt),
                "open": _round_money(row["Open"]) if row["Open"] == row["Open"] else None,
                "high": _round_money(row["High"]) if row["High"] == row["High"] else None,
                "low": _round_money(row["Low"]) if row["Low"] == row["Low"] else None,
                "close": _round_money(row["Close"]),
                "volume": int(row["Volume"]) if row["Volume"] == row["Volume"] else None,
            })
        return rows

    return await _run(_inner)


# ---------------------------------------------------------------------------
# Single-stock fundamentals and search
# ---------------------------------------------------------------------------


class UnknownTicker(Exception):
    """Yahoo returned an empty `.info` for the symbol. Raised (not returned) so
    the @cached wrapper never stores it — a transient empty response must not
    poison the cache for a whole profile TTL."""


def _pct(value: Any) -> float | None:
    """Yahoo ratio fields are fractions (0.276); expose them as percent.
    Scales first and rounds once, so small values keep their precision."""
    try:
        return round(float(value) * 100, 4)
    except (TypeError, ValueError):
        return None


def _int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


@cached(ttl_key="profile")
async def fetch_stock_info(symbol: str) -> dict[str, Any]:
    """Fetch fundamentals for a single stock from Yahoo's full `.info`.

    Returns a flat dict keyed like models.StockProfile, plus `quote_type`
    (e.g. 'EQUITY', 'ETF') so callers can reject non-stocks, and `data_as_of`
    (the fetch date, preserved across cache hits). Raises UnknownTicker when
    Yahoo returns no name (yfinance returns a near-empty dict for unknown
    tickers rather than raising), and on a hard fetch failure — neither is cached.
    """
    def _inner() -> dict[str, Any]:
        t = _ticker(symbol)
        info = _fetch_with_retry(lambda: t.info) or {}
        if not (info.get("longName") or info.get("shortName")):
            raise UnknownTicker(symbol)
        dte = _round_money(info.get("debtToEquity"))
        return {
            "symbol": symbol,
            "data_as_of": date.today().isoformat(),
            "quote_type": info.get("quoteType"),
            "name": info.get("longName") or info.get("shortName"),
            "sector": info.get("sector"),
            "industry": info.get("industry"),
            "country": info.get("country"),
            "exchange": info.get("exchange"),
            "currency": info.get("currency"),
            "financial_currency": info.get("financialCurrency"),
            "market_cap": _round_money(info.get("marketCap")),
            "pe_trailing": _round_money(info.get("trailingPE")),
            "pe_forward": _round_money(info.get("forwardPE")),
            "price_to_book": _round_money(info.get("priceToBook")),
            "price_to_sales": _round_money(info.get("priceToSalesTrailing12Months")),
            "ev_to_ebitda": _round_money(info.get("enterpriseToEbitda")),
            "eps_trailing": _round_money(info.get("trailingEps")),
            # Unlike the other ratios, Yahoo's dividendYield is already a percent.
            "dividend_yield_pct": _round_money(info.get("dividendYield")),
            "dividend_rate": _round_money(info.get("dividendRate")),
            "payout_ratio_pct": _pct(info.get("payoutRatio")),
            "gross_margin_pct": _pct(info.get("grossMargins")),
            "operating_margin_pct": _pct(info.get("operatingMargins")),
            "profit_margin_pct": _pct(info.get("profitMargins")),
            "roe_pct": _pct(info.get("returnOnEquity")),
            "roa_pct": _pct(info.get("returnOnAssets")),
            "revenue_growth_pct": _pct(info.get("revenueGrowth")),
            "earnings_growth_pct": _pct(info.get("earningsGrowth")),
            # Yahoo reports debt/equity as a percent (84.3); expose a ratio.
            "debt_to_equity": round(dte / 100, 4) if dte is not None else None,
            "current_ratio": _round_money(info.get("currentRatio")),
            "beta": _round_money(info.get("beta")),
            "fifty_two_week_high": _round_money(info.get("fiftyTwoWeekHigh")),
            "fifty_two_week_low": _round_money(info.get("fiftyTwoWeekLow")),
            "description": info.get("longBusinessSummary"),
            "website": info.get("website"),
            "employees": _int(info.get("fullTimeEmployees")),
            "revenue": _round_money(info.get("totalRevenue")),
            "ebitda": _round_money(info.get("ebitda")),
            "free_cash_flow": _round_money(info.get("freeCashflow")),
            "shares_outstanding": _round_money(info.get("sharesOutstanding")),
            "analyst_target_mean": _round_money(info.get("targetMeanPrice")),
            "analyst_recommendation": info.get("recommendationKey"),
            "analyst_count": _int(info.get("numberOfAnalystOpinions")),
        }

    return await _run(_inner)


@cached(ttl_key="profile")
async def search_equities(query: str, limit: int = 10) -> list[dict[str, Any]]:
    """Search Yahoo Finance for listed *equities* matching a name or ticker.

    Non-equity hits (ETFs, futures, funds, crypto) are filtered out. Returns
    dicts with symbol, name, exchange, sector, industry.
    """
    def _inner() -> list[dict[str, Any]]:
        # Over-fetch: Yahoo mixes in futures/ETFs that are filtered out below.
        search = _fetch_with_retry(
            lambda: yf.Search(query, max_results=max(limit * 3, 10), news_count=0, session=_get_session())
        )
        rows = []
        for q in search.quotes:
            if q.get("quoteType") != "EQUITY" or not q.get("symbol"):
                continue
            rows.append({
                "symbol": q["symbol"],
                "name": q.get("longname") or q.get("shortname"),
                "exchange": q.get("exchDisp") or q.get("exchange"),
                "sector": q.get("sectorDisp") or q.get("sector"),
                "industry": q.get("industryDisp") or q.get("industry"),
            })
        return rows[:limit]

    return await _run(_inner)
