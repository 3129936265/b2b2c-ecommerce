# -*- coding: utf-8 -*-
"""秒杀预热 / 对账重建。

用法：
  python -m scripts.flash_preheat --demo              # 造一个演示活动（幂等）并预热
  python -m scripts.flash_preheat --all               # 预热所有进行中/待开始的活动
  python -m scripts.flash_preheat --activity 1 --rebuild   # 先从台账重算 consumed，再预热
  python -m scripts.flash_preheat --show              # 只打印当前闸门与库里的数字

为什么必须有这个脚本：
  Redis 是闸门，不是账本。它会因为重启、flush、扩容丢数据，而"闸门里没 key"在业务上
  等价于"这个活动没开"——所有请求都会降级到数据库。降级本身是安全的（不会超卖），
  但等于秒杀白做了。所以上线/重启后必须预热，且要能随时重建。
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta

from sqlalchemy import text

from app.core.config import settings
from app.core.flash_gate import build_gate
from app.repository.flash_repo import MySqlFlashRepository
from app.repository.mysql import build_engine
from app.services.flash_sale_service import preheat_activity

DEMO_NO = "FS-DEMO-001"


def _engine():
    return build_engine(settings.dsn, pool_size=2, max_overflow=1)


def _client():
    try:
        import redis as redis_lib

        c = redis_lib.Redis(host=settings.redis_host, port=settings.redis_port,
                            db=settings.redis_db, socket_connect_timeout=1, protocol=2)
        c.ping()
        return c
    except Exception as e:      # noqa: BLE001
        print(f"  ! Redis 不可用，闸门将为空实现：{e}")
        return None


def ensure_demo_activity(engine) -> int:
    """造一个演示活动：幂等，重复执行不会出现第二个。"""
    now = datetime.now()
    with engine.begin() as conn:
        row = conn.execute(
            text("SELECT id FROM flash_sale WHERE activity_no = :n"), {"n": DEMO_NO}
        ).first()
        if row is None:
            conn.execute(
                text("""
                    INSERT INTO flash_sale
                        (activity_no, name, merchant_id, start_at, end_at, status,
                         per_user_limit, rate_per_sec, burst, created_at, updated_at)
                    VALUES (:no, :name, 0, :s, :e, 2, 2, 5, 5, :now, :now)
                """),
                {"no": DEMO_NO, "name": "演示秒杀（限购 2 件）",
                 "s": now - timedelta(minutes=1), "e": now + timedelta(hours=2),
                 "now": now},
            )
            activity_id = int(conn.execute(
                text("SELECT id FROM flash_sale WHERE activity_no = :n"), {"n": DEMO_NO}
            ).scalar())
            print(f"  活动已创建 id={activity_id} 窗口={now - timedelta(minutes=1):%H:%M}~"
                  f"{now + timedelta(hours=2):%H:%M}")
        else:
            activity_id = int(row[0])
            # 重跑时把窗口刷新到"正在进行"，否则第二次演示会因为过期而抢不到
            conn.execute(
                text("UPDATE flash_sale SET start_at = :s, end_at = :e, status = 2,"
                     " updated_at = :now WHERE id = :i"),
                {"s": now - timedelta(minutes=1), "e": now + timedelta(hours=2),
                 "now": now, "i": activity_id},
            )
            print(f"  活动已存在 id={activity_id}（窗口已刷新为进行中）")

        # 演示商品：用现有 SKU，秒杀价 = 原价 8 折；配额不超过真实库存
        for sku_id, quota in ((1, 20), (3, 10)):
            price = conn.execute(
                text("SELECT price, status FROM sku WHERE id = :i"), {"i": sku_id}
            ).mappings().first()
            if price is None:
                print(f"  - 跳过 sku={sku_id}（不存在，先跑 scripts.seed）")
                continue
            stock = conn.execute(
                text("SELECT total, locked, sold FROM sku_stock WHERE sku_id = :i"),
                {"i": sku_id},
            ).mappings().first()
            avail = 0 if stock is None else int(stock["total"]) - int(stock["locked"]) - int(stock["sold"])
            real_quota = min(quota, avail)
            if real_quota <= 0:
                print(f"  - 跳过 sku={sku_id}（可售 {avail} 件，不够做活动）")
                continue
            flash_price = int(price["price"]) * 8 // 10
            conn.execute(
                text("""
                    INSERT INTO flash_sale_sku
                        (activity_id, sku_id, flash_price, quota, per_user_limit,
                         sort_no, created_at)
                    VALUES (:a, :s, :p, :q, 0, 0, :now)
                    ON DUPLICATE KEY UPDATE flash_price = VALUES(flash_price),
                                            quota = VALUES(quota)
                """),
                {"a": activity_id, "s": sku_id, "p": flash_price,
                 "q": real_quota, "now": now},
            )
            print(f"  + sku={sku_id} 原价 {price['price']} 秒杀价 {flash_price}"
                  f" 配额 {real_quota}（可售 {avail}）")
    return activity_id


def show(flash_repo, gate, activity_id: int) -> None:
    activity = flash_repo.get_activity(activity_id)
    if activity is None:
        print(f"  活动 {activity_id} 不存在")
        return
    print(f"  活动 {activity_id} {activity.activity_no} {activity.name}"
          f" {activity.start_at:%m-%d %H:%M}~{activity.end_at:%H:%M}")
    progress = flash_repo.activity_progress(activity_id)
    for sku_id, row in sorted(progress.items()):
        redis_left = gate.remaining(activity_id, sku_id)
        db_left = row["quota"] - row["consumed"]
        flag = "" if redis_left is None or redis_left == db_left else "  ← 闸门与库不一致，建议 --rebuild"
        print(f"    sku={sku_id} quota={row['quota']} consumed={row['consumed']}"
              f" 库剩余={db_left} 闸门剩余={redis_left}{flag}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="秒杀预热 / 对账重建")
    ap.add_argument("--activity", type=int, help="活动 id")
    ap.add_argument("--all", action="store_true", help="所有待开始/进行中的活动")
    ap.add_argument("--demo", action="store_true", help="创建（或刷新）演示活动")
    ap.add_argument("--rebuild", action="store_true",
                    help="先从限购台账重算 consumed，再预热（对账用）")
    ap.add_argument("--show", action="store_true", help="只打印，不写 Redis")
    args = ap.parse_args(argv)

    engine = _engine()
    flash_repo = MySqlFlashRepository(engine)
    gate = build_gate(_client())
    print(f"闸门：{'Redis' if gate.enabled else '空实现（未连上 Redis）'}")

    if args.demo:
        aid = ensure_demo_activity(engine)
        for detail in flash_repo.repair_consumed(aid) if args.rebuild else []:
            print(f"  修正 sku={detail['sku_id']} consumed "
                  f"{detail['consumed_before']} → {detail['consumed_after']}")
        print(f"预热活动 {aid}：{preheat_activity(flash_repo, gate, activity_id=aid)}")
        show(flash_repo, gate, aid)
        return 0

    ids: list[int] = []
    if args.activity:
        ids = [args.activity]
    elif args.all:
        ids = [a.activity_id for a in flash_repo.list_activities(include_draft=True)]
    if not ids:
        print("没有指定活动（--activity / --all / --demo）")
        return 1

    for aid in ids:
        if args.show:
            show(flash_repo, gate, aid)
            continue
        for detail in flash_repo.repair_consumed(aid) if args.rebuild else []:
            if detail["fixed"]:
                print(f"  活动 {aid} sku={detail['sku_id']} consumed "
                      f"{detail['consumed_before']} → {detail['consumed_after']}")
        result = preheat_activity(flash_repo, gate, activity_id=aid,
                                  rebuild=False)     # rebuild 已在上一步做过
        print(f"  活动 {aid} 预热：{result['seeded']}")
        show(flash_repo, gate, aid)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
