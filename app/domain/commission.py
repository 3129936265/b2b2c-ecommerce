# -*- coding: utf-8 -*-
"""佣金与结算金额计算。

关键设计：佣金在**下单时算好并落库快照**，结算时不再重算。
佣金规则会变，结算时重算会让历史订单金额漂移，对账永远对不平。
"""
from __future__ import annotations

from decimal import Decimal

from .money import round_half_up

__all__ = [
    "resolve_commission_rate",
    "calc_commission",
    "calc_merchant_receivable",
    "calc_settlement_amount",
]


def _check_rate(rate: Decimal, name: str) -> Decimal:
    if not isinstance(rate, Decimal):
        raise TypeError(f"{name} 必须是 Decimal，禁止 float")
    if rate < 0 or rate > 1:
        raise ValueError(f"{name} 必须在 [0,1] 区间：{rate}")
    return rate


def resolve_commission_rate(
    merchant_rate: Decimal,
    category_rate: Decimal | None = None,
    activity_rate: Decimal | None = None,
) -> Decimal:
    """佣金率优先级：活动约定 > 类目费率 > 商家费率。

    平台默认费率落在 merchant.commission_rate 上，所以商家费率是兜底值。
    """
    if activity_rate is not None:
        return _check_rate(activity_rate, "activity_rate")
    if category_rate is not None:
        return _check_rate(category_rate, "category_rate")
    return _check_rate(merchant_rate, "merchant_rate")


def calc_commission(base_amount: int, rate: Decimal) -> int:
    """佣金 = 计佣基数 × 费率，四舍五入到分。

    计佣基数约定 = 商品金额 - 优惠金额（不含运费）。含不含运费必须在合同里写死，
    这里固定为不含，原因是运费是成本项不是销售额，对商家最公平也最好对账。
    """
    if not isinstance(base_amount, int):
        raise TypeError("base_amount 必须是 int（分）")
    if base_amount < 0:
        raise ValueError("计佣基数不能为负")
    _check_rate(rate, "rate")
    return round_half_up(Decimal(base_amount) * rate)


def calc_merchant_receivable(pay_amount: int, commission_amount: int) -> int:
    """商家应收 = 实付 - 佣金。

    实付含运费，运费归商家（平台不抽运费佣金），所以这里用 pay_amount 而不是 goods_amount。
    """
    if commission_amount > pay_amount:
        raise ValueError(f"佣金 {commission_amount} 大于实付 {pay_amount}")
    return pay_amount - commission_amount


def calc_settlement_amount(
    gmv: int,
    commission: int,
    refund_amount: int,
    platform_fee: int = 0,
) -> int:
    """本期应结 = 成交额 - 佣金 - 退款(含跨期冲正) - 平台其他费用。

    refund_amount 传入负数时表示退款冲正金额大于本期成交（负结算），
    业务上应顺延到下期抵扣，不允许从商家已打款里扣回。
    """
    return gmv - commission - refund_amount - platform_fee
