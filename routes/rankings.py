"""Ranking, revenue, institutional, margin, TDCC, and market-cap routes."""

from __future__ import annotations

import datetime as dt
import math
import os

import pandas as pd
from flask import Blueprint, current_app, redirect, render_template, request, url_for

from industry import industry as industry_map
from monthly_revenue_exporter import MonthlyRevenueExporter
from routes import get_cache_dir, get_db_latest_date, get_db_path
from services.chart_service import _ma
from services.market_service import ReturnRow, turnover_rank, volume_up_rank
from services.signal_service import SIGNAL_OPTIONS, scan_technical_signals
from stock_db import (
    db_session,
    get_market_cap_meta,
    latest_market_cap_date,
    list_tdcc_dates,
    list_trading_dates,
    select_closes_for_dates,
    select_closes_for_last_n_trading_days,
    select_institution_net_buy_rank,
    select_institution_net_buy_rank_full,
    select_margin_rank,
    select_market_cap_top,
    select_tdcc_change_rank,
    upsert_market_caps,
    upsert_tdcc_holders,
)
from tw_market_data import fetch_tdcc_holders, fetch_twse_company_share_info

bp = Blueprint("rankings", __name__)


def _month_default() -> tuple[int, int]:
    """Return the previous month as the default revenue query period."""
    today = dt.date.today()
    prev = today.replace(day=1) - dt.timedelta(days=1)
    return prev.year, prev.month


def _format_revenue_cell(col: str, v: object) -> str:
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


@bp.post("/market-cap/update")
def update_market_cap():
    """Refresh the market-cap snapshot stored in its separate table."""
    asof = get_db_latest_date()
    if not asof:
        return redirect(url_for("rankings.market_cap", error="no_db"))

    with db_session(get_db_path()) as conn:
        closes = select_closes_for_dates(conn, [asof])
        close_by_code = {str(r["code"]): float(r["close"]) for r in closes}
        name_by_code = {str(r["code"]): str(r["name"]) for r in closes}

        company_info_date, share_rows = fetch_twse_company_share_info(
            cache_dir=get_cache_dir(), use_cache=True
        )
        shares_by_code = {r.code: r.issued_shares for r in share_rows}
        share_name_by_code = {r.code: r.name for r in share_rows}

        rows: list[tuple[str, str, int, float, int]] = []
        for code, close in close_by_code.items():
            shares = shares_by_code.get(code)
            if not shares:
                continue
            name = (
                name_by_code.get(code) or share_name_by_code.get(code) or ""
            )
            if not name:
                continue
            rows.append(
                (code, name, int(shares), float(close), int(round(close * shares)))
            )

        upsert_market_caps(
            conn,
            asof_date=asof,
            company_info_date=company_info_date,
            rows=rows,
            fetched_at=dt.datetime.now(dt.timezone.utc),
        )

    return redirect(url_for("rankings.market_cap", updated="1"))


@bp.post("/tdcc/update")
def update_tdcc():
    """Fetch the latest weekly TDCC shareholding dispersion snapshot."""
    try:
        data_date, rows = fetch_tdcc_holders()
        if data_date is None or not rows:
            return redirect(
                url_for("rankings.tdcc", error="集保中心目前回傳空資料，請稍後再試。")
            )
        with db_session(get_db_path()) as conn:
            upsert_tdcc_holders(conn, data_date, rows, keep_calendar_days=61)
    except Exception as exc:  # noqa: BLE001
        return redirect(url_for("rankings.tdcc", error=str(exc)))
    return redirect(url_for("rankings.tdcc", updated="1"))


