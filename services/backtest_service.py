"""Local-first historical backtesting engine for signals and strategies."""

from __future__ import annotations

import datetime as dt
import statistics
import time
from collections import Counter
from collections.abc import Sequence

from stock_db import BarRow

BACKTEST_TARGETS: tuple[dict[str, str], ...] = (
    # Technical signals
    {"id": "sig_high_30", "group": "形態訊號", "label": "形態：創30日新高"},
    {
        "id": "sig_high_60",
        "group": "形態訊號",
        "label": "形態：創60日新高／距高點3%內",
    },
    {"id": "sig_ma_bull", "group": "形態訊號", "label": "形態：均線多頭排列"},
    {
        "id": "sig_ma_squeeze_breakout",
        "group": "形態訊號",
        "label": "形態：均線糾結突破",
    },
    {"id": "sig_vol_bull_candle", "group": "形態訊號", "label": "形態：帶量長紅"},
    {"id": "sig_gap_up", "group": "形態訊號", "label": "形態：向上跳空缺口"},
    {
        "id": "sig_rs_strong",
        "group": "形態訊號",
        "label": "形態：強於大盤 (20日RS >= 5%)",
    },
    # Chip / strategy rules
    {
        "id": "strat_chip_consolidation",
        "group": "籌碼策略",
        "label": "策略：籌碼沉澱・法人收貨（外資+投信連買3天＋近5日融資減）",
    },
    {
        "id": "strat_trust_3d",
        "group": "籌碼策略",
        "label": "策略：投信連買3天",
    },
    {
        "id": "strat_inst_vol_breakout",
        "group": "籌碼策略",
        "label": "策略：法人買超＋3日量增（外資+投信3日淨買＋量比>=1.5x）",
    },
    {
        "id": "strat_short_squeeze",
        "group": "籌碼策略",
        "label": "策略：高券資比強勢（券資比>=10%＋10日漲幅>=5%）",
    },
)

BACKTEST_TARGET_MAP: dict[str, dict[str, str]] = {
    item["id"]: item for item in BACKTEST_TARGETS
}

REGIME_LABELS: dict[str, str] = {
    "bullish": "多頭",
    "mixed": "混合",
    "weak": "弱勢",
    "unknown": "資料不足",
}

FIXED_HORIZONS: tuple[int, ...] = (5, 10, 20)
SL_TP_HORIZONS: tuple[int, ...] = (5, 10, 15, 20, 30)


def _build_regime_and_index_maps(
    conn,
) -> tuple[dict[str, float], dict[str, str]]:
    """Return index close and market regime keyed by ISO date string."""
    rows = conn.execute(
        "SELECT date, index_close FROM market_overview "
        "WHERE index_close IS NOT NULL ORDER BY date ASC"
    ).fetchall()
    index_closes: dict[str, float] = {}
    regimes: dict[str, str] = {}
    closes: list[float] = []
    prefix = [0.0]

    for row in rows:
        date_s = str(row["date"])
        close = float(row["index_close"])
        index_closes[date_s] = close
        closes.append(close)
        prefix.append(prefix[-1] + close)
        n = len(closes)
        if n >= 60:
            ma20 = (prefix[n] - prefix[n - 20]) / 20.0
            ma60 = (prefix[n] - prefix[n - 60]) / 60.0
            if close > ma20 > ma60:
                regimes[date_s] = "bullish"
            elif close < ma20 < ma60:
                regimes[date_s] = "weak"
            else:
                regimes[date_s] = "mixed"
        else:
            regimes[date_s] = "unknown"

    return index_closes, regimes


def compute_trade_return_pct(
    entry_price: float,
    exit_price: float,
    *,
    include_cost: bool = True,
    fee_discount: float = 0.6,
) -> float:
    """Calculate percentage return with optional Taiwan brokerage fee and tax."""
    if entry_price <= 0:
        return 0.0
    if include_cost:
        fee = 0.001425 * fee_discount
        tax = 0.003
        net_exit = exit_price * (1.0 - fee - tax)
        gross_entry = entry_price * (1.0 + fee)
        return (net_exit / gross_entry - 1.0) * 100.0
    return (exit_price / entry_price - 1.0) * 100.0


