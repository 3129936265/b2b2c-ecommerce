# -*- coding: utf-8 -*-
"""售后退款服务：申请 → 商家审核 → 退货 → 收货 → 退款 → 库存回补。

这是系统里唯一能**把钱退出去**的链路，所以每一步都做了三件事：
状态 CAS、拒绝时的状态回退、以及事件落 outbox。

三个必须写清楚的设计：

1. **申请就把子单推到 REFUNDING**，不是等商家审核。
   否则这段窗口里买家能确认收货、Worker 能把子单转已完成、结算批次会把
   这笔正在退的钱算进商家账单，事后再冲正要多绕一大圈。

2. **驳回/撤销必须回退子单状态**。REFUNDING 是个"死胡同"状态：
   不回退，这笔订单既不能再收货也不能完成，永远卡在那儿。

3. **退款金额按「实付 - 已退」校验，而不是按商品金额**。
   部分退款场景（先退 30 再退 80）只有累计口径能挡住超额退款。

库存回补的规则见 app/domain/after_sale.py 第 4 条：货没出库才回补。
钱的口径：本项目未接真实支付通道，买家侧 account_flow 从来没有入账，
所以退款**不伪造买家资金流水**；商家侧的资金影响只通过结算冲正体现
（settlement_detail item_type=2），避免出现"两套账"。
"""
from __future__ import annotations

from datetime import datetime, timedelta

from app.core.errors import BizError, Conflict, NotFound, ParamError
from app.domain.after_sale import (
    AUTO_APPROVE, AUTO_AUDIT_HOURS, AUTO_AUDIT_MAX_AMOUNT, ESCALATE_MANUAL,
    AfterSaleError, AfterSaleStatus, AfterSaleType,
    check_amount, check_applyable, check_exchange_price, check_type_allowed,
    check_window,
    decide_auto_audit, final_sub_status, merchant_share, plan_items,
    should_restore_stock, status_name,
)
from app.domain.state_machine import SubStatus
from app.repository.base import DuplicateAfterSale, OutboxEvent, SubStatusConflict
from app.services.lifecycle_service import sync_parent_status

__all__ = [
    "DEFAULT_AFTER_SALE_DAYS", "AUDIT_SOURCE_MERCHANT", "AUDIT_SOURCE_AUTO",
    "apply_after_sale", "audit_after_sale", "sweep_auto_audit_after_sales",
    "submit_return", "confirm_return", "ship_exchange", "cancel_after_sale",
    "list_after_sales", "get_after_sale", "get_after_sale_for_merchant",
    "after_sale_to_vo",
]

DEFAULT_AFTER_SALE_DAYS = 7
# 写进 after_sale.audit_source：谁做的决定，事后要能分清
AUDIT_SOURCE_MERCHANT = 1
AUDIT_SOURCE_AUTO = 2


def _fail(exc: AfterSaleError) -> BizError:
    """领域规则异常 -> 业务错误码。规则只管"能不能"，错误码归这一层决定。"""
    return BizError(40010, str(exc))


def _load_for_buyer(repo, after_sale_no: str, buyer_id: int) -> dict:
    t = repo.get_after_sale(after_sale_no)
    if t is None or int(t["buyer_id"]) != int(buyer_id):
        # 越权一律 404，不暴露别人的工单是否存在
        raise NotFound(msg="售后工单不存在")
    return t


def _load_for_merchant(repo, after_sale_no: str, merchant_id: int) -> dict:
    t = repo.get_after_sale(after_sale_no)
    if t is None or int(t["merchant_id"]) != int(merchant_id):
        raise NotFound(msg="售后工单不存在")
    return t


