# -*- coding: utf-8 -*-
"""买家账号：注册 / 登录 / 我的信息。

买家与商家、平台共用 `users` 表，靠 `user_type` 分域（1 买家 / 2 商家 / 3 平台），
唯一键是 (username, user_type)，所以买家的手机号不会和商家账号撞。

登录失败统一返回「手机号或密码错误」：分开提示等于送给撞库者一个手机号字典。
"""
from __future__ import annotations

from app.core.errors import Conflict, Forbidden, NotFound, ParamError
from app.core.security import hash_password, issue_token, verify_password

__all__ = ["register", "login", "me", "USER_TYPE_BUYER"]

USER_TYPE_BUYER = 1


def _check_phone(phone: str) -> str:
    p = (phone or "").strip()
    if not (len(p) == 11 and p.isdigit() and p[0] == "1"):
        raise ParamError(msg="手机号格式不正确（11 位数字，以 1 开头）")
    return p


def _check_password(password: str) -> str:
    if not password or len(password) < 6:
        raise ParamError(msg="密码长度不能少于 6 位")
    return password


def _require_repo(repo) -> None:
    if repo is None or not hasattr(repo, "find_user"):
        raise ParamError(msg="当前仓储不支持买家账号（内存模式仅用于演示下单链路）")


def register(repo, *, phone: str, password: str, nickname: str = "") -> dict:
    _require_repo(repo)
    phone = _check_phone(phone)
    _check_password(password)

    if repo.find_user(phone, USER_TYPE_BUYER) is not None:
        # 这里可以明确说"已注册"：注册接口本来就能枚举手机号，
        # 登录接口才必须模糊化。
        raise Conflict(msg="该手机号已注册，请直接登录")

    user = repo.create_buyer(
        phone=phone,
        password_hash=hash_password(password),
        nickname=(nickname or "").strip() or f"买家{phone[-4:]}",
    )
    if user is None:
        # 并发注册同一手机号撞了唯一键（预检查只是为了让正常路径提示更友好）
        raise Conflict(msg="该手机号已注册，请直接登录")
    token = issue_token(user_id=int(user["id"]), user_type=USER_TYPE_BUYER)
    # 与 login 保持同一组字段：前端拿两处的 user 应当可以互相替换
    return {"token": token, "token_type": "Bearer",
            "user": {"user_id": user["id"], "user_no": user["user_no"],
                     "username": user["username"], "nickname": user["nickname"]}}


def login(repo, *, username: str, password: str) -> dict:
    _require_repo(repo)
    if not username or not password:
        raise ParamError(msg="手机号和密码不能为空")

    user = repo.find_user(username.strip(), USER_TYPE_BUYER)
    if user is None or not verify_password(password, user["password_hash"]):
        raise Forbidden(msg="手机号或密码错误")
    if int(user["status"]) != 1:
        raise Forbidden(msg="账号已被禁用")

    token = issue_token(user_id=int(user["id"]), user_type=USER_TYPE_BUYER)
    return {
        "token": token,
        "token_type": "Bearer",
        "user": {"user_id": user["id"], "user_no": user["user_no"],
                 "username": user["username"], "nickname": user["nickname"]},
    }


def me(repo, *, buyer_id: int) -> dict:
    _require_repo(repo)
    user = repo.get_user(buyer_id, USER_TYPE_BUYER)
    if user is None:
        # token 里的人是真实存在的；查不到说明库被清过或账号已删
        raise NotFound(msg="账号不存在")
    return {"user_id": user["id"], "user_no": user["user_no"],
            "username": user["username"], "nickname": user["nickname"],
            "phone": user["phone"], "status": user["status"]}
