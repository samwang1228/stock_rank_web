from __future__ import annotations

import datetime as dt
import json
import math
import os
import statistics
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass

import pandas as pd
from flask import Flask, jsonify, redirect, render_template, request, url_for

from data.tw_sector_map import TW_SECTOR_MAP
from indicators import (
    calculate_bollinger_bands,
    calculate_kd,
    calculate_macd,
    calculate_rsi,
)
from industry import industry as industry_map
from market_data import sync_market_overview
from monthly_revenue_exporter import MonthlyRevenueExporter
from risk_analysis import calculate_stock_risk
from stock_db import (
    add_watchlist_code,
    db_session,
    delete_watchlist_code,
    get_code_name,
    get_last_n_bars_for_code,
    get_market_cap_meta,
    latest_market_cap_date,
    latest_market_overview_date,
    latest_trading_date,
    list_tdcc_dates,
    list_trading_dates,
    list_watchlist,
    resolve_watchlist_code,
    search_stocks,
    select_bars_for_last_n_trading_days,
    select_close_volume_for_dates,
    select_closes_for_dates,
    select_closes_for_last_n_trading_days,
    select_institution_consecutive_buy,
    select_institution_net_buy_rank,
    select_institution_net_buy_rank_full,
    select_institution_trades_for_code,
    select_margin_change_candidates,
    select_margin_rank,
    select_market_cap_top,
    select_market_overview,
    select_short_margin_ratio_candidates,
    select_stock_margin_for_code,
    select_tdcc_change_rank,
    select_tdcc_for_code,
    upsert_bars_partial,
    upsert_market_caps,
    upsert_tdcc_holders,
)
from sync_data import sync_last_n_trading_days
from tw_market_data import fetch_tdcc_holders, fetch_twse_company_share_info

BASE_DIR = os.path.dirname(__file__)
DEFAULT_DB_PATH = os.path.join(BASE_DIR, "data", "stock.db")
DEFAULT_CACHE_DIR = os.path.join(BASE_DIR, ".cache")
DAILY_DIRECTION_COLORS = {
    1: "#d62728",
    0: "#808080",
    -1: "#2ca02c",
}
CANDLE_HOVER_INFO = "all"

KLINE_INDICATOR_OPTIONS: tuple[tuple[str, str], ...] = (
    ("bb", "布林通道 (20, 2)"),
    ("inst", "法人買賣超副圖"),
    ("macd", "MACD (12, 26, 9)"),
    ("kd", "KD (9, 3, 3)"),
    ("rsi", "RSI (14)"),
)

