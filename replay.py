"""Test strategies on recorded prices, with the real account's handicap built in.

Every simulated trade is entered at PocketOption's own price `--delay` seconds
after the signal (0.45 s = the measured real-account hold) and settled at
PocketOption's price `expiry` seconds after entry. Payout per $1 win comes from
recorded payout.csv.gz when that file exists, otherwise `--payout`
(real account: about 0.72-0.80).

Strategies
  baseline  the current bot: follow a fast MT5 jump. Use it to check the
            simulator: --delay 0.016 should look like demo (~70%),
            --delay 0.45 like the real account (~50%).
  fade      same impulse candidates as baseline, traded in the opposite direction
            (bet on a pullback). 60 s expiry by default. --k still raises the
            minimum jump, and --wait still delays the entry.
  trend     same impulse candidates, kept only when the signal feed's mid moved
            the same way over the last --trend-minutes (default 20).
  cross     idea B: build a cross pair (e.g. EURCAD) from the two majors on
            MT5 and trade when PocketOption's cross has not caught up yet.
  streak    PocketVision's idea on REAL-market pairs: after n same-colour
            1-minute PocketOption candles, ride (same way) or fade (reverse).
  combo     both together: an MT5 impulse while a streak of n candles is
            running, either agreeing with the streak or against it.

Examples
  python replay.py --strategy baseline --delay 0.016
  python replay.py --strategy baseline --sweep-delays
  python replay.py --strategy fade --grid
  python replay.py --strategy cross --grid --train 2026-11-20 2026-11-21 --test 2026-11-22
  python replay.py --walk-forward --train-span 2 --test-span 1

A grid tries many settings and lists the best. Best-of-many always looks good
by luck, so judge an idea only on --test days it was not tuned on.
"""
from __future__ import annotations

import argparse
import datetime
import itertools
import math
import statistics
from bisect import bisect_right
from dataclasses import dataclass, replace

from pobot import config
from pobot.filters import skip_reason, usd_move
from pobot.strategy import NO_TRADE, Strategy, point_of
from pobot.compare import has_overlap
from pobot.tickstore import list_days, list_feeds, load_day, load_payouts

SESSIONS = (
    ("Asia", 0, 7),
    ("London", 7, 12),
    ("overlap", 12, 16),
    ("New York", 16, 21),
    ("late", 21, 24),
)
SWEEP_DELAYS = (0.0, 0.1, 0.25, 0.45, 0.7)
TREND_EXPIRIES = (60, 180, 300)

CROSSES = {   # cross: (leg a, leg b, how to combine)
    "EURCAD": ("EURUSD", "USDCAD", "mul"), "EURCHF": ("EURUSD", "USDCHF", "mul"),
    "EURGBP": ("EURUSD", "GBPUSD", "div"), "EURAUD": ("EURUSD", "AUDUSD", "div"),
    "GBPCAD": ("GBPUSD", "USDCAD", "mul"), "GBPCHF": ("GBPUSD", "USDCHF", "mul"),
    "AUDCAD": ("AUDUSD", "USDCAD", "mul"), "AUDCHF": ("AUDUSD", "USDCHF", "mul"),
    "AUDJPY": ("AUDUSD", "USDJPY", "mul"), "CADCHF": ("USDCHF", "USDCAD", "div"),
}
OFFSET_ALPHA = 0.002     # how quickly the normal feed-vs-PocketOption difference is learned
WARMUP = 300             # updates before an offset is trusted
COOLDOWN = 1.0           # seconds between signals on the same pair


def point(symbol: str) -> float:
    return point_of(symbol)


@dataclass
class Candidate:
    t: float
    symbol: str
    action: str          # "call" / "put"
    strength: float      # impulse/need for fade, gap in points for cross
    move: dict           # cross only: synthetic move over each freshness window
    ref: float           # feed price at the signal, after removing the normal offset
    gap: float | None = None     # points PocketOption is behind at the signal
    impulse: int = 0
    po_age: float | None = None
    feed_age: float | None = None


@dataclass
class Trade:
    t: float
    symbol: str
    action: str
    result: int          # 1 win, -1 loss, 0 tie
    edge: float | None   # head start at entry, in points (positive = good)
    payout: float | None = None


