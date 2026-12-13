# -*- coding: utf-8 -*-
"""售后退款领域规则。

这里只放"能不能"的判断，不碰数据库、不碰 HTTP。规则写死在这儿的原因：
退款是这个系统里唯一能把钱**退出去**的动作，规则散落在服务层和 SQL 里，
早晚出现"这条路径放过了、那条路径没拦住"的漏退/超退。

四条核心规则：

1. **一单只能有一个进行中的工单**。否则同一个子单可以申请两次退款，
   两次都通过就退超了（退款不可逆，退多了要不回来）。

2. **退款金额不能超过「实付 - 已退」**。这不是防君子：部分退款场景下
   买家会先退 30 再退 80，累计校验只能在这里做。

3. **已完成的子单只在售后期内可申请**。售后期（默认 7 天）就是退款窗口，
   窗口关了还让申请，等于把每笔陈年订单都变成潜在的人工工单。

4. **库存回补看货在哪**：
   - 退货退款（type=2）：货退回仓库 → 必回补；
   - 仅退款且未发货（PAID/MERCHANT_CONFIRMED）：货没出去 → 必回补；
   - 仅退款但已发货/已签收：货在买家手上，回补库存就是虚增库存，
     下次真卖掉会超卖 —— 这一条是最容易被写错的地方。

5. **审核超时分级**（`decide_auto_audit`）：退货退款/换货可以无条件超时同意
   （同意不动钱），仅退款超过金额上限要转人工。理由见该函数上方注释。

6. **换货必须同价**（`check_exchange_price`）。价差要动钱，而本项目没有支付
   通道，凭空记"应收差价"就是造第二套账；价差场景走退货退款 + 重新下单。
"""
from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from enum import IntEnum

from .money import round_half_up
from .state_machine import SubStatus

__all__ = [
    "AfterSaleType", "AfterSaleStatus", "AfterSaleError",
    "APPLYABLE_STATUSES", "RETURN_REQUIRED_STATUSES",
    "check_type_allowed", "check_exchange_price", "check_window", "check_amount",
    "merchant_share", "should_restore_stock", "final_sub_status",
    "can_transit", "is_open", "status_name",
    "line_refund_prefix", "plan_items", "merge_requested_items",
    "AUTO_AUDIT_HOURS", "AUTO_AUDIT_MAX_AMOUNT",
    "AUTO_APPROVE", "WAIT_MORE", "ESCALATE_MANUAL", "decide_auto_audit",
]


class AfterSaleError(Exception):
    """售后规则不通过。服务层负责翻成业务错误码。"""


class AfterSaleType(IntEnum):
    REFUND_ONLY = 1        # 仅退款：钱退，货不回来
    RETURN_GOODS = 2       # 退货退款：钱退，货回仓
    EXCHANGE = 3           # 换货：旧件回仓，新件出库，钱不动


class AfterSaleStatus(IntEnum):
    PENDING_AUDIT = 10
    WAIT_RETURN = 20       # 商家同意退货，等买家寄回
    WAIT_RECEIVE = 30      # 买家已寄回，等商家收货
    REFUNDING = 40         # 退款单处理中
    WAIT_SHIP_EXCHANGE = 45  # 换货专用：货已收到，等商家发出新件
    FINISHED = 50
    REJECTED = 60
    CANCELLED = 70         # 买家主动撤销


_STATUS_NAMES = {
    10: "PENDING_AUDIT", 20: "WAIT_RETURN", 30: "WAIT_RECEIVE",
    40: "REFUNDING", 45: "WAIT_SHIP_EXCHANGE", 50: "FINISHED",
    60: "REJECTED", 70: "CANCELLED",
}

# 可申请售后的子单状态。REFUNDING 及以上不允许再申请 —— 已经在退了。
APPLYABLE_STATUSES: frozenset[int] = frozenset({
    int(SubStatus.PAID),
    int(SubStatus.MERCHANT_CONFIRMED),
    int(SubStatus.SHIPPED),
    int(SubStatus.RECEIVED),
    int(SubStatus.COMPLETED),
    # 部分退款后还能申请剩下的部分：不能因为退过一点就把整单关闭
    int(SubStatus.PARTIAL_REFUNDED),
})