STRATEGY_PRESETS: tuple[dict[str, object], ...] = (
    {
        "id": "chip_consolidation",
        "name": "籌碼沉澱・法人收貨",
        "description": "篩選外資與投信連續買超、同時散戶融資減少的標的，代表籌碼正從散戶流向主力法人手中，適合尋找波段布局機會。",
        "summary": "外資+投信連買 3 天 ＋ 近 5 日融資減少 ＋ 5 日成交值 Top 150",
        "params": {
            "inst": "foreign_trust",
            "c_days": 3,
            "margin_days": 5,
            "margin_dir": "decrease",
            "t_days": 5,
            "t_topk": 150,
        },
    },
    {
        "id": "trust_momentum",
        "name": "投信認養波段",
        "description": "鎖定投信連續買超且近 5 日買超排名前段、股價維持強勢的股票，常見於季底作帳或中小型主流族群。",
        "summary": "投信連買 3 天 ＋ 5 日投信買超 Top 80 ＋ 5 日漲幅 Top 150",
        "params": {
            "inst": "trust",
            "c_days": 3,
            "m_days": 5,
            "m_topk": 80,
            "n_days": 5,
            "n_topk": 150,
        },
    },
    {
        "id": "volume_breakout",
        "name": "帶量起漲突破",
        "description": "找出近期成交量明顯放大、短線漲幅領先且法人同步買超的標的，適合追蹤剛發動攻擊的短線強勢股。",
        "summary": "3 日量能提升 Top 100 ＋ 5 日漲幅 Top 100 ＋ 3 日外資+投信買超 Top 150",
        "params": {
            "v_days": 3,
            "v_topk": 100,
            "n_days": 5,
            "n_topk": 100,
            "inst": "foreign_trust",
            "m_days": 3,
            "m_topk": 150,
        },
    },
    {
        "id": "short_squeeze",
        "name": "軋空潛力股",
        "description": "券資比達 10% 以上代表空單比例偏高，搭配近 10 日股價強勢與足夠成交值，容易在空單回補時放大漲勢。",
        "summary": "券資比 >= 10% ＋ 10 日漲幅 Top 150 ＋ 5 日成交值 Top 200",
        "params": {
            "min_short_ratio": 10,
            "n_days": 10,
            "n_topk": 150,
            "t_days": 5,
            "t_topk": 200,
        },
    },
    {
        "id": "foreign_large_cap",
        "name": "外資回補權值股",
        "description": "聚焦市值前 100 大權值股，搭配近 5 日外資買超前段與中期趨勢偏強，波動相對溫和、適合穩健追蹤（需先更新市值）。",
        "summary": "市值前 100 ＋ 5 日外資買超 Top 80 ＋ 20 日漲幅 Top 200",
        "params": {
            "cap_topl": 100,
            "inst": "foreign",
            "m_days": 5,
            "m_topk": 80,
            "n_days": 20,
            "n_topk": 200,
        },
    },
    {
        "id": "tdcc_accumulation",
        "name": "大戶吃貨集中",
        "description": "結合集保 400 張以上大戶持股週增、散戶融資減少與法人買超，從中長線籌碼集中度切入（需累積至少 2 週集保資料）。",
        "summary": "400 張大戶近 1 週增加 >= 0.5% ＋ 近 5 日融資減少 ＋ 5 日外資+投信買超 Top 200",
        "params": {
            "tdcc_tier": "400",
            "tdcc_weeks": 1,
            "tdcc_min_diff": 0.5,
            "margin_days": 5,
            "margin_dir": "decrease",
            "inst": "foreign_trust",
            "m_days": 5,
            "m_topk": 200,
        },
    },
    {
        "id": "low_vol_defense",
        "name": "低波動抗跌慢牛（弱勢盤防禦）",
        "description": "大盤弱勢時，找籌碼穩、跌不動、波動溫和的避風港，兼顧下檔保護與基本流動性。",
        "summary": "20 日最大回撤 >= -8% ＋ ATR/股價 <= 2.5% ＋ 外資+投信連買 3 天 ＋ 5 日成交值 Top 150",
        "params": {
            "min_dd_20d": -8,
            "max_atr_pct": 2.5,
            "inst": "foreign_trust",
            "c_days": 3,
            "t_days": 5,
            "t_topk": 150,
        },
    },
    {
        "id": "high_vol_momentum",
        "name": "高波動短線動能（當沖／隔日沖標的）",
        "description": "短線交易最怕「不動」，直接用 ATR／股價篩出單日振幅夠大、量能放大且流動性足夠的標的（可另加券資比 >= 10% 抓高波動軋空）。",
        "summary": "ATR/股價 >= 3.5% ＋ 5 日成交值 Top 100 ＋ 3 日量能提升 Top 100",
        "params": {
            "min_atr_pct": 3.5,
            "t_days": 5,
            "t_topk": 100,
            "v_days": 3,
            "v_topk": 100,
        },
    },
    {
        "id": "vol_squeeze_breakout",
        "name": "波動收斂待變盤（量縮整理）",
        "description": "股價經過一段時間橫盤，波動率壓縮到低檔，搭配大戶偷偷吃貨與散戶退場，等待出量突破（需累積至少 3 週集保資料）。",
        "summary": "20 日年化波動度 <= 25% ＋ 400 張大戶近 2 週增加 >= 0.5% ＋ 近 5 日融資減少",
        "params": {
            "max_vol_20d": 25,
            "tdcc_tier": "400",
            "tdcc_weeks": 2,
            "tdcc_min_diff": 0.5,
            "margin_days": 5,
            "margin_dir": "decrease",
        },
    },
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
        window: _percentile_ranks(
            metric_values("up_ratios", window)
        )
        for window in windows
    }
    turnover_ranks = _percentile_ranks(metric_values("turnover_heat"))

    for row in rows:
        sector = str(row["sector"])
        momentum_parts = [
            momentum_ranks[window][sector] for window in windows
        ]
        participation_parts = [
            participation_ranks[window][sector] for window in windows
        ]
        momentum_score = (
            statistics.mean(momentum_parts)
            if all(score is not None for score in momentum_parts)
            else None
        )
        participation_score = (
            statistics.mean(participation_parts)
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
        returns_by_window = {window: [] for window in summary_windows}
        for code, configured_name in stocks.items():
            history = by_code_date.get(code, {})
            current = history.get(latest_s)
            if not current:
                continue
            close, volume, db_name = current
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
            window: (
                statistics.median(values) if values else None
            )
            for window, values in returns_by_window.items()
        }
        up_counts = {
            window: {
                "up": sum(value > 0 for value in values),
                "total": len(values),
            }
            for window, values in returns_by_window.items()
        }
        up_ratios = {
            window: (
                counts["up"] / counts["total"] * 100.0
                if counts["total"]
                else None
            )
            for window, counts in up_counts.items()
        }
        relative_returns = {
            window: (
                median_returns[window] - index_returns[window]
                if median_returns[window] is not None
                and index_returns[window] is not None
                else None
            )
            for window in summary_windows
        }

        latest_value = sector_value_by_date[latest_s]
        volume_changes = {
            window: (
                (
                    latest_value
                    - sector_value_by_date[dates[window].isoformat()]
                )
                / sector_value_by_date[dates[window].isoformat()]
                if len(dates) > window
                and sector_value_by_date[dates[window].isoformat()] > 0
                else None
            )
            for window in (3, 7, 14, 30)
        }
        prior_dates = used_dates[-21:-1]
        prior_average_turnover = (
            statistics.mean(
                sector_value_by_date[date.isoformat()]
                for date in prior_dates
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
                    latest_value / prior_average_turnover
                    if prior_average_turnover is not None
                    and prior_average_turnover > 0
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
    if (
        index_close is not None
        and index_ma20 is not None
        and index_ma60 is not None
    ):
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
            breadth[window] = {
                "above_count": 0,
                "eligible_count": 0,
                "pct": None,
            }
            continue

        current_date = breadth_asof.isoformat()
        for code, history in close_by_code_date.items():
            if current_date not in history or not all(
                date.isoformat() in history for date in window_dates
            ):
                continue
            close = history[current_date]
            moving_average = (
                sum(history[date.isoformat()] for date in window_dates)
                / window
            )
            if close <= moving_average:
                continue

            returns = {}
            for return_window in return_windows:
                previous_index = len(ascending_dates) - 1 - return_window
                if previous_index < 0:
                    returns[str(return_window)] = None
                    continue
                previous_close = history.get(
                    ascending_dates[previous_index].isoformat()
                )
                returns[str(return_window)] = (
                    (close / previous_close - 1.0) * 100.0
                    if previous_close is not None and previous_close != 0
                    else None
                )
            eligible_codes.append(
                {
                    "code": code,
                    "name": name_by_code.get(code, ""),
                    "returns": returns,
                }
            )

        eligible_codes.sort(key=lambda stock: str(stock["code"]))
        eligible_count = sum(
            1
            for history in close_by_code_date.values()
            if current_date in history
            and all(date.isoformat() in history for date in window_dates)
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


def _ma(values: list[float], window: int) -> float | None:
    """Calculate the simple moving average over the trailing window."""
    if len(values) < window:
        return None
    return sum(values[-window:]) / window


def _daily_change_info(
    opens: list[float | None],
    closes: list[float],
    *,
    previous_close: float | None = None,
) -> tuple[list[str], list[int]]:
    """Return prior-close percentage labels and directions for each bar."""
    labels: list[str] = []
    directions: list[int] = []
    prior = previous_close
    for opening, close in zip(opens, closes, strict=True):
        if prior is not None and prior != 0:
            change_pct = (close / prior - 1.0) * 100.0
            direction = 1 if change_pct > 0 else -1 if change_pct < 0 else 0
            labels.append(f"{change_pct:+.2f}%")
        else:
            direction = (
                1 if opening is not None and close > opening
                else -1 if opening is not None and close < opening
                else 0
            )
            labels.append("無前日資料")
        directions.append(direction)
        prior = close
    return labels, directions


def _volume_change_directions(volumes: list[float | None]) -> list[int]:
    """Return whether each day's market volume rose, fell, or stayed flat."""
    directions: list[int] = []
    previous: float | None = None
    for volume in volumes:
        if volume is None or previous is None:
            direction = 0
        else:
            direction = 1 if volume > previous else -1 if volume < previous else 0
        directions.append(direction)
        previous = volume
    return directions


def _summarize_margin_rows(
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


def create_app() -> Flask:
    """Create the Flask application and register its page routes."""
    app = Flask(__name__)

    db_path = os.environ.get("STOCK_DB_PATH", DEFAULT_DB_PATH)
    cache_dir = os.environ.get("STOCK_CACHE_DIR", DEFAULT_CACHE_DIR)

    def get_db_latest_date() -> dt.date | None:
        """Return the latest trading date stored in the market database."""
        with db_session(db_path) as conn:
            return latest_trading_date(conn)

    def sync_now() -> dt.date:
        """Synchronize recent trading-day prices and institutional data."""
        with db_session(db_path) as conn:
            return sync_last_n_trading_days(
                conn,
                end_date=dt.date.today(),
                # 要算「60 個交易日前 -> 今日」漲幅，需要至少 61 個交易日資料
                keep_trading_days=61,
                cache_dir=cache_dir,
                use_cache=True,
                per_day_delay=float(
                    os.environ.get("STOCK_FETCH_DELAY", "1.2")
                ),
                on_log=_log,
            )

    sync_lock = threading.Lock()
    sync_state: dict[str, object] = {
        "running": False,
        "started_at": None,
        "finished_at": None,
        "latest": None,
        "error": None,
        "logs": [],
    }

    def _log(line: str) -> None:
        """Append a sync message while retaining only the latest 500 entries."""
        # keep last 500 lines
        logs: list[str] = sync_state["logs"]  # type: ignore[assignment]
        ts = dt.datetime.now().strftime("%H:%M:%S")
        logs.append(f"[{ts}] {line}")
        if len(logs) > 500:
            del logs[: len(logs) - 500]

    def _start_sync_background() -> None:
        """Start a background market-data sync if none is already running."""
        with sync_lock:
            if bool(sync_state.get("running")):
                return
            sync_state["running"] = True
            sync_state["started_at"] = dt.datetime.now().isoformat(
                timespec="seconds"
            )
            sync_state["finished_at"] = None
            sync_state["latest"] = None
            sync_state["error"] = None
            sync_state["logs"] = []
            _log("開始更新 DB…")

        def runner():
            """Run the market-data sync and update its background status."""
            t0 = time.time()
            try:
                _log("同步近 61 個交易日（含自動補齊/刪除舊資料）")
                latest = sync_now()
                _log(f"完成，同步至：{latest.isoformat()}")
                sync_state["latest"] = latest.isoformat()
            except Exception as e:  # noqa: BLE001
                _log(f"失敗：{e}")
                sync_state["error"] = str(e)
            finally:
                sync_state["running"] = False
                sync_state["finished_at"] = dt.datetime.now().isoformat(
                    timespec="seconds"
                )
                _log(f"總耗時 {time.time() - t0:.1f}s")

        threading.Thread(target=runner, daemon=True).start()

    market_sync_lock = threading.Lock()
    market_sync_state: dict[str, object] = {
        "running": False,
        "error": None,
        "latest": None,
        "logs": [],
    }

    def _market_log(line: str) -> None:
        """Append a market-overview sync message to its log."""
        logs = market_sync_state.get("logs")
        if isinstance(logs, list):
            logs.append(line)

    def _start_market_sync_background() -> None:
        """Start a background market-overview sync if none is running."""
        with market_sync_lock:
            if bool(market_sync_state.get("running")):
                return
            market_sync_state.update(
                running=True, error=None, latest=None, logs=[]
            )

        def runner() -> None:
            """Run the market-overview sync and record its result or error."""
            try:
                with db_session(db_path) as conn:
                    latest, errors = sync_market_overview(
                        conn,
                        end_date=dt.date.today(),
                        calendar_days=60,
                        recent_days=14,
                        cache_dir=cache_dir,
                        on_log=_market_log,
                    )
                market_sync_state["latest"] = (
                    latest.isoformat() if latest else None
                )
                market_sync_state["error"] = (
                    "；".join(errors[-10:]) if errors else None
                )
            except (OSError, RuntimeError, TypeError, ValueError) as exc:
                market_sync_state["error"] = str(exc)
            finally:
                market_sync_state["running"] = False

        threading.Thread(target=runner, daemon=True).start()

    def _month_default() -> tuple[int, int]:
        """Return the previous month as the default revenue query period."""
        # 預設帶「上個月」，避免一進頁面就打到還沒公告的當月
        today = dt.date.today()
        first = today.replace(day=1)
        prev = first - dt.timedelta(days=1)
        return prev.year, prev.month

    def _format_cell(col: str, v: object) -> str:
        """Format a revenue value for display in a table cell."""
        if v is None:
            return ""
        try:
            if isinstance(v, float) and (math.isnan(v) or pd.isna(v)):
                return ""
        except Exception:
            pass

        pct_cols = {"上月比較增減(%)", "去年同月增減(%)", "前期比較增減(%)"}
        if col in pct_cols:
            try:
                return f"{float(v):.2f}"
            except Exception:
                return str(v)

        num_cols = {
            "當月營收",
            "上月營收",
            "去年當月營收",
            "當月累計營收",
            "去年累計營收",
        }
        if col in num_cols:
            try:
                x = float(v)
                if math.isnan(x):
                    return ""
                return f"{int(round(x)):,}"
            except Exception:
                return str(v)

        return str(v)

    def _volume_up_rank(
        conn, *, days: int, limit: int
    ) -> tuple[list[dict[str, object]], list[dt.date], list[dt.date]]:
        """Rank stocks by recent volume totals relative to prior totals."""
        windows = [1, 3, 5, 10, 15]
        if days not in windows:
            days = 5
        if limit <= 0:
            limit = 200

        used_desc = list_trading_dates(conn, limit=2 * days, desc=True)
        used_dates = list(reversed(used_desc))
        if len(used_dates) != 2 * days:
            return ([], [], [])

        older_dates = used_dates[:days]
        recent_dates = used_dates[days:]

        raw = select_close_volume_for_dates(conn, used_dates)

        older_set = {d.isoformat() for d in older_dates}
        recent_set = {d.isoformat() for d in recent_dates}

        agg: dict[str, dict[str, object]] = {}
        for r in raw:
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
            date_s = str(r["date"])
            vol = int(r["volume"])
            if date_s in older_set:
                d["older"] = int(d["older"]) + vol
                d["older_n"] = int(d["older_n"]) + 1
            elif date_s in recent_set:
                d["recent"] = int(d["recent"]) + vol
                d["recent_n"] = int(d["recent_n"]) + 1

        rows: list[dict[str, object]] = []
        for _, d in agg.items():
            if int(d["older_n"]) != days or int(d["recent_n"]) != days:
                continue
            older = int(d["older"])
            recent = int(d["recent"])
            if older <= 0:
                continue
            ratio = float(recent) / float(older)
            pct = (ratio - 1.0) * 100.0
            rows.append(
                {
                    "code": str(d["code"]),
                    "name": str(d["name"]),
                    "older": older,
                    "recent": recent,
                    "ratio": ratio,
                    "pct": pct,
                }
            )

        rows.sort(key=lambda x: (-float(x["ratio"]), str(x["code"])))
        return (rows[:limit], older_dates, recent_dates)

    def _turnover_rank(
        conn, *, days: int, limit: int
    ) -> tuple[list[dict[str, object]], list[dt.date]]:
        """Rank stocks by turnover calculated over the selected trading days."""
        windows = [1, 5, 10, 20, 30]
        if days not in windows:
            days = 5
        if limit <= 0:
            limit = 200

        used_desc = list_trading_dates(conn, limit=days, desc=True)
        used_dates = list(reversed(used_desc))
        if len(used_dates) != days:
            return ([], [])

        raw = select_close_volume_for_dates(conn, used_dates)

        # 聚合：code -> sum_close, sum_volume, count
        agg: dict[str, dict[str, object]] = {}
        for r in raw:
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
            score = (sum_close * float(sum_volume)) / float(days)
            rows.append(
                {
                    "code": code,
                    "name": str(d["name"]),
                    "score": score,
                    "sum_close": sum_close,
                    "sum_volume": sum_volume,
                }
            )

        rows.sort(key=lambda x: (-float(x["score"]), str(x["code"])))
        return (rows[:limit], used_dates)

    @app.get("/")
    def index():
        """Redirect the site root to the market overview page."""
        return redirect(url_for("market"))

    @app.get("/market")
    def market():
        """Render the market overview, recent data, and sector analysis."""
        with db_session(db_path) as conn:
            chart_rows = [
                dict(row)
                for row in reversed(select_market_overview(conn, limit=61))
            ]
            market_change_labels, market_directions = _daily_change_info(
                [
                    (
                        float(row["index_open"])
                        if row["index_open"] is not None
                        else None
                    )
                    for row in chart_rows
                ],
                [float(row["index_close"]) for row in chart_rows],
            )
            market_volume_directions = _volume_change_directions(
                [
                    (
                        float(row["index_volume"])
                        if row["index_volume"] is not None
                        else None
                    )
                    for row in chart_rows
                ]
            )
            for row, label, direction, volume_direction in zip(
                chart_rows,
                market_change_labels,
                market_directions,
                market_volume_directions,
                strict=True,
            ):
                row["daily_change_label"] = label
                row["daily_change_direction"] = direction
                row["volume_change_direction"] = volume_direction
            recent_rows = [
                dict(row) for row in select_market_overview(conn, limit=5)
            ]
            latest = latest_market_overview_date(conn)
            unavailable = sorted(
                {
                    part
                    for row in recent_rows
                    for part in str(row.get("source_status") or "").split("；")
                    if part
                }
            )
            industry_rows, industry_details, industry_latest = (
                _build_industry_data(conn)
            )
            market_context = _build_market_context(conn)
        return render_template(
            "market.html",
            latest=latest,
            chart_data=json.dumps(chart_rows, ensure_ascii=False, default=str),
            rows=recent_rows,
            unavailable=unavailable,
            sync_state=market_sync_state,
            industry_rows=industry_rows,
            industry_details=industry_details,
            industry_latest=industry_latest,
            market_context=market_context,
        )

    @app.get("/market/data")
    def market_data_api():
        """Return a page of historical market-overview data as JSON."""
        page = max(0, int(request.args.get("page", "0")))
        with db_session(db_path) as conn:
            rows = [
                dict(row)
                for row in select_market_overview(
                    conn, limit=20, offset=page * 20
                )
            ]
        return jsonify(
            {"page": page, "rows": rows, "has_next": len(rows) == 20}
        )

    @app.post("/market/update")
    def update_market():
        """Start a market-overview update and redirect to its page."""
        _start_market_sync_background()
        return redirect(url_for("market"))

    @app.post("/sync")
    def sync():
        """Start a market-data update and redirect to the sync status page."""
        _start_sync_background()
        return redirect(url_for("sync_status"))

    @app.get("/sync/status")
    def sync_status():
        """Render the market-data synchronization status page."""
        return render_template("sync_status.html")

    @app.get("/sync/state")
    def sync_state_api():
        """Return the current sync status and recent log entries as JSON."""
        # shallow copy for json
        payload = {
            "running": bool(sync_state.get("running")),
            "started_at": sync_state.get("started_at"),
            "finished_at": sync_state.get("finished_at"),
            "latest": sync_state.get("latest"),
            "error": sync_state.get("error"),
            "logs": list(sync_state.get("logs") or []),
        }
        return jsonify(payload)

    @app.post("/market-cap/update")
    def update_market_cap():
        """Refresh the market-cap snapshot stored in its separate table."""

        asof = get_db_latest_date()
        if not asof:
            return redirect(url_for("market_cap", error="no_db"))

        with db_session(db_path) as conn:
            closes = select_closes_for_dates(conn, [asof])

            close_by_code: dict[str, float] = {}
            name_by_code: dict[str, str] = {}
            for r in closes:
                code = str(r["code"])
                close_by_code[code] = float(r["close"])
                name_by_code[code] = str(r["name"])

            company_info_date, share_rows = fetch_twse_company_share_info(
                cache_dir=cache_dir, use_cache=True
            )
            shares_by_code = {r.code: r.issued_shares for r in share_rows}
            share_name_by_code = {r.code: r.name for r in share_rows}

            rows: list[tuple[str, str, int, float, int]] = []
            for code, close in close_by_code.items():
                shares = shares_by_code.get(code)
                if not shares:
                    continue
                name = (
                    name_by_code.get(code)
                    or share_name_by_code.get(code)
                    or ""
                )
                if not name:
                    continue
                mcap = int(round(float(close) * int(shares)))
                rows.append((code, name, int(shares), float(close), int(mcap)))

            now_utc = dt.datetime.now(dt.timezone.utc)
            upsert_market_caps(
                conn,
                asof_date=asof,
                company_info_date=company_info_date,
                rows=rows,
                fetched_at=now_utc,
            )

        return redirect(url_for("market_cap", updated="1"))

    @app.post("/tdcc/update")
    def update_tdcc():
        """Fetch the latest weekly TDCC shareholding dispersion snapshot."""
        try:
            data_date, rows = fetch_tdcc_holders()
            if data_date is None or not rows:
                return redirect(
                    url_for("tdcc", error="集保中心目前回傳空資料，請稍後再試。")
                )
            with db_session(db_path) as conn:
                upsert_tdcc_holders(
                    conn, data_date, rows, keep_calendar_days=61
                )
        except Exception as exc:  # noqa: BLE001
            return redirect(url_for("tdcc", error=str(exc)))
        return redirect(url_for("tdcc", updated="1"))

    @app.get("/margin")
    def margin_rank():
        """Render multi-window financing/securities change and usage rankings."""
        windows = (1, 3, 7, 14, 30)
        kind = (request.args.get("kind") or "financing").strip().lower()
        if kind not in {"financing", "securities"}:
            kind = "financing"
        allowed_sorts = {str(w) for w in windows} | {"usage"}
        sort_by = (request.args.get("sort") or "1").strip().lower()
        if sort_by not in allowed_sorts:
            sort_by = "1"
        direction = (request.args.get("dir") or "desc").strip().lower()
        if direction not in {"asc", "desc"}:
            direction = "desc"
        try:
            limit = int(request.args.get("limit", "200"))
        except ValueError:
            limit = 200
        limit = max(10, min(limit, 2000))

        with db_session(db_path) as conn:
            rows, latest_date, available_days = select_margin_rank(
                conn,
                kind=kind,
                windows=windows,
                sort_by=sort_by,
                direction=direction,
                limit=limit,
            )

        return render_template(
            "margin_rank.html",
            title="資券排行",
            kind=kind,
            windows=windows,
            sort_by=sort_by,
            direction=direction,
            limit=limit,
            rows=rows,
            latest_date=latest_date,
            available_days=available_days,
        )

    @app.get("/tdcc")
    def tdcc():
        """Render the weekly TDCC large-holder percentage change ranking."""
        tier = (request.args.get("tier") or "400").strip()
        if tier not in {"400", "1000"}:
            tier = "400"
        week_options = [1, 2, 4, 8]
        try:
            weeks = int(request.args.get("weeks", "1"))
        except ValueError:
            weeks = 1
        if weeks not in week_options:
            weeks = 1
        direction = (request.args.get("dir") or "increase").strip().lower()
        if direction not in {"increase", "decrease"}:
            direction = "increase"
        limit = int(request.args.get("limit", "200"))
        if limit <= 0:
            limit = 200

        with db_session(db_path) as conn:
            available_dates = list_tdcc_dates(conn, desc=True)
            rows, latest_date, prev_date = select_tdcc_change_rank(
                conn,
                tier=tier,
                weeks=weeks,
                direction=direction,
                limit=limit,
            )

        return render_template(
            "tdcc.html",
            title="大戶持股變化排行",
            tier=tier,
            weeks=weeks,
            week_options=week_options,
            direction=direction,
            rows=rows,
            latest_date=latest_date,
            prev_date=prev_date,
            available_dates=available_dates,
            updated=request.args.get("updated"),
            error=request.args.get("error"),
        )

    @app.get("/market-cap")
    def market_cap():
        """Render the latest market-cap snapshot and stock ranking."""
        asof = get_db_latest_date()
        latest_cap = None
        error = request.args.get("error")
        updated = request.args.get("updated")
        limit = int(request.args.get("limit", "200"))
        if limit <= 0:
            limit = 200

        cap_rows = []
        meta = None
        if asof:
            with db_session(db_path) as conn:
                latest_cap = latest_market_cap_date(conn)
                use_asof = latest_cap or asof
                meta = (
                    get_market_cap_meta(conn, use_asof) if latest_cap else None
                )
                if latest_cap:
                    cap_rows = select_market_cap_top(
                        conn, asof_date=latest_cap, limit=limit
                    )

        return render_template(
            "market_cap.html",
            asof=asof,
            latest_cap=latest_cap,
            meta=meta,
            rows=cap_rows,
            limit=limit,
            updated=updated,
            error=error,
        )

    @app.get("/gainers")
    def gainers():
        """Render stock-return rankings for multiple trading periods."""
        asof = get_db_latest_date()
        synced_flag = request.args.get("synced")

        sort_days = int(request.args.get("sort", "5"))
        windows = [5, 10, 20, 30, 40, 50, 60]
        if sort_days not in windows:
            sort_days = 5

        with db_session(db_path) as conn:
            trading_dates = list_trading_dates(conn, desc=False)
            if not trading_dates:
                return render_template(
                    "gainers.html",
                    asof=None,
                    windows=windows,
                    sort_days=sort_days,
                    rows=[],
                    synced_flag=synced_flag,
                )

            latest = trading_dates[-1]
            needed_dates = [latest]
            for w in windows:
                # 「w 個交易日前（只看交易日）」：比較 today vs trading_dates[-1-w]
                if len(trading_dates) >= (w + 1):
                    needed_dates.append(trading_dates[-1 - w])

            # 去重保持順序
            seen = set()
            needed_dates = [
                d for d in needed_dates if not (d in seen or seen.add(d))
            ]

            rows = select_closes_for_dates(conn, needed_dates)

        # 組裝：每檔股票在各日期的收盤
        close_by_code_date: dict[str, dict[str, float]] = {}
        name_by_code: dict[str, str] = {}
        for r in rows:
            code = str(r["code"])
            name_by_code[code] = str(r["name"])
            close_by_code_date.setdefault(code, {})[str(r["date"])] = float(
                r["close"]
            )

        latest_s = latest.isoformat()
        past_date_by_w = {}
        for w in windows:
            if len(trading_dates) >= (w + 1):
                past_date_by_w[w] = trading_dates[-1 - w].isoformat()

        table: list[ReturnRow] = []
        for code, closes in close_by_code_date.items():
            if latest_s not in closes:
                continue
            latest_close = closes[latest_s]

            returns: dict[int, float | None] = {}
            for w in windows:
                past_s = past_date_by_w.get(w)
                if not past_s or past_s not in closes:
                    returns[w] = None
                    continue
                past_close = closes[past_s]
                if past_close == 0:
                    returns[w] = None
                else:
                    returns[w] = (latest_close / past_close - 1.0) * 100.0

            table.append(
                ReturnRow(
                    code=code,
                    name=name_by_code.get(code, ""),
                    close=latest_close,
                    returns=returns,
                )
            )

        def sort_key_fn(r: ReturnRow):
            """Sort by selected-period return, placing missing values last."""
            v = r.returns.get(sort_days)
            if v is None:
                return (1, 0.0, r.code)
            return (0, -float(v), r.code)

        table.sort(key=sort_key_fn)

        return render_template(
            "gainers.html",
            asof=asof,
            windows=windows,
            sort_days=sort_days,
            rows=table,
            synced_flag=synced_flag,
        )

    @app.get("/api/stocks/search")
    def stocks_search_api():
        """Return matching stock codes and names for autocomplete."""
        q = (request.args.get("q") or "").strip()
        if not q:
            return jsonify({"items": []})
        with db_session(db_path) as conn:
            items = search_stocks(conn, q, limit=15)
        return jsonify({"items": items})

    @app.get("/kline")
    def kline():
        """Render a stock's candlestick chart, moving averages, and trades."""
        asof = get_db_latest_date()
        query = (request.args.get("code") or "").strip()
        allowed_inds = {key for key, _ in KLINE_INDICATOR_OPTIONS}
        selected_indicators = [
            ind.strip().lower()
            for ind in request.args.getlist("ind")
            if ind.strip().lower() in allowed_inds
        ]
        # Preserve unique order
        selected_indicators = list(dict.fromkeys(selected_indicators))
        selected_set = set(selected_indicators)
        code = ""
        name = None
        candidates: list[dict[str, str]] = []
        plot_json = None
        risk_metrics = None
        institution_rows = []
        inst_chart_rows = []
        margin_rows = []
        margin_summary = None
        tdcc_rows = []

        if query:
            with db_session(db_path) as conn:
                resolved_code, resolved_name = resolve_watchlist_code(
                    conn, query
                )
                if resolved_code:
                    code = resolved_code
                    name = resolved_name
                else:
                    candidates = search_stocks(conn, query, limit=30)
                    if len(candidates) == 1:
                        code = candidates[0]["code"]
                        name = candidates[0]["name"]
                        candidates = []

                bars = (
                    get_last_n_bars_for_code(conn, code, 61) if code else []
                )
                if code and not name:
                    name = get_code_name(conn, code)
                if code:
                    inst_chart_rows = select_institution_trades_for_code(
                        conn, code=code, days=61
                    )
                    institution_rows = inst_chart_rows[:10]
                    margin_rows = select_stock_margin_for_code(
                        conn, code=code, days=10
                    )
                    margin_summary = _summarize_margin_rows(margin_rows)
                    tdcc_rows = select_tdcc_for_code(conn, code=code, limit=10)

                # Best-effort OTC (TPEX) backfill: only when we already know this
                # code is TPEX and DB bars are insufficient.
                if code and len(bars) < 61:
                    row = conn.execute(
                        "SELECT market FROM bars WHERE code=? ORDER BY date DESC LIMIT 1",
                        (code,),
                    ).fetchone()
                    is_tpex = bool(row and str(row["market"]) == "TPEX")
                    if is_tpex:
                        try:
                            from otc_backfill import backfill_otc_ohlcv

                            end_date = asof or dt.date.today()
                            # Collect 60 display bars plus a prior-close anchor.
                            start_date = end_date - dt.timedelta(days=365)
                            name_by_code = {code: name or ""}

                            grouped = backfill_otc_ohlcv(
                                [code],
                                start_date=start_date,
                                end_date=end_date,
                                name_by_code=name_by_code,
                                chunk_size=1,
                                chunk_delay=0.0,
                            )
                            extra = [
                                b
                                for day_bars in grouped.values()
                                for b in day_bars
                            ]
                            if extra:
                                upsert_bars_partial(conn, extra)
                                bars = get_last_n_bars_for_code(conn, code, 61)
                                if not name:
                                    name = get_code_name(conn, code)
                        except Exception:
                            # If backfill fails (no internet, rate limit, missing deps),
                            # we still render whatever data we have.
                            pass

                if bars:
                    risk_metrics = calculate_stock_risk(bars[-60:])

            if bars:
                import plotly.graph_objects as go
                from plotly.subplots import make_subplots

                chart_bars = bars[-60:]
                x = [b.date for b in chart_bars]
                o = [b.open for b in chart_bars]
                h = [b.high for b in chart_bars]
                lows = [b.low for b in chart_bars]
                c = [b.close for b in chart_bars]
                v = [b.volume for b in chart_bars]
                previous_close = (
                    bars[-61].close if len(bars) > len(chart_bars) else None
                )
                daily_change_labels, daily_directions = _daily_change_info(
                    o, c, previous_close=previous_close
                )

                def ma_line(window: int):
                    """Build the daily moving-average series for one window."""
                    out = []
                    for i in range(len(c)):
                        seg = c[: i + 1]
                        m = _ma(seg, window)
                        out.append(m)
                    return out

                ma5 = ma_line(5)
                ma10 = ma_line(10)
                ma20 = ma_line(20)
                ma60 = ma_line(60)

                full_h = [b.high for b in bars]
                full_l = [b.low for b in bars]
                full_c = [b.close for b in bars]
                tail_n = len(chart_bars)

                extra_panels = [
                    panel
                    for panel in ("inst", "macd", "kd", "rsi")
                    if panel in selected_set
                ]
                row_weights = [3.2, 1.0] + [1.15] * len(extra_panels)
                total_weight = sum(row_weights)
                row_heights = [w / total_weight for w in row_weights]
                total_rows = len(row_weights)
                v_spacing = min(0.04, 0.25 / max(total_rows - 1, 1))

                fig = make_subplots(
                    rows=total_rows,
                    cols=1,
                    shared_xaxes=True,
                    vertical_spacing=v_spacing,
                    row_heights=row_heights,
                )

                for direction, trace_name in (
                    (1, "上漲K棒"),
                    (-1, "下跌K棒"),
                    (0, "平盤K棒"),
                ):
                    mask = [
                        item_direction == direction
                        for item_direction in daily_directions
                    ]
                    if not any(mask):
                        continue
                    color = DAILY_DIRECTION_COLORS[direction]
                    fig.add_trace(
                        go.Candlestick(
                            x=x,
                            open=[
                                value if include else None
                                for value, include in zip(o, mask, strict=True)
                            ],
                            high=[
                                value if include else None
                                for value, include in zip(h, mask, strict=True)
                            ],
                            low=[
                                value if include else None
                                for value, include in zip(
                                    lows, mask, strict=True
                                )
                            ],
                            close=[
                                value if include else None
                                for value, include in zip(c, mask, strict=True)
                            ],
                            hovertext=[
                                f"漲跌幅 {label}"
                                for label in daily_change_labels
                            ],
                            name=trace_name,
                            increasing_line_color=color,
                            increasing_fillcolor=color,
                            decreasing_line_color=color,
                            decreasing_fillcolor=color,
                            hoverinfo=CANDLE_HOVER_INFO,
                        ),
                        row=1,
                        col=1,
                    )
                fig.add_trace(
                    go.Scatter(x=x, y=ma5, mode="lines", name="MA5"),
                    row=1,
                    col=1,
                )
                fig.add_trace(
                    go.Scatter(x=x, y=ma10, mode="lines", name="MA10"),
                    row=1,
                    col=1,
                )
                fig.add_trace(
                    go.Scatter(x=x, y=ma20, mode="lines", name="MA20"),
                    row=1,
                    col=1,
                )
                fig.add_trace(
                    go.Scatter(x=x, y=ma60, mode="lines", name="MA60"),
                    row=1,
                    col=1,
                )

                if "bb" in selected_set:
                    bb = calculate_bollinger_bands(full_c, period=20, num_std=2.0)
                    bb_upper = bb["upper"][-tail_n:]
                    bb_mid = bb["mid"][-tail_n:]
                    bb_lower = bb["lower"][-tail_n:]
                    fig.add_trace(
                        go.Scatter(
                            x=x,
                            y=bb_upper,
                            mode="lines",
                            name="BB上軌",
                            line=dict(color="rgba(65,105,225,0.65)", width=1, dash="dash"),
                        ),
                        row=1,
                        col=1,
                    )
                    fig.add_trace(
                        go.Scatter(
                            x=x,
                            y=bb_lower,
                            mode="lines",
                            name="BB下軌",
                            line=dict(color="rgba(65,105,225,0.65)", width=1, dash="dash"),
                            fill="tonexty",
                            fillcolor="rgba(65,105,225,0.08)",
                        ),
                        row=1,
                        col=1,
                    )
                    fig.add_trace(
                        go.Scatter(
                            x=x,
                            y=bb_mid,
                            mode="lines",
                            name="BB中軌",
                            line=dict(color="rgba(100,100,100,0.6)", width=1, dash="dot"),
                        ),
                        row=1,
                        col=1,
                    )

                fig.update_yaxes(title_text="價格", row=1, col=1)

                # 量：上漲紅、下跌綠
                colors = [
                    DAILY_DIRECTION_COLORS[direction]
                    for direction in daily_directions
                ]
                fig.add_trace(
                    go.Bar(x=x, y=v, marker_color=colors, name="成交量"),
                    row=2,
                    col=1,
                )
                fig.update_yaxes(title_text="成交量", row=2, col=1)

                for panel_idx, panel in enumerate(extra_panels, start=3):
                    if panel == "inst":
                        inst_by_date = {
                            str(r["date"]): r for r in inst_chart_rows
                        }
                        f_vals = []
                        t_vals = []
                        d_vals = []
                        tot_vals = []
                        for dt_val in x:
                            rec = inst_by_date.get(dt_val.isoformat())
                            if rec is None:
                                f_vals.append(None)
                                t_vals.append(None)
                                d_vals.append(None)
                                tot_vals.append(None)
                            else:
                                f_vals.append(int(rec["foreign_net"]) / 1000.0)
                                t_vals.append(int(rec["trust_net"]) / 1000.0)
                                d_vals.append(int(rec["dealer_net"]) / 1000.0)
                                tot_vals.append(int(rec["total_net"]) / 1000.0)
                        fig.add_trace(
                            go.Bar(
                                x=x,
                                y=f_vals,
                                name="外資(張)",
                                marker_color="rgba(31,119,180,0.75)",
                            ),
                            row=panel_idx,
                            col=1,
                        )
                        fig.add_trace(
                            go.Bar(
                                x=x,
                                y=t_vals,
                                name="投信(張)",
                                marker_color="rgba(255,127,14,0.8)",
                            ),
                            row=panel_idx,
                            col=1,
                        )
                        fig.add_trace(
                            go.Bar(
                                x=x,
                                y=d_vals,
                                name="自營商(張)",
                                marker_color="rgba(148,103,189,0.75)",
                            ),
                            row=panel_idx,
                            col=1,
                        )
                        fig.add_trace(
                            go.Scatter(
                                x=x,
                                y=tot_vals,
                                mode="lines",
                                name="三大合計(張)",
                                line=dict(color="#111", width=1.4),
                            ),
                            row=panel_idx,
                            col=1,
                        )
                        fig.add_hline(
                            y=0,
                            line_width=1,
                            line_color="#999",
                            row=panel_idx,
                            col=1,
                        )
                        fig.update_yaxes(
                            title_text="法人(張)", row=panel_idx, col=1
                        )
                    elif panel == "macd":
                        macd = calculate_macd(full_c, fast=12, slow=26, signal=9)
                        dif = macd["dif"][-tail_n:]
                        dea = macd["dea"][-tail_n:]
                        hist = macd["hist"][-tail_n:]
                        hist_colors = [
                            "#d62728" if (val is not None and val >= 0) else "#2ca02c"
                            for val in hist
                        ]
                        fig.add_trace(
                            go.Bar(
                                x=x,
                                y=hist,
                                name="MACD柱",
                                marker_color=hist_colors,
                                opacity=0.7,
                            ),
                            row=panel_idx,
                            col=1,
                        )
                        fig.add_trace(
                            go.Scatter(
                                x=x,
                                y=dif,
                                mode="lines",
                                name="DIF",
                                line=dict(color="#1f77b4", width=1.4),
                            ),
                            row=panel_idx,
                            col=1,
                        )
                        fig.add_trace(
                            go.Scatter(
                                x=x,
                                y=dea,
                                mode="lines",
                                name="DEA",
                                line=dict(color="#ff7f0e", width=1.4),
                            ),
                            row=panel_idx,
                            col=1,
                        )
                        fig.add_hline(
                            y=0,
                            line_width=1,
                            line_color="#999",
                            row=panel_idx,
                            col=1,
                        )
                        fig.update_yaxes(
                            title_text="MACD", row=panel_idx, col=1
                        )
                    elif panel == "kd":
                        kd = calculate_kd(full_h, full_l, full_c, period=9)
                        k_vals = kd["k"][-tail_n:]
                        d_vals = kd["d"][-tail_n:]
                        fig.add_trace(
                            go.Scatter(
                                x=x,
                                y=k_vals,
                                mode="lines",
                                name="K(9)",
                                line=dict(color="#ff7f0e", width=1.4),
                            ),
                            row=panel_idx,
                            col=1,
                        )
                        fig.add_trace(
                            go.Scatter(
                                x=x,
                                y=d_vals,
                                mode="lines",
                                name="D(9)",
                                line=dict(color="#9467bd", width=1.4),
                            ),
                            row=panel_idx,
                            col=1,
                        )
                        for level in (20, 80):
                            fig.add_hline(
                                y=level,
                                line_width=1,
                                line_dash="dash",
                                line_color="#aaa",
                                row=panel_idx,
                                col=1,
                            )
                        fig.update_yaxes(
                            title_text="KD",
                            range=[0, 100],
                            row=panel_idx,
                            col=1,
                        )
                    elif panel == "rsi":
                        rsi = calculate_rsi(full_c, period=14)[-tail_n:]
                        fig.add_trace(
                            go.Scatter(
                                x=x,
                                y=rsi,
                                mode="lines",
                                name="RSI(14)",
                                line=dict(color="#17becf", width=1.5),
                            ),
                            row=panel_idx,
                            col=1,
                        )
                        for level in (30, 70):
                            fig.add_hline(
                                y=level,
                                line_width=1,
                                line_dash="dash",
                                line_color="#aaa",
                                row=panel_idx,
                                col=1,
                            )
                        fig.update_yaxes(
                            title_text="RSI",
                            range=[0, 100],
                            row=panel_idx,
                            col=1,
                        )

                fig.update_layout(
                    xaxis_rangeslider_visible=False,
                    barmode="relative",
                    height=660 + 180 * len(extra_panels),
                    margin=dict(l=55, r=20, t=55, b=30),
                    legend=dict(
                        orientation="h",
                        yanchor="bottom",
                        y=1.01,
                        xanchor="left",
                        x=0,
                    ),
                )

                plot_json = fig.to_json()

        return render_template(
            "kline.html",
            asof=asof,
            query=query,
            code=code,
            name=name,
            candidates=candidates,
            indicator_options=KLINE_INDICATOR_OPTIONS,
            selected_indicators=selected_indicators,
            plot_json=plot_json,
            risk_metrics=risk_metrics,
            institution_rows=institution_rows,
            margin_rows=margin_rows,
            margin_summary=margin_summary,
            tdcc_rows=tdcc_rows,
        )

    @app.route("/watchlist", methods=["GET", "POST"])
    def watchlist():
        """Manage the watchlist and render each stock's chart and trade data."""
        error = None
        if request.method == "POST":
            action = (request.form.get("action") or "").strip()
            code = (request.form.get("code") or "").strip()
            with db_session(db_path) as conn:
                if action == "delete":
                    delete_watchlist_code(conn, code)
                elif action == "add":
                    code, name = resolve_watchlist_code(conn, code)
                    if not code or not name:
                        error = "找不到此股票代號或名稱，請確認後再試。"
                    else:
                        add_watchlist_code(conn, code, name)
            if error is None:
                return redirect(url_for("watchlist"))

        asof = get_db_latest_date()
        cards = []
        with db_session(db_path) as conn:
            for item in list_watchlist(conn):
                code = str(item["code"])
                name = str(item["name"])
                bars = get_last_n_bars_for_code(conn, code, 61)
                institution_rows = select_institution_trades_for_code(
                    conn, code=code, days=10
                )
                margin_rows = select_stock_margin_for_code(
                    conn, code=code, days=10
                )
                margin_summary = _summarize_margin_rows(margin_rows)
                plot_json = None
                if bars:
                    import plotly.graph_objects as go
                    from plotly.subplots import make_subplots

                    chart_bars = bars[-60:]
                    x = [b.date for b in chart_bars]
                    o = [b.open for b in chart_bars]
                    h = [b.high for b in chart_bars]
                    lows = [b.low for b in chart_bars]
                    closes = [b.close for b in chart_bars]
                    v = [b.volume for b in chart_bars]
                    previous_close = (
                        bars[-61].close
                        if len(bars) > len(chart_bars)
                        else None
                    )
                    daily_change_labels, daily_directions = (
                        _daily_change_info(
                            o, closes, previous_close=previous_close
                        )
                    )

                    fig = make_subplots(
                        rows=2,
                        cols=1,
                        shared_xaxes=True,
                        vertical_spacing=0.06,
                        row_heights=[0.7, 0.3],
                    )
                    for direction, trace_name in (
                        (1, "上漲K棒"),
                        (-1, "下跌K棒"),
                        (0, "平盤K棒"),
                    ):
                        mask = [
                            item_direction == direction
                            for item_direction in daily_directions
                        ]
                        if not any(mask):
                            continue
                        color = DAILY_DIRECTION_COLORS[direction]
                        fig.add_trace(
                            go.Candlestick(
                                x=x,
                                open=[
                                    value if include else None
                                    for value, include in zip(
                                        o, mask, strict=True
                                    )
                                ],
                                high=[
                                    value if include else None
                                    for value, include in zip(
                                        h, mask, strict=True
                                    )
                                ],
                                low=[
                                    value if include else None
                                    for value, include in zip(
                                        lows, mask, strict=True
                                    )
                                ],
                                close=[
                                    value if include else None
                                    for value, include in zip(
                                        closes, mask, strict=True
                                    )
                                ],
                                hovertext=[
                                    f"漲跌幅 {label}"
                                    for label in daily_change_labels
                                ],
                                name=trace_name,
                                increasing_line_color=color,
                                increasing_fillcolor=color,
                                decreasing_line_color=color,
                                decreasing_fillcolor=color,
                                hoverinfo=CANDLE_HOVER_INFO,
                            ),
                            row=1,
                            col=1,
                        )
                    for window in (5, 10, 20, 60):
                        ma_values = []
                        for index in range(len(closes)):
                            ma_values.append(_ma(closes[: index + 1], window))
                        fig.add_trace(
                            go.Scatter(
                                x=x,
                                y=ma_values,
                                mode="lines",
                                name=f"MA{window}",
                            ),
                            row=1,
                            col=1,
                        )
                    colors = [
                        DAILY_DIRECTION_COLORS[direction]
                        for direction in daily_directions
                    ]
                    fig.add_trace(
                        go.Bar(x=x, y=v, marker_color=colors, name="成交量"),
                        row=2,
                        col=1,
                    )
                    fig.update_layout(
                        xaxis_rangeslider_visible=False,
                        height=600,
                        margin=dict(l=40, r=20, t=40, b=30),
                        legend=dict(orientation="h"),
                    )
                    plot_json = fig.to_json()

                cards.append(
                    {
                        "code": code,
                        "name": name,
                        "plot_json": plot_json,
                        "institution_rows": institution_rows,
                        "margin_rows": margin_rows,
                        "margin_summary": margin_summary,
                    }
                )

        return render_template(
            "watchlist.html", asof=asof, cards=cards, error=error
        )

    @app.get("/near-ma")
    def near_ma():
        """Filter stocks whose closing prices are near selected averages."""
        asof = get_db_latest_date()
        sort_key = request.args.get("sort", "d20")
        threshold_pct = float(request.args.get("threshold", "1.0"))

        # 我們固定這三個 MA
        windows = [5, 20, 60]

        with db_session(db_path) as conn:
            rows = select_closes_for_last_n_trading_days(conn, 60)

        if not rows:
            return render_template(
                "near_ma.html",
                asof=None,
                threshold_pct=threshold_pct,
                rows=[],
                sort_key=sort_key,
            )

        # code -> closes (by date asc)
        closes_by_code: dict[str, list[float]] = {}
        name_by_code: dict[str, str] = {}
        for r in rows:
            code = str(r["code"])
            name_by_code[code] = str(r["name"])
            closes_by_code.setdefault(code, []).append(float(r["close"]))

        table = []
        for code, closes in closes_by_code.items():
            if not closes:
                continue
            close = closes[-1]

            ma = {w: _ma(closes, w) for w in windows}
            dist = {}
            for w in windows:
                if ma[w] is None or ma[w] == 0:
                    dist[w] = None
                else:
                    dist[w] = abs(close - float(ma[w])) / float(ma[w]) * 100.0

            # 任一個 MA 距離 <= threshold 就列出
            if not any(
                (dist[w] is not None and dist[w] <= threshold_pct)
                for w in windows
            ):
                continue

            table.append(
                {
                    "code": code,
                    "name": name_by_code.get(code, ""),
                    "close": close,
                    "ma5": ma[5],
                    "ma20": ma[20],
                    "ma60": ma[60],
                    "d5": dist[5],
                    "d20": dist[20],
                    "d60": dist[60],
                }
            )

        valid_sort = {"code", "close", "d5", "d20", "d60"}
        if sort_key not in valid_sort:
            sort_key = "d20"

        def key_fn(r):
            """Sort moving-average results by the requested column."""
            v = r.get(sort_key)
            if v is None:
                return (1, 0)
            if sort_key in {"d5", "d20", "d60"}:
                return (0, float(v))  # 距離越小越前
            if sort_key == "close":
                return (0, -float(v))
            return (0, str(v))

        table.sort(key=key_fn)

        return render_template(
            "near_ma.html",
            asof=asof,
            threshold_pct=threshold_pct,
            rows=table,
            sort_key=sort_key,
        )

    @app.get("/revenue")
    def revenue():
        """Query monthly revenue with industry filtering and column sorting."""
        markets = [
            {"value": "tse", "label": "上市"},
            {"value": "otc", "label": "上櫃"},
            {"value": "rotc", "label": "興櫃"},
        ]
        market_values = {m["value"] for m in markets}

        sort_columns = [
            "當月營收",
            "上月營收",
            "去年當月營收",
            "上月比較增減(%)",
            "去年同月增減(%)",
            "當月累計營收",
            "去年累計營收",
            "前期比較增減(%)",
        ]

        year_q = (request.args.get("year") or "").strip()
        month_q = (request.args.get("month") or "").strip()
        market = (request.args.get("market") or "tse").strip().lower()
        industry_q = (request.args.get("industry") or "").strip()
        sort = (request.args.get("sort") or "當月營收").strip()
        order = (request.args.get("order") or "desc").strip().lower()

        if market not in market_values:
            market = "tse"
        if sort not in sort_columns:
            sort = "當月營收"
        if order not in {"asc", "desc"}:
            order = "desc"

        # 初次進頁面：只顯示表單（不自動抓資料）
        if not year_q or not month_q:
            y0, m0 = _month_default()
            return render_template(
                "revenue.html",
                title="月營收",
                year=y0,
                month=m0,
                market=market,
                markets=markets,
                industry=industry_q,
                industries=[],
                sort=sort,
                order=order,
                sort_columns=sort_columns,
                columns=[],
                numeric_columns=set(sort_columns),
                rows=[],
                meta=None,
                note="請輸入年份/月份後查詢；若 revenue 目錄已有 CSV 會直接讀快取。",
                error=None,
            )

        error = None
        note = None
        meta = None
        rows_out: list[dict[str, str]] = []
        industries: list[str] = []
        columns: list[str] = []

        try:
            year_i = int(year_q)
            month_i = int(month_q)
            _, ad_year = MonthlyRevenueExporter._normalize_year(year_i)
            month_i = MonthlyRevenueExporter._normalize_month(month_i)

            revenue_dir = os.path.join(BASE_DIR, "revenue")
            os.makedirs(revenue_dir, exist_ok=True)
            csv_name = f"{market}_{ad_year}_{month_i:02d}.csv"
            csv_path = os.path.join(revenue_dir, csv_name)

            from_cache = os.path.exists(csv_path)
            if not from_cache:
                exporter = MonthlyRevenueExporter(out_dir=revenue_dir)
                csv_path = exporter.fetch_and_save(
                    year=year_i, month=month_i, market=market
                )  # type: ignore[arg-type]
                note = "已下載並快取到 revenue/；下次查詢同年月會直接讀 CSV。"
            else:
                note = "已從 revenue/ 快取讀取（未重新抓取）。"

            meta = os.path.basename(csv_path)
            df = pd.read_csv(csv_path)

            if "公司代號" in df.columns:
                codes = df["公司代號"].astype(str).str.strip()
                df["產業"] = codes.map(lambda c: industry_map.get(c, "未知"))
            else:
                df["產業"] = "未知"

            # 產業下拉：依本次檔案出現的產業列出（含 未知）
            try:
                uniq = [str(x) for x in df["產業"].dropna().unique().tolist()]
                uniq = [x for x in uniq if x]
                industries = sorted(uniq)
            except Exception:
                industries = []

            if industry_q:
                df = df[df["產業"] == industry_q]

            # 排序：只允許指定欄位（若該 CSV 沒有該欄則不排序）
            ascending = order == "asc"
            if sort in df.columns:
                by = [sort]
                asc_list = [ascending]
                if "公司代號" in df.columns:
                    by.append("公司代號")
                    asc_list.append(True)
                df = df.sort_values(
                    by=by, ascending=asc_list, na_position="last"
                )

            base_cols = [
                c for c in ["公司代號", "公司名稱", "產業"] if c in df.columns
            ]
            data_cols = [c for c in sort_columns if c in df.columns]
            columns = base_cols + data_cols

            for _, r in df.iterrows():
                out: dict[str, str] = {}
                for c in columns:
                    out[c] = _format_cell(c, r.get(c))
                rows_out.append(out)
        except Exception as exc:  # noqa: BLE001
            error = str(exc)

        return render_template(
            "revenue.html",
            title="月營收",
            year=year_q,
            month=month_q,
            market=market,
            markets=markets,
            industry=industry_q,
            industries=industries,
            sort=sort,
            order=order,
            sort_columns=sort_columns,
            columns=columns,
            numeric_columns=set(sort_columns),
            rows=rows_out,
            meta=meta,
            note=note,
            error=error,
        )

    @app.get("/turnover")
    def turnover():
        """Render the stock turnover ranking.

        The score is the sum of closing prices times the sum of trading
        volumes over N trading days, divided by N.
        """

        asof = get_db_latest_date()
        days = int(request.args.get("days", "5"))
        windows = [1, 5, 10, 20, 30]
        if days not in windows:
            days = 5

        limit = int(request.args.get("limit", "200"))
        if limit <= 0:
            limit = 200

        if not asof:
            return render_template(
                "turnover.html",
                title="成交值排行",
                asof=None,
                days=days,
                windows=windows,
                used_dates=[],
                rows=[],
                limit=limit,
            )

        with db_session(db_path) as conn:
            rows, used_dates = _turnover_rank(conn, days=days, limit=limit)

        return render_template(
            "turnover.html",
            title="成交值排行",
            asof=asof,
            days=days,
            windows=windows,
            used_dates=used_dates,
            rows=rows,
            limit=limit,
        )

    @app.get("/vol-up")
    def vol_up():
        """Render stocks ranked by recent volume growth over prior periods."""
        asof = get_db_latest_date()
        days = int(request.args.get("days", "5"))
        windows = [1, 3, 5, 10, 15]
        if days not in windows:
            days = 5

        limit = int(request.args.get("limit", "200"))
        if limit <= 0:
            limit = 200

        if not asof:
            return render_template(
                "vol_up.html",
                title="量能提升排行",
                asof=None,
                days=days,
                windows=windows,
                older_dates=[],
                recent_dates=[],
                rows=[],
                limit=limit,
            )

        with db_session(db_path) as conn:
            rows, older_dates, recent_dates = _volume_up_rank(
                conn, days=days, limit=limit
            )

        return render_template(
            "vol_up.html",
            title="量能提升排行",
            asof=asof,
            days=days,
            windows=windows,
            older_dates=older_dates,
            recent_dates=recent_dates,
            rows=rows,
            limit=limit,
        )

    @app.get("/inst")
    def inst_rank():
        """Render listed-stock institutional net-buy rankings by date range."""

        asof = get_db_latest_date()
        days = int(request.args.get("days", "1"))
        inst = (
            (request.args.get("inst", "foreign") or "foreign").strip().lower()
        )

        windows = [1, 5, 20, 30]
        inst_options = [
            ("foreign", "外資"),
            ("trust", "投信"),
            ("dealer", "自營商"),
            ("total", "三大合計"),
        ]
        inst_allowed = {k for k, _ in inst_options}

        if days not in windows:
            days = 1
        if inst not in inst_allowed:
            inst = "foreign"

        with db_session(db_path) as conn:
            raw_rows, used_dates = select_institution_net_buy_rank(
                conn, days=days, inst=inst, limit=200
            )

        rows = [
            {
                "code": str(r["code"]),
                "name": str(r["name"]),
                "net": int(r["net"]),
            }
            for r in raw_rows
        ]

        return render_template(
            "inst.html",
            asof=asof,
            days=days,
            inst=inst,
            windows=windows,
            inst_options=inst_options,
            used_dates=used_dates,
            rows=rows,
        )

    @app.get("/inst-otc")
    def inst_rank_otc():
        """Render OTC institutional net-buy rankings by date range."""

        asof = get_db_latest_date()
        days = int(request.args.get("days", "1"))
        inst = (
            (request.args.get("inst", "foreign") or "foreign").strip().lower()
        )

        windows = [1, 5, 20, 30]
        inst_options = [
            ("foreign", "外資"),
            ("trust", "投信"),
            ("dealer", "自營商"),
            ("total", "三大合計"),
            ("foreign_trust", "外資+投信"),
        ]
        inst_allowed = {k for k, _ in inst_options}

        if days not in windows:
            days = 1
        if inst not in inst_allowed:
            inst = "foreign"

        with db_session(db_path) as conn:
            raw_rows, used_dates = select_institution_net_buy_rank_full(
                conn, days=days, inst=inst, market="TPEX", limit=200
            )

        rows = [
            {
                "code": str(r["code"]),
                "name": str(r["name"]),
                "foreign_net": int(r["foreign_net"]),
                "trust_net": int(r["trust_net"]),
                "dealer_net": int(r["dealer_net"]),
                "total_net": int(r["total_net"]),
                "sort_net": int(r["sort_net"]),
            }
            for r in raw_rows
        ]

        return render_template(
            "inst_otc.html",
            asof=asof,
            days=days,
            inst=inst,
            windows=windows,
            inst_options=inst_options,
            used_dates=used_dates,
            rows=rows,
        )

    @app.get("/strategy")
    def strategy():
        """Filter stocks by selected criteria combined with logical AND."""

        asof = get_db_latest_date()
        with db_session(db_path) as conn:
            market_context = _build_market_context(conn)

        def to_int(value: str | None) -> int | None:
            """Parse a positive integer query value, or return None."""
            if value is None:
                return None
            s = str(value).strip()
            if not s:
                return None
            try:
                v = int(s)
            except ValueError:
                return None
            return v if v > 0 else None

        def to_nonneg_float(value: str | None) -> float | None:
            """Parse a non-negative float query value, or return None."""
            if value is None:
                return None
            s = str(value).strip()
            if not s:
                return None
            try:
                v = float(s)
            except ValueError:
                return None
            return v if v >= 0 else None

        def to_float(value: str | None) -> float | None:
            """Parse any finite float query value, or return None."""
            if value is None:
                return None
            s = str(value).strip()
            if not s:
                return None
            try:
                v = float(s)
            except ValueError:
                return None
            return v if math.isfinite(v) else None

        n_days = to_int(request.args.get("n_days"))
        n_topk = to_int(request.args.get("n_topk"))
        m_days = to_int(request.args.get("m_days"))
        m_topk = to_int(request.args.get("m_topk"))
        c_days = to_int(request.args.get("c_days"))
        inst = (request.args.get("inst") or "").strip().lower() or None
        cap_topl = to_int(request.args.get("cap_topl"))
        v_days = to_int(request.args.get("v_days"))
        v_topk = to_int(request.args.get("v_topk"))
        t_days = to_int(request.args.get("t_days"))
        t_topk = to_int(request.args.get("t_topk"))
        margin_days = to_int(request.args.get("margin_days"))
        margin_dir = (request.args.get("margin_dir") or "").strip().lower()
        min_short_ratio = to_nonneg_float(request.args.get("min_short_ratio"))
        tdcc_tier = (request.args.get("tdcc_tier") or "").strip()
        if tdcc_tier not in {"400", "1000"}:
            tdcc_tier = ""
        tdcc_weeks = to_int(request.args.get("tdcc_weeks"))
        tdcc_min_diff = to_nonneg_float(request.args.get("tdcc_min_diff"))
        max_vol_20d = to_nonneg_float(request.args.get("max_vol_20d"))
        min_atr_pct = to_nonneg_float(request.args.get("min_atr_pct"))
        max_atr_pct = to_nonneg_float(request.args.get("max_atr_pct"))
        min_dd_20d = to_float(request.args.get("min_dd_20d"))
        active_preset = (request.args.get("preset") or "").strip()
        market_regime = (
            (request.args.get("market_regime") or "").strip().lower()
        )

        margin_dir_options = [
            ("decrease", "融資減少（籌碼沉澱）"),
            ("increase", "融資增加"),
        ]
        if margin_dir not in {key for key, _ in margin_dir_options}:
            margin_dir = ""

        vol_windows = [1, 3, 5, 10, 15]
        if v_days is not None and v_days not in vol_windows:
            v_days = None

        turn_windows = [1, 5, 10, 20, 30]
        if t_days is not None and t_days not in turn_windows:
            t_days = None

        inst_options = [
            ("foreign", "外資"),
            ("trust", "投信"),
            ("dealer", "自營商"),
            ("foreign_trust", "外資+投信"),
        ]
        inst_allowed = {k for k, _ in inst_options}
        if inst is not None and inst not in inst_allowed:
            inst = None

        regime_options = [
            ("bullish", "多頭"),
            ("mixed", "混合"),
            ("weak", "弱勢"),
        ]
        if market_regime not in {key for key, _ in regime_options}:
            market_regime = ""

        results: list[dict[str, object]] = []
        used = {
            "returns": bool(n_days and n_topk and asof),
            "turn": bool(t_days and t_topk and asof),
            "vol": bool(v_days and v_topk and asof),
            "inst": bool(m_days and m_topk and inst and asof),
            "inst_consecutive": bool(c_days and inst and asof),
            "cap": bool(cap_topl),
            "margin_change": bool(margin_days and margin_dir),
            "short_ratio": bool(min_short_ratio is not None),
            "tdcc": bool(tdcc_tier),
            "risk": bool(
                asof
                and (
                    max_vol_20d is not None
                    or min_atr_pct is not None
                    or max_atr_pct is not None
                    or min_dd_20d is not None
                )
            ),
            "market_regime": bool(market_regime),
        }

        has_stock_condition = any(
            value for key, value in used.items() if key != "market_regime"
        )
        if not any(used.values()) or (
            used["market_regime"] and not has_stock_condition
        ):
            return render_template(
                "strategy.html",
                asof=asof,
                n_days=n_days,
                n_topk=n_topk,
                m_days=m_days,
                m_topk=m_topk,
                c_days=c_days,
                inst=inst,
                cap_topl=cap_topl,
                v_days=v_days,
                v_topk=v_topk,
                vol_windows=vol_windows,
                t_days=t_days,
                t_topk=t_topk,
                turn_windows=turn_windows,
                margin_days=margin_days,
                margin_dir=margin_dir,
                margin_dir_options=margin_dir_options,
                min_short_ratio=min_short_ratio,
                tdcc_tier=tdcc_tier,
                tdcc_weeks=tdcc_weeks,
                tdcc_min_diff=tdcc_min_diff,
                max_vol_20d=max_vol_20d,
                min_atr_pct=min_atr_pct,
                max_atr_pct=max_atr_pct,
                min_dd_20d=min_dd_20d,
                presets=STRATEGY_PRESETS,
                active_preset=active_preset,
                inst_options=inst_options,
                market_context=market_context,
                market_regime=market_regime,
                regime_options=regime_options,
                used=used,
                rows=[],
                note=(
                    "大盤狀態需搭配至少一個個股條件。"
                    if used["market_regime"]
                    else "請至少選一個條件（漲幅 / 成交值 / 量能提升 / 法人買超 / 融資融券 / 集保大戶 / 市值）。"
                ),
            )

        with db_session(db_path) as conn:
            code_set: set[str] | None = None
            metrics: dict[str, dict[str, object]] = {}
            hard_fail = False

            # 1) 漲幅 TopK（N 交易日）
            if used["returns"] and n_days and n_topk and asof:
                trading_dates = list_trading_dates(conn, desc=False)
                if not trading_dates or len(trading_dates) < (n_days + 1):
                    hard_fail = True
                else:
                    latest = trading_dates[-1]
                    past = trading_dates[-1 - n_days]
                    rows2 = select_closes_for_dates(conn, [latest, past])

                    close_by_code_date: dict[str, dict[str, float]] = {}
                    name_by_code: dict[str, str] = {}
                    for r in rows2:
                        code = str(r["code"])
                        name_by_code[code] = str(r["name"])
                        close_by_code_date.setdefault(code, {})[
                            str(r["date"])
                        ] = float(r["close"])

                    latest_s = latest.isoformat()
                    past_s = past.isoformat()
                    rank = []
                    for code, closes in close_by_code_date.items():
                        if latest_s not in closes or past_s not in closes:
                            continue
                        past_close = float(closes[past_s])
                        if past_close == 0:
                            continue
                        latest_close = float(closes[latest_s])
                        ret = (latest_close / past_close - 1.0) * 100.0
                        rank.append((ret, code, name_by_code.get(code, "")))
                    rank.sort(key=lambda x: (-float(x[0]), x[1]))
                    rank = rank[:n_topk]

                    codes = {c for _, c, _ in rank}
                    code_set = (
                        codes if code_set is None else (code_set & codes)
                    )
                    for ret, code, name in rank:
                        metrics.setdefault(code, {})["name"] = name
                        metrics.setdefault(code, {})["ret_pct"] = float(ret)

            # 2) 成交量提升 TopK（V 天；近 2V 交易日）
            if used["vol"] and v_days and v_topk and asof:
                vol_rows, _older_dates, _recent_dates = _volume_up_rank(
                    conn, days=v_days, limit=v_topk
                )
                codes = {str(r["code"]) for r in vol_rows}
                code_set = codes if code_set is None else (code_set & codes)
                for r in vol_rows:
                    code = str(r["code"])
                    metrics.setdefault(code, {})["name"] = str(
                        r.get("name") or ""
                    )
                    metrics.setdefault(code, {})["vol_ratio"] = float(
                        r["ratio"]
                    )
                    metrics.setdefault(code, {})["vol_pct"] = float(r["pct"])

            # 3) 成交值 TopK（T 交易日）
            if used["turn"] and t_days and t_topk and asof:
                turn_rows, _used_dates2 = _turnover_rank(
                    conn, days=t_days, limit=t_topk
                )
                codes = {str(r["code"]) for r in turn_rows}
                code_set = codes if code_set is None else (code_set & codes)
                for r in turn_rows:
                    code = str(r["code"])
                    metrics.setdefault(code, {})["name"] = str(
                        r.get("name") or ""
                    )
                    metrics.setdefault(code, {})["turn_score"] = float(
                        r["score"]
                    )

            # 4) 法人買超 TopK（M 交易日）
            if used["inst"] and m_days and m_topk and inst:
                raw, _used_dates = select_institution_net_buy_rank(
                    conn, days=m_days, inst=inst, limit=m_topk
                )
                codes = {str(r["code"]) for r in raw}
                code_set = codes if code_set is None else (code_set & codes)
                for r in raw:
                    code = str(r["code"])
                    metrics.setdefault(code, {})["name"] = str(r["name"])
                    metrics.setdefault(code, {})["inst_net"] = int(r["net"])

            # 5) 法人連續買超（最近 C 個交易日）
            if used["inst_consecutive"] and c_days and inst:
                consecutive_rows = select_institution_consecutive_buy(
                    conn, days=c_days, inst=inst
                )
                codes = {str(r["code"]) for r in consecutive_rows}
                code_set = codes if code_set is None else (code_set & codes)
                for r in consecutive_rows:
                    code = str(r["code"])
                    metrics.setdefault(code, {})["name"] = str(r["name"])
                    metrics.setdefault(code, {})["inst_consecutive_days"] = (
                        int(r["consecutive_days"])
                    )

            # 6) 市值 TopL
            if used["cap"] and cap_topl:
                cap_date = latest_market_cap_date(conn)
                if not cap_date:
                    hard_fail = True
                else:
                    cap_raw = select_market_cap_top(
                        conn, asof_date=cap_date, limit=cap_topl
                    )
                    codes = {str(r["code"]) for r in cap_raw}
                    code_set = (
                        codes if code_set is None else (code_set & codes)
                    )
                    for r in cap_raw:
                        code = str(r["code"])
                        metrics.setdefault(code, {})["name"] = str(r["name"])
                        metrics.setdefault(code, {})["mcap"] = int(
                            r["market_cap"]
                        )

            # 7) 融資增減方向（近 N 個資券交易日）
            margin_data_missing = False
            if used["margin_change"] and margin_days and margin_dir:
                margin_rows_cand, margin_dates = (
                    select_margin_change_candidates(
                        conn, days=margin_days, direction=margin_dir
                    )
                )
                if len(margin_dates) < margin_days:
                    margin_data_missing = True
                    hard_fail = True
                else:
                    codes = {str(r["code"]) for r in margin_rows_cand}
                    code_set = (
                        codes if code_set is None else (code_set & codes)
                    )
                    for r in margin_rows_cand:
                        code = str(r["code"])
                        metrics.setdefault(code, {})["name"] = str(r["name"])
                        metrics.setdefault(code, {})[
                            "financing_change_sum"
                        ] = int(r["financing_change_sum"])
                        metrics.setdefault(code, {})["financing_balance"] = (
                            int(r["financing_balance"])
                        )
                        metrics.setdefault(code, {})["securities_balance"] = (
                            int(r["securities_balance"])
                        )
                        metrics.setdefault(code, {})["short_margin_ratio"] = (
                            r["short_margin_ratio"]
                        )

            # 8) 券資比 >= X%（最新資券交易日）
            if used["short_ratio"] and min_short_ratio is not None:
                short_rows_cand, short_date = (
                    select_short_margin_ratio_candidates(
                        conn, min_ratio_pct=min_short_ratio
                    )
                )
                if short_date is None:
                    margin_data_missing = True
                    hard_fail = True
                else:
                    codes = {str(r["code"]) for r in short_rows_cand}
                    code_set = (
                        codes if code_set is None else (code_set & codes)
                    )
                    for r in short_rows_cand:
                        code = str(r["code"])
                        metrics.setdefault(code, {})["name"] = str(r["name"])
                        metrics.setdefault(code, {})["financing_balance"] = (
                            int(r["financing_balance"])
                        )
                        metrics.setdefault(code, {})["securities_balance"] = (
                            int(r["securities_balance"])
                        )
                        metrics.setdefault(code, {})["short_margin_ratio"] = (
                            float(r["short_margin_ratio"])
                        )

            # 9) 集保大戶持股增加（400張 / 1000張以上）
            tdcc_data_missing = False
            if used["tdcc"] and tdcc_tier:
                eff_weeks = tdcc_weeks or 1
                tdcc_cand, tdcc_latest_d, tdcc_prev_d = select_tdcc_change_rank(
                    conn,
                    tier=tdcc_tier,
                    weeks=eff_weeks,
                    direction="increase",
                    min_diff=tdcc_min_diff,
                    limit=5000,
                )
                if tdcc_latest_d is None or tdcc_prev_d is None:
                    tdcc_data_missing = True
                    hard_fail = True
                else:
                    codes = {str(r["code"]) for r in tdcc_cand}
                    code_set = (
                        codes if code_set is None else (code_set & codes)
                    )
                    for r in tdcc_cand:
                        code = str(r["code"])
                        if r.get("name"):
                            metrics.setdefault(code, {})["name"] = str(
                                r["name"]
                            )
                        metrics.setdefault(code, {})["tdcc_latest_pct"] = float(
                            r["latest_pct"]
                        )
                        metrics.setdefault(code, {})["tdcc_pct_diff"] = float(
                            r["pct_diff"]
                        )

            # 10) 風險／波動條件（20日波動度 / ATR佔股價比 / 20日最大回撤）
            if used["risk"] and not hard_fail:
                grouped_bars = select_bars_for_last_n_trading_days(
                    conn, 25, codes=code_set
                )
                risk_codes: set[str] = set()
                for code, (b_name, stock_bars) in grouped_bars.items():
                    rm = calculate_stock_risk(stock_bars)
                    vol20 = rm.get("volatility_20d_pct")
                    atr_pct = rm.get("atr_14_pct")
                    dd20 = rm.get("max_drawdown_20d_pct")
                    if max_vol_20d is not None and (
                        vol20 is None or vol20 > max_vol_20d
                    ):
                        continue
                    if min_atr_pct is not None and (
                        atr_pct is None or atr_pct < min_atr_pct
                    ):
                        continue
                    if max_atr_pct is not None and (
                        atr_pct is None or atr_pct > max_atr_pct
                    ):
                        continue
                    if min_dd_20d is not None and (
                        dd20 is None or dd20 < min_dd_20d
                    ):
                        continue
                    risk_codes.add(code)
                    if b_name:
                        metrics.setdefault(code, {})["name"] = b_name
                    metrics.setdefault(code, {})["vol_20d"] = vol20
                    metrics.setdefault(code, {})["atr_14_pct"] = atr_pct
                    metrics.setdefault(code, {})["dd_20d"] = dd20

                code_set = (
                    risk_codes
                    if code_set is None
                    else (code_set & risk_codes)
                )

            if (
                used["market_regime"]
                and market_context["regime"] != market_regime
            ):
                hard_fail = True

            if hard_fail:
                results = []
            elif not code_set:
                results = []
            else:
                for code in sorted(code_set):
                    item = {"code": code}
                    item.update(metrics.get(code, {}))
                    results.append(item)

        note = None
        if used["market_regime"] and not results:
            if market_context["regime"] is None:
                note = "大盤趨勢資料不足，無法套用盤勢條件。"
            elif market_context["regime"] != market_regime:
                note = (
                    f"目前大盤狀態為{market_context['regime_label']}，"
                    "與選取條件不同。"
                )
        if used["cap"] and cap_topl and not results:
            note = note or (
                "你有設定市值條件，但尚未有市值快照；請先按上方『更新市值』。"
            )
        if (
            used["returns"]
            and n_days
            and n_topk
            and not results
            and asof is not None
        ):
            # 可能是交易日資料不足
            note = (
                note
                or "你有設定漲幅條件，但 DB 交易日資料不足；請先按上方『更新DB』補齊。"
            )
        if (
            used["vol"]
            and v_days
            and v_topk
            and not results
            and asof is not None
        ):
            note = (
                note
                or "你有設定量能提升條件，但近 2V 個交易日成交量資料可能不足；請先按上方『更新DB』補齊。"
            )
        if (
            used["turn"]
            and t_days
            and t_topk
            and not results
            and asof is not None
        ):
            note = (
                note
                or "你有設定成交值條件，但近 T 個交易日資料可能不足；請先按上方『更新DB』補齊。"
            )
        if (
            used["inst_consecutive"]
            and c_days
            and not results
            and asof is not None
        ):
            note = (
                note
                or "你有設定連續買超條件，但近 C 個交易日法人資料可能不足；請先按上方『更新DB』補齊。"
            )

        if (
            (used["margin_change"] or used["short_ratio"])
            and not results
            and margin_data_missing
        ):
            note = (
                note
                or "你有設定融資／融券條件，但 DB 資券資料不足；請先按上方『更新DB』或大盤頁『更新大盤資料』補齊。"
            )

        if used["tdcc"] and not results and tdcc_data_missing:
            note = (
                note
                or "你有設定集保大戶持股條件，但目前集保週資料不足以比較；請累積至少 2 週以上（按上方『更新集保』）。"
            )

        return render_template(
            "strategy.html",
            asof=asof,
            n_days=n_days,
            n_topk=n_topk,
            m_days=m_days,
            m_topk=m_topk,
            c_days=c_days,
            inst=inst,
            cap_topl=cap_topl,
            v_days=v_days,
            v_topk=v_topk,
            vol_windows=vol_windows,
            t_days=t_days,
            t_topk=t_topk,
            turn_windows=turn_windows,
            margin_days=margin_days,
            margin_dir=margin_dir,
            margin_dir_options=margin_dir_options,
            min_short_ratio=min_short_ratio,
            tdcc_tier=tdcc_tier,
            tdcc_weeks=tdcc_weeks,
            tdcc_min_diff=tdcc_min_diff,
            max_vol_20d=max_vol_20d,
            min_atr_pct=min_atr_pct,
            max_atr_pct=max_atr_pct,
            min_dd_20d=min_dd_20d,
            presets=STRATEGY_PRESETS,
            active_preset=active_preset,
            inst_options=inst_options,
            market_context=market_context,
            market_regime=market_regime,
            regime_options=regime_options,
            used=used,
            rows=results,
            note=note,
        )

    return app


if __name__ == "__main__":
    app = create_app()
    app.run(
        host="127.0.0.1", port=int(os.environ.get("PORT", "5001")), debug=True
    )
