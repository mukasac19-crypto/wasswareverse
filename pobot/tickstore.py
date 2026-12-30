"""Saving and loading recorded prices.

Layout (one folder per UTC day):

    data/2026-11-20/mt5.csv.gz         receive_time,symbol,bid,ask[,point]
    data/2026-11-20/mt5_NAME.csv.gz    extra MT5 terminal / broker, same columns
    data/2026-11-20/iq.csv.gz          receive_time,symbol,open,high,low,close,candle_time
    data/2026-11-20/iq_ticks.csv.gz    receive_time,symbol,bid,ask,point
    data/2026-11-20/exnova_ticks.csv.gz  receive_time,symbol,bid,ask,point
    data/2026-11-20/exnova.csv.gz      receive_time,symbol,open,high,low,close,candle_time
    data/2026-11-20/olymp.csv.gz       receive_time,symbol,price,server_time
    data/2026-11-20/olymp_extra.csv.gz receive_time,symbol,value,server_time
    data/2026-11-20/po.csv.gz          receive_time,symbol,price,server_time
    data/2026-11-20/payout.csv.gz      receive_time,symbol,payout_percent

If a daily file is damaged, the next recording writes a new session file
such as mt5.s20261229T120000.csv.gz instead of appending after the damage.
Loaders read the daily file and every session file for that feed.

receive_time is this computer's clock (time.time()), so every feed is on the
same clock and can be compared directly. Old 4-column mt5 files still load.

A damaged gzip keeps every complete line that can be recovered and prints
one warning. peek, replay, and summary all read through this module.
"""
from __future__ import annotations

import datetime
import gzip
import zlib
from array import array
from pathlib import Path

GZIP_MAGIC = b"\x1f\x8b"
_warned: set[str] = set()
_open_writers: list["TickWriter"] = []


def day_of(t: float) -> str:
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%Y-%m-%d")


def close_open_writers() -> None:
    """Close every writer that is still open. Safe to call more than once."""
    for writer in list(_open_writers):
        writer.close()


class TickWriter:
    def __init__(self, root: str | Path):
        self.root = Path(root)
        self._files: dict[tuple[str, str], object] = {}
        self._paths: dict[tuple[str, str], Path] = {}
        _open_writers.append(self)

    def write(self, name: str, t: float, *fields) -> None:
        key = (day_of(t), name)
        f = self._files.get(key)
        if f is None:
            for old in [k for k in self._files if k[1] == name]:   # a new day began
                self._close_key(old)
            folder = self.root / key[0]
            folder.mkdir(parents=True, exist_ok=True)
            path = _session_path(folder, name)
            self._paths[key] = path
            f = gzip.open(path, "at", encoding="utf-8", newline="")
            self._files[key] = f
        f.write(",".join([f"{t:.4f}", *map(str, fields)]) + "\n")

    def flush(self) -> None:
        """Finish the current gzip member so a kill loses only the open second."""
        for key in list(self._files):
            path = self._paths[key]
            self._files[key].close()
            self._files[key] = gzip.open(path, "at", encoding="utf-8", newline="")

    def close(self) -> None:
        for key in list(self._files):
            self._close_key(key)
        self._paths.clear()
        if self in _open_writers:
            _open_writers.remove(self)

    def _close_key(self, key: tuple[str, str]) -> None:
        handle = self._files.pop(key, None)
        if handle is None:
            return
        try:
            handle.close()
        except OSError:
            pass


def _session_path(folder: Path, name: str) -> Path:
    """Append to the daily file only when every gzip member in it is complete."""
    primary = folder / f"{name}.csv.gz"
    if not primary.exists() or file_is_complete(primary):
        return primary
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%S")
    candidate = folder / f"{name}.s{stamp}.csv.gz"
    n = 2
    while candidate.exists():
        candidate = folder / f"{name}.s{stamp}-{n}.csv.gz"
        n += 1
    return candidate


def feed_files(folder: Path, stem: str) -> list[Path]:
    """Daily file plus later session files for one feed name."""
    found = []
    primary = folder / f"{stem}.csv.gz"
    if primary.exists():
        found.append(primary)
    found.extend(sorted(folder.glob(f"{stem}.s*.csv.gz")))
    return found


def file_is_complete(path: Path) -> bool:
    """True when every gzip member can be read through its end marker."""
    try:
        data = path.read_bytes()
    except OSError:
        return False
    if not data:
        return True
    offset = 0
    while offset < len(data):
        if data[offset:offset + 2] != GZIP_MAGIC:
            return False
        _text, consumed, ok, _err = _read_member(data, offset)
        if not ok or consumed <= 0:
            return False
        offset += consumed
    return True


def _read_member(data: bytes, offset: int) -> tuple[str, int, bool, str]:
    """Decompress one gzip member. On damage, keep bytes decoded before the error."""
    dec = zlib.decompressobj(16 + zlib.MAX_WBITS)
    out = bytearray()
    pos = offset
    chunk = 65536
    try:
        while pos < len(data) and not dec.eof:
            end = min(len(data), pos + chunk)
            piece = data[pos:end]
            try:
                out.extend(dec.decompress(piece))
                pos = end
            except zlib.error:
                # Replay the failed chunk one byte at a time and keep the prefix.
                for i in range(pos, end):
                    try:
                        out.extend(dec.decompress(data[i:i + 1]))
                    except zlib.error as exc:
                        return _decode(out), max(1, i - offset), False, str(exc)
                    if dec.eof:
                        pos = i + 1
                        break
                else:
                    pos = end
        if not dec.eof:
            try:
                out.extend(dec.flush())
            except zlib.error as exc:
                return _decode(out), max(1, pos - offset), False, str(exc)
            return _decode(out), max(1, pos - offset), False, "truncated gzip member"
    except zlib.error as exc:
        return _decode(out), max(1, pos - offset), False, str(exc)
    consumed = (pos - offset) - len(dec.unused_data)
    if consumed <= 0:
        return _decode(out), 1, False, "gzip member made no progress"
    return _decode(out), consumed, True, ""


