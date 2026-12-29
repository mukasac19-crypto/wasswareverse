"""Optional IQ Option prices, used only when credentials are set.

IQ Option has no official public API. This client speaks the same websocket
channels the website uses, and only for reading prices. It never places orders.
Leave IQOption.ssid empty to keep this switched off.

Two streams are recorded:
  * 1-second candles, for the original volatility table
  * live bid/ask ticks, for impulse signals and lag tests

Do not log or print the ssid, email, or password.
"""
from __future__ import annotations

import asyncio
import json
import logging
import ssl
import threading
import time
from collections import deque

from .config import Config

log = logging.getLogger("iq")

IQ_URL = "wss://iqoption.com/echo/websocket"
# Exnova's open-source clients use the same Quadcode websocket path on this host.
EXNOVA_URL = "wss://ws.trade.exnova.com/echo/websocket"


def is_otc(symbol: str) -> bool:
    text = symbol.upper().replace("-", "_")
    return text.endswith("_OTC") or "OTC" in text

# Public instrument ids used by the IQ Option candle and quote streams.
ACTIVE_IDS = {
    "EURUSD": 1, "EURGBP": 2, "GBPUSD": 5, "USDJPY": 6, "AUDCAD": 7,
    "USDCHF": 72, "AUDUSD": 99, "USDCAD": 100, "AUDJPY": 101, "GBPCAD": 102,
    "GBPCHF": 103, "EURCAD": 105, "CADCHF": 107, "EURAUD": 108, "AUDCHF": 943,
    "EURCHF": 946,
}
ID_TO_SYMBOL = {v: k for k, v in ACTIVE_IDS.items()}


def _tls_context() -> ssl.SSLContext:
    try:
        import truststore
        return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    except ImportError:
        return ssl.create_default_context()


def point_for(symbol: str) -> float:
    return 0.001 if "JPY" in symbol else 0.00001


def symbol_of(active) -> str | None:
    if active is None:
        return None
    if isinstance(active, str):
        name = active.upper().replace("-", "").replace("/", "")
        if is_otc(name):
            return None
        if name in ACTIVE_IDS:
            return name
    try:
        return ID_TO_SYMBOL.get(int(active))
    except (TypeError, ValueError):
        return None


def parse_tick(msg: dict) -> tuple[str, float, float] | None:
    """Read a live bid/ask from a candle or quote message. Returns None if incomplete."""
    if not isinstance(msg, dict):
        return None
    symbol = symbol_of(msg.get("active_id", msg.get("active", msg.get("symbol"))))
    if not symbol:
        return None
    bid = msg.get("bid")
    ask = msg.get("ask")
    price = msg.get("price")
    if isinstance(price, dict):
        bid = bid if bid is not None else price.get("bid")
        ask = ask if ask is not None else price.get("ask")
    value = msg.get("value", msg.get("close"))
    try:
        if bid is None and ask is None and value is not None:
            bid = ask = float(value)
        elif bid is None:
            bid = float(ask)
        elif ask is None:
            ask = float(bid)
        else:
            bid, ask = float(bid), float(ask)
    except (TypeError, ValueError):
        return None
    return symbol, bid, ask


