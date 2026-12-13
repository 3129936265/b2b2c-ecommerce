# -*- coding: utf-8 -*-
"""秒杀并发压测（真实 HTTP，不是单元测试）。

用法：
  python -m scripts.flash_preheat --demo
  python -m scripts.flash_loadtest --activity 1 --sku 1 --buyers 300 --concurrency 60

它验证的是**三件事同时成立**：
  1. 成交数 == 活动剩余名额（多一件就是超卖，少一件就是漏卖）
  2. 数据库库存三态自洽，且 locked 增量 == 成交件数
  3. Redis 闸门剩余 == 库剩余（不一致说明回补/预热漏了某一环）

故意用真实 HTTP 而不是直接调服务函数：只有走完整链路（路由 → 鉴权 → 令牌桶 →
Lua 预扣 → 事务 → 库存条件更新）才能暴露线程池、连接池、序列化层的问题。
"""
from __future__ import annotations

import argparse
import json
import time
import urllib.error
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from sqlalchemy import text

from app.core.config import settings
from app.core.flash_gate import build_gate
from app.repository.mysql import build_engine

ADDRESS = {
    "receiver_name": "压测用户", "phone": "13800138000",
    "province": "广东省", "city": "深圳市", "district": "南山区",
    "detail": "科技园路 1 号",
}


