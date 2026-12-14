# -*- coding: utf-8 -*-
"""生产配置准入校验的测试。

为什么值得单独测：这些默认值在仓库里是公开的，漏改不会报任何错——
只有"部署上去还能被白拿货"这一个现象。所以闸门本身必须是可验证的：
  - dev 原样放行（本地开箱即用的是硬要求，不能因为加了校验就起不来）
  - prod 下每一项违规都要被拦，且提示能照着改
  - 校验确实挂进了启动流程（不是写了个没人调的函数）
"""
from __future__ import annotations

import unittest

from app.core.config import (
    DEFAULT_JWT_SECRET,
    DEFAULT_MYSQL_PASSWORD,
    MIN_JWT_SECRET_LEN,
    PROD_ENVS,
    Settings,
)

OK_SECRET = "k" * 48
OK_DB_PASS = "prod-db-pass-2f9c"


def prod_settings(**kw) -> Settings:
    """一个"该通过"的生产配置，各用例只覆盖自己要破坏的那一项。"""
    base = dict(
        env="prod",
        jwt_secret=OK_SECRET,
        allow_mock_pay=False,
        mysql_password=OK_DB_PASS,
        allow_header_buyer_id=False,
    )
    base.update(kw)
    return Settings(**base)


class ProductionGateTest(unittest.TestCase):
    # ---------------- 不变的东西：dev 一律放行 ----------------
    def test_dev_with_all_defaults_passes(self) -> None:
        s = Settings(env="dev", jwt_secret=DEFAULT_JWT_SECRET,
                     allow_mock_pay=True, mysql_password=DEFAULT_MYSQL_PASSWORD,
                     allow_header_buyer_id=True)
        self.assertFalse(s.is_prod)
        self.assertEqual(s.production_problems(), [], "dev 不能有任何阻塞项")
        s.assert_production_safe()          # 不抛异常

    def test_unknown_env_is_not_prod(self) -> None:
        for env in ("dev", "test", "local", "staging", ""):
            with self.subTest(env=env):
                self.assertFalse(Settings(env=env).is_prod)

    # ---------------- 生产：每一项都要拦住 ----------------
    def test_prod_with_defaults_lists_every_problem(self) -> None:
        s = Settings(env="prod")
        problems = s.production_problems()
        text = " / ".join(problems)
        self.assertEqual(len(problems), 4, f"默认值下应有四项阻塞：{problems}")
        self.assertIn("JWT_SECRET", text)
        self.assertIn("ALLOW_MOCK_PAY", text)
        self.assertIn("MYSQL_PASSWORD", text)
        self.assertIn("ALLOW_HEADER_BUYER_ID", text)

    def test_prod_clean_config_passes(self) -> None:
        s = prod_settings()
        self.assertTrue(s.is_prod)
        self.assertEqual(s.production_problems(), [])
        s.assert_production_safe()

    def test_prod_rejects_short_secret(self) -> None:
        s = prod_settings(jwt_secret="short-secret")
        problems = s.production_problems()
        self.assertEqual(len(problems), 1, problems)
        self.assertIn(str(MIN_JWT_SECRET_LEN), problems[0])

    def test_prod_accepts_secret_at_min_length(self) -> None:
        s = prod_settings(jwt_secret="k" * MIN_JWT_SECRET_LEN)
        self.assertEqual(s.production_problems(), [],
                         "刚好达到下限应放行，否则下限就成了摆设")

    def test_prod_rejects_mock_pay(self) -> None:
        s = prod_settings(allow_mock_pay=True)
        problems = s.production_problems()
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("mock 支付", problems[0])
        self.assertIn("白拿商品", problems[0])

    def test_prod_rejects_default_db_password(self) -> None:
        s = prod_settings(mysql_password=DEFAULT_MYSQL_PASSWORD)
        problems = s.production_problems()
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("MYSQL_PASSWORD", problems[0])

    def test_prod_rejects_header_buyer_id(self) -> None:
        """明文头必须在生产关掉：它没有任何凭据校验，改个数字就是别人。"""
        s = prod_settings(allow_header_buyer_id=True)
        problems = s.production_problems()
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("X-Buyer-Id", problems[0])

    def test_all_prod_env_spellings(self) -> None:
        for env in sorted(PROD_ENVS):
            with self.subTest(env=env):
                self.assertTrue(Settings(env=env).is_prod,
                                f"{env} 应被当作生产，否则换个写法就绕过了")
        # 大小写与空白也不能成为绕过手段
        self.assertTrue(Settings(env=" PROD ").is_prod)

    # ---------------- 失败信息必须可执行 ----------------
    def test_error_message_is_actionable(self) -> None:
        s = Settings(env="prod", jwt_secret=DEFAULT_JWT_SECRET,
                     allow_mock_pay=True, mysql_password=DEFAULT_MYSQL_PASSWORD,
                     allow_header_buyer_id=True)
        with self.assertRaises(RuntimeError) as ctx:
            s.assert_production_safe()
        msg = str(ctx.exception)
        self.assertIn("拒绝启动", msg)
        self.assertIn("ENV=prod", msg)
        for kw in ("JWT_SECRET", "ALLOW_MOCK_PAY", "MYSQL_PASSWORD",
                   "ALLOW_HEADER_BUYER_ID"):
            self.assertIn(kw, msg, "逐项提示，不能只说'配置有问题'")
        self.assertIn("ENV 改回 dev", msg, "要告诉人本地怎么恢复")
        # 每一项都单独成行，避免挤成一段看不懂
        self.assertGreaterEqual(len([ln for ln in msg.splitlines() if ln.startswith("  ")]), 4)

    # ---------------- 真的挂进启动流程了吗 ----------------
    def test_startup_blocks_when_prod_misconfigured(self) -> None:
        """起一个 TestClient 就等于跑一次 lifespan：这里必须直接失败。

        校验放在建连接池之前，所以不需要 MySQL 可用——起不来是配置的锅，
        不会被'连不上数据库'这种无关错误掩盖。
        """
        from fastapi.testclient import TestClient

        from app.core.config import settings
        from app.main import app

        saved = (settings.env, settings.jwt_secret, settings.allow_mock_pay)
        settings.env, settings.jwt_secret, settings.allow_mock_pay = "prod", DEFAULT_JWT_SECRET, True
        try:
            with self.assertRaises(RuntimeError) as ctx:
                with TestClient(app):
                    pass
            self.assertIn("拒绝启动", str(ctx.exception))
        finally:
            settings.env, settings.jwt_secret, settings.allow_mock_pay = saved

    def test_startup_works_in_dev(self) -> None:
        """反向验证：dev 下同一段 lifespan 不能被闸门挡住。"""
        from fastapi.testclient import TestClient

        from app.core.config import settings
        from app.main import app

        self.assertFalse(settings.is_prod, "本机测试环境应为 dev")
        settings.assert_production_safe()      # 直接跑一遍，不触发建库
        with TestClient(app) as c:
            self.assertEqual(c.get("/api/v1/health").status_code, 200)


if __name__ == "__main__":
    unittest.main()
