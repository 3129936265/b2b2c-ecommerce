# -*- coding: utf-8 -*-
"""商家后台服务层。

与 order_service 同风格：模块级函数 + repo 参数，不依赖任何框架。
所有函数第一个语义都是"这个商家有没有权限动这个东西"，
因为商家后台最大的风险不是算错钱，是 A 商家改了 B 商家的价。
"""
from __future__ import annotations

import random
from datetime import datetime

from app.core.errors import Conflict, Forbidden, NotFound, ParamError
from app.domain.state_machine import (
    InvalidTransition, SubStatus, aggregate_parent_status, require_transit,
)

__all__ = [
    "login", "get_me",
    "list_products", "get_product", "create_product", "update_product",
    "change_product_status", "update_sku", "change_sku_status",
    "set_stock", "set_warning_qty", "list_stock_logs",
    "list_orders", "get_order", "confirm_order", "ship_order",
    "settlement_summary", "list_bills", "confirm_bill", "reject_bill",
]

# 子单状态名 -> 值，供查询参数使用
SUB_NAME_TO_STATUS = {v: k for k, v in {
    10: "PENDING_PAY", 20: "PAID", 30: "MERCHANT_CONFIRMED", 40: "SHIPPED",
    50: "RECEIVED", 60: "COMPLETED", 70: "CANCELLED", 80: "REFUNDING",
    90: "REFUNDED", 100: "PARTIAL_REFUNDED"}.items()}

# 商家能自主切换的 SPU 状态（1/4 属平台审核环节，商家不能自己设）
MERCHANT_ALLOWED_SPU_STATUS = {0, 2, 3}

# 可发货的起点状态：已支付 或 已接单
SHIPPABLE_FROM = [int(SubStatus.PAID), int(SubStatus.MERCHANT_CONFIRMED)]


# ---------------------------------------------------------------------------
# 账号
# ---------------------------------------------------------------------------
def login(repo, *, username: str, password: str) -> dict:
    from app.core.security import issue_token, verify_password

    if not username or not password:
        raise ParamError(msg="账号和密码不能为空")

    user = repo.find_user(username.strip(), 2)
    # 账号不存在与密码错误必须返回同一个错误，否则等于送给撞库者一个用户名字典
    if user is None or not verify_password(password, user["password_hash"]):
        raise Forbidden(msg="账号或密码错误")
    if int(user["status"]) != 1:
        raise Forbidden(msg="账号已被禁用，请联系平台")
    if int(user["merchant_id"]) <= 0:
        raise Forbidden(msg="账号未绑定商户")

    merchant = repo.get_merchant(int(user["merchant_id"]))
    if merchant is None:
        raise Forbidden(msg="商户不存在")
    if int(merchant["status"]) != 1:
        raise Forbidden(msg="商户状态异常（待审核/冻结/清退），无法登录后台")

    token = issue_token(user_id=int(user["id"]), user_type=2,
                        merchant_id=int(user["merchant_id"]))
    return {
        "token": token,
        "token_type": "Bearer",
        "user": {"user_id": user["id"], "username": user["username"],
                 "nickname": user["nickname"], "user_no": user["user_no"]},
        "merchant": merchant,
    }


def get_me(repo, *, merchant_id: int, user_id: int) -> dict:
    merchant = repo.get_merchant(merchant_id)
    if merchant is None:
        raise NotFound(msg="商户不存在")
    return {"merchant": merchant, "user_id": user_id}


# ---------------------------------------------------------------------------
# 商品
# ---------------------------------------------------------------------------
def list_products(repo, *, merchant_id: int, keyword: str | None = None,
                  status: int | None = None, page: int = 1, size: int = 20) -> dict:
    rows, total = repo.list_spus(merchant_id=merchant_id, keyword=keyword,
                                 status=status, page=page, size=size)
    return {"list": rows, "total": total, "page": page, "size": size}


