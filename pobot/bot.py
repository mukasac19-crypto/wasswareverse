"""Wires a price feed and a PocketOption client to the strategy, and measures the edge.

The strategy only makes sense if PocketOption's quote lags behind the feed. Two
numbers are logged for every signal so that can be checked directly:

  behind   at the moment of the signal, how many points PocketOption's quote
           still has to move to catch up with the feed (after removing the
           normal, constant price difference between the two).
  edge     the same comparison using the price the order was actually opened
           at. Positive means the order got in before PocketOption caught up.
           This is the lead remaining after the broker hold.
"""
from __future__ import annotations

import asyncio
import csv
import logging
import statistics
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path

from .config import Config
from .filters import usd_move
from .po_client import request_key
from .strategy import OrderGate, Strategy, point_of

log = logging.getLogger("bot")

MIN_OFFSET_SAMPLES = 20

TRADE_HEADER = ["time", "symbol", "action", "amount", "impulse", "need",
                "behind_pts", "open_ms", "edge_pts", "profit",
                "signal_time", "send_time", "open_time", "lead_at_open"]


@dataclass
class Trade:
    when: str
    symbol: str
    action: str
    amount: float
    impulse: int
    need: int
    feed_price: float
    baseline: float | None        # normal (feed - PocketOption) difference, in price units
    behind: float | None          # points, at signal time
    sent: float = 0.0
    signal_time: float = 0.0
    open_time: float | None = None
    open_ms: float | None = None
    edge: float | None = None     # points, at the opened price (lead remaining)
    profit: float | None = None
    point: float = 0.0
    request_id: str = ""


