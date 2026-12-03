"""SQLite schema and transaction boundary for the offline service."""
from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3



DDL = """
CREATE TABLE IF NOT EXISTS runs(
 run_id TEXT PRIMARY KEY, run_mode TEXT NOT NULL CHECK(run_mode IN ('replay','realtime')),
 source_sha TEXT NOT NULL, config TEXT NOT NULL, start INTEGER NOT NULL, end INTEGER,
 status TEXT NOT NULL CHECK(status IN ('RUNNING','COMPLETE')),
 execution_mode TEXT NOT NULL DEFAULT 'replay' CHECK(execution_mode IN ('replay','shadow')),
 symbol TEXT NOT NULL DEFAULT 'SOL-USDT',
 period_seconds INTEGER NOT NULL DEFAULT 3600,
 CHECK((run_mode='realtime' AND end IS NULL) OR (run_mode='replay' AND end IS NOT NULL AND start<end)));
CREATE TABLE IF NOT EXISTS bars(
 source_sha TEXT, slot INTEGER, open TEXT, high TEXT, low TEXT, close TEXT, confirm TEXT,
 PRIMARY KEY(source_sha,slot)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS strategies(
 run_id TEXT REFERENCES runs, strategy TEXT, config TEXT NOT NULL, PRIMARY KEY(run_id,strategy));
CREATE TABLE IF NOT EXISTS decisions(
 run_id TEXT, strategy TEXT, slot INTEGER, decision_at INTEGER NOT NULL,
 history_start INTEGER, history_end_exclusive INTEGER, history_count INTEGER NOT NULL,
 proposed TEXT, action TEXT NOT NULL, reason TEXT NOT NULL,
 PRIMARY KEY(run_id,strategy,slot), FOREIGN KEY(run_id,strategy) REFERENCES strategies);
CREATE TABLE IF NOT EXISTS intents(
 run_id TEXT, strategy TEXT, slot INTEGER, due INTEGER NOT NULL, side TEXT, qty TEXT,
 status TEXT NOT NULL, PRIMARY KEY(run_id,strategy,slot),
 FOREIGN KEY(run_id,strategy,slot) REFERENCES decisions);
CREATE UNIQUE INDEX IF NOT EXISTS due_slot ON intents(run_id,strategy,due);
CREATE TABLE IF NOT EXISTS fills(
 run_id TEXT, strategy TEXT, slot INTEGER, intent_slot INTEGER, side TEXT, qty TEXT, price TEXT, fee TEXT,
 PRIMARY KEY(run_id,strategy,slot),
 FOREIGN KEY(run_id,strategy,intent_slot) REFERENCES intents);
CREATE TABLE IF NOT EXISTS awaiting_marks(
 run_id TEXT, strategy TEXT, slot INTEGER, account_state TEXT NOT NULL, risk_state TEXT NOT NULL,
 PRIMARY KEY(run_id,strategy), FOREIGN KEY(run_id,strategy,slot) REFERENCES decisions);
CREATE TABLE IF NOT EXISTS ledger(
 run_id TEXT, strategy TEXT, slot INTEGER, mark_at INTEGER, cash TEXT NOT NULL, qty TEXT NOT NULL,
 fees TEXT NOT NULL, mark TEXT, equity TEXT, account_state TEXT NOT NULL, risk_state TEXT NOT NULL,
 PRIMARY KEY(run_id,strategy,slot), FOREIGN KEY(run_id,strategy,slot) REFERENCES decisions);
CREATE TABLE IF NOT EXISTS events(
 id INTEGER PRIMARY KEY, run_id TEXT REFERENCES runs, strategy TEXT, slot INTEGER, kind TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS controls(id INTEGER PRIMARY KEY CHECK(id=1), killed INTEGER NOT NULL CHECK(killed IN (0,1)));
INSERT OR IGNORE INTO controls VALUES(1,0);
CREATE TABLE IF NOT EXISTS strategy_controls (
 run_id TEXT NOT NULL, strategy TEXT NOT NULL,
 enabled INTEGER NOT NULL CHECK(enabled IN (0,1)) DEFAULT 1, updated_at INTEGER NOT NULL,
 updated_by TEXT NOT NULL DEFAULT 'SYSTEM', PRIMARY KEY(run_id,strategy),
 FOREIGN KEY(run_id,strategy) REFERENCES strategies(run_id,strategy));
CREATE TRIGGER IF NOT EXISTS control_on_strategy_insert AFTER INSERT ON strategies
BEGIN
 INSERT OR IGNORE INTO strategy_controls(run_id,strategy,updated_at)
 VALUES(NEW.run_id,NEW.strategy,CAST(strftime('%s','now') AS INTEGER));
END;
INSERT OR IGNORE INTO strategy_controls(run_id,strategy,updated_at)
 SELECT run_id,strategy,CAST(strftime('%s','now') AS INTEGER) FROM strategies;
CREATE TRIGGER IF NOT EXISTS strategy_control_audit AFTER UPDATE OF enabled ON strategy_controls
 WHEN OLD.enabled != NEW.enabled
BEGIN
 INSERT INTO events(run_id,strategy,slot,kind,detail) VALUES(
 NEW.run_id,NEW.strategy,NEW.updated_at,CASE WHEN NEW.enabled=0 THEN 'STRATEGY_PAUSED' ELSE 'STRATEGY_RESUMED' END,
 NEW.updated_by);
END;
CREATE TRIGGER IF NOT EXISTS global_control_audit AFTER UPDATE OF killed ON controls WHEN OLD.killed != NEW.killed
BEGIN
 INSERT INTO events(slot,kind,detail) VALUES(CAST(strftime('%s','now') AS INTEGER),
 CASE WHEN NEW.killed=1 THEN 'KILL_ON' ELSE 'KILL_OFF' END,'CONTROL');
END;
CREATE TABLE IF NOT EXISTS metrics(
 run_id TEXT, strategy TEXT, payload TEXT NOT NULL, PRIMARY KEY(run_id,strategy),
 FOREIGN KEY(run_id,strategy) REFERENCES strategies);
CREATE TABLE IF NOT EXISTS model_calls(
        id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL, strategy TEXT NOT NULL, slot INTEGER NOT NULL,
        provider TEXT NOT NULL, model TEXT NOT NULL, prompt_hash TEXT NOT NULL, latency_ms INTEGER NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('OK','TIMEOUT','HTTP_ERROR','PARSE_ERROR','FALLBACK_HOLD')),
        parsed_action TEXT, confidence TEXT, reason TEXT, raw_response TEXT, error TEXT, created_at INTEGER NOT NULL,
        input_hash TEXT NOT NULL, input_json TEXT NOT NULL, parsed_json TEXT,
        UNIQUE(run_id,strategy,slot), FOREIGN KEY(run_id,strategy) REFERENCES strategies(run_id,strategy));
CREATE TABLE IF NOT EXISTS service_heartbeat(
 id INTEGER PRIMARY KEY CHECK(id=1), pid INTEGER, run_id TEXT, execution_mode TEXT NOT NULL,
 status TEXT NOT NULL, last_sync_at INTEGER, last_bar_slot INTEGER, last_error TEXT, updated_at INTEGER NOT NULL);
"""

