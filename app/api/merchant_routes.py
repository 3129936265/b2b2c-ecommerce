# -*- coding: utf-8 -*-
"""商家后台 HTTP 接口。

鉴权：Authorization: Bearer <token>，token 由 /merchant/auth/login 签发。
租户：merchant_id 全部来自 token，永不接受请求体/查询参数传入的 merchant_id。
      这是整个商家后台唯一有效的越权防线——一旦允许客户端传 merchant_id，
      后面所有 WHERE 条件都变成摆设。
"""
from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, Header, Query, Request

from app.core.errors import Conflict, Forbidden, NotFound, Unauthorized
from app.core.security import TokenError, decode_token
from app.repository.merchant_mysql import MerchantRepository
from app.services import after_sale_service as as_svc
from app.services import merchant_service as svc

from .merchant_schemas import (
    LoginReq, ProductCreateReq, ProductUpdateReq, ShipReq, SkuStatusReq,
    SkuUpdateReq, StatusReq, StockSetReq, WarningReq,
)
from .schemas import (
    AfterSaleAuditReq, AfterSaleReceiveReq, BillConfirmReq, ExchangeShipReq,
)
from .response import envelope as _envelope

__all__ = ["router", "current_merchant"]

router = APIRouter(prefix="/merchant", tags=["商家后台"])


# ---------------------------------------------------------------------------
# 依赖
# ---------------------------------------------------------------------------
def _repo(request: Request) -> MerchantRepository:
    repo = getattr(request.app.state, "merchant_repo", None)
    if repo is None:
        # 内存仓储没有实现商家侧的多租户查询，明确报错而不是伪装成"没数据"
        raise Conflict(msg="商家接口需要 MySQL 仓储；当前运行在内存模式")
    return repo


def _order_repo(request: Request):
    """售后/履约用的是主仓储（after_sale 表在订单域），不是商家侧仓储。"""
    repo = getattr(request.app.state, "repo", None)
    if repo is None:
        raise Conflict(msg="服仓储未就绪")
    return repo