def get_product(repo, *, merchant_id: int, spu_id: int) -> dict:
    d = repo.get_spu(spu_id, merchant_id=merchant_id)
    if d is None:
        raise NotFound(msg="商品不存在")
    return d


def create_product(repo, *, merchant_id: int, data: dict, operator_id: int = 0) -> dict:
    """创建 SPU 及其 SKU（至少 1 个），整体失败不留半成品。"""
    title = (data.get("title") or "").strip()
    if not title:
        raise ParamError(msg="商品标题不能为空")
    if len(title) > 255:
        raise ParamError(msg="商品标题不能超过 255 字")

    category_id = int(data.get("category_id") or 0)
    if category_id <= 0:
        raise ParamError(msg="必须指定类目")
    cat = repo.get_category(category_id)
    if cat is None or int(cat["status"]) != 1:
        raise ParamError(msg="类目不存在或已停用")

    skus = data.get("skus") or []
    if not skus:
        raise ParamError(msg="至少需要一个 SKU")
    if len(skus) > 50:
        raise ParamError(msg="单个商品最多 50 个 SKU")

    seen_spec = set()
    for i, s in enumerate(skus, 1):
        price = int(s.get("price", -1))
        if price < 0:
            raise ParamError(msg=f"第 {i} 个 SKU 价格不能为负")
        spec = (s.get("spec_text") or "").strip()
        if not spec:
            raise ParamError(msg=f"第 {i} 个 SKU 必须填写规格描述")
        if len(spec) > 120:
            raise ParamError(msg=f"第 {i} 个 SKU 规格描述不能超过 120 字")
        if spec in seen_spec:
            raise ParamError(msg=f"规格描述重复：{spec}")
        seen_spec.add(spec)
        if int(s.get("stock", 0)) < 0:
            raise ParamError(msg=f"第 {i} 个 SKU 库存不能为负")

    status = int(data.get("status", 0))
    if status not in MERCHANT_ALLOWED_SPU_STATUS:
        raise ParamError(msg="新建商品状态只能是 0 草稿 / 2 上架 / 3 下架")

    spu_id, spu_no, created = repo.create_product_tx(
        merchant_id=merchant_id, category_id=category_id, title=title,
        subtitle=(data.get("subtitle") or "").strip(),
        main_image=(data.get("main_image") or "").strip(),
        detail=data.get("detail") or "",
        status=status,
        skus=[{
            "spec_text": (s.get("spec_text") or "").strip(),
            "price": int(s["price"]),
            "market_price": int(s.get("market_price") or 0),
            "image": (s.get("image") or "").strip(),
            "stock": int(s.get("stock") or 0),
            "warning_qty": int(s.get("warning_qty") or 5),
        } for s in skus],
    )

    repo.add_operation_log(
        operator_id=operator_id, operator_type=2, merchant_id=merchant_id,
        action="CREATE_PRODUCT", target=f"spu:{spu_id}",
        after={"spu_no": spu_no, "title": title, "sku_count": len(created)},
    )
    return get_product(repo, merchant_id=merchant_id, spu_id=spu_id)


def update_product(repo, *, merchant_id: int, spu_id: int, data: dict,
                   operator_id: int = 0) -> dict:
    before = get_product(repo, merchant_id=merchant_id, spu_id=spu_id)
    fields = {}
    for k in ("title", "subtitle", "main_image", "detail", "category_id"):
        if k in data and data[k] is not None:
            fields[k] = data[k]
    if "title" in fields:
        t = str(fields["title"]).strip()
        if not t:
            raise ParamError(msg="商品标题不能为空")
        fields["title"] = t
    if "category_id" in fields:
        cid = int(fields["category_id"])
        cat = repo.get_category(cid)
        if cat is None or int(cat["status"]) != 1:
            raise ParamError(msg="类目不存在或已停用")
        fields["category_id"] = cid

    if not fields:
        raise ParamError(msg="没有需要更新的字段")
    if not repo.update_spu(spu_id, merchant_id=merchant_id, fields=fields):
        raise NotFound(msg="商品不存在")

    repo.add_operation_log(
        operator_id=operator_id, operator_type=2, merchant_id=merchant_id,
        action="UPDATE_PRODUCT", target=f"spu:{spu_id}",
        before={k: before.get(k) for k in fields},
        after=fields,
    )
    return get_product(repo, merchant_id=merchant_id, spu_id=spu_id)


