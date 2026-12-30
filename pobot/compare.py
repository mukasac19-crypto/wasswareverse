"""Compare recorded feeds on one clock. No network, no orders."""
from __future__ import annotations

import math
import random
from bisect import bisect_right

LAGS_MS = list(range(-2000, 2001, 50))
WINDOW = 1.0
SAMPLES = 8000
FOCUS = ("EURUSD", "USDCHF")


def value_at(times, values, t):
    i = bisect_right(times, t) - 1
    return values[i] if i >= 0 else None


def mids(cols):
    _times, bids, asks = cols
    return [(b + a) / 2 for b, a in zip(bids, asks)]


def correlation(xs, ys):
    n = len(xs)
    if n < 30:
        return float("nan")
    mx, my = sum(xs) / n, sum(ys) / n
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    sxx = sum((x - mx) ** 2 for x in xs)
    syy = sum((y - my) ** 2 for y in ys)
    return sxy / math.sqrt(sxx * syy) if sxx > 0 and syy > 0 else float("nan")


def update_rate(times) -> float:
    if len(times) < 2:
        return 0.0
    span = times[-1] - times[0]
    return (len(times) - 1) / span if span > 0 else 0.0


def lag_curve(lead_cols, follow_times, follow_prices, rng, warmup: float = 3.0):
    """How far `follow` trails `lead`. Positive lag means follow is later."""
    lead_t = lead_cols[0]
    lead_p = mids(lead_cols)
    start = max(lead_t[0], follow_times[0]) + WINDOW + warmup
    end = min(lead_t[-1], follow_times[-1]) - 0.1
    times = [t for t in follow_times if start < t < end]
    if len(times) > SAMPLES:
        times = rng.sample(times, SAMPLES)
    follow_moves = []
    for t in times:
        a, b = value_at(follow_times, follow_prices, t), value_at(follow_times, follow_prices, t - WINDOW)
        follow_moves.append(None if a is None or b is None else a - b)
    curve = {}
    for lag_ms in LAGS_MS:
        lag = lag_ms / 1000
        xs, ys = [], []
        for t, move in zip(times, follow_moves):
            if move is None:
                continue
            a = value_at(lead_t, lead_p, t - lag)
            b = value_at(lead_t, lead_p, t - lag - WINDOW)
            if a is None or b is None:
                continue
            xs.append(a - b)
            ys.append(move)
        curve[lag_ms] = correlation(xs, ys)
    return curve


def best_lag(curve: dict) -> tuple[int | None, float]:
    good = {k: v for k, v in curve.items() if not math.isnan(v)}
    if not good:
        return None, float("nan")
    best = max(good.values())
    # A straight ramp matches at many lags. Prefer the lag closest to zero
    # among those within 0.01 of the best correlation.
    close = [k for k, v in good.items() if v >= best - 0.01]
    lag = min(close, key=lambda k: (abs(k), -good[k]))
    return lag, good[lag]


def percentile(values: list[float], p: float) -> float:
    if not values:
        return float("nan")
    ordered = sorted(values)
    i = min(len(ordered) - 1, max(0, int(round((p / 100) * (len(ordered) - 1)))))
    return ordered[i]


def lag_samples(lead_cols, follow_times, follow_prices, rng) -> list[int]:
    """Best lag on several slices, so peek can show a median and a spread."""
    lead_t = lead_cols[0]
    if len(lead_t) < 50 or len(follow_times) < 50:
        return []
    start = max(lead_t[0], follow_times[0])
    end = min(lead_t[-1], follow_times[-1])
    if end - start < 30:
        lag, _match = best_lag(lag_curve(lead_cols, follow_times, follow_prices, rng))
        return [] if lag is None else [lag]
    out = []
    slice_len = 60.0
    t = start
    while t + slice_len <= end and len(out) < 12:
        lead_slice = slice_cols(lead_cols, t, t + slice_len)
        follow_slice_t, follow_slice_p = slice_series(follow_times, follow_prices, t, t + slice_len)
        if lead_slice and len(follow_slice_t) >= 30:
            lag, match = best_lag(lag_curve(lead_slice, follow_slice_t, follow_slice_p, rng))
            if lag is not None and match >= 0.3:
                out.append(lag)
        t += slice_len
    if not out:
        lag, _match = best_lag(lag_curve(lead_cols, follow_times, follow_prices, rng))
        if lag is not None:
            out.append(lag)
    return out


def slice_cols(cols, start, end):
    times, bids, asks = cols
    i = bisect_right(times, start)
    j = bisect_right(times, end)
    if j - i < 20:
        return None
    return times[i:j], bids[i:j], asks[i:j]


def slice_series(times, prices, start, end):
    i = bisect_right(times, start)
    j = bisect_right(times, end)
    return times[i:j], prices[i:j]


def has_overlap(ref_cols, po_cols, min_samples: int = 30) -> bool:
    """True when the feed and PocketOption share a moving price window."""
    if not ref_cols or not po_cols:
        return False
    ref_t, po_t, po_p = ref_cols[0], po_cols[0], po_cols[1]
    if len(ref_t) < min_samples or len(po_t) < min_samples:
        return False
    start = max(ref_t[0], po_t[0])
    end = min(ref_t[-1], po_t[-1])
    if end - start < 30:
        return False
    i = bisect_right(po_t, start)
    j = bisect_right(po_t, end)
    if j - i < min_samples:
        return False
    window = po_p[i:j]
    return max(window) > min(window)


