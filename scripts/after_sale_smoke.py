# -*- coding: utf-8 -*-
"""售后退款端到端验证（打真实 HTTP + 真库，不是 TestClient）。

覆盖：
  1. 买家下单 → 支付 → 商家接单发货 → 买家确认收货
  2. 申请售后（退货退款）→ 子单立刻进入 REFUNDING（防止被完成/结算）
  3. 重复申请被挡（40901）—— 一个子单只能有一个进行中的工单
  4. 商家同意 → 待买家退货；此时钱还没退
  5. 买家填退货物流 → 待商家收货
  6. 商家确认收到 → 退款单落库 + 子单退款完成 + 库存回补 + 事件落 outbox
  7. 商家账单确认 → 财务打款（回填凭证），已打款的账单不能再动
  8. 按件退货（买 3 件只退 1 件）：金额分摊 + 只补 1 件库存
  9. 商家审核超时 → 系统自动同意（真退款 + audit_source=2 + outbox）
 10. 换货：旧件回仓 + 新件出库，全程不产生退款单

用法：
    python -m scripts.after_sale_smoke
前置：服务已启动在 127.0.0.1:8000
"""
from __future__ import annotations

import json
import random
import subprocess
import sys
import time

import httpx
from sqlalchemy import text

from datetime import datetime

from app.core.config import settings
from app.repository.mysql import MySqlRepository, build_engine
from app.services.after_sale_service import sweep_auto_audit_after_sales

BASE = "http://127.0.0.1:8000/api/v1"
ADDRESS = {"receiver_name": "售后收货人", "phone": "13700137000",
           "province": "江苏省", "city": "南京市", "district": "鼓楼区",
           "detail": "中山路 8 号"}
FAILS: list[str] = []