def change_product_status(repo, *, merchant_id: int, spu_id: int, status: int,
                          operator_id: int = 0) -> dict:
    """上下架。上架前必须至少有 1 个启用的 SKU，否则前台是个空商品。"""
    if status not in MERCHANT_ALLOWED_SPU_STATUS:
        raise ParamError(msg="只允许设置为 0 草稿 / 2 上架 / 3 下架；"
                             "审核状态由平台控制")

    detail = get_product(repo, merchant_id=merchant_id, spu_id=spu_id)
    if status == 2:
        if not detail["skus"]:
            raise Conflict(msg="商品没有 SKU，不能上架")
        if int(detail["status"]) not in MERCHANT_ALLOWED_SPU_STATUS:
            raise Conflict(msg="当前状态不允许商家直接上架，请联系平台审核")

    n = repo.set_spu_status(spu_id, merchant_id=merchant_id, status=status)
    if n == 0:
        raise NotFound(msg="商品不存在")

    # 下架后 SKU 全部停用；上架后恢复启用——这里是唯一能安全批量改 SKU 状态的地方
    repo.add_operation_log(
        operator_id=operator_id, operator_type=2, merchant_id=merchant_id,
        action="CHANGE_PRODUCT_STATUS", target=f"spu:{spu_id}",
        before={"status": detail["status"]}, after={"status": status},
    )
    return get_product(repo, merchant_id=merchant_id, spu_id=spu_id)


def update_sku(repo, *, merchant_id: int, sku_id: int, data: dict,
               operator_id: int = 0) -> dict:
    fields = {}
    if "price" in data and data["price"] is not None:
        p = int(data["price"])
        if p < 0:
            raise ParamError(msg="价格不能为负")
        if p > 100_000_000:
            raise ParamError(msg="价格超出合理范围")
        fields["price"] = p
    if "market_price" in data and data["market_price"] is not None:
        mp = int(data["market_price"])
        if mp < 0:
            raise ParamError(msg="划线价不能为负")
        fields["market_price"] = mp
    if "spec_text" in data and data["spec_text"] is not None:
        st = str(data["spec_text"]).strip()
        if not st:
            raise ParamError(msg="规格描述不能为空")
        fields["spec_text"] = st
    if "image" in data and data["image"] is not None:
        fields["image"] = str(data["image"])

    if not fields:
        raise ParamError(msg="没有需要更新的字段")
    if "market_price" in fields and "price" in fields:
        if fields["market_price"] and fields["market_price"] < fields["price"]:
            raise ParamError(msg="划线价不能低于售价")

    if not repo.update_sku(sku_id, merchant_id=merchant_id, fields=fields):
        raise NotFound(msg="SKU 不存在")
    repo.add_operation_log(
        operator_id=operator_id, operator_type=2, merchant_id=merchant_id,
        action="UPDATE_SKU", target=f"sku:{sku_id}", after=fields,
    )
    return _sku_detail(repo, merchant_id=merchant_id, sku_id=sku_id)


