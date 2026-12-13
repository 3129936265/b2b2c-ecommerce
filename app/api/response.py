# -*- coding: utf-8 -*-
"""统一响应封装。

所有接口的返回结构固定为 {code, msg, data, request_id}，
前端只需要处理一种结构，不用按接口分辨 HTTP 状态码 + 裸 JSON + 错误体三种形态。
"""
from __future__ import annotations

import uuid
from typing import Any

from fastapi import Request

__all__ = ["request_id", "envelope"]


def request_id(request: Request) -> str:
    return request.headers.get("X-Request-Id") or f"req_{uuid.uuid4().hex[:16]}"


def envelope(request: Request, data: Any, code: int = 0, msg: str = "ok") -> dict:
    return {"code": code, "msg": msg, "data": data, "request_id": request_id(request)}
