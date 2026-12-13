# -*- coding: utf-8 -*-
"""后台 Worker：Outbox 投递 + 超时关单扫描 + 售后期完成 + 售后审核超时。

用法：
  python -m scripts.worker --once                # 各跑一轮就退出（CI / 手动补跑）
  python -m scripts.worker --interval 5          # 常驻，每 5 秒一轮
  python -m scripts.worker --once --sink log     # 不推 Redis，只打日志
  python -m scripts.worker --once --dry-run      # 只统计不投递、不关单

为什么不用 Celery：当前只有一个进程好管，先把"至少一次投递 + 幂等 + 重试退避 +
租约防卡死"这套语义做对；换 Celery 时把 relay_once 的 handler 换成 task.delay 即可，
业务侧一行不用改。反过来，先上 Celery 很容易把"消息丢了还以为投递成功"藏起来。

两个任务的调度节奏不同（Outbox 秒级、超时扫描分钟级），所以共用循环但各自计数。
"""
from __future__ import annotations

import argparse
import json
import signal
import sys
import time
from datetime import datetime, timedelta

from app.core.config import settings
from app.core.flash_gate import build_gate
from app.repository.flash_repo import MySqlFlashRepository
from app.repository.mysql import MySqlRepository, build_engine
from app.services.after_sale_service import sweep_auto_audit_after_sales
from app.services.flash_sale_service import release_flash_reservation
from app.services.lifecycle_service import sweep_complete_orders
from app.services.outbox_service import relay_once
from app.services.timeout_service import sweep_expired_orders

EVENT_STREAM = "b2b2c:events"


def build_repo() -> MySqlRepository:
    """Worker 只碰买家侧订单/库存/outbox，不需要商家仓储存根连接。"""
    engine = build_engine(settings.dsn, pool_size=3, max_overflow=2)
    repo = MySqlRepository(engine)
    if not repo.ping():
        raise RuntimeError(f"无法连接 MySQL：{settings.safe_dsn}")
    return repo


def build_flash():
    """秒杀仓储 + 闸门。超时关单要顺带把秒杀名额还回去，否则名额会越关越少。"""
    engine = build_engine(settings.dsn, pool_size=2, max_overflow=1)
    flash_repo = MySqlFlashRepository(engine)
    client = None
    try:
        import redis as redis_lib

        client = redis_lib.Redis(
            host=settings.redis_host, port=settings.redis_port,
            db=settings.redis_db, socket_connect_timeout=1, protocol=2,
        )
        client.ping()
    except Exception:      # noqa: BLE001
        client = None
    return flash_repo, build_gate(client)


class RedisSink:
    """把事件推进 Redis List，当作最简 MQ。连不上就退化为只打日志——
    Worker 不能因为"消息中间件不在"就停摆，否则超时关单也会跟着停。"""

    def __init__(self) -> None:
        self.ok = False
        self._client = None
        try:
            import redis as redis_lib

            self._client = redis_lib.Redis(
                host=settings.redis_host, port=settings.redis_port,
                db=settings.redis_db, socket_connect_timeout=1, protocol=2,
            )
            self._client.ping()
            self.ok = True
        except Exception:      # noqa: BLE001
            self.ok = False

    def push(self, event) -> None:
        body = json.dumps(
            {
                "message_id": event.message_id,
                "event_type": event.event_type,
                "aggregate_id": event.aggregate_id,
                "payload": event.payload,
                "created_at": event.created_at.isoformat(timespec="milliseconds"),
            },
            ensure_ascii=False,
        )
        if self.ok and self._client is not None:
            # 先入列再算投递成功：LPUSH 失败会抛异常，交给 relay_once 退避重试
            self._client.lpush(EVENT_STREAM, body)
            return
        # 没 Redis 时至少要留下痕迹，否则等于静默丢消息
        print(f"  [log-sink] {body}", flush=True)


