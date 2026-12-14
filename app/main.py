# -*- coding: utf-8 -*-
"""FastAPI 入口。

启动：
    uvicorn app.main:app --reload --port 8000
    # 无 MySQL 时用内存仓储跑同一套接口：
    APP_REPO=memory uvicorn app.main:app --port 8001

设计要点：
  - 业务异常（BizError）统一映射成 {code,msg,data,request_id}，不用裸 HTTPException
  - 参数校验错误也转成 40001，保证前端只处理一种错误结构
  - 仓储通过 app.state 注入，测试可直接塞 MemoryRepository，不碰 DB
"""
from __future__ import annotations

import logging
import os
import uuid
from contextlib import asynccontextmanager
from datetime import datetime

from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.api.buyer_routes import router as buyer_router
from app.api.flash_routes import router as flash_router
from app.api.merchant_routes import router as merchant_router
from app.api.platform_routes import router as platform_router
from app.api.routes import router
from app.api.shop_routes import router as shop_router
from app.core.config import settings
from app.core.errors import BizError
from app.core.flash_gate import build_gate
from app.repository.merchant_mysql import MerchantRepository
from app.repository.mysql import MySqlRepository, build_engine
from app.repository.platform_mysql import PlatformRepository
from app.repository.shop_mysql import ShopRepository

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
log = logging.getLogger("ecommerce")

# BizError.code -> HTTP status
_STATUS_MAP = {40101: 401, 40301: 403, 40401: 404, 40901: 409, 40902: 409,
               40903: 409, 40904: 409, 42901: 429}


def _http_status(code: int) -> int:
    if code in _STATUS_MAP:
        return _STATUS_MAP[code]
    if 40000 <= code < 50000:
        return 400
    return 500


def _rid(request: Request) -> str:
    return request.headers.get("X-Request-Id") or f"req_{uuid.uuid4().hex[:16]}"


def _build_state():
    """按环境变量选择实现。返回 (买家仓储, 商家仓储, 秒杀仓储, 商城仓储, 平台仓储)。

    商家/商城/平台三个仓储都只有 MySQL 实现：它们是运营侧与展示侧的多表查询，
    用内存实现复刻一遍分页/筛选/租户过滤/聚合，只会得到一套和线上不一致的假行为。
    内存模式仍可跑买家下单链路（/orders、/after-sales、/addresses）。
    """
    kind = os.getenv("APP_REPO", "mysql").lower()
    if kind == "memory":
        from app.repository.flash_repo import MemoryFlashRepository
        from app.repository.memory import MemoryRepository
        log.warning("使用内存仓储：数据不落库，商家/商城/平台/秒杀接口不可用（仅买家下单链路可演示）")
        return MemoryRepository(), None, MemoryFlashRepository(), None, None

    engine = build_engine(
        settings.dsn,
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        echo=settings.db_echo,
    )
    repo = MySqlRepository(engine)
    if not repo.ping():
        raise RuntimeError(f"无法连接 MySQL：{settings.safe_dsn}")
    log.info("MySQL 仓储就绪：%s", settings.safe_dsn)
    from app.repository.flash_repo import MySqlFlashRepository
    return (repo, MerchantRepository(engine), MySqlFlashRepository(engine),
            ShopRepository(engine), PlatformRepository(engine))


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 第一件事就是查生产配置：默认密钥 + mock 支付开着就拒绝启动。
    # 放在建池之前，失败时不留下半开的连接，错误信息也不被 DB 报错盖掉。
    settings.assert_production_safe()

    (app.state.repo, app.state.merchant_repo, app.state.flash_repo,
     app.state.shop_repo, app.state.platform_repo) = _build_state()
    app.state.boot_at = datetime.now().isoformat(timespec="seconds")

    # Redis 是可选的：P2 秒杀才真正需要，缺失时 /health 显示 redis=false
    app.state.redis = None
    try:
        import redis as redis_lib
        r = redis_lib.Redis(
            host=settings.redis_host, port=settings.redis_port,
            db=settings.redis_db, socket_connect_timeout=1, protocol=2,
        )
        r.ping()
        app.state.redis = r
        log.info("Redis 已连接：%s:%s", settings.redis_host, settings.redis_port)
    except Exception as e:      # noqa: BLE001
        log.warning("Redis 不可用（秒杀将降级为纯数据库模式）：%s", str(e)[:80])

    # 闸门：Redis 在就用 Redis，不在就空实现。启动期 Redis 抖动不该让服务起不来
    app.state.flash_gate = build_gate(app.state.redis)
    log.info("秒杀闸门：%s", "Redis 预扣" if app.state.flash_gate.enabled else "数据库降级")

    log.info("%s 启动完成 env=%s repo=%s", settings.app_name, settings.env,
             type(app.state.repo).__name__)
    yield
    log.info("服务关闭")


app = FastAPI(
    title=settings.app_name,
    version="0.3.0",
    description="多商户 B2B2C 电商后端（订单止于待支付，支付通道按设计未接入；"
                "商家后台见 /api/v1/merchant）",
    lifespan=lifespan,
)
app.include_router(router, prefix="/api/v1")
app.include_router(merchant_router, prefix="/api/v1")
app.include_router(flash_router, prefix="/api/v1")
app.include_router(buyer_router, prefix="/api/v1")
app.include_router(shop_router, prefix="/api/v1")
app.include_router(platform_router, prefix="/api/v1")

# 售后运营台（静态页，无构建步骤）。挂在 /ui 而不是 /：
# 根路径留给后续可能的网关/前端工程，也避免和 /api/v1 抢路由。
_WEB_DIR = Path(__file__).resolve().parent.parent / "web"
if _WEB_DIR.is_dir():
    app.mount("/ui", StaticFiles(directory=str(_WEB_DIR), html=True), name="ui")


# ---------------------------------------------------------------------------
# 统一错误出口
# ---------------------------------------------------------------------------
@app.exception_handler(BizError)
async def biz_error_handler(request: Request, exc: BizError) -> JSONResponse:
    return JSONResponse(
        status_code=_http_status(exc.code),
        content={"code": exc.code, "msg": exc.msg, "data": None,
                 "request_id": _rid(request)},
    )


@app.exception_handler(RequestValidationError)
async def validation_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    errs = []
    for e in exc.errors():
        loc = ".".join(str(x) for x in e.get("loc", []) if x != "body")
        errs.append(f"{loc}: {e.get('msg')}")
    return JSONResponse(
        status_code=400,
        content={"code": 40001, "msg": "参数校验失败：" + "; ".join(errs[:5]),
                 "data": {"errors": errs}, "request_id": _rid(request)},
    )


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    code = 40401 if exc.status_code == 404 else (40301 if exc.status_code == 403 else 40001)
    return JSONResponse(
        status_code=exc.status_code,
        content={"code": code, "msg": str(exc.detail), "data": None,
                 "request_id": _rid(request)},
    )


@app.exception_handler(Exception)
async def unhandled_handler(request: Request, exc: Exception) -> JSONResponse:
    rid = _rid(request)
    log.exception("未捕获异常 request_id=%s path=%s", rid, request.url.path)
    return JSONResponse(
        status_code=500,
        content={"code": 50000, "msg": f"服务端错误：{type(exc).__name__}",
                 "data": None, "request_id": rid},
    )