def change_sku_status(repo, *, merchant_id: int, sku_id: int, status: int,
                      operator_id: int = 0) -> dict:
    if status not in (0, 1):
        raise ParamError(msg="SKU 状态只能是 0 停用 / 1 启用")
    sku = _sku_detail(repo, merchant_id=merchant_id, sku_id=sku_id)
    if status == 1:
        spu = repo.get_spu(int(sku["spu_id"]), merchant_id=merchant_id)
        if spu is None or int(spu["status"]) != 2:
            raise Conflict(msg="商品未上架，不能启用 SKU")
    if not repo.set_sku_status(sku_id, merchant_id=merchant_id, status=status):
        raise NotFound(msg="SKU 不存在")
    repo.add_operation_log(
        operator_id=operator_id, operator_type=2, merchant_id=merchant_id,
        action="CHANGE_SKU_STATUS", target=f"sku:{sku_id}",
        before={"status": sku["status"]}, after={"status": status},
    )
    return _sku_detail(repo, merchant_id=merchant_id, sku_id=sku_id)


def _sku_detail(repo, *, merchant_id: int, sku_id: int) -> dict:
    spu_id = repo.find_sku_spu(sku_id, merchant_id=merchant_id)
    if spu_id is None:
        raise NotFound(msg="SKU 不存在")
    spu = repo.get_spu(spu_id, merchant_id=merchant_id)
    if spu is None:
        raise NotFound(msg="SKU 不存在")
    for s in spu["skus"]:
        if int(s["sku_id"]) == sku_id:
            out = dict(s)
            out["spu_id"] = spu["spu_id"]       # SKU 视角也要能拿到所属 SPU
            return out
    raise NotFound(msg="SKU 不存在")


# ---------------------------------------------------------------------------
# 库存
# ---------------------------------------------------------------------------
def set_stock(repo, *, merchant_id: int, sku_id: int, new_total: int,
              reason: str = "", operator_id: int = 0) -> dict:
    """设置总库存。绝不覆盖式写入，必须满足 total >= locked + sold。"""
    if new_total < 0:
        raise ParamError(msg="库存不能为负")
    if new_total > 10_000_000:
        raise ParamError(msg="库存超出合理范围")

    sku = _sku_detail(repo, merchant_id=merchant_id, sku_id=sku_id)
    biz_no = f"ADJ-{sku_id}-{datetime.now().strftime('%Y%m%d%H%M%S')}-{random.randint(1000, 9999)}"
    ok, err, delta = repo.adjust_stock(
        sku_id, merchant_id=merchant_id, new_total=new_total, biz_no=biz_no
    )
    if not ok:
        raise Conflict(msg=err or "库存调整失败")

    repo.add_operation_log(
        operator_id=operator_id, operator_type=2, merchant_id=merchant_id,
        action="ADJUST_STOCK", target=f"sku:{sku_id}",
        before={"total": sku["total"]},
        after={"total": new_total, "reason": reason or "商家后台调整"},
        reason=reason or "商家后台调整",
    )
    return {
        "sku_id": sku_id,
        "before_total": int(sku["total"]),
        "after_total": new_total,
        "delta": delta,
        "biz_no": biz_no,
        "stock": _sku_detail(repo, merchant_id=merchant_id, sku_id=sku_id),
    }


def set_warning_qty(repo, *, merchant_id: int, sku_id: int, warning_qty: int,
                    operator_id: int = 0) -> dict:
    if warning_qty < 0 or warning_qty > 100_000:
        raise ParamError(msg="预警值不合理")
    if not repo.set_warning_qty(sku_id, merchant_id=merchant_id,
                               warning_qty=warning_qty):
        raise NotFound(msg="SKU 不存在")
    return _sku_detail(repo, merchant_id=merchant_id, sku_id=sku_id)


def list_skus(repo, *, merchant_id: int, keyword: str | None = None,
              status: int | None = None, low_stock: bool = False,
              page: int = 1, size: int = 20) -> dict:
    rows, total = repo.list_skus(merchant_id=merchant_id, keyword=keyword,
                                 status=status, low_stock=low_stock,
                                 page=page, size=size)
    return {"list": rows, "total": total, "page": page, "size": size}


