"""Record every reference feed and PocketOption prices for later replay. Trades nothing.

    python record.py --hours 24
    python record.py --settings settings.json --data data --hours 72
    python record.py --hours 0.02 --debug-olymp
    python record.py --olymp-probe AUDCAD --debug-olymp

Use the DEMO settings (settings.json): only prices are needed, and demo prices
are the same stream. It can run next to a trading bot.

What gets saved, on this computer's clock:
  mt5.csv.gz / mt5_NAME.csv.gz   MetaTrader 5 ticks, if a terminal is available
  iq_ticks.csv.gz                IQ Option live bid/ask, if IQOption.ssid is set
  iq.csv.gz                      IQ Option 1-second candles, if IQOption.ssid is set
  exnova_ticks.csv.gz            Exnova live bid/ask, if Exnova.ssid is set
  exnova.csv.gz                  Exnova 1-second candles, if Exnova.ssid is set
  olymp.csv.gz                   Olymp Trade live quotes, if OlympTrade.accessToken is set
  po.csv.gz                      PocketOption quotes
  payout.csv.gz                  PocketOption payouts

OTC symbols are skipped. Each extra feed stays off until its own session value is set.

Files go to data/<UTC date>/ ; roughly 50-150 MB per busy day, compressed.
This script never places orders.
"""
from __future__ import annotations

import argparse
import asyncio
import atexit
import logging
import signal
import time
from collections import Counter
from pathlib import Path

from pobot import config
from pobot.feeds import MT5Feed
from pobot.iq_client import EXNOVA_URL, IQClient
from pobot.olymp_client import OlympClient
from pobot.po_client import POClient
from pobot.tickstore import TickWriter, close_open_writers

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
    data_path = Path(args.data).resolve()
    if "onedrive" in str(data_path).lower():
        log.warning(
            "data folder is inside OneDrive (%s). Pause OneDrive while recording, "
            "or pass --data with a folder outside OneDrive.", data_path)
    if not cfg.session or not cfg.uid:
        raise SystemExit("Fill in uid and the session value for your own account in settings.json.")

    feed_symbols = cfg.symbols + [s for s in EXTRA_MAJORS if s not in cfg.symbols]
    feeds: list[MT5Feed] = []
    if _mt5_available():
        feeds = _open_feeds(cfg, feed_symbols)
    elif cfg.iq_ready() or cfg.exnova_ready() or cfg.olymp_ready():
        log.warning("MetaTrader 5 is not available here; recording the configured quote feeds and PocketOption only")
    else:
        raise SystemExit(
            "Nothing to record as a reference feed.\n"
            "On Windows, open MetaTrader 5 and install MetaTrader5.\n"
            "Or set IQOption.ssid, Exnova.ssid, or OlympTrade.accessToken.")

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
    extra_tasks = []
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

    if cfg.exnova_ready():
        exnova = IQClient(cfg, url=EXNOVA_URL, ssid=cfg.exnova_ssid, label="Exnova")

        def on_exnova_candle(symbol, t, open_, high, low, close) -> None:
            writer.write("exnova", time.time(), symbol, open_, high, low, close, f"{t:.3f}")
            counts["exnova"] += 1

        def on_exnova_tick(symbol, bid, ask, point) -> None:
            writer.write("exnova_ticks", time.time(), symbol, bid, ask, point)
            counts["exnova_ticks"] += 1

        exnova.on_candle = on_exnova_candle
        exnova.on_tick = on_exnova_tick
        extra_tasks.append(asyncio.create_task(exnova.run()))
        log.info("also recording Exnova live ticks and 1-second candles")

    olymp = None
    if cfg.olymp_ready():
        counts["olymp"] = 0
        olymp = OlympClient(cfg, debug=args.debug_olymp)

        def on_olymp_tick(symbol, bid, ask, point) -> None:
            writer.write("olymp", time.time(), symbol, bid, "")
            counts["olymp"] += 1

        olymp.on_tick = on_olymp_tick

        def on_olymp_extra(symbol, value, server_time) -> None:
            stamp = "" if server_time is None else f"{server_time:.3f}"
            writer.write("olymp_extra", time.time(), symbol, value, stamp)

        olymp.on_extra = on_olymp_extra
        extra_tasks.append(asyncio.create_task(olymp.run()))
        log.info("also recording Olymp Trade live quotes")
        if args.debug_olymp:
            log.info("Olymp Trade debug is on: subscribe is summarised, and the first 40 incoming frames are printed with secrets redacted")

    log.info("recording %d MT5 feed(s), IQ %s, Exnova %s, Olymp %s, %d PocketOption symbols to %s/",
             len(feeds), "on" if iq_task else "off",
             "on" if cfg.exnova_ready() else "off",
             "on" if cfg.olymp_ready() else "off",
             len(cfg.symbols), args.data)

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
                if olymp is not None:
                    log.info("olymp ticks by pair: %s", olymp.pair_summary())
                last_report = now
            await asyncio.sleep(0.002)
    finally:
        client_task.cancel()
        if iq_task:
            iq_task.cancel()
        for task in extra_tasks:
            task.cancel()
        await asyncio.gather(*[t for t in (client_task, iq_task, *extra_tasks) if t], return_exceptions=True)
        writer.close()
        if feeds and not multi:
            feeds[0].stop()
        log.info("stopped: %s", ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))
        if olymp is not None:
            log.info("olymp ticks by pair: %s", olymp.pair_summary())
        if olymp is not None and counts["olymp"] == 0:
            log.warning(
                "Olymp Trade saved 0 rows. %s",
                "Auth failed." if olymp.auth_failed else
                "See the Olymp warnings above, or re-run with --debug-olymp.")


async def probe_olymp(args) -> None:
    cfg_path = Path(args.settings)
    if not cfg_path.exists():
        raise SystemExit(f"{cfg_path} is missing. Copy settings.example.json to settings.json first.")
    cfg = config.load(cfg_path)
    if not cfg.olymp_ready():
        raise SystemExit("Set OlympTrade.accessToken in settings.json before probing.")
    from pobot.olymp_client import probe_pair
    result = await probe_pair(cfg, args.olymp_probe, debug=args.debug_olymp)
    print(f"Olymp Trade probe {args.olymp_probe}: {result}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--settings", default="settings.json")
    ap.add_argument("--data", default="data")
    ap.add_argument("--hours", type=float, default=24)
    ap.add_argument("--debug-olymp", action="store_true",
                    help="print the first Olymp Trade frames with tokens redacted")
    ap.add_argument("--olymp-probe", default="",
                    help="subscribe to one Olymp Trade pair on its own connection and report the result")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    atexit.register(close_open_writers)

    def _stop(signum, frame):
        close_open_writers()
        raise KeyboardInterrupt

    signal.signal(signal.SIGINT, _stop)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _stop)
    try:
        if args.olymp_probe:
            asyncio.run(probe_olymp(args))
        else:
            asyncio.run(record(args))
    except KeyboardInterrupt:
        close_open_writers()
        log.info("recording stopped")


if __name__ == "__main__":
    main()
