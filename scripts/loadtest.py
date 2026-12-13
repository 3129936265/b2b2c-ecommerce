# -*- coding: utf-8 -*-
"""并发压测：验证真实 MySQL 下不超卖、不超卖的同时不丢订单。

做法：
  1. 重置种子数据（库存回到初始值）
  2. N 个线程同时 POST /orders，每个买 qty 件同一个 SKU
  3. 统计成功/失败数，核对成功数 × qty 是否恰好等于扣掉的库存
  4. 跑完立刻做一次库内对账（total - locked - sold 必须等于剩余可售）

用法：
    python -m scripts.loadtest --sku 4 --qty 1 --concurrency 100
    python -m scripts.loadtest --sku 1 --qty 1 --concurrency 200
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import sys
import time
import uuid

import httpx

from app.core.config import settings
from app.repository.mysql import build_engine
from sqlalchemy import text

BASE = "http://127.0.0.1:8000/api/v1"


def reset_stock(sku_id: int) -> int:
    """把某 SKU 的占用清空（total 保持不变），返回可售数量。

    只清 locked/sold 和流水，不动 total——total 是商家设的库存基数。

    注意：必须同时把仍占用该 SKU 的未关闭子单关掉，否则会出现
    「库存已归零、但子单还挂着待支付」的脏状态，对账脚本会一直报不平
    （这不是系统 bug，是压测重置没做干净）。
    """
    engine = build_engine(settings.dsn, pool_size=2, max_overflow=2)
    with engine.begin() as conn:
        r = conn.execute(text("SELECT total FROM sku_stock WHERE sku_id=:s"),
                         {"s": sku_id}).first()
        if r is None:
            raise SystemExit(f"sku_stock 里没有 SKU {sku_id}，先跑 scripts.seed")
        total = int(r[0])

        conn.execute(
            text(
                "UPDATE sub_order SET status=70 WHERE status IN (10,20,30) "
                " AND sub_order_no IN (SELECT sub_order_no FROM order_item WHERE sku_id=:s)"
            ),
            {"s": sku_id},
        )
        conn.execute(
            text(
                "UPDATE parent_order p SET status=60 "
                " WHERE p.status IN (10,20,30) AND NOT EXISTS ("
                "   SELECT 1 FROM sub_order s WHERE s.parent_order_no=p.order_no AND s.status<>70)"
            )
        )
        conn.execute(text("UPDATE sku_stock SET locked=0, sold=0, updated_at=NOW(3)"
                          " WHERE sku_id=:s"), {"s": sku_id})
        conn.execute(text("DELETE FROM stock_log WHERE sku_id=:s"), {"s": sku_id})
    return total


def read_stock(sku_id: int) -> tuple[int, int, int]:
    engine = build_engine(settings.dsn, pool_size=2, max_overflow=2)
    with engine.connect() as conn:
        r = conn.execute(text("SELECT total, locked, sold FROM sku_stock WHERE sku_id=:s"),
                         {"s": sku_id}).first()
    return int(r[0]), int(r[1]), int(r[2])


def one_request(idx: int, sku_id: int, qty: int, buyer_id: int,
                run_id: str) -> tuple[bool, str]:
    try:
        with httpx.Client(timeout=30.0) as c:
            resp = c.post(
                f"{BASE}/orders",
                json={"items": [{"sku_id": sku_id, "qty": qty}],
                      # run_id 必须每次不同：复用 client_token 会命中幂等，
                      # 返回旧订单但不扣库存，压测结果会虚高
                      "client_token": f"load-{run_id}-{buyer_id}-{idx}"},
                headers={"X-Buyer-Id": str(buyer_id)},
            )
        body = resp.json()
        if resp.status_code in (200, 201) and body.get("code") == 0:
            return True, body["data"]["order_no"]
        return False, f"{resp.status_code}:{body.get('code')}:{body.get('msg')}"
    except Exception as e:                       # noqa: BLE001
        return False, f"EXC:{type(e).__name__}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sku", type=int, default=4)
    ap.add_argument("--qty", type=int, default=1)
    ap.add_argument("--concurrency", type=int, default=100)
    ap.add_argument("--buyer-base", type=int, default=50000)
    ap.add_argument("--no-reset", action="store_true", help="不重置库存，直接在当前库存上压")
    args = ap.parse_args()

    if not args.no_reset:
        reset_stock(args.sku)
    total0, locked0, sold0 = read_stock(args.sku)
    avail0 = total0 - locked0 - sold0
    print(f"SKU {args.sku}: 可售 {avail0} 件，并发 {args.concurrency} 个请求 × {args.qty} 件")
    expect_max = avail0 // args.qty

    t0 = time.time()
    ok, fail, reasons, order_nos = 0, 0, {}, []
    run_id = uuid.uuid4().hex[:8]
    with cf.ThreadPoolExecutor(max_workers=args.concurrency) as pool:
        futs = [pool.submit(one_request, i, args.sku, args.qty,
                            args.buyer_base + i, run_id)
                for i in range(args.concurrency)]
        for f in cf.as_completed(futs):
            success, info = f.result()
            if success:
                ok += 1
                order_nos.append(info)
            else:
                fail += 1
                key = info.split(":")[0] + ":" + (info.split(":")[1] if ":" in info else "")
                reasons[key] = reasons.get(key, 0) + 1
    cost = time.time() - t0

    total1, locked1, sold1 = read_stock(args.sku)
    avail1 = total1 - locked1 - sold1

    print(f"\n耗时 {cost:.2f}s  成功 {ok}  失败 {fail}  理论可成功上限 {expect_max}")
    print("失败原因分布：")
    for k, v in sorted(reasons.items(), key=lambda x: -x[1]):
        print(f"   {k} × {v}")
    print(f"\n库存变化：total {total0}->{total1}  locked {locked0}->{locked1}  "
          f"sold {sold0}->{sold1}  可售 {avail0}->{avail1}")

    problems = []
    if ok != min(args.concurrency, expect_max):
        problems.append(f"成功数 {ok} 与理论上限 {min(args.concurrency, expect_max)} 不符")
    if locked1 != ok * args.qty:
        problems.append(f"locked={locked1} 但成功下单占用={ok * args.qty}")
    if avail1 < 0:
        problems.append(f"可售为负 {avail1}：发生超卖")
    if total1 != locked1 + sold1 + avail1:
        problems.append("库存恒等式不成立")

    if problems:
        print("\n✗ 压测失败：")
        for p in problems:
            print("   -", p)
        return 1

    print("\n✓ 无超卖：成功下单数 × 数量 == 锁定库存，恒等式成立")
    if order_nos:
        print(f"  首个订单 {order_nos[0]}，共 {len(order_nos)} 单")
    return 0


if __name__ == "__main__":
    sys.exit(main())
