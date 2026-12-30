"""PocketOption websocket client, plus an offline fake for simulation.

PocketOption publishes no API. The messages here are the ones the original
program sends and reads: auth, the "ps" keep-alive, updateAssets (payout at
position 5, enabled flag at position 14), successupdateBalance, openOrder and
its success / fail / close replies.
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import ssl
import time
from collections import deque

from .config import Config

log = logging.getLogger("po")


class AuthError(RuntimeError):
    pass


def _tls_context() -> ssl.SSLContext:
    """Verify certificates the way the browser does, using the operating system's store.

    Python's bundled verification can fail with "unable to get local issuer
    certificate" when a server does not send its full chain. Verification stays on.
    """
    try:
        import truststore
        return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    except ImportError:
        return ssl.create_default_context()


DEFAULT_USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/157.0.0.0 Safari/537.36")


def user_agent_for(cfg: Config) -> str:
    """The browser identity to send when connecting.

    A real-account session ("ci_session") records the browser it was created in,
    and PocketOption rejects it when the connection claims to be something else
    (the original program also sent a configured userAgent). Order of preference:
    the "userAgent" setting, the browser named inside the session, a stock Chrome.
    """
    if cfg.user_agent:
        return cfg.user_agent
    found = re.search(r's:10:"user_agent";s:\d+:"(.*?)";', cfg.session)
    return found.group(1) if found else DEFAULT_USER_AGENT


def request_key(value) -> str:
    """Compare request ids as text so 12 and "12" still match."""
    return "" if value is None else str(value)


def normalize_po_symbol(name) -> str:
    """EUR/AUD, eur-aud and EURAUD all mean the same live pair."""
    text = "" if name is None else str(name).strip().upper()
    return text.replace("/", "").replace("-", "").replace(" ", "")


def is_otc_symbol(name) -> bool:
    text = normalize_po_symbol(name)
    return text.endswith("_OTC") or text.endswith("OTC")


def live_catalog(assets) -> dict[str, tuple[str, int]]:
    """Map a normalized live symbol to the server's exact name and asset id.

    OTC rows are ignored. If the same live name appears twice, the first id wins
    and the caller can see the clash by comparing ids.
    """
    out: dict[str, tuple[str, int]] = {}
    for asset in assets or []:
        try:
            asset_id, symbol = int(asset[0]), str(asset[1])
        except (IndexError, TypeError, ValueError):
            continue
        if is_otc_symbol(symbol):
            continue
        key = normalize_po_symbol(symbol)
        if key and key not in out:
            out[key] = (symbol, asset_id)
    return out


def resolve_po_symbol(wanted: str, catalog: dict[str, tuple[str, int]]) -> tuple[str, int] | None:
    """Return the live catalog name and id for a configured pair, or None."""
    key = normalize_po_symbol(wanted)
    if key.endswith("_OTC"):
        return None
    return catalog.get(key)


class POClient:
    def __init__(self, cfg: Config, log_frames: bool = False):
        self.cfg = cfg
        self.log_frames = log_frames
        self.balance: float | None = None
        self.payouts: dict[str, float] = {}
        self.enabled: dict[str, bool] = {}
        self.ready = asyncio.Event()
        self.on_price = lambda symbol, price: None      # PocketOption's own quote
        self.on_raw_price = None                        # (symbol, server_time, price), for recording
        self.on_open = lambda data: None                # reply to an accepted order
        self.on_fail = lambda data: None                # reply to a rejected order
        self.on_close = lambda deal_id, profit: None
        self.last_price_time: dict[str, float] = {}
        self.asset_ids: dict[str, int] = {}
        self._ws = None
        self._pending_event: str | None = None
        self._next_id = 0
        self._catalog: dict[str, tuple[str, int]] = {}
        self._id_to_symbol: dict[int, str] = {}
        self._stream_to_wanted: dict[str, str] = {}
        self._subscribed: set[str] = set()
        self._authed = False

    async def run(self) -> None:
        import websockets

        headers = {"Origin": "https://pocketoption.com"}
        agent = user_agent_for(self.cfg)
        log.info("connecting to %s as %s", self.cfg.url.split("/")[2], agent[:60])
        opts = {"ping_interval": None, "ssl": _tls_context(), "user_agent_header": agent}
        while True:
            keepalive = None
            try:
                try:
                    conn = websockets.connect(self.cfg.url, additional_headers=headers, **opts)
                except TypeError:  # older websockets releases
                    conn = websockets.connect(self.cfg.url, extra_headers=headers, **opts)
                async with conn as ws:
                    self._ws = ws
                    keepalive = asyncio.create_task(self._keepalive())
                    async for frame in ws:
                        await self._on_frame(frame)
            except AuthError:
                raise
            except Exception as exc:  # network drop: reconnect
                log.warning("connection lost (%s), reconnecting in 3s", exc)
            finally:
                if keepalive:
                    keepalive.cancel()
            self.ready.clear()
            self._ws = None
            self._subscribed.clear()
            self._authed = False
            await asyncio.sleep(3)

    async def _keepalive(self) -> None:
        while True:
            await asyncio.sleep(60)
            if self._ws is not None:
                await self._send('42["ps"]')

    async def _send(self, text: str) -> None:
        if self.log_frames:
            log.debug(">> %s", text if '"auth"' not in text else '42["auth", <hidden>]')
        await self._ws.send(text)

    async def _emit(self, event: str, data) -> None:
        await self._send("42" + json.dumps([event, data]))

    async def _on_frame(self, frame) -> None:
        if self.log_frames:
            log.debug("<< %s", frame[:300] if '"session"' not in str(frame) else "<hidden>")
        if isinstance(frame, bytes):
            event, self._pending_event = self._pending_event, None
            if event:
                try:
                    await self._dispatch(event, json.loads(frame))
                except ValueError:
                    pass
            return
        if frame == "2":                      # engine.io ping
            await self._send("3")
        elif frame.startswith("0"):           # engine.io open
            await self._send("40")
        elif frame.startswith("40"):          # socket.io connected
            await self._emit("auth", {
                "session": self.cfg.session,
                "isDemo": 1 if self.cfg.is_demo else 0,
                "uid": self.cfg.uid,
                "platform": 2,
            })
        elif frame.startswith("451-"):        # event whose payload is the next binary frame
            self._pending_event = json.loads(frame[4:])[0]
        elif frame.startswith("42"):
            body = json.loads(frame[2:])
            await self._dispatch(body[0], body[1] if len(body) > 1 else None)

    async def _dispatch(self, event: str, data) -> None:
        if event == "NotAuthorized":
            raise AuthError("PocketOption rejected the session. Check uid and session in settings.json.")
        if event == "successauth":
            log.info("authenticated (%s)", "demo" if self.cfg.is_demo else "REAL")
            self._authed = True
            # Price stream. Not used for trading decisions, only to measure how far
            # PocketOption's quote lags behind the feed.
            await self._subscribe_symbols()
            self.ready.set()
        elif event == "updateStream":
            now = time.time()
            for item in data or []:
                try:
                    symbol = self._wanted_symbol(item[0])
                    price = float(item[2])
                    if not symbol or is_otc_symbol(symbol):
                        continue
                    self.last_price_time[symbol] = now
                    self.on_price(symbol, price)
                    if self.on_raw_price:
                        self.on_raw_price(symbol, float(item[1]), price)
                except (IndexError, TypeError, ValueError):
                    continue
        elif event == "successupdateBalance":
            if int(data.get("isDemo", 0)) == (1 if self.cfg.is_demo else 0):
                self.balance = float(data["balance"])
        elif event == "updateAssets":
            self._catalog = live_catalog(data)
            self._id_to_symbol = {asset_id: name for name, asset_id in self._catalog.values()}
            for asset in data or []:
                try:
                    symbol = self._wanted_symbol(asset[1]) or str(asset[1])
                    self.payouts[symbol] = float(asset[5])
                    self.enabled[symbol] = bool(asset[14])
                    self.payouts[str(asset[1])] = float(asset[5])
                    self.enabled[str(asset[1])] = bool(asset[14])
                except (IndexError, TypeError, ValueError):
                    continue
            if self._authed:
                await self._subscribe_symbols()
        elif event == "successopenOrder":
            self.on_open(data or {})
        elif event == "failopenOrder":
            payload = data or {}
            log.error("order not opened: %s", payload.get("error", payload))
            self.on_fail(payload)
        elif event == "successcloseOrder":
            for deal in (data or {}).get("deals", []):
                self.on_close(deal.get("id"), float(deal.get("profit", 0)))

    def _wanted_symbol(self, raw) -> str | None:
        """Turn a stream or catalog name, or a numeric asset id, into the configured pair."""
        if raw is None:
            return None
        text = str(raw)
        if text in self._stream_to_wanted:
            return self._stream_to_wanted[text]
        try:
            asset_id = int(raw)
        except (TypeError, ValueError):
            asset_id = None
        if asset_id is not None and asset_id in self._id_to_symbol:
            text = self._id_to_symbol[asset_id]
            if text in self._stream_to_wanted:
                return self._stream_to_wanted[text]
        key = normalize_po_symbol(text)
        for wanted in self.cfg.symbols:
            if normalize_po_symbol(wanted) == key:
                return wanted
        return text

    async def _subscribe_symbols(self) -> None:
        """Subscribe each configured pair to the live catalog asset, once per asset id."""
        claimed: dict[int, str] = {}
        for wanted in self.cfg.symbols:
            resolved = resolve_po_symbol(wanted, self._catalog) if self._catalog else (wanted, None)
            if self._catalog and resolved is None:
                log.warning("%s is not a live PocketOption asset on this account; not subscribed", wanted)
                continue
            asset, asset_id = resolved
            if asset_id is not None and asset_id in claimed and claimed[asset_id] != wanted:
                log.warning("%s and %s both map to PocketOption asset %s (id %s); skipping %s",
                            claimed[asset_id], wanted, asset, asset_id, wanted)
                continue
            if asset_id is not None:
                claimed[asset_id] = wanted
                self.asset_ids[wanted] = asset_id
            self._stream_to_wanted[asset] = wanted
            self._stream_to_wanted[wanted] = wanted
            self._stream_to_wanted[normalize_po_symbol(asset)] = wanted
            if asset_id is not None:
                self._stream_to_wanted[str(asset_id)] = wanted
            if asset in self._subscribed:
                continue
            # subscribeSymbol starts the price stream. changeSymbol and subfor match
            # the chart subscription the site itself sends.
            await self._emit("subscribeSymbol", asset)
            await self._emit("changeSymbol", {"asset": asset, "period": 1})
            await self._emit("subfor", asset)
            self._subscribed.add(asset)
            if asset != wanted:
                log.info("%s subscribed as PocketOption asset %s", wanted, asset)

    async def open_order(self, symbol: str, amount: float, action: str, duration: int) -> str:
        self._next_id += 1
        request_id = str(self._next_id)
        asset = symbol
        resolved = resolve_po_symbol(symbol, self._catalog) if self._catalog else None
        if resolved:
            asset = resolved[0]
        await self._emit("openOrder", {
            "asset": asset,
            "amount": amount,
            "action": action,
            "isDemo": 1 if self.cfg.is_demo else 0,
            "requestId": int(request_id),
            "optionType": 100,
            "time": duration,
        })
        return request_id


class FakeClient:
    """Offline stand-in. Its price is the SimFeed price arriving late, and it settles orders."""

    def __init__(self, cfg: Config, lag: float = 0.4, payout: float = 92.0):
        self.cfg = cfg
        self.lag = lag
        self.balance: float | None = 1000.0
        self.payouts = {s: payout for s in cfg.symbols}
        self.enabled = {s: True for s in cfg.symbols}
        self.ready = asyncio.Event()
        self.on_price = lambda symbol, price: None
        self.on_open = lambda data: None
        self.on_fail = lambda data: None
        self.on_close = lambda deal_id, profit: None
        self.last_price_time: dict[str, float] = {}
        self._next_id = 0
        self._queue: deque = deque()
        self._price: dict[str, float] = {}
        self._orders: list = []

    def mirror(self, symbol: str, mid: float) -> None:
        self._price.setdefault(symbol, mid)
        self._queue.append((time.monotonic() + self.lag, symbol, mid))

    async def run(self) -> None:
        self.ready.set()
        while True:
            now = time.monotonic()
            wall = time.time()
            while self._queue and self._queue[0][0] <= now:
                _, symbol, price = self._queue.popleft()
                self._price[symbol] = price
                self.last_price_time[symbol] = wall
                self.on_price(symbol, price)
            for order in [o for o in self._orders if o[0] <= now]:
                self._orders.remove(order)
                _, symbol, amount, action, entry, deal_id = order
                final = self._price[symbol]
                won = final > entry if action == "call" else final < entry
                profit = round(amount * self.payouts[symbol] / 100, 2) if won else -amount
                self.balance += profit
                self.on_close(deal_id, profit)
            await asyncio.sleep(0.005)

    async def open_order(self, symbol: str, amount: float, action: str, duration: int) -> str:
        self._next_id += 1
        deal_id = f"sim-{self._next_id}"
        price = self._price[symbol]
        self._orders.append((time.monotonic() + duration, symbol, amount, action, price, deal_id))
        loop = asyncio.get_running_loop()
        reply = {"requestId": str(self._next_id), "id": deal_id, "openPrice": price}
        loop.call_later(0.05, self.on_open, reply)     # pretend the broker took 50 ms
        return str(self._next_id)
