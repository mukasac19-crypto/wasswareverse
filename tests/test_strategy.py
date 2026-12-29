import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from pobot import config
from pobot.config import Rule
from pobot.strategy import NO_TRADE, OrderGate, Strategy

P = 0.00001
T0 = 1_000_020.0     # a wall-clock time that sits exactly on a 30-second boundary


def fixed(need=6):
    """A strategy whose table has one row: a fixed impulse requirement, no warm-up."""
    cfg = config.load(ROOT / "settings.example.json")
    cfg.rules = {s: [Rule(0, 0, need)] for s in cfg.symbols}
    return cfg, Strategy(cfg)


def tick(s, mid, t, sym="EURUSD"):
    return s.on_feed(sym, mid - 2 * P, mid + 2 * P, t)


class SignalTests(unittest.TestCase):
    def test_call_when_newest_price_is_the_high(self):
        _, s = fixed()
        self.assertIsNone(tick(s, 1.10000, T0))
        sig = tick(s, 1.10008, T0 + 0.1)
        self.assertEqual((sig.action, sig.impulse, sig.need), ("call", 8, 6))

    def test_put_when_newest_price_is_the_low(self):
        _, s = fixed()
        tick(s, 1.10000, T0)
        self.assertEqual(tick(s, 1.09992, T0 + 0.1).action, "put")

    def test_no_signal_below_requirement(self):
        _, s = fixed()
        tick(s, 1.10000, T0)
        self.assertIsNone(tick(s, 1.10005, T0 + 0.1))

    def test_no_signal_when_newest_price_is_neither_extreme(self):
        _, s = fixed()
        tick(s, 1.10000, T0)
        tick(s, 1.10010, T0 + 0.05)          # this one signals
        self.assertIsNone(tick(s, 1.10005, T0 + 0.1))   # pulled back: no signal

    def test_slow_move_outside_window_is_not_an_impulse(self):
        _, s = fixed()
        tick(s, 1.10000, T0)
        tick(s, 1.10004, T0 + 1.0)
        # 8 points in total, but only 4 of them inside the last 300 ms
        self.assertIsNone(tick(s, 1.10008, T0 + 2.0))

    def test_jpy_pairs_use_three_digits(self):
        _, s = fixed()
        s.on_feed("USDJPY", 159.498, 159.502, T0)
        sig = s.on_feed("USDJPY", 159.506, 159.510, T0 + 0.1)
        self.assertEqual((sig.action, sig.impulse), ("call", 8))


class VolatilityTests(unittest.TestCase):
    def make(self):
        cfg = config.load(ROOT / "settings.example.json")
        return cfg, Strategy(cfg)

    def test_not_tradable_until_history_exists(self):
        _, s = self.make()
        self.assertEqual(s.need["EURUSD"], NO_TRADE)
        tick(s, 1.10000, T0)
        self.assertIsNone(tick(s, 1.10100, T0 + 0.1))   # 100-point jump, still no trade
        self.assertFalse(s.ready("EURUSD"))

    def test_requirement_follows_the_table(self):
        _, s = self.make()
        # Four 30-second bars. Slow steps, so no impulse fires while warming up.
        for bar in range(4):
            base = T0 + 30 * bar
            tick(s, 1.10000, base + 1)
            tick(s, 1.10004, base + 10)
            tick(s, 1.10008, base + 20)       # each bar spans 8 points
        self.assertTrue(s.ready("EURUSD"))
        # average range of the last three bars is 8 points -> row "7-9=8"
        self.assertEqual(s.need["EURUSD"], 8)

    def test_too_volatile_means_no_trade(self):
        _, s = self.make()
        for bar in range(4):
            base = T0 + 30 * bar
            tick(s, 1.10000, base + 1)
            tick(s, 1.10300, base + 10)       # 300-point bars, beyond the last row (200)
        self.assertEqual(s.need["EURUSD"], NO_TRADE)


class GateTests(unittest.TestCase):
    def test_lot_is_whole_units_with_a_floor(self):
        cfg, _ = fixed()
        self.assertEqual(cfg.amount(1049), 10.0)    # 1% = 10.49 -> 10
        self.assertEqual(cfg.amount(50000), 500.0)
        self.assertEqual(cfg.amount(40), 1.0)       # never below 1

    def test_order_rules(self):
        cfg, _ = fixed()
        g = OrderGate(cfg)
        ok = dict(balance=1000.0, payout=92.0, enabled=True)
        self.assertIsNone(g.check(100.0, **ok))
        self.assertEqual(g.check(100.0, 1000.0, None, True), "pair not listed")
        self.assertEqual(g.check(100.0, 1000.0, 92.0, False), "pair is disabled")
        self.assertIn("below", g.check(100.0, 1000.0, 60.0, True))
        self.assertEqual(g.check(100.0, cfg.take_profit, 92.0, True), "take profit reached")

    def test_pause_is_shared_across_pairs(self):
        cfg, _ = fixed()
        g = OrderGate(cfg)
        g.mark(100.0)
        self.assertEqual(g.check(100.5, 1000.0, 92.0, True), "pause")    # any pair, within 1000 ms
        self.assertIsNone(g.check(101.1, 1000.0, 92.0, True))

    def test_order_limit(self):
        cfg, _ = fixed()
        cfg.max_orders = 2
        g = OrderGate(cfg)
        g.mark(100.0)
        g.mark(102.0)
        self.assertEqual(g.check(110.0, 1000.0, 92.0, True), "order limit reached")


if __name__ == "__main__":
    unittest.main()
