"""One atomic bar transition. The decision path never receives the ending close."""
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from decimal import Decimal as D, localcontext
import json

from .ledger import Account
from .risk import RiskLimits, RiskState, update_risk, gate
from .store import encode, event, transaction
from .strategy import ALL_RULE_STRATEGIES, STRATEGIES
import re

STRATEGY_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
LLM_EXTRA_KEYS = {"type", "model", "system_prompt", "lookback"}

def decimal_string(value):
    if not isinstance(value,str):
        raise ValueError("financial settings require a decimal string")
    number=D(value)
    if not number.is_finite(): raise ValueError("non-finite decimal")
    return number

@dataclass(frozen=True)
class Policy:
    period: int
    initial: D
    fee: D
    slip: D
    fraction: D
    limits: RiskLimits
    sizing: dict = field(default_factory=dict)

    @classmethod
    def from_dict(cls,cfg):
        if type(cfg["period_seconds"]) is not int or cfg["period_seconds"] not in (900,3600,14400): raise ValueError("unsupported period")
        initial,fee,slip,fraction=(decimal_string(cfg[k]) for k in ("initial_cash","fee_rate","slippage_rate","buy_fraction"))
        if not (initial>0 and 0<=fee<1 and 0<=slip<1 and 0<fraction<=1): raise ValueError("invalid policy")
        limits=RiskLimits(**{k:decimal_string(v) for k,v in cfg["risk"].items()})
        sizing={}
        settings=cfg.get("strategies",{})
        if not isinstance(settings,dict):
            raise ValueError("strategy settings must be an object")
        for name, spec in settings.items():
            if not isinstance(spec, dict):
                raise ValueError("unknown strategy or invalid settings")
            is_llm = name == "llm_signal" or spec.get("type") == "llm"
            if name not in ALL_RULE_STRATEGIES and not (is_llm and STRATEGY_NAME_RE.fullmatch(name)):
                raise ValueError("unknown strategy or invalid settings")
            sizing_spec = {k: v for k, v in spec.items() if k not in LLM_EXTRA_KEYS} if is_llm else spec
            if not sizing_spec:
                continue
            mode=sizing_spec.get("sizing")
            if mode=="fixed_qty":
                if set(sizing_spec)!={"sizing","qty"}: raise ValueError("fixed qty requires only qty")
                value=decimal_string(sizing_spec["qty"])
                if value<=0: raise ValueError("fixed qty must be positive")
            elif mode=="fixed_quote":
                if set(sizing_spec)!={"sizing","amount"}: raise ValueError("fixed quote requires only amount")
                value=decimal_string(sizing_spec["amount"])
                if value<=0: raise ValueError("fixed quote amount must be positive")
            elif mode=="cash_fraction":
                if set(sizing_spec)-{"sizing","fraction"}: raise ValueError("unexpected cash fraction setting")
                value=decimal_string(sizing_spec.get("fraction",cfg["buy_fraction"]))
                if not 0<value<=1: raise ValueError("invalid strategy cash fraction")
            else:
                raise ValueError("unsupported sizing mode")
            sizing[name]=(mode,value)
        return cls(cfg["period_seconds"],initial,fee,slip,fraction,limits,sizing)

    def buy_qty(self,name,cash,price):
        # Old M1 frozen config snapshots have no per-strategy sizing section.
        mode,value=self.sizing.get(name,("cash_fraction",self.fraction) if name=="buy_hold" else ("fixed_qty",D(1)))
        if mode=="fixed_qty": return value
        budget=value if mode=="fixed_quote" else cash*value
        return budget/(price*(1+self.fee))

def day(t):
    return datetime.fromtimestamp(t,timezone.utc).date().isoformat()

def load_state(row,policy,t):
    if row is None:
        risk=RiskState(day=day(t),day_open=policy.initial,peak=policy.initial,last_equity=policy.initial)
        return Account.open(policy.initial),risk
    data=json.loads(row["risk_state"])
    for k in ("day_open","peak","last_equity"):
        data[k]=D(data[k])
    return Account.restore(json.loads(row["account_state"])),RiskState(**data)

