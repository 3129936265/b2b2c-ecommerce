# -*- coding: utf-8 -*-
"""收货地址：地址簿 + 下单快照。

两条铁律：
  1. 下单只在**下单那一刻**读一次地址簿，之后所有查询走 order_receiver 快照。
     买家事后改地址簿/删地址，历史订单的收件人必须原样不变——这是交易凭证。
  2. 地址簿的每次读写都带 buyer_id 过滤，读不到就当不存在（404），不暴露他人地址。
"""
from __future__ import annotations

import re

from app.core.errors import NotFound, ParamError
from app.repository.base import AddressRecord, Receiver

__all__ = [
    "validate_receiver", "receiver_from_payload", "resolve_receiver",
    "add_address", "list_addresses", "delete_address", "update_address",
    "address_to_vo",
]

_NAME_MAX = 64
_PHONE_MAX = 32
_REGION_MAX = 32
_DETAIL_MAX = 255

# 中国大陆手机号；其它情况（国际号码/固话）只做长度与字符校验，不硬卡格式
_CN_MOBILE = re.compile(r"^1[3-9]\d{9}$")
_PHONE_CHARS = re.compile(r"^[0-9+\- ]+$")


def _clean(value: str | None, *, field: str, required: bool, max_len: int) -> str:
    v = (value or "").strip()
    if not v and required:
        raise ParamError(msg=f"{field}不能为空")
    if len(v) > max_len:
        raise ParamError(msg=f"{field}过长（最多 {max_len} 字）")
    return v


def validate_receiver(
    *,
    receiver_name: str | None,
    phone: str | None,
    province: str | None,
    city: str | None,
    district: str | None = "",
    detail: str | None = "",
) -> Receiver:
    """入参一律先清洗再校验：空白字符是前端最常见的脏数据来源。"""
    name = _clean(receiver_name, field="收件人", required=True, max_len=_NAME_MAX)
    tel = _clean(phone, field="手机号", required=True, max_len=_PHONE_MAX)
    tel = tel.replace(" ", "")
    if not _PHONE_CHARS.match(tel):
        raise ParamError(msg="手机号只能包含数字、+、-")
    if len(tel.replace("+86", "")) < 6:
        raise ParamError(msg="手机号长度不合法")
    if len(tel) == 11 and not _CN_MOBILE.match(tel):
        raise ParamError(msg="手机号格式不正确")
    prov = _clean(province, field="省份", required=True, max_len=_REGION_MAX)
    cty = _clean(city, field="城市", required=True, max_len=_REGION_MAX)
    dist = _clean(district, field="区县", required=False, max_len=_REGION_MAX)
    det = _clean(detail, field="详细地址", required=True, max_len=_DETAIL_MAX)
    if len(det) < 3:
        raise ParamError(msg="详细地址太短")
    return Receiver(receiver_name=name, phone=tel, province=prov,
                    city=cty, district=dist, detail=det)


def receiver_from_payload(payload: dict) -> Receiver:
    return validate_receiver(
        receiver_name=payload.get("receiver_name"),
        phone=payload.get("phone"),
        province=payload.get("province"),
        city=payload.get("city"),
        district=payload.get("district", ""),
        detail=payload.get("detail"),
    )


def resolve_receiver(repo, *, buyer_id: int, address_id: int) -> Receiver:
    """按地址簿 ID 取快照来源。别人的地址一律 404（不暴露存在性）。"""
    addr = repo.get_address(address_id, buyer_id)
    if addr is None:
        raise NotFound(msg="收货地址不存在")
    return addr.to_receiver()


def add_address(repo, *, buyer_id: int, payload: dict) -> dict:
    data = receiver_from_payload(payload)
    is_default = bool(payload.get("is_default", False))
    # 第一条地址自动设为默认，否则用户下单时默认地址永远为空
    if not repo.list_addresses(buyer_id):
        is_default = True
    new_id = repo.add_address(
        AddressRecord(
            buyer_id=buyer_id,
            receiver_name=data.receiver_name,
            phone=data.phone,
            province=data.province,
            city=data.city,
            district=data.district,
            detail=data.detail,
            is_default=is_default,
        )
    )
    addr = repo.get_address(new_id, buyer_id)
    if addr is None:                      # 理论上不可能，防御性处理
        raise NotFound(msg="地址创建后读取失败")
    return address_to_vo(addr)


def list_addresses(repo, *, buyer_id: int) -> list[dict]:
    return [address_to_vo(a) for a in repo.list_addresses(buyer_id)]


def delete_address(repo, *, buyer_id: int, address_id: int) -> None:
    if not repo.delete_address(address_id, buyer_id):
        raise NotFound(msg="收货地址不存在")


def update_address(repo, *, buyer_id: int, address_id: int, payload: dict) -> dict:
    """整条覆盖。先校验归属再改，别人的地址一律 404。"""
    old = repo.get_address(address_id, buyer_id)
    if old is None:
        raise NotFound(msg="收货地址不存在")
    data = receiver_from_payload(payload)
    # is_default 是三态：None=保持原值（避免"只改门牌号，默认地址却丢了"），
    # True/False=显式设置
    raw_default = payload.get("is_default")
    is_default = old.is_default if raw_default is None else bool(raw_default)
    ok = repo.update_address(
        AddressRecord(
            buyer_id=buyer_id,
            receiver_name=data.receiver_name,
            phone=data.phone,
            province=data.province,
            city=data.city,
            district=data.district,
            detail=data.detail,
            is_default=is_default,
            address_id=address_id,
        )
    )
    if not ok:                            # 并发删除导致的更新落空
        raise NotFound(msg="收货地址不存在")
    updated = repo.get_address(address_id, buyer_id)
    if updated is None:
        raise NotFound(msg="收货地址不存在")
    return address_to_vo(updated)


def address_to_vo(a: AddressRecord) -> dict:
    return {
        "address_id": a.address_id,
        "receiver_name": a.receiver_name,
        "phone": a.phone,
        "province": a.province,
        "city": a.city,
        "district": a.district,
        "detail": a.detail,
        "full_address": f"{a.province}{a.city}{a.district}{a.detail}",
        "is_default": a.is_default,
        "created_at": a.created_at.isoformat(timespec="seconds") if a.created_at else None,
    }
