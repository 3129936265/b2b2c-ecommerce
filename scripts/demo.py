# -*- coding: utf-8 -*-
"""端到端功能演示：一条命令跑完「逛店 → 购物车 → 拆单 → 支付 → 履约 → 售后 → 平台后台 → 对账」。

只打真实 HTTP 请求，不直接读写数据库——演示看到的就是接口返回的东西。
每次运行用新的 buyer_id，所以可以反复跑，不会和上一次的订单打架。

    python -m scripts.demo              # 跑完整链路
    python -m scripts.demo --skip-shop  # 跳过逛店部分，只跑交易链路

前置：服务已在 127.0.0.1:8000 跑起来，且已 seed（python -m scripts.seed）。
"""
from __future__ import annotations

import argparse
import datetime as dt
import pathlib
import subprocess
import sys
import time
import uuid

import httpx

BASE = "http://127.0.0.1:8000/api/v1"
ROOT = pathlib.Path(__file__).resolve().parents[1]

# 种子数据里的 5 个 SKU：价格(分) / 所属商家
SEED_SKUS = {
    1: ("重磅纯棉T恤 黑色/L", 9900, 101),
    2: ("精梳棉运动袜 三双装", 1900, 101),
    3: ("釉下彩陶瓷马克杯", 3900, 102),
    4: ("高硼硅玻璃杯", 2500, 102),
    5: ("主动降噪蓝牙耳机", 29900, 103),
}


class Client:
    """薄封装：只做统一信封解包 + 出错就带响应体抛出来。"""

    def __init__(self, base: str) -> None:
        self._c = httpx.Client(base_url=base, timeout=20.0)

    def __call__(self, method: str, path: str, *, buyer=None, token=None,
                 ok=(200, 201), **kw):
        headers = {}
        if buyer is not None:
            headers["X-Buyer-Id"] = str(buyer)
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        r = self._c.request(method, path, headers=headers, **kw)
        try:
            body = r.json()
        except Exception:                                   # noqa: BLE001
            raise SystemExit(f"✗ {method} {path} 非 JSON 响应：{r.status_code} {r.text[:300]}")
        if r.status_code >= 400:
            if r.status_code in ok:
                # 声明了"预期失败"：把整个信封返回，调用方要看的正是 code/msg
                return body
            # 没声明预期失败就是真出错，直接中止，别让后面的步骤带着脏数据跑
            raise SystemExit(f"✗ {method} {path} → {r.status_code} "
                             f"{body.get('code')} {body.get('msg')}")
        return body.get("data")


def yuan(fen: int | None) -> str:
    return f"{(fen or 0) / 100:.2f}"


def _today() -> str:
    return dt.date.today().isoformat()


