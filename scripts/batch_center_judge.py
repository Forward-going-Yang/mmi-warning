"""批量跑中心研判（ASR + 分级 + 证据），吃边缘识别结果，输出 JSON。

用法（中心机）：
    python3 scripts/batch_center_judge.py --root ~/batch/录音 \
        --edge-results ~/batch/edge_results.json --out ~/batch/center_results.json

用临时数据库，不污染生产库；LLM 与 ASR 复用现网服务/模型。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import load_config  # noqa: E402
from app.db import Database  # noqa: E402
from app.pipeline import get_pipeline  # noqa: E402


def main() -> int:
    """入口。"""
    parser = argparse.ArgumentParser(description="批量中心研判")
    parser.add_argument("--root", required=True)
    parser.add_argument("--edge-results", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--config", default=os.path.expanduser("~/wscf/config/config.yaml"))
    parser.add_argument("--limit", type=int, default=0, help="只跑前 N 条（调试用）")
    args = parser.parse_args()

    root = Path(args.root).expanduser()
    edge = json.loads(Path(args.edge_results).expanduser().read_text(encoding="utf-8"))
    items = edge.get("items") or []
    if args.limit:
        items = items[: args.limit]

    tmp_db = Path("/tmp/batch_wscf.db")
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(str(tmp_db) + suffix)
        if candidate.exists():
            candidate.unlink()

    config = load_config(args.config)
    # 用临时库，避免污染生产数据
    config = type(config)(
        **{**config.__dict__, "db": type(config.db)(**{**config.db.__dict__, "path": str(tmp_db)})}
    )
    db = Database(str(tmp_db))
    db.init()
    pipeline = get_pipeline(config, db)
    print("临时库: %s" % tmp_db)

    results: List[Dict[str, Any]] = []
    for index, item in enumerate(items, 1):
        rel = str(item.get("rel_path") or "")
        path = root / rel
        record: Dict[str, Any] = {
            "index": index,
            "rel_path": rel,
            "kws": item.get("kws") or [],
            "aed": item.get("aed") or [],
            "duration_s": item.get("duration_s"),
        }
        started = time.monotonic()
        try:
            event = {
                "event_id": "batch-%03d" % index,
                "ts": int(time.time() * 1000),
                "node_id": "batch-%03d" % index,
                "box_id": "batch",
                "type": "audio",
                "trigger": "energy",
                "score": max([float(x.get("conf") or 0) for x in (record["kws"] + record["aed"])] or [0]),
                "kws": record["kws"],
                "aed": record["aed"],
                "audio": {"clip_ref": "", "duration_ms": int((record["duration_s"] or 0) * 1000)},
                "sensor": {},
            }
            clue = pipeline.run(event, transcript=None, audio_path=str(path))
            clue_id = clue.get("clue_id")
            detail = db.get_clue(clue_id) or {}
            evidence = detail.get("evidence") or []
            record.update({
                "clue_id": clue_id,
                "level": clue.get("level"),
                "confidence": clue.get("confidence"),
                "risk_dir": clue.get("risk_dir"),
                "chair_summary": clue.get("chair_summary"),
                "evidence": evidence,
                "transcript": next(
                    (e.get("proposition", "") for e in evidence if e.get("etype") == "transcript"), ""
                ),
            })
        except Exception as exc:
            record["error"] = str(exc)[:300]
        record["elapsed_ms"] = int((time.monotonic() - started) * 1000)
        results.append(record)
        print("  [%2d/%2d] %-40s L%s %s %s" % (
            index, len(items), rel[:40], record.get("level"),
            record.get("confidence"), record.get("error", ""),
        ))

    Path(args.out).expanduser().write_text(
        json.dumps({"engine": "center", "generated_at": int(time.time()), "items": results},
                   ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print("已写入: %s" % args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
