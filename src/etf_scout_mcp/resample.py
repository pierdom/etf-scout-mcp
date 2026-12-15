"""Coarsen OHLCV bars to weekly or monthly, locally."""
from __future__ import annotations

from datetime import date
from typing import Any


def resample_ohlcv(bars: list[dict[str, Any]], interval: str) -> list[dict[str, Any]]:
    """Coarsen date-ordered *bars* to '1wk' or '1mo'.

    open = first bar's, close = last bar's, high/low = extremes (None values are
    ignored; all-None stays None), volume sums. Each output bar carries the
    last input bar's date. '1d' is returned as-is; bars already coarser than
    *interval* come through one-per-group.
    """
    if interval == "1d":
        return bars
    groups: dict[str, list[dict[str, Any]]] = {}
    for b in bars:
        if interval == "1wk":
            y, w, _ = date.fromisoformat(b["date"]).isocalendar()
            key = f"{y}-W{w:02d}"
        else:
            key = b["date"][:7]
        groups.setdefault(key, []).append(b)

    out = []
    for grp in groups.values():
        highs = [b["high"] for b in grp if b.get("high") is not None]
        lows = [b["low"] for b in grp if b.get("low") is not None]
        vols = [b["volume"] for b in grp if b.get("volume") is not None]
        out.append({
            "date": grp[-1]["date"],
            "open": grp[0].get("open"),
            "high": max(highs) if highs else None,
            "low": min(lows) if lows else None,
            "close": grp[-1]["close"],
            "volume": sum(vols) if vols else None,
        })
    return out
