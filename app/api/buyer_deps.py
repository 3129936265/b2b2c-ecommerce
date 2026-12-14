# -*- coding: utf-8 -*-
"""买家身份解析（C 端统一入口）。

两种来源，优先级明确：

1. `Authorization: Bearer <token>` —— 买家自己登录拿到的 JWT，`ut=1`。
   这是唯一的正式通道，身份只从 token 的 `sub` 取，客户端无法指定。
2. `X-Buyer-Id: <int>` —— 纯兼容通道，本地演示和历史脚本用。
   它没有任何凭据校验，改个数字就是别人的账号，所以受
   `settings.allow_header_buyer_id` 控制，生产环境必须关闭
   （配置闸门会强制，见 Settings.production_problems）。

为什么不做成"token 优先、头兜底"以外的东西：
  两者同时出现时以 token 为准，头被忽略——否则攻击者只要多带一个头，
  就能把已登录的身份顶掉。
"""
from __future__ import annotations

from fastapi import Header

from app.core.config import settings
from app.core.errors import Forbidden, NotFound, ParamError, Unauthorized
from app.core.security import TokenError, decode_token

__all__ = ["buyer_id_of", "optional_buyer_id", "USER_TYPE_BUYER"]

USER_TYPE_BUYER = 1


def _from_token(token: str) -> int:
    try:
        payload = decode_token(token)
    except TokenError as e:
        raise Unauthorized(msg=str(e)) from e

    # 商家(2)/平台(3) 的 token 不能当买家凭证：两者权限面完全不同，
    # 商家 token 里的 mid 若被当成 buyer_id 用，等于跨角色提权。
    if int(payload.get("ut") or 0) != USER_TYPE_BUYER:
        raise Forbidden(msg="该令牌不是买家账号，请使用买家登录")
    user_id = int(payload.get("sub") or 0)
    if user_id <= 0:
        raise Unauthorized(msg="令牌缺少用户标识")
    return user_id


def _from_header(raw: str) -> int:
    if not settings.allow_header_buyer_id:
        raise Unauthorized(msg="当前环境不接受 X-Buyer-Id，请先登录后再操作")
    try:
        buyer_id = int(raw)
    except ValueError as e:
        raise ParamError(msg="X-Buyer-Id 必须是整数") from e
    if buyer_id <= 0:
        raise ParamError(msg="X-Buyer-Id 非法")
    return buyer_id


def buyer_id_of(
    authorization: str | None = Header(default=None, alias="Authorization"),
    x_buyer_id: str | None = Header(default=None, alias="X-Buyer-Id"),
) -> int:
    if authorization:
        parts = authorization.split()
        if len(parts) != 2 or parts[0].lower() != "bearer":
            raise Unauthorized(msg="Authorization 格式应为 Bearer <token>")
        return _from_token(parts[1])
    if x_buyer_id:
        return _from_header(x_buyer_id)
    raise Unauthorized(msg="请先登录：请求头携带 Authorization: Bearer <token>")


def optional_buyer_id(
    authorization: str | None = Header(default=None, alias="Authorization"),
    x_buyer_id: str | None = Header(default=None, alias="X-Buyer-Id"),
) -> int | None:
    """可选身份：活动列表这类公开接口用。

    没带凭证也照常返回数据（只是没有"我已买几件"这类个性化字段），
    带了就必须合法——无效 token 仍然报 401，不能悄悄降级成匿名。
    """
    if authorization or x_buyer_id:
        return buyer_id_of(authorization, x_buyer_id)
    return None
