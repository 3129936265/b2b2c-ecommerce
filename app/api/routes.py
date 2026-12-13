# -*- coding: utf-8 -*-
"""HTTP 路由。契约与 app/standalone.py 完全一致（切换实现前端不用改）。

所有路由都用 def（同步）而不是 async def：
服务层与仓储都是同步 DB IO，FastAPI 会把 def 路由放进线程池执行，
线程池大小可由 anyio 调整。这样不会出现"在事件循环里跑阻塞 IO"的致命写法。
等 P2 上 Redis 预扣时，把热点接口单独改成 async 即可，不动其余接口。
"""
from __future__ import annotations

import uuid
from fastapi import APIRouter, Header, Query, Request, Response

from app.core.errors import Forbidden, NotFound, ParamError
from app.domain.state_machine import PARENT_STATUS_CN, SUB_STATUS_CN, ParentStatus, SubStatus
from app.repository.base import OrderRecord
from app.services.order_service import (
    OrderLineInput, cancel_order, create_order, get_order_for_buyer, pay_order_mock,
)
from app.services.address_service import (
    add_address, delete_address, list_addresses, resolve_receiver,
    receiver_from_payload, update_address,
)
from app.services.after_sale_service import (
    apply_after_sale, cancel_after_sale, get_after_sale, list_after_sales,
    submit_return,
)
from app.services.lifecycle_service import receive_order

from .response import envelope as _envelope
from .schemas import (
    AddressCreateReq, AddressUpdateReq, AfterSaleApplyReq,
    AfterSaleReturnReq, OrderCreateReq, OrderVO,
)

__all__ = ["router"]

router = APIRouter()


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------
def _repo(request: Request):
    return request.app.state.repo


def _release_flash(request: Request, order_no: str, *, reason: str) -> None:
    """秒杀名额回补。app 里没有秒杀仓储（内存模式）时什么也不做。"""
    flash_repo = getattr(request.app.state, "flash_repo", None)
    gate = getattr(request.app.state, "flash_gate", None)
    if flash_repo is None or gate is None:
        return
    from app.services.flash_sale_service import release_flash_reservation

    release_flash_reservation(flash_repo, gate, order_no, reason=reason)


def _require_buyer(x_buyer_id: str | None) -> int:
    if not x_buyer_id:
        raise ParamError(msg="缺少 X-Buyer-Id 请求头")
    try:
        buyer_id = int(x_buyer_id)
    except ValueError as e:
        raise ParamError(msg="X-Buyer-Id 必须是整数") from e
    if buyer_id <= 0:
        raise ParamError(msg="X-Buyer-Id 非法")
    return buyer_id


def _sub_status(s) -> tuple[int, str]:
    """子单状态码 + 中文名。拆单草稿没有状态（0），不能当异常抛出去。"""
    v = int(getattr(s, "status", 0) or 0)
    return v, SUB_STATUS_CN.get(v, "")


def order_to_vo(o: OrderRecord, *, idempotent_hit: bool = False) -> dict:
    return OrderVO(
        order_no=o.order_no,
        buyer_id=o.buyer_id,
        status=int(o.status),
        status_name=PARENT_STATUS_CN.get(int(o.status), ParentStatus(o.status).name),
        goods_amount=o.goods_amount,
        discount_amount=o.discount_amount,
        freight_amount=o.freight_amount,
        pay_amount=o.pay_amount,
        expire_at=o.expire_at.isoformat(timespec="seconds"),
        created_at=o.created_at.isoformat(timespec="seconds"),
        idempotent_hit=idempotent_hit,
        receiver=(
            {
                "receiver_name": o.receiver.receiver_name,
                "phone": o.receiver.phone,
                "province": o.receiver.province,
                "city": o.receiver.city,
                "district": o.receiver.district,
                "detail": o.receiver.detail,
                "full_address": o.receiver.full_address(),
            }
            if o.receiver is not None else None
        ),
        sub_orders=[
            {
                "sub_order_no": s.sub_order_no,
                "status": _sub_status(s)[0],
                "status_name": _sub_status(s)[1],
                "merchant_id": s.merchant_id,
                "goods_amount": s.goods_amount,
                "discount_amount": s.discount_amount,
                "freight_amount": s.freight_amount,
                "pay_amount": s.pay_amount,
                "commission_rate": str(s.commission_rate),
                "commission_amount": s.commission_amount,
                "merchant_receivable": s.merchant_receivable,
                "items": [
                    {
                        "sku_id": ln.sku_id,
                        "title": ln.title,
                        "spec": ln.spec_text,
                        "image": ln.image or "",
                        "unit_price": ln.unit_price,
                        "qty": ln.qty,
                        "discount": ln.share_discount,
                        "amount": ln.amount,
                    }
                    for ln in s.lines
                ],
            }
            for s in o.subs
        ],
    ).model_dump()


