# -*- coding: utf-8 -*-
"""库存三态模型。

available = total - locked - sold

- total  : 商家设置的可售总量
- locked : 已下单未支付（占用）
- sold   : 已支付（真实售出）

为什么不用单个计数器：
单个 DECR 只能表达"剩余多少"，退款时无法区分该退到哪个池子，
最终会导致 total 与 sold 永久性失衡，对账永远对不平。
"""
from __future__ import annotations

import threading
from dataclasses import dataclass, replace

__all__ = [
    "StockState", "InsufficientStock", "StockInvariantError",
    "InMemoryStockStore",
]


class InsufficientStock(Exception):
    """库存不足。"""


class StockInvariantError(Exception):
    """库存不变量被破坏，说明有 bug，必须告警而不是自动修数据。"""


@dataclass(frozen=True)
class StockState:
    total: int
    locked: int = 0
    sold: int = 0

    def __post_init__(self) -> None:
        for name in ("total", "locked", "sold"):
            v = getattr(self, name)
            if not isinstance(v, int):
                raise TypeError(f"{name} 必须是 int")
            if v < 0:
                raise StockInvariantError(f"{name} 不能为负：{v}")
        if self.total < self.locked + self.sold:
            raise StockInvariantError(
                f"库存不变量被破坏：total={self.total} < locked={self.locked} + sold={self.sold}"
            )

    @property
    def available(self) -> int:
        return self.total - self.locked - self.sold

    # ---- 状态变换：返回新实例，失败抛异常 ----
    def lock(self, qty: int) -> "StockState":
        """下单预扣：locked += qty。"""
        self._require_positive(qty)
        if self.available < qty:
            raise InsufficientStock(f"库存不足：available={self.available}, need={qty}")
        return replace(self, locked=self.locked + qty)

    def unlock(self, qty: int) -> "StockState":
        """取消/超时释放：locked -= qty。"""
        self._require_positive(qty)
        if self.locked < qty:
            raise StockInvariantError(f"释放锁定超过已锁定量：locked={self.locked}, qty={qty}")
        return replace(self, locked=self.locked - qty)

    def sell(self, qty: int) -> "StockState":
        """支付成功：locked -> sold，可售量不变。"""
        self._require_positive(qty)
        if self.locked < qty:
            raise StockInvariantError(f"售出量超过锁定量：locked={self.locked}, qty={qty}")
        return replace(self, locked=self.locked - qty, sold=self.sold + qty)

    def release_sold(self, qty: int) -> "StockState":
        """退款回补：只把 sold 减回去，total 不动。

        total 是"这个 SKU 一共有多少件货"，退货回补不是进货，动 total 会让
        可售量凭空多出一份（sold-=qty 与 total+=qty 同时生效等于 available 加 2qty），
        下一次真实下单就会超卖。真库实现（sku_stock.sold -= qty）也是这个口径。
        """
        self._require_positive(qty)
        if self.sold < qty:
            raise StockInvariantError(f"退款量超过已售量：sold={self.sold}, qty={qty}")
        return replace(self, sold=self.sold - qty)

    def ship_exchange(self, qty: int) -> "StockState":
        """换货出库：sold += qty。

        为什么不走 lock→sell：换货没有"下单锁定量"这一步，新件是直接出库的。
        但**必须检查可售量**——少这一步，换货就成了绕过库存校验的后门，
        缺货时照样能发出一件不存在的货。
        """
        self._require_positive(qty)
        if self.available < qty:
            raise InsufficientStock(
                f"换货商品库存不足：available={self.available}, need={qty}")
        return replace(self, sold=self.sold + qty)

    def adjust_total(self, new_total: int) -> "StockState":
        """商家后台调整总库存，不能调到低于 locked + sold。"""
        if new_total < self.locked + self.sold:
            raise StockInvariantError(
                f"调整后总库存 {new_total} 小于 locked+sold={self.locked + self.sold}"
            )
        return replace(self, total=new_total)

    @staticmethod
    def _require_positive(qty: int) -> None:
        if not isinstance(qty, int):
            raise TypeError("数量必须是 int")
        if qty <= 0:
            raise ValueError(f"数量必须为正：{qty}")


# ---------------------------------------------------------------------------
# 内存实现：仅用于单测 / 本地演示 / 无依赖环境验证
# 生产环境用 MySQL 条件更新：
#   UPDATE sku_stock SET locked = locked + :qty
#    WHERE sku_id = :id AND total - locked - sold >= :qty
# 影响行数 0 即库存不足。不用 version 乐观锁，避免高冲突下的无谓失败。
# ---------------------------------------------------------------------------
class InMemoryStockStore:
    """带业务幂等的内存库存仓库。

    幂等 key = (biz_type, biz_no, sku_id)，与 stock_log 的 uk_biz 一致。
    并发安全由互斥锁保证，语义上等价于数据库行锁 + 唯一键。
    """

    def __init__(self) -> None:
        self._mutex = threading.Lock()
        self._states: dict[int, StockState] = {}
        self._applied: set[tuple[str, str, int]] = set()

    def init_sku(self, sku_id: int, total: int) -> None:
        with self._mutex:
            self._states[sku_id] = StockState(total=total)

    def get(self, sku_id: int) -> StockState:
        with self._mutex:
            return self._states[sku_id]

    def _apply(self, sku_id: int, biz_type: str, biz_no: str, fn) -> StockState:
        key = (biz_type, biz_no, sku_id)
        with self._mutex:
            if key in self._applied:          # 幂等：重复请求直接返回当前状态
                return self._states[sku_id]
            new_state = fn(self._states[sku_id])
            self._states[sku_id] = new_state
            self._applied.add(key)
            return new_state

    def lock(self, sku_id: int, qty: int, biz_no: str) -> StockState:
        return self._apply(sku_id, "ORDER_LOCK", biz_no, lambda s: s.lock(qty))

    def unlock(self, sku_id: int, qty: int, biz_no: str) -> StockState:
        return self._apply(sku_id, "ORDER_CANCEL", biz_no, lambda s: s.unlock(qty))

    def pay(self, sku_id: int, qty: int, biz_no: str) -> StockState:
        return self._apply(sku_id, "ORDER_PAY", biz_no, lambda s: s.sell(qty))

    def refund(self, sku_id: int, qty: int, biz_no: str) -> StockState:
        """退款回补。biz_type 与真库 stock_log 的 AFTER_SALE_RETURN 对齐。"""
        return self._apply(sku_id, "AFTER_SALE_RETURN", biz_no,
                           lambda s: s.release_sold(qty))

    def exchange_out(self, sku_id: int, qty: int, biz_no: str) -> StockState:
        """换货新件出库。与真库 stock_log 的 EXCHANGE_OUT 对齐。"""
        return self._apply(sku_id, "EXCHANGE_OUT", biz_no,
                           lambda s: s.ship_exchange(qty))
