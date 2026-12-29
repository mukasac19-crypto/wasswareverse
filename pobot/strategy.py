"""Signal and order rules, following the original program's logic.

SIGNAL (one fast feed only; PocketOption's price is never used)
  * Keep the feed's mid prices from the last `tymeToImpulse` milliseconds.
  * impulse = (highest - lowest) in points.
  * If impulse >= the required size and the newest price is the highest: CALL.
    If the newest price is the lowest: PUT.

REQUIRED SIZE (the SettingsSymbols table)
  * Build 30-second bars and average the high-low range of the last three, in points.
  * "lo-hi=N" means: while that average is in [lo, hi), require an impulse of N.
  * No matching row, or not enough history yet, means the pair cannot trade.
  * A table with a single row is a fixed requirement and needs no history.
  The original takes these bars from IQ Option 1-second candles. The default
  here still builds them from the MT5 signal feed. Set volatility to
  "iqoption" to use IQ Option candles instead.

ORDER RULES
  * Stop once the balance reaches takeProfit (0 switches this off).
  * Stop if the balance falls to stopLoss, or the session loss hits dailyLossCap.
  * The pair must be listed, enabled, and pay at least minPayOut.
  * One shared `pause` (milliseconds) between orders across all pairs.
  * Stop after maxOrders orders.
  * Optional survive-the-hold filters live in filters.py and default to off.
"""
from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass

from .config import Config
from .filters import skip_reason, usd_move

NO_TRADE = 1_000_000


@dataclass
class Signal:
    symbol: str
    action: str        # "call" or "put"
    impulse: int       # points
    need: int          # points required at that moment
    price: float = 0.0 # feed mid price that triggered the signal
    point: float = 0.0 # broker point size used to measure the impulse


def digits(symbol: str) -> int:
    return 3 if "JPY" in symbol else 5


def point_of(symbol: str, point: float | None = None) -> float:
    if point and point > 0:
        return float(point)
    return 10 ** -digits(symbol)


def decimals_of(point: float) -> int:
    if point <= 0:
        return 5
    return max(0, int(round(-math.log10(point))))


class Strategy:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self._marks: dict[str, list] = {s: [] for s in cfg.symbols}           # [(t, mid)]
        self._bars: dict[str, deque] = {s: deque(maxlen=cfg.bar_count) for s in cfg.symbols}
        self._bars_started: dict[str, int] = {s: 0 for s in cfg.symbols}
        self.need: dict[str, int] = {}
        self.points: dict[str, float] = {s: point_of(s) for s in cfg.symbols}
        self.last_action: dict[str, str] = {}
        self.last_signal_t: dict[str, float] = {}
        for s in cfg.symbols:
            rules = cfg.rules[s]
            self.need[s] = int(rules[0].threshold) if len(rules) == 1 else NO_TRADE

    def ready(self, symbol: str) -> bool:
        return self.need[symbol] < NO_TRADE

    def _update_need(self, symbol: str, high: float, low: float, t: float, point: float) -> None:
        """Maintain the 30-second bars and look the required impulse up in the table."""
        rules = self.cfg.rules[symbol]
        if len(rules) == 1:
            return
        period = self.cfg.bar_seconds
        start = t - t % period
        bars = self._bars[symbol]
        if not bars or start > bars[0][0]:
            bars.appendleft([start, high, low])       # [start, high, low]
            self._bars_started[symbol] += 1
        else:
            bars[0][1] = max(bars[0][1], high)
            bars[0][2] = min(bars[0][2], low)
        # The very first bar began part-way through its period, so wait until it has dropped out.
        if self._bars_started[symbol] <= self.cfg.bar_count:
            return
        average = sum(h - l for _, h, l in bars) / point / self.cfg.bar_count
        self.need[symbol] = next(
            (int(r.threshold) for r in rules if r.lo <= average < r.hi), NO_TRADE)

    def on_vol_candle(self, symbol: str, high: float, low: float, t: float,
                      point: float | None = None) -> None:
        """Update volatility from a 1-second (or tick) high/low, used for IQ Option."""
        if symbol not in self.need:
            return
        pt = point_of(symbol, point or self.points.get(symbol))
        self.points[symbol] = pt
        self._update_need(symbol, high, low, t, pt)

    def on_feed(self, symbol: str, bid: float, ask: float, t: float,
                point: float | None = None) -> Signal | None:
        pt = point_of(symbol, point)
        self.points[symbol] = pt
        d = decimals_of(pt)
        mid = round((bid + ask) / 2, d)
        if self.cfg.volatility_source != "iqoption":
            self._update_need(symbol, mid, mid, t, pt)

        marks = self._marks[symbol]
        marks.append((t, mid))
        window = self.cfg.impulse_ms / 1000
        for i in range(len(marks) - 3, -1, -1):      # always keeps the two newest marks
            if t - marks[i][0] > window:
                del marks[: i + 1]
                break

        values = [v for _, v in marks]
        high, low = max(values), min(values)
        impulse = round((high - low) / pt)
        need = self.need[symbol]
        if impulse < need:
            return None
        if high == mid:
            signal = Signal(symbol, "call", impulse, need, mid, pt)
        elif low == mid:
            signal = Signal(symbol, "put", impulse, need, mid, pt)
        else:
            return None
        self.last_action[symbol] = signal.action
        self.last_signal_t[symbol] = t
        return signal

    def usd_agree(self, symbol: str, action: str, now: float, window: float = 2.0) -> bool:
        """True when EURUSD and USDCHF recently moved the same way for USD."""
        other = "USDCHF" if symbol == "EURUSD" else "EURUSD" if symbol == "USDCHF" else ""
        if not other:
            return True
        if other not in self.last_action:
            return False
        if now - self.last_signal_t.get(other, 0) > window:
            return False
        return usd_move(symbol, action) == usd_move(other, self.last_action[other]) != 0


class OrderGate:
    """Decides whether a signal may become an order. Returns a reason to skip, or None."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.opened = 0
        self._last = float("-inf")
        self.session_pnl = 0.0

    def check(self, now: float, balance: float | None, payout: float | None,
              enabled: bool, symbol: str = "", impulse: int = 0,
              gap: float | None = None, po_age_ms: float | None = None,
              feed_age_ms: float | None = None, usd_agree: bool | None = None,
              correlated_stake: float = 0.0, amount: float = 0.0) -> str | None:
        cfg = self.cfg
        if balance is None:
            return "balance not known yet"
        if cfg.take_profit and balance >= cfg.take_profit:
            return "take profit reached"
        if cfg.stop_loss and balance <= cfg.stop_loss:
            return "stop loss reached"
        if cfg.daily_loss_cap and self.session_pnl <= -cfg.daily_loss_cap:
            return "daily loss cap reached"
        if payout is None:
            return "pair not listed"
        if not enabled:
            return "pair is disabled"
        if payout < cfg.min_payout:
            return f"payout {payout:.0f}% is below {cfg.min_payout:.0f}%"
        if self.opened >= cfg.max_orders:
            return "order limit reached"
        if (now - self._last) * 1000 <= cfg.pause_ms:
            return "pause"
        extra = skip_reason(cfg, symbol=symbol, impulse=impulse, gap=gap,
                            po_age_ms=po_age_ms, feed_age_ms=feed_age_ms, now=now,
                            usd_agree=usd_agree, correlated_stake=correlated_stake,
                            amount=amount)
        return extra

    def mark(self, now: float) -> None:
        self._last = now
        self.opened += 1

    def unmark(self) -> None:
        """A failed open should not count toward the order cap."""
        if self.opened:
            self.opened -= 1
