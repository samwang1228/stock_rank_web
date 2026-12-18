"""Pure technical indicator calculations for K-line charts."""

from __future__ import annotations

import statistics
from typing import Sequence


def _ema(values: Sequence[float | None], period: int) -> list[float | None]:
    """Calculate an SMA-seeded exponential moving average over optional values."""
    if period <= 0:
        raise ValueError("period must be positive")

    n = len(values)
    out: list[float | None] = [None] * n
    multiplier = 2.0 / (period + 1)

    # Find the first contiguous run of `period` non-None values for the SMA seed.
    run: list[float] = []
    ema_val: float | None = None
    for i, val in enumerate(values):
        if val is None:
            if ema_val is None:
                run.clear()
            continue
        fval = float(val)
        if ema_val is None:
            run.append(fval)
            if len(run) == period:
                ema_val = sum(run) / period
                out[i] = ema_val
        else:
            ema_val = (fval - ema_val) * multiplier + ema_val
            out[i] = ema_val
    return out


def calculate_bollinger_bands(
    closes: Sequence[float],
    *,
    period: int = 20,
    num_std: float = 2.0,
) -> dict[str, list[float | None]]:
    """Calculate middle SMA and upper/lower Bollinger Bands."""
    n = len(closes)
    mid: list[float | None] = [None] * n
    upper: list[float | None] = [None] * n
    lower: list[float | None] = [None] * n
    if period <= 0 or n < period:
        return {"mid": mid, "upper": upper, "lower": lower}

    for i in range(period - 1, n):
        window = [float(x) for x in closes[i - period + 1 : i + 1]]
        mean = sum(window) / period
        std = statistics.pstdev(window) if period > 1 else 0.0
        mid[i] = mean
        upper[i] = mean + num_std * std
        lower[i] = mean - num_std * std
    return {"mid": mid, "upper": upper, "lower": lower}


def calculate_macd(
    closes: Sequence[float],
    *,
    fast: int = 12,
    slow: int = 26,
    signal: int = 9,
) -> dict[str, list[float | None]]:
    """Calculate MACD DIF, DEA (signal), and histogram (OSC = DIF - DEA)."""
    ema_fast = _ema(closes, fast)
    ema_slow = _ema(closes, slow)
    dif: list[float | None] = [
        (f - s) if (f is not None and s is not None) else None
        for f, s in zip(ema_fast, ema_slow, strict=True)
    ]
    dea = _ema(dif, signal)
    hist: list[float | None] = [
        (d - s) if (d is not None and s is not None) else None
        for d, s in zip(dif, dea, strict=True)
    ]
    return {"dif": dif, "dea": dea, "hist": hist}


def calculate_kd(
    highs: Sequence[float],
    lows: Sequence[float],
    closes: Sequence[float],
    *,
    period: int = 9,
) -> dict[str, list[float | None]]:
    """Calculate Taiwan-standard 9-day KD (seeded at K=50, D=50, 1/3 smoothing)."""
    n = len(closes)
    k_vals: list[float | None] = [None] * n
    d_vals: list[float | None] = [None] * n
    if period <= 0 or n < period:
        return {"k": k_vals, "d": d_vals}

    k_prev = 50.0
    d_prev = 50.0
    for i in range(period - 1, n):
        hi = max(float(x) for x in highs[i - period + 1 : i + 1])
        lo = min(float(x) for x in lows[i - period + 1 : i + 1])
        c = float(closes[i])
        rsv = 50.0 if hi == lo else (c - lo) / (hi - lo) * 100.0
        k_cur = (2.0 / 3.0) * k_prev + (1.0 / 3.0) * rsv
        d_cur = (2.0 / 3.0) * d_prev + (1.0 / 3.0) * k_cur
        k_vals[i] = k_cur
        d_vals[i] = d_cur
        k_prev = k_cur
        d_prev = d_cur
    return {"k": k_vals, "d": d_vals}


def calculate_rsi(
    closes: Sequence[float],
    *,
    period: int = 14,
) -> list[float | None]:
    """Calculate Wilder's Relative Strength Index (RSI)."""
    n = len(closes)
    out: list[float | None] = [None] * n
    if period <= 0 or n <= period:
        return out

    gains: list[float] = []
    losses: list[float] = []
    for i in range(1, n):
        diff = float(closes[i]) - float(closes[i - 1])
        gains.append(max(diff, 0.0))
        losses.append(max(-diff, 0.0))

    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    out[period] = (
        100.0 if avg_loss == 0.0 else 100.0 - 100.0 / (1.0 + avg_gain / avg_loss)
    )

    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
        out[i + 1] = (
            100.0
            if avg_loss == 0.0
            else 100.0 - 100.0 / (1.0 + avg_gain / avg_loss)
        )
    return out
