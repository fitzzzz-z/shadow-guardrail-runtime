"""SQLite WAL query & lightweight control layer for the Web Dashboard.

Compatible with both M1 replay databases and M2 realtime/model/heartbeat schemas.
Financial values are computed with Decimal and never serialized from binary floats
for accounting fields. Sensitive credential keys are scrubbed before returning.
"""
from __future__ import annotations

from contextlib import closing
from decimal import Context, Decimal, InvalidOperation, localcontext
import json
from pathlib import Path
import sqlite3
import time
from typing import Any

CALC_CTX = Context(prec=100)
ZERO = Decimal(0)
HUNDRED = Decimal(100)

SENSITIVE_TOKENS = ("secret", "password", "passphrase", "api_key", "apikey", "token", "authorization", "private_key")

STRATEGY_CONTROLS_DDL = """
CREATE TABLE IF NOT EXISTS strategy_controls (
  run_id TEXT NOT NULL,
  strategy TEXT NOT NULL,
  enabled INTEGER NOT NULL CHECK(enabled IN (0, 1)) DEFAULT 1,
  updated_at INTEGER NOT NULL,
  updated_by TEXT NOT NULL DEFAULT 'SYSTEM',
  PRIMARY KEY (run_id, strategy),
  FOREIGN KEY (run_id, strategy) REFERENCES strategies(run_id, strategy)
);
"""


def _scrub(obj: Any) -> Any:
    """Recursively mask any field whose key looks like a credential."""
    if isinstance(obj, dict):
        cleaned = {}
        for k, v in obj.items():
            kl = str(k).lower()
            if any(tok in kl for tok in SENSITIVE_TOKENS):
                cleaned[k] = "***REDACTED***"
            else:
                cleaned[k] = _scrub(v)
        return cleaned
    if isinstance(obj, list):
        return [_scrub(item) for item in obj]
    return obj


def _to_decimal(val: Any) -> Decimal | None:
    if val is None or val == "":
        return None
    if isinstance(val, Decimal):
        return val if val.is_finite() else None
    if isinstance(val, (int, str)):
        try:
            d = Decimal(str(val))
            return d if d.is_finite() else None
        except InvalidOperation:
            return None
    return None


def _to_float(val: Any) -> float | None:
    d = _to_decimal(val)
    return float(d) if d is not None else None


