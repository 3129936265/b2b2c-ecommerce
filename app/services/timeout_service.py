# -*- coding: utf-8 -*-
"""超时关单。

为什么必须有：下单即锁库存，而支付是异步的。如果没有超时关单，
一个"下了单再也没回来"的用户会把他锁的库存永久占住，热销 SKU 会被幽灵订单拖死。
这不是体验问题，是库存正确性问题。

实现要点：
  1. 扫描只认 `status=PENDING_PAY AND expire_at <= now`，走 idx_status_expire；
  2. **取消动作完全复用 cancel_order**（状态机校验 + 父单 CAS + 释放预扣 + 写 outbox），
     不在这里另写一套 UPDATE 库存的 SQL——两套逻辑迟早会不一致；
  3. 并发/重复扫描是安全的：CAS 只有一个成功，重复释放由 release_stock 保证幂等；
  4. 已经支付或已取消的订单只会被"跳过"，绝不会被误关（CAS 条件里带着 from_status）。
"""
from __future__ import annotations

from datetime import datetime

from app.core.errors import BizError
from app.domain.state_machine import ParentStatus
from app.services.order_service import cancel_order

__all__ = ["sweep_expired_orders", "TIMEOUT_CANCEL_REASON"]

TIMEOUT_CANCEL_REASON = "支付超时自动关闭"


def sweep_expired_orders(repo, *, limit: int = 100, now: datetime | None = None,
                         reason: str = TIMEOUT_CANCEL_REASON,
                         on_cancelled=None) -> dict:
    """扫一轮超时订单并关闭，返回统计。

    单笔失败（比如刚好被用户支付成功）只跳过不中断整批——
    扫描器被一条"抢跑"的订单打断，剩下 99 条就会一直挂着。

    on_cancelled(order_no)：取消成功后的回调，用于把秒杀名额还回去。
    它抛异常不能影响扫描结果（补偿动作，失败交给对账）。
    """
    now = now or datetime.now()
    order_nos = repo.expired_order_nos(limit, now=now)
    stats = {"scanned": len(order_nos), "cancelled": 0, "skipped": 0,
             "skipped_orders": [], "cancelled_orders": []}

    for order_no in order_nos:
        try:
            cancel_order(repo, order_no=order_no, reason=reason,
                         # 关键："此刻仍待支付"才关。扫描结果可能已经过期
                         # （用户在这几秒里付款成功），这层条件把"状态已变"
                         # 变成一次 skipped，而不是一次错误。
                         # 注意：它不是唯一防线——状态机和 cancel_order
                         # 都禁止了 PAID→CANCELLED，这里只是让扫描器知道该跳过。
                         expect_status=int(ParentStatus.PENDING_PAY))
        except BizError:
            # 状态已变（用户刚支付/刚手动取消）→ 正常跳过，不是错误
            stats["skipped"] += 1
            stats["skipped_orders"].append(order_no)
            continue
        stats["cancelled"] += 1
        stats["cancelled_orders"].append(order_no)
        if on_cancelled is not None:
            try:
                on_cancelled(order_no)
            except Exception:      # noqa: BLE001
                pass

    return stats
