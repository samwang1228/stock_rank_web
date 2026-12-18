"""Technical pattern and relative-strength (RS) scanning over stored OHLCV bars."""

from __future__ import annotations

import datetime as dt
import statistics
from collections.abc import Sequence

from services.chart_service import _ma
from stock_db import (
    BarRow,
    latest_trading_date,
    select_bars_for_last_n_trading_days,
    select_market_overview,
)

SIGNAL_OPTIONS: tuple[tuple[str, str], ...] = (
    ("all", "全部訊號（命中任一）"),
    ("high_90", "創90日新高"),
    ("high_60", "創60日新高／距高點3%內"),
    ("high_30", "創30日新高"),
    ("ma_bull", "均線多頭排列"),
    ("ma_squeeze_breakout", "均線糾結突破"),
    ("vol_bull_candle", "帶量長紅"),
    ("gap_up", "向上跳空缺口"),
    ("rs_strong", "強於大盤 (20日RS >= 5%)"),
)


def evaluate_stock_signals(
    bars: Sequence[BarRow],
    *,
    index_closes_by_date: dict[str, float] | None = None,
) -> dict[str, object] | None:
    """Evaluate technical pattern signals for one stock's chronological bars."""
    if not bars:
        return None

    latest = bars[-1]
    prev = bars[-2] if len(bars) >= 2 else None
    closes = [float(b.close) for b in bars]
    volumes = [int(b.volume) for b in bars]

    close = float(latest.close)
    open_p = float(latest.open)
    high = float(latest.high)
    low = float(latest.low)
    volume = int(latest.volume)

    chg_pct = (
        (close / float(prev.close) - 1.0) * 100.0
        if prev is not None and prev.close > 0
        else None
    )
    body_pct = (close / open_p - 1.0) * 100.0 if open_p > 0 else None

    prior_vols = volumes[:-1][-20:] if len(volumes) > 1 else []
    avg_vol_20 = statistics.mean(prior_vols) if prior_vols else None
    vol_ratio = (
        volume / avg_vol_20 if avg_vol_20 is not None and avg_vol_20 > 0 else None
    )

    # 1) 30 / 60 / 90-day highs (and within 3% of 60-day high)
    window_30 = bars[-30:]
    high_30 = max(float(b.high) for b in window_30)
    is_new_high_30 = len(window_30) >= 30 and high_30 > 0 and high >= high_30

    window_60 = bars[-60:]
    high_60 = max(float(b.high) for b in window_60)
    dist_high_60_pct = (
        (close / high_60 - 1.0) * 100.0 if high_60 > 0 else None
    )
    is_new_high_60 = len(window_60) >= 20 and high_60 > 0 and high >= high_60
    is_near_high_60 = (
        len(window_60) >= 20
        and dist_high_60_pct is not None
        and dist_high_60_pct >= -3.0
    )

    window_90 = bars[-90:]
    high_90 = max(float(b.high) for b in window_90)
    is_new_high_90 = len(window_90) >= 90 and high_90 > 0 and high >= high_90

    # 2) MA bullish alignment: Close > MA5 > MA10 > MA20 > MA60
    ma5 = _ma(closes, 5)
    ma10 = _ma(closes, 10)
    ma20 = _ma(closes, 20)
    ma60 = _ma(closes, 60)
    is_ma_bull = bool(
        ma5 is not None
        and ma10 is not None
        and ma20 is not None
        and ma60 is not None
        and close > ma5 > ma10 > ma20 > ma60
    )

    # 3) MA squeeze breakout (prev MA5/10/20 spread <= 3%, today breaks above with vol >= 1.2x)
    is_ma_squeeze_breakout = False
    squeeze_spread_pct: float | None = None
    if len(closes) >= 21 and prev is not None and ma5 and ma10 and ma20:
        p_closes = closes[:-1]
        p_ma5 = _ma(p_closes, 5)
        p_ma10 = _ma(p_closes, 10)
        p_ma20 = _ma(p_closes, 20)
        if p_ma5 and p_ma10 and p_ma20:
            p_mas = (p_ma5, p_ma10, p_ma20)
            p_min = min(p_mas)
            if p_min > 0:
                squeeze_spread_pct = (max(p_mas) - p_min) / p_min * 100.0
                if (
                    squeeze_spread_pct <= 3.0
                    and close > max(ma5, ma10, ma20)
                    and close > float(prev.close)
                    and (vol_ratio is None or vol_ratio >= 1.2)
                ):
                    is_ma_squeeze_breakout = True

    # 4) Volume bullish candle (chg >= 3%, real body >= 2%, vol >= 1.5x 20d avg)
    is_vol_bull_candle = bool(
        chg_pct is not None
        and body_pct is not None
        and vol_ratio is not None
        and chg_pct >= 3.0
        and body_pct >= 2.0
        and vol_ratio >= 1.5
    )

    # 5) Unfilled gap up (today low > prev high, gap >= 0.5%)
    gap_pct = (
        (low / float(prev.high) - 1.0) * 100.0
        if prev is not None and prev.high > 0
        else None
    )
    is_gap_up = bool(
        prev is not None
        and low > float(prev.high)
        and gap_pct is not None
        and gap_pct >= 0.5
    )

    # 6) 20-day Relative Strength vs TAIEX
    rs_20: float | None = None
    ret_20: float | None = None
    if len(bars) >= 21:
        base_bar = bars[-21]
        if base_bar.close > 0:
            ret_20 = (close / float(base_bar.close) - 1.0) * 100.0
            if index_closes_by_date:
                idx_now = index_closes_by_date.get(latest.date.isoformat())
                idx_prev = index_closes_by_date.get(base_bar.date.isoformat())
                if (
                    idx_now is not None
                    and idx_prev is not None
                    and idx_prev > 0
                ):
                    idx_ret_20 = (idx_now / idx_prev - 1.0) * 100.0
                    rs_20 = ret_20 - idx_ret_20

    is_rs_strong = bool(rs_20 is not None and rs_20 >= 5.0)

    tags: list[tuple[str, str]] = []
    flags: set[str] = set()

    if is_new_high_90:
        flags.add("high_90")
    if is_new_high_60 or is_near_high_60:
        flags.add("high_60")
    if is_new_high_30:
        flags.add("high_30")

    # Show only the highest new-high tier badge to avoid inflating signal_count
    if is_new_high_90:
        tags.append(("high_90", "創90日新高"))
    elif is_new_high_60:
        tags.append(("high_60", "創60日新高"))
    elif is_new_high_30:
        tags.append(("high_30", "創30日新高"))
    elif is_near_high_60:
        tags.append(("high_60", "距高點≤3%"))

    if is_ma_bull:
        tags.append(("ma_bull", "均線多頭"))
        flags.add("ma_bull")
    if is_ma_squeeze_breakout:
        tags.append(("ma_squeeze_breakout", "糾結突破"))
        flags.add("ma_squeeze_breakout")
    if is_vol_bull_candle:
        tags.append(("vol_bull_candle", "帶量長紅"))
        flags.add("vol_bull_candle")
    if is_gap_up:
        tags.append(("gap_up", "跳空缺口"))
        flags.add("gap_up")
    if is_rs_strong:
        tags.append(("rs_strong", "RS強勢"))
        flags.add("rs_strong")
    return {
        "close": close,
        "chg_pct": chg_pct,
        "volume_lots": volume / 1000.0,
        "vol_ratio": vol_ratio,
        "dist_high_60_pct": dist_high_60_pct,
        "ret_20": ret_20,
        "rs_20": rs_20,
        "squeeze_spread_pct": squeeze_spread_pct,
        "gap_pct": gap_pct,
        "flags": flags,
        "tags": tags,
        "signal_count": len(tags),
    }