# ---------------------------------------------------------------------------
# 健康检查
# ---------------------------------------------------------------------------
@router.get("/health", tags=["运维"])
def health(request: Request) -> dict:
    repo = _repo(request)
    db_ok = repo.ping() if hasattr(repo, "ping") else True

    redis_ok = False
    rds = getattr(request.app.state, "redis", None)
    if rds is not None:
        try:
            rds.ping()
            redis_ok = True
        except Exception:      # noqa: BLE001
            redis_ok = False

    return _envelope(
        request,
        {
            "status": "up" if db_ok else "degraded",
            "db": db_ok,
            "redis": redis_ok,
            "boot_at": request.app.state.boot_at,
            "repo": type(repo).__name__,
        },
    )


# ---------------------------------------------------------------------------
# 商品 / 库存
# ---------------------------------------------------------------------------
def _stock_vo(repo, sku_id: int) -> dict:
    sku = repo.get_sku(sku_id)
    if sku is None:
        raise NotFound(msg=f"SKU {sku_id} 不存在")
    total, locked, sold = repo.get_stock(sku_id)
    return {
        "sku_id": sku_id,
        "sku_no": sku.sku_no,
        "title": sku.title,
        # 同一个 SPU 下多个 SKU 标题完全一样，不给规格文本的话
        # 运营台上就是三行"看起来重复"的商品
        "spec_text": sku.spec_text,
        "image": sku.image,
        "price": sku.price,
        "total": total,
        "locked": locked,
        "sold": sold,
        "available": total - locked - sold,
    }


@router.get("/skus", tags=["商品"])
def list_skus(request: Request) -> dict:
    repo = _repo(request)
    skus = repo.list_skus() if hasattr(repo, "list_skus") else \
        sorted(getattr(repo, "_skus", {}).values(), key=lambda s: s.sku_id)
    return _envelope(request, [_stock_vo(repo, s.sku_id) for s in skus])


@router.get("/skus/{sku_id}/stock", tags=["商品"])
def get_sku_stock(request: Request, sku_id: int) -> dict:
    return _envelope(request, _stock_vo(_repo(request), sku_id))


@router.get("/skus/{sku_id}", response_model=None, tags=["商品"])
def get_sku(request: Request, sku_id: int) -> dict:
    sku = _repo(request).get_sku(sku_id)
    if sku is None:
        raise NotFound(msg=f"SKU {sku_id} 不存在")
    return _envelope(request, {
        "sku_id": sku.sku_id, "spu_id": sku.spu_id, "merchant_id": sku.merchant_id,
        "sku_no": sku.sku_no, "title": sku.title, "spec": sku.spec_text,
        "image": sku.image, "price": sku.price, "status": sku.status,
    })


# ---------------------------------------------------------------------------
# 订单
# ---------------------------------------------------------------------------
@router.post("/orders", status_code=201, tags=["订单"])
def create_order_api(
    request: Request,
    body: OrderCreateReq,
    response: Response,
    x_buyer_id: str | None = Header(default=None, alias="X-Buyer-Id"),
) -> dict:
    buyer_id = _require_buyer(x_buyer_id)
    repo = _repo(request)
    client_token = body.client_token or uuid.uuid4().hex

    # 收货地址：地址簿 ID 优先，其次用请求里的临时地址（二选一，都缺就不许下单）
    if body.address_id is not None:
        receiver = resolve_receiver(repo, buyer_id=buyer_id, address_id=body.address_id)
    elif body.address is not None:
        receiver = receiver_from_payload(body.address.model_dump())
    else:
        raise ParamError(msg="请选择收货地址（address_id 或 address 必填）")

    # 先查一次：用于在响应里标记"命中了幂等"，不影响正确性
    existed = repo.find_by_client_token(buyer_id, client_token) is not None

    order = create_order(
        repo,
        buyer_id=buyer_id,
        lines=[OrderLineInput(sku_id=i.sku_id, qty=i.qty) for i in body.items],
        client_token=client_token,
        platform_discount=body.platform_discount,
        shop_discounts=body.shop_discounts,
        receiver=receiver,
    )
    if existed:
        # 幂等重放：语义上是"已存在"，回 200 而不是 201
        response.status_code = 200
    return _envelope(request, order_to_vo(order, idempotent_hit=existed))


