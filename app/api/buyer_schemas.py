# -*- coding: utf-8 -*-
"""买家账号请求体。

手机号即账号：App 端不给"用户名"，登录就是手机号 + 密码。
校验放在服务层（格式、长度、是否已注册），这里只声明字段类型。
"""
from __future__ import annotations

from pydantic import BaseModel

__all__ = ["BuyerRegisterReq", "BuyerLoginReq"]


class BuyerRegisterReq(BaseModel):
    phone: str
    password: str
    nickname: str = ""


class BuyerLoginReq(BaseModel):
    username: str          # 手机号
    password: str
