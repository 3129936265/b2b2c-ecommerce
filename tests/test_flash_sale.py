# -*- coding: utf-8 -*-
"""秒杀测试：领域规则 → 闸门语义 → 服务编排 → 真库并发。

分层的原因：
  - 领域层（时间窗/价格守卫/限购）不需要 Redis 和 MySQL，必须能在任何环境跑；
  - 闸门层单独测，因为它的错法都很隐蔽：回补时凭空造 key、限流器把整桶一次性给光；
  - 服务层测补偿：下单失败必须把"活动名额 + 个人额度 + Redis 名额"三样全退回去，
    少退一样就是永久少卖的静默缺陷；
  - 真库并发测两个不变量：活动名额不超发、个人限购不突破。

Redis / MySQL 不可用时对应测试组整组 skip（探测在模块导入时做）。
"""
from __future__ import annotations

import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

from sqlalchemy import text

from app.core.config import settings
from app.core.errors import Conflict, ParamError, RateLimited, StockShortage
from app.core.flash_gate import MemoryGate, NullGate, Reserve
from app.domain.flash_sale import (
    FlashActivity, FlashCancelled, FlashEnded, FlashLimitExceeded, FlashNotStarted,
    FlashPriceInvalid, FlashSku, FlashStatus, effective_status, ensure_open,
    ensure_price_guard, ensure_qty_allowed, remaining_purchase,
)
from app.repository.base import Receiver, SkuSnapshot
from app.repository.flash_repo import MemoryFlashRepository, MySqlFlashRepository
from app.repository.memory import MemoryRepository
from app.repository.mysql import build_engine
from app.services.flash_sale_service import (
    create_flash_order, preheat_activity, release_flash_reservation,
)

RECEIVER = Receiver(receiver_name="测试", phone="13800138000", province="广东省",
                    city="深圳市", district="南山区", detail="科技园路 1 号")
NOW = datetime.now()


# ---------------------------------------------------------------------------
# 基础设施探测
# ---------------------------------------------------------------------------
_engine = None
_db_ok = False
_redis_client = None
_redis_ok = False


def _probe() -> None:
    global _engine, _db_ok, _redis_client, _redis_ok
    try:
        _engine = build_engine(settings.dsn, pool_size=8, max_overflow=8)
        with _engine.connect() as c:
            c.execute(text("SELECT 1"))
        _db_ok = True
    except Exception:      # noqa: BLE001
        _db_ok = False
    try:
        import redis as redis_lib
        _redis_client = redis_lib.Redis(
            host=settings.redis_host, port=settings.redis_port,
            db=settings.redis_db, socket_connect_timeout=1, protocol=2)
        _redis_client.ping()
        _redis_ok = True
    except Exception:      # noqa: BLE001
        _redis_ok = False


_probe()


def build_mem(*, quota: int = 10, stock_total: int = 20, limit: int = 2,
              price: int = 10000, flash_price: int = 8000, status: int = 2,
              shipped_window: bool = False):
    """内存仓储 + 内存闸门 + 一个进行中的活动。"""
    repo = MemoryRepository()
    repo.add_sku(SkuSnapshot(
        sku_id=1, spu_id=11, merchant_id=101, sku_no="SKU1",
        title="秒杀商品", spec_text="黑色", image="", price=price, status=1,
        stock_total=stock_total,
    ))
    flash_repo = MemoryFlashRepository(sku_prices={1: price})
    start = NOW - timedelta(minutes=5) if not shipped_window else NOW + timedelta(minutes=10)
    activity = FlashActivity(
        activity_id=1, activity_no="FS-TEST", name="测试活动",
        start_at=start, end_at=NOW + timedelta(hours=1), status=status,
        per_user_limit=limit, rate_per_sec=1000, burst=1000,
    )
    flash_repo.add_activity(activity, [FlashSku(
        activity_id=1, sku_id=1, flash_price=flash_price, quota=quota,
        per_user_limit=0,
    )])
    return repo, flash_repo, activity


