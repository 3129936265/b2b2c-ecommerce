# -*- coding: utf-8 -*-
"""履约后半程 + 结算跑批。

这些用例守的是"钱"和"状态不许倒退"两件事：

1. 没发货不能确认收货；取消/退款的单不能确认收货（否则商家白发货还拿不到钱）。
2. 确认收货是幂等的：连点三次，子单只流转一次，父单只聚合一次。
3. 售后期没到不许完成（7 天内还能退款，提前完成等于砍掉退款窗口）。
4. 结算只认已完成(60)+completed_at：没完成的单不许进账单。
5. 账单金额恒等式 `settle = gmv - commission - refund - fee` 必须成立。
6. 批次可重跑：跑三次账单金额不变（唯一键 + 明细求和，不是 Python 累加）。
7. 跨期退款只做冲正：不改历史账单，在当期用负数明细抵掉，账单应结归零。

内存仓储跑 1~3（不需要数据库）；4~7 必须真库，因为要验证唯一键与事务。
"""
from __future__ import annotations

import concurrent.futures as cf
import unittest
import uuid
from datetime import date, datetime, timedelta

from sqlalchemy import text

from app.core.config import settings
from app.core.errors import Conflict, NotFound
from app.domain.state_machine import ParentStatus, SubStatus
from app.repository.base import Receiver, SkuSnapshot
from app.repository.memory import MemoryRepository
from app.repository.mysql import MySqlRepository, build_engine
from app.services.lifecycle_service import receive_order, sweep_complete_orders
from app.services.order_service import OrderLineInput, create_order, pay_order_mock
from app.services.settlement_service import bill_period, build_item, generate_bills

ADDR = {"receiver_name": "李四", "phone": "13900139000", "province": "浙江省",
        "city": "杭州市", "district": "西湖区", "detail": "文三路 100 号"}

TEST_SKU = 990003
TEST_SPU = 990003
TEST_MERCHANT = 990003
TEST_STOCK = 50
PRICE = 10000          # 100 元
COMMISSION_RATE = "0.0500"   # 佣金 5% = 500

_engine = None
_repo = None


def _probe() -> bool:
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