def run_once(repo, sink, *, batch: int, max_retry: int, sweep_limit: int,
             dry_run: bool, flash=None, after_sale_days: int = 7,
             audit_hours: int = 48, audit_max_amount: int = 100000) -> dict:
    stamp = datetime.now().strftime("%H:%M:%S")
    if dry_run:
        pending = repo.pending_outbox(limit=batch)
        expired = repo.expired_order_nos(limit=sweep_limit)
        due = repo.expired_received_subs(
            datetime.now() - timedelta(days=after_sale_days), limit=sweep_limit)
        overdue_as = repo.expired_pending_after_sales(
            datetime.now() - timedelta(hours=audit_hours), limit=sweep_limit)
        print(f"[{stamp}] dry-run 待投递 {len(pending)} 条，超时待关 {len(expired)} 单，"
              f"售后期届满待完成 {len(due)} 子单，"
              f"售后审核超时 {len(overdue_as)} 单（{audit_hours} 小时）")
        return {"delivered": 0, "cancelled": 0, "completed": 0, "auto_approved": 0}

    out = relay_once(repo, sink.push, limit=batch, max_retry=max_retry)
    on_cancelled = None
    if flash is not None:
        flash_repo, gate = flash
        on_cancelled = lambda no: release_flash_reservation(       # noqa: E731
            flash_repo, gate, no, reason="timeout")
    sweep = sweep_expired_orders(repo, limit=sweep_limit, on_cancelled=on_cancelled)
    # 售后期届满 -> 已完成：结算只认 COMPLETED(60)+completed_at，
    # 所以这个扫描不跑，商家永远拿不到钱。
    done = sweep_complete_orders(repo, after_sale_days=after_sale_days,
                                 limit=sweep_limit)
    # 商家不审的工单会把买家的钱永远卡住，所以这一步和超时关单一样是必需品
    auto = sweep_auto_audit_after_sales(repo, audit_hours=audit_hours,
                                        max_amount=audit_max_amount,
                                        limit=sweep_limit)
    print(
        f"[{stamp}] outbox 认领 {out['claimed']} 投递 {out['delivered']} "
        f"重试 {out['failed']} 死信 {out['dead']} 重复 {out['duplicate']} | "
        f"超时扫描 {sweep['scanned']} 关闭 {sweep['cancelled']} 跳过 {sweep['skipped']}"
        + ("（含秒杀名额回补）" if flash is not None else "")
        + f" | 售后期完成 {done['completed']}/{done['scanned']}（{after_sale_days} 天）"
        + f" | 售后超时同意 {auto['approved']}/{auto['scanned']}"
        + (f" 转人工 {auto['escalated']}" if auto["escalated"] else ""),
        flush=True,
    )
    return {"delivered": out["delivered"], "cancelled": sweep["cancelled"],
            "completed": done["completed"], "outbox": out, "sweep": sweep,
            "complete": done, "auto_audit": auto,
            "auto_approved": auto["approved"]}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Outbox 投递 + 超时关单 Worker")
    ap.add_argument("--once", action="store_true", help="跑一轮就退出")
    ap.add_argument("--interval", type=int, default=5, help="常驻模式轮询间隔（秒）")
    ap.add_argument("--batch", type=int, default=100, help="每轮认领事件数")
    ap.add_argument("--max-retry", type=int, default=5, help="单事件最大重试次数")
    ap.add_argument("--sweep-limit", type=int, default=200, help="每轮最多关闭的订单数")
    ap.add_argument("--after-sale-days", type=int, default=7,
                    help="售后期天数：收货后多少天自动转已完成（0=收到即完成，仅演示用）")
    ap.add_argument("--audit-hours", type=int, default=48,
                    help="商家审核时限（小时）：超时由系统自动同意")
    ap.add_argument("--audit-max-amount", type=int, default=100000,
                    help="仅退款自动同意的金额上限（分），超过转人工")
    ap.add_argument("--dry-run", action="store_true", help="只统计，不投递也不关单")
    ap.add_argument("--sink", choices=["redis", "log"], default="redis",
                    help="事件出口：redis=推 List，log=只打日志")
    args = ap.parse_args(argv)

    repo = build_repo()
    flash = build_flash()
    sink = RedisSink() if args.sink == "redis" else type(
        "LogSink", (), {"ok": False, "push": lambda self, e: print(
            f"  [log-sink] {e.message_id} {e.event_type} {e.aggregate_id}", flush=True)}
    )()
    print(f"Worker 启动：sink={'redis' if sink.ok else 'log'}"
          f"{'（Redis 不可用，已降级）' if args.sink == 'redis' and not sink.ok else ''}",
          flush=True)

    if args.once:
        run_once(repo, sink, batch=args.batch, max_retry=args.max_retry,
                 sweep_limit=args.sweep_limit, dry_run=args.dry_run, flash=flash,
                 after_sale_days=args.after_sale_days,
                 audit_hours=args.audit_hours,
                 audit_max_amount=args.audit_max_amount)
        return 0

    stopping = {"flag": False}

    def _stop(signum, frame):      # noqa: ANN001, ARG001
        stopping["flag"] = True
        print("\n收到退出信号，处理完当前一轮后停止", flush=True)

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)

    while not stopping["flag"]:
        try:
            run_once(repo, sink, batch=args.batch, max_retry=args.max_retry,
                     sweep_limit=args.sweep_limit, dry_run=args.dry_run, flash=flash,
                     after_sale_days=args.after_sale_days,
                     audit_hours=args.audit_hours,
                     audit_max_amount=args.audit_max_amount)
        except Exception as exc:   # noqa: BLE001 —— 单轮失败不该让常驻进程退出
            print(f"  本轮异常（继续）: {exc}", file=sys.stderr, flush=True)
        for _ in range(args.interval * 10):
            if stopping["flag"]:
                break
            time.sleep(0.1)
    print("Worker 已停止", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