def _find_trigger_indices(
    bars: Sequence[BarRow],
    *,
    target: str,
    min_volume_lots: int = 500,
    index_closes_by_date: dict[str, float] | None = None,
    inst_by_date: dict[str, tuple[int, int]] | None = None,
    margin_by_date: dict[str, tuple[int, int, int]] | None = None,
) -> list[int]:
    """Find bar indices where a signal or strategy condition triggers.

    Uses prefix sums for O(1) moving-average and average-volume evaluation.
    """
    n = len(bars)
    if n == 0:
        return []

    min_vol_shares = max(0, int(min_volume_lots)) * 1000
    closes = [float(b.close) for b in bars]
    highs = [float(b.high) for b in bars]
    lows = [float(b.low) for b in bars]
    opens = [float(b.open) for b in bars]
    volumes = [int(b.volume) for b in bars]
    dates = [b.date.isoformat() for b in bars]

    close_ps = [0.0] * (n + 1)
    vol_ps = [0] * (n + 1)
    for i in range(n):
        close_ps[i + 1] = close_ps[i] + closes[i]
        vol_ps[i + 1] = vol_ps[i] + volumes[i]

    def _sma_at(idx: int, window: int) -> float | None:
        if idx + 1 < window:
            return None
        return (close_ps[idx + 1] - close_ps[idx + 1 - window]) / window

    triggers: list[int] = []
    for i in range(n):
        if volumes[i] < min_vol_shares:
            continue

        close = closes[i]
        high = highs[i]
        low = lows[i]
        open_p = opens[i]

        matched = False
        if target == "sig_high_30":
            if i >= 29:
                high_30 = max(highs[i - 29 : i + 1])
                matched = high_30 > 0 and high >= high_30
        elif target == "sig_high_60":
            if i >= 19:
                start = max(0, i - 59)
                high_60 = max(highs[start : i + 1])
                if high_60 > 0:
                    dist_pct = (close / high_60 - 1.0) * 100.0
                    matched = high >= high_60 or dist_pct >= -3.0
        elif target == "sig_ma_bull":
            if i >= 59:
                ma5 = _sma_at(i, 5)
                ma10 = _sma_at(i, 10)
                ma20 = _sma_at(i, 20)
                ma60 = _sma_at(i, 60)
                matched = bool(
                    ma5 is not None
                    and ma10 is not None
                    and ma20 is not None
                    and ma60 is not None
                    and close > ma5 > ma10 > ma20 > ma60
                )
        elif target == "sig_ma_squeeze_breakout":
            if i >= 20:
                p_ma5 = _sma_at(i - 1, 5)
                p_ma10 = _sma_at(i - 1, 10)
                p_ma20 = _sma_at(i - 1, 20)
                ma5 = _sma_at(i, 5)
                ma10 = _sma_at(i, 10)
                ma20 = _sma_at(i, 20)
                if p_ma5 and p_ma10 and p_ma20 and ma5 and ma10 and ma20:
                    p_min = min(p_ma5, p_ma10, p_ma20)
                    if p_min > 0:
                        spread_pct = (
                            (max(p_ma5, p_ma10, p_ma20) - p_min) / p_min * 100.0
                        )
                        v_start = max(0, i - 20)
                        avg_vol_20 = (vol_ps[i] - vol_ps[v_start]) / (i - v_start)
                        vol_ratio = (
                            volumes[i] / avg_vol_20 if avg_vol_20 > 0 else None
                        )
                        matched = bool(
                            spread_pct <= 3.0
                            and close > max(ma5, ma10, ma20)
                            and close > closes[i - 1]
                            and (vol_ratio is None or vol_ratio >= 1.2)
                        )
        elif target == "sig_vol_bull_candle":
            if i >= 1 and closes[i - 1] > 0 and open_p > 0:
                chg_pct = (close / closes[i - 1] - 1.0) * 100.0
                body_pct = (close / open_p - 1.0) * 100.0
                v_start = max(0, i - 20)
                avg_vol_20 = (vol_ps[i] - vol_ps[v_start]) / (i - v_start)
                if avg_vol_20 > 0:
                    vol_ratio = volumes[i] / avg_vol_20
                    matched = (
                        chg_pct >= 3.0 and body_pct >= 2.0 and vol_ratio >= 1.5
                    )
        elif target == "sig_gap_up":
            if i >= 1 and highs[i - 1] > 0:
                gap_pct = (low / highs[i - 1] - 1.0) * 100.0
                matched = low > highs[i - 1] and gap_pct >= 0.5
        elif target == "sig_rs_strong":
            if i >= 20 and index_closes_by_date and closes[i - 20] > 0:
                idx_now = index_closes_by_date.get(dates[i])
                idx_prev = index_closes_by_date.get(dates[i - 20])
                if idx_now is not None and idx_prev is not None and idx_prev > 0:
                    ret_20 = (close / closes[i - 20] - 1.0) * 100.0
                    idx_ret_20 = (idx_now / idx_prev - 1.0) * 100.0
                    matched = (ret_20 - idx_ret_20) >= 5.0
        elif target == "strat_chip_consolidation":
            if i >= 4 and inst_by_date and margin_by_date:
                inst_ok = True
                for j in range(i - 2, i + 1):
                    rec = inst_by_date.get(dates[j])
                    if rec is None or (rec[0] + rec[1]) <= 0:
                        inst_ok = False
                        break
                if inst_ok:
                    margin_sum = 0
                    margin_ok = True
                    for j in range(i - 4, i + 1):
                        mrec = margin_by_date.get(dates[j])
                        if mrec is None:
                            margin_ok = False
                            break
                        margin_sum += mrec[0]
                    matched = margin_ok and margin_sum < 0
        elif target == "strat_trust_3d":
            if i >= 2 and inst_by_date:
                trust_ok = True
                for j in range(i - 2, i + 1):
                    rec = inst_by_date.get(dates[j])
                    if rec is None or rec[1] <= 0:
                        trust_ok = False
                        break
                matched = trust_ok
        elif target == "strat_inst_vol_breakout":
            if i >= 5 and inst_by_date:
                inst_sum = 0
                inst_ok = True
                for j in range(i - 2, i + 1):
                    rec = inst_by_date.get(dates[j])
                    if rec is None:
                        inst_ok = False
                        break
                    inst_sum += rec[0] + rec[1]
                if inst_ok and inst_sum > 0:
                    recent_3d = vol_ps[i + 1] - vol_ps[i - 2]
                    prior_3d = vol_ps[i - 2] - vol_ps[i - 5]
                    if prior_3d > 0:
                        matched = (recent_3d / prior_3d) >= 1.5
        elif target == "strat_short_squeeze":
            if i >= 10 and margin_by_date and closes[i - 10] > 0:
                mrec = margin_by_date.get(dates[i])
                if mrec is not None and mrec[1] > 0:
                    ratio_pct = (mrec[2] / mrec[1]) * 100.0
                    ret_10 = (close / closes[i - 10] - 1.0) * 100.0
                    matched = ratio_pct >= 10.0 and ret_10 >= 5.0

        if matched:
            triggers.append(i)

    return triggers


