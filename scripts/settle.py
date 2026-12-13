# -*- coding: utf-8 -*-
"""结算单跑批（T+N）。

用法：
  python -m scripts.settle --dry-run                 # 只看会生成什么，不写库
  python -m scripts.settle                           # 按各商家 T+N 周期生成上一期账单
  python -m scripts.settle --merchant 1              # 只跑某个商家（排障用）
  python -m scripts.settle --period 2026-12-01:2026-12-07   # 补指定周期
  python -m scripts.settle --dry-run --json          # 机器可读输出

为什么是脚本而不是 Worker 里的定时任务：
  结算是月/周级的低频批处理，且**出错必须人工看得见**（金额错一分都要拦下来）。
  塞进常驻 Worker 会变成"悄悄跑、悄悄错"。等有了定时调度平台再挂上去，
  业务逻辑（settlement_service.generate_bills）一行不用改。
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime

from app.core.config import settings
from app.repository.mysql import MySqlRepository, build_engine
from app.services.settlement_service import generate_bills

MONEY_KEYS = ("gmv", "commission", "refund_amount", "platform_fee", "settle_amount")


def _yuan(fen: int) -> str:
    return f"{fen / 100:.2f}"


def _parse_period(raw: str | None) -> tuple[date | None, date | None]:
    if not raw:
        return None, None
    try:
        s, e = raw.split(":")
        return datetime.strptime(s, "%Y-%m-%d").date(), \
            datetime.strptime(e, "%Y-%m-%d").date()
    except ValueError:
        raise SystemExit("--period 格式必须是 START:END，例如 2026-12-01:2026-12-07")


def _print_bill(b: dict) -> None:
    print(
        f"  {b['bill_no']}  {b['name']}(#{b['merchant_id']})  "
        f"{b['period_start']}~{b['period_end']}  "
        f"单 {b.get('orders', 0)} 冲正 {b.get('reversals', 0)}  "
        f"GMV ¥{_yuan(b['gmv'])}  佣金 ¥{_yuan(b['commission'])}  "
        f"退款 ¥{_yuan(b['refund_amount'])}  应结 ¥{_yuan(b['settle_amount'])}"
        + ("  [已确认/已打款，跳过新增]" if b.get("locked") else "")
        + ("" if b.get("balanced", True) else "  ⚠ 金额不平")
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="结算单生成（T+N 批次）")
    ap.add_argument("--period", help="指定周期 START:END（不传则按商家 T+N 周期）")
    ap.add_argument("--merchant", help="只跑这些商家，逗号分隔")
    ap.add_argument("--dry-run", action="store_true", help="只预览，不写库")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    args = ap.parse_args(argv)

    engine = build_engine(settings.dsn, pool_size=3, max_overflow=2)
    repo = MySqlRepository(engine)
    if not repo.ping():
        print(f"无法连接 MySQL：{settings.safe_dsn}", file=sys.stderr)
        return 2

    start, end = _parse_period(args.period)
    mids = [int(x) for x in args.merchant.split(",")] if args.merchant else None

    result = generate_bills(
        repo, period_start=start, period_end=end, merchant_ids=mids,
        dry_run=args.dry_run,
    )

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        return 0

    if args.dry_run:
        print(f"结算预览（不写库）：{len(result['bills'])} 张账单，"
              f"合计应结 ¥{_yuan(result['settle_total'])}，"
              f"金额校验 {'通过' if result['checked'] else '未通过 ⚠'}")
        for b in result["bills"]:
            _print_bill(b)
        return 0 if result["checked"] else 1

    print(f"结算完成：生成 {result['generated']} 张，跳过 {result['locked']} 张"
          f"（已确认/已打款），合计应结 ¥{_yuan(result['settle_total'])}")
    for b in result["bills"]:
        _print_bill(b)
    for b in result["locked_bills"]:
        _print_bill(b)
    if result["unbalanced"]:
        print("⚠ 存在金额不平的账单，请人工核对："
              + ", ".join(b["bill_no"] for b in result["unbalanced"]), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