def run_cmd(module: str, *args: str) -> str:
    """跑离线任务（结算跑批 / 打款）。这些是 cron 干的活，没有 HTTP 入口。"""
    r = subprocess.run([sys.executable, "-m", module, *args],
                       cwd=str(ROOT), capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    if r.returncode != 0:
        raise SystemExit(f"✗ {module} {' '.join(args)} 失败：\n{r.stdout}\n{r.stderr}")
    return (r.stdout or "").strip()


def step(no: int, title: str) -> None:
    print(f"\n{'─' * 72}\n[{no}] {title}\n{'─' * 72}")


def kv(label: str, value) -> None:
    # 用全角冒号分隔而不是定宽补空格：中文标签宽度按字符数算不准，
    # 补空格会让"子单 PO202..."粘在一起
    print(f"    {label}：{value}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--skip-shop", action="store_true", help="跳过逛店/购物车演示")
    ap.add_argument("--base", default=BASE)
    args = ap.parse_args()

    api = Client(args.base)
    buyer = int(time.time() * 1000) % 900_000_000 + 100_000_000   # 9 位，避开种子号段
    run_id = uuid.uuid4().hex[:6]

    h = api("GET", "/health")
    print(f"环境：repo={h['repo']}  db={h['db']}  redis={h['redis']}  boot_at={h['boot_at']}")
    print(f"本次演示买家：X-Buyer-Id = {buyer}（运行号 {run_id}）")

    # ------------------------------------------------------------------ 1
    step(1, "逛店：类目树 / 类目筛选 / 关键字 / 价格排序")
    cats = api("GET", "/categories")
    roots = [c for c in cats if c["parent_id"] == 0]
    print("    类目树：")
    for r in roots:
        kids = [c for c in cats if c["parent_id"] == r["id"]]
        total = sum(k["spu_count"] for k in kids)
        line = "、".join(f"{k['name']}({k['spu_count']})" for k in kids) or "—"
        print(f"      {r['name']} 共 {total} 个商品 → {line}")

    all_p = api("GET", "/products", params={"size": 50})
    kv("在售商品数", all_p["total"])

    kw = api("GET", "/products", params={"keyword": "T恤"})
    kv("搜「T恤」", f"{kw['total']} 个：" + "、".join(i["title"] for i in kw["items"]))

    by_cat = api("GET", "/products", params={"category_id": 201})
    kv("类目「杯具」", f"{by_cat['total']} 个：" + "、".join(i["title"] for i in by_cat["items"]))

    asc = api("GET", "/products", params={"sort": "price_asc", "size": 3})
    desc = api("GET", "/products", params={"sort": "price_desc", "size": 3})
    kv("价格升序", " < ".join(f"{i['title']}{yuan(i['min_price'])}" for i in asc["items"]))
    kv("价格降序", " > ".join(f"{i['title']}{yuan(i['min_price'])}" for i in desc["items"]))

    # 排序字段白名单：长度合法但字段非法，必须被白名单挡住（而不是拼进 SQL）
    bad = api("GET", "/products", params={"sort": "id;drop"}, ok=(400,))
    print(f"    排序传 `id;drop` → 已拦截：{bad['msg']}")

    # ------------------------------------------------------------------ 2
    step(2, "商品详情：SPU + 全部 SKU + 三态库存")
    detail = api("GET", "/products/11")
    kv("标题", f"{detail['title']} / {detail.get('merchant_name')}")
    for s in detail["skus"]:
        kv(f"  SKU{s['sku_id']} {s['spec']}",
           f"售价 {yuan(s['price'])}  可售 {s['available']}（总 {s['total']} 锁 {s['locked']} 售 {s['sold']}）")

    if args.skip_shop:
        return 0

    # ------------------------------------------------------------------ 3
    step(3, "购物车：跨 3 个商家加购 → 改量 → 取消勾选 → 结算预览")
    for sku, qty in ((1, 2), (3, 1), (5, 1)):
        api("POST", "/cart", buyer=buyer, json={"sku_id": sku, "qty": qty})
        print(f"    + {SEED_SKUS[sku][0]} ×{qty}")

    cart = api("GET", "/cart", buyer=buyer)
    for i in cart["items"]:
        flag = "✓" if i["checked"] else "·"
        kv(f"{flag} {i['title']}",
           f"{i['spec']}  {yuan(i['unit_price'])} ×{i['qty']} = {yuan(i['amount'])}"
           f"  [{i['merchant_name']}]"
           + ("" if i["valid"] else f"  失效:{i['invalid_reason']}"))
    kv("合计", f"{cart['count']} 件 / {yuan(cart['checked_amount'])}")

    # 改数量：只改一件，验证"覆盖"而不是"累加"
    line1 = next(i for i in cart["items"] if i["sku_id"] == 1)
    api("PUT", f"/cart/{line1['cart_id']}", buyer=buyer, json={"qty": 3})
    print(f"    改量：{line1['title']} 2 → 3 件（覆盖，不是累加成 5）")

    # 超库存加购当场拒绝（不会先塞进购物车再标记失效）
    over = api("POST", "/cart", buyer=buyer, json={"sku_id": 4, "qty": 99}, ok=(409,))
    print(f"    加购 99 件玻璃杯（仅 2 件）→ 已拒绝：{over['msg']}")

    # 失效场景：加购时正常、之后商品被商家下架 —— 不能静默隐藏，必须带原因返回
    # 用"下架"而不是"被买空"，是因为库存会被真实消耗，演示就不可重复了
    api("POST", "/cart", buyer=buyer, json={"sku_id": 4, "qty": 1})
    m2 = api("POST", "/merchant/auth/login",
             json={"username": "m002", "password": "m002123"})["token"]
    api("PATCH", "/merchant/skus/4/status", token=m2, json={"status": 0})
    cart2 = api("GET", "/cart", buyer=buyer)
    cup = next(i for i in cart2["items"] if i["sku_id"] == 4)
    kv("商品下架后", f"valid={cup['valid']}  原因={cup['invalid_reason']}  仍勾选={cup['checked']}")
    kv("失效计数", f"invalid_count={cart2['invalid_count']}（列表里仍然看得见，不是消失）")
    api("PATCH", "/merchant/skus/4/status", token=m2, json={"status": 1})
    api("DELETE", f"/cart/{cup['cart_id']}", buyer=buyer)
    print("    商家恢复上架，失效条目已从购物车移除")

    prev = api("GET", "/cart/preview", buyer=buyer)
    kv("预览·商品额", yuan(prev["goods_amount"]))
    kv("预览·应付", f"{yuan(prev['pay_amount'])}（运费 {yuan(prev['freight_amount'])} / "
                    f"优惠 {yuan(prev['discount_amount'])}）")
    for g in prev["shops"]:
        kv("  商家", f"{g['merchant_id']} {g['merchant_name']}  "
                     f"{g['item_count']} 件 / {yuan(g['goods_amount'])}")

    # ------------------------------------------------------------------ 4
    step(4, "结算下单：按商家拆单，佣金与商家应收当场算清")
    addr = api("POST", "/addresses", buyer=buyer, json={
        "receiver_name": "张三", "phone": "13800138000",
        "province": "广东省", "city": "深圳市", "district": "南山区",
        "detail": "科技园路 1 号 A 座 801", "is_default": True,
    })
    print(f"    新建收货地址 #{addr['address_id']}  张三 / 13800138000 / 广东省深圳市南山区科技园路 1 号 A 座 801")

    token_key = f"demo-{run_id}"
    order = api("POST", "/cart/checkout", buyer=buyer,
                json={"address_id": addr["address_id"], "client_token": token_key})
    kv("父单号", f"{order['order_no']}  {order['status_name']}  应付 {yuan(order['pay_amount'])}")
    for s in order["sub_orders"]:
        kv("  子单", f"{s['sub_order_no']}  商家{s['merchant_id']}  "
                     f"商品 {yuan(s['goods_amount'])}  佣金 {yuan(s['commission_amount'])}  "
                     f"应收 {yuan(s['merchant_receivable'])}")
    kv("购物车已清", order["cart_cleared"])

    # 幂等：同一个 client_token 重放，不能产生第二张单
    again = api("POST", "/cart/checkout", buyer=buyer,
                json={"address_id": addr["address_id"], "client_token": token_key})
    kv("幂等重放", f"返回同一单 {again['order_no']}（{'是' if again['order_no'] == order['order_no'] else '否！'}）")

    # ------------------------------------------------------------------ 5
    step(5, "支付：locked → sold，锁定库存转为已售")
    sku1_before = api("GET", "/skus/1/stock")
    paid = api("POST", f"/orders/{order['order_no']}/pay-mock", buyer=buyer)
    kv("父单状态", f"{paid['status_name']}  实付 {yuan(paid['pay_amount'])}")
    sku1_after = api("GET", "/skus/1/stock")
    kv("SKU1 库存",
       f"支付前 总{sku1_before['total']} 锁{sku1_before['locked']} 售{sku1_before['sold']}  "
       f"→ 支付后 总{sku1_after['total']} 锁{sku1_after['locked']} 售{sku1_after['sold']}")

    # ------------------------------------------------------------------ 6
    step(6, "商家端：登录 → 接单 → 发货")
    sub_101 = next(s for s in paid["sub_orders"] if s["merchant_id"] == 101)
    mtok = api("POST", "/merchant/auth/login",
               json={"username": "m001", "password": "m001123"})["token"]
    me = api("GET", "/merchant/auth/me", token=mtok)["merchant"]
    kv("登录成功", f"merchant_id={me['id']} {me['name']}  佣金率 {me['commission_rate']}  "
                   f"结算周期 T+{me['settlement_cycle']}")

    api("POST", f"/merchant/orders/{sub_101['sub_order_no']}/confirm", token=mtok)
    print(f"    接单 {sub_101['sub_order_no']}")
    ship = api("POST", f"/merchant/orders/{sub_101['sub_order_no']}/ship", token=mtok,
               json={"express_company": "SF", "tracking_no": f"SF{run_id}001"})
    kv("发货", f"{ship['status_name']}  SF{run_id}001")

    # 越权：拿 101 的 token 去发 102 的单，必须 403
    sub_102 = next(s for s in paid["sub_orders"] if s["merchant_id"] == 102)
    cross = api("POST", f"/merchant/orders/{sub_102['sub_order_no']}/ship", token=mtok,
                json={"express_company": "SF", "tracking_no": "X"}, ok=(403, 404))
    print(f"    越权发别人的单 → 被当作「{cross['msg'] if isinstance(cross, dict) else cross}」"
          f"（不暴露别人的订单是否存在）")

    # ------------------------------------------------------------------ 7
    step(7, "买家确认收货：子单生效，父单按子单聚合")
    rec = api("POST", f"/orders/{order['order_no']}/receive", buyer=buyer)
    kv("本次收货", "、".join(rec["received_sub_orders"]) or "（无）")
    kv("已收过的", "、".join(rec["already_received"]) or "（无）")
    kv("幂等标记", rec["idempotent"])
    after = api("GET", f"/orders/{order['order_no']}", buyer=buyer)
    kv("父单状态", f"{after['status_name']}（未发货的子单仍是已支付，父单按子单聚合）")

    # ------------------------------------------------------------------ 8
    step(8, "售后 ①：退货退款（按件退，金额由系统分摊）")
    sub101 = next(s for s in after["sub_orders"]
                  if s["sub_order_no"] == sub_101["sub_order_no"])
    line = sub101["items"][0]
    kv("退哪一件", f"{line['title']} {line['spec']}  单价 {yuan(line['unit_price'])} "
                   f"×{line['qty']}  行金额 {yuan(line['amount'])}")

    as1 = api("POST", "/after-sales", buyer=buyer, json={
        "sub_order_no": sub_101["sub_order_no"], "type": 2,
        "items": [{"sku_id": 1, "qty": 1}], "reason_text": "尺码不合适",
    })
    kv("申请", f"{as1['after_sale_no']}  {as1['type_name']}  {as1['status_name']}")
    kv("  申请退款额", f"{yuan(as1['apply_amount'])}（按件退，金额由系统按行分摊，不是买家填的）")

    api("POST", f"/merchant/after-sales/{as1['after_sale_no']}/approve", token=mtok, json={})
    cur = api("GET", f"/after-sales/{as1['after_sale_no']}", buyer=buyer)
    kv("商家同意", cur["status_name"])

    api("POST", f"/after-sales/{as1['after_sale_no']}/return", buyer=buyer,
        json={"company": "YTO", "return_no": f"YT{run_id}88"})
    cur = api("GET", f"/after-sales/{as1['after_sale_no']}", buyer=buyer)
    kv("买家寄回", f"{cur['status_name']}  运单 {cur.get('return_no') or '—'}")

    st_before = api("GET", "/skus/1/stock")
    done = api("POST", f"/merchant/after-sales/{as1['after_sale_no']}/confirm-return",
               token=mtok, json={"accepted": True})
    st_after = api("GET", "/skus/1/stock")
    kv("确认收货→退款", f"{done['status_name']}  退款 {yuan(done['refund_amount'])}")
    kv("库存回补", f"售 {st_before['sold']} → {st_after['sold']}（回仓 1 件，总库存不变：{st_after['total']}）")

    # ------------------------------------------------------------------ 9
    step(9, "售后 ②：换货（必须同价；旧件回仓 + 新件出库各记一笔流水）")
    # 换货要求同价，种子 5 个 SKU 价格各不相同 —— 先让商家建一个 99.00 的同价款
    new_spu = api("POST", "/merchant/products", token=mtok, json={
        "title": f"纯棉T恤·换货同款-{run_id}", "subtitle": "换货专用（同价）",
        "category_id": 101, "status": 2,
        "skus": [{"spec_text": "白色/XL", "price": 9900, "market_price": 12900, "stock": 10}],
    })
    new_sku = new_spu["skus"][0]["sku_id"]
    kv("商家新建同价款", f"SPU{new_spu['spu_id']}  SKU{new_sku}  售价 {yuan(9900)}  库存 10")

    # 再下一单专门用来换货（用第二个商家？不，换货要同商家同价，仍走 101）
    o2 = api("POST", "/orders", buyer=buyer, json={
        "items": [{"sku_id": 1, "qty": 1}],
        "address_id": addr["address_id"], "client_token": f"ex-{run_id}",
    })
    api("POST", f"/orders/{o2['order_no']}/pay-mock", buyer=buyer)
    sub2 = o2["sub_orders"][0]["sub_order_no"]
    api("POST", f"/merchant/orders/{sub2}/confirm", token=mtok)
    api("POST", f"/merchant/orders/{sub2}/ship", token=mtok,
        json={"express_company": "SF", "tracking_no": f"SF{run_id}002"})
    api("POST", f"/orders/{o2['order_no']}/receive", buyer=buyer)
    print(f"    准备单据：{o2['order_no']} 已支付→发货→收货")

    # 异价换货必须被挡：换 99 元的 T 恤却想要 19 元的袜子 = 变相退款套利
    bad = api("POST", "/after-sales", buyer=buyer, json={
        "sub_order_no": sub2, "type": 3,
        "items": [{"sku_id": 1, "qty": 1}],
        "exchange_sku_id": 2, "exchange_qty": 1, "reason_text": "换袜子（异价）",
    }, ok=(400, 409))
    print(f"    异价换货 → 已拦截：{bad['msg']}")

    as2 = api("POST", "/after-sales", buyer=buyer, json={
        "sub_order_no": sub2, "type": 3,
        "items": [{"sku_id": 1, "qty": 1}],
        "exchange_sku_id": new_sku, "exchange_qty": 1, "reason_text": "要换个尺码",
    })
    kv("申请换货", f"{as2['after_sale_no']}  {as2['type_name']}  {as2['status_name']}")
    kv("  换什么", f"SKU1（{yuan(9900)}）→ SKU{new_sku}（{yuan(9900)}）1 件，同价")

    api("POST", f"/merchant/after-sales/{as2['after_sale_no']}/approve", token=mtok, json={})
    api("POST", f"/after-sales/{as2['after_sale_no']}/return", buyer=buyer,
        json={"company": "YTO", "return_no": f"YT{run_id}99"})
    old_before = api("GET", "/skus/1/stock")
    mid = api("POST", f"/merchant/after-sales/{as2['after_sale_no']}/confirm-return",
              token=mtok, json={"accepted": True})
    old_after = api("GET", "/skus/1/stock")
    kv("旧件回仓", f"{mid['status_name']}  SKU1 已售 {old_before['sold']} → {old_after['sold']}")

    new_before = api("GET", f"/skus/{new_sku}/stock")
    fin = api("POST", f"/merchant/after-sales/{as2['after_sale_no']}/ship-exchange",
              token=mtok, json={"express_company": "SF", "tracking_no": f"SF{run_id}EX"})
    new_after = api("GET", f"/skus/{new_sku}/stock")
    kv("新件出库", f"{fin['status_name']}  退款 {yuan(fin['refund_amount'])}（换货不动钱）")
    kv("SKU%d 已售" % new_sku, f"{new_before['sold']} → {new_after['sold']}")

    logs = api("GET", "/merchant/skus/1/stock-logs", token=mtok, params={"size": 4})
    print("    SKU1（旧件）流水：")
    for lg in logs["list"][:4]:
        kv(f"  {lg['biz_type']}",
           f"总{lg['delta_total']:+d} 锁{lg['delta_locked']:+d} 售{lg['delta_sold']:+d}  {lg['biz_no']}")

    logs2 = api("GET", f"/merchant/skus/{new_sku}/stock-logs", token=mtok, params={"size": 3})
    print(f"    SKU{new_sku}（新件）流水：")
    for lg in logs2["list"][:3]:
        kv(f"  {lg['biz_type']}",
           f"总{lg['delta_total']:+d} 锁{lg['delta_locked']:+d} 售{lg['delta_sold']:+d}  {lg['biz_no']}")

    # ----------------------------------------------------------------- 10
    step(10, "平台后台：登录 → 看板 → 商家冻结/解冻 → 类目 → 全局订单")
    ptok = api("POST", "/platform/auth/login",
               json={"username": "admin", "password": "admin123"})["token"]
    dash = api("GET", "/platform/dashboard", token=ptok)
    kv("今日", f"GMV {yuan(dash['today']['gmv'])}  佣金 {yuan(dash['today']['commission'])}  "
               f"订单 {dash['today']['orders']}  商家应收 {yuan(dash['today']['receivable'])}")
    kv("近 7 日", "  ".join(f"{t['day']}:{yuan(t['gmv'])}" for t in dash["trend"][-4:]))
    kv("待办", f"待审商家 {dash['todo']['pending_merchants']}  "
               f"待处理售后 {dash['todo']['pending_after_sales']}  "
               f"待确认账单 {dash['todo']['pending_bills']}  "
               f"待打款 {dash['todo']['pending_payout']}  "
               f"Outbox 积压 {dash['todo']['outbox_backlog']}")

    ms = api("GET", "/platform/merchants", token=ptok)
    for m in ms["items"]:
        kv(f"  {m['merchant_id']} {m['name']}",
           f"{m['status_name']}  佣金 {m['commission_rate']}  SPU {m['spu_count']}  GMV {yuan(m['gmv'])}")

    # 冻结必须填理由（无理由 400），且冻结后商家登录被拒
    nope = api("POST", "/platform/merchants/103/status", token=ptok,
               json={"action": "freeze", "remark": ""}, ok=(400,))
    print(f"    无理由冻结 → 已拦截（{nope['msg'] if isinstance(nope, dict) else nope}）")
    api("POST", "/platform/merchants/103/status", token=ptok,
        json={"action": "freeze", "remark": "涉嫌售假，配合调查"})
    blocked = api("POST", "/merchant/auth/login",
                  json={"username": "m003", "password": "m003123"}, ok=(401, 403))
    print(f"    冻结 103 → 商家登录被拒（{blocked['msg'] if isinstance(blocked, dict) else blocked}）")
    api("POST", "/platform/merchants/103/status", token=ptok,
        json={"action": "unfreeze", "remark": "核查无问题，恢复"})
    ok_login = api("POST", "/merchant/auth/login",
                   json={"username": "m003", "password": "m003123"})
    print(f"    解冻 103 → 商家可登录（token 已发放：{bool(ok_login.get('token'))}）")

    cats2 = api("GET", "/platform/categories", token=ptok)
    kv("平台类目数", len(cats2))

    gorders = api("GET", "/platform/orders", token=ptok, params={"size": 5})
    kv("全平台订单", f"{gorders['total']} 条，最近 5 条：")
    for o in gorders["items"]:
        kv(f"  {o['sub_order_no']}", f"{o['merchant_name']}  {yuan(o['pay_amount'])}  {o['status_name']}  {o['first_title']}")

    gas = api("GET", "/platform/after-sales", token=ptok, params={"size": 5})
    kv("全平台售后", f"{gas['total']} 条，最近 5 条：")
    for a in gas["items"]:
        kv(f"  {a['after_sale_no']}", f"{a['merchant_name']}  {a['type_name']}  {a['status_name']}  退 {yuan(a['refund_amount'])}")

    # ----------------------------------------------------------------- 11
    step(11, "结算与对账：T+N 跑批 → 商家确认 → 平台打款")
    print("    规则：只有「已完成 + 售后期已届满」的子单才进结算批次。")
    print("    刚收货的单还在 7 天售后期内，所以现在 0 张是对的（钱可能还要退）。")
    bills = api("GET", "/merchant/settlement/bills", token=mtok)
    kv("跑批前账单", f"{bills['total']} 张")

    # 真实环境等时间流逝；演示里把售后期调成 0 天，让 worker 立刻把售后期届满的单转完成
    out = run_cmd("scripts.worker", "--once", "--after-sale-days", "0", "--sink", "log")
    kv("worker 跑一轮", next((l for l in out.splitlines() if "完成" in l or "sweep" in l.lower()),
                             out.splitlines()[-1] if out else "（无输出）")[:100])

    today = _today()
    out = run_cmd("scripts.settle", "--period", f"{today}:{today}", "--merchant", "101")
    kv("生成账单", (out.splitlines() or ["（无输出）"])[-1][:120])

    bills = api("GET", "/merchant/settlement/bills", token=mtok)
    kv("跑批后账单", f"{bills['total']} 张")
    for b in bills["list"][:3]:
        kv("  账单", f"{b['bill_no']}  {b['period_start']}~{b['period_end']}  "
                     f"应结 {yuan(b['settle_amount'])}  {b['status_name']}")
        kv("    构成", f"GMV {yuan(b['gmv'])} - 佣金 {yuan(b['commission'])} "
                      f"- 退款冲正 {yuan(b['refund_amount'])} = 应结 {yuan(b['settle_amount'])}")

    if bills["list"]:
        target = bills["list"][0]
        api("POST", f"/merchant/settlement/bills/{target['bill_no']}/confirm",
            token=mtok, json={"note": "对账无误"})
        conf = api("GET", "/merchant/settlement/bills", token=mtok)["list"][0]
        kv("商家确认", conf["status_name"])

        out = run_cmd("scripts.payout", "--all", "--merchant", "101",
                      "--voucher", f"DEMO{run_id}")
        kv("平台打款", (out.splitlines() or ["（无输出）"])[-1][:120])
        final = api("GET", "/merchant/settlement/bills", token=mtok)["list"][0]
        kv("账单终态", f"{final['status_name']}  打款时间 {final.get('paid_at') or '—'}")

        # 重复打款必须被挡（0→1→2 的 CAS）
        again = api("POST", f"/merchant/settlement/bills/{target['bill_no']}/confirm",
                    token=mtok, json={"note": "再点一次"}, ok=(409, 400))
        print(f"    重复确认已打款的账单 → 被挡：{again['msg']}")

    print("\n    库内对账（库存三态 / 流水 / 金额 / 换货）请单独跑：")
    print("      python -m scripts.reconcile")

    print(f"\n{'═' * 72}")
    print("演示结束。买家侧可复核：")
    print(f"  curl -H 'X-Buyer-Id: {buyer}' {args.base}/my/orders")
    print(f"{'═' * 72}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
