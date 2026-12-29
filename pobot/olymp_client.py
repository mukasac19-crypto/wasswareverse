"""Read-only Olymp Trade quotes. Never places orders.

Olymp Trade publishes no official API. The messages here follow public
open-source clients:
  * websocket wss://ws.olymptrade.com/otp
  * Cookie access_token=...
  * subscribe with events 12 and 280, payload [{"pair": "EURUSD"}]
  * ticks arrive as event 1, items {p: pair, q: price, t: timestamp}
  * keep-alive ping is event 90

Assumptions, documented because the protocol is unofficial:
  * Live pairs are plain names such as EURUSD. OTC names contain OTC and are skipped.
  * A tick carries one price q, so bid and ask are both stored as that price.
  * The help centre says quotes refresh up to about 4 times a second. This
    recorder saves whatever arrives and leaves the measured rate to peek.py.

Leave OlympTrade.accessToken empty to keep this switched off.
Do not log or print the access token.
"""
from __future__ import annotations

import asyncio
import json
import logging
import ssl

from .config import Config
from .iq_client import is_otc, point_for

log = logging.getLogger("olymp")

OLYMP_URL = (
    "wss://ws.olymptrade.com/otp?cid_ver=1"
    "&cid_app=web%40OlympTrade%402025.2.26123%4026123"
    "&cid_device=%40%40desktop&cid_os=windows%4010"
)


def _tls_context() -> ssl.SSLContext:
    try:
        import truststore
        return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    except ImportError:
        return ssl.create_default_context()


def normalize_pair(pair: str) -> str | None:
    """Turn EURUSD, EUR/USD, or EURUSD_OTC into a live symbol, or None to skip."""
    if not pair:
        return None
    text = str(pair).upper().replace("/", "").replace("-", "_")
    if is_otc(text):
        return None
    return text.replace("_", "")


def parse_ticks(message) -> list[tuple[str, float, float | None]]:
    """Read event-1 ticks from one Olymp Trade websocket message."""
    frames = message if isinstance(message, list) else [message]
    out = []
    for frame in frames:
        if not isinstance(frame, dict) or int(frame.get("e", 0) or 0) != 1:
            continue
        rows = frame.get("d") or []
        if isinstance(rows, dict):
            rows = [rows]
        for row in rows:
            if not isinstance(row, dict):
                continue
            symbol = normalize_pair(row.get("p", ""))
            if not symbol:
                continue
            try:
                price = float(row["q"])
            except (KeyError, TypeError, ValueError):
                continue
            stamp = row.get("t")
            try:
                server_time = float(stamp) if stamp is not None else None
            except (TypeError, ValueError):
                server_time = None
            out.append((symbol, price, server_time))
    return out


def subscribe_messages(pair: str) -> list[str]:
    """The two subscribe frames public clients send for one live pair."""
    return [
        json.dumps([{"t": 2, "e": 12, "d": [{"pair": pair}]}]),
        json.dumps([{"t": 2, "e": 280, "d": [{"pair": pair}]}]),
    ]


class OlympClient:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.on_tick = lambda symbol, bid, ask, point: None
        self.ready = asyncio.Event()

    async def run(self) -> None:
        token = self.cfg.olymp_token
        if not token:
            log.info("Olymp Trade is off (no access token configured)")
            return
        import websockets

        headers = {
            "Origin": "https://olymptrade.com",
            "Cookie": f"access_token={token}",
        }
        symbols = list(dict.fromkeys(["EURUSD", "USDCHF", *self.cfg.symbols]))
        while True:
            try:
                try:
                    conn = websockets.connect(
                        OLYMP_URL, ssl=_tls_context(), additional_headers=headers, ping_interval=None)
                except TypeError:
                    conn = websockets.connect(
                        OLYMP_URL, ssl=_tls_context(), extra_headers=headers, ping_interval=None)
                async with conn as ws:
                    for symbol in symbols:
                        for text in subscribe_messages(symbol):
                            await ws.send(text)
                    self.ready.set()
                    log.info("subscribed to Olymp Trade live quotes")
                    ping = asyncio.create_task(self._ping(ws))
                    try:
                        async for raw in ws:
                            self._on_message(raw)
                    finally:
                        ping.cancel()
            except Exception as exc:
                log.warning("Olymp Trade connection lost (%s), reconnecting in 3s", type(exc).__name__)
            self.ready.clear()
            await asyncio.sleep(3)

    async def _ping(self, ws) -> None:
        while True:
            await asyncio.sleep(25)
            await ws.send(json.dumps([{"t": 2, "e": 90, "d": {}}]))

    def _on_message(self, raw) -> None:
        try:
            message = json.loads(raw)
        except (TypeError, ValueError):
            return
        for symbol, price, _server_time in parse_ticks(message):
            point = point_for(symbol)
            self.on_tick(symbol, price, price, point)
