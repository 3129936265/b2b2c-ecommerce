# -*- coding: utf-8 -*-
"""C 端商城 HTTP 接口：商品浏览 / 购物车 / 结算 / 我的订单。

买家身份沿用项目既有约定：`X-Buyer-Id` 请求头（无登录体系，演示用）。
所有金额都是**分**（int），前端只负责除以 100 展示，不做任何加减。

为什么不复用商家后台的 JWT：买家侧目前没有账号体系，`X-Buyer-Id` 是
地址簿、订单、售后三条链路已经统一使用的口径。这里换一套只会让前端
在两套身份之间来回切。
"""
from __future__ import annotations

import uuid

from fastapi import APIRouter, Header, Query, Request, Response

from app.core.errors import Conflict, ParamError
from app.repository.shop_mysql import ShopRepository
from app.services import shop_service as svc
from app.services.address_service import receiver_from_payload, resolve_receiver
from app.services.order_service import get_order_for_buyer

from .response import envelope as _envelope
from .routes import order_to_vo
from .shop_schemas import (
    CartAddReq, CartCheckedReq, CartClearReq, CartQtyReq, CheckoutReq,
)

__all__ = ["router"]

router = APIRouter(tags=["C 端商城"])


def _shop_repo(request: Request) -> ShopRepository:
    repo = getattr(request.app.state, "shop_repo", None)
    if repo is None:
        raise Conflict(msg="商城接口需要 MySQL 仓储；当前运行在内存模式")
    return repo


def _buyer(x_buyer_id: str | None) -> int:
    if not x_buyer_id:
        raise ParamError(msg="缺少 X-Buyer-Id 请求头")
    try:
        buyer_id = int(x_buyer_id)
    except ValueError as e:
        raise ParamError(msg="X-Buyer-Id 必须是整数") from e
    if buyer_id <= 0:
        raise ParamError(msg="X-Buyer-Id 非法")
    return buyer_id


Buyer = Header(default=None, alias="X-Buyer-Id")


# ---------------------------------------------------------------------------
# 浏览
# ---------------------------------------------------------------------------
@router.get("/categories", summary="类目列表（带商品数）")
def list_categories(request: Request) -> dict:
    return _envelope(request, svc.list_categories(_shop_repo(request)))


@router.get("/products", summary="商品列表（关键字/类目/排序/分页）")
def list_products(
    request: Request,
    keyword: str | None = Query(default=None, max_length=64),
    category_id: int | None = Query(default=None, gt=0),
    merchant_id: int | None = Query(default=None, gt=0),
    sort: str = Query(default="default", max_length=16),
    page: int = Query(default=1, ge=1),
    size: int = Query(default=20, ge=1, le=100),
) -> dict:
    return _envelope(request, svc.list_products(
        _shop_repo(request), keyword=keyword, category_id=category_id,
        merchant_id=merchant_id, sort=sort, page=page, size=size))


@router.get("/products/{spu_id}", summary="商品详情（含全部 SKU 三态库存）")
def get_product(request: Request, spu_id: int) -> dict:
    return _envelope(request, svc.get_product(_shop_repo(request), spu_id))


# ---------------------------------------------------------------------------
# 购物车
# ---------------------------------------------------------------------------
@router.get("/cart", summary="我的购物车")
def get_cart(request: Request, x_buyer_id: str | None = Buyer) -> dict:
    return _envelope(request, svc.list_cart(
        _shop_repo(request), buyer_id=_buyer(x_buyer_id)))


@router.post("/cart", status_code=201, summary="加入购物车（同 SKU 累加）")
def add_cart(request: Request, body: CartAddReq,
             x_buyer_id: str | None = Buyer) -> dict:
    return _envelope(request, svc.add_to_cart(
        _shop_repo(request), buyer_id=_buyer(x_buyer_id),
        sku_id=body.sku_id, qty=body.qty))


@router.get("/cart/preview", summary="结算预览（按商家分组）")
def preview_cart(request: Request, x_buyer_id: str | None = Buyer) -> dict:
    return _envelope(request, svc.preview_checkout(
        _shop_repo(request), buyer_id=_buyer(x_buyer_id)))


