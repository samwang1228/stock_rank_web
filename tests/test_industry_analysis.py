"""Tests for industry return and breadth summaries."""

from __future__ import annotations

import datetime as dt
import unittest
from unittest.mock import patch

from app import _add_rotation_scores, _build_industry_data, _percentile_ranks


class BuildIndustryDataTests(unittest.TestCase):
    """Verify industry performance metrics against a controlled index."""

    def setUp(self) -> None:
        """Create 31 aligned trading dates and constituent price histories."""
        self.dates = [
            dt.date(2026, 1, 1) + dt.timedelta(days=day)
            for day in range(31)
        ]
        self.descending_dates = list(reversed(self.dates))
        closes_by_code = {"2330": 110.0, "2303": 90.0, "3034": 100.0}
        self.stock_rows = [
            {
                "code": code,
                "name": code,
                "date": date.isoformat(),
                "close": (
                    closes_by_code[code]
                    if date == self.dates[-1]
                    else 100.0
                ),
                "volume": 200 if date == self.dates[-1] else 100,
            }
            for code in closes_by_code
            for date in self.dates
        ]
        self.index_rows = [
            {
                "date": date.isoformat(),
                "index_close": 105.0 if date == self.dates[-1] else 100.0,
            }
            for date in self.descending_dates
        ]

    def _build_summary(self, index_rows: list[dict[str, object]]) -> dict:
        """Build one test sector using mocked database selectors."""
        with (
            patch(
                "services.market_service.TW_SECTOR_MAP",
                {
                    "測試產業": {
                        "description": "測試",
                        "stocks": {
                            "2330": "台積電",
                            "2303": "聯電",
                            "3034": "聯詠",
                        },
                    }
                },
            ),
            patch(
                "services.market_service.list_trading_dates",
                return_value=self.descending_dates,
            ),
            patch(
                "services.market_service.select_close_volume_for_dates",
                return_value=self.stock_rows,
            ),
            patch(
                "services.market_service.select_market_overview",
                return_value=index_rows,
            ),
        ):
            summary, _, _ = _build_industry_data(None)
        return summary[0]

    def test_computes_median_breadth_and_relative_index_returns(self) -> None:
        """Use the same stock cohort and trading dates for all metrics."""
        row = self._build_summary(self.index_rows)

        for window in (1, 7, 30):
            self.assertEqual(row["median_returns"][window], 0.0)
            self.assertEqual(row["up_counts"][window], {"up": 1, "total": 3})
            self.assertAlmostEqual(row["up_ratios"][window], 100 / 3)
            self.assertAlmostEqual(row["relative_returns"][window], -5.0)
        self.assertAlmostEqual(row["turnover_heat"], 2.0)

    def test_relative_return_is_missing_without_aligned_index_dates(self) -> None:
        """Do not compare sector performance with a mismatched index window."""
        index_rows = [
            row for row in self.index_rows if row["date"] != self.dates[-1].isoformat()
        ]

        summary = self._build_summary(index_rows)

        self.assertIsNone(summary["relative_returns"][1])
        self.assertIsNone(summary["relative_returns"][7])
        self.assertIsNone(summary["relative_returns"][30])
        self.assertIsNone(summary["rotation_score"])

    def test_percentile_ranks_handle_ties_and_missing_values(self) -> None:
        """Ties share their average rank and missing data remains unranked."""
        scores = _percentile_ranks(
            {"low-a": 1.0, "low-b": 1.0, "high": 3.0, "missing": None}
        )

        self.assertEqual(scores["low-a"], 25.0)
        self.assertEqual(scores["low-b"], 25.0)
        self.assertEqual(scores["high"], 100.0)
        self.assertIsNone(scores["missing"])

    def test_rotation_score_applies_weighted_component_percentiles(self) -> None:
        """Combine 7/30-day momentum, breadth, and turnover ranks."""
        rows = [
            {
                "sector": "momentum",
                "relative_returns": {7: 3.0, 30: 6.0},
                "up_ratios": {7: 50.0, 30: 50.0},
                "turnover_heat": 0.5,
            },
            {
                "sector": "participation",
                "relative_returns": {7: 2.0, 30: 4.0},
                "up_ratios": {7: 80.0, 30: 80.0},
                "turnover_heat": 1.0,
            },
            {
                "sector": "turnover",
                "relative_returns": {7: 1.0, 30: 2.0},
                "up_ratios": {7: 20.0, 30: 20.0},
                "turnover_heat": 2.0,
            },
            {
                "sector": "incomplete",
                "relative_returns": {7: 100.0, 30: 100.0},
                "up_ratios": {7: 100.0, 30: 100.0},
                "turnover_heat": None,
            },
        ]

        _add_rotation_scores(rows)

        scores = {row["sector"]: row["rotation_score"] for row in rows}
        self.assertAlmostEqual(scores["momentum"], 57.5)
        self.assertAlmostEqual(scores["participation"], 67.5)
        self.assertAlmostEqual(scores["turnover"], 25.0)
        self.assertIsNone(scores["incomplete"])


if __name__ == "__main__":
    unittest.main()
