# -*- coding: utf-8 -*-
"""端到端下单闭环测试（无需数据库、无需第三方依赖）。

覆盖：拆单金额、库存预扣、幂等、库存回滚、取消释放、并发不超卖。
"""
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor

from app.core.errors import Conflict, ParamError, StockShortage
from app.domain.state_machine import ParentStatus
from app.repository.memory import MemoryRepository
from app.repository.base import SkuSnapshot
from app.services.order_service import OrderLineInput, cancel_order, create_order


def build_repo():
    repo = MemoryRepository()
    repo.add_sku(SkuSnapshot(
        sku_id=1, spu_id=11, merchant_id=101, sku_no="SKU1",
        title="纯棉T恤", spec_text="黑色/L", image="", price=10000, status=1,
        stock_total=10,
    ))
    repo.add_sku(SkuSnapshot(
        sku_id=2, spu_id=12, merchant_id=101, sku_no="SKU2",
        title="运动袜", spec_text="白色/均码", image="", price=5000, status=1,
        stock_total=20,
    ))
    repo.add_sku(SkuSnapshot(
        sku_id=3, spu_id=13, merchant_id=102, sku_no="SKU3",
        title="陶瓷杯", spec_text="400ml", image="", price=3000, status=1,
        stock_total=5,
    ))
    return repo


class TestCreateOrder(unittest.TestCase):
    def setUp(self):
        self.repo = build_repo()

    def test_basic_flow(self):
        order = create_order(
            self.repo, buyer_id=1, client_token="tk-001",
            lines=[OrderLineInput(1, 1), OrderLineInput(3, 2)],
        )
        # 两个商家 -> 两个子单
        self.assertEqual(len(order.subs), 2)
        self.assertEqual([s.merchant_id for s in order.subs], [101, 102])
        # 金额：10000 + 3000*2
        self.assertEqual(order.goods_amount, 16000)
        self.assertEqual(order.pay_amount, 16000)
        self.assertEqual(order.status, int(ParentStatus.PENDING_PAY))
        # 库存已锁定
        self.assertEqual(self.repo.get_stock(1), (10, 1, 0))
        self.assertEqual(self.repo.get_stock(3), (5, 2, 0))
        # 子单号连续
        self.assertEqual(order.sub_nos(), [f"{order.order_no}-1", f"{order.order_no}-2"])
        # Outbox 事件已写
        events = self.repo.pending_outbox()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].event_type, "order.created")

    def test_price_from_server_not_client(self):
        """下单价格必须取服务端快照，客户端无法通过参数篡改价格。"""
        order = create_order(
            self.repo, buyer_id=1, client_token="tk-price",
            lines=[OrderLineInput(1, 2)],
        )
        self.assertEqual(order.subs[0].lines[0].unit_price, 10000)

    def test_discount_across_merchants(self):
        order = create_order(
            self.repo, buyer_id=1, client_token="tk-disc",
            lines=[OrderLineInput(1, 1), OrderLineInput(3, 2)],
            platform_discount=1000,
            shop_discounts={102: 500},
        )
        self.assertEqual(order.discount_amount, 1500)
        self.assertEqual(order.pay_amount, 16000 - 1500)
        self.assertEqual(sum(s.discount_amount for s in order.subs), 1500)
        # 店铺券只落在 102
        by_mid = {s.merchant_id: s for s in order.subs}
        self.assertEqual(by_mid[102].shop_discount, 500)
        self.assertEqual(by_mid[101].shop_discount, 0)

    def test_idempotent_same_token(self):
        a = create_order(self.repo, buyer_id=1, client_token="tk-idem",
                         lines=[OrderLineInput(1, 1)])
        b = create_order(self.repo, buyer_id=1, client_token="tk-idem",
                         lines=[OrderLineInput(1, 1)])
        self.assertEqual(a.order_no, b.order_no)
        # 库存只扣了一次
        self.assertEqual(self.repo.get_stock(1), (10, 1, 0))

    def test_stock_shortage_rolls_back(self):
        """SKU1 库存够、SKU3 不够：已锁的 SKU1 必须回滚，不能泄漏库存。"""
        with self.assertRaises(StockShortage):
            create_order(
                self.repo, buyer_id=1, client_token="tk-short",
                lines=[OrderLineInput(1, 1), OrderLineInput(3, 99)],
            )
        self.assertEqual(self.repo.get_stock(1)[1], 0, "SKU1 锁定未回滚")
        self.assertEqual(self.repo.get_stock(3)[1], 0)
        self.assertIsNone(self.repo.find_by_client_token(1, "tk-short"))

    def test_duplicate_sku_rejected(self):
        with self.assertRaises(ParamError):
            create_order(self.repo, buyer_id=1, client_token="tk-dup",
                         lines=[OrderLineInput(1, 1), OrderLineInput(1, 2)])

    def test_unknown_sku(self):
        with self.assertRaises(Exception):
            create_order(self.repo, buyer_id=1, client_token="tk-none",
                         lines=[OrderLineInput(999, 1)])

    def test_discount_exceeds_goods(self):
        with self.assertRaises(ParamError):
            create_order(self.repo, buyer_id=1, client_token="tk-over",
                         lines=[OrderLineInput(3, 1)],
                         platform_discount=99999)

    def test_empty_lines(self):
        with self.assertRaises(ParamError):
            create_order(self.repo, buyer_id=1, client_token="tk-empty", lines=[])