def simulate_trades_for_stock(
    code: str,
    name: str,
    bars: Sequence[BarRow],
    trigger_indices: Sequence[int],
    *,
    mode: str = "fixed",
    hold_days: int = 10,
    stop_loss_pct: float | None = None,
    take_profit_pct: float | None = None,
    include_cost: bool = True,
    fee_discount: float = 0.6,
    skip_limit_up: bool = True,
    dedupe: bool = True,
    regime_by_date: dict[str, str] | None = None,
) -> tuple[list[dict[str, object]], int]:
    """Simulate trades entering at T+1 open under Mode A (fixed) or Mode B (SL/TP)."""
    trades: list[dict[str, object]] = []
    skipped_limit_up = 0
    n = len(bars)
    next_allowed_idx = 0

    sl_ratio = (
        (1.0 - stop_loss_pct / 100.0)
        if mode == "sl_tp" and stop_loss_pct is not None and stop_loss_pct > 0
        else None
    )
    tp_ratio = (
        (1.0 + take_profit_pct / 100.0)
        if mode == "sl_tp" and take_profit_pct is not None and take_profit_pct > 0
        else None
    )

    for i in trigger_indices:
        if dedupe and i < next_allowed_idx:
            continue
        entry_idx = i + 1
        end_idx = entry_idx + hold_days
        if end_idx >= n:
            break

        signal_bar = bars[i]
        entry_bar = bars[entry_idx]
        entry_price = float(entry_bar.open)
        if entry_price <= 0:
            continue

        if (
            skip_limit_up
            and float(entry_bar.open)
            == float(entry_bar.high)
            == float(entry_bar.low)
            and float(signal_bar.close) > 0
            and (entry_price / float(signal_bar.close) - 1.0) >= 0.095
        ):
            skipped_limit_up += 1
            continue

        if mode == "sl_tp":
            sl_price = entry_price * sl_ratio if sl_ratio is not None else None
            tp_price = entry_price * tp_ratio if tp_ratio is not None else None
            exit_idx = end_idx
            exit_price = float(bars[end_idx].close)
            exit_reason = f"到期({hold_days}日)"

            for k in range(entry_idx, end_idx + 1):
                bar_k = bars[k]
                if k == entry_idx:
                    if sl_price is not None and float(bar_k.low) <= sl_price:
                        exit_idx = k
                        exit_price = sl_price
                        exit_reason = "停損"
                        break
                    if tp_price is not None and float(bar_k.high) >= tp_price:
                        exit_idx = k
                        exit_price = tp_price
                        exit_reason = "停利"
                        break
                else:
                    if sl_price is not None and float(bar_k.open) <= sl_price:
                        exit_idx = k
                        exit_price = float(bar_k.open)
                        exit_reason = "停損(跳空)"
                        break
                    if sl_price is not None and float(bar_k.low) <= sl_price:
                        exit_idx = k
                        exit_price = sl_price
                        exit_reason = "停損"
                        break
                    if tp_price is not None and float(bar_k.open) >= tp_price:
                        exit_idx = k
                        exit_price = float(bar_k.open)
                        exit_reason = "停利(跳空)"
                        break
                    if tp_price is not None and float(bar_k.high) >= tp_price:
                        exit_idx = k
                        exit_price = tp_price
                        exit_reason = "停利"
                        break
        else:
            exit_idx = end_idx
            exit_price = float(bars[end_idx].close)
            exit_reason = f"到期({hold_days}日)"

        return_pct = compute_trade_return_pct(
            entry_price,
            exit_price,
            include_cost=include_cost,
            fee_discount=fee_discount,
        )
        mae_pct = min(
            0.0,
            min(
                (float(bars[j].low) / entry_price - 1.0) * 100.0
                for j in range(entry_idx, exit_idx + 1)
            ),
        )
        signal_date_s = signal_bar.date.isoformat()
        regime = (
            regime_by_date.get(signal_date_s, "unknown")
            if regime_by_date is not None
            else "unknown"
        )
        trades.append(
            {
                "code": code,
                "name": name,
                "signal_date": signal_date_s,
                "entry_date": entry_bar.date.isoformat(),
                "entry_price": entry_price,
                "exit_date": bars[exit_idx].date.isoformat(),
                "exit_price": exit_price,
                "hold_days": exit_idx - entry_idx,
                "exit_reason": exit_reason,
                "return_pct": return_pct,
                "mae_pct": mae_pct,
                "regime": regime,
                "regime_label": REGIME_LABELS.get(regime, "資料不足"),
            }
        )
        if dedupe:
            next_allowed_idx = exit_idx

    return trades, skipped_limit_up


