# -*- coding: utf-8 -*-
"""买家账号与身份解析。

守的是"身份到底由谁决定"这件事：

1. token 是唯一正式通道，身份只取自 token 的 sub —— 客户端塞什么头都改不了。
2. X-Buyer-Id 是开发兼容通道，可关；关掉之后只带头的请求必须 401。
3. 商家/平台的 token 不能当买家凭证（跨角色提权）。
4. 登录失败对"手机号不存在"和"密码错"给同一个错误，不给撞库者字典。
5. 注册冲突由数据库唯一键兜底，不能变成 500。

依赖 MySQL（不可用时整组 skip），测试自建账号、结束按记录的手机号清理。
"""
from __future__ import annotations

import unittest
import uuid
from datetime import datetime

from sqlalchemy import bindparam, text

from app.core.config import settings
from app.core.security import issue_token
from app.repository.mysql import build_engine

_engine = None
_db_ok = False
_created: list[str] = []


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
    if not _db_ok or _engine is None:
        return
    if _created:
        with _engine.begin() as c:
            c.execute(text("DELETE FROM users WHERE user_type = 1 AND username IN :us")
                      .bindparams(bindparam("us", expanding=True)), {"us": _created})
    _engine.dispose()


def _phone() -> str:
    """11 位、以 1 开头，尾号随机避免与历史数据撞。"""
    return "13900" + uuid.uuid4().int.__str__()[-6:]


