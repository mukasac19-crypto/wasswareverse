"""Optional 'survive the hold' filters.

Every filter is off when its setting is 0, empty, or false, so the default
bot behaves as it did before these switches existed.

A PocketOption real-account order is held for about 0.45 s. These checks
try to skip signals that are unlikely to still have a lead after that hold.
They do not prove a strategy is profitable; measure that with record + replay.
"""
from __future__ import annotations

from datetime import datetime, timezone


def usd_move(symbol: str, action: str) -> int:
    """+1 if this CALL/PUT is a bet that USD rises, -1 if USD falls, else 0.

    EURUSD CALL means EUR up / USD down. USDCHF CALL means USD up / CHF down.
    """
    action = action.lower()
    up = action == "call"
    if symbol.endswith("USD") and not symbol.startswith("USD"):
        return -1 if up else 1          # EURUSD CALL -> USD down
    if symbol.startswith("USD"):
        return 1 if up else -1          # USDCHF CALL -> USD up
    return 0


def parse_hours(windows: list[str]) -> list[tuple[int, int]]:
    """Turn ["8-16", "20-22"] into half-open UTC hour ranges."""
    out = []
    for raw in windows:
        text = str(raw).strip()
        if not text:
            continue
        start, end = text.split("-")
        out.append((int(start), int(end)))
    return out


def hour_allowed(now: float, windows: list[tuple[int, int]]) -> bool:
    if not windows:
        return True
    hour = datetime.fromtimestamp(now, timezone.utc).hour
    for start, end in windows:
        if start <= end:
            if start <= hour < end:
                return True
        elif hour >= start or hour < end:     # overnight window, e.g. 22-2
            return True
    return False


def skip_reason(cfg, *, symbol: str, impulse: int, gap: float | None,
                po_age_ms: float | None, feed_age_ms: float | None,
                now: float, usd_agree: bool | None,
                correlated_stake: float, amount: float) -> str | None:
    """Return why this signal should be skipped, or None to keep it."""
    allow = cfg.pair_allow
    if allow and symbol not in allow:
        return "pair not in allow-list"
    if not hour_allowed(now, cfg.hour_windows):
        return "outside trading hours"
    if cfg.min_impulse and impulse < cfg.min_impulse:
        return f"impulse {impulse} is below minImpulse {cfg.min_impulse}"
    if cfg.max_quote_age_ms:
        limit = cfg.max_quote_age_ms
        if po_age_ms is None or po_age_ms > limit:
            return "PocketOption quote is stale"
        if feed_age_ms is None or feed_age_ms > limit:
            return "reference feed quote is stale"
    if cfg.min_gap and (gap is None or gap < cfg.min_gap):
        shown = "unknown" if gap is None else f"{gap:.1f}"
        return f"gap {shown} pts is below minGap {cfg.min_gap}"
    if cfg.usd_confirm and symbol in ("EURUSD", "USDCHF"):
        if not usd_agree:
            return "USDCHF and EURUSD do not agree on the USD move"
    if cfg.max_correlated and correlated_stake + amount > cfg.max_correlated:
        return "correlated exposure cap reached"
    return None