# ---------------------------------------------------------------------------
# 买家：申请
# ---------------------------------------------------------------------------
def apply_after_sale(repo, *, buyer_id: int, sub_order_no: str,
                     as_type: int = int(AfterSaleType.REFUND_ONLY),
                     amount: int | None = None,
                     items: list[dict] | None = None,
                     exchange_sku_id: int | None = None,
                     exchange_qty: int | None = None,
                     reason_code: str = "", reason_text: str = "",
                     description: str = "",
                     after_sale_days: int = DEFAULT_AFTER_SALE_DAYS,
                     now: datetime | None = None) -> dict:
    """发起售后。

    两种退法，二选一：
      - 不传 items：按**金额**退。金额不传 = 全额。适用于"整单不要了"。
      - 传 items=[{sku_id, qty}]：按**件**退，金额由系统按行金额分摊算出来。
        多件订单里只退其中一件必须走这条路，否则系统不知道回补哪几件库存。

    金额口径永远是「实付 - 已退」，件数口径是「下单件数 - 已占用件数」，
    两个口径都要过：只校验金额会出现"退 1 件按 2 件补库存"，
    只校验件数会出现"件数没超但金额退超了"。
    """
    now = now or datetime.now()
    sub = repo.get_sub_order(sub_order_no)
    if sub is None or int(sub["buyer_id"]) != int(buyer_id):
        raise NotFound(msg="订单不存在")

    # 先看有没有进行中的工单：子单此时是 REFUNDING，若先做状态校验，
    # 用户会收到"当前状态不支持售后"这种看不懂的提示，实际原因是已经在退了
    existed, _ = repo.list_after_sales(sub_order_no=sub_order_no, page=1, size=5)
    for t in existed:
        if int(t["status"]) in (int(AfterSaleStatus.PENDING_AUDIT),
                                int(AfterSaleStatus.WAIT_RETURN),
                                int(AfterSaleStatus.WAIT_RECEIVE),
                                int(AfterSaleStatus.REFUNDING)):
            raise Conflict(
                msg=f"该订单已有进行中的售后申请（{t['after_sale_no']}），请勿重复提交")

    try:
        if int(as_type) not in (1, 2, 3):
            raise ParamError(msg="售后类型只能是 1（仅退款）、2（退货退款）或 3（换货）")
        check_applyable(int(sub["status"]))
        check_type_allowed(int(sub["status"]), int(as_type),
                           shipped_at=sub.get("shipped_at"))
        check_window(sub_status=int(sub["status"]),
                     completed_at=sub["completed_at"],
                     after_sale_days=after_sale_days, now=now)

        remaining = check_amount(
            apply_amount=int(amount if amount is not None
                             else sub["pay_amount"] - sub["refunded_amount"]),
            pay_amount=int(sub["pay_amount"]),
            refunded_amount=int(sub["refunded_amount"]),
        )

        plan: list[dict] = []
        if items:
            # 回补与否在申请时就定死，执行阶段不再判断（判两次容易判出不同结果）
            restore = should_restore_stock(as_type=int(as_type),
                                           sub_status_before=int(sub["status"]),
                                           shipped_at=sub.get("shipped_at"))
            plan, plan_total = plan_items(
                lines=sub["items"], requested=items,
                refunded_qty=repo.item_occupied_qty(sub_order_no),
                restock=restore)
            if amount is not None and int(amount) != plan_total:
                raise ParamError(
                    msg=f"指定退款明细后金额由件数自动计算（应为 {plan_total} 分），"
                        f"请勿另传金额")
            if plan_total > remaining:
                raise AfterSaleError(
                    f"按件计算的退款额 {plan_total} 超过可退余额 {remaining}（分）")
            apply_amount = plan_total
            if int(as_type) == int(AfterSaleType.EXCHANGE):
                # 换货只能换同一行商品，且件数必须一一对应：
                # 一次换两个不同 SKU 意味着两张工单、两次出库，分开走更清楚
                if len(plan) != 1:
                    raise AfterSaleError("一次换货只能针对一个商品，多个商品请分开申请")
                if not exchange_sku_id or not exchange_qty:
                    raise ParamError(msg="换货必须指定新商品（exchange_sku_id）与件数")
                if int(exchange_qty) != int(plan[0]["qty"]):
                    raise AfterSaleError(
                        f"换货件数必须与被换件数一致（本次退 {plan[0]['qty']} 件）")
                new_sku = repo.get_sku(int(exchange_sku_id))
                if new_sku is None or int(new_sku.status) != 1:
                    raise AfterSaleError("换货商品不存在或已下架")
                check_exchange_price(old_amount=plan_total,
                                     new_unit_price=int(new_sku.price),
                                     qty=int(exchange_qty))
        else:
            if int(as_type) == int(AfterSaleType.EXCHANGE):
                raise ParamError(msg="换货必须指定要换的商品明细（items）")
            apply_amount = int(amount if amount is not None else remaining)
    except AfterSaleError as exc:
        raise _fail(exc) from exc

    ticket = {
        "after_sale_no": repo.next_no("AS"),
        "sub_order_no": sub_order_no,
        "parent_order_no": sub["parent_order_no"],
        "buyer_id": int(buyer_id),
        "merchant_id": int(sub["merchant_id"]),
        "type": int(as_type),
        "reason_code": reason_code,
        "reason_text": reason_text,
        "description": description,
        "apply_amount": int(apply_amount),
        "status": int(AfterSaleStatus.PENDING_AUDIT),
        "sub_status_before": int(sub["status"]),
        "items": plan,
        "exchange_sku_id": int(exchange_sku_id) if exchange_sku_id else None,
        "exchange_qty": int(exchange_qty or 0),
    }
    try:
        repo.create_after_sale(ticket, now=now)
    except DuplicateAfterSale as exc:
        raise Conflict(msg="该订单已有进行中的售后申请，请勿重复提交") from exc
    except SubStatusConflict as exc:
        # 并发：另一个请求刚把这个子单改掉了（例如恰好支付/收货）
        raise Conflict(msg="订单状态已变化，请刷新后重试") from exc

    sync_parent_status(repo, sub["parent_order_no"])
    out = repo.get_after_sale(ticket["after_sale_no"]) or ticket
    return after_sale_to_vo(out)


