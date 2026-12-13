# -*- coding: utf-8 -*-
"""C 端商城仓储（MySQL）：商品浏览 + 购物车 + 我的订单。

为什么单独一个文件，而不是塞进 MySqlRepository：
  MySqlRepository 是下单/扣库存的热路径，方法集必须小且只关心"能不能安全扣减"。
  商品浏览是**读多写少**的展示型查询，带联表、聚合、排序、分页，混进去会让
  热路径文件长到没人愿意读完。商家侧（merchant_mysql）已经是同一个理由分出去的。

四条硬规则（都有测试锁）：
  1. **列表价格必须来自聚合子查询，不能 join 完再 DISTINCT**。
     一个 SPU 有 N 个 SKU，直接 join 会得到 N 行同款商品；用 DISTINCT 去重后
     min(price) 就变成"任意一个 SKU 的价格"，排序结果随机漂移。
  2. **排序字段走白名单**。`ORDER BY {客户端传的字符串}` 是标准的注入入口，
     参数绑定救不了列名。
  3. **购物车不存价格**。存了就必然出现"购物车里 99 元、下单变 129 元"，
     或者更糟——按旧价收钱。价格和可售量每次读的时候实时取。
  4. **失效商品不静默隐藏**。SKU 停用 / SPU 下架 / 卖光了，都要带着
     `invalid_reason` 返回，否则用户看到"购物车里有 3 件，结算只算 2 件"。
"""
from __future__ import annotations

from sqlalchemy import bindparam, text
from sqlalchemy.engine import Engine

from app.domain.state_machine import PARENT_STATUS_CN

__all__ = ["ShopRepository"]

SPU_STATUS_ON = 2

# 排序白名单：键是接口参数，值是真实 SQL 片段（列名不可能被参数绑定替换）
_SORT_SQL = {
    "default": "agg.sold DESC, s.id DESC",
    "new": "s.id DESC",
    "price_asc": "agg.min_price ASC, s.id DESC",
    "price_desc": "agg.min_price DESC, s.id DESC",
    "sales": "agg.sold DESC, s.id DESC",
}

PARENT_STATUS_NAME = PARENT_STATUS_CN

# 可下单的 SPU 状态 + 可下单的商家状态。平台冻结商家后，
# 他的商品必须立刻从 C 端消失——冻结只挡登录、不挡卖货等于没冻结。
_LIVE_PRODUCT_WHERE = "s.status = :on_status AND m.status = 1"


