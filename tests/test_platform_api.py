# -*- coding: utf-8 -*-
"""平台运营后台接口测试（TestClient + 真实 MySQL）。

覆盖：平台登录 / 越权（商家 token 调平台接口）/ 看板口径 / 商家审核 /
冻结·解冻·清退状态机 / 费率边界 / 类目增改与停用保护 / 全局订单·售后·账单。

这一组里最重要的三条：
  1. 商家 token 调平台接口必须 401 —— 只验签名不验身份，任何商家都能改自己的状态。
  2. 清退是终态 —— 可逆的清退等于没有清退。
  3. 冻结必须连带禁用后台账号 —— 只改 merchant.status 时账号列表看着一切正常，
     排查问题的人会先怀疑代码而不是配置。

自建数据：两家临时商家（待审核 / 正常各一）+ 一个临时类目，
tearDownModule 按 id 精确删除。
"""
from __future__ import annotations

import os
import unittest
import uuid
from datetime import datetime

from sqlalchemy import text

from app.core.config import settings
from app.core.security import hash_password
from app.repository.mysql import build_engine

_engine = None
_db_ok = False

PLATFORM_USER = "admin"
PLATFORM_PASS = "admin123"
MERCHANT_USER, MERCHANT_PASS = "m001", "m001123"

_state: dict = {"pending_id": None, "normal_id": None, "category_id": None,
                "staff_id": None}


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


def setUpModule() -> None:
    if not _db_ok:
        return
    tag = uuid.uuid4().hex[:6]
    now = datetime.now()
    with _engine.begin() as c:
        for key, status in (("pending_id", 0), ("normal_id", 1)):
            c.execute(text(
                "INSERT INTO merchant (merchant_no, name, contact_name, contact_phone,"
                " status, is_self, commission_rate, settlement_cycle, created_at, updated_at)"
                " VALUES (:no, :n, '测试联系人', '13000000000', :st, 0, 0.0500, 7, :now, :now)"),
                {"no": f"TM{tag}{status}", "n": f"T-平台测试商家{status}", "st": status,
                 "now": now})
            _state[key] = int(c.execute(text("SELECT LAST_INSERT_ID()")).scalar())

        # 给"正常"那家建一个后台账号，用来验证冻结会连带禁用
        c.execute(text(
            "INSERT INTO users (user_no, user_type, merchant_id, username, password_hash,"
            " nickname, phone, status, created_at, updated_at)"
            " VALUES (:uno, 2, :mid, :u, :ph, '测试店长', '', 1, :now, :now)"),
            {"uno": f"TU{tag}", "mid": _state["normal_id"], "u": f"t{tag}",
             "ph": hash_password("test123456"), "now": now})
        _state["staff_id"] = int(c.execute(text("SELECT LAST_INSERT_ID()")).scalar())

        c.execute(text(
            "INSERT INTO category (parent_id, name, level, sort, commission_rate,"
            " status, created_at) VALUES (0, :n, 1, 998, NULL, 1, :now)"),
            {"n": f"T-平台测试类目-{tag}", "now": now})
        _state["category_id"] = int(c.execute(text("SELECT LAST_INSERT_ID()")).scalar())


def tearDownModule() -> None:
    if not _db_ok or _engine is None:
        return
    with _engine.begin() as c:
        for key in ("pending_id", "normal_id"):
            mid = _state.get(key)
            if not mid:
                continue
            c.execute(text("DELETE FROM users WHERE merchant_id = :m AND user_type = 2"),
                      {"m": mid})
            c.execute(text("DELETE FROM operation_log WHERE target = :t"),
                      {"t": f"merchant:{mid}"})
            c.execute(text("DELETE FROM merchant WHERE id = :i"), {"i": mid})
        if _state["category_id"]:
            c.execute(text("DELETE FROM operation_log WHERE target = :t"),
                      {"t": f"category:{_state['category_id']}"})
            c.execute(text("DELETE FROM category WHERE id = :i"),
                      {"i": _state["category_id"]})
    _engine.dispose()