def observe(db,key,state,equity,policy,day_key):
    updated=update_risk(state,day_key,equity,policy.limits)
    if updated.day_frozen and (not state.day_frozen or state.day!=updated.day):
        event(db,key,"CIRCUIT","DAILY_LOSS")
    if updated.drawdown_frozen and not state.drawdown_frozen:
        event(db,key,"CIRCUIT","MAX_DRAWDOWN")
    return updated

def settle_due(db,key,account,risk,policy,quote,history_ok,killed,blocked=None):
    run_id,name,t=key
    pending=db.execute("SELECT * FROM intents WHERE run_id=? AND strategy=? AND due=? AND status='PENDING'",key).fetchone()
    if pending is None: return None
    if blocked and not killed:
        event(db,key,"REJECTED",blocked)
        db.execute("UPDATE intents SET status='REJECTED' WHERE run_id=? AND strategy=? AND slot=?",
                   (run_id,name,pending["slot"]))
        return blocked
    side=pending["side"]
    price=quote*(1+policy.slip if side=="BUY" else 1-policy.slip) if quote is not None else D(0)
    result=gate(side,D(pending["qty"]),price,account.cash,account.qty,policy.fee,policy.limits,risk,
                killed=killed,data_ok=history_ok and quote is not None)
    if result.action=="HOLD":
        status="EXPIRED" if quote is None or not history_ok else "REJECTED"
        event(db,key,status,result.reason)
    else:
        fee=account.fill(side,result.quantity,price,policy.fee)
        db.execute("INSERT INTO fills VALUES(?,?,?,?,?,?,?,?)",
                   (*key,pending["slot"],side,str(result.quantity),str(price),str(fee)))
        status="FILLED"
    db.execute("UPDATE intents SET status=? WHERE run_id=? AND strategy=? AND slot=?",
               (status,run_id,name,pending["slot"]))
    return result.reason if result.action=="HOLD" else None

def decide(db,key,history,account,risk,policy,killed,end,failed_settlement,player,signal,observed_at):
    run_id,name,t=key
    requested=D(0)
    if history is None or failed_settlement:
        action,reason="HOLD",failed_settlement or "MISSING_DATA"
        event(db,key,"FAIL_SAFE",reason)
    elif end is not None and t==end-policy.period:
        action,reason="HOLD","LAST_SETTLEMENT_SLOT"
    elif end is not None and t==end-2*policy.period:
        action,reason=("SELL" if account.qty else "HOLD"),"SCHEDULED_WINDOW_EXIT"
    else:
        action,reason=signal if signal is not None else player.decide(history,account.qty)
        if action not in ("BUY","SELL","HOLD") or not isinstance(reason,str):
            action,reason="HOLD","INVALID_SIGNAL"
            event(db,key,"FAIL_SAFE",reason)
    proposed=action
    if action!="HOLD":
        price=history[-1].close
        if action=="SELL": requested=account.qty
        else: requested=policy.buy_qty(name,account.cash,price)
        result=gate(action,requested,price,account.cash,account.qty,policy.fee,policy.limits,risk,killed=killed)
        action,requested=result.action,result.quantity
        if action=="HOLD":
            reason=result.reason
            event(db,key,"RISK_HOLD",reason)
    db.execute("INSERT INTO decisions VALUES(?,?,?,?,?,?,?,?,?,?)",
               (*key,observed_at,history[0].t if history else None,t if history else None,len(history or ()),proposed,action,reason))
    if action!="HOLD":
        db.execute("INSERT INTO intents VALUES(?,?,?,?,?,?,'PENDING')",(*key,t+policy.period,action,str(requested)))

