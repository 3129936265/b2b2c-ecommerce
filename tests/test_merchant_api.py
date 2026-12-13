# -*- coding: utf-8 -*-
"""商家后台接口测试（TestClient + 真实 MySQL）。

为什么不用内存仓储跑：商家侧的价值恰恰在"多租户 SQL 的 WHERE 有没有漏"，
用内存实现测等于测了个假的东西。

依赖：MySQL 可用（不可用则整组 skip），且已跑过 scripts.db_init + scripts.seed。
测试自己创建/清理数据，标题统一带 "T-" 前缀，不污染演示数据。
"""
from __future__ import annotations

import os
import unittest
import uuid
from datetime import datetime

from sqlalchemy import bindparam, text

from app.core.config import settings
from app.repository.mysql import build_engine

_engine = None
_db_ok = False

# 测试专用的第二个商家（用于越权校验），复用 seed 里的 102
M1_USER, M1_PASS = "m001", "m001123"
M2_USER, M2_PASS = "m002", "m002123"

_created_spu: list[int] = []
_created_orders: list[str] = []

ADDR = {
    "receiver_name": "李四",
    "phone": "13900139000",
    "province": "北京市",
    "city": "北京市",
    "district": "朝阳区",
    "detail": "建国路 88 号",
}


def _probe() -> bool:
    global _engine, _db_ok
    try:
        _engine = build_engine(settings.dsn, pool_size=3, max_overflow=3)
        with _engine.connect() as c:
            c.execute(text("SELECT 1"))
        _db_ok = True
    except Exception:      # noqa: BLE001
        _db_ok = False
    return _db_ok


_probe()


def tearDownModule() -> None:
    """清理测试造的数据。只按自己记录的 id / 单号删，绝不范围删除。"""
    if not _db_ok or _engine is None:
        return
    with _engine.begin() as c:
        if _created_spu:
            spu_ids = tuple(_created_spu)
            # 必须先按 spu 查出真实的 sku_id 再删库存/流水。
            # 这里原来直接把 **spu_id** 当 sku_id 用（SPU 和 SKU 共用一个号段），
            # 结果误删了别的 SKU 的 sku_stock 和 stock_log：
            # 实测把冒烟刚建的换货目标 SKU 的库存和流水一起删掉，
            # 留下"工单已完成但出库流水消失"的假不一致，对账直接报错。
            sku_ids = tuple(r[0] for r in c.execute(
                text("SELECT id FROM sku WHERE spu_id IN :ids")
                .bindparams(bindparam("ids", expanding=True)),
                {"ids": spu_ids}).all())
            if sku_ids:
                for sql in (
                    "DELETE FROM stock_log WHERE sku_id IN :ids",
                    "DELETE FROM sku_stock WHERE sku_id IN :ids",
                ):
                    c.execute(text(sql).bindparams(bindparam("ids", expanding=True)),
                              {"ids": sku_ids})
            c.execute(text("DELETE FROM sku WHERE spu_id IN :ids")
                      .bindparams(bindparam("ids", expanding=True)), {"ids": spu_ids})
            c.execute(text("DELETE FROM spu WHERE id IN :ids")
                      .bindparams(bindparam("ids", expanding=True)), {"ids": spu_ids})
        for order_no in _created_orders:
            c.execute(text("DELETE FROM sub_order_shipment WHERE sub_order_no LIKE :p"),
                      {"p": f"{order_no}-%"})
            c.execute(text("DELETE FROM order_item WHERE parent_order_no = :no"),
                      {"no": order_no})
            c.execute(text("DELETE FROM sub_order WHERE parent_order_no = :no"),
                      {"no": order_no})
            c.execute(text("DELETE FROM parent_order WHERE order_no = :no"),
                      {"no": order_no})
    _engine.dispose()