def check(cond: bool, label: str, extra: str = "") -> None:
    if cond:
        print(f"  ✓ {label}")
    else:
        print(f"  ✗ {label}  {extra}")
        FAILS.append(f"{label} {extra}")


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
    buyer_id = random.randint(700001, 799999)   # 每次跑用新买家，避免脏数据互相干扰
    hb = {"X-Buyer-Id": str(buyer_id)}
    engine = build_engine(settings.dsn, pool_size=3, max_overflow=3)

    with httpx.Client(timeout=30.0) as c:
        wait_up(c)

        # ---------------- 商家登录 ----------------
        print("\n== 1. 商家登录 ==")
        r = c.post(BASE + "/merchant/auth/login",
                   json={"username": "m001", "password": "m001123"})
        check(r.status_code == 200, "m001 登录成功", r.text[:120])
        data = r.json()["data"]
        h1 = {"Authorization": f"Bearer {data['token']}"}
        mid = data["merchant"]["id"]

        # ---------------- 造一个可售 SKU ----------------
        print("\n== 2. 建商品并上架 ==")
        payload = {"title": f"售后测试商品-{int(time.time()) % 100000}",
                   "subtitle": "", "category_id": 1, "status": 0,
                   "skus": [{"spec_text": "标准", "price": 5000, "stock": 20}]}
        r = c.post(BASE + "/merchant/products", json=payload, headers=h1)
        check(r.status_code == 201, "创建商品成功", r.text[:160])
        prod = r.json()["data"]
        sku_id = prod["skus"][0]["sku_id"]
        price = prod["skus"][0]["price"]
        r = c.patch(BASE + f"/merchant/products/{prod['spu_id']}/status",
                    json={"status": 2}, headers=h1)
        check(r.status_code == 200, "上架成功", r.text[:120])

        def stock() -> tuple[int, int, int]:
            r = c.get(BASE + f"/skus/{sku_id}/stock")
            d = r.json()["data"]
            return int(d["total"]), int(d["locked"]), int(d["sold"])

        total0, _, sold0 = stock()

        # ---------------- 下单 → 支付 → 发货 → 收货 ----------------
        print("\n== 3. 下单 → 支付 → 发货 → 收货 ==")
        r = c.post(BASE + "/orders", headers=hb,
                   json={"items": [{"sku_id": sku_id, "qty": 1}], "address": ADDRESS})
        check(r.status_code == 201, "下单成功", r.text[:160])
        order = r.json()["data"]
        order_no = order["order_no"]
        sub_no = order["sub_orders"][0]["sub_order_no"]

        r = c.post(BASE + f"/orders/{order_no}/pay-mock", headers=hb)
        check(r.status_code == 200, "模拟支付成功", r.text[:120])
        check(stock()[2] == sold0 + 1, "支付后 sold +1")

        r = c.post(BASE + f"/merchant/orders/{sub_no}/confirm", headers=h1)
        check(r.status_code == 200, "商家接单", r.text[:120])
        r = c.post(BASE + f"/merchant/orders/{sub_no}/ship", headers=h1,
                   json={"express_company": "顺丰", "tracking_no": f"SFAS{int(time.time())}"})
        check(r.status_code == 200, "商家发货", r.text[:160])

        r = c.post(BASE + f"/orders/{order_no}/receive", headers=hb)
        check(r.status_code == 200 and not r.json()["data"]["idempotent"],
              "买家确认收货", r.text[:120])

        # ---------------- 申请售后 ----------------
        print("\n== 4. 申请售后（退货退款）==")
        r = c.post(BASE + "/after-sales", headers=hb,
                   json={"sub_order_no": sub_no, "type": 2, "reason_code": "质量问题",
                         "reason_text": "面料有破损", "description": "开箱即发现破损"})
        check(r.status_code == 201, "申请售后成功", r.text[:200])
        t = r.json()["data"]
        as_no = t["after_sale_no"]
        check(t["status_name"] == "PENDING_AUDIT", "工单待商家审核")
        check(t["apply_amount"] == price, "默认申请全额退款", str(t["apply_amount"]))

        r = c.get(BASE + f"/merchant/orders/{sub_no}", headers=h1)
        check(r.json()["data"]["status_name"] == "REFUNDING",
              "申请后子单立刻进入 REFUNDING（防被完成/结算）",
              r.json()["data"]["status_name"])

        r = c.post(BASE + "/after-sales", headers=hb,
                   json={"sub_order_no": sub_no, "type": 1, "amount": 1})
        check(r.status_code == 409, "重复申请被挡（一单一个工单）", str(r.status_code))

        r = c.post(BASE + "/after-sales", headers={"X-Buyer-Id": "999999"},
                   json={"sub_order_no": sub_no, "type": 1})
        check(r.status_code == 404, "别人的订单申请售后 → 404", str(r.status_code))

        # ---------------- 商家审核 ----------------
        print("\n== 5. 商家同意退货 ==")
        r = c.post(BASE + f"/merchant/after-sales/{as_no}/approve", headers=h1)
        check(r.status_code == 200, "商家同意退货", r.text[:160])
        check(r.json()["data"]["status_name"] == "WAIT_RETURN", "进入待买家退货")

        with engine.connect() as conn:
            n = conn.execute(text("SELECT COUNT(*) FROM refund WHERE after_sale_no = :n"),
                             {"n": as_no}).scalar()
        check(int(n) == 0, "同意退货时还没有退款单（钱没动）")

        r = c.post(BASE + f"/merchant/after-sales/{as_no}/reject", headers=h1,
                   json={"reject_reason": "已同意，不该走到这里"})
        check(r.status_code == 409, "已审核的工单不能再驳回", str(r.status_code))

        # ---------------- 买家寄回 ----------------
        print("\n== 6. 买家退货 → 商家收货 ==")
        r = c.post(BASE + f"/after-sales/{as_no}/return", headers=hb,
                   json={"company": "顺丰", "return_no": "SFRETURN123"})
        check(r.status_code == 200, "买家填写退货物流", r.text[:160])
        check(r.json()["data"]["status_name"] == "WAIT_RECEIVE", "进入待商家收货")

        r = c.post(BASE + f"/merchant/after-sales/{as_no}/confirm-return", headers=h1,
                   json={"accepted": True})
        check(r.status_code == 200, "商家确认收到退货", r.text[:200])
        done = r.json()["data"]
        check(done["status_name"] == "FINISHED", "工单已完成")
        check(done["refund_no"] and done["refund_no"].startswith("RF"),
              "退款单号已回填", str(done.get("refund_no")))
        check(done["refund_amount"] == price, "退款金额 = 实付", str(done["refund_amount"]))

        # ---------------- 落库与库存校验 ----------------
        print("\n== 7. 退款落库 + 库存回补 ==")
        with engine.connect() as conn:
            ref = conn.execute(
                text("SELECT refund_no, amount, status FROM refund WHERE after_sale_no = :n"),
                {"n": as_no}).mappings().first()
            sub_status = conn.execute(
                text("SELECT status FROM sub_order WHERE sub_order_no = :s"),
                {"s": sub_no}).scalar()
            log = conn.execute(
                text("SELECT delta_sold FROM stock_log WHERE biz_type='AFTER_SALE_RETURN'"
                     " AND biz_no = :n"), {"n": ref["refund_no"]}).all()
            events = [r[0] for r in conn.execute(
                text("SELECT event_type FROM outbox WHERE aggregate_id = :n"),
                {"n": as_no}).all()]
        check(ref is not None and int(ref["status"]) == 1, "退款单落库且状态=成功")
        check(int(sub_status) == 90, "子单状态=REFUNDED(90)", str(sub_status))
        check([int(r[0]) for r in log] == [-1], "库存流水记了退款回补 -1", str(log))
        check("after_sale.applied" in events and "after_sale.refunded" in events,
              "申请/退款事件都落 outbox", str(events))

        total1, _, sold1 = stock()
        check(sold1 == sold0, "已售量回到退款前（货回仓）", f"{sold0} -> {sold1}")
        check(total1 == total0, "库存总量未被凭空放大", f"{total0} -> {total1}")

        # 再退一次钱：子单已不是 REFUNDING，工单已完成，必须被挡住
        r = c.post(BASE + f"/after-sales/{as_no}/return", headers=hb,
                   json={"company": "顺丰", "return_no": "SFXXX"})
        check(r.status_code == 409, "已完成工单不能再走退货流程", str(r.status_code))

        # ---------------- 结算不受这笔影响 ----------------
        print("\n== 8. 退款单不进结算（只做冲正）==")
        out = subprocess.run(
            [sys.executable, "-m", "scripts.reconcile"],
            capture_output=True, text=True, timeout=180)
        check(out.returncode == 0, "对账通过（含结算单校验）", out.stderr[-300:])

        # ---------------- 账单确认 → 打款 ----------------
        print("\n== 9. 账单确认 → 财务打款 ==")
        # 前面那单已经在第 7 段退干净了（子单 90），不可能有已完成子单。
        # 所以这一段自己造一单走完履约，否则就只能依赖"上次跑批的残留账单"，
        # 换台机器或清库重跑必然红。
        r = c.get(BASE + "/merchant/settlement/bills", headers=h1, params={"size": 5})
        if not r.json()["data"]["list"]:
            buyer_s = random.randint(800001, 899999)
            hs = {"X-Buyer-Id": str(buyer_s)}
            r = c.post(BASE + "/orders", headers=hs,
                       json={"items": [{"sku_id": sku_id, "qty": 1}],
                             "address": ADDRESS})
            o = r.json()["data"]
            sub_s = o["sub_orders"][0]["sub_order_no"]
            c.post(BASE + f"/orders/{o['order_no']}/pay-mock", headers=hs)
            c.post(BASE + f"/merchant/orders/{sub_s}/confirm", headers=h1)
            c.post(BASE + f"/merchant/orders/{sub_s}/ship", headers=h1,
                   json={"express_company": "顺丰",
                         "tracking_no": f"SFSB{int(time.time())}"})
            c.post(BASE + f"/orders/{o['order_no']}/receive", headers=hs)
            # 结算只认 COMPLETED(60)：把售后期置 0，让已收货的单立刻转完成
            subprocess.run([sys.executable, "-m", "scripts.worker", "--once",
                            "--after-sale-days", "0", "--sink", "log"],
                           capture_output=True, text=True, timeout=180)
            # 必须指定"当天"周期：不带 --period 时按商家 T+N 跑**上一期**，
            # 而刚完成的单是今天的，落在上一期之外，会生成 0 张账单
            today = datetime.now().strftime("%Y-%m-%d")
            subprocess.run([sys.executable, "-m", "scripts.settle",
                            "--period", f"{today}:{today}"],
                           capture_output=True, text=True, timeout=180)
        r = c.get(BASE + "/merchant/settlement/bills", headers=h1, params={"size": 5})
        bills = r.json()["data"]["list"]
        check(r.status_code == 200 and bills, "能查到结算单", str(len(bills)))
        if bills:
            bill_no = bills[0]["bill_no"]
            status0 = bills[0]["status"]
            if status0 == 0:
                r = c.post(BASE + f"/merchant/settlement/bills/{bill_no}/confirm",
                           headers=h1, json={"note": "金额核对无误"})
                check(r.status_code == 200, "商家确认账单", r.text[:160])
                check(r.json()["data"]["status_name"] == "商家已确认", "状态=商家已确认")
                r = c.post(BASE + f"/merchant/settlement/bills/{bill_no}/reject",
                           headers=h1, json={"note": "想反悔"})
                check(r.status_code == 409, "已确认账单不能再驳回", str(r.status_code))

                out = subprocess.run(
                    [sys.executable, "-m", "scripts.payout", "--bill", bill_no,
                     "--voucher", "TSMOKE001", "--json"],
                    capture_output=True, text=True, timeout=120)
                check(out.returncode == 0, "财务打款成功", out.stderr[-300:])
                res = json.loads(out.stdout)
                check(len(res["paid"]) == 1, "恰好打款 1 张", str(res["skipped"])[:120])
                r = c.get(BASE + "/merchant/settlement/bills", headers=h1, params={"size": 5})
                hit = next((b for b in r.json()["data"]["list"]
                            if b["bill_no"] == bill_no), None)
                check(hit and hit["status_name"] == "已打款", "账单状态=已打款")
            else:
                # 重跑场景：本期账单已经确认/打款过了，这里只验证"已打款不能再动"
                check(bills[0]["status_name"] in ("商家已确认", "已打款"),
                      "本期账单已确认/已打款（重跑）", bills[0]["status_name"])

            out = subprocess.run(
                [sys.executable, "-m", "scripts.payout", "--bill", bill_no, "--json"],
                capture_output=True, text=True, timeout=120)
            again = json.loads(out.stdout)
            check(again["paid"] == [], "重复打款被挡（不会二次打钱）",
                  str(again["skipped"])[:120])

        # ---------------- 按件退货 ----------------
        # 前面那单只买了 1 件，"退一件"和"退整单"看不出区别。
        # 这一单买 3 件只退 1 件：金额该是 1/3，库存也只该补 1 件。
        print("\n== 10. 按件退货：买 3 件只退 1 件 ==")
        buyer2 = random.randint(800001, 899999)
        hb2 = {"X-Buyer-Id": str(buyer2)}
        r = c.post(BASE + "/orders", headers=hb2,
                   json={"items": [{"sku_id": sku_id, "qty": 3}], "address": ADDRESS})
        check(r.status_code == 201, "3 件订单创建成功", r.text[:160])
        order2 = r.json()["data"]
        sub2 = order2["sub_orders"][0]["sub_order_no"]
        pay2 = int(order2["sub_orders"][0]["pay_amount"])

        c.post(BASE + f"/orders/{order2['order_no']}/pay-mock", headers=hb2)
        c.post(BASE + f"/merchant/orders/{sub2}/confirm", headers=h1)
        c.post(BASE + f"/merchant/orders/{sub2}/ship", headers=h1,
               json={"express_company": "顺丰", "tracking_no": f"SFAS2{int(time.time())}"})
        c.post(BASE + f"/orders/{order2['order_no']}/receive", headers=hb2)
        _, _, sold_before = stock()

        # 件数和金额同时传且对不上：不能替买家猜，直接拒绝
        r = c.post(BASE + "/after-sales", headers=hb2,
                   json={"sub_order_no": sub2, "type": 2, "amount": 123,
                         "items": [{"sku_id": sku_id, "qty": 1}]})
        check(r.status_code == 400, "件数与金额同传不一致 → 400", str(r.status_code))

        r = c.post(BASE + "/after-sales", headers=hb2,
                   json={"sub_order_no": sub2, "type": 2, "reason_code": "质量问题",
                         "items": [{"sku_id": sku_id, "qty": 1}]})
        check(r.status_code == 201, "按件申请成功", r.text[:200])
        t2 = r.json()["data"]
        as2 = t2["after_sale_no"]
        expect_one = pay2 // 3
        check(t2["apply_amount"] == expect_one,
              f"退 1 件金额 = 全额 1/3（{expect_one}）", str(t2["apply_amount"]))
        check(t2["item_qty"] == 1 and t2["items"][0]["qty"] == 1, "明细件数 = 1")

        # 超件：只买了 3 件，不能退 4 件（先撤销刚才那单再试，避免占位冲突）
        c.post(BASE + f"/after-sales/{as2}/cancel", headers=hb2)
        r = c.post(BASE + "/after-sales", headers=hb2,
                   json={"sub_order_no": sub2, "type": 2,
                         "items": [{"sku_id": sku_id, "qty": 4}]})
        check(r.status_code == 400, "退件数超过下单件数 → 400", str(r.status_code))
        check(sold_before == stock()[2], "撤销后库存不变（钱没动、货没回）")

        # 重新按件退 1 件走完全流程
        r = c.post(BASE + "/after-sales", headers=hb2,
                   json={"sub_order_no": sub2, "type": 2, "reason_code": "质量问题",
                         "items": [{"sku_id": sku_id, "qty": 1}]})
        check(r.status_code == 201, "撤销后可再次申请", r.text[:160])
        as2 = r.json()["data"]["after_sale_no"]
        c.post(BASE + f"/merchant/after-sales/{as2}/approve", headers=h1)
        c.post(BASE + f"/after-sales/{as2}/return", headers=hb2,
               json={"company": "顺丰", "return_no": "SFRET2"})
        r = c.post(BASE + f"/merchant/after-sales/{as2}/confirm-return", headers=h1,
                   json={"accepted": True})
        check(r.status_code == 200, "商家确认收货 → 退款", r.text[:200])
        done2 = r.json()["data"]
        check(done2["status_name"] == "FINISHED", "按件工单已完成")
        check(done2["refund_amount"] == expect_one, "退款额 = 1 件的钱",
              str(done2["refund_amount"]))

        _, _, sold_after = stock()
        check(sold_after == sold_before - 1,
              "库存只补 1 件（不是整单 3 件）", f"{sold_before} -> {sold_after}")

        with engine.connect() as conn:
            item = conn.execute(
                text("SELECT qty, refund_amount, restock_qty, line_qty, line_amount"
                     "  FROM after_sale_item WHERE after_sale_no = :n"),
                {"n": as2}).mappings().first()
            s2 = conn.execute(
                text("SELECT s.status,"
                     " (SELECT COALESCE(SUM(r.amount),0) FROM refund r"
                     "   WHERE r.sub_order_no = s.sub_order_no AND r.status = 1)"
                     "   AS refunded_amount"
                     "  FROM sub_order s WHERE s.sub_order_no = :s"),
                {"s": sub2}).mappings().first()
            logs = conn.execute(
                text("SELECT delta_sold FROM stock_log WHERE biz_type='AFTER_SALE_RETURN'"
                     " AND biz_no = (SELECT refund_no FROM refund WHERE after_sale_no = :n)"),
                {"n": as2}).all()
        check(item is not None and int(item["qty"]) == 1, "明细落库 qty=1", str(dict(item or {})))
        check(int(item["restock_qty"]) == 1, "明细记录了回补 1 件")
        check(int(item["line_qty"]) == 3 and int(item["line_amount"]) == pay2,
              "明细存了行快照（3 件 / 全额）", f"{item['line_qty']} 件 {item['line_amount']} 分")
        check(int(s2["status"]) == 100, "子单 = PARTIAL_REFUNDED(100)", str(s2["status"]))
        check(int(s2["refunded_amount"]) == expect_one, "子单已退金额只记 1 件的钱",
              str(s2["refunded_amount"]))
        check([int(r[0]) for r in logs] == [-1], "库存流水 delta_sold = -1", str(logs))

        # 还剩 2 件可退：同一子单可以再申请（部分退款不是终点）
        r = c.post(BASE + "/after-sales", headers=hb2,
                   json={"sub_order_no": sub2, "type": 2,
                         "items": [{"sku_id": sku_id, "qty": 2}]})
        check(r.status_code == 201, "部分退款后还能退剩下的 2 件", r.text[:160])
        rest = r.json()["data"]
        check(rest["apply_amount"] == pay2 - expect_one,
              "剩下 2 件金额 = 总额 - 已退", str(rest["apply_amount"]))
        c.post(BASE + f"/after-sales/{rest['after_sale_no']}/cancel", headers=hb2)

        out = subprocess.run(
            [sys.executable, "-m", "scripts.reconcile"],
            capture_output=True, text=True, timeout=180)
        check(out.returncode == 0, "按件退款后对账仍然通过", out.stderr[-300:])

        # ---------------- 商家审核超时 → 系统自动同意 ----------------
        # 商家不审的工单会把买家的钱永远卡住。这里走真库 + 真服务：
        # 把 applied_at 往前拨 49 小时（不改业务代码），再跑一遍扫描。
        print("\n== 11. 商家审核超时 → 系统自动同意 ==")
        buyer3 = random.randint(800001, 899999)
        hb3 = {"X-Buyer-Id": str(buyer3)}
        r = c.post(BASE + "/orders", headers=hb3,
                   json={"items": [{"sku_id": sku_id, "qty": 1}], "address": ADDRESS})
        check(r.status_code == 201, "超时场景订单创建成功", r.text[:160])
        order3 = r.json()["data"]
        sub3 = order3["sub_orders"][0]["sub_order_no"]
        c.post(BASE + f"/orders/{order3['order_no']}/pay-mock", headers=hb3)
        c.post(BASE + f"/merchant/orders/{sub3}/confirm", headers=h1)
        c.post(BASE + f"/merchant/orders/{sub3}/ship", headers=h1,
               json={"express_company": "顺丰", "tracking_no": f"SFAS3{int(time.time())}"})
        c.post(BASE + f"/orders/{order3['order_no']}/receive", headers=hb3)

        r = c.post(BASE + "/after-sales", headers=hb3,
                   json={"sub_order_no": sub3, "type": 1, "reason_code": "未收到"})
        check(r.status_code == 201, "仅退款申请成功（待商家审核）", r.text[:200])
        as3 = r.json()["data"]["after_sale_no"]
        _, _, sold3 = stock()

        repo3 = MySqlRepository(engine)
        # ① 还没到时限：一条都不能动
        early = sweep_auto_audit_after_sales(repo3)
        r = c.get(BASE + f"/after-sales/{as3}", headers=hb3)
        check(r.json()["data"]["status"] == 10, "未超时不被自动同意",
              str(r.json()["data"]["status"]))
        check(as3 not in early["approved_after_sales"], "扫描结果里也没有它")

        # ② 拨到 49 小时前：超过 48 小时时限
        with engine.connect() as conn:
            conn.execute(
                text("UPDATE after_sale SET applied_at = DATE_SUB(NOW(),"
                     " INTERVAL 49 HOUR) WHERE after_sale_no = :n"), {"n": as3})
            conn.commit()

        late = sweep_auto_audit_after_sales(repo3)
        check(as3 in late["approved_after_sales"], "超时工单被系统自动同意",
              str(late["scanned"]))
        check(len(late["refund_nos"]) >= 1, "自动同意时真的执行了退款（不是只改状态）",
              str(late["refund_nos"]))

        r = c.get(BASE + f"/after-sales/{as3}", headers=hb3)
        d = r.json()["data"]
        check(d["status"] == 50, "工单 = FINISHED(50)", str(d["status"]))
        check(bool(d["refund_no"]), "回填了退款单号", str(d["refund_no"]))
        check(d["audit_source"] == 2, "审核来源 = 系统自动", str(d["audit_source"]))
        check(d["auto_audited"] is True, "VO 标出 auto_audited")

        # 已发货的仅退款：货在买家手上，一件都不该补库存
        check(stock() == (total0, 0, sold3), "库存未回补（货已发出）",
              str(stock()))

        with engine.connect() as conn:
            ev = conn.execute(
                text("SELECT COUNT(*) FROM outbox WHERE event_type='after_sale.auto_approved'"
                     " AND aggregate_id = :n"), {"n": as3}).scalar()
            src = conn.execute(
                text("SELECT audit_source FROM after_sale WHERE after_sale_no = :n"),
                {"n": as3}).scalar()
        check(int(ev) == 1, "outbox 落了 after_sale.auto_approved 事件", str(ev))
        check(int(src) == 2, "库里 audit_source = 2", str(src))

        out = subprocess.run(
            [sys.executable, "-m", "scripts.reconcile"],
            capture_output=True, text=True, timeout=180)
        check(out.returncode == 0, "自动同意后对账仍然通过", out.stderr[-300:])

        # ---------------- 换货：旧件回仓 + 新件出库，钱不动 ----------------
        print("\n== 12. 换货：同价换另一件，钱一分不动 ==")
        payload = {"title": f"换货目标商品-{int(time.time()) % 100000}",
                   "subtitle": "", "category_id": 1, "status": 0,
                   "skus": [{"spec_text": "换货用", "price": price, "stock": 10}]}
        r = c.post(BASE + "/merchant/products", json=payload, headers=h1)
        check(r.status_code == 201, "换货目标商品创建成功", r.text[:160])
        new_sku = r.json()["data"]["skus"][0]["sku_id"]
        c.patch(BASE + f"/merchant/products/{r.json()['data']['spu_id']}/status",
                json={"status": 2}, headers=h1)

        buyer4 = random.randint(800001, 899999)
        hb4 = {"X-Buyer-Id": str(buyer4)}
        r = c.post(BASE + "/orders", headers=hb4,
                   json={"items": [{"sku_id": sku_id, "qty": 1}], "address": ADDRESS})
        order4 = r.json()["data"]
        sub4 = order4["sub_orders"][0]["sub_order_no"]
        c.post(BASE + f"/orders/{order4['order_no']}/pay-mock", headers=hb4)
        c.post(BASE + f"/merchant/orders/{sub4}/confirm", headers=h1)
        c.post(BASE + f"/merchant/orders/{sub4}/ship", headers=h1,
               json={"express_company": "顺丰", "tracking_no": f"SFEX{int(time.time())}"})
        c.post(BASE + f"/orders/{order4['order_no']}/receive", headers=hb4)

        # 价差不能换：新 SKU 同价才允许，价差要走退货退款
        r = c.post(BASE + "/after-sales", headers=hb4,
                   json={"sub_order_no": sub4, "type": 3,
                         "items": [{"sku_id": sku_id, "qty": 1}],
                         "exchange_sku_id": new_sku, "exchange_qty": 2})
        check(r.status_code == 400, "换货件数与被换件数不一致 → 400", str(r.status_code))

        r = c.post(BASE + "/after-sales", headers=hb4,
                   json={"sub_order_no": sub4, "type": 3, "reason_code": "尺码不合适",
                         "items": [{"sku_id": sku_id, "qty": 1}],
                         "exchange_sku_id": new_sku, "exchange_qty": 1})
        check(r.status_code == 201, "换货申请成功", r.text[:200])
        ex = r.json()["data"]
        check(ex["type"] == 3 and ex["type_name"] == "EXCHANGE", "类型 = EXCHANGE")
        check(ex["exchange_sku_id"] == new_sku, "记录了换货目标 SKU")
        check(ex["apply_amount"] == price, "金额只作记录（同价）", str(ex["apply_amount"]))

        r = c.post(BASE + f"/merchant/after-sales/{ex['after_sale_no']}/approve",
                   headers=h1)
        check(r.json()["data"]["status"] == 20, "商家同意 → 待买家寄回",
              str(r.json()["data"]["status"]))
        c.post(BASE + f"/after-sales/{ex['after_sale_no']}/return", headers=hb4,
               json={"company": "顺丰", "return_no": "RTEX0001"})
        r = c.post(BASE + f"/merchant/after-sales/{ex['after_sale_no']}/confirm-return",
                   headers=h1, json={"accepted": True})
        check(r.json()["data"]["status"] == 45, "确认收到旧件 → 待发新件",
              str(r.json()["data"]["status"]))
        check(stock() == (total0, 0, sold3), "旧件回仓：sold 减 1（净回到换货前）",
              str(stock()))

        r = c.post(BASE + f"/merchant/after-sales/{ex['after_sale_no']}/ship-exchange",
                   headers=h1,
                   json={"express_company": "顺丰", "tracking_no": "RTEX0002"})
        check(r.status_code == 200 and r.json()["data"]["status"] == 50,
              "发出新件 → 工单完成", r.text[:200])
        d = r.json()["data"]
        check(d["exchange_tracking_no"] == "RTEX0002", "回填换货物流单号")
        ns = c.get(BASE + f"/skus/{new_sku}/stock").json()["data"]
        check((int(ns["total"]), int(ns["sold"])) == (10, 1), "新件出库：sold 加 1",
              f"{ns['total']}/{ns['sold']}")

        with engine.connect() as conn:
            ref = conn.execute(
                text("SELECT COUNT(*) FROM refund WHERE after_sale_no = :n"),
                {"n": ex["after_sale_no"]}).scalar()
            st4 = conn.execute(
                text("SELECT status FROM sub_order WHERE sub_order_no = :s"),
                {"s": sub4}).scalar()
            out_log = conn.execute(
                text("SELECT delta_sold FROM stock_log WHERE biz_type='EXCHANGE_OUT'"
                     " AND biz_no = :n AND sku_id = :s"),
                {"n": ex["after_sale_no"], "s": new_sku}).scalar()
        check(int(ref) == 0, "换货全程没有退款单（钱一分没动）", str(ref))
        # 申请前这单已经确认收货，所以回到 50(RECEIVED) 而不是 40
        check(int(st4) == 50, "子单回到申请前状态（已收货）", str(st4))
        check(int(out_log) == 1, "换货出库流水 delta_sold = +1", str(out_log))

        out = subprocess.run(
            [sys.executable, "-m", "scripts.reconcile"],
            capture_output=True, text=True, timeout=180)
        check(out.returncode == 0, "换货后对账仍然通过", out.stderr[-300:])

    print()
    if FAILS:
        print(f"✗ {len(FAILS)} 项失败：")
        for f in FAILS:
            print(f"  - {f}")
        return 1
    print("✓ 售后退款全链路验证通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
