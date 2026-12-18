"""Market regime, industry rotation, margin summary, and ranking computations."""

from __future__ import annotations

import datetime as dt
import statistics
from collections.abc import Mapping
from dataclasses import dataclass

from data.tw_sector_map import TW_SECTOR_MAP
from services.chart_service import _ma
from stock_db import (
    list_trading_dates,
    select_close_volume_for_dates,
    select_closes_for_dates,
    select_market_overview,
)


@dataclass(frozen=True)
class ReturnRow:
    """Store a stock's closing price and returns over multiple periods."""

    code: str
    name: str
    close: float
    returns: dict[int, float | None]


def _percentile_ranks(
    values: dict[str, float | None],
) -> dict[str, float | None]:
    """Rank valid values from 0 to 100, assigning average ranks to ties."""
    valid_values = [value for value in values.values() if value is not None]
    scores: dict[str, float | None] = {key: None for key in values}
    if not valid_values:
        return scores

    denominator = max(len(valid_values) - 1, 1)
    for key, value in values.items():
        if value is None:
            continue
        lower_count = sum(candidate < value for candidate in valid_values)
        tie_count = sum(candidate == value for candidate in valid_values)
        scores[key] = (
            (lower_count + (tie_count - 1) / 2) / denominator * 100.0
            if len(valid_values) > 1
            else 50.0
        )
    return scores


def _numeric_metric(
    row: dict[str, object], field: str, window: int | None = None
) -> float | None:
    """Return a numeric summary metric, or None when its data is incomplete."""
    value = row.get(field)
    if window is not None:
        if not isinstance(value, Mapping):
            return None
        value = value.get(window)
    return float(value) if isinstance(value, (int, float)) else None


def _add_rotation_scores(rows: list[dict[str, object]]) -> None:
    """Add transparent relative-percentile components and weighted scores."""
    windows = (7, 30)
    eligible_sectors = {
        str(row["sector"])
        for row in rows
        if all(
            _numeric_metric(row, "relative_returns", window) is not None
            and _numeric_metric(row, "up_ratios", window) is not None
            for window in windows
        )
        and _numeric_metric(row, "turnover_heat") is not None
    }

    def metric_values(
        field: str, window: int | None = None
    ) -> dict[str, float | None]:
        return {
            str(row["sector"]): (
                _numeric_metric(row, field, window)
                if str(row["sector"]) in eligible_sectors
                else None
            )
            for row in rows
        }

    momentum_ranks = {
        window: _percentile_ranks(metric_values("relative_returns", window))
        for window in windows
    }
    participation_ranks = {
        window: _percentile_ranks(metric_values("up_ratios", window))
        for window in windows
    }
    turnover_ranks = _percentile_ranks(metric_values("turnover_heat"))

    for row in rows:
        sector = str(row["sector"])
        momentum_parts = [momentum_ranks[w][sector] for w in windows]
        participation_parts = [participation_ranks[w][sector] for w in windows]
        momentum_score = (
            statistics.mean(momentum_parts)  # type: ignore[arg-type]
            if all(score is not None for score in momentum_parts)
            else None
        )
        participation_score = (
            statistics.mean(participation_parts)  # type: ignore[arg-type]
            if all(score is not None for score in participation_parts)
            else None
        )
        turnover_score = turnover_ranks[sector]
        row["momentum_score"] = momentum_score
        row["participation_score"] = participation_score
        row["turnover_score"] = turnover_score
        row["rotation_score"] = (
            0.4 * momentum_score
            + 0.35 * participation_score
            + 0.25 * turnover_score
            if momentum_score is not None
            and participation_score is not None
            and turnover_score is not None
            else None
        )


