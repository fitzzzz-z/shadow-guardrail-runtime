"""Database-level acceptance of confirmed-bar decisions and delayed fills."""
from dataclasses import replace
from decimal import Decimal as D
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from core.engine import Policy, process_open, process_close
from core.market import Bar, visible_history
from core.replay import register
from core.store import connect, set_kill
from core.strategy import STRATEGIES


class FlowTests(unittest.TestCase):
    start = 4 * 86400
    period = 3600
    run_id = "unit-flow"

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "test.sqlite"
        self.db = connect(self.path)
        self.addCleanup(lambda: self.db.close())
        config_path = Path(__file__).resolve().parents[1] / "config.json"
        self.cfg = json.loads(config_path.read_text())
        self.cfg["strategies"].pop("fixture_signal")
        self.policy = Policy.from_dict(self.cfg)
        self.end = self.start + 8 * self.period
        self.bars = {}
        for t in range(self.start - 51 * self.period, self.end, self.period):
            # A first-slot SMA up-cross creates independent buy intents for
            # sma_cross and buy_hold. All later execution quotes are 100.
            px = D(101 if t == self.start - self.period else 100)
            self.bars[t] = Bar(t, px, px, px, px)
        self.add_run(self.db, self.bars)

    def add_run(self, db, bars):
        register(db, self.run_id, "test-feed", self.cfg, self.start, self.end, bars)

    def reopen(self):
        self.db.close()
        self.db = connect(self.path)

    def histories(self, t, bars):
        return {name: visible_history(bars, t, strategy.lookback, self.period)
                for name, strategy in STRATEGIES.items()}

    def open_slot(self, db, t, bars):
        process_open(db, self.run_id, t, self.histories(t, bars), bars[t].open, self.policy)

    def close_slot(self, db, t, bars):
        process_close(db, self.run_id, t, bars[t].close, self.policy)

    def seal_slot(self, db, t, bars):
        self.open_slot(db, t, bars)
        self.close_slot(db, t, bars)

    @staticmethod
    def records(db, sql, parameters=()):
        return [tuple(row) for row in db.execute(sql, parameters)]

    def durable_state(self):
        # Include any durable pending/open-phase bookkeeping introduced by the
        # engine, alongside the balances, intents and receipts under test.
        tables = [row[0] for row in self.db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        return {name: [tuple(r) for r in self.db.execute(f'SELECT * FROM "{name}"')]
                for name in tables}

    def test_restart_and_redelivery_on_both_sides_of_close(self):
        t = self.start
        self.open_slot(self.db, t, self.bars)
        opened = self.durable_state()
        self.assertEqual(self.records(self.db, "SELECT strategy,status FROM intents ORDER BY strategy"),
                         [("buy_hold", "PENDING"), ("sma_cross", "PENDING")])
        self.reopen()
        self.open_slot(self.db, t, self.bars)
        self.assertEqual(opened, self.durable_state())
        self.close_slot(self.db, t, self.bars)
        closed = self.durable_state()
        self.reopen()
        self.seal_slot(self.db, t, self.bars)
        self.assertEqual(closed, self.durable_state())

        t += self.period
        self.open_slot(self.db, t, self.bars)
        self.reopen()
        self.seal_slot(self.db, t, self.bars)
        fills = self.records(self.db, "SELECT strategy,qty,price,fee FROM fills ORDER BY strategy")
        self.assertEqual([f[0] for f in fills], ["buy_hold", "sma_cross"])
        balances = {row[0]: tuple(map(D, row[1:])) for row in self.db.execute(
            "SELECT strategy,cash,qty,fees FROM ledger WHERE slot=?", (t,))}
        self.assertEqual(balances["cash"], (D(10000), D(0), D(0)))
        for player, qty, price, fee in fills:
            quantity, px, spent_fee = map(D, (qty, price, fee))
            self.assertEqual((px, spent_fee), (D(100), quantity * D(100) * D(".002")))
            self.assertEqual(balances[player], (D(10000) - quantity * px - spent_fee, quantity, spent_fee))
        self.assertEqual(self.records(self.db, "SELECT count(*) FROM decisions"), [(6,)])
        self.assertEqual(self.records(self.db, "SELECT count(*) FROM ledger"), [(6,)])

    def test_global_kill_between_intent_and_fill_survives_database_reopen(self):
        t = self.start
        self.seal_slot(self.db, t, self.bars)
        set_kill(self.db, True, t + self.period - 1)
        self.reopen()
        self.seal_slot(self.db, t + self.period, self.bars)
        self.assertEqual(self.records(self.db, "SELECT count(*) FROM fills"), [(0,)])
        self.assertEqual(self.records(self.db, "SELECT status,count(*) FROM intents GROUP BY status"),
                         [("REJECTED", 2)])
        self.assertEqual(self.records(self.db,
            "SELECT strategy FROM events WHERE kind='REJECTED' AND detail='KILL_SWITCH' ORDER BY strategy"),
            [("buy_hold",), ("sma_cross",)])
        self.assertEqual(self.records(self.db,
            "SELECT action,reason FROM decisions WHERE strategy='buy_hold' AND slot=?", (t+self.period,)),
            [("HOLD", "KILL_SWITCH")])
        set_kill(self.db, False, t + self.period + 1)
        self.seal_slot(self.db, t + 2*self.period, self.bars)
        self.assertEqual(self.records(self.db,
            "SELECT count(*) FROM intents WHERE status='PENDING' AND strategy='buy_hold'"), [(1,)])

    def test_missing_open_and_unconfirmed_history_are_audited_as_distinct_outcomes(self):
        self.seal_slot(self.db, self.start, self.bars)
        t = self.start + self.period
        # Send one gap and one explicitly unconfirmed context directly across
        # the engine boundary; the candle loader cannot be the only guard.
        histories = self.histories(t, self.bars)
        histories["buy_hold"] = None
        sma = histories["sma_cross"]
        histories["sma_cross"] = sma[:-1] + (replace(sma[-1], confirm="0"),)
        process_open(self.db, self.run_id, t, histories, None, self.policy)
        process_close(self.db, self.run_id, t, None, self.policy)
        self.assertEqual(self.records(self.db, "SELECT status,count(*) FROM intents GROUP BY status"),
                         [("EXPIRED", 2)])
        self.assertEqual(self.records(self.db, "SELECT count(*) FROM fills"), [(0,)])
        for name in ("sma_cross", "buy_hold"):
            self.assertEqual(self.records(self.db,
                "SELECT action,reason,history_count FROM decisions WHERE slot=? AND strategy=?", (t,name)),
                [("HOLD", "MISSING_DATA", 0)])
        self.assertEqual(self.records(self.db, "SELECT DISTINCT equity FROM ledger WHERE slot=?", (t,)),
                         [(None,)])

    def test_changed_current_close_and_future_bars_do_not_change_persisted_decisions(self):
        cutoff = self.start + self.period
        altered = dict(self.bars)
        for k in range(cutoff, self.end, self.period):
            b = altered[k]
            altered[k] = replace(b, high=D(500), low=D(10), close=D(12))
        # Counterfactuals must have separate bar archives and separate ledgers.
        sibling = connect(self.path.with_name("counterfactual.sqlite"))
        self.addCleanup(sibling.close)
        self.add_run(sibling, altered)
        for db, bars in ((self.db, self.bars), (sibling, altered)):
            self.seal_slot(db, self.start, bars)
            self.seal_slot(db, cutoff, bars)
        for table in ("decisions", "intents", "fills"):
            q = f"SELECT * FROM {table} ORDER BY strategy,slot"
            self.assertEqual(self.records(self.db,q), self.records(sibling,q))
        q = "SELECT equity FROM ledger WHERE strategy='buy_hold' AND slot=?"
        self.assertNotEqual(self.records(self.db,q,(cutoff,)), self.records(sibling,q,(cutoff,)))

    def test_sql_error_rolls_back_every_player_and_due_fill_then_retry_succeeds(self):
        self.seal_slot(self.db, self.start, self.bars)
        t = self.start + self.period
        before = self.durable_state()
        self.db.execute(f"""
            CREATE TEMP TRIGGER inject_failure BEFORE INSERT ON decisions
            WHEN NEW.slot={t} AND (SELECT count(*) FROM decisions WHERE slot={t})>=1
            BEGIN SELECT RAISE(ABORT,'injected constraint failure'); END
        """)
        with self.assertRaises(sqlite3.IntegrityError):
            self.open_slot(self.db, t, self.bars)
        self.assertEqual(before, self.durable_state())
        self.db.execute("DROP TRIGGER inject_failure")
        self.seal_slot(self.db, t, self.bars)
        self.assertEqual(self.records(self.db, "SELECT count(*) FROM fills"), [(2,)])

    def test_daily_and_drawdown_circuits_block_entry_but_allow_full_exit(self):
        from dataclasses import replace
        for name, max_day, max_dd in [("DAILY_LOSS",".001",".50"),("MAX_DRAWDOWN",".50",".001")]:
            with self.subTest(circuit=name):
                path=self.path.with_name(name+".sqlite")
                db=connect(path)
                self.addCleanup(db.close)
                self.add_run(db,self.bars)
                limits=replace(self.policy.limits,max_day_loss=D(max_day),max_drawdown=D(max_dd),
                               max_order_value=D(110))
                policy=replace(self.policy,limits=limits)
                # First BUY at 100, then price gaps down to 50; marked loss crosses
                # the selected threshold. A subsequent recovery must not unfreeze.
                cases=[("BUY",100,100),("HOLD",100,50),("BUY",50,120),("SELL",120,120),("HOLD",120,120)]
                for offset,(action,opening,closing) in enumerate(cases):
                    t=self.start+offset*self.period
                    process_open(db,self.run_id,t,self.histories(t,self.bars),D(opening),policy,
                                 signals={"sma_cross":(action,"test")})
                    process_close(db,self.run_id,t,D(closing),policy)
                key=(self.run_id,"sma_cross")
                self.assertEqual(self.records(db,"SELECT action,reason FROM decisions WHERE run_id=? AND strategy=? AND slot=?",
                                 (*key,self.start+2*self.period)),[("HOLD",name)])
                self.assertEqual(self.records(db,"SELECT detail FROM events WHERE run_id=? AND strategy=? AND kind='CIRCUIT'",key),[(name,)])
                self.assertEqual(self.records(db,"SELECT side FROM fills WHERE run_id=? AND strategy=? ORDER BY slot",key),
                                 [("BUY",),("SELL",)])

    def test_realtime_open_ended_metrics_and_paused_control_audit(self):
        t=self.start
        self.db.execute("UPDATE runs SET run_mode='realtime',execution_mode='shadow',end=NULL WHERE run_id=?",(self.run_id,))
        self.db.execute("UPDATE strategy_controls SET enabled=0,updated_at=?,updated_by='fixture' WHERE strategy='buy_hold'",(t,))
        process_open(self.db,self.run_id,t,self.histories(t,self.bars),None,self.policy,observed_at=t+42)
        self.close_slot(self.db,t,self.bars)
        self.assertEqual(self.records(self.db,"SELECT action,reason,decision_at FROM decisions WHERE strategy='buy_hold'"),
                         [("HOLD","STRATEGY_PAUSED",t+42)])
        self.db.execute("UPDATE strategy_controls SET enabled=1,updated_at=?,updated_by='fixture' WHERE strategy='buy_hold'",(t+self.period,))
        self.seal_slot(self.db,t+self.period,self.bars)
        self.assertEqual(self.records(self.db,"SELECT kind FROM events WHERE detail='fixture' ORDER BY id"),
                         [("STRATEGY_PAUSED",),("STRATEGY_RESUMED",)])
        self.db.execute("UPDATE strategy_controls SET enabled=0 WHERE strategy='buy_hold'")
        self.seal_slot(self.db,t+2*self.period,self.bars)
        self.assertEqual(self.records(self.db,
            "SELECT status FROM intents WHERE strategy='buy_hold'"),[("REJECTED",)])
        self.assertEqual(self.records(self.db,
            "SELECT detail FROM events WHERE strategy='buy_hold' AND kind='REJECTED'"),[("STRATEGY_PAUSED",)])
        payloads=[json.loads(r[0]) for r in self.db.execute("SELECT payload FROM metrics")]
        self.assertEqual(len(payloads),3)
        for metrics in payloads:
            self.assertEqual(metrics["qty"],metrics["sol"])
            self.assertIn("vs_hold_pp",metrics)

    def test_strategy_sizing_supports_quote_amount_or_cash_percentage(self):
        cfg=dict(self.cfg,strategies={"llm_signal":{"sizing":"fixed_quote","amount":"100.2"},
                                     "cash":{},"buy_hold":{"sizing":"cash_fraction","fraction":".5"}})
        policy=Policy.from_dict(cfg)
        self.assertEqual(policy.buy_qty("llm_signal",D("1000"),D(100)), D(1))
        self.assertEqual(policy.buy_qty("buy_hold",D("200.4"),D(100)),D(1))
        for settings in ({"unknown":{}},{"cash":{"unexpected":"value"}},
                         {"llm_signal":{"sizing":"fixed_quote","amount":"10","qty":"1"}},
                         {"buy_hold":{"sizing":"fixed_qty"}}):
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                Policy.from_dict(dict(cfg,strategies=settings))

    def test_close_constraint_error_leaves_open_phase_recoverable(self):
        self.open_slot(self.db, self.start, self.bars)
        before_close = self.durable_state()
        self.db.execute("""
            CREATE TEMP TRIGGER abort_second_mark BEFORE INSERT ON ledger
            WHEN (SELECT count(*) FROM ledger)>=1
            BEGIN SELECT RAISE(ABORT,'injected mark failure'); END
        """)
        with self.assertRaises(sqlite3.IntegrityError):
            self.close_slot(self.db, self.start, self.bars)
        self.assertEqual(before_close, self.durable_state())
        # A fresh connection drops the injected TEMP trigger while preserving
        # all accepted orders and unmarked account states.
        self.reopen()
        self.seal_slot(self.db, self.start, self.bars)
        self.assertEqual(self.records(self.db, "SELECT count(*) FROM ledger"), [(3,)])
        self.assertEqual(self.records(self.db, "SELECT count(*) FROM intents"), [(2,)])
        self.assertEqual(self.records(self.db, "SELECT count(*) FROM awaiting_marks"), [(0,)])
