import json
import sqlite3
import unittest
from decimal import Decimal as D, localcontext
from fractions import Fraction

from core.ledger import Account


class AccountTests(unittest.TestCase):
    def test_fee_and_balances_reconstructed_from_fills_with_rationals(self):
        account = Account.open(D("10000"))
        key = Fraction
        cash = key("10000")
        qty = fees = turnover = key(0)
        for side, count, price in (
            ("BUY", "1.234567", "95.66"),
            ("SELL", "0.200000", "95.99"),
            ("BUY", "0.010001", "99.13"),
            ("SELL", "1.044568", "98.25"),
        ):
            gross = key(count) * key(price)
            charge = gross / 500
            self.assertEqual(key(account.fill(side, D(count), D(price), D(".002"))), charge)
            sign = 1 if side == "BUY" else -1
            cash -= sign * gross + charge
            qty += sign * key(count)
            fees += charge
            turnover += gross
            self.assertEqual(tuple(map(key, (account.cash, account.qty, account.fees, account.turnover))),
                             (cash, qty, fees, turnover))
        account.mark(D("98.25"))
        self.assertEqual(account.metrics()["realized_pnl"], account.metrics()["pnl"])
        self.assertEqual((account.round_trips, account.wins), (1, 1))

    def test_partial_sale_does_not_complete_round_trip_and_cost_includes_entry_fee(self):
        a = Account.open(D("1000"))
        a.fill("BUY", D(2), D(100), D(".01"))
        a.fill("SELL", D(1), D(110), D(".01"))
        self.assertEqual(a.cost_basis, D(101))
        self.assertEqual(a.metrics()["realized_pnl"], D("7.90"))
        self.assertIsNone(a.metrics()["win_pct"])
        a.fill("SELL", D(1), D(90), D(".01"))
        self.assertEqual(a.cost_basis, 0)
        self.assertEqual(a.round_trips, 1)
        self.assertEqual(a.metrics()["win_pct"], 0)
        self.assertEqual(a.metrics()["realized_pnl"], -4)

    def test_peak_drawdown_and_missing_mark_survive_sqlite_round_trip(self):
        a = Account.open(D("100"))
        a.fill("BUY", D(1), D(50), D(0))
        self.assertEqual(a.mark(D(75)), D(125))
        self.assertIsNone(a.mark(None))
        self.assertIsNone(a.metrics()["net_pct"])
        self.assertEqual(a.missing_marks, 1)
        with sqlite3.connect(":memory:") as db:
            db.execute("create table ledger(snapshot text not null)")
            db.execute("insert into ledger values (?)", (json.dumps(a.dump()),))
            b = Account.restore(json.loads(db.execute("select snapshot from ledger").fetchone()[0]))
        self.assertEqual(a, b)
        with localcontext() as ctx:
            ctx.prec = 5
            self.assertEqual(b.mark(D("40.1234567")), D("90.1234567"))
            self.assertEqual(b.metrics()["mdd_pct"], D("27.90123464"))
        self.assertEqual(b.peak, 125)
        b.fill("SELL", D(1), D(75), D(0))
        self.assertEqual(b.metrics()["win_pct"], 100)

    def test_rejected_fills_do_not_mutate_account(self):
        a = Account.open(D(100))
        cases = [
            ("BUY", D(1), D(100), D(".001")),
            ("SELL", D(1), D(100), D(0)),
            ("BUY", D(0), D(1), D(0)),
            ("BUY", D("NaN"), D(1), D(0)),
            ("BUY", 1.0, D(10), D(0)),
            ("INVALID", D(1), D(100), D(0)),
        ]
        for case in cases:
            with self.subTest(case=case):
                before = a.dump()
                with self.assertRaises(ValueError):
                    a.fill(*case)
                self.assertEqual(a.dump(), before)


if __name__ == "__main__":
    unittest.main()