# ===========================================================================
# 内存：确认收货 / 售后期
# ===========================================================================
class LifecycleMemoryTest(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = MemoryRepository()
        self.repo.add_sku(SkuSnapshot(
            sku_id=1, spu_id=11, merchant_id=101, sku_no="SKU1", title="纯棉T恤",
            spec_text="", image="", price=9900, status=1, stock_total=50,
        ))
        self.order_no = self._paid_order()

    def _paid_order(self, buyer_id: int = 7001, qty: int = 1) -> str:
        order = create_order(
            self.repo, buyer_id=buyer_id, client_token=f"t-{buyer_id}-{qty}",
            lines=[OrderLineInput(sku_id=1, qty=qty)],
            receiver=Receiver(receiver_name="李四", phone="13900139000",
                              province="浙江省", city="杭州市",
                              district="西湖区", detail="文三路 100 号"),
        )
        pay_order_mock(self.repo, order_no=order.order_no, buyer_id=buyer_id)
        return order.order_no

    def _subs(self, order_no: str) -> list[str]:
        return [s["sub_order_no"] for s in self.repo.subs_of_parent(order_no)]

    # ---------------- 确认收货 ----------------
    def test_receive_rejected_before_shipped(self) -> None:
        """还没发货就确认收货：409，子单不许动。"""
        with self.assertRaises(Conflict):
            receive_order(self.repo, order_no=self.order_no, buyer_id=7001)
        self.assertTrue(all(s["status"] == int(SubStatus.PAID)
                            for s in self.repo.subs_of_parent(self.order_no)))

    def test_receive_moves_subs_and_aggregates_parent(self) -> None:
        for no in self._subs(self.order_no):
            self.repo.set_sub_status(no, int(SubStatus.SHIPPED))
        out = receive_order(self.repo, order_no=self.order_no, buyer_id=7001)

        self.assertEqual(len(out["received_sub_orders"]), 1)
        self.assertFalse(out["idempotent"])
        self.assertTrue(all(s["status"] == int(SubStatus.RECEIVED)
                            for s in self.repo.subs_of_parent(self.order_no)))
        # 父单由子单聚合：已收货仍属"已发货"阶段，还不算完成
        self.assertEqual(out["parent_status"], int(ParentStatus.SHIPPED))

    def test_receive_is_idempotent(self) -> None:
        for no in self._subs(self.order_no):
            self.repo.set_sub_status(no, int(SubStatus.SHIPPED))
        first = receive_order(self.repo, order_no=self.order_no, buyer_id=7001)
        second = receive_order(self.repo, order_no=self.order_no, buyer_id=7001)

        self.assertEqual(len(first["received_sub_orders"]), 1)
        self.assertEqual(second["received_sub_orders"], [])
        self.assertEqual(len(second["already_received"]), 1)
        self.assertTrue(second["idempotent"])
        self.assertTrue(all(s["status"] == int(SubStatus.RECEIVED)
                            for s in self.repo.subs_of_parent(self.order_no)))

    def test_receive_rejects_other_buyer(self) -> None:
        for no in self._subs(self.order_no):
            self.repo.set_sub_status(no, int(SubStatus.SHIPPED))
        with self.assertRaises(NotFound):
            receive_order(self.repo, order_no=self.order_no, buyer_id=9999)

    def test_receive_rejects_cancelled_order(self) -> None:
        self.repo.cas_status(self.order_no, int(ParentStatus.PAID),
                             int(ParentStatus.CANCELLED))
        with self.assertRaises(Conflict):
            receive_order(self.repo, order_no=self.order_no, buyer_id=7001)

    def test_receive_unknown_order(self) -> None:
        with self.assertRaises(NotFound):
            receive_order(self.repo, order_no="PO-NOPE", buyer_id=7001)

    # ---------------- 售后期爱岗 ----------------
    def _received_order(self) -> str:
        for no in self._subs(self.order_no):
            self.repo.set_sub_status(no, int(SubStatus.SHIPPED))
        receive_order(self.repo, order_no=self.order_no, buyer_id=7001)
        return self.order_no

    def test_not_completed_within_after_sale_window(self) -> None:
        self._received_order()
        out = sweep_complete_orders(self.repo, after_sale_days=7)
        self.assertEqual(out["completed"], 0)
        self.assertTrue(all(s["status"] == int(SubStatus.RECEIVED)
                            for s in self.repo.subs_of_parent(self.order_no)))

    def test_completed_after_window_and_parent_follows(self) -> None:
        self._received_order()
        later = datetime.now() + timedelta(days=8)
        out = sweep_complete_orders(self.repo, after_sale_days=7, now=later)

        self.assertEqual(out["completed"], 1)
        self.assertTrue(all(s["status"] == int(SubStatus.COMPLETED)
                            for s in self.repo.subs_of_parent(self.order_no)))
        # 全部子单完成 -> 父单完成
        self.assertEqual(self.repo.get_parent_status(self.order_no),
                         int(ParentStatus.COMPLETED))

    def test_sweep_is_idempotent(self) -> None:
        self._received_order()
        later = datetime.now() + timedelta(days=8)
        first = sweep_complete_orders(self.repo, after_sale_days=7, now=later)
        second = sweep_complete_orders(self.repo, after_sale_days=7, now=later)
        self.assertEqual(first["completed"], 1)
        self.assertEqual(second["scanned"], 0)   # 已不是 RECEIVED，不再入选
        self.assertEqual(second["completed"], 0)

    def test_sweep_rejects_negative_window(self) -> None:
        with self.assertRaises(ValueError):
            sweep_complete_orders(self.repo, after_sale_days=-1)


# ===========================================================================
# 纯函数：周期与明细金额
# ===========================================================================
class SettlementMathTest(unittest.TestCase):
    def test_bill_period_is_last_full_cycle(self) -> None:
        start, end = bill_period(7, date(2026, 12, 12))
        self.assertEqual(end, date(2026, 12, 11))
        self.assertEqual(start, date(2026, 12, 5))
        self.assertEqual((end - start).days, 6)

    def test_bill_period_rejects_zero_cycle(self) -> None:
        with self.assertRaises(ValueError):
            bill_period(0)

    def test_normal_item_amounts(self) -> None:
        sub = {"sub_order_no": "S1", "pay_amount": 10000,
               "commission_amount": 500, "merchant_receivable": 9500}
        item = build_item(sub, item_type=1)
        self.assertEqual((item["gmv"], item["commission"],
                          item["refund_amount"], item["settle_amount"]),
                         (10000, 500, 0, 9500))

    def test_reversal_item_amounts(self) -> None:
        """冲正只记退款额和负结算，不动成交额与佣金（否则账单重复冲减）。"""
        sub = {"sub_order_no": "S1", "pay_amount": 10000,
               "commission_amount": 500, "merchant_receivable": 9500}
        item = build_item(sub, item_type=2)
        self.assertEqual((item["gmv"], item["commission"],
                          item["refund_amount"], item["settle_amount"]),
                         (0, 0, 9500, -9500))

    def test_bill_identity_holds_with_reversal(self) -> None:
        sub = {"sub_order_no": "S1", "pay_amount": 10000,
               "commission_amount": 500, "merchant_receivable": 9500}
        items = [build_item(sub, item_type=1), build_item(sub, item_type=2)]
        gmv = sum(i["gmv"] for i in items)
        commission = sum(i["commission"] for i in items)
        refund = sum(i["refund_amount"] for i in items)
        settle = sum(i["settle_amount"] for i in items)
        # 账单层面的恒等式必须成立，这是对账的唯一依据
        self.assertEqual(settle, gmv - commission - refund)
        self.assertEqual(settle, 0)


# ===========================================================================
# MySQL：履约 -> 完成 -> 结算 -> 重跑 -> 退款冲正
# ===========================================================================
@unittest.skipUnless(_db_ok, f"MySQL 不可用（{settings.safe_dsn}），跳过集成测试")
class SettlementMySqlTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._clean()
        now = datetime.now()
        with _engine.begin() as conn:
            conn.execute(
                text("INSERT IGNORE INTO merchant (id, merchant_no, name, status, is_self,"
                     " commission_rate, settlement_cycle, created_at, updated_at)"
                     " VALUES (:id,'M990003','结算测试商户',1,0,:rate,7,:now,:now)"),
                {"id": TEST_MERCHANT, "rate": COMMISSION_RATE, "now": now},
            )
            conn.execute(
                text("INSERT INTO spu (id, spu_no, merchant_id, category_id, brand_id, title,"
                     " subtitle, main_image, status, created_at, updated_at)"
                     " VALUES (:id,'SPU990003',:mid,1,0,'结算测试商品','','',2,:now,:now)"),
                {"id": TEST_SPU, "mid": TEST_MERCHANT, "now": now},
            )
            conn.execute(
                text("INSERT INTO sku (id, sku_no, spu_id, merchant_id, spec, spec_text, price,"
                     " market_price, image, status, created_at, updated_at)"
                     " VALUES (:id,'SKU990003',:spu,:mid,JSON_OBJECT(),'测试规格',:p,:mp,'',1,:now,:now)"),
                {"id": TEST_SKU, "spu": TEST_SPU, "mid": TEST_MERCHANT,
                 "p": PRICE, "mp": PRICE + 2000, "now": now},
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
            conn.execute(text("DELETE d FROM settlement_detail d"
                              " JOIN sub_order s ON s.sub_order_no = d.sub_order_no"
                              " WHERE s.merchant_id = :m"), {"m": TEST_MERCHANT})
            conn.execute(text("DELETE FROM settlement_bill WHERE merchant_id = :m"),
                         {"m": TEST_MERCHANT})
            conn.execute(text("DELETE FROM order_item WHERE merchant_id = :m"),
                         {"m": TEST_MERCHANT})
            # 运单必须先删：sub_order_shipment 对 (express_company, tracking_no)
            # 是全局唯一键，只删子单会留下孤儿运单长期占着号码，
            # 后续再用相同尾号发货就报「该运单号已被使用」（实测积累 212 条）。
            conn.execute(text("DELETE FROM sub_order_shipment WHERE merchant_id = :m"),
                         {"m": TEST_MERCHANT})
            conn.execute(text("DELETE FROM sub_order WHERE merchant_id = :m"),
                         {"m": TEST_MERCHANT})
            conn.execute(text("DELETE po FROM order_receiver r JOIN parent_order po"
                              "  ON po.order_no = r.parent_order_no"
                              " WHERE r.buyer_id >= 880000 AND r.buyer_id < 890000"))
            conn.execute(text("DELETE FROM parent_order WHERE buyer_id >= 880000"
                              " AND buyer_id < 890000"))
            conn.execute(text("DELETE FROM stock_log WHERE sku_id=:s"), {"s": TEST_SKU})
            conn.execute(text("UPDATE sku_stock SET locked=0, sold=0"
                              " WHERE sku_id=:s"), {"s": TEST_SKU})

    def setUp(self) -> None:
        self._clean()
        _repo._blocks.clear()

    # ---------------- 辅助：造一个"已发货"的单 ----------------
    def _order(self, buyer_id: int = 880001, qty: int = 1) -> tuple[str, list[str]]:
        order = create_order(
            _repo, buyer_id=buyer_id, client_token=f"tk-{buyer_id}-{qty}-{datetime.now():%H%M%S%f}",
            lines=[OrderLineInput(sku_id=TEST_SKU, qty=qty)],
            receiver=Receiver(receiver_name="李四", phone="13900139000",
                              province="浙江省", city="杭州市",
                              district="西湖区", detail="文三路 100 号"),
        )
        pay_order_mock(_repo, order_no=order.order_no, buyer_id=buyer_id)
        return order.order_no, [s["sub_order_no"] for s in _repo.subs_of_parent(order.order_no)]

    def _ship(self, sub_nos: list[str]) -> None:
        from app.repository.merchant_mysql import MerchantRepository

        mrepo = MerchantRepository(_engine)
        for no in sub_nos:
            ok, err, _seq = mrepo.ship_sub_order(
                sub_order_no=no, merchant_id=TEST_MERCHANT,
                from_statuses=[int(SubStatus.PAID), int(SubStatus.MERCHANT_CONFIRMED)],
                express_company="顺丰",
                # 不能用单号后 8 位拼运单号：那一段不含日期，
                # PO20261214…004001 与 PO20261213…004001 会拼出同一个
                # SF004001-1，撞上全局唯一键 uk_tracking(express_company, tracking_no)。
                tracking_no="SF" + uuid.uuid4().hex[:12].upper(),
            )
            self.assertTrue(ok, err)

    def _completed_order(self, buyer_id: int = 880001) -> tuple[str, str]:
        order_no, subs = self._order(buyer_id)
        self._ship(subs)
        receive_order(_repo, order_no=order_no, buyer_id=buyer_id)
        sweep_complete_orders(_repo, after_sale_days=0)   # 收到即完成，方便跑结算
        return order_no, subs[0]

    def _bill_of(self, bill_no: str) -> dict:
        with _engine.connect() as conn:
            return dict(conn.execute(
                text("SELECT * FROM settlement_bill WHERE bill_no = :no"),
                {"no": bill_no},
            ).mappings().first())

    # ---------------- 履约链路 ----------------
    def test_receive_only_touches_shipped_subs(self) -> None:
        order_no, subs = self._order()
        # 未发货时确认收货 -> 409，子单不动
        with self.assertRaises(Conflict):
            receive_order(_repo, order_no=order_no, buyer_id=880001)
        self.assertEqual(_repo.subs_of_parent(order_no)[0]["status"], int(SubStatus.PAID))

        self._ship(subs)
        out = receive_order(_repo, order_no=order_no, buyer_id=880001)
        self.assertEqual(out["received_sub_orders"], subs)
        with _engine.connect() as conn:
            at = conn.execute(
                text("SELECT received_at FROM sub_order WHERE sub_order_no = :no"),
                {"no": subs[0]},
            ).scalar()
        self.assertIsNotNone(at)     # 收货时间落库，售后期从这里起算

    def test_lifecycle_emits_outbox_events(self) -> None:
        """收货/完成都要落 outbox：下游靠事件被动感知，
        同步调用下游会把"买家点一下收货"变成级联失败。"""
        order_no, subs = self._order(buyer_id=880003)
        self._ship(subs)
        receive_order(_repo, order_no=order_no, buyer_id=880003)
        sweep_complete_orders(_repo, after_sale_days=0)

        with _engine.connect() as conn:
            rows = conn.execute(
                text("SELECT event_type, aggregate_id FROM outbox"
                     " WHERE aggregate_id = :no ORDER BY id"),
                {"no": subs[0]},
            ).all()
        types = [r[0] for r in rows]
        self.assertIn("sub_order.received", types)
        self.assertIn("sub_order.completed", types)

    def test_concurrent_receive_only_one_wins(self) -> None:
        """并发点确认收货：只允许一次真正流转，其余走幂等/冲突分支。"""
        order_no, subs = self._order()
        self._ship(subs)

        def worker(i: int) -> str:
            try:
                out = receive_order(_repo, order_no=order_no, buyer_id=880001)
                return "received" if out["received_sub_orders"] else "idempotent"
            except Conflict:
                return "conflict"

        with cf.ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(worker, range(6)))

        self.assertEqual(results.count("received"), 1)
        self.assertEqual(sum(1 for r in results if r in ("idempotent", "conflict")), 5)

    def test_completed_sub_cannot_be_received_again(self) -> None:
        order_no, _sub = self._completed_order()
        out = receive_order(_repo, order_no=order_no, buyer_id=880001)
        self.assertEqual(out["received_sub_orders"], [])   # 已完成视作已收货
        self.assertTrue(out["idempotent"])

    # ---------------- 结算 ----------------
    def test_generate_bill_from_completed_order(self) -> None:
        order_no, sub_no = self._completed_order()
        today = date.today()
        res = generate_bills(_repo, period_start=today, period_end=today,
                             merchant_ids=[TEST_MERCHANT])

        self.assertEqual(res["generated"], 1, res)
        bill = res["bills"][0]
        self.assertEqual(bill["orders"], 1)
        self.assertEqual(bill["gmv"], PRICE)
        self.assertEqual(bill["commission"], PRICE * 5 // 100)
        self.assertEqual(bill["settle_amount"], PRICE - PRICE * 5 // 100)
        self.assertTrue(bill["balanced"])

        with _engine.connect() as conn:
            detail = conn.execute(
                text("SELECT item_type, gmv, commission, refund_amount, settle_amount"
                     "  FROM settlement_detail WHERE sub_order_no = :no"),
                {"no": sub_no},
            ).mappings().all()
        self.assertEqual(len(detail), 1)
        self.assertEqual(int(detail[0]["item_type"]), 1)
        self.assertEqual(int(detail[0]["settle_amount"]),
                         PRICE - PRICE * 5 // 100)

        # 子单与账单金额必须一分不差地对上
        with _engine.connect() as conn:
            receivable = conn.execute(
                text("SELECT merchant_receivable FROM sub_order WHERE sub_order_no = :no"),
                {"no": sub_no},
            ).scalar()
        self.assertEqual(int(receivable), bill["settle_amount"])

    def test_bill_generation_is_idempotent(self) -> None:
        self._completed_order()
        today = date.today()
        first = generate_bills(_repo, period_start=today, period_end=today,
                               merchant_ids=[TEST_MERCHANT])
        second = generate_bills(_repo, period_start=today, period_end=today,
                                merchant_ids=[TEST_MERCHANT])
        third = generate_bills(_repo, period_start=today, period_end=today,
                               merchant_ids=[TEST_MERCHANT])

        self.assertEqual(first["generated"], 1)
        self.assertEqual(second["generated"], 0)      # 没有新明细就不生成
        self.assertEqual(third["generated"], 0)
        with _engine.connect() as conn:
            cnt = conn.execute(
                text("SELECT COUNT(*) FROM settlement_bill WHERE merchant_id = :m"),
                {"m": TEST_MERCHANT},
            ).scalar()
            amount = conn.execute(
                text("SELECT settle_amount FROM settlement_bill WHERE merchant_id = :m"),
                {"m": TEST_MERCHANT},
            ).scalar()
        self.assertEqual(int(cnt), 1)                 # uk_merchant_period 挡住重复账单
        self.assertEqual(int(amount), first["bills"][0]["settle_amount"])

    def test_refund_reversal_zeroes_the_bill(self) -> None:
        """跨期退款：老账单不动，当期冲正把应结抵成 0。"""
        order_no, sub_no = self._completed_order()
        today = date.today()
        first = generate_bills(_repo, period_start=today, period_end=today,
                               merchant_ids=[TEST_MERCHANT])
        billed = first["bills"][0]["settle_amount"]

        # 模拟退款完成（售后流程本身还没做，这里只改状态，验证结算口径）
        with _engine.begin() as conn:
            conn.execute(
                text("UPDATE sub_order SET status = :s WHERE sub_order_no = :no"),
                {"s": int(SubStatus.REFUNDED), "no": sub_no},
            )

        second = generate_bills(_repo, period_start=today, period_end=today,
                                merchant_ids=[TEST_MERCHANT])
        self.assertEqual(second["generated"], 1)
        bill = second["bills"][0]
        self.assertEqual(bill["reversals"], 1)
        self.assertEqual(bill["refund_amount"], billed)
        self.assertEqual(bill["settle_amount"], 0)     # 成交 - 冲正 = 0
        self.assertTrue(bill["balanced"])

        # 历史明细仍然在，且只有一条冲正（重跑不会重复冲减）
        third = generate_bills(_repo, period_start=today, period_end=today,
                               merchant_ids=[TEST_MERCHANT])
        self.assertEqual(third["generated"], 0)
        with _engine.connect() as conn:
            rows = conn.execute(
                text("SELECT item_type, COUNT(*) AS c FROM settlement_detail"
                     " WHERE bill_no = :no GROUP BY item_type"),
                {"no": bill["bill_no"]},
            ).mappings().all()
        self.assertEqual({int(r["item_type"]): int(r["c"]) for r in rows},
                         {1: 1, 2: 1})

    def test_locked_bill_accepts_no_new_detail(self) -> None:
        """已打款的账单不许再塞新明细——那等于改历史凭证。"""
        _order_no, sub_no = self._completed_order()
        today = date.today()
        first = generate_bills(_repo, period_start=today, period_end=today,
                               merchant_ids=[TEST_MERCHANT])
        bill_no = first["bills"][0]["bill_no"]
        with _engine.begin() as conn:
            conn.execute(text("UPDATE settlement_bill SET status = 2 WHERE bill_no = :no"),
                         {"no": bill_no})

        # 再完成一单，同一周期账单已打款 -> 只报 locked，不写明细
        _order_no2, _sub2 = self._completed_order(buyer_id=880002)
        res = generate_bills(_repo, period_start=today, period_end=today,
                             merchant_ids=[TEST_MERCHANT])
        self.assertEqual(res["generated"], 0)
        self.assertEqual(res["locked"], 1)
        with _engine.connect() as conn:
            cnt = conn.execute(
                text("SELECT COUNT(*) FROM settlement_detail WHERE bill_no = :no"),
                {"no": bill_no},
            ).scalar()
        self.assertEqual(int(cnt), 1)

    def test_unfinished_order_never_billed(self) -> None:
        """只发货不确认收货：不能进账单。"""
        order_no, subs = self._order()
        self._ship(subs)
        today = date.today()
        res = generate_bills(_repo, period_start=today, period_end=today,
                             merchant_ids=[TEST_MERCHANT])
        self.assertEqual(res["generated"], 0)
        with _engine.connect() as conn:
            cnt = conn.execute(
                text("SELECT COUNT(*) FROM settlement_bill WHERE merchant_id = :m"),
                {"m": TEST_MERCHANT},
            ).scalar()
        self.assertEqual(int(cnt), 0)

    def test_dry_run_writes_nothing(self) -> None:
        self._completed_order()
        today = date.today()
        res = generate_bills(_repo, period_start=today, period_end=today,
                             merchant_ids=[TEST_MERCHANT], dry_run=True)
        self.assertTrue(res["dry_run"])
        self.assertEqual(len(res["bills"]), 1)
        self.assertTrue(res["checked"])
        with _engine.connect() as conn:
            cnt = conn.execute(
                text("SELECT COUNT(*) FROM settlement_bill WHERE merchant_id = :m"),
                {"m": TEST_MERCHANT},
            ).scalar()
        self.assertEqual(int(cnt), 0)
