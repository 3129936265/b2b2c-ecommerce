# -*- coding: utf-8 -*-
"""拆单与优惠分摊。

B2B2C 最容易算错钱的地方，90% 的自研平台在这里翻车。

规则（必须写死在代码里，不能"看情况"）：
  1. 拆单维度由 SPLIT_DIMENSIONS 决定，表驱动，不写 if-else
  2. 店铺券只作用于该商家的子单，按子单商品金额比例分摊
  3. 平台券作用于全单，按"扣除店铺券后的子单金额"比例分摊
     （先店铺券后平台券，保证任一子单优惠不会超过其商品金额，避免负价）
  4. Σ子单优惠必须严格等于总优惠，一分不差
  5. 分摊结果落库，退款时按落库值退，绝不重算
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Callable, Iterable

from .commission import calc_commission, calc_merchant_receivable, resolve_commission_rate
from .money import allocate

__all__ = [
    "SPLIT_DIMENSIONS", "CartLine", "LineDraft", "SubOrderDraft",
    "SplitError", "split_groups", "build_sub_orders", "validate_allocation",
]

# 拆单维度：商户必须第一个；后续加维度只改这个元组，业务代码不动
SPLIT_DIMENSIONS: tuple[str, ...] = (
    "merchant_id",
    "warehouse_id",
    "freight_template_id",
    "goods_type",
)

DEFAULT_COMMISSION_RATE = Decimal("0.0500")


class SplitError(Exception):
    """拆单/分摊规则被违反。"""


@dataclass(frozen=True)
class CartLine:
    """结算行（由购物车勾选项生成，价格已在服务层做快照）。"""
    sku_id: int
    spu_id: int
    merchant_id: int
    unit_price: int
    qty: int
    sku_no: str = ""
    title: str = ""
    spec_text: str = ""
    image: str = ""
    warehouse_id: int = 0
    freight_template_id: int = 0
    goods_type: int = 1

    def __post_init__(self) -> None:
        if self.qty <= 0:
            raise ValueError(f"数量必须为正：sku={self.sku_id} qty={self.qty}")
        if self.unit_price < 0:
            raise ValueError(f"单价不能为负：sku={self.sku_id} price={self.unit_price}")

    @property
    def amount(self) -> int:
        return self.unit_price * self.qty

    @property
    def split_key(self) -> tuple:
        return tuple(getattr(self, d) for d in SPLIT_DIMENSIONS)


@dataclass
class LineDraft:
    """分摊后的订单行。"""
    sku_id: int
    spu_id: int
    merchant_id: int
    sku_no: str
    title: str
    spec_text: str
    image: str
    unit_price: int
    qty: int
    share_discount: int          # 分摊到本行的优惠
    amount: int                  # 行小计 = unit_price*qty - share_discount

    @property
    def raw_amount(self) -> int:
        return self.unit_price * self.qty


@dataclass
class SubOrderDraft:
    """子单草稿（一个商家/仓库一个）。"""
    group_key: tuple
    merchant_id: int
    lines: list[LineDraft]
    goods_amount: int
    discount_amount: int
    freight_amount: int
    pay_amount: int
    commission_rate: Decimal
    commission_amount: int
    merchant_receivable: int
    # 分摊明细，便于审计与测试断言
    shop_discount: int = 0
    platform_discount: int = 0
    # 子单号，由服务层在建单时回填（order_no-序号）
    sub_order_no: str = ""
    # 子单当前状态。拆单时还是草稿（0），从库里读订单详情时才有值。
    # 买家侧必须看到子单状态：父单没有"已收货"，只看父单会一直显示"已发货"。
    status: int = 0


def split_groups(
    lines: Iterable[CartLine],
    dims: tuple[str, ...] = SPLIT_DIMENSIONS,
) -> list[list[CartLine]]:
    """按维度分组拆单，保持首次出现顺序，结果可复现。"""
    buckets: dict[tuple, list[CartLine]] = {}
    for ln in lines:
        key = tuple(getattr(ln, d) for d in dims)
        buckets.setdefault(key, []).append(ln)
    if not buckets:
        raise SplitError("结算行为空")
    return list(buckets.values())


def build_sub_orders(
    lines: Iterable[CartLine],
    *,
    platform_discount: int = 0,
    shop_discounts: dict[int, int] | None = None,
    freight_resolver: Callable[[list[CartLine]], int] | None = None,
    merchant_rates: dict[int, Decimal] | None = None,
    category_rates: dict[int, Decimal] | None = None,
    activity_rates: dict[int, Decimal] | None = None,
    dims: tuple[str, ...] = SPLIT_DIMENSIONS,
) -> list[SubOrderDraft]:
    """拆单 + 分摊 + 算佣金，一次算清。

    platform_discount : 平台券总额（分），跨所有商家分摊
    shop_discounts    : {merchant_id: 店铺券金额}，只作用于该商家
    freight_resolver  : (lines) -> 运费(分)，默认 0
    """
    lines = list(lines)
    if not lines:
        raise SplitError("结算行为空")

    shop_discounts = shop_discounts or {}
    merchant_rates = merchant_rates or {}
    category_rates = category_rates or {}
    activity_rates = activity_rates or {}

    groups = split_groups(lines, dims)

    # ---- 第 1 步：先按商品金额建骨架 ----
    subs: list[SubOrderDraft] = []
    for g in groups:
        goods = sum(ln.amount for ln in g)
        mid = g[0].merchant_id
        rate = resolve_commission_rate(
            merchant_rates.get(mid, DEFAULT_COMMISSION_RATE),
            category_rates.get(mid),
            activity_rates.get(mid),
        )
        freight = freight_resolver(g) if freight_resolver else 0
        if freight < 0:
            raise SplitError("运费不能为负")
        subs.append(
            SubOrderDraft(
                group_key=g[0].split_key,
                merchant_id=mid,
                lines=[],
                goods_amount=goods,
                discount_amount=0,
                freight_amount=freight,
                pay_amount=goods + freight,
                commission_rate=rate,
                commission_amount=0,
                merchant_receivable=0,
            )
        )

    # ---- 第 2 步：店铺券分摊（只摊到该商家的子单）----
    unknown = set(shop_discounts) - {s.merchant_id for s in subs}
    if unknown:
        raise SplitError(f"店铺券归属商户 {unknown} 不在本次结算中")

    for mid, amount in shop_discounts.items():
        if amount < 0:
            raise SplitError("店铺券金额不能为负")
        idx = [i for i, s in enumerate(subs) if s.merchant_id == mid]
        weights = [subs[i].goods_amount for i in idx]
        shares = allocate(amount, weights)
        for i, share in zip(idx, shares):
            subs[i].shop_discount = share
            subs[i].discount_amount += share

    # ---- 第 3 步：平台券分摊（权重 = 扣店铺券后的金额）----
    if platform_discount < 0:
        raise SplitError("平台券金额不能为负")
    if platform_discount > 0:
        weights = [s.goods_amount - s.shop_discount for s in subs]
        shares = allocate(platform_discount, weights)
        for s, share in zip(subs, shares):
            s.platform_discount = share
            s.discount_amount += share

    # ---- 第 4 步：行级分摊 + 金额结算 ----
    total_discount = 0
    for s in subs:
        total_discount += s.discount_amount
        if s.discount_amount > s.goods_amount:
            raise SplitError(
                f"子单优惠 {s.discount_amount} 超过商品金额 {s.goods_amount}，会出现负价"
            )

    # groups 与 subs 顺序一一对应，按子单优惠逐行分摊
    for s, g in zip(subs, groups):
        shares = allocate(s.discount_amount, [ln.amount for ln in g])
        drafts: list[LineDraft] = []
        for ln, share in zip(g, shares):
            drafts.append(
                LineDraft(
                    sku_id=ln.sku_id,
                    spu_id=ln.spu_id,
                    merchant_id=ln.merchant_id,
                    sku_no=ln.sku_no,
                    title=ln.title,
                    spec_text=ln.spec_text,
                    image=ln.image,
                    unit_price=ln.unit_price,
                    qty=ln.qty,
                    share_discount=share,
                    amount=ln.amount - share,
                )
            )
        s.lines = drafts

        s.pay_amount = s.goods_amount - s.discount_amount + s.freight_amount
        base = s.goods_amount - s.discount_amount          # 计佣基数：不含运费
        s.commission_amount = calc_commission(base, s.commission_rate)
        s.merchant_receivable = calc_merchant_receivable(s.pay_amount, s.commission_amount)

    # ---- 第 5 步：总额校验（这是最后一道防线）----
    expected_discount = platform_discount + sum(shop_discounts.values())
    if total_discount != expected_discount:
        raise SplitError(f"分摊总额不符：{total_discount} != {expected_discount}")
    if sum(s.goods_amount for s in subs) != sum(ln.amount for ln in lines):
        raise SplitError("子单商品总额与结算行不符")

    return subs


def validate_allocation(subs: list[SubOrderDraft], lines: list[CartLine]) -> None:
    """独立校验器：给测试与对账 Job 用，任何一条不满足都说明有 bug。"""
    if sum(s.goods_amount for s in subs) != sum(ln.amount for ln in lines):
        raise SplitError("商品总额不平")
    for s in subs:
        if sum(ln.amount for ln in s.lines) != s.goods_amount - s.discount_amount:
            raise SplitError(f"子单 {s.group_key} 行小计与优惠后金额不平")
        if sum(ln.share_discount for ln in s.lines) != s.discount_amount:
            raise SplitError(f"子单 {s.group_key} 行分摊与子单优惠不平")
        if s.pay_amount != s.goods_amount - s.discount_amount + s.freight_amount:
            raise SplitError(f"子单 {s.group_key} 应付金额公式不平")
