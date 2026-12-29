"""Entry point.

  python run.py --simulate            offline test, no network, no MT5
  python run.py                       connect and log signals only (dry run)
  python run.py --live                place orders on the DEMO account
  python run.py --live --real         place orders on the REAL account
                                      (also needs "account": 0 in settings.json)
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import sys

from pobot import config
from pobot.bot import Bot


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--settings", default="settings.json")
    ap.add_argument("--simulate", action="store_true", help="offline run with fake prices")
    ap.add_argument("--live", action="store_true", help="actually send orders")
    ap.add_argument("--real", action="store_true", help="allow the real-money account")
    ap.add_argument("--seconds", type=float, help="stop after this many seconds")
    ap.add_argument("--log-frames", action="store_true", help="print raw websocket traffic")
    args = ap.parse_args()

    logging.basicConfig(level=logging.DEBUG if args.log_frames else logging.INFO,
                        format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    for noisy in ("websockets", "asyncio"):   # their debug output duplicates ours
        logging.getLogger(noisy).setLevel(logging.INFO)

    if args.simulate:
        from pobot.feeds import SimFeed
        from pobot.po_client import FakeClient

        cfg = config.load("settings.example.json")
        cfg.expiry = 2
        cfg.bar_seconds = 1          # 1-second volatility bars so the warm-up takes seconds
        cfg.pause_ms = 200
        feed, client = SimFeed(cfg), FakeClient(cfg)
        feed.listener = client.mirror
        bot = Bot(cfg, feed, client, live=True, trades_file=None)
        asyncio.run(bot.run(args.seconds or 15))
        print(f"simulation: {bot.orders} orders, {bot.closed} closed, profit {bot.profit:+.2f}")
        for line in bot.summary():
            print(line)
        return 0

    from pobot.feeds import MT5Feed
    from pobot.po_client import POClient

    cfg = config.load(args.settings)
    if not cfg.is_demo and not args.real:
        print('settings.json selects the REAL account ("account": 0). Add --real to confirm.')
        return 2
    if args.real and cfg.is_demo:
        print('--real was given but settings.json has "account": 1 (demo). Refusing to guess.')
        return 2
    if not cfg.session or not cfg.uid:
        print("Fill in uid and the session value for your own account in settings.json.")
        return 2

    mode = ("LIVE" if args.live else "dry run") + (" on DEMO" if cfg.is_demo else " on REAL MONEY")
    logging.getLogger("bot").info("starting: %s, %d symbols", mode, len(cfg.symbols))
    bot = Bot(cfg, MT5Feed(cfg), POClient(cfg, args.log_frames), live=args.live)
    try:
        asyncio.run(bot.run(args.seconds))
    except KeyboardInterrupt:
        pass
    if args.live:
        print(f"session: {bot.orders} orders, {bot.closed} closed, profit {bot.profit:+.2f}")
    else:
        print(f"session: {bot.orders} signals (dry run, no orders sent)")
    for line in bot.summary():
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