class IQClient:
    """Reads 1-second candles and live ticks. Starts only when an ssid is set.

    Exnova reuses this class with its own host and ssid. The subscribe and
    candle/quote message names match the public IQ Option / Exnova clients.
    """

    def __init__(self, cfg: Config, url: str = IQ_URL, ssid: str | None = None,
                 label: str = "IQ Option"):
        self.cfg = cfg
        self.url = url
        self.ssid = cfg.iq_ssid if ssid is None else ssid
        self.label = label
        self.on_candle = lambda symbol, t, open_, high, low, close: None
        self.on_tick = lambda symbol, bid, ask, point: None
        self.ready = asyncio.Event()
        self._ws = None
        self._last_tick: dict[str, tuple[float, float]] = {}

    async def run(self) -> None:
        if not self.ssid:
            log.info("%s is off (no ssid configured)", self.label)
            return
        import websockets

        while True:
            try:
                async with websockets.connect(self.url, ssl=_tls_context(), ping_interval=20) as ws:
                    self._ws = ws
                    await self._auth(ws)
                    await self._subscribe(ws)
                    self.ready.set()
                    async for raw in ws:
                        self._on_message(raw)
            except Exception as exc:
                log.warning("%s connection lost (%s), reconnecting in 3s",
                            self.label, type(exc).__name__)
            self.ready.clear()
            self._ws = None
            await asyncio.sleep(3)

    async def _auth(self, ws) -> None:
        if self.ssid:
            await ws.send(json.dumps({"name": "ssid", "msg": self.ssid}))
            return
        raise RuntimeError(
            f"{self.label} needs an ssid in settings.json. "
            "Email/password login is not implemented; copy the ssid from a logged-in browser.")

    async def _subscribe(self, ws) -> None:
        symbols = list(self.cfg.symbols)
        for extra in ("EURUSD", "GBPUSD", "AUDUSD", "USDCAD", "USDCHF", "USDJPY"):
            if extra not in symbols:
                symbols.append(extra)
        for symbol in symbols:
            active = ACTIVE_IDS.get(symbol)
            if not active:
                continue
            await ws.send(json.dumps({
                "name": "subscribeMessage",
                "msg": {"name": "candle-generated",
                        "params": {"routingFilters": {"active_id": active, "size": 1}}},
            }))
            await ws.send(json.dumps({
                "name": "subscribeMessage",
                "msg": {"name": "quote-generated",
                        "params": {"routingFilters": {"active_id": active}}},
            }))
        log.info("subscribed to %s 1-second candles and live quotes", self.label)

    def _emit_tick(self, msg: dict) -> None:
        parsed = parse_tick(msg)
        if not parsed:
            return
        symbol, bid, ask = parsed
        if is_otc(symbol):
            return
        if self._last_tick.get(symbol) == (bid, ask):
            return
        self._last_tick[symbol] = (bid, ask)
        self.on_tick(symbol, bid, ask, point_for(symbol))

    def _on_message(self, raw) -> None:
        try:
            message = json.loads(raw)
        except (TypeError, ValueError):
            return
        name = message.get("name")
        msg = message.get("msg") or {}
        if name == "quote-generated":
            self._emit_tick(msg if isinstance(msg, dict) else {})
            return
        if name != "candle-generated" or not isinstance(msg, dict):
            return
        symbol = symbol_of(msg.get("active_id"))
        if not symbol:
            return
        try:
            self.on_candle(symbol, float(msg["from"]), float(msg["open"]),
                           float(msg["max"]), float(msg["min"]), float(msg["close"]))
        except (KeyError, TypeError, ValueError):
            pass
        self._emit_tick(msg)


class IQFeed:
    """Live IQ Option ticks with the same poll() shape as MT5Feed."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.client = IQClient(cfg)
        self._ticks: deque = deque()
        self._lock = threading.Lock()
        self.last_tick_time: dict[str, float] = {}
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self.client.on_tick = self._on_tick

    def _on_tick(self, symbol: str, bid: float, ask: float, point: float) -> None:
        with self._lock:
            self._ticks.append((symbol, bid, ask, point))
            self.last_tick_time[symbol] = time.time()

    def start(self) -> None:
        if not self.cfg.iq_ready():
            raise SystemExit(
                "IQ Option signal feed needs IQOption.ssid in settings.json.")
        if self._thread and self._thread.is_alive():
            return

        def runner() -> None:
            self._loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self._loop)
            self._loop.run_until_complete(self.client.run())

        self._thread = threading.Thread(target=runner, name="iq-feed", daemon=True)
        self._thread.start()

    def poll(self) -> list:
        with self._lock:
            ticks = list(self._ticks)
            self._ticks.clear()
        return ticks

    def point(self, symbol: str) -> float:
        return point_for(symbol)

    def stop(self) -> None:
        loop = self._loop
        if loop is not None:
            loop.call_soon_threadsafe(loop.stop)


class FakeIQ:
    """Offline stand-in that turns mid prices into 1-second candles and ticks."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.on_candle = lambda symbol, t, open_, high, low, close: None
        self.on_tick = lambda symbol, bid, ask, point: None
        self.ready = asyncio.Event()
        self._bucket: dict[str, list] = {}

    def on_mid(self, symbol: str, mid: float, t: float) -> None:
        point = point_for(symbol)
        self.on_tick(symbol, mid - 2 * point, mid + 2 * point, point)
        bucket = int(t)
        state = self._bucket.get(symbol)
        if state is None or state[0] != bucket:
            if state is not None:
                self.on_candle(symbol, float(state[0]), state[1], state[2], state[3], state[4])
            self._bucket[symbol] = [bucket, mid, mid, mid, mid]
            return
        state[2] = max(state[2], mid)
        state[3] = min(state[3], mid)
        state[4] = mid

    async def run(self) -> None:
        self.ready.set()
        while True:
            await asyncio.sleep(0.05)