# 这些状态下货已经离开仓库，退货退款才有意义（仅退款也允许，但货不会回来）
RETURN_REQUIRED_STATUSES: frozenset[int] = frozenset({
    int(SubStatus.SHIPPED), int(SubStatus.RECEIVED), int(SubStatus.COMPLETED),
})

# 未发货状态：仅退款时必须回补库存
_NOT_SHIPPED: frozenset[int] = frozenset({
    int(SubStatus.PAID), int(SubStatus.MERCHANT_CONFIRMED),
})

# 进行中的工单可撤销（RefUNDING 之后钱在动，不能再撤）
_OPEN_STATUSES: frozenset[int] = frozenset({
    int(AfterSaleStatus.PENDING_AUDIT),
    int(AfterSaleStatus.WAIT_RETURN),
    int(AfterSaleStatus.WAIT_RECEIVE),
})

_TRANSITIONS: dict[int, set[int]] = {
    int(AfterSaleStatus.PENDING_AUDIT): {
        int(AfterSaleStatus.WAIT_RETURN),   # 同意退货
        int(AfterSaleStatus.REFUNDING),     # 仅退款/已拒收，直接退钱
        int(AfterSaleStatus.REJECTED),
        int(AfterSaleStatus.CANCELLED),
    },
    int(AfterSaleStatus.WAIT_RETURN): {
        int(AfterSaleStatus.WAIT_RECEIVE),  # 买家寄回
        int(AfterSaleStatus.CANCELLED),     # 买家改主意
    },
    int(AfterSaleStatus.WAIT_RECEIVE): {
        int(AfterSaleStatus.REFUNDING),          # 商家确认收到退货 -> 退款
        int(AfterSaleStatus.WAIT_SHIP_EXCHANGE),  # 换货：确认收到旧件 -> 待发新件
        int(AfterSaleStatus.REJECTED),           # 收到的是空盒子/不符合
    },
    int(AfterSaleStatus.WAIT_SHIP_EXCHANGE): {
        int(AfterSaleStatus.FINISHED),      # 新件已发出
        int(AfterSaleStatus.REJECTED),      # 缺货发不出，只能关单退回买家
    },
    int(AfterSaleStatus.REFUNDING): {
        int(AfterSaleStatus.FINISHED),      # 退款成功
        int(AfterSaleStatus.WAIT_RECEIVE),  # 退款失败可重试（退回待收货）
    },
    int(AfterSaleStatus.FINISHED): set(),
    int(AfterSaleStatus.REJECTED): set(),
    int(AfterSaleStatus.CANCELLED): set(),
}


def status_name(status: int) -> str:
    return _STATUS_NAMES.get(int(status), "UNKNOWN")


def can_transit(from_status: int, to_status: int) -> bool:
    if int(from_status) == int(to_status):
        return False
    return int(to_status) in _TRANSITIONS.get(int(from_status), set())


def require_transit(from_status: int, to_status: int) -> None:
    if int(from_status) == int(to_status):
        raise AfterSaleError(f"状态未变化：{status_name(from_status)}")
    if not can_transit(from_status, to_status):
        raise AfterSaleError(
            f"非法流转 {status_name(from_status)} -> {status_name(to_status)}")


def is_open(status: int) -> bool:
    """进行中（占着"一单一个工单"的名额）。"""
    return int(status) in _OPEN_STATUSES


def check_type_allowed(sub_status: int, as_type: int,
                       shipped_at: datetime | None = None) -> None:
    """退货退款/换货只对已发货的单开放：货没发出去，退什么货、换什么货。

    状态列表不足以判断：部分退款后子单是 PARTIAL_REFUNDED，既可能是"没发货
    退了部分钱"也可能是"发过货退了一件"，前者不该退、后者必须能退。
    所以有发货时间就以它为准。
    """
    if int(as_type) not in (int(AfterSaleType.RETURN_GOODS),
                            int(AfterSaleType.EXCHANGE)):
        return
    if shipped_at is not None:
        return
    if int(sub_status) not in RETURN_REQUIRED_STATUSES:
        raise AfterSaleError("商品尚未发货，只能申请仅退款")


