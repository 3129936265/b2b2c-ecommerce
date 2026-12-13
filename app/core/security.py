# -*- coding: utf-8 -*-
"""密码哈希与令牌签发。

为什么用标准库 pbkdf2_hmac 而不上 passlib：
  - passlib 1.7.4 与 bcrypt 4.x 存在 `__about__` 属性兼容告警，属于长期噪音
  - pbkdf2_sha256 是 NIST 推荐算法，hashlib 内置，零依赖，格式与 001 DDL 的
    字段注释（pbkdf2_sha256$iterations$salt$hash）完全一致
  - 校验用 hmac.compare_digest，天然抗时序攻击

迭代次数取 210000（OWASP 2023 对 PBKDF2-HMAC-SHA256 的建议值）。
测试里会调低到 1000，否则每次登录 60ms 会让用例变慢。
"""
from __future__ import annotations

import hashlib
import hmac
import os
from datetime import datetime, timedelta, timezone

import jwt

from app.core.config import settings

__all__ = ["hash_password", "verify_password", "issue_token", "decode_token",
           "TokenError", "PBKDF2_ITERATIONS"]

PBKDF2_ITERATIONS = int(os.getenv("PBKDF2_ITERATIONS", "210000"))
_ALGO = "pbkdf2_sha256"


class TokenError(Exception):
    """令牌无效/过期。调用方映射成 401。"""


def hash_password(password: str, *, iterations: int | None = None) -> str:
    if not password or len(password) < 6:
        raise ValueError("密码长度不能少于 6 位")
    it = iterations or PBKDF2_ITERATIONS
    salt = os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, it)
    return f"{_ALGO}${it}${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    """恒定时间比较。格式非法直接返回 False，不抛异常。"""
    try:
        algo, it_s, salt_s, hash_s = stored.split("$")
        if algo != _ALGO:
            return False
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                                 bytes.fromhex(salt_s), int(it_s))
    except (ValueError, AttributeError):
        return False
    return hmac.compare_digest(dk.hex(), hash_s)


def issue_token(*, user_id: int, user_type: int, merchant_id: int = 0,
                ttl_minutes: int | None = None) -> str:
    now = datetime.now(timezone.utc)
    ttl = ttl_minutes or settings.jwt_expire_minutes
    payload = {
        "sub": str(user_id),
        "ut": int(user_type),
        "mid": int(merchant_id),
        "typ": "access",
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=ttl)).timestamp()),
    }
    return jwt.encode(payload, settings.jwt_secret, algorithm="HS256")


def decode_token(token: str) -> dict:
    try:
        payload = jwt.decode(token, settings.jwt_secret, algorithms=["HS256"])
    except jwt.ExpiredSignatureError as e:
        raise TokenError("登录已过期，请重新登录") from e
    except jwt.InvalidTokenError as e:
        raise TokenError("令牌无效") from e
    if payload.get("typ") != "access":
        raise TokenError("令牌类型不正确")
    return payload