@router.post("/cart/checkout", status_code=201, summary="购物车结算下单")
def checkout_cart(request: Request, body: CheckoutReq, response: Response,
                  x_buyer_id: str | None = Buyer) -> dict:
    buyer_id = _buyer(x_buyer_id)
    order_repo = request.app.state.repo

    if body.address_id is not None:
        receiver = resolve_receiver(order_repo, buyer_id=buyer_id,
                                    address_id=body.address_id)
    elif body.address is not None:
        receiver = receiver_from_payload(body.address.model_dump())
    else:
        raise ParamError(msg="请选择收货地址（address_id 或 address 必填）")

    client_token = body.client_token or uuid.uuid4().hex

    # 幂等重放必须放在"购物车是否为空"之前判断。
    # 第一次请求成功后购物车已经被清空，如果先查购物车，重放会得到
    # 「购物车里没有可结算的商品」——客户端超时重试一次就变成报错，
    # 而订单其实早就下成功了。
    existed_order = order_repo.find_by_client_token(buyer_id, client_token)
    if existed_order is not None:
        response.status_code = 200
        vo = order_to_vo(existed_order, idempotent_hit=True)
        vo["cart_cleared"] = 0
        return _envelope(request, vo)

    if body.address_id is not None:
        receiver = resolve_receiver(order_repo, buyer_id=buyer_id,
                                    address_id=body.address_id)
    elif body.address is not None:
        receiver = receiver_from_payload(body.address.model_dump())
    else:
        raise ParamError(msg="请选择收货地址（address_id 或 address 必填）")

    order, cleared = svc.checkout(
        order_repo, _shop_repo(request),
        buyer_id=buyer_id, receiver=receiver, client_token=client_token,
        platform_discount=body.platform_discount, shop_discounts=body.shop_discounts,
        remark=body.remark, clear_after=True,
    )
    vo = order_to_vo(order, idempotent_hit=False)
    vo["cart_cleared"] = cleared
    return _envelope(request, vo)


@router.put("/cart/{cart_id}", summary="改数量（覆盖）")
def put_cart_qty(request: Request, cart_id: int, body: CartQtyReq,
                 x_buyer_id: str | None = Buyer) -> dict:
    return _envelope(request, svc.set_cart_qty(
        _shop_repo(request), buyer_id=_buyer(x_buyer_id),
        cart_id=cart_id, qty=body.qty))


@router.put("/cart/{cart_id}/checked", summary="勾选/取消勾选")
def put_cart_checked(request: Request, cart_id: int, body: CartCheckedReq,
                     x_buyer_id: str | None = Buyer) -> dict:
    return _envelope(request, svc.set_cart_checked(
        _shop_repo(request), buyer_id=_buyer(x_buyer_id),
        cart_id=cart_id, checked=body.checked))


@router.delete("/cart/{cart_id}", summary="删除购物车条目")
def delete_cart(request: Request, cart_id: int,
                x_buyer_id: str | None = Buyer) -> dict:
    return _envelope(request, svc.remove_cart(
        _shop_repo(request), buyer_id=_buyer(x_buyer_id), cart_id=cart_id))


@router.post("/cart/clear", summary="清空指定 SKU 的购物车条目")
def clear_cart(request: Request, body: CartClearReq,
               x_buyer_id: str | None = Buyer) -> dict:
    return _envelope(request, svc.clear_cart(
        _shop_repo(request), buyer_id=_buyer(x_buyer_id), sku_ids=body.sku_ids))


# ---------------------------------------------------------------------------
# 我的订单
# ---------------------------------------------------------------------------
@router.get("/my/orders", summary="我的订单列表")
def my_orders(
    request: Request,
    status: int | None = Query(default=None, ge=0, le=99),
    page: int = Query(default=1, ge=1),
    size: int = Query(default=10, ge=1, le=50),
    x_buyer_id: str | None = Buyer,
) -> dict:
    return _envelope(request, svc.list_my_orders(
        _shop_repo(request), buyer_id=_buyer(x_buyer_id),
        status=status, page=page, size=size))


@router.get("/my/orders/{order_no}", summary="我的订单详情（含子单与收件人）")
def my_order_detail(request: Request, order_no: str,
                    x_buyer_id: str | None = Buyer) -> dict:
    buyer_id = _buyer(x_buyer_id)
    order = get_order_for_buyer(request.app.state.repo, order_no=order_no,
                               buyer_id=buyer_id)
    return _envelope(request, order_to_vo(order))
