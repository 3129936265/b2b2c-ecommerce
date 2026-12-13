# -*- coding: utf-8 -*-
"""平台运营后台 HTTP 接口。

鉴权：Authorization: Bearer <token>，由 /platform/auth/login 签发。
与商家后台的关键区别：**平台侧没有租户**。这里的每条查询都刻意不带
`merchant_id` 条件（按商家筛选是可选查询参数），所以这个文件里出现
`merchant_id` 的地方必须逐处确认"是筛选还是漏了隔离"。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Header, Query, Request

from app.core.errors import Conflict, Unauthorized
from app.core.security import TokenError, decode_token
from app.repository.platform_mysql import PlatformRepository
from app.services import platform_service as svc

from .platform_schemas import (
    CategoryCreateReq, CategoryUpdateReq, MerchantAuditReq, MerchantRateReq,
    MerchantStatusReq, PlatformLoginReq,
)
from .response import envelope as _envelope

__all__ = ["router", "current_platform"]

router = APIRouter(prefix="/platform", tags=["平台运营后台"])


def _repo(request: Request) -> PlatformRepository:
    repo = getattr(request.app.state, "platform_repo", None)
    if repo is None:
        raise Conflict(msg="平台接口需要 MySQL 仓储；当前运行在内存模式")
    return repo


def current_platform(
    request: Request,
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> dict:
    if not authorization:
        raise Unauthorized(msg="缺少 Authorization 请求头")
    parts = authorization.split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise Unauthorized(msg="Authorization 格式应为 Bearer <token>")
    try:
        payload = decode_token(parts[1])
    except TokenError as e:
        raise Unauthorized(msg=str(e)) from e

    user = svc.require_platform_user(_repo(request), payload)
    return {"user_id": int(user["id"]), "user": user,
            "ip": request.client.host if request.client else ""}


Ctx = Depends(current_platform)


# ---------------------------------------------------------------------------
# 认证
# ---------------------------------------------------------------------------
@router.post("/auth/login", summary="平台账号登录")
def login(request: Request, body: PlatformLoginReq) -> dict:
    return _envelope(request, svc.login(_repo(request), username=body.username,
                                        password=body.password))


@router.get("/auth/me", summary="当前平台账号")
def me(request: Request, ctx: dict = Ctx) -> dict:
    return _envelope(request, svc.get_me(_repo(request), user_id=ctx["user_id"]))


# ---------------------------------------------------------------------------
# 看板
# ---------------------------------------------------------------------------
@router.get("/dashboard", summary="平台数据看板")
def dashboard(request: Request, ctx: dict = Ctx) -> dict:
    return _envelope(request, _repo(request).dashboard())


# ---------------------------------------------------------------------------
# 商家
# ---------------------------------------------------------------------------
@router.get("/merchants", summary="商家列表")
def list_merchants(
    request: Request,
    ctx: dict = Ctx,
    keyword: str | None = Query(default=None, max_length=64),
    status: int | None = Query(default=None, ge=0, le=4),
    page: int = Query(default=1, ge=1),
    size: int = Query(default=20, ge=1, le=100),
) -> dict:
    rows, total = _repo(request).list_merchants(
        keyword=keyword, status=status, page=page, size=size)
    return _envelope(request, {"items": rows, "total": total, "page": page,
                               "size": size, "has_more": page * size < total})


@router.get("/merchants/{merchant_id}", summary="商家详情")
def get_merchant(request: Request, merchant_id: int, ctx: dict = Ctx) -> dict:
    from app.core.errors import NotFound

    vo = _repo(request).get_merchant(merchant_id)
    if vo is None:
        raise NotFound(msg="商家不存在")
    return _envelope(request, vo)


@router.post("/merchants/{merchant_id}/audit", summary="商家入驻审核")
def audit_merchant(request: Request, merchant_id: int, body: MerchantAuditReq,
                   ctx: dict = Ctx) -> dict:
    return _envelope(request, svc.audit_merchant(
        _repo(request), merchant_id=merchant_id, approve=body.approve,
        remark=body.remark, operator_id=ctx["user_id"], ip=ctx["ip"]))


@router.post("/merchants/{merchant_id}/status", summary="冻结/解冻/清退")
def change_status(request: Request, merchant_id: int, body: MerchantStatusReq,
                  ctx: dict = Ctx) -> dict:
    return _envelope(request, svc.change_merchant_status(
        _repo(request), merchant_id=merchant_id, action=body.action,
        remark=body.remark, operator_id=ctx["user_id"], ip=ctx["ip"]))


@router.put("/merchants/{merchant_id}/rate", summary="改佣金率/结算周期")
def update_rate(request: Request, merchant_id: int, body: MerchantRateReq,
                ctx: dict = Ctx) -> dict:
    return _envelope(request, svc.update_merchant_rate(
        _repo(request), merchant_id=merchant_id,
        commission_rate=body.commission_rate,
        settlement_cycle=body.settlement_cycle,
        operator_id=ctx["user_id"], ip=ctx["ip"]))


# ---------------------------------------------------------------------------
# 类目
# ---------------------------------------------------------------------------
@router.get("/categories", summary="类目列表（含商品数与父类目名）")
def list_categories(request: Request, ctx: dict = Ctx) -> dict:
    return _envelope(request, _repo(request).list_categories())


@router.post("/categories", status_code=201, summary="新建类目")
def create_category(request: Request, body: CategoryCreateReq,
                    ctx: dict = Ctx) -> dict:
    return _envelope(request, svc.create_category(
        _repo(request), parent_id=body.parent_id, name=body.name,
        sort=body.sort, commission_rate=body.commission_rate,
        operator_id=ctx["user_id"]))


@router.put("/categories/{category_id}", summary="改类目（名称/排序/佣金率/启停）")
def update_category(request: Request, category_id: int, body: CategoryUpdateReq,
                    ctx: dict = Ctx) -> dict:
    return _envelope(request, svc.update_category(
        _repo(request), category_id=category_id, name=body.name, sort=body.sort,
        status=body.status, commission_rate=body.commission_rate,
        operator_id=ctx["user_id"]))


# ---------------------------------------------------------------------------
# 全局订单 / 售后 / 账单
# ---------------------------------------------------------------------------
@router.get("/orders", summary="全平台子单列表")
def list_orders(
    request: Request,
    ctx: dict = Ctx,
    keyword: str | None = Query(default=None, max_length=32),
    status: int | None = Query(default=None, ge=0, le=199),
    merchant_id: int | None = Query(default=None, gt=0),
    date_from: str | None = Query(default=None, max_length=10),
    date_to: str | None = Query(default=None, max_length=10),
    page: int = Query(default=1, ge=1),
    size: int = Query(default=20, ge=1, le=100),
) -> dict:
    rows, total = _repo(request).list_orders(
        keyword=keyword, status=status, merchant_id=merchant_id,
        date_from=date_from, date_to=date_to, page=page, size=size)
    return _envelope(request, {"items": rows, "total": total, "page": page,
                               "size": size, "has_more": page * size < total})


@router.get("/after-sales", summary="全平台售后工单")
def list_after_sales(
    request: Request,
    ctx: dict = Ctx,
    status: int | None = Query(default=None, ge=0, le=99),
    type_: int | None = Query(default=None, alias="type", ge=1, le=3),
    merchant_id: int | None = Query(default=None, gt=0),
    page: int = Query(default=1, ge=1),
    size: int = Query(default=20, ge=1, le=100),
) -> dict:
    rows, total = _repo(request).list_after_sales(
        status=status, type_=type_, merchant_id=merchant_id, page=page, size=size)
    return _envelope(request, {"items": rows, "total": total, "page": page,
                               "size": size, "has_more": page * size < total})


@router.get("/bills", summary="全平台结算单")
def list_bills(
    request: Request,
    ctx: dict = Ctx,
    status: int | None = Query(default=None, ge=0, le=3),
    merchant_id: int | None = Query(default=None, gt=0),
    page: int = Query(default=1, ge=1),
    size: int = Query(default=20, ge=1, le=100),
) -> dict:
    rows, total = _repo(request).list_bills(
        status=status, merchant_id=merchant_id, page=page, size=size)
    return _envelope(request, {"items": rows, "total": total, "page": page,
                               "size": size, "has_more": page * size < total})