@unittest.skipUnless(_db_ok, "MySQL 不可用，跳过买家账号集成测试")
class BuyerAuthTest(unittest.TestCase):
    client = None
    _ctx = None

    @classmethod
    def setUpClass(cls) -> None:
        from fastapi.testclient import TestClient

        import os
        os.environ["APP_REPO"] = "mysql"
        from app.main import app
        cls._ctx = TestClient(app)
        cls.client = cls._ctx.__enter__()

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._ctx is not None:
            cls._ctx.__exit__(None, None, None)

    # ---------------- 工具 ----------------
    def _register(self, password: str = "buy123456", nickname: str = "测试买家") -> dict:
        phone = _phone()
        r = self.client.post("/api/v1/shop/auth/register",
                             json={"phone": phone, "password": password,
                                   "nickname": nickname})
        self.assertEqual(r.status_code, 200, r.text)
        _created.append(phone)
        d = r.json()["data"]
        return {"phone": phone, "password": password,
                "token": d["token"], "user_id": d["user"]["user_id"],
                "h": {"Authorization": f"Bearer {d['token']}"}}

    # ---------------- 注册 ----------------
    def test_register_returns_usable_token(self) -> None:
        u = self._register(nickname="小王")
        r = self.client.get("/api/v1/shop/auth/me", headers=u["h"])
        self.assertEqual(r.status_code, 200, r.text)
        d = r.json()["data"]
        self.assertEqual(d["user_id"], u["user_id"])
        self.assertEqual(d["username"], u["phone"])
        self.assertEqual(d["nickname"], "小王")
        self.assertNotIn("password", str(d), "响应里不能出现任何密码字段")

    def test_duplicate_phone_conflicts(self) -> None:
        u = self._register()
        r = self.client.post("/api/v1/shop/auth/register",
                             json={"phone": u["phone"], "password": "buy123456"})
        self.assertEqual(r.status_code, 409, r.text)
        self.assertEqual(r.json()["code"], 40901)
        self.assertIn("已注册", r.json()["msg"])

    def test_bad_phone_and_short_password_rejected(self) -> None:
        for phone, pwd, why in (("1390000", "buy123456", "位数不对"),
                                ("23900000001", "buy123456", "不是 1 开头"),
                                ("13900000001", "12345", "密码太短")):
            with self.subTest(why=why):
                r = self.client.post("/api/v1/shop/auth/register",
                                     json={"phone": phone, "password": pwd})
                self.assertEqual(r.status_code, 400, r.text)
                self.assertEqual(r.json()["code"], 40001)

    # ---------------- 登录 ----------------
    def test_login_ok_and_wrong_password_same_message(self) -> None:
        u = self._register()
        r = self.client.post("/api/v1/shop/auth/login",
                             json={"username": u["phone"], "password": u["password"]})
        self.assertEqual(r.status_code, 200, r.text)
        token = r.json()["data"]["token"]
        self.assertTrue(token)

        bad = self.client.post("/api/v1/shop/auth/login",
                               json={"username": u["phone"], "password": "wrong-pass"})
        missing = self.client.post("/api/v1/shop/auth/login",
                                   json={"username": _phone(), "password": "whatever"})
        self.assertEqual(bad.status_code, 403)
        self.assertEqual(missing.status_code, 403)
        self.assertEqual(bad.json()["msg"], missing.json()["msg"],
                         "密码错与账号不存在必须同一个提示，否则等于用户名字典")

    # ---------------- 身份来源 ----------------
    def test_token_overrides_header(self) -> None:
        """同时带 token 和别人的 ID 头：必须按 token 走。

        如果头能顶掉 token，那"登录"就形同虚设——攻击者多带一个头就行。
        """
        a = self._register(nickname="甲")
        b = self._register(nickname="乙")
        r = self.client.get("/api/v1/shop/auth/me",
                            headers={**a["h"], "X-Buyer-Id": str(b["user_id"])})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["data"]["user_id"], a["user_id"],
                         "身份必须取自 token，不能被 X-Buyer-Id 覆盖")

    def test_header_channel_can_be_closed(self) -> None:
        u = self._register()
        saved = settings.allow_header_buyer_id
        settings.allow_header_buyer_id = False
        try:
            r = self.client.get("/api/v1/shop/auth/me",
                                headers={"X-Buyer-Id": str(u["user_id"])})
            self.assertEqual(r.status_code, 401, r.text)
            self.assertEqual(r.json()["code"], 40101)
            # 同一个请求换成 token 依然可用：关的是头，不是买家身份
            ok = self.client.get("/api/v1/shop/auth/me", headers=u["h"])
            self.assertEqual(ok.status_code, 200, ok.text)
        finally:
            settings.allow_header_buyer_id = saved

    def test_missing_identity_is_401(self) -> None:
        r = self.client.get("/api/v1/cart")
        self.assertEqual(r.status_code, 401, r.text)
        self.assertEqual(r.json()["code"], 40101)
        self.assertIn("登录", r.json()["msg"])

    def test_merchant_token_rejected_as_buyer(self) -> None:
        """商家 token 的 sub 是商家账号 id，若被当买家就有跨角色读数据的风险。"""
        r = self.client.post("/api/v1/merchant/auth/login",
                             json={"username": "m001", "password": "m001123"})
        if r.status_code != 200:
            self.skipTest("缺少种子商家账号 m001（先跑 scripts.seed）")
        h = {"Authorization": f"Bearer {r.json()['data']['token']}"}
        me = self.client.get("/api/v1/shop/auth/me", headers=h)
        self.assertEqual(me.status_code, 403, me.text)
        self.assertIn("不是买家账号", me.json()["msg"])

    def test_bad_and_expired_tokens(self) -> None:
        u = self._register()
        cases = {
            "乱码": {"Authorization": "Bearer not-a-jwt"},
            "过期": {"Authorization": "Bearer " + issue_token(
                user_id=u["user_id"], user_type=1, ttl_minutes=-1)},
            "格式不对": {"Authorization": u["token"]},
        }
        for why, h in cases.items():
            with self.subTest(why=why):
                r = self.client.get("/api/v1/shop/auth/me", headers=h)
                self.assertEqual(r.status_code, 401, f"{why}: {r.text}")

    def test_token_of_deleted_user_is_404(self) -> None:
        """token 有效但账号已被删：不能当成 200 返回半条数据。"""
        u = self._register()
        with _engine.begin() as c:
            c.execute(text("DELETE FROM users WHERE id = :i"), {"i": u["user_id"]})
        r = self.client.get("/api/v1/shop/auth/me", headers=u["h"])
        self.assertEqual(r.status_code, 404, r.text)
        self.assertEqual(r.json()["code"], 40401)


if __name__ == "__main__":
    unittest.main()
