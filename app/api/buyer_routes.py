# -*- coding: utf-8 -*-
"""买家账号接口：注册 / 登录 / 我的信息。

路径前缀 /shop/auth 而不是 /auth：
  /auth 留给商家后的 /merchant/auth 类比，买家侧所有接口都在 /shop 下，
  把账号也放进来，前端只需要记住一个模块边界。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request

from app.services import buyer_service as svc

from .buyer_deps import buyer_id_of
from .buyer_schemas import BuyerLoginReq, BuyerRegisterReq
from .response import envelope as _envelope

__all__ = ["router"]

router = APIRouter(prefix="/shop/auth", tags=["买家账号"])


def _repo(request: Request):
    return request.app.state.repo


@router.post("/register", summary="买家注册")
def register(request: Request, body: BuyerRegisterReq) -> dict:
    return _envelope(request, svc.register(
        _repo(request), phone=body.phone, password=body.password,
        nickname=body.nickname,
    ))


@router.post("/login", summary="买家登录")
def login(request: Request, body: BuyerLoginReq) -> dict:
    return _envelope(request, svc.login(
        _repo(request), username=body.username, password=body.password,
    ))


@router.get("/me", summary="当前登录买家")
def me(request: Request, buyer_id: int = Depends(buyer_id_of)) -> dict:
    return _envelope(request, svc.me(_repo(request), buyer_id=buyer_id))
