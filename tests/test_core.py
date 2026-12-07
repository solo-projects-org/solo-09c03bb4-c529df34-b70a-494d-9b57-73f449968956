"""闭区间数学与入参归一化的单元测试（stdlib unittest，无外部依赖）。"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.intervals import (  # noqa: E402
    difference_interval,
    intersect_intervals,
    min_gap_at_minute,
)
from app.schemas import ReadingIn, normalize_layer  # noqa: E402
from pydantic import ValidationError  # noqa: E402


class IntervalMathTests(unittest.TestCase):
    def test_intersection_basic(self):
        self.assertEqual(intersect_intervals([(20, 24), (22, 25)]), (22, 24))

    def test_intersection_chain_and_endpoint_touch(self):
        # 闭区间端点相接：[10,15] 与 [15,20] 交集为退化区间 [15,15]，仍相容。
        self.assertEqual(
            intersect_intervals([(10, 15), (15, 20), (14, 16)]), (15, 15)
        )

    def test_intersection_disjoint_is_none(self):
        self.assertIsNone(intersect_intervals([(10, 12), (13, 15)]))

    def test_intersection_empty_input(self):
        self.assertIsNone(intersect_intervals([]))

    def test_difference_and_min_gap(self):
        # S=[21,23], R=[15,17] -> 差值区间 [4,8]，最小保守差值 4。
        self.assertEqual(difference_interval((21, 23), (15, 17)), (4, 8))
        self.assertEqual(min_gap_at_minute((21, 23), (15, 17)), 4.0)

    def test_strict_threshold_boundary(self):
        gap = min_gap_at_minute((20, 22), (15, 15))  # = 5
        self.assertFalse(gap > 5)   # 等于阈值不算“超过”
        self.assertTrue(gap > 4.9)


class ReadingNormalizationTests(unittest.TestCase):
    def test_scalar_becomes_degenerate_interval(self):
        r = ReadingIn(minute=1, moisture=20.5)
        self.assertEqual((r.low_value, r.high_value), (20.5, 20.5))

    def test_low_high_aliases(self):
        r = ReadingIn(minute=1, moisture_low=18, moisture_high=22)
        self.assertEqual((r.low_value, r.high_value), (18.0, 22.0))
        r2 = ReadingIn(minute=1, low=18.0, high=22.0)
        self.assertEqual((r2.low_value, r2.high_value), (18.0, 22.0))

    def test_range_array_and_object(self):
        r = ReadingIn(minute=1, moisture_range=[18, 22])
        self.assertEqual((r.low_value, r.high_value), (18.0, 22.0))
        r2 = ReadingIn(minute=1, interval={"low": 17, "high": 23})
        self.assertEqual((r2.low_value, r2.high_value), (17.0, 23.0))

    def test_reversed_interval_rejected(self):
        with self.assertRaises(ValidationError):
            ReadingIn(minute=1, moisture_low=30, moisture_high=10)

    def test_missing_value_rejected(self):
        with self.assertRaises(ValidationError):
            ReadingIn(minute=1)

    def test_layer_aliases(self):
        self.assertEqual(normalize_layer("表层"), "surface")
        self.assertEqual(normalize_layer("根层"), "root")
        self.assertEqual(normalize_layer("ROOT"), "root")
        with self.assertRaises(ValueError):
            normalize_layer("deep-layer-x")


if __name__ == "__main__":
    unittest.main(verbosity=2)
