"""Pure spot risk checks used at both intent acceptance and execution."""
from dataclasses import dataclass, fields
from decimal import Decimal, DecimalException

D = Decimal
ZERO = D("0")
ONE = D("1")


def _finite(value: object) -> bool:
    return isinstance(value, Decimal) and value.is_finite()


@dataclass(frozen=True)
class RiskLimits:
    """Fraction limits use 0..1 units; notional limits are in quote currency."""

    max_order_value: Decimal = D("1000000")
    max_order_fraction: Decimal = ONE
    max_position_value: Decimal = D("1000000")
    max_day_loss: Decimal = D("0.25")
    max_drawdown: Decimal = D("0.50")
    min_qty: Decimal = D("0.01")
    qty_step: Decimal = D("0.000001")

    def __post_init__(self):
        for field in fields(self):
            value = getattr(self, field.name)
            if not _finite(value) or value <= ZERO:
                raise ValueError(f"{field.name} must be a positive finite Decimal")
        for field in ("max_order_fraction", "max_day_loss", "max_drawdown"):
            if getattr(self, field) > ONE:
                raise ValueError(f"{field} must be at most 1")


@dataclass(frozen=True)
class RiskState:
    day: str = ""
    day_open: Decimal = ZERO
    peak: Decimal = ZERO
    day_frozen: bool = False
    drawdown_frozen: bool = False
    last_equity: Decimal = ZERO


def update_risk(state: RiskState, day: str, equity: Decimal,
                limits: RiskLimits) -> RiskState:
    """On UTC rollover, carry the last valid valuation into the new day's base.

    Only call with a valid as-of valuation, in timestamp order. Set the first
    valuation to the funded opening balance before processing any trades.
    Daily freezes latch through UTC midnight; drawdown freezes latch for the run.
    """
    if not _finite(equity) or equity < ZERO:
        raise ValueError("risk valuation must be a finite, nonnegative Decimal")
    if not day or day < state.day:
        raise ValueError("UTC risk day must be nonempty and monotonic")
    if state.day == day:
        day_open = state.day_open
    elif state.day:
        day_open = state.last_equity
    else:
        day_open = equity
    peak = max(state.peak, equity)
    # Multiplication by the retained equity fraction avoids a division/rounding
    # boundary. Equality at the limit trips the circuit breaker.
    day_loss = day_open > ZERO and equity <= day_open * (ONE - limits.max_day_loss)
    drawdown = peak > ZERO and equity <= peak * (ONE - limits.max_drawdown)
    return RiskState(day=day, day_open=day_open, peak=peak, last_equity=equity,
                     day_frozen=day_loss or (day == state.day and state.day_frozen),
                     drawdown_frozen=drawdown or state.drawdown_frozen)


@dataclass(frozen=True)
class RiskResult:
    action: str
    quantity: Decimal
    reason: str


def _hold(reason: str) -> RiskResult:
    return RiskResult("HOLD", ZERO, reason)


def gate(side: str, requested: Decimal, price: Decimal, cash: Decimal,
         position: Decimal, fee_rate: Decimal, limits: RiskLimits,
         state: RiskState, *, killed: bool = False,
         data_ok: bool = True) -> RiskResult:
    """Check a proposed base quantity against current balances and as-of price.

    'price' includes any configured adverse execution slippage when this gate is
    used for a fill. Notional caps apply to risk-increasing buys; exits can reduce all exposure.
    Breakers and the position cap only restrict risk-increasing buys. A veto
    always returns zero units and a reason suitable for the per-slot audit.
    """
    if killed:
        return _hold("KILL_SWITCH")
    if not data_ok:
        return _hold("MISSING_DATA")
    if side == "HOLD":
        return _hold("STRATEGY_HOLD")
    if side not in ("BUY", "SELL"):
        return _hold("INVALID_INPUT")
    values = (requested, price, cash, position, fee_rate)
    if not all(_finite(value) for value in values):
        return _hold("INVALID_INPUT")
    if requested <= ZERO or price <= ZERO or cash < ZERO or position < ZERO or not ZERO <= fee_rate < ONE:
        return _hold("INVALID_INPUT")
    if side == "BUY" and state.drawdown_frozen:
        return _hold("MAX_DRAWDOWN")
    if side == "BUY" and state.day_frozen:
        return _hold("DAILY_LOSS")
    try:
        # Decimal // truncates towards zero; requested and step are positive.
        # This also handles non-power-of-ten steps such as 0.025.
        size = (requested // limits.qty_step) * limits.qty_step
        if size < limits.min_qty:
            return _hold("MIN_QTY")
        if side == "SELL" and size > position:
            return _hold("SHORT_FORBIDDEN")
        if side == "BUY":
            value = size * price
            if value > limits.max_order_value:
                return _hold("ORDER_VALUE")
            equity = cash + position * price
            if value > equity * limits.max_order_fraction:
                return _hold("ORDER_FRACTION")
            if (position + size) * price > limits.max_position_value:
                return _hold("POSITION_LIMIT")
            if value * (ONE + fee_rate) > cash:
                return _hold("INSUFFICIENT_CASH")
    except DecimalException:
        return _hold("INVALID_INPUT")
    return RiskResult(side, size, "PASS")
