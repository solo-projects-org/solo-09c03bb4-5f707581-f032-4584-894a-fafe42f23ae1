"""命令行工具：初始化数据库、导入样例、在终端查看核对结论。

用法：
    python -m manhole.cli init-db [--seed]
    python -m manhole.cli seed
    python -m manhole.cli checklist [--cat todo]
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys

from . import config
from .db import connect, init_db
from .reconcile import CATEGORY_META, filter_rows
from .services import seed_sample


def cmd_init_db(args: argparse.Namespace) -> int:
    init_db(config.DB_PATH)
    print(f"[ok] 数据库已初始化：{config.DB_PATH}")
    if args.seed:
        conn = connect(config.DB_PATH)
        try:
            count = conn.execute("SELECT COUNT(*) c FROM ledger").fetchone()["c"]
            if count:
                print(f"[skip] 台账已有 {count} 行，跳过样例播种（如需重置请删除数据库文件）")
            else:
                seed_sample(conn)
                print(f"[ok] 样例数据已导入：{config.SAMPLE_DIR}")
        finally:
            conn.close()
    return 0


def cmd_seed(_args: argparse.Namespace) -> int:
    init_db(config.DB_PATH)
    conn = connect(config.DB_PATH)
    try:
        stats = seed_sample(conn)
        print("[ok] 样例已导入：")
        print(json.dumps(stats, ensure_ascii=False, indent=2, default=str))
    finally:
        conn.close()
    return 0


def cmd_checklist(args: argparse.Namespace) -> int:
    conn = connect(config.DB_PATH)
    try:
        from .reconcile import build_reconciliation
        result = build_reconciliation(conn)
    finally:
        conn.close()
    rows = filter_rows(result, args.cat)
    if args.json:
        print(json.dumps({"summary": result["summary"], "rows": rows},
                         ensure_ascii=False, indent=2))
        return 0
    print(f"生成时间 {result['summary']['generated_at']}  "
          f"台账 {result['summary']['ledger_total']} 号 / "
          f"生效单 {result['summary']['active_sheet_total']} 张")
    for cat in ("missing", "cross", "unregistered", "incomplete", "ok"):
        cat_rows = [r for r in rows if r["category"] == cat]
        if not cat_rows:
            continue
        print(f"\n== {CATEGORY_META[cat]['label']}（{len(cat_rows)}）==")
        for r in cat_rows:
            extra = r["home_district"] or "—"
            print(f"  {r['cover_no']:<12} 归属:{extra:<8} {r['location_text']}")
            print(f"      依据：{r['basis']}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="manhole.cli", description="井盖台账核对系统")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init-db", help="建表；可选 --seed 导入样例")
    p_init.add_argument("--seed", action="store_true")
    p_init.set_defaults(func=cmd_init_db)

    p_seed = sub.add_parser("seed", help="（重新）导入样例数据到当前数据库")
    p_seed.set_defaults(func=cmd_seed)

    p_check = sub.add_parser("checklist", help="在终端打印核对清单")
    p_check.add_argument("--cat", default="todo",
                         choices=["todo", "missing", "cross", "unregistered",
                                  "incomplete", "ok", "all"])
    p_check.add_argument("--json", action="store_true")
    p_check.set_defaults(func=cmd_checklist)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
