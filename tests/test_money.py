# -*- coding: utf-8 -*-
"""金额计算测试：重点验证「分摊零尾差」，这是财务对账的生死线。"""
import random
import unittest
from decimal import Decimal

from app.domain.money import (
    allocate, check_no_negative, from_cents, round_half_up, to_cents,
)


class TestCents(unittest.TestCase):
    def test_to_from_cents(self):
        self.assertEqual(to_cents("129.00"), 12900)
        self.assertEqual(to_cents(Decimal("0.01")), 1)
        self.assertEqual(to_cents("0.005"), 1)      # 四舍五入，不是银行家舍入
        self.assertEqual(to_cents("0.004"), 0)
        self.assertEqual(from_cents(12900), "129.00")
        self.assertEqual(from_cents(1), "0.01")
        self.assertEqual(from_cents(-50), "-0.50")

    def test_float_rejected(self):
        with self.assertRaises(TypeError):
            to_cents(1.5)

    def test_round_half_up_vs_builtin(self):
        # Python 内置 round(2.5) == 2（银行家舍入），金额场景必须用 HALF_UP
        self.assertEqual(round_half_up(Decimal("2.5")), 3)
        self.assertEqual(round_half_up(Decimal("3.5")), 4)
        self.assertEqual(round_half_up(Decimal("0.5")), 1)
        self.assertEqual(round_half_up(Decimal("0.499")), 0)


class TestAllocate(unittest.TestCase):
    def test_basic(self):
        # 100 分按 1:1:1 分摊，必然有 1 分尾差
        r = allocate(100, [100, 100, 100])
        self.assertEqual(sum(r), 100)
        self.assertEqual(len(r), 3)
        self.assertTrue(all(v <= 100 for v in r))

    def test_exact_division(self):
        self.assertEqual(allocate(300, [100, 200]), [100, 200])
        self.assertEqual(allocate(0, [50, 50]), [0, 0])

    def test_single_item(self):
        self.assertEqual(allocate(77, [1000]), [77])

    def test_negative_total(self):
        r = allocate(-100, [100, 100, 100])
        self.assertEqual(sum(r), -100)
        self.assertTrue(all(v >= -100 for v in r))

    def test_overflow_rejected(self):
        # 优惠不能超过可分摊基数，否则会出现负价
        with self.assertRaises(ValueError):
            allocate(101, [100])

    def test_zero_weights(self):
        self.assertEqual(allocate(0, [0, 0]), [0, 0])
        with self.assertRaises(ValueError):
            allocate(10, [0, 0])

    def test_empty(self):
        self.assertEqual(allocate(0, []), [])

    def test_random_zero_error(self):
        """随机 2000 组：Σ分摊 == 总额，且每项不超过权重、非负。"""
        rnd = random.Random(20261212)
        for _ in range(2000):
            n = rnd.randint(1, 8)
            weights = [rnd.randint(1, 500000) for _ in range(n)]
            total = rnd.randint(0, sum(weights))
            res = allocate(total, weights)
            self.assertEqual(sum(res), total, f"尾差：{res} vs {total}")
            for r, w in zip(res, weights):
                self.assertGreaterEqual(r, 0)
                self.assertLessEqual(r, w, "单项分摊超过权重")

    def test_is_integer_only(self):
        with self.assertRaises(TypeError):
            allocate(Decimal("10"), [100])


class TestGuards(unittest.TestCase):
    def test_check_no_negative(self):
        check_no_negative(a=0, b=1)
        with self.assertRaises(ValueError):
            check_no_negative(a=-1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
