# -*- coding: utf-8 -*-
"""售后退款：申请 → 审核 → 退货 → 收货 → 退款 → 库存回补。

用例守的是"钱不能多退、货不能虚增、单不能卡死"：

1. 退款金额按「实付 - 已退」校验：部分退款累计不能超付。
2. 申请就把子单推到 REFUNDING，否则这段窗口里会被收货/完成/结算。
3. 驳回和撤销必须把子单退回申请前状态，否则订单永久卡死。
4. 库存回补看货在哪：退货退款必回补；仅退款只有未发货才回补。
5. 退款幂等：同一工单重复执行只退一次钱（uk_after_sale 兜底）。
6. 部分退款的结算冲正只抵"商家承担部分"，不让商家替平台承担佣金。
7. 账单只能 0→1→2（或 0→3），已打款的账单不能再被驳回。

内存仓储跑 1~5 的流程语义（无需数据库）；6~7 与库存回补必须真库。
"""
from __future__ import annotations

import unittest
import uuid
from datetime import datetime, timedelta

from sqlalchemy import text

from app.core.config import settings
from app.core.errors import BizError, Conflict, NotFound, ParamError
from app.domain.after_sale import (
    AUTO_APPROVE, ESCALATE_MANUAL, WAIT_MORE,
    AfterSaleError, AfterSaleStatus, AfterSaleType,
    check_amount, check_exchange_price, check_type_allowed, decide_auto_audit,
    final_sub_status, line_refund_prefix, merchant_share, plan_items,
    should_restore_stock,
)
from app.domain.state_machine import ParentStatus, SubStatus
from app.repository.base import Receiver, SkuSnapshot
from app.repository.memory import MemoryRepository
from app.repository.mysql import MySqlRepository, build_engine
from app.services.after_sale_service import (
    apply_after_sale, audit_after_sale, cancel_after_sale, confirm_return,
    get_after_sale, list_after_sales, ship_exchange, submit_return,
    sweep_auto_audit_after_sales,
)
from app.services.lifecycle_service import receive_order, sweep_complete_orders
from app.services.order_service import OrderLineInput, create_order, pay_order_mock
from app.services.settlement_service import build_item, generate_bills