class Day:
    def __init__(self, root: str, day: str, feed: str = "mt5"):
        self.name = day
        self.feed = feed
        self.mt5, self.po = load_day(root, day, feed)
        self.payouts = load_payouts(root, day)
        self.root = root

    def po_at(self, symbol: str, t: float, max_age: float = 5.0) -> float | None:
        cols = self.po.get(symbol)
        if not cols:
            return None
        times, prices = cols
        i = bisect_right(times, t) - 1
        if i < 0 or t - times[i] > max_age:
            return None
        return prices[i]

    def po_age(self, symbol: str, t: float) -> float | None:
        cols = self.po.get(symbol)
        if not cols:
            return None
        i = bisect_right(cols[0], t) - 1
        if i < 0:
            return None
        return t - cols[0][i]

    def payout_at(self, symbol: str, t: float, fallback: float) -> float:
        cols = self.payouts.get(symbol)
        if not cols:
            return fallback
        i = bisect_right(cols[0], t) - 1
        if i < 0:
            return fallback
        value = cols[1][i]
        return value / 100 if value > 1.5 else value


def load_day_iq(day: Day):
    """IQ Option candles for the same folder, if they were recorded."""
    from pathlib import Path
    from pobot.tickstore import load_day
    root = getattr(day, "root", None)
    if root is None:
        return {}, {}
    return load_day(root, day.name, "iq_candles")


def settle(day: Day, c: Candidate, action: str, delay: float, expiry: float,
           fallback_payout: float = 0.75) -> Trade | None:
    entry_t = c.t + delay
    entry = day.po_at(c.symbol, entry_t)
    exit_ = day.po_at(c.symbol, entry_t + expiry)
    if entry is None or exit_ is None:
        return None
    sign = 1 if action == "call" else -1
    move = (exit_ - entry) * sign
    result = 1 if move > 1e-12 else (-1 if move < -1e-12 else 0)
    edge = (c.ref - entry) * sign / point(c.symbol)
    return Trade(c.t, c.symbol, action, result, edge, day.payout_at(c.symbol, entry_t, fallback_payout))


# ---- candidate signals -----------------------------------------------------------

def impulse_candidates(day: Day, cfg) -> list[Candidate]:
    """Run the bot's own impulse logic over each pair's recorded signal-feed ticks."""
    strat = Strategy(cfg)
    out = []
    iq = {}
    if getattr(cfg, "volatility_source", "mt5") == "iqoption":
        iq, _ = load_day_iq(day)
    for symbol in cfg.symbols:
        if symbol not in day.mt5 or symbol not in day.po:
            continue
        if not has_overlap(day.mt5[symbol], day.po[symbol]):
            continue
        times, bids, asks = day.mt5[symbol]
        iq_i = 0
        iq_cols = iq.get(symbol)
        offset, n = 0.0, 0
        for t, bid, ask in zip(times, bids, asks):
            if iq_cols:
                while iq_i < len(iq_cols[0]) and iq_cols[0][iq_i] <= t:
                    strat.on_vol_candle(symbol, iq_cols[2][iq_i], iq_cols[1][iq_i], iq_cols[0][iq_i])
                    iq_i += 1
            sig = strat.on_feed(symbol, bid, ask, t)
            mid = (bid + ask) / 2
            po = day.po_at(symbol, t)
            if po is not None:
                diff = mid - po
                offset = diff if n == 0 else offset + OFFSET_ALPHA * (diff - offset)
                n += 1
            if sig is None or n < WARMUP or sig.need >= NO_TRADE:
                continue
            gap = None
            if po is not None:
                signed = (sig.price - offset - po) if sig.action == "call" else (po - (sig.price - offset))
                gap = signed / point(symbol)
            po_age = day.po_age(symbol, t)
            out.append(Candidate(t, symbol, sig.action, sig.impulse / sig.need, {},
                                 sig.price - offset, gap, sig.impulse, po_age, 0.0))
    return out


