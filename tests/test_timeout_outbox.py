# -*- coding: utf-8 -*-
"""超时关单 + Outbox 投递测试。

两条不变量：
  1. 超时关单不许误伤：已支付/已取消/未到期的订单一律不许被关，库存不许被多释放。
  2. Outbox 按事件 id 记账：同一订单的 order.created 与 order.cancelled 是两条事件，
     标记已投递必须精确到其中一条（用 aggregate_id 会一次标掉整组，属于静默漏投）。
"""
from __future__ import annotations

import unittest
from datetime import datetime, timedelta

from sqlalchemy import text

from app.core.config import settings
from app.domain.state_machine import ParentStatus, SubStatus
from app.repository.base import OutboxEvent, Receiver, SkuSnapshot
from app.repository.memory import MemoryRepository
from app.repository.mysql import MySqlRepository, build_engine
from app.services.order_service import OrderLineInput, create_order, pay_order_mock
from app.services.outbox_service import relay_once
from app.services.timeout_service import sweep_expired_orders

TEST_SKU = 990002
TEST_SPU = 990002
TEST_MERCHANT = 990002
TEST_STOCK = 20

_engine = None
_repo = None


def _probe() -> bool:
    global _engine, _repo
    try:
        _engine = build_engine(settings.dsn, pool_size=3, max_overflow=3)
        with _engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        _repo = MySqlRepository(_engine)
        return True
    except Exception:      # noqa: BLE001
        return False


_db_ok = _probe()

RECEIVER = Receiver(receiver_name="超时测试", phone="13800138000",
                    province="广东省", city="深圳市", district="南山区",
                    detail="科技园路 1 号")


