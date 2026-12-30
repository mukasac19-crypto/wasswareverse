import sys
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import replay
from pobot import config
from pobot.compare import replay_focus_rates
from pobot.tickstore import TickWriter, day_of

T0 = 1_800_000_000.0
PT = 0.00001


def write_pair(writer, symbol, price, lag=0.4, seconds=240):
    t = T0
    hist = []
    next_po = T0
    step = 0
    while t < T0 + seconds:
        # Quiet bars, then one jump large enough to clear the impulse table.
        if step > 600 and step % 100 == 0:
            price += 40 * PT
        writer.write("mt5", t, symbol, price, price + 2 * PT, PT)
        writer.write("exnova_ticks", t - 0.2, symbol, price, price + 2 * PT, PT)
        hist.append((t, price))
        while next_po <= t:
            past = [h for h in hist if h[0] <= next_po - lag]
            if past:
                writer.write("po", next_po, symbol, past[-1][1], f"{next_po:.3f}")
            next_po += 0.2
        t += 0.2
        step += 1


class ComparePairTests(unittest.TestCase):
    def test_focus_replay_does_not_mutate_config(self):
        tmp = tempfile.TemporaryDirectory()
        root = Path(tmp.name)
        writer = TickWriter(root)
        write_pair(writer, "EURUSD", 1.10000)
        write_pair(writer, "EURGBP", 0.85000)
        writer.close()
        cfg = config.load(ROOT / "settings.example.json")
        before = list(cfg.symbols)
        rates = replay_focus_rates(root, [day_of(T0)], "mt5", cfg, pairs=["EURGBP"])
        self.assertEqual(cfg.symbols, before)
        self.assertIn("EURGBP", rates)
        tmp.cleanup()

    def test_compare_feeds_scores_eurgbp(self):
        tmp = tempfile.TemporaryDirectory()
        root = Path(tmp.name)
        writer = TickWriter(root)
        write_pair(writer, "EURUSD", 1.10000)
        write_pair(writer, "EURGBP", 0.85000)
        writer.write("payout", T0, "EURGBP", 80)
        writer.close()
        cfg = config.load(ROOT / "settings.example.json")
        before = list(cfg.symbols)
        args = Namespace(data=str(root), payout=0.75, sweep_delays=False, delay=0.45)
        from io import StringIO
        from contextlib import redirect_stdout
        buf = StringIO()
        with redirect_stdout(buf):
            replay.compare_feeds(args, cfg, [day_of(T0)], [0.45])
        text = buf.getvalue()
        self.assertIn("EURGBP", text)
        self.assertNotIn("EURGBP  not recorded", text.replace("  ", " "))
        self.assertRegex(text, r"mt5\s+EURGBP\s+450ms\s+[1-9]")
        self.assertIn("chance", text)
        self.assertEqual(cfg.symbols, before)
        tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
