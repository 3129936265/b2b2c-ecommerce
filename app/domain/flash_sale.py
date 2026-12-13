# -*- coding: utf-8 -*-
"""秒杀领域规则（纯逻辑，不 import redis / sqlalchemy / fastapi）。

这一层只回答三个问题：
  1. 现在这一刻，这个活动能不能买？
  2. 这个活动价合不合法？
  3. 这个买家还能买几件？

它不关心库存从哪读、名额怎么扣——那是闸门（flash_gate）和仓储的事。
把这几个判定抽出来，是为了能在没有 Redis、没有 MySQL 的环境里把
"活动价高于原价""开始前 1 毫秒下单""限购边界"这些规则全测一遍。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import IntEnum

__all__ = [
    "FlashStatus", "FlashError", "FlashNotStarted", "FlashEnded",
    "FlashCancelled", "FlashPriceInvalid", "FlashLimitExceeded",
    "FlashActivity", "FlashSku", "effective_status", "ensure_open",
    "ensure_price_guard", "ensure_qty_allowed", "remaining_purchase",
    "activity_to_vo", "flash_sku_to_vo",
]


class FlashStatus(IntEnum):
    DRAFT = 0
    PENDING = 1        # 待开始
    RUNNING = 2
    ENDED = 3
    CANCELLED = 4


class FlashError(Exception):
    """秒杀业务失败。服务层负责映射成带错误码的 BizError。"""


class FlashNotStarted(FlashError):
    pass


class FlashEnded(FlashError):
    pass


class FlashCancelled(FlashError):
    pass


class FlashPriceInvalid(FlashError):
    """活动价配置错误（>原价/为负）。这是运营数据问题，不是用户输入问题。"""


class FlashLimitExceeded(FlashError):
    def __init__(self, limit: int, already: int, requested: int):
        self.limit = limit
        self.already = already
        self.requested = requested
        super().__init__(
            f"超过限购：每人限 {limit} 件，已占用 {already} 件，本次 {requested} 件"
        )


@dataclass(frozen=True)
class FlashActivity:
    activity_id: int
    activity_no: str
    name: str
    start_at: datetime
    end_at: datetime
    status: int = int(FlashStatus.PENDING)
    per_user_limit: int = 1
    rate_per_sec: int = 5
    burst: int = 5
    merchant_id: int = 0


@dataclass(frozen=True)
class FlashSku:
    activity_id: int
    sku_id: int
    flash_price: int
    quota: int
    per_user_limit: int = 0     # 0 = 继承活动默认值

    def limit(self, activity: FlashActivity) -> int:
        return self.per_user_limit or activity.per_user_limit


def effective_status(activity: FlashActivity, now: datetime) -> FlashStatus:
    """时间驱动的真实状态。

    数据库里的 status 只是运营的意图（草稿/取消），"进行中"必须由时间推导：
    靠定时任务把 1 改成 2、3 的写法，任务挂一次活动就永远进行中。
    """
    declared = FlashStatus(activity.status)
    if declared in (FlashStatus.DRAFT, FlashStatus.CANCELLED, FlashStatus.ENDED):
        return declared
    if now < activity.start_at:
        return FlashStatus.PENDING
    if now >= activity.end_at:
        return FlashStatus.ENDED
    return FlashStatus.RUNNING


def ensure_open(activity: FlashActivity, now: datetime) -> FlashStatus:
    st = effective_status(activity, now)
    if st is FlashStatus.RUNNING:
        return st
    if st is FlashStatus.PENDING:
        raise FlashNotStarted(
            f"活动未开始，{activity.start_at.isoformat(timespec='seconds')} 开抢")
    if st is FlashStatus.CANCELLED:
        raise FlashCancelled("活动已取消")
    if st is FlashStatus.DRAFT:
        raise FlashCancelled("活动未发布")
    raise FlashEnded("活动已结束")


def ensure_price_guard(flash_price: int, sku_price: int) -> None:
    """秒杀价必须 <= 原价。

    这不是"防用户"，是防运营配置错误：把 999 写成 99900 分（999 元）卖一台手机，
    上线十分钟就能把仓亏空。历史代码里这类错误一点不少见，所以在入口就炸。
    """
    if flash_price < 0:
        raise FlashPriceInvalid(f"活动价不能为负：{flash_price}")
    if sku_price >= 0 and flash_price > sku_price:
        raise FlashPriceInvalid(
            f"活动价 {flash_price} 分高于原价 {sku_price} 分，配置错误")


def remaining_purchase(limit: int, already: int) -> int:
    """该买家还剩几件可买。already 可能大于 limit（活动中途改了限购规则），不返回负数。"""
    return max(0, limit - already)


def ensure_qty_allowed(qty: int, limit: int, already: int) -> None:
    if qty <= 0:
        raise FlashLimitExceeded(limit, already, qty)
    if already + qty > limit:
        raise FlashLimitExceeded(limit, already, qty)


def activity_to_vo(activity: FlashActivity, *, now: datetime,
                   stocks: list[dict] | None = None,
                   redis_ok: bool = True) -> dict:
    st = effective_status(activity, now)
    return {
        "activity_id": activity.activity_id,
        "activity_no": activity.activity_no,
        "name": activity.name,
        "status": int(st),
        "status_name": st.name,
        "start_at": activity.start_at.isoformat(timespec="seconds"),
        "end_at": activity.end_at.isoformat(timespec="seconds"),
        # 前端倒计时直接用这两个字段算，不要用本地时钟减服务端时间（手机时间不可信）
        "seconds_to_start": max(0, int((activity.start_at - now).total_seconds())),
        "seconds_to_end": max(0, int((activity.end_at - now).total_seconds())),
        "per_user_limit": activity.per_user_limit,
        "rate_per_sec": activity.rate_per_sec,
        "merchant_id": activity.merchant_id,
        "skus": stocks or [],
        "gateway": "redis" if redis_ok else "db-fallback",
    }


def flash_sku_to_vo(fs: FlashSku, activity: FlashActivity, *, remaining: int | None,
                    sku_price: int) -> dict:
    return {
        "sku_id": fs.sku_id,
        "flash_price": fs.flash_price,
        "origin_price": sku_price,
        "quota": fs.quota,
        # remaining=None 表示 Redis 不可用/未预热，调用方应回退到 DB 库存
        "remaining": remaining,
        "per_user_limit": fs.limit(activity),
        "discount_rate": round(fs.flash_price / sku_price, 2) if sku_price else 0,
    }
