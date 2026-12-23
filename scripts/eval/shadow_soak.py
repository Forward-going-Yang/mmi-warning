#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P1 影子判级长跑（隔离环境，不污染生产库）。

用途：在 .142 上用真实 7B 连续回放评测语料，给 shadow_report.py 提供：
- 真实延迟 P50/P95、invalid 率、队列丢弃；
- shadow 等级 vs 当前 pipeline 等级的 A/B 数据。

隔离方式：DB 覆盖为临时 SQLite，影子日志写到独立目录；不写生产 PostgreSQL、
不触发生产推送。默认语料为 scripts/eval/grading_cases.json（100 句，含风险/非风险/边界）。

用法（.142）：
    nohup .venv/bin/python scripts/eval/shadow_soak.py \
        --hours 8 --interval 6 --log-dir data/shadow_soak \
        --report data/shadow_soak/report_after_soak.md \
        > logs/shadow_soak.log 2>&1 &

    # 或短程 pilot：
    .venv/bin/python scripts/eval/shadow_soak.py --minutes 10 ...
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any, List

BASE_DIR = Path(__file__).resolve().parent.parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from app import config as config_mod  # noqa: E402
from app.db import Database  # noqa: E402
from app.pipeline import CenterPipeline  # noqa: E402

DEFAULT_CONFIG = str(BASE_DIR / "config" / "config.yaml")
DEFAULT_CASES = str(BASE_DIR / "scripts" / "eval" / "grading_cases.json")


def load_texts(path: str) -> List[str]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError) as exc:
        raise SystemExit("读取语料失败：%s" % exc) from exc
    texts = []
    for item in data if isinstance(data, list) else []:
        if isinstance(item, dict):
            text = str(item.get("text") or "").strip()
            if text:
                texts.append(text)
        elif isinstance(item, str) and item.strip():
            texts.append(item.strip())
    if not texts:
        raise SystemExit("语料为空：%s" % path)
    return texts


def build_pipeline(args: argparse.Namespace) -> CenterPipeline:
    base_config = args.config or DEFAULT_CONFIG
    overrides = {
        "db": {
            "backend": "sqlite",
            "path": args.db_path,
            "dsn": "",
            "dual_write": False,
        },
        "grading": {
            "mode": "context",
            "shadow_ai": {
                "enabled": True,
                "workers": args.workers,
                "queue_size": args.queue_size,
                "timeout_s": 12,
                "max_tokens": 512,
                "retention_days": 7,
                "log_dir": args.log_dir,
            },
        },
        "push": {"enabled": False},
    }
    cfg = config_mod.load_config(base_config, overrides=overrides)
    db = Database(path=cfg.db.path, backend="sqlite")
    return CenterPipeline(cfg, db)


def write_report(log_dir: str, report_path: str, top: int = 20) -> bool:
    """调用 shadow_report 生成 Markdown；失败只打印，不中断长跑。"""
    try:
        import importlib.util

        script = BASE_DIR / "scripts" / "eval" / "shadow_report.py"
        spec = importlib.util.spec_from_file_location("shadow_report", str(script))
        module = importlib.util.module_from_spec(spec)
        assert spec and spec.loader
        spec.loader.exec_module(module)
        report, summary = module.build_report(str(log_dir), days=0, top=top)
        Path(report_path).parent.mkdir(parents=True, exist_ok=True)
        Path(report_path).write_text(report, encoding="utf-8")
        print("[soak] report -> %s" % report_path, flush=True)
        print("[soak] summary: %s" % json.dumps(summary, ensure_ascii=False, default=str)[:800], flush=True)
        return True
    except Exception as exc:
        print("[soak] report failed: %s" % exc, flush=True)
        return False


def main(argv: Any = None) -> int:
    parser = argparse.ArgumentParser(description="P1 影子判级隔离长跑")
    parser.add_argument("--config", default="", help="基础配置（默认 config/config.yaml）")
    parser.add_argument("--cases", default=DEFAULT_CASES, help="回放语料 JSON")
    parser.add_argument("--hours", type=float, default=0.0, help="运行小时数（默认 0）")
    parser.add_argument("--minutes", type=float, default=0.0, help="运行分钟数")
    parser.add_argument("--messages", type=int, default=0, help="运行消息条数（优先于时长）")
    parser.add_argument("--interval", type=float, default=6.0, help="每条消息间隔秒")
    parser.add_argument("--nodes", type=int, default=8, help="轮换使用的会话节点数")
    parser.add_argument("--workers", type=int, default=1, help="影子并发（默认 1，避免抢主判级）")
    parser.add_argument("--queue-size", type=int, default=512)
    parser.add_argument("--log-dir", default="data/shadow_soak")
    parser.add_argument("--db-path", default="/tmp/wscf_shadow_soak.db")
    parser.add_argument("--report", default="", help="结束后报告路径（默认 log_dir/report_after_soak.md）")
    parser.add_argument("--report-every-minutes", type=float, default=0.0, help="每隔 N 分钟写一次 interim 报告")
    args = parser.parse_args(argv)

    seconds = args.hours * 3600.0 + args.minutes * 60.0
    if args.messages <= 0 and seconds <= 0:
        parser.error("--hours/--minutes/--messages 至少给一个")
    texts = load_texts(args.cases)
    log_dir = Path(args.log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    db_path = Path(args.db_path)
    if db_path.exists():
        db_path.unlink()

    print(
        "[soak] start %s cases=%d interval=%.1fs hours=%.2f messages=%d log=%s"
        % (time.strftime("%F %T"), len(texts), args.interval, seconds / 3600.0, args.messages, log_dir),
        flush=True,
    )
    pipe = build_pipeline(args)
    deadline = time.time() + seconds if seconds > 0 else None
    next_report = (
        time.time() + args.report_every_minutes * 60.0
        if args.report_every_minutes > 0
        else None
    )
    sent = 0
    errors = 0
    cycle = 0
    while True:
        if deadline is not None and time.time() >= deadline:
            break
        if args.messages and sent >= args.messages:
            break
        for index, text in enumerate(texts):
            if deadline is not None and time.time() >= deadline:
                break
            if args.messages and sent >= args.messages:
                break
            node = "SOAK-%02d" % (index % max(1, args.nodes))
            ts = int(time.time() * 1000)
            event = {
                "event_id": "SOAK-%d-%d" % (cycle, sent),
                "ts": ts,
                "node_id": node,
                "type": "text",
                "text": text,
                "trigger": "",
                "kws": [],
                "aed": [],
            }
            try:
                pipe.run(event, transcript=text)
            except Exception as exc:  # 单条失败继续，长跑不中断
                errors += 1
                print("[soak] message error: %s" % str(exc)[:200], flush=True)
            sent += 1
            if sent % 100 == 0:
                stats = pipe.shadow_judge.stats()
                print(
                    "[soak] %s sent=%d errors=%d shadow=%s"
                    % (time.strftime("%H:%M:%S"), sent, errors, stats),
                    flush=True,
                )
            time.sleep(max(0.0, args.interval))
            if next_report is not None and time.time() >= next_report:
                write_report(str(log_dir), str(log_dir / "report_latest.md"))
                next_report = time.time() + args.report_every_minutes * 60.0
        cycle += 1

    # 等影子队列清空，再出报告
    try:
        pipe.shadow_judge.wait_idle(120.0)
    except Exception:
        pass
    print("[soak] finished sent=%d errors=%d" % (sent, errors), flush=True)

    report_path = args.report or str(log_dir / "report_after_soak.md")
    return 0 if write_report(str(log_dir), report_path) else 1


if __name__ == "__main__":
    raise SystemExit(main())
