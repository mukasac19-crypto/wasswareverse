import csv
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import replay
import summary
from pobot.po_client import request_key
from pobot.tickstore import TickWriter, day_of, load_day, load_payouts

T0 = 1_800_000_000.0


class MeasureTests(unittest.TestCase):
    def test_request_id_compares_as_text(self):
        self.assertEqual(request_key(12), request_key("12"))

    def test_old_and_new_mt5_rows_load(self):
        tmp = tempfile.TemporaryDirectory()
        root = Path(tmp.name)
        w = TickWriter(root)
        w.write("mt5", T0, "EURUSD", 1.1, 1.10002)
        w.write("mt5", T0 + 1, "EURUSD", 1.1, 1.10002, 0.00001)
        w.write("po", T0, "EURUSD", 1.1, f"{T0:.3f}")
        w.write("payout", T0, "EURUSD", 92)
        w.close()
        day = day_of(T0)
        mt5, po = load_day(root, day)
        self.assertEqual(len(mt5["EURUSD"][0]), 2)
        self.assertEqual(len(po["EURUSD"][0]), 1)
        pays = load_payouts(root, day)
        self.assertEqual(pays["EURUSD"][1][0], 92)
        tmp.cleanup()

    def test_replay_uses_recorded_payout(self):
        tmp = tempfile.TemporaryDirectory()
        root = Path(tmp.name)
        w = TickWriter(root)
        w.write("payout", T0, "EURUSD", 80)
        w.write("po", T0, "EURUSD", 1.1, f"{T0:.3f}")
        w.close()
        day = replay.Day(str(root), day_of(T0))
        self.assertAlmostEqual(day.payout_at("EURUSD", T0 + 1, 0.75), 0.80)
        tmp.cleanup()

    def test_summary_reads_old_trades_csv(self):
        tmp = tempfile.TemporaryDirectory()
        path = Path(tmp.name) / "trades.csv"
        with path.open("w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["time", "symbol", "action", "amount", "impulse", "need",
                        "behind_pts", "open_ms", "edge_pts", "profit"])
            w.writerow(["2026-11-17 10:07:07", "EURUSD", "call", 10, 8, 6, 4, 300, 1.5, 9.2])
            w.writerow(["2026-11-17 11:07:07", "USDCHF", "put", 10, 8, 6, 3, 310, -1, -10])
        rows = summary.load_trades(path)
        stats = summary.trade_stats(rows)
        self.assertEqual(stats["wins"], 1)
        self.assertEqual(stats["losses"], 1)
        self.assertAlmostEqual(stats["payout"], 0.92)
        self.assertEqual(len(stats["leads"]), 2)
        tmp.cleanup()

    def test_missing_settings_message(self):
        from pobot import config
        with self.assertRaises(FileNotFoundError) as caught:
            config.load(ROOT / "does-not-exist.json")
        self.assertIn("settings.example.json", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