class DashboardStore:
    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path).resolve()
        if not self.db_path.is_file():
            raise FileNotFoundError(f"SQLite database not found: {self.db_path}")

    def _connect_ro(self) -> sqlite3.Connection:
        uri = self.db_path.resolve().as_uri() + "?mode=ro"
        db = sqlite3.connect(uri, uri=True, timeout=15)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only = ON")
        db.execute("PRAGMA busy_timeout = 10000")
        return db

    def _connect_rw(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.db_path, isolation_level=None, timeout=15)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("PRAGMA busy_timeout = 10000")
        return db

    @staticmethod
    def _tables(db: sqlite3.Connection) -> set[str]:
        return {
            r[0]
            for r in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        }

    @staticmethod
    def _columns(db: sqlite3.Connection, table: str) -> set[str]:
        return {r["name"] for r in db.execute(f'PRAGMA table_info("{table}")')}

    @staticmethod
    def _schema_level(tables: set[str]) -> str:
        m2_tables = {"strategy_controls", "model_calls", "service_heartbeat"}
        return "M2" if m2_tables.issubset(tables) else "M1"

    def _get_heartbeat(self, db: sqlite3.Connection, tables: set[str]) -> dict[str, Any] | None:
        if "service_heartbeat" not in tables:
            return None
        row = db.execute("SELECT * FROM service_heartbeat WHERE id = 1").fetchone()
        return dict(row) if row else None

    def _get_kill_switch(self, db: sqlite3.Connection, tables: set[str]) -> bool:
        if "controls" not in tables:
            return False
        row = db.execute("SELECT killed FROM controls WHERE id = 1").fetchone()
        return bool(row["killed"]) if row else False

    def _parse_run_row(self, row: sqlite3.Row, run_cols: set[str]) -> dict[str, Any]:
        raw_cfg = {}
        try:
            raw_cfg = json.loads(row["config"]) if row["config"] else {}
        except json.JSONDecodeError:
            raw_cfg = {}
        safe_cfg = _scrub(raw_cfg)
        run_mode = row["run_mode"]
        exec_mode = row["execution_mode"] if "execution_mode" in run_cols and row["execution_mode"] else run_mode
        symbol = row["symbol"] if "symbol" in run_cols and row["symbol"] else safe_cfg.get("symbol", "SOL-USDT")
        period = (
            row["period_seconds"]
            if "period_seconds" in run_cols and row["period_seconds"]
            else safe_cfg.get("period_seconds", 3600)
        )
        return {
            "run_id": row["run_id"],
            "run_mode": run_mode,
            "execution_mode": exec_mode,
            "symbol": symbol,
            "period_seconds": int(period),
            "status": row["status"],
            "start": row["start"],
            "end": row["end"],
            "source_sha": row["source_sha"],
            "config": safe_cfg,
        }

    # --- Public read queries ---

    def get_health(self) -> dict[str, Any]:
        with closing(self._connect_ro()) as db:
            tables = self._tables(db)
            journal = db.execute("PRAGMA journal_mode").fetchone()[0]
            runs_count = db.execute("SELECT COUNT(*) FROM runs").fetchone()[0] if "runs" in tables else 0
            return {
                "ok": True,
                "db_name": self.db_path.name,
                "journal_mode": journal,
                "schema_level": self._schema_level(tables),
                "kill_switch": self._get_kill_switch(db, tables),
                "heartbeat": self._get_heartbeat(db, tables),
                "runs_count": runs_count,
                "server_time": int(time.time()),
            }

    def list_runs(self) -> dict[str, Any]:
        with closing(self._connect_ro()) as db:
            tables = self._tables(db)
            if "runs" not in tables:
                return {"runs": [], "kill_switch": False, "heartbeat": None, "schema_level": "M1"}
            run_cols = self._columns(db, "runs")
            rows = db.execute("SELECT * FROM runs ORDER BY start DESC, run_id ASC").fetchall()
            strat_counts = dict(
                db.execute("SELECT run_id, COUNT(*) FROM strategies GROUP BY run_id").fetchall()
            )
            fill_counts = dict(
                db.execute("SELECT run_id, COUNT(*) FROM fills GROUP BY run_id").fetchall()
            )
            latest_slots = dict(
                db.execute("SELECT run_id, MAX(slot) FROM ledger GROUP BY run_id").fetchall()
            )
            runs = []
            for row in rows:
                item = self._parse_run_row(row, run_cols)
                rid = item["run_id"]
                item["strategy_count"] = strat_counts.get(rid, 0)
                item["fills_count"] = fill_counts.get(rid, 0)
                item["latest_slot"] = latest_slots.get(rid)
                runs.append(item)
            return {
                "runs": runs,
                "kill_switch": self._get_kill_switch(db, tables),
                "heartbeat": self._get_heartbeat(db, tables),
                "schema_level": self._schema_level(tables),
            }

    def get_run_summary(self, run_id: str) -> dict[str, Any] | None:
        with closing(self._connect_ro()) as db:
            tables = self._tables(db)
            run_cols = self._columns(db, "runs")
            run_row = db.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            if run_row is None:
                return None
            run_info = self._parse_run_row(run_row, run_cols)

            strat_rows = db.execute(
                "SELECT strategy, config FROM strategies WHERE run_id = ? ORDER BY strategy",
                (run_id,),
            ).fetchall()

            enabled_map: dict[str, bool] = {}
            if "strategy_controls" in tables:
                for sc in db.execute(
                    "SELECT strategy, enabled FROM strategy_controls WHERE run_id = ?", (run_id,)
                ):
                    enabled_map[sc["strategy"]] = bool(sc["enabled"])

            metrics_map: dict[str, dict[str, Any]] = {}
            for mr in db.execute("SELECT strategy, payload FROM metrics WHERE run_id = ?", (run_id,)):
                try:
                    metrics_map[mr["strategy"]] = json.loads(mr["payload"])
                except json.JSONDecodeError:
                    metrics_map[mr["strategy"]] = {}

            latest_ledger: dict[str, sqlite3.Row] = {}
            for lr in db.execute(
                """
                SELECT l.strategy, l.slot, l.cash, l.qty, l.fees, l.mark, l.equity,
                       l.account_state, l.risk_state
                FROM ledger l
                JOIN (
                    SELECT strategy, MAX(slot) AS max_slot
                    FROM ledger WHERE run_id = ? GROUP BY strategy
                ) m ON l.strategy = m.strategy AND l.slot = m.max_slot
                WHERE l.run_id = ?
                """,
                (run_id, run_id),
            ):
                latest_ledger[lr["strategy"]] = lr

            intent_counts = dict(
                db.execute(
                    "SELECT strategy, COUNT(*) FROM intents WHERE run_id = ? GROUP BY strategy",
                    (run_id,),
                ).fetchall()
            )
            decision_counts = dict(
                db.execute(
                    "SELECT strategy, COUNT(*) FROM decisions WHERE run_id = ? GROUP BY strategy",
                    (run_id,),
                ).fetchall()
            )

            # Build strategy rows
            leaderboard: list[dict[str, Any]] = []
            for sr in strat_rows:
                name = sr["strategy"]
                try:
                    s_cfg = _scrub(json.loads(sr["config"]))
                except json.JSONDecodeError:
                    s_cfg = {}

                metric = dict(metrics_map.get(name, {}))
                lr = latest_ledger.get(name)
                risk_state = {}
                if lr is not None:
                    try:
                        risk_state = json.loads(lr["risk_state"]) if lr["risk_state"] else {}
                    except json.JSONDecodeError:
                        risk_state = {}
                    # Live fallback if metrics row hasn't been written yet
                    if not metric:
                        try:
                            acc = json.loads(lr["account_state"])
                            with localcontext(CALC_CTX):
                                init_cash = Decimal(acc["initial_cash"])
                                eq = _to_decimal(lr["equity"])
                                mdd = Decimal(acc.get("mdd", "0"))
                                rt = int(acc.get("round_trips", 0))
                                wins = int(acc.get("wins", 0))
                                metric = {
                                    "cash": lr["cash"],
                                    "qty": lr["qty"],
                                    "equity": lr["equity"],
                                    "fees": lr["fees"],
                                    "turnover": acc.get("turnover", "0"),
                                    "pnl": None if eq is None else str(eq - init_cash),
                                    "realized_pnl": str(
                                        Decimal(lr["cash"]) + Decimal(acc.get("cost_basis", "0")) - init_cash
                                    ),
                                    "net_pct": None if eq is None else str((eq / init_cash - 1) * HUNDRED),
                                    "mdd_pct": str(mdd * HUNDRED),
                                    "round_trips": rt,
                                    "wins": wins,
                                    "win_pct": str(Decimal(wins) * HUNDRED / rt) if rt else None,
                                    "fills": int(acc.get("fills", 0)),
                                    "missing_marks": int(acc.get("missing_marks", 0)),
                                }
                        except (KeyError, ValueError, InvalidOperation, json.JSONDecodeError):
                            metric = {}

                qty_val = metric.get("qty") if metric.get("qty") is not None else metric.get("sol")
                if qty_val is None and lr is not None:
                    qty_val = lr["qty"]

                leaderboard.append(
                    {
                        "strategy": name,
                        "config": s_cfg,
                        "enabled": enabled_map.get(name, True),
                        "latest_slot": lr["slot"] if lr is not None else None,
                        "last_mark": lr["mark"] if lr is not None else None,
                        "cash": str(metric["cash"]) if metric.get("cash") is not None else (lr["cash"] if lr else None),
                        "qty": str(qty_val) if qty_val is not None else None,
                        "equity": str(metric["equity"]) if metric.get("equity") is not None else (lr["equity"] if lr else None),
                        "fees": str(metric["fees"]) if metric.get("fees") is not None else (lr["fees"] if lr else None),
                        "turnover": str(metric["turnover"]) if metric.get("turnover") is not None else None,
                        "pnl": str(metric["pnl"]) if metric.get("pnl") is not None else None,
                        "realized_pnl": str(metric["realized_pnl"]) if metric.get("realized_pnl") is not None else None,
                        "net_pct": str(metric["net_pct"]) if metric.get("net_pct") is not None else None,
                        "vs_hold_pp": str(metric["vs_hold_pp"]) if metric.get("vs_hold_pp") is not None else None,
                        "mdd_pct": str(metric["mdd_pct"]) if metric.get("mdd_pct") is not None else None,
                        "round_trips": metric.get("round_trips", 0),
                        "wins": metric.get("wins", 0),
                        "win_pct": str(metric["win_pct"]) if metric.get("win_pct") is not None else None,
                        "fills": metric.get("fills", 0),
                        "intents": intent_counts.get(name, 0),
                        "decisions": decision_counts.get(name, 0),
                        "missing_marks": metric.get("missing_marks", 0),
                        "day_frozen": bool(risk_state.get("day_frozen", False)),
                        "drawdown_frozen": bool(risk_state.get("drawdown_frozen", False)),
                    }
                )

            # Compute missing vs_hold_pp if buy_hold exists
            bh = next((x for x in leaderboard if x["strategy"] == "buy_hold"), None)
            bh_net = _to_decimal(bh["net_pct"]) if bh else None
            if bh_net is not None:
                with localcontext(CALC_CTX):
                    for item in leaderboard:
                        if item["vs_hold_pp"] is None:
                            item_net = _to_decimal(item["net_pct"])
                            if item_net is not None:
                                item["vs_hold_pp"] = str(item_net - bh_net)

            # Sort by equity descending (None last), then name
            def _sort_key(item: dict[str, Any]) -> tuple[int, Decimal, str]:
                eq = _to_decimal(item["equity"])
                return (0 if eq is not None else 1, -(eq if eq is not None else ZERO), item["strategy"])

            leaderboard.sort(key=_sort_key)
            for idx, item in enumerate(leaderboard, 1):
                item["rank"] = idx

            total_fills = db.execute("SELECT COUNT(*) FROM fills WHERE run_id = ?", (run_id,)).fetchone()[0]
            total_events = db.execute(
                "SELECT COUNT(*) FROM events WHERE run_id = ? OR run_id IS NULL", (run_id,)
            ).fetchone()[0]
            model_calls_count = (
                db.execute("SELECT COUNT(*) FROM model_calls WHERE run_id = ?", (run_id,)).fetchone()[0]
                if "model_calls" in tables
                else 0
            )

            return {
                "run": run_info,
                "schema_level": self._schema_level(tables),
                "kill_switch": self._get_kill_switch(db, tables),
                "heartbeat": self._get_heartbeat(db, tables),
                "controls_supported": True,
                "model_calls_available": "model_calls" in tables,
                "counts": {
                    "strategies": len(leaderboard),
                    "fills": total_fills,
                    "events": total_events,
                    "model_calls": model_calls_count,
                },
                "leaderboard": leaderboard,
            }

    def get_run_series(self, run_id: str) -> dict[str, Any] | None:
        with closing(self._connect_ro()) as db:
            run_row = db.execute("SELECT config FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            if run_row is None:
                return None
            try:
                cfg = json.loads(run_row["config"])
                initial_cash = _to_decimal(cfg.get("initial_cash")) or Decimal("10000")
            except (json.JSONDecodeError, TypeError):
                initial_cash = Decimal("10000")

            rows = db.execute(
                """
                SELECT strategy, slot, equity, cash, qty, fees
                FROM ledger
                WHERE run_id = ?
                ORDER BY strategy ASC, slot ASC
                """,
                (run_id,),
            ).fetchall()

            series: dict[str, list[dict[str, Any]]] = {}
            peaks: dict[str, Decimal] = {}
            with localcontext(CALC_CTX):
                for r in rows:
                    name = r["strategy"]
                    eq = _to_decimal(r["equity"])
                    if eq is None:
                        continue
                    prev_peak = peaks.get(name, initial_cash)
                    peak = max(prev_peak, eq)
                    peaks[name] = peak
                    dd_pct = ((peak - eq) / peak) * HUNDRED if peak > ZERO else ZERO
                    net_pct = ((eq / initial_cash) - Decimal(1)) * HUNDRED if initial_cash > ZERO else ZERO
                    series.setdefault(name, []).append(
                        {
                            "time": int(r["slot"]),
                            "equity": float(round(eq, 6)),
                            "equity_exact": str(eq),
                            "drawdown_pct": float(round(-dd_pct, 6)),
                            "net_pct": float(round(net_pct, 6)),
                        }
                    )
            return {
                "run_id": run_id,
                "initial_cash": str(initial_cash),
                "series": series,
            }

    def get_run_candles_and_markers(
        self, run_id: str, strategy: str | None = None
    ) -> dict[str, Any] | None:
        with closing(self._connect_ro()) as db:
            tables = self._tables(db)
            run_cols = self._columns(db, "runs")
            run_row = db.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            if run_row is None:
                return None
            run_info = self._parse_run_row(run_row, run_cols)
            start = run_info["start"]
            end = run_info["end"]

            if end is not None and run_info["run_mode"] == "replay":
                bar_rows = db.execute(
                    """
                    SELECT slot, open, high, low, close, confirm
                    FROM bars
                    WHERE source_sha = ? AND slot >= ? AND slot < ?
                    ORDER BY slot ASC
                    """,
                    (run_info["source_sha"], start, end),
                ).fetchall()
            else:
                # For realtime runs (end IS NULL), include synced warmup history before runs.start
                # so the chart immediately displays confirmed market context on startup.
                bar_rows = list(
                    reversed(
                        db.execute(
                            """
                            SELECT slot, open, high, low, close, confirm
                            FROM bars
                            WHERE source_sha = ? AND confirm = '1'
                            ORDER BY slot DESC
                            LIMIT 2500
                            """,
                            (run_info["source_sha"],),
                        ).fetchall()
                    )
                )

            candles = [
                {
                    "time": int(b["slot"]),
                    "open": _to_float(b["open"]),
                    "high": _to_float(b["high"]),
                    "low": _to_float(b["low"]),
                    "close": _to_float(b["close"]),
                    "confirm": b["confirm"],
                }
                for b in bar_rows
            ]

            params: list[Any] = [run_id]
            strat_clause = ""
            if strategy:
                strat_clause = " AND i.strategy = ?"
                params.append(strategy)

            order_rows = db.execute(
                f"""
                SELECT
                    i.strategy,
                    i.slot AS intent_slot,
                    i.due,
                    i.side,
                    i.qty AS intent_qty,
                    i.status,
                    d.decision_at,
                    d.reason,
                    f.slot AS fill_slot,
                    f.qty AS fill_qty,
                    f.price AS fill_price,
                    f.fee AS fill_fee
                FROM intents i
                LEFT JOIN decisions d
                  ON d.run_id = i.run_id AND d.strategy = i.strategy AND d.slot = i.slot
                LEFT JOIN fills f
                  ON f.run_id = i.run_id AND f.strategy = i.strategy AND f.intent_slot = i.slot
                WHERE i.run_id = ? {strat_clause}
                ORDER BY i.slot ASC, i.strategy ASC
                """,
                params,
            ).fetchall()

            model_reason_map: dict[tuple[str, int], dict[str, Any]] = {}
            if "model_calls" in tables:
                mc_params: list[Any] = [run_id]
                mc_clause = ""
                if strategy:
                    mc_clause = " AND strategy = ?"
                    mc_params.append(strategy)
                for mc in db.execute(
                    f"""
                    SELECT strategy, slot, model, latency_ms, status, reason, confidence
                    FROM model_calls
                    WHERE run_id = ? {mc_clause}
                    """,
                    mc_params,
                ):
                    model_reason_map[(mc["strategy"], mc["slot"])] = dict(mc)

            markers: list[dict[str, Any]] = []
            for o in order_rows:
                oid = f"{o['strategy']}-{o['intent_slot']}"
                mc = model_reason_map.get((o["strategy"], o["intent_slot"]))
                # Intent marker at intent_slot
                markers.append(
                    {
                        "order_id": oid,
                        "kind": "intent",
                        "strategy": o["strategy"],
                        "time": int(o["intent_slot"]),
                        "side": o["side"],
                        "qty": o["intent_qty"],
                        "status": o["status"],
                        "reason": o["reason"],
                        "fill_price": o["fill_price"],
                        "fill_fee": o["fill_fee"],
                        "model_call": mc,
                    }
                )
                # Fill marker at fill_slot (execution bar open)
                if o["fill_slot"] is not None:
                    markers.append(
                        {
                            "order_id": oid,
                            "kind": "fill",
                            "strategy": o["strategy"],
                            "time": int(o["fill_slot"]),
                            "side": o["side"],
                            "qty": o["fill_qty"],
                            "price": o["fill_price"],
                            "price_num": _to_float(o["fill_price"]),
                            "fee": o["fill_fee"],
                            "status": o["status"],
                            "reason": o["reason"],
                            "intent_slot": int(o["intent_slot"]),
                            "model_call": mc,
                        }
                    )

            markers.sort(key=lambda m: (m["time"], 0 if m["kind"] == "intent" else 1, m["strategy"]))
            return {
                "run_id": run_id,
                "symbol": run_info["symbol"],
                "period_seconds": run_info["period_seconds"],
                "candles": candles,
                "markers": markers,
            }

    def get_run_orders(
        self, run_id: str, strategy: str | None = None, status: str | None = None, limit: int = 300
    ) -> dict[str, Any] | None:
        limit = max(1, min(int(limit), 2000))
        with closing(self._connect_ro()) as db:
            if not db.execute("SELECT 1 FROM runs WHERE run_id = ?", (run_id,)).fetchone():
                return None
            clauses = ["i.run_id = ?"]
            params: list[Any] = [run_id]
            if strategy:
                clauses.append("i.strategy = ?")
                params.append(strategy)
            if status:
                clauses.append("i.status = ?")
                params.append(status)
            params.append(limit)
            rows = db.execute(
                f"""
                SELECT
                    i.strategy,
                    i.slot AS intent_slot,
                    i.due,
                    i.side,
                    i.qty AS intent_qty,
                    i.status,
                    d.decision_at,
                    d.proposed,
                    d.action,
                    d.reason,
                    f.slot AS fill_slot,
                    f.qty AS fill_qty,
                    f.price AS fill_price,
                    f.fee AS fill_fee
                FROM intents i
                LEFT JOIN decisions d
                  ON d.run_id = i.run_id AND d.strategy = i.strategy AND d.slot = i.slot
                LEFT JOIN fills f
                  ON f.run_id = i.run_id AND f.strategy = i.strategy AND f.intent_slot = i.slot
                WHERE {' AND '.join(clauses)}
                ORDER BY i.slot DESC, i.strategy ASC
                LIMIT ?
                """,
                params,
            ).fetchall()
            items = []
            for r in rows:
                d = dict(r)
                d["order_id"] = f"{r['strategy']}-{r['intent_slot']}"
                items.append(d)
            return {"run_id": run_id, "items": items}

    def get_run_ledger(
        self, run_id: str, strategy: str | None = None, limit: int = 200, offset: int = 0
    ) -> dict[str, Any] | None:
        limit = max(1, min(int(limit), 1000))
        offset = max(0, int(offset))
        with closing(self._connect_ro()) as db:
            if not db.execute("SELECT 1 FROM runs WHERE run_id = ?", (run_id,)).fetchone():
                return None
            clauses = ["l.run_id = ?"]
            params: list[Any] = [run_id]
            if strategy:
                clauses.append("l.strategy = ?")
                params.append(strategy)
            total = db.execute(
                f"SELECT COUNT(*) FROM ledger l WHERE {' AND '.join(clauses)}", params
            ).fetchone()[0]
            rows = db.execute(
                f"""
                SELECT
                    l.strategy, l.slot, l.mark_at, l.cash, l.qty, l.fees, l.mark, l.equity,
                    d.proposed, d.action, d.reason
                FROM ledger l
                LEFT JOIN decisions d
                  ON d.run_id = l.run_id AND d.strategy = l.strategy AND d.slot = l.slot
                WHERE {' AND '.join(clauses)}
                ORDER BY l.slot DESC, l.strategy ASC
                LIMIT ? OFFSET ?
                """,
                [*params, limit, offset],
            ).fetchall()
            return {
                "run_id": run_id,
                "total": total,
                "limit": limit,
                "offset": offset,
                "items": [dict(r) for r in rows],
            }

    def get_run_events(self, run_id: str, limit: int = 200) -> dict[str, Any] | None:
        limit = max(1, min(int(limit), 1000))
        with closing(self._connect_ro()) as db:
            if not db.execute("SELECT 1 FROM runs WHERE run_id = ?", (run_id,)).fetchone():
                return None
            rows = db.execute(
                """
                SELECT id, run_id, strategy, slot, kind, detail
                FROM events
                WHERE run_id = ? OR run_id IS NULL
                ORDER BY id DESC
                LIMIT ?
                """,
                (run_id, limit),
            ).fetchall()
            return {"run_id": run_id, "items": [dict(r) for r in rows]}

    def get_run_model_calls(
        self, run_id: str, strategy: str | None = None, limit: int = 100
    ) -> dict[str, Any] | None:
        limit = max(1, min(int(limit), 500))
        with closing(self._connect_ro()) as db:
            if not db.execute("SELECT 1 FROM runs WHERE run_id = ?", (run_id,)).fetchone():
                return None
            tables = self._tables(db)
            if "model_calls" not in tables:
                return {"run_id": run_id, "available": False, "items": []}
            clauses = ["run_id = ?"]
            params: list[Any] = [run_id]
            if strategy:
                clauses.append("strategy = ?")
                params.append(strategy)
            params.append(limit)
            rows = db.execute(
                f"""
                SELECT id, run_id, strategy, slot, provider, model, prompt_hash,
                       latency_ms, status, parsed_action, confidence, reason, error, created_at
                FROM model_calls
                WHERE {' AND '.join(clauses)}
                ORDER BY id DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
            return {"run_id": run_id, "available": True, "items": [dict(r) for r in rows]}

    # --- Lightweight control mutations ---

    @staticmethod
    def _has_trigger(db: sqlite3.Connection, name: str) -> bool:
        return (
            db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='trigger' AND name=?", (name,)
            ).fetchone()
            is not None
        )

    def set_kill_switch(self, enabled: bool) -> dict[str, Any]:
        now = int(time.time())
        with closing(self._connect_rw()) as db:
            has_trigger = self._has_trigger(db, "global_control_audit")
            db.execute("BEGIN IMMEDIATE")
            try:
                prev = bool(db.execute("SELECT killed FROM controls WHERE id = 1").fetchone()[0])
                db.execute("UPDATE controls SET killed = ? WHERE id = 1", (int(bool(enabled)),))
                if not has_trigger and prev != bool(enabled):
                    db.execute(
                        "INSERT INTO events(run_id, strategy, slot, kind, detail) VALUES(?,?,?,?,?)",
                        (None, None, now, "KILL_ON" if enabled else "KILL_OFF", "DASHBOARD"),
                    )
                db.commit()
            except BaseException:
                db.rollback()
                raise
            val = bool(db.execute("SELECT killed FROM controls WHERE id = 1").fetchone()[0])
            return {"kill_switch": val, "updated_at": now}

    def set_strategy_enabled(self, run_id: str, strategy: str, enabled: bool) -> dict[str, Any]:
        now = int(time.time())
        with closing(self._connect_rw()) as db:
            db.execute(STRATEGY_CONTROLS_DDL)
            has_trigger = self._has_trigger(db, "strategy_control_audit")
            db.execute("BEGIN IMMEDIATE")
            try:
                exists = db.execute(
                    "SELECT 1 FROM strategies WHERE run_id = ? AND strategy = ?",
                    (run_id, strategy),
                ).fetchone()
                if not exists:
                    db.rollback()
                    raise KeyError(f"Unknown strategy {strategy!r} in run {run_id!r}")
                prev_row = db.execute(
                    "SELECT enabled FROM strategy_controls WHERE run_id = ? AND strategy = ?",
                    (run_id, strategy),
                ).fetchone()
                prev_enabled = bool(prev_row["enabled"]) if prev_row is not None else True
                db.execute(
                    """
                    INSERT INTO strategy_controls(run_id, strategy, enabled, updated_at, updated_by)
                    VALUES (?, ?, ?, ?, 'DASHBOARD')
                    ON CONFLICT(run_id, strategy) DO UPDATE SET
                        enabled = excluded.enabled,
                        updated_at = excluded.updated_at,
                        updated_by = 'DASHBOARD'
                    """,
                    (run_id, strategy, int(bool(enabled)), now),
                )
                if not has_trigger and prev_enabled != bool(enabled):
                    db.execute(
                        "INSERT INTO events(run_id, strategy, slot, kind, detail) VALUES(?,?,?,?,?)",
                        (
                            run_id,
                            strategy,
                            now,
                            "STRATEGY_RESUMED" if enabled else "STRATEGY_PAUSED",
                            "DASHBOARD",
                        ),
                    )
                db.commit()
            except BaseException:
                db.rollback()
                raise
            return {
                "run_id": run_id,
                "strategy": strategy,
                "enabled": bool(enabled),
                "updated_at": now,
            }