def check_exchange_price(*, old_amount: int, new_unit_price: int, qty: int) -> None:
    """换货必须同价。

    价差意味着钱要动（补差价/退差价），而本项目没有支付通道，
    凭空记一笔"应收差价"就是造第二套账。所以这里直接拒绝，并给出可行路径：
    价差场景走退货退款 + 重新下单，资金流清晰可查。
    """
    if qty <= 0:
        raise AfterSaleError("换货件数必须大于 0")
    if new_unit_price <= 0:
        raise AfterSaleError("换货商品价格异常，无法换货")
    new_amount = int(new_unit_price) * int(qty)
    if new_amount != int(old_amount):
        raise AfterSaleError(
            f"换货需同价：原商品该退 {old_amount} 分，新商品 {new_amount} 分。"
            f"存在价差请先申请退货退款，再重新下单")


def check_applyable(sub_status: int) -> None:
    if int(sub_status) not in APPLYABLE_STATUSES:
        raise AfterSaleError(
            f"当前订单状态（{int(sub_status)}）不支持申请售后")


def check_window(*, sub_status: int, completed_at: datetime | None,
                 after_sale_days: int, now: datetime | None = None) -> None:
    """已完成的子单只在售后期内可申请。

    未完成（还没走完售后期）的单不受这个限制 —— 那正是"正在售后窗口内"。
    """
    if int(sub_status) != int(SubStatus.COMPLETED):
        return
    if completed_at is None:
        # 已完成却没有完成时间：数据异常。宁可拒绝也不能放过一笔无期限的退款。
        raise AfterSaleError("订单完成时间缺失，请联系客服处理")
    now = now or datetime.now()
    deadline = completed_at + timedelta(days=after_sale_days)
    if now > deadline:
        raise AfterSaleError(
            f"已超过售后期限（{after_sale_days} 天，截止 {deadline:%Y-%m-%d %H:%M}）")


def check_amount(*, apply_amount: int, pay_amount: int,
                 refunded_amount: int) -> int:
    """校验并返回可退上限。调用方传入的金额必须落在 (0, 可退余额] 内。"""
    if not isinstance(apply_amount, int) or isinstance(apply_amount, bool):
        raise AfterSaleError("退款金额必须是整数（分）")
    remaining = pay_amount - refunded_amount
    if remaining <= 0:
        raise AfterSaleError("该订单已全额退款，没有可退金额")
    if apply_amount <= 0:
        raise AfterSaleError("退款金额必须大于 0")
    if apply_amount > remaining:
        raise AfterSaleError(
            f"退款金额 {apply_amount} 超过可退余额 {remaining}（分）")
    return remaining


def merchant_share(*, refund_amount: int, pay_amount: int,
                   commission_amount: int) -> int:
    """一笔退款里**商家该承担多少**。

    买家退 100，其中佣金部分由平台让利，不该从商家账上扣。
    佣金按退款比例冲回，剩下的才是商家实际损失：
        C_r = round(退款额 × 佣金率)
        商家承担 = 退款额 - C_r
    全额退款时结果恰好等于 merchant_receivable（下单快照），两种算法自洽。
    """
    if pay_amount <= 0:
        raise AfterSaleError("实付金额异常，无法计算退款分摊")
    if refund_amount >= pay_amount:
        return pay_amount - commission_amount
    rate = Decimal(commission_amount) / Decimal(pay_amount)
    commission_back = round_half_up(Decimal(refund_amount) * rate)
    return refund_amount - commission_back


def should_restore_stock(*, as_type: int, sub_status_before: int,
                         shipped_at: datetime | None = None) -> bool:
    """退款是否回补库存。规则见模块注释第 4 条。

    只看状态不够：部分退款后子单会变成 PARTIAL_REFUNDED，这个状态既可能是
    "未发货退了部分钱"也可能是"已发货退了部分钱"，光看状态会把未发货的单
    判成货已出库，剩下的件数就再也不补库存了。所以有发货时间就以它为准。
    """
    # 退货退款和换货的旧件都要回仓，一律回补
    if int(as_type) in (int(AfterSaleType.RETURN_GOODS),
                        int(AfterSaleType.EXCHANGE)):
        return True
    if shipped_at is not None:
        return False
    if int(sub_status_before) in _NOT_SHIPPED:
        return True
    # 没有发货时间 + 部分退款：说明这单从没发出去过，货还在仓库
    return int(sub_status_before) == int(SubStatus.PARTIAL_REFUNDED)