ADDR = dict(receiver_name="李四", phone="13900139000", province="浙江省",
            city="杭州市", district="西湖区", detail="文三路 100 号")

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
# 纯函数：金额与库存口径
# ===========================================================================
class AfterSaleRuleTest(unittest.TestCase):
    def test_amount_never_exceeds_remaining(self) -> None:
        """退 60 后还能退 40，退 41 必须拒。这是部分退款唯一的拦截点。"""
        self.assertEqual(check_amount(apply_amount=4000, pay_amount=10000,
                                      refunded_amount=6000), 4000)
        with self.assertRaises(AfterSaleError):
            check_amount(apply_amount=4100, pay_amount=10000, refunded_amount=6000)

    def test_amount_rejects_zero_and_negative(self) -> None:
        with self.assertRaises(AfterSaleError):
            check_amount(apply_amount=0, pay_amount=10000, refunded_amount=0)
        with self.assertRaises(AfterSaleError):
            check_amount(apply_amount=-1, pay_amount=10000, refunded_amount=0)

    def test_amount_rejects_when_fully_refunded(self) -> None:
        with self.assertRaises(AfterSaleError):
            check_amount(apply_amount=1, pay_amount=10000, refunded_amount=10000)

    def test_return_goods_requires_shipped(self) -> None:
        """货没发出去不能申请"退货退款"——退什么货。"""
        with self.assertRaises(AfterSaleError):
            check_type_allowed(int(SubStatus.PAID), int(AfterSaleType.RETURN_GOODS))
        # 未发货的仅退款是允许的
        check_type_allowed(int(SubStatus.PAID), int(AfterSaleType.REFUND_ONLY))
        check_type_allowed(int(SubStatus.SHIPPED), int(AfterSaleType.RETURN_GOODS))

    def test_merchant_share_scales_with_refund(self) -> None:
        """退 30 元、佣金 5%：佣金冲回 150，商家承担 2850。"""
        self.assertEqual(merchant_share(refund_amount=3000, pay_amount=10000,
                                        commission_amount=500), 2850)
        # 全额退款时回到 merchant_receivable，两种算法自洽
        self.assertEqual(merchant_share(refund_amount=10000, pay_amount=10000,
                                        commission_amount=500), 9500)

    def test_restore_stock_only_when_goods_at_warehouse(self) -> None:
        self.assertTrue(should_restore_stock(as_type=2,
                                            sub_status_before=int(SubStatus.SHIPPED)))
        self.assertTrue(should_restore_stock(as_type=1,
                                            sub_status_before=int(SubStatus.PAID)))
        # 已经发货还"仅退款"：货在买家手上，回补就是虚增库存
        self.assertFalse(should_restore_stock(as_type=1,
                                             sub_status_before=int(SubStatus.SHIPPED)))

    def test_final_status(self) -> None:
        self.assertEqual(final_sub_status(pay_amount=10000, refunded_total=10000),
                         int(SubStatus.REFUNDED))
        self.assertEqual(final_sub_status(pay_amount=10000, refunded_total=3000),
                         int(SubStatus.PARTIAL_REFUNDED))

    def test_reversal_item_uses_merchant_share_for_partial(self) -> None:
        """部分退款冲正只抵商家承担部分：退 30 元 → 冲正 28.5 元。"""
        sub = {"sub_order_no": "X", "pay_amount": 10000, "commission_amount": 500,
               "merchant_receivable": 9500, "refunded_amount": 3000}
        item = build_item(sub, item_type=2)
        self.assertEqual(item["refund_amount"], 2850)
        self.assertEqual(item["settle_amount"], -2850)
        # 恒等式在单条明细上也成立
        self.assertEqual(item["settle_amount"],
                         item["gmv"] - item["commission"] - item["refund_amount"])

    # ---------------- 按件退：金额分摊 ----------------
    def test_line_refund_prefix_leaves_no_cent_tail(self) -> None:
        """100 元买 3 件，一件件退：累计恰好 100 元，不多一分也不少一分。

        这正是"行金额 ÷ 件数 四舍五入"会出错的地方：3333×3 = 9999，
        退完还差 1 分钱；若用 3334 又变成多退 2 分。
        """
        prefixes = [line_refund_prefix(line_amount=10000, line_qty=3, n=n)
                    for n in range(4)]
        self.assertEqual(prefixes, [0, 3333, 6666, 10000])

    def test_line_refund_prefix_edge_cases(self) -> None:
        self.assertEqual(line_refund_prefix(line_amount=999, line_qty=1, n=1), 999)
        self.assertEqual(line_refund_prefix(line_amount=999, line_qty=1, n=0), 0)
        with self.assertRaises(AfterSaleError):
            line_refund_prefix(line_amount=100, line_qty=0, n=1)

    def test_plan_items_splits_amount_by_prefix(self) -> None:
        lines = [{"sku_id": 1, "qty": 3, "amount": 10000, "title": "T恤"},
                 {"sku_id": 2, "qty": 1, "amount": 5000, "title": "帽子"}]
        plan, total = plan_items(lines=lines,
                                 requested=[{"sku_id": 1, "qty": 1},
                                            {"sku_id": 2, "qty": 1}])
        self.assertEqual(total, 3333 + 5000)
        self.assertEqual([p["refund_amount"] for p in plan], [3333, 5000])
        # 未指定是否回仓时默认全补（调用方按"货在哪"传 restock）
        self.assertEqual([p["restock_qty"] for p in plan], [1, 1])

    def test_plan_items_rejects_over_qty_and_unknown_sku(self) -> None:
        lines = [{"sku_id": 1, "qty": 2, "amount": 4000, "title": "T恤"}]
        with self.assertRaises(AfterSaleError):
            plan_items(lines=lines, requested=[{"sku_id": 1, "qty": 3}])
        with self.assertRaises(AfterSaleError):
            plan_items(lines=lines, requested=[{"sku_id": 9, "qty": 1}])
        with self.assertRaises(AfterSaleError):
            plan_items(lines=lines, requested=[])
        # 已退过 1 件后，最多只能再退 1 件
        with self.assertRaises(AfterSaleError):
            plan_items(lines=lines, requested=[{"sku_id": 1, "qty": 2}],
                       refunded_qty={1: 1})

    def test_plan_items_no_restock_when_goods_already_out(self) -> None:
        """货已发出还按件仅退款：金额照算，但一件都不补库存。"""
        lines = [{"sku_id": 1, "qty": 2, "amount": 20000, "title": "T恤"}]
        plan, total = plan_items(lines=lines, requested=[{"sku_id": 1, "qty": 1}],
                                 restock=False)
        self.assertEqual(total, 10000)
        self.assertEqual(plan[0]["restock_qty"], 0)

    # ---------------- 换货：同价才能换 ----------------
    def test_exchange_requires_same_price(self) -> None:
        """价差意味着要动钱，没有支付通道就不能凭空记账。"""
        check_exchange_price(old_amount=10000, new_unit_price=10000, qty=1)
        check_exchange_price(old_amount=20000, new_unit_price=10000, qty=2)
        with self.assertRaises(AfterSaleError):
            check_exchange_price(old_amount=10000, new_unit_price=12000, qty=1)
        with self.assertRaises(AfterSaleError):
            check_exchange_price(old_amount=10000, new_unit_price=9000, qty=1)

    def test_exchange_rejects_bad_qty(self) -> None:
        with self.assertRaises(AfterSaleError):
            check_exchange_price(old_amount=0, new_unit_price=10000, qty=0)
        with self.assertRaises(AfterSaleError):
            check_exchange_price(old_amount=0, new_unit_price=0, qty=1)

    def test_exchange_needs_shipped_too(self) -> None:
        """没发货就换货，等于让商家凭空发一件。"""
        with self.assertRaises(AfterSaleError):
            check_type_allowed(int(SubStatus.PAID), int(AfterSaleType.EXCHANGE))
        check_type_allowed(int(SubStatus.SHIPPED), int(AfterSaleType.EXCHANGE))

    def test_exchange_restores_stock(self) -> None:
        """换货的旧件一定回仓。"""
        self.assertTrue(should_restore_stock(
            as_type=int(AfterSaleType.EXCHANGE),
            sub_status_before=int(SubStatus.SHIPPED)))

    # ---------------- 审核超时分级 ----------------
    def test_auto_audit_waits_before_deadline(self) -> None:
        """没到时限就自动同意，等于把商家的审核权直接剥夺。"""
        applied = datetime(2026, 1, 1, 10, 0, 0)
        self.assertEqual(
            decide_auto_audit(as_type=1, apply_amount=1000, applied_at=applied,
                              now=applied + timedelta(hours=47), audit_hours=48),
            WAIT_MORE)
        self.assertEqual(
            decide_auto_audit(as_type=2, apply_amount=1000, applied_at=applied,
                              now=applied + timedelta(hours=47), audit_hours=48),
            WAIT_MORE)

    def test_auto_audit_approves_after_deadline(self) -> None:
        applied = datetime(2026, 1, 1, 10, 0, 0)
        for as_type in (1, 2):
            self.assertEqual(
                decide_auto_audit(as_type=as_type, apply_amount=1000,
                                  applied_at=applied,
                                  now=applied + timedelta(hours=48),
                                  audit_hours=48),
                AUTO_APPROVE)

    def test_auto_audit_escalates_large_refund_only(self) -> None:
        """大额仅退款永不自动出账；退货退款因为不动钱，不受金额限制。"""
        applied = datetime(2026, 1, 1, 10, 0, 0)
        later = applied + timedelta(hours=72)
        # 恰好等于上限：仍然自动（边界必须写死，否则"差一分"会变成人工工单）
        self.assertEqual(
            decide_auto_audit(as_type=1, apply_amount=100000, applied_at=applied,
                              now=later, max_amount=100000), AUTO_APPROVE)
        self.assertEqual(
            decide_auto_audit(as_type=1, apply_amount=100001, applied_at=applied,
                              now=later, max_amount=100000), ESCALATE_MANUAL)
        # 退货退款同意不涉及出账，大额也照常自动同意
        self.assertEqual(
            decide_auto_audit(as_type=2, apply_amount=10_000_000,
                              applied_at=applied, now=later,
                              max_amount=100000), AUTO_APPROVE)