# ---------------------------------------------------------------------------
# 1. 领域规则
# ---------------------------------------------------------------------------
class FlashDomainTest(unittest.TestCase):
    def _activity(self, **kw) -> FlashActivity:
        base = dict(activity_id=1, activity_no="FS", name="t",
                    start_at=NOW, end_at=NOW + timedelta(hours=1), status=2)
        base.update(kw)
        return FlashActivity(**base)

    def test_status_is_time_driven(self) -> None:
        a = self._activity()
        self.assertIs(effective_status(a, NOW - timedelta(seconds=1)), FlashStatus.PENDING)
        self.assertIs(effective_status(a, NOW + timedelta(seconds=1)), FlashStatus.RUNNING)
        # 正好到结束时刻就算结束：边界必须明确，否则会出现"最后一毫秒还能下单"
        self.assertIs(effective_status(a, a.end_at), FlashStatus.ENDED)

    def test_declared_status_wins_over_time(self) -> None:
        # 运营手动取消的活动，即使还在时间窗内也不能买
        a = self._activity(status=int(FlashStatus.CANCELLED))
        self.assertIs(effective_status(a, NOW + timedelta(minutes=1)), FlashStatus.CANCELLED)

    def test_ensure_open_errors(self) -> None:
        with self.assertRaises(FlashNotStarted):
            ensure_open(self._activity(), NOW - timedelta(minutes=1))
        with self.assertRaises(FlashEnded):
            ensure_open(self._activity(), NOW + timedelta(hours=2))
        with self.assertRaises(FlashCancelled):
            ensure_open(self._activity(status=int(FlashStatus.CANCELLED)), NOW)
        self.assertIs(ensure_open(self._activity(), NOW + timedelta(minutes=1)),
                      FlashStatus.RUNNING)

    def test_price_guard_blocks_higher_than_origin(self) -> None:
        # 把 999 元写成 99900 分卖一台手机，就是这么发生的
        with self.assertRaises(FlashPriceInvalid):
            ensure_price_guard(99900, 9900)
        with self.assertRaises(FlashPriceInvalid):
            ensure_price_guard(-1, 9900)
        ensure_price_guard(9900, 9900)      # 等于原价允许（等于没打折，不是错误）
        ensure_price_guard(0, 9900)         # 0 元秒杀也允许（运营赠送）

    def test_limit_math(self) -> None:
        self.assertEqual(remaining_purchase(2, 0), 2)
        self.assertEqual(remaining_purchase(2, 2), 0)
        # 活动中途把限购调低，历史已买 5 件 > 新限购 2：不能返回负数
        self.assertEqual(remaining_purchase(2, 5), 0)
        ensure_qty_allowed(1, 2, 1)
        with self.assertRaises(FlashLimitExceeded):
            ensure_qty_allowed(2, 2, 1)
        with self.assertRaises(FlashLimitExceeded):
            ensure_qty_allowed(0, 2, 0)