@router.get("/orders/{order_no}", tags=["订单"])
def get_order_api(
    request: Request,
    order_no: str,
    x_buyer_id: str | None = Header(default=None, alias="X-Buyer-Id"),
) -> dict:
    buyer_id = _require_buyer(x_buyer_id)
    order = get_order_for_buyer(_repo(request), order_no=order_no, buyer_id=buyer_id)
    return _envelope(request, order_to_vo(order))


@router.post("/orders/{order_no}/cancel", tags=["订单"])
def cancel_order_api(
    request: Request,
    order_no: str,
    x_buyer_id: str | None = Header(default=None, alias="X-Buyer-Id"),
) -> dict:
    buyer_id = _require_buyer(x_buyer_id)
    order = cancel_order(_repo(request), order_no=order_no, buyer_id=buyer_id)
    # 秒杀订单取消后要把名额还回去；普通订单这里直接返回 False，不做任何事。
    # 放在取消之后而不是事务里：取消已经成功，回补失败也不能把结果变成 500。
    _release_flash(request, order_no, reason="buyer-cancel")
    return _envelope(request, order_to_vo(order))


@router.post("/orders/{order_no}/pay-mock", tags=["订单"])
def pay_mock_api(
    request: Request,
    order_no: str,
    x_buyer_id: str | None = Header(default=None, alias="X-Buyer-Id"),
) -> dict:
    """模拟支付成功（开发用）。

    真实支付接入后删掉这个路由即可，商家端的代码一行不用改——
    它们依赖的是"子单已支付"这个状态，而不是支付是怎么发生的。
    """
    from app.core.config import settings

    if not settings.allow_mock_pay:
        raise Forbidden(msg="模拟支付已关闭（ALLOW_MOCK_PAY=false）")
    buyer_id = _require_buyer(x_buyer_id)
    order = pay_order_mock(_repo(request), order_no=order_no, buyer_id=buyer_id)
    return _envelope(request, order_to_vo(order))


@router.post("/orders/{order_no}/receive", tags=["订单"])
def receive_order_api(
    request: Request,
    order_no: str,
    x_buyer_id: str | None = Header(default=None, alias="X-Buyer-Id"),
) -> dict:
    """买家确认收货（子单粒度生效，父单状态由子单聚合）。

    幂等：重复点不报错，received 为空、already_received 列出已收货子单。
    """
    buyer_id = _require_buyer(x_buyer_id)
    return _envelope(request, receive_order(
        _repo(request), order_no=order_no, buyer_id=buyer_id))


# ---------------------------------------------------------------------------
# 售后退款（买家侧）
# ---------------------------------------------------------------------------
@router.post("/after-sales", status_code=201, tags=["售后"])
def apply_after_sale_api(
    request: Request,
    body: AfterSaleApplyReq,
    x_buyer_id: str | None = Header(default=None, alias="X-Buyer-Id"),
) -> dict:
    """发起售后。申请成功子单立刻进入 REFUNDING，防止被收货/完成/结算。

    同一子单只能有一个进行中的工单（DB 唯一键兜底），重复提交返回 40901。
    传 items 时按件退（金额系统算），只传 amount 时按金额退。
    """
    buyer_id = _require_buyer(x_buyer_id)
    return _envelope(request, apply_after_sale(
        _repo(request), buyer_id=buyer_id,
        sub_order_no=body.sub_order_no, as_type=body.type, amount=body.amount,
        items=[it.model_dump() for it in body.items] if body.items else None,
        exchange_sku_id=body.exchange_sku_id, exchange_qty=body.exchange_qty,
        reason_code=body.reason_code, reason_text=body.reason_text,
        description=body.description,
    ))