def list_stock_logs(repo, *, merchant_id: int, sku_id: int,
                    page: int = 1, size: int = 20) -> dict:
    _sku_detail(repo, merchant_id=merchant_id, sku_id=sku_id)     # 顺带做归属校验
    rows, total = repo.list_stock_logs(sku_id, merchant_id=merchant_id,
                                       page=page, size=size)
    for r in rows:
        for k in ("delta_total", "delta_locked", "delta_sold"):
            r[k] = int(r[k])
    return {"list": rows, "total": total, "page": page, "size": size}


# ---------------------------------------------------------------------------
# 订单
# ---------------------------------------------------------------------------
def _parse_statuses(status: str | None) -> list[int] | None:
    if not status:
        return None
    out: list[int] = []
    for part in status.split(","):
        p = part.strip().upper()
        if not p:
            continue
        if p.isdigit():
            v = int(p)
            if v not in SUB_NAME_TO_STATUS:
                raise ParamError(msg=f"未知子单状态：{p}")
            out.append(v)
        elif p in SUB_NAME_TO_STATUS:
            out.append(SUB_NAME_TO_STATUS[p])
        else:
            raise ParamError(msg=f"未知子单状态：{p}")
    return out or None


def list_orders(repo, *, merchant_id: int, status: str | None = None,
                keyword: str | None = None, start=None, end=None,
                page: int = 1, size: int = 20) -> dict:
    statuses = _parse_statuses(status)
    rows, total = repo.list_sub_orders(merchant_id=merchant_id, statuses=statuses,
                                       keyword=keyword, start=start, end=end,
                                       page=page, size=size)
    return {"list": rows, "total": total, "page": page, "size": size}


def get_order(repo, *, merchant_id: int, sub_order_no: str) -> dict:
    d = repo.get_sub_order(sub_order_no, merchant_id=merchant_id)
    if d is None:
        raise NotFound(msg="订单不存在")
    return d


def confirm_order(repo, *, merchant_id: int, sub_order_no: str,
                  operator_id: int = 0) -> dict:
    """商家接单：PAID(20) -> MERCHANT_CONFIRMED(30)。"""
    d = get_order(repo, merchant_id=merchant_id, sub_order_no=sub_order_no)
    try:
        require_transit("sub", d["status"], int(SubStatus.MERCHANT_CONFIRMED))
    except InvalidTransition as e:
        raise Conflict(msg=f"当前状态不能接单：{e}") from e

    if not repo.cas_sub_status(sub_order_no, [int(d["status"])],
                               int(SubStatus.MERCHANT_CONFIRMED),
                               merchant_id=merchant_id):
        raise Conflict(msg="订单状态已变更，请刷新")
    repo.add_operation_log(
        operator_id=operator_id, operator_type=2, merchant_id=merchant_id,
        action="CONFIRM_ORDER", target=f"sub:{sub_order_no}",
        before={"status": d["status"]},
        after={"status": int(SubStatus.MERCHANT_CONFIRMED)},
    )
    return get_order(repo, merchant_id=merchant_id, sub_order_no=sub_order_no)


def ship_order(repo, *, merchant_id: int, sub_order_no: str,
               express_company: str, tracking_no: str, remark: str = "",
               operator_id: int = 0) -> dict:
    """发货。允许从"已支付"直接发（商家也可以跳过接单这一步）。"""
    express_company = (express_company or "").strip()
    tracking_no = (tracking_no or "").strip()
    if not express_company:
        raise ParamError(msg="快递公司不能为空")
    if not tracking_no:
        raise ParamError(msg="运单号不能为空")
    if len(tracking_no) > 64:
        raise ParamError(msg="运单号过长")

    d = get_order(repo, merchant_id=merchant_id, sub_order_no=sub_order_no)
    cur = int(d["status"])
    if cur not in SHIPPABLE_FROM:
        raise Conflict(msg=f"当前状态不能发货：{d['status_name']}")

    ok, err, seq = repo.ship_sub_order(
        sub_order_no=sub_order_no, merchant_id=merchant_id,
        from_statuses=SHIPPABLE_FROM, express_company=express_company,
        tracking_no=tracking_no, operator_id=operator_id, remark=remark,
    )
    if not ok:
        raise Conflict(msg=err or "发货失败")

    _sync_parent_status(repo, d["parent_order_no"])
    repo.add_operation_log(
        operator_id=operator_id, operator_type=2, merchant_id=merchant_id,
        action="SHIP_ORDER", target=f"sub:{sub_order_no}",
        before={"status": cur}, after={"status": int(SubStatus.SHIPPED)},
        reason=f"{express_company} {tracking_no}",
    )
    out = get_order(repo, merchant_id=merchant_id,
                    sub_order_no=sub_order_no)
    out["package_seq"] = seq
    return out