# ---------------------------------------------------------------------------
# 2. 闸门语义（内存实现，与 Redis 同一套规则）
# ---------------------------------------------------------------------------
class GateMemoryTest(unittest.TestCase):
    def setUp(self) -> None:
        self.gate = MemoryGate()

    def test_unseeded_means_fallback_not_soldout(self) -> None:
        # 未预热必须是 UNAVAILABLE（降级查库），绝不能当成"卖完了"
        self.assertIs(self.gate.reserve(1, 1, 1), Reserve.UNAVAILABLE)
        self.assertIsNone(self.gate.remaining(1, 1))

    def test_reserve_and_sold_out(self) -> None:
        self.gate.seed(1, 1, 2)
        self.assertIs(self.gate.reserve(1, 1, 1), Reserve.OK)
        self.assertIs(self.gate.reserve(1, 1, 1), Reserve.OK)
        self.assertIs(self.gate.reserve(1, 1, 1), Reserve.SOLD_OUT)
        self.assertEqual(self.gate.remaining(1, 1), 0)

    def test_release_never_creates_phantom_pool(self) -> None:
        # key 不存在时回补必须失败：否则已售罄的活动会被"凭空"重新开闸
        self.assertFalse(self.gate.release(1, 1, 5))
        self.assertIsNone(self.gate.remaining(1, 1))

        self.gate.seed(1, 1, 1)
        self.gate.reserve(1, 1, 1)
        self.assertTrue(self.gate.release(1, 1, 1))
        self.assertEqual(self.gate.remaining(1, 1), 1)

    def test_release_is_capped(self) -> None:
        # 重复回补不能把剩余量顶到超过配额
        self.gate.seed(1, 1, 3)
        self.gate.release(1, 1, 10, cap=3)
        self.assertEqual(self.gate.remaining(1, 1), 3)

    def test_token_bucket(self) -> None:
        # 速率压到几乎为零，只看桶容量
        for _ in range(2):
            self.assertTrue(self.gate.allow(1, 1, rate_per_sec=0.0001, burst=2))
        self.assertFalse(self.gate.allow(1, 1, rate_per_sec=0.0001, burst=2))
        # 不同买家互不影响
        self.assertTrue(self.gate.allow(1, 2, rate_per_sec=0.0001, burst=2))

    def test_null_gate_always_degrades(self) -> None:
        g = NullGate()
        self.assertFalse(g.enabled)
        self.assertIs(g.reserve(1, 1, 1), Reserve.UNAVAILABLE)
        self.assertTrue(g.allow(1, 1, rate_per_sec=0, burst=0))   # 限流器缺席时放行


