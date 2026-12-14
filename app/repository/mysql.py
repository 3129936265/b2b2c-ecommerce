# -*- coding: utf-8 -*-
"""MySQL 仓储实现（SQLAlchemy Core + PyMySQL）。

设计取舍（写在这里，避免以后被"为什么不用 ORM"反复问）：
  1. 不用 ORM 全量映射 30 张表。库存和金额的 SQL 必须一眼看清加了什么锁、
     带了什么 WHERE 条件，`text()` 比 ORM 的隐式行为更安全。
  2. 每个方法自己开短事务，不做"跨方法长事务"。跨服务的一致性靠 service 层
     补偿 + 幂等流水（stock_log 的业务唯一键），而不是靠长事务。
  3. 库存扣减用条件更新，不用 version 乐观锁：
        UPDATE sku_stock SET locked = locked + n
         WHERE sku_id = ? AND total - locked - sold >= n
     影响行数 = 0 即库存不足。这是单条语句的原子判定，比"读-改-写"少一次往返，
     也不会有 ABA 问题。
  4. 幂等最后一道保险是 stock_log 的 uk_biz(biz_type, biz_no, sku_id)，
     重复请求在 DB 层直接撞唯一键，不依赖调用方是否重试。

与 MemoryRepository 语义严格对齐，两者都被 tests/test_repository_parity.py 校验。
"""
from __future__ import annotations

import json
import threading
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import bindparam, create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError

from app.domain.after_sale import AfterSaleStatus
from app.domain.split import LineDraft, SubOrderDraft
from app.domain.state_machine import ParentStatus, SubStatus

from .base import (
    AddressRecord, DuplicateAfterSale, DuplicateOrder, OrderRecord, OutboxEvent,
    Receiver, SkuSnapshot, SubStatusConflict,
)

__all__ = ["MySqlRepository", "build_engine"]

_ROW_LOCK_SUB = "ORDER_LOCK"
_ROW_LOCK_CANCEL = "ORDER_CANCEL"
_ROW_PAY = "ORDER_PAY"
# 退款回补库存的流水类型。必须和下单/支付类型区分开，否则幂等判断会互相污染
_ROW_REFUND = "AFTER_SALE_RETURN"
# 换货新件出库。必须和退款回补分开：一个加 sold 一个减 sold，
# 混在同一个 biz_type 里，对账时算不清"到底是退回还是发出"
_ROW_EXCHANGE_OUT = "EXCHANGE_OUT"


def _after_sale_row(row) -> dict:
    """售后工单行 -> dict。金额统一转 int，datetime 保持原样交给上层格式化。"""
    d = dict(row)
    for k in ("type", "status", "apply_amount", "refund_amount",
              "sub_status_before", "buyer_id", "merchant_id", "audit_source"):
        if k in d and d[k] is not None:
            d[k] = int(d[k])
    d["status_name"] = AfterSaleStatus(d["status"]).name if d.get("status") in {
        int(x) for x in AfterSaleStatus} else "UNKNOWN"
    d["type_name"] = "RETURN_GOODS" if d.get("type") == 2 else "REFUND_ONLY"
    return d


def build_engine(dsn: str, *, pool_size: int = 20, max_overflow: int = 10,
                 echo: bool = False) -> Engine:
    return create_engine(
        dsn,
        pool_size=pool_size,
        max_overflow=max_overflow,
        pool_pre_ping=True,          # 防 MySQL 8h 空闲断连后拿到死连接
        pool_recycle=1800,
        echo=echo,
        future=True,
    )