# ---------------------------------------------------------------------------
# 商家：审核
# ---------------------------------------------------------------------------
def audit_after_sale(repo, *, after_sale_no: str, merchant_id: int,
                     approve: bool, reject_reason: str = "",
                     audit_source: int = AUDIT_SOURCE_MERCHANT,
                     now: datetime | None = None) -> dict:
    """商家审核。

    - 同意退货退款 → 等买家寄回（WAIT_RETURN），货不回仓不退钱；
    - 同意仅退款   → 直接进 REFUNDING 并立刻执行退款；
    - 驳回         → 子单回退到申请前状态。

    audit_source=2 供超时自动同意复用**同一条路径**：状态 CAS、退款执行、
    库存回补、outbox 一个都不能少。系统同意另写一套 UPDATE 的话，
    迟早出现"自动同意的工单没有退款单"这种查不出来的账。
    """
    now = now or datetime.now()
    t = _load_for_merchant(repo, after_sale_no, merchant_id)
    if int(t["status"]) != int(AfterSaleStatus.PENDING_AUDIT):
        raise Conflict(msg=f"工单当前状态（{status_name(t['status'])}）不能审核")

    if not approve:
        if not reject_reason.strip():
            raise ParamError(msg="驳回必须填写理由，否则买家无法申诉")
        _close_and_revert(repo, t, to_status=int(AfterSaleStatus.REJECTED),
                          remark=f"商家驳回：{reject_reason}",
                          patch={"reject_reason": reject_reason}, now=now)
        return after_sale_to_vo(repo.get_after_sale(after_sale_no) or t)

    # 退货退款(2) 和换货(3) 都要先收货，只有仅退款(1) 直接进退款
    need_return = int(t["type"]) != int(AfterSaleType.REFUND_ONLY)
    to_status = int(AfterSaleStatus.WAIT_RETURN) if need_return \
        else int(AfterSaleStatus.REFUNDING)
    ok = repo.cas_after_sale(
        after_sale_no, from_status=int(AfterSaleStatus.PENDING_AUDIT),
        to_status=to_status,
        patch={"audited_at": now, "audit_source": int(audit_source)},
        close=False, now=now,
    )
    if not ok:
        raise Conflict(msg="工单状态已被改变，请刷新后重试")

    if not need_return:
        _execute_refund(repo, after_sale_no, now=now)
    return after_sale_to_vo(repo.get_after_sale(after_sale_no) or t)


# ---------------------------------------------------------------------------
# 买家：寄回商品
# ---------------------------------------------------------------------------
def submit_return(repo, *, after_sale_no: str, buyer_id: int,
                  company: str, return_no: str,
                  now: datetime | None = None) -> dict:
    now = now or datetime.now()
    t = _load_for_buyer(repo, after_sale_no, buyer_id)
    if int(t["status"]) != int(AfterSaleStatus.WAIT_RETURN):
        raise Conflict(msg=f"工单当前状态（{status_name(t['status'])}）不需要填写退货物流")
    if not company.strip() or not return_no.strip():
        raise ParamError(msg="请填写退货物流公司与单号")

    ok = repo.cas_after_sale(
        after_sale_no, from_status=int(AfterSaleStatus.WAIT_RETURN),
        to_status=int(AfterSaleStatus.WAIT_RECEIVE),
        patch={"return_company": company.strip(), "return_no": return_no.strip(),
               "returned_at": now},
        now=now,
    )
    if not ok:
        raise Conflict(msg="工单状态已被改变，请刷新后重试")
    return after_sale_to_vo(repo.get_after_sale(after_sale_no) or t)