@bp.get("/signals")
def signals():
    """Render technical pattern and relative-strength (RS) scan results."""
    signal = (request.args.get("signal") or "all").strip().lower()
    allowed = {k for k, _ in SIGNAL_OPTIONS}
    if signal not in allowed:
        signal = "all"
    try:
        min_vol = max(0, int(request.args.get("min_vol", "500")))
    except ValueError:
        min_vol = 500
    try:
        limit = int(request.args.get("limit", "200"))
    except ValueError:
        limit = 200
    limit = max(10, min(limit, 2000))

    with db_session(get_db_path()) as conn:
        rows, asof, counts = scan_technical_signals(
            conn, signal=signal, min_volume_lots=min_vol, limit=limit
        )

    return render_template(
        "signals.html",
        title="形態掃描",
        asof=asof,
        signal=signal,
        signal_options=SIGNAL_OPTIONS,
        counts=counts,
        min_vol=min_vol,
        limit=limit,
        rows=rows,
    )


@bp.get("/margin")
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

    with db_session(get_db_path()) as conn:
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


@bp.get("/tdcc")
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

    with db_session(get_db_path()) as conn:
        available_dates = list_tdcc_dates(conn, desc=True)
        rows, latest_date, prev_date = select_tdcc_change_rank(
            conn, tier=tier, weeks=weeks, direction=direction, limit=limit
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


@bp.get("/market-cap")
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
        with db_session(get_db_path()) as conn:
            latest_cap = latest_market_cap_date(conn)
            use_asof = latest_cap or asof
            meta = get_market_cap_meta(conn, use_asof) if latest_cap else None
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


@bp.get("/gainers")
def gainers():
    """Render stock-return rankings for multiple trading periods."""
    asof = get_db_latest_date()
    synced_flag = request.args.get("synced")
    sort_days = int(request.args.get("sort", "5"))
    windows = [5, 10, 20, 30, 40, 50, 60]
    if sort_days not in windows:
        sort_days = 5

    with db_session(get_db_path()) as conn:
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
            if len(trading_dates) >= (w + 1):
                needed_dates.append(trading_dates[-1 - w])
        seen: set[dt.date] = set()
        needed_dates = [
            d for d in needed_dates if not (d in seen or seen.add(d))
        ]
        rows = select_closes_for_dates(conn, needed_dates)

    close_by_code_date: dict[str, dict[str, float]] = {}
    name_by_code: dict[str, str] = {}
    for r in rows:
        code = str(r["code"])
        name_by_code[code] = str(r["name"])
        close_by_code_date.setdefault(code, {})[str(r["date"])] = float(
            r["close"]
        )

    latest_s = latest.isoformat()
    past_date_by_w = {
        w: trading_dates[-1 - w].isoformat()
        for w in windows
        if len(trading_dates) >= (w + 1)
    }

    table: list[ReturnRow] = []
    for code, closes in close_by_code_date.items():
        if latest_s not in closes:
            continue
        latest_close = closes[latest_s]
        returns: dict[int, float | None] = {}
        for w in windows:
            past_s = past_date_by_w.get(w)
            past_close = closes.get(past_s) if past_s else None
            returns[w] = (
                (latest_close / past_close - 1.0) * 100.0
                if past_close is not None and past_close != 0
                else None
            )
        table.append(
            ReturnRow(
                code=code,
                name=name_by_code.get(code, ""),
                close=latest_close,
                returns=returns,
            )
        )

    table.sort(
        key=lambda r: (
            (1, 0.0, r.code)
            if r.returns.get(sort_days) is None
            else (0, -float(r.returns[sort_days]), r.code)  # type: ignore[arg-type]
        )
    )
    return render_template(
        "gainers.html",
        asof=asof,
        windows=windows,
        sort_days=sort_days,
        rows=table,
        synced_flag=synced_flag,
    )


@bp.get("/near-ma")
def near_ma():
    """Filter stocks whose closing prices are near selected averages."""
    asof = get_db_latest_date()
    sort_key = request.args.get("sort", "d20")
    threshold_pct = float(request.args.get("threshold", "1.0"))
    windows = [5, 20, 60]

    with db_session(get_db_path()) as conn:
        rows = select_closes_for_last_n_trading_days(conn, 60)

    if not rows:
        return render_template(
            "near_ma.html",
            asof=None,
            threshold_pct=threshold_pct,
            rows=[],
            sort_key=sort_key,
        )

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
        dist = {
            w: (
                abs(close - float(ma[w])) / float(ma[w]) * 100.0
                if ma[w] is not None and ma[w] != 0
                else None
            )
            for w in windows
        }
        if not any(
            dist[w] is not None and dist[w] <= threshold_pct for w in windows  # type: ignore[operator]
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

    if sort_key not in {"code", "close", "d5", "d20", "d60"}:
        sort_key = "d20"

    def key_fn(r):
        v = r.get(sort_key)
        if v is None:
            return (1, 0)
        if sort_key in {"d5", "d20", "d60"}:
            return (0, float(v))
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


@bp.get("/revenue")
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

        base_dir = str(current_app.config["BASE_DIR"])
        revenue_dir = os.path.join(base_dir, "revenue")
        os.makedirs(revenue_dir, exist_ok=True)
        csv_path = os.path.join(revenue_dir, f"{market}_{ad_year}_{month_i:02d}.csv")

        if not os.path.exists(csv_path):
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

        try:
            uniq = [
                str(x) for x in df["產業"].dropna().unique().tolist() if str(x)
            ]
            industries = sorted(uniq)
        except Exception:
            industries = []

        if industry_q:
            df = df[df["產業"] == industry_q]

        ascending = order == "asc"
        if sort in df.columns:
            by = [sort]
            asc_list = [ascending]
            if "公司代號" in df.columns:
                by.append("公司代號")
                asc_list.append(True)
            df = df.sort_values(by=by, ascending=asc_list, na_position="last")

        base_cols = [c for c in ["公司代號", "公司名稱", "產業"] if c in df.columns]
        data_cols = [c for c in sort_columns if c in df.columns]
        columns = base_cols + data_cols
        for _, r in df.iterrows():
            rows_out.append({c: _format_revenue_cell(c, r.get(c)) for c in columns})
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


@bp.get("/turnover")
def turnover():
    """Render the stock turnover ranking."""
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

    with db_session(get_db_path()) as conn:
        rows, used_dates = turnover_rank(conn, days=days, limit=limit)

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


@bp.get("/vol-up")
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

    with db_session(get_db_path()) as conn:
        rows, older_dates, recent_dates = volume_up_rank(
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


@bp.get("/inst")
def inst_rank():
    """Render listed-stock institutional net-buy rankings by date range."""
    asof = get_db_latest_date()
    days = int(request.args.get("days", "1"))
    inst = (request.args.get("inst", "foreign") or "foreign").strip().lower()
    windows = [1, 5, 20, 30]
    inst_options = [
        ("foreign", "外資"),
        ("trust", "投信"),
        ("dealer", "自營商"),
        ("total", "三大合計"),
    ]
    if days not in windows:
        days = 1
    if inst not in {k for k, _ in inst_options}:
        inst = "foreign"

    with db_session(get_db_path()) as conn:
        raw_rows, used_dates = select_institution_net_buy_rank(
            conn, days=days, inst=inst, limit=200
        )

    rows = [
        {"code": str(r["code"]), "name": str(r["name"]), "net": int(r["net"])}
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


@bp.get("/inst-otc")
def inst_rank_otc():
    """Render OTC institutional net-buy rankings by date range."""
    asof = get_db_latest_date()
    days = int(request.args.get("days", "1"))
    inst = (request.args.get("inst", "foreign") or "foreign").strip().lower()
    windows = [1, 5, 20, 30]
    inst_options = [
        ("foreign", "外資"),
        ("trust", "投信"),
        ("dealer", "自營商"),
        ("total", "三大合計"),
        ("foreign_trust", "外資+投信"),
    ]
    if days not in windows:
        days = 1
    if inst not in {k for k, _ in inst_options}:
        inst = "foreign"

    with db_session(get_db_path()) as conn:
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
