# -*- coding: utf-8 -*-
"""C 端商城请求模型。"""
from __future__ import annotations

from pydantic import BaseModel, Field, field_validator

from .schemas import AddressIn

__all__ = [
    "CartAddReq", "CartQtyReq", "CartCheckedReq", "CartClearReq", "CheckoutReq",
]


class CartAddReq(BaseModel):
    sku_id: int = Field(gt=0)
    qty: int = Field(default=1, ge=1, le=999)


class CartQtyReq(BaseModel):
    qty: int = Field(ge=1, le=999)


class CartCheckedReq(BaseModel):
    checked: bool


class CartClearReq(BaseModel):
    sku_ids: list[int] = Field(min_length=1, max_length=100)


class CheckoutReq(BaseModel):
    """购物车结算。

    没有 items 字段：结算只认"购物车里勾选的"，客户端再传一份商品列表
    就会出现"结算页 3 件、实际下单 5 件"这种对不上账的订单。
    """
    client_token: str | None = Field(default=None, max_length=64,
                                     description="幂等键，不传则服务端生成")
    platform_discount: int = Field(default=0, ge=0)
    shop_discounts: dict[int, int] = Field(default_factory=dict)
    remark: str = Field(default="", max_length=255)
    address_id: int | None = Field(default=None, gt=0)
    address: AddressIn | None = None

    @field_validator("shop_discounts")
    @classmethod
    def _nonneg(cls, v: dict[int, int]) -> dict[int, int]:
        for mid, amt in v.items():
            if amt < 0:
                raise ValueError(f"店铺券金额不能为负：merchant={mid}")
        return v
