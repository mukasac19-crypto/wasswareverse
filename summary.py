"""Summarise trades.csv and recordings without placing any orders.

    python summary.py
    python summary.py --trades trades.csv --data data

Prints win rate, the Wilson 95% range, payout, P&L, how much lead was left
when each order opened, and the same numbers split by pair and by hour.
Old trades.csv files with fewer columns still work.
"""
from __future__ import annotations

import argparse
import csv
import math
import statistics
from collections import defaultdict
from datetime import datetime
from pathlib import Path

from pobot.tickstore import list_days, list_feeds, load_day, load_payouts


def wilson(wins: int, n: int) -> tuple[float, float]:
    if n == 0:
        return 0.0, 0.0
    z, p = 1.96, wins / n
    centre = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return centre - half, centre + half


def _float(row: dict, key: str) -> float | None:
    value = row.get(key, "")
    if value in ("", None):
        return None
    try:
        return float(value)
    except ValueError:
        return None


def load_trades(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open(newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def trade_stats(rows: list[dict]) -> dict:
    profits = [_float(r, "profit") for r in rows]
    profits = [p for p in profits if p is not None]
    wins = sum(p > 0 for p in profits)
    losses = sum(p < 0 for p in profits)
    ties = sum(p == 0 for p in profits)
    decided = wins + losses
    lo, hi = wilson(wins, decided)
    pays = []
    for r in rows:
        profit, amount = _float(r, "profit"), _float(r, "amount")
        if profit is not None and amount and profit > 0:
            pays.append(profit / amount)
    leads = [_float(r, "lead_at_open") for r in rows]
    if not any(v is not None for v in leads):
        leads = [_float(r, "edge_pts") for r in rows]
    leads = [v for v in leads if v is not None]
    return {
        "n": len(profits), "wins": wins, "losses": losses, "ties": ties,
        "rate": wins / decided if decided else 0.0, "lo": lo, "hi": hi,
        "pnl": sum(profits), "payout": statistics.mean(pays) if pays else 0.0,
        "leads": leads,
    }


def print_stats(title: str, s: dict) -> None:
    print(f"{title}: {s['n']} closed, {s['wins']}+/{s['losses']}-/{s['ties']}=, "
          f"win {s['rate']:.1%} (95%: {s['lo']:.1%}-{s['hi']:.1%}), "
          f"payout {s['payout']:.2f}, P&L {s['pnl']:+.2f}")
    if s["leads"]:
        leads = sorted(s["leads"])
        mid = leads[len(leads) // 2]
        print(f"  lead at open: mean {statistics.mean(leads):+.1f} pts, "
              f"median {mid:+.1f}, min {leads[0]:+.1f}, max {leads[-1]:+.1f}, "
              f"still ahead in {100 * sum(v > 0 for v in leads) / len(leads):.0f}%")


def hour_of(row: dict) -> str:
    stamp = row.get("time") or ""
    try:
        return datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S").strftime("%H:00")
    except ValueError:
        return "unknown"


def summarise_trades(path: Path) -> None:
    rows = load_trades(path)
    if not rows:
        print(f"No trades found in {path}.")
        return
    print_stats(str(path), trade_stats(rows))
    by_pair: dict[str, list] = defaultdict(list)
    by_hour: dict[str, list] = defaultdict(list)
    for row in rows:
        by_pair[row.get("symbol", "?")].append(row)
        by_hour[hour_of(row)].append(row)
    print("by pair:")
    for symbol in sorted(by_pair):
        print_stats(f"  {symbol}", trade_stats(by_pair[symbol]))
    print("by hour:")
    for hour in sorted(by_hour):
        print_stats(f"  {hour}", trade_stats(by_hour[hour]))


def summarise_recordings(root: Path) -> None:
    days = list_days(root)
    if not days:
        print(f"No recordings found in {root}/.")
        return
    print(f"recordings in {root}/:")
    for day in days:
        feeds = list_feeds(root, day)
        _, po = load_day(root, day)
        payouts = load_payouts(root, day)
        po_n = sum(len(cols[0]) for cols in po.values())
        print(f"  {day}: feeds {', '.join(feeds) or 'none'}, "
              f"{po_n} PocketOption prices, {len(payouts)} payout series")
        for feed in feeds:
            ref, _ = load_day(root, day, feed)
            n = sum(len(cols[0]) for cols in ref.values())
            print(f"    {feed}: {n} ticks across {len(ref)} symbols")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--trades", default="trades.csv")
    ap.add_argument("--data", default="data")
    args = ap.parse_args()
    summarise_trades(Path(args.trades))
    summarise_recordings(Path(args.data))


if __name__ == "__main__":
    main()