def summarize_trades(trades: Sequence[dict[str, object]]) -> dict[str, object]:
    """Compute aggregate performance statistics over simulated trades."""
    if not trades:
        return {
            "count": 0,
            "win_rate": None,
            "avg_return": None,
            "median_return": None,
            "payoff_ratio": None,
            "max_gain": None,
            "max_loss": None,
            "avg_mae": None,
            "avg_hold_days": None,
            "exit_counts": {},
        }

    returns = [float(t["return_pct"]) for t in trades]
    maes = [float(t["mae_pct"]) for t in trades]
    holds = [int(t["hold_days"]) for t in trades]
    wins = [r for r in returns if r > 0]
    losses = [r for r in returns if r <= 0]

    payoff_ratio: float | None = None
    if wins and losses:
        avg_loss = statistics.mean(losses)
        if avg_loss < 0:
            payoff_ratio = statistics.mean(wins) / abs(avg_loss)

    exit_counts = dict(Counter(str(t["exit_reason"]) for t in trades))
    return {
        "count": len(trades),
        "win_rate": (len(wins) / len(trades)) * 100.0,
        "avg_return": statistics.mean(returns),
        "median_return": statistics.median(returns),
        "payoff_ratio": payoff_ratio,
        "max_gain": max(returns),
        "max_loss": min(returns),
        "avg_mae": statistics.mean(maes),
        "avg_hold_days": statistics.mean(holds),
        "exit_counts": exit_counts,
    }


