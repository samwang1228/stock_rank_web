"""Multi-condition AND strategy screening route and quick-query presets."""

from __future__ import annotations

import math

from flask import Blueprint, render_template, request

from indicators import calculate_kd, calculate_macd
from risk_analysis import calculate_stock_risk
from routes import get_db_latest_date, get_db_path
from services.market_service import (
    _build_market_context,
    turnover_rank,
    volume_up_rank,
)
from stock_db import (
    db_session,
    latest_market_cap_date,
    list_trading_dates,
    select_bars_for_last_n_trading_days,
    select_closes_for_dates,
    select_institution_consecutive_buy,
    select_institution_net_buy_rank,
    select_margin_change_candidates,
    select_market_cap_top,
    select_short_margin_ratio_candidates,
    select_tdcc_change_rank,
)

bp = Blueprint("strategy", __name__)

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
    {
        "id": "kd_mad_dog",
        "name": "KD瘋狗",
        "description": "K(9) 與 D(9) 同時連續 3 個交易日大於 80，屬於高檔鈍化的極強勢主升段／軋空型態，適合追蹤動能最強的焦點股（注意追高與回檔風險）。",
        "summary": "KD(9,3,3) K 與 D 同時 > 80 連續 3 天",
        "params": {
            "kd_target": "both",
            "kd_op": "gt",
            "kd_val": 80,
            "kd_days": 3,
        },
    },
    {
        "id": "kd_high_macd_golden",
        "name": "強勢主升共振（KD>80＋MACD金叉）",
        "description": "K(9) 與 D(9) 同時大於 80 維持高檔強勢，且當日 MACD(12,26,9) 出現 DIF 上穿 DEA 黃金交叉，屬於短線動能與波段趨勢同步轉強的追擊型態。",
        "summary": "KD(9,3,3) K 與 D 同時 > 80 ＋ MACD(12,26,9) 黃金交叉",
        "params": {
            "kd_target": "both",
            "kd_op": "gt",
            "kd_val": 80,
            "kd_days": 1,
            "macd_golden": 1,
        },
    },
    {
        "id": "kd_low_macd_golden",
        "name": "低檔築底翻多（KD<20＋MACD金叉）",
        "description": "K(9) 與 D(9) 同時小於 20 處於低檔超賣區，搭配當日 MACD(12,26,9) DIF 上穿 DEA 黃金交叉，適合捕捉跌深止穩、趨勢由空翻多的左側轉折訊號。",
        "summary": "KD(9,3,3) K 與 D 同時 < 20 ＋ MACD(12,26,9) 黃金交叉",
        "params": {
            "kd_target": "both",
            "kd_op": "lt",
            "kd_val": 20,
            "kd_days": 1,
            "macd_golden": 1,
        },
    },
)


def _to_pos_int(value: str | None) -> int | None:
    s = str(value or "").strip()
    if not s:
        return None
    try:
        v = int(s)
    except ValueError:
        return None
    return v if v > 0 else None


def _to_nonneg_float(value: str | None) -> float | None:
    s = str(value or "").strip()
    if not s:
        return None
    try:
        v = float(s)
    except ValueError:
        return None
    return v if v >= 0 else None


def _to_float(value: str | None) -> float | None:
    s = str(value or "").strip()
    if not s:
        return None
    try:
        v = float(s)
    except ValueError:
        return None
    return v if math.isfinite(v) else None


def _compare_kd(val: float, op: str, threshold: float) -> bool:
    if op == "gt":
        return val > threshold
    if op == "gte":
        return val >= threshold
    if op == "lt":
        return val < threshold
    if op == "lte":
        return val <= threshold
    return False


def _evaluate_kd_streak(
    stock_bars: list[object],
    *,
    target: str,
    op: str,
    threshold: float,
) -> tuple[float | None, float | None, int]:
    """Return (latest_k, latest_d, consecutive_matching_days) using KD(9,3,3)."""
    if not stock_bars:
        return None, None, 0

    highs = [b.high for b in stock_bars]
    lows = [b.low for b in stock_bars]
    closes = [b.close for b in stock_bars]
    kd = calculate_kd(highs, lows, closes, period=9)
    k_series = kd["k"]
    d_series = kd["d"]

    streak = 0
    for idx in range(len(stock_bars) - 1, -1, -1):
        k_val = k_series[idx]
        d_val = d_series[idx]
        if target == "both":
            matched = (
                k_val is not None
                and d_val is not None
                and _compare_kd(k_val, op, threshold)
                and _compare_kd(d_val, op, threshold)
            )
        elif target == "k":
            matched = k_val is not None and _compare_kd(k_val, op, threshold)
        elif target == "d":
            matched = d_val is not None and _compare_kd(d_val, op, threshold)
        else:
            matched = False
        if not matched:
            break
        streak += 1

    return k_series[-1], d_series[-1], streak


