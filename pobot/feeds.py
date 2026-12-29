"""Price feeds. Each returns ticks as (symbol, bid, ask, point) from poll()."""
from __future__ import annotations

import random
import sys

from .config import Config, MT5Spec

Tick = tuple[str, float, float, float]


def mt5_missing_message() -> str:
    return (
        "MetaTrader 5 is not available in this Python.\n"
        "Live trading and recording need Windows, a logged-in MetaTrader 5 terminal,\n"
        "and the MetaTrader5 package (pip install MetaTrader5).\n"
        "On this computer you can still run: python -m unittest discover -s tests\n"
        "and: python run.py --simulate"
    )


def import_mt5():
    try:
        import MetaTrader5 as mt5
    except ImportError as exc:
        raise SystemExit(mt5_missing_message()) from exc
    return mt5


class MT5Feed:
    """Reads ticks from a MetaTrader 5 terminal installed on this PC."""

    def __init__(self, cfg: Config, spec: MT5Spec | None = None):
        self.cfg = cfg
        self.spec = spec or (cfg.mt5_feeds[0] if cfg.mt5_feeds else MT5Spec())
        self.name = self.spec.name
        self._mt5 = None
        self._names: dict[str, str] = {}
        self._points: dict[str, float] = {}
        self._last: dict[str, int] = {}
        self.last_tick_time: dict[str, float] = {}

    def start(self) -> None:
        mt5 = import_mt5()
        kwargs = {}
        if self.spec.path:
            kwargs["path"] = self.spec.path
        if self.spec.login:
            kwargs.update({"login": int(self.spec.login), "password": self.spec.password,
                           "server": self.spec.server})
        error = None
        for attempt in range(3):          # the terminal can take a while to answer
            if mt5.initialize(timeout=30000, **kwargs):
                break
            error = mt5.last_error()
            mt5.shutdown()
        else:
            raise SystemExit(
                f"Could not reach MetaTrader 5 ({self.name}): {error}\n"
                "Open the MetaTrader 5 terminal, wait until it is logged in to an account\n"
                "(connection speed shown bottom-right), then run this again.")
        self._mt5 = mt5
        suffix = self.spec.symbol_suffix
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
            self.last_tick_time[sym] = tick.time_msc / 1000 if tick.time_msc else 0.0
            ticks.append((sym, tick.bid, tick.ask, self._points[sym]))
        return ticks

    def point(self, symbol: str) -> float:
        return self._points.get(symbol, 0.0)

    def stop(self) -> None:
        if self._mt5:
            self._mt5.shutdown()
            self._mt5 = None


class MultiMT5Feed:
    """Polls one or more MT5 terminals. Extra terminals need their own path.

    The official MetaTrader5 package talks to one terminal at a time, so extra
    feeds are read by switching. That is fine for recording and comparison;
    live signals should stay on the feed named in settings.
    """

    def __init__(self, cfg: Config, symbols: list[str] | None = None):
        self.cfg = cfg
        self.symbols = symbols or cfg.symbols
        self.feeds = [MT5Feed(cfg, spec) for spec in cfg.mt5_feeds] or [MT5Feed(cfg)]
        self.last_tick_time: dict[str, float] = {}

    def start(self) -> None:
        for feed in self.feeds:
            feed.cfg.symbols = self.symbols
            feed.start()
            if len(self.feeds) > 1:
                feed.stop()          # leave the process free to open the next terminal

    def poll_all(self) -> dict[str, list[Tick]]:
        out: dict[str, list[Tick]] = {}
        for feed in self.feeds:
            if len(self.feeds) > 1:
                feed.start()
            out[feed.name] = feed.poll()
            if len(self.feeds) > 1:
                feed.stop()
        primary = self.cfg.signal_feed if self.cfg.signal_feed in out else self.feeds[0].name
        for tick in out.get(primary, []):
            self.last_tick_time[tick[0]] = __import__("time").time()
        return out

    def poll(self) -> list[Tick]:
        all_ticks = self.poll_all()
        if self.cfg.signal_feed in all_ticks:
            return all_ticks[self.cfg.signal_feed]
        return next(iter(all_ticks.values()), [])

    def stop(self) -> None:
        for feed in self.feeds:
            feed.stop()


class SimFeed:
    """Random-walk prices for offline testing. No network, no MT5."""

    def __init__(self, cfg: Config, seed: int = 1):
        self.cfg = cfg
        self._rng = random.Random(seed)
        self._mid = {s: (150.0 if s.endswith("JPY") else 1.1) for s in cfg.symbols}
        self.listener = None  # called with (symbol, mid) on every tick
        self.last_tick_time: dict[str, float] = {}

    def start(self) -> None:
        pass

    def poll(self) -> list[Tick]:
        import time
        ticks = []
        now = time.time()
        for sym in self.cfg.symbols:
            if self._rng.random() > 0.3:
                continue
            point = 0.001 if sym.endswith("JPY") else 0.00001
            jump = self._rng.choice([-1, 1]) * (25 if self._rng.random() < 0.05 else 1)
            self._mid[sym] += jump * point
            mid = self._mid[sym]
            ticks.append((sym, mid - 2 * point, mid + 2 * point, point))
            self.last_tick_time[sym] = now
            if self.listener:
                self.listener(sym, mid)
        return ticks

    def point(self, symbol: str) -> float:
        return 0.001 if symbol.endswith("JPY") else 0.00001

    def stop(self) -> None:
        pass


def platform_note() -> str:
    if sys.platform != "win32":
        return "This computer is not Windows; live MT5 trading will not work here."
    return ""
