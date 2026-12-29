"""Record MetaTrader 5 ticks and PocketOption prices for later replay. Trades nothing.

    python record.py --hours 24
    python record.py --settings settings.json --data data --hours 72

Use the DEMO settings (settings.json): only prices are needed, and demo prices
are the same stream. It can run next to a trading bot; it opens its own
PocketOption connection and reads the same MetaTrader 5 terminal.

Files go to data/<UTC date>/ ; roughly 50-150 MB per busy day, compressed.
"""
from __future__ import annotations

import argparse
import asyncio
import dataclasses
import logging
import time
from collections import Counter

from pobot import config
from pobot.feeds import MT5Feed
from pobot.po_client import POClient
from pobot.tickstore import TickWriter

# Majors that are not traded but are needed to build the crosses (idea B).
EXTRA_MAJORS = ["EURUSD", "GBPUSD", "AUDUSD", "USDCAD", "USDCHF", "USDJPY"]

log = logging.getLogger("record")


async def record(args) -> None:
    cfg = config.load(args.settings)
    feed_symbols = cfg.symbols + [s for s in EXTRA_MAJORS if s not in cfg.symbols]
    feed = MT5Feed(dataclasses.replace(cfg, symbols=feed_symbols))
    feed.start()
    writer = TickWriter(args.data)
    counts: Counter = Counter()

    client = POClient(cfg)

    def on_raw_price(symbol: str, server_time: float, price: float) -> None:
        writer.write("po", time.time(), symbol, price, f"{server_time:.3f}")
        counts["po"] += 1

    client.on_raw_price = on_raw_price
    client_task = asyncio.create_task(client.run())
    log.info("recording %d MT5 symbols and %d PocketOption symbols to %s/",
             len(feed_symbols), len(cfg.symbols), args.data)

    end = time.time() + args.hours * 3600
    last_flush = last_report = last_payout = time.time()
    try:
        while time.time() < end:
            if client_task.done():
                client_task.result()          # re-raises a login failure
            ticks = await asyncio.to_thread(feed.poll)
            now = time.time()
            for symbol, bid, ask, _point in ticks:
                writer.write("mt5", now, symbol, bid, ask)
                counts["mt5"] += 1
            if now - last_payout >= 60 and client.payouts:
                for symbol in cfg.symbols:
                    if symbol in client.payouts:
                        writer.write("payout", now, symbol, client.payouts[symbol])
                last_payout = now
            if now - last_flush >= 1:
                writer.flush()
                last_flush = now
            if now - last_report >= 600:
                log.info("so far: %d MT5 ticks, %d PocketOption prices", counts["mt5"], counts["po"])
                last_report = now
            await asyncio.sleep(0.002)
    finally:
        client_task.cancel()
        await asyncio.gather(client_task, return_exceptions=True)
        writer.close()
        feed.stop()
        log.info("stopped: %d MT5 ticks, %d PocketOption prices recorded", counts["mt5"], counts["po"])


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
