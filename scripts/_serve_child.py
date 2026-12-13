# -*- coding: utf-8 -*-
"""uvicorn 子进程：由 scripts/serve.py 拉起，不直接对外使用。

为什么不把 uvicorn 跑在监督进程里（同一个 Python 进程内重启）：
  第一版就是那么写的，结果是"重启了但代码没变"——uvicorn 只重建了 Server 对象，
  而 `sys.modules` 里已经加载的 app / schemas / routes 全都还是旧的。
  Python 不会因为你重新 `uvicorn.Server(...)` 就重新 import 一遍模块。
  实测：把售后 type 从 `le=2` 改成 `le=3`，重启后接口仍报 "less than or equal to 2"。

所以重启必须是**换进程**：新进程 = 干净的模块缓存 = 真的加载了新代码。
监督进程（serve.py）只负责何时杀、何时起，业务代码跑在这里。

退出路径：
  - 收到 CHILD_STOP 标记 → should_exit → uvicorn 优雅关闭（等在处理完的请求走完）；
  - 优雅关闭超时 → force_exit（`timeout_graceful_shutdown` 兜住），不留僵尸端口。
"""
from __future__ import annotations

import argparse
import sys
import threading
import time
from pathlib import Path

import uvicorn

RUN_DIR = Path(__file__).resolve().parent.parent / "_run"
CHILD_STOP = RUN_DIR / "child_stop"
POLL_SECONDS = 0.3


def _watch(server: uvicorn.Server) -> None:
    while not server.should_exit:
        if CHILD_STOP.exists():
            print("[child] 收到停止标记，优雅关闭", flush=True)
            server.should_exit = True
            return
        time.sleep(POLL_SECONDS)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--log-level", default="warning")
    ap.add_argument("--graceful", type=float, default=5.0)
    args = ap.parse_args(argv)

    server = uvicorn.Server(uvicorn.Config(
        "app.main:app", host=args.host, port=args.port,
        log_level=args.log_level, access_log=False,
        # 优雅关闭必须有硬上限：一个卡住的 keep-alive 连接就能让关闭永远不返回
        timeout_graceful_shutdown=args.graceful,
    ))
    threading.Thread(target=_watch, args=(server,), daemon=True).start()
    server.run()
    print("[child] 已退出", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
