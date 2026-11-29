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


if __name__ == "__main__":
    unittest.main()
