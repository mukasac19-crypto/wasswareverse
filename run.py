"""Entry point.

  python run.py --simulate            offline test, no network, no MT5
  python run.py                       connect and log signals only (dry run)
  python run.py --live                place orders on the DEMO account
  python run.py --live --real         place orders on the REAL account
                                      (also needs "account": 0 in settings.json)

Live runs need PocketOption plus a signal feed: MetaTrader 5 on Windows,
or IQ Option ticks when Feeds.signal is "iq" and IQOption.ssid is set.
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path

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

    settings = Path(args.settings)
    if not settings.exists():
        print(f"{settings} is missing. Copy settings.example.json to settings.json "
              "and fill in your own account details.")
        return 2

    from pobot.feeds import MT5Feed, import_mt5, platform_note
    from pobot.iq_client import IQClient
    from pobot.po_client import POClient

    try:
        cfg = config.load(settings)
    except (OSError, ValueError) as exc:
        print(f"Could not read {settings}: {exc}")
        return 2
    note = platform_note()
    if note and cfg.signal_feed != "iq":
        print(note)
    if not cfg.is_demo and not args.real:
        print('settings.json selects the REAL account ("account": 0). Add --real to confirm.')
        return 2
    if args.real and cfg.is_demo:
        print('--real was given but settings.json has "account": 1 (demo). Refusing to guess.')
        return 2
    if not cfg.session or not cfg.uid:
        print("Fill in uid and the session value for your own account in settings.json.")
        return 2
    if (cfg.volatility_source == "iqoption" or cfg.signal_feed == "iq") and not cfg.iq_ready():
        print('IQ Option is selected but IQOption.ssid is empty. '
              "Add the ssid, or set Feeds.signal / Feeds.volatility back to mt5.")
        return 2

    use_iq_signal = cfg.signal_feed == "iq"
    if not use_iq_signal:
        try:
            import_mt5()
        except SystemExit as exc:
            print(exc)
            return 2

    spec = next((s for s in cfg.mt5_feeds if s.name == cfg.signal_feed), None)
    if spec is None and cfg.signal_feed not in ("mt5", "", "iq"):
        print(f"signal feed {cfg.signal_feed!r} is not configured. Use mt5, iq, or a Feeds.mt5 name.")
        return 2

    mode = ("LIVE" if args.live else "dry run") + (" on DEMO" if cfg.is_demo else " on REAL MONEY")
    logging.getLogger("bot").info("starting: %s, %d symbols, signal feed %s, volatility %s",
                                  mode, len(cfg.symbols), cfg.signal_feed, cfg.volatility_source)
    if use_iq_signal:
        from pobot.iq_client import IQFeed
        feed = IQFeed(cfg)
    else:
        feed = MT5Feed(cfg, spec)
    bot = Bot(cfg, feed, POClient(cfg, args.log_frames), live=args.live)
    if cfg.volatility_source == "iqoption":
        if use_iq_signal:
            feed.client.on_candle = lambda symbol, t, open_, high, low, close: bot.strategy.on_vol_candle(
                symbol, high, low, t)
        else:
            iq = IQClient(cfg)
            iq.on_candle = lambda symbol, t, open_, high, low, close: bot.strategy.on_vol_candle(
                symbol, high, low, t)
            bot.vol_feed = iq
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
