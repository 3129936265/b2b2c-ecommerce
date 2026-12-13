# -*- coding: utf-8 -*-
"""履约后半程：买家确认收货 → 售后期届满自动完成。

为什么这两步必须分开、且都必须有：
  - 确认收货是**买家行为**，由父单/子单 CAS 驱动，收一次就算数（幂等）。
  - 完成是**时间行为**，售后期（默认 7 天）内还能发起退款；
    提前把子单置成已完成，等于把退款窗口砍掉，售后工单会全线打到人工。
  - 结算只认 COMPLETED(60) + completed_at，所以"完成"这一步不是装饰，
    它直接决定商家什么时候能拿到钱（见 settlement_service）。

子单是履约粒度：一个父单可能分属多个商家、各自发货、各自确认收货。
父单状态只是聚合视图，任何时候都不允许用父单状态反推子单。
"""
from __future__ import annotations

from datetime import datetime, timedelta

from app.core.errors import Conflict, NotFound
from app.repository.base import OutboxEvent
from app.domain.state_machine import (
    ParentStatus, SubStatus, aggregate_parent_status, require_transit,
)

__all__ = [
    "RECEIVABLE_FROM", "receive_order", "sweep_complete_orders",
    "sync_parent_status",
]

# 可确认收货的子单状态：只认"已发货"。已收货再点一次是无害幂等（不算错误），
# 但待支付/已取消/退款中的单据一律不许被确认收货。
RECEIVABLE_FROM = (int(SubStatus.SHIPPED),)
ALREADY_RECEIVED = (int(SubStatus.RECEIVED), int(SubStatus.COMPLETED))


def receive_order(repo, *, order_no: str, buyer_id: int,
                  now: datetime | None = None) -> dict:
    """买家确认收货（父单级入口，子单级生效）。"""
    order = repo.get_order(order_no)
    if order is None:
        raise NotFound(msg="订单不存在")
    if order.buyer_id != buyer_id:
        # 越权一律 404：不暴露别人的订单是否存在
        raise NotFound(msg="订单不存在")

    now = now or datetime.now()
    subs = repo.subs_of_parent(order_no)
    if not subs:
        raise NotFound(msg="订单不存在")

    received = repo.receive_sub_orders(
        order_no, buyer_id=buyer_id, from_statuses=list(RECEIVABLE_FROM), now=now,
    )
    already = [s["sub_order_no"] for s in subs
               if s["status"] in ALREADY_RECEIVED and s["sub_order_no"] not in received]

    if not received and not already:
        # 一个都收不了：要么还没发货，要么整单已取消/退款——都必须是 409
        raise Conflict(msg="订单当前状态不能确认收货，请确认商家是否已发货")

    # 收货通知走 Outbox：物流签收后要给商家/客服系统推消息，
    # 不能在这里同步调下游（下游挂掉不能把买家的收货动作变成 500）
    for sub_no in received:
        repo.add_outbox(OutboxEvent(
            event_type="sub_order.received",
            aggregate_id=sub_no,
            payload={"sub_order_no": sub_no, "order_no": order_no,
                     "buyer_id": buyer_id,
                     "received_at": now.isoformat(timespec="seconds")},
        ))

    parent_status = sync_parent_status(repo, order_no) if received else None
    return {
        "order_no": order_no,
        "received_sub_orders": received,
        "already_received": already,
        "parent_status": parent_status,
        # 幂等语义：重复点确认收货不报错，返回 received 为空 + 已收货清单
        "idempotent": not received,
    }


def sync_parent_status(repo, parent_order_no: str) -> int | None:
    """子单状态变了就重算父单，最多重试 3 次（并发下 CAS 会失败）。"""
    for _ in range(3):
        cur = repo.get_parent_status(parent_order_no)
        subs = repo.subs_of_parent(parent_order_no)
        if cur is None or not subs:
            return None
        target = int(aggregate_parent_status([s["status"] for s in subs]))
        if target == cur:
            return cur
        try:
            require_transit("parent", cur, target)
        except Exception:      # noqa: BLE001
            # 聚合出来的目标状态在转移表里非法（例如退款回滚把父单拉回已支付），
            # 宁可停在原状态也不能硬写——状态机的合法性优先于"看起来同步"
            return cur
        if repo.cas_parent_status(parent_order_no, cur, target):
            return target
    return repo.get_parent_status(parent_order_no)


def sweep_complete_orders(repo, *, after_sale_days: int = 7,
                          now: datetime | None = None, limit: int = 200,
                          on_completed=None) -> dict:
    """售后期届满的子单批量转已完成。可反复执行（CAS 保证只成功一次）。

    after_sale_days=0 表示收到即完成，只用于演示/测试；
    生产必须是正数，否则退款窗口等于没有。
    """
    if after_sale_days < 0:
        raise ValueError("售后期天数不能为负")
    now = now or datetime.now()
    cutoff = now - timedelta(days=after_sale_days)
    subs = repo.expired_received_subs(cutoff, limit=limit)

    completed: list[str] = []
    skipped: list[str] = []
    parents: set[str] = set()
    for row in subs:
        sub_no = row["sub_order_no"]
        if repo.complete_sub_order(sub_no, from_statuses=[int(SubStatus.RECEIVED)],
                                   now=now):
            completed.append(sub_no)
            parents.add(row["parent_order_no"])
            repo.add_outbox(OutboxEvent(
                event_type="sub_order.completed",
                aggregate_id=sub_no,
                payload={"sub_order_no": sub_no,
                         "parent_order_no": row["parent_order_no"],
                         "completed_at": now.isoformat(timespec="seconds")},
            ))
            if on_completed is not None:
                on_completed(sub_no)
        else:
            # CAS 失败：另一个 Worker 刚处理过，或买家已发起退款
            skipped.append(sub_no)

    for parent in parents:
        if not parent:
            continue
        sync_parent_status(repo, parent)

    return {
        "scanned": len(subs),
        "completed": len(completed),
        "skipped": len(skipped),
        "completed_sub_orders": completed,
        "skipped_sub_orders": skipped,
        "affected_parents": sorted(parents),
        "after_sale_days": after_sale_days,
        "cutoff": cutoff,
    }
