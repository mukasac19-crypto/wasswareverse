"""Price feeds. Each returns ticks as (symbol, bid, ask, point) from poll()."""
from __future__ import annotations

import random

from .config import Config

Tick = tuple[str, float, float, float]


class MT5Feed:
    """Reads ticks from a MetaTrader 5 terminal installed on this PC."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self._mt5 = None
        self._names: dict[str, str] = {}
        self._points: dict[str, float] = {}
        self._last: dict[str, int] = {}

    def start(self) -> None:
        import MetaTrader5 as mt5  # imported here so simulation needs no MT5

        m = self.cfg.mt5
        kwargs = {}
        if m.get("login"):
            kwargs = {"login": int(m["login"]), "password": m.get("pass", ""), "server": m.get("server", "")}
        for attempt in range(3):          # the terminal can take a while to answer
            if mt5.initialize(timeout=30000, **kwargs):
                break
            error = mt5.last_error()
            mt5.shutdown()
        else:
            raise SystemExit(
                f"Could not reach MetaTrader 5: {error}\n"
                "Open the MetaTrader 5 terminal, wait until it is logged in to an account\n"
                "(connection speed shown bottom-right), then run this again.")
        self._mt5 = mt5
        suffix = m.get("symbolSuffix", "")
        for sym in self.cfg.symbols:
            name = sym + suffix
            info = mt5.symbol_info(name) if mt5.symbol_select(name, True) else None
            if info is None:
                raise RuntimeError(f"MT5 symbol not available: {name}")
            self._names[sym] = name
            self._points[sym] = info.point

    def poll(self) -> list[Tick]:
        ticks = []
        for sym, name in self._names.items():
            tick = self._mt5.symbol_info_tick(name)
            if tick is None or tick.time_msc == self._last.get(sym):
                continue
            self._last[sym] = tick.time_msc
            ticks.append((sym, tick.bid, tick.ask, self._points[sym]))
        return ticks

    def stop(self) -> None:
        if self._mt5:
            self._mt5.shutdown()


class SimFeed:
    """Random-walk prices for offline testing. No network, no MT5."""

    def __init__(self, cfg: Config, seed: int = 1):
        self.cfg = cfg
        self._rng = random.Random(seed)
        self._mid = {s: (150.0 if s.endswith("JPY") else 1.1) for s in cfg.symbols}
        self.listener = None  # called with (symbol, mid) on every tick

    def start(self) -> None:
        pass

    def poll(self) -> list[Tick]:
        ticks = []
        for sym in self.cfg.symbols:
            if self._rng.random() > 0.3:
                continue
            point = 0.001 if sym.endswith("JPY") else 0.00001
            jump = self._rng.choice([-1, 1]) * (25 if self._rng.random() < 0.05 else 1)
            self._mid[sym] += jump * point
            mid = self._mid[sym]
            ticks.append((sym, mid - 2 * point, mid + 2 * point, point))
            if self.listener:
                self.listener(sym, mid)
        return ticks

    def stop(self) -> None:
        pass