def final_sub_status(*, pay_amount: int, refunded_total: int) -> int:
    """退款成功后子单落到哪个状态。累计退满 → 全额退款，否则部分退款。"""
    if refunded_total >= pay_amount:
        return int(SubStatus.REFUNDED)
    return int(SubStatus.PARTIAL_REFUNDED)


# ---------------------------------------------------------------------------
# 审核超时：什么时候该由系统代替商家做决定
# ---------------------------------------------------------------------------
# 为什么必须有：工单停在「待商家审核」，买家就一分钱都拿不到。商家不登录、
# 客服没人看、店铺倒闭——这三种情况在真实平台上都是常态，靠人工催是催不动的。
#
# 但"超时就自动同意"这四个字里藏着资金风险，所以要分级：
#   - 退货退款（type=2）：同意**不动钱**，只是把流程推进到"等买家寄回"，
#     后面还卡着"商家确认收货"这道人工闸。所以可以无条件超时同意——
#     同意错了最多是多收一个包裹，不会把钱退出去。
#   - 仅退款（type=1）：同意即执行退款，钱立刻出账且不可逆。所以设金额上限，
#     超过上限的**转人工**（不是驳回），绝不能把大额出账交给定时任务。
AUTO_AUDIT_HOURS = 48          # 商家审核时限
AUTO_AUDIT_MAX_AMOUNT = 100000  # 仅退款自动同意上限：1000 元

AUTO_APPROVE = "AUTO_APPROVE"
WAIT_MORE = "WAIT_MORE"
ESCALATE_MANUAL = "ESCALATE_MANUAL"


def decide_auto_audit(*, as_type: int, apply_amount: int,
                      applied_at: datetime, now: datetime,
                      audit_hours: int = AUTO_AUDIT_HOURS,
                      max_amount: int = AUTO_AUDIT_MAX_AMOUNT) -> str:
    """工单该不该被系统超时同意：AUTO_APPROVE / WAIT_MORE / ESCALATE_MANUAL。

    只判"该不该"，不做任何写入 —— 调用方拿到 AUTO_APPROVE 再去走正规的
    audit_after_sale，保证系统同意和商家同意**走同一条代码路径**
    （状态 CAS、退款执行、outbox 一个都不少，否则两套逻辑迟早不一致）。
    """
    if int(as_type) != int(AfterSaleType.REFUND_ONLY):
        # 退货退款 / 换货：同意不涉及出账（换货甚至完全不动钱），金额不设上限
        if now - applied_at < timedelta(hours=audit_hours):
            return WAIT_MORE
        return AUTO_APPROVE

    if int(apply_amount) > int(max_amount):
        # 大额仅退款超时 → 转人工，宁可让买家多等，也不能自动把钱退出去
        return ESCALATE_MANUAL
    if now - applied_at < timedelta(hours=audit_hours):
        return WAIT_MORE
    return AUTO_APPROVE


# ---------------------------------------------------------------------------
# 按件退货：金额怎么摊
# ---------------------------------------------------------------------------
# 为什么不能"行金额 ÷ 件数 × 退的件数"：
#   99.99 元买 3 件，单价 3333 分，退 3 件合计 9999 分 ≠ 9999？行金额是 9999 分，
#   3333×3 = 9999 恰好，但 100.00 元买 3 件（10000 分）单价 3333.33 就不整了。
#   四舍五入会在"退完所有件"时留下 ±1 分的尾巴，买家会发现退完还差一分钱，
#   或者商家发现多退了一分。所以用**前缀和分摊**：先定义"退到第 n 件时累计该退多少"，
#   本次金额 = T(已退+n) - T(已退)。T 用整除构造，天然保证 T(总件数) == 行金额。
def line_refund_prefix(*, line_amount: int, line_qty: int, n: int) -> int:
    """该行退到第 n 件时，累计应退金额（分）。

    性质：T(0)=0、T(line_qty)=line_amount、n 单调不减。
    这三点决定了"无论分几次退、每次退几件，累计总额恰好等于行金额"。
    """
    if line_qty <= 0:
        raise AfterSaleError(f"订单行件数异常（{line_qty}），无法按件退款")
    if line_amount < 0:
        raise AfterSaleError("订单行金额异常，无法按件退款")
    if n <= 0:
        return 0
    if n >= line_qty:
        return line_amount
    return line_amount * n // line_qty