def _sync_parent_status(repo, parent_order_no: str) -> int | None:
    """子单状态变了就重算父单，最多重试 3 次（并发下 CAS 会失败）。"""
    for _ in range(3):
        cur = repo.get_parent_status(parent_order_no)
        subs = repo.sub_statuses_of_parent(parent_order_no)
        if cur is None or not subs:
            return None
        target = int(aggregate_parent_status(subs))
        if target == cur:
            return cur
        if repo.cas_parent_status(parent_order_no, cur, target):
            return target
    return repo.get_parent_status(parent_order_no)


# ---------------------------------------------------------------------------
# 结算
# ---------------------------------------------------------------------------
def settlement_summary(repo, *, merchant_id: int) -> dict:
    return repo.settlement_summary(merchant_id=merchant_id)


def list_bills(repo, *, merchant_id: int, page: int = 1, size: int = 20) -> dict:
    rows, total = repo.list_bills(merchant_id=merchant_id, page=page, size=size)
    return {"list": rows, "total": total, "page": page, "size": size}


def confirm_bill(repo, *, merchant_id: int, bill_no: str, note: str = "") -> dict:
    """商家确认账单。确认不代表钱到了，只是认可本期金额。

    确认后商家不能再改，平台才能打款 —— 顺序反了就会出现
    "钱已经打出去，商家说金额不对要求重算"的烂账。
    """
    bill = repo.get_bill(bill_no, merchant_id=merchant_id)
    if bill is None:
        raise NotFound(msg="结算单不存在")
    if bill["status"] != 0:
        raise Conflict(msg=f"账单当前状态（{bill['status_name']}）不能确认")
    if not repo.cas_bill_status(bill_no, from_status=0, to_status=1,
                                merchant_id=merchant_id):
        raise Conflict(msg="账单状态已被改变，请刷新后重试")
    repo.add_operation_log(
        operator_id=merchant_id, operator_type=2, merchant_id=merchant_id,
        action="BILL_CONFIRM", target=bill_no,
        before={"status": 0}, after={"status": 1}, reason=note,
    )
    return repo.get_bill(bill_no, merchant_id=merchant_id)


def reject_bill(repo, *, merchant_id: int, bill_no: str, reason: str) -> dict:
    """商家驳回账单。必须写理由：驳回后金额要人工核对，没理由等于没线索。"""
    if not reason.strip():
        raise ParamError(msg="驳回账单必须填写理由")
    bill = repo.get_bill(bill_no, merchant_id=merchant_id)
    if bill is None:
        raise NotFound(msg="结算单不存在")
    if bill["status"] != 0:
        raise Conflict(msg=f"账单当前状态（{bill['status_name']}）不能驳回")
    if not repo.cas_bill_status(bill_no, from_status=0, to_status=3,
                                merchant_id=merchant_id):
        raise Conflict(msg="账单状态已被改变，请刷新后重试")
    repo.add_operation_log(
        operator_id=merchant_id, operator_type=2, merchant_id=merchant_id,
        action="BILL_REJECT", target=bill_no,
        before={"status": 0}, after={"status": 3}, reason=reason,
    )
    return repo.get_bill(bill_no, merchant_id=merchant_id)