class MySqlRepository:
    """Repository Protocol 的 MySQL 实现。"""

    def __init__(self, engine: Engine, *, seq_step: int = 100) -> None:
        self._engine = engine
        self._seq_step = seq_step
        # 号段缓存：(name) -> (next_available, block_end)
        self._blocks: dict[str, tuple[int, int]] = {}
        self._seq_mutex = threading.Lock()

    # ==================================================================
    # 商品
    # ==================================================================
    def get_sku(self, sku_id: int) -> SkuSnapshot | None:
        sql = text(
            """
            SELECT k.id, k.sku_no, k.spu_id, k.merchant_id, k.spec_text,
                   k.price, k.image, k.status,
                   p.title,
                   COALESCE(s.total, 0)  AS total,
                   COALESCE(s.locked, 0) AS locked,
                   COALESCE(s.sold, 0)   AS sold
              FROM sku k
              JOIN spu p        ON p.id = k.spu_id
              LEFT JOIN sku_stock s ON s.sku_id = k.id
             WHERE k.id = :sku_id
            """
        )
        with self._engine.connect() as conn:
            r = conn.execute(sql, {"sku_id": sku_id}).mappings().first()
        if r is None:
            return None
        return SkuSnapshot(
            sku_id=r["id"],
            spu_id=r["spu_id"],
            merchant_id=r["merchant_id"],
            sku_no=r["sku_no"],
            title=r["title"],
            spec_text=r["spec_text"],
            image=r["image"],
            price=int(r["price"]),
            status=r["status"],
            stock_total=r["total"],
            stock_locked=r["locked"],
            stock_sold=r["sold"],
        )

    def list_skus(self, *, merchant_id: int | None = None) -> list[SkuSnapshot]:
        sql = "SELECT id FROM sku"
        params: dict = {}
        if merchant_id is not None:
            sql += " WHERE merchant_id = :mid"
            params["mid"] = merchant_id
        sql += " ORDER BY id"
        with self._engine.connect() as conn:
            ids = [r[0] for r in conn.execute(text(sql), params)]
        out = []
        for sid in ids:
            snap = self.get_sku(sid)
            if snap is not None:
                out.append(snap)
        return out

    # ==================================================================
    # 库存
    # ==================================================================
    def try_lock_stock(self, sku_id: int, qty: int, biz_no: str) -> bool:
        """原子预扣。返回 False = 库存不足。同一 (sku, biz_no) 重复调用幂等。"""
        if qty <= 0:
            raise ValueError(f"预扣数量必须为正：sku={sku_id} qty={qty}")
        now = datetime.now()

        with self._engine.connect() as conn:
            trans = conn.begin()
            try:
                # ① 幂等前置检查：已有 LOCK 流水 = 已经扣过，直接成功
                dup = conn.execute(
                    text(
                        "SELECT 1 FROM stock_log "
                        " WHERE biz_type = :t AND biz_no = :b AND sku_id = :s LIMIT 1"
                    ),
                    {"t": _ROW_LOCK_SUB, "b": biz_no, "s": sku_id},
                ).first()
                if dup is not None:
                    trans.commit()
                    return True

                # ② 条件更新：库存够才加锁，一条语句完成"判断 + 扣减"
                res = conn.execute(
                    text(
                        """
                        UPDATE sku_stock
                           SET locked = locked + :q, updated_at = :now
                         WHERE sku_id = :s
                           AND total - locked - sold >= :q
                        """
                    ),
                    {"q": qty, "s": sku_id, "now": now},
                )
                if res.rowcount == 0:
                    # 库存不足 或 SKU 无库存记录；回滚掉空事务，不动数据
                    trans.rollback()
                    return False

                # ③ 流水落库（biz_no 是幂等最后一道闸）
                conn.execute(
                    text(
                        """
                        INSERT INTO stock_log
                            (sku_id, merchant_id, biz_type, biz_no,
                             delta_total, delta_locked, delta_sold, created_at)
                        SELECT :s, merchant_id, :t, :b, 0, :q, 0, :now
                          FROM sku_stock WHERE sku_id = :s
                        """
                    ),
                    {"s": sku_id, "t": _ROW_LOCK_SUB, "b": biz_no, "q": qty, "now": now},
                )
                trans.commit()
                return True

            except IntegrityError:
                # 并发同 biz_no：另一个请求已写入流水，视为已锁定（幂等）
                trans.rollback()
                with self._engine.connect() as c2:
                    hit = c2.execute(
                        text(
                            "SELECT 1 FROM stock_log "
                            " WHERE biz_type = :t AND biz_no = :b AND sku_id = :s LIMIT 1"
                        ),
                        {"t": _ROW_LOCK_SUB, "b": biz_no, "s": sku_id},
                    ).first()
                if hit is not None:
                    return True
                raise
            except Exception:
                trans.rollback()
                raise

    def release_stock(self, sku_id: int, qty: int, biz_no: str) -> None:
        """释放预扣。幂等：重复释放不会把 locked 扣成负数。

        释放数量以流水里记录的 delta_locked 为准，不信任入参 qty——
        补偿阶段传错数量也不能让库存账不平。

        ★ UPDATE 必须判 rowcount：`locked >= q` 不成立说明这批货已经被
        `settle_stock` 转成已售（或已被别的流程吃掉），此刻**一件都没释放**。
        此时若继续写一条 -q 的流水，stock_log 汇总出来是个负数，而 sku_stock
        纹丝不动——两边从此对不上，且没有任何下一步会发现它。
        所以命中 0 行就回滚退出：宁可少记一笔，也不能记一笔假的。
        """
        now = datetime.now()
        with self._engine.connect() as conn:
            trans = conn.begin()
            try:
                # 已释放？直接返回
                released = conn.execute(
                    text(
                        "SELECT 1 FROM stock_log "
                        " WHERE biz_type = :t AND biz_no = :b AND sku_id = :s LIMIT 1"
                    ),
                    {"t": _ROW_LOCK_CANCEL, "b": biz_no, "s": sku_id},
                ).first()
                if released is not None:
                    trans.rollback()
                    return

                # 从未锁过？也直接返回（不能凭空减 locked）
                lock_row = conn.execute(
                    text(
                        "SELECT delta_locked FROM stock_log "
                        " WHERE biz_type = :t AND biz_no = :b AND sku_id = :s LIMIT 1"
                    ),
                    {"t": _ROW_LOCK_SUB, "b": biz_no, "s": sku_id},
                ).first()
                if lock_row is None or not lock_row[0]:
                    trans.rollback()
                    return

                real_qty = int(lock_row[0])
                res = conn.execute(
                    text(
                        "UPDATE sku_stock SET locked = locked - :q, updated_at = :now "
                        " WHERE sku_id = :s AND locked >= :q"
                    ),
                    {"q": real_qty, "s": sku_id, "now": now},
                )
                if res.rowcount == 0:
                    # 锁定量已经不在（多半是支付后转成 sold 了）：什么都不做。
                    # 不写流水、不改库存——账目保持"这件货仍在已售"的真相。
                    trans.rollback()
                    return
                conn.execute(
                    text(
                        """
                        INSERT INTO stock_log
                            (sku_id, merchant_id, biz_type, biz_no,
                             delta_total, delta_locked, delta_sold, created_at)
                        SELECT :s, merchant_id, :t, :b, 0, -:q, 0, :now
                          FROM sku_stock WHERE sku_id = :s
                        """
                    ),
                    {"s": sku_id, "t": _ROW_LOCK_CANCEL, "b": biz_no, "q": real_qty,
                     "now": now},
                )
                trans.commit()
            except IntegrityError:
                trans.rollback()          # 并发重复释放，另一请求已记账，幂等返回
            except Exception:
                trans.rollback()
                raise

    def settle_stock(self, sku_id: int, qty: int, biz_no: str) -> None:
        """支付成功：locked -> sold。幂等（biz_type=ORDER_PAY 的业务唯一键）。

        不判断"库存够不够"——锁定量在下单时已经扣出来了，
        支付阶段再判断只会引入一个假失败点（钱付了、库存说不够，怎么退？）。
        数量以 ORDER_LOCK 流水的真实值为准，不信任入参。
        """
        now = datetime.now()
        with self._engine.connect() as conn:
            trans = conn.begin()
            try:
                done = conn.execute(
                    text("SELECT 1 FROM stock_log WHERE biz_type = :t"
                         " AND biz_no = :b AND sku_id = :s LIMIT 1"),
                    {"t": _ROW_PAY, "b": biz_no, "s": sku_id},
                ).first()
                if done is not None:
                    trans.rollback()
                    return

                lock_row = conn.execute(
                    text("SELECT delta_locked FROM stock_log WHERE biz_type = :t"
                         " AND biz_no = :b AND sku_id = :s LIMIT 1"),
                    {"t": _ROW_LOCK_SUB, "b": biz_no, "s": sku_id},
                ).first()
                if lock_row is None or not lock_row[0]:
                    # 没有锁定记录却要转已售：说明数据被人绕过流程改过
                    trans.rollback()
                    raise ValueError(f"缺少锁定流水，无法转已售：sku={sku_id} biz={biz_no}")

                real = int(lock_row[0])
                res = conn.execute(
                    text("UPDATE sku_stock SET locked = locked - :q,"
                         "       sold = sold + :q, updated_at = :now"
                         " WHERE sku_id = :s AND locked >= :q"),
                    {"q": real, "s": sku_id, "now": now},
                )
                if res.rowcount == 0:
                    trans.rollback()
                    raise ValueError(f"锁定量不足，无法转已售：sku={sku_id} 需 {real}")

                conn.execute(
                    text("INSERT INTO stock_log (sku_id, merchant_id, biz_type, biz_no,"
                         " delta_total, delta_locked, delta_sold, created_at)"
                         " SELECT :s, merchant_id, :t, :b, 0, -:q, :q, :now"
                         "  FROM sku_stock WHERE sku_id = :s"),
                    {"s": sku_id, "t": _ROW_PAY, "b": biz_no, "q": real, "now": now},
                )
                trans.commit()
            except IntegrityError:
                trans.rollback()          # 并发重复回调，另一请求已记账
            except Exception:
                trans.rollback()
                raise

    def get_stock(self, sku_id: int) -> tuple[int, int, int]:
        with self._engine.connect() as conn:
            r = conn.execute(
                text("SELECT total, locked, sold FROM sku_stock WHERE sku_id = :s"),
                {"s": sku_id},
            ).first()
        if r is None:
            return 0, 0, 0
        return int(r[0]), int(r[1]), int(r[2])

    # ==================================================================
    # 订单
    # ==================================================================
    def find_by_client_token(self, buyer_id: int, client_token: str) -> OrderRecord | None:
        with self._engine.connect() as conn:
            r = conn.execute(
                text(
                    "SELECT order_no FROM parent_order "
                    " WHERE buyer_id = :b AND client_token = :t LIMIT 1"
                ),
                {"b": buyer_id, "t": client_token},
            ).first()
        if r is None:
            return None
        return self.get_order(r[0])

    def save_order(self, order: OrderRecord) -> None:
        """父单 + 子单 + 明细 + outbox 同一事务写入。

        uk_client_token 唯一键冲突 → 转成 DuplicateOrder，由 service 返回已有订单。
        """
        now = datetime.now()
        with self._engine.connect() as conn:
            trans = conn.begin()
            try:
                conn.execute(
                    text(
                        """
                        INSERT INTO parent_order
                            (order_no, buyer_id, client_token, goods_amount,
                             discount_amount, freight_amount, pay_amount, status,
                             remark, expire_at, paid_at, created_at, updated_at)
                        VALUES
                            (:order_no, :buyer_id, :client_token, :goods_amount,
                             :discount_amount, :freight_amount, :pay_amount, :status,
                             :remark, :expire_at, :paid_at, :created_at, :updated_at)
                        """
                    ),
                    {
                        "order_no": order.order_no,
                        "buyer_id": order.buyer_id,
                        "client_token": order.client_token,
                        "goods_amount": order.goods_amount,
                        "discount_amount": order.discount_amount,
                        "freight_amount": order.freight_amount,
                        "pay_amount": order.pay_amount,
                        "status": int(order.status),
                        "remark": order.remark or "",
                        "expire_at": order.expire_at,
                        "paid_at": order.paid_at,
                        "created_at": order.created_at,
                        "updated_at": now,
                    },
                )

                sub_status = int(order.status)      # 新建时父子状态一致（待支付）
                for sub in order.subs:
                    conn.execute(
                        text(
                            """
                            INSERT INTO sub_order
                                (sub_order_no, parent_order_no, merchant_id,
                                 goods_amount, discount_amount, freight_amount, pay_amount,
                                 commission_rate, commission_amount, merchant_receivable,
                                 status, created_at, updated_at)
                            VALUES
                                (:no, :pno, :mid, :goods, :discount, :freight, :pay,
                                 :rate, :commission, :receivable, :status, :now, :now)
                            """
                        ),
                        {
                            "no": sub.sub_order_no,
                            "pno": order.order_no,
                            "mid": sub.merchant_id,
                            "goods": sub.goods_amount,
                            "discount": sub.discount_amount,
                            "freight": sub.freight_amount,
                            "pay": sub.pay_amount,
                            "rate": sub.commission_rate,
                            "commission": sub.commission_amount,
                            "receivable": sub.merchant_receivable,
                            "status": sub_status,
                            "now": now,
                        },
                    )
                    for ln in sub.lines:
                        conn.execute(
                            text(
                                """
                                INSERT INTO order_item
                                    (sub_order_no, parent_order_no, merchant_id,
                                     sku_id, spu_id, sku_no, title, spec_text, image,
                                     unit_price, qty, share_discount, amount, created_at)
                                VALUES
                                    (:sub_no, :pno, :mid, :sku_id, :spu_id, :sku_no,
                                     :title, :spec, :image, :price, :qty, :share,
                                     :amount, :now)
                                """
                            ),
                            {
                                "sub_no": sub.sub_order_no,
                                "pno": order.order_no,
                                "mid": sub.merchant_id,
                                "sku_id": ln.sku_id,
                                "spu_id": ln.spu_id,
                                "sku_no": ln.sku_no,
                                "title": ln.title,
                                "spec": ln.spec_text,
                                "image": ln.image,
                                "price": ln.unit_price,
                                "qty": ln.qty,
                                "share": ln.share_discount,
                                "amount": ln.amount,
                                "now": now,
                            },
                        )
                # 收件人快照与父单同事务：绝不能出现"有订单没收件人"的半截数据
                if order.receiver is not None:
                    conn.execute(
                        text(
                            """
                            INSERT INTO order_receiver
                                (parent_order_no, buyer_id, receiver_name, phone,
                                 province, city, district, detail, created_at)
                            VALUES
                                (:no, :buyer, :name, :phone, :prov, :city, :dist, :detail, :now)
                            """
                        ),
                        {
                            "no": order.order_no,
                            "buyer": order.buyer_id,
                            "name": order.receiver.receiver_name,
                            "phone": order.receiver.phone,
                            "prov": order.receiver.province,
                            "city": order.receiver.city,
                            "dist": order.receiver.district,
                            "detail": order.receiver.detail,
                            "now": now,
                        },
                    )
                trans.commit()

            except IntegrityError as e:
                trans.rollback()
                if "uk_client_token" in str(e) or "client_token" in str(e):
                    dup = self.find_by_client_token(order.buyer_id, order.client_token)
                    if dup is not None:
                        raise DuplicateOrder(dup.order_no) from e
                raise
            except Exception:
                trans.rollback()
                raise

    def get_order(self, order_no: str) -> OrderRecord | None:
        with self._engine.connect() as conn:
            head = conn.execute(
                text("SELECT * FROM parent_order WHERE order_no = :no"),
                {"no": order_no},
            ).mappings().first()
            if head is None:
                return None

            sub_rows = conn.execute(
                text(
                    "SELECT * FROM sub_order WHERE parent_order_no = :no "
                    " ORDER BY sub_order_no"
                ),
                {"no": order_no},
            ).mappings().all()

            item_rows = conn.execute(
                text(
                    "SELECT * FROM order_item WHERE parent_order_no = :no "
                    " ORDER BY id"
                ),
                {"no": order_no},
            ).mappings().all()

        items_by_sub: dict[str, list[LineDraft]] = {}
        for it in item_rows:
            items_by_sub.setdefault(it["sub_order_no"], []).append(
                LineDraft(
                    sku_id=it["sku_id"],
                    spu_id=it["spu_id"],
                    merchant_id=it["merchant_id"],
                    sku_no=it["sku_no"],
                    title=it["title"],
                    spec_text=it["spec_text"],
                    image=it["image"],
                    unit_price=int(it["unit_price"]),
                    qty=int(it["qty"]),
                    share_discount=int(it["share_discount"]),
                    amount=int(it["amount"]),
                )
            )

        subs: list[SubOrderDraft] = []
        for s in sub_rows:
            subs.append(
                SubOrderDraft(
                    # 拆单维度里只有 merchant_id 落了库，其余维度由商家决定，
                    # 重建时以 (merchant_id,) 表示，仅用于审计展示
                    group_key=(s["merchant_id"],),
                    merchant_id=s["merchant_id"],
                    lines=items_by_sub.get(s["sub_order_no"], []),
                    goods_amount=int(s["goods_amount"]),
                    discount_amount=int(s["discount_amount"]),
                    freight_amount=int(s["freight_amount"]),
                    pay_amount=int(s["pay_amount"]),
                    commission_rate=Decimal(str(s["commission_rate"])),
                    commission_amount=int(s["commission_amount"]),
                    merchant_receivable=int(s["merchant_receivable"]),
                    sub_order_no=s["sub_order_no"],
                    status=int(s["status"]),
                )
            )

        return OrderRecord(
            order_no=head["order_no"],
            buyer_id=head["buyer_id"],
            client_token=head["client_token"],
            goods_amount=int(head["goods_amount"]),
            discount_amount=int(head["discount_amount"]),
            freight_amount=int(head["freight_amount"]),
            pay_amount=int(head["pay_amount"]),
            status=head["status"],
            subs=subs,
            expire_at=head["expire_at"],
            created_at=head["created_at"],
            paid_at=head["paid_at"],
            remark=head["remark"] or "",
            receiver=self.get_receiver(order_no),
        )

    def get_receiver(self, order_no: str) -> Receiver | None:
        """读订单收件人快照。地址簿此时可能已被改/删，历史订单不受影响。"""
        with self._engine.connect() as conn:
            row = conn.execute(
                text("SELECT * FROM order_receiver WHERE parent_order_no = :no"),
                {"no": order_no},
            ).mappings().first()
        if row is None:
            return None
        return Receiver(
            receiver_name=row["receiver_name"],
            phone=row["phone"],
            province=row["province"],
            city=row["city"],
            district=row["district"] or "",
            detail=row["detail"],
        )

    # ---------------- 地址簿 ----------------
    def add_address(self, addr: AddressRecord) -> int:
        now = datetime.now()
        with self._engine.connect() as conn:
            trans = conn.begin()
            try:
                if addr.is_default:
                    # 默认地址唯一：先降级同买家其它地址，再插入新的默认
                    conn.execute(
                        text("UPDATE buyer_address SET is_default = 0, updated_at = :now"
                             " WHERE buyer_id = :b AND is_default = 1 AND deleted = 0"),
                        {"now": now, "b": addr.buyer_id},
                    )
                res = conn.execute(
                    text(
                        """
                        INSERT INTO buyer_address
                            (buyer_id, receiver_name, phone, province, city,
                             district, detail, is_default, deleted, created_at, updated_at)
                        VALUES
                            (:b, :name, :phone, :prov, :city, :dist, :detail,
                             :dft, 0, :now, :now)
                        """
                    ),
                    {
                        "b": addr.buyer_id,
                        "name": addr.receiver_name,
                        "phone": addr.phone,
                        "prov": addr.province,
                        "city": addr.city,
                        "dist": addr.district,
                        "detail": addr.detail,
                        "dft": 1 if addr.is_default else 0,
                        "now": now,
                    },
                )
                new_id = int(res.lastrowid)
                trans.commit()
                return new_id
            except Exception:
                trans.rollback()
                raise

    def list_addresses(self, buyer_id: int) -> list[AddressRecord]:
        with self._engine.connect() as conn:
            rows = conn.execute(
                text("SELECT * FROM buyer_address WHERE buyer_id = :b AND deleted = 0"
                     " ORDER BY is_default DESC, id DESC"),
                {"b": buyer_id},
            ).mappings().all()
        return [self._to_address(r) for r in rows]

    def get_address(self, address_id: int, buyer_id: int) -> AddressRecord | None:
        with self._engine.connect() as conn:
            row = conn.execute(
                text("SELECT * FROM buyer_address"
                     " WHERE id = :id AND buyer_id = :b AND deleted = 0"),
                {"id": address_id, "b": buyer_id},
            ).mappings().first()
        return self._to_address(row) if row else None

    def delete_address(self, address_id: int, buyer_id: int) -> bool:
        """软删：历史订单靠快照自证，地址簿本身留着便于审计。

        注意必须显式 commit —— SQLAlchemy 2.0 的 connect() 会隐式开事务，
        不提交就在 close 时回滚，接口返回 200 但数据没变（很隐蔽的坑）。
        """
        with self._engine.connect() as conn:
            trans = conn.begin()
            try:
                res = conn.execute(
                    text("UPDATE buyer_address SET deleted = 1, is_default = 0,"
                         " updated_at = :now"
                         " WHERE id = :id AND buyer_id = :b AND deleted = 0"),
                    {"now": datetime.now(), "id": address_id, "b": buyer_id},
                )
                affected = res.rowcount
                trans.commit()
                return affected > 0
            except Exception:
                trans.rollback()
                raise

    def update_address(self, addr: AddressRecord) -> bool:
        """整条覆盖更新。设默认时先把同买家其它地址降级，保持"默认唯一"。"""
        now = datetime.now()
        with self._engine.connect() as conn:
            trans = conn.begin()
            try:
                if addr.is_default:
                    conn.execute(
                        text("UPDATE buyer_address SET is_default = 0, updated_at = :now"
                             " WHERE buyer_id = :b AND id <> :id AND is_default = 1"
                             " AND deleted = 0"),
                        {"now": now, "b": addr.buyer_id, "id": addr.address_id},
                    )
                res = conn.execute(
                    text(
                        """
                        UPDATE buyer_address
                           SET receiver_name = :name, phone = :phone,
                               province = :prov, city = :city, district = :dist,
                               detail = :detail, is_default = :dft, updated_at = :now
                         WHERE id = :id AND buyer_id = :b AND deleted = 0
                        """
                    ),
                    {
                        "name": addr.receiver_name,
                        "phone": addr.phone,
                        "prov": addr.province,
                        "city": addr.city,
                        "dist": addr.district,
                        "detail": addr.detail,
                        "dft": 1 if addr.is_default else 0,
                        "now": now,
                        "id": addr.address_id,
                        "b": addr.buyer_id,
                    },
                )
                affected = res.rowcount
                trans.commit()
                return affected > 0
            except Exception:
                trans.rollback()
                raise

    @staticmethod
    def _to_address(row) -> AddressRecord:
        return AddressRecord(
            buyer_id=row["buyer_id"],
            receiver_name=row["receiver_name"],
            phone=row["phone"],
            province=row["province"],
            city=row["city"],
            district=row["district"] or "",
            detail=row["detail"],
            is_default=bool(row["is_default"]),
            address_id=row["id"],
            created_at=row["created_at"],
        )

    def mark_paid(self, order_no: str, from_status: int, paid_at: datetime) -> bool:
        """支付成功：父单 CAS 到已支付 + 级联子单 10->20 + 记 paid_at，同一事务。

        子单必须跟着走，否则会出现"父单已支付、子单还在待支付"——
        商家后台查不到这笔订单，用户却已经付了钱。
        """
        now = datetime.now()
        with self._engine.connect() as conn:
            trans = conn.begin()
            try:
                res = conn.execute(
                    text("UPDATE parent_order SET status = :to, paid_at = :t,"
                         " updated_at = :now WHERE order_no = :no AND status = :frm"),
                    {"to": int(ParentStatus.PAID), "t": paid_at, "now": now,
                     "no": order_no, "frm": int(from_status)},
                )
                if res.rowcount == 0:
                    trans.rollback()
                    return False
                conn.execute(
                    text("UPDATE sub_order SET status = :to, updated_at = :now"
                         " WHERE parent_order_no = :no AND status = :frm"),
                    {"to": int(SubStatus.PAID), "now": now, "no": order_no,
                     "frm": int(SubStatus.PENDING_PAY)},
                )
                trans.commit()
                return True
            except Exception:
                trans.rollback()
                raise

    def cas_status(self, order_no: str, from_status: int, to_status: int) -> bool:
        """CAS 改父单状态，影响 0 行 = 并发冲突/状态已变。

        取消时只级联关闭"待支付"的子单——父单取消后子单还挂着待支付，
        是结算和履约报表对不上的经典根因。已支付的子单不在这里动：
        它要走售后退款，由那条路径负责减 sold 回补库存。
        """
        now = datetime.now()
        with self._engine.connect() as conn:
            trans = conn.begin()
            try:
                res = conn.execute(
                    text(
                        "UPDATE parent_order SET status = :to, updated_at = :now "
                        " WHERE order_no = :no AND status = :frm"
                    ),
                    {"to": int(to_status), "frm": int(from_status), "no": order_no,
                     "now": now},
                )
                if res.rowcount == 0:
                    trans.rollback()
                    return False

                if int(to_status) == int(ParentStatus.CANCELLED):
                    # 父单取消 → 仍待支付的子单一并关闭。
                    # 只认 status=10：父单能走到 CANCELLED 的唯一入口是"待支付",
                    # 此刻子单必然是 10。如果这里写 IN (10,20,30) 顺手兜底，
                    # 已支付的子单会被静默改成"已取消"——那是最难查的一类账差：
                    # 钱收了、货发了、子单却显示取消。宁可漏改，让对账报出来。
                    conn.execute(
                        text(
                            "UPDATE sub_order SET status = :c, updated_at = :now "
                            " WHERE parent_order_no = :no AND status = :frm"
                        ),
                        {"c": int(SubStatus.CANCELLED), "no": order_no, "now": now,
                         "frm": int(SubStatus.PENDING_PAY)},
                    )
                trans.commit()
                return True
            except Exception:
                trans.rollback()
                raise

    # ==================================================================
    # 履约：确认收货 / 售后期完成
    # ==================================================================
    def subs_of_parent(self, parent_order_no: str) -> list[dict]:
        with self._engine.connect() as conn:
            rows = conn.execute(
                text("SELECT sub_order_no, status, merchant_id FROM sub_order"
                     " WHERE parent_order_no = :no ORDER BY sub_order_no"),
                {"no": parent_order_no},
            ).mappings().all()
        return [{"sub_order_no": r["sub_order_no"], "status": int(r["status"]),
                 "merchant_id": int(r["merchant_id"])} for r in rows]

    def receive_sub_orders(self, parent_order_no: str, *, buyer_id: int,
                           from_statuses: list[int],
                           now: datetime | None = None) -> list[str]:
        """买家确认收货：只动"已发货(40)"这一格，其余状态一律不碰。

        归属校验写进 SQL（EXISTS 子查询父单 buyer_id），越权调用拿不到任何行，
        而不是先查出来再在 Python 里判断——少一次竞态窗口。
        """
        if not from_statuses:
            return []
        now = now or datetime.now()
        frm = [int(s) for s in from_statuses]
        to = int(SubStatus.RECEIVED)
        params = {"to": to, "now": now, "pno": parent_order_no, "buyer": buyer_id,
                  "frm": frm}
        cond_frm = ",".join(f":f{i}" for i in range(len(frm)))
        params.update({f"f{i}": v for i, v in enumerate(frm)})

        with self._engine.connect() as conn:
            trans = conn.begin()
            try:
                nos = [r[0] for r in conn.execute(
                    text("SELECT sub_order_no FROM sub_order"
                         " WHERE parent_order_no = :pno"
                         f"   AND status IN ({cond_frm})"
                         "   AND EXISTS (SELECT 1 FROM parent_order p"
                         "                WHERE p.order_no = :pno AND p.buyer_id = :buyer)"
                         " FOR UPDATE"),
                    params,
                ).all()]
                if not nos:
                    trans.rollback()
                    return []
                conn.execute(
                    text("UPDATE sub_order SET status = :to, received_at = :now,"
                         " updated_at = :now WHERE parent_order_no = :pno"
                         f"   AND status IN ({cond_frm})"),
                    params,
                )
                # 父单状态不在这里改：它由子单聚合，编排放服务层（_sync_parent_status）
                for no in nos:
                    self._log_status(conn, no, 2, int(SubStatus.SHIPPED), to, 1,
                                     buyer_id, "买家确认收货", now)
                trans.commit()
                return nos
            except Exception:
                trans.rollback()
                raise

    @staticmethod
    def _log_status(conn, order_no: str, order_type: int, frm: int, to: int,
                    operator_type: int, operator_id: int, remark: str,
                    now: datetime) -> None:
        """写 order_status_log。只在事务内调用，不做 commit。"""
        conn.execute(
            text("INSERT INTO order_status_log (order_no, order_type, from_status,"
                 " to_status, operator_id, operator_type, remark, created_at)"
                 " VALUES (:no, :ot, :frm, :to, :oid, :otype, :rm, :now)"),
            {"no": order_no, "ot": order_type, "frm": frm, "to": to,
             "oid": operator_id, "otype": operator_type, "rm": remark, "now": now},
        )

    def get_parent_status(self, parent_order_no: str) -> int | None:
        with self._engine.connect() as conn:
            v = conn.execute(
                text("SELECT status FROM parent_order WHERE order_no = :no"),
                {"no": parent_order_no},
            ).scalar()
        return int(v) if v is not None else None

    def cas_parent_status(self, parent_order_no: str, from_status: int,
                          to_status: int) -> bool:
        with self._engine.connect() as conn:
            res = conn.execute(
                text("UPDATE parent_order SET status = :to, updated_at = :now"
                     " WHERE order_no = :no AND status = :frm"),
                {"to": int(to_status), "frm": int(from_status),
                 "no": parent_order_no, "now": datetime.now()},
            )
            conn.commit()
            return res.rowcount > 0

    def expired_received_subs(self, cutoff: datetime,
                              limit: int = 200) -> list[dict]:
        """售后期已过的子单。received_at 为空的老数据不参与（宁可不动，不乱完成）。"""
        with self._engine.connect() as conn:
            rows = conn.execute(
                text("SELECT sub_order_no, parent_order_no FROM sub_order"
                     " WHERE status = :s AND received_at IS NOT NULL"
                     "   AND received_at <= :cut ORDER BY received_at LIMIT :lim"),
                {"s": int(SubStatus.RECEIVED), "cut": cutoff, "lim": limit},
            ).mappings().all()
        return [{"sub_order_no": r["sub_order_no"],
                 "parent_order_no": r["parent_order_no"]} for r in rows]

    def complete_sub_order(self, sub_order_no: str, *, from_statuses: list[int],
                           now: datetime | None = None) -> bool:
        """RECEIVED(50) -> COMPLETED(60) + completed_at。CAS 失败返回 False（并发已处理）。"""
        if not from_statuses:
            return False
        now = now or datetime.now()
        frm = [int(s) for s in from_statuses]
        cond = ",".join(f":f{i}" for i in range(len(frm)))
        params = {"to": int(SubStatus.COMPLETED), "now": now, "no": sub_order_no,
                  "f0": frm[0] if frm else 0}
        params.update({f"f{i}": v for i, v in enumerate(frm)})
        with self._engine.connect() as conn:
            trans = conn.begin()
            try:
                res = conn.execute(
                    text("UPDATE sub_order SET status = :to, completed_at = :now,"
                         " updated_at = :now WHERE sub_order_no = :no"
                         f"   AND status IN ({cond})"),
                    params,
                )
                if res.rowcount == 0:
                    trans.rollback()
                    return False
                self._log_status(conn, sub_order_no, 2, frm[0],
                                 int(SubStatus.COMPLETED), 4, 0,
                                 "售后期届满自动完成", now)
                trans.commit()
                return True
            except Exception:
                trans.rollback()
                raise

    # ==================================================================
    # Outbox
    # ==================================================================
    def add_outbox(self, event: OutboxEvent) -> None:
        now = event.created_at or datetime.now()
        with self._engine.connect() as conn:
            conn.execute(
                text(
                    """
                    INSERT INTO outbox
                        (event_type, aggregate_id, payload, status,
                         retry_count, next_retry_at, created_at)
                    VALUES (:t, :a, :p, 0, 0, :now, :now)
                    """
                ),
                {"t": event.event_type, "a": event.aggregate_id,
                 "p": json.dumps(event.payload, ensure_ascii=False), "now": now},
            )
            conn.commit()

    def pending_outbox(self, limit: int = 100) -> list[OutboxEvent]:
        """未成功投递的事件（含"投递中"）。口径与 claim 保持对齐——
        只列 0/2 会让监控看不到卡在 3 的那批，而那恰恰是最该报警的。"""
        now = datetime.now()
        with self._engine.connect() as conn:
            rows = conn.execute(
                text(
                    """
                    SELECT id, event_type, aggregate_id, payload, retry_count, created_at
                      FROM outbox
                     WHERE status IN (0, 2, 3) AND next_retry_at <= :now
                     ORDER BY id
                     LIMIT :lim
                    """
                ),
                {"now": now, "lim": limit},
            ).mappings().all()
        return [self._to_outbox_event(r) for r in rows]

    def claim_outbox(self, limit: int = 100, *, lease_seconds: int = 60) -> list[OutboxEvent]:
        """认领一批事件：status 0/2/3 → 3（投递中），并把 next_retry_at 推后当作租约。

        为什么必须 SELECT ... FOR UPDATE 再 UPDATE id：
          MySQL 的 UPDATE ... LIMIT 不返回被更新的行，无法知道"我抢到了哪几条"；
          而多 Worker 并发时若先查后改，会有一半事件被重复投递（或漏掉）。
          SKIP LOCKED 让并发的 Worker 直接跳过已被别人锁住的行，各拿各的。

        ★ 为什么 status=3 也在认领范围里：
          3 表示"某轮投递认领了它，但还没标记结果"。如果进程在那之间死掉
          （重启、OOM、被 kill），这条事件就停在 3——而只认领 0/2 的话它
          永远不会被再次选中，等于"至少一次"退化成"零次"，消息静默消失。
          租约到期（next_retry_at <= now）说明上一个认领者已经不在了，
          这时把 3 也捞回来，才真正兑现"崩溃后重投"的承诺。
          未到期的 3 不会被抢走：next_retry_at 还没到 now。
        """
        from datetime import timedelta

        now = datetime.now()
        lease_until = now + timedelta(seconds=lease_seconds)
        with self._engine.connect() as conn:
            trans = conn.begin()
            try:
                rows = conn.execute(
                    text(
                        """
                        SELECT id, event_type, aggregate_id, payload, retry_count, created_at
                          FROM outbox
                         WHERE status IN (0, 2, 3) AND next_retry_at <= :now
                         ORDER BY id
                         LIMIT :lim
                           FOR UPDATE SKIP LOCKED
                        """
                    ),
                    {"now": now, "lim": limit},
                ).mappings().all()
                ids = [r["id"] for r in rows]
                if ids:
                    conn.execute(
                        text("UPDATE outbox SET status = 3, next_retry_at = :lease"
                             " WHERE id IN :ids")
                        .bindparams(bindparam("ids", expanding=True)),
                        {"lease": lease_until, "ids": ids},
                    )
                trans.commit()
            except Exception:
                trans.rollback()
                raise
        return [self._to_outbox_event(r) for r in rows]

    def mark_outbox_delivered(self, event_id: int) -> None:
        with self._engine.connect() as conn:
            conn.execute(
                text("UPDATE outbox SET status = 1, delivered_at = :now"
                     " WHERE id = :i AND status IN (0, 2, 3)"),
                {"now": datetime.now(), "i": event_id},
            )
            conn.commit()

    def mark_outbox_failed(self, event_id: int, retry_count: int,
                           next_retry_at: datetime) -> None:
        with self._engine.connect() as conn:
            conn.execute(
                text("UPDATE outbox SET status = 2, retry_count = :rc,"
                     "       next_retry_at = :nra, delivered_at = NULL"
                     " WHERE id = :i AND status IN (0, 2, 3)"),
                {"rc": retry_count, "nra": next_retry_at, "i": event_id},
            )
            conn.commit()

    @staticmethod
    def _to_outbox_event(row) -> OutboxEvent:
        payload = row["payload"]
        if isinstance(payload, str):
            payload = json.loads(payload)
        return OutboxEvent(
            event_type=row["event_type"],
            aggregate_id=row["aggregate_id"],
            payload=payload or {},
            created_at=row["created_at"],
            event_id=int(row["id"]),
            retry_count=int(row["retry_count"] or 0),
        )

    # ==================================================================
    # 超时关单
    # ==================================================================
    def expired_order_nos(self, limit: int = 100, *,
                          now: datetime | None = None) -> list[str]:
        """走 idx_status_expire。加 FOR UPDATE SKIP LOCKED 只是为了让多实例扫描
        不把同一批订单交给两个扫描器（重复取消会被 CAS 挡住，这里少做无用功）。"""
        now = now or datetime.now()
        with self._engine.connect() as conn:
            trans = conn.begin()
            try:
                rows = conn.execute(
                    text(
                        """
                        SELECT order_no FROM parent_order
                         WHERE status = :st AND expire_at <= :now
                         ORDER BY expire_at
                         LIMIT :lim
                           FOR UPDATE SKIP LOCKED
                        """
                    ),
                    {"st": int(ParentStatus.PENDING_PAY), "now": now, "lim": limit},
                ).all()
                trans.commit()
            except Exception:
                trans.rollback()
                raise
        return [r[0] for r in rows]

    # ==================================================================
    # 消费幂等
    # ==================================================================
    def record_consumed(self, message_id: str, consumer: str) -> bool:
        try:
            with self._engine.connect() as conn:
                conn.execute(
                    text("INSERT INTO consumed_message (message_id, consumer, created_at)"
                         " VALUES (:m, :c, :now)"),
                    {"m": message_id, "c": consumer, "now": datetime.now()},
                )
                conn.commit()
            return True
        except IntegrityError:
            return False      # 主键冲突 = 已经消费过

    # ==================================================================
    # 号段（每进程按 block 批量领取，避免每次都 UPDATE 同一行）
    # ==================================================================
    def next_order_no(self) -> str:
        return self.next_no("PO")

    def _alloc_block(self, name: str) -> tuple[int, int]:
        """从 seq 表领一段号，返回 [start, end]。"""
        now = datetime.now()
        step = self._seq_step
        for attempt in range(3):
            with self._engine.connect() as conn:
                trans = conn.begin()
                try:
                    row = conn.execute(
                        text("SELECT next_val FROM seq WHERE name = :n FOR UPDATE"),
                        {"n": name},
                    ).first()
                    if row is None:
                        conn.execute(
                            text(
                                "INSERT INTO seq (name, next_val, step, updated_at) "
                                "VALUES (:n, :nv, :st, :now)"
                            ),
                            {"n": name, "nv": 1 + step, "st": step, "now": now},
                        )
                        start = 1
                    else:
                        start = int(row[0])
                        conn.execute(
                            text(
                                "UPDATE seq SET next_val = next_val + :st, updated_at = :now "
                                " WHERE name = :n"
                            ),
                            {"st": step, "n": name, "now": now},
                        )
                    trans.commit()
                    return start, start + step
                except IntegrityError:
                    # 多进程同时首次创建号段：另一个进程赢了，重试一次读取
                    trans.rollback()
                    if attempt == 2:
                        raise
        raise RuntimeError("号段分配失败")

    # ==================================================================
    # 结算（平台侧批次，不区分租户）
    # ==================================================================
    def settlement_merchants(self, only: list[int] | None = None) -> list[dict]:
        """待跑结算的商家：正常状态(1)的店铺，带各自的 T+N 周期。"""
        sql = "SELECT id, name, settlement_cycle FROM merchant WHERE status = 1"
        params: dict = {}
        if only:
            keys = ",".join(f":m{i}" for i in range(len(only)))
            params.update({f"m{i}": v for i, v in enumerate(only)})
            sql += f" AND id IN ({keys})"
        with self._engine.connect() as conn:
            rows = conn.execute(text(sql + " ORDER BY id"), params).mappings().all()
        return [{"merchant_id": int(r["id"]), "name": r["name"],
                 "settlement_cycle": int(r["settlement_cycle"] or 7)} for r in rows]

    def unbilled_completed_subs(self, merchant_id: int,
                                period_end: date) -> list[dict]:
        """已完成但还没进过结算单的子单。

        不看 period_start：漏跑/晚跑造成的"已完成未结算"必须能被后续批次补上，
        否则商家永远收不到这笔钱，而且没人会注意到（账单只按周期生成）。
        """
        with self._engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT s.sub_order_no, s.pay_amount, s.commission_amount,"
                    "       s.merchant_receivable, s.completed_at"
                    "  FROM sub_order s"
                    " WHERE s.merchant_id = :m AND s.status = :done"
                    "   AND s.completed_at IS NOT NULL AND DATE(s.completed_at) <= :end"
                    "   AND NOT EXISTS (SELECT 1 FROM settlement_detail d"
                    "                    WHERE d.sub_order_no = s.sub_order_no"
                    "                      AND d.item_type = 1)"
                    " ORDER BY s.completed_at, s.sub_order_no"
                ),
                {"m": merchant_id, "done": int(SubStatus.COMPLETED), "end": period_end},
            ).mappings().all()
        return [{"sub_order_no": r["sub_order_no"], "pay_amount": int(r["pay_amount"]),
                 "commission_amount": int(r["commission_amount"]),
                 "merchant_receivable": int(r["merchant_receivable"])} for r in rows]

    def refund_subs_needing_reversal(self, merchant_id: int) -> list[dict]:
        """已结算过、现在退款了的子单 —— 需要在本期做冲正。

        这是"跨期退款"的唯一处理路径：不能去改历史账单（已打款的账单改了就造假），
        只能在当期用负数明细抵掉。
        """
        with self._engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT s.sub_order_no, s.status, s.pay_amount,"
                    "       s.commission_amount, s.merchant_receivable,"
                    "       COALESCE((SELECT SUM(r.amount) FROM refund r"
                    "                  WHERE r.sub_order_no = s.sub_order_no"
                    "                    AND r.status = 1), s.pay_amount)"
                    "         AS refunded_amount"
                    "  FROM sub_order s"
                    " WHERE s.merchant_id = :m AND s.status IN (:refunded, :partial)"
                    "   AND EXISTS (SELECT 1 FROM settlement_detail d"
                    "                WHERE d.sub_order_no = s.sub_order_no"
                    "                  AND d.item_type = 1)"
                    "   AND NOT EXISTS (SELECT 1 FROM settlement_detail d2"
                    "                    WHERE d2.sub_order_no = s.sub_order_no"
                    "                      AND d2.item_type = 2)"
                    " ORDER BY s.sub_order_no"
                ),
                {"m": merchant_id, "refunded": int(SubStatus.REFUNDED),
                 "partial": int(SubStatus.PARTIAL_REFUNDED)},
            ).mappings().all()
        return [{"sub_order_no": r["sub_order_no"], "status": int(r["status"]),
                 "pay_amount": int(r["pay_amount"]),
                 "commission_amount": int(r["commission_amount"]),
                 "merchant_receivable": int(r["merchant_receivable"]),
                 "refunded_amount": int(r["refunded_amount"])} for r in rows]

    def save_settlement_bill(self, merchant_id: int, *, period_start: date,
                             period_end: date, items: list[dict],
                             now: datetime | None = None) -> dict:
        """把一批明细写入结算单（新建或并入当期待确认单），同一事务内重算合计。

        并发安全：先 `SELECT ... FOR UPDATE` 锁住该商家该周期的账单行，
        两个批次同时跑不会生成两张账单（uk_merchant_period 也只是兜底）。
        已确认/已打款的账单不再接受新明细 —— 改已打款的账等于篡改历史。
        金额全部由 settlement_detail 求和得出，不用 Python 累加，
        避免"账单总额与明细对不上"这种最难查的账务问题。
        """
        now = now or datetime.now()
        bill_no = f"SB{period_end:%Y%m%d}{merchant_id}"
        inserted, skipped = 0, 0
        with self._engine.connect() as conn:
            trans = conn.begin()
            try:
                head = conn.execute(
                    text("SELECT bill_no, status FROM settlement_bill"
                         " WHERE merchant_id = :m AND period_start = :s"
                         "   AND period_end = :e FOR UPDATE"),
                    {"m": merchant_id, "s": period_start, "e": period_end},
                ).mappings().first()
                locked = head is not None and int(head["status"]) != 0
                if head is None:
                    conn.execute(
                        text("INSERT INTO settlement_bill (bill_no, merchant_id,"
                             " period_start, period_end, status, created_at, updated_at)"
                             " VALUES (:no, :m, :s, :e, 0, :now, :now)"),
                        {"no": bill_no, "m": merchant_id, "s": period_start,
                         "e": period_end, "now": now},
                    )
                else:
                    bill_no = head["bill_no"]

                if not locked:
                    for it in items:
                        res = conn.execute(
                            text("INSERT IGNORE INTO settlement_detail"
                                 " (bill_no, sub_order_no, merchant_id, gmv, commission,"
                                 "  refund_amount, settle_amount, item_type, created_at)"
                                 " VALUES (:no, :sub, :m, :gmv, :c, :r, :st, :t, :now)"),
                            {"no": bill_no, "sub": it["sub_order_no"], "m": merchant_id,
                             "gmv": it["gmv"], "c": it["commission"],
                             "r": it["refund_amount"], "st": it["settle_amount"],
                             "t": it["item_type"], "now": now},
                        )
                        if res.rowcount:
                            inserted += 1
                        else:
                            skipped += 1
                    agg = conn.execute(
                        text("SELECT COALESCE(SUM(gmv),0) AS gmv,"
                             " COALESCE(SUM(commission),0) AS c,"
                             " COALESCE(SUM(refund_amount),0) AS r,"
                             " COALESCE(SUM(settle_amount),0) AS st"
                             "  FROM settlement_detail WHERE bill_no = :no"),
                        {"no": bill_no},
                    ).mappings().first()
                    conn.execute(
                        text("UPDATE settlement_bill SET gmv = :gmv, commission = :c,"
                             " refund_amount = :r, settle_amount = :st, updated_at = :now"
                             " WHERE bill_no = :no"),
                        {"gmv": int(agg["gmv"]), "c": int(agg["c"]), "r": int(agg["r"]),
                         "st": int(agg["st"]), "now": now, "no": bill_no},
                    )
                trans.commit()
            except Exception:
                trans.rollback()
                raise

            row = conn.execute(
                text("SELECT bill_no, period_start, period_end, gmv, commission,"
                     "       refund_amount, platform_fee, settle_amount, status"
                     "  FROM settlement_bill WHERE bill_no = :no"),
                {"no": bill_no},
            ).mappings().first()
        return {
            "bill_no": row["bill_no"],
            "merchant_id": merchant_id,
            "period_start": str(row["period_start"]),
            "period_end": str(row["period_end"]),
            "gmv": int(row["gmv"]),
            "commission": int(row["commission"]),
            "refund_amount": int(row["refund_amount"]),
            "platform_fee": int(row["platform_fee"]),
            "settle_amount": int(row["settle_amount"]),
            "status": int(row["status"]),
            "inserted": inserted,
            "skipped": skipped,
            "locked": locked,
        }

    # ==================================================================
    # 售后退款
    # ==================================================================
    def next_no(self, prefix: str) -> str:
        """通用发号器：PO 订单 / AS 售后 / RF 退款 共用一套号段逻辑。

        按 (前缀+日期) 分段，靠 seq 表的行锁拿号，多实例部署不会重号。
        """
        day = datetime.now().strftime("%Y%m%d")
        name = f"{prefix}{day}"
        with self._seq_mutex:
            cur, end = self._blocks.get(name, (0, 0))
            if cur >= end:
                cur, end = self._alloc_block(name)
            self._blocks[name] = (cur + 1, end)
            val = cur
        return f"{name}{val:06d}"

    def get_sub_order(self, sub_order_no: str) -> dict | None:
        """子单详情 + 已退金额 + 明细行，售后判定要的信息一次拿全。

        `refunded_amount` 只统计成功(status=1)的退款单：处理中/失败的不能算进去，
        否则第二次申请会被"已退金额"虚高挡住（少退比多退安全，但一样是错的）。
        """
        with self._engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT s.sub_order_no, s.parent_order_no, s.merchant_id,"
                    "       s.pay_amount, s.commission_amount, s.merchant_receivable,"
                    "       s.status, s.shipped_at, s.received_at, s.completed_at,"
                    "       p.buyer_id,"
                    "       COALESCE((SELECT SUM(r.amount) FROM refund r"
                    "                  WHERE r.sub_order_no = s.sub_order_no"
                    "                    AND r.status = 1), 0) AS refunded_amount"
                    "  FROM sub_order s"
                    "  JOIN parent_order p ON p.order_no = s.parent_order_no"
                    " WHERE s.sub_order_no = :no"
                ),
                {"no": sub_order_no},
            ).mappings().first()
            if row is None:
                return None
            items = conn.execute(
                text("SELECT sku_id, qty, amount, sku_no, title, spec_text"
                     "  FROM order_item WHERE sub_order_no = :no ORDER BY id"),
                {"no": sub_order_no},
            ).all()
        return {
            "sub_order_no": row["sub_order_no"],
            "parent_order_no": row["parent_order_no"],
            "merchant_id": int(row["merchant_id"]),
            "buyer_id": int(row["buyer_id"]),
            "pay_amount": int(row["pay_amount"]),
            "commission_amount": int(row["commission_amount"]),
            "merchant_receivable": int(row["merchant_receivable"]),
            "status": int(row["status"]),
            "shipped_at": row["shipped_at"],
            "received_at": row["received_at"],
            "completed_at": row["completed_at"],
            "refunded_amount": int(row["refunded_amount"]),
            "items": [{"sku_id": int(r[0]), "qty": int(r[1]), "amount": int(r[2]),
                       "sku_no": r[3] or "", "title": r[4] or "",
                       "spec_text": r[5] or ""} for r in items],
        }

    def create_after_sale(self, ticket: dict, *, now: datetime | None = None) -> None:
        """开工单：插工单 + 子单 CAS 到退款中 + 状态日志 + outbox，全在一个事务。

        子单必须同时 CAS 到 REFUNDING(80)：否则这个窗口里买家还能确认收货、
        Worker 还能把它当售后期到期转已完成，结算批次就会把这笔正在退的钱算进账单。
        """
        now = now or datetime.now()
        with self._engine.connect() as conn:
            trans = conn.begin()
            try:
                res = conn.execute(
                    text("UPDATE sub_order SET status = :to, updated_at = :now"
                         " WHERE sub_order_no = :no AND status = :frm"),
                    {"to": int(SubStatus.REFUNDING), "frm": int(ticket["sub_status_before"]),
                     "no": ticket["sub_order_no"], "now": now},
                )
                if res.rowcount == 0:
                    raise SubStatusConflict(ticket["sub_order_no"],
                                            int(ticket["sub_status_before"]))

                conn.execute(
                    text("INSERT INTO after_sale (after_sale_no, sub_order_no,"
                         " parent_order_no, buyer_id, merchant_id, type, reason_code,"
                         " reason_text, description, apply_amount, status, active_key,"
                         " sub_status_before, exchange_sku_id, exchange_qty,"
                         " applied_at, created_at, updated_at)"
                         " VALUES (:no, :sub, :pno, :buyer, :m, :type, :rc, :rt, :desc,"
                         " :amt, :st, 'ACTIVE', :before, :ex_sku, :ex_qty,"
                         " :now, :now, :now)"),
                    {"no": ticket["after_sale_no"], "sub": ticket["sub_order_no"],
                     "pno": ticket["parent_order_no"], "buyer": ticket["buyer_id"],
                     "m": ticket["merchant_id"], "type": int(ticket["type"]),
                     "rc": ticket.get("reason_code", ""),
                     "rt": ticket.get("reason_text", ""),
                     "desc": ticket.get("description", ""),
                     "amt": int(ticket["apply_amount"]),
                     "st": int(ticket["status"]),
                     "before": int(ticket["sub_status_before"]), "now": now,
                     "ex_sku": ticket.get("exchange_sku_id"),
                     "ex_qty": int(ticket.get("exchange_qty") or 0)},
                )
                self._log_status(conn, ticket["sub_order_no"], 2,
                                 int(ticket["sub_status_before"]),
                                 int(SubStatus.REFUNDING), 2, int(ticket["buyer_id"]),
                                 f"买家申请售后 {ticket['after_sale_no']}", now)
                # 按件明细必须和工单同一个事务：工单已建、明细丢了，
                # 退款执行时回补件数就无从查起，只能按整单乱补
                for it in ticket.get("items") or []:
                    conn.execute(
                        text("INSERT INTO after_sale_item (after_sale_no, sub_order_no,"
                             " sku_id, sku_no, title, spec_text, line_qty, line_amount,"
                             " qty, refund_amount, restock_qty, created_at)"
                             " VALUES (:no, :sub, :sku, :sku_no, :title, :spec, :lqty,"
                             " :lamt, :qty, :amt, :restock, :now)"),
                        {"no": ticket["after_sale_no"], "sub": ticket["sub_order_no"],
                         "sku": int(it["sku_id"]), "sku_no": it.get("sku_no", ""),
                         "title": it.get("title", ""), "spec": it.get("spec_text", ""),
                         "lqty": int(it["line_qty"]), "lamt": int(it["line_amount"]),
                         "qty": int(it["qty"]), "amt": int(it["refund_amount"]),
                         "restock": int(it.get("restock_qty", 0)), "now": now},
                    )
                conn.execute(
                    text("INSERT INTO outbox (event_type, aggregate_id, payload, status,"
                         " retry_count, next_retry_at, created_at)"
                         " VALUES (:t, :a, :p, 0, 0, :now, :now)"),
                    {"t": "after_sale.applied", "a": ticket["after_sale_no"],
                     "p": json.dumps({"after_sale_no": ticket["after_sale_no"],
                                      "sub_order_no": ticket["sub_order_no"],
                                      "type": int(ticket["type"]),
                                      "apply_amount": int(ticket["apply_amount"]),
                                      "merchant_id": int(ticket["merchant_id"])},
                                     ensure_ascii=False),
                     "now": now},
                )
                trans.commit()
            except IntegrityError as exc:
                trans.rollback()
                # uk_sub_active 撞了 = 同一子单已有进行中的工单
                raise DuplicateAfterSale(ticket["sub_order_no"]) from exc
            except Exception:
                trans.rollback()
                raise

    # 允许随状态一起改的列。白名单而不是拼 SQL：列名一旦来自外部输入，
    # 拒绝非法字段比"相信调用方"安全得多
    _AS_PATCH_COLS = ("reject_reason", "return_company", "return_no",
                      "refund_no", "refund_amount", "audited_at", "audit_source",
                      "returned_at", "received_at", "finished_at")

    def get_after_sale(self, after_sale_no: str) -> dict | None:
        with self._engine.connect() as conn:
            row = conn.execute(
                text("SELECT * FROM after_sale WHERE after_sale_no = :no"),
                {"no": after_sale_no},
            ).mappings().first()
            if row is None:
                return None
            items = conn.execute(
                text("SELECT sku_id, sku_no, title, spec_text, line_qty, line_amount,"
                     "       qty, refund_amount, restock_qty"
                     "  FROM after_sale_item WHERE after_sale_no = :no ORDER BY id"),
                {"no": after_sale_no},
            ).all()
        out = _after_sale_row(row)
        out["items"] = [
            {"sku_id": int(r[0]), "sku_no": r[1] or "", "title": r[2] or "",
             "spec_text": r[3] or "", "line_qty": int(r[4]), "line_amount": int(r[5]),
             "qty": int(r[6]), "refund_amount": int(r[7]), "restock_qty": int(r[8])}
            for r in items
        ]
        return out

    def item_occupied_qty(self, sub_order_no: str) -> dict[int, int]:
        """各 SKU 已被占用的退件数。

        "占用"包括已退成功的和正在退的（待审核…退款中）——正在退的那几件
        买家不能再申请一次。已驳回/已撤销的不占（60/70），否则驳回一次就永久
        吃掉一件的额度。
        """
        with self._engine.connect() as conn:
            rows = conn.execute(
                text("SELECT i.sku_id, SUM(i.qty) FROM after_sale_item i"
                     "  JOIN after_sale a ON a.after_sale_no = i.after_sale_no"
                     " WHERE i.sub_order_no = :no AND a.status NOT IN (60, 70)"
                     " GROUP BY i.sku_id"),
                {"no": sub_order_no},
            ).all()
        return {int(r[0]): int(r[1]) for r in rows}

    def expired_pending_after_sales(self, cutoff: datetime,
                                    limit: int = 200) -> list[dict]:
        """待审核超时的工单。走 idx_status_applied(status, applied_at)。"""
        with self._engine.connect() as conn:
            rows = conn.execute(
                text("SELECT after_sale_no, merchant_id, type, apply_amount, applied_at"
                     "  FROM after_sale"
                     " WHERE status = :st AND applied_at <= :cutoff"
                     " ORDER BY applied_at LIMIT :lim"),
                {"st": int(AfterSaleStatus.PENDING_AUDIT), "cutoff": cutoff,
                 "lim": limit},
            ).mappings().all()
        return [{"after_sale_no": r["after_sale_no"],
                 "merchant_id": int(r["merchant_id"]),
                 "type": int(r["type"]),
                 "apply_amount": int(r["apply_amount"]),
                 "applied_at": r["applied_at"]} for r in rows]

    def list_after_sales(self, *, buyer_id: int | None = None,
                         merchant_id: int | None = None,
                         status: int | None = None,
                         sub_order_no: str | None = None,
                         page: int = 1, size: int = 20) -> tuple[list[dict], int]:
        conds, params = [], {}
        if buyer_id is not None:
            conds.append("buyer_id = :buyer")
            params["buyer"] = buyer_id
        if merchant_id is not None:
            conds.append("merchant_id = :m")
            params["m"] = merchant_id
        if status is not None:
            conds.append("status = :st")
            params["st"] = int(status)
        if sub_order_no:
            conds.append("sub_order_no = :sub")
            params["sub"] = sub_order_no
        where = (" WHERE " + " AND ".join(conds)) if conds else ""
        with self._engine.connect() as conn:
            total = int(conn.execute(
                text(f"SELECT COUNT(*) FROM after_sale{where}"), params).scalar() or 0)
            rows = conn.execute(
                text(f"SELECT * FROM after_sale{where}"
                     " ORDER BY id DESC LIMIT :off, :lim"),
                {**params, "off": (page - 1) * size, "lim": size},
            ).mappings().all()
        return [_after_sale_row(r) for r in rows], total

    def cas_after_sale(self, after_sale_no: str, *, from_status: int, to_status: int,
                       patch: dict | None = None, close: bool = False,
                       now: datetime | None = None) -> bool:
        """工单状态 CAS。close=True 时顺手把 active_key 改成 CLOSED#<工单号>。

        这两件事必须在同一条 UPDATE 里做：单独再发一条改 active_key，
        中间挂掉就会出现"工单已关闭但占位没释放"，买家永远申请不了第二次售后。
        """
        now = now or datetime.now()
        sets = ["status = :to", "updated_at = :now"]
        params: dict = {"to": int(to_status), "frm": int(from_status),
                        "no": after_sale_no, "now": now}
        for k, v in (patch or {}).items():
            if k not in self._AS_PATCH_COLS:
                raise ValueError(f"不支持的售后字段：{k}")
            sets.append(f"{k} = :{k}")
            params[k] = v
        if close:
            sets.append("active_key = CONCAT('CLOSED#', after_sale_no)")
        with self._engine.connect() as conn:
            res = conn.execute(
                text(f"UPDATE after_sale SET {', '.join(sets)}"
                     " WHERE after_sale_no = :no AND status = :frm"), params)
            conn.commit()
            return res.rowcount > 0

    def execute_refund(self, after_sale_no: str, *, refund_no: str, amount: int,
                       final_sub_status: int, merchant_id: int, buyer_id: int,
                       sub_order_no: str, parent_order_no: str,
                       now: datetime | None = None) -> dict:
        """执行退款：落退款单 + 工单完成 + 子单落最终状态 + outbox，同一事务。

        幂等靠 refund 的 uk_after_sale：同一工单重复执行在 DB 层撞唯一键，
        已完成的工单直接返回 duplicate=True，不会再退一次钱。
        """
        now = now or datetime.now()
        with self._engine.connect() as conn:
            trans = conn.begin()
            try:
                row = conn.execute(
                    text("SELECT status, refund_amount FROM after_sale"
                         " WHERE after_sale_no = :no FOR UPDATE"),
                    {"no": after_sale_no},
                ).mappings().first()
                if row is None:
                    trans.rollback()
                    return {"ok": False, "reason": "NOT_FOUND"}
                if int(row["status"]) == 50:      # 已完成：幂等返回
                    trans.rollback()
                    return {"ok": True, "duplicate": True,
                            "amount": int(row["refund_amount"])}
                if int(row["status"]) != 40:
                    trans.rollback()
                    return {"ok": False, "reason": "BAD_STATUS",
                            "status": int(row["status"])}

                conn.execute(
                    text("INSERT INTO refund (refund_no, after_sale_no, sub_order_no,"
                         " parent_order_no, merchant_id, buyer_id, amount, channel,"
                         " status, requested_at, finished_at, created_at, updated_at)"
                         " VALUES (:rno, :asno, :sub, :pno, :m, :buyer, :amt, 1,"
                         " 1, :now, :now, :now, :now)"),
                    {"rno": refund_no, "asno": after_sale_no, "sub": sub_order_no,
                     "pno": parent_order_no, "m": merchant_id, "buyer": buyer_id,
                     "amt": int(amount), "now": now},
                )
                conn.execute(
                    text("UPDATE after_sale SET status = :to, refund_amount = :amt,"
                         " refund_no = :rno, finished_at = :now, updated_at = :now,"
                         " active_key = CONCAT('CLOSED#', after_sale_no)"
                         " WHERE after_sale_no = :no"),
                    {"to": int(AfterSaleStatus.FINISHED), "amt": int(amount),
                     "rno": refund_no, "no": after_sale_no, "now": now},
                )
                res = conn.execute(
                    text("UPDATE sub_order SET status = :to, updated_at = :now"
                         " WHERE sub_order_no = :sub AND status = :frm"),
                    {"to": int(final_sub_status), "frm": int(SubStatus.REFUNDING),
                     "sub": sub_order_no, "now": now},
                )
                if res.rowcount == 0:
                    trans.rollback()
                    return {"ok": False, "reason": "SUB_STATUS_CHANGED"}

                self._log_status(conn, sub_order_no, 2, int(SubStatus.REFUNDING),
                                 int(final_sub_status), 3, 0,
                                 f"退款成功 {refund_no} 金额 {amount}", now)
                conn.execute(
                    text("INSERT INTO outbox (event_type, aggregate_id, payload, status,"
                         " retry_count, next_retry_at, created_at)"
                         " VALUES (:t, :a, :p, 0, 0, :now, :now)"),
                    {"t": "after_sale.refunded", "a": after_sale_no,
                     "p": json.dumps({"after_sale_no": after_sale_no,
                                      "refund_no": refund_no,
                                      "sub_order_no": sub_order_no,
                                      "parent_order_no": parent_order_no,
                                      "amount": int(amount),
                                      "buyer_id": buyer_id,
                                      "merchant_id": merchant_id},
                                     ensure_ascii=False),
                     "now": now},
                )
                trans.commit()
                return {"ok": True, "duplicate": False, "amount": int(amount),
                        "refund_no": refund_no}
            except IntegrityError:
                trans.rollback()
                # 并发下另一请求已经退过了
                return {"ok": True, "duplicate": True, "amount": int(amount)}
            except Exception:
                trans.rollback()
                raise

    def revert_sub_status(self, sub_order_no: str, *, from_status: int, to_status: int,
                          remark: str = "", operator_id: int = 0,
                          now: datetime | None = None) -> bool:
        """子单状态回退（驳回/撤销售后用）。CAS 保护：只有仍在 from_status 才改。

        为什么需要回退：申请售后时子单被推到 REFUNDING(80)。若商家驳回或买家撤销，
        子单必须回到申请前的状态，否则这笔订单既不能收货也不能完成，彻底卡死。
        """
        now = now or datetime.now()
        with self._engine.connect() as conn:
            trans = conn.begin()
            try:
                res = conn.execute(
                    text("UPDATE sub_order SET status = :to, updated_at = :now"
                         " WHERE sub_order_no = :no AND status = :frm"),
                    {"to": int(to_status), "frm": int(from_status),
                     "no": sub_order_no, "now": now},
                )
                if res.rowcount == 0:
                    trans.rollback()
                    return False
                self._log_status(conn, sub_order_no, 2, int(from_status),
                                 int(to_status), 3, operator_id, remark, now)
                trans.commit()
                return True
            except Exception:
                trans.rollback()
                raise

    def execute_exchange(self, after_sale_no: str, *, exchange_sku_id: int,
                         exchange_qty: int, express_company: str, tracking_no: str,
                         merchant_id: int, buyer_id: int, sub_order_no: str,
                         parent_order_no: str, sub_status_to: int,
                         now: datetime | None = None) -> dict:
        """发出换货：扣新件库存 + 工单完成 + 子单回到申请前状态 + outbox，同一事务。

        为什么必须在一个事务里：扣了库存但工单没完成，重试会再扣一次（虽然有
        stock_log 幂等兜住，但工单会停在 45 再也发不出去）；工单完成了却没扣库存，
        就是凭空发出一件不存在的货。两种半成品都比报错难查得多。

        子单回到 `sub_status_to`（申请前状态）而不是"已完成"：换货是等价交换，
        GMV 不变，结算口径不变，让订单回到它本来的位置最不容易出错。
        """
        now = now or datetime.now()
        with self._engine.connect() as conn:
            trans = conn.begin()
            try:
                row = conn.execute(
                    text("SELECT status, exchange_sku_id, exchange_qty FROM after_sale"
                         " WHERE after_sale_no = :no FOR UPDATE"),
                    {"no": after_sale_no},
                ).mappings().first()
                if row is None:
                    trans.rollback()
                    return {"ok": False, "reason": "NOT_FOUND"}
                if int(row["status"]) == int(AfterSaleStatus.FINISHED):
                    trans.rollback()          # 已完成：幂等返回，不再扣库存
                    return {"ok": True, "duplicate": True}
                if int(row["status"]) != int(AfterSaleStatus.WAIT_SHIP_EXCHANGE):
                    trans.rollback()
                    return {"ok": False, "reason": "BAD_STATUS",
                            "status": int(row["status"])}

                sku_id = int(row["exchange_sku_id"] or exchange_sku_id)
                qty = int(row["exchange_qty"] or exchange_qty)
                dup = conn.execute(
                    text("SELECT 1 FROM stock_log WHERE biz_type = :t"
                         " AND biz_no = :b AND sku_id = :s LIMIT 1"),
                    {"t": _ROW_EXCHANGE_OUT, "b": after_sale_no, "s": sku_id},
                ).first()
                if dup is None:
                    res = conn.execute(
                        text("UPDATE sku_stock SET sold = sold + :q, updated_at = :now"
                             " WHERE sku_id = :s AND total - locked - sold >= :q"),
                        {"q": qty, "s": sku_id, "now": now},
                    )
                    if res.rowcount == 0:
                        # 缺货：整笔回滚，工单留在"待发新件"，商家补货后能重试
                        trans.rollback()
                        return {"ok": False, "reason": "NO_STOCK", "sku_id": sku_id}
                    conn.execute(
                        text("INSERT INTO stock_log (sku_id, merchant_id, biz_type,"
                             " biz_no, delta_total, delta_locked, delta_sold, created_at)"
                             " SELECT :s, merchant_id, :t, :b, 0, 0, :q, :now"
                             "  FROM sku_stock WHERE sku_id = :s"),
                        {"s": sku_id, "t": _ROW_EXCHANGE_OUT, "b": after_sale_no,
                         "q": qty, "now": now},
                    )

                conn.execute(
                    text("UPDATE after_sale SET status = :to,"
                         " exchange_shipped_at = :now,"
                         " exchange_express_company = :co, exchange_tracking_no = :tn,"
                         " finished_at = :now, updated_at = :now,"
                         " active_key = CONCAT('CLOSED#', after_sale_no)"
                         " WHERE after_sale_no = :no AND status = :frm"),
                    {"to": int(AfterSaleStatus.FINISHED), "frm":
                     int(AfterSaleStatus.WAIT_SHIP_EXCHANGE), "co": express_company,
                     "tn": tracking_no, "no": after_sale_no, "now": now},
                )
                res = conn.execute(
                    text("UPDATE sub_order SET status = :to, updated_at = :now"
                         " WHERE sub_order_no = :sub AND status = :frm"),
                    {"to": int(sub_status_to), "frm": int(SubStatus.REFUNDING),
                     "sub": sub_order_no, "now": now},
                )
                if res.rowcount == 0:
                    trans.rollback()
                    return {"ok": False, "reason": "SUB_STATUS_CHANGED"}

                self._log_status(conn, sub_order_no, 2, int(SubStatus.REFUNDING),
                                 int(sub_status_to), 3, 0,
                                 f"换货发出 sku={sku_id} qty={qty} {tracking_no}", now)
                conn.execute(
                    text("INSERT INTO outbox (event_type, aggregate_id, payload, status,"
                         " retry_count, next_retry_at, created_at)"
                         " VALUES (:t, :a, :p, 0, 0, :now, :now)"),
                    {"t": "after_sale.exchanged", "a": after_sale_no,
                     "p": json.dumps({"after_sale_no": after_sale_no,
                                      "sub_order_no": sub_order_no,
                                      "parent_order_no": parent_order_no,
                                      "exchange_sku_id": sku_id,
                                      "exchange_qty": qty,
                                      "tracking_no": tracking_no,
                                      "buyer_id": buyer_id,
                                      "merchant_id": merchant_id},
                                     ensure_ascii=False),
                     "now": now},
                )
                trans.commit()
                return {"ok": True, "duplicate": False, "sku_id": sku_id,
                        "qty": qty}
            except IntegrityError:
                trans.rollback()
                raise

    def restore_stock(self, sku_id: int, qty: int, biz_no: str) -> None:
        """退款回补库存：sold -= qty（同时 available 自然增加）。幂等。

        只改 sold 不改 total：total 是"这个 SKU 一共进了多少货"，
        退货回补不是进货，动 total 会让库存流水彻底对不上。
        """
        if qty <= 0:
            return
        now = datetime.now()
        with self._engine.connect() as conn:
            trans = conn.begin()
            try:
                done = conn.execute(
                    text("SELECT 1 FROM stock_log WHERE biz_type = :t"
                         " AND biz_no = :b AND sku_id = :s LIMIT 1"),
                    {"t": _ROW_REFUND, "b": biz_no, "s": sku_id},
                ).first()
                if done is not None:
                    trans.rollback()
                    return
                res = conn.execute(
                    text("UPDATE sku_stock SET sold = sold - :q, updated_at = :now"
                         " WHERE sku_id = :s AND sold >= :q"),
                    {"q": qty, "s": sku_id, "now": now},
                )
                if res.rowcount == 0:
                    # 已售量不足：数据被人绕过流程改过，宁可报错也不能把 sold 搞成负数
                    trans.rollback()
                    raise ValueError(f"已售库存不足，无法回补：sku={sku_id} 需 {qty}")
                conn.execute(
                    text("INSERT INTO stock_log (sku_id, merchant_id, biz_type, biz_no,"
                         " delta_total, delta_locked, delta_sold, created_at)"
                         " SELECT :s, merchant_id, :t, :b, 0, 0, -:q, :now"
                         "  FROM sku_stock WHERE sku_id = :s"),
                    {"s": sku_id, "t": _ROW_REFUND, "b": biz_no, "q": qty, "now": now},
                )
                trans.commit()
            except IntegrityError:
                trans.rollback()
            except Exception:
                trans.rollback()
                raise

    def deduct_stock_exchange(self, sku_id: int, qty: int, biz_no: str) -> None:
        """换货新件出库：sold += qty，可售量不足直接报错。幂等。

        和 restore_stock 正好相反（那是 sold -= qty），所以流水类型也必须不同。
        条件更新里带 `total - locked - sold >= qty`：换货不能成为绕过库存校验的后门。
        """
        if qty <= 0:
            return
        now = datetime.now()
        with self._engine.connect() as conn:
            trans = conn.begin()
            try:
                done = conn.execute(
                    text("SELECT 1 FROM stock_log WHERE biz_type = :t"
                         " AND biz_no = :b AND sku_id = :s LIMIT 1"),
                    {"t": _ROW_EXCHANGE_OUT, "b": biz_no, "s": sku_id},
                ).first()
                if done is not None:
                    trans.rollback()
                    return
                res = conn.execute(
                    text("UPDATE sku_stock SET sold = sold + :q, updated_at = :now"
                         " WHERE sku_id = :s AND total - locked - sold >= :q"),
                    {"q": qty, "s": sku_id, "now": now},
                )
                if res.rowcount == 0:
                    trans.rollback()
                    raise ValueError(f"换货商品库存不足：sku={sku_id} 需 {qty}")
                conn.execute(
                    text("INSERT INTO stock_log (sku_id, merchant_id, biz_type, biz_no,"
                         " delta_total, delta_locked, delta_sold, created_at)"
                         " SELECT :s, merchant_id, :t, :b, 0, 0, :q, :now"
                         "  FROM sku_stock WHERE sku_id = :s"),
                    {"s": sku_id, "t": _ROW_EXCHANGE_OUT, "b": biz_no, "q": qty,
                     "now": now},
                )
                trans.commit()
            except IntegrityError:
                trans.rollback()
            except Exception:
                trans.rollback()
                raise

    # ==================================================================
    # 账号（users：1 买家 / 2 商家 / 3 平台，唯一键是 username+user_type）
    # ==================================================================
    _USER_COLS = ("id, user_no, user_type, merchant_id, username, password_hash,"
                  " nickname, phone, status")

    def find_user(self, username: str, user_type: int) -> dict | None:
        with self._engine.connect() as conn:
            r = conn.execute(
                text(f"SELECT {self._USER_COLS} FROM users"
                     "  WHERE username = :u AND user_type = :t"),
                {"u": username, "t": int(user_type)},
            ).mappings().first()
        return dict(r) if r is not None else None

    def get_user(self, user_id: int, user_type: int) -> dict | None:
        """按主键取账号。带 user_type：token 的 sub 是数字，
        不区分类型就可能把商家 id 当买家查出来。"""
        with self._engine.connect() as conn:
            r = conn.execute(
                text(f"SELECT {self._USER_COLS} FROM users"
                     "  WHERE id = :i AND user_type = :t"),
                {"i": int(user_id), "t": int(user_type)},
            ).mappings().first()
        return dict(r) if r is not None else None

    def create_buyer(self, *, phone: str, password_hash: str,
                     nickname: str) -> dict | None:
        """注册买家。username 就是手机号，merchant_id 固定 0（不属于任何商户）。

        并发注册同一手机号会撞 uk_username_type，这里返回 None 让服务层报冲突，
        而不是把 IntegrityError 冒到 500——唯一键才是真正的判重，预检查只为好提示。
        """
        now = datetime.now()
        user_no = self.next_no("B")
        try:
            with self._engine.begin() as conn:
                res = conn.execute(
                    text(
                        "INSERT INTO users (user_no, user_type, merchant_id, username,"
                        " password_hash, nickname, phone, status, created_at, updated_at)"
                        " VALUES (:no, 1, 0, :u, :ph, :nick, :phone, 1, :now, :now)"
                    ),
                    {"no": user_no, "u": phone, "ph": password_hash,
                     "nick": nickname, "phone": phone, "now": now},
                )
                uid = int(res.lastrowid)
        except IntegrityError:
            return None
        return {"id": uid, "user_no": user_no, "username": phone, "nickname": nickname}

    # ==================================================================
    # 运维辅助
    # ==================================================================
    def ping(self) -> bool:
        try:
            with self._engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            return True
        except Exception:      # noqa: BLE001
            return False
