"""Optional IQ Option 1-second candles, used only when credentials are set.

IQ Option has no official public API. This client speaks the same websocket
candle channel the website uses, and only for reading prices. It never places
orders. Leave IQOption.ssid empty to keep this switched off.

Do not log or print the ssid, email, or password.
"""
from __future__ import annotations

import asyncio
import json
import logging
import ssl

from .config import Config

log = logging.getLogger("iq")

IQ_URL = "wss://iqoption.com/echo/websocket"

# Public instrument ids used by the IQ Option candle stream.
ACTIVE_IDS = {
    "EURUSD": 1, "EURGBP": 2, "USDJPY": 6, "AUDCAD": 7, "USDCHF": 72,
    "AUDUSD": 99, "USDCAD": 100, "AUDJPY": 101, "GBPCAD": 102, "GBPCHF": 103,
    "EURCAD": 105, "CADCHF": 107, "EURAUD": 108, "AUDCHF": 943, "EURCHF": 946,
}
ID_TO_SYMBOL = {v: k for k, v in ACTIVE_IDS.items()}


def _tls_context() -> ssl.SSLContext:
    try:
        import truststore
        return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    except ImportError:
        return ssl.create_default_context()


class IQClient:
    """Reads 1-second candles. Starts only when Config.iq_ready() is true."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.on_candle = lambda symbol, t, open_, high, low, close: None
        self.ready = asyncio.Event()
        self._ws = None

    async def run(self) -> None:
        if not self.cfg.iq_ready():
            log.info("IQ Option candles are off (no credentials configured)")
            return
        import websockets

        while True:
            try:
                async with websockets.connect(IQ_URL, ssl=_tls_context(), ping_interval=20) as ws:
                    self._ws = ws
                    await self._auth(ws)
                    await self._subscribe(ws)
                    self.ready.set()
                    async for raw in ws:
                        self._on_message(raw)
            except Exception as exc:
                log.warning("IQ Option connection lost (%s), reconnecting in 3s", type(exc).__name__)
            self.ready.clear()
            self._ws = None
            await asyncio.sleep(3)

    async def _auth(self, ws) -> None:
        if self.cfg.iq_ssid:
            await ws.send(json.dumps({"name": "ssid", "msg": self.cfg.iq_ssid}))
            return
        # Email/password login is broker-specific and easy to get wrong; ssid is preferred.
        raise RuntimeError(
            "IQ Option needs IQOption.ssid in settings.json. "
            "Email/password login is not implemented; copy the ssid from a logged-in browser.")

    async def _subscribe(self, ws) -> None:
        for symbol in self.cfg.symbols:
            active = ACTIVE_IDS.get(symbol)
            if not active:
                continue
            await ws.send(json.dumps({
                "name": "subscribeMessage",
                "msg": {"name": "candle-generated",
                        "params": {"routingFilters": {"active_id": active, "size": 1}}},
            }))
        log.info("subscribed to IQ Option 1-second candles")

    def _on_message(self, raw) -> None:
        try:
            message = json.loads(raw)
        except (TypeError, ValueError):
            return
        if message.get("name") != "candle-generated":
            return
        msg = message.get("msg") or {}
        symbol = ID_TO_SYMBOL.get(int(msg.get("active_id", 0)))
        if not symbol:
            return
        try:
            self.on_candle(symbol, float(msg["from"]), float(msg["open"]),
                           float(msg["max"]), float(msg["min"]), float(msg["close"]))
        except (KeyError, TypeError, ValueError):
            return


class FakeIQ:
    """Offline stand-in that turns mid prices into 1-second candles."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.on_candle = lambda symbol, t, open_, high, low, close: None
        self.ready = asyncio.Event()
        self._bucket: dict[str, list] = {}

    def on_mid(self, symbol: str, mid: float, t: float) -> None:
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
