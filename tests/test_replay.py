"""Checks the replay tool on made-up data where the truth is known.

PocketOption's prices are generated as the feed's prices `lag` seconds late.
With a long lag, a 0.45 s entry delay still leaves a head start, so both the
baseline and the cross strategy must win clearly. With a short lag the head
start is gone and results must fall back to roughly a coin flip.
"""
import random
import sys
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import replay
from pobot import config
from pobot.tickstore import TickWriter, day_of

T0 = 1_800_000_000.0
PT = 0.00001


def make_day(root: Path, lag: float, minutes: int = 40, seed: int = 4) -> str:
    rng = random.Random(seed)
    w = TickWriter(root)
    eu, uc = 1.10000, 1.40000
    hist = []                                  # (t, eurusd, usdcad)
    t = T0
    next_po = T0
    while t < T0 + minutes * 60:
        for _ in range(2):
            pass
        if rng.random() < 0.2:
            eu += rng.choice((-1, 1)) * PT
        if rng.random() < 0.2:
            uc += rng.choice((-1, 1)) * PT
        if rng.random() < 0.004:
            eu += rng.choice((-1, 1)) * 25 * PT
        w.write("mt5", t, "EURUSD", round(eu - PT, 5), round(eu + PT, 5))
        w.write("mt5", t + 0.001, "USDCAD", round(uc - PT, 5), round(uc + PT, 5))
        hist.append((t, eu, uc))
        while next_po <= t:
            past = [h for h in hist[-200:] if h[0] <= next_po - lag]
            if past:
                _, e, u = past[-1]
                w.write("po", next_po, "EURUSD", round(e, 5), f"{next_po:.3f}")
                w.write("po", next_po, "EURCAD", round(e * u, 5), f"{next_po:.3f}")
            next_po += 0.25
        t += 0.1
    w.close()
    return day_of(T0)


def run(root: Path, strategy: str, params: dict):
    cfg = config.load(ROOT / "settings.example.json")
    day = replay.Day(str(root), day_of(T0))
    if strategy == "cross":
        cands = replay.cross_candidates(day, ["EURCAD"], (0.3, 1.0), min_gap=params["gap"])
    else:
        cands = [c for c in replay.impulse_candidates(day, cfg) if c.symbol == "EURUSD"]
    trades = replay.run_rules(day, cands, strategy, params, delay=0.45, one_per_pair=False)
    return replay.summary(trades, 0.75)


class ReplayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        base = Path(cls.tmp.name)
        cls.long_lag = base / "long"
        cls.short_lag = base / "short"
        make_day(cls.long_lag, lag=1.5)
        make_day(cls.short_lag, lag=0.1)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_baseline_wins_when_lag_outlasts_the_delay(self):
        s = run(self.long_lag, "baseline", {"expiry": 30})
        self.assertGreaterEqual(s["n"], 20)
        self.assertGreater(s["rate"], 0.7)
        self.assertGreater(s["edge"], 5)

    def test_baseline_is_a_coin_flip_when_the_delay_outlasts_the_lag(self):
        s = run(self.short_lag, "baseline", {"expiry": 30})
        self.assertGreaterEqual(s["n"], 20)
        self.assertLess(s["rate"], 0.7)
        self.assertLess(abs(s["edge"]), 3)

    def test_cross_finds_the_lagging_cross(self):
        s = run(self.long_lag, "cross", {"gap": 8, "fresh": 1.0, "expiry": 30})
        self.assertGreaterEqual(s["n"], 20)
        self.assertGreater(s["rate"], 0.7)

    def test_cross_has_no_edge_without_lag(self):
        s = run(self.short_lag, "cross", {"gap": 8, "fresh": 1.0, "expiry": 30})
        self.assertLess(s["rate"], 0.7)

    def test_po_candles_counts_streaks(self):
        from array import array
        day = replay.Day.__new__(replay.Day)
        pts = [(0, 1.0), (59, 1.1), (60, 1.1), (119, 1.2), (120, 1.2), (179, 1.3),
               (180, 1.3), (239, 1.2),                    # red
               (300, 1.2), (359, 1.3),                    # minute 4 missing: streak restarts
               (360, 1.3), (419, 1.3),                    # doji
               (420, 1.3), (430, 1.4)]                    # unfinished, left out
        day.po = {"EURUSD": (array("d", [T0 + t for t, _ in pts]), array("d", [p for _, p in pts]))}
        got = [(round(end - T0), col, n) for end, col, n in replay.po_candles(day, "EURUSD")]
        start = round(T0 % 60)
        self.assertEqual(start, 0)
        self.assertEqual(got, [(60, 1, 1), (120, 1, 2), (180, 1, 3), (240, -1, 1), (360, 1, 1), (420, 0, 0)])

    def test_streak_ride_wins_and_fade_loses_in_a_steady_trend(self):
        root = Path(self.tmp.name) / "trend"
        w = TickWriter(root)
        for i in range(30 * 60 * 4):                       # 30 minutes, 4 prices a second, always rising
            t = T0 + i * 0.25
            p = round(1.10000 + i * PT, 5)
            w.write("mt5", t, "EURUSD", p - PT, p + PT)
            w.write("po", t, "EURUSD", p, f"{t:.3f}")
        w.close()
        day = replay.Day(str(root), day_of(T0))
        cands = replay.streak_candidates(day, ["EURUSD"], min_n=3)
        ride = replay.summary(replay.run_rules(day, cands, "streak", {"n": 3, "mode": "ride", "expiry": 30},
                                               delay=0.45, one_per_pair=False), 0.75)
        fade = replay.summary(replay.run_rules(day, cands, "streak", {"n": 3, "mode": "fade", "expiry": 30},
                                               delay=0.45, one_per_pair=False), 0.75)
        self.assertGreaterEqual(ride["n"], 20)
        self.assertEqual(ride["rate"], 1.0)
        self.assertEqual(fade["rate"], 0.0)

    def test_streak_and_combo_run_end_to_end(self):
        cfg = config.load(ROOT / "settings.example.json")
        for strategy, combos in (("streak", [{"n": 1, "mode": "ride", "expiry": 30}]),
                                 ("combo", [{"n": 1, "mode": "agree", "expiry": 30},
                                            {"n": 1, "mode": "against", "expiry": 30}])):
            args = Namespace(data=str(self.long_lag), strategy=strategy, delay=0.45, one_per_pair=False)
            out = replay.evaluate([day_of(T0)], args, cfg, combos)
            self.assertGreater(sum(len(v) for v in out.values()), 0, strategy)

    def test_wilson_interval(self):
        lo, hi = replay.wilson(70, 100)
        self.assertAlmostEqual(lo, 0.604, places=2)
        self.assertAlmostEqual(hi, 0.781, places=2)

    def test_command_line_end_to_end(self):
        args = Namespace(data=str(self.long_lag), strategy="fade", delay=0.45, one_per_pair=False)
        cfg = config.load(ROOT / "settings.example.json")
        combos = [{"k": 1.0, "wait": 0.0, "expiry": 30}]
        out = replay.evaluate([day_of(T0)], args, cfg, combos)
        self.assertIn(0, out)


if __name__ == "__main__":
    unittest.main()
