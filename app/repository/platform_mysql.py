# -*- coding: utf-8 -*-
"""平台运营后台仓储（MySQL）。

与 merchant_mysql 的关系：
  商家仓储的每条 SQL 都带 `WHERE merchant_id = ?`（租户隔离）。
  平台仓储恰恰相反——它**故意不带租户条件**，看的就是全平台。
  两者放同一个文件里，早晚有人复制粘贴时把该带的条件漏掉或把不该带的带上，
  所以物理分开，并且这个文件里出现 `merchant_id = :mid` 的地方只可能是
  "按商家筛选"这个可选的查询参数。

三条硬规则：
  1. **状态流转一律 CAS**（`WHERE status = 原状态`）。运营后台最常见的
     并发事故是两个客服同时点"冻结"和"解冻"，后点的那个把前一个覆盖掉，
     商家状态变成谁最后点谁说了算。
  2. **清退不可逆**。`3 清退` 只能进不能出，且必须填理由。
     否则"清退→正常"一条 UPDATE 就能把有问题的商家放回来。
  3. **审核/冻结/解冻都必须留痕**（operation_log + merchant.audit_remark）。
     商家来问"我这店怎么突然不能卖了"，运营要能当场答出来。
"""
from __future__ import annotations

import json
from datetime import datetime

from sqlalchemy import bindparam, text
from sqlalchemy.engine import Engine

__all__ = ["PlatformRepository", "MERCHANT_STATUS_NAME", "MERCHANT_STATUS"]

MERCHANT_STATUS = {
    "PENDING": 0, "NORMAL": 1, "FROZEN": 2, "CLOSED": 3, "REJECTED": 4,
}
MERCHANT_STATUS_NAME = {
    0: "待审核", 1: "正常", 2: "冻结", 3: "清退", 4: "审核驳回",
}

AFTER_SALE_STATUS_NAME = {
    10: "待商家审核", 20: "待买家退货", 30: "待商家收货", 40: "退款处理中",
    45: "待商家发新件", 50: "已完成", 60: "已拒绝", 70: "已撤销",
}
AFTER_SALE_TYPE_NAME = {1: "仅退款", 2: "退货退款", 3: "换货"}

SUB_STATUS_NAME = {
    10: "待支付", 20: "已支付", 30: "商家已接单", 40: "已发货", 50: "已收货",
    60: "已完成", 70: "已取消", 80: "退款中", 90: "已退款", 100: "部分退款",
}

BILL_STATUS_NAME = {0: "待确认", 1: "商家已确认", 2: "已打款", 3: "已驳回"}

# GMV 口径：排除待支付(10)和已取消(70)。
# 把待支付算进 GMV，看板上的数字会随着"有人下了单没付钱"上下跳，
# 运营拿它做日报时对不上财务口径。
_GMV_WHERE = "so.status NOT IN (10, 70)"


