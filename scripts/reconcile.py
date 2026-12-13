# -*- coding: utf-8 -*-
"""对账校验：把库里已落的数据按业务规则重新算一遍。

用法：python scripts/reconcile.py
任何一条 CHECK 不通过，说明写入路径有 bug，不能上线。
"""
from __future__ import annotations

import sys

import pymysql

from app.core.config import settings


def main() -> int:
    conn = pymysql.connect(
        host=settings.mysql_host, port=settings.mysql_port, user=settings.mysql_user,
        password=settings.mysql_password, database=settings.mysql_db,
        charset="utf8mb4", cursorclass=pymysql.cursors.DictCursor,
    )

    def q(sql, args=None):
        with conn.cursor() as cur:
            cur.execute(sql, args)
            return cur.fetchall()

    problems: list[str] = []

    print("--- parent_order ---")
    for r in q("SELECT order_no, goods_amount, discount_amount, freight_amount,"
               " pay_amount, status FROM parent_order ORDER BY id"):
        print("  ", r)
        if r["pay_amount"] != r["goods_amount"] - r["discount_amount"] + r["freight_amount"]:
            problems.append(f"父单金额不平 {r['order_no']}")

    print("--- sub_order ---")
    for r in q("SELECT sub_order_no, merchant_id, goods_amount, discount_amount,"
               " pay_amount, commission_rate, commission_amount, merchant_receivable,"
               " status FROM sub_order ORDER BY id"):
        print("  ", r)
        if r["pay_amount"] != r["goods_amount"] - r["discount_amount"]:
            problems.append(f"子单金额不平 {r['sub_order_no']}")
        if r["merchant_receivable"] != r["pay_amount"] - r["commission_amount"]:
            problems.append(f"商家应收不平 {r['sub_order_no']}")

    print("--- 父子金额汇总 ---")
    for p in q("SELECT order_no, goods_amount, discount_amount, pay_amount FROM parent_order"):
        agg = q(
            "SELECT COALESCE(SUM(goods_amount),0) g, COALESCE(SUM(discount_amount),0) d,"
            " COALESCE(SUM(pay_amount),0) p FROM sub_order WHERE parent_order_no=%s",
            (p["order_no"],),
        )[0]
        ok = (agg["g"] == p["goods_amount"] and agg["d"] == p["discount_amount"]
              and agg["p"] == p["pay_amount"])
        print(f"  {p['order_no']}: 子单合计={agg['g']}/{agg['d']}/{agg['p']} "
              f"父单={p['goods_amount']}/{p['discount_amount']}/{p['pay_amount']} "
              f"{'OK' if ok else 'MISMATCH'}")
        if not ok:
            problems.append(f"父子汇总不平 {p['order_no']}")

    print("--- 行级分摊校验 ---")
    for s in q(
        "SELECT s.sub_order_no, s.goods_amount, s.discount_amount,"
        " (SELECT COALESCE(SUM(amount),0) FROM order_item i WHERE i.sub_order_no=s.sub_order_no) AS item_sum,"
        " (SELECT COALESCE(SUM(share_discount),0) FROM order_item i WHERE i.sub_order_no=s.sub_order_no) AS disc_sum"
        " FROM sub_order s ORDER BY s.id"
    ):
        c1 = s["item_sum"] == s["goods_amount"] - s["discount_amount"]
        c2 = s["disc_sum"] == s["discount_amount"]
        print(f"  {s['sub_order_no']}: 明细合计={s['item_sum']} "
              f"应收明细={s['goods_amount'] - s['discount_amount']} {'OK' if c1 else 'MISMATCH'}"
              f" | 分摊={s['disc_sum']} 应摊={s['discount_amount']} {'OK' if c2 else 'MISMATCH'}")
        if not (c1 and c2):
            problems.append(f"行级分摊不平 {s['sub_order_no']}")

    print("--- 库存对账：locked/sold 是否与子单状态对得上 ---")
    # 口径必须和写入路径一致：库存在**支付**时 locked->sold（不是发货时），
    # 所以 10 占 locked，20/30/40/50/60 占 sold，取消/退款已归还。
    #
    # 已退款（90/100）的件数不能简单当成"已归还"：
    #   - 未发货就退 → 货还在仓库，sold 减掉了；
    #   - 已发货仅退款 → 货在买家手上且不回来，sold 必须留着。
    # 光看子单状态区分不了这两种，所以直接用**库存流水**里真实的变动记录修正：
    #   AFTER_SALE_RETURN → delta_sold 为负（退款回补）
    #   EXCHANGE_OUT      → delta_sold 为正（换货新件出库）
    # 两者都带符号，直接求和即可；按件退、按金额退、换货三种路径都能覆盖。
    # 用 after_sale_item.restock_qty 不行：按金额退没有明细行。
    rows = q(
        "SELECT st.sku_id, st.total, st.locked, st.sold,"
        " COALESCE((SELECT SUM(i.qty) FROM order_item i"
        "           JOIN sub_order s ON s.sub_order_no = i.sub_order_no"
        "          WHERE i.sku_id = st.sku_id AND s.status = 10), 0) AS should_lock,"
        " COALESCE((SELECT SUM(i.qty) FROM order_item i"
        "           JOIN sub_order s ON s.sub_order_no = i.sub_order_no"
        "          WHERE i.sku_id = st.sku_id AND s.status IN (20,30,40,50,60)), 0)"
        " + COALESCE((SELECT SUM(i.qty) FROM order_item i"
        "           JOIN sub_order s ON s.sub_order_no = i.sub_order_no"
        "          WHERE i.sku_id = st.sku_id AND s.status IN (90,100)), 0)"
        " + COALESCE((SELECT SUM(l.delta_sold) FROM stock_log l"
        "          WHERE l.sku_id = st.sku_id"
        "            AND l.biz_type IN ('AFTER_SALE_RETURN','EXCHANGE_OUT')), 0)"
        "   AS should_sold,"
        " COALESCE((SELECT SUM(i.qty) FROM order_item i"
        "          WHERE i.sku_id = st.sku_id), 0) AS item_total"
        " FROM sku_stock st ORDER BY st.sku_id"
    )
    for r in rows:
        ok_lock = r["locked"] == r["should_lock"]
        # 种子/压测残留的 SKU 没有任何订单明细，此时 sold 无从校验，跳过而不是误报
        ok_sold = r["item_total"] == 0 or r["sold"] == r["should_sold"]
        inv = r["total"] >= r["locked"] + r["sold"] >= 0
        print(f"  sku{r['sku_id']}: total={r['total']} locked={r['locked']}"
              f"（应锁={r['should_lock']}） sold={r['sold']}（应售={r['should_sold']}）"
              f" {'OK' if ok_lock and ok_sold else 'MISMATCH'}"
              f" | 不变量{'OK' if inv else ' VIOLATED'}")
        if not ok_lock:
            problems.append(f"sku{r['sku_id']} 锁定数与待支付子单占用不符")
        if not ok_sold:
            problems.append(f"sku{r['sku_id']} 已售数与已支付子单不符")
        if not inv:
            problems.append(f"sku{r['sku_id']} 库存三态不变量被破坏")
        if not inv:
            problems.append(f"sku{r['sku_id']} 违反 total>=locked+sold")

    print("--- 库存流水与 locked 终值一致性 ---")
    for r in q(
        "SELECT st.sku_id, st.locked,"
        " COALESCE((SELECT SUM(delta_locked) FROM stock_log l WHERE l.sku_id=st.sku_id),0) AS log_sum"
        " FROM sku_stock st ORDER BY st.sku_id"
    ):
        ok = r["locked"] == r["log_sum"]
        print(f"  sku{r['sku_id']}: locked={r['locked']} 流水累计={r['log_sum']}"
              f" {'OK' if ok else 'MISMATCH'}")
        if not ok:
            problems.append(f"sku{r['sku_id']} 流水与库存不一致")

    print("--- 售后：退款金额不得超付，退款单与子单状态一致 ---")
    for r in q(
        "SELECT s.sub_order_no, s.status, s.pay_amount,"
        "       COALESCE((SELECT SUM(x.amount) FROM refund x"
        "                  WHERE x.sub_order_no = s.sub_order_no AND x.status = 1), 0)"
        "         AS refunded,"
        "       (SELECT COUNT(*) FROM after_sale a"
        "         WHERE a.sub_order_no = s.sub_order_no AND a.status = 50) AS tickets,"
        "       (SELECT COUNT(*) FROM refund x"
        "         WHERE x.sub_order_no = s.sub_order_no AND x.status = 1) AS refunds"
        "  FROM sub_order s"
        " WHERE s.status IN (90, 100)"
        "    OR EXISTS (SELECT 1 FROM refund x WHERE x.sub_order_no = s.sub_order_no)"
        " ORDER BY s.sub_order_no"
    ):
        over = r["refunded"] > r["pay_amount"]
        # 全额退款(90)必须退满，部分退款(100)必须没退满 —— 否则状态和数据自相矛盾
        if r["status"] == 90:
            consistent = r["refunded"] == r["pay_amount"]
        else:
            consistent = 0 < r["refunded"] < r["pay_amount"]
        one_per_ticket = r["refunds"] <= max(r["tickets"], 1)
        ok = not over and consistent and one_per_ticket
        print(f"  {r['sub_order_no']}: 状态={r['status']} 实付={r['pay_amount']}"
              f" 已退={r['refunded']} 工单={r['tickets']} 退款单={r['refunds']}"
              f" {'OK' if ok else 'MISMATCH'}")
        if over:
            problems.append(f"{r['sub_order_no']} 退款金额超过实付（超退）")
        if not consistent:
            problems.append(f"{r['sub_order_no']} 退款金额与子单状态不一致")
        if not one_per_ticket:
            problems.append(f"{r['sub_order_no']} 一张退款单对应多个工单")

    print("--- 按件退：明细金额之和必须等于工单退款额 ---")
    # 按件退的工单里，钱是按行分摊算出来的。明细之和与工单金额对不上，
    # 说明分摊逻辑或落库出了问题（比如某行金额被覆盖），必须当错误报出来。
    # 换货单（type=3）不适用：它按件记录明细，但退款额永远是 0。
    for r in q(
        "SELECT a.after_sale_no, a.refund_amount, a.status,"
        "       (SELECT COUNT(*) FROM after_sale_item i"
        "         WHERE i.after_sale_no = a.after_sale_no) AS line_cnt,"
        "       COALESCE((SELECT SUM(i.refund_amount) FROM after_sale_item i"
        "                  WHERE i.after_sale_no = a.after_sale_no), 0) AS line_sum,"
        "       COALESCE((SELECT SUM(i.qty) FROM after_sale_item i"
        "                  WHERE i.after_sale_no = a.after_sale_no), 0) AS qty_sum"
        "  FROM after_sale a"
        " WHERE a.status = 50"
        "   AND a.type <> 3"          # 换货不动钱，refund_amount 必然是 0
        "   AND EXISTS (SELECT 1 FROM after_sale_item i"
        "                WHERE i.after_sale_no = a.after_sale_no)"
        " ORDER BY a.after_sale_no"
    ):
        ok = r["line_cnt"] > 0 and r["line_sum"] == r["refund_amount"] and r["qty_sum"] > 0
        print(f"  {r['after_sale_no']}: 明细 {r['line_cnt']} 行 {r['qty_sum']} 件"
              f" 金额合计={r['line_sum']} 工单退款={r['refund_amount']}"
              f" {'OK' if ok else 'MISMATCH'}")
        if not ok:
            problems.append(
                f"{r['after_sale_no']} 按件明细金额合计 {r['line_sum']} "
                f"≠ 工单退款额 {r['refund_amount']}")

    print("--- 售后工单：进行中的工单必须占着子单的 REFUNDING ---")
    for a in q(
        "SELECT a.after_sale_no, a.status, a.sub_order_no, s.status AS sub_status"
        "  FROM after_sale a LEFT JOIN sub_order s ON s.sub_order_no = a.sub_order_no"
        " WHERE a.status IN (10, 20, 30, 40)"
    ):
        ok = a["sub_status"] == 80
        print(f"  {a['after_sale_no']}: 工单状态={a['status']} 子单状态={a['sub_status']}"
              f" {'OK' if ok else 'MISMATCH'}")
        if not ok:
            problems.append(f"{a['after_sale_no']} 进行中但子单不在 REFUNDING")

    print("--- 换货单：新件必须真的出过库，且绝不能有退款单 ---")
    for r in q(
        "SELECT a.after_sale_no, a.status, a.exchange_sku_id, a.exchange_qty,"
        " (SELECT COUNT(*) FROM refund f WHERE f.after_sale_no = a.after_sale_no)"
        "   AS refund_cnt,"
        " (SELECT COALESCE(SUM(l.delta_sold),0) FROM stock_log l"
        "   WHERE l.biz_type = 'EXCHANGE_OUT' AND l.biz_no = a.after_sale_no"
        "     AND l.sku_id = a.exchange_sku_id) AS out_qty"
        " FROM after_sale a WHERE a.type = 3 ORDER BY a.id"
    ):
        ok = True
        if r["exchange_sku_id"] is None or int(r["exchange_qty"]) <= 0:
            problems.append(f"{r['after_sale_no']} 换货单缺新商品/件数")
            ok = False
        if int(r["refund_cnt"]) != 0:
            # 换了货又退了钱 = 白送一件，这是资金损失，必须报出来
            problems.append(f"{r['after_sale_no']} 换货单出现了退款单")
            ok = False
        if int(r["status"]) == 50 and int(r["out_qty"]) != int(r["exchange_qty"]):
            problems.append(
                f"{r['after_sale_no']} 换货已完成但出库件数不符"
                f"（应 {r['exchange_qty']}，实 {r['out_qty']}）")
            ok = False
        print(f"  {r['after_sale_no']}: 状态={r['status']} 新SKU={r['exchange_sku_id']}"
              f" 件数={r['exchange_qty']} 出库={r['out_qty']}"
              f" 退款单={r['refund_cnt']} {'OK' if ok else 'MISMATCH'}")

    print("--- 结算单：账单合计必须等于明细求和，且满足金额恒等式 ---")
    for b in q(
        "SELECT b.bill_no, b.gmv, b.commission, b.refund_amount, b.platform_fee,"
        " b.settle_amount,"
        " (SELECT COALESCE(SUM(d.gmv),0) FROM settlement_detail d"
        "   WHERE d.bill_no=b.bill_no) AS d_gmv,"
        " (SELECT COALESCE(SUM(d.commission),0) FROM settlement_detail d"
        "   WHERE d.bill_no=b.bill_no) AS d_commission,"
        " (SELECT COALESCE(SUM(d.refund_amount),0) FROM settlement_detail d"
        "   WHERE d.bill_no=b.bill_no) AS d_refund,"
        " (SELECT COALESCE(SUM(d.settle_amount),0) FROM settlement_detail d"
        "   WHERE d.bill_no=b.bill_no) AS d_settle"
        " FROM settlement_bill b ORDER BY b.id"
    ):
        same = (b["gmv"] == b["d_gmv"] and b["commission"] == b["d_commission"]
                and b["refund_amount"] == b["d_refund"]
                and b["settle_amount"] == b["d_settle"])
        identity = b["settle_amount"] == (b["gmv"] - b["commission"]
                                          - b["refund_amount"] - b["platform_fee"])
        print(f"  {b['bill_no']}: 账单={b['gmv']}/{b['commission']}/{b['refund_amount']}"
              f"/{b['settle_amount']} 明细={b['d_gmv']}/{b['d_commission']}"
              f"/{b['d_refund']}/{b['d_settle']}"
              f" {'OK' if same and identity else 'MISMATCH'}")
        if not same:
            problems.append(f"账单与明细合计不一致 {b['bill_no']}")
        if not identity:
            problems.append(f"账单金额恒等式不成立 {b['bill_no']}")

    print()
    if problems:
        print(f"✗ 发现 {len(problems)} 处不平：")
        for p in problems:
            print("   -", p)
        return 1
    print("✓ 全部校验通过：父子金额、行级分摊、商家应收、库存不变量、流水累计、"
          "结算单、售后")
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
