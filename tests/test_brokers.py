import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from pobot import config
from pobot.compare import print_side_by_side, same_feed
from pobot.iq_client import parse_tick, symbol_of
from pobot.olymp_client import normalize_pair, parse_ticks, subscribe_messages
from pobot.tickstore import TickWriter, day_of, list_feeds, load_day

T0 = 1_800_000_000.0


class BrokerParseTests(unittest.TestCase):
    def test_exnova_and_iq_share_tick_parsing_and_skip_otc(self):
        self.assertEqual(parse_tick({"active_id": 1, "bid": 1.1, "ask": 1.1002})[0], "EURUSD")
        self.assertIsNone(symbol_of("EURUSD-OTC"))
        self.assertIsNone(parse_tick({"active_id": "EURUSD_OTC", "bid": 1.1, "ask": 1.2}))

    def test_olymp_ticks_skip_otc_and_keep_live_pairs(self):
        message = [{"e": 1, "d": [
            {"p": "EURUSD", "q": 1.10123, "t": T0},
            {"p": "EURUSD_OTC", "q": 1.2, "t": T0},
            {"p": "USDCHF", "q": 0.901, "t": T0},
        ]}]
        got = parse_ticks(message)
        self.assertEqual([(s, p) for s, p, _t in got], [("EURUSD", 1.10123), ("USDCHF", 0.901)])
        self.assertIsNone(normalize_pair("USDCHF_OTC"))
        frames = subscribe_messages("EURUSD")
        first = json.loads(frames[0])[0]
        second = json.loads(frames[1])[0]
        self.assertEqual(first["e"], 12)
        self.assertEqual(second["e"], 280)
        self.assertEqual(first["d"], [{"pair": "EURUSD"}])
        self.assertEqual(len(first["uuid"]), 18)

    def test_settings_keep_extra_feeds_off_by_default(self):
        cfg = config.load(ROOT / "settings.example.json")
        self.assertFalse(cfg.exnova_ready())
        self.assertFalse(cfg.olymp_ready())
        self.assertEqual(cfg.exnova_ssid, "")
        self.assertEqual(cfg.olymp_token, "")


class BrokerRecordTests(unittest.TestCase):
    def test_recorded_exnova_and_olymp_load_beside_pocketoption(self):
        tmp = tempfile.TemporaryDirectory()
        root = Path(tmp.name)
        w = TickWriter(root)
        for i in range(120):
            t = T0 + i * 0.2
            price = 1.10000 + i * 0.00001
            w.write("po", t, "EURUSD", price, f"{t:.3f}")
            w.write("iq_ticks", t - 0.4, "EURUSD", price, price + 0.00002, 0.00001)
            w.write("exnova_ticks", t - 0.4, "EURUSD", price, price + 0.00002, 0.00001)
            w.write("olymp", t - 0.1, "EURUSD", price, "")
            w.write("mt5", t - 0.5, "EURUSD", price, price + 0.00002, 0.00001)
        w.close()
        day = day_of(T0)
        feeds = list_feeds(root, day)
        self.assertIn("exnova", feeds)
        self.assertIn("olymp", feeds)
        exnova, po = load_day(root, day, "exnova")
        olymp, _ = load_day(root, day, "olymp")
        self.assertEqual(len(exnova["EURUSD"][0]), 120)
        self.assertEqual(len(olymp["EURUSD"][0]), 120)
        self.assertEqual(len(po["EURUSD"][0]), 120)
        same = same_feed(exnova, load_day(root, day, "iq")[0], "EURUSD", __import__("random").Random(1))
        self.assertIsNotNone(same)
        self.assertTrue(same["same"])
        tmp.cleanup()

    def test_compare_table_runs_on_fixture_recordings(self):
        tmp = tempfile.TemporaryDirectory()
        root = Path(tmp.name)
        w = TickWriter(root)
        for i in range(80):
            t = T0 + i * 0.25
            price = 1.10000 + (i % 7) * 0.00001
            w.write("po", t, "EURUSD", price, f"{t:.3f}")
            w.write("po", t, "USDCHF", 0.90000, f"{t:.3f}")
            w.write("exnova_ticks", t - 0.3, "EURUSD", price, price, 0.00001)
            w.write("olymp", t - 0.2, "USDCHF", 0.90000, "")
        w.close()
        cfg = config.load(ROOT / "settings.example.json")
        print_side_by_side(root, [day_of(T0)], ["exnova", "olymp"], cfg)
        tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
