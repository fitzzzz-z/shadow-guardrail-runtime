"""Offline source driver. Never passes an unclosed bar to a strategy."""
import json
from datetime import date, datetime, time, timezone
from decimal import localcontext
from hashlib import sha256
from pathlib import Path

from .engine import Policy, process_close, process_open
from .ledger import Account
from .market import load_csv, visible_history
from .store import encode, transaction
from .strategy import ALL_RULE_STRATEGIES, STRATEGIES

from .fixture_signal import FixtureSignal

def _replay_players(cfg, db, run_id):
    configured = cfg.get("strategies")
    if not configured:
        return STRATEGIES
    selected = {}
    for name, spec in configured.items():
        if name == FixtureSignal.name:
            selected[name] = FixtureSignal(db, run_id, cfg["period_seconds"])
            continue
        if name not in ALL_RULE_STRATEGIES:
            raise ValueError(f"replay supports deterministic rule strategies only: {name}")
        selected[name] = ALL_RULE_STRATEGIES[name]
    return selected or STRATEGIES

def midnight(text):
    return int(datetime.combine(date.fromisoformat(text),time.min,timezone.utc).timestamp())

def register(db,run_id,source_sha,cfg,start,end,bars):
    if cfg.get("execution_mode") != "shadow" or cfg.get("live_enabled") is not False:
        raise ValueError("public runtime requires shadow mode and live_enabled=false")
    policy=Policy.from_dict(cfg)
    players=_replay_players(cfg,db,run_id)
    if end-start<3*policy.period or start%policy.period or end%policy.period:
        raise ValueError("window requires at least three aligned slots")
    identity=(source_sha,encode(cfg),start,end)
    with transaction(db):
        prior=db.execute("SELECT source_sha,config,start,end FROM runs WHERE run_id=?",(run_id,)).fetchone()
        if prior:
            if tuple(prior)!=identity: raise ValueError("existing run has different inputs; select a new run ID")
            return
        db.execute("INSERT INTO runs(run_id,run_mode,source_sha,config,start,end,status,symbol,period_seconds) VALUES(?,'replay',?,?,?,?,'RUNNING',?,?)",(run_id,*identity,cfg['symbol'],policy.period))
        db.executemany("INSERT OR IGNORE INTO bars VALUES(?,?,?,?,?,?,?)",
                       ((source_sha,b.t,str(b.open),str(b.high),str(b.low),str(b.close),b.confirm) for b in bars.values()))
        for name,player in players.items():
            db.execute("INSERT INTO strategies VALUES(?,?,?)",
                       (run_id,name,encode({"name":name,"version":cfg["version"],"lookback":player.lookback})))

def finalize(db,run_id,policy,end,players=None):
    players = STRATEGIES if players is None else players
    with transaction(db), localcontext() as ctx:
        ctx.prec=100
        if db.execute("SELECT 1 FROM awaiting_marks WHERE run_id=?",(run_id,)).fetchone():
            raise ValueError("unmarked slots")
        results={}
        for name in players:
            row=db.execute("SELECT account_state FROM ledger WHERE run_id=? AND strategy=? AND slot=?",
                           (run_id,name,end-policy.period)).fetchone()
            if not row: raise ValueError("incomplete window")
            results[name]=Account.restore(json.loads(row["account_state"])).metrics()
        passive=results.get("buy_hold",{}).get("net_pct")
        for name,metrics in results.items():
            net=metrics["net_pct"]
            metrics["vs_hold_pp"]=net-passive if passive is not None and net is not None else None
            db.execute("INSERT OR REPLACE INTO metrics VALUES(?,?,?)",(run_id,name,encode(metrics)))
        db.execute("UPDATE runs SET status='COMPLETE' WHERE run_id=?",(run_id,))
    return results

def replay(db,csv_path,cfg,window,run_id):
    if cfg.get("execution_mode") != "shadow" or cfg.get("live_enabled") is not False:
        raise ValueError("public runtime requires shadow mode and live_enabled=false")
    policy=Policy.from_dict(cfg)
    players=_replay_players(cfg,db,run_id)
    start,end=map(midnight,cfg["windows"][window])
    path=Path(csv_path)
    source_sha=sha256(path.read_bytes()).hexdigest()
    bars=load_csv(path,policy.period)
    if sha256(path.read_bytes()).hexdigest()!=source_sha:
        raise ValueError("CSV changed during import")
    register(db,run_id,source_sha,cfg,start,end,bars)
    status=db.execute("SELECT status FROM runs WHERE run_id=?",(run_id,)).fetchone()[0]
    if status=="COMPLETE":
        return {r["strategy"]:json.loads(r["payload"]) for r in db.execute("SELECT * FROM metrics WHERE run_id=?",(run_id,))}
    last=db.execute("SELECT MAX(slot) FROM ledger WHERE run_id=?",(run_id,)).fetchone()[0]
    for t in range(start if last is None else last+policy.period,end,policy.period):
        history={name:visible_history(bars,t,player.lookback,policy.period) for name,player in players.items()}
        bar=bars.get(t)
        confirmed=bar is not None and bar.confirm=="1"
        # OHLC archive: only the opening field of a valid execution candle is
        # made available to the execution step. Its close arrives separately.
        process_open(db,run_id,t,history,bar.open if confirmed else None,policy,strategies=players)
        process_close(db,run_id,t,bar.close if confirmed else None,policy,strategies=players)
    return finalize(db,run_id,policy,end,players=players)