def _build_industry_data(
    conn,
) -> tuple[
    list[dict[str, object]], dict[str, list[dict[str, object]]], dt.date | None
]:
    """Aggregate sector turnover, returns, breadth, and index-relative returns."""
    dates = list_trading_dates(conn, limit=61, desc=True)
    if not dates:
        return [], {}, None

    latest = dates[0]
    previous = dates[1] if len(dates) > 1 else None
    used_dates = list(reversed(dates))
    raw = select_close_volume_for_dates(conn, used_dates)
    by_code_date: dict[str, dict[str, tuple[float, int, str]]] = {}
    for row in raw:
        code = str(row["code"])
        by_code_date.setdefault(code, {})[str(row["date"])] = (
            float(row["close"]),
            int(row["volume"]),
            str(row["name"]),
        )

    latest_s = latest.isoformat()
    previous_s = previous.isoformat() if previous else None
    windows = (1, 3, 7, 14, 30, 60)
    summary_windows = (1, 7, 30)
    past_by_window = {
        window: dates[window].isoformat()
        for window in windows
        if len(dates) > window
    }
    index_closes_by_date = {
        str(row["date"]): float(row["index_close"])
        for row in select_market_overview(conn, limit=61)
    }
    index_returns = {}
    for window in summary_windows:
        past_date = past_by_window.get(window)
        current_index = index_closes_by_date.get(latest_s)
        past_index = index_closes_by_date.get(past_date or "")
        index_returns[window] = (
            (current_index / past_index - 1.0) * 100.0
            if current_index is not None
            and past_index is not None
            and past_index != 0
            else None
        )

    summary_rows: list[dict[str, object]] = []
    detail_rows: dict[str, list[dict[str, object]]] = {}

    for sector, definition in TW_SECTOR_MAP.items():
        stocks = definition["stocks"]
        sector_value_by_date = {date.isoformat(): 0.0 for date in used_dates}
        details: list[dict[str, object]] = []
        returns_by_window: dict[int, list[float]] = {
            w: [] for w in summary_windows
        }
        for code, configured_name in stocks.items():
            history = by_code_date.get(code, {})
            current = history.get(latest_s)
            if not current:
                continue
            close, _volume, db_name = current
            for date_s, (day_close, day_volume, _) in history.items():
                if date_s in sector_value_by_date:
                    sector_value_by_date[date_s] += day_close * day_volume

            returns: dict[str, float | None] = {}
            for window in windows:
                past = history.get(past_by_window.get(window, ""))
                returns[str(window)] = (
                    (close / past[0] - 1.0) * 100.0
                    if past and past[0] != 0
                    else None
                )
                window_return = returns[str(window)]
                if window in returns_by_window and window_return is not None:
                    returns_by_window[window].append(window_return)
            details.append(
                {
                    "code": code,
                    "name": db_name or configured_name,
                    "returns": returns,
                }
            )

        median_returns = {
            w: (statistics.median(vals) if vals else None)
            for w, vals in returns_by_window.items()
        }
        up_counts = {
            w: {"up": sum(v > 0 for v in vals), "total": len(vals)}
            for w, vals in returns_by_window.items()
        }
        up_ratios = {
            w: (c["up"] / c["total"] * 100.0 if c["total"] else None)
            for w, c in up_counts.items()
        }
        relative_returns = {
            w: (
                median_returns[w] - index_returns[w]  # type: ignore[operator]
                if median_returns[w] is not None and index_returns[w] is not None
                else None
            )
            for w in summary_windows
        }

        latest_value = sector_value_by_date[latest_s]
        volume_changes = {
            w: (
                (latest_value - sector_value_by_date[dates[w].isoformat()])
                / sector_value_by_date[dates[w].isoformat()]
                if len(dates) > w and sector_value_by_date[dates[w].isoformat()] > 0
                else None
            )
            for w in (3, 7, 14, 30)
        }
        prior_dates = used_dates[-21:-1]
        prior_avg = (
            statistics.mean(
                sector_value_by_date[d.isoformat()] for d in prior_dates
            )
            if len(prior_dates) == 20
            else None
        )
        summary_rows.append(
            {
                "sector": sector,
                "description": definition["description"],
                "stock_count": len(stocks),
                "available_count": len(details),
                "volume_change": (
                    (latest_value - sector_value_by_date[previous_s])
                    / sector_value_by_date[previous_s]
                    if previous_s and sector_value_by_date[previous_s] > 0
                    else None
                ),
                "avg_volume_change": volume_changes,
                "turnover_heat": (
                    latest_value / prior_avg
                    if prior_avg is not None and prior_avg > 0
                    else None
                ),
                "median_returns": median_returns,
                "up_counts": up_counts,
                "up_ratios": up_ratios,
                "relative_returns": relative_returns,
            }
        )
        detail_rows[sector] = details

    _add_rotation_scores(summary_rows)
    summary_rows.sort(
        key=lambda row: (
            row["rotation_score"] is not None,
            float(row["rotation_score"] or 0),
        ),
        reverse=True,
    )
    return summary_rows, detail_rows, latest


