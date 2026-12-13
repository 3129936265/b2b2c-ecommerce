# -*- coding: utf-8 -*-
"""订单状态机测试：非法流转必须被拦住，父单状态聚合必须正确。"""
import unittest

from app.domain.state_machine import (
    InvalidTransition, ParentStatus, PayStatus, SubStatus,
    aggregate_parent_status, can_transit, is_final, next_statuses, require_transit,
)


class TestParentTransitions(unittest.TestCase):
    def test_legal(self):
        self.assertTrue(can_transit("parent", ParentStatus.PENDING_PAY, ParentStatus.PAID))
        self.assertTrue(can_transit("parent", ParentStatus.PENDING_PAY, ParentStatus.CANCELLED))
        self.assertTrue(can_transit("parent", ParentStatus.SHIPPED, ParentStatus.COMPLETED))

    def test_illegal(self):
        # 未支付直接完成 / 已取消又复活 / 已完成直接退款成功
        self.assertFalse(can_transit("parent", ParentStatus.PENDING_PAY, ParentStatus.COMPLETED))
        self.assertFalse(can_transit("parent", ParentStatus.CANCELLED, ParentStatus.PAID))
        self.assertFalse(can_transit("parent", ParentStatus.COMPLETED, ParentStatus.REFUNDED))

    def test_same_status_not_transit(self):
        self.assertFalse(can_transit("parent", ParentStatus.PAID, ParentStatus.PAID))
        with self.assertRaises(InvalidTransition):
            require_transit("parent", ParentStatus.PAID, ParentStatus.PAID)

    def test_final_states(self):
        self.assertTrue(is_final("parent", ParentStatus.CANCELLED))
        self.assertTrue(is_final("parent", ParentStatus.REFUNDED))
        self.assertFalse(is_final("parent", ParentStatus.PAID))

    def test_next_statuses(self):
        self.assertEqual(
            next_statuses("parent", ParentStatus.PENDING_PAY),
            {ParentStatus.PAID, ParentStatus.CANCELLED},
        )


class TestSubTransitions(unittest.TestCase):
    def test_fulfillment_flow(self):
        flow = [
            SubStatus.PENDING_PAY, SubStatus.PAID, SubStatus.MERCHANT_CONFIRMED,
            SubStatus.SHIPPED, SubStatus.RECEIVED, SubStatus.COMPLETED,
        ]
        for a, b in zip(flow, flow[1:]):
            self.assertTrue(can_transit("sub", a, b), f"{a.name} -> {b.name}")

    def test_cannot_skip_shipping(self):
        self.assertFalse(can_transit("sub", SubStatus.PAID, SubStatus.RECEIVED))
        self.assertFalse(can_transit("sub", SubStatus.PENDING_PAY, SubStatus.SHIPPED))

    def test_refund_from_completed(self):
        """售后期内已完成订单可退款。"""
        self.assertTrue(can_transit("sub", SubStatus.COMPLETED, SubStatus.REFUNDING))
        self.assertTrue(can_transit("sub", SubStatus.REFUNDING, SubStatus.REFUNDED))
        self.assertTrue(can_transit("sub", SubStatus.REFUNDING, SubStatus.PARTIAL_REFUNDED))
        # 退款失败可回退到已支付
        self.assertTrue(can_transit("sub", SubStatus.REFUNDING, SubStatus.PAID))


class TestPayTransitions(unittest.TestCase):
    def test_success_is_terminal(self):
        self.assertTrue(can_transit("pay", PayStatus.INIT, PayStatus.SUCCESS))
        self.assertTrue(can_transit("pay", PayStatus.PAYING, PayStatus.SUCCESS))
        self.assertTrue(is_final("pay", PayStatus.SUCCESS))
        # 成功后不允许回退，退款走独立退款单
        self.assertFalse(can_transit("pay", PayStatus.SUCCESS, PayStatus.FAILED))
        self.assertFalse(can_transit("pay", PayStatus.SUCCESS, PayStatus.PAYING))


class TestAggregateParent(unittest.TestCase):
    def test_all_paid(self):
        self.assertEqual(
            aggregate_parent_status([SubStatus.PAID, SubStatus.PAID]), ParentStatus.PAID
        )

    def test_partial_shipped(self):
        self.assertEqual(
            aggregate_parent_status([SubStatus.SHIPPED, SubStatus.PAID]),
            ParentStatus.PARTIAL_SHIPPED,
        )

    def test_all_shipped(self):
        self.assertEqual(
            aggregate_parent_status([SubStatus.SHIPPED, SubStatus.RECEIVED]),
            ParentStatus.SHIPPED,
        )

    def test_all_completed(self):
        self.assertEqual(
            aggregate_parent_status([SubStatus.COMPLETED, SubStatus.COMPLETED]),
            ParentStatus.COMPLETED,
        )

    def test_refunding_dominates(self):
        self.assertEqual(
            aggregate_parent_status([SubStatus.COMPLETED, SubStatus.REFUNDING]),
            ParentStatus.REFUNDING,
        )

    def test_all_refunded(self):
        self.assertEqual(
            aggregate_parent_status([SubStatus.REFUNDED, SubStatus.REFUNDED]),
            ParentStatus.REFUNDED,
        )

    def test_partial_refunded(self):
        self.assertEqual(
            aggregate_parent_status([SubStatus.REFUNDED, SubStatus.COMPLETED]),
            ParentStatus.PARTIAL_REFUNDED,
        )

    def test_all_cancelled(self):
        self.assertEqual(
            aggregate_parent_status([SubStatus.CANCELLED, SubStatus.CANCELLED]),
            ParentStatus.CANCELLED,
        )

    def test_mixed_cancelled_keeps_paid(self):
        """一个商家取消、另一个正常，父单仍是已支付（部分履约）。"""
        self.assertEqual(
            aggregate_parent_status([SubStatus.CANCELLED, SubStatus.PAID]),
            ParentStatus.PAID,
        )

    def test_empty_raises(self):
        with self.assertRaises(ValueError):
            aggregate_parent_status([])


if __name__ == "__main__":
    unittest.main(verbosity=2)