# ===========================================================================
# 内存：完整售后流程
# ===========================================================================
class AfterSaleMemoryTest(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = MemoryRepository()
        self.repo.add_sku(SkuSnapshot(
            sku_id=1, spu_id=11, merchant_id=101, sku_no="SKU1", title="纯棉T恤",
            spec_text="", image="", price=10000, status=1, stock_total=50,
        ))
        # 换货要用第二个 SKU：2 同价（可换）、3 异价（不可换）
        self.repo.add_sku(SkuSnapshot(
            sku_id=2, spu_id=11, merchant_id=101, sku_no="SKU2", title="纯棉T恤-L",
            spec_text="L", image="", price=10000, status=1, stock_total=5,
        ))
        self.repo.add_sku(SkuSnapshot(
            sku_id=3, spu_id=11, merchant_id=101, sku_no="SKU3", title="加厚卫衣",
            spec_text="", image="", price=12000, status=1, stock_total=5,
        ))

    def _paid(self, buyer_id: int = 7101, qty: int = 1) -> tuple[str, str]:
        order = create_order(
            self.repo, buyer_id=buyer_id,
            client_token=f"as-{buyer_id}-{qty}-{datetime.now():%f}",
            lines=[OrderLineInput(sku_id=1, qty=qty)],
            receiver=Receiver(**ADDR),
        )
        pay_order_mock(self.repo, order_no=order.order_no, buyer_id=buyer_id)
        sub = self.repo.subs_of_parent(order.order_no)[0]["sub_order_no"]
        return order.order_no, sub

    def _shipped(self, buyer_id: int = 7101) -> tuple[str, str]:
        order_no, sub = self._paid(buyer_id)
        self.repo.set_sub_status(sub, int(SubStatus.SHIPPED))
        return order_no, sub

    def _received(self, buyer_id: int = 7101) -> tuple[str, str]:
        order_no, sub = self._shipped(buyer_id)
        receive_order(self.repo, order_no=order_no, buyer_id=buyer_id)
        return order_no, sub

    def _completed(self, buyer_id: int = 7101) -> tuple[str, str]:
        order_no, sub = self._received(buyer_id)
        sweep_complete_orders(self.repo, after_sale_days=0)
        return order_no, sub

    def _apply(self, sub: str, buyer_id: int = 7101, **kw) -> dict:
        return apply_after_sale(self.repo, buyer_id=buyer_id, sub_order_no=sub, **kw)

    # ---------------- 申请 ----------------
    def test_apply_pushes_sub_into_refunding(self) -> None:
        """申请即锁子单：这段窗口里不能被收货/完成/结算碰到。"""
        _, sub = self._received()
        t = self._apply(sub)
        self.assertEqual(t["status"], int(AfterSaleStatus.PENDING_AUDIT))
        self.assertEqual(self.repo.get_sub_order(sub)["status"],
                         int(SubStatus.REFUNDING))

    def test_apply_defaults_to_full_amount(self) -> None:
        _, sub = self._received()
        t = self._apply(sub)
        self.assertEqual(t["apply_amount"], 10000)

    def test_duplicate_apply_rejected(self) -> None:
        _, sub = self._received()
        self._apply(sub, amount=1000)
        with self.assertRaises(Conflict):
            self._apply(sub, amount=2000)

    def test_apply_rejects_other_buyer(self) -> None:
        _, sub = self._received(buyer_id=7102)
        with self.assertRaises(NotFound):
            self._apply(sub, buyer_id=9999)

    def test_apply_rejects_cancelled_order(self) -> None:
        order_no, sub = self._paid()
        self.repo.cas_status(order_no, int(ParentStatus.PENDING_PAY),
                             int(ParentStatus.CANCELLED))
        self.repo.set_sub_status(sub, int(SubStatus.CANCELLED))
        with self.assertRaises(BizError):
            self._apply(sub)

    def test_apply_rejects_return_goods_before_shipped(self) -> None:
        _, sub = self._paid()
        with self.assertRaises(BizError):
            self._apply(sub, as_type=2)

    def test_apply_rejects_after_window_closed(self) -> None:
        """已完成且售后期已过：不许再申请（否则陈年订单全变人工工单）。"""
        _, sub = self._completed()
        # 把完成时间推到 30 天前
        self.repo._sub_completed[sub] = datetime.now() - timedelta(days=30)
        with self.assertRaises(BizError):
            self._apply(sub)

    def test_partial_then_second_apply_hits_remaining(self) -> None:
        """退 60 之后只剩 40 可退：退 40 可以，退 41 必须拒。"""
        _, sub = self._received()
        t1 = self._apply(sub, amount=6000)
        audit_after_sale(self.repo, after_sale_no=t1["after_sale_no"],
                         merchant_id=101, approve=True)
        self.assertEqual(self.repo.get_sub_order(sub)["status"],
                         int(SubStatus.PARTIAL_REFUNDED))

        # 部分退款后仍可再申请，但金额只能用剩下的余额
        with self.assertRaises(BizError):
            self._apply(sub, amount=4001)
        t2 = self._apply(sub, amount=4000)
        self.assertEqual(t2["apply_amount"], 4000)
        # 这一单还开着，再申请就是重复
        with self.assertRaises(Conflict):
            self._apply(sub, amount=1)

    # ---------------- 仅退款：同意即退 ----------------
    def test_refund_only_approve_pays_out_and_restores_stock(self) -> None:
        """未发货的仅退款：钱退、库存回补、子单 FULL REFUNDED。"""
        _, sub = self._paid()
        before = self.repo.get_stock(1)
        self.assertEqual(before, (50, 0, 1))     # 支付后 sold=1

        t = self._apply(sub)
        out = audit_after_sale(self.repo, after_sale_no=t["after_sale_no"],
                               merchant_id=101, approve=True)
        self.assertEqual(out["status"], int(AfterSaleStatus.FINISHED))
        self.assertEqual(out["refund_amount"], 10000)
        self.assertEqual(self.repo.get_sub_order(sub)["status"],
                         int(SubStatus.REFUNDED))
        # 库存回补：sold 退回
        self.assertEqual(self.repo.get_stock(1), (50, 0, 0))

    def test_shipped_refund_only_does_not_restore_stock(self) -> None:
        """已发货还仅退款：货在买家手上，库存不能回补（否则下次真卖掉就超卖）。"""
        _, sub = self._shipped()
        t = self._apply(sub)
        audit_after_sale(self.repo, after_sale_no=t["after_sale_no"],
                         merchant_id=101, approve=True)
        self.assertEqual(self.repo.get_stock(1), (50, 0, 1))

    def test_partial_refund_leaves_sub_partial(self) -> None:
        _, sub = self._paid()
        t = self._apply(sub, amount=3000)
        out = audit_after_sale(self.repo, after_sale_no=t["after_sale_no"],
                               merchant_id=101, approve=True)
        self.assertEqual(out["refund_amount"], 3000)
        self.assertEqual(self.repo.get_sub_order(sub)["status"],
                         int(SubStatus.PARTIAL_REFUNDED))

    # ---------------- 按件退 ----------------
    def _paid_qty(self, qty: int, buyer_id: int = 7101) -> tuple[str, str]:
        order = create_order(
            self.repo, buyer_id=buyer_id,
            client_token=f"asq-{buyer_id}-{qty}-{datetime.now():%f}",
            lines=[OrderLineInput(sku_id=1, qty=qty)],
            receiver=Receiver(**ADDR),
        )
        pay_order_mock(self.repo, order_no=order.order_no, buyer_id=buyer_id)
        sub = self.repo.subs_of_parent(order.order_no)[0]["sub_order_no"]
        return order.order_no, sub

    def test_apply_by_items_computes_amount(self) -> None:
        """买 3 件（每件 100 元）退 1 件：金额 10000 分由系统算，不要再传 amount。"""
        _, sub = self._paid_qty(3)
        t = self._apply(sub, items=[{"sku_id": 1, "qty": 1}])
        self.assertEqual(t["apply_amount"], 10000)
        self.assertEqual(t["item_qty"], 1)
        self.assertEqual(t["items"][0]["qty"], 1)

    def test_by_items_restores_only_returned_qty(self) -> None:
        """退 1 件只补 1 件：整单全补会把 sold 从 3 直接清零，凭空造库存。"""
        _, sub = self._paid_qty(3)
        self.assertEqual(self.repo.get_stock(1), (50, 0, 3))
        t = self._apply(sub, items=[{"sku_id": 1, "qty": 1}])
        audit_after_sale(self.repo, after_sale_no=t["after_sale_no"],
                         merchant_id=101, approve=True)
        self.assertEqual(self.repo.get_stock(1), (50, 0, 2))

    def test_by_items_twice_sums_to_line_amount(self) -> None:
        """先退 1 件再退 2 件：两次金额加起来恰好等于行金额，不留分差。"""
        _, sub = self._paid_qty(3)
        t1 = self._apply(sub, items=[{"sku_id": 1, "qty": 1}])
        out1 = audit_after_sale(self.repo, after_sale_no=t1["after_sale_no"],
                                merchant_id=101, approve=True)
        self.assertEqual(out1["refund_amount"], 10000)
        # 部分退款后还能申请剩下的（PARTIAL_REFUNDED 在可申请状态里）
        t2 = self._apply(sub, items=[{"sku_id": 1, "qty": 2}])
        out2 = audit_after_sale(self.repo, after_sale_no=t2["after_sale_no"],
                                merchant_id=101, approve=True)
        self.assertEqual(out2["refund_amount"], 20000)
        self.assertEqual(out1["refund_amount"] + out2["refund_amount"], 30000)
        self.assertEqual(self.repo.get_sub_order(sub)["status"],
                         int(SubStatus.REFUNDED))
        self.assertEqual(self.repo.get_stock(1), (50, 0, 0))

    def test_by_items_rejects_more_than_ordered(self) -> None:
        _, sub = self._paid_qty(2)
        with self.assertRaises(BizError):
            self._apply(sub, items=[{"sku_id": 1, "qty": 3}])

    def test_by_items_rejects_amount_mismatch(self) -> None:
        """同时传件数和金额：金额以件为准，传错就直接拒绝而不是猜。"""
        _, sub = self._paid_qty(3)
        with self.assertRaises(ParamError):
            self._apply(sub, items=[{"sku_id": 1, "qty": 1}], amount=5000)

    def test_by_items_shipped_refund_only_no_restock(self) -> None:
        """已发货的按件仅退款：钱按件退，库存一件都不补。"""
        _, sub = self._shipped()
        t = self._apply(sub, items=[{"sku_id": 1, "qty": 1}])
        audit_after_sale(self.repo, after_sale_no=t["after_sale_no"],
                         merchant_id=101, approve=True)
        self.assertEqual(self.repo.get_stock(1), (50, 0, 1))

    def test_partial_refunded_still_allows_return_goods(self) -> None:
        """部分退款后子单是 PARTIAL_REFUNDED，它显然发过货：
        再申请剩下的件数退货运费不能被"尚未发货"挡掉。"""
        _, sub = self._paid_qty(3)
        self.repo.set_sub_status(sub, int(SubStatus.SHIPPED))
        t1 = self._apply(sub, as_type=2, items=[{"sku_id": 1, "qty": 1}])
        audit_after_sale(self.repo, after_sale_no=t1["after_sale_no"],
                         merchant_id=101, approve=True)
        submit_return(self.repo, after_sale_no=t1["after_sale_no"], buyer_id=7101,
                      company="顺丰", return_no="SF1")
        confirm_return(self.repo, after_sale_no=t1["after_sale_no"],
                       merchant_id=101, accepted=True)
        self.assertEqual(self.repo.get_sub_order(sub)["status"],
                         int(SubStatus.PARTIAL_REFUNDED))
        self.assertEqual(self.repo.get_stock(1), (50, 0, 2))

        t2 = self._apply(sub, as_type=2, items=[{"sku_id": 1, "qty": 2}])
        self.assertEqual(t2["apply_amount"], 20000)

    # ---------------- 退货退款：全流程 ----------------
    def test_return_goods_full_flow(self) -> None:
        _, sub = self._received()
        t = self._apply(sub, as_type=2)
        no = t["after_sale_no"]

        # 商家同意 → 等买家寄回，此时还没退钱
        r = audit_after_sale(self.repo, after_sale_no=no, merchant_id=101,
                             approve=True)
        self.assertEqual(r["status"], int(AfterSaleStatus.WAIT_RETURN))
        self.assertEqual(self.repo.get_sub_order(sub)["status"],
                         int(SubStatus.REFUNDING))

        # 买家填退货物流
        r = submit_return(self.repo, after_sale_no=no, buyer_id=7101,
                          company="顺丰", return_no="SF123456")
        self.assertEqual(r["status"], int(AfterSaleStatus.WAIT_RECEIVE))

        # 商家确认收到 → 退款 + 库存回补
        r = confirm_return(self.repo, after_sale_no=no, merchant_id=101,
                           accepted=True)
        self.assertEqual(r["status"], int(AfterSaleStatus.FINISHED))
        self.assertEqual(r["refund_no"][:2], "RF")
        self.assertEqual(self.repo.get_stock(1), (50, 0, 0))

    def test_return_goods_requires_return_no(self) -> None:
        _, sub = self._received()
        t = self._apply(sub, as_type=2)
        audit_after_sale(self.repo, after_sale_no=t["after_sale_no"],
                         merchant_id=101, approve=True)
        with self.assertRaises(BizError):
            submit_return(self.repo, after_sale_no=t["after_sale_no"],
                          buyer_id=7101, company="", return_no="")

    # ---------------- 驳回 / 撤销 ----------------
    def test_reject_rolls_sub_status_back(self) -> None:
        """驳回后子单回退到 SHIPPED，订单能继续正常履约（不是死胡同）。"""
        order_no, sub = self._received()
        t = self._apply(sub)
        audit_after_sale(self.repo, after_sale_no=t["after_sale_no"],
                         merchant_id=101, approve=False, reject_reason="商品无质量问题")
        self.assertEqual(self.repo.get_sub_order(sub)["status"],
                         int(SubStatus.RECEIVED))
        # 占位释放：还能再申请一次
        t2 = self._apply(sub, amount=1000)
        self.assertNotEqual(t2["after_sale_no"], t["after_sale_no"])

    def test_reject_requires_reason(self) -> None:
        _, sub = self._received()
        t = self._apply(sub)
        with self.assertRaises(ParamError):
            audit_after_sale(self.repo, after_sale_no=t["after_sale_no"],
                             merchant_id=101, approve=False, reject_reason="  ")

    def test_cancel_rolls_back_and_frees_slot(self) -> None:
        _, sub = self._received()
        t = self._apply(sub)
        out = cancel_after_sale(self.repo, after_sale_no=t["after_sale_no"],
                                buyer_id=7101)
        self.assertEqual(out["status"], int(AfterSaleStatus.CANCELLED))
        self.assertEqual(self.repo.get_sub_order(sub)["status"],
                         int(SubStatus.RECEIVED))
        self._apply(sub, amount=1000)     # 不报错 = 占位已释放

    def test_cannot_cancel_after_refund_started(self) -> None:
        _, sub = self._paid()
        t = self._apply(sub)
        audit_after_sale(self.repo, after_sale_no=t["after_sale_no"],
                         merchant_id=101, approve=True)     # 已退款完成
        with self.assertRaises(Conflict):
            cancel_after_sale(self.repo, after_sale_no=t["after_sale_no"],
                              buyer_id=7101)

    # ---------------- 越权 / 重复审核 ----------------
    def test_merchant_cannot_audit_other_merchant(self) -> None:
        _, sub = self._received()
        t = self._apply(sub)
        with self.assertRaises(NotFound):
            audit_after_sale(self.repo, after_sale_no=t["after_sale_no"],
                             merchant_id=999, approve=True)

    def test_audit_twice_conflicts(self) -> None:
        _, sub = self._received()
        t = self._apply(sub, as_type=2)
        audit_after_sale(self.repo, after_sale_no=t["after_sale_no"],
                         merchant_id=101, approve=True)
        with self.assertRaises(Conflict):
            audit_after_sale(self.repo, after_sale_no=t["after_sale_no"],
                             merchant_id=101, approve=True)

    def test_refund_is_idempotent_by_ticket(self) -> None:
        """同一工单已完成后重复执行 execute_refund 只返回 duplicate，不重复退钱。"""
        _, sub = self._paid()
        t = self._apply(sub)
        audit_after_sale(self.repo, after_sale_no=t["after_sale_no"],
                         merchant_id=101, approve=True)
        res = self.repo.execute_refund(
            t["after_sale_no"], refund_no=self.repo.next_no("RF"), amount=10000,
            final_sub_status=int(SubStatus.REFUNDED), merchant_id=101,
            buyer_id=7101, sub_order_no=sub,
            parent_order_no=self.repo.get_sub_order(sub)["parent_order_no"],
        )
        self.assertTrue(res["ok"])
        self.assertTrue(res["duplicate"])

    def test_list_and_detail(self) -> None:
        _, sub = self._received()
        t = self._apply(sub)
        lst = list_after_sales(self.repo, buyer_id=7101)
        self.assertEqual(lst["total"], 1)
        self.assertEqual(lst["list"][0]["after_sale_no"], t["after_sale_no"])
        # 越权查详情一律 404
        with self.assertRaises(NotFound):
            get_after_sale(self.repo, after_sale_no=t["after_sale_no"],
                           buyer_id=9999)

    # ---------------- 换货：旧件回仓 + 新件出库，钱不动 ----------------
    def _apply_exchange(self, sub: str, *, to_sku: int = 2, qty: int = 1) -> dict:
        return self._apply(sub, as_type=int(AfterSaleType.EXCHANGE),
                           items=[{"sku_id": 1, "qty": qty}],
                           exchange_sku_id=to_sku, exchange_qty=qty)

    def _walk_to_ship_exchange(self, sub: str) -> dict:
        """走完 申请→同意→寄回→收货，停在"待商家发新件"。"""
        t = self._apply_exchange(sub)
        audit_after_sale(self.repo, after_sale_no=t["after_sale_no"],
                         merchant_id=101, approve=True)
        submit_return(self.repo, after_sale_no=t["after_sale_no"],
                      buyer_id=7101, company="顺丰", return_no="RTRET1")
        return confirm_return(self.repo, after_sale_no=t["after_sale_no"],
                              merchant_id=101, accepted=True)

    def test_exchange_full_flow_moves_stock_not_money(self) -> None:
        _, sub = self._shipped()
        self.assertEqual(self.repo.get_stock(1), (50, 0, 1))

        t = self._apply_exchange(sub)
        self.assertEqual(t["type"], int(AfterSaleType.EXCHANGE))
        self.assertEqual(t["type_name"], "EXCHANGE")
        self.assertEqual(t["apply_amount"], 10000)
        self.assertEqual(t["exchange_sku_id"], 2)
        self.assertEqual(t["exchange_qty"], 1)

        audit_after_sale(self.repo, after_sale_no=t["after_sale_no"],
                         merchant_id=101, approve=True)
        vo = get_after_sale(self.repo, after_sale_no=t["after_sale_no"],
                            buyer_id=7101)
        # 换货和退货退款一样先等买家寄回，但绝不会进退款中
        self.assertEqual(vo["status"], int(AfterSaleStatus.WAIT_RETURN))

        submit_return(self.repo, after_sale_no=t["after_sale_no"], buyer_id=7101,
                      company="顺丰", return_no="RTRET1")
        vo = confirm_return(self.repo, after_sale_no=t["after_sale_no"],
                            merchant_id=101, accepted=True)
        self.assertEqual(vo["status"], int(AfterSaleStatus.WAIT_SHIP_EXCHANGE))
        # 旧件已回仓：sold 减回去，total 不动
        self.assertEqual(self.repo.get_stock(1), (50, 0, 0))
        self.assertEqual(self.repo.get_stock(2), (5, 0, 0))
        # 到这一步一分钱都没退
        self.assertEqual(len(self.repo._refunds), 0)

        vo = ship_exchange(self.repo, after_sale_no=t["after_sale_no"],
                           merchant_id=101, express_company="顺丰",
                           tracking_no="RTNEW1")
        self.assertEqual(vo["status"], int(AfterSaleStatus.FINISHED))
        self.assertEqual(vo["exchange_tracking_no"], "RTNEW1")
        # 新件出库：sold +1
        self.assertEqual(self.repo.get_stock(2), (5, 0, 1))
        # 子单回到申请前状态（已发货），订单能继续正常履约
        self.assertEqual(self.repo.get_sub_order(sub)["status"],
                         int(SubStatus.SHIPPED))
        # 换货全程没有退款单
        self.assertEqual(len(self.repo._refunds), 0)

    def test_exchange_emits_event_and_is_idempotent(self) -> None:
        _, sub = self._shipped()
        t = self._walk_to_ship_exchange(sub)
        self.assertEqual(t["status"], int(AfterSaleStatus.WAIT_SHIP_EXCHANGE))
        ship_exchange(self.repo, after_sale_no=t["after_sale_no"],
                      merchant_id=101, express_company="顺丰", tracking_no="RTNEW2")
        events = [e for e in self.repo.pending_outbox(limit=50)
                  if e.event_type == "after_sale.exchanged"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].payload["exchange_sku_id"], 2)

        # 再发一次：已完成，服务层按约定报 409（和重复审核/重复确认收货一致），
        # 关键是**库存不能再扣一次** —— 幂等在仓储层兜底
        with self.assertRaises(Conflict):
            ship_exchange(self.repo, after_sale_no=t["after_sale_no"],
                          merchant_id=101, express_company="顺丰",
                          tracking_no="RTNEW2")
        self.assertEqual(self.repo.get_stock(2), (5, 0, 1))

    def test_exchange_rejects_price_diff_and_multi_sku(self) -> None:
        _, sub = self._shipped()
        with self.assertRaises(BizError):
            self._apply_exchange(sub, to_sku=3)          # 12000 ≠ 10000
        # 一次换两个不同商品：分开申请，否则出库口径说不清
        with self.assertRaises(BizError):
            self._apply(sub, as_type=int(AfterSaleType.EXCHANGE),
                        items=[{"sku_id": 1, "qty": 1}],
                        exchange_sku_id=2, exchange_qty=2)

    def test_exchange_without_items_rejected(self) -> None:
        _, sub = self._shipped()
        with self.assertRaises(BizError):
            self._apply(sub, as_type=int(AfterSaleType.EXCHANGE),
                        exchange_sku_id=2, exchange_qty=1)

    def test_exchange_ship_blocked_when_out_of_stock(self) -> None:
        """新件缺货：整笔失败，工单留在待发新件，补货后能重试。"""
        _, sub = self._shipped()
        t = self._walk_to_ship_exchange(sub)
        self.repo._stock._states[2] = self.repo._stock._states[2].__class__(
            total=0, locked=0, sold=0)
        with self.assertRaises(Conflict):
            ship_exchange(self.repo, after_sale_no=t["after_sale_no"],
                          merchant_id=101, express_company="顺丰",
                          tracking_no="RTNEW3")
        vo = get_after_sale(self.repo, after_sale_no=t["after_sale_no"],
                            buyer_id=7101)
        self.assertEqual(vo["status"], int(AfterSaleStatus.WAIT_SHIP_EXCHANGE))

    def test_refund_path_refuses_exchange_ticket(self) -> None:
        """换货单绝不能走退款：退了钱又发了新货等于白送。"""
        _, sub = self._shipped()
        t = self._walk_to_ship_exchange(sub)
        from app.services.after_sale_service import _execute_refund
        with self.assertRaises(Conflict):
            _execute_refund(self.repo, t["after_sale_no"],
                            now=datetime.now())

    # ---------------- 商家审核超时 -> 系统自动同意 ----------------
    def _sweep_later(self, hours: int = 49, **kw) -> dict:
        """把"现在"往后拨，模拟审核超时。不改数据，只挪时钟。"""
        return sweep_auto_audit_after_sales(
            self.repo, now=datetime.now() + timedelta(hours=hours), **kw)

    def test_sweep_auto_approves_overdue_refund_only(self) -> None:
        """超时仅退款：钱要真的退出去，而不是只改个状态。"""
        _, sub = self._received()
        t = self._apply(sub)
        self.assertEqual(self.repo.get_stock(1), (50, 0, 1))

        res = self._sweep_later()
        self.assertEqual(res["scanned"], 1)
        self.assertEqual(res["approved"], 1)
        self.assertEqual(res["escalated"], 0)
        self.assertEqual(len(res["refund_nos"]), 1)

        after = get_after_sale(self.repo, after_sale_no=t["after_sale_no"],
                               buyer_id=7101)
        self.assertEqual(after["status"], int(AfterSaleStatus.FINISHED))
        self.assertTrue(after["refund_no"])
        # 来源必须标成系统，否则商家会说"这单我没审过怎么就退了"
        self.assertEqual(after["audit_source"], 2)
        self.assertTrue(after["auto_audited"])
        # 已发货的仅退款：货在买家手上，一件都不能补
        self.assertEqual(self.repo.get_stock(1), (50, 0, 1))

    def test_sweep_skips_before_deadline(self) -> None:
        _, sub = self._received()
        t = self._apply(sub)
        res = self._sweep_later(hours=10)
        self.assertEqual(res["scanned"], 0)
        self.assertEqual(
            get_after_sale(self.repo, after_sale_no=t["after_sale_no"],
                           buyer_id=7101)["status"],
            int(AfterSaleStatus.PENDING_AUDIT))

    def test_sweep_escalates_large_refund_only(self) -> None:
        """11 件 1100 元 > 1000 元上限：超时也不自动退，转人工。"""
        _, sub = self._paid(qty=11)
        t = self._apply(sub)
        res = self._sweep_later()
        self.assertEqual(res["escalated"], 1)
        self.assertEqual(res["approved"], 0)
        self.assertEqual(res["escalated_after_sales"], [t["after_sale_no"]])
        self.assertEqual(
            get_after_sale(self.repo, after_sale_no=t["after_sale_no"],
                           buyer_id=7101)["status"],
            int(AfterSaleStatus.PENDING_AUDIT))

    def test_sweep_return_goods_approves_without_moving_money(self) -> None:
        """退货退款超时同意 → 等买家寄回，一分钱都不动。"""
        _, sub = self._shipped()
        t = self._apply(sub, as_type=int(AfterSaleType.RETURN_GOODS))
        res = self._sweep_later()
        self.assertEqual(res["approved"], 1)
        self.assertEqual(res["refund_nos"], [])     # 没有退款单
        after = get_after_sale(self.repo, after_sale_no=t["after_sale_no"],
                               buyer_id=7101)
        self.assertEqual(after["status"], int(AfterSaleStatus.WAIT_RETURN))
        self.assertIsNone(after["refund_no"])

    def test_sweep_skips_ticket_merchant_already_audited(self) -> None:
        """商家在扫描前自己审了：候选集里就查不到，不会重复同意。"""
        _, sub = self._received()
        t = self._apply(sub)
        audit_after_sale(self.repo, after_sale_no=t["after_sale_no"],
                         merchant_id=101, approve=True)
        res = self._sweep_later()
        self.assertEqual(res["scanned"], 0)
        # 人工审核的来源仍然是 1
        self.assertEqual(
            get_after_sale(self.repo, after_sale_no=t["after_sale_no"],
                           buyer_id=7101)["audit_source"], 1)

    def test_sweep_emits_outbox_event(self) -> None:
        """下游要能收到"系统代审"这件事，不能只靠查库发现。"""
        _, sub = self._received()
        self._apply(sub)
        self._sweep_later()
        events = [e for e in self.repo.pending_outbox(limit=50)
                  if e.event_type == "after_sale.auto_approved"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].payload["merchant_id"], 101)


