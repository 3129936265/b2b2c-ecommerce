# -*- coding: utf-8 -*-
"""HTTP 契约测试：不依赖数据库，验证接口行为（状态码/错误码/金额）。

用 TestClient + 内存仓储跑，和 MySQL 版共用同一套路由与异常映射，
所以这里通过，就说明换仓储不会改变对外契约。
"""
from __future__ import annotations

import os
import unittest

# 必须在 import app.main 之前设置：lifespan 里会读它决定用哪个仓储
os.environ["APP_REPO"] = "memory"

from fastapi.testclient import TestClient          # noqa: E402

from app.main import app                           # noqa: E402
from app.repository.base import SkuSnapshot        # noqa: E402

# 下单必须带收货地址（address_id 或 address 二选一），这里统一用临时地址
ADDR = {
    "receiver_name": "张三",
    "phone": "13800138000",
    "province": "广东省",
    "city": "深圳市",
    "district": "南山区",
    "detail": "科技园路 1 号",
}


def _seed_memory(repo) -> None:
    for sku_id, spu_id, mid, no, title, price, stock in [
        (1, 11, 101, "SKU1", "纯棉T恤", 9900, 50),
        (2, 12, 101, "SKU2", "运动袜", 1900, 200),
        (3, 21, 102, "SKU3", "陶瓷马克杯", 3900, 30),
        (4, 22, 102, "SKU4", "玻璃杯", 2500, 2),
    ]:
        repo.add_sku(SkuSnapshot(
            sku_id=sku_id, spu_id=spu_id, merchant_id=mid, sku_no=no, title=title,
            spec_text="", image="", price=price, status=1, stock_total=stock,
        ))


class ApiContractTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._ctx = TestClient(app)
        cls.client = cls._ctx.__enter__()          # 触发 lifespan

    @classmethod
    def tearDownClass(cls) -> None:
        cls._ctx.__exit__(None, None, None)

    def setUp(self) -> None:
        # 每个用例一份干净的仓储：测试之间不能互相污染库存和订单
        from app.repository.memory import MemoryRepository
        repo = MemoryRepository()
        _seed_memory(repo)
        app.state.repo = repo

    def _buyer(self, bid: int = 1001) -> dict:
        return {"X-Buyer-Id": str(bid)}

    # ---------------- 基础 ----------------
    def test_health(self) -> None:
        r = self.client.get("/api/v1/health")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["code"], 0)
        self.assertEqual(body["data"]["status"], "up")
        self.assertTrue(body["request_id"].startswith("req_"))

    def test_list_and_get_stock(self) -> None:
        r = self.client.get("/api/v1/skus")
        self.assertEqual(len(r.json()["data"]), 4)
        r = self.client.get("/api/v1/skus/1/stock")
        d = r.json()["data"]
        self.assertEqual((d["total"], d["locked"], d["available"]), (50, 0, 50))
        self.assertEqual(self.client.get("/api/v1/skus/999/stock").status_code, 404)

    # ---------------- 下单 ----------------
    def test_create_order_two_merchants_amounts(self) -> None:
        r = self.client.post("/api/v1/orders", headers=self._buyer(),
                             json={"address": ADDR, "items": [{"sku_id": 1, "qty": 2},
                                             {"sku_id": 3, "qty": 1}],
                                   "platform_discount": 500,
                                   "shop_discounts": {"102": 300},
                                   "client_token": "c-1"})
        self.assertEqual(r.status_code, 201)
        d = r.json()["data"]
        self.assertEqual(d["goods_amount"], 23700)
        self.assertEqual(d["discount_amount"], 800)
        self.assertEqual(d["pay_amount"], 22900)
        self.assertEqual(len(d["sub_orders"]), 2)
        # 子单优惠合计必须严格等于总优惠
        self.assertEqual(sum(s["discount_amount"] for s in d["sub_orders"]), 800)
        # 子单应付合计必须等于父单应付
        self.assertEqual(sum(s["pay_amount"] for s in d["sub_orders"]), 22900)
        # 行金额 = 单价×数量 - 分摊优惠
        for s in d["sub_orders"]:
            for it in s["items"]:
                self.assertEqual(it["amount"], it["unit_price"] * it["qty"] - it["discount"])

    def test_idempotent_replay_returns_same_order_200(self) -> None:
        payload = {"address": ADDR, "items": [{"sku_id": 2, "qty": 1}], "client_token": "c-idem"}
        first = self.client.post("/api/v1/orders", headers=self._buyer(2001), json=payload)
        self.assertEqual(first.status_code, 201)
        before = self.client.get("/api/v1/skus/2/stock").json()["data"]["locked"]

        second = self.client.post("/api/v1/orders", headers=self._buyer(2001), json=payload)
        self.assertEqual(second.status_code, 200)          # 命中幂等 → 200
        self.assertEqual(second.json()["data"]["order_no"],
                         first.json()["data"]["order_no"])
        self.assertTrue(second.json()["data"]["idempotent_hit"])

        after = self.client.get("/api/v1/skus/2/stock").json()["data"]["locked"]
        self.assertEqual(before, after, "重放不能重复扣库存")

    def test_stock_shortage_returns_40009(self) -> None:
        r = self.client.post("/api/v1/orders", headers=self._buyer(3001),
                             json={"address": ADDR, "items": [{"sku_id": 4, "qty": 5}],
                                   "client_token": "c-short"})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()["code"], 40009)
        # 失败的请求不能留下任何锁定
        d = self.client.get("/api/v1/skus/4/stock").json()["data"]
        self.assertEqual(d["locked"], 0)

    def test_partial_failure_rolls_back_locked_stock(self) -> None:
        """多 SKU 下单：后一个 SKU 库存不足，前面锁的必须回滚。"""
        before = self.client.get("/api/v1/skus/1/stock").json()["data"]["locked"]
        r = self.client.post("/api/v1/orders", headers=self._buyer(4001),
                             json={"address": ADDR, "items": [{"sku_id": 1, "qty": 3},
                                             {"sku_id": 4, "qty": 99}],
                                   "client_token": "c-rollback"})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()["code"], 40009)
        after = self.client.get("/api/v1/skus/1/stock").json()["data"]["locked"]
        self.assertEqual(before, after, "失败请求锁定的库存必须回滚")

    # ---------------- 状态与权限 ----------------
    def test_cancel_twice_conflict_409(self) -> None:
        r = self.client.post("/api/v1/orders", headers=self._buyer(5001),
                             json={"address": ADDR, "items": [{"sku_id": 1, "qty": 1}],
                                   "client_token": "c-cancel"})
        order_no = r.json()["data"]["order_no"]
        self.assertEqual(self.client.post(f"/api/v1/orders/{order_no}/cancel",
                                          headers=self._buyer(5001)).status_code, 200)
        second = self.client.post(f"/api/v1/orders/{order_no}/cancel",
                                  headers=self._buyer(5001))
        self.assertEqual(second.status_code, 409)
        self.assertEqual(second.json()["code"], 40901)
        d = self.client.get("/api/v1/skus/1/stock").json()["data"]
        self.assertEqual(d["locked"], 0)

    def test_other_buyer_cannot_read_order(self) -> None:
        r = self.client.post("/api/v1/orders", headers=self._buyer(6001),
                             json={"address": ADDR, "items": [{"sku_id": 2, "qty": 1}],
                                   "client_token": "c-priv"})
        order_no = r.json()["data"]["order_no"]
        self.assertEqual(self.client.get(f"/api/v1/orders/{order_no}",
                                         headers=self._buyer(6002)).status_code, 404)

    # ---------------- 参数校验 ----------------
    def test_missing_buyer_identity(self) -> None:
        """没带 token 也没带 X-Buyer-Id：401 未认证。

        这里以前是 400（"缺少请求头"），但缺凭证是身份问题不是参数问题，
        而且前端要能靠 401 触发"去登录"，400 会被当成表单校验错误。
        """
        r = self.client.post("/api/v1/orders",
                             json={"address": ADDR, "items": [{"sku_id": 1, "qty": 1}]})
        self.assertEqual(r.status_code, 401, r.text)
        self.assertEqual(r.json()["code"], 40101)
        self.assertIn("登录", r.json()["msg"])

    def test_invalid_qty_rejected(self) -> None:
        r = self.client.post("/api/v1/orders", headers=self._buyer(),
                             json={"address": ADDR, "items": [{"sku_id": 1, "qty": 0}]})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()["code"], 40001)
        self.assertIn("qty", r.json()["msg"])

    def test_unknown_sku_404(self) -> None:
        r = self.client.post("/api/v1/orders", headers=self._buyer(),
                             json={"address": ADDR, "items": [{"sku_id": 999, "qty": 1}],
                                   "client_token": "c-nosku"})
        self.assertEqual(r.status_code, 404)
        self.assertEqual(r.json()["code"], 40401)

    def test_duplicate_sku_line_rejected(self) -> None:
        r = self.client.post("/api/v1/orders", headers=self._buyer(),
                             json={"address": ADDR, "items": [{"sku_id": 1, "qty": 1},
                                             {"sku_id": 1, "qty": 2}],
                                   "client_token": "c-dupline"})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()["code"], 40001)

    def test_discount_exceeding_goods_rejected(self) -> None:
        r = self.client.post("/api/v1/orders", headers=self._buyer(),
                             json={"address": ADDR, "items": [{"sku_id": 2, "qty": 1}],
                                   "platform_discount": 999999,
                                   "client_token": "c-overdisc"})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()["code"], 40001)

    def test_outbox_has_events(self) -> None:
        # 每个用例都是新仓储，先下一单才有事件
        self.client.post("/api/v1/orders", headers=self._buyer(7001),
                         json={"address": ADDR, "items": [{"sku_id": 1, "qty": 1}],
                               "client_token": "c-outbox"})
        r = self.client.get("/api/v1/outbox")
        self.assertEqual(r.status_code, 200)
        types = {e["event_type"] for e in r.json()["data"]}
        self.assertIn("order.created", types)


if __name__ == "__main__":
    unittest.main()
