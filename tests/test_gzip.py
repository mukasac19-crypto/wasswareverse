import gzip
import io
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from pobot.tickstore import TickWriter, day_of, file_is_complete, load_day, read_gzip_lines
from repair_data import repair_tree

T0 = 1_800_000_000.0


def _write_day(root: Path, rows: int = 8) -> Path:
    writer = TickWriter(root)
    for i in range(rows):
        t = T0 + i
        writer.write("mt5", t, "EURUSD", 1.10000 + i * 0.00001, 1.10002, 0.00001)
        writer.write("po", t, "EURUSD", 1.10000, f"{t:.3f}")
    writer.close()
    return root / day_of(T0)


class GzipRecoveryTests(unittest.TestCase):
    def test_truncated_gzip_keeps_complete_lines_and_warns(self):
        tmp = tempfile.TemporaryDirectory()
        root = Path(tmp.name)
        folder = _write_day(root, rows=40)
        path = folder / "mt5.csv.gz"
        raw = path.read_bytes()
        path.write_bytes(raw[: max(20, len(raw) // 2)])
        self.assertFalse(file_is_complete(path))
        buf = io.StringIO()
        with redirect_stdout(buf):
            mt5, po = load_day(root, day_of(T0))
        kept = len(mt5.get("EURUSD", ([],))[0])
        self.assertGreater(kept, 0)
        self.assertLess(kept, 40)
        self.assertEqual(len(po["EURUSD"][0]), 40)
        warning = buf.getvalue()
        self.assertIn("mt5.csv.gz", warning)
        self.assertIn(f"kept {kept} complete lines", warning)
        tmp.cleanup()

    def test_corrupt_middle_keeps_earlier_lines_and_a_later_member(self):
        tmp = tempfile.TemporaryDirectory()
        root = Path(tmp.name)
        folder = root / day_of(T0)
        folder.mkdir()
        first = gzip.compress(
            b"".join(f"{T0 + i:.4f},EURUSD,1.10000,1.10002,0.00001\n".encode() for i in range(6)))
        second = gzip.compress(f"{T0 + 20:.4f},EURUSD,1.20000,1.20002,0.00001\n".encode())
        blob = bytearray(first + second)
        blob[len(first) // 2] ^= 0xFF
        path = folder / "mt5.csv.gz"
        path.write_bytes(blob)
        with gzip.open(path, "rt") as handle:
            with self.assertRaises((OSError, EOFError, gzip.BadGzipFile, Exception)) as caught:
                handle.read()
        self.assertIn(caught.exception.__class__.__name__, {"BadGzipFile", "EOFError", "error", "OSError"})
        buf = io.StringIO()
        with redirect_stdout(buf):
            lines = read_gzip_lines(path)
        self.assertGreaterEqual(len(lines), 1)
        self.assertTrue(any(line.startswith(f"{T0 + 20:.4f}") for line in lines))
        self.assertIn("kept", buf.getvalue())
        # PocketOption file is healthy, so load_day itself must not crash.
        po = folder / "po.csv.gz"
        with gzip.open(po, "wt") as out:
            out.write(f"{T0:.4f},EURUSD,1.1,{T0:.3f}\n")
        with redirect_stdout(io.StringIO()):
            mt5, _po = load_day(root, day_of(T0))
        self.assertIn("EURUSD", mt5)
        tmp.cleanup()

    def test_flush_leaves_a_readable_file_before_close(self):
        tmp = tempfile.TemporaryDirectory()
        root = Path(tmp.name)
        writer = TickWriter(root)
        writer.write("mt5", T0, "EURUSD", 1.1, 1.10002, 0.00001)
        writer.write("po", T0, "EURUSD", 1.1, f"{T0:.3f}")
        writer.flush()
        mt5, po = load_day(root, day_of(T0))
        self.assertEqual(len(mt5["EURUSD"][0]), 1)
        self.assertEqual(len(po["EURUSD"][0]), 1)
        writer.write("mt5", T0 + 1, "EURUSD", 1.10001, 1.10003, 0.00001)
        writer.close()
        mt5, _po = load_day(root, day_of(T0))
        self.assertEqual(len(mt5["EURUSD"][0]), 2)
        tmp.cleanup()

    def test_new_session_file_when_daily_file_is_damaged(self):
        tmp = tempfile.TemporaryDirectory()
        root = Path(tmp.name)
        folder = _write_day(root, rows=4)
        path = folder / "mt5.csv.gz"
        path.write_bytes(path.read_bytes()[:-10])
        writer = TickWriter(root)
        writer.write("mt5", T0 + 50, "EURUSD", 1.3, 1.30002, 0.00001)
        writer.close()
        session = list(folder.glob("mt5.s*.csv.gz"))
        self.assertEqual(len(session), 1)
        with redirect_stdout(io.StringIO()):
            mt5, _po = load_day(root, day_of(T0))
        times = list(mt5["EURUSD"][0])
        self.assertIn(T0 + 50, times)
        self.assertGreaterEqual(len(times), 2)
        tmp.cleanup()

    def test_repair_rewrites_damaged_file_and_keeps_backup(self):
        tmp = tempfile.TemporaryDirectory()
        root = Path(tmp.name)
        folder = _write_day(root, rows=40)
        path = folder / "po.csv.gz"
        original = path.read_bytes()
        path.write_bytes(original[: max(20, len(original) // 2)])
        with redirect_stdout(io.StringIO()):
            repair_tree(root)
        backup = folder / "po.csv.gz.bak"
        self.assertTrue(backup.exists())
        self.assertEqual(backup.read_bytes(), original[: max(20, len(original) // 2)])
        self.assertTrue(file_is_complete(path))
        with redirect_stdout(io.StringIO()):
            _mt5, po = load_day(root, day_of(T0))
        self.assertGreater(len(po["EURUSD"][0]), 0)
        self.assertLess(len(po["EURUSD"][0]), 40)
        tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