# ---------------------------------------------------------------------------
# 商家：确认收到退货（或拒收）
# ---------------------------------------------------------------------------
def confirm_return(repo, *, after_sale_no: str, merchant_id: int,
                   accepted: bool = True, reject_reason: str = "",
                   now: datetime | None = None) -> dict:
    now = now or datetime.now()
    t = _load_for_merchant(repo, after_sale_no, merchant_id)
    if int(t["status"]) != int(AfterSaleStatus.WAIT_RECEIVE):
        raise Conflict(msg=f"工单当前状态（{status_name(t['status'])}）没有待确认的退货")

    if not accepted:
        if not reject_reason.strip():
            raise ParamError(msg="拒收必须填写理由")
        _close_and_revert(repo, t, to_status=int(AfterSaleStatus.REJECTED),
                          remark=f"商家拒收退货：{reject_reason}",
                          patch={"reject_reason": reject_reason}, now=now)
        return after_sale_to_vo(repo.get_after_sale(after_sale_no) or t)

    if int(t["type"]) == int(AfterSaleType.EXCHANGE):
        return _receive_for_exchange(repo, t, now=now)

    ok = repo.cas_after_sale(
        after_sale_no, from_status=int(AfterSaleStatus.WAIT_RECEIVE),
        to_status=int(AfterSaleStatus.REFUNDING),
        patch={"received_at": now}, now=now,
    )
    if not ok:
        raise Conflict(msg="工单状态已被改变，请刷新后重试")

    _execute_refund(repo, after_sale_no, now=now)
    return after_sale_to_vo(repo.get_after_sale(after_sale_no) or t)


def _receive_for_exchange(repo, t: dict, *, now: datetime) -> dict:
    """换货：商家收到旧件 → 旧件回仓（sold 减回去）→ 等发新件。

    旧件回仓必须在这一步做，不能等到发新件时一起做：
    中间可能隔几天（等新货到），这几天库存显示少了这几件是**对的**，
    因为货确实在商家手上而不是货架上。
    """
    after_sale_no = t["after_sale_no"]
    ok = repo.cas_after_sale(
        after_sale_no, from_status=int(AfterSaleStatus.WAIT_RECEIVE),
        to_status=int(AfterSaleStatus.WAIT_SHIP_EXCHANGE),
        patch={"received_at": now}, now=now,
    )
    if not ok:
        raise Conflict(msg="工单状态已被改变，请刷新后重试")

    # 回补件数以工单明细为准（按件退时只退其中几件）
    for it in t.get("items") or []:
        qty = int(it.get("qty", 0))
        if qty > 0:
            repo.restore_stock(int(it["sku_id"]), qty, after_sale_no)
    return after_sale_to_vo(repo.get_after_sale(after_sale_no) or t)


def ship_exchange(repo, *, after_sale_no: str, merchant_id: int,
                  express_company: str, tracking_no: str,
                  now: datetime | None = None) -> dict:
    """商家发出换货新件：扣新 SKU 库存 → 工单完成 → 子单回到申请前状态。

    钱一分不动：换货是等价交换，apply_amount 只作记录，永远不落退款单。
    """
    now = now or datetime.now()
    t = _load_for_merchant(repo, after_sale_no, merchant_id)
    if int(t["type"]) != int(AfterSaleType.EXCHANGE):
        raise Conflict(msg="该工单不是换货单，无需发出换货")
    if int(t["status"]) != int(AfterSaleStatus.WAIT_SHIP_EXCHANGE):
        raise Conflict(msg=f"工单当前状态（{status_name(t['status'])}）不能发货")
    if not express_company.strip() or not tracking_no.strip():
        raise ParamError(msg="请填写换货物流公司与单号")

    res = repo.execute_exchange(
        after_sale_no,
        exchange_sku_id=int(t["exchange_sku_id"]),
        exchange_qty=int(t["exchange_qty"]),
        express_company=express_company.strip(), tracking_no=tracking_no.strip(),
        merchant_id=int(t["merchant_id"]), buyer_id=int(t["buyer_id"]),
        sub_order_no=t["sub_order_no"], parent_order_no=t["parent_order_no"],
        sub_status_to=int(t["sub_status_before"]), now=now,
    )
    if not res.get("ok"):
        if res.get("reason") == "NO_STOCK":
            raise Conflict(msg="换货商品库存不足，请补货后再发货")
        raise Conflict(msg=f"换货发货失败：{res.get('reason')}")

    sync_parent_status(repo, t["parent_order_no"])
    return after_sale_to_vo(repo.get_after_sale(after_sale_no) or t)


