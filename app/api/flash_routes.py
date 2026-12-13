# -*- coding: utf-8 -*-
"""秒杀 HTTP 路由。

与买家侧同一套约定：JSON 信封、`X-Buyer-Id` 鉴权、def 路由（同步 IO 走线程池）。

为什么"剩余量"单独一个接口：
秒杀详情页在前端会**每秒轮询一次**。这个量如果每次都 `SELECT quota, consumed`，
高峰时它自己就能把数据库读挂——本来要被挡掉的流量，从旁路全进来了。
所以这个接口只读 Redis 的一个 GET，未预热时才回退查库。
"""
from __future__ import annotations

import uuid
from datetime import datetime

from fastapi import APIRouter, Header, Query, Request, Response

from app.core.errors import ParamError
from app.services.address_service import resolve_receiver, receiver_from_payload
from app.services.flash_sale_service import (
    activity_detail, buyer_remaining, create_flash_order,
)

from .response import envelope as _envelope
from .routes import _require_buyer, order_to_vo
from .schemas import FlashOrderReq

__all__ = ["router"]

router = APIRouter()


def _flash_repo(request: Request):
    repo = getattr(request.app.state, "flash_repo", None)
    if repo is None:
        raise ParamError(msg="秒杀未启用（未配置 MySQL 仓储）")
    return repo


def _gate(request: Request):
    return request.app.state.flash_gate


@router.get("/flash-sales", tags=["秒杀"])
def list_flash_sales(request: Request,
                     x_buyer_id: str | None = Header(default=None, alias="X-Buyer-Id")) -> dict:
    """进行中 + 待开始的活动列表。带 buyer 头时顺带返回"我已买几件"。"""
    buyer_id = int(x_buyer_id) if x_buyer_id and x_buyer_id.isdigit() else None
    repo, gate = _flash_repo(request), _gate(request)
    now = datetime.now()
    out = []
    for a in repo.list_activities():
        try:
            out.append(activity_detail(repo, gate, activity_id=a.activity_id,
                                       buyer_id=buyer_id, now=now))
        except Exception:      # noqa: BLE001 - 单个活动数据异常不能拖垮整个列表
            continue
    return _envelope(request, out)


@router.get("/flash-sales/{activity_id}", tags=["秒杀"])
def get_flash_sale(request: Request, activity_id: int,
                   x_buyer_id: str | None = Header(default=None,
                                                   alias="X-Buyer-Id")) -> dict:
    buyer_id = int(x_buyer_id) if x_buyer_id and x_buyer_id.isdigit() else None
    return _envelope(request, activity_detail(
        _flash_repo(request), _gate(request), activity_id=activity_id, buyer_id=buyer_id))


@router.get("/flash-sales/{activity_id}/skus/{sku_id}/remaining", tags=["秒杀"])
def get_remaining(request: Request, response: Response, activity_id: int, sku_id: int,
                  x_buyer_id: str | None = Header(default=None,
                                                  alias="X-Buyer-Id")) -> dict:
    # 轮询接口绝不缓存：中间任何一层缓存都会让前端看到"有货"却抢不到
    response.headers["Cache-Control"] = "no-store, max-age=0"
    buyer_id = int(x_buyer_id) if x_buyer_id and x_buyer_id.isdigit() else 0
    return _envelope(request, buyer_remaining(
        _flash_repo(request), _gate(request), activity_id=activity_id,
        sku_id=sku_id, buyer_id=buyer_id))


@router.post("/flash-sales/{activity_id}/orders", status_code=201, tags=["秒杀"])
def create_flash_order_api(
    request: Request,
    activity_id: int,
    body: FlashOrderReq,
    response: Response,
    x_buyer_id: str | None = Header(default=None, alias="X-Buyer-Id"),
) -> dict:
    buyer_id = _require_buyer(x_buyer_id)
    repo = _repo_buyer(request)

    # 地址：与普通下单同一套规则（地址簿优先，其次临时地址）
    if body.address_id is not None:
        receiver = resolve_receiver(repo, buyer_id=buyer_id, address_id=body.address_id)
    elif body.address is not None:
        receiver = receiver_from_payload(body.address.model_dump())
    else:
        raise ParamError(msg="请选择收货地址（address_id 或 address 必填）")

    client_token = body.client_token or uuid.uuid4().hex
    existed = repo.find_by_client_token(buyer_id, client_token) is not None

    order = create_flash_order(
        repo, _flash_repo(request), _gate(request),
        activity_id=activity_id, sku_id=body.sku_id, buyer_id=buyer_id,
        qty=body.qty, client_token=client_token, receiver=receiver,
    )
    if existed:
        response.status_code = 200      # 幂等重放：不是新建
    return _envelope(request, order_to_vo(order, idempotent_hit=existed))


def _repo_buyer(request: Request):
    return request.app.state.repo
