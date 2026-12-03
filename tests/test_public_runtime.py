from contextlib import closing
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from run import ROOT, connect, generate, ledger_digest, replay


class PublicRuntimeTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "replay.sqlite"
        self.csv = ROOT / "fixtures/synthetic.csv"
        self.cfg = json.loads((ROOT / "config.json").read_text())

    def test_execution_lock_fails_closed_before_registration(self):
        with closing(connect(self.path)) as db:
            for overrides in ({"live_enabled": True}, {"live_enabled": 0}, {"execution_mode": "live"}):
                with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                    replay(db,self.csv,dict(self.cfg,**overrides),"sample","synthetic")
            self.assertEqual(db.execute("SELECT count(*) FROM runs").fetchone()[0],0)

    def test_fixture_replay_retry_and_audit(self):
        self.assertEqual(generate(),self.csv.read_bytes())
        expected = json.loads((ROOT / "fixtures/expected.json").read_text())
        for _ in range(2):
            with closing(connect(self.path)) as db:
                replay(db,self.csv,self.cfg,"sample","synthetic")
                self.assertEqual(ledger_digest(db),expected["ledger_sha256"])
                self.assertEqual(dict(db.execute("SELECT status,count(*) FROM model_calls GROUP BY status")),
                                 {"OK":168, "FALLBACK_HOLD":16})
                self.assertEqual(db.execute("SELECT count(*) FROM events WHERE kind='RISK_HOLD'").fetchone()[0],89)
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0],"ok")
                self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())