# ---------------------------------------------------------------------------
# 内部：商家审核超时 -> 系统代替商家同意
# ---------------------------------------------------------------------------
def sweep_auto_audit_after_sales(repo, *, audit_hours: int = AUTO_AUDIT_HOURS,
                                 max_amount: int = AUTO_AUDIT_MAX_AMOUNT,
                                 limit: int = 200,
                                 now: datetime | None = None) -> dict:
    """扫一轮"商家审核超时"的工单并自动同意。

    为什么不是简单地把 status 从 10 改成 20/40：自动同意必须和商家人工同意
    产生**完全相同**的业务结果（退款单、子单终态、库存回补、outbox 事件），
    所以这里直接调用 audit_after_sale，只是把 audit_source 标成 2。
    任何"为了省事直接 UPDATE 状态"的写法，最后都会漏掉退款执行。

    两级策略（见 decide_auto_audit）：
      - 退货退款：超时即同意（同意不动钱，后面还有商家收货这道闸）；
      - 仅退款：金额超过 max_amount 转人工，不自动出账。

    单条失败只跳过，不中断整批——一条卡住不能把后面几十条一起冻住。
    """
    now = now or datetime.now()
    cutoff = now - timedelta(hours=audit_hours)
    candidates = repo.expired_pending_after_sales(cutoff, limit=limit)

    approved: list[str] = []
    escalated: list[str] = []
    skipped: list[str] = []
    refunded: list[str] = []

    for row in candidates:
        decision = decide_auto_audit(
            as_type=int(row["type"]), apply_amount=int(row["apply_amount"]),
            applied_at=row["applied_at"], now=now,
            audit_hours=audit_hours, max_amount=max_amount,
        )
        if decision == ESCALATE_MANUAL:
            escalated.append(row["after_sale_no"])
            continue
        if decision != AUTO_APPROVE:
            continue

        try:
            vo = audit_after_sale(repo, after_sale_no=row["after_sale_no"],
                                  merchant_id=int(row["merchant_id"]),
                                  approve=True, audit_source=AUDIT_SOURCE_AUTO,
                                  now=now)
        except BizError:
            # 商家刚好在这几秒里自己审了（或买家撤销了）→ 正常跳过
            skipped.append(row["after_sale_no"])
            continue

        approved.append(row["after_sale_no"])
        if vo.get("refund_no"):
            refunded.append(vo["refund_no"])
        # 事件单独记一条：下游客服/商家后台要能一眼看出"这单不是我审的"
        repo.add_outbox(OutboxEvent(
            event_type="after_sale.auto_approved",
            aggregate_id=row["after_sale_no"],
            payload={"after_sale_no": row["after_sale_no"],
                     "sub_order_no": vo.get("sub_order_no"),
                     "merchant_id": int(row["merchant_id"]),
                     "type": int(row["type"]),
                     "apply_amount": int(row["apply_amount"]),
                     "status": vo.get("status"),
                     "audit_hours": int(audit_hours),
                     "approved_at": now.isoformat(timespec="seconds")},
        ))

    return {
        "scanned": len(candidates),
        "approved": len(approved),
        "skipped": len(skipped),
        "escalated": len(escalated),
        "approved_after_sales": approved,
        "refund_nos": refunded,
        "escalated_after_sales": escalated,
        "skipped_after_sales": skipped,
        "audit_hours": audit_hours,
        "max_amount": max_amount,
    }


