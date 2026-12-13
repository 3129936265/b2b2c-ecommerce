# -*- coding: utf-8 -*-
"""Outbox 投递服务。

要解决的问题：业务写库成功后，"发消息"这一步不能保证成功（MQ 挂了、网络抖）。
所以业务只往本地 outbox 表插一行，由 Worker 去投递——**业务事务与消息投递解耦**。

投递语义是"至少一次"，不是"恰好一次"：
  认领(claim) → 投递(send) → 标记已投(mark_delivered)
如果进程在第 2、3 步之间崩溃，租约到期后这条会被重新认领并**再投一次**。
所以消费端必须用 message_id + consumed_message 做幂等（Redis 里用 SETNX）。

不做"恰好一次"的原因：跨系统的恰好一次需要两阶段提交或消费端反查，
成本远高于"重复投递 + 消费端幂等"，而后者能覆盖 99% 的真实故障。
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Callable

from app.repository.base import OutboxEvent

__all__ = ["relay_once", "DEFAULT_MAX_RETRY"]

DEFAULT_MAX_RETRY = 5
# 重试用尽后推到一个极远的未来，等价于死信（不值得为它加一列状态）
_DEAD_LETTER_DAYS = 3650


def _backoff_seconds(retry_count: int) -> int:
    """指数退避，封顶 10 分钟：1s, 2s, 4s, 8s … 600s。"""
    return min(2 ** max(retry_count - 1, 0), 600)


def relay_once(
    repo,
    handler: Callable[[OutboxEvent], None],
    *,
    limit: int = 100,
    max_retry: int = DEFAULT_MAX_RETRY,
    consumer: str = "outbox-relay",
    now: datetime | None = None,
) -> dict:
    """认领一批事件并投递，返回本轮的统计。不抛异常——单个事件失败不影响整批。"""
    now = now or datetime.now()
    claimed = repo.claim_outbox(limit)
    stats = {"claimed": len(claimed), "delivered": 0, "failed": 0,
             "duplicate": 0, "dead": 0}

    for event in claimed:
        try:
            # 消费幂等：重复投递（崩溃后重投）在这里被挡住。
            # ★ 这一步也必须在 try 内：它要写 consumed_message 表，
            #   数据库抖动时会抛。原来它写在 try 外，一抛就把整批"已认领"
            #   的事件留在 status=3，而这批事件既没投递、也没记失败——
            #   修好租约回收之前，它们就是永久黑洞。
            if not repo.record_consumed(event.message_id, consumer):
                repo.mark_outbox_delivered(event.event_id)
                stats["duplicate"] += 1
                continue

            handler(event)
        except Exception as exc:      # noqa: BLE001 —— 任何异常都退避重试，不能炸掉整批
            retry = event.retry_count + 1
            if retry >= max_retry:
                repo.mark_outbox_failed(
                    event.event_id, retry,
                    now + timedelta(days=_DEAD_LETTER_DAYS),
                )
                stats["dead"] += 1
            else:
                repo.mark_outbox_failed(
                    event.event_id, retry,
                    now + timedelta(seconds=_backoff_seconds(retry)),
                )
                stats["failed"] += 1
            stats.setdefault("last_error", str(exc)[:200])
            continue

        repo.mark_outbox_delivered(event.event_id)
        stats["delivered"] += 1

    return stats