def merge_requested_items(requested: list[dict]) -> dict[int, int]:
    """把买家提交的 [{sku_id, qty}] 合并成 {sku_id: qty}。

    重复提交同一 SKU 时累加而不是报错：前端多行勾选很容易产生重复项，
    累加后仍受"已退 + 本次 ≤ 下单件数"的校验约束，不会因此多退。
    """
    want: dict[int, int] = {}
    for it in requested or []:
        try:
            sku_id = int(it["sku_id"])
            qty = it["qty"]
        except (KeyError, TypeError, ValueError) as exc:
            raise AfterSaleError("退款明细格式错误：需要 sku_id 与 qty") from exc
        if not isinstance(qty, int) or isinstance(qty, bool) or qty <= 0:
            raise AfterSaleError("退款件数必须是大于 0 的整数")
        want[sku_id] = want.get(sku_id, 0) + qty
    if not want:
        raise AfterSaleError("请选择要退款的商品")
    return want


def plan_items(*, lines: list[dict], requested: list[dict],
               refunded_qty: dict[int, int] | None = None,
               restock: bool = True) -> tuple[list[dict], int]:
    """把"退哪几件"翻成"每行退多少钱、回补几件库存"。

    lines        子单明细快照（sku_id / qty / amount / title / spec_text）
    requested    买家要退的 [{sku_id, qty}]
    refunded_qty 各 SKU 已被占用的件数（已退成功 + 进行中工单）
    restock      这批货退款后是否回仓（决定每行 restock_qty）

    返回 (明细列表, 合计退款金额)。只做规则判断，不碰数据库。
    """
    line_map: dict[int, dict] = {}
    for ln in lines or []:
        sku_id = int(ln["sku_id"])
        qty = int(ln["qty"])
        amount = int(ln["amount"])
        if sku_id in line_map:
            # 同一 SKU 多行（正常下单不会出现，购物车按 SKU 唯一）：
            # 合并成一行，金额与件数一起加，分摊口径仍然成立
            line_map[sku_id]["qty"] += qty
            line_map[sku_id]["amount"] += amount
        else:
            line_map[sku_id] = {
                "sku_id": sku_id, "qty": qty, "amount": amount,
                "sku_no": ln.get("sku_no", ""), "title": ln.get("title", ""),
                "spec_text": ln.get("spec_text", ""),
            }
    if not line_map:
        raise AfterSaleError("订单明细缺失，无法按件退款")

    occupied = {int(k): int(v) for k, v in (refunded_qty or {}).items()}
    want = merge_requested_items(requested)

    plan: list[dict] = []
    total = 0
    for sku_id, qty in want.items():
        ln = line_map.get(sku_id)
        if ln is None:
            raise AfterSaleError(f"商品（SKU {sku_id}）不在该订单中")
        already = occupied.get(sku_id, 0)
        if already < 0:
            raise AfterSaleError("已退件数异常，请联系客服核对")
        left = ln["qty"] - already
        if left <= 0:
            raise AfterSaleError(f"「{ln['title'] or sku_id}」已全部退完")
        if qty > left:
            raise AfterSaleError(
                f"「{ln['title'] or sku_id}」最多还能退 {left} 件"
                f"（下单 {ln['qty']} 件，已退 {already} 件）")

        amount = (line_refund_prefix(line_amount=ln["amount"], line_qty=ln["qty"],
                                     n=already + qty)
                  - line_refund_prefix(line_amount=ln["amount"], line_qty=ln["qty"],
                                       n=already))
        if amount <= 0:
            # 行金额被优惠摊到近乎 0 时会出现"退件不退钱"。
            # 这种行不该走按件退，否则工单会出现退款额 0 的怪数据。
            raise AfterSaleError(
                f"「{ln['title'] or sku_id}」单件金额不足 1 分，请改用按金额退款")

        plan.append({
            "sku_id": sku_id,
            "sku_no": ln.get("sku_no", ""),
            "title": ln.get("title", ""),
            "spec_text": ln.get("spec_text", ""),
            "line_qty": ln["qty"],
            "line_amount": ln["amount"],
            "qty": qty,
            "refund_amount": amount,
            "restock_qty": qty if restock else 0,
        })
        total += amount

    return plan, total
