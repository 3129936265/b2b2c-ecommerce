# -*- coding: utf-8 -*-
"""秒杀仓储（MySQL + 内存双实现）。

口径说明：
  `flash_sale_sku.consumed` 是活动名额的唯一权威计数（Redis 只是它的缓存）。
  它在一条条件 UPDATE 里原子判定：`consumed + qty <= quota` 才允许占。
  这样即使 Redis 完全失效，活动也不会超卖名额——因为数据库自己会挡。

  代价是需要"回退"：取消/超时/下单失败都要把 consumed 减回去。
  回退一旦漏做，名额就永久少几个（少卖，不会超卖），
  由 `scripts/flash_preheat.py --rebuild` 从限购台账重算修正。
"""
from __future__ import annotations

import threading
from datetime import datetime

from sqlalchemy import text

from app.domain.flash_sale import FlashActivity, FlashSku

__all__ = ["MySqlFlashRepository", "MemoryFlashRepository", "QuotaReason"]


class QuotaReason:
    ACTIVITY = "activity_sold_out"
    USER = "user_limit"


class _Reject(Exception):
    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


class MySqlFlashRepository:
    def __init__(self, engine) -> None:
        self._engine = engine

    # ---------------- 活动 ----------------
    @staticmethod
    def _to_activity(row) -> FlashActivity:
        return FlashActivity(
            activity_id=int(row["id"]),
            activity_no=row["activity_no"],
            name=row["name"],
            start_at=row["start_at"],
            end_at=row["end_at"],
            status=int(row["status"]),
            per_user_limit=int(row["per_user_limit"]),
            rate_per_sec=int(row["rate_per_sec"]),
            burst=int(row["burst"]),
            merchant_id=int(row["merchant_id"]),
        )

    @staticmethod
    def _to_sku(row) -> FlashSku:
        return FlashSku(
            activity_id=int(row["activity_id"]),
            sku_id=int(row["sku_id"]),
            flash_price=int(row["flash_price"]),
            quota=int(row["quota"]),
            per_user_limit=int(row["per_user_limit"] or 0),
        )

    def get_activity(self, activity_id: int) -> FlashActivity | None:
        with self._engine.connect() as conn:
            row = conn.execute(
                text("SELECT * FROM flash_sale WHERE id = :i"), {"i": activity_id}
            ).mappings().first()
        return None if row is None else self._to_activity(row)

    def get_activity_by_no(self, activity_no: str) -> FlashActivity | None:
        with self._engine.connect() as conn:
            row = conn.execute(
                text("SELECT * FROM flash_sale WHERE activity_no = :n"), {"n": activity_no}
            ).mappings().first()
        return None if row is None else self._to_activity(row)

    def list_activities(self, *, include_draft: bool = False) -> list[FlashActivity]:
        cond = "" if include_draft else " WHERE status IN (1, 2)"
        with self._engine.connect() as conn:
            rows = conn.execute(
                text(f"SELECT * FROM flash_sale{cond} ORDER BY start_at, id")
            ).mappings().all()
        return [self._to_activity(r) for r in rows]

    def list_activity_skus(self, activity_id: int) -> list[FlashSku]:
        with self._engine.connect() as conn:
            rows = conn.execute(
                text("SELECT * FROM flash_sale_sku WHERE activity_id = :a"
                     " ORDER BY sort_no, id"),
                {"a": activity_id},
            ).mappings().all()
        return [self._to_sku(r) for r in rows]

    def get_activity_sku(self, activity_id: int, sku_id: int) -> FlashSku | None:
        with self._engine.connect() as conn:
            row = conn.execute(
                text("SELECT * FROM flash_sale_sku WHERE activity_id = :a AND sku_id = :s"),
                {"a": activity_id, "s": sku_id},
            ).mappings().first()
        return None if row is None else self._to_sku(row)

    def activity_progress(self, activity_id: int) -> dict[int, dict]:
        """活动内每个 SKU 的 (quota, consumed)。看板与预热都用它。"""
        with self._engine.connect() as conn:
            rows = conn.execute(
                text("SELECT sku_id, quota, consumed FROM flash_sale_sku"
                     " WHERE activity_id = :a"),
                {"a": activity_id},
            ).mappings().all()
        return {
            int(r["sku_id"]): {"quota": int(r["quota"]), "consumed": int(r["consumed"])}
            for r in rows
        }

    # ---------------- 名额占用 / 回退 ----------------
    def claim_quota(self, *, activity_id: int, sku_id: int, buyer_id: int,
                    qty: int, per_user_limit: int) -> tuple[bool, str]:
        """活动名额 + 个人限购，在同一个事务里一起判定。

        顺序很重要：先占活动名额（全局稀缺资源），再占个人额度。
        反过来会让"限购被拒"的请求短暂吃掉全局名额，虽然事务回滚能救回来，
        但那个窗口里别人可能已经因为名额耗尽被拒——用户会看到"明明还有货却抢不到"。
        """
        if qty <= 0:
            return False, QuotaReason.USER
        now = datetime.now()
        try:
            with self._engine.begin() as conn:
                res = conn.execute(
                    text("UPDATE flash_sale_sku SET consumed = consumed + :q"
                         " WHERE activity_id = :a AND sku_id = :s AND consumed + :q <= quota"),
                    {"q": qty, "a": activity_id, "s": sku_id},
                )
                if res.rowcount == 0:
                    raise _Reject(QuotaReason.ACTIVITY)

                # 行不存在先建 0 行；INSERT IGNORE 与后续 UPDATE 都在同一事务里
                conn.execute(
                    text("INSERT IGNORE INTO flash_sale_quota"
                         " (activity_id, sku_id, buyer_id, qty, updated_at)"
                         " VALUES (:a, :s, :b, 0, :now)"),
                    {"a": activity_id, "s": sku_id, "b": buyer_id, "now": now},
                )
                res2 = conn.execute(
                    text("UPDATE flash_sale_quota SET qty = qty + :q, updated_at = :now"
                         " WHERE activity_id = :a AND sku_id = :s AND buyer_id = :b"
                         "   AND qty + :q <= :lim"),
                    {"q": qty, "a": activity_id, "s": sku_id, "b": buyer_id,
                     "lim": per_user_limit, "now": now},
                )
                if res2.rowcount == 0:
                    raise _Reject(QuotaReason.USER)     # 抛异常 → 整个事务回滚
            return True, ""
        except _Reject as e:
            return False, e.reason

    def release_quota(self, *, activity_id: int, sku_id: int, buyer_id: int,
                      qty: int) -> None:
        """回退名额。用 GREATEST 兜底，避免任何历史脏数据把计数打成负数。"""
        if qty <= 0:
            return
        now = datetime.now()
        with self._engine.begin() as conn:
            conn.execute(
                text("UPDATE flash_sale_sku SET consumed = GREATEST(consumed - :q, 0)"
                     " WHERE activity_id = :a AND sku_id = :s"),
                {"q": qty, "a": activity_id, "s": sku_id},
            )
            conn.execute(
                text("UPDATE flash_sale_quota SET qty = GREATEST(qty - :q, 0),"
                     " updated_at = :now"
                     " WHERE activity_id = :a AND sku_id = :s AND buyer_id = :b"),
                {"q": qty, "a": activity_id, "s": sku_id, "b": buyer_id, "now": now},
            )

    def get_buyer_quota(self, *, activity_id: int, sku_id: int, buyer_id: int) -> int:
        with self._engine.connect() as conn:
            v = conn.execute(
                text("SELECT qty FROM flash_sale_quota"
                     " WHERE activity_id = :a AND sku_id = :s AND buyer_id = :b"),
                {"a": activity_id, "s": sku_id, "b": buyer_id},
            ).scalar()
        return int(v or 0)

    def repair_consumed(self, activity_id: int) -> list[dict]:
        """从限购台账重算 consumed（对账/自愈）。返回每个 SKU 的修正明细。"""
        out = []
        with self._engine.begin() as conn:
            rows = conn.execute(
                text("""
                    SELECT s.sku_id, s.quota, s.consumed,
                           COALESCE((SELECT SUM(q.qty) FROM flash_sale_quota q
                                      WHERE q.activity_id = s.activity_id
                                        AND q.sku_id = s.sku_id), 0) AS ledger
                      FROM flash_sale_sku s
                     WHERE s.activity_id = :a
                     FOR UPDATE
                """),
                {"a": activity_id},
            ).mappings().all()
            for r in rows:
                if int(r["ledger"]) != int(r["consumed"]):
                    conn.execute(
                        text("UPDATE flash_sale_sku SET consumed = :c"
                             " WHERE activity_id = :a AND sku_id = :s"),
                        {"c": int(r["ledger"]), "a": activity_id, "s": int(r["sku_id"])},
                    )
                out.append({
                    "sku_id": int(r["sku_id"]),
                    "quota": int(r["quota"]),
                    "consumed_before": int(r["consumed"]),
                    "consumed_after": int(r["ledger"]),
                    "fixed": int(r["ledger"]) != int(r["consumed"]),
                })
        return out

    # ---------------- 秒杀订单归属 ----------------
    def record_flash_order(self, *, order_no: str, activity_id: int, sku_id: int,
                           buyer_id: int, qty: int) -> None:
        with self._engine.begin() as conn:
            conn.execute(
                text("INSERT INTO flash_sale_order"
                     " (order_no, activity_id, sku_id, buyer_id, qty, created_at)"
                     " VALUES (:o, :a, :s, :b, :q, :now)"
                     " ON DUPLICATE KEY UPDATE qty = VALUES(qty)"),
                {"o": order_no, "a": activity_id, "s": sku_id, "b": buyer_id,
                 "q": qty, "now": datetime.now()},
            )

    def get_flash_order(self, order_no: str) -> dict | None:
        with self._engine.connect() as conn:
            row = conn.execute(
                text("SELECT activity_id, sku_id, buyer_id, qty FROM flash_sale_order"
                     " WHERE order_no = :o"),
                {"o": order_no},
            ).mappings().first()
        return None if row is None else dict(row)

    def ping(self) -> bool:
        try:
            with self._engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            return True
        except Exception:      # noqa: BLE001
            return False

    # ---------------- SKU 原价（价格守卫用） ----------------
    def get_sku_price(self, sku_id: int) -> int | None:
        with self._engine.connect() as conn:
            v = conn.execute(
                text("SELECT price FROM sku WHERE id = :i"), {"i": sku_id}
            ).scalar()
        return None if v is None else int(v)


