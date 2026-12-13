# -*- coding: utf-8 -*-
"""商家后台仓储（MySQL）。

与 MySqlRepository 分开的原因：
  1. 买家侧（下单/库存扣减）是高频热路径，方法集必须小；
     商家侧是低频运营查询，带分页/筛选/联表，混在一起会让两边都难读。
  2. 商家侧所有写操作都必须带 merchant_id 条件——把它集中在同一个文件里，
     审计"有没有漏掉租户过滤"时只看一处就够了。
  3. 两者共用同一 engine 与连接池。

租户隔离铁律：
  - 每个 SELECT / UPDATE / DELETE 的 WHERE 都必须显式出现 merchant_id
  - 只按主键查的接口一律要求 (id, merchant_id) 复合条件
  - 查不到返回 None，服务层统一映射成 404（不区分"不存在"和"不属于你"，
    否则等于给攻击者提供存在性探测）
"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta

from sqlalchemy import bindparam, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError

__all__ = ["MerchantRepository"]

_BILL_STATUS = {0: "待确认", 1: "商家已确认", 2: "已打款", 3: "已驳回"}


def _bill_row(row) -> dict:
    """账单行 -> dict。金额统一 int，状态补中文名（前端直接用）。"""
    d = dict(row)
    for k in ("gmv", "commission", "refund_amount", "platform_fee",
              "settle_amount", "frozen_amount", "merchant_id"):
        if k in d and d[k] is not None:
            d[k] = int(d[k])
    d["status"] = int(d["status"])
    d["status_name"] = _BILL_STATUS.get(d["status"], "UNKNOWN")
    return d

SPU_STATUS_DRAFT = 0
SPU_STATUS_AUDIT = 1
SPU_STATUS_ON = 2
SPU_STATUS_OFF = 3
SPU_STATUS_REJECT = 4

SUB_CODE = {
    10: "PENDING_PAY", 20: "PAID", 30: "MERCHANT_CONFIRMED", 40: "SHIPPED",
    50: "RECEIVED", 60: "COMPLETED", 70: "CANCELLED", 80: "REFUNDING",
    90: "REFUNDED", 100: "PARTIAL_REFUNDED",
}

PARENT_CODE = {
    10: "PENDING_PAY", 20: "PAID", 30: "PARTIAL_SHIPPED", 40: "SHIPPED",
    50: "COMPLETED", 60: "CANCELLED", 70: "REFUNDING", 80: "REFUNDED",
    90: "PARTIAL_REFUNDED",
}


class MerchantRepository:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    # ==================================================================
    # 账号
    # ==================================================================
    def find_sku_spu(self, sku_id: int, *, merchant_id: int) -> int | None:
        with self._engine.connect() as conn:
            r = conn.execute(
                text("SELECT spu_id FROM sku WHERE id = :i AND merchant_id = :m"),
                {"i": sku_id, "m": merchant_id},
            ).first()
        return int(r[0]) if r is not None else None

    def get_merchant(self, merchant_id: int) -> dict | None:
        with self._engine.connect() as conn:
            r = conn.execute(
                text("SELECT id, merchant_no, name, contact_name, contact_phone,"
                     " status, is_self, commission_rate, settlement_cycle"
                     "  FROM merchant WHERE id = :m"),
                {"m": merchant_id},
            ).mappings().first()
        if r is None:
            return None
        d = dict(r)
        d["commission_rate"] = str(d["commission_rate"])
        return d

    def find_user(self, username: str, user_type: int) -> dict | None:
        with self._engine.connect() as conn:
            r = conn.execute(
                text("SELECT id, user_no, user_type, merchant_id, username,"
                     " password_hash, nickname, phone, status"
                     "  FROM users WHERE username = :u AND user_type = :t"),
                {"u": username, "t": user_type},
            ).mappings().first()
        return dict(r) if r is not None else None

    # ==================================================================
    # 号段（每次取一个号，单条 UPDATE 持行锁保证唯一）
    # ==================================================================
    def next_no(self, name: str, prefix: str) -> str:
        now = datetime.now()
        with self._engine.connect() as conn:
            trans = conn.begin()
            try:
                conn.execute(
                    text("INSERT IGNORE INTO seq (name, next_val, step, updated_at)"
                         " VALUES (:n, 1, 1, :now)"),
                    {"n": name, "now": now},
                )
                conn.execute(
                    text("UPDATE seq SET next_val = next_val + 1, updated_at = :now"
                         " WHERE name = :n"),
                    {"n": name, "now": now},
                )
                row = conn.execute(
                    text("SELECT next_val FROM seq WHERE name = :n"), {"n": name}
                ).first()
                trans.commit()
            except Exception:
                trans.rollback()
                raise
        return f"{prefix}{int(row[0]) - 1:06d}"

    # ==================================================================
    # 商品：SPU
    # ==================================================================
    def list_spus(self, *, merchant_id: int, keyword: str | None = None,
                  status: int | None = None, page: int = 1, size: int = 20
                  ) -> tuple[list[dict], int]:
        where = ["p.merchant_id = :m"]
        params: dict = {"m": merchant_id}
        if keyword:
            where.append("(p.title LIKE :kw OR p.spu_no LIKE :kw)")
            params["kw"] = f"%{keyword}%"
        if status is not None:
            where.append("p.status = :st")
            params["st"] = status
        cond = " AND ".join(where)

        with self._engine.connect() as conn:
            total = int(conn.execute(
                text(f"SELECT COUNT(*) FROM spu p WHERE {cond}"), params
            ).scalar() or 0)
            rows = conn.execute(
                text(
                    f"SELECT p.id, p.spu_no, p.title, p.subtitle, p.main_image,"
                    f"       p.status, p.category_id, p.updated_at"
                    f"  FROM spu p WHERE {cond}"
                    f" ORDER BY p.id DESC LIMIT :off, :lim"
                ),
                {**params, "off": (page - 1) * size, "lim": size},
            ).mappings().all()

        ids = [r["id"] for r in rows]
        agg: dict[int, dict] = {}
        if ids:
            with self._engine.connect() as conn:
                st = conn.execute(
                    text("SELECT spu_id, COUNT(*) AS sku_cnt,"
                         " COALESCE(SUM(price),0) AS price_sum,"
                         " COALESCE(MIN(price),0) AS price_min,"
                         " COALESCE(MAX(price),0) AS price_max"
                         "  FROM sku WHERE spu_id IN :ids AND merchant_id = :m"
                         " GROUP BY spu_id")
                    .bindparams(bindparam("ids", expanding=True)),
                    {"ids": ids, "m": merchant_id},
                ).mappings().all()
                for s in st:
                    agg[s["spu_id"]] = dict(s)

                stock = conn.execute(
                    text("SELECT k.spu_id, COALESCE(SUM(s.total),0) AS total,"
                         " COALESCE(SUM(s.locked),0) AS locked,"
                         " COALESCE(SUM(s.sold),0) AS sold"
                         "  FROM sku k LEFT JOIN sku_stock s ON s.sku_id = k.id"
                         " WHERE k.spu_id IN :ids AND k.merchant_id = :m"
                         " GROUP BY k.spu_id")
                    .bindparams(bindparam("ids", expanding=True)),
                    {"ids": ids, "m": merchant_id},
                ).mappings().all()
                stk = {s["spu_id"]: dict(s) for s in stock}

        out = []
        for r in rows:
            a = agg.get(r["id"], {})
            k = stk.get(r["id"], {})
            total_q = int(k.get("total", 0))
            locked = int(k.get("locked", 0))
            sold = int(k.get("sold", 0))
            out.append({
                "spu_id": r["id"],
                "spu_no": r["spu_no"],
                "title": r["title"],
                "subtitle": r["subtitle"],
                "main_image": r["main_image"],
                "status": r["status"],
                "category_id": r["category_id"],
                "sku_count": int(a.get("sku_cnt", 0)),
                "price_min": int(a.get("price_min", 0)),
                "price_max": int(a.get("price_max", 0)),
                "stock_total": total_q,
                "stock_locked": locked,
                "stock_sold": sold,
                "stock_available": total_q - locked - sold,
                "updated_at": r["updated_at"],
            })
        return out, total

    def get_spu(self, spu_id: int, *, merchant_id: int) -> dict | None:
        with self._engine.connect() as conn:
            r = conn.execute(
                text("SELECT id, spu_no, merchant_id, category_id, brand_id, title,"
                     " subtitle, main_image, detail, status, created_at, updated_at"
                     "  FROM spu WHERE id = :i AND merchant_id = :m"),
                {"i": spu_id, "m": merchant_id},
            ).mappings().first()
            if r is None:
                return None
            skus = conn.execute(
                text("SELECT k.id, k.sku_no, k.spec_text, k.spec, k.price,"
                     " k.market_price, k.image, k.status,"
                     " COALESCE(s.total,0) AS total, COALESCE(s.locked,0) AS locked,"
                     " COALESCE(s.sold,0) AS sold, COALESCE(s.warning_qty,0) AS warning_qty"
                     "  FROM sku k LEFT JOIN sku_stock s ON s.sku_id = k.id"
                     " WHERE k.spu_id = :i AND k.merchant_id = :m ORDER BY k.id"),
                {"i": spu_id, "m": merchant_id},
            ).mappings().all()

        d = dict(r)
        d["spu_id"] = d.pop("id")          # 对外统一字段名，避免前端两套命名
        d["skus"] = []
        for s in skus:
            total_q, locked, sold = int(s["total"]), int(s["locked"]), int(s["sold"])
            d["skus"].append({
                "sku_id": s["id"],
                "sku_no": s["sku_no"],
                "spec_text": s["spec_text"],
                "price": int(s["price"]),
                "market_price": int(s["market_price"]),
                "image": s["image"],
                "status": s["status"],
                "total": total_q,
                "locked": locked,
                "sold": sold,
                "available": total_q - locked - sold,
                "warning_qty": int(s["warning_qty"]),
            })
        return d

    def create_product_tx(self, *, merchant_id: int, category_id: int, title: str,
                          subtitle: str, main_image: str, detail: str, status: int,
                          skus: list[dict]) -> tuple[int, str, list[dict]]:
        """SPU + 全部 SKU + 初始库存 + 入库流水，单事务写入。

        必须原子：中途失败若已落库，就会留下一个"有商品没规格"的残缺记录，
        前台上架后用户点进去是空的，运营还得手工删。
        号段在事务外先领好，避免在事务里长时间持有 seq 行锁。
        """
        now = datetime.now()
        spu_no = self.next_no("spu_no", "SPU")
        sku_nos = [self.next_no("sku_no", "SKU") for _ in skus]

        with self._engine.begin() as conn:
            conn.execute(
                text("INSERT INTO spu (spu_no, merchant_id, category_id, brand_id,"
                     " title, subtitle, main_image, detail, status, created_at, updated_at)"
                     " VALUES (:no, :m, :c, 0, :t, :sub, :img, :d, :st, :now, :now)"),
                {"no": spu_no, "m": merchant_id, "c": category_id, "t": title,
                 "sub": subtitle, "img": main_image, "d": detail, "st": status,
                 "now": now},
            )
            spu_id = int(conn.execute(text("SELECT LAST_INSERT_ID()")).scalar())

            created: list[dict] = []
            for sku_no, s in zip(sku_nos, skus):
                conn.execute(
                    text("INSERT INTO sku (sku_no, spu_id, merchant_id, spec, spec_text,"
                         " price, market_price, image, status, created_at, updated_at)"
                         " VALUES (:no, :spu, :m, :spec, :spec_text, :p, :mp, :img,"
                         " :st, :now, :now)"),
                    {"no": sku_no, "spu": spu_id, "m": merchant_id,
                     "spec": "{}", "spec_text": s["spec_text"], "p": s["price"],
                     "mp": s.get("market_price") or 0, "img": s.get("image") or "",
                     "st": 1 if status == 2 else 0, "now": now},
                )
                sku_id = int(conn.execute(text("SELECT LAST_INSERT_ID()")).scalar())

                stock = int(s.get("stock") or 0)
                conn.execute(
                    text("INSERT INTO sku_stock (sku_id, merchant_id, total, locked,"
                         " sold, warning_qty, updated_at)"
                         " VALUES (:s, :m, :t, 0, 0, :w, :now)"),
                    {"s": sku_id, "m": merchant_id, "t": stock,
                     "w": int(s.get("warning_qty") or 5), "now": now},
                )
                if stock > 0:
                    conn.execute(
                        text("INSERT INTO stock_log (sku_id, merchant_id, biz_type,"
                             " biz_no, delta_total, delta_locked, delta_sold, created_at)"
                             " VALUES (:s, :m, 'ADJUST', :b, :q, 0, 0, :now)"),
                        {"s": sku_id, "m": merchant_id, "b": f"INIT-{sku_no}",
                         "q": stock, "now": now},
                    )
                created.append({"sku_id": sku_id, "sku_no": sku_no})
        return spu_id, spu_no, created

    def update_spu(self, spu_id: int, *, merchant_id: int, fields: dict) -> bool:
        allowed = {"title", "subtitle", "main_image", "detail", "category_id"}
        sets, params = [], {"i": spu_id, "m": merchant_id, "now": datetime.now()}
        for k, v in fields.items():
            if k in allowed:
                sets.append(f"{k} = :{k}")
                params[k] = v
        if not sets:
            return False
        sets.append("updated_at = :now")
        with self._engine.begin() as conn:
            res = conn.execute(
                text(f"UPDATE spu SET {', '.join(sets)} WHERE id = :i AND merchant_id = :m"),
                params,
            )
        return res.rowcount > 0

    def set_spu_status(self, spu_id: int, *, merchant_id: int, status: int) -> int:
        """改 SPU 状态并级联 SKU。

        SPU 上架(2)：SKU 全部启用；SPU 下架(3)：SKU 全部停用。
        否则会出现"商品下架了但 SKU 还能被下单"的漏洞——下单只校验 SKU 状态。
        """
        now = datetime.now()
        with self._engine.connect() as conn:
            trans = conn.begin()
            try:
                res = conn.execute(
                    text("UPDATE spu SET status = :st, updated_at = :now"
                         " WHERE id = :i AND merchant_id = :m"),
                    {"st": status, "i": spu_id, "m": merchant_id, "now": now},
                )
                if res.rowcount == 0:
                    trans.rollback()
                    return 0
                sku_status = 1 if status == SPU_STATUS_ON else 0
                conn.execute(
                    text("UPDATE sku SET status = :ss, updated_at = :now"
                         " WHERE spu_id = :i AND merchant_id = :m"),
                    {"ss": sku_status, "i": spu_id, "m": merchant_id, "now": now},
                )
                n = conn.execute(
                    text("SELECT COUNT(*) FROM sku WHERE spu_id = :i AND merchant_id = :m"),
                    {"i": spu_id, "m": merchant_id},
                ).scalar()
                trans.commit()
            except Exception:
                trans.rollback()
                raise
        return int(n or 0)

    def update_sku(self, sku_id: int, *, merchant_id: int, fields: dict) -> bool:
        allowed = {"price", "market_price", "spec_text", "image", "spec"}
        sets, params = [], {"i": sku_id, "m": merchant_id, "now": datetime.now()}
        for k, v in fields.items():
            if k in allowed:
                sets.append(f"{k} = :{k}")
                params[k] = v
        if not sets:
            return False
        sets.append("updated_at = :now")
        with self._engine.begin() as conn:
            res = conn.execute(
                text(f"UPDATE sku SET {', '.join(sets)} WHERE id = :i AND merchant_id = :m"),
                params,
            )
        return res.rowcount > 0

    def set_sku_status(self, sku_id: int, *, merchant_id: int, status: int) -> bool:
        with self._engine.begin() as conn:
            res = conn.execute(
                text("UPDATE sku SET status = :st, updated_at = :now"
                     " WHERE id = :i AND merchant_id = :m"),
                {"st": status, "i": sku_id, "m": merchant_id, "now": datetime.now()},
            )
        return res.rowcount > 0

    def list_skus(self, *, merchant_id: int, keyword: str | None = None,
                  status: int | None = None, low_stock: bool = False,
                  page: int = 1, size: int = 20) -> tuple[list[dict], int]:
        where = ["k.merchant_id = :m"]
        params: dict = {"m": merchant_id}
        if keyword:
            where.append("(k.sku_no LIKE :kw OR p.title LIKE :kw)")
            params["kw"] = f"%{keyword}%"
        if status is not None:
            where.append("k.status = :st")
            params["st"] = status
        if low_stock:
            where.append("COALESCE(s.warning_qty,0) > 0"
                         " AND (s.total - s.locked - s.sold) <= s.warning_qty")
        cond = " AND ".join(where)
        base = ("FROM sku k JOIN spu p ON p.id = k.spu_id"
                " LEFT JOIN sku_stock s ON s.sku_id = k.id")

        with self._engine.connect() as conn:
            total = int(conn.execute(
                text(f"SELECT COUNT(*) {base} WHERE {cond}"), params
            ).scalar() or 0)
            rows = conn.execute(
                text(
                    f"SELECT k.id, k.sku_no, k.spu_id, p.title, k.spec_text, k.price,"
                    f"       k.market_price, k.image, k.status,"
                    f"       COALESCE(s.total,0) AS total, COALESCE(s.locked,0) AS locked,"
                    f"       COALESCE(s.sold,0) AS sold,"
                    f"       COALESCE(s.warning_qty,0) AS warning_qty"
                    f" {base} WHERE {cond}"
                    f" ORDER BY k.id DESC LIMIT :off, :lim"
                ),
                {**params, "off": (page - 1) * size, "lim": size},
            ).mappings().all()

        out = []
        for r in rows:
            t, lk, sd = int(r["total"]), int(r["locked"]), int(r["sold"])
            out.append({
                "sku_id": r["id"], "sku_no": r["sku_no"], "spu_id": r["spu_id"],
                "title": r["title"], "spec_text": r["spec_text"],
                "price": int(r["price"]), "market_price": int(r["market_price"]),
                "image": r["image"], "status": r["status"],
                "total": t, "locked": lk, "sold": sd, "available": t - lk - sd,
                "warning_qty": int(r["warning_qty"]),
                "is_low": bool(int(r["warning_qty"]) > 0 and (t - lk - sd) <= int(r["warning_qty"])),
            })
        return out, total

    # ==================================================================
    # 库存
    # ==================================================================
    def adjust_stock(self, sku_id: int, *, merchant_id: int, new_total: int,
                     biz_no: str) -> tuple[bool, str, int]:
        """设置总库存。返回 (是否成功, 失败原因, 本次 delta)。

        绝不直接 UPDATE total = n 了事：
          - 先加行锁读三态，校验 new_total >= locked + sold
          - 条件更新把校验下推到 WHERE，即使读后状态变了也不会写坏
          - 写 ADJUST 流水（biz_no 唯一），让库存变化可追溯、可对账
        """
        now = datetime.now()
        with self._engine.connect() as conn:
            trans = conn.begin()
            try:
                row = conn.execute(
                    text("SELECT total, locked, sold FROM sku_stock"
                         " WHERE sku_id = :s AND merchant_id = :m FOR UPDATE"),
                    {"s": sku_id, "m": merchant_id},
                ).first()
                if row is None:
                    trans.rollback()
                    return False, "SKU 不存在或不属于当前商家", 0

                cur_total, locked, sold = int(row[0]), int(row[1]), int(row[2])
                if new_total < 0:
                    trans.rollback()
                    return False, "库存不能为负", 0
                occupied = locked + sold
                if new_total < occupied:
                    trans.rollback()
                    return (False,
                            f"库存不能小于已占用数量：已锁定 {locked} + 已售 {sold} = {occupied}",
                            0)

                res = conn.execute(
                    text("UPDATE sku_stock SET total = :t, updated_at = :now"
                         " WHERE sku_id = :s AND merchant_id = :m"
                         "   AND :t >= locked + sold"),
                    {"t": new_total, "s": sku_id, "m": merchant_id, "now": now},
                )
                if res.rowcount == 0:
                    trans.rollback()
                    return False, "库存已被并发修改，请刷新后重试", 0

                delta = new_total - cur_total
                if delta != 0:
                    conn.execute(
                        text("INSERT INTO stock_log (sku_id, merchant_id, biz_type,"
                             " biz_no, delta_total, delta_locked, delta_sold, created_at)"
                             " VALUES (:s, :m, 'ADJUST', :b, :d, 0, 0, :now)"),
                        {"s": sku_id, "m": merchant_id, "b": biz_no, "d": delta,
                         "now": now},
                    )
                trans.commit()
                return True, "", delta
            except Exception:
                trans.rollback()
                raise

    def set_warning_qty(self, sku_id: int, *, merchant_id: int, warning_qty: int) -> bool:
        with self._engine.begin() as conn:
            res = conn.execute(
                text("UPDATE sku_stock SET warning_qty = :w, updated_at = :now"
                     " WHERE sku_id = :s AND merchant_id = :m"),
                {"w": warning_qty, "s": sku_id, "m": merchant_id,
                 "now": datetime.now()},
            )
        return res.rowcount > 0

    def list_stock_logs(self, sku_id: int, *, merchant_id: int,
                        page: int = 1, size: int = 20) -> tuple[list[dict], int]:
        cond = "sku_id = :s AND merchant_id = :m"
        params = {"s": sku_id, "m": merchant_id}
        with self._engine.connect() as conn:
            total = int(conn.execute(
                text(f"SELECT COUNT(*) FROM stock_log WHERE {cond}"), params
            ).scalar() or 0)
            rows = conn.execute(
                text(f"SELECT biz_type, biz_no, delta_total, delta_locked, delta_sold,"
                     f"       created_at FROM stock_log WHERE {cond}"
                     f" ORDER BY id DESC LIMIT :off, :lim"),
                {**params, "off": (page - 1) * size, "lim": size},
            ).mappings().all()
        return [dict(r) for r in rows], total

    # ==================================================================
    # 订单（子单视角）
    # ==================================================================
    def list_sub_orders(self, *, merchant_id: int, statuses: list[int] | None = None,
                        keyword: str | None = None, start: date | None = None,
                        end: date | None = None, page: int = 1, size: int = 20
                        ) -> tuple[list[dict], int]:
        where = ["s.merchant_id = :m"]
        params: dict = {"m": merchant_id}
        if statuses:
            where.append("s.status IN :sts")
        if keyword:
            where.append("(s.sub_order_no LIKE :kw OR s.parent_order_no LIKE :kw)")
            params["kw"] = f"%{keyword}%"
        if start:
            where.append("s.created_at >= :start")
            params["start"] = datetime.combine(start, datetime.min.time())
        if end:
            where.append("s.created_at < :end")
            params["end"] = datetime.combine(end, datetime.min.time()) + timedelta(days=1)
        cond = " AND ".join(where)

        def _q(stmt: str):
            q = text(stmt)
            if statuses:
                q = q.bindparams(bindparam("sts", expanding=True))
                params["sts"] = statuses
            return q

        with self._engine.connect() as conn:
            total = int(conn.execute(
                _q(f"SELECT COUNT(*) FROM sub_order s WHERE {cond}"), params
            ).scalar() or 0)
            rows = conn.execute(
                _q(f"SELECT s.sub_order_no, s.parent_order_no, s.goods_amount,"
                   f"       s.discount_amount, s.freight_amount, s.pay_amount,"
                   f"       s.commission_amount, s.merchant_receivable, s.status,"
                   f"       s.shipped_at, s.created_at"
                   f"  FROM sub_order s WHERE {cond}"
                   f" ORDER BY s.id DESC LIMIT :off, :lim"),
                {**params, "off": (page - 1) * size, "lim": size},
            ).mappings().all()

            nos = [r["sub_order_no"] for r in rows]
            first_item: dict[str, dict] = {}
            if nos:
                items = conn.execute(
                    text("SELECT sub_order_no, title, spec_text, image, qty"
                         "  FROM order_item WHERE sub_order_no IN :nos ORDER BY id")
                    .bindparams(bindparam("nos", expanding=True)),
                    {"nos": nos},
                ).mappings().all()
                for it in items:
                    first_item.setdefault(it["sub_order_no"], dict(it))

        out = []
        for r in rows:
            it = first_item.get(r["sub_order_no"], {})
            out.append({
                "sub_order_no": r["sub_order_no"],
                "parent_order_no": r["parent_order_no"],
                "status": r["status"],
                "status_name": SUB_CODE.get(r["status"], "UNKNOWN"),
                "goods_amount": int(r["goods_amount"]),
                "discount_amount": int(r["discount_amount"]),
                "freight_amount": int(r["freight_amount"]),
                "pay_amount": int(r["pay_amount"]),
                "commission_amount": int(r["commission_amount"]),
                "merchant_receivable": int(r["merchant_receivable"]),
                "title": it.get("title", ""),
                "spec_text": it.get("spec_text", ""),
                "image": it.get("image", ""),
                "qty": int(it.get("qty", 0)),
                "shipped_at": r["shipped_at"],
                "created_at": r["created_at"],
            })
        return out, total

    def get_sub_order(self, sub_order_no: str, *, merchant_id: int) -> dict | None:
        with self._engine.connect() as conn:
            s = conn.execute(
                text("SELECT sub_order_no, parent_order_no, merchant_id, goods_amount,"
                     " discount_amount, freight_amount, pay_amount, commission_rate,"
                     " commission_amount, merchant_receivable, status, shipped_at,"
                     " received_at, completed_at, created_at"
                     "  FROM sub_order WHERE sub_order_no = :no AND merchant_id = :m"),
                {"no": sub_order_no, "m": merchant_id},
            ).mappings().first()
            if s is None:
                return None

            parent = conn.execute(
                text("SELECT status, created_at FROM parent_order WHERE order_no = :p"),
                {"p": s["parent_order_no"]},
            ).mappings().first()
            items = conn.execute(
                text("SELECT sku_id, sku_no, title, spec_text, image, unit_price, qty,"
                     " share_discount, amount FROM order_item"
                     " WHERE sub_order_no = :no ORDER BY id"),
                {"no": sub_order_no},
            ).mappings().all()
            ships = conn.execute(
                text("SELECT express_company, tracking_no, package_seq, shipped_at, remark"
                     "  FROM sub_order_shipment WHERE sub_order_no = :no"
                     " ORDER BY package_seq"),
                {"no": sub_order_no},
            ).mappings().all()
            # 收件人读的是快照表，不是地址簿：买家改地址簿不会改动已下单的配送信息
            receiver = conn.execute(
                text("SELECT receiver_name, phone, province, city, district, detail"
                     "  FROM order_receiver WHERE parent_order_no = :p"),
                {"p": s["parent_order_no"]},
            ).mappings().first()

        d = dict(s)
        d["commission_rate"] = str(d["commission_rate"])
        d["status_name"] = SUB_CODE.get(d["status"], "UNKNOWN")
        d["parent_status"] = parent["status"] if parent else None
        d["parent_status_name"] = PARENT_CODE.get(d["parent_status"], "UNKNOWN") \
            if parent else None
        d["items"] = [{
            "sku_id": it["sku_id"], "sku_no": it["sku_no"], "title": it["title"],
            "spec_text": it["spec_text"], "image": it["image"],
            "unit_price": int(it["unit_price"]), "qty": int(it["qty"]),
            "discount": int(it["share_discount"]), "amount": int(it["amount"]),
        } for it in items]
        d["shipments"] = [dict(x) for x in ships]
        d["receiver"] = (
            {
                "receiver_name": receiver["receiver_name"],
                "phone": receiver["phone"],
                "province": receiver["province"],
                "city": receiver["city"],
                "district": receiver["district"] or "",
                "detail": receiver["detail"],
                "full_address": f"{receiver['province']}{receiver['city']}"
                                f"{receiver['district'] or ''}{receiver['detail']}",
            }
            if receiver else None
        )
        return d

    def cas_sub_status(self, sub_order_no: str, from_statuses: list[int],
                       to_status: int, *, merchant_id: int,
                       shipped_at: datetime | None = None) -> bool:
        """子单状态 CAS。from 允许多个（PAID 直接发货，或先接单再发货）。

        影响 0 行 = 并发冲突或状态已变，由服务层返回 409。
        """
        now = datetime.now()
        stmt = text("UPDATE sub_order SET status = :to, updated_at = :now"
                    + (", shipped_at = :sh" if shipped_at else "")
                    + " WHERE sub_order_no = :no AND merchant_id = :m"
                      " AND status IN :froms").bindparams(
            bindparam("froms", expanding=True))
        params = {"to": int(to_status), "now": now, "no": sub_order_no,
                  "m": merchant_id, "froms": [int(x) for x in from_statuses]}
        if shipped_at:
            params["sh"] = shipped_at
        with self._engine.begin() as conn:
            res = conn.execute(stmt, params)
        return res.rowcount > 0

    def get_category(self, category_id: int) -> dict | None:
        with self._engine.connect() as conn:
            r = conn.execute(
                text("SELECT id, parent_id, name, level, status, commission_rate"
                     "  FROM category WHERE id = :i"),
                {"i": category_id},
            ).mappings().first()
        return dict(r) if r is not None else None

    def ship_sub_order(self, *, sub_order_no: str, merchant_id: int,
                       from_statuses: list[int], express_company: str,
                       tracking_no: str, operator_id: int = 0,
                       remark: str = "") -> tuple[bool, str, int]:
        """发货：状态 CAS 与写发货单必须在同一事务。

        分开做会出现"状态已发货但物流单没写进去"或反之，
        这种半成品状态在对账和客诉时最难解释。
        返回 (成功, 失败原因, 包裹序号)。
        """
        now = datetime.now()
        with self._engine.connect() as conn:
            trans = conn.begin()
            try:
                res = conn.execute(
                    text("UPDATE sub_order SET status = :to, shipped_at = :now,"
                         " updated_at = :now"
                         " WHERE sub_order_no = :no AND merchant_id = :m"
                         "   AND status IN :froms")
                    .bindparams(bindparam("froms", expanding=True)),
                    {"to": 40, "now": now, "no": sub_order_no, "m": merchant_id,
                     "froms": [int(x) for x in from_statuses]},
                )
                if res.rowcount == 0:
                    trans.rollback()
                    return False, "子单状态已变更或不满足发货条件", 0

                seq = int(conn.execute(
                    text("SELECT COALESCE(MAX(package_seq),0) + 1 FROM sub_order_shipment"
                         " WHERE sub_order_no = :no"),
                    {"no": sub_order_no},
                ).scalar() or 1)
                conn.execute(
                    text("INSERT INTO sub_order_shipment"
                         " (sub_order_no, merchant_id, express_company, tracking_no,"
                         "  package_seq, shipped_at, operator_id, remark, created_at)"
                         " VALUES (:no, :m, :c, :t, :seq, :now, :op, :rm, :now)"),
                    {"no": sub_order_no, "m": merchant_id, "c": express_company,
                     "t": tracking_no, "seq": seq, "now": now, "op": operator_id,
                     "rm": remark},
                )
                trans.commit()
                return True, "", seq
            except IntegrityError as e:
                trans.rollback()
                if "uk_tracking" in str(e):
                    return False, "该运单号已被使用，请检查是否重复录入", 0
                raise
            except Exception:
                trans.rollback()
                raise

    def add_shipment(self, *, sub_order_no: str, merchant_id: int,
                     express_company: str, tracking_no: str,
                     operator_id: int = 0, remark: str = "") -> int:
        now = datetime.now()
        with self._engine.connect() as conn:
            trans = conn.begin()
            try:
                seq = int(conn.execute(
                    text("SELECT COALESCE(MAX(package_seq),0) + 1 FROM sub_order_shipment"
                         " WHERE sub_order_no = :no"),
                    {"no": sub_order_no},
                ).scalar() or 1)
                conn.execute(
                    text("INSERT INTO sub_order_shipment"
                         " (sub_order_no, merchant_id, express_company, tracking_no,"
                         "  package_seq, shipped_at, operator_id, remark, created_at)"
                         " VALUES (:no, :m, :c, :t, :seq, :now, :op, :rm, :now)"),
                    {"no": sub_order_no, "m": merchant_id, "c": express_company,
                     "t": tracking_no, "seq": seq, "now": now, "op": operator_id,
                     "rm": remark},
                )
                trans.commit()
                return seq
            except Exception:
                trans.rollback()
                raise

    def sub_statuses_of_parent(self, parent_order_no: str) -> list[int]:
        with self._engine.connect() as conn:
            rows = conn.execute(
                text("SELECT status FROM sub_order WHERE parent_order_no = :p"
                     " ORDER BY sub_order_no"),
                {"p": parent_order_no},
            ).all()
        return [int(r[0]) for r in rows]

    def cas_parent_status(self, parent_order_no: str, from_status: int,
                          to_status: int) -> bool:
        with self._engine.begin() as conn:
            res = conn.execute(
                text("UPDATE parent_order SET status = :to, updated_at = :now"
                     " WHERE order_no = :no AND status = :frm"),
                {"to": int(to_status), "no": parent_order_no, "frm": int(from_status),
                 "now": datetime.now()},
            )
        return res.rowcount > 0

    def get_parent_status(self, parent_order_no: str) -> int | None:
        with self._engine.connect() as conn:
            r = conn.execute(
                text("SELECT status FROM parent_order WHERE order_no = :p"),
                {"p": parent_order_no},
            ).first()
        return int(r[0]) if r is not None else None

    # ==================================================================
    # 结算
    # ==================================================================
    def settlement_summary(self, *, merchant_id: int) -> dict:
        """结算口径：
        待结算 = 已完成(60)但还没进结算单的子单应收
        冻结   = 退款中(80) 的子单应收（售后处理中，钱既不算给商家也不能再卖）
        已退款 = refund 表里成功的退款金额之和（不是子单实付之和：
                 部分退款的子单是 PARTIAL_REFUNDED(100)，按实付统计会虚高）
        已结算 = settlement_bill 里 status=2（已打款）的 settle_amount 之和
        """
        with self._engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT"
                    " COALESCE(SUM(CASE WHEN status = 60 THEN merchant_receivable END),0)"
                    "   AS completed_receivable,"
                    " COALESCE(SUM(CASE WHEN status = 60 THEN pay_amount END),0)"
                    "   AS completed_gmv,"
                    " COALESCE(SUM(CASE WHEN status = 60 THEN commission_amount END),0)"
                    "   AS completed_commission,"
                    " COALESCE(SUM(CASE WHEN status IN (20,30,40,50) THEN merchant_receivable END),0)"
                    "   AS pending_receivable,"
                    " COALESCE(SUM(CASE WHEN status IN (20,30,40,50) THEN pay_amount END),0)"
                    "   AS pending_gmv,"
                    " COALESCE(SUM(CASE WHEN status IN (80) THEN merchant_receivable END),0)"
                    "   AS frozen_receivable,"
                    " COALESCE((SELECT SUM(r.amount) FROM refund r"
                    "            WHERE r.merchant_id = sub_order.merchant_id"
                    "              AND r.status = 1), 0) AS refunded_amount"
                    "  FROM sub_order WHERE merchant_id = :m"),
                {"m": merchant_id},
            ).mappings().first()

            settled = conn.execute(
                text("SELECT COALESCE(SUM(settle_amount),0) AS amt, COUNT(*) AS cnt"
                     "  FROM settlement_bill WHERE merchant_id = :m AND status = 2"),
                {"m": merchant_id},
            ).mappings().first()

            bill_cnt = conn.execute(
                text("SELECT COUNT(*) FROM settlement_bill WHERE merchant_id = :m"),
                {"m": merchant_id},
            ).scalar()

            unbilled = conn.execute(
                text("SELECT COUNT(*) FROM sub_order s"
                     " WHERE s.merchant_id = :m AND s.status = 60"
                     "   AND NOT EXISTS (SELECT 1 FROM settlement_detail d"
                     "                    WHERE d.sub_order_no = s.sub_order_no"
                     "                      AND d.item_type = 1)"),
                {"m": merchant_id},
            ).scalar()

            bal = conn.execute(
                text("SELECT available, frozen FROM account_balance"
                     " WHERE account_type = 2 AND account_id = :m"),
                {"m": merchant_id},
            ).mappings().first()

        return {
            "pending_settlement": int(row["pending_receivable"]),
            "pending_gmv": int(row["pending_gmv"]),
            "completed_receivable": int(row["completed_receivable"]),
            "completed_gmv": int(row["completed_gmv"]),
            "completed_commission": int(row["completed_commission"]),
            "frozen_receivable": int(row["frozen_receivable"]),
            "refunded_amount": int(row["refunded_amount"]),
            "settled_amount": int(settled["amt"]),
            "settled_bill_count": int(settled["cnt"]),
            "bill_count": int(bill_cnt or 0),
            "account_available": int(bal["available"]) if bal else 0,
            "account_frozen": int(bal["frozen"]) if bal else 0,
            "unbilled_completed": int(unbilled or 0),
            "note": ("已完成未出账 = unbilled_completed（等 scripts/settle 跑批）；"
                     "settled_amount 只统计已打款(status=2)的账单"),
        }

    def list_bills(self, *, merchant_id: int, page: int = 1, size: int = 20
                   ) -> tuple[list[dict], int]:
        cond = "merchant_id = :m"
        params = {"m": merchant_id}
        with self._engine.connect() as conn:
            total = int(conn.execute(
                text(f"SELECT COUNT(*) FROM settlement_bill WHERE {cond}"), params
            ).scalar() or 0)
            rows = conn.execute(
                text(f"SELECT bill_no, period_start, period_end, gmv, commission,"
                     f"       refund_amount, platform_fee, settle_amount, frozen_amount,"
                     f"       status, paid_at, created_at FROM settlement_bill"
                     f" WHERE {cond} ORDER BY period_start DESC LIMIT :off, :lim"),
                {**params, "off": (page - 1) * size, "lim": size},
            ).mappings().all()
        return [_bill_row(r) for r in rows], total

    def get_bill(self, bill_no: str, *, merchant_id: int | None = None) -> dict | None:
        """按单号查账单。merchant_id 传了就顺带校验归属（越权一律当不存在）。"""
        conds = ["bill_no = :no"]
        params: dict = {"no": bill_no}
        if merchant_id is not None:
            conds.append("merchant_id = :m")
            params["m"] = merchant_id
        with self._engine.connect() as conn:
            row = conn.execute(
                text(f"SELECT bill_no, merchant_id, period_start, period_end, gmv,"
                     f"       commission, refund_amount, platform_fee, settle_amount,"
                     f"       frozen_amount, status, paid_at, paid_voucher, created_at"
                     f"  FROM settlement_bill WHERE {' AND '.join(conds)}"),
                params,
            ).mappings().first()
        return _bill_row(row) if row else None

    def cas_bill_status(self, bill_no: str, *, from_status: int, to_status: int,
                        merchant_id: int | None = None, paid_voucher: str = "",
                        now: datetime | None = None) -> bool:
        """账单状态 CAS。0待确认 → 1商家已确认（或 3已驳回）→ 2已打款。

        CAS 而不是直接 UPDATE：商家点两次"确认"、或财务打款和商家驳回同时发生，
        只有一条能成功，不会出现"已打款又被驳回"这种自相矛盾的账单。
        """
        now = now or datetime.now()
        sets = ["status = :to", "updated_at = :now"]
        params: dict = {"to": int(to_status), "frm": int(from_status),
                        "no": bill_no, "now": now}
        if int(to_status) == 2:
            sets += ["paid_at = :now", "paid_voucher = :v"]
            params["v"] = paid_voucher
        conds = "bill_no = :no AND status = :frm"
        if merchant_id is not None:
            conds += " AND merchant_id = :m"
            params["m"] = merchant_id
        with self._engine.connect() as conn:
            res = conn.execute(
                text(f"UPDATE settlement_bill SET {', '.join(sets)} WHERE {conds}"),
                params)
            conn.commit()
            return res.rowcount > 0

    def payout_candidates(self, *, merchant_id: int | None = None,
                          bill_nos: list[str] | None = None) -> list[dict]:
        """待打款账单（status=1 商家已确认）。财务跑批就扫这个列表。"""
        conds = ["status = 1"]
        params: dict = {}
        if merchant_id is not None:
            conds.append("merchant_id = :m")
            params["m"] = merchant_id
        if bill_nos:
            conds.append("bill_no IN :nos")
            params["nos"] = bill_nos
        sql = (f"SELECT bill_no, merchant_id, period_start, period_end, gmv,"
               f"       commission, refund_amount, platform_fee, settle_amount,"
               f"       frozen_amount, status, paid_at, paid_voucher, created_at"
               f"  FROM settlement_bill WHERE {' AND '.join(conds)}"
               f" ORDER BY merchant_id, period_start")
        with self._engine.connect() as conn:
            rows = conn.execute(
                text(sql).bindparams(bindparam("nos", expanding=True))
                if bill_nos else text(sql), params,
            ).mappings().all()
        return [_bill_row(r) for r in rows]

    # ==================================================================
    # 审计
    # ==================================================================
    def add_operation_log(self, *, operator_id: int, operator_type: int,
                          merchant_id: int, action: str, target: str,
                          before=None, after=None, reason: str = "",
                          ip: str = "") -> None:
        """写审计日志。

        两个坑都踩过，写在这里免得再犯：
          1. before / after 是 MySQL 保留字，列名必须反引号
          2. 这两列是 JSON 类型，不能写空字符串（3140 Invalid JSON text），
             空值只能写 NULL 或合法的 JSON 文本
        """
        def _j(v):
            if v is None or v == "":
                return None
            return json.dumps(v, ensure_ascii=False, default=str)

        with self._engine.begin() as conn:
            conn.execute(
                text("INSERT INTO operation_log (operator_id, operator_type,"
                     " merchant_id, action, target, `before`, `after`, reason, ip,"
                     " created_at)"
                     " VALUES (:op, :ot, :m, :a, :t, :b, :af, :r, :ip, :now)"),
                {"op": operator_id, "ot": operator_type, "m": merchant_id,
                 "a": action, "t": target, "b": _j(before), "af": _j(after),
                 "r": reason, "ip": ip, "now": datetime.now()},
            )

    def ping(self) -> bool:
        try:
            with self._engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            return True
        except Exception:      # noqa: BLE001
            return False
