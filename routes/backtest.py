"""Historical signal and strategy backtesting routes."""

from __future__ import annotations

import math

from flask import Blueprint, render_template, request

from routes import get_db_path
from services.backtest_service import (
    BACKTEST_TARGET_MAP,
    BACKTEST_TARGETS,
    FIXED_HORIZONS,
    SL_TP_HORIZONS,
    run_backtest,
)
from stock_db import db_session

bp = Blueprint("backtest", __name__)


def _parse_optional_pos_float(value: str | None) -> float | None:
    s = str(value or "").strip()
    if not s:
        return None
    try:
        v = float(s)
    except ValueError:
        return None
    if not math.isfinite(v) or v <= 0:
        return None
    return v


@bp.get("/backtest")
def backtest():
    """Render the backtest form and optional simulation results."""
    submitted = request.args.get("submitted") == "1"
    target = (request.args.get("target") or "").strip()
    mode = (request.args.get("mode") or "fixed").strip().lower()
    if mode not in {"fixed", "sl_tp"}:
        mode = "fixed"

    default_hold = 10 if mode == "fixed" else 20
    try:
        hold_days = int(request.args.get("hold_days", str(default_hold)))
    except ValueError:
        hold_days = default_hold

    if mode == "fixed" and hold_days not in FIXED_HORIZONS:
        hold_days = 10
    elif mode == "sl_tp" and hold_days not in SL_TP_HORIZONS:
        hold_days = 20

    if submitted:
        stop_loss = _parse_optional_pos_float(request.args.get("stop_loss"))
        take_profit = _parse_optional_pos_float(request.args.get("take_profit"))
        include_cost = request.args.get("cost") == "1"
        skip_limit_up = request.args.get("skip_limit_up") == "1"
        dedupe = request.args.get("dedupe") == "1"
    else:
        stop_loss = _parse_optional_pos_float(request.args.get("stop_loss"))
        if stop_loss is None and "stop_loss" not in request.args:
            stop_loss = 7.0
        take_profit = _parse_optional_pos_float(request.args.get("take_profit"))
        if take_profit is None and "take_profit" not in request.args:
            take_profit = 15.0
        include_cost = request.args.get("cost", "1") == "1"
        skip_limit_up = request.args.get("skip_limit_up", "1") == "1"
        dedupe = request.args.get("dedupe", "1") == "1"

    try:
        min_vol = max(0, int(request.args.get("min_vol", "500")))
    except ValueError:
        min_vol = 500

    fee_discount = _parse_optional_pos_float(request.args.get("fee_discount"))
    if fee_discount is None or fee_discount > 1.0:
        fee_discount = 0.6

    result = None
    if target in BACKTEST_TARGET_MAP:
        with db_session(get_db_path()) as conn:
            result = run_backtest(
                conn,
                target=target,
                mode=mode,
                hold_days=hold_days,
                stop_loss_pct=stop_loss,
                take_profit_pct=take_profit,
                min_volume_lots=min_vol,
                include_cost=include_cost,
                fee_discount=fee_discount,
                skip_limit_up=skip_limit_up,
                dedupe=dedupe,
            )

    grouped_targets: list[tuple[str, list[dict[str, str]]]] = []
    for group_name in ("形態訊號", "籌碼策略"):
        items = [t for t in BACKTEST_TARGETS if t["group"] == group_name]
        if items:
            grouped_targets.append((group_name, items))

    return render_template(
        "backtest.html",
        title="策略回測",
        grouped_targets=grouped_targets,
        target=target,
        mode=mode,
        hold_days=hold_days,
        fixed_horizons=FIXED_HORIZONS,
        sl_tp_horizons=SL_TP_HORIZONS,
        stop_loss=stop_loss,
        take_profit=take_profit,
        min_vol=min_vol,
        include_cost=include_cost,
        fee_discount=fee_discount,
        skip_limit_up=skip_limit_up,
        dedupe=dedupe,
        result=result,
    )
