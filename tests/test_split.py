# -*- coding: utf-8 -*-
"""拆单与分摊测试：多商家 + 平台券 + 店铺券，金额必须零误差。"""
import unittest
from decimal import Decimal

from app.domain.money import allocate
from app.domain.split import (
    CartLine, SplitError, build_sub_orders, split_groups, validate_allocation,
)


def make_lines():
    """3 个商家：m101 两行共 200 元，m102 一行 60 元，m103 一行 99 元。"""
    return [
        CartLine(sku_id=1, spu_id=11, merchant_id=101, unit_price=10000, qty=1,
                 sku_no="SKU1", title="T恤", warehouse_id=1),
        CartLine(sku_id=2, spu_id=12, merchant_id=101, unit_price=5000, qty=2,
                 sku_no="SKU2", title="袜子", warehouse_id=1),
        CartLine(sku_id=3, spu_id=13, merchant_id=102, unit_price=3000, qty=2,
                 sku_no="SKU3", title="杯子", warehouse_id=2),
        CartLine(sku_id=4, spu_id=14, merchant_id=103, unit_price=9900, qty=1,
                 sku_no="SKU4", title="耳机", warehouse_id=3),
    ]


class TestSplitGroups(unittest.TestCase):
    def test_split_by_merchant(self):
        groups = split_groups(make_lines())
        self.assertEqual(len(groups), 3)
        self.assertEqual([len(g) for g in groups], [2, 1, 1])

    def test_split_by_warehouse(self):
        lines = [
            CartLine(sku_id=1, spu_id=1, merchant_id=101, unit_price=100, qty=1, warehouse_id=1),
            CartLine(sku_id=2, spu_id=2, merchant_id=101, unit_price=100, qty=1, warehouse_id=2),
        ]
        self.assertEqual(len(split_groups(lines)), 2)          # 按仓拆成 2 单
        self.assertEqual(len(split_groups(lines, dims=("merchant_id",))), 1)

    def test_empty(self):
        with self.assertRaises(SplitError):
            split_groups([])


class TestBuildSubOrders(unittest.TestCase):
    def setUp(self):
        self.lines = make_lines()
        self.subs = build_sub_orders(
            self.lines,
            platform_discount=2000,
            shop_discounts={101: 1500, 102: 300},
        )

    def test_count_and_merchant(self):
        self.assertEqual(len(self.subs), 3)
        self.assertEqual([s.merchant_id for s in self.subs], [101, 102, 103])

    def test_goods_amount(self):
        self.assertEqual([s.goods_amount for s in self.subs], [20000, 6000, 9900])
        self.assertEqual(sum(s.goods_amount for s in self.subs), 35900)

    def test_shop_discount_scoped(self):
        """店铺券只能落在自己的商家上。"""
        by_mid = {s.merchant_id: s for s in self.subs}
        self.assertEqual(by_mid[101].shop_discount, 1500)
        self.assertEqual(by_mid[102].shop_discount, 300)
        self.assertEqual(by_mid[103].shop_discount, 0)

    def test_platform_discount_shared(self):
        """平台券跨商家分摊，Σ 必须等于 2000。"""
        self.assertEqual(sum(s.platform_discount for s in self.subs), 2000)

    def test_total_discount_zero_error(self):
        """★ 核心断言：Σ子单优惠 == 平台券 + 店铺券，一分不差。"""
        total = sum(s.discount_amount for s in self.subs)
        self.assertEqual(total, 2000 + 1500 + 300)
        self.assertEqual(total, sum(s.shop_discount + s.platform_discount for s in self.subs))

    def test_pay_amount_formula(self):
        for s in self.subs:
            self.assertEqual(
                s.pay_amount, s.goods_amount - s.discount_amount + s.freight_amount
            )
        self.assertEqual(sum(s.pay_amount for s in self.subs), 35900 - 3800)

    def test_line_allocation(self):
        """子单内优惠摊到行，Σ行分摊 == 子单优惠，Σ行金额 == 优惠后金额。"""
        for s in self.subs:
            self.assertEqual(sum(ln.share_discount for ln in s.lines), s.discount_amount)
            self.assertEqual(
                sum(ln.amount for ln in s.lines),
                s.goods_amount - s.discount_amount,
            )
            for ln in s.lines:
                self.assertGreaterEqual(ln.amount, 0, "出现负价")

    def test_commission_snapshot(self):
        """佣金按 (商品金额 - 优惠) × 费率，四舍五入到分。"""
        by_mid = {s.merchant_id: s for s in self.subs}
        # 101: base=17415 × 0.05 = 870.75 -> 871
        self.assertEqual(by_mid[101].commission_amount, 871)
        # 102: base=5366 × 0.05 = 268.3 -> 268
        self.assertEqual(by_mid[102].commission_amount, 268)
        # 103: base=9319 × 0.05 = 465.95 -> 466
        self.assertEqual(by_mid[103].commission_amount, 466)

    def test_merchant_receivable(self):
        for s in self.subs:
            self.assertEqual(
                s.merchant_receivable, s.pay_amount - s.commission_amount
            )

    def test_validator_passes(self):
        validate_allocation(self.subs, self.lines)

    def test_freight(self):
        subs = build_sub_orders(
            self.lines,
            freight_resolver=lambda g: 800 if g[0].merchant_id == 102 else 0,
        )
        by_mid = {s.merchant_id: s for s in subs}
        self.assertEqual(by_mid[102].freight_amount, 800)
        self.assertEqual(by_mid[101].freight_amount, 0)
        # 运费不参与优惠、不参与计佣
        self.assertEqual(by_mid[102].pay_amount, 6000 + 800)
        self.assertEqual(by_mid[102].commission_amount, 300)

    def test_activity_rate_priority(self):
        subs = build_sub_orders(
            self.lines,
            merchant_rates={101: Decimal("0.05")},
            category_rates={101: Decimal("0.03")},
            activity_rates={101: Decimal("0.01")},
        )
        by_mid = {s.merchant_id: s for s in subs}
        self.assertEqual(by_mid[101].commission_rate, Decimal("0.01"))