class MemoryFlashRepository:
    """内存实现。语义必须与 MySQL 完全一致，否则单测给出的结论没有意义。"""

    def __init__(self, sku_prices: dict[int, int] | None = None) -> None:
        self._mutex = threading.RLock()
        self._activities: dict[int, FlashActivity] = {}
        self._skus: dict[tuple[int, int], FlashSku] = {}
        self._consumed: dict[tuple[int, int], int] = {}
        self._quota: dict[tuple[int, int, int], int] = {}
        self._flash_orders: dict[str, dict] = {}
        self._prices = sku_prices or {}

    # 造数
    def add_activity(self, activity: FlashActivity, skus: list[FlashSku]) -> None:
        with self._mutex:
            self._activities[activity.activity_id] = activity
            for s in skus:
                self._skus[(s.activity_id, s.sku_id)] = s
                self._consumed[(s.activity_id, s.sku_id)] = 0

    def get_activity(self, activity_id: int) -> FlashActivity | None:
        return self._activities.get(activity_id)

    def get_activity_by_no(self, activity_no: str) -> FlashActivity | None:
        for a in self._activities.values():
            if a.activity_no == activity_no:
                return a
        return None

    def list_activities(self, *, include_draft: bool = False) -> list[FlashActivity]:
        return sorted(self._activities.values(), key=lambda a: (a.start_at, a.activity_id))

    def list_activity_skus(self, activity_id: int) -> list[FlashSku]:
        return [s for (a, _), s in sorted(self._skus.items()) if a == activity_id]

    def get_activity_sku(self, activity_id: int, sku_id: int) -> FlashSku | None:
        return self._skus.get((activity_id, sku_id))

    def activity_progress(self, activity_id: int) -> dict[int, dict]:
        with self._mutex:
            return {
                sku_id: {"quota": s.quota,
                         "consumed": self._consumed[(activity_id, sku_id)]}
                for (aid, sku_id), s in self._skus.items() if aid == activity_id
            }

    def claim_quota(self, *, activity_id: int, sku_id: int, buyer_id: int,
                    qty: int, per_user_limit: int) -> tuple[bool, str]:
        if qty <= 0:
            return False, QuotaReason.USER
        with self._mutex:
            fs = self._skus.get((activity_id, sku_id))
            if fs is None:
                return False, QuotaReason.ACTIVITY
            used = self._consumed[(activity_id, sku_id)]
            if used + qty > fs.quota:
                return False, QuotaReason.ACTIVITY
            mine = self._quota.get((activity_id, sku_id, buyer_id), 0)
            if mine + qty > per_user_limit:
                return False, QuotaReason.USER
            self._consumed[(activity_id, sku_id)] = used + qty
            self._quota[(activity_id, sku_id, buyer_id)] = mine + qty
            return True, ""

    def release_quota(self, *, activity_id: int, sku_id: int, buyer_id: int,
                      qty: int) -> None:
        if qty <= 0:
            return
        with self._mutex:
            self._consumed[(activity_id, sku_id)] = max(
                0, self._consumed.get((activity_id, sku_id), 0) - qty)
            k = (activity_id, sku_id, buyer_id)
            self._quota[k] = max(0, self._quota.get(k, 0) - qty)

    def get_buyer_quota(self, *, activity_id: int, sku_id: int, buyer_id: int) -> int:
        return self._quota.get((activity_id, sku_id, buyer_id), 0)

    def repair_consumed(self, activity_id: int) -> list[dict]:
        out = []
        with self._mutex:
            for (aid, sku_id), fs in self._skus.items():
                if aid != activity_id:
                    continue
                ledger = sum(v for (a, s, _b), v in self._quota.items()
                             if a == activity_id and s == sku_id)
                before = self._consumed[(aid, sku_id)]
                self._consumed[(aid, sku_id)] = ledger
                out.append({"sku_id": sku_id, "quota": fs.quota,
                            "consumed_before": before, "consumed_after": ledger,
                            "fixed": before != ledger})
        return sorted(out, key=lambda x: x["sku_id"])

    def record_flash_order(self, *, order_no: str, activity_id: int, sku_id: int,
                           buyer_id: int, qty: int) -> None:
        self._flash_orders[order_no] = {
            "activity_id": activity_id, "sku_id": sku_id,
            "buyer_id": buyer_id, "qty": qty,
        }

    def get_flash_order(self, order_no: str) -> dict | None:
        return self._flash_orders.get(order_no)

    def ping(self) -> bool:
        return True

    def get_sku_price(self, sku_id: int) -> int | None:
        return self._prices.get(sku_id)
