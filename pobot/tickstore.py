"""Saving and loading recorded prices.

Layout (one folder per UTC day):

    data/2026-11-20/mt5.csv.gz      receive_time,symbol,bid,ask
    data/2026-11-20/po.csv.gz       receive_time,symbol,price,server_time
    data/2026-11-20/payout.csv.gz   receive_time,symbol,payout_percent

receive_time is this computer's clock (time.time()), so both feeds are on the
same clock and can be compared directly.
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
    try:
        with gzip.open(path, "rt", encoding="utf-8") as f:
            for line in f:
                yield line
    except (EOFError, OSError):   # file cut short by a crash or power loss: keep what was read
        return


def load_day(root: str | Path, day: str):
    """Returns (mt5, po): {symbol: (times, bids, asks)} and {symbol: (times, prices)}."""
    folder = Path(root) / day
    mt5: dict[str, tuple[array, array, array]] = {}
    for line in _read_lines(folder / "mt5.csv.gz"):
        parts = line.rstrip("\n").split(",")
        if len(parts) != 4:
            continue
        try:
            t, bid, ask = float(parts[0]), float(parts[2]), float(parts[3])
        except ValueError:
            continue
        cols = mt5.setdefault(parts[1], (array("d"), array("d"), array("d")))
        cols[0].append(t), cols[1].append(bid), cols[2].append(ask)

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
    return mt5, po


def list_days(root: str | Path) -> list[str]:
    root = Path(root)
    if not root.exists():
        return []
    return sorted(p.name for p in root.iterdir() if p.is_dir() and (p / "po.csv.gz").exists())
