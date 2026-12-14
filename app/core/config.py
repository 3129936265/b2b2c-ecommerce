# -*- coding: utf-8 -*-
"""配置：环境变量优先，其次 .env，最后默认值（本地开发开箱即用）。"""
from __future__ import annotations

from pydantic_settings import BaseSettings, SettingsConfigDict

__all__ = ["settings", "Settings", "DEFAULT_JWT_SECRET", "PROD_ENVS"]

# 这些 env 取值一律按生产处理（线上常见写法都收进来，避免只写 prod 才生效）
PROD_ENVS = frozenset({"prod", "production", "online", "prd"})

# 仓库里公开的默认值。它们必须在这里留一份常量用于比对：
# 判断"有没有改成生产值"只能靠和白名单里的默认值比较。
DEFAULT_JWT_SECRET = "dev-only-change-me-in-production"
DEFAULT_MYSQL_PASSWORD = "123456"
MIN_JWT_SECRET_LEN = 32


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
    jwt_secret: str = DEFAULT_JWT_SECRET
    jwt_expire_minutes: int = 720

    # ---- 业务 ----
    order_expire_minutes: int = 15
    # 模拟支付开关：项目未接真实支付通道，商家端的接单/发货需要"已支付"前置状态。
    # 生产部署必须设为 false，否则任何人可以白拿商品。
    allow_mock_pay: bool = True

    # 买家身份兼容通道：true 时仍接受明文 X-Buyer-Id 请求头，方便本地演示与老脚本。
    # 这个头没有任何凭据校验，改个数字就能看别人的订单和地址，所以生产必须关。
    allow_header_buyer_id: bool = True

    @property
    def is_prod(self) -> bool:
        return self.env.strip().lower() in PROD_ENVS

    def production_problems(self) -> list[str]:
        """生产准入检查，返回阻塞项；空列表表示可以启动。

        为什么做成代码而不是只写在 README：上面这些默认值在仓库里是公开的，
        部署时忘了覆盖**不会有任何报错**，等到有人用默认密钥签出管理员 token
        或者点一下 mock 支付白拿货时才发现，那时已经晚了。
        dev 环境一律放行，本地开箱即用这个体验不能被破坏。
        """
        if not self.is_prod:
            return []

        problems: list[str] = []
        if self.jwt_secret == DEFAULT_JWT_SECRET:
            problems.append(
                "JWT_SECRET 仍是仓库里的默认值（该值已随代码公开）："
                "任何人都能自行签发出商家/平台管理员 token"
            )
        elif len(self.jwt_secret) < MIN_JWT_SECRET_LEN:
            problems.append(
                f"JWT_SECRET 长度仅 {len(self.jwt_secret)} 位，"
                f"至少需要 {MIN_JWT_SECRET_LEN} 位随机字符"
            )
        if self.allow_mock_pay:
            problems.append(
                "ALLOW_MOCK_PAY 未关闭：任何人都能调用 mock 支付接口，"
                "把订单改成已支付并白拿商品"
            )
        if self.mysql_password == DEFAULT_MYSQL_PASSWORD:
            problems.append(
                "MYSQL_PASSWORD 仍是仓库里的默认值（随代码公开），"
                "数据库等于对外裸奔"
            )
        if self.allow_header_buyer_id:
            problems.append(
                "ALLOW_HEADER_BUYER_ID 未关闭：X-Buyer-Id 是个明文整数头，"
                "改个数字就能读写别人的地址、购物车、订单和售后"
            )
        return problems

    def assert_production_safe(self) -> None:
        """生产配置不合规就让启动失败。失败信息要能直接照着改。"""
        problems = self.production_problems()
        if not problems:
            return
        detail = "\n".join(f"  {i}) {p}" for i, p in enumerate(problems, 1))
        raise RuntimeError(
            f"生产环境（ENV={self.env}）配置未通过准入校验，服务拒绝启动：\n"
            f"{detail}\n"
            "修复：在环境变量或 .env 里覆盖上面每一项后重启。"
            "本地开发把 ENV 改回 dev 即可（dev 不做这些限制）。"
        )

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
