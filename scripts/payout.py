# -*- coding: utf-8 -*-
"""结算打款（财务侧批处理）。

用法：
  python -m scripts.payout --list                              # 待打款清单
  python -m scripts.payout --bill SB20261212101 --voucher T20261212001
  python -m scripts.payout --all --dry-run                     # 看一遍会打多少
  python -m scripts.payout --all --voucher-batch T20261212      # 批量打款

为什么打款是脚本而不是商家接口：
  打款是**平台对商家**的动作，商家自己点"已打款"等于让收款方确认自己收了钱。
  所以商家只能"确认账单金额"，打款只由财务批量执行并回填凭证。

为什么必须回填凭证号：
  settlement_bill.paid_voucher 是这笔钱的唯一线下凭据。打了款没凭证，
  商家说没收到时财务没有任何东西可查——这类纠纷最后都变成"再打一次"。
"""
from __future__ import annotations

import argparse
import sys
from datetime import datetime

from app.core.config import settings
from app.repository.merchant_mysql import MerchantRepository
from app.repository.mysql import build_engine

MONEY_KEYS = ("gmv", "commission", "refund_amount", "platform_fee", "settle_amount")


def _yuan(fen: int) -> str:
    return f"{fen / 100:.2f}"


def _print_bill(b: dict) -> None:
    print(f"  {b['bill_no']}  商家#{b['merchant_id']}  "
          f"{b['period_start']}~{b['period_end']}  "
          f"应结 ¥{_yuan(b['settle_amount'])}  "
          f"状态 {b['status_name']}"
          + (f"  凭证 {b['paid_voucher']}" if b.get("paid_voucher") else ""))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="结算单打款")
    ap.add_argument("--list", action="store_true", help="只列待打款清单")
    ap.add_argument("--bill", action="append", default=[],
                    help="指定账单号，可重复传")
    ap.add_argument("--all", action="store_true", help="打款全部已确认账单")
    ap.add_argument("--merchant", type=int, default=None, help="限定商家")
    ap.add_argument("--voucher", default="", help="打款凭证号（单张时用）")
    ap.add_argument("--voucher-batch", default="", help="批量凭证号前缀")
    ap.add_argument("--dry-run", action="store_true", help="只预览，不改状态")
    ap.add_argument("--json", action="store_true", help="机器可读输出")
    args = ap.parse_args(argv)

    if not (args.list or args.bill or args.all):
        ap.print_help()
        return 2

    engine = build_engine(settings.dsn)
    repo = MerchantRepository(engine)

    if args.list:
        rows = repo.payout_candidates(merchant_id=args.merchant,
                                      bill_nos=args.bill or None)
        total = sum(b["settle_amount"] for b in rows)
        if args.json:
            import json
            print(json.dumps({"bills": rows, "total": total}, ensure_ascii=False,
                             default=str))
            return 0
        print(f"待打款 {len(rows)} 张，合计 ¥{_yuan(total)}")
        for b in rows:
            _print_bill(b)
        return 0

    if args.all:
        bills = repo.payout_candidates(merchant_id=args.merchant,
                                       bill_nos=args.bill or None)
    else:
        # 显式指定单号：不受 status=1 限制，方便财务补打（下面会自己校验状态）
        bills = [b for b in (repo.get_bill(no) for no in args.bill) if b]

    if not bills:
        print("没有需要打款的账单（只有「商家已确认」的账单才能打款）")
        return 0

    paid, skipped = [], []
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    for b in bills:
        voucher = args.voucher or f"{args.voucher_batch or 'T'}{stamp}{b['bill_no'][-6:]}"
        if b["status"] != 1:
            skipped.append({**b, "reason": f"状态为 {b['status_name']}，不是「商家已确认」"})
            continue
        if args.dry_run:
            paid.append({**b, "voucher": voucher, "dry_run": True})
            continue
        ok = repo.cas_bill_status(b["bill_no"], from_status=1, to_status=2,
                                  paid_voucher=voucher)
        if ok:
            repo.add_operation_log(
                operator_id=0, operator_type=3, merchant_id=b["merchant_id"],
                action="BILL_PAYOUT", target=b["bill_no"],
                before={"status": 1}, after={"status": 2, "voucher": voucher},
                reason="财务批量打款",
            )
            paid.append({**b, "voucher": voucher})
        else:
            skipped.append({**b, "reason": "并发：状态已被改变"})

    if args.json:
        import json
        print(json.dumps({"paid": paid, "skipped": skipped,
                          "total": sum(p["settle_amount"] for p in paid)},
                         ensure_ascii=False, default=str))
        return 0

    verb = "将打款" if args.dry_run else "已打款"
    print(f"{verb} {len(paid)} 张，合计 ¥{_yuan(sum(p['settle_amount'] for p in paid))}"
          f"{'（预览，未写库）' if args.dry_run else ''}")
    for p in paid:
        print(f"  {p['bill_no']}  商家#{p['merchant_id']}  "
              f"应结 ¥{_yuan(p['settle_amount'])}  凭证 {p['voucher']}")
    if skipped:
        print(f"跳过 {len(skipped)} 张：")
        for s in skipped:
            print(f"  {s['bill_no']}  {s['reason']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
