# -*- coding: utf-8 -*-
"""让正在运行的服务优雅重启（加载新代码），不杀进程、不产生非零退出。

用法：
    python -m scripts.restart
    python -m scripts.restart --wait     # 等新实例健康检查通过再返回（脚本里串起来用）

为什么要单独一个命令：改完代码后最常见的一句就是"重启一下"。
直接 taskkill + 重起会把正在处理的请求掐断，也可能留下写了一半的退款单；
这里只是放一个标记，由 scripts/serve.py 自己收尾再重新加载。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RUN_DIR = ROOT / "_run"
RESTART_FLAG = RUN_DIR / "restart"


def _boot_at(port: int, timeout: float = 1.0) -> str | None:
    """当前实例的启动时间。用它判断"换人了"比等端口掉下去可靠得多：
    优雅重启的间隙可能只有几十毫秒，轮询根本抓不到那段不可用窗口。"""
    try:
        with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/api/v1/health", timeout=timeout) as r:
            if r.status != 200:
                return None
            body = json.loads(r.read().decode("utf-8"))
            return (body.get("data") or {}).get("boot_at")
    except (urllib.error.URLError, OSError, ValueError):
        return None


def _healthy(port: int, timeout: float = 1.0) -> bool:
    return _boot_at(port, timeout) is not None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="优雅重启开发服务")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--wait", action="store_true", help="等新实例健康检查通过")
    ap.add_argument("--timeout", type=float, default=30.0, help="等待秒数")
    args = ap.parse_args(argv)

    if not _healthy(args.port):
        print(f"[restart] 127.0.0.1:{args.port} 上没有健康实例；"
              f"用 `python -m scripts.serve` 启动", flush=True)
        return 2

    before = _boot_at(args.port)
    RUN_DIR.mkdir(exist_ok=True)
    RESTART_FLAG.write_text("restart", encoding="utf-8")
    print(f"[restart] 已放置重启标记：{RESTART_FLAG}", flush=True)

    if not args.wait:
        return 0

    # 判据是"boot_at 变了"，不是"端口掉下去又回来"：优雅重启的不可用窗口
    # 可能只有几十毫秒，轮询抓不到，按掉线等就会一直等到超时（实测踩过）
    deadline = time.time() + args.timeout
    while time.time() < deadline:
        now = _boot_at(args.port)
        if now is not None and now != before:
            print(f"[restart] 新实例已就绪（boot_at {before} → {now}）", flush=True)
            return 0
        time.sleep(0.3)
    print("[restart] 等待超时，请检查 serve 日志", flush=True)
    return 1


if __name__ == "__main__":
    sys.exit(main())