def encode(data):
    return json.dumps(data, sort_keys=True, separators=(",",":"), default=str, ensure_ascii=False)

def migrate_m1_runs(db):
    """SQLite cannot relax NOT NULL in place. Preserve keys and dependent rows."""
    def required():
        columns={r["name"]:r for r in db.execute("PRAGMA table_info(runs)")}
        return bool(columns and (columns["end"]["notnull"] or "execution_mode" not in columns))
    if not required():
        return
    db.execute("PRAGMA foreign_keys=OFF")
    try:
        with transaction(db):
            if required():
                create_runs=DDL.split(";",1)[0].replace("IF NOT EXISTS runs(", "runs_m2(")
                db.execute(create_runs)
                for r in db.execute("SELECT * FROM runs"):
                    cfg=json.loads(r["config"])
                    is_replay=r["run_mode"]=="replay"
                    db.execute("INSERT INTO runs_m2 VALUES(?,?,?,?,?,?,?,?,?,?)",
                               (r["run_id"],r["run_mode"],r["source_sha"],r["config"],r["start"],
                                r["end"] if is_replay else None,r["status"],
                                "replay" if is_replay else "shadow",cfg["symbol"],cfg["period_seconds"]))
                db.execute("DROP TABLE runs")
                db.execute("ALTER TABLE runs_m2 RENAME TO runs")
                if db.execute("PRAGMA foreign_key_check").fetchone():
                    raise ValueError("invalid foreign key during M1 runs migration")
    finally:
        db.execute("PRAGMA foreign_keys=ON")


def connect(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, isolation_level=None, timeout=30)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    if db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
        raise RuntimeError("WAL unavailable")
    migrate_m1_runs(db)
    db.executescript(DDL)
    return db

@contextmanager
def transaction(db):
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.commit()
    except BaseException:
        db.rollback()
        raise

def event(db, key, kind, detail):
    db.execute("INSERT INTO events(run_id,strategy,slot,kind,detail) VALUES(?,?,?,?,?)",
               (*key,kind,detail))

def set_kill(db, enabled, now):
    with transaction(db):
        db.execute("UPDATE controls SET killed=? WHERE id=1",(int(enabled),))