def _decode(raw: bytearray) -> str:
    return bytes(raw).decode("utf-8", "replace")


def _complete_lines(text: str, drop_partial: bool) -> list[str]:
    if not text:
        return []
    parts = text.split("\n")
    if text.endswith("\n"):
        parts = parts[:-1]
    elif drop_partial and parts:
        parts = parts[:-1]
    return [line + "\n" for line in parts if line != ""]


def read_gzip_lines(path: Path) -> list[str]:
    """Read a gzip CSV, keeping complete lines even when the file is damaged."""
    if not path.exists():
        return []
    try:
        data = path.read_bytes()
    except OSError as exc:
        _warn(path, 0, exc)
        return []
    lines: list[str] = []
    offset = 0
    damage = ""
    while offset < len(data):
        if data[offset:offset + 2] != GZIP_MAGIC:
            nxt = data.find(GZIP_MAGIC, offset)
            damage = damage or "gzip header missing"
            if nxt < 0:
                break
            offset = nxt
            continue
        text, consumed, ok, err = _read_member(data, offset)
        lines.extend(_complete_lines(text, drop_partial=not ok))
        if ok:
            offset += consumed
            continue
        damage = err or "damaged gzip member"
        # A later recording may have appended a new member after the damage.
        nxt = data.find(GZIP_MAGIC, offset + 1)
        if nxt < 0:
            break
        offset = nxt
    if damage:
        _warn(path, len(lines), damage)
    return lines


def _warn(path: Path, kept: int, err) -> None:
    key = str(path)
    if key in _warned:
        return
    _warned.add(key)
    print(f"warning: {path} is damaged ({err}); kept {kept} complete lines")


def _read_lines(path: Path):
    yield from read_gzip_lines(path)


def _read_feed(folder: Path, stem: str):
    for path in feed_files(folder, stem):
        yield from read_gzip_lines(path)


def load_ticks(path: Path) -> dict[str, tuple[array, array, array]]:
    return _ticks_from_lines(_read_lines(path))


def _ticks_from_lines(lines) -> dict[str, tuple[array, array, array]]:
    ticks: dict[str, tuple[array, array, array]] = {}
    for line in lines:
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
        if feed_files(folder, "iq_ticks"):
            ref = _ticks_from_lines(_read_feed(folder, "iq_ticks"))
        else:
            ref = load_iq_candles(folder)
    elif feed == "iq_candles":
        ref = load_iq_candles(folder)
    elif feed == "exnova":
        if feed_files(folder, "exnova_ticks"):
            ref = _ticks_from_lines(_read_feed(folder, "exnova_ticks"))
        else:
            ref = load_named_candles(folder, "exnova")
    elif feed == "olymp":
        ref = _price_from_lines(_read_feed(folder, "olymp"))
    else:
        name = "mt5" if feed == "mt5" else feed
        ref = _ticks_from_lines(_read_feed(folder, name))

    po: dict[str, tuple[array, array]] = {}
    for line in _read_feed(folder, "po"):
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
    return _price_from_lines(_read_lines(path))


def _price_from_lines(lines) -> dict[str, tuple[array, array, array]]:
    ticks: dict[str, tuple[array, array, array]] = {}
    for line in lines:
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
    for line in _read_feed(folder, name):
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
    for line in _read_feed(Path(root) / day, "payout"):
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


def _present(folder: Path, stem: str) -> bool:
    return bool(feed_files(folder, stem))


def list_feeds(root: str | Path, day: str) -> list[str]:
    folder = Path(root) / day
    names = []
    if _present(folder, "mt5"):
        names.append("mt5")
    extras = set()
    for path in folder.glob("mt5_*.csv.gz"):
        stem = path.name[:-7]
        if ".s" in stem:
            stem = stem.split(".s", 1)[0]
        extras.add(stem)
    names.extend(sorted(extras))
    if _present(folder, "iq_ticks"):
        names.append("iq")
    elif _present(folder, "iq"):
        names.append("iq")
    if _present(folder, "iq"):
        names.append("iq_candles")
    if _present(folder, "exnova_ticks") or _present(folder, "exnova"):
        names.append("exnova")
    if _present(folder, "olymp"):
        names.append("olymp")
    return names


def list_days(root: str | Path) -> list[str]:
    root = Path(root)
    if not root.exists():
        return []
    days = []
    for folder in root.iterdir():
        if folder.is_dir() and _present(folder, "po"):
            days.append(folder.name)
    return sorted(days)


def recover_lines(path: Path) -> tuple[list[str], bool, str]:
    """Return recovered lines and whether the file needed repair."""
    if not path.exists():
        return [], False, ""
    complete = file_is_complete(path)
    # Reset the warning guard so repair can report the same file.
    _warned.discard(str(path))
    lines = read_gzip_lines(path)
    if complete:
        return lines, False, ""
    return lines, True, "damaged"