class Bot:
    def __init__(self, cfg: Config, feed, client, live: bool, trades_file: str | None = "trades.csv",
                 vol_feed=None):
        self.cfg = cfg
        self.feed = feed
        self.client = client
        self.vol_feed = vol_feed
        self.live = live                  # False = log signals only, send nothing
        self.strategy = Strategy(cfg)
        self.gate = OrderGate(cfg)
        self.wins = 0
        self.losses = 0
        self.ties = 0                     # profit exactly 0: stake returned
        self.profit = 0.0
        self.trades: list[Trade] = []
        self._trades_file = trades_file
        self._announced: set[str] = set()
        self._feed_mid: dict[str, float] = {}
        self._feed_time: dict[str, float] = {}
        self._po_price: dict[str, float] = {}
        self._po_time: dict[str, float] = {}
        self._offsets: dict[str, deque] = {s: deque(maxlen=300) for s in cfg.symbols}
        self._pending: dict[str, Trade] = {}      # by request id text, waiting for "opened"
        self._open: dict[str, Trade] = {}         # by deal id, waiting for "closed"
        self._warned_no_price = False
        client.on_price = self._on_po_price
        client.on_open = self._on_open
        client.on_close = self._on_close
        client.on_fail = self._on_fail

    @property
    def orders(self) -> int:
        return self.gate.opened

    @property
    def closed(self) -> int:
        return self.wins + self.losses + self.ties

    # ---- measuring PocketOption against the feed -------------------------------

    def _on_po_price(self, symbol: str, price: float) -> None:
        if symbol not in self._offsets:
            return
        now = time.time()
        self._po_price[symbol] = price
        self._po_time[symbol] = now
        mid = self._feed_mid.get(symbol)
        if mid is not None:
            self._offsets[symbol].append(mid - price)

    def _baseline(self, symbol: str) -> float | None:
        samples = self._offsets[symbol]
        return statistics.median(samples) if len(samples) >= MIN_OFFSET_SAMPLES else None

    @staticmethod
    def _toward(action: str, value: float) -> float:
        return value if action == "call" else -value

    def _age_ms(self, stamp: float | None, now: float) -> float | None:
        if not stamp:
            return None
        return max(0.0, (now - stamp) * 1000)

    def _correlated_stake(self, symbol: str, action: str) -> float:
        side = usd_move(symbol, action)
        if not side:
            return 0.0
        total = 0.0
        for trade in list(self._pending.values()) + list(self._open.values()):
            if usd_move(trade.symbol, trade.action) == side:
                total += trade.amount
        return total

    # ---- order life cycle -------------------------------------------------------

    def _on_open(self, data: dict) -> None:
        trade = self._pending.pop(request_key(data.get("requestId")), None)
        if trade is None:
            return
        trade.open_time = time.time()
        trade.open_ms = (trade.open_time - trade.sent) * 1000
        opened_at = data.get("openPrice")
        point = trade.point or point_of(trade.symbol)
        if opened_at is not None and trade.baseline is not None:
            gap = trade.feed_price - trade.baseline - float(opened_at)
            trade.edge = self._toward(trade.action, gap) / point
        elif opened_at is None and not self._warned_no_price:
            self._warned_no_price = True
            log.warning("order reply has no openPrice; fields were: %s", sorted(data))
        if data.get("id") is not None:
            self._open[str(data["id"])] = trade
        log.info("opened %s in %.0f ms%s", trade.symbol, trade.open_ms,
                 "" if trade.edge is None else f", lead remaining {trade.edge:+.1f} pts")

    def _on_fail(self, data: dict) -> None:
        key = request_key(data.get("requestId"))
        trade = self._pending.pop(key, None) if key else None
        if trade is None and len(self._pending) == 1:
            # Some fail replies omit requestId; drop the only waiting order.
            trade = self._pending.pop(next(iter(self._pending)))
        if trade is None:
            log.error("order failed and no pending trade matched")
            return
        self.gate.unmark()
        log.error("order failed for %s %s; not counted as finished", trade.symbol, trade.action)

    def _on_close(self, deal_id, profit: float) -> None:
        if profit > 0:
            self.wins += 1
        elif profit < 0:
            self.losses += 1
        else:
            self.ties += 1
        self.profit += profit
        self.gate.session_pnl = self.profit
        trade = self._open.pop(str(deal_id), None)
        if trade is not None:
            trade.profit = profit
            self._save(trade)
        decided = self.wins + self.losses
        rate = 100 * self.wins / decided if decided else 0.0
        label = "WIN " if profit > 0 else "LOSS" if profit < 0 else "TIE "
        log.info("%s %+.2f | session %+.2f | win rate %.0f%% (%d+/%d-/%d=)",
                 label, profit, self.profit, rate, self.wins, self.losses, self.ties)

    def _save(self, trade: Trade) -> None:
        if not self._trades_file:
            return
        path = Path(self._trades_file)
        new = not path.exists()
        with path.open("a", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            if new:
                w.writerow(TRADE_HEADER)
            fmt = lambda v, n=1: "" if v is None else round(v, n)
            w.writerow([trade.when, trade.symbol, trade.action, trade.amount, trade.impulse,
                        trade.need, fmt(trade.behind), fmt(trade.open_ms, 0), fmt(trade.edge),
                        fmt(trade.profit, 2),
                        fmt(trade.signal_time, 3), fmt(trade.sent, 3), fmt(trade.open_time, 3),
                        fmt(trade.edge)])

    # ---- main loop --------------------------------------------------------------

    def _finished(self) -> bool:
        balance = self.client.balance
        if self.cfg.take_profit and balance is not None and balance >= self.cfg.take_profit:
            log.info("take profit reached (balance %.2f), stopping", balance)
            return True
        if self.cfg.stop_loss and balance is not None and balance <= self.cfg.stop_loss:
            log.info("stop loss reached (balance %.2f), stopping", balance)
            return True
        if self.cfg.daily_loss_cap and self.profit <= -self.cfg.daily_loss_cap:
            log.info("daily loss cap reached (session %.2f), stopping", self.profit)
            return True
        if self.gate.opened >= self.cfg.max_orders:
            log.info("order limit reached (%d), stopping", self.gate.opened)
            return True
        return False

    async def _trade_loop(self) -> None:
        await self.client.ready.wait()
        if self.vol_feed is not None:
            await self.vol_feed.ready.wait()
        if any(not self.strategy.ready(s) for s in self.cfg.symbols):
            wait = self.cfg.bar_seconds * (self.cfg.bar_count + 1)
            log.info("measuring volatility; pairs become tradable within about %d seconds", wait)
        while not self._finished():
            ticks = await asyncio.to_thread(self.feed.poll)
            now = time.time()
            for symbol, bid, ask, point in ticks:
                signal = self.strategy.on_feed(symbol, bid, ask, now, point)
                self._feed_mid[symbol] = round((bid + ask) / 2, 5 if point < 0.001 else 3)
                self._feed_time[symbol] = now
                if symbol not in self._announced and self.strategy.ready(symbol):
                    self._announced.add(symbol)
                    log.info("%s ready, needs an impulse of %d points", symbol, self.strategy.need[symbol])
                if signal is None:
                    continue
                baseline = self._baseline(symbol)
                po_price = self._po_price.get(symbol)
                behind = None
                pt = signal.point or point_of(symbol, point)
                if baseline is not None and po_price is not None:
                    gap = signal.price - baseline - po_price
                    behind = self._toward(signal.action, gap) / pt
                amount = self.cfg.amount(self.client.balance) if self.client.balance else 0.0
                skip = self.gate.check(
                    now, self.client.balance, self.client.payouts.get(symbol),
                    self.client.enabled.get(symbol, False),
                    symbol=symbol, impulse=signal.impulse, gap=behind,
                    po_age_ms=self._age_ms(self._po_time.get(symbol), now),
                    feed_age_ms=self._age_ms(self._feed_time.get(symbol), now),
                    usd_agree=self.strategy.usd_agree(symbol, signal.action, now),
                    correlated_stake=self._correlated_stake(symbol, signal.action),
                    amount=amount)
                if skip:
                    if skip != "pause":
                        log.debug("skip %s %s: %s", symbol, signal.action, skip)
                    continue

                trade = Trade(time.strftime("%Y-%m-%d %H:%M:%S"), symbol, signal.action, amount,
                              signal.impulse, signal.need, signal.price, baseline, behind,
                              sent=now, signal_time=now, point=pt)
                self.trades.append(trade)
                self.gate.mark(now)
                log.info("%s %s %s amount=%.2f impulse=%d pts (need %d), PocketOption %s",
                         "ORDER" if self.live else "signal (dry run)", symbol,
                         signal.action.upper(), amount, signal.impulse, signal.need,
                         "lag unknown" if behind is None else f"behind by {behind:+.1f} pts")
                if self.live:
                    trade.sent = time.time()
                    request_id = await self.client.open_order(symbol, amount, signal.action, self.cfg.expiry)
                    trade.request_id = request_key(request_id)
                    self._pending[trade.request_id] = trade
            await asyncio.sleep(0.005)

    def summary(self) -> list[str]:
        """Plain-language lines about whether a speed advantage showed up."""
        lines = []
        behind = [t.behind for t in self.trades if t.behind is not None]
        if behind:
            share = 100 * sum(b > 0 for b in behind) / len(behind)
            lines.append(f"at signal: PocketOption was behind by {statistics.mean(behind):+.1f} pts on average "
                         f"(behind in {share:.0f}% of {len(behind)} signals)")
        opened = [t.open_ms for t in self.trades if t.open_ms is not None]
        if opened:
            lines.append(f"orders took {statistics.mean(opened):.0f} ms on average to open "
                         f"(slowest {max(opened):.0f} ms)")
        edges = [t for t in self.trades if t.edge is not None]
        if edges:
            mean_edge = statistics.mean(t.edge for t in edges)
            lines.append(f"at open: lead remaining {mean_edge:+.1f} pts on average over {len(edges)} orders")
            for label, group in (("lead above 0", [t for t in edges if t.edge > 0]),
                                 ("lead 0 or below", [t for t in edges if t.edge <= 0])):
                decided = [t for t in group if t.profit is not None and t.profit != 0]
                if decided:
                    wins = sum(t.profit > 0 for t in decided)
                    lines.append(f"  {label}: {wins} wins out of {len(decided)} "
                                 f"({100 * wins / len(decided):.0f}%)")
        return lines

    async def run(self, seconds: float | None = None) -> None:
        self.feed.start()
        client_task = asyncio.create_task(self.client.run())
        trade_task = asyncio.create_task(self._trade_loop())
        vol_task = asyncio.create_task(self.vol_feed.run()) if self.vol_feed is not None else None
        tasks = {client_task, trade_task}
        if vol_task:
            tasks.add(vol_task)
        try:
            await asyncio.wait(tasks, timeout=seconds, return_when=asyncio.FIRST_COMPLETED)
            for task in tasks:
                if task.done() and not task.cancelled() and task.exception():
                    raise task.exception()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self.feed.stop()