# ---------------------------------------------------------------------------
# 买家：撤销
# ---------------------------------------------------------------------------
def cancel_after_sale(repo, *, after_sale_no: str, buyer_id: int,
                      now: datetime | None = None) -> dict:
    """买家撤销申请。只允许在钱动之前撤 —— REFUNDING 之后撤回就是骗退款。"""
    now = now or datetime.now()
    t = _load_for_buyer(repo, after_sale_no, buyer_id)
    status = int(t["status"])
    if status not in (int(AfterSaleStatus.PENDING_AUDIT),
                      int(AfterSaleStatus.WAIT_RETURN),
                      int(AfterSaleStatus.WAIT_RECEIVE)):
        raise Conflict(msg=f"工单当前状态（{status_name(status)}）不能撤销")

    _close_and_revert(repo, t, to_status=int(AfterSaleStatus.CANCELLED),
                      remark="买家撤销售后申请", patch=None, now=now)
    return after_sale_to_vo(repo.get_after_sale(after_sale_no) or t)


# ---------------------------------------------------------------------------
# 内部：退款执行 + 库存回补 + 父单聚合
# ---------------------------------------------------------------------------
def _close_and_revert(repo, t: dict, *, to_status: int, remark: str,
                      patch: dict | None, now: datetime) -> None:
    """关闭工单（释放占位）并把子单回退到申请前的状态。

    顺序不能反：先关工单再回退子单。反过来的话，如果关工单失败，
    子单已经回退、占位还占着，买家既申请不了新的售后也走不了正常流程。
    """
    if not repo.cas_after_sale(t["after_sale_no"], from_status=int(t["status"]),
                               to_status=to_status, patch=patch, close=True, now=now):
        raise Conflict(msg="工单状态已被改变，请刷新后重试")
    repo.revert_sub_status(
        t["sub_order_no"], from_status=int(SubStatus.REFUNDING),
        to_status=int(t["sub_status_before"]),
        remark=remark, operator_id=int(t["buyer_id"]), now=now,
    )


def _execute_refund(repo, after_sale_no: str, *, now: datetime) -> dict:
    """真正执行退款：落退款单 + 子单落最终状态 + 库存回补。

    任何一步失败都在这里暴露成 5xx：退款是资金动作，静默吞掉比报错可怕得多。
    重复执行由 refund 的 uk_after_sale 挡住，返回 duplicate=True 视为成功。
    """
    t = repo.get_after_sale(after_sale_no)
    if t is None:
        raise NotFound(msg="售后工单不存在")
    if int(t["type"]) == int(AfterSaleType.EXCHANGE):
        # 换货不走退款。真走到这里说明调用方搞错了路径，宁可报错也不能退钱：
        # 退了钱又发了新货，等于白送一件
        raise Conflict(msg="换货工单不能执行退款")

    sub = repo.get_sub_order(t["sub_order_no"])
    if sub is None:
        raise NotFound(msg="订单不存在")

    amount = int(t["apply_amount"])
    refunded_total = int(sub["refunded_amount"]) + amount
    final_status = final_sub_status(pay_amount=int(sub["pay_amount"]),
                                    refunded_total=refunded_total)

    res = repo.execute_refund(
        after_sale_no, refund_no=repo.next_no("RF"), amount=amount,
        final_sub_status=final_status,
        merchant_id=int(t["merchant_id"]), buyer_id=int(t["buyer_id"]),
        sub_order_no=t["sub_order_no"], parent_order_no=t["parent_order_no"],
        now=now,
    )
    if not res.get("ok"):
        raise Conflict(msg=f"退款未能执行：{res.get('reason')}")

    if not res.get("duplicate") and \
            should_restore_stock(as_type=int(t["type"]),
                                 sub_status_before=int(t["sub_status_before"]),
                                 shipped_at=sub.get("shipped_at")):
        # 库存在支付时已经 locked->sold，退货回补只把 sold 减回去。
        # 业务号用退款单号：同一子单多次部分退款能分别记流水，不会被幂等键吃掉
        biz_no = res.get("refund_no") or after_sale_no
        t_items = t.get("items") or []
        if t_items:
            # 按件退：只补这次退回来的那几件。整单全补会让"退 1 件补 3 件"
            # 变成虚增库存，下次真卖出去就超卖。
            for it in t_items:
                qty = int(it.get("restock_qty", 0))
                if qty > 0:
                    repo.restore_stock(int(it["sku_id"]), qty, biz_no)
        else:
            # 按金额退（未指定明细）：只有退满全额才整单回补。
            # 部分金额退时不知道退了哪几件，整单补进去等于凭空造库存。
            full = amount >= int(sub["pay_amount"]) - int(sub["refunded_amount"])
            if full:
                for item in sub["items"]:
                    repo.restore_stock(int(item["sku_id"]), int(item["qty"]), biz_no)

    sync_parent_status(repo, t["parent_order_no"])
    return res