def po_candles(day: Day, symbol: str, minute: float = 60.0) -> list[tuple[float, int, int]]:
    """PocketOption's 1-minute candles, as (close time, colour, streak length at close).

    Colour is +1 green, -1 red, 0 doji. A doji or a missing minute resets the
    streak, so only back-to-back candles of one colour count (as in PocketVision).
    The last, unfinished candle is left out.
    """
    times, prices = day.po[symbol]
    out: list[tuple[float, int, int]] = []
    bucket = open_ = close = None
    prev_bucket, prev_colour, streak = None, 0, 0
    for t, p in zip(times, prices):
        b = int(t // minute)
        if b != bucket:
            if bucket is not None:
                colour = (close > open_) - (close < open_)
                if prev_bucket is None or bucket != prev_bucket + 1 or colour == 0:
                    streak = 1 if colour else 0
                else:
                    streak = streak + 1 if colour == prev_colour else 1
                prev_bucket, prev_colour = bucket, colour
                out.append(((bucket + 1) * minute, colour, streak))
            bucket, open_ = b, p
        close = p
    return out


def streak_candidates(day: Day, symbols: list[str], min_n: int) -> list[Candidate]:
    """One candidate at each candle close that ends a streak of at least min_n.

    Only pairs that also have MT5 ticks that day are used, which keeps out the
    weekend OTC feed and pairs PocketOption runs on its own generated prices.
    """
    out = []
    for symbol in symbols:
        if symbol not in day.po or symbol not in day.mt5:
            continue
        for end, colour, n in po_candles(day, symbol):
            if colour == 0 or n < min_n:
                continue
            ref = day.po_at(symbol, end)
            if ref is None:
                continue
            out.append(Candidate(end, symbol, "call" if colour > 0 else "put", n, {}, ref))
    return out


def combo_candidates(day: Day, cfg) -> list[Candidate]:
    """MT5 impulses, each tagged with the PocketOption streak that was running when it fired."""
    cache: dict[str, tuple[list[float], list[tuple[float, int, int]]]] = {}
    out = []
    for c in impulse_candidates(day, cfg):
        if c.symbol not in cache:
            candles = po_candles(day, c.symbol)
            cache[c.symbol] = ([k[0] for k in candles], candles)
        ends, candles = cache[c.symbol]
        i = bisect_right(ends, c.t) - 1
        if i < 0 or c.t - ends[i] > 60:
            continue
        _, colour, n = candles[i]
        if colour == 0 or n == 0:
            continue
        agree = (colour > 0) == (c.action == "call")
        out.append(Candidate(c.t, c.symbol, c.action, n, {"agree": agree}, c.ref))
    return out


def cross_candidates(day: Day, symbols: list[str], windows: tuple[float, ...], min_gap: float) -> list[Candidate]:
    """Synthetic cross from two MT5 majors versus PocketOption's cross price."""
    out = []
    for cross in symbols:
        if cross not in CROSSES or cross not in day.po:
            continue
        a, b, how = CROSSES[cross]
        if a not in day.mt5 or b not in day.mt5:
            continue
        pt = point(cross)
        ta, ba, aa = day.mt5[a]
        tb, bb, ab = day.mt5[b]
        i = j = 0
        mid_a = mid_b = None
        offset, n = 0.0, 0
        history: list[tuple[float, float]] = []   # (t, synthetic) within the longest window
        start = 0
        longest = max(windows)
        while i < len(ta) or j < len(tb):
            if j >= len(tb) or (i < len(ta) and ta[i] <= tb[j]):
                t = ta[i]; mid_a = (ba[i] + aa[i]) / 2; i += 1
            else:
                t = tb[j]; mid_b = (bb[j] + ab[j]) / 2; j += 1
            if mid_a is None or mid_b is None:
                continue
            synth = mid_a * mid_b if how == "mul" else mid_a / mid_b
            po = day.po_at(cross, t)
            if po is None:
                continue
            diff = synth - po
            offset = diff if n == 0 else offset + OFFSET_ALPHA * (diff - offset)
            n += 1
            history.append((t, synth))
            while history[start][0] < t - longest:
                start += 1
            if start > 5000:                       # keep the list short
                history = history[start:]
                start = 0
            if n < WARMUP:
                continue
            gap = (synth - offset - po) / pt
            if abs(gap) < min_gap:
                continue
            moves = {}
            for w in windows:
                k = start
                while history[k][0] < t - w:
                    k += 1
                moves[w] = (synth - history[k][1]) / pt
            out.append(Candidate(t, cross, "call" if gap > 0 else "put", abs(gap), moves, synth - offset))
    return out


# ---- turning candidates into trades ------------------------------------------------

def run_rules(day: Day, cands: list[Candidate], strategy: str, params: dict, delay: float,
              one_per_pair: bool, cfg=None, fallback_payout: float = 0.75) -> list[Trade]:
    expiry = params["expiry"]
    trades = []
    last_on_pair: dict[str, float] = {}
    last_any = float("-inf")
    last_action: dict[str, tuple[float, str]] = {}
    open_until: list[tuple[float, str, str, float]] = []   # (close_t, symbol, action, stake)
    for c in sorted(cands, key=lambda c: c.t):
        if strategy == "fade":
            if c.strength < params["k"]:
                continue
            action = "put" if c.action == "call" else "call"
            wait = max(delay, params["wait"])
        elif strategy == "cross":
            if c.strength < params["gap"]:
                continue
            m = c.move[params["fresh"]]
            if abs(m) < params["gap"] / 2 or (m > 0) != (c.action == "call"):
                continue
            action, wait = c.action, delay
        elif strategy == "streak":
            if c.strength < params["n"]:
                continue
            ride = params["mode"] == "ride"
            action = c.action if ride else ("put" if c.action == "call" else "call")
            wait = delay
        elif strategy == "combo":
            if c.strength < params["n"] or c.move["agree"] != (params["mode"] == "agree"):
                continue
            action, wait = c.action, delay
        else:
            action, wait = c.action, delay
        if c.t - last_on_pair.get(c.symbol, float("-inf")) < (expiry if one_per_pair else COOLDOWN):
            continue
        if c.t - last_any < COOLDOWN:              # the bot's shared pause
            continue
        if cfg is not None:
            usd_agree = None
            if cfg.usd_confirm and c.symbol in ("EURUSD", "USDCHF"):
                other = "USDCHF" if c.symbol == "EURUSD" else "EURUSD"
                prev = last_action.get(other)
                usd_agree = bool(prev and c.t - prev[0] <= 2.0
                                 and usd_move(c.symbol, action) == usd_move(other, prev[1]) != 0)
            open_until = [row for row in open_until if row[0] > c.t]
            side = usd_move(c.symbol, action)
            correlated = sum(row[3] for row in open_until
                             if side and usd_move(row[1], row[2]) == side)
            reason = skip_reason(cfg, symbol=c.symbol, impulse=c.impulse or int(c.strength),
                                 gap=c.gap, po_age_ms=None if c.po_age is None else c.po_age * 1000,
                                 feed_age_ms=0.0 if c.feed_age is not None else None,
                                 now=c.t, usd_agree=usd_agree, correlated_stake=correlated,
                                 amount=1.0)
            if reason:
                last_action[c.symbol] = (c.t, action)
                continue
        trade = settle(day, c, action, wait, expiry, fallback_payout)
        last_action[c.symbol] = (c.t, action)
        if trade is None:
            continue
        trades.append(trade)
        last_on_pair[c.symbol] = c.t
        last_any = c.t
        open_until.append((c.t + wait + expiry, c.symbol, action, 1.0))
    return trades


def expiry_list(args) -> list[float]:
    if getattr(args, "sweep_expiry", False):
        return list(args.expiry) if args.expiry else list(TREND_EXPIRIES)
    return list(args.expiry) if args.expiry else [60]


def grid_for(strategy: str, args) -> list[dict]:
    expiries = expiry_list(args)
    if not args.grid:
        if strategy == "fade":
            return [{"k": args.k, "wait": args.wait, "expiry": expiries[0]}]
        if strategy == "cross":
            return [{"gap": args.gap, "fresh": args.fresh, "expiry": expiries[0]}]
        if strategy == "streak":
            return [{"n": args.n, "mode": args.mode or "ride", "expiry": expiries[0]}]
        if strategy == "combo":
            return [{"n": args.n, "mode": args.mode or "agree", "expiry": expiries[0]}]
        return [{"expiry": e} for e in expiries]
    if strategy == "streak":
        return [{"n": n, "mode": m, "expiry": e}
                for n, m, e in itertools.product((3, 4, 5, 6, 7), ("ride", "fade"), args.expiry or [30, 60])]
    if strategy == "combo":
        return [{"n": n, "mode": m, "expiry": e}
                for n, m, e in itertools.product((1, 2, 3, 4), ("agree", "against"), args.expiry or [30, 60])]
    if strategy == "fade":
        return [{"k": k, "wait": w, "expiry": e}
                for k, w, e in itertools.product((1.5, 2.0, 3.0), (0.0, 1.0, 3.0), args.expiry or [30, 60])]
    if strategy == "cross":
        return [{"gap": g, "fresh": f, "expiry": e}
                for g, f, e in itertools.product((3, 5, 8, 12), (0.3, 1.0), args.expiry or [30, 60])]
    return [{"expiry": e} for e in (args.expiry or [30, 60])]


def session_name(t: float) -> str:
    hour = datetime.datetime.fromtimestamp(t, datetime.timezone.utc).hour
    for name, start, end in SESSIONS:
        if start <= hour < end:
            return name
    return "late"


def mid_at(cols, t: float) -> float | None:
    times, bids, asks = cols
    i = bisect_right(times, t) - 1
    if i < 0:
        return None
    return (bids[i] + asks[i]) / 2


def trend_candidates(day: Day, cands: list[Candidate], minutes: float) -> list[Candidate]:
    """Keep an impulse only when the signal-feed mid moved the same way over `minutes`."""
    lookback = minutes * 60
    out = []
    for c in cands:
        cols = day.mt5.get(c.symbol)
        if not cols:
            continue
        now, past = mid_at(cols, c.t), mid_at(cols, c.t - lookback)
        if now is None or past is None or now == past:
            continue
        rising = now > past
        if (c.action == "call" and rising) or (c.action == "put" and not rising):
            out.append(c)
    return out


def overlapping_symbols(day: Day, symbols: list[str]) -> tuple[list[str], list[str]]:
    kept, skipped = [], []
    for symbol in symbols:
        if symbol not in day.mt5 or symbol not in day.po:
            continue
        if has_overlap(day.mt5[symbol], day.po[symbol]):
            kept.append(symbol)
        else:
            skipped.append(symbol)
    return kept, skipped


# ---- reporting ---------------------------------------------------------------------

def wilson(wins: int, n: int) -> tuple[float, float]:
    if n == 0:
        return 0.0, 0.0
    z, p = 1.96, wins / n
    centre = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return centre - half, centre + half


def summary(trades: list[Trade], payout: float) -> dict:
    w = sum(t.result == 1 for t in trades)
    l = sum(t.result == -1 for t in trades)
    ties = len(trades) - w - l
    d = w + l
    lo, hi = wilson(w, d)
    edges = [t.edge for t in trades if t.edge is not None]
    profit = 0.0
    pays = []
    for t in trades:
        pay = t.payout if t.payout is not None else payout
        pays.append(pay)
        if t.result == 1:
            profit += pay
        elif t.result == -1:
            profit -= 1
    mean_pay = statistics.mean(pays) if pays else payout
    return {"n": len(trades), "w": w, "l": l, "ties": ties,
            "rate": w / d if d else 0.0, "lo": lo, "hi": hi,
            "per100": 100 * profit / len(trades) if trades else 0.0,
            "edge": statistics.mean(edges) if edges else 0.0,
            "payout": mean_pay}


def describe(params: dict) -> str:
    return " ".join(f"{k}={v}" for k, v in params.items())


def print_row(params: dict, s: dict) -> None:
    print(f"  {describe(params):32s} trades {s['n']:5d}  win {s['rate']:6.1%} "
          f"(95%: {s['lo']:5.1%}-{s['hi']:5.1%})  per 100 x $1: {s['per100']:+7.2f}  edge {s['edge']:+5.1f}")


def evaluate(days: list[str], args, cfg, combos: list[dict]) -> dict[int, list[Trade]]:
    results: dict[int, list[Trade]] = {i: [] for i in range(len(combos))}
    windows = (0.3, 1.0)
    for name in days:
        feed = getattr(args, "feed", None) or getattr(cfg, "signal_feed", "mt5")
        day = Day(args.data, name, feed=feed)
        kept, skipped = overlapping_symbols(day, cfg.symbols)
        if skipped:
            print(f"  {name}: no PocketOption overlap, excluded from scoring: {', '.join(skipped)}")
        scored = replace(cfg, symbols=kept) if kept != list(cfg.symbols) else cfg
        if args.strategy == "cross":
            cands = cross_candidates(day, scored.symbols, windows, min_gap=min(c["gap"] for c in combos))
        elif args.strategy == "streak":
            cands = streak_candidates(day, scored.symbols, min_n=min(c["n"] for c in combos))
        elif args.strategy == "combo":
            cands = combo_candidates(day, scored)
        else:
            cands = impulse_candidates(day, scored)
            if args.strategy == "trend":
                cands = trend_candidates(day, cands, getattr(args, "trend_minutes", 20))
        delay = getattr(args, "delay", 0.45)
        payout = getattr(args, "payout", 0.75)
        for i, params in enumerate(combos):
            results[i].extend(run_rules(day, cands, args.strategy, params, delay,
                                        args.one_per_pair, cfg=cfg, fallback_payout=payout))
        print(f"  read {name}: {len(cands)} raw signals")
    return results


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data", default="data")
    ap.add_argument("--settings", default="settings.json", help="impulse table and optional filters")
    ap.add_argument("--feed", default="", help="signal feed file: mt5, mt5_NAME, iq, or iq_candles")
    ap.add_argument("--compare-feeds", action="store_true",
                    help="replay baseline on every recorded feed and print a side-by-side table")
    ap.add_argument("--pairs", default="",
                    help="comma-separated pairs to score, e.g. EURGBP,EURUSD")
    ap.add_argument("--volatility", choices=("mt5", "iqoption"), default="",
                    help="override Feeds.volatility for this replay")
    ap.add_argument("--strategy", choices=("baseline", "fade", "trend", "cross", "streak", "combo"), default="baseline")
    ap.add_argument("--trend-minutes", type=float, default=20, help="trend: lookback in minutes on the signal feed")
    ap.add_argument("--sweep-expiry", action="store_true", help="trend: score expiries 60, 180 and 300 s")
    ap.add_argument("--by-session", action="store_true", help="break results down by UTC session")
    ap.add_argument("--try-all", action="store_true",
                    help="baseline, fade and trend on every feed and pair at 0.45 s")
    ap.add_argument("--days", nargs="*", help="days to use (default: all recorded days)")
    ap.add_argument("--train", nargs="*", help="days to tune on (with --grid)")
    ap.add_argument("--test", nargs="*", help="days to judge the best setting on")
    ap.add_argument("--delay", type=float, default=0.45, help="seconds from signal to entry (real account: 0.45)")
    ap.add_argument("--payout", type=float, default=0.75, help="profit per $1 win (real account: 0.72-0.80)")
    ap.add_argument("--expiry", type=float, nargs="*", help="seconds, e.g. 30 60")
    ap.add_argument("--grid", action="store_true", help="try many settings")
    ap.add_argument("--one-per-pair", action="store_true", help="no new trade on a pair with one still open")
    ap.add_argument("--k", type=float, default=1.0, help="fade: jump must be k x the required size")
    ap.add_argument("--wait", type=float, default=0.0, help="fade: extra seconds before entering")
    ap.add_argument("--gap", type=float, default=5.0, help="cross: points PocketOption must be behind")
    ap.add_argument("--fresh", type=float, default=0.3, choices=(0.3, 1.0), help="cross: window of the majors' move")
    ap.add_argument("--n", type=int, default=4, help="streak/combo: candles in a row needed")
    ap.add_argument("--mode", help="streak: ride or fade; combo: agree or against")
    ap.add_argument("--min-trades", type=int, default=50, help="ignore grid settings with fewer trades")
    ap.add_argument("--sweep-delays", action="store_true",
                    help="repeat the run at 0.016, 0.45, 0.75 and 1.0 s entry delay")
    ap.add_argument("--walk-forward", action="store_true",
                    help="roll train/test windows across recorded days")
    ap.add_argument("--train-span", type=int, default=2, help="walk-forward: training days per window")
    ap.add_argument("--test-span", type=int, default=1, help="walk-forward: held-out days per window")
    args = ap.parse_args()

    cfg = config.load_or_example(args.settings)
    if args.feed:
        cfg = replace(cfg, signal_feed=args.feed)
    if args.pairs:
        cfg = replace(cfg, symbols=[p.strip().upper() for p in args.pairs.split(",") if p.strip()])
    if args.volatility:
        cfg = replace(cfg, volatility_source=args.volatility)
    available = list_days(args.data)
    if not available:
        raise SystemExit(f"No recordings found in {args.data}/. Run record.py first.")
    delays = list(SWEEP_DELAYS) if args.sweep_delays else [args.delay]
    if args.walk_forward:
        walk_forward(args, cfg, available, delays)
        return
    if args.try_all:
        try_all(args, cfg, args.days or available)
        return
    if args.compare_feeds:
        compare_delays = list(SWEEP_DELAYS) if args.sweep_delays else delays
        compare_feeds(args, cfg, args.days or available, compare_delays)
        return
    for delay in delays:
        args.delay = delay
        run_once(args, cfg, available)


def run_once(args, cfg, available) -> None:
    train = args.train or args.days or available
    combos = grid_for(args.strategy, args)
    print(f"strategy {args.strategy}, entry delay {args.delay * 1000:.0f} ms, "
          f"fallback payout {args.payout:.2f} (recorded payouts are used when present)")

    print(f"\n{'tuning on' if args.test else 'days'}: {', '.join(train)}")
    results = evaluate(train, args, cfg, combos)
    rows = [(combos[i], summary(t, args.payout)) for i, t in results.items()]
    rows = [r for r in rows if r[1]["n"] >= (args.min_trades if args.grid else 1)]
    rows.sort(key=lambda r: r[1]["per100"], reverse=True)
    if not rows:
        raise SystemExit("Too few trades. Record more days or lower --min-trades.")
    for params, s in rows[:15]:
        print_row(params, s)

    judged = rows[0][1]
    if args.test:
        best = rows[0][0]
        print(f"\njudging the best setting ({describe(best)}) on unseen days: {', '.join(args.test)}")
        held_out = evaluate(args.test, args, cfg, [best])[0]
        judged = summary(held_out, args.payout)
        print_row(best, judged)
    pay = judged.get("payout", args.payout)
    breakeven = 1 / (1 + pay)
    if args.test or not args.grid:
        verdict = ("PASSES: worth a tiny real test" if judged["n"] >= 300 and judged["lo"] > breakeven
                   else "not proven: needs a higher win rate or more trades")
        print(f"  verdict: {verdict} (bar: 300+ trades with the 95% low end above {breakeven:.1%})")
    if getattr(args, "by_session", False) and not args.grid:
        trades = results[0] if len(combos) == 1 else evaluate(train, args, cfg, [combos[0]])[0]
        if len(combos) != 1:
            # Session split follows the first printed setting when several expiries were scored.
            best_i = combos.index(rows[0][0]) if rows else 0
            trades = results[best_i]
        print_sessions(trades, args.payout)


def print_sessions(trades: list[Trade], payout: float) -> None:
    print("sessions in UTC: Asia 00-07, London 07-12, overlap 12-16, New York 16-21, late 21-24")
    buckets = {name: [] for name, _a, _b in SESSIONS}
    for trade in trades:
        buckets[session_name(trade.t)].append(trade)
    for name, _start, _end in SESSIONS:
        s = summary(buckets[name], payout)
        profit = s["per100"] * s["n"] / 100
        print(f"  {name:8s} trades {s['n']:5d}  win {s['rate']:6.1%} "
              f"(95%: {s['lo']:5.1%}-{s['hi']:5.1%})  profit {profit:+7.2f}")


def profit_of(s: dict) -> float:
    return s["per100"] * s["n"] / 100


def compare_feeds(args, cfg, available, delays) -> None:
    """Score every recorded signal feed and every chosen pair."""
    feeds = []
    for day in available:
        for name in list_feeds(args.data, day):
            if name not in feeds and name != "iq_candles":
                feeds.append(name)
    if not feeds:
        raise SystemExit("No reference feeds found in the recordings.")
    pairs = list(cfg.symbols)
    print("feed comparison: baseline impulses, recorded payouts when present, fallback "
          f"{args.payout:.2f}")
    print("A high win rate on the best of many pair and feed rows can be chance. "
          "Confirm it on unseen data, for example a later day.")
    from pobot.compare import print_side_by_side
    print_side_by_side(args.data, available, feeds, cfg, pairs=pairs, replay_wins=False)
    cache = {}
    candidates = {}
    print(f"\n{'feed':8s} {'pair':8s} {'delay':>6s} {'trades':>7s} {'win':>7s} "
          f"{'95% CI':>15s} {'profit':>8s} {'best':>8s}  mark")
    for feed in feeds:
        one_feed = replace(cfg, signal_feed=feed)
        for pair in pairs:
            scored = []
            missing = True
            no_overlap = False
            for delay in delays:
                trades = []
                for day_name in available:
                    key = (day_name, feed)
                    if key not in cache:
                        cache[key] = Day(args.data, day_name, feed=feed)
                    day = cache[key]
                    if pair not in day.mt5 or pair not in day.po:
                        continue
                    if not has_overlap(day.mt5[pair], day.po[pair]):
                        no_overlap = True
                        continue
                    missing = False
                    cand_key = (day_name, feed, pair, one_feed.volatility_source)
                    if cand_key not in candidates:
                        candidates[cand_key] = impulse_candidates(day, replace(one_feed, symbols=[pair]))
                    trades.extend(run_rules(day, candidates[cand_key], "baseline", {"expiry": 60},
                                            delay, False, cfg=one_feed, fallback_payout=args.payout))
                scored.append((delay, trades, summary(trades, args.payout)))
            if missing and no_overlap:
                print(f"{feed:8s} {pair:8s} {'—':>6s} {'0':>7s}  no PocketOption overlap, excluded")
                continue
            if missing:
                print(f"{feed:8s} {pair:8s} {'—':>6s} {'0':>7s}  not recorded on this feed")
                continue
            rows = scored if args.sweep_delays else [
                next((row for row in scored if abs(row[0] - 0.45) < 1e-9), scored[0])]
            for delay, _trades, s in rows:
                profit = s["per100"] * s["n"] / 100
                mark = ""
                if s["rate"] > 0.58 and s["lo"] > 0.50:
                    mark = "above 58%, CI low > 50%"
                print(f"{feed:8s} {pair:8s} {delay * 1000:5.0f}ms {s['n']:7d} {s['rate']:7.1%} "
                      f"{s['lo']:6.1%}-{s['hi']:6.1%} {profit:8.2f} {'':>8s}  {mark}")
            if getattr(args, "by_session", False) and scored:
                primary = next((row for row in scored if abs(row[0] - 0.45) < 1e-9), scored[0])
                print(f"  {feed} {pair} at {primary[0] * 1000:.0f} ms")
                print_sessions(primary[1], args.payout)


def try_all(args, cfg, days) -> None:
    """Compact baseline, fade and trend scores across every recorded feed and pair."""
    feeds = []
    for day in days:
        for name in list_feeds(args.data, day):
            if name not in feeds and name != "iq_candles":
                feeds.append(name)
    if not feeds:
        raise SystemExit("No reference feeds found in the recordings.")
    delay = 0.45
    print(f"try-all: delay {delay * 1000:.0f} ms, fallback payout {args.payout:.2f}, "
          "recorded payouts when present")
    print("sessions in UTC: Asia 00-07, London 07-12, overlap 12-16, New York 16-21, late 21-24")
    print("A high win rate on the best of many rows can be chance. Confirm it on a later day.")
    cache = {}
    raw = {}
    skipped = set()
    plans = [("baseline", 60), ("fade", 60)] + [("trend", expiry) for expiry in TREND_EXPIRIES]
    grouped: dict[tuple, list[Trade]] = {}
    pair_rows: dict[tuple, list[tuple]] = {}
    for feed in feeds:
        one = replace(cfg, signal_feed=feed)
        for day_name in days:
            key = (day_name, feed)
            if key not in cache:
                cache[key] = Day(args.data, day_name, feed=feed)
            day = cache[key]
            kept, bad = overlapping_symbols(day, cfg.symbols)
            skipped.update(bad)
            cand_key = (day_name, feed, one.volatility_source)
            if cand_key not in raw:
                raw[cand_key] = impulse_candidates(day, replace(one, symbols=kept))
            base = raw[cand_key]
            faded = base
            trended = trend_candidates(day, base, getattr(args, "trend_minutes", 20))
            for strategy, expiry in plans:
                cands = trended if strategy == "trend" else faded
                params = {"expiry": expiry}
                if strategy == "fade":
                    params = {"k": 1.0, "wait": 0.0, "expiry": expiry}
                trades = run_rules(day, cands, strategy, params, delay, False,
                                   cfg=one, fallback_payout=args.payout)
                grouped.setdefault((strategy, expiry, feed), []).extend(trades)
                for pair in kept:
                    pair_trades = [t for t in trades if t.symbol == pair]
                    if pair_trades:
                        pair_rows.setdefault((strategy, expiry, feed, pair), []).extend(pair_trades)
    if skipped:
        print("no PocketOption overlap, excluded from scoring: " + ", ".join(sorted(skipped)))
    for strategy, expiry in plans:
        title = strategy if strategy != "trend" else f"trend expiry {expiry:.0f}s"
        print(f"\n{title}")
        print(f"{'feed':8s} {'trades':>7s} {'win':>7s} {'95% CI':>15s} {'profit':>8s}")
        feed_trades = []
        tops = []
        for feed in feeds:
            trades = grouped.get((strategy, expiry, feed), [])
            feed_trades.extend(trades)
            s = summary(trades, args.payout)
            print(f"{feed:8s} {s['n']:7d} {s['rate']:7.1%} {s['lo']:6.1%}-{s['hi']:6.1%} "
                  f"{profit_of(s):8.2f}")
            for pair in cfg.symbols:
                pt = pair_rows.get((strategy, expiry, feed, pair), [])
                if pt:
                    ps = summary(pt, args.payout)
                    tops.append((profit_of(ps), feed, pair, ps))
        tops.sort(reverse=True)
        print("top pairs")
        if not tops:
            print("  none")
        for _profit, feed, pair, ps in tops[:5]:
            print(f"  {feed:8s} {pair:8s} trades {ps['n']:4d}  win {ps['rate']:6.1%} "
                  f"profit {profit_of(ps):+7.2f}")
        print_sessions(feed_trades, args.payout)


def walk_forward(args, cfg, available, delays) -> None:
    span_tr, span_te = args.train_span, args.test_span
    if len(available) < span_tr + span_te:
        raise SystemExit("Not enough recorded days for that walk-forward window.")
    held: list[Trade] = []
    for start in range(0, len(available) - span_tr - span_te + 1):
        train = available[start:start + span_tr]
        test = available[start + span_tr:start + span_tr + span_te]
        print(f"\nwalk-forward train {', '.join(train)} -> test {', '.join(test)}")
        args.train, args.test = train, test
        args.delay = delays[0]
        combos = grid_for(args.strategy, args)
        results = evaluate(train, args, cfg, combos)
        rows = [(combos[i], summary(t, args.payout)) for i, t in results.items()]
        rows = [r for r in rows if r[1]["n"] >= (args.min_trades if args.grid else 1)]
        if not rows:
            print("  skipped: too few training trades")
            continue
        rows.sort(key=lambda r: r[1]["per100"], reverse=True)
        best = rows[0][0]
        held.extend(evaluate(test, args, cfg, [best])[0])
    s = summary(held, args.payout)
    print("\nheld-out walk-forward total:")
    print_row({"delay": delays[0]}, s)
    pay = s.get("payout", args.payout)
    breakeven = 1 / (1 + pay)
    verdict = ("PASSES: worth a tiny real test" if s["n"] >= 300 and s["lo"] > breakeven
               else "not proven: needs a higher win rate or more trades")
    print(f"  verdict: {verdict} (bar: 300+ trades with the 95% low end above {breakeven:.1%})")


if __name__ == "__main__":
    main()