# ---------------------------------------------------------------------------
# 3. 服务编排（内存仓储）
# ---------------------------------------------------------------------------
class FlashServiceMemoryTest(unittest.TestCase):
    def test_success_uses_flash_price(self) -> None:
        repo, flash_repo, _ = build_mem(price=10000, flash_price=8000, quota=5)
        gate = MemoryGate()
        preheat_activity(flash_repo, gate, activity_id=1)

        order = create_flash_order(
            repo, flash_repo, gate, activity_id=1, sku_id=1, buyer_id=11, qty=2,
            client_token="fs-1", receiver=RECEIVER, now=NOW)

        # 价格必须来自活动配置，不是 SKU 原价
        self.assertEqual(order.goods_amount, 8000 * 2)
        self.assertEqual(order.subs[0].lines[0].unit_price, 8000)
        self.assertEqual(repo.get_stock(1), (20, 2, 0))
        self.assertEqual(gate.remaining(1, 1), 3)
        self.assertEqual(flash_repo.get_buyer_quota(activity_id=1, sku_id=1, buyer_id=11), 2)
        self.assertIsNotNone(flash_repo.get_flash_order(order.order_no))

    def test_gate_blocks_when_sold_out(self) -> None:
        repo, flash_repo, _ = build_mem(quota=1)
        gate = MemoryGate()
        preheat_activity(flash_repo, gate, activity_id=1)

        create_flash_order(repo, flash_repo, gate, activity_id=1, sku_id=1, buyer_id=1,
                           qty=1, client_token="a", receiver=RECEIVER, now=NOW)
        with self.assertRaises(StockShortage):
            create_flash_order(repo, flash_repo, gate, activity_id=1, sku_id=1,
                               buyer_id=2, qty=1, client_token="b", receiver=RECEIVER,
                               now=NOW)
        # 被闸门挡掉的请求不能留下任何痕迹
        self.assertEqual(flash_repo.get_buyer_quota(activity_id=1, sku_id=1, buyer_id=2), 0)
        self.assertEqual(repo.get_stock(1), (20, 1, 0))

    def test_db_gate_still_safe_when_redis_absent(self) -> None:
        """Redis 完全不可用时，活动名额仍由数据库条件更新兜住，不超发。"""
        repo, flash_repo, _ = build_mem(quota=1)
        gate = NullGate()

        create_flash_order(repo, flash_repo, gate, activity_id=1, sku_id=1, buyer_id=1,
                           qty=1, client_token="a", receiver=RECEIVER, now=NOW)
        with self.assertRaises(StockShortage):
            create_flash_order(repo, flash_repo, gate, activity_id=1, sku_id=1,
                               buyer_id=2, qty=1, client_token="b", receiver=RECEIVER,
                               now=NOW)
        self.assertEqual(flash_repo.activity_progress(1)[1]["consumed"], 1)
        self.assertEqual(repo.get_stock(1), (20, 1, 0))

    def test_per_user_limit(self) -> None:
        repo, flash_repo, _ = build_mem(quota=10, limit=2)
        gate = MemoryGate()
        preheat_activity(flash_repo, gate, activity_id=1)

        create_flash_order(repo, flash_repo, gate, activity_id=1, sku_id=1, buyer_id=7,
                           qty=2, client_token="a", receiver=RECEIVER, now=NOW)
        with self.assertRaises(Conflict) as ctx:
            create_flash_order(repo, flash_repo, gate, activity_id=1, sku_id=1,
                               buyer_id=7, qty=1, client_token="b", receiver=RECEIVER,
                               now=NOW)
        self.assertEqual(ctx.exception.code, 40903)
        # 超限购时不能吃掉活动名额，也不能吃掉闸门名额
        self.assertEqual(flash_repo.activity_progress(1)[1]["consumed"], 2)
        self.assertEqual(gate.remaining(1, 1), 8)

    def test_idempotent_replay_does_not_consume_twice(self) -> None:
        repo, flash_repo, _ = build_mem(quota=10, limit=2)
        gate = MemoryGate()
        preheat_activity(flash_repo, gate, activity_id=1)

        o1 = create_flash_order(repo, flash_repo, gate, activity_id=1, sku_id=1,
                                buyer_id=7, qty=1, client_token="same",
                                receiver=RECEIVER, now=NOW)
        left = gate.remaining(1, 1)
        o2 = create_flash_order(repo, flash_repo, gate, activity_id=1, sku_id=1,
                                buyer_id=7, qty=1, client_token="same",
                                receiver=RECEIVER, now=NOW)
        self.assertEqual(o1.order_no, o2.order_no)
        self.assertEqual(gate.remaining(1, 1), left, "重放不能二次扣闸门名额")
        self.assertEqual(flash_repo.get_buyer_quota(activity_id=1, sku_id=1, buyer_id=7), 1)

    def test_compensation_when_stock_runs_out(self) -> None:
        """活动还有名额，但真实库存不够：三样资源都必须退回。

        这是最容易漏的路径——闸门和名额都占了，落在 create_order 才失败。
        少退一样，结果就是"活动显示还有 5 件，实际永远抢不到"。
        """
        repo, flash_repo, _ = build_mem(quota=5, stock_total=1)
        gate = MemoryGate()
        preheat_activity(flash_repo, gate, activity_id=1)

        with self.assertRaises(StockShortage):
            create_flash_order(repo, flash_repo, gate, activity_id=1, sku_id=1,
                               buyer_id=1, qty=2, client_token="big",
                               receiver=RECEIVER, now=NOW)
        self.assertEqual(flash_repo.activity_progress(1)[1]["consumed"], 0)
        self.assertEqual(gate.remaining(1, 1), 5)
        self.assertEqual(flash_repo.get_buyer_quota(activity_id=1, sku_id=1, buyer_id=1), 0)
        self.assertEqual(repo.get_stock(1), (1, 0, 0))

    def test_window_and_price_guards_at_service_level(self) -> None:
        repo, flash_repo, _ = build_mem(quota=5, shipped_window=True)
        gate = MemoryGate()
        with self.assertRaises(Conflict) as ctx:
            create_flash_order(repo, flash_repo, gate, activity_id=1, sku_id=1,
                               buyer_id=1, qty=1, client_token="x",
                               receiver=RECEIVER, now=NOW)
        self.assertEqual(ctx.exception.code, 40902)

        repo2, flash_repo2, _ = build_mem(quota=5, price=1000, flash_price=2000)
        with self.assertRaises(Conflict) as ctx2:
            create_flash_order(repo2, flash_repo2, gate, activity_id=1, sku_id=1,
                               buyer_id=1, qty=1, client_token="y",
                               receiver=RECEIVER, now=NOW)
        self.assertEqual(ctx2.exception.code, 40904)

    def test_unknown_sku_in_activity_404(self) -> None:
        from app.core.errors import NotFound
        repo, flash_repo, _ = build_mem()
        with self.assertRaises(NotFound):
            create_flash_order(repo, flash_repo, MemoryGate(), activity_id=1, sku_id=999,
                               buyer_id=1, qty=1, client_token="z",
                               receiver=RECEIVER, now=NOW)

    def test_rate_limit_rejects_before_consuming_quota(self) -> None:
        repo, flash_repo, _ = build_mem(quota=10, limit=99)
        flash_repo.add_activity(
            FlashActivity(activity_id=2, activity_no="FS-RATE", name="限流",
                          start_at=NOW - timedelta(minutes=1),
                          end_at=NOW + timedelta(hours=1), status=2,
                          per_user_limit=99, rate_per_sec=0.0001, burst=1),
            [FlashSku(activity_id=2, sku_id=1, flash_price=8000, quota=10)])
        gate = MemoryGate()
        preheat_activity(flash_repo, gate, activity_id=2)

        create_flash_order(repo, flash_repo, gate, activity_id=2, sku_id=1, buyer_id=5,
                           qty=1, client_token="r1", receiver=RECEIVER, now=NOW)
        with self.assertRaises(RateLimited):
            create_flash_order(repo, flash_repo, gate, activity_id=2, sku_id=1,
                               buyer_id=5, qty=1, client_token="r2",
                               receiver=RECEIVER, now=NOW)
        self.assertEqual(flash_repo.activity_progress(2)[1]["consumed"], 1,
                         "被限流拒绝时不能吃掉活动名额")

    def test_cancel_returns_quota_and_slot(self) -> None:
        repo, flash_repo, _ = build_mem(quota=5, limit=2)
        gate = MemoryGate()
        preheat_activity(flash_repo, gate, activity_id=1)
        order = create_flash_order(repo, flash_repo, gate, activity_id=1, sku_id=1,
                                   buyer_id=1, qty=2, client_token="c1",
                                   receiver=RECEIVER, now=NOW)
        self.assertEqual(gate.remaining(1, 1), 3)

        self.assertTrue(release_flash_reservation(flash_repo, gate, order.order_no))
        self.assertEqual(gate.remaining(1, 1), 5)
        self.assertEqual(flash_repo.activity_progress(1)[1]["consumed"], 0)
        # 名额退回后可以重新买
        self.assertEqual(flash_repo.get_buyer_quota(activity_id=1, sku_id=1, buyer_id=1), 0)

        # 非秒杀订单调用它必须是无害的（取消普通订单也会走到这里）
        self.assertFalse(release_flash_reservation(flash_repo, gate, "PO-NOT-FLASH"))

    def test_preheat_rebuild_fixes_drift(self) -> None:
        repo, flash_repo, _ = build_mem(quota=10)
        gate = MemoryGate()
        self.assertEqual(preheat_activity(flash_repo, gate, activity_id=1)["seeded"][0]["seeded"], 10)
        # 模拟"回退漏做"：consumed 停在 3，但台账其实已经清空
        flash_repo._consumed[(1, 1)] = 3
        result = preheat_activity(flash_repo, gate, activity_id=1, rebuild=True)
        self.assertEqual(result["repaired"][0]["consumed_after"], 0)
        self.assertEqual(result["seeded"][0]["seeded"], 10)


