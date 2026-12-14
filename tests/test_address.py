# -*- coding: utf-8 -*-
"""收货地址测试（校验逻辑 + TestClient + 真实 MySQL）。

验证的核心不变量只有一条，但它是这类需求最容易做错的地方：
  **下单后改地址簿/删地址，历史订单的收件人必须一模一样。**
如果实现成"订单表存 address_id，展示时 join 地址簿"，这条断言会立刻挂——
而线上表现就是"用户改了地址，三个月前的订单收件人也跟着变了"，退货寄错人。

依赖 MySQL；不可用则集成部分整组 skip。
"""
from __future__ import annotations

import unittest
import uuid

from sqlalchemy import bindparam, text

from app.core.config import settings
from app.core.errors import ParamError
from app.repository.mysql import build_engine
from app.services.address_service import validate_receiver

_engine = None
_db_ok = False
_created_orders: list[str] = []
_created_addresses: list[int] = []


def _probe() -> bool:
    global _engine, _db_ok
    try:
        _engine = build_engine(settings.dsn, pool_size=2, max_overflow=2)
        with _engine.connect() as c:
            c.execute(text("SELECT 1"))
        _db_ok = True
    except Exception:      # noqa: BLE001
        _db_ok = False
    return _db_ok


_probe()


# ---------------------------------------------------------------------------
# 纯校验逻辑，不碰数据库
# ---------------------------------------------------------------------------
class AddressValidationTest(unittest.TestCase):
    def test_phone_normalized_and_trimmed(self) -> None:
        r = validate_receiver(receiver_name=" 张三 ", phone=" 138 0013 8000 ",
                              province="广东省", city="深圳市", detail="科技园路1号")
        self.assertEqual(r.phone, "13800138000")
        self.assertEqual(r.receiver_name, "张三")

    def test_invalid_phone_rejected(self) -> None:
        for bad in ("12345", "1380013800a", "12800138000"):   # 太短/含字母/号段不对
            with self.assertRaises(ParamError):
                validate_receiver(receiver_name="张三", phone=bad,
                                  province="广东省", city="深圳市", detail="科技园路1号")

    def test_missing_fields_rejected(self) -> None:
        with self.assertRaises(ParamError):
            validate_receiver(receiver_name="", phone="13800138000",
                              province="广东省", city="深圳市", detail="科技园路1号")
        with self.assertRaises(ParamError):
            validate_receiver(receiver_name="张三", phone="13800138000",
                              province="", city="深圳市", detail="科技园路1号")

    def test_detail_too_short_rejected(self) -> None:
        with self.assertRaises(ParamError):
            validate_receiver(receiver_name="张三", phone="13800138000",
                              province="广东省", city="深圳市", detail="1")

    def test_full_address_concatenation(self) -> None:
        r = validate_receiver(receiver_name="张三", phone="13800138000",
                              province="广东省", city="深圳市", district="南山区",
                              detail="科技园路1号")
        self.assertEqual(r.full_address(), "广东省深圳市南山区科技园路1号")

    def test_masked_hides_middle_digits(self) -> None:
        r = validate_receiver(receiver_name="张三", phone="13800138000",
                              province="广东省", city="深圳市", detail="科技园路1号")
        self.assertEqual(r.masked()["phone"], "138****8000")


