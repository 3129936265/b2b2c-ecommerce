# -*- coding: utf-8 -*-
"""平台运营后台请求模型。"""
from __future__ import annotations

from pydantic import BaseModel, Field

__all__ = [
    "PlatformLoginReq", "MerchantAuditReq", "MerchantStatusReq",
    "MerchantRateReq", "CategoryCreateReq", "CategoryUpdateReq",
]


class PlatformLoginReq(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)


class MerchantAuditReq(BaseModel):
    approve: bool = Field(description="true=通过，false=驳回（驳回必须填理由）")
    remark: str = Field(default="", max_length=255)


class MerchantStatusReq(BaseModel):
    action: str = Field(description="freeze 冻结 / unfreeze 解冻 / close 清退")
    remark: str = Field(default="", max_length=255)


class MerchantRateReq(BaseModel):
    commission_rate: str = Field(description="佣金率，字符串小数，如 0.05 表示 5%")
    settlement_cycle: int = Field(default=7, ge=1, le=90)


class CategoryCreateReq(BaseModel):
    parent_id: int = Field(default=0, ge=0)
    name: str = Field(min_length=1, max_length=64)
    sort: int = Field(default=0, ge=0, le=9999)
    commission_rate: str | None = Field(default=None, max_length=8)


class CategoryUpdateReq(BaseModel):
    """字段全可选：只传要改的那几个。

    不做"整条覆盖"：类目名和佣金率往往由不同的人维护，
    整条覆盖会让 A 改佣金率时把 B 刚改的名字改回去。
    """
    name: str | None = Field(default=None, min_length=1, max_length=64)
    sort: int | None = Field(default=None, ge=0, le=9999)
    status: int | None = Field(default=None, ge=0, le=1)
    commission_rate: str | None = Field(default=None, max_length=8)
