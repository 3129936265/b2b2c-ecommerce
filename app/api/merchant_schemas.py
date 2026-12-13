# -*- coding: utf-8 -*-
"""商家后台请求模型。金额一律整数分。"""
from __future__ import annotations

from pydantic import BaseModel, Field, field_validator

__all__ = [
    "LoginReq", "SkuCreateReq", "ProductCreateReq", "ProductUpdateReq",
    "StatusReq", "SkuUpdateReq", "SkuStatusReq", "StockSetReq", "WarningReq",
    "ShipReq",
]


class LoginReq(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)


class SkuCreateReq(BaseModel):
    spec_text: str = Field(min_length=1, max_length=120, description="规格描述，如 黑色/L")
    price: int = Field(ge=0, description="售价（分）")
    market_price: int = Field(default=0, ge=0, description="划线价（分）")
    stock: int = Field(default=0, ge=0, le=10_000_000)
    warning_qty: int = Field(default=5, ge=0, le=100_000)
    image: str = Field(default="", max_length=255)

    @field_validator("market_price")
    @classmethod
    def _market_ge_price(cls, v: int) -> int:
        return v


class ProductCreateReq(BaseModel):
    title: str = Field(min_length=1, max_length=255)
    subtitle: str = Field(default="", max_length=255)
    main_image: str = Field(default="", max_length=255)
    detail: str = Field(default="", max_length=200_000)
    category_id: int = Field(gt=0)
    status: int = Field(default=0, description="0 草稿 / 2 上架 / 3 下架")
    skus: list[SkuCreateReq] = Field(min_length=1, max_length=50)


class ProductUpdateReq(BaseModel):
    title: str | None = Field(default=None, max_length=255)
    subtitle: str | None = Field(default=None, max_length=255)
    main_image: str | None = Field(default=None, max_length=255)
    detail: str | None = Field(default=None, max_length=200_000)
    category_id: int | None = Field(default=None, gt=0)


class StatusReq(BaseModel):
    status: int


class SkuStatusReq(BaseModel):
    status: int = Field(description="0 停用 / 1 启用")


class SkuUpdateReq(BaseModel):
    price: int | None = Field(default=None, ge=0)
    market_price: int | None = Field(default=None, ge=0)
    spec_text: str | None = Field(default=None, max_length=120)
    image: str | None = Field(default=None, max_length=255)


class StockSetReq(BaseModel):
    total: int = Field(ge=0, le=10_000_000, description="设置后的总库存（不是增量）")
    reason: str = Field(default="", max_length=255)


class WarningReq(BaseModel):
    warning_qty: int = Field(ge=0, le=100_000)


class ShipReq(BaseModel):
    express_company: str = Field(min_length=1, max_length=64, description="快递公司编码")
    tracking_no: str = Field(min_length=1, max_length=64, description="运单号")
    remark: str = Field(default="", max_length=255)
