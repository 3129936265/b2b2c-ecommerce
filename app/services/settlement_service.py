# -*- coding: utf-8 -*-
"""结算单生成（T+N 批次）。

三条硬规则，全部来自"账对不平"的真实事故：

1. **佣金不重算**：佣金在下单时算好落库（sub_order.commission_amount），
   结算只搬运。重算会让历史订单金额随费率变动漂移，对账永远差几毛钱。

2. **只按明细求和**：账单合计 = settlement_detail 的 SUM(gmv/commission/refund/settle)，
   不用 Python 累加。二者一旦分头计算，迟早出现"总额与明细差 1 分"的悬案。

3. **跨期退款只做冲正，不改历史账单**：已打款的账单是法律凭证，改它等于造假。
   退款在**当期**插一条 item_type=2 的明细把金额抵掉：
       type1 正常：gmv=实付, commission=佣金, refund=0,     settle=应收
       type2 冲正：gmv=0,   commission=0,   refund=应收,   settle=-应收
   于是账单恒等式 `settle = gmv - commission - refund - fee` 在两层都成立，
   refund_amount 同时保留了"本期退了多少钱"这个可读信息。

幂等由两道唯一键兜底：
  - uk_merchant_period  : 同一商家同一周期只有一张账单
  - uk_bill_order       : 同一子单同一类型只有一条明细
所以批次可以放心重跑（补数、修数据、并发双跑都不会多算钱）。
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

from app.domain.after_sale import merchant_share
from app.domain.commission import calc_settlement_amount

__all__ = [
    "bill_period", "generate_bills", "build_item", "preview_bills",
]


def bill_period(cycle_days: int, today: date | None = None) -> tuple[date, date]:
    """按 T+N 周期算出"刚结束的那个完整周期"。

    例：cycle=7、today=2026-12-12 → (2026-12-05, 2026-12-11)。
    为什么不含今天：当天的订单还在售后期里飘着，把它们算进本期账单
    只会让商家看着一笔随时可能退款的收入。
    """
    if cycle_days <= 0:
        raise ValueError("结算周期必须为正数")
    today = today or date.today()
    end = today - timedelta(days=1)
    start = end - timedelta(days=cycle_days - 1)
    return start, end


def build_item(sub: dict, *, item_type: int = 1) -> dict:
    """把一条子单转成结算明细。金额语义见模块注释。"""
    if item_type == 1:
        gmv = sub["pay_amount"]
        commission = sub["commission_amount"]
        refund = 0
        settle = calc_settlement_amount(gmv, commission, refund)
        return {"sub_order_no": sub["sub_order_no"], "gmv": gmv,
                "commission": commission, "refund_amount": refund,
                "settle_amount": settle, "item_type": 1}
    if item_type == 2:
        # 冲正：把原来记过的应收抵掉（负结算），成交额不动。
        #
        # 全额退款时抵掉的就是下单快照里的 merchant_receivable；
        # 部分退款时只能抵"商家真正损失的那部分" —— 买家退 100，其中佣金那份额度
        # 是平台让利的，从商家账上扣就等于让商家替平台承担佣金。
        # 坡度用比例法算：商家承担 = 退款额 - round(退款额 × 佣金率)。
        pay = int(sub["pay_amount"])
        refunded = int(sub.get("refunded_amount") or pay)
        refund = merchant_share(refund_amount=min(refunded, pay),
                                pay_amount=pay,
                                commission_amount=int(sub["commission_amount"]))
        settle = calc_settlement_amount(0, 0, refund)
        return {"sub_order_no": sub["sub_order_no"], "gmv": 0, "commission": 0,
                "refund_amount": refund, "settle_amount": settle, "item_type": 2}
    raise ValueError(f"未知明细类型：{item_type}")


def _collect(repo, merchant_id: int, period_end: date) -> tuple[list[dict], list[dict]]:
    normal = [build_item(s, item_type=1)
              for s in repo.unbilled_completed_subs(merchant_id, period_end)]
    reversal = [build_item(s, item_type=2) for s in repo.refund_subs_needing_reversal(merchant_id)]
    return normal, reversal


def preview_bills(repo, *, merchants: list[dict],
                  period_start: date, period_end: date) -> list[dict]:
    """只算不写，用于 --dry-run 和跑批前核对。"""
    out = []
    for m in merchants:
        normal, reversal = _collect(repo, m["merchant_id"], period_end)
        if not normal and not reversal:
            continue
        gmv = sum(i["gmv"] for i in normal)
        commission = sum(i["commission"] for i in normal)
        refund = sum(i["refund_amount"] for i in reversal)
        settle = sum(i["settle_amount"] for i in normal + reversal)
        out.append({
            # 预览还没落库，bill_no 用占位；格式与正式账单一致，便于人眼核对
            "bill_no": f"(待生成)SB{period_end:%Y%m%d}{m['merchant_id']}",
            "merchant_id": m["merchant_id"], "name": m["name"],
            "period_start": str(period_start), "period_end": str(period_end),
            "orders": len(normal), "reversals": len(reversal),
            "gmv": gmv, "commission": commission, "refund_amount": refund,
            "settle_amount": settle,
            "check": settle == calc_settlement_amount(gmv, commission, refund),
        })
    return out


def generate_bills(repo, *, period_start: date | None = None,
                   period_end: date | None = None, merchant_ids: list[int] | None = None,
                   today: date | None = None, dry_run: bool = False,
                   now: datetime | None = None) -> dict:
    """跑一批结算单。

    period_start/period_end 显式给了就用（补历史账），否则按每个商家自己的
    T+N 周期算刚结束的周期——不同商家周期不同，所以按商家取。
    """
    merchants = repo.settlement_merchants(only=merchant_ids)
    if dry_run:
        # dry-run 也要按商家各自周期算，否则预览和实跑不是一回事
        rows = []
        for m in merchants:
            s, e = (period_start, period_end) if period_start and period_end \
                else bill_period(m["settlement_cycle"], today)
            rows.extend(preview_bills(repo, merchants=[m], period_start=s, period_end=e))
        return {"dry_run": True, "bills": rows,
                "settle_total": sum(r["settle_amount"] for r in rows),
                "checked": all(r["check"] for r in rows)}

    bills: list[dict] = []
    locked: list[dict] = []
    for m in merchants:
        s, e = (period_start, period_end) if period_start and period_end \
            else bill_period(m["settlement_cycle"], today)
        normal, reversal = _collect(repo, m["merchant_id"], e)
        if not normal and not reversal:
            continue
        bill = repo.save_settlement_bill(
            m["merchant_id"], period_start=s, period_end=e,
            items=normal + reversal, now=now,
        )
        bill["name"] = m["name"]
        bill["orders"] = len(normal)
        bill["reversals"] = len(reversal)
        bill["balanced"] = bill["settle_amount"] == calc_settlement_amount(
            bill["gmv"], bill["commission"], bill["refund_amount"], bill["platform_fee"])
        (locked if bill["locked"] else bills).append(bill)

    return {
        "dry_run": False,
        "generated": len(bills),
        "locked": len(locked),
        "bills": bills,
        "locked_bills": locked,
        "settle_total": sum(b["settle_amount"] for b in bills),
        "unbalanced": [b for b in bills if not b["balanced"]],
    }
