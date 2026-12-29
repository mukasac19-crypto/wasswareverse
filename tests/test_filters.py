import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from pobot import config
from pobot.filters import hour_allowed, parse_hours, skip_reason, usd_move
from pobot.strategy import OrderGate, point_of


class FilterTests(unittest.TestCase):
    def setUp(self):
        self.cfg = config.load(ROOT / "settings.example.json")

    def test_defaults_do_not_skip(self):
        reason = skip_reason(self.cfg, symbol="EURUSD", impulse=8, gap=1.0,
                             po_age_ms=50, feed_age_ms=10, now=1_000_000,
                             usd_agree=False, correlated_stake=0, amount=10)
        self.assertIsNone(reason)

    def test_usd_move_direction(self):
        self.assertEqual(usd_move("EURUSD", "call"), -1)
        self.assertEqual(usd_move("USDCHF", "call"), 1)
        self.assertEqual(usd_move("USDCHF", "put"), -1)

    def test_min_impulse_and_gap(self):
        self.cfg.min_impulse = 10
        self.cfg.min_gap = 3
        self.assertIn("impulse", skip_reason(
            self.cfg, symbol="EURUSD", impulse=8, gap=5, po_age_ms=1, feed_age_ms=1,
            now=1, usd_agree=True, correlated_stake=0, amount=1))
        self.cfg.min_impulse = 0
        self.assertIn("gap", skip_reason(
            self.cfg, symbol="EURUSD", impulse=12, gap=1, po_age_ms=1, feed_age_ms=1,
            now=1, usd_agree=True, correlated_stake=0, amount=1))

    def test_stale_quote_and_allow_list(self):
        self.cfg.max_quote_age_ms = 2000
        self.assertIn("stale", skip_reason(
            self.cfg, symbol="EURUSD", impulse=8, gap=5, po_age_ms=2500, feed_age_ms=10,
            now=1, usd_agree=True, correlated_stake=0, amount=1))
        self.cfg.max_quote_age_ms = 0
        self.cfg.pair_allow = ["USDCHF", "EURUSD"]
        self.assertIn("allow-list", skip_reason(
            self.cfg, symbol="GBPCAD", impulse=8, gap=5, po_age_ms=1, feed_age_ms=1,
            now=1, usd_agree=True, correlated_stake=0, amount=1))

    def test_trading_hours_utc(self):
        windows = parse_hours(["8-16"])
        noon = 1_704_110_400.0          # 2024-01-01 12:00:00 UTC
        night = 1_704_067_200.0         # 2024-01-01 00:00:00 UTC
        self.assertTrue(hour_allowed(noon, windows))
        self.assertFalse(hour_allowed(night, windows))
        self.assertTrue(hour_allowed(night, []))

    def test_usd_confirm_and_correlated_cap(self):
        self.cfg.usd_confirm = True
        self.assertIn("agree", skip_reason(
            self.cfg, symbol="EURUSD", impulse=8, gap=5, po_age_ms=1, feed_age_ms=1,
            now=1, usd_agree=False, correlated_stake=0, amount=1))
        self.cfg.usd_confirm = False
        self.cfg.max_correlated = 15
        self.assertIn("correlated", skip_reason(
            self.cfg, symbol="EURUSD", impulse=8, gap=5, po_age_ms=1, feed_age_ms=1,
            now=1, usd_agree=True, correlated_stake=10, amount=10))


class SafetyTests(unittest.TestCase):
    def test_stop_loss_and_daily_cap(self):
        cfg = config.load(ROOT / "settings.example.json")
        cfg.stop_loss = 900
        cfg.daily_loss_cap = 50
        g = OrderGate(cfg)
        self.assertEqual(g.check(1, 900, 92, True), "stop loss reached")
        g.session_pnl = -50
        self.assertEqual(g.check(1, 1000, 92, True), "daily loss cap reached")

    def test_max_stake_caps_the_lot(self):
        cfg = config.load(ROOT / "settings.example.json")
        cfg.max_stake = 20
        self.assertEqual(cfg.amount(50000), 20.0)

    def test_failed_order_does_not_count(self):
        cfg = config.load(ROOT / "settings.example.json")
        g = OrderGate(cfg)
        g.mark(1.0)
        g.unmark()
        self.assertEqual(g.opened, 0)

    def test_custom_point_size(self):
        self.assertEqual(point_of("EURUSD", 0.0001), 0.0001)
        self.assertEqual(point_of("EURUSD"), 0.00001)


if __name__ == "__main__":
    unittest.main()
