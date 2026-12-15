"""Local per-day call budget for metered sources (EODHD, OpenWebNinja).

Counts the calls *this server* makes, in the cache database, so a client
looping on a failing symbol can't silently burn a free tier's whole day. It is
conservative: a call that fails upstream still counts. A limit of 0 disables
the check. The day rolls over at UTC midnight.
"""
from __future__ import annotations

import time

from etf_scout_mcp.cache import _get_conn


def consume(source: str, limit: int, cost: int = 1) -> None:
    """Reserve *cost* calls of today's budget for *source*; raise RuntimeError if
    that would exceed *limit*. No-op when limit <= 0."""
    if limit <= 0:
        return
    conn = _get_conn()
    conn.execute(
        "CREATE TABLE IF NOT EXISTS quota (source TEXT, day TEXT, calls INTEGER NOT NULL, PRIMARY KEY (source, day))"
    )
    day = time.strftime("%Y-%m-%d", time.gmtime())
    row = conn.execute("SELECT calls FROM quota WHERE source = ? AND day = ?", (source, day)).fetchone()
    used = row[0] if row else 0
    if used + cost > limit:
        raise RuntimeError(
            f"{source} daily budget reached ({used}/{limit} calls used today by this server; resets 00:00 UTC)"
        )
    conn.execute(
        "INSERT INTO quota (source, day, calls) VALUES (?, ?, ?) "
        "ON CONFLICT(source, day) DO UPDATE SET calls = calls + excluded.calls",
        (source, day, cost),
    )
    conn.execute("DELETE FROM quota WHERE day < ?", (day,))
    conn.commit()