def _build_market_context(conn) -> dict[str, object]:
    """Calculate index trend and stock breadth from the latest stored bars."""
    index_rows = list(reversed(select_market_overview(conn, limit=60)))
    index_closes = [float(row["index_close"]) for row in index_rows]
    index_close = index_closes[-1] if index_closes else None
    index_ma20 = _ma(index_closes, 20)
    index_ma60 = _ma(index_closes, 60)

    regime = None
    regime_label = "資料不足"
    if index_close is not None and index_ma20 is not None and index_ma60 is not None:
        if index_close > index_ma20 and index_ma20 > index_ma60:
            regime = "bullish"
            regime_label = "多頭"
        elif index_close < index_ma20 and index_ma20 < index_ma60:
            regime = "weak"
            regime_label = "弱勢"
        else:
            regime = "mixed"
            regime_label = "混合"

    trading_dates = list_trading_dates(conn, limit=61, desc=True)
    ascending_dates = sorted(trading_dates)
    breadth_asof = ascending_dates[-1] if ascending_dates else None
    close_by_code_date: dict[str, dict[str, float]] = {}
    name_by_code: dict[str, str] = {}
    if ascending_dates:
        for row in select_closes_for_dates(conn, ascending_dates):
            code = str(row["code"])
            close_by_code_date.setdefault(code, {})[str(row["date"])] = float(
                row["close"]
            )
            name_by_code[code] = str(row["name"])

    breadth: dict[int, dict[str, int | float | None]] = {}
    breadth_stocks: dict[int, list[dict[str, object]]] = {}
    return_windows = (1, 3, 7, 14, 30, 60)
    for window in (20, 60):
        eligible_codes: list[dict[str, object]] = []
        window_dates = ascending_dates[-window:]
        if not breadth_asof:
            breadth_stocks[window] = eligible_codes
            breadth[window] = {"above_count": 0, "eligible_count": 0, "pct": None}
            continue

        current_date = breadth_asof.isoformat()
        for code, history in close_by_code_date.items():
            if current_date not in history or not all(
                d.isoformat() in history for d in window_dates
            ):
                continue
            close = history[current_date]
            moving_avg = (
                sum(history[d.isoformat()] for d in window_dates) / window
            )
            if close <= moving_avg:
                continue

            returns = {}
            for rw in return_windows:
                prev_idx = len(ascending_dates) - 1 - rw
                if prev_idx < 0:
                    returns[str(rw)] = None
                    continue
                prev_close = history.get(ascending_dates[prev_idx].isoformat())
                returns[str(rw)] = (
                    (close / prev_close - 1.0) * 100.0
                    if prev_close is not None and prev_close != 0
                    else None
                )
            eligible_codes.append(
                {
                    "code": code,
                    "name": name_by_code.get(code, ""),
                    "returns": returns,
                }
            )

        eligible_codes.sort(key=lambda s: str(s["code"]))
        eligible_count = sum(
            1
            for history in close_by_code_date.values()
            if current_date in history
            and all(d.isoformat() in history for d in window_dates)
        )
        breadth_stocks[window] = eligible_codes
        breadth[window] = {
            "above_count": len(eligible_codes),
            "eligible_count": eligible_count,
            "pct": (
                len(eligible_codes) / eligible_count * 100.0
                if eligible_count
                else None
            ),
        }

    return {
        "market_date": index_rows[-1]["date"] if index_rows else None,
        "index_close": index_close,
        "index_ma20": index_ma20,
        "index_ma60": index_ma60,
        "above_ma20": (
            index_close > index_ma20
            if index_close is not None and index_ma20 is not None
            else None
        ),
        "above_ma60": (
            index_close > index_ma60
            if index_close is not None and index_ma60 is not None
            else None
        ),
        "regime": regime,
        "regime_label": regime_label,
        "breadth_date": breadth_asof,
        "breadth_20": breadth[20],
        "breadth_60": breadth[60],
        "stocks_20": breadth_stocks[20],
        "stocks_60": breadth_stocks[60],
    }


