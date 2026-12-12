"""Tests for daily candlestick change labels and directions."""

from __future__ import annotations

import unittest

from app import _daily_change_info, _volume_change_directions


class DailyChangeInfoTests(unittest.TestCase):
    """Verify candle direction follows prior-close price changes."""

    def test_labels_and_direction_use_previous_close(self) -> None:
        """A gap-up candle remains red even when close is below its open."""
        labels, directions = _daily_change_info(
            [100.0, 110.0, 100.0, 100.0, 100.0],
            [105.0, 106.0, 106.0, 90.0, 91.0],
            previous_close=100.0,
        )

        self.assertEqual(
            labels,
            ["+5.00%", "+0.95%", "+0.00%", "-15.09%", "+1.11%"],
        )
        self.assertEqual(directions, [1, 1, 0, -1, 1])

    def test_first_bar_without_previous_close_uses_open_close_direction(self) -> None:
        """Label the first return as unavailable but color its candle."""
        labels, directions = _daily_change_info(
            [101.0, 99.0],
            [100.0, 100.0],
        )

        self.assertEqual(labels, ["無前日資料", "+0.00%"])
        self.assertEqual(directions, [-1, 0])


class VolumeChangeDirectionTests(unittest.TestCase):
    """Verify market-volume colors can reflect day-over-day changes."""

    def test_missing_or_unchanged_volume_is_neutral(self) -> None:
        """Return neutral when volume cannot be compared or is unchanged."""
        self.assertEqual(
            _volume_change_directions([None, 100.0, 130.0, 130.0, 80.0, None]),
            [0, 0, 1, 0, -1, 0],
        )


if __name__ == "__main__":
    unittest.main()
