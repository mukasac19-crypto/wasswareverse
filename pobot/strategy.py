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
  The original takes these bars from IQ Option; here they come from the same
  feed as the signal, so the chosen N can differ slightly.

ORDER RULES
  * Stop once the balance reaches takeProfit (0 switches this off).
  * The pair must be listed, enabled, and pay at least minPayOut.
  * One shared `pause` (milliseconds) between orders across all pairs.
  * Stop after maxOrders orders.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass

from .config import Config

NO_TRADE = 1_000_000


@dataclass
class Signal:
    symbol: str
    action: str        # "call" or "put"
    impulse: int       # points
    need: int          # points required at that moment
    price: float = 0.0 # feed mid price that triggered the signal


def digits(symbol: str) -> int:
    return 3 if "JPY" in symbol else 5


class Strategy:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self._marks: dict[str, list] = {s: [] for s in cfg.symbols}           # [(t, mid)]
        self._bars: dict[str, deque] = {s: deque(maxlen=cfg.bar_count) for s in cfg.symbols}
        self._bars_started: dict[str, int] = {s: 0 for s in cfg.symbols}
        self.need: dict[str, int] = {}
        for s in cfg.symbols:
            rules = cfg.rules[s]
            self.need[s] = int(rules[0].threshold) if len(rules) == 1 else NO_TRADE

    def ready(self, symbol: str) -> bool:
        return self.need[symbol] < NO_TRADE

    def _update_need(self, symbol: str, mid: float, t: float, point: float) -> None:
        """Maintain the 30-second bars and look the required impulse up in the table."""
        rules = self.cfg.rules[symbol]
        if len(rules) == 1:
            return
        period = self.cfg.bar_seconds
        start = t - t % period
        bars = self._bars[symbol]
        if not bars or start > bars[0][0]:
            bars.appendleft([start, mid, mid])       # [start, high, low]
            self._bars_started[symbol] += 1
        else:
            bars[0][1] = max(bars[0][1], mid)
            bars[0][2] = min(bars[0][2], mid)
        # The very first bar began part-way through its period, so wait until it has dropped out.
        if self._bars_started[symbol] <= self.cfg.bar_count:
            return
        average = sum(high - low for _, high, low in bars) / point / self.cfg.bar_count
        self.need[symbol] = next(
            (int(r.threshold) for r in rules if r.lo <= average < r.hi), NO_TRADE)

    def on_feed(self, symbol: str, bid: float, ask: float, t: float) -> Signal | None:
        d = digits(symbol)
        point = 10 ** -d
        mid = round((bid + ask) / 2, d)
        self._update_need(symbol, mid, t, point)

        marks = self._marks[symbol]
        marks.append((t, mid))
        window = self.cfg.impulse_ms / 1000
        for i in range(len(marks) - 3, -1, -1):      # always keeps the two newest marks
            if t - marks[i][0] > window:
                del marks[: i + 1]
                break

        values = [v for _, v in marks]
        high, low = max(values), min(values)
        impulse = round((high - low) / point)
        need = self.need[symbol]
        if impulse < need:
            return None
        if high == mid:
            return Signal(symbol, "call", impulse, need, mid)
        if low == mid:
            return Signal(symbol, "put", impulse, need, mid)
        return None


class OrderGate:
    """Decides whether a signal may become an order. Returns a reason to skip, or None."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.opened = 0
        self._last = float("-inf")

    def check(self, now: float, balance: float | None, payout: float | None,
              enabled: bool) -> str | None:
        cfg = self.cfg
        if balance is None:
            return "balance not known yet"
        if cfg.take_profit and balance >= cfg.take_profit:
            return "take profit reached"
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
        return None

    def mark(self, now: float) -> None:
        self._last = now
        self.opened += 1