# ---------------------------------------------------------------------------
# 4. 真 Redis：原子性与"不凭空开闸"
# ---------------------------------------------------------------------------
@unittest.skipUnless(_redis_ok, "Redis 不可用")
class GateRedisTest(unittest.TestCase):
    def setUp(self) -> None:
        from app.core.flash_gate import RedisGate
        self.gate = RedisGate(_redis_client)
        self.aid = 910000 + int(uuid.uuid4().int % 10000)
        self.key = f"fs:stock:{self.aid}:1"

    def tearDown(self) -> None:
        _redis_client.delete(self.key, f"fs:rate:{self.aid}:1")

    def test_concurrent_reserve_never_oversells(self) -> None:
        self.gate.seed(self.aid, 1, 10)
        with ThreadPoolExecutor(max_workers=30) as pool:
            results = list(pool.map(
                lambda _: self.gate.reserve(self.aid, 1, 1), range(100)))
        self.assertEqual(sum(1 for r in results if r is Reserve.OK), 10)
        self.assertEqual(sum(1 for r in results if r is Reserve.SOLD_OUT), 90)
        self.assertEqual(self.gate.remaining(self.aid, 1), 0)

    def test_concurrent_multi_qty(self) -> None:
        self.gate.seed(self.aid, 1, 20)
        with ThreadPoolExecutor(max_workers=20) as pool:
            results = list(pool.map(
                lambda _: self.gate.reserve(self.aid, 1, 3), range(20)))
        ok = sum(1 for r in results if r is Reserve.OK)
        self.assertEqual(ok, 6)          # 6 * 3 = 18 <= 20，第 7 个会超
        self.assertEqual(self.gate.remaining(self.aid, 1), 2)

    def test_release_after_key_gone_does_not_reopen(self) -> None:
        self.gate.seed(self.aid, 1, 1)
        self.gate.reserve(self.aid, 1, 1)
        _redis_client.delete(self.key)          # 模拟 Redis 重启 / flushdb
        self.assertFalse(self.gate.release(self.aid, 1, 1))
        self.assertFalse(_redis_client.exists(self.key) == 1,
                         "回补不能凭空创建 key，否则已售罄活动会被重新开闸")

    def test_token_bucket_redis(self) -> None:
        for _ in range(3):
            self.assertTrue(self.gate.allow(self.aid, 1, rate_per_sec=0.001, burst=3))
        self.assertFalse(self.gate.allow(self.aid, 1, rate_per_sec=0.001, burst=3))


