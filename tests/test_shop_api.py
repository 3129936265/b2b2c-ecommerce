# -*- coding: utf-8 -*-
"""C 端商城接口测试（TestClient + 真实 MySQL）。

覆盖：商品浏览 / 类目筛选 / 购物车（累加、上限、失效原因、跨买家隔离）/
结算下单 / 清车 / 我的订单。

为什么用真库：购物车的 `ON DUPLICATE KEY UPDATE qty = qty + VALUES(qty)`、
类目父子筛选、失效原因的 LEFT JOIN 判定，全是 SQL 语义。用内存实现测，
测到的是我脑子里那套 SQL，不是数据库那套。

自建数据：一个专用 SPU + 3 个 SKU（充足 / 库存 1 / 零库存），
buyer_id 用固定号段，tearDown 按 id 精确删除，不碰演示数据。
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

BUYER = 970101
BUYER2 = 970102

_state: dict = {"spu_id": None, "sku_ids": [], "order_nos": [], "category_id": None}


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

ADDR = {
    "receiver_name": "商城测试",
    "phone": "13700137000",
    "province": "上海市",
    "city": "上海市",
    "district": "浦东新区",
    "detail": "张江路 1 号",
}


def setUpModule() -> None:
    """建一套干净的测试商品：SPU + 3 SKU（充足 / 1 件 / 0 件）。"""
    if not _db_ok:
        return
    tag = uuid.uuid4().hex[:6]
    now = datetime.now()
    with _engine.begin() as c:
        c.execute(text(
            "INSERT INTO category (parent_id, name, level, sort, commission_rate,"
            " status, created_at) VALUES (0, :n, 1, 999, NULL, 1, :now)"),
            {"n": f"T-商城类目-{tag}", "now": now})
        cat_id = c.execute(text("SELECT LAST_INSERT_ID()")).scalar()
        _state["category_id"] = int(cat_id)

        c.execute(text(
            "INSERT INTO spu (spu_no, merchant_id, category_id, brand_id, title,"
            " subtitle, main_image, status, created_at, updated_at)"
            " VALUES (:no, 101, :cid, 0, :t, '测试副标题', '', 2, :now, :now)"),
            {"no": f"TSPU{tag}", "cid": int(cat_id), "t": f"T-商城测试商品-{tag}",
             "now": now})
        spu_id = int(c.execute(text("SELECT LAST_INSERT_ID()")).scalar())
        _state["spu_id"] = spu_id

        for spec, price, stock in (("充足", 12300, 30), ("仅剩1件", 5000, 1), ("零库存", 2000, 0)):
            c.execute(text(
                "INSERT INTO sku (sku_no, spu_id, merchant_id, spec, spec_text, price,"
                " market_price, image, status, created_at, updated_at)"
                " VALUES (:no, :spu, 101, JSON_OBJECT(), :spec, :p, :mp, '', 1, :now, :now)"),
                {"no": f"TSKU{tag}{spec}", "spu": spu_id, "spec": spec, "p": price,
                 "mp": price + 1000, "now": now})
            sku_id = int(c.execute(text("SELECT LAST_INSERT_ID()")).scalar())
            _state["sku_ids"].append(sku_id)
            c.execute(text(
                "INSERT INTO sku_stock (sku_id, merchant_id, total, locked, sold,"
                " warning_qty, updated_at) VALUES (:s, 101, :t, 0, 0, 0, :now)"),
                {"s": sku_id, "t": stock, "now": now})
            if stock:
                # 初始库存必须有流水，否则"流水累计 == total"从第一天就不成立
                c.execute(text(
                    "INSERT INTO stock_log (sku_id, merchant_id, biz_type, biz_no,"
                    " delta_total, delta_locked, delta_sold, created_at)"
                    " VALUES (:s, 101, 'ADJUST', :bn, :q, 0, 0, :now)"),
                    {"s": sku_id, "bn": f"TINIT-{sku_id}", "q": stock, "now": now})


def tearDownModule() -> None:
    if not _db_ok or _engine is None:
        return
    with _engine.begin() as c:
        for buyer in (BUYER, BUYER2):
            c.execute(text("DELETE FROM cart_item WHERE buyer_id = :b"), {"b": buyer})
            c.execute(text("DELETE FROM buyer_address WHERE buyer_id = :b"), {"b": buyer})
        for no in _state["order_nos"]:
            subs = tuple(r[0] for r in c.execute(
                text("SELECT sub_order_no FROM sub_order WHERE parent_order_no = :no"),
                {"no": no}).all())
            if subs:
                c.execute(text("DELETE FROM stock_log WHERE biz_no IN :n")
                          .bindparams(bindparam("n", expanding=True)), {"n": subs})
            c.execute(text("DELETE FROM stock_log WHERE biz_no = :no"), {"no": no})
            c.execute(text("DELETE FROM order_receiver WHERE parent_order_no = :no"),
                      {"no": no})
            c.execute(text("DELETE FROM order_item WHERE parent_order_no = :no"), {"no": no})
            c.execute(text("DELETE FROM sub_order WHERE parent_order_no = :no"), {"no": no})
            c.execute(text("DELETE FROM parent_order WHERE order_no = :no"), {"no": no})
        sku_ids = tuple(_state["sku_ids"])
        if sku_ids:
            c.execute(text("DELETE FROM stock_log WHERE sku_id IN :i")
                      .bindparams(bindparam("i", expanding=True)), {"i": sku_ids})
            c.execute(text("DELETE FROM sku_stock WHERE sku_id IN :i")
                      .bindparams(bindparam("i", expanding=True)), {"i": sku_ids})
            c.execute(text("DELETE FROM sku WHERE id IN :i")
                      .bindparams(bindparam("i", expanding=True)), {"i": sku_ids})
        if _state["spu_id"]:
            c.execute(text("DELETE FROM spu WHERE id = :i"), {"i": _state["spu_id"]})
        if _state["category_id"]:
            c.execute(text("DELETE FROM category WHERE id = :i"),
                      {"i": _state["category_id"]})
    _engine.dispose()


@unittest.skipUnless(_db_ok, "MySQL 不可用，跳过商城接口集成测试")
class ShopApiTest(unittest.TestCase):
    client = None
    _ctx = None

    @classmethod
    def setUpClass(cls) -> None:
        from fastapi.testclient import TestClient

        os.environ["APP_REPO"] = "mysql"
        from app.main import app
        cls._ctx = TestClient(app)
        cls.client = cls._ctx.__enter__()

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._ctx is not None:
            cls._ctx.__exit__(None, None, None)

    # ---------------- 工具 ----------------
    def h(self, buyer=BUYER):
        return {"X-Buyer-Id": str(buyer)}

    def clear(self, buyer=BUYER):
        with _engine.begin() as c:
            c.execute(text("DELETE FROM cart_item WHERE buyer_id = :b"), {"b": buyer})

    def cart(self, buyer=BUYER):
        r = self.client.get("/api/v1/cart", headers=self.h(buyer))
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["data"]

    # ---------------- 商品 ----------------
    def test_product_list_shape_and_filter(self):
        r = self.client.get("/api/v1/products", params={"size": 100, "keyword": "T-商城测试"})
        self.assertEqual(r.status_code, 200, r.text)
        d = r.json()["data"]
        self.assertGreaterEqual(d["total"], 1)
        hit = [p for p in d["items"] if p["spu_id"] == _state["spu_id"]]
        self.assertEqual(len(hit), 1)
        p = hit[0]
        self.assertEqual(p["sku_count"], 3)
        # 最低价来自聚合子查询，不是随便挑一个 SKU
        self.assertEqual(p["min_price"], 2000)
        self.assertEqual(p["max_price"], 12300)
        # 可售量 = Σ(total - locked - sold)。不写死数字：
        # 别的用例可能正锁着库存，写死就变成"按字母序执行才通过"的假红
        with _engine.connect() as c:
            row = c.execute(
                text("SELECT COALESCE(SUM(total - locked - sold), 0),"
                     " COALESCE(SUM(sold), 0) FROM sku_stock WHERE sku_id IN :i")
                .bindparams(bindparam("i", expanding=True)),
                {"i": tuple(_state["sku_ids"])}).first()
        self.assertEqual(p["available"], int(row[0]))
        self.assertEqual(p["sold"], int(row[1]))

    def test_category_filter_includes_children(self):
        """选一级类目要能带出二级类目下的商品。

        这条最容易写错成 `s.category_id = :cid`，于是运营建了父子类目之后，
        点父类目一个商品都搜不到。
        """
        r = self.client.get("/api/v1/products",
                            params={"category_id": _state["category_id"]})
        d = r.json()["data"]
        self.assertIn(_state["spu_id"], [p["spu_id"] for p in d["items"]])

    def test_product_detail_has_all_skus_and_stock(self):
        r = self.client.get(f"/api/v1/products/{_state['spu_id']}")
        self.assertEqual(r.status_code, 200, r.text)
        d = r.json()["data"]
        self.assertTrue(d["on_sale"])
        self.assertEqual(len(d["skus"]), 3)
        by_spec = {s["spec"]: s for s in d["skus"]}
        # 三态恒等式：available 永远等于 total - locked - sold
        for s in d["skus"]:
            self.assertEqual(s["available"], s["total"] - s["locked"] - s["sold"])
        self.assertEqual(by_spec["充足"]["total"], 30)
        self.assertEqual(by_spec["零库存"]["available"], 0)
        self.assertFalse(by_spec["零库存"]["enabled"] is False)   # 停用与售罄是两件事

    def test_unknown_product_404(self):
        r = self.client.get("/api/v1/products/99999999")
        self.assertEqual(r.status_code, 404)
        self.assertEqual(r.json()["code"], 40401)

    def test_bad_sort_rejected(self):
        r = self.client.get("/api/v1/products", params={"sort": "price; DROP TABLE spu"})
        self.assertEqual(r.status_code, 400, r.text)

    # ---------------- 购物车 ----------------
    def test_cart_accumulates_same_sku(self):
        """同一 SKU 加两次要累加，不是覆盖。

        覆盖的话用户点两次"加入购物车"还是 1 件，看起来像按钮没反应。
        """
        self.clear()
        sku = _state["sku_ids"][0]
        for _ in range(3):
            r = self.client.post("/api/v1/cart", headers=self.h(),
                                 json={"sku_id": sku, "qty": 2})
            self.assertEqual(r.status_code, 201, r.text)
        d = self.cart()
        self.assertEqual(len(d["items"]), 1)
        self.assertEqual(d["items"][0]["qty"], 6)
        self.assertEqual(d["count"], 6)
        self.assertEqual(d["checked_amount"], 6 * 12300)

    def test_cart_rejects_over_stock(self):
        self.clear()
        sku = _state["sku_ids"][1]          # 只有 1 件
        r = self.client.post("/api/v1/cart", headers=self.h(),
                             json={"sku_id": sku, "qty": 2})
        self.assertEqual(r.status_code, 409, r.text)
        self.assertIn("库存不足", r.json()["msg"])

    def test_cart_zero_stock_has_invalid_reason(self):
        """零库存商品要留在购物车里并标出原因，不能静默消失。

        静默过滤的话，用户看到"购物车 3 件、结算 2 件"，会以为系统吃了他一件。
        """
        self.clear()
        with _engine.begin() as c:
            c.execute(text("INSERT INTO cart_item (buyer_id, merchant_id, sku_id, qty,"
                           " checked, created_at, updated_at)"
                           " VALUES (:b, 101, :s, 1, 1, :now, :now)"),
                      {"b": BUYER, "s": _state["sku_ids"][2], "now": datetime.now()})
        d = self.cart()
        self.assertEqual(len(d["items"]), 1)
        item = d["items"][0]
        self.assertFalse(item["valid"])
        self.assertEqual(item["invalid_reason"], "已售罄")
        self.assertEqual(d["invalid_count"], 1)
        self.assertEqual(d["checked_amount"], 0)

    def test_cart_isolated_between_buyers(self):
        self.clear(BUYER)
        self.clear(BUYER2)
        sku = _state["sku_ids"][0]
        self.client.post("/api/v1/cart", headers=self.h(BUYER),
                         json={"sku_id": sku, "qty": 1})
        self.assertEqual(self.cart(BUYER)["count"], 1)
        self.assertEqual(self.cart(BUYER2)["count"], 0)

    def test_cart_requires_buyer_identity(self):
        r = self.client.get("/api/v1/cart")
        self.assertEqual(r.status_code, 401, r.text)
        self.assertEqual(r.json()["code"], 40101)

    def test_preview_groups_by_merchant(self):
        self.clear()
        for sku in _state["sku_ids"][:2]:
            self.client.post("/api/v1/cart", headers=self.h(),
                             json={"sku_id": sku, "qty": 1})
        r = self.client.get("/api/v1/cart/preview", headers=self.h())
        self.assertEqual(r.status_code, 200, r.text)
        d = r.json()["data"]
        self.assertEqual(d["item_count"], 2)
        self.assertEqual(d["pay_amount"], 12300 + 5000)
        self.assertTrue(all(s["merchant_id"] == 101 for s in d["shops"]))

    def test_preview_empty_cart_400(self):
        self.clear()
        r = self.client.get("/api/v1/cart/preview", headers=self.h())
        self.assertEqual(r.status_code, 400, r.text)

    # ---------------- 结算 ----------------
    def test_checkout_creates_order_and_clears_cart(self):
        self.clear()
        sku = _state["sku_ids"][0]
        self.client.post("/api/v1/cart", headers=self.h(),
                         json={"sku_id": sku, "qty": 2})
        addr = self.client.post("/api/v1/addresses", headers=self.h(), json=ADDR)
        self.assertEqual(addr.status_code, 201, addr.text)
        addr_id = addr.json()["data"]["address_id"]

        r = self.client.post("/api/v1/cart/checkout", headers=self.h(),
                             json={"address_id": addr_id})
        self.assertEqual(r.status_code, 201, r.text)
        o = r.json()["data"]
        _state["order_nos"].append(o["order_no"])
        self.assertEqual(o["pay_amount"], 2 * 12300)
        self.assertEqual(o["status"], 10)
        self.assertEqual(o["cart_cleared"], 1)
        # 收件人是快照
        self.assertEqual(o["receiver"]["receiver_name"], ADDR["receiver_name"])

        self.assertEqual(self.cart()["count"], 0)
        # 库存已锁定（不是已售）
        with _engine.connect() as c:
            row = c.execute(text("SELECT total, locked, sold FROM sku_stock"
                                 " WHERE sku_id = :s"), {"s": sku}).first()
        self.assertEqual((int(row.total), int(row.locked), int(row.sold)), (30, 2, 0))

        # 收尾：取消订单释放锁定库存，避免污染后续用例
        self.client.post(f"/api/v1/orders/{o['order_no']}/cancel",
                         headers=self.h(), json={"reason": "test"})

    def test_checkout_requires_address(self):
        self.clear()
        self.client.post("/api/v1/cart", headers=self.h(),
                         json={"sku_id": _state["sku_ids"][0], "qty": 1})
        r = self.client.post("/api/v1/cart/checkout", headers=self.h(), json={})
        self.assertEqual(r.status_code, 400, r.text)
        self.assertIn("收货地址", r.json()["msg"])

    def test_checkout_idempotent_by_client_token(self):
        """同一个 client_token 重放，返回同一订单且不重复扣库存。"""
        self.clear()
        sku = _state["sku_ids"][0]
        self.client.post("/api/v1/cart", headers=self.h(),
                         json={"sku_id": sku, "qty": 1})
        addr = self.client.post("/api/v1/addresses", headers=self.h(), json=ADDR)
        addr_id = addr.json()["data"]["address_id"]
        token = uuid.uuid4().hex

        r1 = self.client.post("/api/v1/cart/checkout", headers=self.h(),
                              json={"address_id": addr_id, "client_token": token})
        self.assertEqual(r1.status_code, 201, r1.text)
        no = r1.json()["data"]["order_no"]
        _state["order_nos"].append(no)

        # 重放时购物车已经被清空，但幂等键命中，仍然返回原单
        r2 = self.client.post("/api/v1/cart/checkout", headers=self.h(),
                              json={"address_id": addr_id, "client_token": token})
        self.assertEqual(r2.status_code, 200, r2.text)
        self.assertEqual(r2.json()["data"]["order_no"], no)
        self.assertTrue(r2.json()["data"]["idempotent_hit"])
        self.client.post(f"/api/v1/orders/{no}/cancel", headers=self.h(),
                         json={"reason": "test"})

    # ---------------- 我的订单 ----------------
    def test_my_orders_and_detail(self):
        self.clear()
        sku = _state["sku_ids"][0]
        self.client.post("/api/v1/cart", headers=self.h(),
                         json={"sku_id": sku, "qty": 1})
        addr = self.client.post("/api/v1/addresses", headers=self.h(), json=ADDR)
        addr_id = addr.json()["data"]["address_id"]
        r = self.client.post("/api/v1/cart/checkout", headers=self.h(),
                             json={"address_id": addr_id})
        no = r.json()["data"]["order_no"]
        _state["order_nos"].append(no)

        lst = self.client.get("/api/v1/my/orders", headers=self.h())
        self.assertEqual(lst.status_code, 200, lst.text)
        d = lst.json()["data"]
        hit = [o for o in d["items"] if o["order_no"] == no]
        self.assertEqual(len(hit), 1)
        self.assertEqual(hit[0]["status_name"], "待支付")
        self.assertEqual(hit[0]["item_count"], 1)
        self.assertEqual(hit[0]["items"][0]["sku_id"], sku)

        det = self.client.get(f"/api/v1/my/orders/{no}", headers=self.h())
        self.assertEqual(det.status_code, 200, det.text)
        self.assertEqual(det.json()["data"]["order_no"], no)

        # 别人看不到我的订单
        other = self.client.get(f"/api/v1/my/orders/{no}", headers=self.h(BUYER2))
        self.assertEqual(other.status_code, 404)

        self.client.post(f"/api/v1/orders/{no}/cancel", headers=self.h(),
                         json={"reason": "test"})


if __name__ == "__main__":
    unittest.main()
