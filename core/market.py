"""Confirmed-bar market inputs. Bar timestamps are UTC opening times in seconds."""
from __future__ import annotations

from collections.abc import Mapping
import csv
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path


@dataclass(frozen=True)
class Bar:
    t: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    confirm: str = "1"

    def __post_init__(self) -> None:
        if type(self.t) is not int:
            raise ValueError("bar timestamp must be an integer number of seconds")
        if self.confirm not in ("0", "1"):
            raise ValueError("unknown confirmation flag")
        for price in (self.open, self.high, self.low, self.close):
            if not isinstance(price, Decimal) or not price.is_finite() or price <= 0:
                raise ValueError("prices must be positive finite Decimal values")
        if not (self.low <= min(self.open, self.close) <= max(self.open, self.close) <= self.high):
            raise ValueError("inconsistent OHLC range")


def load_csv(path: Path, period: int = 3600) -> dict[int, Bar]:
    """Load R01-compatible OHLC. A missing slot remains missing, never interpolated."""
    if type(period) is not int or period <= 0:
        raise ValueError("period must be positive seconds")
    bars = {}
    previous = None
    with Path(path).open(encoding="utf-8-sig", newline="") as source:
        reader = csv.DictReader(source)
        prices = ["ts", "open", "high", "low", "close"]
        if reader.fieldnames not in (prices + ["confirm"], prices + ["volume", "confirm"]):
            raise ValueError("expected ts,open,high,low,close,confirm CSV header")
        for line, row in enumerate(reader, 2):
            try:
                if row.get(None) is not None or any(v is None for v in row.values()):
                    raise ValueError("invalid column count")
                if "volume" in row:
                    volume = Decimal(row["volume"])
                    if not volume.is_finite() or volume < 0:
                        raise ValueError("invalid volume")
                milliseconds = int(row["ts"])
                if milliseconds % (period * 1000):
                    raise ValueError("timestamp is not an aligned bar opening in milliseconds")
                ts = milliseconds // 1000
                if previous is not None and ts <= previous:
                    raise ValueError("timestamps must increase strictly")
                bars[ts] = Bar(ts, *(Decimal(row[k]) for k in ("open", "high", "low", "close")),
                               row["confirm"])
                previous = ts
            except (InvalidOperation, ValueError) as err:
                raise ValueError(f"{path}, line {line}: {err}") from err
    if not bars:
        raise ValueError(f"no candles in {path}")
    return bars


def visible_history(bars: Mapping[int, Bar], t: int, count: int,
                    period: int = 3600) -> tuple[Bar, ...] | None:
    """Return exactly the closed, consecutive observations available at decision time t."""
    if period <= 0 or t % period or count < 0:
        raise ValueError("invalid decision clock or lookback")
    history = []
    for opening in range(t - count * period, t, period):
        bar = bars.get(opening)
        if bar is None or bar.t != opening or bar.confirm != "1":
            return None
        history.append(bar)
    return tuple(history)