# ---------------------------------------------------------------------------
# 5. 真 MySQL：名额与限购的原子性
# ---------------------------------------------------------------------------
@unittest.skipUnless(_db_ok, "MySQL 不可用")
class FlashRepoMysqlTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.repo = MySqlFlashRepository(_engine)
        cls._created: list[int] = []

    @classmethod
    def tearDownClass(cls) -> None:
        with _engine.begin() as c:
            for aid in cls._created:
                c.execute(text("DELETE FROM flash_sale_quota WHERE activity_id = :a"), {"a": aid})
                c.execute(text("DELETE FROM flash_sale_order WHERE activity_id = :a"), {"a": aid})
                c.execute(text("DELETE FROM flash_sale_sku WHERE activity_id = :a"), {"a": aid})
                c.execute(text("DELETE FROM flash_sale WHERE id = :a"), {"a": aid})

    def _make(self, *, quota: int, qty_price: int = 800) -> int:
        now = datetime.now()
        no = f"TSTFS-{uuid.uuid4().hex[:12]}"
        with _engine.begin() as c:
            c.execute(
                text("INSERT INTO flash_sale (activity_no, name, merchant_id, start_at,"
                     " end_at, status, per_user_limit, rate_per_sec, burst,"
                     " created_at, updated_at)"
                     " VALUES (:no, '测', 0, :s, :e, 2, 99, 9999, 9999, :now, :now)"),
                {"no": no, "s": now - timedelta(minutes=1),
                 "e": now + timedelta(hours=1), "now": now},
            )
            aid = int(c.execute(text("SELECT id FROM flash_sale WHERE activity_no = :n"),
                                {"n": no}).scalar())
            c.execute(
                text("INSERT INTO flash_sale_sku (activity_id, sku_id, flash_price,"
                     " quota, consumed, per_user_limit, sort_no, created_at)"
                     " VALUES (:a, 1, :p, :q, 0, 0, 0, :now)"),
                {"a": aid, "p": qty_price, "q": quota, "now": now},
            )
        type(self)._created.append(aid)
        return aid

    def test_concurrent_claims_respect_quota(self) -> None:
        aid = self._make(quota=5)
        with ThreadPoolExecutor(max_workers=15) as pool:
            results = list(pool.map(
                lambda i: self.repo.claim_quota(activity_id=aid, sku_id=1, buyer_id=1000 + i,
                                                qty=1, per_user_limit=9),
                range(30)))
        self.assertEqual(sum(1 for ok, _ in results if ok), 5)
        self.assertEqual(self.repo.activity_progress(aid)[1]["consumed"], 5)

    def test_concurrent_same_buyer_respects_limit(self) -> None:
        aid = self._make(quota=50)
        with ThreadPoolExecutor(max_workers=10) as pool:
            results = list(pool.map(
                lambda _: self.repo.claim_quota(activity_id=aid, sku_id=1, buyer_id=7001,
                                                qty=1, per_user_limit=3),
                range(10)))
        self.assertEqual(sum(1 for ok, _ in results if ok), 3,
                         "并发下个人限购必须严格成立")
        self.assertEqual(self.repo.get_buyer_quota(activity_id=aid, sku_id=1, buyer_id=7001), 3)

    def test_reject_does_not_consume_activity_quota(self) -> None:
        aid = self._make(quota=10)
        # 先让买家买满限购
        self.assertTrue(self.repo.claim_quota(activity_id=aid, sku_id=1, buyer_id=7002,
                                              qty=2, per_user_limit=2)[0])
        ok, reason = self.repo.claim_quota(activity_id=aid, sku_id=1, buyer_id=7002,
                                           qty=1, per_user_limit=2)
        self.assertFalse(ok)
        self.assertEqual(reason, "user_limit")
        self.assertEqual(self.repo.activity_progress(aid)[1]["consumed"], 2,
                         "个人限购被拒时活动名额必须一起回滚")

    def test_release_and_repair(self) -> None:
        aid = self._make(quota=10)
        self.assertTrue(self.repo.claim_quota(activity_id=aid, sku_id=1, buyer_id=7003,
                                              qty=3, per_user_limit=5)[0])
        self.repo.release_quota(activity_id=aid, sku_id=1, buyer_id=7003, qty=3)
        self.assertEqual(self.repo.activity_progress(aid)[1]["consumed"], 0)

        # 模拟漏回退造成的漂移，再由对账修正
        with _engine.begin() as c:
            c.execute(text("UPDATE flash_sale_sku SET consumed = 42"
                           " WHERE activity_id = :a AND sku_id = 1"), {"a": aid})
        fixed = self.repo.repair_consumed(aid)
        self.assertTrue(fixed[0]["fixed"])
        self.assertEqual(fixed[0]["consumed_after"], 0)

    def test_claim_unknown_sku_rejected(self) -> None:
        aid = self._make(quota=5)
        ok, reason = self.repo.claim_quota(activity_id=aid, sku_id=99, buyer_id=1,
                                           qty=1, per_user_limit=1)
        self.assertFalse(ok)
        self.assertEqual(reason, "activity_sold_out")


if __name__ == "__main__":
    unittest.main()