# ---------------------------------------------------------------------------
# 查询
# ---------------------------------------------------------------------------
def list_after_sales(repo, *, buyer_id: int | None = None,
                     merchant_id: int | None = None, status: int | None = None,
                     page: int = 1, size: int = 20) -> dict:
    rows, total = repo.list_after_sales(
        buyer_id=buyer_id, merchant_id=merchant_id, status=status,
        page=page, size=size)
    return {"list": [after_sale_to_vo(r) for r in rows], "total": total,
            "page": page, "size": size}


def get_after_sale(repo, *, after_sale_no: str, buyer_id: int) -> dict:
    """买家查工单详情。越权一律 404，不暴露工单是否存在。"""
    return after_sale_to_vo(_load_for_buyer(repo, after_sale_no, buyer_id))


def get_after_sale_for_merchant(repo, *, after_sale_no: str,
                                merchant_id: int) -> dict:
    """商家查工单详情。跨租户一律 404。"""
    return after_sale_to_vo(_load_for_merchant(repo, after_sale_no, merchant_id))


def after_sale_to_vo(t: dict) -> dict:
    """下单/工单 -> 前端 VO。金额单位仍是分，前端负责展示成元。"""
    status = int(t["status"])
    items = [{
        "sku_id": int(it["sku_id"]), "sku_no": it.get("sku_no", ""),
        "title": it.get("title", ""), "spec_text": it.get("spec_text", ""),
        "qty": int(it["qty"]), "refund_amount": int(it["refund_amount"]),
    } for it in (t.get("items") or [])]
    return {
        "after_sale_no": t["after_sale_no"],
        "sub_order_no": t["sub_order_no"],
        "parent_order_no": t["parent_order_no"],
        "merchant_id": int(t["merchant_id"]),
        "type": int(t["type"]),
        "type_name": {1: "REFUND_ONLY", 2: "RETURN_GOODS",
                      3: "EXCHANGE"}.get(int(t["type"]), "UNKNOWN"),
        "apply_amount": int(t["apply_amount"]),
        "refund_amount": int(t.get("refund_amount") or 0),
        # 空 = 按金额退的整单申请；非空 = 按件退，退款额就是各行之和
        "items": items,
        "item_qty": sum(it["qty"] for it in items),
        "status": status,
        "status_name": status_name(status),
        "reason_code": t.get("reason_code", ""),
        "reason_text": t.get("reason_text", ""),
        "description": t.get("description", ""),
        "reject_reason": t.get("reject_reason", ""),
        "return_company": t.get("return_company", ""),
        "return_no": t.get("return_no", ""),
        "refund_no": t.get("refund_no"),
        "exchange_sku_id": t.get("exchange_sku_id"),
        "exchange_qty": int(t.get("exchange_qty") or 0),
        "exchange_shipped_at": t.get("exchange_shipped_at"),
        "exchange_express_company": t.get("exchange_express_company", ""),
        "exchange_tracking_no": t.get("exchange_tracking_no", ""),
        "applied_at": t["applied_at"],
        # 1=商家人工同意 2=系统超时自动同意。商家后台要能区分，
        # 否则自动退的钱会被当成"我没审过的单自己退了"的客诉
        "audit_source": int(t.get("audit_source") or AUDIT_SOURCE_MERCHANT),
        "auto_audited": int(t.get("audit_source") or AUDIT_SOURCE_MERCHANT)
        == AUDIT_SOURCE_AUTO,
        "finished_at": t.get("finished_at"),
        # 前端据此决定"还不显示撤销按钮"
        "cancellable": status in (int(AfterSaleStatus.PENDING_AUDIT),
                                  int(AfterSaleStatus.WAIT_RETURN),
                                  int(AfterSaleStatus.WAIT_RECEIVE)),
    }


def refund_share_of(repo, sub_order_no: str, amount: int) -> dict:
    """给结算/对账用的口径：一笔退款里商家承担多少、平台让利多少。"""
    sub = repo.get_sub_order(sub_order_no)
    if sub is None:
        raise NotFound(msg="订单不存在")
    m = merchant_share(refund_amount=int(amount),
                       pay_amount=int(sub["pay_amount"]),
                       commission_amount=int(sub["commission_amount"]))
    return {"refund_amount": int(amount), "merchant_share": m,
            "platform_share": int(amount) - m}