def current_merchant(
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

    merchant_id = int(payload.get("mid") or 0)
    if merchant_id <= 0:
        raise Forbidden(msg="该账号未绑定商户")

    # 每次请求都校验证商户状态：平台冻结一个商家后必须立刻失效，
    # 不能等 token 过期（默认 12 小时），那期间商家还能继续操作
    merchant = _repo(request).get_merchant(merchant_id)
    if merchant is None:
        raise Forbidden(msg="商户不存在")
    if int(merchant["status"]) != 1:
        raise Forbidden(msg="商户状态异常（待审核/冻结/清退）")

    return {
        "merchant_id": merchant_id,
        "user_id": int(payload.get("sub") or 0),
        "merchant": merchant,
    }


Ctx = Depends(current_merchant)


# ---------------------------------------------------------------------------
# 认证
# ---------------------------------------------------------------------------
@router.post("/auth/login", summary="商家登录")
def login(request: Request, body: LoginReq) -> dict:
    return _envelope(request, svc.login(_repo(request), username=body.username,
                                        password=body.password))


@router.get("/auth/me", summary="当前登录商家")
def me(request: Request, ctx: dict = Ctx) -> dict:
    return _envelope(request, svc.get_me(_repo(request),
                                         merchant_id=ctx["merchant_id"],
                                         user_id=ctx["user_id"]))


# ---------------------------------------------------------------------------
# 商品
# ---------------------------------------------------------------------------
@router.get("/products", summary="商品列表")
def list_products(
    request: Request,
    ctx: dict = Ctx,
    keyword: str | None = Query(default=None, max_length=64),
    status: int | None = Query(default=None, ge=0, le=4),
    page: int = Query(default=1, ge=1),
    size: int = Query(default=20, ge=1, le=100),
) -> dict:
    return _envelope(request, svc.list_products(
        _repo(request), merchant_id=ctx["merchant_id"],
        keyword=keyword, status=status, page=page, size=size))


@router.get("/products/{spu_id}", summary="商品详情")
def get_product(request: Request, spu_id: int, ctx: dict = Ctx) -> dict:
    return _envelope(request, svc.get_product(
        _repo(request), merchant_id=ctx["merchant_id"], spu_id=spu_id))


@router.post("/products", status_code=201, summary="创建商品（含 SKU）")
def create_product(request: Request, body: ProductCreateReq, ctx: dict = Ctx) -> dict:
    data = body.model_dump()
    return _envelope(request, svc.create_product(
        _repo(request), merchant_id=ctx["merchant_id"], data=data,
        operator_id=ctx["user_id"]))


@router.put("/products/{spu_id}", summary="修改商品")
def update_product(request: Request, spu_id: int, body: ProductUpdateReq,
                   ctx: dict = Ctx) -> dict:
    return _envelope(request, svc.update_product(
        _repo(request), merchant_id=ctx["merchant_id"], spu_id=spu_id,
        data=body.model_dump(exclude_unset=True), operator_id=ctx["user_id"]))


@router.patch("/products/{spu_id}/status", summary="商品上下架")
def change_product_status(request: Request, spu_id: int, body: StatusReq,
                          ctx: dict = Ctx) -> dict:
    return _envelope(request, svc.change_product_status(
        _repo(request), merchant_id=ctx["merchant_id"], spu_id=spu_id,
        status=body.status, operator_id=ctx["user_id"]))


@router.put("/skus/{sku_id}", summary="修改 SKU（价格/规格/图片）")
def update_sku(request: Request, sku_id: int, body: SkuUpdateReq,
               ctx: dict = Ctx) -> dict:
    return _envelope(request, svc.update_sku(
        _repo(request), merchant_id=ctx["merchant_id"], sku_id=sku_id,
        data=body.model_dump(exclude_unset=True), operator_id=ctx["user_id"]))


@router.patch("/skus/{sku_id}/status", summary="SKU 启用/停用")
def change_sku_status(request: Request, sku_id: int, body: SkuStatusReq,
                      ctx: dict = Ctx) -> dict:
    return _envelope(request, svc.change_sku_status(
        _repo(request), merchant_id=ctx["merchant_id"], sku_id=sku_id,
        status=body.status, operator_id=ctx["user_id"]))


# ---------------------------------------------------------------------------
# 库存
# ---------------------------------------------------------------------------
@router.get("/skus", summary="SKU 列表（支持低库存筛选）")
def list_skus(
    request: Request,
    ctx: dict = Ctx,
    keyword: str | None = Query(default=None, max_length=64),
    status: int | None = Query(default=None, ge=0, le=1),
    low_stock: bool = Query(default=False, description="只看低于预警线的"),
    page: int = Query(default=1, ge=1),
    size: int = Query(default=20, ge=1, le=100),
) -> dict:
    return _envelope(request, svc.list_skus(
        _repo(request), merchant_id=ctx["merchant_id"], keyword=keyword,
        status=status, low_stock=low_stock, page=page, size=size))


@router.put("/skus/{sku_id}/stock", summary="设置库存")
def set_stock(request: Request, sku_id: int, body: StockSetReq,
              ctx: dict = Ctx) -> dict:
    return _envelope(request, svc.set_stock(
        _repo(request), merchant_id=ctx["merchant_id"], sku_id=sku_id,
        new_total=body.total, reason=body.reason, operator_id=ctx["user_id"]))


@router.put("/skus/{sku_id}/warning", summary="设置库存预警线")
def set_warning(request: Request, sku_id: int, body: WarningReq,
                ctx: dict = Ctx) -> dict:
    return _envelope(request, svc.set_warning_qty(
        _repo(request), merchant_id=ctx["merchant_id"], sku_id=sku_id,
        warning_qty=body.warning_qty, operator_id=ctx["user_id"]))


@router.get("/skus/{sku_id}/stock-logs", summary="库存流水")
def stock_logs(request: Request, sku_id: int, ctx: dict = Ctx,
               page: int = Query(default=1, ge=1),
               size: int = Query(default=20, ge=1, le=100)) -> dict:
    return _envelope(request, svc.list_stock_logs(
        _repo(request), merchant_id=ctx["merchant_id"], sku_id=sku_id,
        page=page, size=size))


# ---------------------------------------------------------------------------
# 订单
# ---------------------------------------------------------------------------
@router.get("/orders", summary="子订单列表")
def list_orders(
    request: Request,
    ctx: dict = Ctx,
    status: str | None = Query(default=None,
                               description="逗号分隔状态名或数字，如 PAID,30"),
    keyword: str | None = Query(default=None, max_length=64),
    start: date | None = Query(default=None),
    end: date | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    size: int = Query(default=20, ge=1, le=100),
) -> dict:
    return _envelope(request, svc.list_orders(
        _repo(request), merchant_id=ctx["merchant_id"], status=status,
        keyword=keyword, start=start, end=end, page=page, size=size))


@router.get("/orders/{sub_order_no}", summary="子订单详情")
def get_order(request: Request, sub_order_no: str, ctx: dict = Ctx) -> dict:
    return _envelope(request, svc.get_order(
        _repo(request), merchant_id=ctx["merchant_id"], sub_order_no=sub_order_no))


@router.post("/orders/{sub_order_no}/confirm", summary="商家接单")
def confirm_order(request: Request, sub_order_no: str, ctx: dict = Ctx) -> dict:
    return _envelope(request, svc.confirm_order(
        _repo(request), merchant_id=ctx["merchant_id"], sub_order_no=sub_order_no,
        operator_id=ctx["user_id"]))


@router.post("/orders/{sub_order_no}/ship", summary="发货")
def ship_order(request: Request, sub_order_no: str, body: ShipReq,
               ctx: dict = Ctx) -> dict:
    return _envelope(request, svc.ship_order(
        _repo(request), merchant_id=ctx["merchant_id"], sub_order_no=sub_order_no,
        express_company=body.express_company, tracking_no=body.tracking_no,
        remark=body.remark, operator_id=ctx["user_id"]))


# ---------------------------------------------------------------------------
# 结算
# ---------------------------------------------------------------------------
@router.get("/settlement/summary", summary="结算汇总")
def settlement_summary(request: Request, ctx: dict = Ctx) -> dict:
    return _envelope(request, svc.settlement_summary(
        _repo(request), merchant_id=ctx["merchant_id"]))


@router.get("/settlement/bills", summary="结算单列表")
def list_bills(request: Request, ctx: dict = Ctx,
               page: int = Query(default=1, ge=1),
               size: int = Query(default=20, ge=1, le=100)) -> dict:
    return _envelope(request, svc.list_bills(
        _repo(request), merchant_id=ctx["merchant_id"], page=page, size=size))


# ---------------------------------------------------------------------------
# 售后退款（商家侧）
# ---------------------------------------------------------------------------
@router.get("/after-sales", summary="售后工单列表")
def list_after_sales(
    request: Request, ctx: dict = Ctx,
    status: int | None = Query(default=None, description="按状态筛选"),
    page: int = Query(default=1, ge=1),
    size: int = Query(default=20, ge=1, le=100),
) -> dict:
    """只看自己店里的工单：merchant_id 来自 token，不接受客户端传参。"""
    return _envelope(request, as_svc.list_after_sales(
        _order_repo(request), merchant_id=ctx["merchant_id"],
        status=status, page=page, size=size))


@router.get("/after-sales/{after_sale_no}", summary="售后工单详情")
def get_after_sale(request: Request, after_sale_no: str, ctx: dict = Ctx) -> dict:
    return _envelope(request, as_svc.get_after_sale_for_merchant(
        _order_repo(request), after_sale_no=after_sale_no,
        merchant_id=ctx["merchant_id"]))


@router.post("/after-sales/{after_sale_no}/approve", summary="同意售后")
def approve_after_sale(request: Request, after_sale_no: str,
                       body: AfterSaleAuditReq | None = None,
                       ctx: dict = Ctx) -> dict:
    """同意售后。仅退款当场退钱，退货退款等买家寄回。"""
    return _envelope(request, as_svc.audit_after_sale(
        _order_repo(request), after_sale_no=after_sale_no,
        merchant_id=ctx["merchant_id"], approve=True))


@router.post("/after-sales/{after_sale_no}/reject", summary="驳回售后")
def reject_after_sale(request: Request, after_sale_no: str,
                      body: AfterSaleAuditReq, ctx: dict = Ctx) -> dict:
    """驳回必须填理由；驳回后子单会回退到申请前的状态，订单能继续正常履约。"""
    return _envelope(request, as_svc.audit_after_sale(
        _order_repo(request), after_sale_no=after_sale_no,
        merchant_id=ctx["merchant_id"], approve=False,
        reject_reason=body.reject_reason))


@router.post("/after-sales/{after_sale_no}/confirm-return", summary="确认收到退货")
def confirm_return(request: Request, after_sale_no: str,
                   body: AfterSaleReceiveReq, ctx: dict = Ctx) -> dict:
    """确认收到退货。

    退货退款 → 立即退款 + 库存回补；换货 → 旧件回仓 + 进入"待发新件"（不动钱）。
    拒收必须填理由。
    """
    return _envelope(request, as_svc.confirm_return(
        _order_repo(request), after_sale_no=after_sale_no,
        merchant_id=ctx["merchant_id"], accepted=body.accepted,
        reject_reason=body.reject_reason))


@router.post("/after-sales/{after_sale_no}/ship-exchange", summary="发出换货新件")
def ship_exchange(request: Request, after_sale_no: str,
                  body: ExchangeShipReq, ctx: dict = Ctx) -> dict:
    """发出换货：扣新 SKU 库存 → 工单完成 → 子单回到申请前状态。

    库存不足会返回 409 且不产生任何副作用（工单仍停在待发新件），
    补货后可以重试；重试不会重复扣库存。
    """
    return _envelope(request, as_svc.ship_exchange(
        _order_repo(request), after_sale_no=after_sale_no,
        merchant_id=ctx["merchant_id"],
        express_company=body.express_company, tracking_no=body.tracking_no))


# ---------------------------------------------------------------------------
# 结算单确认 / 驳回
# ---------------------------------------------------------------------------
@router.post("/settlement/bills/{bill_no}/confirm", summary="确认结算单")
def confirm_bill(request: Request, bill_no: str,
                 body: BillConfirmReq | None = None, ctx: dict = Ctx) -> dict:
    return _envelope(request, svc.confirm_bill(
        _repo(request), merchant_id=ctx["merchant_id"], bill_no=bill_no,
        note=(body.note if body else "")))


@router.post("/settlement/bills/{bill_no}/reject", summary="驳回结算单")
def reject_bill(request: Request, bill_no: str,
                body: BillConfirmReq, ctx: dict = Ctx) -> dict:
    return _envelope(request, svc.reject_bill(
        _repo(request), merchant_id=ctx["merchant_id"], bill_no=bill_no,
        reason=body.note))