class ShopRepository:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    # ==================================================================
    # 类目
    # ==================================================================
    def list_categories(self) -> list[dict]:
        """类目平铺返回，带商品数。前端自己按 parent_id 组树。

        为什么不在 SQL 里递归成树：MySQL 8 的 CTE 能写，但类目最多三级，
        前端一个 groupBy 就够，把递归放 SQL 里只是让后面改需求时更难动。
        """
        with self._engine.connect() as conn:
            cats = conn.execute(
                text("SELECT id, parent_id, name, level, sort FROM category"
                     " WHERE status = 1 ORDER BY level, sort, id")
            ).all()
            # 只统计"上架 + 至少有一个启用 SKU"的 SPU，和商品列表同一口径。
            # 少了 k.status = 1 这个条件，一级类目会显示 7 而列表里只有 2 个，
            # 用户点进去发现"有 7 个商品"却什么都看不到。
            own_rows = conn.execute(
                text("""
                    SELECT s.category_id AS cid, COUNT(DISTINCT s.id) AS n
                      FROM spu s
                      JOIN sku k ON k.spu_id = s.id AND k.status = 1
                     WHERE s.status = 2
                     GROUP BY s.category_id
                """)
            ).all()

        count: dict[int, int] = {int(r.cid): int(r.n) for r in own_rows}
        # 一级类目要含子类目的商品数：自底向上累加（类目最多三级）
        for lv in (3, 2):
            for c in cats:
                if int(c.level) == lv and int(c.parent_id):
                    pid = int(c.parent_id)
                    count[pid] = count.get(pid, 0) + count.get(int(c.id), 0)

        return [
            {"id": int(r.id), "parent_id": int(r.parent_id), "name": r.name,
             "level": int(r.level), "spu_count": count.get(int(r.id), 0)}
            for r in cats
        ]

    # ==================================================================
    # 商品
    # ==================================================================
    def list_products(self, *, keyword: str | None = None,
                      category_id: int | None = None, merchant_id: int | None = None,
                      sort: str = "default", page: int = 1, size: int = 20
                      ) -> tuple[list[dict], int]:
        order_sql = _SORT_SQL.get(sort) or _SORT_SQL["default"]
        where = [_LIVE_PRODUCT_WHERE]
        params: dict = {"on_status": SPU_STATUS_ON}
        if keyword:
            where.append("(s.title LIKE :kw OR s.subtitle LIKE :kw)")
            params["kw"] = f"%{keyword}%"
        if category_id:
            # 选中父类目要连带子类目，否则点了"服饰"什么都搜不到
            where.append("(s.category_id = :cid OR c.parent_id = :cid)")
            params["cid"] = category_id
        if merchant_id:
            where.append("s.merchant_id = :mid")
            params["mid"] = merchant_id
        where_sql = " AND ".join(where)

        agg_sql = f"""
            SELECT k.spu_id,
                   MIN(k.price)                      AS min_price,
                   MAX(k.price)                      AS max_price,
                   COUNT(*)                          AS sku_count,
                   COALESCE(SUM(st.total - st.locked - st.sold), 0) AS available,
                   COALESCE(SUM(st.sold), 0)         AS sold
              FROM sku k
              LEFT JOIN sku_stock st ON st.sku_id = k.id
             WHERE k.status = 1
             GROUP BY k.spu_id
        """

        # count 必须和 list 用同一套口径：都只算"上架且有启用 SKU"的 SPU。
        # 少了这个 JOIN，会统计出"共 13 件、只列出 6 个"——上架但 SKU 全停用的 SPU
        # 在列表里被 agg 内连接过滤掉，count 却把它算进去了。
        count_sql = text(
            f"SELECT COUNT(*) FROM spu s"
            f" JOIN ({agg_sql}) agg ON agg.spu_id = s.id"
            f" LEFT JOIN category c ON c.id = s.category_id"
            f" JOIN merchant m ON m.id = s.merchant_id"
            f" WHERE {where_sql}"
        )
        list_sql = text(
            f"""
            SELECT s.id, s.spu_no, s.merchant_id, s.title, s.subtitle, s.main_image,
                   s.category_id, s.created_at,
                   c.name AS category_name, m.name AS merchant_name, m.is_self,
                   agg.min_price, agg.max_price, agg.sku_count, agg.available, agg.sold
              FROM spu s
              JOIN ({agg_sql}) agg ON agg.spu_id = s.id
              LEFT JOIN category c ON c.id = s.category_id
              JOIN merchant m ON m.id = s.merchant_id
             WHERE {where_sql}
             ORDER BY {order_sql}
             LIMIT :limit OFFSET :offset
            """
        ).bindparams(bindparam("limit"), bindparam("offset"))

        with self._engine.connect() as conn:
            total = int(conn.execute(count_sql, params).scalar() or 0)
            rows = conn.execute(
                list_sql,
                {**params, "limit": size, "offset": (page - 1) * size},
            ).all()
        return [self._product_row(r) for r in rows], total

    def get_product(self, spu_id: int) -> dict | None:
        """详情：SPU + 全部启用 SKU（含三态库存）。

        下架/停用的 SKU 也返回，但带 `enabled=false`——直接过滤掉会让
        "这个商品有黑色和白色"变成"只有黑色"，用户以为商家少发了货。
        """
        with self._engine.connect() as conn:
            r = conn.execute(
                text(
                    f"""
                    SELECT s.id, s.spu_no, s.merchant_id, s.title, s.subtitle,
                           s.main_image, s.detail, s.category_id, s.status,
                           c.name AS category_name, m.name AS merchant_name,
                           m.is_self, m.status AS merchant_status
                      FROM spu s
                      LEFT JOIN category c ON c.id = s.category_id
                      JOIN merchant m ON m.id = s.merchant_id
                     WHERE s.id = :id
                    """
                ),
                {"id": spu_id},
            ).first()
            if r is None:
                return None
            skus = conn.execute(
                text(
                    """
                    SELECT k.id, k.sku_no, k.spec_text, k.price, k.market_price,
                           k.image, k.status,
                           COALESCE(st.total, 0)  AS total,
                           COALESCE(st.locked, 0) AS locked,
                           COALESCE(st.sold, 0)   AS sold
                      FROM sku k
                      LEFT JOIN sku_stock st ON st.sku_id = k.id
                     WHERE k.spu_id = :id
                     ORDER BY k.price, k.id
                    """
                ),
                {"id": spu_id},
            ).all()

        vo = self._product_row(r)
        vo["detail"] = r.detail or ""
        vo["on_sale"] = int(r.status) == SPU_STATUS_ON and int(r.merchant_status) == 1
        vo["skus"] = [
            {
                "sku_id": int(k.id), "sku_no": k.sku_no, "spec": k.spec_text,
                "price": int(k.price), "market_price": int(k.market_price or 0),
                "image": k.image or "",
                "enabled": int(k.status) == 1,
                "total": int(k.total), "locked": int(k.locked), "sold": int(k.sold),
                "available": int(k.total) - int(k.locked) - int(k.sold),
            }
            for k in skus
        ]
        return vo

    @staticmethod
    def _product_row(r) -> dict:
        return {
            "spu_id": int(r.id),
            "spu_no": r.spu_no,
            "merchant_id": int(r.merchant_id),
            "title": r.title,
            "subtitle": r.subtitle or "",
            "main_image": r.main_image or "",
            "category_id": int(r.category_id),
            "category_name": r.category_name or "",
            "merchant_name": r.merchant_name or "",
            "is_self": int(r.is_self or 0),
            "min_price": int(getattr(r, "min_price", 0) or 0),
            "max_price": int(getattr(r, "max_price", 0) or 0),
            "sku_count": int(getattr(r, "sku_count", 0) or 0),
            "available": int(getattr(r, "available", 0) or 0),
            "sold": int(getattr(r, "sold", 0) or 0),
        }

    # ==================================================================
    # 购物车
    # ==================================================================
    def list_cart(self, buyer_id: int) -> list[dict]:
        """购物车明细：实时取价 + 实时可售量 + 失效原因。

        用 LEFT JOIN 而不是 JOIN：SKU 被物理删掉的极端情况下，
        JOIN 会让整行从购物车里消失，用户以为"系统把我加的东西吃了"。
        """
        with self._engine.connect() as conn:
            rows = conn.execute(
                text(
                    """
                    SELECT ci.id, ci.sku_id, ci.merchant_id, ci.qty, ci.checked,
                           ci.created_at,
                           k.sku_no, k.spec_text, k.price, k.market_price, k.image,
                           k.status AS sku_status, k.spu_id,
                           s.title, s.main_image, s.status AS spu_status,
                           m.name AS merchant_name, m.status AS merchant_status,
                           COALESCE(st.total, 0)  AS total,
                           COALESCE(st.locked, 0) AS locked,
                           COALESCE(st.sold, 0)   AS sold
                      FROM cart_item ci
                      LEFT JOIN sku k  ON k.id = ci.sku_id
                      LEFT JOIN spu s  ON s.id = k.spu_id
                      LEFT JOIN merchant m ON m.id = ci.merchant_id
                      LEFT JOIN sku_stock st ON st.sku_id = ci.sku_id
                     WHERE ci.buyer_id = :bid
                     ORDER BY ci.created_at DESC, ci.id DESC
                    """
                ),
                {"bid": buyer_id},
            ).all()

        out = []
        for r in rows:
            available = int(r.total) - int(r.locked) - int(r.sold)
            reason = self._invalid_reason(r, available)
            out.append({
                "cart_id": int(r.id),
                "sku_id": int(r.sku_id),
                "spu_id": int(r.spu_id or 0),
                "qty": int(r.qty),
                "checked": int(r.checked) == 1,
                "title": r.title or "（商品已下架）",
                "spec": r.spec_text or "",
                "image": (r.image or r.main_image or ""),
                "unit_price": int(r.price or 0),
                "market_price": int(r.market_price or 0),
                "merchant_id": int(r.merchant_id),
                "merchant_name": r.merchant_name or "",
                "available": available,
                "amount": int(r.price or 0) * int(r.qty),
                "valid": reason is None,
                "invalid_reason": reason,
            })
        return out

    @staticmethod
    def _invalid_reason(r, available: int) -> str | None:
        if r.sku_status is None:
            return "商品已删除"
        if int(r.merchant_status or 0) != 1:
            return "店铺暂停营业"
        if int(r.spu_status or 0) != SPU_STATUS_ON:
            return "商品已下架"
        if int(r.sku_status) != 1:
            return "规格已停用"
        if available <= 0:
            return "已售罄"
        if int(r.qty) > available:
            return f"库存不足（仅剩 {available} 件）"
        return None

    def add_cart(self, buyer_id: int, sku_id: int, qty: int) -> dict:
        """加购物车 = **累加**，不是覆盖。

        累加靠 `ON DUPLICATE KEY UPDATE qty = qty + VALUES(qty)` 一条语句完成：
        先 SELECT 再 INSERT 的写法在并发下会丢数量（两个请求都读到旧值）。
        `uk_buyer_sku(buyer_id, sku_id)` 是这条语句成立的前提。
        """
        with self._engine.begin() as conn:
            row = conn.execute(
                text(
                    """
                    SELECT k.id, k.merchant_id, k.status AS sku_status,
                           s.status AS spu_status, m.status AS merchant_status,
                           COALESCE(st.total, 0) - COALESCE(st.locked, 0)
                             - COALESCE(st.sold, 0) AS available
                      FROM sku k
                      JOIN spu s ON s.id = k.spu_id
                      JOIN merchant m ON m.id = k.merchant_id
                      LEFT JOIN sku_stock st ON st.sku_id = k.id
                     WHERE k.id = :sid
                    """
                ),
                {"sid": sku_id},
            ).first()
            if row is None:
                return {"ok": False, "reason": "商品不存在"}
            if int(row.merchant_status or 0) != 1:
                return {"ok": False, "reason": "店铺暂停营业"}
            if int(row.spu_status or 0) != SPU_STATUS_ON:
                return {"ok": False, "reason": "商品已下架"}
            if int(row.sku_status) != 1:
                return {"ok": False, "reason": "规格已停用"}

            available = int(row.available)
            if available <= 0:
                return {"ok": False, "reason": "已售罄"}
            # 已加的数量也算进来，否则连点 10 次能加出 10 倍库存
            cur = conn.execute(
                text("SELECT qty FROM cart_item WHERE buyer_id = :b AND sku_id = :s"),
                {"b": buyer_id, "s": sku_id},
            ).scalar()
            want = int(cur or 0) + qty
            if want > available:
                return {"ok": False, "reason": f"库存不足（仅剩 {available} 件，"
                                               f"购物车已有 {int(cur or 0)} 件）"}

            conn.execute(
                text(
                    """
                    INSERT INTO cart_item (buyer_id, merchant_id, sku_id, qty,
                                           checked, created_at, updated_at)
                    VALUES (:b, :m, :s, :q, 1, :now, :now)
                    ON DUPLICATE KEY UPDATE qty = qty + VALUES(qty), updated_at = :now
                    """
                ),
                {"b": buyer_id, "m": int(row.merchant_id), "s": sku_id,
                 "q": qty, "now": _now()},
            )
        return {"ok": True, "qty": want}

    def set_cart_qty(self, buyer_id: int, cart_id: int, qty: int) -> bool:
        """改数量 = 覆盖。带 buyer_id 条件，否则改别人的购物车只要猜 id。"""
        with self._engine.begin() as conn:
            n = conn.execute(
                text("UPDATE cart_item SET qty = :q, updated_at = :now"
                     " WHERE id = :id AND buyer_id = :b"),
                {"q": qty, "id": cart_id, "b": buyer_id, "now": _now()},
            ).rowcount
        return n > 0

    def set_cart_checked(self, buyer_id: int, cart_id: int, checked: bool) -> bool:
        with self._engine.begin() as conn:
            n = conn.execute(
                text("UPDATE cart_item SET checked = :c, updated_at = :now"
                     " WHERE id = :id AND buyer_id = :b"),
                {"c": 1 if checked else 0, "id": cart_id, "b": buyer_id, "now": _now()},
            ).rowcount
        return n > 0

    def remove_cart(self, buyer_id: int, cart_id: int) -> bool:
        with self._engine.begin() as conn:
            n = conn.execute(
                text("DELETE FROM cart_item WHERE id = :id AND buyer_id = :b"),
                {"id": cart_id, "b": buyer_id},
            ).rowcount
        return n > 0

    def clear_cart(self, buyer_id: int, sku_ids: list[int]) -> int:
        """下单成功后清掉已下单的 SKU。

        按 sku_id 清而不是按 cart_id：下单接口只认 sku_id，
        用户可能同时开着两个标签页改购物车，按 id 清会漏。
        """
        if not sku_ids:
            return 0
        with self._engine.begin() as conn:
            n = conn.execute(
                text("DELETE FROM cart_item WHERE buyer_id = :b AND sku_id IN :ids")
                .bindparams(bindparam("ids", expanding=True)),
                {"b": buyer_id, "ids": sku_ids},
            ).rowcount
        return int(n or 0)

    # ==================================================================
    # 我的订单
    # ==================================================================
    def list_my_orders(self, buyer_id: int, *, status: int | None = None,
                       page: int = 1, size: int = 10) -> tuple[list[dict], int]:
        """父单列表 + 商品摘要。

        摘要用一条聚合查询按 order_no 批量取，不做 N+1：
        10 个订单 10 次查询在本地感觉不出来，线上就是 10 个 RTT。
        """
        where = ["p.buyer_id = :bid"]
        params: dict = {"bid": buyer_id}
        if status is not None:
            where.append("p.status = :st")
            params["st"] = status
        where_sql = " AND ".join(where)

        with self._engine.connect() as conn:
            total = int(conn.execute(
                text(f"SELECT COUNT(*) FROM parent_order p WHERE {where_sql}"), params
            ).scalar() or 0)
            orders = conn.execute(
                text(
                    f"""
                    SELECT p.order_no, p.buyer_id, p.goods_amount, p.discount_amount,
                           p.freight_amount, p.pay_amount, p.status, p.created_at,
                           p.paid_at, p.expire_at,
                           (SELECT COUNT(*) FROM sub_order so
                             WHERE so.parent_order_no = p.order_no) AS sub_count,
                           (SELECT COUNT(*) FROM sub_order sr
                             WHERE sr.parent_order_no = p.order_no
                               AND sr.status IN (50, 60)) AS sub_received,
                           (SELECT COUNT(*) FROM sub_order ss
                             WHERE ss.parent_order_no = p.order_no
                               AND ss.status = 40) AS sub_to_receive,
                           (SELECT COUNT(*) FROM after_sale a
                              JOIN sub_order so2 ON so2.sub_order_no = a.sub_order_no
                             WHERE so2.parent_order_no = p.order_no
                               AND a.status NOT IN (60, 70)) AS active_after_sales
                      FROM parent_order p
                     WHERE {where_sql}
                     ORDER BY p.id DESC
                     LIMIT :limit OFFSET :offset
                    """
                ).bindparams(bindparam("limit"), bindparam("offset")),
                {**params, "limit": size, "offset": (page - 1) * size},
            ).all()

            order_nos = [r.order_no for r in orders]
            items: dict[str, list] = {}
            if order_nos:
                item_rows = conn.execute(
                    text(
                        """
                        SELECT parent_order_no, sku_id, title, spec_text, image,
                               unit_price, qty, amount, sub_order_no
                          FROM order_item
                         WHERE parent_order_no IN :nos
                         ORDER BY id
                        """
                    ).bindparams(bindparam("nos", expanding=True)),
                    {"nos": order_nos},
                ).all()
                for it in item_rows:
                    items.setdefault(it.parent_order_no, []).append({
                        "sku_id": int(it.sku_id), "title": it.title,
                        "spec": it.spec_text or "", "image": it.image or "",
                        "unit_price": int(it.unit_price), "qty": int(it.qty),
                        "amount": int(it.amount), "sub_order_no": it.sub_order_no,
                    })

        out = []
        for r in orders:
            its = items.get(r.order_no, [])
            sub_count = int(r.sub_count or 0)
            sub_received = int(r.sub_received or 0)
            sub_to_receive = int(r.sub_to_receive or 0)
            status = int(r.status)

            # 父单没有"已收货"这一档（40 之后直接是 50 已完成）。
            # 买家全部确认收货后父单按设计停在 40，前端照 status_name 显示
            # 就会出现"点了确认收货，列表还写着已发货、按钮还在"。
            # 这里按子单状态算一个展示用阶段，只影响文案，不动状态机。
            stage_name = PARENT_STATUS_NAME.get(status, "UNKNOWN")
            if status == 40 and sub_count:
                if sub_received >= sub_count:
                    stage_name = "已收货"          # 售后期中，等自动转已完成
                elif sub_received:
                    stage_name = f"已发货（{sub_received}/{sub_count} 已收）"

            out.append({
                "order_no": r.order_no,
                "status": status,
                "status_name": PARENT_STATUS_NAME.get(status, "UNKNOWN"),
                "stage_name": stage_name,
                "can_receive": sub_to_receive > 0,
                "can_pay": status == 10,
                "can_cancel": status == 10,
                "goods_amount": int(r.goods_amount),
                "discount_amount": int(r.discount_amount),
                "freight_amount": int(r.freight_amount),
                "pay_amount": int(r.pay_amount),
                "item_count": sum(i["qty"] for i in its),
                "sub_count": sub_count,
                "sub_received": sub_received,
                "active_after_sales": int(r.active_after_sales or 0),
                "items": its,
                "created_at": r.created_at.strftime("%Y-%m-%d %H:%M:%S"),
                "paid_at": r.paid_at.strftime("%Y-%m-%d %H:%M:%S") if r.paid_at else None,
                "expire_at": r.expire_at.strftime("%Y-%m-%d %H:%M:%S"),
            })
        return out, total

    def ping(self) -> bool:
        try:
            with self._engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            return True
        except Exception:      # noqa: BLE001
            return False


def _now():
    from datetime import datetime
    return datetime.now()
