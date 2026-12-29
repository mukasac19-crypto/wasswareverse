"""Record every reference feed and PocketOption prices for later replay. Trades nothing.

    python record.py --hours 24
    python record.py --settings settings.json --data data --hours 72

Use the DEMO settings (settings.json): only prices are needed, and demo prices
are the same stream. It can run next to a trading bot.

What gets saved, on this computer's clock:
  mt5.csv.gz / mt5_NAME.csv.gz   MetaTrader 5 ticks, if a terminal is available
  iq_ticks.csv.gz                IQ Option live bid/ask, if IQOption.ssid is set
  iq.csv.gz                      IQ Option 1-second candles, if IQOption.ssid is set
  po.csv.gz                      PocketOption quotes
  payout.csv.gz                  PocketOption payouts

Files go to data/<UTC date>/ ; roughly 50-150 MB per busy day, compressed.
This script never places orders.
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import time
from collections import Counter
from pathlib import Path

from pobot import config
from pobot.feeds import MT5Feed
from pobot.iq_client import IQClient
from pobot.po_client import POClient
from pobot.tickstore import TickWriter

# Majors that are not traded but are needed to build the crosses (idea B).
EXTRA_MAJORS = ["EURUSD", "GBPUSD", "AUDUSD", "USDCAD", "USDCHF", "USDJPY"]

log = logging.getLogger("record")


def _mt5_available() -> bool:
    try:
        import MetaTrader5  # noqa: F401
        return True
    except ImportError:
        return False


def _open_feeds(cfg, symbols: list[str]) -> list[MT5Feed]:
    feeds = []
    for spec in cfg.mt5_feeds:
        feed = MT5Feed(cfg, spec)
        feed.cfg.symbols = symbols
        feeds.append(feed)
    return feeds or [MT5Feed(cfg)]


async def record(args) -> None:
    cfg_path = Path(args.settings)
    if not cfg_path.exists():
        raise SystemExit(
            f"{cfg_path} is missing. Copy settings.example.json to settings.json first.")
    cfg = config.load(cfg_path)
    if not cfg.session or not cfg.uid:
        raise SystemExit("Fill in uid and the session value for your own account in settings.json.")

    feed_symbols = cfg.symbols + [s for s in EXTRA_MAJORS if s not in cfg.symbols]
    feeds: list[MT5Feed] = []
    if _mt5_available():
        feeds = _open_feeds(cfg, feed_symbols)
    elif cfg.iq_ready():
        log.warning("MetaTrader 5 is not available here; recording IQ Option and PocketOption only")
    else:
        raise SystemExit(
            "Nothing to record as a reference feed.\n"
            "On Windows, open MetaTrader 5 and install MetaTrader5.\n"
            "Or set IQOption.ssid to record IQ Option ticks and candles.")

    writer = TickWriter(args.data)
    counts: Counter = Counter()

    multi = len(feeds) > 1
    if feeds and not multi:
        feeds[0].start()

    client = POClient(cfg)

    def on_raw_price(symbol: str, server_time: float, price: float) -> None:
        writer.write("po", time.time(), symbol, price, f"{server_time:.3f}")
        counts["po"] += 1

    client.on_raw_price = on_raw_price
    client_task = asyncio.create_task(client.run())

    iq_task = None
    if cfg.iq_ready():
        iq = IQClient(cfg)

        def on_candle(symbol, t, open_, high, low, close) -> None:
            writer.write("iq", time.time(), symbol, open_, high, low, close, f"{t:.3f}")
            counts["iq"] += 1

        def on_tick(symbol, bid, ask, point) -> None:
            writer.write("iq_ticks", time.time(), symbol, bid, ask, point)
            counts["iq_ticks"] += 1

        iq.on_candle = on_candle
        iq.on_tick = on_tick
        iq_task = asyncio.create_task(iq.run())
        log.info("also recording IQ Option live ticks and 1-second candles")
    elif cfg.volatility_source == "iqoption" or cfg.signal_feed == "iq":
        log.warning("IQ Option is selected but IQOption.ssid is empty; IQ prices will not be recorded")

    log.info("recording %d MT5 feed(s), IQ Option %s, %d PocketOption symbols to %s/",
             len(feeds), "on" if iq_task else "off", len(cfg.symbols), args.data)

    end = time.time() + args.hours * 3600
    last_flush = last_report = last_payout = time.time()
    try:
        while time.time() < end:
            if client_task.done():
                client_task.result()          # re-raises a login failure
            now = time.time()
            for feed in feeds:
                if multi:
                    feed.start()
                ticks = await asyncio.to_thread(feed.poll)
                if multi:
                    feed.stop()
                name = "mt5" if feed.name == "mt5" else f"mt5_{feed.name}"
                for symbol, bid, ask, point in ticks:
                    writer.write(name, now, symbol, bid, ask, point)
                    counts[name] += 1
            if now - last_payout >= 60 and client.payouts:
                for symbol in cfg.symbols:
                    if symbol in client.payouts:
                        writer.write("payout", now, symbol, client.payouts[symbol])
                last_payout = now
            if now - last_flush >= 1:
                writer.flush()
                last_flush = now
            if now - last_report >= 600:
                log.info("so far: %s", ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))
                last_report = now
            await asyncio.sleep(0.002)
    finally:
        client_task.cancel()
        if iq_task:
            iq_task.cancel()
        await asyncio.gather(*[t for t in (client_task, iq_task) if t], return_exceptions=True)
        writer.close()
        if feeds and not multi:
            feeds[0].stop()
        log.info("stopped: %s", ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--settings", default="settings.json")
    ap.add_argument("--data", default="data")
    ap.add_argument("--hours", type=float, default=24)
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    try:
        asyncio.run(record(args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