def _evaluate_macd_cross(
    stock_bars: list[object],
) -> tuple[float | None, float | None, float | None, str | None]:
    """Return (latest_dif, latest_dea, latest_hist, cross_type) for MACD(12,26,9)."""
    if len(stock_bars) < 2:
        return None, None, None, None

    closes = [b.close for b in stock_bars]
    macd = calculate_macd(closes, fast=12, slow=26, signal=9)
    dif = macd["dif"]
    dea = macd["dea"]
    hist = macd["hist"]

    prev_dif, prev_dea = dif[-2], dea[-2]
    curr_dif, curr_dea = dif[-1], dea[-1]
    curr_hist = hist[-1]

    cross_type: str | None = None
    if (
        prev_dif is not None
        and prev_dea is not None
        and curr_dif is not None
        and curr_dea is not None
    ):
        if prev_dif <= prev_dea and curr_dif > curr_dea:
            cross_type = "golden"
        elif prev_dif >= prev_dea and curr_dif < curr_dea:
            cross_type = "death"

    return curr_dif, curr_dea, curr_hist, cross_type


@bp.get("/strategy")
def strategy():
    """Filter stocks by selected criteria combined with logical AND."""
    db_path = get_db_path()
    asof = get_db_latest_date()
    with db_session(db_path) as conn:
        market_context = _build_market_context(conn)

    n_days = _to_pos_int(request.args.get("n_days"))
    n_topk = _to_pos_int(request.args.get("n_topk"))
    m_days = _to_pos_int(request.args.get("m_days"))
    m_topk = _to_pos_int(request.args.get("m_topk"))
    c_days = _to_pos_int(request.args.get("c_days"))
    inst = (request.args.get("inst") or "").strip().lower() or None
    cap_topl = _to_pos_int(request.args.get("cap_topl"))
    v_days = _to_pos_int(request.args.get("v_days"))
    v_topk = _to_pos_int(request.args.get("v_topk"))
    t_days = _to_pos_int(request.args.get("t_days"))
    t_topk = _to_pos_int(request.args.get("t_topk"))
    margin_days = _to_pos_int(request.args.get("margin_days"))
    margin_dir = (request.args.get("margin_dir") or "").strip().lower()
    min_short_ratio = _to_nonneg_float(request.args.get("min_short_ratio"))
    tdcc_tier = (request.args.get("tdcc_tier") or "").strip()
    if tdcc_tier not in {"400", "1000"}:
        tdcc_tier = ""
    tdcc_weeks = _to_pos_int(request.args.get("tdcc_weeks"))
    tdcc_min_diff = _to_nonneg_float(request.args.get("tdcc_min_diff"))
    max_vol_20d = _to_nonneg_float(request.args.get("max_vol_20d"))
    min_atr_pct = _to_nonneg_float(request.args.get("min_atr_pct"))
    max_atr_pct = _to_nonneg_float(request.args.get("max_atr_pct"))
    min_dd_20d = _to_float(request.args.get("min_dd_20d"))
    kd_target = (request.args.get("kd_target") or "").strip().lower()
    kd_target_options = [
        ("both", "K 與 D 同時"),
        ("k", "K 值"),
        ("d", "D 值"),
    ]
    if kd_target not in {k for k, _ in kd_target_options}:
        kd_target = ""
    kd_op = (request.args.get("kd_op") or "gt").strip().lower()
    kd_op_options = [
        ("gt", ">"),
        ("gte", ">="),
        ("lt", "<"),
        ("lte", "<="),
    ]
    if kd_op not in {k for k, _ in kd_op_options}:
        kd_op = "gt"
    kd_val = _to_nonneg_float(request.args.get("kd_val"))
    if kd_val is not None and kd_val > 100.0:
        kd_val = None
    kd_days = _to_pos_int(request.args.get("kd_days"))
    macd_golden = (
        request.args.get("macd_golden") or ""
    ).strip().lower() in {"1", "true", "yes", "on"}
    macd_death = (
        request.args.get("macd_death") or ""
    ).strip().lower() in {"1", "true", "yes", "on"}
    active_preset = (request.args.get("preset") or "").strip()
    market_regime = (request.args.get("market_regime") or "").strip().lower()

    margin_dir_options = [
        ("decrease", "融資減少（籌碼沉澱）"),
        ("increase", "融資增加"),
    ]
    if margin_dir not in {k for k, _ in margin_dir_options}:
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
    if inst is not None and inst not in {k for k, _ in inst_options}:
        inst = None

    regime_options = [
        ("bullish", "多頭"),
        ("mixed", "混合"),
        ("weak", "弱勢"),
    ]
    if market_regime not in {k for k, _ in regime_options}:
        market_regime = ""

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
        "kd": bool(kd_target and kd_val is not None and asof),
        "macd": bool((macd_golden or macd_death) and asof),
        "market_regime": bool(market_regime),
    }

    ctx = dict(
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
        kd_target=kd_target,
        kd_target_options=kd_target_options,
        kd_op=kd_op,
        kd_op_options=kd_op_options,
        kd_val=kd_val,
        kd_days=kd_days,
        macd_golden=macd_golden,
        macd_death=macd_death,
        presets=STRATEGY_PRESETS,
        active_preset=active_preset,
        inst_options=inst_options,
        market_context=market_context,
        market_regime=market_regime,
        regime_options=regime_options,
        used=used,
    )

    has_stock_condition = any(
        v for k, v in used.items() if k != "market_regime"
    )
    if not any(used.values()) or (
        used["market_regime"] and not has_stock_condition
    ):
        note = (
            "大盤狀態需搭配至少一個個股條件。"
            if used["market_regime"]
            else "請至少選一個條件（漲幅 / 成交值 / 量能提升 / 法人買超 / 融資融券 / 集保大戶 / 波動風險 / KD / MACD / 市值）。"
        )
        return render_template("strategy.html", rows=[], note=note, **ctx)

    results: list[dict[str, object]] = []
    margin_data_missing = False
    tdcc_data_missing = False

    with db_session(db_path) as conn:
        code_set: set[str] | None = None
        metrics: dict[str, dict[str, object]] = {}
        hard_fail = False

        if used["returns"] and n_days and n_topk and asof:
            trading_dates = list_trading_dates(conn, desc=False)
            if not trading_dates or len(trading_dates) < (n_days + 1):
                hard_fail = True
            else:
                latest, past = trading_dates[-1], trading_dates[-1 - n_days]
                close_by_code_date: dict[str, dict[str, float]] = {}
                name_by_code: dict[str, str] = {}
                for r in select_closes_for_dates(conn, [latest, past]):
                    code = str(r["code"])
                    name_by_code[code] = str(r["name"])
                    close_by_code_date.setdefault(code, {})[
                        str(r["date"])
                    ] = float(r["close"])
                latest_s, past_s = latest.isoformat(), past.isoformat()
                rank = []
                for code, closes in close_by_code_date.items():
                    if latest_s not in closes or past_s not in closes:
                        continue
                    past_c = float(closes[past_s])
                    if past_c == 0:
                        continue
                    ret = (float(closes[latest_s]) / past_c - 1.0) * 100.0
                    rank.append((ret, code, name_by_code.get(code, "")))
                rank.sort(key=lambda x: (-float(x[0]), x[1]))
                rank = rank[:n_topk]
                codes = {c for _, c, _ in rank}
                code_set = codes if code_set is None else (code_set & codes)
                for ret, code, name in rank:
                    metrics.setdefault(code, {})["name"] = name
                    metrics.setdefault(code, {})["ret_pct"] = float(ret)

        if used["vol"] and v_days and v_topk and asof:
            vol_rows, _, _ = volume_up_rank(conn, days=v_days, limit=v_topk)
            codes = {str(r["code"]) for r in vol_rows}
            code_set = codes if code_set is None else (code_set & codes)
            for r in vol_rows:
                code = str(r["code"])
                metrics.setdefault(code, {})["name"] = str(r.get("name") or "")
                metrics.setdefault(code, {})["vol_ratio"] = float(r["ratio"])
                metrics.setdefault(code, {})["vol_pct"] = float(r["pct"])

        if used["turn"] and t_days and t_topk and asof:
            turn_rows, _ = turnover_rank(conn, days=t_days, limit=t_topk)
            codes = {str(r["code"]) for r in turn_rows}
            code_set = codes if code_set is None else (code_set & codes)
            for r in turn_rows:
                code = str(r["code"])
                metrics.setdefault(code, {})["name"] = str(r.get("name") or "")
                metrics.setdefault(code, {})["turn_score"] = float(r["score"])

        if used["inst"] and m_days and m_topk and inst:
            raw, _ = select_institution_net_buy_rank(
                conn, days=m_days, inst=inst, limit=m_topk
            )
            codes = {str(r["code"]) for r in raw}
            code_set = codes if code_set is None else (code_set & codes)
            for r in raw:
                code = str(r["code"])
                metrics.setdefault(code, {})["name"] = str(r["name"])
                metrics.setdefault(code, {})["inst_net"] = int(r["net"])

        if used["inst_consecutive"] and c_days and inst:
            consec_rows = select_institution_consecutive_buy(
                conn, days=c_days, inst=inst
            )
            codes = {str(r["code"]) for r in consec_rows}
            code_set = codes if code_set is None else (code_set & codes)
            for r in consec_rows:
                code = str(r["code"])
                metrics.setdefault(code, {})["name"] = str(r["name"])
                metrics.setdefault(code, {})["inst_consecutive_days"] = int(
                    r["consecutive_days"]
                )

        if used["cap"] and cap_topl:
            cap_date = latest_market_cap_date(conn)
            if not cap_date:
                hard_fail = True
            else:
                cap_raw = select_market_cap_top(
                    conn, asof_date=cap_date, limit=cap_topl
                )
                codes = {str(r["code"]) for r in cap_raw}
                code_set = codes if code_set is None else (code_set & codes)
                for r in cap_raw:
                    code = str(r["code"])
                    metrics.setdefault(code, {})["name"] = str(r["name"])
                    metrics.setdefault(code, {})["mcap"] = int(r["market_cap"])

        if used["margin_change"] and margin_days and margin_dir:
            m_cand, m_dates = select_margin_change_candidates(
                conn, days=margin_days, direction=margin_dir
            )
            if len(m_dates) < margin_days:
                margin_data_missing = True
                hard_fail = True
            else:
                codes = {str(r["code"]) for r in m_cand}
                code_set = codes if code_set is None else (code_set & codes)
                for r in m_cand:
                    code = str(r["code"])
                    metrics.setdefault(code, {}).update(
                        name=str(r["name"]),
                        financing_change_sum=int(r["financing_change_sum"]),
                        financing_balance=int(r["financing_balance"]),
                        securities_balance=int(r["securities_balance"]),
                        short_margin_ratio=r["short_margin_ratio"],
                    )

        if used["short_ratio"] and min_short_ratio is not None:
            s_cand, s_date = select_short_margin_ratio_candidates(
                conn, min_ratio_pct=min_short_ratio
            )
            if s_date is None:
                margin_data_missing = True
                hard_fail = True
            else:
                codes = {str(r["code"]) for r in s_cand}
                code_set = codes if code_set is None else (code_set & codes)
                for r in s_cand:
                    code = str(r["code"])
                    metrics.setdefault(code, {}).update(
                        name=str(r["name"]),
                        financing_balance=int(r["financing_balance"]),
                        securities_balance=int(r["securities_balance"]),
                        short_margin_ratio=float(r["short_margin_ratio"]),
                    )

        if used["tdcc"] and tdcc_tier:
            eff_weeks = tdcc_weeks or 1
            t_cand, t_latest, t_prev = select_tdcc_change_rank(
                conn,
                tier=tdcc_tier,
                weeks=eff_weeks,
                direction="increase",
                min_diff=tdcc_min_diff,
                limit=5000,
            )
            if t_latest is None or t_prev is None:
                tdcc_data_missing = True
                hard_fail = True
            else:
                codes = {str(r["code"]) for r in t_cand}
                code_set = codes if code_set is None else (code_set & codes)
                for r in t_cand:
                    code = str(r["code"])
                    if r.get("name"):
                        metrics.setdefault(code, {})["name"] = str(r["name"])
                    metrics.setdefault(code, {})["tdcc_latest_pct"] = float(
                        r["latest_pct"]
                    )
                    metrics.setdefault(code, {})["tdcc_pct_diff"] = float(
                        r["pct_diff"]
                    )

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
                if max_vol_20d is not None and (vol20 is None or vol20 > max_vol_20d):
                    continue
                if min_atr_pct is not None and (atr_pct is None or atr_pct < min_atr_pct):
                    continue
                if max_atr_pct is not None and (atr_pct is None or atr_pct > max_atr_pct):
                    continue
                if min_dd_20d is not None and (dd20 is None or dd20 < min_dd_20d):
                    continue
                risk_codes.add(code)
                if b_name:
                    metrics.setdefault(code, {})["name"] = b_name
                metrics.setdefault(code, {}).update(
                    vol_20d=vol20, atr_14_pct=atr_pct, dd_20d=dd20
                )
            code_set = risk_codes if code_set is None else (code_set & risk_codes)

        if used["kd"] and kd_target and kd_val is not None and not hard_fail:
            eff_kd_days = kd_days or 1
            grouped_bars = select_bars_for_last_n_trading_days(
                conn, max(101, eff_kd_days + 20), codes=code_set
            )
            kd_codes: set[str] = set()
            for code, (b_name, stock_bars) in grouped_bars.items():
                if not stock_bars or stock_bars[-1].date != asof:
                    continue
                latest_k, latest_d, streak = _evaluate_kd_streak(
                    stock_bars,
                    target=kd_target,
                    op=kd_op,
                    threshold=kd_val,
                )
                if streak < eff_kd_days:
                    continue
                kd_codes.add(code)
                if b_name:
                    metrics.setdefault(code, {})["name"] = b_name
                metrics.setdefault(code, {}).update(
                    kd_k=latest_k, kd_d=latest_d, kd_streak=streak
                )
            code_set = kd_codes if code_set is None else (code_set & kd_codes)

        if used["macd"] and not hard_fail:
            wanted_crosses: set[str] = set()
            if macd_golden:
                wanted_crosses.add("golden")
            if macd_death:
                wanted_crosses.add("death")
            grouped_bars = select_bars_for_last_n_trading_days(
                conn, 101, codes=code_set
            )
            macd_codes: set[str] = set()
            for code, (b_name, stock_bars) in grouped_bars.items():
                if not stock_bars or stock_bars[-1].date != asof:
                    continue
                latest_dif, latest_dea, latest_hist, cross_type = _evaluate_macd_cross(
                    stock_bars
                )
                if cross_type not in wanted_crosses:
                    continue
                macd_codes.add(code)
                if b_name:
                    metrics.setdefault(code, {})["name"] = b_name
                metrics.setdefault(code, {}).update(
                    macd_cross=cross_type,
                    macd_cross_label="黃金交叉" if cross_type == "golden" else "死亡交叉",
                    macd_dif=latest_dif,
                    macd_dea=latest_dea,
                    macd_hist=latest_hist,
                )
            code_set = macd_codes if code_set is None else (code_set & macd_codes)

        if used["market_regime"] and market_context["regime"] != market_regime:
            hard_fail = True

        if not hard_fail and code_set:
            for code in sorted(code_set):
                item: dict[str, object] = {"code": code}
                item.update(metrics.get(code, {}))
                results.append(item)

    note = None
    if used["market_regime"] and not results:
        if market_context["regime"] is None:
            note = "大盤趨勢資料不足，無法套用盤勢條件。"
        elif market_context["regime"] != market_regime:
            note = f"目前大盤狀態為{market_context['regime_label']}，與選取條件不同。"
    if used["cap"] and cap_topl and not results:
        note = note or "你有設定市值條件，但尚未有市值快照；請先按上方『更新市值』。"
    if used["returns"] and n_days and n_topk and not results and asof is not None:
        note = note or "你有設定漲幅條件，但 DB 交易日資料不足；請先按上方『更新DB』補齊。"
    if used["vol"] and v_days and v_topk and not results and asof is not None:
        note = note or "你有設定量能提升條件，但近 2V 個交易日成交量資料可能不足；請先按上方『更新DB』補齊。"
    if used["turn"] and t_days and t_topk and not results and asof is not None:
        note = note or "你有設定成交值條件，但近 T 個交易日資料可能不足；請先按上方『更新DB』補齊。"
    if used["inst_consecutive"] and c_days and not results and asof is not None:
        note = note or "你有設定連續買超條件，但近 C 個交易日法人資料可能不足；請先按上方『更新DB』補齊。"
    if (used["margin_change"] or used["short_ratio"]) and not results and margin_data_missing:
        note = note or "你有設定融資／融券條件，但 DB 資券資料不足；請先按上方『更新DB』或大盤頁『更新大盤資料』補齊。"
    if used["tdcc"] and not results and tdcc_data_missing:
        note = note or "你有設定集保大戶持股條件，但目前集保週資料不足以比較；請累積至少 2 週以上（按上方『更新集保』）。"
    if used["kd"] and not results and asof is not None:
        note = note or "你有設定 KD (9, 3, 3) 條件，但目前無符合標的（或 DB 交易日不足 9 日；請先按上方『更新DB』補齊）。"
    if used["macd"] and not results and asof is not None:
        note = note or "你有設定 MACD (12, 26, 9) 交叉條件，但目前無符合標的（或 DB 交易日不足 35 日；請先按上方『更新DB』補齊）。"

    return render_template("strategy.html", rows=results, note=note, **ctx)
