# -*- coding: utf-8 -*-
"""金额计算工具。

铁律：
1. 所有金额单位 = 分，类型 int。禁止 float / Decimal 参与金额运算。
2. 舍入方式显式指定 ROUND_HALF_UP（Python 内置 round 是银行家舍入，金额场景不可用）。
3. 优惠分摊必须保证 Σ 分摊结果 == 总优惠，且每项 <= 其可分摊上限。
"""
from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP

__all__ = [
    "to_cents",
    "from_cents",
    "round_half_up",
    "allocate",
    "allocate_by_weight",
    "check_no_negative",
]

_CENT = Decimal("1")


def to_cents(yuan: Decimal | str | int) -> int:
    """元 -> 分。浮点入参直接拒绝，避免精度污染。"""
    if isinstance(yuan, float):
        raise TypeError("金额禁止使用 float，请传 Decimal 或字符串")
    d = Decimal(str(yuan))
    return int((d * 100).quantize(_CENT, rounding=ROUND_HALF_UP))


def from_cents(cents: int) -> str:
    """分 -> 元字符串，用于展示与日志，绝不用于再计算。"""
    if not isinstance(cents, int):
        raise TypeError("分必须是 int")
    sign = "-" if cents < 0 else ""
    cents = abs(cents)
    return f"{sign}{cents // 100}.{cents % 100:02d}"


def round_half_up(value: Decimal) -> int:
    """四舍五入到分。"""
    return int(value.quantize(_CENT, rounding=ROUND_HALF_UP))


def allocate(total: int, weights: list[int]) -> list[int]:
    """按权重比例分摊 total，保证 Σ结果 == total（零尾差）。

    使用最大余额法：先整数向下取整，余数按小数部分从大到小分配。
    全程整数运算，不引入任何浮点误差。

    约束：
      - total 可以为 0（返回全 0），可以为负（退款冲正场景）
      - 若 total > Σweights，说明要分摊的金额超过了可分摊基数，抛 ValueError
        （电商语义：优惠不能大于商品金额，否则会出现负价）
      - weights 全为 0 时：total 必须为 0，否则抛 ValueError
    """
    if not isinstance(total, int):
        raise TypeError("total 必须是 int（分）")
    if not weights:
        if total != 0:
            raise ValueError("无可分摊项但 total != 0")
        return []
    if any(w < 0 for w in weights):
        raise ValueError("分摊权重不能为负")

    sign = -1 if total < 0 else 1
    total = abs(total)
    s = sum(weights)

    if total == 0:
        return [0] * len(weights)
    if s == 0:
        raise ValueError("分摊基数为 0，无法分摊非零金额")
    if total > s:
        raise ValueError(f"分摊金额 {total} 超过可分摊基数 {s}")

    base = [total * w // s for w in weights]
    remainders = [(total * w) % s for w in weights]
    left = total - sum(base)

    # 小数部分大的先拿 +1；相同则按索引顺序，保证结果可复现
    order = sorted(range(len(weights)), key=lambda i: (-remainders[i], i))
    for i in order[:left]:
        base[i] += 1

    assert sum(base) == total, "分摊结果与总额不符"
    for i, v in enumerate(base):
        # total <= s 时，单项不会超过其权重
        assert v <= weights[i], f"第{i}项分摊 {v} 超过上限 {weights[i]}"

    return [v * sign for v in base]


def allocate_by_weight(total: int, weights: list[int]) -> list[int]:
    """allocate 的别名，语义更明确时使用。"""
    return allocate(total, weights)


def check_no_negative(**amounts: int) -> None:
    """校验一组金额非负，用于服务层入口防御。"""
    for k, v in amounts.items():
        if not isinstance(v, int):
            raise TypeError(f"{k} 必须是 int")
        if v < 0:
            raise ValueError(f"{k} 不能为负：{v}")
