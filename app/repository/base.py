# -*- coding: utf-8 -*-
"""仓储接口与实体。

服务层只依赖这里的 Protocol，不依赖具体实现。
好处：
  - 现在没有 MySQL 驱动，也能用 MemoryRepository 跑通全流程
  - 依赖到位后换成 MySQLRepository，业务代码一行不改
  - 单测不需要数据库
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol

from app.domain.split import SubOrderDraft

__all__ = [
    "SkuSnapshot", "OrderRecord", "OutboxEvent", "Repository",
    "DuplicateOrder", "DuplicateAfterSale", "SubStatusConflict",
    "Receiver", "AddressRecord",
]


class DuplicateOrder(Exception):
    """client_token 已存在，返回已有订单而不是报错。"""
    def __init__(self, order_no: str):
        self.order_no = order_no
        super().__init__(f"重复下单，已有订单 {order_no}")


class DuplicateAfterSale(Exception):
    """同一子单已有进行中的售后工单。

    用异常而不是返回值表达"挡下了"，是因为这个约束由 DB 唯一键兜底：
    MySQL 抛 IntegrityError，内存实现也要抛同一个异常，服务层才只需要处理一种情况。
    """

    def __init__(self, sub_order_no: str):
        self.sub_order_no = sub_order_no
        super().__init__(f"子单 {sub_order_no} 已有进行中的售后工单")


class SubStatusConflict(Exception):
    """子单状态已被别的动作改掉（并发），本次操作放弃。"""

    def __init__(self, sub_order_no: str, expected: int):
        self.sub_order_no = sub_order_no
        self.expected = expected
        super().__init__(f"子单 {sub_order_no} 状态已不是 {expected}")


@dataclass(frozen=True)
class SkuSnapshot:
    """下单时读取的 SKU 快照（价格/标题以此刻为准，之后不再变）。"""
    sku_id: int
    spu_id: int
    merchant_id: int
    sku_no: str
    title: str
    spec_text: str
    image: str
    price: int
    status: int          # 1 启用
    stock_total: int = 0
    stock_locked: int = 0
    stock_sold: int = 0

    @property
    def available(self) -> int:
        return self.stock_total - self.stock_locked - self.stock_sold


@dataclass(frozen=True)
class Receiver:
    """收件人。下单时冻结进 order_receiver，之后与地址簿彻底解耦。"""
    receiver_name: str
    phone: str
    province: str
    city: str
    district: str
    detail: str

    def full_address(self) -> str:
        return f"{self.province}{self.city}{self.district}{self.detail}"

    def masked(self) -> dict:
        """展示用：手机号中段脱敏（列表页/非本人视角不该看到完整号码）。"""
        p = self.phone
        masked = p if len(p) < 7 else f"{p[:3]}****{p[-4:]}"
        return {
            "receiver_name": self.receiver_name,
            "phone": masked,
            "province": self.province,
            "city": self.city,
            "district": self.district,
            "detail": self.detail,
            "full_address": self.full_address(),
        }


@dataclass(frozen=True)
class AddressRecord:
    """地址簿条目。id=0 表示尚未落库。"""
    buyer_id: int
    receiver_name: str
    phone: str
    province: str
    city: str
    district: str = ""
    detail: str = ""
    is_default: bool = False
    address_id: int = 0
    created_at: datetime | None = None

    def to_receiver(self) -> Receiver:
        return Receiver(
            receiver_name=self.receiver_name, phone=self.phone,
            province=self.province, city=self.city,
            district=self.district, detail=self.detail,
        )


@dataclass
class OrderRecord:
    order_no: str
    buyer_id: int
    client_token: str
    goods_amount: int
    discount_amount: int
    freight_amount: int
    pay_amount: int
    status: int
    subs: list[SubOrderDraft]
    expire_at: datetime
    created_at: datetime
    paid_at: datetime | None = None
    remark: str = ""
    receiver: Receiver | None = None      # 下单时快照，老订单可为空

    def sub_nos(self) -> list[str]:
        return [s.sub_order_no or f"{self.order_no}-{i + 1}" for i, s in enumerate(self.subs)]


@dataclass(frozen=True)
class OutboxEvent:
    event_type: str
    aggregate_id: str
    payload: dict
    created_at: datetime = field(default_factory=datetime.now)
    # 事件主键。投递状态必须按 id 更新而不是 aggregate_id——
    # 同一个订单会产生 order.created / order.cancelled 多条事件，
    # 用 aggregate_id 标记会把整组一起标成已投递（漏投且很难发现）。
    event_id: int = 0
    retry_count: int = 0

    @property
    def message_id(self) -> str:
        """消费端的幂等键。没有 id（内存构造的未落库事件）时退化为时间戳+类型。"""
        if self.event_id:
            return f"outbox:{self.event_id}"
        return f"{self.event_type}:{self.aggregate_id}:{self.created_at.isoformat()}"


class Repository(Protocol):
    """数据访问契约。生产实现见 mysql.py，测试实现见 memory.py。"""

    # ---- 商品 ----
    def get_sku(self, sku_id: int) -> SkuSnapshot | None: ...

    # ---- 库存 ----
    def try_lock_stock(self, sku_id: int, qty: int, biz_no: str) -> bool:
        """原子预扣。返回 False 表示库存不足；同一 biz_no 重复调用必须幂等。"""
        ...

    def release_stock(self, sku_id: int, qty: int, biz_no: str) -> None: ...

    def get_stock(self, sku_id: int) -> tuple[int, int, int]:
        """返回 (total, locked, sold)。"""
        ...

    # ---- 订单 ----
    def find_by_client_token(self, buyer_id: int, client_token: str) -> OrderRecord | None: ...

    def save_order(self, order: OrderRecord) -> None: ...

    def get_order(self, order_no: str) -> OrderRecord | None: ...

    def cas_status(self, order_no: str, from_status: int, to_status: int) -> bool:
        """CAS 更新状态：影响 0 行返回 False（并发冲突或状态已变）。"""
        ...

    def get_receiver(self, order_no: str) -> Receiver | None:
        """读订单收件人快照。注意：绝不能在这里回查地址簿。"""
        ...

    # ---- 地址簿 ----
    def add_address(self, addr: AddressRecord) -> int:
        """新增地址，返回新 id。is_default=True 时要把同买家其它地址降级。"""
        ...

    def list_addresses(self, buyer_id: int) -> list[AddressRecord]: ...

    def get_address(self, address_id: int, buyer_id: int) -> AddressRecord | None:
        """必须带 buyer_id 过滤，否则会越权读到别人的地址。"""
        ...

    def delete_address(self, address_id: int, buyer_id: int) -> bool: ...

    def update_address(self, addr: AddressRecord) -> bool:
        """整条覆盖更新（含 is_default）。返回 False 表示地址不存在或不属于该买家。"""
        ...

    # ---- 消费幂等 ----
    def record_consumed(self, message_id: str, consumer: str) -> bool:
        """记录一条消息已被某个消费者处理。返回 False 表示重复消费（应跳过）。"""
        ...

    # ---- Outbox ----
    def add_outbox(self, event: OutboxEvent) -> None: ...

    def pending_outbox(self, limit: int = 100) -> list[OutboxEvent]: ...

    def claim_outbox(self, limit: int = 100, *, lease_seconds: int = 60) -> list[OutboxEvent]:
        """原子认领一批待投递事件（status 0/租约过期 → 3 投递中），返回认领到的。

        多实例部署时靠 FOR UPDATE SKIP LOCKED 保证同一事件只会被一个 Worker 认领；
        认领后进程崩溃也不会永久卡住：租约到期后会被重新认领（至少一次投递）。
        """
        ...

    def mark_outbox_delivered(self, event_id: int) -> None:
        """按事件 id 标记已投递。不要按 aggregate_id，否则同类多事件会被一起标记。"""
        ...

    def mark_outbox_failed(self, event_id: int, retry_count: int,
                           next_retry_at: datetime) -> None: ...

    # ---- 超时关单 ----
    def expired_order_nos(self, limit: int = 100, *, now: datetime | None = None) -> list[str]:
        """待支付且已过 expire_at 的父单号。只查不锁：取消动作靠父单 CAS 保护。"""
        ...

    # ---- 履约：买家确认收货 / 售后期到期完成 ----
    def subs_of_parent(self, parent_order_no: str) -> list[dict]:
        """父单下所有子单的 (sub_order_no, status, merchant_id)。

        履约是子单粒度的事（不同商家各自发货），所以父单只是聚合视图，
        买家确认收货必须逐个子单 CAS，不能拿父单状态糊过去。
        """
        ...

    def receive_sub_orders(self, parent_order_no: str, *, buyer_id: int,
                           from_statuses: list[int],
                           now: datetime | None = None) -> list[str]:
        """把该父单下处于 from_statuses 的子单 CAS 成已收货(50)。

        一次批量 UPDATE 带 `status IN (...)` 条件，即可保证并发下不会重复流转；
        返回真正被改动的子单号（可能少于预期，属于正常并发结果）。
        """
        ...

    def get_parent_status(self, parent_order_no: str) -> int | None: ...

    def cas_parent_status(self, parent_order_no: str, from_status: int,
                          to_status: int) -> bool: ...

    def expired_received_subs(self, cutoff: datetime,
                              limit: int = 200) -> list[dict]:
        """已收货且收货时间 <= cutoff 的子单（售后期已过）。

        返回 [{sub_order_no, parent_order_no}]：带上父单号是为了让调用方
        完成子单后能立刻聚合父单，不必再为每个子单反查一次父单。
        """
        ...

    def complete_sub_order(self, sub_order_no: str, *, from_statuses: list[int],
                           now: datetime | None = None) -> bool:
        """子单 CAS 成已完成(60)，并写 completed_at（结算以它为起算点）。"""
        ...

    # ---- 售后退款 ----
    def get_sub_order(self, sub_order_no: str) -> dict | None:
        """子单详情 + 已退金额 + 明细行。售后判定需要的信息必须一次拿全。"""
        ...

    def create_after_sale(self, ticket: dict, *, now: datetime | None = None) -> None:
        """开工单：插工单 + 子单 CAS 到 REFUNDING，同一事务。

        重复申请抛 DuplicateAfterSale；子单状态已变抛 SubStatusConflict。
        """
        ...

    def get_after_sale(self, after_sale_no: str) -> dict | None: ...

    def item_occupied_qty(self, sub_order_no: str) -> dict[int, int]:
        """各 SKU 已被占用的退件数（已退成功 + 进行中工单，不含驳回/撤销）。"""
        ...

    def expired_pending_after_sales(self, cutoff: datetime,
                                    limit: int = 200) -> list[dict]:
        """待商家审核且申请时间 <= cutoff 的工单（商家审核已超时）。

        返回 [{after_sale_no, merchant_id, type, apply_amount, applied_at}]：
        带上 merchant_id 是为了让调用方走**商家审核那条正规路径**，
        而不是绕过去直接改状态（绕过去的路径迟早会漏掉退款执行或 outbox）。
        """
        ...

    def list_after_sales(self, *, buyer_id: int | None = None,
                         merchant_id: int | None = None,
                         status: int | None = None,
                         sub_order_no: str | None = None,
                         page: int = 1, size: int = 20) -> tuple[list[dict], int]: ...

    def cas_after_sale(self, after_sale_no: str, *, from_status: int, to_status: int,
                       patch: dict | None = None, close: bool = False,
                       now: datetime | None = None) -> bool:
        """工单状态 CAS。close=True 表示关闭（顺便释放"一单一个工单"的占位）。"""
        ...

    def execute_refund(self, after_sale_no: str, *, refund_no: str, amount: int,
                       final_sub_status: int, merchant_id: int, buyer_id: int,
                       sub_order_no: str, parent_order_no: str,
                       now: datetime | None = None) -> dict:
        """落退款单 + 工单完成 + 子单落最终状态。

        返回 {"ok": bool, "duplicate": bool, ...}：已退过的不报错、不重复退。
        """
        ...

    def restore_stock(self, sku_id: int, qty: int, biz_no: str) -> None:
        """退款回补库存（sold -= qty）。幂等。"""
        ...

    def deduct_stock_exchange(self, sku_id: int, qty: int, biz_no: str) -> None:
        """换货新件出库（sold += qty），可售量不足报错。幂等。

        与 restore_stock 方向相反，流水类型也不同（EXCHANGE_OUT），
        混在一起对账就分不清"退回"还是"发出"。
        """
        ...

    def execute_exchange(self, after_sale_no: str, *, exchange_sku_id: int,
                         exchange_qty: int, express_company: str, tracking_no: str,
                         merchant_id: int, buyer_id: int, sub_order_no: str,
                         parent_order_no: str, sub_status_to: int,
                         now: datetime | None = None) -> dict:
        """发出换货：扣新件库存 + 工单完成 + 子单回退 + outbox，同一事务。

        返回 {"ok": bool, "duplicate": bool, "reason": str}；缺货返回
        reason="NO_STOCK" 且**不留下任何副作用**（工单仍停在待发新件）。
        """
        ...

    def revert_sub_status(self, sub_order_no: str, *, from_status: int, to_status: int,
                          remark: str = "", operator_id: int = 0,
                          now: datetime | None = None) -> bool:
        """子单状态回退（售后被驳回/撤销）。

        申请售后会把子单推到 REFUNDING；驳回后必须回到申请前的状态，
        否则这笔订单既不能收货也不能完成，永久卡死。
        """
        ...

    # ---- 号段 ----
    def next_no(self, prefix: str) -> str:
        """通用发号：PO 订单 / AS 售后 / RF 退款。"""
        ...

    def next_order_no(self) -> str: ...