def process_open(db,run_id,t,histories,opening_quote,policy,*,strategies=None,signals=None,execution="shadow",observed_at=None):
    """Settle due orders and decide at the current open, before the next close exists."""
    with transaction(db), localcontext() as ctx:
        ctx.prec=100
        run=db.execute("SELECT start,end,execution_mode,period_seconds,run_mode FROM runs WHERE run_id=?",(run_id,)).fetchone()
        if (not run or policy.period!=run["period_seconds"] or t<run["start"] or (run["end"] is not None and t>=run["end"]) or
                (t-run["start"])%policy.period):
            raise ValueError("slot outside registered calendar")
        killed=bool(db.execute("SELECT killed FROM controls").fetchone()[0])
        configured=run["execution_mode"] if run["run_mode"]=="realtime" else "shadow"
        if execution != "shadow" or configured != execution:
            raise ValueError("execution conflicts with frozen run mode")
        players=STRATEGIES if strategies is None else strategies
        for name,player in players.items():
            key=run_id,name,t
            last=db.execute("SELECT * FROM ledger WHERE run_id=? AND strategy=? ORDER BY slot DESC LIMIT 1",key[:2]).fetchone()
            if last and last["slot"]>=t: continue
            pending=db.execute("SELECT slot FROM awaiting_marks WHERE run_id=? AND strategy=?",key[:2]).fetchone()
            if pending:
                if pending["slot"]==t: continue
                raise ValueError("finalize previous slot before starting another")
            expected=last["slot"]+policy.period if last else run["start"]
            if expected!=t: raise ValueError("persist missing slots before processing new observations")
            history=histories[name]
            if history is not None and (len(history)!=player.lookback or any(
                b.confirm!='1' or b.t!=t-(len(history)-i)*policy.period for i,b in enumerate(history))):
                history=None
            account,risk=load_state(last,policy,t)
            if opening_quote is not None:
                risk=observe(db,key,risk,account.cash+account.qty*opening_quote,policy,day(t))
            control=db.execute("SELECT enabled FROM strategy_controls WHERE run_id=? AND strategy=?",key[:2]).fetchone()
            paused=control is not None and not control["enabled"]
            blocked="STRATEGY_PAUSED" if paused else None
            rejection=settle_due(db,key,account,risk,policy,opening_quote,history is not None,killed,blocked)
            if opening_quote is None:
                if run["run_mode"]=="realtime" and execution=="shadow" and history is not None:
                    rejection=None  # no backfill of expired orders, allow a new closed-bar decision
                else:
                    rejection="MISSING_DATA"
            if blocked:
                rejection=blocked
            signal=signals.get(name) if signals is not None and name!="cash" else None
            decide(db,key,history,account,risk,policy,killed,run["end"],rejection,player,signal,t+1 if observed_at is None else observed_at)
            db.execute("INSERT INTO awaiting_marks VALUES(?,?,?,?,?)",
                       (*key,encode(account.dump()),encode(asdict(risk))))


def process_close(db,run_id,t,closing_mark,policy,*,strategies=None):
    """Finalize NAV when the bar closes. An unavailable close is explicitly None."""
    with transaction(db), localcontext() as ctx:
        ctx.prec=100
        realtime=db.execute("SELECT run_mode FROM runs WHERE run_id=?",(run_id,)).fetchone()["run_mode"]=="realtime"
        metrics={}
        for name in (STRATEGIES if strategies is None else strategies):
            key=run_id,name,t
            row=db.execute("SELECT * FROM awaiting_marks WHERE run_id=? AND strategy=? AND slot=?",key).fetchone()
            if not row:
                if db.execute("SELECT 1 FROM ledger WHERE run_id=? AND strategy=? AND slot=?",key).fetchone():
                    continue
                raise ValueError("slot not opened")
            account,risk=load_state(row,policy,t)
            equity=account.mark(closing_mark)
            if equity is not None:
                risk=observe(db,key,risk,equity,policy,day(t))
            else:
                event(db,key,"MISSING_MARK","unknown close")
            db.execute("INSERT INTO ledger VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                       (*key,t+policy.period,str(account.cash),str(account.qty),str(account.fees),
                        None if closing_mark is None else str(closing_mark),None if equity is None else str(equity),
                        encode(account.dump()),encode(asdict(risk))))
            db.execute("DELETE FROM awaiting_marks WHERE run_id=? AND strategy=? AND slot=?",key)
            if realtime: metrics[name]=account.metrics()
        if metrics:
            passive=metrics.get("buy_hold",{}).get("net_pct")
            for name,values in metrics.items():
                net=values["net_pct"]
                values["vs_hold_pp"]=net-passive if net is not None and passive is not None else None
                db.execute("INSERT OR REPLACE INTO metrics VALUES(?,?,?)",(run_id,name,encode(values)))
