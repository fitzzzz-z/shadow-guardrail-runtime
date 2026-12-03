from decimal import Decimal as D
from pathlib import Path
import tempfile
import unittest

from core.market import Bar, load_csv, visible_history
from core.strategy import STRATEGIES


def flat_bar(t, price=100, confirm="1"):
    price = D(price)
    return Bar(t, price, price, price, price, confirm)


class MarketInputTests(unittest.TestCase):
    def test_future_and_current_unclosed_candle_mutations_preserve_prefix_decisions(self):
        period = 900
        prices = [100] * 51 + [101, 98, 104, 97, 106, 95, 108]
        bars = {i * period: flat_bar(i * period, value) for i, value in enumerate(prices)}
        sma = STRATEGIES["sma_cross"]
        actions = set()
        for slot in range(51, len(prices)):
            t = slot * period
            # Change the candle opening at t as well as every later candle.
            altered = {k: b if k < t else flat_bar(k, 10000 + k) for k, b in bars.items()}
            history = visible_history(bars, t, sma.lookback, period)
            other = visible_history(altered, t, sma.lookback, period)
            self.assertEqual(history, other)
            self.assertEqual(history[-1].t + period, t)
            for qty in (D(0), D(1)):
                a = sma.decide(history, qty)
                actions.add(a[0])
                self.assertEqual(a, sma.decide(other, qty))
        self.assertEqual(actions, {"BUY", "SELL", "HOLD"})

    def test_only_consecutive_confirmed_closes_are_eligible(self):
        bars = {0: flat_bar(0), 3600: flat_bar(3600, confirm="0")}
        self.assertIsNone(visible_history(bars, 7200, 2))
        self.assertIsNone(visible_history(bars, 10800, 1))
        self.assertEqual(visible_history(bars, 3600, 1), (bars[0],))

    def test_sma_crosses_use_actual_position(self):
        sma = STRATEGIES["sma_cross"]
        for last, cross, flat_action, long_action in (
            (101, "CROSS_UP", "BUY", "HOLD"), (99, "CROSS_DOWN", "HOLD", "SELL")
        ):
            bars = tuple(flat_bar(t, 100 if t < 50 else last) for t in range(51))
            self.assertEqual(sma.decide(bars, D(0)), (flat_action, cross))
            self.assertEqual(sma.decide(bars, D(1)), (long_action, cross))

    def test_load_csv_rejects_ambiguous_or_invalid_prices_and_duplicates(self):
        header = "ts,open,high,low,close,confirm\n"
        valid = "0,10.010000000000000001,11,9,10.1,1\n"
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bars.csv"
            path.write_text(header + valid + "7200000,10,10,10,10,0\n")
            bars = load_csv(path)
            self.assertEqual(bars[0].open, D("10.010000000000000001"))
            self.assertIsNone(visible_history(bars, 7200, 1))
            self.assertIsNone(visible_history(bars, 10800, 1))
            for invalid in (valid + valid, valid.replace(",11,", ",NaN,"),
                            valid.replace(",9,", ",11,"), "01" + valid[1:]):
                path.write_text(header + invalid)
                with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                    load_csv(path)