@unittest.skipUnless(_db_ok, "MySQL 不可用，跳过商家接口集成测试")
class MerchantApiTest(unittest.TestCase):
    client = None
    _ctx = None

    @classmethod
    def setUpClass(cls) -> None:
        from fastapi.testclient import TestClient

        # test_api_contract 在模块导入时把 APP_REPO 设成 memory 来跑契约测试，
        # 那个环境变量是进程级的，会连带把这里的商家接口也变成"内存模式"。
        # 商家接口只支持 MySQL，所以在进入 lifespan 之前显式改回来。
        os.environ["APP_REPO"] = "mysql"

        from app.main import app
        cls._ctx = TestClient(app)
        cls.client = cls._ctx.__enter__()

        r = cls.client.post("/api/v1/merchant/auth/login",
                            json={"username": M1_USER, "password": M1_PASS})
        assert r.status_code == 200, r.text
        cls.h1 = {"Authorization": f"Bearer {r.json()['data']['token']}"}

        r = cls.client.post("/api/v1/merchant/auth/login",
                            json={"username": M2_USER, "password": M2_PASS})
        assert r.status_code == 200, r.text
        cls.h2 = {"Authorization": f"Bearer {r.json()['data']['token']}"}

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._ctx is not None:
            cls._ctx.__exit__(None, None, None)

    # ---------------- 工具 ----------------
    def _new_product(self, *, price: int = 9900, stock: int = 10,
                     status: int = 2, skus: int = 1) -> dict:
        body = {
            "title": f"T-测试商品-{uuid.uuid4().hex[:6]}",
            "category_id": 1,
            "status": status,
            "skus": [{"spec_text": f"规格{i}", "price": price, "stock": stock}
                     for i in range(skus)],
        }
        r = self.client.post("/api/v1/merchant/products", json=body, headers=self.h1)
        self.assertEqual(r.status_code, 201, r.text)
        d = r.json()["data"]
        _created_spu.append(d["spu_id"])
        return d

    def _order_and_pay(self, sku_id: int, qty: int = 1) -> tuple[str, str, dict]:
        hb = {"X-Buyer-Id": "9001"}
        r = self.client.post("/api/v1/orders",
                             json={"address": ADDR, "items": [{"sku_id": sku_id, "qty": qty}],
                                   "client_token": f"t-{uuid.uuid4().hex[:10]}"},
                             headers=hb)
        self.assertEqual(r.status_code, 201, r.text)
        order = r.json()["data"]
        _created_orders.append(order["order_no"])
        r = self.client.post(f"/api/v1/orders/{order['order_no']}/pay-mock",
                             json={}, headers=hb)
        self.assertEqual(r.status_code, 200, r.text)
        return order["order_no"], order["sub_orders"][0]["sub_order_no"], order

    # ---------------- 认证 ----------------
    def test_login_success(self) -> None:
        r = self.client.post("/api/v1/merchant/auth/login",
                             json={"username": M1_USER, "password": M1_PASS})
        self.assertEqual(r.status_code, 200)
        d = r.json()["data"]
        self.assertTrue(d["token"])
        self.assertEqual(d["merchant"]["id"], 101)
        self.assertNotIn("password_hash", str(d))

    def test_login_wrong_password_same_error(self) -> None:
        r1 = self.client.post("/api/v1/merchant/auth/login",
                              json={"username": M1_USER, "password": "bad-pass-1"})
        r2 = self.client.post("/api/v1/merchant/auth/login",
                              json={"username": "no-such-user", "password": "bad-pass-1"})
        self.assertEqual(r1.status_code, 403)
        self.assertEqual(r2.status_code, 403)
        # 两种失败必须给出同一句话，否则等于提供了用户名字典
        self.assertEqual(r1.json()["msg"], r2.json()["msg"])

    def test_no_token_401(self) -> None:
        self.assertEqual(self.client.get("/api/v1/merchant/products").status_code, 401)
        r = self.client.get("/api/v1/merchant/products",
                            headers={"Authorization": "Bearer not-a-jwt"})
        self.assertEqual(r.status_code, 401)

    # ---------------- 商品 ----------------
    def test_create_product_defaults_to_draft_and_disables_sku(self) -> None:
        d = self._new_product(status=0)
        self.assertEqual(d["status"], 0)
        self.assertTrue(all(s["status"] == 0 for s in d["skus"]))

    def test_upload_enables_all_skus(self) -> None:
        d = self._new_product(status=0)
        r = self.client.patch(f"/api/v1/merchant/products/{d['spu_id']}/status",
                              json={"status": 2}, headers=self.h1)
        self.assertEqual(r.status_code, 200, r.text)
        d2 = r.json()["data"]
        self.assertEqual(d2["status"], 2)
        self.assertTrue(all(s["status"] == 1 for s in d2["skus"]))

    def test_offline_disables_skus_so_buyers_cannot_order(self) -> None:
        d = self._new_product(status=2)
        sku_id = d["skus"][0]["sku_id"]
        r = self.client.patch(f"/api/v1/merchant/products/{d['spu_id']}/status",
                              json={"status": 3}, headers=self.h1)
        self.assertEqual(r.status_code, 200)

        r = self.client.post("/api/v1/orders",
                             json={"address": ADDR, "items": [{"sku_id": sku_id, "qty": 1}],
                                   "client_token": f"t-{uuid.uuid4().hex[:10]}"},
                             headers={"X-Buyer-Id": "9002"})
        # 下架后 SKU 也停用，下单必须被拦（否则下架形同虚设）
        self.assertEqual(r.status_code, 409, r.text)

    def test_product_validation(self) -> None:
        base = {"title": "T-校验", "category_id": 1, "skus": []}
        r = self.client.post("/api/v1/merchant/products", json=base, headers=self.h1)
        self.assertEqual(r.status_code, 400)

        bad_price = {**base, "skus": [{"spec_text": "A", "price": -5}]}
        r = self.client.post("/api/v1/merchant/products", json=bad_price, headers=self.h1)
        self.assertEqual(r.status_code, 400)

        dup_spec = {**base, "skus": [{"spec_text": "X", "price": 100},
                                     {"spec_text": "X", "price": 200}]}
        r = self.client.post("/api/v1/merchant/products", json=dup_spec, headers=self.h1)
        self.assertEqual(r.status_code, 400)

        no_cat = {**base, "skus": [{"spec_text": "A", "price": 100}]}
        no_cat.pop("category_id")
        r = self.client.post("/api/v1/merchant/products", json=no_cat, headers=self.h1)
        self.assertEqual(r.status_code, 400)

    def test_change_price(self) -> None:
        d = self._new_product(price=10000)
        sku_id = d["skus"][0]["sku_id"]
        r = self.client.put(f"/api/v1/merchant/skus/{sku_id}",
                            json={"price": 12000, "market_price": 15000}, headers=self.h1)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["data"]["price"], 12000)

        r = self.client.put(f"/api/v1/merchant/skus/{sku_id}",
                            json={"price": -1}, headers=self.h1)
        self.assertEqual(r.status_code, 400)

    def test_sku_enable_requires_spu_online(self) -> None:
        d = self._new_product(status=0)      # 草稿，SKU 停用
        sku_id = d["skus"][0]["sku_id"]
        r = self.client.patch(f"/api/v1/merchant/skus/{sku_id}/status",
                              json={"status": 1}, headers=self.h1)
        self.assertEqual(r.status_code, 409, r.text)

    # ---------------- 租户隔离 ----------------
    def test_tenant_isolation_read(self) -> None:
        d = self._new_product()
        r = self.client.get(f"/api/v1/merchant/products/{d['spu_id']}", headers=self.h2)
        self.assertEqual(r.status_code, 404)

    def test_tenant_isolation_write(self) -> None:
        d = self._new_product()
        sku_id = d["skus"][0]["sku_id"]
        self.assertEqual(
            self.client.put(f"/api/v1/merchant/skus/{sku_id}",
                            json={"price": 1}, headers=self.h2).status_code, 404)
        self.assertEqual(
            self.client.put(f"/api/v1/merchant/skus/{sku_id}/stock",
                            json={"total": 1}, headers=self.h2).status_code, 404)
        self.assertEqual(
            self.client.patch(f"/api/v1/merchant/products/{d['spu_id']}/status",
                              json={"status": 3}, headers=self.h2).status_code, 404)

    # ---------------- 库存 ----------------
    def test_stock_cannot_drop_below_occupied(self) -> None:
        d = self._new_product(stock=5)
        sku_id = d["skus"][0]["sku_id"]
        _, sub_no, _ = self._order_and_pay(sku_id, qty=2)     # sold=2

        r = self.client.put(f"/api/v1/merchant/skus/{sku_id}/stock",
                            json={"total": 1}, headers=self.h1)
        self.assertEqual(r.status_code, 409, r.text)

        r = self.client.put(f"/api/v1/merchant/skus/{sku_id}/stock",
                            json={"total": 2}, headers=self.h1)
        self.assertEqual(r.status_code, 200, r.text)          # 恰好等于占用允许
        self.assertEqual(r.json()["data"]["delta"], -3)

    def test_stock_log_is_balanced(self) -> None:
        d = self._new_product(stock=8)
        sku_id = d["skus"][0]["sku_id"]
        self._order_and_pay(sku_id, qty=3)

        r = self.client.put(f"/api/v1/merchant/skus/{sku_id}/stock",
                            json={"total": 20}, headers=self.h1)
        self.assertEqual(r.status_code, 200)

        r = self.client.get(f"/api/v1/merchant/skus/{sku_id}/stock-logs", headers=self.h1)
        logs = r.json()["data"]["list"]
        types = {x["biz_type"] for x in logs}
        self.assertTrue({"ADJUST", "ORDER_LOCK", "ORDER_PAY"} <= types, types)

        r = self.client.get("/api/v1/merchant/skus", headers=self.h1,
                            params={"keyword": "T-测试商品"})
        row = [x for x in r.json()["data"]["list"] if x["sku_id"] == sku_id][0]
        self.assertEqual(sum(int(x["delta_total"]) for x in logs), row["total"])
        self.assertEqual(sum(int(x["delta_locked"]) for x in logs), row["locked"])
        self.assertEqual(sum(int(x["delta_sold"]) for x in logs), row["sold"])
        self.assertGreaterEqual(row["total"], row["locked"] + row["sold"])

    def test_warning_and_low_stock_filter(self) -> None:
        d = self._new_product(stock=5)
        sku_id = d["skus"][0]["sku_id"]
        r = self.client.put(f"/api/v1/merchant/skus/{sku_id}/warning",
                            json={"warning_qty": 50}, headers=self.h1)
        self.assertEqual(r.status_code, 200)

        r = self.client.get("/api/v1/merchant/skus", headers=self.h1,
                            params={"low_stock": "true", "size": 100})
        ids = [x["sku_id"] for x in r.json()["data"]["list"]]
        self.assertIn(sku_id, ids)

    # ---------------- 履约 ----------------
    def test_order_visible_after_payment(self) -> None:
        d = self._new_product()
        sku_id = d["skus"][0]["sku_id"]
        order_no, sub_no, order = self._order_and_pay(sku_id, qty=1)

        r = self.client.get(f"/api/v1/merchant/orders/{sub_no}", headers=self.h1)
        self.assertEqual(r.status_code, 200, r.text)
        s = r.json()["data"]
        self.assertEqual(s["status_name"], "PAID")
        self.assertEqual(s["merchant_receivable"],
                         s["pay_amount"] - s["commission_amount"])
        self.assertEqual(s["parent_status_name"], "PAID")

        # 商家不该看到别的商家的子单
        other = f"{order_no}-99"
        r = self.client.get(f"/api/v1/merchant/orders/{other}", headers=self.h1)
        self.assertEqual(r.status_code, 404)

    def test_confirm_then_ship_and_parent_aggregation(self) -> None:
        d = self._new_product()
        sku_id = d["skus"][0]["sku_id"]
        order_no, sub_no, _ = self._order_and_pay(sku_id, qty=1)

        r = self.client.post(f"/api/v1/merchant/orders/{sub_no}/confirm",
                             json={}, headers=self.h1)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["data"]["status_name"], "MERCHANT_CONFIRMED")

        r = self.client.post(f"/api/v1/merchant/orders/{sub_no}/confirm",
                             json={}, headers=self.h1)
        self.assertEqual(r.status_code, 409)

        r = self.client.post(f"/api/v1/merchant/orders/{sub_no}/ship",
                             json={"express_company": "SF",
                                   "tracking_no": f"T{uuid.uuid4().hex[:12]}"},
                             headers=self.h1)
        self.assertEqual(r.status_code, 200, r.text)
        d2 = r.json()["data"]
        self.assertEqual(d2["status_name"], "SHIPPED")
        self.assertEqual(len(d2["shipments"]), 1)
        self.assertEqual(d2["parent_status_name"], "SHIPPED")

        r = self.client.post(f"/api/v1/merchant/orders/{sub_no}/ship",
                             json={"express_company": "SF",
                                   "tracking_no": f"T{uuid.uuid4().hex[:12]}"},
                             headers=self.h1)
        self.assertEqual(r.status_code, 409, "重复发货必须被状态机拦住")

    def test_ship_requires_tracking_no(self) -> None:
        d = self._new_product()
        sku_id = d["skus"][0]["sku_id"]
        _, sub_no, _ = self._order_and_pay(sku_id, qty=1)
        r = self.client.post(f"/api/v1/merchant/orders/{sub_no}/ship",
                             json={"express_company": "SF", "tracking_no": ""},
                             headers=self.h1)
        self.assertEqual(r.status_code, 400)

    def test_ship_other_merchant_order_404(self) -> None:
        d = self._new_product()
        sku_id = d["skus"][0]["sku_id"]
        _, sub_no, _ = self._order_and_pay(sku_id, qty=1)
        r = self.client.post(f"/api/v1/merchant/orders/{sub_no}/ship",
                             json={"express_company": "SF",
                                   "tracking_no": f"T{uuid.uuid4().hex[:12]}"},
                             headers=self.h2)
        self.assertEqual(r.status_code, 404)

    def test_list_orders_status_filter(self) -> None:
        d = self._new_product()
        sku_id = d["skus"][0]["sku_id"]
        _, sub_no, _ = self._order_and_pay(sku_id, qty=1)

        r = self.client.get("/api/v1/merchant/orders", headers=self.h1,
                            params={"status": "PAID", "size": 100})
        self.assertEqual(r.status_code, 200)
        nos = [x["sub_order_no"] for x in r.json()["data"]["list"]]
        self.assertIn(sub_no, nos)

        r = self.client.get("/api/v1/merchant/orders", headers=self.h1,
                            params={"status": "NOT_A_STATUS"})
        self.assertEqual(r.status_code, 400)

    # ---------------- 结算 ----------------
    def test_settlement_summary_shape(self) -> None:
        r = self.client.get("/api/v1/merchant/settlement/summary", headers=self.h1)
        self.assertEqual(r.status_code, 200)
        d = r.json()["data"]
        for k in ("pending_settlement", "completed_receivable", "settled_amount",
                  "account_available"):
            self.assertIn(k, d)
            self.assertGreaterEqual(d[k], 0)

    def test_bills_shape_ok(self) -> None:
        """账单列表只校验结构与口径：接真库跑测试时库里可能有历史账单，
        断言 total==0 会变成"谁的库干净谁通过"，属于假绿。"""
        r = self.client.get("/api/v1/merchant/settlement/bills", headers=self.h1)
        self.assertEqual(r.status_code, 200)
        d = r.json()["data"]
        self.assertIsInstance(d["list"], list)
        self.assertGreaterEqual(d["total"], len(d["list"]))
        for b in d["list"]:
            for k in ("bill_no", "gmv", "commission", "refund_amount",
                      "settle_amount", "status", "status_name"):
                self.assertIn(k, b)
            # 账单恒等式：成交 - 佣金 - 退款 - 费用 = 应结
            self.assertEqual(
                b["settle_amount"],
                b["gmv"] - b["commission"] - b["refund_amount"] - b["platform_fee"],
            )


if __name__ == "__main__":
    unittest.main()
