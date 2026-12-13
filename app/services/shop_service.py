# -*- coding: utf-8 -*-
"""C 端商城业务编排：浏览、购物车、结算。

这一层只做三件仓储不该管的事：
  1. 把仓储的"技术性失败"翻译成用户能看懂的业务异常（带错误码）。
  2. 数量/分页/排序参数的合法区间收口——不让非法值落到 SQL。
  3. 结算：把购物车的勾选项转成下单入参，下单成功后清车。

**结算清车是"尽力而为"，不是事务的一部分。**
订单一旦创建成功就已经锁了库存，这时如果清车失败就把整笔订单回滚，
用户会看到"支付成功但订单没了"。清不掉最坏情况是购物车里留几件已买的东西，
用户下次结算时再买一遍也会被幂等键和库存条件更新挡住，不会重复下单。
"""
from __future__ import annotations

from app.core.errors import Conflict, NotFound, ParamError
from app.services.order_service import OrderLineInput, create_order

__all__ = [
    "SORTS", "list_categories", "list_products", "get_product",
    "list_cart", "add_to_cart", "set_cart_qty", "set_cart_checked",
    "remove_cart", "clear_cart", "preview_checkout", "checkout",
]

SORTS = ("default", "new", "price_asc", "price_desc", "sales")
MAX_QTY_PER_LINE = 999


def _require_shop(repo):
    if repo is None:
        raise Conflict(msg="商品/购物车接口需要 MySQL 仓储；当前运行在内存模式")
    return repo


# ---------------------------------------------------------------------------
# 浏览
# ---------------------------------------------------------------------------
def list_categories(repo) -> list[dict]:
    return _require_shop(repo).list_categories()


def list_products(repo, *, keyword: str | None = None, category_id: int | None = None,
                  merchant_id: int | None = None, sort: str = "default",
                  page: int = 1, size: int = 20) -> dict:
    if sort not in SORTS:
        raise ParamError(msg=f"不支持的排序：{sort}（可选 {', '.join(SORTS)}）")
    rows, total = _require_shop(repo).list_products(
        keyword=keyword, category_id=category_id, merchant_id=merchant_id,
        sort=sort, page=page, size=size,
    )
    return {"items": rows, "total": total, "page": page, "size": size,
            "has_more": page * size < total}


def get_product(repo, spu_id: int) -> dict:
    vo = _require_shop(repo).get_product(spu_id)
    if vo is None:
        raise NotFound(msg=f"商品 {spu_id} 不存在")
    return vo


# ---------------------------------------------------------------------------
# 购物车
# ---------------------------------------------------------------------------
def list_cart(repo, *, buyer_id: int) -> dict:
    items = _require_shop(repo).list_cart(buyer_id)
    valid = [i for i in items if i["valid"] and i["checked"]]
    return {
        "items": items,
        "count": sum(i["qty"] for i in items),
        "checked_amount": sum(i["amount"] for i in valid),
        "invalid_count": sum(1 for i in items if not i["valid"]),
    }


def add_to_cart(repo, *, buyer_id: int, sku_id: int, qty: int) -> dict:
    if qty <= 0:
        raise ParamError(msg="数量必须大于 0")
    if qty > MAX_QTY_PER_LINE:
        raise ParamError(msg=f"单个规格一次最多加 {MAX_QTY_PER_LINE} 件")
    r = _require_shop(repo).add_cart(buyer_id, sku_id, qty)
    if not r["ok"]:
        raise Conflict(msg=r["reason"])
    return {"sku_id": sku_id, "qty": r["qty"]}


def set_cart_qty(repo, *, buyer_id: int, cart_id: int, qty: int) -> dict:
    if qty <= 0:
        # 改成 0 在语义上等于"删除"，但让前端显式调 DELETE 更好：
        # 一个"数量=0"的行留在购物车里，所有汇总逻辑都要额外防它。
        raise ParamError(msg="数量必须大于 0；要删除请调 DELETE /cart/{cart_id}")
    if qty > MAX_QTY_PER_LINE:
        raise ParamError(msg=f"单个规格最多 {MAX_QTY_PER_LINE} 件")
    if not _require_shop(repo).set_cart_qty(buyer_id, cart_id, qty):
        raise NotFound(msg="购物车条目不存在")
    return {"cart_id": cart_id, "qty": qty}


