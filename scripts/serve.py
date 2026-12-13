# -*- coding: utf-8 -*-
"""开发期服务监督进程：重启 = 换一个子进程，代码才会真的重新加载。

要解决的真问题不是日志噪音，而是两件事：
  1. 原来靠 `taskkill 旧进程 + 起新进程` 重启，正在处理的请求被直接掐断，
     开发期反复重启会留下写了一半的数据；
  2. 第一版用"同一进程内重建 uvicorn.Server"重启，看起来成功了，实际
     `sys.modules` 里的业务模块不会重新 import —— 改了代码等于没改
     （实测把售后 type 上限从 2 改到 3，重启后仍然只接受 1~2）。

所以这里分两层：
  serve.py（本文件，被后台任务跟踪，**永不退出**）
      └─ _serve_child.py（真跑 uvicorn 的进程，重启时被换掉）
换子进程就换掉了整个模块缓存，新代码一定生效；监督进程本身不重启，
后台任务也就不会出现"非零退出"。

用法：
    python -m scripts.serve              # 常驻
    python -m scripts.serve --restart    # 清掉残留标记后启动
    python -m scripts.restart --wait     # 让正在跑的那个优雅重启
    python -m scripts.serve --stop       # 让它优雅退出（退出码 0）
"""
from __future__ import annotations

import argparse
import socket
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RUN_DIR = ROOT / "_run"
RESTART_FLAG = RUN_DIR / "restart"
STOP_FLAG = RUN_DIR / "stop"
CHILD_STOP = RUN_DIR / "child_stop"
POLL_SECONDS = 0.3
# 子进程优雅关闭的等待上限，超时就强杀（端口必须还给下一轮）
CHILD_WAIT_SECONDS = 20


def _port_free(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((host, port))
            return True
        except OSError:
            return False


def _spawn(host: str, port: int, log_level: str) -> subprocess.Popen:
    """起子进程。stdout/stderr 直接继承，日志照旧进后台任务的输出流。"""
    return subprocess.Popen(
        [sys.executable, "-m", "scripts._serve_child",
         "--host", host, "--port", str(port), "--log-level", log_level],
        cwd=str(ROOT),
    )


def _wait_exit(child: subprocess.Popen, seconds: float = CHILD_WAIT_SECONDS) -> None:
    """等子进程退出；超时就强杀，绝不让一个卡住的进程占着端口。"""
    try:
        child.wait(timeout=seconds)
    except subprocess.TimeoutExpired:
        print("[serve] 子进程优雅关闭超时，强制结束", flush=True)
        child.kill()
        try:
            child.wait(timeout=10)
        except subprocess.TimeoutExpired:
            print("[serve] 子进程仍未退出，放弃等待", flush=True)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="开发期服务监督进程（换进程式重启）")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--log-level", default="warning",
                    choices=["critical", "error", "warning", "info", "debug"])
    ap.add_argument("--stop", action="store_true", help="让正在运行的实例优雅退出")
    ap.add_argument("--restart", action="store_true", help="清掉残留标记后启动")
    args = ap.parse_args(argv)

    RUN_DIR.mkdir(exist_ok=True)

    if args.stop:
        if _port_free(args.host, args.port):
            print("[serve] 端口上没有运行中的实例，无需停止", flush=True)
            return 0
        STOP_FLAG.write_text("stop", encoding="utf-8")
        print(f"[serve] 已放置停止标记：{STOP_FLAG}", flush=True)
        return 0

    if args.restart:
        for f in (RESTART_FLAG, STOP_FLAG, CHILD_STOP):
            f.unlink(missing_ok=True)

    if not _port_free(args.host, args.port):
        print(f"[serve] 端口 {args.host}:{args.port} 已被占用。"
              f"先 `python -m scripts.serve --stop`，或换个 --port。", flush=True)
        return 2

    rounds = 0
    while True:
        rounds += 1
        child = _spawn(args.host, args.port, args.log_level)
        print(f"[serve] 第 {rounds} 轮子进程 pid={child.pid}："
              f"http://{args.host}:{args.port}", flush=True)

        action = ""
        while child.poll() is None:
            if STOP_FLAG.exists():
                STOP_FLAG.unlink(missing_ok=True)
                action = "stop"
                CHILD_STOP.write_text("stop", encoding="utf-8")
                print("[serve] 收到停止标记，通知子进程优雅退出", flush=True)
                break
            if RESTART_FLAG.exists():
                RESTART_FLAG.unlink(missing_ok=True)
                action = "restart"
                CHILD_STOP.write_text("stop", encoding="utf-8")
                print("[serve] 收到重启标记，换一个新进程重新加载", flush=True)
                break
            time.sleep(POLL_SECONDS)

        _wait_exit(child)
        CHILD_STOP.unlink(missing_ok=True)

        if action == "stop":
            print("[serve] 已停止", flush=True)
            return 0
        if action == "restart":
            # 等端口彻底释放再起下一轮，否则新子进程会跟自己抢端口
            for _ in range(100):
                if _port_free(args.host, args.port):
                    break
                time.sleep(0.2)
            continue

        # 没人要求重启/停止，子进程自己退了：启动失败或被外部杀掉
        print(f"[serve] 子进程意外退出（exit={child.returncode}），结束监督", flush=True)
        return child.returncode or 1


if __name__ == "__main__":
    sys.exit(main())
