"""Deterministic strategies. All calculations use exact Decimal on confirmed prefixes."""

from abc import ABC, abstractmethod
from decimal import Decimal

from .market import Bar

D = Decimal
ZERO = D(0)
ONE = D(1)
TWO = D(2)
HUNDRED = D(100)


class Strategy(ABC):
    name: str
    lookback: int

    @abstractmethod
    def decide(self, history: tuple[Bar, ...], quantity: Decimal) -> tuple[str, str]:
        """Propose an action and its reason; account mutations belong to the engine."""


class Cash(Strategy):
    name = "cash"
    lookback = 1

    def decide(self, history, quantity):
        return "HOLD", "CASH_POLICY"


class BuyHold(Strategy):
    name = "buy_hold"
    lookback = 1

    def decide(self, history, quantity):
        if quantity == 0:
            return "BUY", "PASSIVE_ENTRY"
        return "HOLD", "OWN_SOL"


class SmaCross(Strategy):
    name = "sma_cross"
    lookback = 51

    def decide(self, history, quantity):
        if len(history) != self.lookback:
            return "HOLD", "INSUFFICIENT_HISTORY"
        closes = tuple(bar.close for bar in history)
        # Cross-multiply the SMA20 and SMA50 to compare exactly without division.
        previous = 5 * sum(closes[-21:-1]) - 2 * sum(closes[:-1])
        current = 5 * sum(closes[-20:]) - 2 * sum(closes[1:])
        if previous <= 0 < current:
            return ("BUY" if quantity == 0 else "HOLD"), "CROSS_UP"
        if previous >= 0 > current:
            return ("SELL" if quantity > 0 else "HOLD"), "CROSS_DOWN"
        return "HOLD", "NO_CROSS"


class DonchianBreakout(Strategy):
    """Low-frequency channel trend follower: 48-bar breakout entry, 24-bar breakdown exit."""

    name = "donchian_breakout"
    lookback = 49

    def decide(self, history, quantity):
        if len(history) != self.lookback:
            return "HOLD", "INSUFFICIENT_HISTORY"
        last = history[-1]
        entry_high = max(b.high for b in history[:-1])
        exit_low = min(b.low for b in history[-25:-1])
        if quantity == 0:
            if last.close > entry_high:
                return "BUY", "DONCHIAN_48_BREAKOUT"
            return "HOLD", "NO_BREAKOUT"
        if last.close < exit_low:
            return "SELL", "DONCHIAN_24_EXIT"
        return "HOLD", "KEEP_TREND"


def _ema_series(values: tuple[Decimal, ...], span: int) -> tuple[Decimal, ...]:
    """Compute exact Decimal EMA seeded with the initial SMA of length `span`."""
    alpha = TWO / (D(span) + ONE)
    one_minus = ONE - alpha
    seed = sum(values[:span]) / D(span)
    out = [seed]
    for v in values[span:]:
        seed = v * alpha + seed * one_minus
        out.append(seed)
    return tuple(out)


class EmaTrend(Strategy):
    """EMA 12/48 trend filter with deadband to suppress 15m whipsaw noise."""

    name = "ema_trend"
    lookback = 60

    def decide(self, history, quantity):
        if len(history) != self.lookback:
            return "HOLD", "INSUFFICIENT_HISTORY"
        closes = tuple(b.close for b in history)
        fast = _ema_series(closes, 12)[-1]
        slow = _ema_series(closes, 48)[-1]
        last = history[-1]
        if quantity == 0:
            # Require 0.15% separation above slow EMA and close above fast EMA.
            if fast > slow * D("1.0015") and last.close > fast:
                return "BUY", "EMA12_48_TREND_UP"
            return "HOLD", "NO_UPTREND"
        if fast < slow or last.close < slow * D("0.998"):
            return "SELL", "EMA12_48_TREND_EXIT"
        return "HOLD", "KEEP_EMA_LONG"


class RsiReversion(Strategy):
    """RSI-14 extreme oversold mean reversion with bullish confirmation candle & stop."""

    name = "rsi_reversion"
    lookback = 29

    def decide(self, history, quantity):
        if len(history) != self.lookback:
            return "HOLD", "INSUFFICIENT_HISTORY"
        closes = tuple(b.close for b in history)
        deltas = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
        # Wilder smoothing over 14 periods seeded from first 14 deltas
        avg_gain = sum(d for d in deltas[:14] if d > ZERO) / D(14)
        avg_loss = sum(-d for d in deltas[:14] if d < ZERO) / D(14)
        for d in deltas[14:]:
            gain = d if d > ZERO else ZERO
            loss = -d if d < ZERO else ZERO
            avg_gain = (avg_gain * D(13) + gain) / D(14)
            avg_loss = (avg_loss * D(13) + loss) / D(14)
        if avg_loss == ZERO:
            rsi = HUNDRED if avg_gain > ZERO else D(50)
        else:
            rs = avg_gain / avg_loss
            rsi = HUNDRED - (HUNDRED / (ONE + rs))

        last = history[-1]
        prior_low = min(b.low for b in history[-15:-1])
        if quantity == 0:
            if rsi <= D("25") and last.close > last.open:
                return "BUY", "RSI14_OVERSOLD_BOUNCE"
            return "HOLD", "NO_OVERSOLD"
        if rsi >= D("60"):
            return "SELL", "RSI14_MEAN_REVERT_EXIT"
        if last.close < prior_low:
            return "SELL", "RSI14_STOP_BELOW_LOW"
        return "HOLD", "KEEP_REVERSION"


# M1 baseline trio preserved unchanged for exact R01 regression compatibility.
STRATEGIES = {strategy.name: strategy for strategy in (Cash(), BuyHold(), SmaCross())}

EXTRA_STRATEGIES = {
    strategy.name: strategy
    for strategy in (DonchianBreakout(), EmaTrend(), RsiReversion())
}

ALL_RULE_STRATEGIES = {**STRATEGIES, **EXTRA_STRATEGIES}
