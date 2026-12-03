from dataclasses import replace
from decimal import Decimal as D
import unittest

from core.risk import RiskLimits, RiskState, gate, update_risk


class RiskTests(unittest.TestCase):
    limits = RiskLimits()
    fresh = RiskState()

    def check_order(self, action="BUY", size="1", price="50", cash="1000",
                    position="0", fee="0.002", limits=None, state=None, **flags):
        return gate(action, D(size), D(price), D(cash), D(position), D(fee),
                    limits or self.limits, state or self.fresh, **flags)

    def assert_hold(self, result, why):
        self.assertEqual((result.action, result.quantity, result.reason),
                         ("HOLD", D(0), why))

    def test_per_order_caps_block_buys_and_allow_position_reducing_sales(self):
        limits = replace(self.limits, max_order_value=D("100"), max_order_fraction=D(".4"))
        self.assert_hold(self.check_order(size="3", position="4", limits=limits), "ORDER_VALUE")
        self.assert_hold(self.check_order(size="2", cash="5", position="3", limits=limits), "ORDER_FRACTION")
        self.assertEqual(self.check_order("SELL", size="4", cash="0", position="4", limits=limits).action, "SELL")
        self.assert_hold(self.check_order("SELL", size="5", position="4", limits=limits), "SHORT_FORBIDDEN")

    def test_position_limit_accounts_for_existing_exposure(self):
        limits = replace(self.limits, max_position_value=D("100"))
        self.assert_hold(self.check_order(size="1", position="1.1", limits=limits), "POSITION_LIMIT")
        self.assertEqual(self.check_order(size="1", position="1", limits=limits).quantity, D("1"))

    def test_minimum_after_rounding_and_non_decimal_power_step(self):
        limits = replace(self.limits, min_qty=D(".05"), qty_step=D(".025"))
        self.assert_hold(self.check_order(size=".049999", limits=limits), "MIN_QTY")
        self.assertEqual(self.check_order(size=".099999", limits=limits).quantity, D(".075"))

    def test_fee_reserve_and_naked_short(self):
        self.assert_hold(self.check_order(cash="50.099999"), "INSUFFICIENT_CASH")
        self.assertEqual(self.check_order(cash="50.1000").action, "BUY")
        self.assert_hold(self.check_order("SELL", position=".99999"), "SHORT_FORBIDDEN")

    def test_utc_day_loss_latches_until_rollover(self):
        limits = replace(self.limits, max_day_loss=D(".10"))
        state = update_risk(self.fresh, "2026-04-01", D(100), limits)
        for mark in ("90", "99"):
            state = update_risk(state, "2026-04-01", D(mark), limits)
            self.assert_hold(self.check_order(state=state), "DAILY_LOSS")
            self.assertEqual(self.check_order("SELL", position="1", state=state).action, "SELL")
        reset = update_risk(state, "2026-04-02", D("96"), limits)
        self.assertEqual(reset.day_open, D("99"))
        self.assertFalse(reset.day_frozen)
        self.assertTrue(update_risk(state, "2026-04-02", D("88"), limits).day_frozen)

    def test_peak_drawdown_latches_across_days_and_recovery(self):
        limits = replace(self.limits, max_drawdown=D(".10"))
        state = update_risk(self.fresh, "2026-04-01", D("100"), limits)
        state = update_risk(state, "2026-04-01", D("120"), limits)
        state = update_risk(state, "2026-04-01", D("108"), limits)
        state = update_risk(state, "2026-04-02", D("125"), limits)
        self.assert_hold(self.check_order(state=state), "MAX_DRAWDOWN")
        self.assertEqual(self.check_order("SELL", position="1", state=state).action, "SELL")

    def test_missing_data_and_kill_block_both_sides(self):
        for side in ("BUY", "SELL"):
            self.assert_hold(self.check_order(side, position="1", killed=True), "KILL_SWITCH")
            self.assert_hold(self.check_order(side, position="1", data_ok=False), "MISSING_DATA")

    def test_non_finite_invalid_and_float_inputs(self):
        for value in ("NaN", "Infinity", "0", "-2"):
            self.assert_hold(self.check_order(price=value), "INVALID_INPUT")
        self.assert_hold(self.check_order("BAD"), "INVALID_INPUT")
        self.assert_hold(gate("BUY", 1.0, D(5), D(10), D(0), D(0), self.limits,
                              self.fresh), "INVALID_INPUT")
        for options in ({"qty_step": D(0)}, {"max_order_fraction": D("1.01")},
                        {"max_day_loss": D("NaN")}):
            with self.assertRaises(ValueError):
                replace(self.limits, **options)
