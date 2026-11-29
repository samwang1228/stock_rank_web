"""Pure calculations for stock risk and market-condition indicators."""

from __future__ import annotations

import math
import statistics
from typing import Protocol, Sequence


class OHLCBar(Protocol):
    """Describe the price fields required for risk calculations."""

    high: float
    low: float
    close: float


def _max_drawdown(closes: Sequence[float]) -> float | None:
    """Return the largest peak-to-trough close decline as a negative ratio."""
    if not closes:
        return None

    peak = closes[0]
    largest_decline = 0.0
    for close in closes:
        peak = max(peak, close)
        if peak > 0:
            largest_decline = min(largest_decline, close / peak - 1.0)
    return largest_decline


def calculate_stock_risk(
    bars: Sequence[OHLCBar],
) -> dict[str, float | None]:
    """Calculate annualized volatility, Wilder ATR, and rolling drawdowns."""
    closes = [float(bar.close) for bar in bars]
    result: dict[str, float | None] = {
        "volatility_20d_pct": None,
        "atr_14": None,
        "atr_14_pct": None,
        "max_drawdown_20d_pct": None,
        "max_drawdown_60d_pct": None,
    }

    if len(closes) >= 21 and all(close > 0 for close in closes[-21:]):
        returns = [
            math.log(closes[index] / closes[index - 1])
            for index in range(len(closes) - 20, len(closes))
        ]
        result["volatility_20d_pct"] = (
            statistics.stdev(returns) * math.sqrt(252) * 100.0
        )

    true_ranges = [
        max(
            float(bar.high) - float(bar.low),
            abs(float(bar.high) - closes[index - 1]),
            abs(float(bar.low) - closes[index - 1]),
        )
        for index, bar in enumerate(bars)
        if index > 0
    ]
    if len(true_ranges) >= 14:
        atr = sum(true_ranges[:14]) / 14
        for true_range in true_ranges[14:]:
            atr = (atr * 13 + true_range) / 14
        result["atr_14"] = atr
        if closes[-1] > 0:
            result["atr_14_pct"] = atr / closes[-1] * 100.0

    if len(closes) >= 20:
        drawdown = _max_drawdown(closes[-20:])
        result["max_drawdown_20d_pct"] = (
            drawdown * 100.0 if drawdown is not None else None
        )
    if len(closes) >= 60:
        drawdown = _max_drawdown(closes[-60:])
        result["max_drawdown_60d_pct"] = (
            drawdown * 100.0 if drawdown is not None else None
        )

    return result
