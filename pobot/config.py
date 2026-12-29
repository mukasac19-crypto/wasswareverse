"""Loads settings.json into a typed Config."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote

DEMO_URL = "wss://demo-api-eu.po.market/socket.io/?EIO=4&transport=websocket"
REAL_URL = "wss://api-eu.po.market/socket.io/?EIO=4&transport=websocket"


@dataclass(frozen=True)
class Rule:
    """While recent volatility is in [lo, hi) points, require an impulse of `threshold` points."""
    lo: float
    hi: float
    threshold: float


def parse_rules(lines: list[str]) -> list[Rule]:
    rules = []
    for line in lines:
        span, threshold = line.split("=")
        lo, hi = span.split("-")
        rules.append(Rule(float(lo), float(hi), float(threshold)))
    return sorted(rules, key=lambda r: r.lo)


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

    def amount(self, balance: float) -> float:
        lot = self.lot.strip()
        if lot.endswith("%"):
            size = float(round(balance / 100 * float(lot[:-1])))   # whole units, like the original
        else:
            size = float(lot)
        return round(max(size, 1.0, self.min_lot), 2)


def load(path: str | Path) -> Config:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    g = raw["General"]
    money = raw.get("MoneyManagment", {})
    symbols = [s.strip() for s in g["symbols"].split(",") if s.strip()]

    rules: dict[str, list[Rule]] = {}
    for group, lines in raw.get("SettingsSymbols", {}).items():
        parsed = parse_rules(lines)
        for sym in group.split(","):
            rules[sym.strip()] = parsed
    missing = [s for s in symbols if s not in rules]
    if missing:
        raise ValueError(f"No SettingsSymbols rules for: {', '.join(missing)}")

    max_orders = raw.get("Limits", {}).get("maxOrders")
    if max_orders is None:
        max_orders = raw.get("OtcWork", {}).get("countOrdersArb", 3000)

    is_demo = int(g.get("account", 1)) == 1
    session = g.get("demoSessionId", "") if is_demo else unquote(g.get("ci_session", ""))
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
        mt5=raw.get("MT5", {}),
        user_agent=g.get("userAgent", ""),
    )
