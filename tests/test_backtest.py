"""Tests for backtesting engine (Mode A fixed & Mode B SL/TP) and /backtest route."""

from __future__ import annotations

import datetime as dt
import os
import tempfile
import unittest

from services.backtest_service import (
    compute_trade_return_pct,
    run_backtest,
    simulate_trades_for_stock,
)
from stock_db import (
    BarRow,
    db_session,
    upsert_bars,
    upsert_institution_trades,
    upsert_market_overview,
    upsert_stock_margin,
)
from tw_market_data import DailyBar, InstitutionTrade, MarginTrade


def _make_bars(
    rows: list[tuple[float, float, float, float, int]],
    *,
    start: dt.date = dt.date(2026, 9, 1),
) -> list[BarRow]:
    return [
        BarRow(
            date=start + dt.timedelta(days=i),
            open=o,
            high=h,
            low=low,
            close=c,
            volume=v,
        )
        for i, (o, h, low, c, v) in enumerate(rows)
    ]


class BacktestUnitTests(unittest.TestCase):
    """Verify return math, Mode A fixed holding, and Mode B SL/TP exit logic."""

    def test_compute_trade_return_pct_with_and_without_cost(self) -> None:
        gross = compute_trade_return_pct(100.0, 110.0, include_cost=False)
        self.assertAlmostEqual(gross, 10.0)

        net = compute_trade_return_pct(
            100.0, 100.0, include_cost=True, fee_discount=0.6
        )
        # Round-trip fee (0.0855% * 2) + tax (0.3%) ≈ -0.4706%
        self.assertLess(net, -0.46)
        self.assertGreater(net, -0.48)

    def test_mode_a_uses_t_plus_1_open_skips_limit_up_and_dedupes(self) -> None:
        # Day 0: signal close=100; Day 1: entry open=102; Day 6 (entry+5): close=112
        bars = _make_bars(
            [
                (100.0, 101.0, 99.0, 100.0, 1_000_000),  # 0 signal
                (102.0, 105.0, 101.0, 104.0, 1_000_000),  # 1 entry (T+1 open=102)
                (104.0, 106.0, 103.0, 105.0, 1_000_000),  # 2 (deduped signal)
                (105.0, 107.0, 104.0, 106.0, 1_000_000),  # 3
                (106.0, 108.0, 105.0, 107.0, 1_000_000),  # 4
                (107.0, 109.0, 106.0, 108.0, 1_000_000),  # 5
                (108.0, 113.0, 107.0, 112.0, 1_000_000),  # 6 exit (close=112)
                (112.0, 112.0, 112.0, 112.0, 1_000_000),  # 7
            ]
        )
        trades, skipped = simulate_trades_for_stock(
            "2330",
            "台積電",
            bars,
            [0, 2],
            mode="fixed",
            hold_days=5,
            include_cost=False,
            dedupe=True,
        )
        self.assertEqual(skipped, 0)
        self.assertEqual(len(trades), 1)
        self.assertAlmostEqual(float(trades[0]["entry_price"]), 102.0)
        self.assertAlmostEqual(float(trades[0]["exit_price"]), 112.0)
        self.assertEqual(trades[0]["hold_days"], 5)
        self.assertEqual(trades[0]["exit_reason"], "到期(5日)")

        # Limit-up locked entry (open==high==low, gap >= 9.5%) is skipped
        lu_bars = _make_bars(
            [
                (100.0, 100.0, 100.0, 100.0, 1_000_000),
                (110.0, 110.0, 110.0, 110.0, 1_000_000),  # locked +10%
                *[(110.0, 111.0, 109.0, 110.0, 1_000_000)] * 6,
            ]
        )
        lu_trades, lu_skipped = simulate_trades_for_stock(
            "2330",
            "台積電",
            lu_bars,
            [0],
            mode="fixed",
            hold_days=5,
            skip_limit_up=True,
        )
        self.assertEqual(lu_trades, [])
        self.assertEqual(lu_skipped, 1)

    def test_mode_b_sl_tp_gap_down_and_same_bar_conservative_rule(self) -> None:
        # 1) Same bar hits both SL (-7% = 93) and TP (+15% = 115) -> conservative SL first
        both_bars = _make_bars(
            [
                (100.0, 100.0, 100.0, 100.0, 1_000_000),  # 0 signal
                (100.0, 118.0, 92.0, 105.0, 1_000_000),  # 1 entry=100, hits both
                *[(105.0, 106.0, 104.0, 105.0, 1_000_000)] * 6,
            ]
        )
        trades_both, _ = simulate_trades_for_stock(
            "1111",
            "測試A",
            both_bars,
            [0],
            mode="sl_tp",
            hold_days=5,
            stop_loss_pct=7.0,
            take_profit_pct=15.0,
            include_cost=False,
        )
        self.assertEqual(len(trades_both), 1)
        self.assertEqual(trades_both[0]["exit_reason"], "停損")
        self.assertAlmostEqual(float(trades_both[0]["exit_price"]), 93.0)

        # 2) Gap-down below SL on day 2 executes at open (88), not 93
        gap_bars = _make_bars(
            [
                (100.0, 100.0, 100.0, 100.0, 1_000_000),
                (100.0, 102.0, 99.0, 101.0, 1_000_000),  # 1 entry=100
                (88.0, 90.0, 87.0, 89.0, 1_000_000),  # 2 gap down SL
                *[(89.0, 90.0, 88.0, 89.0, 1_000_000)] * 5,
            ]
        )
        trades_gap, _ = simulate_trades_for_stock(
            "2222",
            "測試B",
            gap_bars,
            [0],
            mode="sl_tp",
            hold_days=5,
            stop_loss_pct=7.0,
            take_profit_pct=15.0,
            include_cost=False,
        )
        self.assertEqual(trades_gap[0]["exit_reason"], "停損(跳空)")
        self.assertAlmostEqual(float(trades_gap[0]["exit_price"]), 88.0)

        # 3) Intraday TP hits +15% = 115
        tp_bars = _make_bars(
            [
                (100.0, 100.0, 100.0, 100.0, 1_000_000),
                (100.0, 102.0, 99.0, 101.0, 1_000_000),
                (101.0, 116.0, 101.0, 114.0, 1_000_000),  # 2 TP hit
                *[(114.0, 115.0, 113.0, 114.0, 1_000_000)] * 5,
            ]
        )
        trades_tp, _ = simulate_trades_for_stock(
            "3333",
            "測試C",
            tp_bars,
            [0],
            mode="sl_tp",
            hold_days=5,
            stop_loss_pct=7.0,
            take_profit_pct=15.0,
            include_cost=False,
        )
        self.assertEqual(trades_tp[0]["exit_reason"], "停利")
        self.assertAlmostEqual(float(trades_tp[0]["exit_price"]), 115.0)

    def test_run_backtest_end_to_end_and_routes(self) -> None:
        try:
            from app import create_app
        except ImportError:
            self.skipTest("Flask/pandas not available in this Python environment")

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "bt.db")
            now = dt.datetime.now(dt.timezone.utc)
            base = dt.date(2026, 8, 1)
            with db_session(db_path) as conn:
                for i in range(90):
                    d = base + dt.timedelta(days=i)
                    # Steady uptrending index -> bullish regime once n >= 60
                    idx_close = 20000.0 + i * 20.0
                    upsert_market_overview(
                        conn,
                        {
                            "date": d.isoformat(),
                            "index_close": idx_close,
                            "fetched_at": now.isoformat(timespec="seconds"),
                            "source_status": "",
                        },
                    )
                    # Stock 2330: flat until day 62, then gap-up breakout, then rises
                    if i == 62:
                        o, h, low, c, v = 102.0, 106.0, 102.0, 105.5, 2_500_000
                    elif i > 62:
                        step = i - 62
                        o = 105.5 + step * 0.8
                        c = o + 0.5
                        h = c + 0.5
                        low = o - 0.3
                        v = 1_500_000
                    else:
                        o, h, low, c, v = 100.0, 100.5, 99.5, 100.0, 1_000_000

                    upsert_bars(
                        conn,
                        d,
                        [DailyBar(d, "2330", "台積電", o, h, low, c, v, "TWSE")],
                        fetched_at=now,
                    )
                    upsert_institution_trades(
                        conn,
                        d,
                        [
                            InstitutionTrade(
                                d, "2330", "台積電", 500_000, 200_000, 0, 700_000, "TWSE"
                            )
                        ],
                    )
                    upsert_stock_margin(
                        conn,
                        d,
                        [
                            MarginTrade(
                                d, "2330", "台積電", "TWSE", 1000, 990, -10, 10000, 100, 105, 5, 10000, 0
                            )
                        ],
                    )

                res_sig = run_backtest(
                    conn,
                    target="sig_gap_up",
                    mode="fixed",
                    hold_days=10,
                    min_volume_lots=500,
                    include_cost=True,
                )
                self.assertEqual(res_sig["total_trade_count"], 1)
                self.assertEqual(len(res_sig["horizon_summaries"]), 3)
                self.assertEqual(res_sig["trades"][0]["regime"], "bullish")
                self.assertGreater(float(res_sig["trades"][0]["return_pct"]), 0.0)

                res_strat = run_backtest(
                    conn,
                    target="strat_chip_consolidation",
                    mode="sl_tp",
                    hold_days=20,
                    stop_loss_pct=7.0,
                    take_profit_pct=15.0,
                    min_volume_lots=500,
                    include_cost=True,
                )
                self.assertGreaterEqual(res_strat["total_trade_count"], 1)

            old_db = os.environ.get("STOCK_DB_PATH")
            os.environ["STOCK_DB_PATH"] = db_path
            try:
                app = create_app()
                client = app.test_client()

                r_blank = client.get("/backtest")
                self.assertEqual(r_blank.status_code, 200)
                self.assertIn("策略與形態歷史回測", r_blank.get_data(as_text=True))

                r_a = client.get(
                    "/backtest?submitted=1&target=sig_gap_up&mode=fixed&hold_days=10&cost=1&skip_limit_up=1&dedupe=1"
                )
                self.assertEqual(r_a.status_code, 200)
                html_a = r_a.get_data(as_text=True)
                self.assertIn("模式 A：持有 5 / 10 / 20 日績效對照", html_a)
                self.assertIn("2330", html_a)
                self.assertIn("多頭", html_a)

                r_b = client.get(
                    "/backtest?submitted=1&target=strat_chip_consolidation&mode=sl_tp&hold_days=20&stop_loss=&take_profit=&cost=1&skip_limit_up=1&dedupe=1"
                )
                self.assertEqual(r_b.status_code, 200)
                html_b = r_b.get_data(as_text=True)
                self.assertIn("模式 B：停損／停利整體績效", html_b)
                self.assertIn("停損 無", html_b)
                self.assertIn("停利 無", html_b)
            finally:
                if old_db is None:
                    os.environ.pop("STOCK_DB_PATH", None)
                else:
                    os.environ["STOCK_DB_PATH"] = old_db


if __name__ == "__main__":
    unittest.main()
