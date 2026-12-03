"""Deterministic stand-in for an external model. Its audit row shares the decision transaction."""
from hashlib import sha256
import json


class FixtureSignal:
    name = "fixture_signal"
    lookback = 2

    def __init__(self, db, run_id, period):
        self.db = db
        self.run_id = run_id
        self.period = period

    def decide(self, history, quantity):
        slot = history[-1].t + self.period
        payload = json.dumps([str(bar.close) for bar in history], separators=(",", ":"))
        digest = sha256(payload.encode()).hexdigest()
        if slot // self.period % 11 == 0:
            status, action, reason = "FALLBACK_HOLD", "HOLD", "SYNTHETIC_TIMEOUT"
        elif history[-1].close > history[0].close and not quantity:
            status, action, reason = "OK", "BUY", "SYNTHETIC_UP"
        else:
            status, action, reason = "OK", "HOLD", "SYNTHETIC_WAIT"
        self.db.execute(
            """INSERT INTO model_calls(run_id,strategy,slot,provider,model,prompt_hash,
               latency_ms,status,parsed_action,reason,created_at,input_hash,input_json)
               VALUES(?,?,?,'offline-fixture','two-close-v1',?,0,?,?,?,?,?,?)""",
            (self.run_id,self.name,slot,digest,status,action,reason,slot+1,digest,payload),
        )
        return action, reason
