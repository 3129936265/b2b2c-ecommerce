# -*- coding: utf-8 -*-
"""订单状态机。

三套状态机必须分开：父订单（用户视角）、子订单（商家视角）、支付单（资金视角）。
父子状态不能互相推导，只能各自流转 + 聚合。把三者合成一个字段是退款/拆单场景全乱套的根因。

状态更新在数据层必须用 CAS：`UPDATE ... WHERE status = :from_status`，
影响行数为 0 即并发冲突。本模块只负责"流转是否合法"的判定。
"""
from __future__ import annotations

from enum import IntEnum

__all__ = [
    "ParentStatus", "SubStatus", "PayStatus",
    "PARENT_STATUS_CN", "SUB_STATUS_CN",
    "InvalidTransition", "can_transit", "require_transit",
    "next_statuses", "aggregate_parent_status", "is_final",
]


# 状态码 -> 中文名。放在领域层，接口层和仓储层共用一份：
# 早先各写一份，列表显示"已完成"、详情显示"COMPLETED"，同一个状态两种写法。
PARENT_STATUS_CN: dict[int, str] = {
    10: "待支付", 20: "已支付", 30: "部分发货", 40: "已发货",
    50: "已完成", 60: "已取消", 70: "退款中", 80: "已退款", 90: "部分退款",
}

SUB_STATUS_CN: dict[int, str] = {
    10: "待支付", 20: "已支付", 30: "商家已接单", 40: "已发货",
    50: "已收货", 60: "已完成", 70: "已取消", 80: "退款中",
    90: "已退款", 100: "部分退款",
}


class InvalidTransition(Exception):
    """非法状态流转。生产环境应映射为 40902 业务错误码。"""


# --------------------------------------------------------------------------
# 父订单状态（用户视角：我这笔钱付了没、货到没）
# --------------------------------------------------------------------------
class ParentStatus(IntEnum):
    PENDING_PAY = 10
    PAID = 20
    PARTIAL_SHIPPED = 30     # 部分商家已发货
    SHIPPED = 40
    COMPLETED = 50
    CANCELLED = 60
    REFUNDING = 70
    REFUNDED = 80
    PARTIAL_REFUNDED = 90


# --------------------------------------------------------------------------
# 子订单状态（商家视角：各自独立履约）
# --------------------------------------------------------------------------
class SubStatus(IntEnum):
    PENDING_PAY = 10
    PAID = 20
    MERCHANT_CONFIRMED = 30   # 商家接单
    SHIPPED = 40
    RECEIVED = 50
    COMPLETED = 60            # 售后期起算，结算依赖
    CANCELLED = 70
    REFUNDING = 80
    REFUNDED = 90
    PARTIAL_REFUNDED = 100


# --------------------------------------------------------------------------
# 支付单状态（资金视角，与订单解耦）
# --------------------------------------------------------------------------
class PayStatus(IntEnum):
    INIT = 0
    PAYING = 1
    SUCCESS = 2
    FAILED = 3
    CLOSED = 4


# --------------------------------------------------------------------------
# 转移表
#
# ★ 为什么 PAID 的转移里**没有** CANCELLED：
#   支付成功的那一刻库存已经从 locked 转成 sold（`settle_stock`），
#   而"取消"这个动作的语义是"把我锁的货放回去"（`release_stock`，减 locked）。
#   两者错配的结果是：UPDATE 减 locked 时命中 0 行，货回不来（sold 永远挂着），
#   但 stock_log 照样记一条 -locked —— 账面从此对不上，且这件货永久少卖。
#   所以付款之后买家不能"取消"，只能走售后（REFUNDING → REFUNDED），
#   那条路径专门负责"减 sold 回补库存"，两件事各归各的。
# --------------------------------------------------------------------------
PARENT_TRANSITIONS: dict[ParentStatus, set[ParentStatus]] = {
    ParentStatus.PENDING_PAY: {ParentStatus.PAID, ParentStatus.CANCELLED},
    ParentStatus.PAID: {
        ParentStatus.PARTIAL_SHIPPED, ParentStatus.SHIPPED,
        ParentStatus.REFUNDING,
    },
    ParentStatus.PARTIAL_SHIPPED: {
        ParentStatus.SHIPPED, ParentStatus.REFUNDING,
    },
    ParentStatus.SHIPPED: {
        ParentStatus.COMPLETED, ParentStatus.REFUNDING,
    },
    ParentStatus.COMPLETED: {ParentStatus.REFUNDING},
    ParentStatus.REFUNDING: {
        ParentStatus.REFUNDED, ParentStatus.PARTIAL_REFUNDED, ParentStatus.PAID,
    },
    ParentStatus.CANCELLED: set(),
    ParentStatus.REFUNDED: set(),
    ParentStatus.PARTIAL_REFUNDED: {ParentStatus.REFUNDING},
}

