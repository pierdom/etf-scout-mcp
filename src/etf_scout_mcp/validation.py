"""Input-shape checks for identifiers that reach upstream APIs and log lines.

Deliberately loose (not a full ISIN checksum): the point is to reject
whitespace, control characters, quotes and absurd lengths — anything that could
forge a calls.log line or build a nonsense upstream request — while letting
every real ISIN and Yahoo/Google/EODHD ticker through.
"""
from __future__ import annotations

import re

_ISIN = re.compile(r"^[A-Za-z0-9_-]{1,20}$")
_SYMBOL = re.compile(r"^[A-Za-z0-9_.^=:/&-]{1,32}$")


def check_isin(isin: str) -> str:
    """Return *isin* unchanged if it looks like an identifier, else raise ValueError."""
    if not isinstance(isin, str) or not _ISIN.match(isin):
        raise ValueError(f"Invalid ISIN {isin[:24]!r}: expected up to 20 letters/digits")
    return isin


def check_symbol(symbol: str) -> str:
    """Return *symbol* unchanged if it looks like a ticker, else raise ValueError."""
    if not isinstance(symbol, str) or not _SYMBOL.match(symbol):
        raise ValueError(f"Invalid symbol {symbol[:24]!r}: expected a ticker such as 'AAPL', 'SAP.DE' or 'SAP:ETR'")
    return symbol
