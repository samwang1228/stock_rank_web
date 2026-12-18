"""Stock search, K-line chart, and watchlist routes."""

from __future__ import annotations

import datetime as dt

from flask import Blueprint, jsonify, redirect, render_template, request, url_for

from risk_analysis import calculate_stock_risk
from routes import get_db_latest_date, get_db_path
from services.chart_service import KLINE_INDICATOR_OPTIONS, build_kline_plot_json
from services.market_service import summarize_margin_rows
from stock_db import (
    add_watchlist_code,
    db_session,
    delete_watchlist_code,
    get_code_name,
    get_last_n_bars_for_code,
    list_watchlist,
    resolve_watchlist_code,
    search_stocks,
    select_institution_trades_for_code,
    select_stock_margin_for_code,
    select_tdcc_for_code,
    upsert_bars_partial,
)

bp = Blueprint("stocks", __name__)


@bp.get("/api/stocks/search")
def stocks_search_api():
    """Return matching stock codes and names for autocomplete."""
    q = (request.args.get("q") or "").strip()
    if not q:
        return jsonify({"items": []})
    with db_session(get_db_path()) as conn:
        items = search_stocks(conn, q, limit=15)
    return jsonify({"items": items})


@bp.get("/kline")
def kline():
    """Render a stock's candlestick chart, moving averages, indicators, and trades."""
    asof = get_db_latest_date()
    query = (request.args.get("code") or "").strip()
    allowed_inds = {key for key, _ in KLINE_INDICATOR_OPTIONS}
    selected_indicators = list(
        dict.fromkeys(
            ind.strip().lower()
            for ind in request.args.getlist("ind")
            if ind.strip().lower() in allowed_inds
        )
    )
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
        with db_session(get_db_path()) as conn:
            resolved_code, resolved_name = resolve_watchlist_code(conn, query)
            if resolved_code:
                code = resolved_code
                name = resolved_name
            else:
                candidates = search_stocks(conn, query, limit=30)
                if len(candidates) == 1:
                    code = candidates[0]["code"]
                    name = candidates[0]["name"]
                    candidates = []

            bars = get_last_n_bars_for_code(conn, code, 101) if code else []
            if code and not name:
                name = get_code_name(conn, code)
            if code:
                inst_chart_rows = select_institution_trades_for_code(
                    conn, code=code, days=101
                )
                institution_rows = inst_chart_rows[:10]
                margin_rows = select_stock_margin_for_code(
                    conn, code=code, days=10
                )
                margin_summary = summarize_margin_rows(margin_rows)
                tdcc_rows = select_tdcc_for_code(conn, code=code, limit=10)

            # Best-effort OTC (TPEX) backfill when DB bars are insufficient.
            if code and len(bars) < 101:
                row = conn.execute(
                    "SELECT market FROM bars WHERE code=? ORDER BY date DESC LIMIT 1",
                    (code,),
                ).fetchone()
                is_tpex = bool(row and str(row["market"]) == "TPEX")
                if is_tpex:
                    try:
                        from otc_backfill import backfill_otc_ohlcv

                        end_date = asof or dt.date.today()
                        start_date = end_date - dt.timedelta(days=365)
                        grouped = backfill_otc_ohlcv(
                            [code],
                            start_date=start_date,
                            end_date=end_date,
                            name_by_code={code: name or ""},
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
                            bars = get_last_n_bars_for_code(conn, code, 101)
                            if not name:
                                name = get_code_name(conn, code)
                    except Exception:
                        pass

            if bars:
                risk_metrics = calculate_stock_risk(bars[-60:])

        plot_json = build_kline_plot_json(
            bars,
            max_display_bars=100,
            selected_indicators=selected_indicators,
            inst_chart_rows=inst_chart_rows,
            base_height=660,
        )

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


@bp.route("/watchlist", methods=["GET", "POST"])
def watchlist():
    """Manage the watchlist and render each stock's chart and trade data."""
    error = None
    db_path = get_db_path()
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
            return redirect(url_for("stocks.watchlist"))

    asof = get_db_latest_date()
    cards = []
    with db_session(db_path) as conn:
        for item in list_watchlist(conn):
            code = str(item["code"])
            name = str(item["name"])
            bars = get_last_n_bars_for_code(conn, code, 101)
            institution_rows = select_institution_trades_for_code(
                conn, code=code, days=10
            )
            margin_rows = select_stock_margin_for_code(conn, code=code, days=10)
            margin_summary = summarize_margin_rows(margin_rows)
            plot_json = build_kline_plot_json(
                bars, max_display_bars=100, base_height=600
            )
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