SUB_TRANSITIONS: dict[SubStatus, set[SubStatus]] = {
    SubStatus.PENDING_PAY: {SubStatus.PAID, SubStatus.CANCELLED},
    SubStatus.PAID: {
        SubStatus.MERCHANT_CONFIRMED, SubStatus.REFUNDING,
    },
    SubStatus.MERCHANT_CONFIRMED: {SubStatus.SHIPPED, SubStatus.REFUNDING},
    SubStatus.SHIPPED: {SubStatus.RECEIVED, SubStatus.REFUNDING},
    SubStatus.RECEIVED: {SubStatus.COMPLETED, SubStatus.REFUNDING},
    SubStatus.COMPLETED: {SubStatus.REFUNDING},
    SubStatus.REFUNDING: {
        SubStatus.REFUNDED, SubStatus.PARTIAL_REFUNDED, SubStatus.PAID,
    },
    SubStatus.CANCELLED: set(),
    SubStatus.REFUNDED: set(),
    SubStatus.PARTIAL_REFUNDED: {SubStatus.REFUNDING},
}

PAY_TRANSITIONS: dict[PayStatus, set[PayStatus]] = {
    PayStatus.INIT: {PayStatus.PAYING, PayStatus.SUCCESS, PayStatus.FAILED, PayStatus.CLOSED},
    PayStatus.PAYING: {PayStatus.SUCCESS, PayStatus.FAILED, PayStatus.CLOSED},
    PayStatus.SUCCESS: set(),      # 成功后只能走退款单，状态本身不动
    PayStatus.FAILED: {PayStatus.PAYING, PayStatus.CLOSED},
    PayStatus.CLOSED: set(),
}

_TABLES = {
    "parent": PARENT_TRANSITIONS,
    "sub": SUB_TRANSITIONS,
    "pay": PAY_TRANSITIONS,
}


def _normalize(kind: str, status):
    if kind == "parent":
        return ParentStatus(status)
    if kind == "sub":
        return SubStatus(status)
    if kind == "pay":
        return PayStatus(status)
    raise ValueError(f"未知状态机类型：{kind}")


def can_transit(kind: str, from_status, to_status) -> bool:
    """判断流转是否合法。同状态视为幂等重复，返回 False（不产生写操作）。"""
    f = _normalize(kind, from_status)
    t = _normalize(kind, to_status)
    if f == t:
        return False
    return t in _TABLES[kind].get(f, set())


def require_transit(kind: str, from_status, to_status) -> None:
    """不合法则抛异常，服务层在 CAS 更新前调用。"""
    f = _normalize(kind, from_status)
    t = _normalize(kind, to_status)
    if f == t:
        raise InvalidTransition(f"状态未变化：{f.name}")
    if not can_transit(kind, from_status, to_status):
        raise InvalidTransition(f"非法流转 {f.name} -> {t.name}")


def next_statuses(kind: str, status) -> set:
    return set(_TABLES[kind].get(_normalize(kind, status), set()))


def is_final(kind: str, status) -> bool:
    return len(next_statuses(kind, status)) == 0


# --------------------------------------------------------------------------
# 父单状态由子单聚合（事件驱动更新，不在查询时实时算）
# --------------------------------------------------------------------------
def aggregate_parent_status(sub_statuses: list[int]) -> int:
    """根据所有子单状态推导父单状态。

    优先级：退款中 > 全额退款 > 全部取消 > 全部完成 > 部分退款 > 全部发货 > 已支付
    """
    if not sub_statuses:
        raise ValueError("子单列表不能为空")

    ss = [SubStatus(s) for s in sub_statuses]
    n = len(ss)

    if any(s == SubStatus.REFUNDING for s in ss):
        return ParentStatus.REFUNDING
    if all(s == SubStatus.REFUNDED for s in ss):
        return ParentStatus.REFUNDED
    if all(s == SubStatus.CANCELLED for s in ss):
        return ParentStatus.CANCELLED
    if all(s == SubStatus.COMPLETED for s in ss):
        return ParentStatus.COMPLETED
    if any(s in (SubStatus.REFUNDED, SubStatus.PARTIAL_REFUNDED) for s in ss):
        return ParentStatus.PARTIAL_REFUNDED
    if all(s in (SubStatus.SHIPPED, SubStatus.RECEIVED, SubStatus.COMPLETED,
                 SubStatus.REFUNDED, SubStatus.PARTIAL_REFUNDED) for s in ss):
        return ParentStatus.SHIPPED
    if any(s in (SubStatus.SHIPPED, SubStatus.RECEIVED, SubStatus.COMPLETED) for s in ss):
        return ParentStatus.PARTIAL_SHIPPED
    if all(s == SubStatus.PAID or s == SubStatus.MERCHANT_CONFIRMED for s in ss):
        return ParentStatus.PAID
    # 混合了待支付/已取消等中间态，保持已支付（拆单后子单可能单独取消）
    return ParentStatus.PAID


# --------------------------------------------------------------------------
# 自检：确保转移表里没有写错的状态值（模块导入时即校验）
# --------------------------------------------------------------------------
def _self_check() -> None:
    for table, enum_cls in (
        (PARENT_TRANSITIONS, ParentStatus),
        (SUB_TRANSITIONS, SubStatus),
        (PAY_TRANSITIONS, PayStatus),
    ):
        valid = set(enum_cls)
        for frm, targets in table.items():
            assert isinstance(frm, enum_cls), f"转移表键类型错误：{frm}"
            for t in targets:
                assert isinstance(t, enum_cls), f"转移表目标类型错误：{t}"
                assert t in valid, f"未知状态：{t}"
        # 每个状态都必须出现在表里，否则流转查询会静默返回空集合
        assert set(table) == valid, f"转移表缺少状态：{valid - set(table)}"


_self_check()