class TestSplitErrors(unittest.TestCase):
    def test_unknown_merchant_coupon(self):
        with self.assertRaises(SplitError):
            build_sub_orders(make_lines(), shop_discounts={999: 100})

    def test_discount_exceeds_goods(self):
        """优惠超过商品金额必须报错，不能算出负价。"""
        lines = [CartLine(sku_id=1, spu_id=1, merchant_id=101, unit_price=100, qty=1)]
        with self.assertRaises((SplitError, ValueError)):
            build_sub_orders(lines, platform_discount=200)

    def test_negative_discount(self):
        with self.assertRaises(SplitError):
            build_sub_orders(make_lines(), platform_discount=-1)

    def test_empty_lines(self):
        with self.assertRaises(SplitError):
            build_sub_orders([])


class TestRandomAllocation(unittest.TestCase):
    def test_random_orders_balanced(self):
        """随机造 300 组多商家订单，逐组校验总额与分摊。"""
        import random
        rnd = random.Random(7)
        for _ in range(300):
            n = rnd.randint(1, 6)
            lines = []
            for i in range(n):
                lines.append(
                    CartLine(
                        sku_id=i + 1,
                        spu_id=i + 1,
                        merchant_id=rnd.choice([101, 102, 103, 104]),
                        unit_price=rnd.randint(1, 99999),
                        qty=rnd.randint(1, 5),
                    )
                )
            goods = sum(ln.amount for ln in lines)
            # 店铺券按商家随机，且不超过该商家金额
            shop = {}
            for mid in {ln.merchant_id for ln in lines}:
                sub_total = sum(ln.amount for ln in lines if ln.merchant_id == mid)
                if rnd.random() < 0.5 and sub_total > 0:
                    shop[mid] = rnd.randint(0, sub_total)
            remain = goods - sum(shop.values())
            platform = rnd.randint(0, remain) if remain > 0 else 0

            subs = build_sub_orders(lines, platform_discount=platform, shop_discounts=shop)
            self.assertEqual(sum(s.discount_amount for s in subs), platform + sum(shop.values()))
            self.assertEqual(sum(s.goods_amount for s in subs), goods)
            self.assertEqual(
                sum(s.pay_amount for s in subs),
                goods - platform - sum(shop.values()),
            )
            validate_allocation(subs, lines)


if __name__ == "__main__":
    unittest.main(verbosity=2)