# ---------------------------------------------------------------------------
# 接口 + 真库
# ---------------------------------------------------------------------------
@unittest.skipUnless(_db_ok, "MySQL 不可用，跳过地址集成测试")
class AddressApiTest(unittest.TestCase):
    client = None
    _ctx = None
    _created_sku_ids: list[int] = []
    OTHER = 7002
    _buyer_seq = 7100

    def setUp(self) -> None:
        # 每个用例一个独立买家：地址簿是"按买家聚合"的数据，
        # 共用同一个 buyer 会让"第一条自动默认"这类断言受其它用例污染。
        type(self)._buyer_seq += 1
        self.BUYER = type(self)._buyer_seq

    @classmethod
    def setUpClass(cls) -> None:
        import os

        from fastapi.testclient import TestClient

        # test_api_contract 在导入时把 APP_REPO 设成 memory（进程级环境变量），
        # 会连带把这里也变成内存模式，而商家接口只支持 MySQL。进 lifespan 前改回来。
        os.environ["APP_REPO"] = "mysql"

        from app.main import app
        cls._ctx = TestClient(app)
        cls.client = cls._ctx.__enter__()

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._ctx is not None:
            cls._ctx.__exit__(None, None, None)

    # ---------------- 工具 ----------------
    def _h(self, buyer: int | None = None) -> dict:
        return {"X-Buyer-Id": str(buyer or self.BUYER)}

    def _addr(self, **over) -> dict:
        body = {
            "receiver_name": f"张三{uuid.uuid4().hex[:4]}",
            "phone": "13800138000",
            "province": "广东省",
            "city": "深圳市",
            "district": "南山区",
            "detail": "科技园路 1 号",
            "is_default": False,
        }
        body.update(over)
        return body

    def _create_address(self, **over) -> dict:
        r = self.client.post("/api/v1/addresses", json=self._addr(**over), headers=self._h())
        self.assertEqual(r.status_code, 201, r.text)
        d = r.json()["data"]
        _created_addresses.append(d["address_id"])
        return d

    def _seed_sku(self) -> int:
        """借商家接口造一个可售 SKU：地址测试不该依赖 seed 的库存余量。"""
        login = self.client.post("/api/v1/merchant/auth/login",
                                 json={"username": "m001", "password": "m001123"})
        self.assertEqual(login.status_code, 200, login.text)
        h = {"Authorization": f"Bearer {login.json()['data']['token']}"}
        p = self.client.post("/api/v1/merchant/products", headers=h, json={
            "title": f"T-地址测试-{uuid.uuid4().hex[:6]}",
            "category_id": 1,
            "status": 2,
            "skus": [{"spec_text": "默认", "price": 5000, "stock": 20}],
        })
        self.assertEqual(p.status_code, 201, p.text)
        sku_id = p.json()["data"]["skus"][0]["sku_id"]
        self._created_sku_ids.append(sku_id)
        return sku_id

    def _order(self, *, address_id: int | None = None,
               address: dict | None = None, buyer: int | None = None) -> dict:
        body: dict = {"items": [{"sku_id": self._seed_sku(), "qty": 1}],
                      "client_token": f"ad-{uuid.uuid4().hex[:10]}"}
        if address_id is not None:
            body["address_id"] = address_id
        if address is not None:
            body["address"] = address
        r = self.client.post("/api/v1/orders", json=body, headers=self._h(buyer))
        self.assertEqual(r.status_code, 201, r.text)
        d = r.json()["data"]
        _created_orders.append(d["order_no"])
        return d

    # ---------------- 地址簿 ----------------
    def test_create_list_and_first_is_default(self) -> None:
        a1 = self._create_address()
        self.assertTrue(a1["is_default"], "第一条地址应自动成为默认地址")
        self.assertEqual(a1["full_address"], "广东省深圳市南山区科技园路 1 号")

        a2 = self._create_address(is_default=True)
        self.assertTrue(a2["is_default"])

        rows = self.client.get("/api/v1/addresses", headers=self._h()).json()["data"]
        defaults = [x for x in rows if x["is_default"]]
        self.assertEqual(len(defaults), 1, "默认地址必须唯一")
        self.assertEqual(defaults[0]["address_id"], a2["address_id"], "最新设为默认的应胜出")
        self.assertEqual(rows[0]["address_id"], a2["address_id"], "默认地址排在最前")

    def test_other_buyer_cannot_read_or_delete(self) -> None:
        mine = self._create_address()
        other_rows = self.client.get("/api/v1/addresses",
                                     headers=self._h(self.OTHER)).json()["data"]
        self.assertNotIn(mine["address_id"], [x["address_id"] for x in other_rows])

        r = self.client.delete(f"/api/v1/addresses/{mine['address_id']}",
                               headers=self._h(self.OTHER))
        self.assertEqual(r.status_code, 404, "删别人的地址必须 404，不能暴露存在性")

    def test_delete_is_soft_and_second_delete_404(self) -> None:
        a = self._create_address()
        r = self.client.delete(f"/api/v1/addresses/{a['address_id']}", headers=self._h())
        self.assertEqual(r.status_code, 200, r.text)
        rows = self.client.get("/api/v1/addresses", headers=self._h()).json()["data"]
        self.assertNotIn(a["address_id"], [x["address_id"] for x in rows])

        r = self.client.delete(f"/api/v1/addresses/{a['address_id']}", headers=self._h())
        self.assertEqual(r.status_code, 404)

        # 软删：物理行还在，便于审计
        with _engine.connect() as c:
            row = c.execute(text("SELECT deleted FROM buyer_address WHERE id = :i"),
                            {"i": a["address_id"]}).first()
        self.assertIsNotNone(row)
        self.assertEqual(row[0], 1)

    def test_addresses_require_buyer_identity(self) -> None:
        r = self.client.get("/api/v1/addresses")
        self.assertEqual(r.status_code, 401, r.text)
        self.assertEqual(r.json()["code"], 40101)

    def test_update_address_and_keep_default(self) -> None:
        a = self._create_address(receiver_name="旧名字")
        self.assertTrue(a["is_default"])

        # 不传 is_default：默认属性不能被"只改门牌号"抹掉
        body = self._addr(receiver_name="新名字", detail="科技园路 99 号")
        body.pop("is_default")
        r = self.client.put(f"/api/v1/addresses/{a['address_id']}", headers=self._h(),
                            json=body)
        self.assertEqual(r.status_code, 200, r.text)
        d = r.json()["data"]
        self.assertEqual(d["receiver_name"], "新名字")
        self.assertEqual(d["detail"], "科技园路 99 号")
        self.assertTrue(d["is_default"], "未显式改默认时，原默认状态必须保留")

        # 显式 false：允许取消默认（此时买家可能一条默认都没有，属于正常）
        r = self.client.put(f"/api/v1/addresses/{a['address_id']}", headers=self._h(),
                            json=self._addr(receiver_name="新名字", is_default=False))
        self.assertEqual(r.status_code, 200, r.text)
        self.assertFalse(r.json()["data"]["is_default"])

    def test_update_switches_default_exclusively(self) -> None:
        a1 = self._create_address(receiver_name="甲")
        a2 = self._create_address(receiver_name="乙")
        r = self.client.put(f"/api/v1/addresses/{a1['address_id']}", headers=self._h(),
                            json=self._addr(receiver_name="甲", is_default=True))
        self.assertEqual(r.status_code, 200, r.text)
        rows = self.client.get("/api/v1/addresses", headers=self._h()).json()["data"]
        defaults = [x["address_id"] for x in rows if x["is_default"]]
        self.assertEqual(defaults, [a1["address_id"]], "设默认后必须独占，乙要被降级")
        self.assertIn(a2["address_id"], [x["address_id"] for x in rows])

    def test_update_other_buyers_address_404(self) -> None:
        a = self._create_address()
        r = self.client.put(f"/api/v1/addresses/{a['address_id']}",
                            headers=self._h(self.OTHER),
                            json=self._addr(receiver_name="越权改名"))
        self.assertEqual(r.status_code, 404, r.text)

        # 确认没有被改掉
        rows = self.client.get("/api/v1/addresses", headers=self._h()).json()["data"]
        self.assertNotEqual([x["receiver_name"] for x in rows if x["address_id"] == a["address_id"]],
                            ["越权改名"])

    def test_update_address_does_not_touch_existing_order(self) -> None:
        a = self._create_address(receiver_name="下单时甲")
        order = self._order(address_id=a["address_id"])
        r = self.client.put(f"/api/v1/addresses/{a['address_id']}", headers=self._h(),
                            json=self._addr(receiver_name="改成乙"))
        self.assertEqual(r.status_code, 200, r.text)
        r = self.client.get(f"/api/v1/orders/{order['order_no']}", headers=self._h())
        self.assertEqual(r.json()["data"]["receiver"]["receiver_name"], "下单时甲")

    # ---------------- 下单快照 ----------------
    def test_order_uses_snapshot_not_address_book(self) -> None:
        """最核心的一条：改地址簿、删地址簿，历史订单收件人不变。"""
        a = self._create_address(receiver_name="快照甲", phone="13800138000")
        order = self._order(address_id=a["address_id"])
        self.assertEqual(order["receiver"]["receiver_name"], "快照甲")

        # 1) 直接改库（当前没有"改地址"接口，等价于用户在别的端改了地址）
        with _engine.begin() as c:
            c.execute(text("UPDATE buyer_address SET receiver_name = '改后的甲',"
                           " phone = '13900139000', detail = '换了个地方 2 号'"
                           " WHERE id = :i"), {"i": a["address_id"]})

        r = self.client.get(f"/api/v1/orders/{order['order_no']}", headers=self._h())
        self.assertEqual(r.status_code, 200, r.text)
        rcv = r.json()["data"]["receiver"]
        self.assertEqual(rcv["receiver_name"], "快照甲")
        self.assertEqual(rcv["phone"], "13800138000")
        self.assertEqual(rcv["detail"], "科技园路 1 号")

        # 2) 删掉地址簿，订单快照仍然可读
        self.client.delete(f"/api/v1/addresses/{a['address_id']}", headers=self._h())
        r = self.client.get(f"/api/v1/orders/{order['order_no']}", headers=self._h())
        self.assertEqual(r.json()["data"]["receiver"]["receiver_name"], "快照甲")

    def test_order_with_inline_address(self) -> None:
        order = self._order(address={
            "receiver_name": "临时乙", "phone": "13700137000",
            "province": "浙江省", "city": "杭州市", "district": "西湖区",
            "detail": "文一路 9 号",
        })
        self.assertEqual(order["receiver"]["receiver_name"], "临时乙")
        self.assertEqual(order["receiver"]["full_address"], "浙江省杭州市西湖区文一路 9 号")

    def test_order_without_address_rejected(self) -> None:
        r = self.client.post("/api/v1/orders", headers=self._h(),
                             json={"items": [{"sku_id": self._seed_sku(), "qty": 1}],
                                   "client_token": f"ad-{uuid.uuid4().hex[:10]}"})
        self.assertEqual(r.status_code, 400, r.text)
        self.assertIn("收货地址", r.json()["msg"])

    def test_order_with_other_buyers_address_404(self) -> None:
        a = self._create_address()                       # 属于 BUYER
        r = self.client.post("/api/v1/orders", headers=self._h(self.OTHER),
                             json={"items": [{"sku_id": self._seed_sku(), "qty": 1}],
                                   "address_id": a["address_id"],
                                   "client_token": f"ad-{uuid.uuid4().hex[:10]}"})
        self.assertEqual(r.status_code, 404, r.text)

    def test_order_with_invalid_address_400(self) -> None:
        r = self.client.post("/api/v1/orders", headers=self._h(), json={
            "items": [{"sku_id": self._seed_sku(), "qty": 1}],
            "address": {"receiver_name": "张三", "phone": "abc",
                        "province": "广东省", "city": "深圳市", "detail": "科技园路1号"},
            "client_token": f"ad-{uuid.uuid4().hex[:10]}",
        })
        self.assertEqual(r.status_code, 400, r.text)

    def test_merchant_sees_receiver_for_shipping(self) -> None:
        """商家发货要看到收件人——这是加这个功能最直接的动机。"""
        order = self._order(address={
            "receiver_name": "发货丙", "phone": "13600136000",
            "province": "江苏省", "city": "南京市", "district": "鼓楼区",
            "detail": "中山路 3 号",
        })
        sub_no = order["sub_orders"][0]["sub_order_no"]
        r = self.client.post(f"/api/v1/orders/{order['order_no']}/pay-mock",
                             json={}, headers=self._h())
        self.assertEqual(r.status_code, 200, r.text)

        login = self.client.post("/api/v1/merchant/auth/login",
                                 json={"username": "m001", "password": "m001123"})
        h = {"Authorization": f"Bearer {login.json()['data']['token']}"}
        r = self.client.get(f"/api/v1/merchant/orders/{sub_no}", headers=h)
        self.assertEqual(r.status_code, 200, r.text)
        rcv = r.json()["data"]["receiver"]
        self.assertIsNotNone(rcv)
        self.assertEqual(rcv["receiver_name"], "发货丙")
        self.assertEqual(rcv["phone"], "13600136000")
        self.assertEqual(rcv["full_address"], "江苏省南京市鼓楼区中山路 3 号")


def tearDownModule() -> None:
    """只删自己造的记录，绝不范围删除。"""
    if not _db_ok or _engine is None:
        return
    with _engine.begin() as c:
        for order_no in _created_orders:
            for sql in ("DELETE FROM order_receiver WHERE parent_order_no = :n",
                        "DELETE FROM order_item WHERE parent_order_no = :n",
                        "DELETE FROM sub_order WHERE parent_order_no = :n",
                        "DELETE FROM parent_order WHERE order_no = :n"):
                c.execute(text(sql), {"n": order_no})
        for addr_id in _created_addresses:
            c.execute(text("DELETE FROM buyer_address WHERE id = :i"), {"i": addr_id})

        ids = tuple(set(AddressApiTest._created_sku_ids))
        if ids:
            for sql in ("DELETE FROM stock_log WHERE sku_id IN :ids",
                        "DELETE FROM sku_stock WHERE sku_id IN :ids",
                        "DELETE FROM sku WHERE id IN :ids"):
                c.execute(text(sql).bindparams(bindparam("ids", expanding=True)),
                          {"ids": ids})
    _engine.dispose()


if __name__ == "__main__":
    unittest.main()
