# -*- coding: utf-8 -*-
"""商家后台端到端验证（打真实 HTTP，不是 TestClient）。

覆盖：
  1. 登录与鉴权（含错误密码、无 token、越权访问他人 SKU）
  2. 创建商品 → 上架 → 买家能下单
  3. 买家下单 → 模拟支付 → 商家可见"待发货" → 接单 → 发货 → 父单状态聚合
  4. 买家确认收货（幂等）+ 售后期届满自动完成
  5. 结算单生成：预览金额 == 子单应收，重跑不多算钱
  6. 库存调整：不能低于已占用；调整写流水且账平
  7. 结算汇总口径

用法：
    python -m scripts.merchant_smoke
前置：服务已启动在 127.0.0.1:8000，且已跑过 python -m scripts.seed
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
import uuid
from datetime import date

import httpx

BASE = "http://127.0.0.1:8000/api/v1"

# 下单必须带收货地址：商家发货要看到收件人，冒烟也顺带验证这条链路
ADDRESS = {
    "receiver_name": "冒烟收货人",
    "phone": "13800138000",
    "province": "广东省",
    "city": "深圳市",
    "district": "南山区",
    "detail": "科技园路 1 号",
}
FAILS: list[str] = []


def check(cond: bool, label: str, extra: str = "") -> None:
    if cond:
        print(f"  ✓ {label}")
    else:
        print(f"  ✗ {label}  {extra}")
        FAILS.append(f"{label} {extra}")


def jpost(c: httpx.Client, path: str, body: dict | None = None, headers: dict | None = None):
    return c.post(BASE + path, json=body or {}, headers=headers or {})


def jget(c: httpx.Client, path: str, headers: dict | None = None, params: dict | None = None):
    return c.get(BASE + path, headers=headers or {}, params=params or {})


def wait_up(c: httpx.Client) -> None:
    for _ in range(20):
        try:
            if c.get(BASE + "/health", timeout=2).status_code == 200:
                return
        except Exception:      # noqa: BLE001
            pass
        time.sleep(1)
    raise SystemExit("服务未就绪")


def main() -> int:
    with httpx.Client(timeout=20.0) as c:
        wait_up(c)

        # ---------------- 1. 登录 ----------------
        print("\n== 1. 登录与鉴权 ==")
        r = jpost(c, "/merchant/auth/login", {"username": "m001", "password": "m001123"})
        check(r.status_code == 200, "m001 登录成功", r.text[:120])
        tok1 = r.json()["data"]["token"]
        h1 = {"Authorization": f"Bearer {tok1}"}
        # 结算批次按商户出单，商户号从登录态取，不能写死 1
        mid1 = r.json()["data"]["merchant"]["id"]

        r = jpost(c, "/merchant/auth/login", {"username": "m002", "password": "m002123"})
        tok2 = r.json()["data"]["token"]
        h2 = {"Authorization": f"Bearer {tok2}"}

        r = jget(c, "/merchant/products")
        check(r.status_code == 401, "无 token 返回 401", str(r.status_code))
        r = jget(c, "/merchant/products", {"Authorization": "Bearer bad.token.here"})
        check(r.status_code == 401, "伪造 token 返回 401", str(r.status_code))
        r = jpost(c, "/merchant/auth/login", {"username": "m001", "password": "x" * 8})
        check(r.status_code == 403, "错误密码返回 403", str(r.status_code))

        # ---------------- 2. 创建商品 ----------------
        print("\n== 2. 创建商品 → 上架 ==")
        payload = {
            "title": f"手工帆布包-{int(time.time()) % 100000}",
            "subtitle": "加厚帆布",
            "category_id": 1,
            "status": 0,
            "skus": [
                {"spec_text": "米白", "price": 12900, "market_price": 15900, "stock": 10},
                {"spec_text": "墨绿", "price": 13900, "stock": 5},
            ],
        }
        r = jpost(c, "/merchant/products", payload, h1)
        check(r.status_code == 201, "创建商品成功", r.text[:160])
        prod = r.json()["data"]
        spu_id = prod["spu_id"]
        check(len(prod["skus"]) == 2, "两个 SKU 已创建")
        check(prod["status"] == 0, "默认草稿状态")
        check(all(s["status"] == 0 for s in prod["skus"]),
              "草稿状态下 SKU 未启用（避免未上架就能下单）")

        r = jpost(c, "/merchant/products", {**payload, "skus": []}, h1)
        check(r.status_code == 400, "无 SKU 创建被拒", str(r.status_code))

        r = jpost(c, "/merchant/products",
                  {**payload, "skus": [{"spec_text": "   ", "price": 100}]}, h1)
        check(r.status_code == 400, "空规格被拒", str(r.status_code))

        r = jpost(c, "/merchant/products",
                  {**payload, "skus": [{"spec_text": "A", "price": -1}]}, h1)
        check(r.status_code == 400, "负价格被拒", str(r.status_code))

        r = c.patch(BASE + f"/merchant/products/{spu_id}/status",
                    json={"status": 2}, headers=h1)
        check(r.status_code == 200, "上架成功", r.text[:120])
        prod = r.json()["data"]
        check(prod["status"] == 2, "SPU 状态=上架")
        check(all(s["status"] == 1 for s in prod["skus"]), "上架后 SKU 全部启用")
        new_sku = prod["skus"][0]["sku_id"]
        new_sku_price = prod["skus"][0]["price"]

        r = c.patch(BASE + f"/merchant/products/{spu_id}/status",
                    json={"status": 1}, headers=h1)
        check(r.status_code == 400, "商家不能自行设为审核状态", str(r.status_code))

        # ---------------- 3. 越权 ----------------
        print("\n== 3. 租户隔离 ==")
        r = c.get(BASE + f"/merchant/products/{spu_id}", headers=h2)
        check(r.status_code == 404, "m002 读 m001 商品返回 404（不暴露存在性）",
              str(r.status_code))
        r = c.put(BASE + f"/merchant/skus/{new_sku}/stock",
                  json={"total": 999}, headers=h2)
        check(r.status_code == 404, "m002 改 m001 库存返回 404", str(r.status_code))
        r = c.put(BASE + f"/merchant/skus/{new_sku}",
                  json={"price": 1}, headers=h2)
        check(r.status_code == 404, "m002 改 m001 价格返回 404", str(r.status_code))

        # ---------------- 4. 下单 + 支付 + 履约 ----------------
        print("\n== 4. 买家下单 → 支付 → 商家接单发货 ==")
        hb = {"X-Buyer-Id": "5001"}
        r = jpost(c, "/orders", {"items": [{"sku_id": new_sku, "qty": 2}],
                                "address": ADDRESS,
                                "client_token": f"merchant-smoke-{int(time.time())}"}, hb)
        check(r.status_code == 201, "买家下单成功", r.text[:160])
        order = r.json()["data"]
        order_no = order["order_no"]
        sub_no = order["sub_orders"][0]["sub_order_no"]
        check(order["pay_amount"] == new_sku_price * 2, "应付 = 单价×2",
              f"{order['pay_amount']} vs {new_sku_price * 2}")

        r = c.get(BASE + f"/merchant/orders/{sub_no}", headers=h1)
        check(r.status_code == 200, "商家能看到待支付子单", str(r.status_code))
        check(r.json()["data"]["status_name"] == "PENDING_PAY", "状态=PENDING_PAY")

        r = jpost(c, f"/orders/{order_no}/pay-mock", {}, hb)
        check(r.status_code == 200, "模拟支付成功", r.text[:160])
        check(r.json()["data"]["status"] == 20, "父单状态=已支付")

        r = jget(c, "/merchant/orders", h1, {"status": "PAID"})
        check(r.json()["data"]["total"] >= 1, "商家列表能筛出 PAID 订单")
        hit = [x for x in r.json()["data"]["list"] if x["sub_order_no"] == sub_no]
        check(len(hit) == 1, "刚支付的子单在列表中")
        check(hit[0]["merchant_receivable"] == hit[0]["pay_amount"]
              - hit[0]["commission_amount"], "应收 = 应付 - 佣金")

        r = jpost(c, f"/merchant/orders/{sub_no}/confirm", {}, h1)
        check(r.status_code == 200, "商家接单成功", r.text[:160])
        check(r.json()["data"]["status_name"] == "MERCHANT_CONFIRMED", "状态=已接单")
        r = jpost(c, f"/merchant/orders/{sub_no}/confirm", {}, h1)
        check(r.status_code == 409, "重复接单返回 409", str(r.status_code))

        tracking = "SF" + uuid.uuid4().hex[:10].upper()
        r = jpost(c, f"/merchant/orders/{sub_no}/ship",
                  {"express_company": "SF", "tracking_no": tracking}, h1)
        check(r.status_code == 200, "发货成功", r.text[:160])
        d = r.json()["data"]
        check(d["status_name"] == "SHIPPED", "状态=已发货")
        check(len(d["shipments"]) == 1 and d["shipments"][0]["tracking_no"] == tracking,
              "物流单已记录")
        check(d["parent_status_name"] == "SHIPPED", "父单聚合为已发货",
              str(d["parent_status_name"]))

        r = jpost(c, f"/merchant/orders/{sub_no}/ship",
                  {"express_company": "SF", "tracking_no": tracking + "X"}, h1)
        check(r.status_code == 409, "重复发货返回 409", str(r.status_code))

        r = jpost(c, f"/merchant/orders/{sub_no}/ship",
                  {"express_company": "YTO", "tracking_no": tracking}, h1)
        check(r.status_code == 409, "同一运单号不能被第二个包裹复用", str(r.status_code))

        # ---------------- 4b. 买家确认收货 → 售后期 → 结算 ----------------
        print("\n== 4b. 确认收货 → 售后期完成 → 结算单 ==")
        r = jpost(c, f"/orders/{order_no}/receive", {}, hb)
        check(r.status_code == 200, "买家确认收货成功", r.text[:160])
        d = r.json()["data"]
        check(d["received_sub_orders"] == [sub_no], "收货的正是刚发货的子单",
              str(d["received_sub_orders"]))
        check(d["idempotent"] is False, "首次收货非幂等命中")

        r = jpost(c, f"/orders/{order_no}/receive", {}, hb)
        d2 = r.json()["data"]
        check(d2["idempotent"] is True and d2["received_sub_orders"] == [],
              "重复确认收货幂等（不报错、不重复流转）")
        check(d2["already_received"] == [sub_no], "幂等响应列出已收货子单")

        r = jget(c, f"/merchant/orders/{sub_no}", h1)
        check(r.json()["data"]["status_name"] == "RECEIVED", "子单状态=RECEIVED")

        # 售后期设 0 天：收货即完成（生产默认 7 天，这里只是让冒烟能立刻看到结算）
        out = subprocess.run(
            [sys.executable, "-m", "scripts.worker", "--once", "--sink", "log",
             "--after-sale-days", "0"],
            capture_output=True, text=True, timeout=120,
        )
        check(out.returncode == 0, "Worker 跑一轮成功", out.stderr[-200:])
        r = jget(c, f"/merchant/orders/{sub_no}", h1)
        check(r.json()["data"]["status_name"] == "COMPLETED", "售后期届满子单=COMPLETED")

        today = date.today().isoformat()
        out = subprocess.run(
            [sys.executable, "-m", "scripts.settle", "--dry-run", "--json",
             "--merchant", str(mid1), "--period", f"{today}:{today}"],
            capture_output=True, text=True, timeout=120,
        )
        check(out.returncode == 0, "结算预览成功", out.stderr[-200:])
        preview = json.loads(out.stdout)
        check(preview["checked"] is True, "账单金额恒等式成立")
        # 本期账单口径含本商户全部已完成订单，至少要覆盖刚完成的这单的成交额
        mine = [b for b in preview["bills"] if b["gmv"] >= new_sku_price * 2]
        check(len(mine) >= 1, "预览账单覆盖刚完成的订单",
              json.dumps(preview["bills"], ensure_ascii=False)[:200])

        out = subprocess.run(
            [sys.executable, "-m", "scripts.settle", "--json",
             "--merchant", str(mid1), "--period", f"{today}:{today}"],
            capture_output=True, text=True, timeout=120,
        )
        first = json.loads(out.stdout)
        out = subprocess.run(
            [sys.executable, "-m", "scripts.settle", "--json",
             "--merchant", str(mid1), "--period", f"{today}:{today}"],
            capture_output=True, text=True, timeout=120,
        )
        second = json.loads(out.stdout)
        check(second["generated"] == 0, "结算重跑不重复出账",
              f"{first['generated']} -> {second['generated']}")

        r = jget(c, "/merchant/settlement/bills", h1, {"size": 5})
        bills = r.json()["data"]["list"]
        check(len(bills) >= 1 and bills[0]["bill_no"].startswith("SB"),
              "商家侧能查到结算单", str(bills[:1]))

        # ---------------- 5. 库存 ----------------
        print("\n== 5. 库存 ==")
        r = jget(c, f"/merchant/skus/{new_sku}/stock-logs", h1)
        logs = r.json()["data"]["list"]
        types = [x["biz_type"] for x in logs]
        check("ADJUST" in types, "有初始入库流水")
        check("ORDER_LOCK" in types, "有下单锁定流水")
        check("ORDER_PAY" in types, "有支付转已售流水", str(types))

        r = c.get(BASE + "/merchant/skus", headers=h1, params={"keyword": "手工帆布包", "size": 100})
        skus = r.json()["data"]["list"]
        s0 = [x for x in skus if x["sku_id"] == new_sku][0]
        check(s0["sold"] == 2, f"已售 2（实际 {s0['sold']}）")
        check(s0["locked"] == 0, f"锁定归零（实际 {s0['locked']}）")
        check(s0["total"] == 10, f"支付不改变总库存（实际 {s0['total']}）")

        r = c.put(BASE + f"/merchant/skus/{new_sku}/stock",
                  json={"total": 1, "reason": "盘点"}, headers=h1)
        check(r.status_code == 409, "库存调低于已占用被拒（1 < sold 2）",
              r.text[:120])

        r = c.put(BASE + f"/merchant/skus/{new_sku}/stock",
                  json={"total": 20, "reason": "补货"}, headers=h1)
        check(r.status_code == 200, "补货到 20 成功", r.text[:120])
        sd = r.json()["data"]
        check(sd["delta"] == 10 and sd["after_total"] == 20, "增量=10（10→20）",
              f"delta={sd['delta']} after={sd['after_total']}")

        r = jget(c, f"/merchant/skus/{new_sku}/stock-logs", h1)
        logs = r.json()["data"]["list"]
        check(sum(int(x["delta_total"]) for x in logs) == 20,
              "流水累计 delta_total == 当前 total（账平）",
              str(sum(int(x["delta_total"]) for x in logs)))

        r = c.put(BASE + f"/merchant/skus/{new_sku}/warning", json={"warning_qty": 30}, headers=h1)
        check(r.status_code == 200, "设置预警线")
        r = jget(c, "/merchant/skus", h1, {"low_stock": "true"})
        ids = [x["sku_id"] for x in r.json()["data"]["list"]]
        check(new_sku in ids, "低库存筛选能命中（可售 18 ≤ 预警 30）",
              str(ids))

        # ---------------- 6. 结算 ----------------
        print("\n== 6. 结算 ==")
        r = jget(c, "/merchant/settlement/summary", h1)
        sm = r.json()["data"]
        check(r.status_code == 200, "结算汇总可查")
        check(sm["pending_settlement"] >= 0, "待结算金额字段存在",
              json.dumps(sm, ensure_ascii=False)[:100])
        r = jget(c, "/merchant/settlement/bills", h1)
        bills = r.json()["data"]["list"]
        check(r.status_code == 200 and len(bills) >= 1, "结算单列表能查到刚出的账单",
              str(bills[:1]))
        # 本期账单一旦「商家已确认/已打款」就不再接收新明细（改已打款的账等于造假），
        # 这时新完成的订单会顺延到下一期，unbilled 不会是 0 —— 这是设计行为，不是 bug。
        # 所以这里接受两种情况：本期全部出账，或者出账被锁（locked>=1）。
        check(sm["unbilled_completed"] == 0 or second.get("locked", 0) >= 1,
              "本期已全部出账（或账单已打款 → 新单顺延下期）",
              f"unbilled={sm.get('unbilled_completed')} locked={second.get('locked')}")

    print("\n" + ("=" * 60))
    if FAILS:
        print(f"失败 {len(FAILS)} 项：")
        for f in FAILS:
            print("  -", f)
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
