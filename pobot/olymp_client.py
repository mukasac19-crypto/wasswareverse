"""Read-only Olymp Trade quotes. Never places orders.

Olymp Trade publishes no official API. The messages here follow public
open-source clients checked again for this fix:
  * websocket wss://ws.olymptrade.com/otp with the cid_* query used by the website
  * Cookie: access_token=<token>
  * headers Origin: https://olymptrade.com and a browser User-Agent
  * each request is a JSON list: [{"t":2,"e":<event>,"uuid":"<id>","d":...}]
  * subscribe with events 12 and 280, payload [{"pair": "EURUSD"}]
  * ticks arrive as event 1, items {p: pair, q: price, t: timestamp}
  * keep-alive ping is event 90

Assumptions, documented because the protocol is unofficial:
  * Live pairs are plain names such as EURUSD. OTC names contain OTC and are skipped.
  * A tick carries one price q, so bid and ask are both stored as that price.
  * The help centre says quotes refresh up to about 4 times a second. This
    recorder saves whatever arrives and leaves the measured rate to peek.py.
  * Public clients disagree slightly on the uuid shape (18 uppercase letters
    and digits, or a short mixed token). This client sends 18 uppercase
    letters and digits, matching browser captures. If the server ignores that
    shape, --debug-olymp will show the replies.
  * The cid_app version string is copied from public clients (2025.2.26123).
    A newer website build may use a different version. The debug output is
    how to see a rejection.

Leave OlympTrade.accessToken empty to keep this switched off.
Do not log or print the access token.
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import ssl
import string
from collections import Counter

from .config import Config
from .iq_client import is_otc, point_for

log = logging.getLogger("olymp")

OLYMP_URL = (
    "wss://ws.olymptrade.com/otp?cid_ver=1"
    "&cid_app=web%40OlympTrade%402025.2.26123%4026123"
    "&cid_device=%40%40desktop&cid_os=windows%4010"
)
ORIGIN = "https://olymptrade.com"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36"
)
TICK_WAIT_S = 30.0
DEBUG_INCOMING = 40
DEBUG_CHARS = 400
SUBSCRIBE_VARIANTS = ("pair", "pairs", "pair-source", "pair-size")

# Events this recorder understands. Anything else is counted and logged once.
KNOWN_EVENTS = {1, 11, 12, 90, 280, 283}
REJECT_KEYS = ("error", "err", "message", "mess", "msg", "reason", "status", "code")
MAX_SUBSCRIBE_RETRIES = 3

_AUTH_WORDS = re.compile(
    r"(unauthori[sz]ed|not[\s_-]?auth|auth(?:entication)?[\s_-]?fail|"
    r"invalid[\s_-]?token|token[\s_-]?(?:expired|invalid)|access[\s_-]?denied|"
    r"forbidden|login required)",
    re.IGNORECASE)


def _tls_context() -> ssl.SSLContext:
    try:
        import truststore
        return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    except ImportError:
        return ssl.create_default_context()


def clean_token(raw: str) -> str:
    """Accept the cookie value, or a pasted Cookie header, and return only the token."""
    text = str(raw or "").strip().strip('"').strip("'")
    if not text:
        return ""
    if text.lower().startswith("cookie:"):
        text = text.split(":", 1)[1].strip()
    if "access_token=" in text:
        text = text.split("access_token=", 1)[1]
        text = text.split(";", 1)[0].strip().strip('"').strip("'")
    return text


def request_id() -> str:
    """Browser captures use an 18-character id of uppercase letters and digits."""
    alphabet = string.ascii_uppercase + string.digits
    return "".join(random.choice(alphabet) for _ in range(18))


def format_request(event: int, data, uuid: str | None = None) -> str:
    message = {"t": 2, "e": event, "d": data}
    if uuid:
        message["uuid"] = uuid
    return json.dumps([message], separators=(",", ":"))


def subscribe_payload(pair: str, variant: str = "pair"):
    """Build the subscribe data for one pair.

    Public clients that were rechecked send [{"pair": "EURUSD"}]. The other
    shapes are probes, used only when OlympTrade.subscribeVariant asks for them.
    """
    if variant == "pairs":
        return [pair]
    if variant == "pair-source":
        return [{"pair": pair, "source": "platform"}]
    if variant == "pair-size":
        return [{"pair": pair, "size": 1}]
    return [{"pair": pair}]


def subscribe_frames(pair: str, variant: str = "pair") -> list[tuple[str, str, int]]:
    """Return (frame, uuid, event) for the two subscribe requests of one pair."""
    payload = subscribe_payload(pair, variant)
    frames = []
    for event in (12, 280):
        uid = request_id()
        frames.append((format_request(event, payload, uid), uid, event))
    return frames


def subscribe_messages(pair: str, variant: str = "pair") -> list[str]:
    """The two subscribe frames public clients send for one live pair."""
    return [text for text, _uid, _event in subscribe_frames(pair, variant)]


def session_init_messages() -> list[str]:
    """Event-98 lists the ChipaDevTeam client sends after connecting.

    These ask for account and session events. They do not place orders.
    """
    groups = [
        [220],
        [110, 700, 112, 140, 1038, 1037, 1039, 141, 22, 26, 111],
        [1054, 1076, 1301, 1097],
        [141, 241],
        [230, 231],
        [75],
        [1055],
        [2223, 2301, 55, 150, 152, 151, 126, 602, 601],
        [2076],
        [126],
    ]
    return [format_request(98, group, request_id()) for group in groups]


def olymp_url(cfg: Config) -> str:
    custom = str(getattr(cfg, "olymp_url", "") or "").strip()
    return custom or OLYMP_URL


def rejection_text(frame: dict) -> str | None:
    """Return redacted rejection text from a subscribe reply, or None."""
    found = []
    for key in REJECT_KEYS:
        if key not in frame:
            continue
        value = frame.get(key)
        found.extend(_reject_bits(key, value))
    rows = frame.get("d")
    if isinstance(rows, dict):
        rows = [rows]
    if isinstance(rows, list):
        for row in rows:
            if not isinstance(row, dict):
                continue
            for key in REJECT_KEYS:
                if key in row:
                    found.extend(_reject_bits(key, row.get(key)))
    if not found:
        return None
    return "; ".join(found)


def _reject_bits(key: str, value) -> list[str]:
    if value in (None, "", 0, "0", False, "ok", "OK", "success"):
        return []
    if isinstance(value, list):
        bits = []
        for item in value:
            if isinstance(item, dict):
                for nested in REJECT_KEYS:
                    if nested in item:
                        bits.extend(_reject_bits(nested, item.get(nested)))
            elif item not in (None, ""):
                bits.append(f"{key}={item}")
        return bits
    if isinstance(value, dict):
        bits = []
        for nested in REJECT_KEYS:
            if nested in value:
                bits.extend(_reject_bits(nested, value.get(nested)))
        return bits
    return [f"{key}={value}"]


def ping_message() -> str:
    return format_request(90, {}, request_id())


def connection_headers(token: str) -> dict[str, str]:
    return {
        "Origin": ORIGIN,
        "User-Agent": USER_AGENT,
        "Cookie": f"access_token={token}",
    }


def normalize_pair(pair: str) -> str | None:
    """Turn EURUSD, EUR/USD, or EURUSD_OTC into a live symbol, or None to skip."""
    if not pair:
        return None
    text = str(pair).upper().replace("/", "").replace("-", "_")
    if is_otc(text):
        return None
    return text.replace("_", "")


def _frames(message) -> list:
    if isinstance(message, dict):
        return [message]
    if isinstance(message, list):
        return message
    return []


def event_code(frame) -> int | None:
    if not isinstance(frame, dict) or "e" not in frame:
        return None
    try:
        return int(frame.get("e"))
    except (TypeError, ValueError):
        return None


def parse_ticks(message) -> list[tuple[str, float, float | None]]:
    """Read event-1 ticks from one Olymp Trade websocket message."""
    out = []
    for frame in _frames(message):
        if event_code(frame) != 1:
            continue
        rows = frame.get("d") or []
        if isinstance(rows, dict):
            rows = [rows]
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            symbol = normalize_pair(row.get("p") or row.get("pair") or row.get("symbol") or "")
            if not symbol:
                continue
            price = row.get("q", row.get("price", row.get("bid")))
            try:
                price = float(price)
            except (TypeError, ValueError):
                continue
            stamp = row.get("t", row.get("time"))
            try:
                server_time = float(stamp) if stamp is not None else None
            except (TypeError, ValueError):
                server_time = None
            out.append((symbol, price, server_time))
    return out


def looks_like_auth_failure(message) -> bool:
    """True when a server frame says the session was rejected."""
    text = message if isinstance(message, str) else json.dumps(message, default=str)
    if _AUTH_WORDS.search(text):
        return True
    for frame in _frames(message if not isinstance(message, str) else _maybe_json(message)):
        if not isinstance(frame, dict):
            continue
        for key in ("err", "error", "message", "msg", "reason"):
            value = frame.get(key)
            if isinstance(value, str) and _AUTH_WORDS.search(value):
                return True
            if isinstance(value, dict):
                nested = json.dumps(value, default=str)
                if _AUTH_WORDS.search(nested):
                    return True
    return False


def _maybe_json(raw: str):
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return None


def redact(text: str, token: str = "") -> str:
    """Remove tokens, cookies, and session values from a frame before printing."""
    out = str(text)
    if token and len(token) >= 6:
        out = out.replace(token, "<redacted>")
    out = re.sub(r"(access_token=)[^;\s\"']+", r"\1<redacted>", out, flags=re.IGNORECASE)
    out = re.sub(r"(Cookie:\s*)[^\r\n]+", r"\1<redacted>", out, flags=re.IGNORECASE)

    def _hide(match: re.Match) -> str:
        return f'{match.group(1)}<redacted>{match.group(3)}'

    out = re.sub(
        r'("(?:[^"]*(?:token|cookie|session|auth|password|ssid|secret)[^"]*)"\s*:\s*")([^"]*)(")',
        _hide,
        out,
        flags=re.IGNORECASE,
    )
    return out


def decode_frame(raw) -> str:
    if isinstance(raw, bytes):
        return raw.decode("utf-8", "replace")
    return str(raw)


class OlympClient:
    def __init__(self, cfg: Config, debug: bool = False, tick_wait_s: float = TICK_WAIT_S,
                 connect=None):
        self.cfg = cfg
        self.debug = debug
        self.tick_wait_s = tick_wait_s
        self._connect = connect
        self.on_tick = lambda symbol, bid, ask, point: None
        self.ready = asyncio.Event()
        self.ticks = 0
        self.frames_in = 0
        self.frames_out = 0
        self.unknown_events: Counter = Counter()
        self.event_counts: Counter = Counter()
        self.skipped_ticks = 0
        self.auth_failed = False
        self._seen_unknown: set[str] = set()
        self._seen_reject: set[str] = set()
        self._debug_in = 0
        self._warned_no_ticks = False
        self._token = ""
        variant = str(getattr(cfg, "olymp_variant", "pair") or "pair")
        self.variant = variant if variant in SUBSCRIBE_VARIANTS else "pair"
        self.session_init = bool(getattr(cfg, "olymp_session_init", False))
        try:
            self.gap_ms = max(0, int(getattr(cfg, "olymp_gap_ms", 200) or 0))
        except (TypeError, ValueError):
            self.gap_ms = 200
        self.on_extra = lambda symbol, value, server_time: None
        self.pair_ticks: Counter = Counter()
        self.extra_events = 0
        self._requests: dict[str, tuple[str, int]] = {}
        self._attempts: Counter = Counter()
        self._rejected: set[tuple[str, int]] = set()
        self._gave_up_logged = False
        self._retry_task: asyncio.Task | None = None

    async def run(self) -> None:
        token = clean_token(self.cfg.olymp_token)
        self._token = token
        if not token:
            log.info("Olymp Trade is off (no access token configured)")
            return
        symbols = list(dict.fromkeys(["EURUSD", "USDCHF", *self.cfg.symbols]))
        while True:
            try:
                await self._session(token, symbols)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._log_connect_error(exc)
            self.ready.clear()
            await asyncio.sleep(3)

    async def _session(self, token: str, symbols: list[str]) -> None:
        headers = connection_headers(token)
        connect = self._connect or self._open
        async with connect(headers) as ws:
            self._debug_note("connected; cookie and token are not printed")
            if self.session_init:
                for text in session_init_messages():
                    await self._send(ws, text, debug=False)
                self._debug_note("sent session-init event 98 list")
            self._requests.clear()
            self._attempts.clear()
            self._rejected.clear()
            self._gave_up_logged = False
            reader = asyncio.create_task(self._read(ws))
            sent = 0
            for symbol in symbols:
                for text, uid, event in subscribe_frames(symbol, self.variant):
                    self._requests[uid] = (symbol, event)
                    self._attempts[(symbol, event)] += 1
                    await self._send(ws, text, debug=False)
                    sent += 1
                    await self._pause()
            await self._send(ws, ping_message(), debug=False)
            self._debug_note(
                f"sent {sent} subscribe frames for {len(symbols)} pairs, variant {self.variant}, "
                f"gap {self.gap_ms} ms, plus ping")
            self.ready.set()
            log.info("subscribe sent for Olymp Trade live quotes (%d pairs, variant %s); waiting for ticks",
                     len(symbols), self.variant)
            watch = asyncio.create_task(self._watch_ticks())
            ping = asyncio.create_task(self._ping(ws))
            self._retry_task = asyncio.create_task(self._retry_rejected(ws))
            try:
                await reader
            finally:
                watch.cancel()
                ping.cancel()
                if self._retry_task:
                    self._retry_task.cancel()
                self._log_rejects()
                self._log_summary("connection ended")

    async def _read(self, ws) -> None:
        async for raw in ws:
            self._on_raw(raw)

    async def _pause(self) -> None:
        if self.gap_ms:
            await asyncio.sleep(self.gap_ms / 1000)

    async def _retry_rejected(self, ws) -> None:
        """Resend rejected pair/event requests, with backoff, at most 3 retries."""
        while True:
            await asyncio.sleep(max(self.gap_ms, 50) / 1000)
            pending = [item for item in list(self._rejected) if self._attempts[item] <= MAX_SUBSCRIBE_RETRIES]
            if not pending:
                if self._rejected and not self._gave_up_logged:
                    self._log_rejects()
                continue
            for pair, event in pending:
                attempt = self._attempts[(pair, event)]
                await asyncio.sleep(min(2.0, (self.gap_ms or 200) * attempt / 1000))
                text, uid, _event = next(
                    frame for frame in subscribe_frames(pair, self.variant) if frame[2] == event)
                self._requests[uid] = (pair, event)
                self._attempts[(pair, event)] += 1
                self._rejected.discard((pair, event))
                log.info("Olymp Trade retry %d for %s event %d", attempt, pair, event)
                await self._send(ws, text, debug=False)

    def _open(self, headers: dict[str, str]):
        import websockets
        url = olymp_url(self.cfg)
        try:
            return websockets.connect(
                url, ssl=_tls_context(), additional_headers=headers,
                ping_interval=None, user_agent_header=USER_AGENT)
        except TypeError:
            return websockets.connect(
                url, ssl=_tls_context(), extra_headers=headers, ping_interval=None)

    async def _send(self, ws, text: str, debug: bool = True) -> None:
        self.frames_out += 1
        if debug:
            self._debug_frame("out", text)
        await ws.send(text)

    async def _ping(self, ws) -> None:
        while True:
            await asyncio.sleep(25)
            await self._send(ws, ping_message())

    async def _watch_ticks(self) -> None:
        await asyncio.sleep(self.tick_wait_s)
        log.info("Olymp Trade ticks by pair after %.0f s: %s", self.tick_wait_s, self.pair_summary())
        if self.ticks or self._warned_no_ticks:
            return
        self._warned_no_ticks = True
        if self.auth_failed:
            log.warning(
                "Olymp Trade auth failed: the session was rejected. "
                "Copy a fresh access_token cookie from the ws.olymptrade.com connection.")
            return
        if self.frames_in == 0:
            log.warning(
                "Olymp Trade subscribe was sent, but no frames arrived in %.0f s. "
                "The token may be missing, expired, or copied from the wrong cookie. "
                "Re-run with --debug-olymp and paste the redacted frames.",
                self.tick_wait_s)
            return
        hist = self._histogram()
        log.warning(
            "Olymp Trade subscribe was sent, but no ticks arrived in %.0f s "
            "(%d frames in, events: %s). Re-run with --debug-olymp.",
            self.tick_wait_s, self.frames_in, hist)

    def _on_raw(self, raw) -> None:
        text = decode_frame(raw)
        self.frames_in += 1
        self._debug_frame("in", text)
        message = _maybe_json(text)
        if message is None:
            self.event_counts["non-json"] += 1
            self._note_unknown("non-json", text[:80])
            return
        for frame in _frames(message):
            code = event_code(frame)
            self.event_counts["no-event" if code is None else str(code)] += 1
        if looks_like_auth_failure(message):
            self.auth_failed = True
            log.warning(
                "Olymp Trade auth failed: the server rejected this session. "
                "Copy a fresh access_token value. The token itself is not printed.")
        ticks = parse_ticks(message)
        if ticks:
            if self.ticks == 0:
                log.info("first Olymp Trade tick received")
            for symbol, price, _server_time in ticks:
                point = point_for(symbol)
                self.on_tick(symbol, price, price, point)
                self.ticks += 1
                self.pair_ticks[symbol] += 1
            return
        self._note_events(message)

    def pair_summary(self) -> str:
        if not self.pair_ticks:
            return "none"
        return ", ".join(f"{pair} {n}" for pair, n in sorted(self.pair_ticks.items()))

    def _histogram(self) -> str:
        if not self.event_counts:
            return "none"
        return ", ".join(f"e{k} x{v}" for k, v in sorted(self.event_counts.items(), key=lambda kv: str(kv[0])))

    def _note_events(self, message) -> None:
        frames = _frames(message)
        if not frames:
            self._note_unknown("empty", "")
            return
        saw_tick_event = False
        for frame in frames:
            code = event_code(frame)
            label = "no-event" if code is None else str(code)
            if isinstance(frame, dict):
                self._handle_reply(frame, code)
            if code == 1:
                saw_tick_event = True
                continue
            if code == 283:
                self._note_extra(frame)
                continue
            if code in KNOWN_EVENTS or code is None and not isinstance(frame, dict):
                continue
            self.unknown_events[label] += 1
            if label not in self._seen_unknown:
                self._seen_unknown.add(label)
                log.info("Olymp Trade event %s seen (logged once; counted from now on)", label)
        if saw_tick_event:
            self.skipped_ticks += 1
            if self.skipped_ticks == 1:
                log.info("Olymp Trade sent a tick event, but no live pair in it was saved "
                         "(OTC names are skipped)")

    def _note_unknown(self, label: str, _detail: str) -> None:
        self.unknown_events[label] += 1
        if label not in self._seen_unknown:
            self._seen_unknown.add(label)
            log.info("Olymp Trade frame type %s seen (logged once)", label)

    def _debug_frame(self, direction: str, text: str) -> None:
        if not self.debug or direction != "in" or self._debug_in >= DEBUG_INCOMING:
            return
        self._debug_in += 1
        safe = redact(text, self._token)
        if len(safe) > DEBUG_CHARS:
            safe = safe[:DEBUG_CHARS] + "..."
        log.info("olymp debug in %02d %s", self._debug_in, safe)

    def _debug_note(self, text: str) -> None:
        if self.debug:
            log.info("olymp debug %s", text)

    def _log_connect_error(self, exc: Exception) -> None:
        status = getattr(exc, "status_code", None) or getattr(exc, "status", None)
        response = getattr(exc, "response", None)
        if status is None and response is not None:
            status = getattr(response, "status_code", None)
        name = type(exc).__name__
        if status in (401, 403) or "auth" in name.lower():
            self.auth_failed = True
            log.warning(
                "Olymp Trade auth failed (%s%s). Copy a fresh access_token cookie. "
                "The token is not printed.",
                name, f", HTTP {status}" if status else "")
            return
        log.warning("Olymp Trade connection lost (%s), reconnecting in 3s", name)

    def _handle_reply(self, frame: dict, code: int | None) -> None:
        uid = str(frame.get("uuid") or "")
        pair, event = self._requests.get(uid, ("", code or 0))
        reject = rejection_text(frame)
        if reject and (code in (12, 280, None) or frame.get("err") or frame.get("error")):
            safe = redact(reject, self._token)
            where = f"{pair} event {event}" if pair else f"event {code}"
            log.warning("Olymp Trade subscribe rejected for %s: %s", where, safe)
            if pair:
                self._rejected.add((pair, event))
            return
        if pair and code in (12, 280, 11):
            self._rejected.discard((pair, event))

    def _note_extra(self, frame: dict) -> None:
        rows = frame.get("d") or []
        if isinstance(rows, dict):
            rows = [rows]
        if not isinstance(rows, list):
            return
        for row in rows:
            if not isinstance(row, dict):
                continue
            symbol = normalize_pair(row.get("p") or row.get("pair") or "")
            if not symbol:
                continue
            try:
                value = float(row.get("v"))
            except (TypeError, ValueError):
                continue
            stamp = row.get("t")
            try:
                server_time = float(stamp) if stamp is not None else None
            except (TypeError, ValueError):
                server_time = None
            self.extra_events += 1
            self.on_extra(symbol, value, server_time)

    def _log_rejects(self) -> None:
        left = sorted({pair for pair, _event in self._rejected if self._attempts[(pair, _event)] > MAX_SUBSCRIBE_RETRIES})
        if not left or self._gave_up_logged:
            return
        self._gave_up_logged = True
        log.warning("Olymp Trade still rejected after %d retries: %s", MAX_SUBSCRIBE_RETRIES, ", ".join(left))

    def _log_summary(self, why: str) -> None:
        log.info("Olymp Trade %s: ticks %d, frames in %d, out %d, events %s, pairs %s, extra %d",
                 why, self.ticks, self.frames_in, self.frames_out, self._histogram(),
                 self.pair_summary(), self.extra_events)