class PlatformRepository:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    # ==================================================================
    # 账号
    # ==================================================================
    def find_user(self, username: str, user_type: int) -> dict | None:
        with self._engine.connect() as conn:
            r = conn.execute(
                text(
                    "SELECT id, user_no, user_type, merchant_id, username,"
                    " password_hash, nickname, phone, status"
                    " FROM users WHERE username = :u AND user_type = :t"
                ),
                {"u": username, "t": user_type},
            ).first()
        return dict(r._mapping) if r is not None else None

    def get_user(self, user_id: int) -> dict | None:
        with self._engine.connect() as conn:
            r = conn.execute(
                text("SELECT id, user_no, user_type, username, nickname, phone, status"
                     " FROM users WHERE id = :i"),
                {"i": user_id},
            ).first()
        return dict(r._mapping) if r is not None else None

    def set_user_status(self, user_id: int, status: int) -> bool:
        with self._engine.begin() as conn:
            n = conn.execute(
                text("UPDATE users SET status = :s, updated_at = :now WHERE id = :i"),
                {"s": status, "i": user_id, "now": datetime.now()},
            ).rowcount
        return n > 0

    # ==================================================================
    # 看板
    # ==================================================================
    def dashboard(self) -> dict:
        with self._engine.connect() as conn:
            today = conn.execute(
                text(
                    f"""
                    SELECT COALESCE(SUM(so.pay_amount), 0) AS gmv,
                           COUNT(*)                       AS orders,
                           COALESCE(SUM(so.merchant_receivable), 0) AS receivable,
                           COALESCE(SUM(so.commission_amount), 0)   AS commission
                      FROM sub_order so
                     WHERE DATE(so.created_at) = CURDATE() AND {_GMV_WHERE}
                    """
                )
            ).first()
            month = conn.execute(
                text(
                    f"""
                    SELECT COALESCE(SUM(so.pay_amount), 0) AS gmv,
                           COUNT(*)                       AS orders
                      FROM sub_order so
                     WHERE so.created_at >= DATE_FORMAT(CURDATE(), '%%Y-%%m-01')
                       AND {_GMV_WHERE}
                    """
                )
            ).first()
            trend = conn.execute(
                text(
                    f"""
                    SELECT DATE(so.created_at) AS d,
                           COALESCE(SUM(so.pay_amount), 0) AS gmv,
                           COUNT(*) AS orders
                      FROM sub_order so
                     WHERE so.created_at >= DATE_SUB(CURDATE(), INTERVAL 6 DAY)
                       AND {_GMV_WHERE}
                     GROUP BY DATE(so.created_at)
                     ORDER BY d
                    """
                )
            ).all()
            todo = conn.execute(
                text(
                    """
                    SELECT
                      (SELECT COUNT(*) FROM merchant WHERE status = 0)  AS pending_merchants,
                      (SELECT COUNT(*) FROM after_sale
                        WHERE status IN (10, 30, 45))                   AS pending_after_sales,
                      (SELECT COALESCE(SUM(refund_amount), 0) FROM after_sale
                        WHERE status IN (10, 20, 30, 40, 45))            AS refunding_amount,
                      (SELECT COUNT(*) FROM settlement_bill WHERE status = 0) AS pending_bills,
                      (SELECT COALESCE(SUM(settle_amount), 0) FROM settlement_bill
                        WHERE status = 1)                                AS pending_payout,
                      (SELECT COUNT(*) FROM outbox WHERE status IN (0, 2)) AS outbox_backlog,
                      (SELECT COUNT(*) FROM merchant WHERE status = 1)  AS active_merchants
                    """
                )
            ).first()

        # 补零：近 7 天里没有成交的那天也必须出现在曲线上。
        # 直接画 GROUP BY 的结果会把"0 单的那天"挤掉，曲线看起来像天天有单。
        by_day = {r.d.strftime("%m-%d"): (int(r.gmv), int(r.orders)) for r in trend}
        series = []
        for i in range(6, -1, -1):
            from datetime import date, timedelta
            key = (date.today() - timedelta(days=i)).strftime("%m-%d")
            gmv, orders = by_day.get(key, (0, 0))
            series.append({"day": key, "gmv": gmv, "orders": orders})

        return {
            "today": {"gmv": int(today.gmv), "orders": int(today.orders),
                      "receivable": int(today.receivable),
                      "commission": int(today.commission)},
            "month": {"gmv": int(month.gmv), "orders": int(month.orders)},
            "trend": series,
            "todo": {
                "pending_merchants": int(todo.pending_merchants),
                "pending_after_sales": int(todo.pending_after_sales),
                "refunding_amount": int(todo.refunding_amount),
                "pending_bills": int(todo.pending_bills),
                "pending_payout": int(todo.pending_payout),
                "outbox_backlog": int(todo.outbox_backlog),
                "active_merchants": int(todo.active_merchants),
            },
        }

    # ==================================================================
    # 商家
    # ==================================================================
    def list_merchants(self, *, keyword: str | None = None, status: int | None = None,
                       page: int = 1, size: int = 20) -> tuple[list[dict], int]:
        where = ["1 = 1"]
        params: dict = {}
        if keyword:
            where.append("(m.name LIKE :kw OR m.merchant_no LIKE :kw"
                         " OR m.contact_name LIKE :kw)")
            params["kw"] = f"%{keyword}%"
        if status is not None:
            where.append("m.status = :st")
            params["st"] = status
        where_sql = " AND ".join(where)

        with self._engine.connect() as conn:
            total = int(conn.execute(
                text(f"SELECT COUNT(*) FROM merchant m WHERE {where_sql}"), params
            ).scalar() or 0)
            rows = conn.execute(
                text(
                    f"""
                    SELECT m.id, m.merchant_no, m.name, m.contact_name, m.contact_phone,
                           m.status, m.is_self, m.commission_rate, m.settlement_cycle,
                           m.audit_remark, m.audited_at, m.created_at,
                           (SELECT COUNT(*) FROM spu s WHERE s.merchant_id = m.id) AS spu_count,
                           (SELECT COUNT(*) FROM spu s
                             WHERE s.merchant_id = m.id AND s.status = 2)        AS on_sale,
                           (SELECT COALESCE(SUM(so.pay_amount), 0) FROM sub_order so
                             WHERE so.merchant_id = m.id AND {_GMV_WHERE})       AS gmv
                      FROM merchant m
                     WHERE {where_sql}
                     ORDER BY m.status = 0 DESC, m.id DESC
                     LIMIT :limit OFFSET :offset
                    """
                ).bindparams(bindparam("limit"), bindparam("offset")),
                {**params, "limit": size, "offset": (page - 1) * size},
            ).all()
        return [self._merchant_row(r) for r in rows], total

    def get_merchant(self, merchant_id: int) -> dict | None:
        with self._engine.connect() as conn:
            r = conn.execute(
                text(
                    f"""
                    SELECT m.id, m.merchant_no, m.name, m.contact_name, m.contact_phone,
                           m.status, m.is_self, m.commission_rate, m.settlement_cycle,
                           m.audit_remark, m.audited_at, m.audited_by, m.created_at,
                           (SELECT COUNT(*) FROM spu s WHERE s.merchant_id = m.id) AS spu_count,
                           (SELECT COUNT(*) FROM spu s
                             WHERE s.merchant_id = m.id AND s.status = 2)        AS on_sale,
                           (SELECT COALESCE(SUM(so.pay_amount), 0) FROM sub_order so
                             WHERE so.merchant_id = m.id AND {_GMV_WHERE})       AS gmv,
                           (SELECT COUNT(*) FROM sub_order so
                             WHERE so.merchant_id = m.id)                        AS order_count,
                           (SELECT COALESCE(SUM(b.settle_amount), 0) FROM settlement_bill b
                             WHERE b.merchant_id = m.id AND b.status = 2)        AS paid_amount,
                           (SELECT COALESCE(SUM(b.settle_amount), 0) FROM settlement_bill b
                             WHERE b.merchant_id = m.id AND b.status IN (0, 1))  AS unpaid_amount
                      FROM merchant m
                     WHERE m.id = :id
                    """
                ),
                {"id": merchant_id},
            ).first()
            if r is None:
                return None
            acc = conn.execute(
                text("SELECT account_name, bank_name, bank_account, settle_type"
                     " FROM merchant_settlement_account WHERE merchant_id = :id"),
                {"id": merchant_id},
            ).first()
            staff = conn.execute(
                text("SELECT id, username, nickname, phone, status FROM users"
                     " WHERE merchant_id = :id AND user_type = 2 ORDER BY id"),
                {"id": merchant_id},
            ).all()

        vo = self._merchant_row(r)
        vo["audited_by"] = int(r.audited_by or 0)
        vo["order_count"] = int(r.order_count or 0)
        vo["paid_amount"] = int(r.paid_amount or 0)
        vo["unpaid_amount"] = int(r.unpaid_amount or 0)
        vo["settlement_account"] = (
            {"account_name": acc.account_name, "bank_name": acc.bank_name,
             # 银行账号脱敏：运营后台只需要"核对是不是这个账户"，
             # 明文展示等于把全平台的收款账号摊在一个页面上
             "bank_account_masked": _mask(acc.bank_account),
             "settle_type": int(acc.settle_type)}
            if acc is not None else None
        )
        vo["staff"] = [
            {"user_id": int(u.id), "username": u.username, "nickname": u.nickname,
             "phone": u.phone, "status": int(u.status)}
            for u in staff
        ]
        return vo

    @staticmethod
    def _merchant_row(r) -> dict:
        return {
            "merchant_id": int(r.id),
            "merchant_no": r.merchant_no,
            "name": r.name,
            "contact_name": r.contact_name or "",
            "contact_phone": r.contact_phone or "",
            "status": int(r.status),
            "status_name": MERCHANT_STATUS_NAME.get(int(r.status), "UNKNOWN"),
            "is_self": int(r.is_self or 0),
            "commission_rate": str(r.commission_rate),
            "settlement_cycle": int(r.settlement_cycle),
            "audit_remark": r.audit_remark or "",
            "audited_at": (r.audited_at.strftime("%Y-%m-%d %H:%M:%S")
                           if r.audited_at else None),
            "spu_count": int(r.spu_count or 0),
            "on_sale": int(r.on_sale or 0),
            "gmv": int(r.gmv or 0),
            "created_at": r.created_at.strftime("%Y-%m-%d %H:%M:%S"),
        }

    def cas_merchant_status(self, merchant_id: int, *, from_statuses: list[int],
                            to_status: int, remark: str, operator_id: int) -> bool:
        with self._engine.begin() as conn:
            n = conn.execute(
                text(
                    "UPDATE merchant SET status = :to, audit_remark = :rm,"
                    " audited_at = :now, audited_by = :op, updated_at = :now"
                    " WHERE id = :id AND status IN :froms"
                ).bindparams(bindparam("froms", expanding=True)),
                {"to": to_status, "rm": remark, "op": operator_id,
                 "id": merchant_id, "froms": from_statuses, "now": datetime.now()},
            ).rowcount
        return n > 0

    def update_merchant_rate(self, merchant_id: int, *, commission_rate: str,
                             settlement_cycle: int, operator_id: int) -> bool:
        """改佣金率只影响**之后**下的单。

        历史订单的 `sub_order.commission_rate` 是下单快照，结算不重算，
        所以这里改的是"以后按多少抽"，不是"把过去的账重算一遍"。
        """
        with self._engine.begin() as conn:
            n = conn.execute(
                text(
                    "UPDATE merchant SET commission_rate = :rate,"
                    " settlement_cycle = :cycle, audited_by = :op, updated_at = :now"
                    " WHERE id = :id"
                ),
                {"rate": commission_rate, "cycle": settlement_cycle,
                 "op": operator_id, "id": merchant_id, "now": datetime.now()},
            ).rowcount
        return n > 0

    def set_merchant_staff_status(self, merchant_id: int, status: int) -> int:
        """冻结/清退商家时同步禁用其后台账号。

        只改 merchant.status 也能挡住登录（current_merchant 每次请求都校验），
        但 users.status 还是 1 的话，后台"账号管理"里看起来一切正常，
        排查问题的人会先怀疑代码而不是配置。
        """
        with self._engine.begin() as conn:
            n = conn.execute(
                text("UPDATE users SET status = :s, updated_at = :now"
                     " WHERE merchant_id = :id AND user_type = 2"),
                {"s": status, "id": merchant_id, "now": datetime.now()},
            ).rowcount
        return int(n or 0)

    # ==================================================================
    # 类目
    # ==================================================================
    def list_categories(self) -> list[dict]:
        with self._engine.connect() as conn:
            rows = conn.execute(
                text(
                    """
                    SELECT c.id, c.parent_id, c.name, c.level, c.sort,
                           c.commission_rate, c.status,
                           p.name AS parent_name,
                           (SELECT COUNT(*) FROM spu s WHERE s.category_id = c.id) AS spu_count
                      FROM category c
                      LEFT JOIN category p ON p.id = c.parent_id
                     ORDER BY c.level, c.sort, c.id
                    """
                )
            ).all()
        return [
            {"category_id": int(r.id), "parent_id": int(r.parent_id),
             "parent_name": r.parent_name or "",
             "name": r.name, "level": int(r.level), "sort": int(r.sort),
             "commission_rate": (str(r.commission_rate)
                                 if r.commission_rate is not None else None),
             "status": int(r.status), "spu_count": int(r.spu_count or 0)}
            for r in rows
        ]

    def get_category(self, category_id: int) -> dict | None:
        with self._engine.connect() as conn:
            r = conn.execute(
                text("SELECT c.id, c.parent_id, c.name, c.level, c.sort,"
                     " c.commission_rate, c.status,"
                     " (SELECT COUNT(*) FROM spu s WHERE s.category_id = c.id) AS spu_count"
                     " FROM category c WHERE c.id = :i"),
                {"i": category_id},
            ).first()
        if r is None:
            return None
        return {"category_id": int(r.id), "parent_id": int(r.parent_id),
                "name": r.name, "level": int(r.level), "sort": int(r.sort),
                "commission_rate": (str(r.commission_rate)
                                    if r.commission_rate is not None else None),
                "status": int(r.status), "spu_count": int(r.spu_count or 0)}

    def create_category(self, *, parent_id: int, name: str, sort: int,
                        commission_rate: str | None) -> dict:
        """层级由父类目推导，不接受客户端传 level。

        客户端传 level 就会出现"父类目 level=1、子类目也传 1"这种数据，
        之后所有按 level 渲染的树都会错位，而且很难反查是谁写坏的。
        """
        with self._engine.begin() as conn:
            level = 1
            if parent_id:
                p = conn.execute(
                    text("SELECT level FROM category WHERE id = :i"), {"i": parent_id}
                ).scalar()
                if p is None:
                    return {"ok": False, "reason": "父类目不存在"}
                level = int(p) + 1
                if level > 3:
                    return {"ok": False, "reason": "类目最多三级"}
            # 同一父类目下不许重名：运营建重名类目后，商品分不清该挂哪个
            dup = conn.execute(
                text("SELECT 1 FROM category WHERE parent_id = :p AND name = :n"),
                {"p": parent_id, "n": name},
            ).scalar()
            if dup:
                return {"ok": False, "reason": "同级类目已存在同名"}
            r = conn.execute(
                text(
                    "INSERT INTO category (parent_id, name, level, sort,"
                    " commission_rate, status, created_at)"
                    " VALUES (:p, :n, :lv, :s, :cr, 1, :now)"
                ),
                {"p": parent_id, "n": name, "lv": level, "s": sort,
                 "cr": commission_rate, "now": datetime.now()},
            )
            new_id = int(r.lastrowid)
        return {"ok": True, "category_id": new_id, "level": level}

    def update_category(self, category_id: int, *, fields: dict) -> bool:
        if not fields:
            return True
        sets, params = [], {"id": category_id}
        for k, v in fields.items():
            sets.append(f"`{k}` = :{k}")
            params[k] = v
        with self._engine.begin() as conn:
            n = conn.execute(
                text(f"UPDATE category SET {', '.join(sets)} WHERE id = :id"), params
            ).rowcount
        return n > 0

    def count_children(self, category_id: int) -> int:
        with self._engine.connect() as conn:
            return int(conn.execute(
                text("SELECT COUNT(*) FROM category WHERE parent_id = :i"),
                {"i": category_id},
            ).scalar() or 0)

    # ==================================================================
    # 全局订单 / 售后 / 账单
    # ==================================================================
    def list_orders(self, *, keyword: str | None = None, status: int | None = None,
                    merchant_id: int | None = None, date_from: str | None = None,
                    date_to: str | None = None, page: int = 1, size: int = 20
                    ) -> tuple[list[dict], int]:
        where = ["1 = 1"]
        params: dict = {}
        if keyword:
            where.append("(so.sub_order_no LIKE :kw OR so.parent_order_no LIKE :kw)")
            params["kw"] = f"%{keyword}%"
        if status is not None:
            where.append("so.status = :st")
            params["st"] = status
        if merchant_id:
            where.append("so.merchant_id = :mid")
            params["mid"] = merchant_id
        if date_from:
            where.append("so.created_at >= :df")
            params["df"] = f"{date_from} 00:00:00"
        if date_to:
            where.append("so.created_at <= :dt")
            params["dt"] = f"{date_to} 23:59:59"
        where_sql = " AND ".join(where)

        with self._engine.connect() as conn:
            total = int(conn.execute(
                text(f"SELECT COUNT(*) FROM sub_order so WHERE {where_sql}"), params
            ).scalar() or 0)
            rows = conn.execute(
                text(
                    f"""
                    SELECT so.sub_order_no, so.parent_order_no, so.merchant_id,
                           so.pay_amount, so.commission_amount, so.merchant_receivable,
                           so.status, so.created_at, so.shipped_at,
                           m.name AS merchant_name,
                           (SELECT COUNT(*) FROM order_item oi
                             WHERE oi.sub_order_no = so.sub_order_no) AS item_kinds,
                           (SELECT COALESCE(SUM(oi.qty), 0) FROM order_item oi
                             WHERE oi.sub_order_no = so.sub_order_no) AS item_qty,
                           (SELECT oi.title FROM order_item oi
                             WHERE oi.sub_order_no = so.sub_order_no
                             ORDER BY oi.id LIMIT 1) AS first_title
                      FROM sub_order so
                      LEFT JOIN merchant m ON m.id = so.merchant_id
                     WHERE {where_sql}
                     ORDER BY so.id DESC
                     LIMIT :limit OFFSET :offset
                    """
                ).bindparams(bindparam("limit"), bindparam("offset")),
                {**params, "limit": size, "offset": (page - 1) * size},
            ).all()
        return [
            {"sub_order_no": r.sub_order_no, "parent_order_no": r.parent_order_no,
             "merchant_id": int(r.merchant_id),
             "merchant_name": r.merchant_name or "",
             "pay_amount": int(r.pay_amount),
             "commission_amount": int(r.commission_amount),
             "merchant_receivable": int(r.merchant_receivable),
             "status": int(r.status),
             "status_name": SUB_STATUS_NAME.get(int(r.status), "UNKNOWN"),
             "item_kinds": int(r.item_kinds or 0),
             "item_qty": int(r.item_qty or 0),
             "first_title": r.first_title or "",
             "created_at": r.created_at.strftime("%Y-%m-%d %H:%M:%S"),
             "shipped_at": (r.shipped_at.strftime("%Y-%m-%d %H:%M:%S")
                            if r.shipped_at else None)}
            for r in rows
        ], total

    def list_after_sales(self, *, status: int | None = None,
                         merchant_id: int | None = None, type_: int | None = None,
                         page: int = 1, size: int = 20) -> tuple[list[dict], int]:
        where = ["1 = 1"]
        params: dict = {}
        if status is not None:
            where.append("a.status = :st")
            params["st"] = status
        if merchant_id:
            where.append("a.merchant_id = :mid")
            params["mid"] = merchant_id
        if type_ is not None:
            where.append("a.type = :tp")
            params["tp"] = type_
        where_sql = " AND ".join(where)

        with self._engine.connect() as conn:
            total = int(conn.execute(
                text(f"SELECT COUNT(*) FROM after_sale a WHERE {where_sql}"), params
            ).scalar() or 0)
            rows = conn.execute(
                text(
                    f"""
                    SELECT a.after_sale_no, a.sub_order_no, a.merchant_id, a.buyer_id,
                           a.type, a.apply_amount, a.refund_amount, a.status,
                           a.reason_code, a.reason_text, a.refund_no, a.applied_at,
                           a.finished_at, m.name AS merchant_name
                      FROM after_sale a
                      LEFT JOIN merchant m ON m.id = a.merchant_id
                     WHERE {where_sql}
                     ORDER BY a.id DESC
                     LIMIT :limit OFFSET :offset
                    """
                ).bindparams(bindparam("limit"), bindparam("offset")),
                {**params, "limit": size, "offset": (page - 1) * size},
            ).all()
        return [
            {"after_sale_no": r.after_sale_no, "sub_order_no": r.sub_order_no,
             "merchant_id": int(r.merchant_id), "merchant_name": r.merchant_name or "",
             "buyer_id": int(r.buyer_id),
             "type": int(r.type),
             "type_name": AFTER_SALE_TYPE_NAME.get(int(r.type), "UNKNOWN"),
             "apply_amount": int(r.apply_amount),
             "refund_amount": int(r.refund_amount),
             "status": int(r.status),
             "status_name": AFTER_SALE_STATUS_NAME.get(int(r.status), "UNKNOWN"),
             "reason_code": r.reason_code or "", "reason_text": r.reason_text or "",
             "refund_no": r.refund_no,
             "applied_at": r.applied_at.strftime("%Y-%m-%d %H:%M:%S"),
             "finished_at": (r.finished_at.strftime("%Y-%m-%d %H:%M:%S")
                             if r.finished_at else None)}
            for r in rows
        ], total

    def list_bills(self, *, status: int | None = None, merchant_id: int | None = None,
                   page: int = 1, size: int = 20) -> tuple[list[dict], int]:
        where = ["1 = 1"]
        params: dict = {}
        if status is not None:
            where.append("b.status = :st")
            params["st"] = status
        if merchant_id:
            where.append("b.merchant_id = :mid")
            params["mid"] = merchant_id
        where_sql = " AND ".join(where)

        with self._engine.connect() as conn:
            total = int(conn.execute(
                text(f"SELECT COUNT(*) FROM settlement_bill b WHERE {where_sql}"), params
            ).scalar() or 0)
            rows = conn.execute(
                text(
                    f"""
                    SELECT b.bill_no, b.merchant_id, b.period_start, b.period_end,
                           b.gmv, b.commission, b.refund_amount, b.platform_fee,
                           b.settle_amount, b.status, b.paid_voucher, b.paid_at,
                           m.name AS merchant_name
                      FROM settlement_bill b
                      LEFT JOIN merchant m ON m.id = b.merchant_id
                     WHERE {where_sql}
                     ORDER BY b.id DESC
                     LIMIT :limit OFFSET :offset
                    """
                ).bindparams(bindparam("limit"), bindparam("offset")),
                {**params, "limit": size, "offset": (page - 1) * size},
            ).all()
        return [
            {"bill_no": r.bill_no, "merchant_id": int(r.merchant_id),
             "merchant_name": r.merchant_name or "",
             "period_start": r.period_start.isoformat(),
             "period_end": r.period_end.isoformat(),
             "gmv": int(r.gmv), "commission": int(r.commission),
             "refund_amount": int(r.refund_amount),
             "platform_fee": int(r.platform_fee),
             "settle_amount": int(r.settle_amount),
             "status": int(r.status),
             "status_name": BILL_STATUS_NAME.get(int(r.status), "UNKNOWN"),
             "paid_voucher": r.paid_voucher or "",
             "paid_at": r.paid_at.strftime("%Y-%m-%d %H:%M:%S") if r.paid_at else None}
            for r in rows
        ], total

    # ==================================================================
    # 审计
    # ==================================================================
    def add_operation_log(self, *, operator_id: int, merchant_id: int, action: str,
                          target: str, before=None, after=None, reason: str = "",
                          ip: str = "") -> None:
        """operator_type 固定 3（平台）。

        before / after 是 JSON 列：空值必须写 NULL，写空字符串会报 3140。
        """
        def _j(v):
            return None if v is None or v == "" else json.dumps(
                v, ensure_ascii=False, default=str)

        with self._engine.begin() as conn:
            conn.execute(
                text("INSERT INTO operation_log (operator_id, operator_type,"
                     " merchant_id, action, target, `before`, `after`, reason, ip,"
                     " created_at)"
                     " VALUES (:op, 3, :m, :a, :t, :b, :af, :r, :ip, :now)"),
                {"op": operator_id, "m": merchant_id, "a": action, "t": target,
                 "b": _j(before), "af": _j(after), "r": reason, "ip": ip,
                 "now": datetime.now()},
            )

    def ping(self) -> bool:
        try:
            with self._engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            return True
        except Exception:      # noqa: BLE001
            return False


def _mask(account: str) -> str:
    """银行账号脱敏：只留前 4 后 4。短于 8 位全打星，避免反推。"""
    if not account:
        return ""
    if len(account) <= 8:
        return "*" * len(account)
    return f"{account[:4]}{'*' * (len(account) - 8)}{account[-4:]}"