def set_cart_checked(repo, *, buyer_id: int, cart_id: int, checked: bool) -> dict:
    if not _require_shop(repo).set_cart_checked(buyer_id, cart_id, checked):
        raise NotFound(msg="购物车条目不存在")
    return {"cart_id": cart_id, "checked": checked}


def remove_cart(repo, *, buyer_id: int, cart_id: int) -> dict:
    if not _require_shop(repo).remove_cart(buyer_id, cart_id):
        raise NotFound(msg="购物车条目不存在")
    return {"cart_id": cart_id, "removed": True}


def clear_cart(repo, *, buyer_id: int, sku_ids: list[int]) -> dict:
    return {"cleared": _require_shop(repo).clear_cart(buyer_id, sku_ids)}


# ---------------------------------------------------------------------------
# 结算
# ---------------------------------------------------------------------------
def preview_checkout(repo, *, buyer_id: int) -> dict:
    """结算页预览：按商家分组 + 合计。

    前端不做金额计算，哪怕只是"显示一下"——两套算钱逻辑迟早会分叉，
    而用户在结算页看到的数字和他实际被扣的钱不一致，是最难解释的一类投诉。
    """
    items = [i for i in _require_shop(repo).list_cart(buyer_id)
             if i["valid"] and i["checked"]]
    if not items:
        raise ParamError(msg="购物车里没有可结算的商品")

    shops: dict[int, dict] = {}
    for i in items:
        s = shops.setdefault(i["merchant_id"], {
            "merchant_id": i["merchant_id"],
            "merchant_name": i["merchant_name"],
            "goods_amount": 0, "item_count": 0, "items": [],
        })
        s["goods_amount"] += i["amount"]
        s["item_count"] += i["qty"]
        s["items"].append({"sku_id": i["sku_id"], "title": i["title"],
                           "spec": i["spec"], "qty": i["qty"],
                           "unit_price": i["unit_price"], "amount": i["amount"]})
    shops_list = list(shops.values())
    return {
        "shops": shops_list,
        "goods_amount": sum(s["goods_amount"] for s in shops_list),
        "freight_amount": 0,
        "discount_amount": 0,
        "pay_amount": sum(s["goods_amount"] for s in shops_list),
        "item_count": sum(s["item_count"] for s in shops_list),
    }


def checkout(order_repo, shop_repo, *, buyer_id: int, receiver, client_token: str,
             platform_discount: int = 0, shop_discounts: dict[int, int] | None = None,
             remark: str = "", clear_after: bool = True):
    """把购物车勾选项一次性下单。

    只接受"购物车里有什么就买什么"，不接受客户端再传一份 items：
    传了就会出现"结算页显示 3 件、实际下单 5 件"这种对不上账的订单。

    两个仓储要分开传：购物车在 shop_repo（展示侧），下单在 order_repo（热路径）。
    合成一个仓储去下单，等于让展示侧的联表查询进入下单事务。
    """
    shop_repo = _require_shop(shop_repo)
    items = [i for i in shop_repo.list_cart(buyer_id) if i["valid"] and i["checked"]]
    if not items:
        raise ParamError(msg="购物车里没有可结算的商品")

    order = create_order(
        order_repo,
        buyer_id=buyer_id,
        lines=[OrderLineInput(sku_id=i["sku_id"], qty=i["qty"]) for i in items],
        client_token=client_token,
        platform_discount=platform_discount,
        shop_discounts=shop_discounts or {},
        receiver=receiver,
    )
    cleared = 0
    if clear_after:
        try:
            cleared = shop_repo.clear_cart(buyer_id, [i["sku_id"] for i in items])
        except Exception:      # noqa: BLE001
            # 清车失败不能让下单结果变成 500：订单已经落库并锁了库存
            cleared = 0
    return order, cleared


# ---------------------------------------------------------------------------
# 我的订单
# ---------------------------------------------------------------------------
def list_my_orders(repo, *, buyer_id: int, status: int | None = None,
                   page: int = 1, size: int = 10) -> dict:
    rows, total = _require_shop(repo).list_my_orders(
        buyer_id, status=status, page=page, size=size)
    return {"items": rows, "total": total, "page": page, "size": size,
            "has_more": page * size < total}
