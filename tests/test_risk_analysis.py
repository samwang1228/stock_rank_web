"""Tests for stock risk indicator calculations."""

from __future__ import annotations

import unittest
from dataclasses import dataclass

from risk_analysis import calculate_stock_risk


@dataclass(frozen=True)
class TestBar:
    """Provide a minimal OHLC bar for risk calculation tests."""

    high: float
    low: float
    close: float


class CalculateStockRiskTests(unittest.TestCase):
    """Verify risk indicators for controlled synthetic price series."""

    def test_flat_prices_have_zero_volatility_and_drawdown(self) -> None:
        """Flat prices should have no return volatility or drawdown."""
        bars = [TestBar(high=101, low=99, close=100) for _ in range(60)]

        metrics = calculate_stock_risk(bars)

        self.assertEqual(metrics["volatility_20d_pct"], 0.0)
        self.assertEqual(metrics["atr_14"], 2.0)
        self.assertEqual(metrics["atr_14_pct"], 2.0)
        self.assertEqual(metrics["max_drawdown_20d_pct"], 0.0)
        self.assertEqual(metrics["max_drawdown_60d_pct"], 0.0)

    def test_max_drawdown_uses_peak_to_later_trough(self) -> None:
        """Drawdown should measure the decline from a prior peak."""
        closes = [100, 120, 90, *([110] * 17)]
        bars = [
            TestBar(high=close + 1, low=close - 1, close=close)
            for close in closes
        ]

        metrics = calculate_stock_risk(bars)

        self.assertAlmostEqual(metrics["max_drawdown_20d_pct"], -25.0)
        self.assertIsNone(metrics["max_drawdown_60d_pct"])

    def test_insufficient_history_returns_none_for_longer_windows(
        self,
    ) -> None:
        """Long-window indicators should be missing without enough bars."""
        bars = [TestBar(high=101, low=99, close=100) for _ in range(19)]

        metrics = calculate_stock_risk(bars)

        self.assertIsNone(metrics["volatility_20d_pct"])
        self.assertIsNone(metrics["max_drawdown_20d_pct"])
        self.assertIsNone(metrics["max_drawdown_60d_pct"])

    def test_strategy_risk_filters_and_presets(self) -> None:
        """Verify /strategy risk filters select low-vol vs high-vol stocks."""
        try:
            import datetime as dt
            import os
            import tempfile

            from app import create_app
            from stock_db import db_session, upsert_bars
            from tw_market_data import DailyBar
        except ImportError:
            self.skipTest("Flask/pandas not available in this Python environment")

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "risk_strategy.db")
            now = dt.datetime.now(dt.timezone.utc)
            base = dt.date(2026, 11, 2)
            with db_session(db_path) as conn:
                for i in range(25):
                    d = base + dt.timedelta(days=i)
                    # 1111: low-vol steady stock (ATR/price ~1%, DD 0%)
                    # 2222: high-vol choppy stock (ATR/price ~6%, large swing)
                    c_high = 100.0 + (12.0 if i % 2 == 0 else -12.0)
                    upsert_bars(
                        conn,
                        d,
                        [
                            DailyBar(d, "1111", "穩健股", 100, 100.5, 99.5, 100, 10000, "TWSE"),
                            DailyBar(d, "2222", "高波動股", c_high, c_high + 4, c_high - 4, c_high, 10000, "TWSE"),
                        ],
                        fetched_at=now,
                    )

            old_db = os.environ.get("STOCK_DB_PATH")
            os.environ["STOCK_DB_PATH"] = db_path
            try:
                app = create_app()
                client = app.test_client()

                # Low-vol defense filter: min_dd_20d=-8, max_atr_pct=2.5 -> matches 1111 only
                r_low = client.get("/strategy?min_dd_20d=-8&max_atr_pct=2.5")
                self.assertEqual(r_low.status_code, 200)
                html_low = r_low.get_data(as_text=True)
                self.assertIn("1111", html_low)
                self.assertNotIn("2222", html_low)
                self.assertIn("低波動抗跌慢牛", html_low)
                self.assertIn("高波動短線動能", html_low)
                self.assertIn("波動收斂待變盤", html_low)

                # High-vol filter: min_atr_pct=3.5 -> matches 2222 only
                r_high = client.get("/strategy?min_atr_pct=3.5")
                self.assertEqual(r_high.status_code, 200)
                html_high = r_high.get_data(as_text=True)
                self.assertIn("2222", html_high)
                self.assertNotIn("1111", html_high)

                # Vol squeeze filter: max_vol_20d=25 -> matches 1111 only
                r_sq = client.get("/strategy?max_vol_20d=25")
                self.assertEqual(r_sq.status_code, 200)
                html_sq = r_sq.get_data(as_text=True)
                self.assertIn("1111", html_sq)
                self.assertNotIn("2222", html_sq)
            finally:
                if old_db is None:
                    os.environ.pop("STOCK_DB_PATH", None)
                else:
                    os.environ["STOCK_DB_PATH"] = old_db


if __name__ == "__main__":
    unittest.main()
