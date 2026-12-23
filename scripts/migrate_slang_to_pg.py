#!/usr/bin/env python3
"""config/slang_terms.json -> PostgreSQL public.slang_terms 幂等迁移（v5，2026-12-09）。

用途
----
把历史 JSON 语料导入 PG 共享表 slang_terms（后台 CRUD / 边缘注释的统一真相源）：

- 读 config/slang_terms.json（顶层数组或 {"festivals": {...}, "terms": [...]}）；
- 以 slang_id 为键幂等 UPSERT：缺失新增、字段变化更新、完全一致跳过；
- 只增改、不删除：PG 里已有但 JSON 没有的条目保持不动；
- 表结构由 app/portal/sql/schema.sql 维护，本脚本不建表、不改 schema。

用法（仓库根目录）
------------------
    .venv-portal/bin/python scripts/migrate_slang_to_pg.py --dsn "$WSCF_PORTAL_DSN"
    .venv-portal/bin/python scripts/migrate_slang_to_pg.py --dsn ... --dry-run

    --json PATH   语料 JSON（默认 config/slang_terms.json）
    --dsn DSN     PostgreSQL DSN（缺省读环境变量 WSCF_PORTAL_DSN）
    --dry-run     只连接/读取并打印计划，不写库

退出码：0 成功（含 dry-run）；1 参数/语料错误；2 数据库错误。
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import psycopg  # noqa: E402
from psycopg.rows import dict_row  # noqa: E402

from app.portal import slang_store  # noqa: E402
from app.portal.errors import PortalError  # noqa: E402

DEFAULT_JSON = str(ROOT / "config" / "slang_terms.json")
EXIT_OK = 0
EXIT_INPUT = 1
EXIT_DB = 2


# ---------- PostgreSQL 连接适配（与 PortalDB 的 fetch_all/execute 兼容） ----------


class PgAdapter:
    """把 psycopg 连接包成 slang_store 需要的 fetch_all/fetch_one/execute 接口。"""

    def __init__(self, conn: Any) -> None:
        self.conn = conn

    def fetch_all(
        self, sql: str, params: Optional[Sequence[Any]] = None
    ) -> List[Dict[str, Any]]:
        with self.conn.cursor(row_factory=dict_row) as cur:
            cur.execute(sql, params)
            return [dict(row) for row in cur.fetchall()]

    def fetch_one(
        self, sql: str, params: Optional[Sequence[Any]] = None
    ) -> Optional[Dict[str, Any]]:
        rows = self.fetch_all(sql, params)
        return rows[0] if rows else None

    def execute(self, sql: str, params: Optional[Sequence[Any]] = None) -> int:
        with self.conn.cursor() as cur:
            cur.execute(sql, params)
            return int(cur.rowcount or 0)


# ---------- 语料读取 / 计划 ----------


def load_json_entries(path: str) -> Tuple[List[Dict[str, Any]], List[str]]:
    """读取并归一化 JSON 语料；坏文件/结构错误抛 PortalError。"""
    document = slang_store.read_document(path)  # strict：坏 JSON 抛 E_CORPUS_INVALID
    raw_terms = document.get("terms")
    if not isinstance(raw_terms, list):
        raise PortalError(
            slang_store.CORPUS_INVALID_CODE, "语料 terms 不是数组", 500
        )
    warnings: List[str] = []
    entries: List[Dict[str, Any]] = []
    for index, raw in enumerate(raw_terms):
        item = slang_store.normalize_entry(raw, index, warnings)
        if item is not None:
            entries.append(item)
    return entries, warnings


def fetch_existing(db: Any) -> List[Dict[str, Any]]:
    """读取 PG 现有条目（原样行，供 plan_changes 使用）。表不存在时抛 psycopg 错误。"""
    return db.fetch_all(slang_store.SELECT_TERMS) or []


def plan_changes(
    entries: Sequence[Dict[str, Any]], existing_rows: Sequence[Dict[str, Any]]
) -> Dict[str, Any]:
    """计算迁移计划：insert / update / unchanged / skipped（绝不生成 delete）。"""
    existing: Dict[str, Dict[str, Any]] = {}
    occupied: Dict[str, str] = {}
    for row in existing_rows:
        if not isinstance(row, dict):
            continue
        item = (
            slang_store.row_to_item(row)
            if "slang_id" in row
            else dict(row)
        )
        term_id = str(item.get("id") or "").strip()
        if not term_id or not item.get("term"):
            continue
        existing[term_id] = item
        if item.get("enabled", True):
            occupied[slang_store.term_key(item.get("term"))] = term_id

    plan: Dict[str, Any] = {
        "insert": [],
        "update": [],
        "unchanged": [],
        "skipped": [],
        "warnings": [],
    }
    seen: Dict[str, str] = {}
    for entry in entries:
        term = str(entry.get("term") or "").strip()
        key = slang_store.term_key(term)
        term_id = str(entry.get("id") or "").strip()
        if not key:
            plan["skipped"].append(
                {"id": term_id, "term": term, "reason": "term 为空"}
            )
            continue
        if key in seen:
            plan["skipped"].append(
                {
                    "id": term_id,
                    "term": term,
                    "reason": "JSON 内 term 重复（lower 后相同，保留首次出现 id=%s）"
                    % seen[key],
                }
            )
            continue
        seen[key] = term_id
        owner = occupied.get(key)
        if owner is not None and owner != term_id:
            plan["skipped"].append(
                {
                    "id": term_id,
                    "term": term,
                    "reason": "PG 已有同 term 的其他条目（id=%s），跳过避免唯一冲突"
                    % owner,
                }
            )
            continue
        current = existing.get(term_id)
        if current is None:
            plan["insert"].append(entry)
        elif slang_store.comparable(current) == slang_store.comparable(entry):
            plan["unchanged"].append(entry)
        else:
            plan["update"].append(entry)
        if entry.get("enabled", True):
            occupied[key] = term_id
    plan["stats"] = {
        "inserted": len(plan["insert"]),
        "updated": len(plan["update"]),
        "unchanged": len(plan["unchanged"]),
        "skipped": len(plan["skipped"]),
    }
    return plan


def apply_plan(db: Any, plan: Dict[str, Any], *, dry_run: bool = False) -> int:
    """执行计划（UPSERT，幂等）；dry_run=True 不写库，返回应写的条数。"""
    pending = list(plan.get("insert") or []) + list(plan.get("update") or [])
    if dry_run:
        return len(pending)
    for entry in pending:
        slang_store.write_term(db, entry, upsert=True)
    return len(pending)


# ---------- CLI ----------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="migrate_slang_to_pg.py",
        description="config/slang_terms.json -> PostgreSQL public.slang_terms 幂等迁移",
    )
    parser.add_argument("--json", default=DEFAULT_JSON, help="语料 JSON 路径")
    parser.add_argument(
        "--dsn",
        default=os.environ.get("WSCF_PORTAL_DSN") or "",
        help="PostgreSQL DSN（缺省读 WSCF_PORTAL_DSN）",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="只打印计划，不写入 PostgreSQL"
    )
    return parser


def _print_plan(plan: Dict[str, Any]) -> None:
    stats = plan["stats"]
    print(
        "计划：新增 %(inserted)d / 更新 %(updated)d / 未变 %(unchanged)d / 跳过 %(skipped)d"
        % stats
    )
    for entry in plan["insert"]:
        print("  [新增] %s %s" % (entry.get("id"), entry.get("term")))
    for entry in plan["update"]:
        print("  [更新] %s %s" % (entry.get("id"), entry.get("term")))
    for item in plan["skipped"]:
        print("  [跳过] %s %s：%s" % (item.get("id"), item.get("term"), item.get("reason")))


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    dsn = str(args.dsn or "").strip()
    if not dsn:
        parser.error("必须提供 --dsn 或环境变量 WSCF_PORTAL_DSN")

    try:
        entries, warnings = load_json_entries(args.json)
    except PortalError as exc:
        print("[错误] 读取语料失败：%s" % exc.message, file=sys.stderr)
        return EXIT_INPUT
    except OSError as exc:
        print("[错误] 读取语料失败：%s" % exc, file=sys.stderr)
        return EXIT_INPUT
    for warning in warnings:
        print("[警告] %s" % warning)
    print("语料：%s（%d 条可用）" % (os.path.abspath(args.json), len(entries)))
    print("目标：%s" % slang_store.mask_dsn(dsn))

    try:
        with psycopg.connect(dsn) as conn:
            db = PgAdapter(conn)
            try:
                existing_rows = fetch_existing(db)
            except psycopg.errors.UndefinedTable:
                print(
                    "[错误] 表 public.slang_terms 不存在：请先执行 "
                    "app/portal/sql/schema.sql（本脚本不建表）",
                    file=sys.stderr,
                )
                return EXIT_DB
            plan = plan_changes(entries, existing_rows)
            _print_plan(plan)
            written = apply_plan(db, plan, dry_run=bool(args.dry_run))
            stats = plan["stats"]
            if args.dry_run:
                print(
                    "[dry-run] 未写入 PostgreSQL；实际将写入 %d 条（新增 %d / 更新 %d）"
                    % (written, stats["inserted"], stats["updated"])
                )
            else:
                total = db.fetch_one("SELECT COUNT(*) AS n FROM slang_terms") or {}
                print(
                    "完成：写入 %d 条（新增 %d / 更新 %d / 未变 %d / 跳过 %d），"
                    "PG 现有 %s 条"
                    % (
                        written,
                        stats["inserted"],
                        stats["updated"],
                        stats["unchanged"],
                        stats["skipped"],
                        (total or {}).get("n"),
                    )
                )
    except psycopg.errors.UndefinedTable:
        print(
            "[错误] 表 public.slang_terms 不存在：请先执行 app/portal/sql/schema.sql",
            file=sys.stderr,
        )
        return EXIT_DB
    except psycopg.Error as exc:
        print("[错误] PostgreSQL 操作失败：%s" % exc, file=sys.stderr)
        return EXIT_DB
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