def scan_technical_signals(
    conn,
    *,
    signal: str = "all",
    min_volume_lots: int = 500,
    limit: int = 200,
) -> tuple[list[dict[str, object]], dt.date | None, dict[str, int]]:
    """Scan all latest-day stocks and return those matching the requested signal."""
    asof = latest_trading_date(conn)
    counts: dict[str, int] = {key: 0 for key, _ in SIGNAL_OPTIONS if key != "all"}
    if asof is None:
        return [], None, counts

    allowed = {key for key, _ in SIGNAL_OPTIONS}
    signal_norm = signal if signal in allowed else "all"
    min_vol_shares = max(0, int(min_volume_lots)) * 1000

    grouped = select_bars_for_last_n_trading_days(conn, 101)
    index_closes = {
        str(row["date"]): float(row["index_close"])
        for row in select_market_overview(conn, limit=65)
        if row["index_close"] is not None
    }

    matched: list[dict[str, object]] = []
    for code, (name, bars) in grouped.items():
        if not bars or bars[-1].date != asof:
            continue
        if int(bars[-1].volume) < min_vol_shares:
            continue
        ev = evaluate_stock_signals(bars, index_closes_by_date=index_closes)
        if ev is None:
            continue
        flags: set[str] = ev["flags"]  # type: ignore[assignment]
        for key in flags:
            if key in counts:
                counts[key] += 1

        if signal_norm == "all":
            if not flags:
                continue
        elif signal_norm not in flags:
            continue

        matched.append({"code": code, "name": name, **ev})

    matched.sort(
        key=lambda r: (
            -int(r["signal_count"]),
            -(float(r["rs_20"]) if r["rs_20"] is not None else -9999.0),
            -(float(r["chg_pct"]) if r["chg_pct"] is not None else -9999.0),
            str(r["code"]),
        )
    )
    return matched[: max(1, int(limit))], asof, counts
