# -*- coding: utf-8 -*-
"""MySQL 仓储集成测试（真连数据库）。

没有数据库时自动 skip，所以 CI 里不装 MySQL 也能跑整套测试：
    python -m unittest discover -s tests -t .

覆盖的是"内存实现无法证明"的部分：
  - 条件更新是否真的原子（并发不超卖）
  - 业务唯一键是否真的挡住重复（幂等）
  - CAS 影响行数是否为 0
  - 唯一键冲突是否转成 DuplicateOrder
  - 父子单/明细能否原样回读（金额一分不差）

测试数据用独立的 SKU 990001 和 TST 前缀订单号，跑完自清理，不污染演示数据。
"""
from __future__ import annotations

import concurrent.futures as cf
import unittest
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import text

from app.core.config import settings
from app.domain.split import CartLine, build_sub_orders
from app.domain.state_machine import ParentStatus, SubStatus
from app.repository.base import DuplicateOrder, OrderRecord
from app.repository.mysql import MySqlRepository, build_engine

TEST_SKU = 990001
TEST_SPU = 990001
TEST_MERCHANT = 990001
TEST_STOCK = 10

_engine = None
_repo = None


def _probe() -> bool:
    """模块导入时探测数据库。

    注意：@unittest.skipUnless 的参数在**类定义时**求值，早于 setUpModule，
    所以不能把探测放在 setUpModule 里，否则永远是 False 而全部 skip。
    """
    global _engine, _repo
    try:
        _engine = build_engine(settings.dsn, pool_size=5, max_overflow=5)
        with _engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        _repo = MySqlRepository(_engine)
        return True
    except Exception:      # noqa: BLE001
        return False


_db_ok = _probe()


def tearDownModule() -> None:
    if _engine is not None:
        _engine.dispose()