def _load_all_bars(conn) -> tuple[dict[str, tuple[str, list[BarRow]]], list[str]]:
    """Preload all bars grouped chronologically by stock code."""
    rows = conn.execute(
        "SELECT date, code, name, open, high, low, close, volume "
        "FROM bars ORDER BY code ASC, date ASC"
    ).fetchall()
    grouped: dict[str, tuple[str, list[BarRow]]] = {}
    date_set: set[str] = set()
    for r in rows:
        date_s = str(r["date"])
        date_set.add(date_s)
        code = str(r["code"])
        name = str(r["name"])
        bar = BarRow(
            date=dt.date.fromisoformat(date_s),
            open=float(r["open"]),
            high=float(r["high"]),
            low=float(r["low"]),
            close=float(r["close"]),
            volume=int(r["volume"]),
        )
        if code not in grouped:
            grouped[code] = (name, [bar])
        else:
            prev_name, bar_list = grouped[code]
            bar_list.append(bar)
            if name and name != prev_name:
                grouped[code] = (name, bar_list)
    return grouped, sorted(date_set)


def _load_inst_map(conn) -> dict[str, dict[str, tuple[int, int]]]:
    """Preload (foreign_net, trust_net) keyed by code -> date."""
    rows = conn.execute(
        "SELECT date, code, foreign_net, trust_net FROM inst_trades"
    ).fetchall()
    out: dict[str, dict[str, tuple[int, int]]] = {}
    for r in rows:
        out.setdefault(str(r["code"]), {})[str(r["date"])] = (
            int(r["foreign_net"]),
            int(r["trust_net"]),
        )
    return out


def _load_margin_map(conn) -> dict[str, dict[str, tuple[int, int, int]]]:
    """Preload (financing_change, financing_balance, securities_balance) keyed by code -> date."""
    rows = conn.execute(
        "SELECT date, code, financing_change, financing_balance, securities_balance "
        "FROM stock_margin"
    ).fetchall()
    out: dict[str, dict[str, tuple[int, int, int]]] = {}
    for r in rows:
        out.setdefault(str(r["code"]), {})[str(r["date"])] = (
            int(r["financing_change"]),
            int(r["financing_balance"]),
            int(r["securities_balance"]),
        )
    return out