@router.get("/after-sales", tags=["售后"])
def list_after_sales_api(
    request: Request,
    status: int | None = Query(default=None, description="按状态筛选"),
    page: int = Query(default=1, ge=1),
    size: int = Query(default=20, ge=1, le=100),
    x_buyer_id: str | None = Header(default=None, alias="X-Buyer-Id"),
) -> dict:
    buyer_id = _require_buyer(x_buyer_id)
    return _envelope(request, list_after_sales(
        _repo(request), buyer_id=buyer_id, status=status, page=page, size=size))


@router.get("/after-sales/{after_sale_no}", tags=["售后"])
def get_after_sale_api(
    request: Request,
    after_sale_no: str,
    x_buyer_id: str | None = Header(default=None, alias="X-Buyer-Id"),
) -> dict:
    buyer_id = _require_buyer(x_buyer_id)
    return _envelope(request, get_after_sale(
        _repo(request), after_sale_no=after_sale_no, buyer_id=buyer_id))


@router.post("/after-sales/{after_sale_no}/return", tags=["售后"])
def submit_return_api(
    request: Request,
    after_sale_no: str,
    body: AfterSaleReturnReq,
    x_buyer_id: str | None = Header(default=None, alias="X-Buyer-Id"),
) -> dict:
    """买家填写退货物流（同意退货后才需要）。"""
    buyer_id = _require_buyer(x_buyer_id)
    return _envelope(request, submit_return(
        _repo(request), after_sale_no=after_sale_no, buyer_id=buyer_id,
        company=body.company, return_no=body.return_no))


@router.post("/after-sales/{after_sale_no}/cancel", tags=["售后"])
def cancel_after_sale_api(
    request: Request,
    after_sale_no: str,
    x_buyer_id: str | None = Header(default=None, alias="X-Buyer-Id"),
) -> dict:
    """撤销售后申请。只允许在钱动之前撤，退款开始后一律 409。"""
    buyer_id = _require_buyer(x_buyer_id)
    return _envelope(request, cancel_after_sale(
        _repo(request), after_sale_no=after_sale_no, buyer_id=buyer_id))


# ---------------------------------------------------------------------------
# 收货地址簿（买家侧）
# ---------------------------------------------------------------------------
@router.get("/addresses", tags=["地址"])
def list_addresses_api(
    request: Request,
    x_buyer_id: str | None = Header(default=None, alias="X-Buyer-Id"),
) -> dict:
    buyer_id = _require_buyer(x_buyer_id)
    return _envelope(request, list_addresses(_repo(request), buyer_id=buyer_id))


@router.post("/addresses", status_code=201, tags=["地址"])
def create_address_api(
    request: Request,
    body: AddressCreateReq,
    x_buyer_id: str | None = Header(default=None, alias="X-Buyer-Id"),
) -> dict:
    buyer_id = _require_buyer(x_buyer_id)
    return _envelope(request, add_address(
        _repo(request), buyer_id=buyer_id, payload=body.model_dump()))


@router.put("/addresses/{address_id}", tags=["地址"])
def update_address_api(
    request: Request,
    address_id: int,
    body: AddressUpdateReq,
    x_buyer_id: str | None = Header(default=None, alias="X-Buyer-Id"),
) -> dict:
    """整条覆盖；不传 is_default 则保持原值。已下单的订单不受影响（读快照）。"""
    buyer_id = _require_buyer(x_buyer_id)
    return _envelope(request, update_address(
        _repo(request), buyer_id=buyer_id, address_id=address_id,
        payload=body.model_dump()))


@router.delete("/addresses/{address_id}", tags=["地址"])
def delete_address_api(
    request: Request,
    address_id: int,
    x_buyer_id: str | None = Header(default=None, alias="X-Buyer-Id"),
) -> dict:
    """软删。已下单的订单读的是快照，删地址不影响历史订单发货。"""
    buyer_id = _require_buyer(x_buyer_id)
    delete_address(_repo(request), buyer_id=buyer_id, address_id=address_id)
    return _envelope(request, {"address_id": address_id, "deleted": True})


@router.get("/outbox", tags=["运维"])
def pending_outbox(request: Request, limit: int = Query(default=50, le=200)) -> dict:
    events = _repo(request).pending_outbox(limit)
    return _envelope(request, [
        {
            "event_type": e.event_type,
            "aggregate_id": e.aggregate_id,
            "created_at": e.created_at.isoformat(timespec="milliseconds"),
            "payload": e.payload,
        }
        for e in events
    ])
