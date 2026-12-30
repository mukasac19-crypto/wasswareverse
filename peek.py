"""Quick look at recorded data: how much was saved, and how far PocketOption trails MT5.

    python peek.py                      # all days in data/, every recorded feed
    python peek.py --data data-real     # the real-account recording
    python peek.py --feed iq            # one feed only
    python peek.py --compare            # side-by-side table, including replay at 0.45 s

Safe to run while record.py is still writing (it reads up to the last flush).

The lag test: for many moments, compare PocketOption's move over the last
second with MT5's move over a second that ended L ms earlier. The L where the
two match best is how far PocketOption trails MT5. The real account holds an
order for about 450 ms, so only a lag well above 450 ms leaves anything to trade.
"""
from __future__ import annotations

import argparse
import math
import random
from bisect import bisect_right

from pobot.compare import has_overlap, print_side_by_side
from pobot.tickstore import list_days, list_feeds, load_day
from pobot import config

LAGS_MS = list(range(0, 2001, 50))
WINDOW = 1.0          # seconds of movement compared
SAMPLES = 20000


def value_at(times, values, t):
    i = bisect_right(times, t) - 1
    return values[i] if i >= 0 else None


def correlation(xs, ys):
    n = len(xs)
    if n < 30:
        return float("nan")
    mx, my = sum(xs) / n, sum(ys) / n
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    sxx = sum((x - mx) ** 2 for x in xs)
    syy = sum((y - my) ** 2 for y in ys)
    return sxy / math.sqrt(sxx * syy) if sxx > 0 and syy > 0 else float("nan")


def lag_curve(mt5_cols, po_cols, rng):
    mt_t, bids, asks = mt5_cols
    mids = [(b + a) / 2 for b, a in zip(bids, asks)]
    po_t, po_p = po_cols
    start = max(mt_t[0], po_t[0]) + WINDOW + 3
    times = [t for t in po_t if t > start]
    if len(times) > SAMPLES:
        times = rng.sample(times, SAMPLES)
    d_po = []
    for t in times:
        a, b = value_at(po_t, po_p, t), value_at(po_t, po_p, t - WINDOW)
        d_po.append(None if a is None or b is None else a - b)
    curve = {}
    for lag_ms in LAGS_MS:
        L = lag_ms / 1000
        xs, ys = [], []
        for t, dp in zip(times, d_po):
            if dp is None:
                continue
            a, b = value_at(mt_t, mids, t - L), value_at(mt_t, mids, t - L - WINDOW)
            if a is None or b is None:
                continue
            xs.append(a - b)
            ys.append(dp)
        curve[lag_ms] = correlation(xs, ys)
    return curve


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data", default="data")
    ap.add_argument("--days", nargs="*")
    ap.add_argument("--feed", default="", help="one feed: mt5, mt5_NAME, iq, exnova, or olymp")
    ap.add_argument("--compare", action="store_true", help="print the side-by-side feed table")
    ap.add_argument("--pairs", default="", help="comma-separated pairs for the side-by-side table")
    ap.add_argument("--settings", default="settings.json")
    args = ap.parse_args()
    days = args.days or list_days(args.data)
    if not days:
        raise SystemExit(f"No recordings found in {args.data}/.")
    rng = random.Random(1)

    for day in days:
        feeds = [args.feed] if args.feed else [f for f in list_feeds(args.data, day) if f != "iq_candles"]
        if not feeds:
            feeds = ["mt5"]
        _, po = load_day(args.data, day)
        for feed in feeds:
            ref, _ = load_day(args.data, day, feed)
            print(f"\n=== {args.data}/{day}  feed {feed} ===")
            print(f"{'pair':8s} {'ref ticks':>10s} {'PO prices':>10s} {'hours':>6s} {'PO gap':>7s}  "
                  f"{'lag':>6s} {'match':>6s} {'@0ms':>6s} {'@450ms':>7s}  verdict")
            for sym in sorted(po):
                pt, pp = po[sym]
                hours = (pt[-1] - pt[0]) / 3600 if len(pt) > 1 else 0
                gaps = sorted(pt[i + 1] - pt[i] for i in range(0, len(pt) - 1, max(1, len(pt) // 5000)))
                gap_ms = gaps[len(gaps) // 2] * 1000 if gaps else float("nan")
                n_mt = len(ref[sym][0]) if sym in ref else 0
                line = f"{sym:8s} {n_mt:10d} {len(pt):10d} {hours:6.1f} {gap_ms:5.0f}ms  "
                if n_mt < 100 or len(pt) < 100:
                    print(line + "  (not enough data)")
                    continue
                if not has_overlap(ref[sym], po[sym]):
                    print(line + "  (no PocketOption overlap)")
                    continue
                curve = lag_curve(ref[sym], po[sym], rng)
                good = {k: v for k, v in curve.items() if not math.isnan(v)}
                if not good:
                    print(line + "  (no PocketOption overlap)")
                    continue
                best = max(good, key=good.get)
                c0, c450 = good.get(0, float("nan")), good.get(450, float("nan"))
                if best >= 700:
                    verdict = "lags past the 450 ms hold: worth testing"
                elif best >= 450:
                    verdict = "borderline"
                else:
                    verdict = "lag shorter than the hold: no edge"
                print(line + f"{best:4d}ms {good[best]:6.2f} {c0:6.2f} {c450:7.2f}  {verdict}")
    print("\nlag = how far PocketOption trails that feed. match = how closely the two agree at that lag "
          "(1.00 = identical moves, under 0.30 = they barely move together).")
    feeds = []
    for day in days:
        for name in list_feeds(args.data, day):
            if name not in feeds and name != "iq_candles":
                feeds.append(name)
    cfg = None
    try:
        cfg = config.load_or_example(args.settings)
    except (OSError, ValueError):
        cfg = None
    if args.compare or not args.feed:
        pairs = [p.strip().upper() for p in args.pairs.split(",") if p.strip()] or None
        if pairs is None and cfg is not None:
            pairs = list(cfg.symbols)
        print_side_by_side(args.data, days, feeds, cfg, pairs=pairs)


if __name__ == "__main__":
    main()