def run_backtest(
    conn,
    *,
    target: str,
    mode: str = "fixed",
    hold_days: int = 10,
    stop_loss_pct: float | None = None,
    take_profit_pct: float | None = None,
    min_volume_lots: int = 500,
    include_cost: bool = True,
    fee_discount: float = 0.6,
    skip_limit_up: bool = True,
    dedupe: bool = True,
    detail_limit: int = 200,
) -> dict[str, object]:
    """Run a historical backtest over stored SQLite data and return summaries."""
    t0 = time.perf_counter()
    if target not in BACKTEST_TARGET_MAP:
        raise ValueError(f"Unknown backtest target: {target}")

    mode_norm = "sl_tp" if mode == "sl_tp" else "fixed"
    if mode_norm == "fixed":
        eff_hold = hold_days if hold_days in FIXED_HORIZONS else 10
    else:
        eff_hold = hold_days if hold_days in SL_TP_HORIZONS else 20

    index_closes, regime_by_date = _build_regime_and_index_maps(conn)
    grouped_bars, all_dates = _load_all_bars(conn)

    inst_map: dict[str, dict[str, tuple[int, int]]] = {}
    margin_map: dict[str, dict[str, tuple[int, int, int]]] = {}
    if target in {
        "strat_chip_consolidation",
        "strat_trust_3d",
        "strat_inst_vol_breakout",
    }:
        inst_map = _load_inst_map(conn)
    if target in {"strat_chip_consolidation", "strat_short_squeeze"}:
        margin_map = _load_margin_map(conn)

    # Precompute triggers once per stock so Mode A (5/10/20d) reuses them cleanly.
    triggers_by_code: dict[str, tuple[str, list[BarRow], list[int]]] = {}
    for code, (name, bars) in grouped_bars.items():
        trig = _find_trigger_indices(
            bars,
            target=target,
            min_volume_lots=min_volume_lots,
            index_closes_by_date=index_closes,
            inst_by_date=inst_map.get(code),
            margin_by_date=margin_map.get(code),
        )
        if trig:
            triggers_by_code[code] = (name, bars, trig)

    horizon_summaries: list[dict[str, object]] = []
    selected_trades: list[dict[str, object]] = []
    selected_skipped = 0

    if mode_norm == "fixed":
        for horizon in FIXED_HORIZONS:
            h_trades: list[dict[str, object]] = []
            h_skipped = 0
            for code, (name, bars, trig) in triggers_by_code.items():
                t_list, sk = simulate_trades_for_stock(
                    code,
                    name,
                    bars,
                    trig,
                    mode="fixed",
                    hold_days=horizon,
                    include_cost=include_cost,
                    fee_discount=fee_discount,
                    skip_limit_up=skip_limit_up,
                    dedupe=dedupe,
                    regime_by_date=regime_by_date,
                )
                h_trades.extend(t_list)
                h_skipped += sk
            summary_h = summarize_trades(h_trades)
            horizon_summaries.append(
                {
                    "horizon": horizon,
                    "skipped_limit_up": h_skipped,
                    **summary_h,
                }
            )
            if horizon == eff_hold:
                selected_trades = h_trades
                selected_skipped = h_skipped
    else:
        for code, (name, bars, trig) in triggers_by_code.items():
            t_list, sk = simulate_trades_for_stock(
                code,
                name,
                bars,
                trig,
                mode="sl_tp",
                hold_days=eff_hold,
                stop_loss_pct=stop_loss_pct,
                take_profit_pct=take_profit_pct,
                include_cost=include_cost,
                fee_discount=fee_discount,
                skip_limit_up=skip_limit_up,
                dedupe=dedupe,
                regime_by_date=regime_by_date,
            )
            selected_trades.extend(t_list)
            selected_skipped += sk

    summary = summarize_trades(selected_trades)

    regime_rows: list[dict[str, object]] = []
    for reg_key in ("bullish", "mixed", "weak", "unknown"):
        reg_trades = [t for t in selected_trades if t["regime"] == reg_key]
        if not reg_trades and reg_key == "unknown":
            continue
        reg_summary = summarize_trades(reg_trades)
        regime_rows.append(
            {
                "regime": reg_key,
                "regime_label": REGIME_LABELS[reg_key],
                **reg_summary,
            }
        )

    selected_trades.sort(
        key=lambda t: (str(t["signal_date"]), float(t["return_pct"])),
        reverse=True,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    return {
        "target": target,
        "target_label": BACKTEST_TARGET_MAP[target]["label"],
        "mode": mode_norm,
        "hold_days": eff_hold,
        "date_start": all_dates[0] if all_dates else None,
        "date_end": all_dates[-1] if all_dates else None,
        "total_days": len(all_dates),
        "skipped_limit_up": selected_skipped,
        "elapsed_ms": elapsed_ms,
        "horizon_summaries": horizon_summaries,
        "summary": summary,
        "regime_rows": regime_rows,
        "total_trade_count": len(selected_trades),
        "trades": selected_trades[: max(1, int(detail_limit))],
    }
