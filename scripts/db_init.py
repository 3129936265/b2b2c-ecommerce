# -*- coding: utf-8 -*-
"""执行 DDL 建库建表。

用法：
    python -m scripts.db_init             # 建库 + 建表（幂等）
    python -m scripts.db_init --drop      # 先删库再建（危险，仅开发环境）
    python -m scripts.db_init --check     # 只检查表是否存在

为什么不用 mysql 客户端管道：
  Windows 下 `mysql < file` 的编码和语句分隔经常出问题（中文注释、CHECK 约束里的
  逗号），用 PyMySQL 逐条执行能精确报出第几条语句失败。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import pymysql

from app.core.config import settings

SQL_DIR = Path(__file__).resolve().parent.parent / "sql"

# 可以安全忽略的错误码：这些都表示"这一条已经应用过了"，而不是 DDL 写错了。
# MySQL 8 不支持 ADD COLUMN IF NOT EXISTS，所以 ALTER 类迁移文件只能靠这个兜住，
# 否则 db_init 第二次执行就会整体失败（而这脚本的正常用法就是要反复执行）。
IDEMPOTENT_ERRORS = {
    1050: "表已存在",
    1060: "列已存在",
    1061: "索引已存在",
    1091: "要删除的列/索引不存在",
    3822: "约束已存在",
    3940: "要删除的约束不存在",
}


def split_statements(sql: str) -> list[str]:
    """按分号切分，跳过 `--` 注释行。DDL 里没有存储过程，不需要解析器。"""
    lines = [ln for ln in sql.splitlines() if not ln.strip().startswith("--")]
    body = "\n".join(lines)
    # 去掉行尾注释（`... ; -- 说明` 这种）
    cleaned = []
    for ln in body.splitlines():
        idx = ln.find(" -- ")
        cleaned.append(ln[:idx] if idx > 0 else ln)
    return [s.strip() for s in "\n".join(cleaned).split(";") if s.strip()]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--drop", action="store_true", help="先删库重建（会丢数据）")
    ap.add_argument("--check", action="store_true", help="只检查，不执行")
    args = ap.parse_args()

    files = sorted(SQL_DIR.glob("*.sql"))
    if not files:
        print(f"找不到 DDL 文件：{SQL_DIR}")
        return 1

    # 001 必须先建库，后续文件都假设库已存在
    plan: list[tuple[Path, list[str]]] = []
    for f in files:
        plan.append((f, split_statements(f.read_text(encoding="utf-8"))))

    conn = pymysql.connect(
        host=settings.mysql_host, port=settings.mysql_port, user=settings.mysql_user,
        password=settings.mysql_password, charset="utf8mb4", autocommit=True,
    )
    try:
        with conn.cursor() as cur:
            if args.check:
                cur.execute(
                    "SELECT COUNT(*) FROM information_schema.tables "
                    " WHERE table_schema=%s", (settings.mysql_db,))
                n = cur.fetchone()[0]
                print(f"库 {settings.mysql_db} 现有 {n} 张表")
                return 0 if n > 0 else 1

            if args.drop:
                cur.execute(f"DROP DATABASE IF EXISTS `{settings.mysql_db}`")
                print(f"已删除库 {settings.mysql_db}")

            cur.execute(f"CREATE DATABASE IF NOT EXISTS `{settings.mysql_db}` "
                        "DEFAULT CHARSET utf8mb4 COLLATE utf8mb4_general_ci")
            cur.execute(f"USE `{settings.mysql_db}`")

            total = 0
            for f, stmts in plan:
                applied = 0
                for i, stmt in enumerate(stmts, 1):
                    try:
                        cur.execute(stmt)
                    except Exception as e:                       # noqa: BLE001
                        code = e.args[0] if e.args else None
                        if code in IDEMPOTENT_ERRORS:
                            # 已经建过/改过：不算失败，但要留痕，别让"迁移没生效"
                            # 悄悄混过去
                            applied += 1
                            print(f"  ↺ {f.name} 第 {i} 条已应用"
                                  f"（{IDEMPOTENT_ERRORS[code]}）")
                            continue
                        head = " ".join(stmt.split())[:100]
                        print(f"✗ {f.name} 第 {i} 条语句失败：{e}\n  {head}")
                        return 1
                total += len(stmts)
                print(f"  ✓ {f.name}（{len(stmts)} 条，其中 {applied} 条已应用过）")

            cur.execute(
                "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema=%s",
                (settings.mysql_db,))
            n = cur.fetchone()[0]
            cur.execute(
                "SELECT COUNT(*) FROM information_schema.table_constraints "
                " WHERE constraint_schema=%s AND constraint_type='CHECK'",
                (settings.mysql_db,))
            n_check = cur.fetchone()[0]

        print(f"✓ 共执行 {total} 条语句，库 {settings.mysql_db} 共 {n} 张表，"
              f"{n_check} 个 CHECK 约束")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
