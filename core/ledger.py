"""Fee-inclusive spot accounts, valued on confirmed closes (R01 arithmetic)."""
from __future__ import annotations

from dataclasses import dataclass, fields
from decimal import Context, Decimal, localcontext
from typing import Mapping

# R01 uses 100 significant digits for ratios such as drawdown. Keep this local:
# changing process-level Decimal settings would affect strategies and callers.
ACCOUNT_CONTEXT = Context(prec=100)
ZERO = Decimal(0)


def _valid_amount(value: Decimal, *, positive: bool = False) -> None:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValueError("account values must be finite Decimal instances")
    if value < ZERO or (positive and value == ZERO):
        raise ValueError("invalid account amount")


@dataclass
class Account:
    initial_cash: Decimal
    cash: Decimal
    peak: Decimal
    equity: Decimal | None
    qty: Decimal = ZERO
    fees: Decimal = ZERO
    turnover: Decimal = ZERO
    cost_basis: Decimal = ZERO
    cycle_start_cash: Decimal | None = None
    mdd: Decimal = ZERO
    fills: int = 0
    round_trips: int = 0
    wins: int = 0
    missing_marks: int = 0

    @classmethod
    def open(cls, initial_cash: Decimal) -> Account:
        _valid_amount(initial_cash, positive=True)
        return cls(initial_cash, initial_cash, initial_cash, initial_cash)

    def fill(self, side: str, qty: Decimal, price: Decimal, fee_rate: Decimal) -> Decimal:
        """Book a validated execution. Invalid quantities or balances leave state intact."""
        _valid_amount(qty, positive=True)
        _valid_amount(price, positive=True)
        _valid_amount(fee_rate)
        if fee_rate >= 1:
            raise ValueError("fee rate must be less than one")

        with localcontext(ACCOUNT_CONTEXT):
            notional = qty * price
            fee = notional * fee_rate
            self.apply_fill(side, qty, price, fee)
            return fee

    def apply_fill(self, side: str, qty: Decimal, price: Decimal, fee: Decimal,
                   *, base_fee: bool = False) -> None:
        """Book an actual receipt. Positive fee means charge, negative means rebate."""
        _valid_amount(qty, positive=True)
        _valid_amount(price, positive=True)
        if not isinstance(fee, Decimal) or not fee.is_finite():
            raise ValueError("invalid execution fee")
        with localcontext(ACCOUNT_CONTEXT):
            notional = qty * price
            fee_quote = fee * price if base_fee else fee
            if abs(fee_quote) >= notional:
                raise ValueError("fee exceeds execution value")
            base_charge = fee if base_fee else ZERO
            quote_charge = ZERO if base_fee else fee
            if side == "BUY":
                debit = notional + quote_charge
                if debit > self.cash:
                    raise ValueError("insufficient cash including fee")
                if self.qty == ZERO:
                    self.cycle_start_cash = self.cash
                self.cash -= debit
                self.qty += qty - base_charge
                self.cost_basis += debit
            elif side == "SELL":
                consumed = qty + base_charge
                if consumed > self.qty:
                    raise ValueError("sale exceeds spot holdings")
                remaining = self.qty - consumed
                self.cost_basis = self.cost_basis * remaining / self.qty if remaining else ZERO
                self.cash += notional - quote_charge
                self.qty = remaining
                if not remaining:
                    self.round_trips += 1
                    self.wins += int(self.cash > self.cycle_start_cash)
                    self.cycle_start_cash = None
            else:
                raise ValueError("unexpected execution side")

            self.fees += fee_quote
            self.turnover += notional
            self.fills += 1
            self.equity = None

    def mark(self, close: Decimal | None) -> Decimal | None:
        if close is None:
            self.equity = None
            self.missing_marks += 1
            return None
        _valid_amount(close, positive=True)
        with localcontext(ACCOUNT_CONTEXT):
            self.equity = self.cash + self.qty * close
            self.peak = max(self.peak, self.equity)
            self.mdd = max(self.mdd, 1 - self.equity / self.peak)
        return self.equity

    def metrics(self) -> dict:
        with localcontext(ACCOUNT_CONTEXT):
            return {
                "cash": self.cash,
                "sol": self.qty,
                "qty": self.qty,
                "equity": self.equity,
                "fees": self.fees,
                "turnover": self.turnover,
                "pnl": None if self.equity is None else self.equity - self.initial_cash,
                "realized_pnl": self.cash + self.cost_basis - self.initial_cash,
                "net_pct": None if self.equity is None else (self.equity / self.initial_cash - 1) * 100,
                "mdd_pct": self.mdd * 100,
                "round_trips": self.round_trips,
                "wins": self.wins,
                "win_pct": self.wins * Decimal(100) / self.round_trips if self.round_trips else None,
                "fills": self.fills,
                "missing_marks": self.missing_marks,
            }

    def dump(self) -> dict:
        """SQLite JSON representation; financial fields keep their exact decimal text."""
        snapshot = vars(self).copy()
        return {k: str(v) if isinstance(v, Decimal) else v for k, v in snapshot.items()}

    @classmethod
    def restore(cls, snapshot: Mapping) -> Account:
        data = {}
        for field in fields(cls):
            key = field.name
            v = snapshot[key]
            if v is None and key in ("cycle_start_cash", "equity"):
                data[key] = None
            elif key in ("fills", "wins", "round_trips", "missing_marks"):
                if type(v) is not int or v < 0:
                    raise ValueError(f"invalid counter in snapshot: {key}")
                data[key] = v
            else:
                if not isinstance(v, str):
                    raise ValueError(f"expected decimal text in snapshot: {key}")
                data[key] = Decimal(v)
                if key == "fees":
                    if not data[key].is_finite():
                        raise ValueError("invalid cumulative net fee")
                else:
                    _valid_amount(data[key], positive=key in ("initial_cash", "peak"))
        a = cls(**data)
        if (a.cycle_start_cash is None) != (a.qty == ZERO):
            raise ValueError("inconsistent open round trip in snapshot")
        if a.wins > a.round_trips or a.mdd > 1:
            raise ValueError("invalid statistics in snapshot")
        return a
