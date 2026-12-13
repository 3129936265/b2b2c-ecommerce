# -*- coding: utf-8 -*-
"""配置：环境变量优先，其次 .env，最后默认值（本地开发开箱即用）。"""
from __future__ import annotations

from pydantic_settings import BaseSettings, SettingsConfigDict

__all__ = ["settings", "Settings"]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    app_name: str = "B2B2C 电商平台"
    env: str = "dev"
    debug: bool = True

    # ---- MySQL ----
    # 用同步驱动 PyMySQL：服务层是同步代码，FastAPI 的 def 路由会自动放进线程池，
    # 这样不会出现 async 里混跑同步 DB 的坑，事务语义也更直观。
    mysql_host: str = "127.0.0.1"
    mysql_port: int = 3306
    mysql_user: str = "root"
    mysql_password: str = "123456"
    mysql_db: str = "ecommerce"
    db_pool_size: int = 20
    db_max_overflow: int = 10
    db_echo: bool = False

    # ---- Redis（P2 秒杀才真正需要，缺失不影响 P0/P1）----
    redis_host: str = "127.0.0.1"
    redis_port: int = 6379
    redis_db: int = 0

    # ---- 认证 ----
    # 生产必须用环境变量覆盖（JWT_SECRET），密钥泄漏等于所有商家后台被接管
    jwt_secret: str = "dev-only-change-me-in-production"
    jwt_expire_minutes: int = 720

    # ---- 业务 ----
    order_expire_minutes: int = 15
    # 模拟支付开关：项目未接真实支付通道，商家端的接单/发货需要"已支付"前置状态。
    # 生产部署必须设为 false，否则任何人可以白拿商品。
    allow_mock_pay: bool = True

    @property
    def dsn(self) -> str:
        return (
            f"mysql+pymysql://{self.mysql_user}:{self.mysql_password}"
            f"@{self.mysql_host}:{self.mysql_port}/{self.mysql_db}?charset=utf8mb4"
        )

    @property
    def safe_dsn(self) -> str:
        """打日志用，隐藏密码。"""
        return (
            f"mysql+pymysql://{self.mysql_user}:***"
            f"@{self.mysql_host}:{self.mysql_port}/{self.mysql_db}"
        )


settings = Settings()