# ===========================================================================
# 真库：退款落地 + 库存流水 + 结算冲正 + 账单打款
# ===========================================================================
TEST_SKU = 990004
TEST_SPU = 990004
TEST_MERCHANT = 990004
TEST_STOCK = 50
PRICE = 10000
COMMISSION_RATE = "0.0500"


@unittest.skipUnless(_db_ok, "需要 MySQL")
class AfterSaleMySqlTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._clean()
        now = datetime.now()
        with _engine.begin() as conn:
            conn.execute(
                text("INSERT IGNORE INTO merchant (id, merchant_no, name, status, is_self,"
                     " commission_rate, settlement_cycle, created_at, updated_at)"
                     " VALUES (:id,'M990004','售后测试商户',1,0,:rate,7,:now,:now)"),
                {"id": TEST_MERCHANT, "rate": COMMISSION_RATE, "now": now})
            conn.execute(
                text("INSERT INTO spu (id, spu_no, merchant_id, category_id, brand_id, title,"
                     " subtitle, main_image, status, created_at, updated_at)"
                     " VALUES (:id,'SPU990004',:mid,1,0,'售后测试商品','','',2,:now,:now)"),
                {"id": TEST_SPU, "mid": TEST_MERCHANT, "now": now})
            conn.execute(
                text("INSERT INTO sku (id, sku_no, spu_id, merchant_id, spec, spec_text, price,"
                     " market_price, image, status, created_at, updated_at)"
                     " VALUES (:id,'SKU990004',:spu,:mid,JSON_OBJECT(),'测试规格',:p,:mp,'',1,:now,:now)"),
                {"id": TEST_SKU, "spu": TEST_SPU, "mid": TEST_MERCHANT,
                 "p": PRICE, "mp": PRICE + 2000, "now": now})
            conn.execute(
                text("INSERT INTO sku_stock (sku_id, merchant_id, total, locked, sold,"
                     " warning_qty, updated_at) VALUES (:id,:mid,:total,0,0,0,:now)"),
                {"id": TEST_SKU, "mid": TEST_MERCHANT, "total": TEST_STOCK, "now": now})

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
            conn.execute(text("DELETE r FROM refund r"
                              " WHERE r.sub_order_no IN (SELECT sub_order_no FROM sub_order"
                              "   WHERE merchant_id = :m)"), {"m": TEST_MERCHANT})
            conn.execute(text("DELETE a FROM after_sale a WHERE a.merchant_id = :m"),
                         {"m": TEST_MERCHANT})
            conn.execute(text("DELETE d FROM settlement_detail d"
                              " JOIN sub_order s ON s.sub_order_no = d.sub_order_no"
                              " WHERE s.merchant_id = :m"), {"m": TEST_MERCHANT})
            conn.execute(text("DELETE FROM settlement_bill WHERE merchant_id = :m"),
                         {"m": TEST_MERCHANT})
            conn.execute(text("DELETE FROM order_item WHERE merchant_id = :m"),
                         {"m": TEST_MERCHANT})
            # 同 test_lifecycle：运单不删就会变成占着唯一键的孤儿
            conn.execute(text("DELETE FROM sub_order_shipment WHERE merchant_id = :m"),
                         {"m": TEST_MERCHANT})
            conn.execute(text("DELETE FROM sub_order WHERE merchant_id = :m"),
                         {"m": TEST_MERCHANT})
            conn.execute(text("DELETE po FROM order_receiver r JOIN parent_order po"
                              "  ON po.order_no = r.parent_order_no"
                              " WHERE r.buyer_id >= 881000 AND r.buyer_id < 882000"))
            conn.execute(text("DELETE FROM parent_order WHERE buyer_id >= 881000"
                              " AND buyer_id < 882000"))
            conn.execute(text("DELETE FROM stock_log WHERE sku_id=:s"), {"s": TEST_SKU})
            conn.execute(text("UPDATE sku_stock SET locked=0, sold=0"
                              " WHERE sku_id=:s"), {"s": TEST_SKU})

    def setUp(self) -> None:
        self._clean()
        _repo._blocks.clear()

    # ---------------- 辅助 ----------------
    def _paid(self, buyer_id: int = 881001, qty: int = 1) -> tuple[str, str]:
        order = create_order(
            _repo, buyer_id=buyer_id,
            client_token=f"as-{buyer_id}-{qty}-{datetime.now():%H%M%S%f}",
            lines=[OrderLineInput(sku_id=TEST_SKU, qty=qty)],
            receiver=Receiver(**ADDR),
        )
        pay_order_mock(_repo, order_no=order.order_no, buyer_id=buyer_id)
        return order.order_no, _repo.subs_of_parent(order.order_no)[0]["sub_order_no"]

    def _shipped(self, buyer_id: int = 881001) -> tuple[str, str]:
        from app.repository.merchant_mysql import MerchantRepository

        order_no, sub = self._paid(buyer_id)
        ok, err, _ = MerchantRepository(_engine).ship_sub_order(
            sub_order_no=sub, merchant_id=TEST_MERCHANT,
            from_statuses=[int(SubStatus.PAID), int(SubStatus.MERCHANT_CONFIRMED)],
            express_company="顺丰",
            # 运单号用随机串而不是子单号后 8 位：后缀不含日期，跨天会撞全局
            # 唯一键 uk_tracking(express_company, tracking_no)，见 test_lifecycle 同处说明
            tracking_no="SF" + uuid.uuid4().hex[:12].upper(),
        )
        self.assertTrue(ok, err)
        return order_no, sub

    def _completed(self, buyer_id: int = 881001) -> tuple[str, str]:
        order_no, sub = self._shipped(buyer_id)
        receive_order(_repo, order_no=order_no, buyer_id=buyer_id)
        sweep_complete_orders(_repo, after_sale_days=0)
        return order_no, sub

    def _stock(self) -> tuple[int, int, int]:
        return _repo.get_stock(TEST_SKU)

    def _refund_rows(self, sub: str) -> list[dict]:
        with _engine.connect() as conn:
            return [dict(r) for r in conn.execute(
                text("SELECT refund_no, amount, status FROM refund"
                     " WHERE sub_order_no = :s"), {"s": sub}).mappings().all()]

    def _outbox_types(self, aggregate_id: str) -> list[str]:
        with _engine.connect() as conn:
            return [r[0] for r in conn.execute(
                text("SELECT event_type FROM outbox WHERE aggregate_id = :a"
                     " ORDER BY id"), {"a": aggregate_id}).all()]

    # ---------------- 真库链路 ----------------
    def test_full_return_refund_lands_in_db(self) -> None:
        """退货退款走到底：退款单落库、库存 sold 回补、事件落 outbox。"""
        _, sub = self._completed()
        self.assertEqual(self._stock(), (TEST_STOCK, 0, 1))

        t = apply_after_sale(_repo, buyer_id=881001, sub_order_no=sub, as_type=2)
        no = t["after_sale_no"]
        audit_after_sale(_repo, after_sale_no=no, merchant_id=TEST_MERCHANT, approve=True)
        submit_return(_repo, after_sale_no=no, buyer_id=881001,
                      company="顺丰", return_no="SF9999")
        out = confirm_return(_repo, after_sale_no=no, merchant_id=TEST_MERCHANT,
                             accepted=True)

        self.assertEqual(out["status"], int(AfterSaleStatus.FINISHED))
        rows = self._refund_rows(sub)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["amount"], PRICE)
        self.assertEqual(rows[0]["status"], 1)
        self.assertEqual(self._stock(), (TEST_STOCK, 0, 0))
        self.assertEqual(_repo.get_sub_order(sub)["status"], int(SubStatus.REFUNDED))
        # 库存流水也留了痕：AFTER_SALE_RETURN，delta_sold = -1
        with _engine.connect() as conn:
            log = conn.execute(
                text("SELECT delta_sold FROM stock_log WHERE biz_type='AFTER_SALE_RETURN'"
                     " AND sku_id=:s"), {"s": TEST_SKU}).all()
        self.assertEqual([int(r[0]) for r in log], [-1])
        # 申请/退款两个事件都要落 outbox（下游靠它感知）
        types = self._outbox_types(no)
        self.assertIn("after_sale.applied", types)
        self.assertIn("after_sale.refunded", types)

    def test_duplicate_refund_row_blocked_by_unique_key(self) -> None:
        """同一工单第二次执行退款：撞 uk_after_sale，只会有 1 条退款单。"""
        _, sub = self._paid()
        # 用全额：只有退满才整单回补，这里顺便验证"回补只发生一次、不是 -2"
        t = apply_after_sale(_repo, buyer_id=881001, sub_order_no=sub, amount=PRICE)
        audit_after_sale(_repo, after_sale_no=t["after_sale_no"],
                         merchant_id=TEST_MERCHANT, approve=True)
        res = _repo.execute_refund(
            t["after_sale_no"], refund_no=_repo.next_no("RF"), amount=PRICE,
            final_sub_status=int(SubStatus.REFUNDED),
            merchant_id=TEST_MERCHANT, buyer_id=881001, sub_order_no=sub,
            parent_order_no=_repo.get_sub_order(sub)["parent_order_no"])
        self.assertTrue(res["duplicate"])
        self.assertEqual(len(self._refund_rows(sub)), 1)
        self.assertEqual(self._stock(), (TEST_STOCK, 0, 0))

    def test_partial_refund_reversal_is_prorated(self) -> None:
        """部分退款后跑结算：冲正只抵商家承担部分（2850 而不是 9500）。"""
        _, sub = self._completed()
        # 出账（全额应结 9500）
        today = datetime.now().date()
        first = generate_bills(_repo, period_start=today, period_end=today)
        self.assertGreaterEqual(first["generated"], 1)

        t = apply_after_sale(_repo, buyer_id=881001, sub_order_no=sub, amount=3000)
        audit_after_sale(_repo, after_sale_no=t["after_sale_no"],
                         merchant_id=TEST_MERCHANT, approve=True)
        self.assertEqual(_repo.get_sub_order(sub)["status"],
                         int(SubStatus.PARTIAL_REFUNDED))

        # 再跑一批：只有冲正明细，金额 = 退款额 - 佣金冲回
        second = generate_bills(_repo, period_start=today, period_end=today)
        rev = [i for i in second["bills"] for i in [i]]
        self.assertTrue(rev, "应有账单接收冲正")
        with _engine.connect() as conn:
            d = conn.execute(
                text("SELECT refund_amount, settle_amount FROM settlement_detail"
                     " WHERE sub_order_no = :s AND item_type = 2"),
                {"s": sub}).mappings().first()
        self.assertIsNotNone(d)
        self.assertEqual(int(d["refund_amount"]), 2850)
        self.assertEqual(int(d["settle_amount"]), -2850)

    def test_reject_then_apply_again_same_sub(self) -> None:
        """驳回后同一子单能再次申请 —— 唯一键占位确实释放了。"""
        _, sub = self._completed()
        t1 = apply_after_sale(_repo, buyer_id=881001, sub_order_no=sub, amount=1000)
        audit_after_sale(_repo, after_sale_no=t1["after_sale_no"],
                         merchant_id=TEST_MERCHANT, approve=False,
                         reject_reason="不符合售后条件")
        self.assertEqual(_repo.get_sub_order(sub)["status"], int(SubStatus.COMPLETED))

        t2 = apply_after_sale(_repo, buyer_id=881001, sub_order_no=sub, amount=1000)
        self.assertNotEqual(t1["after_sale_no"], t2["after_sale_no"])

    def test_bill_confirm_and_payout_flow(self) -> None:
        """账单只能 0→1→2；已确认的账单不能再被驳回。"""
        from app.repository.merchant_mysql import MerchantRepository
        from app.services.merchant_service import confirm_bill, reject_bill

        _, sub = self._completed()
        today = datetime.now().date()
        generate_bills(_repo, period_start=today, period_end=today)
        mrepo = MerchantRepository(_engine)
        bill_no = f"SB{today:%Y%m%d}{TEST_MERCHANT}"
        self.assertEqual(mrepo.get_bill(bill_no)["status"], 0)

        b = confirm_bill(mrepo, merchant_id=TEST_MERCHANT, bill_no=bill_no,
                         note="金额核对无误")
        self.assertEqual(b["status"], 1)
        self.assertEqual(b["status_name"], "商家已确认")

        # 已确认 → 不能再驳回
        with self.assertRaises(Conflict):
            reject_bill(mrepo, merchant_id=TEST_MERCHANT, bill_no=bill_no,
                        reason="想反悔")

        # 财务打款：CAS 1→2，回填凭证
        self.assertTrue(mrepo.cas_bill_status(
            bill_no, from_status=1, to_status=2, paid_voucher="T20261212001"))
        paid = mrepo.get_bill(bill_no)
        self.assertEqual(paid["status"], 2)
        self.assertEqual(paid["paid_voucher"], "T20261212001")
        self.assertIsNotNone(paid["paid_at"])

        # 重复打款：CAS 失败，不会覆盖凭证
        self.assertFalse(mrepo.cas_bill_status(
            bill_no, from_status=1, to_status=2, paid_voucher="T-OTHER"))

    def test_other_merchant_cannot_see_bill(self) -> None:
        """跨租户查账单：用 merchant_id 过滤后查不到，越权一律当不存在。"""
        from app.repository.merchant_mysql import MerchantRepository

        _, sub = self._completed()
        today = datetime.now().date()
        generate_bills(_repo, period_start=today, period_end=today)
        bill_no = f"SB{today:%Y%m%d}{TEST_MERCHANT}"
        self.assertIsNone(MerchantRepository(_engine).get_bill(
            bill_no, merchant_id=999999))
