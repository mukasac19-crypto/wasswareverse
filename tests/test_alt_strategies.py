import sys
import tempfile
import unittest
from argparse import Namespace
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import replay
from pobot import config
from pobot.compare import has_overlap
from pobot.po_client import live_catalog, normalize_po_symbol, resolve_po_symbol
from pobot.tickstore import TickWriter, day_of, load_day
from tests.test_compare_pairs import T0, write_pair
from tests.test_replay import make_day

PT = 0.00001


class AltStrategyTests(unittest.TestCase):
    def test_fade_reverses_baseline_on_a_lagging_quote(self):
        tmp = tempfile.TemporaryDirectory()
        root = Path(tmp.name)
        make_day(root, lag=1.5)
        cfg = config.load(ROOT / "settings.example.json")
        day = replay.Day(str(root), day_of(T0_replay()))
        cands = [c for c in replay.impulse_candidates(day, cfg) if c.symbol == "EURUSD"]
        base = replay.run_rules(day, cands, "baseline", {"expiry": 30}, 0.45, False)
        fade = replay.run_rules(day, cands, "fade", {"k": 1.0, "wait": 0.0, "expiry": 60}, 0.45, False)
        self.assertGreaterEqual(len(base), 20)
        self.assertEqual(len(base), len(fade))
        self.assertTrue(all(a.action != b.action for a, b in zip(base, fade)))
        self.assertGreater(replay.summary(base, 0.75)["rate"], 0.7)
        self.assertLess(replay.summary(fade, 0.75)["rate"], 0.3)
        tmp.cleanup()

    def test_trend_keeps_only_impulses_with_the_prior_move(self):
        tmp = tempfile.TemporaryDirectory()
        root = Path(tmp.name)
        writer = TickWriter(root)
        price = 1.10000
        t = T0
        while t < T0 + 30 * 60:
            price += PT
            writer.write("mt5", t, "EURUSD", price, price + 2 * PT, PT)
            writer.write("po", t, "EURUSD", price, f"{t:.3f}")
            t += 0.25
        writer.close()
        day = replay.Day(str(root), day_of(T0))
        call = replay.Candidate(T0 + 25 * 60, "EURUSD", "call", 1, {}, price, None, 8, 0.1, 0.0)
        put = replay.Candidate(T0 + 25 * 60, "EURUSD", "put", 1, {}, price, None, 8, 0.1, 0.0)
        kept = replay.trend_candidates(day, [call, put], 20)
        self.assertEqual([c.action for c in kept], ["call"])
        tmp.cleanup()

    def test_session_buckets_are_utc(self):
        # 2027-01-15 00:00 UTC is Asia; 16:00 UTC is New York.
        midnight = 1_800_000_000.0 - (1_800_000_000.0 % 86400)
        self.assertEqual(replay.session_name(midnight + 3 * 3600), "Asia")
        self.assertEqual(replay.session_name(midnight + 8 * 3600), "London")
        self.assertEqual(replay.session_name(midnight + 13 * 3600), "overlap")
        self.assertEqual(replay.session_name(midnight + 17 * 3600), "New York")
        self.assertEqual(replay.session_name(midnight + 22 * 3600), "late")

    def test_flat_pocketoption_pair_is_excluded(self):
        tmp = tempfile.TemporaryDirectory()
        root = Path(tmp.name)
        writer = TickWriter(root)
        write_pair(writer, "EURUSD", 1.10000)
        t = T0
        while t < T0 + 240:
            writer.write("mt5", t, "EURAUD", 1.60000 + (t - T0) * PT, 1.60002, PT)
            writer.write("po", t, "EURAUD", 1.60000, f"{t:.3f}")
            t += 0.2
        writer.close()
        ref, po = load_day(root, day_of(T0))
        self.assertFalse(has_overlap(ref["EURAUD"], po["EURAUD"]))
        cfg = config.load(ROOT / "settings.example.json")
        args = Namespace(data=str(root), payout=0.75, sweep_delays=True, delay=0.45, by_session=False)
        buf = StringIO()
        with redirect_stdout(buf):
            replay.compare_feeds(args, cfg, [day_of(T0)], list(replay.SWEEP_DELAYS))
        text = buf.getvalue()
        self.assertIn("EURAUD", text)
        self.assertIn("no PocketOption overlap", text)
        self.assertNotRegex(text, r"mt5\s+EURAUD\s+\d+ms\s+[1-9]")
        for delay_ms in (0, 100, 250, 450, 700):
            self.assertIn(f"{delay_ms}ms", text.replace(" ", ""))
        tmp.cleanup()

    def test_try_all_prints_compact_tables_without_lag_side_by_side(self):
        tmp = tempfile.TemporaryDirectory()
        root = Path(tmp.name)
        writer = TickWriter(root)
        write_pair(writer, "EURUSD", 1.10000)
        writer.close()
        cfg = config.load(ROOT / "settings.example.json")
        cfg = cfg.__class__(**{**cfg.__dict__, "symbols": ["EURUSD"]})
        args = Namespace(data=str(root), payout=0.75, trend_minutes=20)
        buf = StringIO()
        with redirect_stdout(buf):
            replay.try_all(args, cfg, [day_of(T0)])
        text = buf.getvalue()
        self.assertIn("baseline", text)
        self.assertIn("fade", text)
        self.assertIn("trend expiry 60s", text)
        self.assertIn("trend expiry 180s", text)
        self.assertIn("trend expiry 300s", text)
        self.assertIn("sessions in UTC", text)
        self.assertNotIn("side-by-side", text)
        tmp.cleanup()

    def test_catalog_resolves_slash_names_and_rejects_a_shared_id(self):
        catalog = live_catalog([
            [44, "EUR/AUD", "EUR/AUD", "currency", 0, 80, 60, 1, 1, 0, 0, 0, [], 0, True],
            [45, "EURCAD", "EURCAD", "currency", 0, 80, 60, 1, 1, 0, 0, 0, [], 0, True],
            [66, "EURUSD_otc", "EURUSD OTC", "currency", 0, 80, 60, 1, 1, 1, 0, 0, [], 0, True],
        ])
        self.assertEqual(normalize_po_symbol("eur/aud"), "EURAUD")
        self.assertEqual(resolve_po_symbol("EURAUD", catalog), ("EUR/AUD", 44))
        self.assertEqual(resolve_po_symbol("EURCAD", catalog), ("EURCAD", 45))
        self.assertIsNone(resolve_po_symbol("EURUSD", catalog))


def T0_replay():
    from tests.test_replay import T0 as replay_t0
    return replay_t0


if __name__ == "__main__":
    unittest.main()