class TestCancelOrder(unittest.TestCase):
    def setUp(self):
        self.repo = build_repo()

    def test_cancel_releases_stock(self):
        order = create_order(self.repo, buyer_id=1, client_token="tk-c1",
                             lines=[OrderLineInput(1, 1), OrderLineInput(3, 2)])
        self.assertEqual(self.repo.get_stock(1)[1], 1)
        cancel_order(self.repo, order_no=order.order_no, buyer_id=1)
        self.assertEqual(self.repo.get_stock(1), (10, 0, 0))
        self.assertEqual(self.repo.get_stock(3), (5, 0, 0))
        self.assertEqual(self.repo.get_order(order.order_no).status,
                         int(ParentStatus.CANCELLED))

    def test_cancel_twice_conflict(self):
        order = create_order(self.repo, buyer_id=1, client_token="tk-c2",
                             lines=[OrderLineInput(1, 1)])
        cancel_order(self.repo, order_no=order.order_no, buyer_id=1)
        with self.assertRaises(Exception):
            cancel_order(self.repo, order_no=order.order_no, buyer_id=1)
        # 重复取消不能把库存多还一次
        self.assertEqual(self.repo.get_stock(1)[1], 0)

    def test_cancel_other_buyer_denied(self):
        order = create_order(self.repo, buyer_id=1, client_token="tk-c3",
                             lines=[OrderLineInput(1, 1)])
        with self.assertRaises(Exception):
            cancel_order(self.repo, order_no=order.order_no, buyer_id=2)

    def test_order_created_event(self):
        order = create_order(self.repo, buyer_id=1, client_token="tk-c4",
                             lines=[OrderLineInput(1, 1)])
        cancel_order(self.repo, order_no=order.order_no, buyer_id=1)
        types = [e.event_type for e in self.repo.pending_outbox()]
        self.assertIn("order.created", types)
        self.assertIn("order.cancelled", types)


class TestConcurrentOrders(unittest.TestCase):
    def test_no_oversell_through_service(self):
        """200 个并发下单抢 10 件库存：成功 10 单，库存不超卖。"""
        repo = build_repo()
        ok, err = [], []
        mu = threading.Lock()

        def worker(i):
            try:
                create_order(repo, buyer_id=i + 1, client_token=f"tk-{i}",
                             lines=[OrderLineInput(1, 1)])
                with mu:
                    ok.append(i)
            except StockShortage:
                with mu:
                    err.append(i)

        with ThreadPoolExecutor(max_workers=32) as pool:
            list(pool.map(worker, range(200)))

        total, locked, sold = repo.get_stock(1)
        self.assertEqual(len(ok), 10)
        self.assertEqual(locked, 10)
        self.assertLessEqual(locked + sold, total)

    def test_concurrent_same_token(self):
        """同 token 并发 50 次，只应产生 1 个订单、只扣 1 件。"""
        repo = build_repo()
        orders = []
        mu = threading.Lock()

        def worker(_):
            o = create_order(repo, buyer_id=7, client_token="SAME",
                             lines=[OrderLineInput(2, 1)])
            with mu:
                orders.append(o.order_no)

        with ThreadPoolExecutor(max_workers=50) as pool:
            list(pool.map(worker, range(50)))

        self.assertEqual(len(set(orders)), 1, "同 token 产生了多个订单")
        self.assertEqual(repo.get_stock(2)[1], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
