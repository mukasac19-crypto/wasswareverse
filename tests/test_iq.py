import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from pobot.iq_client import parse_tick, symbol_of
from pobot.tickstore import TickWriter, day_of, list_feeds, load_day

T0 = 1_800_000_000.0


class IQTests(unittest.TestCase):
    def test_parse_quote_and_candle_ticks(self):
        quote = parse_tick({"active_id": 1, "bid": 1.10001, "ask": 1.10003})
        self.assertEqual(quote, ("EURUSD", 1.10001, 1.10003))
        candle = parse_tick({"active_id": 72, "bid": 0.9000, "ask": 0.9002, "close": 0.9001})
        self.assertEqual(candle[0], "USDCHF")
        value_only = parse_tick({"active_id": "EURUSD", "value": 1.101})
        self.assertEqual(value_only, ("EURUSD", 1.101, 1.101))
        self.assertIsNone(parse_tick({"active_id": 1}))
        self.assertEqual(symbol_of(5), "GBPUSD")

    def test_iq_ticks_are_preferred_over_candles(self):
        tmp = tempfile.TemporaryDirectory()
        root = Path(tmp.name)
        w = TickWriter(root)
        w.write("iq", T0, "EURUSD", 1.10, 1.11, 1.09, 1.105, f"{T0:.3f}")
        w.write("iq_ticks", T0, "EURUSD", 1.10000, 1.10002, 0.00001)
        w.write("iq_ticks", T0 + 0.05, "EURUSD", 1.10010, 1.10012, 0.00001)
        w.write("po", T0, "EURUSD", 1.10001, f"{T0:.3f}")
        w.close()
        day = day_of(T0)
        ticks, _ = load_day(root, day, "iq")
        self.assertEqual(len(ticks["EURUSD"][0]), 2)
        self.assertAlmostEqual(ticks["EURUSD"][1][1], 1.10010)
        candles, _ = load_day(root, day, "iq_candles")
        self.assertEqual(len(candles["EURUSD"][0]), 1)
        self.assertIn("iq", list_feeds(root, day))
        self.assertIn("iq_candles", list_feeds(root, day))
        tmp.cleanup()

    def test_old_candle_only_iq_files_still_load_as_iq(self):
        tmp = tempfile.TemporaryDirectory()
        root = Path(tmp.name)
        w = TickWriter(root)
        w.write("iq", T0, "EURUSD", 1.10, 1.11, 1.09, 1.105, f"{T0:.3f}")
        w.write("po", T0, "EURUSD", 1.10, f"{T0:.3f}")
        w.close()
        ticks, _ = load_day(root, day_of(T0), "iq")
        self.assertEqual(len(ticks["EURUSD"][0]), 1)
        self.assertAlmostEqual(ticks["EURUSD"][1][0], 1.09)  # low stored as bid
        tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
