# -*- coding: utf-8 -*-
"""库存三态测试：重点验证并发下不超卖、幂等不重复扣。"""
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor

from app.domain.inventory import (
    InMemoryStockStore, InsufficientStock, StockInvariantError, StockState,
)


class TestStockState(unittest.TestCase):
    def test_available(self):
        s = StockState(total=100, locked=30, sold=20)
        self.assertEqual(s.available, 50)

    def test_lock_and_sell(self):
        s = StockState(total=10)
        s = s.lock(3)
        self.assertEqual((s.total, s.locked, s.sold), (10, 3, 0))
        s = s.sell(3)
        self.assertEqual((s.total, s.locked, s.sold), (10, 0, 3))
        self.assertEqual(s.available, 7)

    def test_unlock(self):
        s = StockState(total=10, locked=3).unlock(2)
        self.assertEqual(s.locked, 1)

    def test_refund_restores_available_without_inflating_total(self):
        """退款只回补 sold，total 不动：可售量恢复但库存总量不能凭空变多。

        曾经写成 sold-=qty 且 total+=qty，等于 available 一次加两次量，
        下一次真实下单就会超卖。
        """
        s = StockState(total=10, sold=3)
        s = s.release_sold(3)
        self.assertEqual((s.total, s.locked, s.sold), (10, 0, 0))
        self.assertEqual(s.available, 10)

    def test_insufficient(self):
        with self.assertRaises(InsufficientStock):
            StockState(total=2).lock(3)

    def test_over_unlock(self):
        with self.assertRaises(StockInvariantError):
            StockState(total=10, locked=1).unlock(2)

    def test_over_sell(self):
        with self.assertRaises(StockInvariantError):
            StockState(total=10, locked=1).sell(2)

    def test_negative_rejected(self):
        with self.assertRaises(StockInvariantError):
            StockState(total=-1)
        with self.assertRaises(ValueError):
            StockState(total=10).lock(0)

    def test_invariant_checked_on_construct(self):
        # total < locked + sold 不允许构造出来
        with self.assertRaises(StockInvariantError):
            StockState(total=5, locked=3, sold=3)

    def test_adjust_total_guard(self):
        s = StockState(total=10, locked=2, sold=3)
        self.assertEqual(s.adjust_total(20).total, 20)
        with self.assertRaises(StockInvariantError):
            s.adjust_total(4)      # 小于 locked+sold=5


class TestStoreIdempotency(unittest.TestCase):
    def setUp(self):
        self.store = InMemoryStockStore()
        self.store.init_sku(1, 100)

    def test_lock_pay_refund_cycle(self):
        self.store.lock(1, 3, "SO001")
        self.assertEqual(self.store.get(1).locked, 3)
        self.store.pay(1, 3, "SO001")
        st = self.store.get(1)
        self.assertEqual((st.locked, st.sold), (0, 3))
        self.store.refund(1, 3, "RF001")
        st = self.store.get(1)
        self.assertEqual((st.total, st.sold, st.available), (100, 0, 100))

    def test_repeat_lock_same_biz_no(self):
        """同一订单号重复锁库存，只能生效一次。"""
        for _ in range(5):
            self.store.lock(1, 3, "SO001")
        self.assertEqual(self.store.get(1).locked, 3)

    def test_repeat_unlock_same_biz_no(self):
        self.store.lock(1, 3, "SO001")
        for _ in range(5):
            self.store.unlock(1, 3, "SO001")
        self.assertEqual(self.store.get(1).locked, 0)


class TestConcurrency(unittest.TestCase):
    def test_no_oversell_1000_threads(self):
        """1000 个并发请求抢 100 件库存：成功数必须恰好 100，绝不超卖。"""
        store = InMemoryStockStore()
        store.init_sku(1, 100)

        success = []
        fail = []
        lock = threading.Lock()

        def worker(i):
            try:
                store.lock(1, 1, f"BIZ{i}")
                with lock:
                    success.append(i)
            except InsufficientStock:
                with lock:
                    fail.append(i)

        with ThreadPoolExecutor(max_workers=64) as pool:
            list(pool.map(worker, range(1000)))

        st = store.get(1)
        self.assertEqual(len(success), 100, f"成功数错误：{len(success)}")
        self.assertEqual(len(fail), 900)
        self.assertEqual(st.locked, 100)
        self.assertEqual(st.available, 0)
        self.assertLessEqual(st.locked + st.sold, st.total)

    def test_concurrent_same_order_idempotent(self):
        """同一订单号被 50 个线程同时处理，只允许扣一次。"""
        store = InMemoryStockStore()
        store.init_sku(2, 10)

        def worker(_):
            store.lock(2, 2, "SAME_ORDER")

        with ThreadPoolExecutor(max_workers=50) as pool:
            list(pool.map(worker, range(50)))

        self.assertEqual(store.get(2).locked, 2)

    def test_mixed_lock_and_cancel(self):
        """并发锁与释放交错，最终库存必须回到一致状态。"""
        store = InMemoryStockStore()
        store.init_sku(3, 50)

        def worker(i):
            try:
                store.lock(3, 1, f"O{i}")
            except InsufficientStock:
                return

        with ThreadPoolExecutor(max_workers=32) as pool:
            list(pool.map(worker, range(200)))

        st = store.get(3)
        self.assertEqual(st.locked, 50)
        self.assertEqual(st.available, 0)
        # 全部释放后应完全还原
        for i in range(200):
            try:
                store.unlock(3, 1, f"O{i}")
            except StockInvariantError:
                pass
        self.assertEqual(store.get(3).locked, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
