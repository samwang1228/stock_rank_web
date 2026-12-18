"""Tests for technical indicators (BB, MACD, KD, RSI) and /kline subplots."""

from __future__ import annotations

import datetime as dt
import os
import tempfile
import unittest

from indicators import (
    calculate_bollinger_bands,
    calculate_kd,
    calculate_macd,
    calculate_rsi,
)


class IndicatorCalculationTests(unittest.TestCase):
    """Verify Bollinger Bands, MACD, KD, and RSI on synthetic price series."""

    def test_bollinger_bands_flat_series(self) -> None:
        closes = [100.0] * 25
        bb = calculate_bollinger_bands(closes, period=20, num_std=2.0)
        self.assertIsNone(bb["mid"][18])
        self.assertAlmostEqual(float(bb["mid"][19]), 100.0)
        self.assertAlmostEqual(float(bb["upper"][19]), 100.0)
        self.assertAlmostEqual(float(bb["lower"][19]), 100.0)

    def test_macd_lengths_and_warmup(self) -> None:
        closes = [100.0 + i * 0.5 for i in range(45)]
        macd = calculate_macd(closes, fast=12, slow=26, signal=9)
        self.assertEqual(len(macd["dif"]), 45)
        self.assertEqual(len(macd["dea"]), 45)
        self.assertEqual(len(macd["hist"]), 45)
        # slow=26 warmup: index 24 is None, index 25 is first DIF
        self.assertIsNone(macd["dif"][24])
        self.assertIsNotNone(macd["dif"][25])
        # signal=9 on DIF starting at index 25: first DEA at index 33
        self.assertIsNone(macd["dea"][32])
        self.assertIsNotNone(macd["dea"][33])
        self.assertGreater(float(macd["dif"][-1]), 0.0)

    def test_kd_bounded_and_flat_stays_50(self) -> None:
        highs = [100.0] * 15
        lows = [100.0] * 15
        closes = [100.0] * 15
        kd = calculate_kd(highs, lows, closes, period=9)
        self.assertIsNone(kd["k"][7])
        self.assertAlmostEqual(float(kd["k"][8]), 50.0)
        self.assertAlmostEqual(float(kd["d"][8]), 50.0)

        # Rising series should push K > D > 50
        up_c = [100.0 + i for i in range(20)]
        up_h = [c + 1.0 for c in up_c]
        up_l = [c - 1.0 for c in up_c]
        up_kd = calculate_kd(up_h, up_l, up_c, period=9)
        self.assertGreater(float(up_kd["k"][-1]), float(up_kd["d"][-1]))
        self.assertLessEqual(float(up_kd["k"][-1]), 100.0)

    def test_rsi_monotone_up_is_100_and_down_is_0(self) -> None:
        up = [100.0 + i for i in range(20)]
        rsi_up = calculate_rsi(up, period=14)
        self.assertIsNone(rsi_up[13])
        self.assertAlmostEqual(float(rsi_up[14]), 100.0)

        down = [200.0 - i for i in range(20)]
        rsi_down = calculate_rsi(down, period=14)
        self.assertAlmostEqual(float(rsi_down[14]), 0.0)


class KlineIndicatorRouteTests(unittest.TestCase):
    """Verify /kline renders indicator traces and institutional subplot."""

    def test_kline_renders_all_selected_indicators(self) -> None:
        try:
            from app import create_app
            from stock_db import (
                db_session,
                upsert_bars,
                upsert_institution_trades,
            )
            from tw_market_data import DailyBar, InstitutionTrade
        except ImportError:
            self.skipTest("Flask/pandas not available in this Python environment")

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "kline_ind.db")
            now = dt.datetime.now(dt.timezone.utc)
            base = dt.date(2026, 10, 1)
            with db_session(db_path) as conn:
                for i in range(45):
                    d = base + dt.timedelta(days=i)
                    c = 100.0 + i * 0.4 + (1.5 if i % 2 == 0 else -1.0)
                    upsert_bars(
                        conn,
                        d,
                        [DailyBar(d, "2330", "台積電", c - 0.5, c + 1.5, c - 1.5, c, 10000, "TWSE")],
                        fetched_at=now,
                    )
                    upsert_institution_trades(
                        conn,
                        d,
                        [InstitutionTrade(d, "2330", "台積電", 500000, 100000, -50000, 550000, "TWSE")],
                    )

            old_db = os.environ.get("STOCK_DB_PATH")
            os.environ["STOCK_DB_PATH"] = db_path
            try:
                app = create_app()
                client = app.test_client()

                import json
                import re

                resp = client.get(
                    "/kline?code=2330&ind=bb&ind=inst&ind=macd&ind=kd&ind=rsi"
                )
                self.assertEqual(resp.status_code, 200)
                html = resp.get_data(as_text=True)
                match = re.search(
                    r"const fig = JSON\.parse\((\".*?\")\);", html, re.DOTALL
                )
                self.assertIsNotNone(match, "Expected Plotly JSON payload in HTML")
                fig_obj = json.loads(json.loads(match.group(1)))
                trace_names = {t.get("name") for t in fig_obj.get("data", [])}
                for expected in (
                    "BB上軌",
                    "BB下軌",
                    "外資(張)",
                    "投信(張)",
                    "自營商(張)",
                    "三大合計(張)",
                    "MACD柱",
                    "DIF",
                    "DEA",
                    "K(9)",
                    "D(9)",
                    "RSI(14)",
                ):
                    self.assertIn(expected, trace_names)
            finally:
                if old_db is None:
                    os.environ.pop("STOCK_DB_PATH", None)
                else:
                    os.environ["STOCK_DB_PATH"] = old_db


if __name__ == "__main__":
    unittest.main()
