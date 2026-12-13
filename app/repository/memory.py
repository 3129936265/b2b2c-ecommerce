# -*- coding: utf-8 -*-
"""内存仓储实现。

用途：
  1. 单元测试 / 端到端测试（无需 MySQL）
  2. 无依赖环境下的本地演示

语义上与 MySQL 实现保持一致：
  - try_lock_stock 按 (sku, biz_no) 幂等
  - cas_status 是"比较并设置"，并发只有一个成功
"""
from __future__ import annotations

import dataclasses
import threading
from datetime import datetime, timedelta

from app.domain.inventory import InMemoryStockStore, InsufficientStock, StockInvariantError

from app.domain.after_sale import AfterSaleStatus
from app.domain.state_machine import SubStatus

from .base import (
    AddressRecord, DuplicateAfterSale, DuplicateOrder, OrderRecord, OutboxEvent,
    Receiver, SkuSnapshot, SubStatusConflict,
)

__all__ = ["MemoryRepository"]


class MemoryRepository:
    def __init__(self) -> None:
        self._mutex = threading.RLock()
        self._skus: dict[int, SkuSnapshot] = {}
        self._stock = InMemoryStockStore()
        self._orders: dict[str, OrderRecord] = {}
        self._client_tokens: dict[tuple[int, str], str] = {}
        self._outbox: list[OutboxEvent] = []
        self._seq: dict[str, int] = {}
        self._lock_biz: dict[tuple[int, str], int] = {}   # (sku_id, biz_no) -> qty，用于释放
        self._addresses: dict[int, AddressRecord] = {}
        self._address_seq = 0
        self._outbox_seq = 0
        self._outbox_done: set[int] = set()
        # event_id -> 租约到期时间。到点还没标记结果 = 认领者已死，可被重新认领
        self._outbox_claimed: dict[int, datetime] = {}
        self._outbox_next: dict[int, datetime] = {}
        self._consumed: set[tuple[str, str]] = set()
        # 子单状态与履约时间。真库是 sub_order 的两列，这里用字典模拟，
        # 保证"确认收货/售后期完成"两条流程在内存实现里语义完全一致。
        self._sub_status: dict[str, int] = {}
        self._sub_shipped: dict[str, datetime] = {}
        self._sub_received: dict[str, datetime] = {}
        self._sub_completed: dict[str, datetime] = {}
        # 售后退款。真库是 after_sale / refund 两张表，这里用字典保持同样的语义：
        # 同一子单只能有一个 ACTIVE 工单，一个工单只能有一张退款单。
        self._after_sales: dict[str, dict] = {}
        self._refunds: dict[str, dict] = {}
        # 按件明细按工单号存，和 after_sale_item 表一一对应
        self._after_sale_items: dict[str, list[dict]] = {}

    # ---------------- 测试/演示数据装配 ----------------
    def add_sku(self, sku: SkuSnapshot) -> None:
        with self._mutex:
            self._skus[sku.sku_id] = sku
            self._stock.init_sku(sku.sku_id, sku.stock_total)

    # ---------------- 商品 ----------------
    def get_sku(self, sku_id: int) -> SkuSnapshot | None:
        return self._skus.get(sku_id)

    # ---------------- 库存 ----------------
    def try_lock_stock(self, sku_id: int, qty: int, biz_no: str) -> bool:
        try:
            self._stock.lock(sku_id, qty, biz_no)
        except InsufficientStock:
            return False
        with self._mutex:
            self._lock_biz[(sku_id, biz_no)] = qty
        return True

    def release_stock(self, sku_id: int, qty: int, biz_no: str) -> None:
        with self._mutex:
            locked_qty = self._lock_biz.pop((sku_id, biz_no), None)
        # 幂等：没锁过就直接返回（重复释放不能报错，否则补偿会失败）
        if locked_qty is None:
            return
        try:
            self._stock.unlock(sku_id, locked_qty, biz_no)
        except StockInvariantError:
            pass

    def settle_stock(self, sku_id: int, qty: int, biz_no: str) -> None:
        """支付成功：locked -> sold，幂等。数量以锁定记录为准。"""
        with self._mutex:
            real = self._lock_biz.pop((sku_id, biz_no), None)
        if real is None:
            raise ValueError(f"缺少锁定流水，无法转已售：sku={sku_id} biz={biz_no}")
        self._stock.pay(sku_id, real, biz_no)

    def get_stock(self, sku_id: int) -> tuple[int, int, int]:
        st = self._stock.get(sku_id)
        return st.total, st.locked, st.sold

    # ---------------- 订单 ----------------
    def find_by_client_token(self, buyer_id: int, client_token: str) -> OrderRecord | None:
        with self._mutex:
            no = self._client_tokens.get((buyer_id, client_token))
            return self._orders.get(no) if no else None

    def save_order(self, order: OrderRecord) -> None:
        # 模拟 DB 的 uk_client_token 唯一键：并发重复下单只有一个能落库
        with self._mutex:
            key = (order.buyer_id, order.client_token)
            existing = self._client_tokens.get(key)
            if existing is not None and existing != order.order_no:
                raise DuplicateOrder(existing)
            self._orders[order.order_no] = order
            self._client_tokens[key] = order.order_no
            for no in order.sub_nos():
                self._sub_status.setdefault(no, 10)

    def get_order(self, order_no: str) -> OrderRecord | None:
        return self._orders.get(order_no)

    def get_receiver(self, order_no: str) -> Receiver | None:
        order = self._orders.get(order_no)
        return order.receiver if order is not None else None

    # ---------------- 地址簿 ----------------
    def add_address(self, addr: AddressRecord) -> int:
        with self._mutex:
            self._address_seq += 1
            new_id = self._address_seq
            if addr.is_default:
                # 默认地址唯一：与 MySQL 实现保持同样的降级语义
                for aid, a in list(self._addresses.items()):
                    if a.buyer_id == addr.buyer_id and a.is_default:
                        self._addresses[aid] = AddressRecord(**{**a.__dict__, "is_default": False})
            self._addresses[new_id] = AddressRecord(
                **{**addr.__dict__, "address_id": new_id,
                   "created_at": addr.created_at or datetime.now()}
            )
            return new_id

    def list_addresses(self, buyer_id: int) -> list[AddressRecord]:
        with self._mutex:
            rows = [a for a in self._addresses.values() if a.buyer_id == buyer_id]
        return sorted(rows, key=lambda a: (not a.is_default, -(a.address_id)))

    def get_address(self, address_id: int, buyer_id: int) -> AddressRecord | None:
        with self._mutex:
            a = self._addresses.get(address_id)
        # 越权一律当作不存在，不暴露其他人的地址是否存在
        return a if a is not None and a.buyer_id == buyer_id else None

    def delete_address(self, address_id: int, buyer_id: int) -> bool:
        with self._mutex:
            a = self._addresses.get(address_id)
            if a is None or a.buyer_id != buyer_id:
                return False
            del self._addresses[address_id]
            return True

    def update_address(self, addr: AddressRecord) -> bool:
        with self._mutex:
            old = self._addresses.get(addr.address_id)
            if old is None or old.buyer_id != addr.buyer_id:
                return False
            if addr.is_default:
                for aid, a in list(self._addresses.items()):
                    if a.buyer_id == addr.buyer_id and a.is_default and aid != addr.address_id:
                        self._addresses[aid] = AddressRecord(**{**a.__dict__, "is_default": False})
            self._addresses[addr.address_id] = addr
            return True

    def mark_paid(self, order_no: str, from_status: int, paid_at: datetime) -> bool:
        """支付成功：只做父单 CAS + paid_at。

        库存转已售由 pay_order_mock 编排后调用 settle_stock（与 MySQL 实现一致：
        仓储方法只负责一件事，编排在服务层）。内存实现不追踪子单状态，
        真库会在 mark_paid 内部级联子单 10→20。
        """
        with self._mutex:
            order = self._orders.get(order_no)
            if order is None or order.status != from_status:
                return False
            order.status = 20
            order.paid_at = paid_at
            # 级联子单 10 -> 20：真库在 mark_paid 的同一事务里做，语义必须一致
            for no in order.sub_nos():
                if self._sub_status.get(no) == 10:
                    self._sub_status[no] = 20
            return True

    def cas_status(self, order_no: str, from_status: int, to_status: int) -> bool:
        with self._mutex:
            order = self._orders.get(order_no)
            if order is None or order.status != from_status:
                return False
            order.status = to_status
            if int(to_status) == 60:   # 父单取消：级联关闭未履约的子单
                for no in order.sub_nos():
                    if self._sub_status.get(no) in (10, 20, 30):
                        self._sub_status[no] = 70
            return True

    # ---------------- 履约：确认收货 / 售后期完成 ----------------
    def subs_of_parent(self, parent_order_no: str) -> list[dict]:
        with self._mutex:
            order = self._orders.get(parent_order_no)
            if order is None:
                return []
            return [{"sub_order_no": no, "status": self._sub_status.get(no, 10),
                     "merchant_id": s.merchant_id}
                    for no, s in zip(order.sub_nos(), order.subs)]

    def receive_sub_orders(self, parent_order_no: str, *, buyer_id: int,
                           from_statuses: list[int],
                           now: datetime | None = None) -> list[str]:
        now = now or datetime.now()
        frm = {int(s) for s in from_statuses}
        with self._mutex:
            order = self._orders.get(parent_order_no)
            if order is None or order.buyer_id != buyer_id:
                return []
            hit = [no for no in order.sub_nos() if self._sub_status.get(no) in frm]
            for no in hit:
                self._sub_status[no] = 50
                self._sub_received[no] = now
            return hit

    def get_parent_status(self, parent_order_no: str) -> int | None:
        with self._mutex:
            order = self._orders.get(parent_order_no)
            return order.status if order is not None else None

    def cas_parent_status(self, parent_order_no: str, from_status: int,
                          to_status: int) -> bool:
        return self.cas_status(parent_order_no, from_status, to_status)

    def expired_received_subs(self, cutoff: datetime,
                              limit: int = 200) -> list[dict]:
        with self._mutex:
            hit = [(self._parent_of(no), no) for no, at in self._sub_received.items()
                   if self._sub_status.get(no) == 50 and at <= cutoff]
            hit.sort(key=lambda p: self._sub_received[p[1]])
            return [{"sub_order_no": no, "parent_order_no": parent}
                    for parent, no in hit[:limit]]

    def _parent_of(self, sub_order_no: str) -> str:
        for order_no, order in self._orders.items():
            if sub_order_no in order.sub_nos():
                return order_no
        return ""

    def complete_sub_order(self, sub_order_no: str, *, from_statuses: list[int],
                           now: datetime | None = None) -> bool:
        now = now or datetime.now()
        with self._mutex:
            if self._sub_status.get(sub_order_no) not in {int(s) for s in from_statuses}:
                return False
            self._sub_status[sub_order_no] = 60
            self._sub_completed[sub_order_no] = now
            return True

    # 测试辅助：内存实现没有商家发货的写入口，用它把子单推到指定状态
    def set_sub_status(self, sub_order_no: str, status: int,
                       at: datetime | None = None) -> None:
        with self._mutex:
            self._sub_status[sub_order_no] = int(status)
            if int(status) == 40:
                # 发货时间决定了"退货要不要回补库存"，必须留痕
                self._sub_shipped[sub_order_no] = at or datetime.now()
                self._sub_received.pop(sub_order_no, None)

    # ---------------- Outbox ----------------
    def add_outbox(self, event: OutboxEvent) -> None:
        with self._mutex:
            self._outbox_seq += 1
            # 落库实现会由自增主键回填 event_id，这里模拟同样的行为
            self._outbox.append(
                dataclasses.replace(event, event_id=event.event_id or self._outbox_seq)
            )

    def pending_outbox(self, limit: int = 100) -> list[OutboxEvent]:
        now = datetime.now()
        with self._mutex:
            return [e for e in self._outbox
                    if e.event_id not in self._outbox_done
                    and self._outbox_next.get(e.event_id, now) <= now][:limit]

    def claim_outbox(self, limit: int = 100, *, lease_seconds: int = 60) -> list[OutboxEvent]:
        """认领一批事件。租约到期的"投递中"会被重新认领——与 MySQL 版语义一致。

        内存版没有真正的进程崩溃，但测试需要能构造"认领后没标记结果"这个
        状态（把租约时间拨到过去），否则这条最关键的重投路径永远测不到。
        """
        now = datetime.now()
        lease_until = now + timedelta(seconds=lease_seconds)
        with self._mutex:
            claimed = [
                e for e in self._outbox
                if e.event_id not in self._outbox_done
                and self._outbox_claimed.get(e.event_id, now) <= now
                and self._outbox_next.get(e.event_id, now) <= now
            ][:limit]
            for e in claimed:
                self._outbox_claimed[e.event_id] = lease_until
            return claimed

    def mark_outbox_delivered(self, event_id: int) -> None:
        with self._mutex:
            self._outbox_done.add(event_id)
            self._outbox_claimed.pop(event_id, None)

    def mark_outbox_failed(self, event_id: int, retry_count: int,
                           next_retry_at: datetime) -> None:
        with self._mutex:
            self._outbox_claimed.pop(event_id, None)
            # 退避：到点之前不参与认领（与 MySQL 的 next_retry_at 语义一致）
            self._outbox_next[event_id] = next_retry_at
            for i, e in enumerate(self._outbox):
                if e.event_id == event_id:
                    self._outbox[i] = dataclasses.replace(e, retry_count=retry_count)

    # ---------------- 超时关单 ----------------
    def expired_order_nos(self, limit: int = 100, *,
                          now: datetime | None = None) -> list[str]:
        now = now or datetime.now()
        with self._mutex:
            rows = [o.order_no for o in self._orders.values()
                    if o.status == 10 and o.expire_at <= now]
        return sorted(rows)[:limit]

    # ---------------- 消费幂等 ----------------
    def record_consumed(self, message_id: str, consumer: str) -> bool:
        with self._mutex:
            key = (message_id, consumer)
            if key in self._consumed:
                return False
            self._consumed.add(key)
            return True

    # ---------------- 售后退款 ----------------
    def get_sub_order(self, sub_order_no: str) -> dict | None:
        with self._mutex:
            for order in self._orders.values():
                for draft in order.subs:
                    no = draft.sub_order_no or (
                        f"{order.order_no}-{order.subs.index(draft) + 1}")
                    if no != sub_order_no:
                        continue
                    refunded = sum(r["amount"] for r in self._refunds.values()
                                   if r["sub_order_no"] == sub_order_no
                                   and r["status"] == 1)
                    return {
                        "sub_order_no": no,
                        "parent_order_no": order.order_no,
                        "merchant_id": draft.merchant_id,
                        "buyer_id": order.buyer_id,
                        "pay_amount": draft.pay_amount,
                        "commission_amount": draft.commission_amount,
                        "merchant_receivable": draft.merchant_receivable,
                        "status": self._sub_status.get(no, 10),
                        "shipped_at": self._sub_shipped.get(no),
                        "received_at": self._sub_received.get(no),
                        "completed_at": self._sub_completed.get(no),
                        "refunded_amount": refunded,
                        "items": [{"sku_id": ln.sku_id, "qty": ln.qty,
                                   "amount": ln.amount, "sku_no": ln.sku_no,
                                   "title": ln.title, "spec_text": ln.spec_text}
                                  for ln in draft.lines],
                    }
        return None

    def create_after_sale(self, ticket: dict, *, now: datetime | None = None) -> None:
        now = now or datetime.now()
        with self._mutex:
            for t in self._after_sales.values():
                if t["sub_order_no"] == ticket["sub_order_no"] \
                        and t["active_key"] == "ACTIVE":
                    raise DuplicateAfterSale(ticket["sub_order_no"])
            if self._sub_status.get(ticket["sub_order_no"]) != \
                    int(ticket["sub_status_before"]):
                raise SubStatusConflict(ticket["sub_order_no"],
                                        int(ticket["sub_status_before"]))
            row = dict(ticket)
            row.pop("items", None)
            row.update({
                "status": int(ticket["status"]), "type": int(ticket["type"]),
                "active_key": "ACTIVE", "reject_reason": "", "return_company": "",
                "return_no": "", "refund_no": None, "refund_amount": 0,
                "applied_at": now, "audited_at": None, "audit_source": 1,
                "exchange_sku_id": ticket.get("exchange_sku_id"),
                "exchange_qty": int(ticket.get("exchange_qty") or 0),
                "exchange_shipped_at": None, "exchange_express_company": "",
                "exchange_tracking_no": "",
                "returned_at": None,
                "received_at": None, "finished_at": None,
                "created_at": now, "updated_at": now,
            })
            self._after_sales[row["after_sale_no"]] = row
            self._after_sale_items[row["after_sale_no"]] = [
                # 补 sub_order_no：占用量按子单隔离，否则同一买家在不同子单
                # 买同一个 SKU 时会互相吃掉退件额度
                dict(it, sub_order_no=row["sub_order_no"])
                for it in (ticket.get("items") or [])]
            self._sub_status[row["sub_order_no"]] = int(SubStatus.REFUNDING)
            self.add_outbox(OutboxEvent(
                event_type="after_sale.applied", aggregate_id=row["after_sale_no"],
                payload={"after_sale_no": row["after_sale_no"],
                         "sub_order_no": row["sub_order_no"],
                         "type": row["type"],
                         "apply_amount": row["apply_amount"],
                         "merchant_id": row["merchant_id"]}))

    def get_after_sale(self, after_sale_no: str) -> dict | None:
        with self._mutex:
            row = self._after_sales.get(after_sale_no)
            if row is None:
                return None
            out = dict(row)
            out["items"] = [dict(it) for it in
                            self._after_sale_items.get(after_sale_no, [])]
            return out

    def item_occupied_qty(self, sub_order_no: str) -> dict[int, int]:
        """各 SKU 已被占用的退件数（已退成功 + 进行中，不含驳回/撤销）。"""
        with self._mutex:
            out: dict[int, int] = {}
            for no, items in self._after_sale_items.items():
                row = self._after_sales.get(no)
                if row is None or row["status"] in (60, 70):
                    continue
                for it in items:
                    if it.get("sub_order_no") not in (None, sub_order_no):
                        continue
                    sku_id = int(it["sku_id"])
                    out[sku_id] = out.get(sku_id, 0) + int(it["qty"])
            return out

    def expired_pending_after_sales(self, cutoff: datetime,
                                    limit: int = 200) -> list[dict]:
        """待审核超时的工单，语义与 MySQL 版一致（按 applied_at 升序取前 limit 条）。"""
        with self._mutex:
            rows = [dict(r) for r in self._after_sales.values()
                    if r["status"] == int(AfterSaleStatus.PENDING_AUDIT)
                    and r["applied_at"] <= cutoff]
        rows.sort(key=lambda r: r["applied_at"])
        return [{"after_sale_no": r["after_sale_no"],
                 "merchant_id": int(r["merchant_id"]),
                 "type": int(r["type"]),
                 "apply_amount": int(r["apply_amount"]),
                 "applied_at": r["applied_at"]} for r in rows[:limit]]

    def list_after_sales(self, *, buyer_id: int | None = None,
                         merchant_id: int | None = None,
                         status: int | None = None,
                         sub_order_no: str | None = None,
                         page: int = 1, size: int = 20) -> tuple[list[dict], int]:
        with self._mutex:
            rows = [dict(r) for r in self._after_sales.values()
                    if (buyer_id is None or r["buyer_id"] == buyer_id)
                    and (merchant_id is None or r["merchant_id"] == merchant_id)
                    and (status is None or r["status"] == int(status))
                    and (not sub_order_no or r["sub_order_no"] == sub_order_no)]
        rows.sort(key=lambda r: r["created_at"], reverse=True)
        return rows[(page - 1) * size: page * size], len(rows)

    def cas_after_sale(self, after_sale_no: str, *, from_status: int, to_status: int,
                       patch: dict | None = None, close: bool = False,
                       now: datetime | None = None) -> bool:
        now = now or datetime.now()
        with self._mutex:
            row = self._after_sales.get(after_sale_no)
            if row is None or row["status"] != int(from_status):
                return False
            row["status"] = int(to_status)
            row["updated_at"] = now
            for k, v in (patch or {}).items():
                if k not in ("reject_reason", "return_company", "return_no",
                             "refund_no", "refund_amount", "audited_at",
                             "audit_source", "exchange_sku_id", "exchange_qty",
                             "exchange_shipped_at", "exchange_express_company",
                             "exchange_tracking_no", "returned_at", "received_at",
                             "finished_at"):
                    raise ValueError(f"不支持的售后字段：{k}")
                row[k] = v
            if close:
                row["active_key"] = f"CLOSED#{after_sale_no}"
            return True

    def execute_refund(self, after_sale_no: str, *, refund_no: str, amount: int,
                       final_sub_status: int, merchant_id: int, buyer_id: int,
                       sub_order_no: str, parent_order_no: str,
                       now: datetime | None = None) -> dict:
        now = now or datetime.now()
        with self._mutex:
            row = self._after_sales.get(after_sale_no)
            if row is None:
                return {"ok": False, "reason": "NOT_FOUND"}
            if row["status"] == int(AfterSaleStatus.FINISHED):
                return {"ok": True, "duplicate": True, "amount": row["refund_amount"]}
            if row["status"] != int(AfterSaleStatus.REFUNDING):
                return {"ok": False, "reason": "BAD_STATUS", "status": row["status"]}
            if self._sub_status.get(sub_order_no) != int(SubStatus.REFUNDING):
                return {"ok": False, "reason": "SUB_STATUS_CHANGED"}

            self._refunds[refund_no] = {
                "refund_no": refund_no, "after_sale_no": after_sale_no,
                "sub_order_no": sub_order_no, "parent_order_no": parent_order_no,
                "merchant_id": merchant_id, "buyer_id": buyer_id,
                "amount": int(amount), "channel": 1, "status": 1,
                "requested_at": now, "finished_at": now,
            }
            row.update({"status": int(AfterSaleStatus.FINISHED),
                        "refund_amount": int(amount), "refund_no": refund_no,
                        "finished_at": now, "updated_at": now,
                        "active_key": f"CLOSED#{after_sale_no}"})
            self._sub_status[sub_order_no] = int(final_sub_status)
            self.add_outbox(OutboxEvent(
                event_type="after_sale.refunded", aggregate_id=after_sale_no,
                payload={"after_sale_no": after_sale_no, "refund_no": refund_no,
                         "sub_order_no": sub_order_no,
                         "parent_order_no": parent_order_no,
                         "amount": int(amount), "buyer_id": buyer_id,
                         "merchant_id": merchant_id}))
            return {"ok": True, "duplicate": False, "amount": int(amount),
                    "refund_no": refund_no}

    def revert_sub_status(self, sub_order_no: str, *, from_status: int, to_status: int,
                          remark: str = "", operator_id: int = 0,
                          now: datetime | None = None) -> bool:
        with self._mutex:
            if self._sub_status.get(sub_order_no) != int(from_status):
                return False
            self._sub_status[sub_order_no] = int(to_status)
            return True

    def restore_stock(self, sku_id: int, qty: int, biz_no: str) -> None:
        """退款回补：只动 sold，不动 total。幂等 key 与真库流水类型一致。"""
        if qty <= 0:
            return
        try:
            self._stock.refund(sku_id, qty, biz_no)
        except InsufficientStock:
            pass

    def deduct_stock_exchange(self, sku_id: int, qty: int, biz_no: str) -> None:
        """换货新件出库：sold += qty，可售量不足抛异常（与真库一致）。"""
        if qty <= 0:
            return
        self._stock.exchange_out(sku_id, qty, biz_no)

    def execute_exchange(self, after_sale_no: str, *, exchange_sku_id: int,
                         exchange_qty: int, express_company: str, tracking_no: str,
                         merchant_id: int, buyer_id: int, sub_order_no: str,
                         parent_order_no: str, sub_status_to: int,
                         now: datetime | None = None) -> dict:
        """发出换货。语义与 MySQL 版逐条对齐（缺货回滚、已完成幂等）。"""
        now = now or datetime.now()
        with self._mutex:
            row = self._after_sales.get(after_sale_no)
            if row is None:
                return {"ok": False, "reason": "NOT_FOUND"}
            if row["status"] == int(AfterSaleStatus.FINISHED):
                return {"ok": True, "duplicate": True}
            if row["status"] != int(AfterSaleStatus.WAIT_SHIP_EXCHANGE):
                return {"ok": False, "reason": "BAD_STATUS", "status": row["status"]}
            if self._sub_status.get(sub_order_no) != int(SubStatus.REFUNDING):
                return {"ok": False, "reason": "SUB_STATUS_CHANGED"}

            sku_id = int(row.get("exchange_sku_id") or exchange_sku_id)
            qty = int(row.get("exchange_qty") or exchange_qty)
            try:
                self._stock.exchange_out(sku_id, qty, after_sale_no)
            except InsufficientStock:
                return {"ok": False, "reason": "NO_STOCK", "sku_id": sku_id}

            row.update({
                "status": int(AfterSaleStatus.FINISHED),
                "exchange_shipped_at": now,
                "exchange_express_company": express_company,
                "exchange_tracking_no": tracking_no,
                "finished_at": now, "updated_at": now,
                "active_key": f"CLOSED#{after_sale_no}",
            })
            self._sub_status[sub_order_no] = int(sub_status_to)
            self.add_outbox(OutboxEvent(
                event_type="after_sale.exchanged", aggregate_id=after_sale_no,
                payload={"after_sale_no": after_sale_no,
                         "sub_order_no": sub_order_no,
                         "parent_order_no": parent_order_no,
                         "exchange_sku_id": sku_id, "exchange_qty": qty,
                         "tracking_no": tracking_no,
                         "buyer_id": buyer_id, "merchant_id": merchant_id}))
            return {"ok": True, "duplicate": False, "sku_id": sku_id, "qty": qty}

    # ---------------- 号段 ----------------
    def next_no(self, prefix: str) -> str:
        day = datetime.now().strftime("%Y%m%d")
        with self._mutex:
            key = f"{prefix}{day}"
            self._seq[key] = self._seq.get(key, 0) + 1
            return f"{key}{self._seq[key]:06d}"

    def next_order_no(self) -> str:
        return self.next_no("PO")