@unittest.skipUnless(_db_ok, f"MySQL 不可用（{settings.safe_dsn}），跳过集成测试")
class MySqlRepositoryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._clean()
        now = datetime.now()
        with _engine.begin() as conn:
            conn.execute(
                text("INSERT IGNORE INTO merchant (id, merchant_no, name, status, is_self,"
                     " commission_rate, settlement_cycle, created_at, updated_at)"
                     " VALUES (:id,'M990001','集成测试商户',1,0,0.0500,7,:now,:now)"),
                {"id": TEST_MERCHANT, "now": now},
            )
            conn.execute(
                text("INSERT INTO spu (id, spu_no, merchant_id, category_id, brand_id, title,"
                     " subtitle, main_image, status, created_at, updated_at)"
                     " VALUES (:id,'SPU990001',:mid,1,0,'集成测试商品','','',2,:now,:now)"),
                {"id": TEST_SPU, "mid": TEST_MERCHANT, "now": now},
            )
            conn.execute(
                text("INSERT INTO sku (id, sku_no, spu_id, merchant_id, spec, spec_text, price,"
                     " market_price, image, status, created_at, updated_at)"
                     " VALUES (:id,'SKU990001',:spu,:mid,JSON_OBJECT(),'测试规格',1000,1200,'',1,:now,:now)"),
                {"id": TEST_SKU, "spu": TEST_SPU, "mid": TEST_MERCHANT, "now": now},
            )
            conn.execute(
                text("INSERT INTO sku_stock (sku_id, merchant_id, total, locked, sold,"
                     " warning_qty, updated_at) VALUES (:id,:mid,:total,0,0,0,:now)"),
                {"id": TEST_SKU, "mid": TEST_MERCHANT, "total": TEST_STOCK, "now": now},
            )

    @classmethod
    def tearDownClass(cls) -> None:
        cls._clean()
        with _engine.begin() as conn:
            conn.execute(text("DELETE FROM sku_stock WHERE sku_id=:s"), {"s": TEST_SKU})
            conn.execute(text("DELETE FROM sku WHERE id=:s"), {"s": TEST_SKU})
            conn.execute(text("DELETE FROM spu WHERE id=:s"), {"s": TEST_SPU})
            conn.execute(text("DELETE FROM merchant WHERE id=:s"), {"s": TEST_MERCHANT})

    @staticmethod
    def _clean() -> None:
        with _engine.begin() as conn:
            conn.execute(text("DELETE FROM order_item WHERE parent_order_no LIKE 'TST%'"))
            conn.execute(text("DELETE FROM sub_order WHERE parent_order_no LIKE 'TST%'"))
            conn.execute(text("DELETE FROM parent_order WHERE order_no LIKE 'TST%'"))
            conn.execute(text("DELETE FROM stock_log WHERE sku_id=:s"), {"s": TEST_SKU})
            conn.execute(text("UPDATE sku_stock SET locked=0, sold=0 WHERE sku_id=:s"),
                         {"s": TEST_SKU})

    def setUp(self) -> None:
        self._clean()
        _repo._blocks.clear()

    # ---------------- 商品 ----------------
    def test_get_sku_joins_spu_title_and_stock(self) -> None:
        sku = _repo.get_sku(TEST_SKU)
        self.assertIsNotNone(sku)
        self.assertEqual(sku.title, "集成测试商品")
        self.assertEqual(sku.price, 1000)
        self.assertEqual(sku.stock_total, TEST_STOCK)
        self.assertEqual(sku.available, TEST_STOCK)
        self.assertIsNone(_repo.get_sku(987654321))

    # ---------------- 库存：原子性 ----------------
    def test_lock_and_release(self) -> None:
        self.assertTrue(_repo.try_lock_stock(TEST_SKU, 3, "TST-BIZ-1"))
        self.assertEqual(_repo.get_stock(TEST_SKU), (TEST_STOCK, 3, 0))

        _repo.release_stock(TEST_SKU, 3, "TST-BIZ-1")
        self.assertEqual(_repo.get_stock(TEST_SKU), (TEST_STOCK, 0, 0))

    def test_lock_is_idempotent_by_biz_no(self) -> None:
        """重试同一 biz_no 不能重复扣库存——这是补偿/重投场景的命门。"""
        for _ in range(3):
            self.assertTrue(_repo.try_lock_stock(TEST_SKU, 2, "TST-BIZ-2"))
        self.assertEqual(_repo.get_stock(TEST_SKU)[1], 2)

    def test_release_is_idempotent(self) -> None:
        _repo.try_lock_stock(TEST_SKU, 4, "TST-BIZ-3")
        for _ in range(3):
            _repo.release_stock(TEST_SKU, 4, "TST-BIZ-3")
        self.assertEqual(_repo.get_stock(TEST_SKU), (TEST_STOCK, 0, 0))

    def test_release_never_touched_stock_is_noop(self) -> None:
        """从未锁定过就释放：不能把 locked 减成负数，也不能报错。"""
        _repo.release_stock(TEST_SKU, 5, "TST-BIZ-NEVER")
        self.assertEqual(_repo.get_stock(TEST_SKU), (TEST_STOCK, 0, 0))

    def test_lock_rejects_when_insufficient(self) -> None:
        self.assertFalse(_repo.try_lock_stock(TEST_SKU, TEST_STOCK + 1, "TST-BIZ-4"))
        self.assertEqual(_repo.get_stock(TEST_SKU), (TEST_STOCK, 0, 0))

    def test_concurrent_lock_no_oversell(self) -> None:
        """40 个线程抢 10 件，必须恰好成功 10 次，locked 恰好 10。"""
        def worker(i: int) -> bool:
            return _repo.try_lock_stock(TEST_SKU, 1, f"TST-CONC-{i}")

        with cf.ThreadPoolExecutor(max_workers=40) as pool:
            results = list(pool.map(worker, range(40)))

        self.assertEqual(sum(results), TEST_STOCK)
        total, locked, sold = _repo.get_stock(TEST_SKU)
        self.assertEqual(locked, TEST_STOCK)
        self.assertEqual(total - locked - sold, 0)
        self.assertGreaterEqual(total, locked + sold)

    # ---------------- 订单 ----------------
    def _make_order(self, *, token: str = "TST-TOKEN") -> OrderRecord:
        lines = [CartLine(sku_id=TEST_SKU, spu_id=TEST_SPU, merchant_id=TEST_MERCHANT,
                          unit_price=1000, qty=2, sku_no="SKU990001",
                          title="集成测试商品", spec_text="测试规格")]
        subs = build_sub_orders(lines, platform_discount=100)
        for i, s in enumerate(subs):
            s.sub_order_no = f"TST2026121200000{i + 1}-{i + 1}"
        now = datetime.now()
        return OrderRecord(
            order_no=f"TST2026121200000{len(token)}",
            buyer_id=990001,
            client_token=token,
            goods_amount=sum(s.goods_amount for s in subs),
            discount_amount=sum(s.discount_amount for s in subs),
            freight_amount=0,
            pay_amount=sum(s.pay_amount for s in subs),
            status=int(ParentStatus.PENDING_PAY),
            subs=subs,
            expire_at=now + timedelta(minutes=15),
            created_at=now,
        )

    def test_save_and_reload_order_amounts_exact(self) -> None:
        order = self._make_order()
        _repo.save_order(order)

        back = _repo.get_order(order.order_no)
        self.assertIsNotNone(back)
        self.assertEqual(back.goods_amount, order.goods_amount)
        self.assertEqual(back.discount_amount, order.discount_amount)
        self.assertEqual(back.pay_amount, order.pay_amount)
        self.assertEqual(len(back.subs), len(order.subs))

        for got, want in zip(back.subs, order.subs):
            self.assertEqual(got.pay_amount, want.pay_amount)
            self.assertEqual(got.commission_amount, want.commission_amount)
            self.assertEqual(got.merchant_receivable, want.merchant_receivable)
            self.assertEqual(got.commission_rate, want.commission_rate)
            self.assertEqual(len(got.lines), len(want.lines))
            for gl, wl in zip(got.lines, want.lines):
                self.assertEqual(gl.amount, wl.amount)
                self.assertEqual(gl.share_discount, wl.share_discount)
                self.assertEqual(gl.qty, wl.qty)

        # 金额恒等式在库里也必须成立
        self.assertEqual(back.pay_amount,
                         back.goods_amount - back.discount_amount + back.freight_amount)

    def test_duplicate_client_token_raises(self) -> None:
        order = self._make_order(token="TST-DUP")
        _repo.save_order(order)
        with self.assertRaises(DuplicateOrder) as ctx:
            _repo.save_order(self._make_order(token="TST-DUP"))
        self.assertEqual(ctx.exception.order_no, order.order_no)

        found = _repo.find_by_client_token(990001, "TST-DUP")
        self.assertEqual(found.order_no, order.order_no)

    def test_cas_status_only_wins_once(self) -> None:
        order = self._make_order(token="TST-CAS")
        _repo.save_order(order)

        self.assertTrue(_repo.cas_status(order.order_no,
                                        int(ParentStatus.PENDING_PAY),
                                        int(ParentStatus.CANCELLED)))
        self.assertFalse(_repo.cas_status(order.order_no,
                                          int(ParentStatus.PENDING_PAY),
                                          int(ParentStatus.CANCELLED)))
        back = _repo.get_order(order.order_no)
        self.assertEqual(back.status, int(ParentStatus.CANCELLED))

    def test_cancel_cascades_to_sub_orders(self) -> None:
        """父单取消后，子单不能还挂着"待支付"，否则履约报表会算错。"""
        order = self._make_order(token="TST-CASCADE")
        _repo.save_order(order)
        _repo.cas_status(order.order_no, int(ParentStatus.PENDING_PAY),
                         int(ParentStatus.CANCELLED))
        with _engine.connect() as conn:
            sts = [r[0] for r in conn.execute(
                text("SELECT status FROM sub_order WHERE parent_order_no=:no"),
                {"no": order.order_no})]
        self.assertTrue(sts)
        self.assertTrue(all(s == int(SubStatus.CANCELLED) for s in sts))

    # ---------------- Outbox ----------------
    def test_outbox_pending_and_delivered(self) -> None:
        """认领/投递状态必须按事件 id 生效。

        断言方式刻意选了"查库"而不是"pending_outbox 里筛出自己那条"：
        共享库里随时可能有几百条别的待投递事件，按 limit 取一批再过滤，
        这个用例就会随库里数据量随机变红（之前就因为这个假失败过一次）。
        """
        from app.repository.base import OutboxEvent
        _repo.add_outbox(OutboxEvent(event_type="order.created",
                                     aggregate_id="TST-OUTBOX-1",
                                     payload={"order_no": "TST-OUTBOX-1", "n": 1}))
        with _engine.connect() as conn:
            row = conn.execute(
                text("SELECT id, status FROM outbox WHERE aggregate_id = :a"
                     " ORDER BY id DESC LIMIT 1"),
                {"a": "TST-OUTBOX-1"},
            ).mappings().first()
        self.assertIsNotNone(row)
        self.assertEqual(int(row["status"]), 0)      # 待投递

        event_id = int(row["id"])
        _repo.mark_outbox_delivered(event_id)        # 必须按事件 id，不是 aggregate_id
        with _engine.connect() as conn:
            status = conn.execute(
                text("SELECT status FROM outbox WHERE id = :i"), {"i": event_id}
            ).scalar()
        self.assertEqual(int(status), 1)

        # 已投递的不应再出现在待投递列表里（否定断言，不受队列深度影响）
        self.assertNotIn(event_id,
                         [e.event_id for e in _repo.pending_outbox(5000)])
        with _engine.begin() as conn:
            conn.execute(text("DELETE FROM outbox WHERE aggregate_id='TST-OUTBOX-1'"))

    # ---------------- 号段 ----------------
    def test_order_no_is_unique_and_increasing(self) -> None:
        nos = [_repo.next_order_no() for _ in range(300)]
        self.assertEqual(len(set(nos)), 300)
        self.assertTrue(all(n.startswith("PO") for n in nos))
        self.assertTrue(all(len(n) == 16 for n in nos))
        self.assertEqual(nos, sorted(nos))


if __name__ == "__main__":
    unittest.main()