def post(url: str, body: dict, buyer_id: int) -> tuple[int, dict, float]:
    data = json.dumps(body).encode()
    req = urllib.request.Request(
        url, data=data,
        headers={"Content-Type": "application/json", "X-Buyer-Id": str(buyer_id)},
        method="POST",
    )
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            payload = json.loads(resp.read().decode())
            return resp.status, payload, time.perf_counter() - t0
    except urllib.error.HTTPError as e:
        try:
            payload = json.loads(e.read().decode())
        except Exception:      # noqa: BLE001
            payload = {"code": -1, "msg": "non-json"}
        return e.code, payload, time.perf_counter() - t0
    except Exception as e:      # noqa: BLE001
        return 0, {"code": -2, "msg": str(e)[:80]}, time.perf_counter() - t0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="秒杀并发压测")
    ap.add_argument("--base", default="http://127.0.0.1:8000/api/v1")
    ap.add_argument("--activity", type=int, required=True)
    ap.add_argument("--sku", type=int, required=True)
    ap.add_argument("--buyers", type=int, default=200, help="并发买家数（每人一单）")
    ap.add_argument("--qty", type=int, default=1, help="每单件数")
    ap.add_argument("--concurrency", type=int, default=50, help="线程数")
    ap.add_argument("--buyer-base", type=int, default=900000,
                    help="买家 id 起始值，避免与其它脚本冲突")
    args = ap.parse_args(argv)

    engine = build_engine(settings.dsn, pool_size=2, max_overflow=1)
    with engine.connect() as conn:
        before = conn.execute(
            text("SELECT quota, consumed FROM flash_sale_sku"
                 " WHERE activity_id = :a AND sku_id = :s"),
            {"a": args.activity, "s": args.sku},
        ).mappings().first()
        stock_before = conn.execute(
            text("SELECT total, locked, sold FROM sku_stock WHERE sku_id = :s"),
            {"s": args.sku},
        ).mappings().one()
    if before is None:
        print(f"活动 {args.activity} 里没有 sku={args.sku}")
        return 2

    quota_left = int(before["quota"]) - int(before["consumed"])
    avail = int(stock_before["total"]) - int(stock_before["locked"]) - int(stock_before["sold"])
    expect = min(quota_left, avail // args.qty)
    print(f"活动 {args.activity} sku={args.sku}：名额剩余 {quota_left}，可售 {avail}，"
          f"每单 {args.qty} 件 → 预期成交 {expect} 单")
    print(f"发起 {args.buyers} 个并发买家（线程 {args.concurrency}）…")

    url = f"{args.base}/flash-sales/{args.activity}/orders"
    started = time.perf_counter()

    def fire(i: int) -> tuple[int, dict, float]:
        buyer = args.buyer_base + i
        return post(url, {
            "sku_id": args.sku, "qty": args.qty,
            "client_token": f"fs-load-{args.activity}-{args.sku}-{i}-{int(started)}",
            "address": ADDRESS,
        }, buyer)

    with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
        results = list(pool.map(fire, range(args.buyers)))
    elapsed = time.perf_counter() - started

    ok_status = [r for r in results if r[0] in (200, 201)]
    codes = Counter(str(r[1].get("code")) for r in results if r[0] not in (200, 201))
    latencies = sorted(r[2] for r in results)

    with engine.connect() as conn:
        after = conn.execute(
            text("SELECT quota, consumed FROM flash_sale_sku"
                 " WHERE activity_id = :a AND sku_id = :s"),
            {"a": args.activity, "s": args.sku},
        ).mappings().one()
        stock_after = conn.execute(
            text("SELECT total, locked, sold FROM sku_stock WHERE sku_id = :s"),
            {"s": args.sku},
        ).mappings().one()
        quota_rows = conn.execute(
            text("SELECT COALESCE(SUM(qty),0) FROM flash_sale_quota"
                 " WHERE activity_id = :a AND sku_id = :s"),
            {"a": args.activity, "s": args.sku},
        ).scalar()

    gate = build_gate(_redis())
    redis_left = gate.remaining(args.activity, args.sku)

    sold = len(ok_status)
    consumed_delta = int(after["consumed"]) - int(before["consumed"])
    locked_delta = int(stock_after["locked"]) - int(stock_before["locked"])
    sold_delta = int(stock_after["sold"]) - int(stock_before["sold"])
    db_left = int(after["quota"]) - int(after["consumed"])

    print(f"\n耗时 {elapsed:.2f}s，QPS {len(results) / elapsed:.0f}"
          f"  P50 {latencies[len(latencies) // 2] * 1000:.0f}ms"
          f"  P95 {latencies[int(len(latencies) * 0.95)] * 1000:.0f}ms"
          f"  Max {latencies[-1] * 1000:.0f}ms")
    print(f"成功 {sold}  失败 {len(results) - sold}  失败码 {dict(codes) or '{}'}")
    print(f"活动名额：consumed {before['consumed']} → {after['consumed']}（+{consumed_delta}）"
          f"  剩余 {db_left}")
    print(f"限购台账合计 {quota_rows}（应等于 consumed {after['consumed']}）")
    print(f"库存三态：total={stock_after['total']}"
          f" locked {stock_before['locked']} → {stock_after['locked']}（+{locked_delta}）"
          f" sold +{sold_delta}  可售={int(stock_after['total']) - int(stock_after['locked']) - int(stock_after['sold'])}")
    print(f"Redis 闸门剩余 {redis_left}  库剩余 {db_left}")

    problems: list[str] = []
    if sold != expect:
        problems.append(f"成交量 {sold} != 预期 {expect}")
    if consumed_delta != sold * args.qty:
        problems.append(f"consumed 增量 {consumed_delta} != 成交件数 {sold * args.qty}")
    if locked_delta != sold * args.qty:
        problems.append(f"locked 增量 {locked_delta} != 成交件数 {sold * args.qty}（有库存丢失）")
    if int(stock_after["locked"]) + int(stock_after["sold"]) > int(stock_after["total"]):
        problems.append("库存三态越界：locked + sold > total（超卖！）")
    if int(quota_rows) != int(after["consumed"]):
        problems.append(f"限购台账 {quota_rows} 与 consumed {after['consumed']} 不一致")
    if redis_left is not None and int(redis_left) != db_left:
        problems.append(f"闸门剩余 {redis_left} != 库剩余 {db_left}（回补漏了）")

    if problems:
        print("\n✗ 校验失败：")
        for p in problems:
            print("  -", p)
        return 1
    print("\n✓ 全部校验通过：不超卖、不漏卖、台账与闸门一致")
    return 0


def _redis():
    try:
        import redis as redis_lib

        c = redis_lib.Redis(host=settings.redis_host, port=settings.redis_port,
                            db=settings.redis_db, socket_connect_timeout=1, protocol=2)
        c.ping()
        return c
    except Exception:      # noqa: BLE001
        return None


if __name__ == "__main__":
    raise SystemExit(main())
