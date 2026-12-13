# -*- coding: utf-8 -*-
"""HTTP 请求/响应模型（Pydantic v2）。

金额一律整数分，不接受浮点——浮点在金额上迟早出问题。
"""
from __future__ import annotations

from typing import Any, Generic, TypeVar

from pydantic import BaseModel, Field, field_validator

__all__ = [
    "OrderItemReq", "OrderCreateReq", "SubOrderVO", "OrderItemVO",
    "OrderVO", "StockVO", "ApiResp",
    "AddressIn", "AddressCreateReq", "AddressUpdateReq", "AddressVO",
    "FlashOrderReq",
]

T = TypeVar("T")


class OrderItemReq(BaseModel):
    sku_id: int = Field(gt=0, description="SKU ID")
    qty: int = Field(gt=0, le=9999, description="购买数量")

    @field_validator("qty")
    @classmethod
    def _qty_positive(cls, v: int) -> int:
        if v <= 0:
            raise ValueError("数量必须为正")
        return v


class AddressIn(BaseModel):
    """收货地址入参。下单与地址簿共用同一套校验（见 address_service）。"""
    receiver_name: str = Field(min_length=1, max_length=64, description="收件人")
    phone: str = Field(min_length=6, max_length=32, description="手机号")
    province: str = Field(min_length=1, max_length=32)
    city: str = Field(min_length=1, max_length=32)
    district: str = Field(default="", max_length=32)
    detail: str = Field(min_length=3, max_length=255, description="街道门牌")


class FlashOrderReq(BaseModel):
    """秒杀下单。

    刻意**不接收 price**：价格永远以活动配置为准。
    一旦接口能传价格，就等于把"999 元写成 999 分"的开关交给了客户端。
    """
    sku_id: int = Field(gt=0)
    qty: int = Field(default=1, gt=0, le=99, description="购买数量")
    client_token: str = Field(min_length=1, max_length=64,
                              description="幂等键。抢购场景必须由客户端生成，重试不要换 token")
    address_id: int | None = Field(default=None, gt=0)
    address: AddressIn | None = Field(default=None)


class AddressCreateReq(AddressIn):
    is_default: bool = False


class AddressUpdateReq(AddressIn):
    """改地址。is_default 三态：不传 = 保持原值，true/false = 显式设置。"""
    is_default: bool | None = None


class AddressVO(AddressIn):
    address_id: int
    full_address: str
    is_default: bool = False
    created_at: str | None = None


class AfterSaleItemReq(BaseModel):
    """按件退款的一行：退哪个 SKU、退几件。

    只收 sku_id + qty，不收金额 —— 金额必须由系统按行金额分摊算，
    买家自己填金额就成了"想退多少退多少"，超退挡不住。
    """
    sku_id: int = Field(gt=0)
    qty: int = Field(gt=0, le=9999, description="本次退件数")


class AfterSaleApplyReq(BaseModel):
    """售后申请。两种退法：只传 amount（按金额）/ 只传 items（按件）。

    都不传 = 全额退，这也是最常见的路径。
    """
    sub_order_no: str = Field(min_length=1, max_length=32)
    type: int = Field(default=1, ge=1, le=3,
                      description="1仅退款 2退货退款 3换货")
    amount: int | None = Field(default=None, gt=0, description="退款金额（分），不传=全额")
    items: list[AfterSaleItemReq] | None = Field(
        default=None, max_length=50,
        description="按件退：指定退哪几件，金额由系统计算，不能与 amount 同传")
    exchange_sku_id: int | None = Field(
        default=None, gt=0, description="换货：要换成哪个 SKU（type=3 必填）")
    exchange_qty: int | None = Field(
        default=None, gt=0, le=999, description="换货件数，必须与被换件数一致")
    reason_code: str = Field(default="", max_length=32)
    reason_text: str = Field(default="", max_length=500)
    description: str = Field(default="", max_length=1000)


class AfterSaleAuditReq(BaseModel):
    """商家审核。驳回理由必填——买家看不到理由就只能找客服。"""
    reject_reason: str = Field(default="", max_length=500)


class AfterSaleReturnReq(BaseModel):
    company: str = Field(min_length=1, max_length=64)
    return_no: str = Field(min_length=1, max_length=64)


class AfterSaleReceiveReq(BaseModel):
    accepted: bool = True
    reject_reason: str = Field(default="", max_length=500)


class ExchangeShipReq(BaseModel):
    """商家发出换货新件。物流必须填：买家要能查到东西在哪。"""
    express_company: str = Field(min_length=1, max_length=64)
    tracking_no: str = Field(min_length=1, max_length=64)


class BillConfirmReq(BaseModel):
    note: str = Field(default="", max_length=255)


class OrderCreateReq(BaseModel):
    items: list[OrderItemReq] = Field(min_length=1, max_length=50)
    platform_discount: int = Field(default=0, ge=0, description="平台券总额（分）")
    shop_discounts: dict[int, int] = Field(default_factory=dict,
                                           description="店铺券：{merchant_id: 金额(分)}")
    client_token: str | None = Field(default=None, max_length=64,
                                     description="客户端幂等键，不传则服务端生成")
    remark: str = Field(default="", max_length=255)
    address_id: int | None = Field(default=None, gt=0,
                                   description="地址簿 ID；与 address 二选一")
    address: AddressIn | None = Field(default=None, description="直接下单用的临时地址")

    @field_validator("shop_discounts")
    @classmethod
    def _shop_discounts_nonneg(cls, v: dict[int, int]) -> dict[int, int]:
        for mid, amt in v.items():
            if amt < 0:
                raise ValueError(f"店铺券金额不能为负：merchant={mid}")
        return v


class OrderItemVO(BaseModel):
    sku_id: int
    title: str
    spec: str
    image: str = ""
    unit_price: int
    qty: int
    discount: int
    amount: int


class SubOrderVO(BaseModel):
    sub_order_no: str
    # 子单状态必须给前端：父单只有"已发货"，买家逐个确认收货后父单还是 40，
    # 前端没有子单状态就没法判断"这一单还能不能收货"
    status: int = 0
    status_name: str = ""
    merchant_id: int
    goods_amount: int
    discount_amount: int
    freight_amount: int
    pay_amount: int
    commission_rate: str
    commission_amount: int
    merchant_receivable: int
    items: list[OrderItemVO]


class OrderVO(BaseModel):
    order_no: str
    buyer_id: int
    status: int
    status_name: str
    goods_amount: int
    discount_amount: int
    freight_amount: int
    pay_amount: int
    expire_at: str
    created_at: str
    sub_orders: list[SubOrderVO]
    receiver: dict | None = None
    idempotent_hit: bool = False


class StockVO(BaseModel):
    sku_id: int
    title: str
    price: int
    total: int
    locked: int
    sold: int
    available: int


class ApiResp(BaseModel, Generic[T]):
    code: int = 0
    msg: str = "ok"
    data: T | None = None
    request_id: str = ""

    @staticmethod
    def ok(data: Any, request_id: str = "") -> dict:
        return {"code": 0, "msg": "ok", "data": data, "request_id": request_id}
