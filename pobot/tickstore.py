"""Saving and loading recorded prices.

Layout (one folder per UTC day):

    data/2026-11-20/mt5.csv.gz         receive_time,symbol,bid,ask[,point]
    data/2026-11-20/mt5_NAME.csv.gz    extra MT5 terminal / broker, same columns
    data/2026-11-20/iq.csv.gz          receive_time,symbol,open,high,low,close,candle_time
    data/2026-11-20/iq_ticks.csv.gz    receive_time,symbol,bid,ask,point
    data/2026-11-20/exnova_ticks.csv.gz  receive_time,symbol,bid,ask,point
    data/2026-11-20/exnova.csv.gz      receive_time,symbol,open,high,low,close,candle_time
    data/2026-11-20/olymp.csv.gz       receive_time,symbol,price,server_time
    data/2026-11-20/po.csv.gz          receive_time,symbol,price,server_time
    data/2026-11-20/payout.csv.gz      receive_time,symbol,payout_percent

receive_time is this computer's clock (time.time()), so every feed is on the
same clock and can be compared directly. Old 4-column mt5 files still load.
"""
from __future__ import annotations

import datetime
import gzip
from array import array
from pathlib import Path


def day_of(t: float) -> str:
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%Y-%m-%d")


class TickWriter:
    def __init__(self, root: str | Path):
        self.root = Path(root)
        self._files: dict[tuple[str, str], object] = {}

    def write(self, name: str, t: float, *fields) -> None:
        key = (day_of(t), name)
        f = self._files.get(key)
        if f is None:
            for old in [k for k in self._files if k[1] == name]:   # a new day began
                self._files.pop(old).close()
            folder = self.root / key[0]
            folder.mkdir(parents=True, exist_ok=True)
            f = gzip.open(folder / f"{name}.csv.gz", "at", encoding="utf-8", newline="")
            self._files[key] = f
        f.write(",".join([f"{t:.4f}", *map(str, fields)]) + "\n")

    def flush(self) -> None:
        for f in self._files.values():
            f.flush()

    def close(self) -> None:
        for f in self._files.values():
            f.close()
        self._files.clear()


def _read_lines(path: Path):
    if not path.exists():
        return
    try:
        with gzip.open(path, "rt", encoding="utf-8") as f:
            for line in f:
                yield line
    except (EOFError, OSError):   # file cut short by a crash or power loss: keep what was read
        return


def load_ticks(path: Path) -> dict[str, tuple[array, array, array]]:
    ticks: dict[str, tuple[array, array, array]] = {}
    for line in _read_lines(path):
        parts = line.rstrip("\n").split(",")
        if len(parts) < 4:
            continue
        try:
            t, bid, ask = float(parts[0]), float(parts[2]), float(parts[3])
        except ValueError:
            continue
        cols = ticks.setdefault(parts[1], (array("d"), array("d"), array("d")))
        cols[0].append(t), cols[1].append(bid), cols[2].append(ask)
    return ticks


def load_day(root: str | Path, day: str, feed: str = "mt5"):
    """Returns (ref, po): {symbol: (times, bids, asks)} and {symbol: (times, prices)}.

    `feed` is "mt5" for the primary terminal, or "mt5_NAME" / "iq" / "iq_candles".
    IQ Option ticks are preferred for "iq". Old candle-only files still load,
    using bid=low and ask=high so the rest of the tools can treat them like ticks.
    """
    folder = Path(root) / day
    if feed in ("iq", "iq_ticks"):
        tick_path = folder / "iq_ticks.csv.gz"
        if tick_path.exists():
            ref = load_ticks(tick_path)
        else:
            ref = load_iq_candles(folder)
    elif feed == "iq_candles":
        ref = load_iq_candles(folder)
    elif feed == "exnova":
        tick_path = folder / "exnova_ticks.csv.gz"
        ref = load_ticks(tick_path) if tick_path.exists() else load_named_candles(folder, "exnova")
    elif feed == "olymp":
        ref = load_price_feed(folder / "olymp.csv.gz")
    else:
        name = "mt5" if feed == "mt5" else feed
        ref = load_ticks(folder / f"{name}.csv.gz")

    po: dict[str, tuple[array, array]] = {}
    for line in _read_lines(folder / "po.csv.gz"):
        parts = line.rstrip("\n").split(",")
        if len(parts) < 3:
            continue
        try:
            t, price = float(parts[0]), float(parts[2])
        except ValueError:
            continue
        cols = po.setdefault(parts[1], (array("d"), array("d")))
        cols[0].append(t), cols[1].append(price)
    return ref, po


def load_price_feed(path: Path) -> dict[str, tuple[array, array, array]]:
    """Load a one-price feed as bid=ask=price, same shape as tick files."""
    ticks: dict[str, tuple[array, array, array]] = {}
    for line in _read_lines(path):
        parts = line.rstrip("\n").split(",")
        if len(parts) < 3:
            continue
        try:
            t, price = float(parts[0]), float(parts[2])
        except ValueError:
            continue
        cols = ticks.setdefault(parts[1], (array("d"), array("d"), array("d")))
        cols[0].append(t), cols[1].append(price), cols[2].append(price)
    return ticks


def load_named_candles(folder: Path, name: str) -> dict[str, tuple[array, array, array]]:
    ref: dict[str, tuple[array, array, array]] = {}
    for line in _read_lines(folder / f"{name}.csv.gz"):
        parts = line.rstrip("\n").split(",")
        if len(parts) < 6:
            continue
        try:
            t, high, low = float(parts[0]), float(parts[3]), float(parts[4])
        except ValueError:
            continue
        cols = ref.setdefault(parts[1], (array("d"), array("d"), array("d")))
        cols[0].append(t), cols[1].append(low), cols[2].append(high)
    return ref


def load_iq_candles(folder: Path) -> dict[str, tuple[array, array, array]]:
    return load_named_candles(folder, "iq")


def load_payouts(root: str | Path, day: str) -> dict[str, tuple[array, array]]:
    """{symbol: (times, payout_percent)} from payout.csv.gz, or {} if missing."""
    out: dict[str, tuple[array, array]] = {}
    for line in _read_lines(Path(root) / day / "payout.csv.gz"):
        parts = line.rstrip("\n").split(",")
        if len(parts) < 3:
            continue
        try:
            t, payout = float(parts[0]), float(parts[2])
        except ValueError:
            continue
        cols = out.setdefault(parts[1], (array("d"), array("d")))
        cols[0].append(t), cols[1].append(payout)
    return out


def list_feeds(root: str | Path, day: str) -> list[str]:
    folder = Path(root) / day
    names = []
    if (folder / "mt5.csv.gz").exists():
        names.append("mt5")
    names.extend(sorted(p.name[:-7] for p in folder.glob("mt5_*.csv.gz")))
    if (folder / "iq_ticks.csv.gz").exists():
        names.append("iq")
    elif (folder / "iq.csv.gz").exists():
        names.append("iq")
    if (folder / "iq.csv.gz").exists():
        names.append("iq_candles")
    if (folder / "exnova_ticks.csv.gz").exists() or (folder / "exnova.csv.gz").exists():
        names.append("exnova")
    if (folder / "olymp.csv.gz").exists():
        names.append("olymp")
    return names


def list_days(root: str | Path) -> list[str]:
    root = Path(root)
    if not root.exists():
        return []
    return sorted(p.name for p in root.iterdir() if p.is_dir() and (p / "po.csv.gz").exists())