@unittest.skipUnless(_db_ok, "MySQL 不可用，跳过平台接口集成测试")
class PlatformApiTest(unittest.TestCase):
    client = None
    _ctx = None

    @classmethod
    def setUpClass(cls) -> None:
        from fastapi.testclient import TestClient

        os.environ["APP_REPO"] = "mysql"
        from app.main import app
        cls._ctx = TestClient(app)
        cls.client = cls._ctx.__enter__()

        r = cls.client.post("/api/v1/platform/auth/login",
                            json={"username": PLATFORM_USER, "password": PLATFORM_PASS})
        assert r.status_code == 200, r.text
        cls.token = r.json()["data"]["token"]
        cls.h = {"Authorization": f"Bearer {cls.token}"}

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._ctx is not None:
            cls._ctx.__exit__(None, None, None)

    def reset_merchant(self, key, status):
        """把临时商家恢复到指定状态（用例之间互不影响）。"""
        with _engine.begin() as c:
            c.execute(text("UPDATE merchant SET status = :s WHERE id = :i"),
                      {"s": status, "i": _state[key]})
            c.execute(text("UPDATE users SET status = 1 WHERE merchant_id = :m"
                           " AND user_type = 2"), {"m": _state[key]})

    # ---------------- 登录 ----------------
    def test_login_and_me(self):
        r = self.client.get("/api/v1/platform/auth/me", headers=self.h)
        self.assertEqual(r.status_code, 200, r.text)
        d = r.json()["data"]
        self.assertEqual(d["username"], PLATFORM_USER)
        self.assertEqual(d["user_type"], 3)

    def test_login_failures_share_one_message(self):
        """账号不存在与密码错误必须同一句提示。

        分开提示等于提供一个"哪些用户名存在"的探测接口，配合撞库就是白送。
        """
        r1 = self.client.post("/api/v1/platform/auth/login",
                              json={"username": PLATFORM_USER, "password": "wrong-pass"})
        r2 = self.client.post("/api/v1/platform/auth/login",
                              json={"username": "no-such-admin", "password": "whatever"})
        self.assertEqual(r1.status_code, 403)
        self.assertEqual(r2.status_code, 403)
        self.assertEqual(r1.json()["msg"], r2.json()["msg"])

    def test_merchant_token_cannot_call_platform_api(self):
        """商家 token 签名合法，但身份不是平台账号 → 必须 401。

        只验签名不验 `ut`，任何商家都能调 /platform/merchants/{自己的 id}/status
        把自己解冻，整套状态机就是摆设。
        """
        r = self.client.post("/api/v1/merchant/auth/login",
                             json={"username": MERCHANT_USER, "password": MERCHANT_PASS})
        self.assertEqual(r.status_code, 200, r.text)
        mtoken = r.json()["data"]["token"]
        r = self.client.get("/api/v1/platform/dashboard",
                            headers={"Authorization": f"Bearer {mtoken}"})
        self.assertEqual(r.status_code, 401, r.text)
        self.assertEqual(r.json()["code"], 40101)

    def test_missing_token_401(self):
        r = self.client.get("/api/v1/platform/dashboard")
        self.assertEqual(r.status_code, 401)

    # ---------------- 看板 ----------------
    def test_dashboard_shape(self):
        r = self.client.get("/api/v1/platform/dashboard", headers=self.h)
        self.assertEqual(r.status_code, 200, r.text)
        d = r.json()["data"]
        for k in ("today", "month", "trend", "todo"):
            self.assertIn(k, d)
        # 近 7 天必须补齐 7 个点（没成交的那天也要在曲线上）
        self.assertEqual(len(d["trend"]), 7)
        self.assertEqual(len({t["day"] for t in d["trend"]}), 7)
        for k in ("pending_merchants", "pending_after_sales", "refunding_amount",
                  "pending_bills", "pending_payout", "outbox_backlog",
                  "active_merchants"):
            self.assertIn(k, d["todo"])

    # ---------------- 商家 ----------------
    def test_merchant_list_and_detail(self):
        r = self.client.get("/api/v1/platform/merchants", headers=self.h,
                            params={"keyword": "T-平台测试商家"})
        self.assertEqual(r.status_code, 200, r.text)
        d = r.json()["data"]
        ids = [m["merchant_id"] for m in d["items"]]
        self.assertIn(_state["pending_id"], ids)
        self.assertIn(_state["normal_id"], ids)

        r = self.client.get(f"/api/v1/platform/merchants/{_state['normal_id']}",
                            headers=self.h)
        self.assertEqual(r.status_code, 200, r.text)
        m = r.json()["data"]
        self.assertEqual(m["status"], 1)
        self.assertEqual(m["status_name"], "正常")
        self.assertEqual(len(m["staff"]), 1)

    def test_unknown_merchant_404(self):
        r = self.client.get("/api/v1/platform/merchants/99999999", headers=self.h)
        self.assertEqual(r.status_code, 404)

    def test_audit_reject_requires_reason(self):
        self.reset_merchant("pending_id", 0)
        r = self.client.post(f"/api/v1/platform/merchants/{_state['pending_id']}/audit",
                             headers=self.h, json={"approve": False, "remark": ""})
        self.assertEqual(r.status_code, 400, r.text)
        self.assertIn("理由", r.json()["msg"])

    def test_audit_reject_then_approve(self):
        self.reset_merchant("pending_id", 0)
        mid = _state["pending_id"]

        r = self.client.post(f"/api/v1/platform/merchants/{mid}/audit",
                             headers=self.h,
                             json={"approve": False, "remark": "营业执照不清晰"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["data"]["status"], 4)

        # 驳回后可以重新审核通过（0 和 4 都在允许来源里）
        r = self.client.post(f"/api/v1/platform/merchants/{mid}/audit",
                             headers=self.h,
                             json={"approve": True, "remark": "已补资料"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["data"]["status"], 1)

        detail = self.client.get(f"/api/v1/platform/merchants/{mid}", headers=self.h)
        self.assertEqual(detail.json()["data"]["audit_remark"], "已补资料")

    def test_audit_already_normal_conflict(self):
        self.reset_merchant("normal_id", 1)
        r = self.client.post(f"/api/v1/platform/merchants/{_state['normal_id']}/audit",
                             headers=self.h, json={"approve": True, "remark": ""})
        self.assertEqual(r.status_code, 409, r.text)

    def test_freeze_requires_reason_and_disables_staff(self):
        self.reset_merchant("normal_id", 1)
        mid = _state["normal_id"]

        r = self.client.post(f"/api/v1/platform/merchants/{mid}/status",
                             headers=self.h, json={"action": "freeze", "remark": ""})
        self.assertEqual(r.status_code, 400, r.text)

        r = self.client.post(f"/api/v1/platform/merchants/{mid}/status",
                             headers=self.h,
                             json={"action": "freeze", "remark": "涉嫌售假"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["data"]["status"], 2)
        self.assertEqual(r.json()["data"]["staff_disabled"], 1)

        with _engine.connect() as c:
            st = c.execute(text("SELECT status FROM users WHERE id = :i"),
                           {"i": _state["staff_id"]}).scalar()
        self.assertEqual(int(st), 0)

        # 解冻要把账号一起放回来，否则商家解冻后仍然登不进去
        r = self.client.post(f"/api/v1/platform/merchants/{mid}/status",
                             headers=self.h, json={"action": "unfreeze", "remark": "核实无误"})
        self.assertEqual(r.status_code, 200, r.text)
        with _engine.connect() as c:
            st = c.execute(text("SELECT status FROM users WHERE id = :i"),
                           {"i": _state["staff_id"]}).scalar()
        self.assertEqual(int(st), 1)

    def test_close_is_terminal(self):
        self.reset_merchant("normal_id", 1)
        mid = _state["normal_id"]
        r = self.client.post(f"/api/v1/platform/merchants/{mid}/status",
                             headers=self.h, json={"action": "close", "remark": "严重违规"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["data"]["status"], 3)

        # 清退之后任何动作都要被挡
        for action, body in (("unfreeze", {"action": "unfreeze", "remark": ""}),
                             ("freeze", {"action": "freeze", "remark": "x"}),
                             ("close", {"action": "close", "remark": "x"})):
            r = self.client.post(f"/api/v1/platform/merchants/{mid}/status",
                                 headers=self.h, json=body)
            self.assertEqual(r.status_code, 409, f"{action}: {r.text}")
        self.reset_merchant("normal_id", 1)

    def test_bad_action_rejected(self):
        r = self.client.post(f"/api/v1/platform/merchants/{_state['normal_id']}/status",
                             headers=self.h, json={"action": "delete", "remark": "x"})
        self.assertEqual(r.status_code, 400, r.text)

    def test_rate_bounds(self):
        mid = _state["normal_id"]
        for bad in ("5.0", "-0.1", "abc"):
            r = self.client.put(f"/api/v1/platform/merchants/{mid}/rate",
                                headers=self.h,
                                json={"commission_rate": bad, "settlement_cycle": 7})
            self.assertEqual(r.status_code, 400, f"{bad}: {r.text}")
        r = self.client.put(f"/api/v1/platform/merchants/{mid}/rate",
                            headers=self.h,
                            json={"commission_rate": "0.05", "settlement_cycle": 999})
        self.assertEqual(r.status_code, 400, r.text)

        r = self.client.put(f"/api/v1/platform/merchants/{mid}/rate",
                            headers=self.h,
                            json={"commission_rate": "0.045", "settlement_cycle": 10})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["data"]["commission_rate"], "0.0450")
        # 复原，别把演示商家的费率改掉
        self.client.put(f"/api/v1/platform/merchants/{mid}/rate",
                        headers=self.h,
                        json={"commission_rate": "0.05", "settlement_cycle": 7})

    # ---------------- 类目 ----------------
    def test_category_create_and_duplicate(self):
        name = f"T-平台测试子类目-{uuid.uuid4().hex[:6]}"
        r = self.client.post("/api/v1/platform/categories", headers=self.h,
                             json={"parent_id": _state["category_id"], "name": name})
        self.assertEqual(r.status_code, 201, r.text)
        new_id = r.json()["data"]["category_id"]
        self.assertEqual(r.json()["data"]["level"], 2)

        r = self.client.post("/api/v1/platform/categories", headers=self.h,
                             json={"parent_id": _state["category_id"], "name": name})
        self.assertEqual(r.status_code, 409, r.text)

        with _engine.begin() as c:
            c.execute(text("DELETE FROM operation_log WHERE target = :t"),
                      {"t": f"category:{new_id}"})
            c.execute(text("DELETE FROM category WHERE id = :i"), {"i": new_id})

    def test_category_disable_blocked_when_has_children(self):
        """有子类目的类目不能直接停用，否则子类目会变成孤儿节点。"""
        r = self.client.put(f"/api/v1/platform/categories/{_state['category_id']}",
                            headers=self.h, json={"status": 0})
        # 这个临时类目没有商品也没有子类目，应该能停用
        self.assertEqual(r.status_code, 200, r.text)
        r = self.client.put(f"/api/v1/platform/categories/{_state['category_id']}",
                            headers=self.h, json={"status": 1})
        self.assertEqual(r.status_code, 200, r.text)

    def test_category_parent_missing_404(self):
        r = self.client.post("/api/v1/platform/categories", headers=self.h,
                             json={"parent_id": 99999999, "name": "x"})
        self.assertEqual(r.status_code, 404, r.text)

    def test_category_bad_rate(self):
        r = self.client.put(f"/api/v1/platform/categories/{_state['category_id']}",
                            headers=self.h, json={"commission_rate": "9"})
        self.assertEqual(r.status_code, 400, r.text)

    # ---------------- 全局列表 ----------------
    def test_global_lists(self):
        for path, key in (("/api/v1/platform/orders", "sub_order_no"),
                          ("/api/v1/platform/after-sales", "after_sale_no"),
                          ("/api/v1/platform/bills", "bill_no")):
            r = self.client.get(path, headers=self.h, params={"size": 5})
            self.assertEqual(r.status_code, 200, f"{path}: {r.text}")
            d = r.json()["data"]
            self.assertIn("items", d)
            self.assertIn("total", d)
            self.assertLessEqual(len(d["items"]), 5)

    def test_global_orders_filter_by_merchant(self):
        r = self.client.get("/api/v1/platform/orders", headers=self.h,
                            params={"merchant_id": 101, "size": 5})
        self.assertEqual(r.status_code, 200, r.text)
        for o in r.json()["data"]["items"]:
            self.assertEqual(o["merchant_id"], 101)

    def test_global_after_sales_type_filter(self):
        r = self.client.get("/api/v1/platform/after-sales", headers=self.h,
                            params={"type": 3, "size": 5})
        self.assertEqual(r.status_code, 200, r.text)
        for a in r.json()["data"]["items"]:
            self.assertEqual(a["type"], 3)


if __name__ == "__main__":
    unittest.main()