def summarize_margin_rows(
    margin_rows: list[dict[str, object]],
) -> dict[str, object] | None:
    """Summarize recent per-stock margin/short rows (ordered newest first)."""
    if not margin_rows:
        return None
    latest = margin_rows[0]
    return {
        "latest_date": latest["date"],
        "financing_balance": int(latest["financing_balance"]),
        "financing_change": int(latest["financing_change"]),
        "securities_balance": int(latest["securities_balance"]),
        "securities_change": int(latest["securities_change"]),
        "short_margin_ratio": latest["short_margin_ratio"],
        "financing_usage_pct": latest["financing_usage_pct"],
        "financing_change_sum": sum(
            int(row["financing_change"]) for row in margin_rows
        ),
        "securities_change_sum": sum(
            int(row["securities_change"]) for row in margin_rows
        ),
        "days_count": len(margin_rows),
    }


def volume_up_rank(
    conn, *, days: int, limit: int
) -> tuple[list[dict[str, object]], list[dt.date], list[dt.date]]:
    """Rank stocks by recent volume totals relative to prior totals."""
    if days not in (1, 3, 5, 10, 15):
        days = 5
    if limit <= 0:
        limit = 200

    used_dates = list(reversed(list_trading_dates(conn, limit=2 * days, desc=True)))
    if len(used_dates) != 2 * days:
        return ([], [], [])

    older_dates = used_dates[:days]
    recent_dates = used_dates[days:]
    older_set = {d.isoformat() for d in older_dates}
    recent_set = {d.isoformat() for d in recent_dates}

    agg: dict[str, dict[str, object]] = {}
    for r in select_close_volume_for_dates(conn, used_dates):
        code = str(r["code"])
        d = agg.setdefault(
            code,
            {
                "code": code,
                "name": str(r["name"]),
                "older": 0,
                "recent": 0,
                "older_n": 0,
                "recent_n": 0,
            },
        )
        ds = str(r["date"])
        vol = int(r["volume"])
        if ds in older_set:
            d["older"] = int(d["older"]) + vol
            d["older_n"] = int(d["older_n"]) + 1
        elif ds in recent_set:
            d["recent"] = int(d["recent"]) + vol
            d["recent_n"] = int(d["recent_n"]) + 1

    rows: list[dict[str, object]] = []
    for d in agg.values():
        if int(d["older_n"]) != days or int(d["recent_n"]) != days:
            continue
        older = int(d["older"])
        recent = int(d["recent"])
        if older <= 0:
            continue
        ratio = float(recent) / float(older)
        rows.append(
            {
                "code": str(d["code"]),
                "name": str(d["name"]),
                "older": older,
                "recent": recent,
                "ratio": ratio,
                "pct": (ratio - 1.0) * 100.0,
            }
        )

    rows.sort(key=lambda x: (-float(x["ratio"]), str(x["code"])))
    return (rows[:limit], older_dates, recent_dates)


def turnover_rank(
    conn, *, days: int, limit: int
) -> tuple[list[dict[str, object]], list[dt.date]]:
    """Rank stocks by turnover calculated over the selected trading days."""
    if days not in (1, 5, 10, 20, 30):
        days = 5
    if limit <= 0:
        limit = 200

    used_dates = list(reversed(list_trading_dates(conn, limit=days, desc=True)))
    if len(used_dates) != days:
        return ([], [])

    agg: dict[str, dict[str, object]] = {}
    for r in select_close_volume_for_dates(conn, used_dates):
        code = str(r["code"])
        d = agg.setdefault(
            code,
            {
                "code": code,
                "name": str(r["name"]),
                "sum_close": 0.0,
                "sum_volume": 0,
                "count": 0,
            },
        )
        d["sum_close"] = float(d["sum_close"]) + float(r["close"])
        d["sum_volume"] = int(d["sum_volume"]) + int(r["volume"])
        d["count"] = int(d["count"]) + 1

    rows: list[dict[str, object]] = []
    for code, d in agg.items():
        if int(d["count"]) != days:
            continue
        sum_close = float(d["sum_close"])
        sum_volume = int(d["sum_volume"])
        rows.append(
            {
                "code": code,
                "name": str(d["name"]),
                "score": (sum_close * float(sum_volume)) / float(days),
                "sum_close": sum_close,
                "sum_volume": sum_volume,
            }
        )

    rows.sort(key=lambda x: (-float(x["score"]), str(x["code"])))
    return (rows[:limit], used_dates)
