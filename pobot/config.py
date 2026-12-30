"""Loads settings.json into a typed Config."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote

from .filters import parse_hours

DEMO_URL = "wss://demo-api-eu.po.market/socket.io/?EIO=4&transport=websocket"
REAL_URL = "wss://api-eu.po.market/socket.io/?EIO=4&transport=websocket"


@dataclass(frozen=True)
class Rule:
    """While recent volatility is in [lo, hi) points, require an impulse of `threshold` points."""
    lo: float
    hi: float
    threshold: float


def _olymp_token(block: dict) -> str:
    """Keep only the access_token value, even if a Cookie header was pasted."""
    raw = str(block.get("accessToken", "") or block.get("access_token", "") or "")
    text = raw.strip().strip('"').strip("'")
    if text.lower().startswith("cookie:"):
        text = text.split(":", 1)[1].strip()
    if "access_token=" in text:
        text = text.split("access_token=", 1)[1].split(";", 1)[0].strip().strip('"').strip("'")
    return text


def parse_rules(lines: list[str]) -> list[Rule]:
    rules = []
    for line in lines:
        try:
            span, threshold = line.split("=")
            lo, hi = span.split("-")
            rules.append(Rule(float(lo), float(hi), float(threshold)))
        except ValueError as exc:
            raise ValueError(f"Bad SettingsSymbols row {line!r}; expected a form like 7-9=8") from exc
    return sorted(rules, key=lambda r: r.lo)


@dataclass
class MT5Spec:
    """One MetaTrader 5 terminal / broker. `name` is how recordings label it."""
    name: str = "mt5"
    path: str = ""
    server: str = ""
    login: int = 0
    password: str = ""
    symbol_suffix: str = ""


@dataclass
class Config:
    symbols: list[str]
    expiry: int                # seconds
    min_payout: float          # percent
    pause_ms: int              # shared cooldown between orders, all pairs
    impulse_ms: int            # window in which the impulse is measured
    is_demo: bool
    uid: int
    session: str
    url: str
    rules: dict[str, list[Rule]]
    lot: str                   # "1%" of balance, or a fixed amount like "2"
    min_lot: float
    take_profit: float         # stop when the BALANCE reaches this; 0 = off
    max_orders: int
    mt5: dict = field(default_factory=dict)
    user_agent: str = ""       # browser identity to present; see po_client.user_agent_for
    bar_seconds: int = 30      # volatility bars
    bar_count: int = 3
    # Safety. 0 = off, matching the original bot.
    stop_loss: float = 0.0     # stop when balance falls to this
    daily_loss_cap: float = 0.0
    max_stake: float = 0.0
    # Survive-the-hold filters. 0 / empty / false = off.
    max_quote_age_ms: int = 0
    min_impulse: int = 0
    min_gap: float = 0.0
    pair_allow: list[str] = field(default_factory=list)
    hour_windows: list[tuple[int, int]] = field(default_factory=list)
    usd_confirm: bool = False
    max_correlated: float = 0.0
    # Feeds. Defaults keep the original MT5-only behaviour.
    signal_feed: str = "mt5"
    volatility_source: str = "mt5"     # "mt5" or "iqoption"
    mt5_feeds: list[MT5Spec] = field(default_factory=list)
    iq_ssid: str = ""
    iq_email: str = ""
    iq_password: str = ""
    exnova_ssid: str = ""
    olymp_token: str = ""
    olymp_variant: str = "pair"
    olymp_url: str = ""
    olymp_session_init: bool = False
    olymp_gap_ms: int = 200
    olymp_pairs_per: int = 2
    olymp_stagger_ms: int = 500

    def amount(self, balance: float) -> float:
        lot = self.lot.strip()
        if lot.endswith("%"):
            size = float(round(balance / 100 * float(lot[:-1])))   # whole units, like the original
        else:
            size = float(lot)
        size = max(size, 1.0, self.min_lot)
        if self.max_stake:
            size = min(size, self.max_stake)
        return round(size, 2)

    def iq_ready(self) -> bool:
        return bool(self.iq_ssid or (self.iq_email and self.iq_password))

    def exnova_ready(self) -> bool:
        return bool(self.exnova_ssid)

    def olymp_ready(self) -> bool:
        return bool(self.olymp_token)


def _mt5_specs(raw: dict) -> tuple[dict, list[MT5Spec]]:
    """Primary MT5 block plus any extra named terminals under Feeds.mt5."""
    primary = dict(raw.get("MT5") or {})
    specs = [MT5Spec(
        name="mt5",
        path=str(primary.get("path", "")),
        server=str(primary.get("server", "")),
        login=int(primary.get("login") or 0),
        password=str(primary.get("pass", "")),
        symbol_suffix=str(primary.get("symbolSuffix", "")),
    )]
    for item in raw.get("Feeds", {}).get("mt5", []) or []:
        name = str(item.get("name") or "").strip()
        if not name or name == "mt5":
            continue
        specs.append(MT5Spec(
            name=name,
            path=str(item.get("path", "")),
            server=str(item.get("server", "")),
            login=int(item.get("login") or 0),
            password=str(item.get("pass", "")),
            symbol_suffix=str(item.get("symbolSuffix", "")),
        ))
    return primary, specs


def load(path: str | Path) -> Config:
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(
            f"{path} is missing. Copy settings.example.json to settings.json "
            "and fill in your own account details.")
    raw = json.loads(path.read_text(encoding="utf-8"))
    g = raw["General"]
    money = raw.get("MoneyManagment", {})
    limits = raw.get("Limits", {})
    feeds = raw.get("Feeds", {})
    symbols = [s.strip() for s in g["symbols"].split(",") if s.strip()]

    rules: dict[str, list[Rule]] = {}
    for group, lines in raw.get("SettingsSymbols", {}).items():
        parsed = parse_rules(lines)
        for sym in group.split(","):
            rules[sym.strip()] = parsed
    missing = [s for s in symbols if s not in rules]
    if missing:
        raise ValueError(f"No SettingsSymbols rules for: {', '.join(missing)}")

    max_orders = limits.get("maxOrders")
    if max_orders is None:
        max_orders = raw.get("OtcWork", {}).get("countOrdersArb", 3000)

    is_demo = int(g.get("account", 1)) == 1
    session = g.get("demoSessionId", "") if is_demo else unquote(g.get("ci_session", ""))
    primary, specs = _mt5_specs(raw)
    iq = raw.get("IQOption") or {}
    exnova = raw.get("Exnova") or {}
    olymp = raw.get("OlympTrade") or {}
    allow = feeds.get("pairAllow") or limits.get("pairAllow") or []
    if isinstance(allow, str):
        allow = [s.strip() for s in allow.split(",") if s.strip()]
    hours = feeds.get("tradingHours") or limits.get("tradingHours") or []
    vol = str(feeds.get("volatility") or g.get("volatilitySource") or "mt5").lower()
    if vol not in ("mt5", "iqoption"):
        raise ValueError('volatility source must be "mt5" or "iqoption"')
    signal = str(feeds.get("signal") or g.get("signalFeed") or "mt5")
    return Config(
        symbols=symbols,
        expiry=int(g.get("time", 60)),
        min_payout=float(g.get("minPayOut", 70)),
        pause_ms=int(g.get("pause", 1000)),
        impulse_ms=int(g.get("tymeToImpulse", 300)),
        is_demo=is_demo,
        uid=int(g.get("uid", 0)),
        session=session,
        url=g.get("url") or (DEMO_URL if is_demo else REAL_URL),
        rules=rules,
        lot=str(money.get("lot", "1")),
        min_lot=float(money.get("minLot", 1)),
        take_profit=float(money.get("takeProfit", 0)),
        max_orders=int(max_orders),
        mt5=primary,
        user_agent=g.get("userAgent", ""),
        stop_loss=float(money.get("stopLoss", 0) or 0),
        daily_loss_cap=float(money.get("dailyLossCap", 0) or 0),
        max_stake=float(money.get("maxStake", 0) or 0),
        max_quote_age_ms=int(limits.get("maxQuoteAgeMs", 0) or 0),
        min_impulse=int(limits.get("minImpulse", 0) or 0),
        min_gap=float(limits.get("minGap", 0) or 0),
        pair_allow=list(allow),
        hour_windows=parse_hours(list(hours)),
        usd_confirm=bool(limits.get("usdConfirm", False)),
        max_correlated=float(limits.get("maxCorrelated", 0) or 0),
        signal_feed=signal,
        volatility_source=vol,
        mt5_feeds=specs,
        iq_ssid=str(iq.get("ssid", "")),
        iq_email=str(iq.get("email", "")),
        iq_password=str(iq.get("password", "")),
        exnova_ssid=str(exnova.get("ssid", "")),
        olymp_token=_olymp_token(olymp),
        olymp_variant=str(olymp.get("subscribeVariant", "pair") or "pair"),
        olymp_url=str(olymp.get("url", "") or ""),
        olymp_session_init=bool(olymp.get("sessionInit", False)),
        olymp_gap_ms=int(olymp.get("subscribeGapMs", 200) or 0),
        olymp_pairs_per=int(olymp.get("pairsPerConnection", 2) or 2),
        olymp_stagger_ms=int(olymp.get("connectionStaggerMs", 500) or 0),
    )


def load_or_example(path: str | Path) -> Config:
    """Load settings.json when it exists, otherwise the committed example file."""
    path = Path(path)
    if path.exists():
        return load(path)
    example = path.with_name("settings.example.json")
    if example.exists():
        return load(example)
    return load(path)
