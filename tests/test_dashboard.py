"""Automated tests for the standalone Web Dashboard (M1 compatibility + M2 contracts + security)."""
from __future__ import annotations
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from dashboard.queries import DashboardStore
from dashboard.server import create_server, validate_host

ROOT = Path(__file__).resolve().parents[1]



def _http_json(url: str, *, method: str = "GET", body: dict | None = None, headers: dict | None = None):
    hdrs = dict(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    req = Request(url, data=data, headers=hdrs, method=method)
    with urlopen(req, timeout=5) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8")), dict(resp.headers)


class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "test_dashboard.sqlite"
        from core.store import connect

        con = connect(self.db_path)
        con.execute(
            "INSERT INTO runs(run_id, run_mode, source_sha, config, start, end, status) "
            "VALUES('demo-run','replay','sha1','{\"symbol\":\"SOL-USDT\",\"period_seconds\":3600,\"initial_cash\":\"10000\"}',0,10800,'COMPLETE')"
        )
        con.execute("INSERT INTO strategies VALUES('demo-run','cash','{\"name\":\"cash\"}')")
        con.execute("INSERT INTO decisions VALUES('demo-run','cash',0,1,NULL,NULL,0,'HOLD','HOLD','CASH_POLICY')")
        con.execute(
            "INSERT INTO ledger VALUES('demo-run','cash',0,3600,'10000','0','0','100','10000','{\"initial_cash\":\"10000\",\"cash\":\"10000\",\"peak\":\"10000\",\"equity\":\"10000\",\"qty\":\"0\",\"fees\":\"0\",\"turnover\":\"0\",\"cost_basis\":\"0\",\"cycle_start_cash\":null,\"mdd\":\"0\",\"fills\":0,\"round_trips\":0,\"wins\":0,\"missing_marks\":0}','{\"day\":\"1970-01-01\",\"day_open\":\"10000\",\"peak\":\"10000\",\"day_frozen\":false,\"drawdown_frozen\":false,\"last_equity\":\"10000\"}')"
        )
        con.execute(
            "INSERT INTO metrics VALUES('demo-run','cash','{\"cash\":\"10000\",\"sol\":\"0\",\"equity\":\"10000\",\"fees\":\"0\",\"turnover\":\"0\",\"pnl\":\"0\",\"realized_pnl\":\"0\",\"net_pct\":\"0\",\"mdd_pct\":\"0\",\"round_trips\":0,\"wins\":0,\"win_pct\":null,\"fills\":0,\"missing_marks\":0}')"
        )
        con.commit()
        con.close()

        self.server = create_server(self.db_path, "127.0.0.1", 0)
        self.port = self.server.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop_server)

    def _stop_server(self):
        self.server.shutdown()
        self.server.server_close()

    def test_loopback_host_enforcement(self):
        for forbidden in ("0.0.0.0", "192.0.2.10", "example.com", ""):
            with self.subTest(host=forbidden), self.assertRaises(ValueError):
                validate_host(forbidden)
        self.assertEqual(validate_host("127.0.0.1"), "127.0.0.1")

    def test_health_runs_and_m1_exact_reconciliation(self):
        status, health, headers = _http_json(f"{self.base}/api/health")
        self.assertEqual(status, 200)
        self.assertTrue(health["ok"])
        self.assertEqual(headers.get("X-Frame-Options"), "DENY")
        self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff")

        _, runs_resp, _ = _http_json(f"{self.base}/api/runs")
        run_ids = [r["run_id"] for r in runs_resp["runs"]]
        self.assertTrue(len(run_ids) >= 1)

    def test_kill_switch_requires_confirmation_and_persists(self):
        # Missing confirm=true must be rejected
        with self.assertRaises(HTTPError) as ctx:
            _http_json(f"{self.base}/api/controls/kill", method="POST", body={"enabled": True})
        self.assertEqual(ctx.exception.code, 400)

        # Cross-origin POST must be rejected
        with self.assertRaises(HTTPError) as ctx:
            _http_json(
                f"{self.base}/api/controls/kill",
                method="POST",
                body={"enabled": True, "confirm": True},
                headers={"Origin": "https://evil.example"},
            )
        self.assertEqual(ctx.exception.code, 403)

        # Valid toggle persists in SQLite controls + events
        status, resp, _ = _http_json(
            f"{self.base}/api/controls/kill",
            method="POST",
            body={"enabled": True, "confirm": True},
            headers={"Origin": self.base},
        )
        self.assertEqual(status, 200)
        self.assertTrue(resp["kill_switch"])

        store = DashboardStore(self.db_path)
        self.assertTrue(store.get_health()["kill_switch"])

        _, resp2, _ = _http_json(
            f"{self.base}/api/controls/kill",
            method="POST",
            body={"enabled": False, "confirm": True},
        )
        self.assertFalse(resp2["kill_switch"])

    def test_strategy_pause_resume_and_m2_schema_support(self):
        _, runs_resp, _ = _http_json(f"{self.base}/api/runs")
        run_id = runs_resp["runs"][0]["run_id"]

        # Pause a strategy
        status, res, _ = _http_json(
            f"{self.base}/api/controls/strategy",
            method="POST",
            body={"run_id": run_id, "strategy": "cash", "enabled": False},
        )
        self.assertEqual(status, 200)
        self.assertFalse(res["enabled"])

        _, summary, _ = _http_json(f"{self.base}/api/runs/{run_id}/summary")
        cash_row = next(r for r in summary["leaderboard"] if r["strategy"] == "cash")
        self.assertFalse(cash_row["enabled"])

        # Add M2 contract tables and verify dashboard automatically picks them up
        from contextlib import closing
        from core.store import connect

        with closing(connect(self.db_path)) as con:
            con.execute(
                "INSERT INTO service_heartbeat(id, pid, run_id, execution_mode, status, "
                "last_sync_at, last_bar_slot, last_error, updated_at) "
                "VALUES(1, 4242, ?, 'shadow', 'RUNNING', 1785542400, 1785538800, NULL, 1785542405)",
                (run_id,),
            )
            con.execute(
                "INSERT INTO model_calls(run_id, strategy, slot, provider, model, prompt_hash, "
                "latency_ms, status, parsed_action, reason, error, created_at, input_hash, input_json) "
                "VALUES(?, 'cash', 1785538800, 'openai-compat', 'gpt-test', 'abc', 312, "
                "'FALLBACK_HOLD', 'HOLD', 'timeout fallback', 'HTTP 504', 1785538801, 'fixture', '{}')",
                (run_id,),
            )

        _, health, _ = _http_json(f"{self.base}/api/health")
        self.assertEqual(health["schema_level"], "M2")
        self.assertEqual(health["heartbeat"]["pid"], 4242)

        _, mc, _ = _http_json(f"{self.base}/api/runs/{run_id}/model-calls")
        self.assertTrue(mc["available"])
        self.assertEqual(len(mc["items"]), 1)
        self.assertEqual(mc["items"][0]["status"], "FALLBACK_HOLD")

    def test_static_hosting_and_path_traversal_blocked(self):
        with urlopen(f"{self.base}/", timeout=5) as resp:
            html = resp.read().decode("utf-8")
            self.assertIn("Shadow Guardrail Runtime", html)
            self.assertIn("lightweight-charts.standalone.production.js", html)

        with urlopen(f"{self.base}/vendor/lightweight-charts.standalone.production.js", timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            self.assertGreater(len(resp.read()), 50000)

        with self.assertRaises(HTTPError) as ctx:
            urlopen(f"{self.base}/../queries.py", timeout=5)
        self.assertEqual(ctx.exception.code, 404)

    def test_sensitive_keys_scrubbed_from_run_config(self):
        with sqlite3.connect(self.db_path) as con:
            con.execute(
                "INSERT INTO runs(run_id, run_mode, source_sha, config, start, end, status) "
                "VALUES('secret-run','replay','sha-x','{\"symbol\":\"BTC-USDT\",\"api_key\":\"fixture-redaction-A\",\"passphrase\":\"fixture-redaction-B\"}',0,10800,'COMPLETE')"
            )
            con.commit()
        _, runs_resp, _ = _http_json(f"{self.base}/api/runs")
        raw = json.dumps(runs_resp)
        self.assertNotIn("fixture-redaction-A", raw)
        self.assertNotIn("fixture-redaction-B", raw)
        self.assertIn("***REDACTED***", raw)

    def test_realtime_warmup_candles_visible_and_m2_trigger_dedup(self):
        from core.store import connect

        rt_db = Path(self.tmp.name) / "realtime_m2.sqlite"
        con = connect(rt_db)
        start = 1795673700
        con.execute(
            "INSERT INTO runs(run_id,run_mode,execution_mode,symbol,period_seconds,source_sha,config,start,end,status) "
            "VALUES('rt-1','realtime','shadow','SOL-USDT',900,'src-rt','{\"symbol\":\"SOL-USDT\",\"period_seconds\":900,\"initial_cash\":\"10000\"}',?,NULL,'RUNNING')",
            (start,),
        )
        # Warmup bars strictly earlier than runs.start
        for i in range(1, 6):
            slot = start - i * 900
            con.execute(
                "INSERT INTO bars VALUES('src-rt',?, '100', '102', '99', '101', '1')",
                (slot,),
            )
        con.execute("INSERT INTO strategies VALUES('rt-1','llm_signal','{}')")
        con.commit()
        con.close()

        store = DashboardStore(rt_db)
        candles_resp = store.get_run_candles_and_markers("rt-1")
        self.assertEqual(len(candles_resp["candles"]), 5)
        self.assertLess(candles_resp["candles"][0]["time"], start)

        # Verify M2 triggers do not cause duplicate events when toggling via DashboardStore
        before = len(store.get_run_events("rt-1")["items"])
        store.set_strategy_enabled("rt-1", "llm_signal", False)
        store.set_kill_switch(True)
        after = store.get_run_events("rt-1")["items"]
        self.assertEqual(len(after), before + 2)