def feed_vs_po(ref, po, symbol, rng) -> dict | None:
    if symbol not in ref or symbol not in po:
        return None
    cols = ref[symbol]
    po_t, po_p = po[symbol]
    if len(cols[0]) < 30 or len(po_t) < 30:
        return None
    curve = lag_curve(cols, po_t, po_p, rng)
    lag, match = best_lag(curve)
    samples = lag_samples(cols, po_t, po_p, rng)
    return {
        "n": len(cols[0]),
        "rate": update_rate(cols[0]),
        "lag": lag,
        "match": match,
        "median": percentile(samples, 50) if samples else lag,
        "p10": percentile(samples, 10) if samples else lag,
        "p90": percentile(samples, 90) if samples else lag,
    }


def replay_focus_rates(root, days, feed, cfg, pairs=None, cache=None) -> dict[str, dict]:
    """Baseline replay win rate at 0.45 s. Does not change the caller's config."""
    import replay
    from dataclasses import replace

    wanted = list(pairs or FOCUS)
    focus = replace(cfg, symbols=wanted, signal_feed=feed)
    out = {}
    cache = cache if cache is not None else {}
    for symbol in wanted:
        trades = []
        one = replace(focus, symbols=[symbol])
        for day_name in days:
            key = (day_name, feed)
            if key not in cache:
                cache[key] = replay.Day(str(root), day_name, feed=feed)
            day = cache[key]
            if symbol not in day.mt5 or symbol not in day.po:
                continue
            cands = replay.impulse_candidates(day, one)
            trades.extend(replay.run_rules(day, cands, "baseline", {"expiry": 60},
                                           0.45, False, cfg=one, fallback_payout=0.75))
        out[symbol] = replay.summary(trades, 0.75)
    return out


def print_side_by_side(root, days, feeds, cfg=None, pairs=None, replay_wins=True) -> None:
    """One table per chosen pair: lag vs PocketOption, match, rate, replay win rate."""
    from pobot.tickstore import load_day

    symbols = list(pairs or FOCUS)
    rng = random.Random(1)
    cache = {}
    loaded = {}
    rates = {}
    if cfg is not None and replay_wins:
        for feed in feeds:
            rates[feed] = replay_focus_rates(root, days, feed, cfg, pairs=symbols, cache=cache)
    print("\nside-by-side vs PocketOption (positive lag = PocketOption is later)")
    for symbol in symbols:
        present = False
        for day in days:
            for feed in feeds:
                key = (day, feed)
                if key not in loaded:
                    loaded[key] = load_day(root, day, feed)
                ref, po = loaded[key]
                if symbol in ref and symbol in po:
                    present = True
        if not present:
            continue
        print(f"\n{symbol}")
        print(f"{'feed':12s} {'ticks':>8s} {'upd/s':>7s} {'lag ms':>8s} {'p10':>6s} {'p90':>6s} "
              f"{'match':>6s} {'win@0.45s':>10s}")
        for feed in feeds:
            stats = []
            for day in days:
                key = (day, feed)
                if key not in loaded:
                    loaded[key] = load_day(root, day, feed)
                ref, po = loaded[key]
                row = feed_vs_po(ref, po, symbol, rng)
                if row:
                    stats.append(row)
            if not stats:
                print(f"{feed:12s} {'—':>8s}")
                continue
            n = sum(s["n"] for s in stats)
            rate = sum(s["rate"] for s in stats) / len(stats)
            lag = percentile([s["median"] for s in stats if s["median"] is not None], 50)
            p10 = percentile([s["p10"] for s in stats if s["p10"] is not None], 50)
            p90 = percentile([s["p90"] for s in stats if s["p90"] is not None], 50)
            match = sum(s["match"] for s in stats if not math.isnan(s["match"])) / max(
                1, sum(1 for s in stats if not math.isnan(s["match"])))
            win = ""
            summary = (rates.get(feed) or {}).get(symbol) or {}
            if summary.get("n"):
                win = f"{summary['rate']:.1%}/{summary['n']}"
            print(f"{feed:12s} {n:8d} {rate:7.2f} {lag:8.0f} {p10:6.0f} {p90:6.0f} "
                  f"{match:6.2f} {win:>10s}")

    if "iq" in feeds and "exnova" in feeds:
        print("\nIQ Option vs Exnova (same feed if lag is within 50 ms and match >= 0.95)")
        for symbol in symbols:
            votes = []
            for day in days:
                if (day, "iq") not in loaded:
                    loaded[(day, "iq")] = load_day(root, day, "iq")
                if (day, "exnova") not in loaded:
                    loaded[(day, "exnova")] = load_day(root, day, "exnova")
                left, _ = loaded[(day, "iq")]
                right, _ = loaded[(day, "exnova")]
                row = same_feed(left, right, symbol, rng)
                if row:
                    votes.append(row)
            if not votes:
                continue
            lag = percentile([v["lag"] for v in votes if v["lag"] is not None], 50)
            match = sum(v["match"] for v in votes) / len(votes)
            same = all(v["same"] for v in votes)
            print(f"  {symbol}: lag {lag:.0f} ms, match {match:.2f}, "
                  f"{'effectively the same feed' if same else 'not the same feed'}")


def same_feed(left, right, symbol, rng) -> dict | None:
    """IQ Option vs Exnova: near-zero lag and a strong match means one feed."""
    if symbol not in left or symbol not in right:
        return None
    right_t = right[symbol][0]
    right_p = mids(right[symbol])
    curve = lag_curve(left[symbol], right_t, right_p, rng, warmup=0.5)
    lag, match = best_lag(curve)
    same = lag is not None and abs(lag) <= 50 and match >= 0.95
    return {"lag": lag, "match": match, "same": same,
            "rate_left": update_rate(left[symbol][0]),
            "rate_right": update_rate(right[symbol][0])}