# ---------------------------------------------------------------------------
# 内存仓储：语义级验证（不需要数据库，CI 也能跑）
# ---------------------------------------------------------------------------
class TimeoutSweepMemoryTest(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = MemoryRepository()
        self.repo.add_sku(SkuSnapshot(
            sku_id=TEST_SKU, spu_id=TEST_SPU, merchant_id=TEST_MERCHANT,
            sku_no="SKU-T", title="超时测试商品", spec_text="", image="",
            price=1000, status=1, stock_total=TEST_STOCK,
        ))

    def _order(self, *, minutes_ago: int, token: str = "t-1"):
        return create_order(
            self.repo, buyer_id=1,
            lines=[OrderLineInput(sku_id=TEST_SKU, qty=2)],
            client_token=token, receiver=RECEIVER,
            now=datetime.now() - timedelta(minutes=minutes_ago),
        )

    def test_expired_order_cancelled_and_stock_released(self) -> None:
        order = self._order(minutes_ago=30)            # expire_at = 15 分钟前
        self.assertEqual(self.repo.get_stock(TEST_SKU), (TEST_STOCK, 2, 0))

        stats = sweep_expired_orders(self.repo)
        self.assertEqual(stats["scanned"], 1)
        self.assertEqual(stats["cancelled"], 1)
        self.assertEqual(self.repo.get_order(order.order_no).status,
                         int(ParentStatus.CANCELLED))
        self.assertEqual(self.repo.get_stock(TEST_SKU), (TEST_STOCK, 0, 0),
                         "超时关单必须把预扣的库存放回去")

    def test_not_expired_order_untouched(self) -> None:
        order = self._order(minutes_ago=1)             # 还有 14 分钟
        stats = sweep_expired_orders(self.repo)
        self.assertEqual(stats["scanned"], 0)
        self.assertEqual(self.repo.get_order(order.order_no).status,
                         int(ParentStatus.PENDING_PAY))
        self.assertEqual(self.repo.get_stock(TEST_SKU), (TEST_STOCK, 2, 0))

    def test_paid_order_never_cancelled(self) -> None:
        order = create_order(
            self.repo, buyer_id=1, lines=[OrderLineInput(sku_id=TEST_SKU, qty=1)],
            client_token="t-paid", receiver=RECEIVER,
            now=datetime.now() - timedelta(minutes=30),
        )
        pay_order_mock(self.repo, order_no=order.order_no)

        stats = sweep_expired_orders(self.repo)
        # 扫描条件里就带着 status=PENDING_PAY，已支付订单根本进不了结果集
        self.assertEqual(stats["scanned"], 0)
        self.assertEqual(stats["cancelled"], 0)
        self.assertEqual(self.repo.get_order(order.order_no).status,
                         int(ParentStatus.PAID))
        self.assertEqual(self.repo.get_stock(TEST_SKU), (TEST_STOCK, 0, 1),
                         "已支付订单的库存是已售，绝不能被超时扫描放回可售")

    def test_stale_scan_result_is_skipped_by_cas(self) -> None:
        """扫描到一半用户付款成功：扫描器拿着旧结果去取消，必须被 CAS 挡回去。"""
        order = create_order(
            self.repo, buyer_id=1, lines=[OrderLineInput(sku_id=TEST_SKU, qty=1)],
            client_token="t-race", receiver=RECEIVER,
            now=datetime.now() - timedelta(minutes=30),
        )
        pay_order_mock(self.repo, order_no=order.order_no)
        # 伪造"扫描早于支付"的旧快照
        orig = self.repo.expired_order_nos
        self.repo.expired_order_nos = lambda *a, **k: [order.order_no]
        try:
            stats = sweep_expired_orders(self.repo)
        finally:
            self.repo.expired_order_nos = orig

        self.assertEqual(stats["cancelled"], 0, "已支付订单不能被超时关闭")
        self.assertEqual(stats["skipped"], 1)
        self.assertEqual(self.repo.get_order(order.order_no).status,
                         int(ParentStatus.PAID))

    def test_sweep_is_idempotent(self) -> None:
        self._order(minutes_ago=30)
        self.assertEqual(sweep_expired_orders(self.repo)["cancelled"], 1)
        again = sweep_expired_orders(self.repo)
        self.assertEqual(again["scanned"], 0, "已取消的订单不该被再次扫到")

    def test_batch_limit_respected(self) -> None:
        for i in range(5):
            self._order(minutes_ago=30, token=f"t-{i}")
        stats = sweep_expired_orders(self.repo, limit=2)
        self.assertEqual(stats["scanned"], 2)
        self.assertEqual(stats["cancelled"], 2)


class OutboxMemoryTest(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = MemoryRepository()

    def _add(self, event_type: str = "order.created",
             aggregate_id: str = "PO-1") -> None:
        self.repo.add_outbox(OutboxEvent(event_type=event_type,
                                         aggregate_id=aggregate_id,
                                         payload={"order_no": aggregate_id}))

    def test_deliver_marks_only_that_event(self) -> None:
        self._add("order.created")
        self._add("order.cancelled")                   # 同一 aggregate，两条事件
        claimed = self.repo.claim_outbox(10)
        self.assertEqual(len(claimed), 2)
        self.assertNotEqual(claimed[0].event_id, claimed[1].event_id)

        self.repo.mark_outbox_delivered(claimed[0].event_id)
        left = self.repo.pending_outbox()
        self.assertEqual(len(left), 1, "标记一条不能把同订单的另一条也标掉")
        self.assertEqual(left[0].event_type, "order.cancelled")

    def test_claim_prevents_double_claim(self) -> None:
        self._add()
        self.assertEqual(len(self.repo.claim_outbox(10)), 1)
        self.assertEqual(self.repo.claim_outbox(10), [], "已认领的不能被第二个 Worker 再拿")

    def test_expired_lease_can_be_reclaimed(self) -> None:
        """认领后进程死掉：租约到期必须能被重新认领。

        修这个 bug 之前，事件停在"投递中"就再也不动了——
        "至少一次"实际退化成"零次"，消息静默消失，比投递失败还难发现。
        """
        self._add()
        first = self.repo.claim_outbox(10)
        self.assertEqual(len(first), 1)
        self.assertEqual(self.repo.claim_outbox(10), [], "租约未到期不许抢")
        # 把租约拨到过去 = 上一个认领者已经不在了
        self.repo._outbox_claimed[first[0].event_id] = (
            datetime.now() - timedelta(seconds=1))
        reclaimed = self.repo.claim_outbox(10)
        self.assertEqual([e.event_id for e in reclaimed], [first[0].event_id])

    def test_consumed_bookkeeping_failure_does_not_strand_batch(self) -> None:
        """消费幂等记账抛异常，不能把整批事件晾在"投递中"。

        这一步原来写在 try 之外：数据库一抖，本批已认领的事件既没投递、
        也没记失败，全部停在 3。现在它被包进 try，异常走正常退避。
        """
        self._add()
        original = self.repo.record_consumed

        def boom(_message_id: str, _consumer: str) -> bool:
            raise RuntimeError("consumed_message 写不进去")

        self.repo.record_consumed = boom      # type: ignore[method-assign]
        try:
            stats = relay_once(self.repo, lambda _e: None)
        finally:
            self.repo.record_consumed = original  # type: ignore[method-assign]

        self.assertEqual(stats["claimed"], 1)
        self.assertEqual(stats["failed"], 1, "要记成失败退避，而不是无声消失")
        self.assertEqual(self.repo._outbox_claimed, {}, "不能留在「投递中」")
        self.assertEqual(len(self.repo._outbox_next), 1, "应该排进退避队列，等待重投")

    def test_relay_success(self) -> None:
        self._add()
        sent: list[OutboxEvent] = []
        stats = relay_once(self.repo, sent.append)
        self.assertEqual((stats["claimed"], stats["delivered"]), (1, 1))
        self.assertEqual(len(sent), 1)

    def test_relay_blocks_duplicate_delivery(self) -> None:
        """模拟"投递成功后进程崩溃、租约到期被重投"：消费幂等必须挡住。"""
        self._add()
        event = self.repo.claim_outbox(1)[0]
        # 消费端此前已处理过这条消息
        self.assertTrue(self.repo.record_consumed(event.message_id, "outbox-relay"))
        self._outbox_reset_claim(event.event_id)     # 放回可认领状态
        sent: list[OutboxEvent] = []
        stats = relay_once(self.repo, sent.append)
        self.assertEqual(stats["duplicate"], 1)
        self.assertEqual(stats["delivered"], 0)
        self.assertEqual(sent, [], "重复消息不能再次投递给下游")

    def _outbox_reset_claim(self, event_id: int) -> None:
        """把租约拨到过去，模拟"认领者崩溃、租约到期"。

        不能简单地"从已认领集合里删掉"——那样测到的是"从没被认领过"，
        而不是本用例想覆盖的"认领了但没标记结果"。两者在修好租约回收之前
        行为不同：后者是永久黑洞。
        """
        self.repo._outbox_claimed[event_id] = datetime.now() - timedelta(seconds=1)

    def test_relay_failure_backs_off(self) -> None:
        self._add()

        def boom(_e):
            raise RuntimeError("MQ 挂了")

        stats = relay_once(self.repo, boom, max_retry=5)
        self.assertEqual(stats["failed"], 1)
        self.assertEqual(stats["dead"], 0)

        # 指数退避期内不允许立刻重投，否则失败一次就打一次下游
        self.assertEqual(relay_once(self.repo, boom, max_retry=5)["claimed"], 0)

    def test_relay_dead_letter_after_max_retry(self) -> None:
        self._add()

        def boom(_e):
            raise RuntimeError("永远失败")

        stats = relay_once(self.repo, boom, max_retry=1)
        self.assertEqual(stats["dead"], 1, "达到最大重试次数应进死信")

    def test_success_resets_no_pending(self) -> None:
        self._add()
        relay_once(self.repo, lambda e: None)
        self.assertEqual(self.repo.pending_outbox(), [])


# ---------------------------------------------------------------------------
# MySQL：真实 SQL 语义（SKIP LOCKED、按 id 更新、索引扫描）
# ---------------------------------------------------------------------------
def tearDownModule() -> None:
    if _engine is not None:
        _engine.dispose()


@unittest.skipUnless(_db_ok, f"MySQL 不可用（{settings.safe_dsn}），跳过集成测试")
class TimeoutOutboxMysqlTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._clean()
        now = datetime.now()
        with _engine.begin() as conn:
            conn.execute(
                text("INSERT IGNORE INTO merchant (id, merchant_no, name, status, is_self,"
                     " commission_rate, settlement_cycle, created_at, updated_at)"
                     " VALUES (:id,'M990002','超时测试商户',1,0,0.0500,7,:now,:now)"),
                {"id": TEST_MERCHANT, "now": now},
            )
            conn.execute(
                text("INSERT INTO spu (id, spu_no, merchant_id, category_id, brand_id, title,"
                     " subtitle, main_image, status, created_at, updated_at)"
                     " VALUES (:id,'SPU990002',:mid,1,0,'超时测试商品','','',2,:now,:now)"),
                {"id": TEST_SPU, "mid": TEST_MERCHANT, "now": now},
            )
            conn.execute(
                text("INSERT INTO sku (id, sku_no, spu_id, merchant_id, spec, spec_text, price,"
                     " market_price, image, status, created_at, updated_at)"
                     " VALUES (:id,'SKU990002',:spu,:mid,JSON_OBJECT(),'规格',1000,1200,'',1,:now,:now)"),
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
            conn.execute(text("DELETE FROM order_receiver WHERE parent_order_no LIKE 'PO%'"
                              " AND buyer_id BETWEEN 8100 AND 8199"))
            conn.execute(text("DELETE FROM order_item WHERE parent_order_no LIKE 'PO%'"
                              " AND merchant_id = :m"), {"m": TEST_MERCHANT})
            conn.execute(text("DELETE FROM sub_order WHERE merchant_id = :m"),
                         {"m": TEST_MERCHANT})
            conn.execute(text("DELETE FROM parent_order WHERE buyer_id BETWEEN 8100 AND 8199"))
            conn.execute(text("DELETE FROM stock_log WHERE sku_id=:s"), {"s": TEST_SKU})
            conn.execute(text("UPDATE sku_stock SET locked=0, sold=0 WHERE sku_id=:s"),
                         {"s": TEST_SKU})
            conn.execute(text("DELETE FROM outbox WHERE aggregate_id LIKE 'CASE%'"))

    def setUp(self) -> None:
        self._clean()

    def _order(self, buyer: int, token: str, *, minutes_ago: int, qty: int = 2):
        return create_order(
            _repo, buyer_id=buyer, lines=[OrderLineInput(sku_id=TEST_SKU, qty=qty)],
            client_token=token, receiver=RECEIVER,
            now=datetime.now() - timedelta(minutes=minutes_ago),
        )

    # ---------------- 超时关单 ----------------
    def test_expired_order_cancelled_with_stock_and_subs(self) -> None:
        order = self._order(8101, "to-1", minutes_ago=30)
        self.assertEqual(_repo.get_stock(TEST_SKU), (TEST_STOCK, 2, 0))

        stats = sweep_expired_orders(_repo)
        # 断言"本单被关"而不是"全局只关了 1 单"：库里可能残留其它超时订单
        # （比如手工压测造的单），全局计数会让这条用例随环境变化而随机失败。
        self.assertIn(order.order_no, stats["cancelled_orders"])
        self.assertGreaterEqual(stats["cancelled"], 1)

        with _engine.connect() as conn:
            parent = conn.execute(
                text("SELECT status FROM parent_order WHERE order_no=:n"),
                {"n": order.order_no}).scalar()
            subs = conn.execute(
                text("SELECT status FROM sub_order WHERE parent_order_no=:n"),
                {"n": order.order_no}).scalars().all()
            cancel_log = conn.execute(
                text("SELECT COUNT(*) FROM stock_log WHERE sku_id=:s AND biz_no LIKE :b"),
                {"s": TEST_SKU, "b": f"{order.order_no}%"}).scalar()

        self.assertEqual(parent, int(ParentStatus.CANCELLED))
        self.assertTrue(subs)
        self.assertTrue(all(s == int(SubStatus.CANCELLED) for s in subs),
                        "子单必须跟着父单一起取消，否则商家后台留着幽灵单")
        self.assertGreaterEqual(cancel_log, 1)
        self.assertEqual(_repo.get_stock(TEST_SKU), (TEST_STOCK, 0, 0))

    def test_sweep_does_not_touch_live_order(self) -> None:
        order = self._order(8102, "to-2", minutes_ago=1)
        self.assertEqual(sweep_expired_orders(_repo)["scanned"], 0)
        self.assertEqual(_repo.get_order(order.order_no).status,
                         int(ParentStatus.PENDING_PAY))

    def test_sweep_skips_paid_order(self) -> None:
        order = self._order(8103, "to-3", minutes_ago=30)
        pay_order_mock(_repo, order_no=order.order_no)
        stats = sweep_expired_orders(_repo)
        # 扫描条件带 status=PENDING_PAY，已支付订单不会进入结果集
        self.assertEqual(stats["scanned"], 0)
        self.assertEqual(stats["cancelled"], 0)
        self.assertEqual(_repo.get_order(order.order_no).status,
                         int(ParentStatus.PAID))
        self.assertEqual(_repo.get_stock(TEST_SKU), (TEST_STOCK, 0, 2),
                         "已支付订单的库存应该是已售，绝不能被超时扫描改回去")

    def test_timeout_cancel_requires_still_pending(self) -> None:
        """扫描到一半用户付款成功：必须被挡住，库存一点都不能回补。

        现在有两层保护：状态机不允许 PAID→CANCELLED；cancel_order 又显式要求
        "当前必须是待支付"。这里验证的是后者——扫描器拿着旧快照来关单，
        必须抛 Conflict 让它记一次 skipped，而不是把已付款的单关掉。
        """
        order = self._order(8105, "to-5", minutes_ago=30)
        pay_order_mock(_repo, order_no=order.order_no)

        from app.core.errors import Conflict
        from app.services.order_service import cancel_order

        with self.assertRaises(Conflict):
            cancel_order(_repo, order_no=order.order_no,
                         expect_status=int(ParentStatus.PENDING_PAY))
        self.assertEqual(_repo.get_order(order.order_no).status,
                         int(ParentStatus.PAID))

    def test_expired_orders_query_uses_status_filter(self) -> None:
        self._order(8104, "to-4", minutes_ago=30)
        self.assertEqual(len(_repo.expired_order_nos(100)), 1)
        # 已取消的不会再出现在扫描结果里
        sweep_expired_orders(_repo)
        self.assertEqual(_repo.expired_order_nos(100), [])

    # ---------------- 已支付订单的保护 ----------------
    def _stock_log_delta(self) -> tuple[int, int]:
        """stock_log 汇总 (locked, sold)。

        只比这两个增量：测试夹具是直接 INSERT sku_stock 建初始库存的，
        `total` 没有对应的建仓流水，拿它比对恒不成立。
        """
        with _engine.connect() as conn:
            row = conn.execute(
                text("SELECT IFNULL(SUM(delta_locked),0), IFNULL(SUM(delta_sold),0)"
                     "  FROM stock_log WHERE sku_id = :s"),
                {"s": TEST_SKU},
            ).one()
        return int(row[0]), int(row[1])

    def test_paid_order_cannot_be_cancelled(self) -> None:
        """已支付订单不能被直接取消——这是库存账被打坏的入口。

        支付时库存已从 locked 转成 sold；取消动作减的是 locked，
        两者错配的结果是货回不来、流水还多记一笔，账面永久对不上。
        正确出口是售后（退款/退货），那条路径才负责减 sold。
        """
        order = self._order(8106, "to-6", minutes_ago=0)
        pay_order_mock(_repo, order_no=order.order_no)
        stock_before = _repo.get_stock(TEST_SKU)
        log_before = self._stock_log_delta()
        self.assertEqual(self._stock_log_delta(), (stock_before[1], stock_before[2]),
                         "前置条件：支付后账本来就该是平的")

        from app.core.errors import Conflict
        from app.services.order_service import cancel_order

        with self.assertRaises(Conflict) as ctx:
            cancel_order(_repo, order_no=order.order_no)
        self.assertIn("售后", str(ctx.exception), "要告诉买家正确出口，而不是只说状态不对")

        self.assertEqual(_repo.get_order(order.order_no).status, int(ParentStatus.PAID))
        self.assertEqual(_repo.get_stock(TEST_SKU), stock_before, "库存三态一件都不许动")
        self.assertEqual(self._stock_log_delta(), log_before, "不许凭空多一条流水")

    def test_release_after_settle_writes_no_phantom_log(self) -> None:
        """锁定量已转成已售时再调用 release_stock：只能什么都不做。

        迟到的补偿（比如兜底脚本重放一条取消）不能造出"流水说 -1、
        库存说没变"的假账——那是审计时最费时间的一类差异。
        """
        order = self._order(8107, "to-7", minutes_ago=0)
        sub_no = order.subs[0].sub_order_no
        pay_order_mock(_repo, order_no=order.order_no)     # locked -> sold

        stock_before = _repo.get_stock(TEST_SKU)
        log_before = self._stock_log_delta()
        _repo.release_stock(TEST_SKU, 2, sub_no)           # 迟到的释放

        self.assertEqual(_repo.get_stock(TEST_SKU), stock_before)
        self.assertEqual(self._stock_log_delta(), log_before,
                         "库存表与流水汇总必须一致，不能多一条 -locked")

    # ---------------- Outbox ----------------
    def test_claim_marks_processing_and_hides_from_pending(self) -> None:
        _repo.add_outbox(OutboxEvent(event_type="order.created",
                                     aggregate_id="CASE-OB-1", payload={"n": 1}))
        claimed = [e for e in _repo.claim_outbox(5000) if e.aggregate_id == "CASE-OB-1"]
        self.assertEqual(len(claimed), 1)

        with _engine.connect() as conn:
            status = conn.execute(
                text("SELECT status FROM outbox WHERE id=:i"),
                {"i": claimed[0].event_id}).scalar()
        self.assertEqual(status, 3, "认领后必须置为 3（投递中），否则会被重复认领")

        again = [e for e in _repo.claim_outbox(5000) if e.aggregate_id == "CASE-OB-1"]
        self.assertEqual(again, [])

        _repo.mark_outbox_delivered(claimed[0].event_id)
        with _engine.connect() as conn:
            row = conn.execute(
                text("SELECT status, delivered_at FROM outbox WHERE id=:i"),
                {"i": claimed[0].event_id}).one()
        self.assertEqual(row[0], 1)
        self.assertIsNotNone(row[1])

    def test_expired_lease_is_reclaimable(self) -> None:
        """租约过期的"投递中"必须能被下一个 Worker 捞回来。

        进程在 claim 之后、mark 之前死掉（重启/OOM/被 kill）会留下
        status=3 + 租约到期。修这个 bug 之前，这类事件永远不会被再次选中：
        claim 只认 0/2，于是"至少一次"退化成"零次"，消息静默消失。
        """
        _repo.add_outbox(OutboxEvent(event_type="order.created",
                                     aggregate_id="CASE-LEASE", payload={}))
        first = [e for e in _repo.claim_outbox(5000) if e.aggregate_id == "CASE-LEASE"]
        self.assertEqual(len(first), 1)

        # 租约还有 60 秒，别人不能抢
        self.assertEqual(
            [e for e in _repo.claim_outbox(5000) if e.aggregate_id == "CASE-LEASE"], [])

        # 把租约拨到过去 = 模拟认领者已经不在了
        with _engine.begin() as conn:
            conn.execute(
                text("UPDATE outbox SET next_retry_at = :past WHERE id = :i"),
                {"past": datetime.now() - timedelta(seconds=5),
                 "i": first[0].event_id},
            )

        reclaimed = [e for e in _repo.claim_outbox(5000) if e.aggregate_id == "CASE-LEASE"]
        self.assertEqual([e.event_id for e in reclaimed], [first[0].event_id],
                         "租约到期后必须能重新认领，否则这条消息就永久丢了")

    def test_deliver_by_id_does_not_touch_sibling_event(self) -> None:
        """同一订单的两条事件必须各记各的账。"""
        for et in ("order.created", "order.cancelled"):
            _repo.add_outbox(OutboxEvent(event_type=et, aggregate_id="CASE-OB-2",
                                         payload={}))
        claimed = [e for e in _repo.claim_outbox(5000) if e.aggregate_id == "CASE-OB-2"]
        self.assertEqual(len(claimed), 2)

        _repo.mark_outbox_delivered(claimed[0].event_id)
        with _engine.connect() as conn:
            rows = conn.execute(
                text("SELECT event_type, status FROM outbox WHERE aggregate_id='CASE-OB-2'"
                     " ORDER BY id")).all()
        self.assertEqual([r[1] for r in rows], [1, 3],
                         "只标记被投递的那条，另一条仍在投递中")

    def test_relay_duplicate_consumed_via_message_table(self) -> None:
        _repo.add_outbox(OutboxEvent(event_type="order.created",
                                     aggregate_id="CASE-OB-3", payload={}))
        sent: list[OutboxEvent] = []
        stats = relay_once(_repo, sent.append)
        self.assertGreaterEqual(stats["delivered"], 1)
        self.assertIn("outbox:", sent[0].message_id)

        # 直接验证幂等表：同一 message_id 第二次返回 False
        self.assertFalse(_repo.record_consumed(sent[0].message_id, "outbox-relay"))

    def test_relay_retry_then_dead_letter(self) -> None:
        _repo.add_outbox(OutboxEvent(event_type="order.created",
                                     aggregate_id="CASE-OB-4", payload={}))

        def boom(_e):
            raise RuntimeError("投递失败")

        stats = relay_once(_repo, boom, max_retry=1, now=datetime.now())
        self.assertEqual(stats["dead"], 1)
        with _engine.connect() as conn:
            row = conn.execute(
                text("SELECT status, retry_count FROM outbox"
                     " WHERE aggregate_id='CASE-OB-4'")).one()
        self.assertEqual(row[0], 2)
        self.assertEqual(row[1], 1)
        # 死信不该再被认领
        self.assertEqual([e for e in _repo.claim_outbox(5000)
                          if e.aggregate_id == "CASE-OB-4"], [])


if __name__ == "__main__":
    unittest.main()
