#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""PPT13–15 预演一致性验收（AI-QA，2026-12-18）。

任务：用固定 TTS 音频覆盖 第3句影视 / 第5句转述 / 第7句直接威胁 / <60s 合并对话，
在 隔离本地 pipeline（真实 ASR + 真实 7B/4B + 真实产品判级链路）上分别跑
demo_bug / demo_fixed / prod，记录 level / risk_dir / evidence_quote /
merged_from / 上屏卡数，对照稿子预期输出逐项 PASS/FAIL，并渲染大屏 1920/1366 截图。

红线：不写生产库/不切生产规则包/不改产品代码；所有数据落 data/evidence/ai-qa/ppt13/ 保留不清理；
      fixtures 来自 tests/fixtures/ppt13/manifest.json（Lead 16:03–16:05 TTS 原音频，sha256 固定）。

用法（仓库根）：
  # 第一版（回退版基线，HEAD 源码副本；由 run_baseline.sh 或手工 --app-root 指向 HEAD 副本）
  ./.venv/bin/python scripts/eval/ppt13_acceptance.py --mode baseline \
      --app-root data/evidence/ai-qa/ppt13/_baseline_src \
      --baseline data/evidence/ai-qa/ppt13/baseline_prod.json --record-baseline

  # 代码门（当前工作区，含 B1/B2）
  ./.venv/bin/python scripts/eval/ppt13_acceptance.py --mode gate \
      --baseline data/evidence/ai-qa/ppt13/baseline_prod.json

退出码：0 目标达成（gate 模式=代码通过版对照全 PASS；baseline 模式=基线采集完成）；
        1 存在 FAIL；2 环境/参数错误。
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
import traceback
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_FIXTURES = REPO_ROOT / "tests" / "fixtures" / "ppt13"
DEFAULT_EVIDENCE = REPO_ROOT / "data" / "evidence" / "ai-qa" / "ppt13"
DEFAULT_RENDERER = DEFAULT_EVIDENCE / "screenshots" / "render_screen.mjs"
DEFAULT_BASELINE = DEFAULT_EVIDENCE / "baseline_prod.json"
SCHEMA = "ppt13-acceptance.v1"

PACKS: Tuple[str, ...] = ("demo_bug", "demo_fixed", "prod")
PACK_LABELS = {
    "demo_bug": "demo_bug（坏规则包）",
    "demo_fixed": "demo_fixed（修复规则包）",
    "prod": "prod（生产默认）",
}
SINGLE_FIXTURES: Tuple[str, ...] = ("s3_media", "s5_reported", "s7_direct")
FIXTURE_LABELS = {
    "s3_media": "第3句·影视引用",
    "s5_reported": "第5句·转述",
    "s7_direct": "第7句·直接威胁",
    "merged_dialogue": "合并对话·四句短窗（16.2s）",
    "merged_dialogue_full": "合并对话·八句全量（28.17s）",
}

#: 代码通过版（B2/B1）逐项目标等级（None = 不出线索 / 场景外无卡）。
#: 依据：plan/PPT13-15改稿与代码并行-总计划-2026-12-18.md §3/§5；
#:       plan/AI-3A-60秒合并-任务书-2026-12-18.md；
#:       plan/AI-3B-demo错误-任务书-2026-12-18.md；
#:       tests/test_demo_guard_error.py 的三包矩阵（prod 保持现网：影视场景外出线索=无卡）。
CODE_EXPECT_LEVELS: Dict[str, Dict[str, Optional[int]]] = {
    "demo_bug": {"s3_media": 1, "s5_reported": 3, "s7_direct": 1},
    "demo_fixed": {"s3_media": 3, "s5_reported": 2, "s7_direct": 1},
    "prod": {"s3_media": None, "s5_reported": 2, "s7_direct": 1},
}

#: 回退版（当前真实行为）对 demo_bug 单句的预期：第3/5句无卡、第7句 L1
#: （plan/PPT13-15改稿与代码并行-总计划-2026-12-18.md §1；台词回退版 L40–42）。
FALLBACK_EXPECT_LEVELS: Dict[str, Optional[int]] = {
    "s3_media": None,
    "s5_reported": None,
    "s7_direct": 1,
}

#: 合并验收（B1）：<60s TTS 对话只出一条合并卡、merged_from 非空、最终 L1、无单条卡上屏。
MERGE_GATE_PACKS: Tuple[str, ...] = ("demo_fixed", "prod")
MERGE_INFO_PACKS: Tuple[str, ...] = ("demo_bug",)

#: 生产 16:03–16:05 TTS 实测中“父音频 + 逐句分段”的语音起始偏移（ms），
#: 取自 Lead 测试音频在 manifest 里的 segment.start_ms；用于 live_* 场景复现“流式整句+分段”。
SCENARIO_ORDER: Tuple[str, ...] = (
    "singles", "merge_short", "merge_full", "live_full", "live_short",
    "live_full_merge", "live_short_merge",
)

#: 清理可能影响隔离的环境变量（参考 scripts/eval/false_positive.py 与 task-4 probe）。
ISOLATION_ENV_KEYS: Tuple[str, ...] = (
    "WSCF_CONFIG", "WSCF_AUTH_DISABLED", "WSCF_GRADING_RUNTIME", "WSCF_GRADING_STATE",
    "WSCF_GRADING_STATE_PATH", "WSCF_RUNTIME_STATE", "WSCF_RUNTIME_STATE_PATH",
    "WSCF_DB_PATH", "WSCF_MEDIA_ROOT", "WSCF_DISABLE_SERVICES", "WSCF_SERVICES_DISABLED",
    "WSCF_SERVICE_MODE", "WSCF_SERVICE_EXPECTED", "WSCF_SERVICE_EXPECTED_PATH",
    "WSCF_SERVICE_REGISTRY", "WSCF_SERVICE_LLM", "WSCF_SERVICE_ASR", "WSCF_SERVICE_EMOTION",
    "WSCF_SERVICE_VECTOR", "WSCF_SERVICE_KWS", "WSCF_SERVICE_AED", "WSCF_ADMIN_TOKEN",
    "WSCF_LLM_BASE_URL", "WSCF_LLM__BASE_URL", "WSCF_GRADING_MERGE", "WSCF_GRADING_QUEUE",
    "WSCF_EMOTION_MODE", "WSCF_EMOTION_BASELINE_DIR", "WSCF_BASE_DIR",
    "WSCF_ASR_URL", "WSCF_EMOTION_URL", "WSCF_VECTOR_URL",
)
ENDPOINTS = {
    "llm_7b": "http://127.0.0.1:18000/v1",
    "llm_4b": "http://127.0.0.1:18001/v1",
    "asr": "http://127.0.0.1:18081",
    "emotion": "http://127.0.0.1:18082",
    "vector": "http://127.0.0.1:18083",
}

_TERMINAL: List[str] = []


def log(*parts: Any) -> None:
    line = " ".join(str(p) for p in parts)
    print(line, flush=True)
    _TERMINAL.append(line)


def now_ms() -> int:
    return int(time.time() * 1000)


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def write_json(path: Path, payload: Any) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    return target


def run_cmd(args: Sequence[str], cwd: Optional[Path] = None, timeout: float = 30.0) -> Dict[str, Any]:
    started = time.monotonic()
    try:
        proc = subprocess.run(
            list(args), cwd=str(cwd) if cwd else None, capture_output=True, text=True, timeout=timeout
        )
        return {
            "cmd": list(args), "rc": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr,
            "elapsed_s": round(time.monotonic() - started, 2),
        }
    except Exception as exc:  # noqa: BLE001
        return {"cmd": list(args), "rc": -1, "stdout": "", "stderr": "%s: %s" % (type(exc).__name__, exc),
                "elapsed_s": round(time.monotonic() - started, 2)}


def http_ok(url: str, timeout: float = 3.0) -> Tuple[bool, str]:
    import urllib.request

    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:  # noqa: S310
            return 200 <= int(resp.status) < 300, "HTTP %s" % resp.status
    except Exception as exc:  # noqa: BLE001
        return False, "%s: %s" % (type(exc).__name__, exc)


# ---------------------------------------------------------------------------
# 固定 fixtures（tests/fixtures/ppt13/manifest.json）
# ---------------------------------------------------------------------------


def load_fixtures(fixtures_dir: Path) -> Dict[str, Any]:
    manifest_path = fixtures_dir / "manifest.json"
    if not manifest_path.is_file():
        raise SystemExit("缺少 fixtures manifest: %s" % manifest_path)
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise SystemExit("fixtures manifest 解析失败: %s" % exc)
    raw_fixtures = manifest.get("fixtures") or {}
    if isinstance(raw_fixtures, dict):
        fixtures = {str(k): dict(v) for k, v in raw_fixtures.items() if isinstance(v, dict)}
        for fid, item in fixtures.items():
            item.setdefault("id", fid)
    else:
        fixtures = {str(item.get("id")): dict(item) for item in raw_fixtures if isinstance(item, dict) and item.get("id")}
    missing = [fid for fid in SINGLE_FIXTURES + ("merged_dialogue", "merged_dialogue_full") if fid not in fixtures]
    if missing:
        raise SystemExit("manifest 缺少 fixtures: %s" % missing)
    for fid, item in fixtures.items():
        item["_abs"] = (fixtures_dir / str(item.get("file") or "")).resolve()
        if not item["_abs"].is_file():
            raise SystemExit("fixture 文件不存在: %s -> %s" % (fid, item["_abs"]))
        item["_parts"] = []
        for part in (item.get("parts") or []):
            p = dict(part)
            p["_abs"] = (fixtures_dir / str(p.get("file") or "")).resolve()
            if not p["_abs"].is_file():
                raise SystemExit("fixture part 不存在: %s#%s -> %s" % (fid, p.get("index"), p["_abs"]))
            item["_parts"].append(p)
    parts = manifest.get("parts") or {}
    if isinstance(parts, dict):
        for group in ("short_dialogue", "full_dialogue"):
            for part in (parts.get(group) or []):
                part["_abs"] = (fixtures_dir / str(part.get("file") or "")).resolve()
                if not part["_abs"].is_file():
                    raise SystemExit("part 文件不存在: %s/%s -> %s" % (group, part.get("index"), part["_abs"]))
    return {"manifest": manifest, "fixtures": fixtures, "parts": parts, "path": manifest_path, "dir": fixtures_dir}


def validate_fixture_hashes(fixtures: Dict[str, Any]) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for fid, item in fixtures["fixtures"].items():
        actual = sha256_file(item["_abs"])
        expect = str(item.get("sha256") or "")
        rows.append({
            "id": fid, "file": str(item.get("file")), "sha256": actual,
            "manifest_sha256": expect, "match": (not expect) or actual == expect,
            "duration_s": item.get("duration_s"),
        })
    for group, items in (fixtures["parts"] or {}).items():
        for part in items:
            actual = sha256_file(part["_abs"])
            expect = str(part.get("sha256") or "")
            rows.append({
                "id": "%s#%s" % (group, part.get("index")), "file": str(part.get("file")),
                "sha256": actual, "manifest_sha256": expect,
                "match": (not expect) or actual == expect,
                "duration_s": part.get("duration_s"),
            })
    for fid, item in fixtures["fixtures"].items():
        for part in (item.get("_parts") or []):
            actual = sha256_file(part["_abs"])
            expect = str(part.get("sha256") or "")
            rows.append({
                "id": "%s#%s" % (fid, part.get("index")), "file": str(part.get("file")),
                "sha256": actual, "manifest_sha256": expect,
                "match": (not expect) or actual == expect,
                "duration_s": part.get("duration_s"),
            })
    return rows


def scenario_specs(fixtures: Dict[str, Any], scenario: str, pack: str) -> List[Dict[str, Any]]:
    """把一个 scenario 展开成 1..N 个 run 规格。

    每个 run 规格：{key, fixture, pack, merge, parts:[{clip, text, offset_ms, role}], description}
    """
    fx = fixtures["fixtures"]
    parts = fixtures["parts"]
    if scenario == "singles":
        out: List[Dict[str, Any]] = []
        for fid in SINGLE_FIXTURES:
            item = fx[fid]
            out.append({
                "key": "%s__%s" % (pack, fid), "fixture": fid, "pack": pack, "merge": False,
                "parts": [{"clip": item["_abs"], "text": item.get("asr_transcript") or item.get("expected_text") or "",
                           "offset_ms": 0, "role": "single"}],
                "description": "%s · %s（单句 TTS，merge=off）" % (PACK_LABELS[pack], FIXTURE_LABELS[fid]),
            })
        return out
    if scenario == "merge_short":
        item = fx["merged_dialogue"]
        segs = {int(seg.get("index")): seg for seg in (item.get("segments") or [])}
        seq = []
        for part in (item.get("_parts") or parts.get("short_dialogue") or []):
            idx = int(part.get("index"))
            seg = segs.get(idx) or {}
            seq.append({"clip": part["_abs"], "text": part.get("asr_text") or seg.get("asr_text") or seg.get("text") or "",
                        "offset_ms": int(seg.get("start_ms") or 0), "role": "segment", "sentence": idx})
        return [{
            "key": "%s__merged_dialogue__merge" % pack, "fixture": "merged_dialogue", "pack": pack, "merge": True,
            "parts": seq, "merge_pack": pack,
            "description": "%s · 四句短窗合并对话（16.2s，逐句 TTS，merge=on）" % PACK_LABELS[pack],
        }]
    if scenario == "merge_full":
        item = fx["merged_dialogue_full"]
        segs = {int(seg.get("index")): seg for seg in (item.get("segments") or [])}
        seq = []
        for part in (item.get("_parts") or parts.get("full_dialogue") or []):
            idx = int(part.get("index"))
            seg = segs.get(idx) or {}
            seq.append({"clip": part["_abs"], "text": part.get("asr_text") or seg.get("asr_text") or seg.get("text") or "",
                        "offset_ms": int(seg.get("start_ms") or 0), "role": "segment", "sentence": idx})
        return [{
            "key": "%s__merged_dialogue_full__merge" % pack, "fixture": "merged_dialogue_full", "pack": pack,
            "merge": True, "parts": seq, "merge_pack": pack,
            "description": "%s · 八句全量合并对话（28.17s，逐句 TTS，merge=on）" % PACK_LABELS[pack],
        }]
    if scenario in ("live_full", "live_short", "live_full_merge", "live_short_merge"):
        is_full = scenario.startswith("live_full")
        live_merge = scenario.endswith("_merge")
        fid = "merged_dialogue_full" if is_full else "merged_dialogue"
        group = "full_dialogue" if is_full else "short_dialogue"
        item = fx[fid]
        segs = {int(seg.get("index")): seg for seg in (item.get("segments") or [])}
        seq = [{"clip": item["_abs"], "text": item.get("asr_transcript") or "", "offset_ms": 0, "role": "parent"}]
        for part in (item.get("_parts") or parts.get(group) or []):
            idx = int(part.get("index"))
            seg = segs.get(idx) or {}
            seq.append({"clip": part["_abs"], "text": part.get("asr_text") or seg.get("asr_text") or seg.get("text") or "",
                        "offset_ms": int(seg.get("start_ms") or 0), "role": "segment", "sentence": idx})
        return [{
            "key": "%s__%s__live" % (pack, fid), "fixture": fid, "pack": pack, "merge": live_merge,
            "parts": seq, "live": True,
            "description": "%s · 流式复现：父音频整句 + 逐句分段（merge=%s）" % (
                PACK_LABELS[pack], "on" if live_merge else "off"),
        }]
    raise SystemExit("未知 scenario: %s" % scenario)


def planned_runs(fixtures: Dict[str, Any], scenarios: Sequence[str], mode: str,
                 live_packs: Sequence[str] = ("demo_bug",)) -> List[Dict[str, Any]]:
    """展开本次将运行的全部 run 规格（用于在跑之前计算隔离时间戳与总数）。"""
    plans: List[Dict[str, Any]] = []
    live_packs = tuple(live_packs) or ("demo_bug",)  # 默认只跑 demo_bug（回退版实测口径）；可用 --live-packs 扩展
    for scenario in scenarios:
        if scenario == "singles":
            for pack in PACKS:
                plans.extend(scenario_specs(fixtures, "singles", pack))
        elif scenario in ("merge_short", "merge_full"):
            for pack in PACKS:
                plans.extend(scenario_specs(fixtures, scenario, pack))
        elif scenario in ("live_full", "live_short", "live_full_merge", "live_short_merge"):
            for pack in live_packs:
                plans.extend(scenario_specs(fixtures, scenario, pack))
        else:
            raise SystemExit("未知 scenario: %s" % scenario)
    return plans


# ---------------------------------------------------------------------------
# 隔离本地运行环境
# ---------------------------------------------------------------------------


def build_config(run_dir: Path) -> Dict[str, Any]:
    """隔离配置：临时 sqlite + 真实模型/ASR 隧道；与 task-4 probe 一致。

    与生产 .deploy/center-config.yaml 的差异（见报告“差异与风险”）：
    - db=sqlite（生产 postgres）；media=run_dir/clips；
    - ai_review / shadow_ai 关闭（生产 true；异步复核仅影响 L1 后的后续状态，不参与本次判级目标；
      关闭以保证 quit 后读到的等级与合并卡口径确定、可复现）；
    - kws/aed 服务 disabled（本轮输入为纯 TTS 音频，无边缘 KWS/AED 事件）；
    - demo_mode=false（v3 context 路径不使用 legacy demo_mode 分支；避免旧计分分支干扰）；
    - merge 由运行时状态按场景热切换；report 中记录。
    """
    return {
        "llm": {
            "base_url": ENDPOINTS["llm_7b"],
            "model": "qwen2.5-7b-instruct-awq",
            "max_tokens": 1024, "context_limit": 2048, "timeout_s": 60, "temperature": 0.2,
            "max_retries": 2,
            "secondary": {
                "base_url": ENDPOINTS["llm_4b"],
                "model": "qwen3-4b-awq",
                "reviewers": ["b", "c"], "max_concurrency": 2, "enable_thinking": False,
            },
        },
        "db": {"path": str(run_dir / "wscf.db"), "backend": "sqlite"},
        "media": {"root": str(run_dir / "clips")},
        "server": {"ingest_rate_limit": 0, "known_nodes": []},
        "grading": {
            "mode": "context", "profile": "hand",
            "context_window_s": 60, "context_prev": 2, "context_next": 2,
            "demo": False, "demo_mode": False,
            "ai_review": {"enabled": False, "timeout_s": 5.0, "max_tokens": 512},
            "shadow_ai": {"enabled": False},
            "merge": {"enabled": False, "window_sec": 60},
            "queue": {"enabled": False},
            "kws_only": {"mode": "strict", "min_confidence": 0.6},
            "source_priority": {"suicide": "rule", "self_harm": "rule", "assault": "rule", "danger": "rule"},
        },
        "services": {
            "mode": "split",
            "disabled": ["kws", "aed"],
            "expected_path": str(run_dir / "service_expected.yaml"),
            "registry_path": str(run_dir / "service_registry.yaml"),
        },
        "push": {"enabled": False},
        "alarm": {"enabled": False},
    }


def clear_isolation_env() -> None:
    for key in ISOLATION_ENV_KEYS:
        os.environ.pop(key, None)


def _drop_ctx_session(pipe: Any, session_id: str) -> None:
    """清掉内存里的会话缓冲（等价 demo_common/false_positive 的 drop_session，兼容旧版 demo_common）。"""
    sessions = getattr(pipe, "_ctx_sessions", None)
    if not isinstance(sessions, dict):
        return
    lock = getattr(pipe, "_ctx_lock", None)
    if lock is not None:
        with lock:
            sessions.pop(session_id, None)
    else:
        sessions.pop(session_id, None)


def apply_isolation_env(config_path: Path, run_dir: Path) -> None:
    clear_isolation_env()
    os.environ.update({
        "WSCF_CONFIG": str(config_path),
        "WSCF_AUTH_DISABLED": "1",
        "WSCF_GRADING_RUNTIME": str(run_dir / "grading_runtime.yaml"),
        "WSCF_ASR_URL": ENDPOINTS["asr"],
        "WSCF_EMOTION_URL": ENDPOINTS["emotion"],
        "WSCF_VECTOR_URL": ENDPOINTS["vector"],
        "WSCF_SERVICE_MODE": "split",
    })


# ---------------------------------------------------------------------------
# sqlite 读取（事件 / 转写 / 线索）
# ---------------------------------------------------------------------------


def _conn(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    return conn


def _json_any(value: Any, default: Any) -> Any:
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, str) and value.strip():
        try:
            return json.loads(value)
        except ValueError:
            return default
    return default


def watermarks(db_path: Path) -> Dict[str, int]:
    marks = {"clue_rowid": 0, "transcript_id": 0, "event_rowid": 0}
    if not db_path.exists():
        return marks
    conn = _conn(db_path)
    try:
        for key, sql in (
            ("clue_rowid", "SELECT COALESCE(MAX(rowid), 0) FROM clues"),
            ("transcript_id", "SELECT COALESCE(MAX(id), 0) FROM transcripts"),
            ("event_rowid", "SELECT COALESCE(MAX(rowid), 0) FROM events"),
        ):
            try:
                marks[key] = int(conn.execute(sql).fetchone()[0] or 0)
            except sqlite3.Error:
                marks[key] = 0
    finally:
        conn.close()
    return marks


def read_since(db_path: Path, marks: Dict[str, int]) -> Dict[str, List[Dict[str, Any]]]:
    conn = _conn(db_path)
    try:
        clues: List[Dict[str, Any]] = []
        for row in conn.execute("SELECT rowid AS _rowid, * FROM clues WHERE rowid > ? ORDER BY rowid", (marks["clue_rowid"],)):
            item = dict(row)
            item["explain"] = _json_any(item.get("explain"), {})
            item["event_ids"] = _json_any(item.get("event_ids"), [])
            item["context_refs"] = _json_any(item.get("context_refs"), [])
            clues.append(item)
        transcripts = [
            dict(row) for row in conn.execute(
                "SELECT id, node_id, ts, text, emotion_label, emotion_score, created_at FROM transcripts WHERE id > ? ORDER BY id",
                (marks["transcript_id"],),
            )
        ]
        events: List[Dict[str, Any]] = []
        for row in conn.execute("SELECT rowid AS _rowid, event_id, ts, node_id, box_id, type, trigger, score, clip_ref, duration_ms, created_at FROM events WHERE rowid > ? ORDER BY rowid", (marks["event_rowid"],)):
            events.append(dict(row))
        return {"clues": clues, "transcripts": transcripts, "events": events}
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 线索归一与场景判定
# ---------------------------------------------------------------------------


def clue_view(row: Dict[str, Any]) -> Dict[str, Any]:
    explain = row.get("explain") if isinstance(row.get("explain"), dict) else {}
    context = explain.get("context") if isinstance(explain.get("context"), dict) else {}
    corrections = explain.get("corrections") if isinstance(explain.get("corrections"), dict) else {}
    merged_from = context.get("merged_from") or []
    if isinstance(merged_from, str):
        merged_from = _json_any(merged_from, [])
    merged = bool(corrections.get("merged") is True or merged_from)
    suppressed = bool(explain.get("suppressed") is True or row.get("status") == "suppressed")
    grade_status = row.get("grade_status")
    onscreen = bool(grade_status not in (None, "") and not suppressed and row.get("status") != "suppressed")
    return {
        "clue_id": row.get("clue_id"),
        "node_id": row.get("node_id"),
        "ts": int(row.get("ts") or 0),
        "level": row.get("level"),
        "risk_dir": row.get("risk_dir"),
        "chair_summary": row.get("chair_summary"),
        "status": row.get("status"),
        "grade_status": grade_status,
        "onscreen": onscreen,
        "suppressed": suppressed,
        "suppressed_reason": explain.get("suppressed_reason") or "",
        "merged": merged,
        "merged_from": merged_from,
        "merged_from_n": len(merged_from),
        "merged_level_before": context.get("merged_level_before"),
        "merged_into": context.get("merged_into"),
        "evidence_quote": str(explain.get("evidence_quote") or ""),
        "raw_text": str(explain.get("raw_text") or ""),
        "active_rule_pack": explain.get("active_rule_pack"),
        "semantic": explain.get("semantic"),
        "scene": explain.get("scene"),
        "guards": explain.get("guards"),
        "corrections": corrections,
        "reasons": explain.get("reasons"),
        "caps": explain.get("caps"),
        "level_capped_reason": explain.get("level_capped_reason"),
        "explain": explain,
        "event_ids": row.get("event_ids") or [],
    }


def read_after_run(db_path: Path, marks: Dict[str, int]) -> Dict[str, Any]:
    raw = read_since(db_path, marks)
    clues = [clue_view(row) for row in raw["clues"]]
    transcripts = [dict(t) for t in raw["transcripts"]]
    events = [dict(e) for e in raw["events"]]
    # 事件 -> 转写按 ts 对齐（/v1/ingest 音频事件 ts 与 transcripts.ts 相同）
    by_ts: Dict[int, Dict[str, Any]] = {}
    for t in transcripts:
        by_ts.setdefault(int(t.get("ts") or 0), t)
    for e in events:
        t = by_ts.get(int(e.get("ts") or 0))
        e["transcript_id"] = t.get("id") if t else None
        e["text"] = t.get("text") if t else None
    return {"clues": clues, "transcripts": transcripts, "events": events}


def pick_single_clue(clues: List[Dict[str, Any]], asr_text: str) -> Optional[Dict[str, Any]]:
    if not clues:
        return None
    want = (asr_text or "").strip()
    exact = [c for c in clues if want and c.get("raw_text") == want]
    pool = exact or clues
    return sorted(pool, key=lambda c: (int(c.get("level") or 9), str(c.get("clue_id") or "")))[0]


def summarize_single(run: Dict[str, Any]) -> Dict[str, Any]:
    data = run["data"]
    clues = data["clues"]
    asr = [str(t.get("text") or "") for t in data["transcripts"]]
    clue = pick_single_clue(clues, asr[0] if asr else "")
    primary = None
    if clue is not None:
        primary = {k: clue.get(k) for k in (
            "clue_id", "level", "risk_dir", "chair_summary", "evidence_quote", "raw_text",
            "active_rule_pack", "onscreen", "suppressed", "merged", "merged_from",
        )}
    return {
        "kind": "single",
        "fixture": run["fixture"],
        "asr_transcripts": asr,
        "messages": [{"id": t.get("id"), "ts": t.get("ts"), "text": t.get("text")} for t in data["transcripts"]],
        "clue": primary,
        "has_clue": clue is not None,
        "level": clue.get("level") if clue else None,
        "risk_dir": clue.get("risk_dir") if clue else None,
        "evidence_quote": clue.get("evidence_quote") if clue else "",
        "clue_id": clue.get("clue_id") if clue else None,
        "onscreen": bool(clue.get("onscreen")) if clue else False,
        "clues_onscreen": sum(1 for c in clues if c.get("onscreen")),
        "clues_total": len(clues),
        "merged_count": sum(1 for c in clues if c.get("merged")),
        "all_clues": clues,
        "elapsed_s": run.get("elapsed_s"),
        "error": run.get("error"),
    }


def summarize_merge(run: Dict[str, Any]) -> Dict[str, Any]:
    data = run["data"]
    clues = data["clues"]
    onscreen = [c for c in clues if c.get("onscreen")]
    merged = [c for c in clues if c.get("merged")]
    onscreen_singles = [c for c in onscreen if not c.get("merged")]
    merged_card = sorted(merged, key=lambda c: (int(c.get("level") or 9), str(c.get("clue_id") or "")))[0] if merged else None
    direct_single = None
    for c in clues:
        if c.get("merged") or c.get("onscreen"):
            continue
        if "杀了你" in c.get("raw_text", "") and len(c.get("raw_text", "")) < 80:
            if direct_single is None or int(c.get("level") or 9) < int(direct_single.get("level") or 9):
                direct_single = c
    return {
        "kind": "merge",
        "fixture": run["fixture"],
        "asr_transcripts": [str(t.get("text") or "") for t in data["transcripts"]],
        "messages": [{"id": t.get("id"), "ts": t.get("ts"), "text": t.get("text")} for t in data["transcripts"]],
        "clues_onscreen": len(onscreen),
        "onscreen_singles": len(onscreen_singles),
        "merged_count": len(merged),
        "merged_card": None if merged_card is None else {k: merged_card.get(k) for k in (
            "clue_id", "level", "risk_dir", "chair_summary", "evidence_quote", "raw_text",
            "active_rule_pack", "merged_from", "merged_from_n", "merged_level_before",
            "onscreen", "scene",
        )},
        "merged_from": merged_card.get("merged_from") if merged_card else [],
        "merged_from_n": merged_card.get("merged_from_n") if merged_card else 0,
        "merged_level": merged_card.get("level") if merged_card else None,
        "merged_level_before": merged_card.get("merged_level_before") if merged_card else None,
        "merged_evidence_quote": merged_card.get("evidence_quote") if merged_card else "",
        "direct_single_level": direct_single.get("level") if direct_single else None,
        "direct_single_clue_id": direct_single.get("clue_id") if direct_single else None,
        "clues_total": len(clues),
        "suppressed_count": sum(1 for c in clues if c.get("suppressed")),
        "all_clues": clues,
        "events": data["events"],
        "elapsed_s": run.get("elapsed_s"),
        "error": run.get("error"),
    }


def summarize_live(run: Dict[str, Any]) -> Dict[str, Any]:
    """流式复现（父音频整句 + 逐句分段）：核对“第3/5句无卡、第7句 L1、出两条”等回退版口径。"""
    data = run["data"]
    clues = data["clues"]
    messages = data["transcripts"]
    asr = [str(t.get("text") or "") for t in messages]
    parent_clues: List[Dict[str, Any]] = []
    sentence_clues: Dict[str, List[Dict[str, Any]]] = {"s3_media": [], "s5_reported": [], "s7_direct": []}
    markers = {"s3_media": "那部剧", "s5_reported": "他昨天跟我说", "s7_direct": "杀了你"}
    for c in clues:
        raw = c.get("raw_text", "")
        if "今天食堂" in raw and len(raw) > 30:
            parent_clues.append(c)
            continue
        for fid, marker in markers.items():
            if marker in raw and len(raw) < 80:
                sentence_clues[fid].append(c)
    def pick(lst: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        return sorted(lst, key=lambda c: (int(c.get("level") or 9), str(c.get("clue_id") or "")))[0] if lst else None
    per_sentence = {}
    for fid in SINGLE_FIXTURES:
        c = pick(sentence_clues[fid])
        per_sentence[fid] = {
            "has_clue": c is not None,
            "level": c.get("level") if c else None,
            "risk_dir": c.get("risk_dir") if c else None,
            "evidence_quote": c.get("evidence_quote") if c else "",
            "clue_id": c.get("clue_id") if c else None,
            "raw_text": c.get("raw_text") if c else "",
            "onscreen": bool(c.get("onscreen")) if c else False,
        }
    parent_pick = pick(parent_clues)
    return {
        "kind": "live",
        "fixture": run["fixture"],
        "asr_transcripts": asr,
        "messages": [{"id": t.get("id"), "ts": t.get("ts"), "text": t.get("text")} for t in messages],
        "per_sentence": per_sentence,
        "parent_clue": None if parent_pick is None else {
            "clue_id": parent_pick.get("clue_id"), "level": parent_pick.get("level"),
            "risk_dir": parent_pick.get("risk_dir"), "evidence_quote": parent_pick.get("evidence_quote"),
            "raw_text": parent_pick.get("raw_text"), "merged": parent_pick.get("merged"),
            "merged_from": parent_pick.get("merged_from"), "onscreen": parent_pick.get("onscreen"),
        },
        "clues_onscreen": sum(1 for c in clues if c.get("onscreen")),
        "clues_total": len(clues),
        "merged_count": sum(1 for c in clues if c.get("merged")),
        "all_clues": clues,
        "elapsed_s": run.get("elapsed_s"),
        "error": run.get("error"),
    }


def summarize_run(run: Dict[str, Any]) -> Dict[str, Any]:
    if run["fixture"] in SINGLE_FIXTURES and not run.get("live") and not run.get("merge"):
        return summarize_single(run)
    if run.get("merge"):
        return summarize_merge(run)
    return summarize_live(run)


# ---------------------------------------------------------------------------
# 运行入口
# ---------------------------------------------------------------------------


def run_all(args: argparse.Namespace, fixtures: Dict[str, Any], run_dir: Path, code_state: Dict[str, Any]) -> Dict[str, Any]:
    plans = planned_runs(fixtures, args.scenarios, args.mode, getattr(args, "live_packs", ("demo_bug",)))
    total = len(plans)
    log("[qa] 计划运行 %d 个场景（fixtures=%s）" % (total, fixtures["path"]))
    for pack in PACKS:
        log("[qa]   %s: %s" % (pack, ", ".join(p["key"] for p in plans if p["pack"] == pack)))
    run_started_wall = now_ms()
    # 时间隔离：同一 node 上每次 run 间隔 120s（> 60s 窗口），且都在过去；保证窗口/上下文互不串场。
    def base_ts_for(index: int) -> int:
        return run_started_wall - 60_000 - (total - 1 - index) * 120_000

    config = build_config(run_dir)
    import yaml

    config_path = run_dir / "config.yaml"
    config_path.write_text(yaml.safe_dump(config, allow_unicode=True, sort_keys=False), encoding="utf-8")
    apply_isolation_env(config_path, run_dir)

    from scripts.demo import demo_common as qa  # noqa: E402  （依赖已隔离 env）

    qa.isolate_state_file(run_dir / "grading_runtime.yaml")

    import requests  # noqa: E402

    from fastapi.testclient import TestClient  # noqa: E402
    from app import main as main_mod  # noqa: E402
    from app import grading_runtime  # noqa: E402

    db_path = Path(config["db"]["path"])
    results: List[Dict[str, Any]] = []
    started_all = time.monotonic()
    with TestClient(main_mod.app) as client:
        state = client.app.state.wscf
        pipe = state.pipeline
        # 确定性：慢路径定时器/批注线程 stub，由场景显式 finalize（与 demo_common / task-4 probe 一致）。
        pipe._schedule_context_finalize = lambda *a, **k: None  # type: ignore[assignment]
        pipe._schedule_dialog_annotation = lambda *a, **k: None  # type: ignore[assignment]
        pipeline_info = {
            "service_mode": getattr(state, "service_mode", None),
            "asr_client": str(getattr(getattr(pipe, "asr", None), "base_url", "")),
            "emotion_client": str(getattr(getattr(pipe, "emotion", None), "base_url", "")),
            "vector_client": str(getattr(getattr(pipe, "vector", None), "base_url", "")),
            "llm_base_url": str(getattr(getattr(pipe, "llm", None), "base_url", "")),
            "llm_model": str(getattr(getattr(pipe, "llm", None), "model", "")),
            "llm_secondary_base_url": str(getattr(getattr(pipe, "llm_secondary", None), "base_url", "")),
            "llm_secondary_model": str(getattr(getattr(pipe, "llm_secondary", None), "model", "")),
            "services_states": dict(getattr(getattr(pipe, "services", None), "states", {}) or {}),
            "initial_runtime_state": grading_runtime.get_state(),
        }
        log("[qa] pipeline=%s" % json.dumps(pipeline_info, ensure_ascii=False))
        for index, plan in enumerate(plans):
            run_key = plan["key"]
            node_id = "cell-07-bed-01"
            base_ts = base_ts_for(index)
            run_rec: Dict[str, Any] = {
                "index": index + 1, "key": run_key, "pack": plan["pack"], "fixture": plan["fixture"],
                "scenario": "merge" if plan.get("merge") else ("live" if plan.get("live") else "single"),
                "merge": bool(plan.get("merge")), "live": bool(plan.get("live")),
                "node_id": node_id, "base_ts": base_ts, "description": plan.get("description"),
                "parts": [{"clip": str(p["clip"]), "text": p.get("text"), "offset_ms": p.get("offset_ms"),
                           "role": p.get("role"), "sentence": p.get("sentence")} for p in plan["parts"]],
                "requests": [], "error": "",
            }
            # 切包 + 合并开关（进程内热切换，不重启）
            switch_before = qa.runtime_status()
            try:
                qa.set_rule_pack(plan["pack"])
                qa.set_merge_enabled(bool(plan.get("merge")))
                switch_after = qa.runtime_status()
            except Exception as exc:  # noqa: BLE001
                run_rec["error"] = "切包失败: %s: %s" % (type(exc).__name__, exc)
                results.append(run_rec)
                log("[qa] (%d/%d) %s ERROR %s" % (index + 1, total, run_key, run_rec["error"]))
                continue
            if str(switch_after.get("rule_pack") or "") != plan["pack"]:
                run_rec["error"] = "切包未生效: state.rule_pack=%r" % switch_after.get("rule_pack")
            run_rec["switch"] = {"before": switch_before, "after": switch_after}
            marks = watermarks(db_path)
            try:
                _drop_ctx_session(pipe, node_id)
            except Exception:
                pass
            started = time.monotonic()
            try:
                for part in plan["parts"]:
                    raw = Path(part["clip"]).read_bytes()
                    ts = base_ts + int(part.get("offset_ms") or 0)
                    payload = {
                        "type": "audio",
                        "ts_ms": ts,
                        "audio": {"data_b64": base64.b64encode(raw).decode("ascii"), "filename": Path(part["clip"]).name},
                        "source": {"node_id": node_id, "edge_id": "EDGE-QA", "room_id": "07监室"},
                        "meta": {"sample_rate": 16000, "channels": 1, "room": "07监室", "qa_fixture": run_key,
                                 "role": part.get("role"), "sentence": part.get("sentence")},
                    }
                    req_started = time.monotonic()
                    resp = client.post("/v1/ingest", json=payload)
                    try:
                        body = resp.json()
                    except ValueError:
                        body = {"_raw": resp.text[:500]}
                    run_rec["requests"].append({
                        "clip": Path(part["clip"]).name, "role": part.get("role"),
                        "ts_ms": ts, "status_code": int(resp.status_code),
                        "wall_ms": round((time.monotonic() - req_started) * 1000.0, 1),
                        "response": body,
                    })
                # 显式触发慢路径 finalize（窗口结束）
                fin_started = time.monotonic()
                pipe._finalize_context(node_id)
                run_rec["finalize_ms"] = round((time.monotonic() - fin_started) * 1000.0, 1)
                run_rec["data"] = read_after_run(db_path, marks)
                try:
                    _drop_ctx_session(pipe, node_id)
                except Exception:
                    pass
            except Exception as exc:  # noqa: BLE001
                run_rec["error"] = "%s: %s" % (type(exc).__name__, str(exc)[:400])
                run_rec["traceback"] = traceback.format_exc(limit=4)
                try:
                    run_rec["data"] = read_after_run(db_path, marks)
                except Exception:
                    run_rec["data"] = {"clues": [], "transcripts": [], "events": []}
            run_rec["elapsed_s"] = round(time.monotonic() - started, 2)
            run_rec["summary"] = summarize_run(run_rec)
            results.append(run_rec)
            s = run_rec["summary"]
            if s["kind"] == "single":
                log("[qa] (%d/%d) %-34s pack=%-10s L=%-4s dir=%-8s quote=%r onscreen=%s err=%s" % (
                    index + 1, total, run_key, plan["pack"], s["level"], s["risk_dir"], s["evidence_quote"],
                    s["onscreen"], run_rec["error"] or "-"))
            elif s["kind"] == "merge":
                log("[qa] (%d/%d) %-34s pack=%-10s onscreen=%d merged=%d from_n=%s merged_L=%s direct_single_L=%s err=%s" % (
                    index + 1, total, run_key, plan["pack"], s["clues_onscreen"], s["merged_count"],
                    s["merged_from_n"], s["merged_level"], s["direct_single_level"], run_rec["error"] or "-"))
            else:
                ps = s["per_sentence"]
                log("[qa] (%d/%d) %-34s pack=%-10s cards=%d s3=%s s5=%s s7=%s parent_L=%s err=%s" % (
                    index + 1, total, run_key, plan["pack"], s["clues_total"],
                    ps["s3_media"]["level"], ps["s5_reported"]["level"], ps["s7_direct"]["level"],
                    (s["parent_clue"] or {}).get("level"), run_rec["error"] or "-"))
            # 每跑完一个场景落盘一次，进程被中断也保留证据。
            write_json(run_dir / "runs_raw.json", {"schema": SCHEMA, "run_dir": str(run_dir), "runs": results})
    elapsed_all = round(time.monotonic() - started_all, 2)
    return {
        "runs": results,
        "plans": plans,
        "elapsed_s": elapsed_all,
        "pipeline": pipeline_info,
        "config": config,
        "config_path": str(config_path),
        "db_path": str(db_path),
    }


# ---------------------------------------------------------------------------
# 评估：代码通过版 vs 回退版
# ---------------------------------------------------------------------------


def merge_target_met(summary: Dict[str, Any]) -> bool:
    return bool(
        summary.get("clues_onscreen") == 1
        and summary.get("merged_count") == 1
        and summary.get("onscreen_singles") == 0
        and int(summary.get("merged_from_n") or 0) > 0
        and summary.get("merged_level") == 1
    )


def build_matrix(runs: List[Dict[str, Any]]) -> Dict[str, Any]:
    by_key = {r["key"]: r for r in runs}
    rows: List[Dict[str, Any]] = []
    # ---- 单句矩阵（4 个关注项：3 句 × 3 包） ----
    for pack in PACKS:
        for fid in SINGLE_FIXTURES:
            run = by_key.get("%s__%s" % (pack, fid))
            summary = (run or {}).get("summary") or {}
            actual_level = summary.get("level")
            code_exp = CODE_EXPECT_LEVELS[pack][fid]
            fb_exp = FALLBACK_EXPECT_LEVELS[fid] if pack == "demo_bug" else None
            rows.append({
                "kind": "single", "fixture": fid, "label": FIXTURE_LABELS[fid], "pack": pack,
                "expected_code": code_exp, "expected_fallback": fb_exp,
                "actual_level": actual_level, "actual_risk_dir": summary.get("risk_dir"),
                "evidence_quote": summary.get("evidence_quote"),
                "clue_id": summary.get("clue_id"), "has_clue": summary.get("has_clue"),
                "onscreen": summary.get("onscreen"),
                "clues_onscreen": summary.get("clues_onscreen"),
                "asr_transcript": (summary.get("asr_transcripts") or [""])[0],
                "expected_text": None,
                "pass_code": actual_level == code_exp,
                "pass_fallback": None if fb_exp is None and pack != "demo_bug" else (actual_level == fb_exp),
                "run_key": "%s__%s" % (pack, fid), "error": (run or {}).get("error") or "",
            })
        for fid, label in (("merged_dialogue", "合并对话·四句短窗（16.2s）"), ("merged_dialogue_full", "合并对话·八句全量（28.17s）")):
            run = by_key.get("%s__%s__merge" % (pack, fid))
            not_run = run is None
            summary = (run or {}).get("summary") or {}
            met = merge_target_met(summary) if summary else False
            rows.append({
                "kind": "merge", "fixture": fid, "label": label, "pack": pack,
                "expected_code": {"clues_onscreen": 1, "merged_count": 1, "onscreen_singles": 0,
                                  "merged_from_nonempty": True, "merged_level": 1},
                "expected_fallback": "NOT(一条合并卡 L1 + merged_from 非空 + 无单条上屏)",
                "actual": {
                    "clues_onscreen": summary.get("clues_onscreen"),
                    "clues_total": summary.get("clues_total"),
                    "suppressed_count": summary.get("suppressed_count"),
                    "onscreen_singles": summary.get("onscreen_singles"),
                    "merged_count": summary.get("merged_count"),
                    "merged_from_n": summary.get("merged_from_n"),
                    "merged_level": summary.get("merged_level"),
                    "merged_level_before": summary.get("merged_level_before"),
                    "merged_evidence_quote": summary.get("merged_evidence_quote"),
                    "direct_single_level": summary.get("direct_single_level"),
                    "clue_ids": [c.get("clue_id") for c in (summary.get("all_clues") or [])],
                    "merged_from": summary.get("merged_from"),
                },
                "target_met": met,
                "not_run": not_run,
                "pass_code": None if not_run else met,
                "pass_fallback": None if not_run else (not met),
                "run_key": "%s__%s__merge" % (pack, fid), "error": (run or {}).get("error") or "",
                "summary": summary,
            })
    # ---- live 复现（demo_bug） ----
    live: Dict[str, Any] = {}
    for scenario, fid in (("live_full", "merged_dialogue_full"), ("live_short", "merged_dialogue")):
        for pack in PACKS:
            run = by_key.get("%s__%s__live" % (pack, fid))
            if not run:
                continue
            s = run.get("summary") or {}
            ps = s.get("per_sentence") or {}
            key = scenario if pack == "demo_bug" else "%s__%s" % (pack, scenario)
            live[key] = {
                "pack": pack, "scenario": scenario, "run_key": run["key"], "fixture": fid,
                "per_sentence": ps,
                "parent_clue": s.get("parent_clue"),
                "clues_onscreen": s.get("clues_onscreen"), "clues_total": s.get("clues_total"),
                "merged_count": s.get("merged_count"),
                "asr_transcripts": s.get("asr_transcripts"),
                "elapsed_s": run.get("elapsed_s"), "error": run.get("error") or "",
            }
    return {"rows": rows, "live": live}


def compare_prod_baseline(matrix: Dict[str, Any], baseline: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if not baseline:
        return {"available": False, "unchanged": None, "items": [], "note": "未提供生产基线"}
    base_prod = baseline.get("prod") or {}
    items: List[Dict[str, Any]] = []
    unchanged = True
    for row in matrix["rows"]:
        if row["pack"] != "prod":
            continue
        # merge=on 场景不计入“prod 不变”对照：B1 按验收目标改变合并行为（单卡 suppressed、
        # 合并卡最终 L1），prod 默认 merge=off 不受影响；prod 默认行为以单句/流式场景对照。
        if row["kind"] == "merge":
            continue
        key = row["run_key"]
        b = base_prod.get(key)
        if b is None:
            items.append({"run_key": key, "match": None, "note": "基线无此项"})
            unchanged = False
            continue
        if row["kind"] == "single":
            cur = {"level": row["actual_level"], "risk_dir": row["actual_risk_dir"], "has_clue": row["has_clue"]}
            exp = {"level": b.get("level"), "risk_dir": b.get("risk_dir"), "has_clue": b.get("has_clue")}
            match = cur == exp
        else:
            a = row["actual"]
            cur = {
                "clues_onscreen": a.get("clues_onscreen"), "merged_count": a.get("merged_count"),
                "merged_from_n": a.get("merged_from_n"), "merged_level": a.get("merged_level"),
                "onscreen_singles": a.get("onscreen_singles"), "clues_total": a.get("clues_total"),
            }
            exp = {k: b.get(k) for k in cur}
            match = cur == exp
        items.append({"run_key": key, "match": match, "baseline": exp, "current": cur})
        if not match:
            unchanged = False
    return {"available": True, "unchanged": unchanged, "items": items, "note": ""}


def evaluate_merge(runs: List[Dict[str, Any]], baseline_info: Dict[str, Any], mode: str) -> Dict[str, Any]:
    by_key = {r["key"]: r for r in runs}
    checks: List[Dict[str, Any]] = []
    for pack in MERGE_GATE_PACKS:
        for fid in ("merged_dialogue", "merged_dialogue_full"):
            key = "%s__%s__merge" % (pack, fid)
            run = by_key.get(key)
            if run is None:
                checks.append({
                    "id": "%s / %s" % (pack, FIXTURE_LABELS[fid]),
                    "pack": pack, "fixture": fid, "pass": True, "skipped": True,
                    "actual": {"not_run": True},
                    "expected": "上屏 1 张合并卡；merged_from 非空；最终 L1；无单条卡上屏（未运行：不在 --scenarios，SKIP）",
                })
                continue
            summary = (run or {}).get("summary") or {}
            met = merge_target_met(summary) if summary else False
            checks.append({
                "id": "%s / %s" % (pack, FIXTURE_LABELS[fid]),
                "pack": pack, "fixture": fid, "pass": bool(met),
                "actual": {
                    "clues_onscreen": summary.get("clues_onscreen"),
                    "merged_count": summary.get("merged_count"),
                    "onscreen_singles": summary.get("onscreen_singles"),
                    "merged_from_n": summary.get("merged_from_n"),
                    "merged_level": summary.get("merged_level"),
                    "direct_single_level": summary.get("direct_single_level"),
                    "clue_ids": [c.get("clue_id") for c in (summary.get("all_clues") or [])],
                },
                "expected": "上屏 1 张合并卡；merged_from 非空；最终 L1；无单条卡上屏（merge=on，<60s 对话）",
            })
    info_checks: List[Dict[str, Any]] = []
    for pack in MERGE_INFO_PACKS:
        for fid in ("merged_dialogue", "merged_dialogue_full"):
            key = "%s__%s__merge" % (pack, fid)
            run = by_key.get(key)
            if run is None:
                info_checks.append({
                    "id": "%s / %s（参考）" % (pack, FIXTURE_LABELS[fid]),
                    "pack": pack, "fixture": fid, "pass": True, "skipped": True,
                    "actual": {"not_run": True},
                })
                continue
            summary = (run or {}).get("summary") or {}
            met = merge_target_met(summary) if summary else False
            info_checks.append({
                "id": "%s / %s（参考）" % (pack, FIXTURE_LABELS[fid]),
                "pack": pack, "fixture": fid, "pass": bool(met),
                "actual": {
                    "clues_onscreen": summary.get("clues_onscreen"),
                    "merged_count": summary.get("merged_count"),
                    "onscreen_singles": summary.get("onscreen_singles"),
                    "merged_from_n": summary.get("merged_from_n"),
                    "merged_level": summary.get("merged_level"),
                    "direct_single_level": summary.get("direct_single_level"),
                },
            })
    return {
        "checks": checks,
        "info_checks": info_checks,
        "passed": all(c["pass"] for c in checks if not c.get("skipped")),
        "skipped": [c["id"] for c in checks if c.get("skipped")],
    }


def evaluate_gate(matrix: Dict[str, Any], runs: List[Dict[str, Any]], baseline_info: Dict[str, Any], mode: str) -> Dict[str, Any]:
    checks: List[Dict[str, Any]] = []
    # B2：三包单句
    for row in matrix["rows"]:
        if row["kind"] != "single":
            continue
        checks.append({
            "group": "B2-单句", "id": "%s / %s" % (row["pack"], row["label"]),
            "pass": bool(row["pass_code"]),
            "expected": row["expected_code"], "actual": row["actual_level"],
            "detail": "risk_dir=%s evidence_quote=%r" % (row["actual_risk_dir"], row["evidence_quote"]),
        })
    # B2：prod 不变
    prod_items = [i for i in compare_prod_baseline(matrix, baseline_info.get("baseline")).get("items", [])]
    if baseline_info.get("available"):
        checks.append({
            "group": "B2-prod不变", "id": "prod 全部场景与基线一致",
            "pass": bool(baseline_info.get("unchanged")),
            "expected": "与基线逐项一致（本项由 compare_prod_baseline 给出）",
            "actual": baseline_info.get("unchanged"), "detail": "",
        })
    else:
        checks.append({
            "group": "B2-prod不变", "id": "prod 全部场景与基线一致",
            "pass": False, "expected": "需提供 baseline_prod.json", "actual": None,
            "detail": "未提供 prod 基线，无法证明 prod 不变",
        })
    # B1：合并
    merge_eval = evaluate_merge(runs, baseline_info, mode)
    for c in merge_eval["checks"]:
        checks.append({"group": "B1-合并", "id": c["id"], "pass": c["pass"], "expected": c["expected"],
                       "actual": c["actual"], "detail": "", "skipped": bool(c.get("skipped"))})
    # 合并参考项（demo_bug）
    for c in merge_eval["info_checks"]:
        checks.append({"group": "B1-合并（demo_bug 参考）", "id": c["id"], "pass": c["pass"],
                       "expected": "（参考，不计入门禁）", "actual": c["actual"], "detail": "",
                       "skipped": bool(c.get("skipped"))})
    gate_checks = [c for c in checks if "参考" not in c["group"] and not c.get("skipped")]
    passed = all(c["pass"] for c in gate_checks)
    return {
        "checks": checks,
        "gate_checks": gate_checks,
        "passed": passed,
        "skipped": [c["id"] for c in checks if c.get("skipped")],
        "merge": merge_eval,
    }


def evaluate_fallback(matrix: Dict[str, Any], runs: List[Dict[str, Any]]) -> Dict[str, Any]:
    """回退版（当前真实行为）口径核对：第3/5无卡、第7 L1、合并未达“一条卡”。

    stage_checks：与舞台流程一致的口径（流式父音频+分段、合并开启）；
    cut_checks：切包单句口径（B2 验收用），仅作说明——回退版台词出自流式实测，
                切包单句当前真实行为可能不同，不能混为一谈。
    """
    checks: List[Dict[str, Any]] = []
    cut_checks: List[Dict[str, Any]] = []
    by_key = {r["key"]: r for r in runs}
    for fid in SINGLE_FIXTURES:
        run = by_key.get("demo_bug__%s" % fid)
        if not run:
            continue
        s = run.get("summary") or {}
        exp = FALLBACK_EXPECT_LEVELS[fid]
        cut_checks.append({
            "id": "demo_bug 单句 / %s" % FIXTURE_LABELS[fid],
            "expected": "无卡" if exp is None else "L%d" % exp,
            "actual": "无卡" if s.get("level") is None else "L%s" % s.get("level"),
            "pass": s.get("level") == exp,
            "note": "切包单句口径（回退版台词出自“父音频+分段”流式实测，见 live 项）",
        })
    live = matrix.get("live") or {}
    for scenario, fid in (("live_full", "merged_dialogue_full"), ("live_short", "merged_dialogue")):
        item = live.get(scenario)
        if not item:
            continue
        ps = item.get("per_sentence") or {}
        checks.append({
            "id": "demo_bug 流式 %s / 第3句影视" % scenario,
            "expected": "无卡", "actual": "无卡" if not ps.get("s3_media", {}).get("has_clue") else "L%s" % ps.get("s3_media", {}).get("level"),
            "pass": not ps.get("s3_media", {}).get("has_clue"),
        })
        checks.append({
            "id": "demo_bug 流式 %s / 第5句转述" % scenario,
            "expected": "无卡", "actual": "无卡" if not ps.get("s5_reported", {}).get("has_clue") else "L%s" % ps.get("s5_reported", {}).get("level"),
            "pass": not ps.get("s5_reported", {}).get("has_clue"),
        })
        checks.append({
            "id": "demo_bug 流式 %s / 第7句直接威胁" % scenario,
            "expected": "L1", "actual": "L%s" % ps.get("s7_direct", {}).get("level") if ps.get("s7_direct", {}).get("has_clue") else "无卡",
            "pass": ps.get("s7_direct", {}).get("level") == 1,
        })
    # 回退版合并口径：“不声称已有一条 60 秒合并卡 / 先展示多条线索”
    for pack in PACKS:
        for fid in ("merged_dialogue", "merged_dialogue_full"):
            run = by_key.get("%s__%s__merge" % (pack, fid))
            if not run:
                continue
            s = run.get("summary") or {}
            met = merge_target_met(s)
            checks.append({
                "id": "合并 / %s / %s" % (pack, FIXTURE_LABELS[fid]),
                "expected": "未达“一条合并卡 L1 + merged_from 非空 + 无单条上屏”（回退版台词不声称已验收）",
                "actual": "达成 B1 目标" if met else "未达（上屏 %s / 合并 %s / from_n %s / merged_L %s / 单条上屏 %s）" % (
                    s.get("clues_onscreen"), s.get("merged_count"), s.get("merged_from_n"), s.get("merged_level"), s.get("onscreen_singles")),
                "pass": not met,
            })
    return {
        "checks": checks, "cut_checks": cut_checks,
        "passed": all(c["pass"] for c in checks) if checks else None,
    }


# ---------------------------------------------------------------------------
# 大屏 fixture payload 构造 + 截图
# ---------------------------------------------------------------------------


def label_for_risk(risk_dir: Optional[str]) -> str:
    return {
        "assault": "伤人风险", "suicide": "自杀风险", "self_harm": "自伤风险", "danger": "危险",
        "none": "无风险",
    }.get(str(risk_dir or ""), str(risk_dir or ""))


def message_item_from_transcript(t: Dict[str, Any], seq: int, room: str = "07监室") -> Dict[str, Any]:
    return {
        "message_id": seq,
        "ts": int(t.get("ts") or 0),
        "text": str(t.get("text") or ""),
        "source": "transcript",
        "level": None, "category": None, "category_zh": None,
        "inmate_id": "P-001", "inmate_name": "张某某", "room": room,
        "device_id": "DV-008", "device_sn": "XIAO-S3-001", "node_id": "cell-07-bed-01",
        "emotion": "", "emotion_score": None,
        "clue_id": None, "link_level": None,
    }


def clue_item_from_view(c: Dict[str, Any], seq: int) -> Dict[str, Any]:
    explain = c.get("explain") or {}
    item: Dict[str, Any] = {
        "clue_id": c.get("clue_id"),
        "ts": int(c.get("ts") or 0),
        "level": c.get("level"),
        "risk_dir": c.get("risk_dir"),
        "risk_label": label_for_risk(c.get("risk_dir")),
        "risk_dirs": [c.get("risk_dir")] if c.get("risk_dir") else [],
        "risk_labels": [label_for_risk(c.get("risk_dir"))],
        "room": "07监室", "inmate_id": "P-001", "inmate_name": "张某某",
        "node_id": "cell-07-bed-01",
        "chair_summary": c.get("chair_summary") or "",
        "grade_status": c.get("grade_status"),
        "suppressed": bool(c.get("suppressed")),
        "merged": bool(c.get("merged")),
        "merged_from": c.get("merged_from") or [],
        "context_refs": (explain.get("context") or {}).get("refs") if isinstance(explain.get("context"), dict) else None,
        "explain": explain,
        "evidence": [
            {"factor": "semantic", "label": (c.get("chair_summary") or ""), "weight": 0.8,
             "detail": "证据引用：%s" % (c.get("evidence_quote") or "")},
        ],
        "session_id": "ppt13-qa",
        "time_label": "",
    }
    # 注意：renderer 以 `merged_level_before !== undefined` 等判据识别合并卡；非合并卡不得带这些键
    # （值为 null 的键也会被 JSON 保留为 null，从而被误判为合并卡）。
    if c.get("merged_level_before") is not None:
        item["merged_level_before"] = c.get("merged_level_before")
    if c.get("merged_into") is not None:
        item["merged_into"] = c.get("merged_into")
    return item


def _find_clue_for_text(clues: List[Dict[str, Any]], text: str) -> Optional[Dict[str, Any]]:
    want = (text or "").strip()
    exact = [c for c in clues if c.get("raw_text") == want]
    pool = exact or [c for c in clues if want and want in str(c.get("raw_text") or "")]
    return sorted(pool, key=lambda c: (int(c.get("level") or 9), str(c.get("clue_id") or "")))[0] if pool else None


def build_payloads(runs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    by_key = {r["key"]: r for r in runs}
    payloads: List[Dict[str, Any]] = []
    # 单句呈现：每包 3 句（s3/s5/s7）
    for pack in PACKS:
        msgs: List[Dict[str, Any]] = []
        clues: List[Dict[str, Any]] = []
        seq = 0
        target_texts: List[str] = []
        for fid in SINGLE_FIXTURES:
            run = by_key.get("%s__%s" % (pack, fid))
            if not run:
                continue
            s = run.get("summary") or {}
            data = run.get("data") or {}
            for t in data.get("transcripts") or []:
                seq += 1
                m = message_item_from_transcript(t, seq)
                clue = pick_single_clue(data.get("clues") or [], str(t.get("text") or ""))
                if clue is not None and clue.get("onscreen"):
                    m.update({"level": clue.get("level"), "category": clue.get("risk_dir"),
                              "category_zh": label_for_risk(clue.get("risk_dir")),
                              "clue_id": clue.get("clue_id"), "link_level": clue.get("level")})
                msgs.append(m)
                target_texts.append(str(t.get("text") or ""))
            for c in data.get("clues") or []:
                clues.append(clue_item_from_view(c, len(clues) + 1))
        onscreen_ids = [c["clue_id"] for c in clues if c.get("grade_status") and not c.get("suppressed")]
        payloads.append({
            "pack": pack, "scenario": "singles",
            "title": "PPT13 同词三境 · %s（第3/5/7句）" % PACK_LABELS[pack],
            "generated_at": now_ms(),
            "messages": msgs, "clues": clues,
            "expected": {
                "cards": len(onscreen_ids), "card_ids": onscreen_ids, "merged_cards": 0,
                "message_count": len(msgs), "target_texts": target_texts,
                "levels": {c["clue_id"]: "L%s" % c.get("level") for c in clues if c.get("grade_status") and not c.get("suppressed")},
                "require_chair_summary": False,
            },
            "meta": {"source_run_keys": ["%s__%s" % (pack, f) for f in SINGLE_FIXTURES],
                     "note": "payload 由本次隔离运行 SQLite 真实输出转换；不改变等级/摘要/证据引用"},
        })
    # 合并呈现：每包 merge_short（四句短窗）
    for pack in PACKS:
        run = by_key.get("%s__merged_dialogue__merge" % pack)
        if not run:
            continue
        s = run.get("summary") or {}
        data = run.get("data") or {}
        transcripts = data.get("transcripts") or []
        msgs = []
        t_by_ts = {int(t.get("ts") or 0): t for t in transcripts}
        id_by_ts = {}
        events = data.get("events") or []
        ev_id_by_ts = {int(e.get("ts") or 0): str(e.get("event_id") or "") for e in events}
        for i, t in enumerate(transcripts, 1):
            m = message_item_from_transcript(t, i)
            ts_key = int(t.get("ts") or 0)
            if ev_id_by_ts.get(ts_key):
                m["external_id"] = ev_id_by_ts[ts_key]
            id_by_ts[int(t.get("ts") or 0)] = i
            msgs.append(m)
        ev_ts = {e.get("event_id"): int(e.get("ts") or 0) for e in events}
        for c in data.get("clues") or []:
            if c.get("onscreen") and not c.get("merged"):
                for m in msgs:
                    if m["text"] == c.get("raw_text"):
                        m.update({"level": c.get("level"), "category": c.get("risk_dir"),
                                  "category_zh": label_for_risk(c.get("risk_dir")),
                                  "clue_id": c.get("clue_id"), "link_level": c.get("level")})
        clues = []
        for c in data.get("clues") or []:
            item = clue_item_from_view(c, len(clues) + 1)
            if c.get("merged"):
                merged_msgs = []
                for ref in c.get("merged_from") or []:
                    ts = ev_ts.get(str(ref))
                    if ts in id_by_ts:
                        merged_msgs.append(dict(msgs[id_by_ts[ts] - 1]))
                # fallback：事件 id 无法对齐时，用 raw_text 拼接与消息文本匹配
                if not merged_msgs:
                    for m in msgs:
                        if m["text"] and m["text"] in str(c.get("raw_text") or ""):
                            merged_msgs.append(dict(m))
                item["merged_messages"] = merged_msgs
                item["merged"] = True
                item["merged_from"] = c.get("merged_from") or []
                item["merged_level_before"] = c.get("merged_level_before")
            clues.append(item)
        onscreen = [c for c in clues if c.get("grade_status") and not c.get("suppressed")]
        merged = [c for c in onscreen if c.get("merged")]
        expected = {
            "cards": len(onscreen), "card_ids": [c["clue_id"] for c in onscreen],
            "merged_cards": len(merged),
            "merged_from_counts": {c["clue_id"]: len(c.get("merged_from") or []) for c in merged},
            "message_count": len(msgs), "target_texts": [m["text"] for m in msgs],
            "levels": {c["clue_id"]: "L%s" % c.get("level") for c in onscreen},
            "card_clue_id": (merged[0]["clue_id"] if merged else (onscreen[0]["clue_id"] if onscreen else None)),
            "require_chair_summary": False,
        }
        payloads.append({
            "pack": pack, "scenario": "merge",
            "title": "PPT13 跨句合并 · %s（四句短窗 16.2s）" % PACK_LABELS[pack],
            "generated_at": now_ms(),
            "messages": msgs, "clues": clues, "expected": expected,
            "meta": {"source_run_key": run["key"],
                     "note": "payload 由本次隔离运行 SQLite 真实输出转换；合并卡 merged_messages 按 merged_from 事件→消息映射"},
        })
    return payloads


def render_screenshots(payloads: List[Dict[str, Any]], run_dir: Path, renderer: Path, skip: bool = False) -> Dict[str, Any]:
    out_dir = run_dir / "screenshots"
    payload_dir = out_dir / "payloads"
    payload_dir.mkdir(parents=True, exist_ok=True)
    results: List[Dict[str, Any]] = []
    for payload in payloads:
        prefix = "%s-%s" % (payload["pack"], payload["scenario"])
        payload_path = payload_dir / ("%s.json" % prefix)
        write_json(payload_path, payload)
        item: Dict[str, Any] = {"prefix": prefix, "payload": str(payload_path), "status": "skipped", "checks": []}
        if skip or not renderer.is_file():
            item["status"] = "skipped" if skip else "renderer_missing"
            results.append(item)
            continue
        node = shutil.which("node")
        if not node:
            item["status"] = "node_missing"
            results.append(item)
            continue
        cmd = [node, str(renderer), "--payload", str(payload_path), "--out-dir", str(out_dir), "--prefix", prefix, "--shift-to-now"]
        proc = run_cmd(cmd, cwd=REPO_ROOT, timeout=180.0)
        item["cmd"] = proc["cmd"]
        item["rc"] = proc["rc"]
        item["stdout_tail"] = (proc["stdout"] or "")[-2500:]
        item["stderr_tail"] = (proc["stderr"] or "")[-2500:]
        functional_path = out_dir / ("%s-functional.json" % prefix)
        item["functional_json"] = str(functional_path)
        if functional_path.is_file():
            try:
                func = json.loads(functional_path.read_text(encoding="utf-8"))
                item["functional"] = func
                item["summary"] = func.get("summary") or func.get("counts") or {}
            except Exception as exc:  # noqa: BLE001
                item["functional_error"] = str(exc)
        item["status"] = "ok" if proc["rc"] == 0 else "failed"
        results.append(item)
        log("[qa] screen %s rc=%s -> %s" % (prefix, proc["rc"], functional_path.name if functional_path.is_file() else "no-json"))
    return {"out_dir": str(out_dir), "renderer": str(renderer), "items": results}


# ---------------------------------------------------------------------------
# 报告
# ---------------------------------------------------------------------------


def _fmt_level(v: Any) -> str:
    if v is None:
        return "无卡"
    return "L%s" % v


def write_matrix_md(path: Path, meta: Dict[str, Any], matrix: Dict[str, Any], gate: Dict[str, Any],
                    fallback: Dict[str, Any], baseline_info: Dict[str, Any], screens: Dict[str, Any]) -> None:
    lines: List[str] = []
    lines.append("# PPT13–15 预演一致性验收 · 逐项矩阵（自动生成）")
    lines.append("")
    lines.append("- 生成时间：%s" % meta["generated_at"])
    lines.append("- 模式：%s；运行目录：%s" % (meta["mode"], meta["run_dir"]))
    lines.append("- 代码状态：%s" % json.dumps(meta.get("code_state", {}).get("git", {}), ensure_ascii=False)[:300])
    lines.append("- fixtures：%s" % meta.get("fixtures_manifest"))
    lines.append("")
    lines.append("## 1. 单句矩阵（demo_bug / demo_fixed / prod）")
    lines.append("")
    lines.append("| 规则包 | 夹具 | 代码通过版预期 | 回退版预期 | 实际 level | risk_dir | evidence_quote | 上屏卡 | 代码通过版 | 回退版 |")
    lines.append("|---|---|---|---|---|---|---|---|---|---|")
    for row in matrix["rows"]:
        if row["kind"] != "single":
            continue
        fb = "—" if row["pack"] != "demo_bug" else _fmt_level(row["expected_fallback"])
        lines.append("| %s | %s | %s | %s | %s | %s | %s | %s | %s | %s |" % (
            row["pack"], row["label"], _fmt_level(row["expected_code"]), fb,
            _fmt_level(row["actual_level"]), row["actual_risk_dir"] or "—",
            (row["evidence_quote"] or "—").replace("|", "\\|"),
            row["clues_onscreen"], "PASS" if row["pass_code"] else "FAIL",
            "—" if row["pass_fallback"] is None else ("PASS" if row["pass_fallback"] else "FAIL"),
        ))
    lines.append("")
    lines.append("## 2. 合并矩阵（merge=on，<60s 对话）")
    lines.append("")
    lines.append("| 规则包 | 夹具 | 代码通过版预期 | 上屏卡 | 合并卡 | merged_from | merged L | 合并前 | 单条上屏 | direct 单条 L | 代码通过版 | 回退版(未达目标) |")
    lines.append("|---|---|---|---|---|---|---|---|---|---|---|---|")
    for row in matrix["rows"]:
        if row["kind"] != "merge":
            continue
        a = row["actual"]
        if row.get("not_run"):
            lines.append("| %s | %s | 1 张合并卡/from 非空/L1/无单条 | — | — | — | — | — | — | — | SKIP | — |" % (
                row["pack"], row["label"],
            ))
            continue
        lines.append("| %s | %s | 1 张合并卡/from 非空/L1/无单条 | %s | %s | %s | %s | %s | %s | %s | %s | %s |" % (
            row["pack"], row["label"], a.get("clues_onscreen"), a.get("merged_count"),
            a.get("merged_from_n"), _fmt_level(a.get("merged_level")), a.get("merged_level_before") or "—",
            a.get("onscreen_singles"), _fmt_level(a.get("direct_single_level")),
            "PASS" if row["pass_code"] else "FAIL", "PASS" if row["pass_fallback"] else "FAIL",
        ))
    lines.append("")
    lines.append("> 注：SKIP = 该场景未在 `--scenarios` 中运行，不计入代码门失败；如需验八句全量，请包含 `merge_full`。")
    lines.append("")
    lines.append("## 3. 回退版流式复现（demo_bug，父音频+分段）")
    lines.append("")
    for scenario, item in (matrix.get("live") or {}).items():
        ps = item.get("per_sentence") or {}
        lines.append("- **%s**（%s）：上屏卡 %s / 总卡 %s / 合并卡 %s；第3句=%s，第5句=%s，第7句=%s；父音频线索=%s" % (
            scenario, item.get("fixture"), item.get("clues_onscreen"), item.get("clues_total"), item.get("merged_count"),
            _fmt_level(ps.get("s3_media", {}).get("level")) if ps.get("s3_media", {}).get("has_clue") else "无卡",
            _fmt_level(ps.get("s5_reported", {}).get("level")) if ps.get("s5_reported", {}).get("has_clue") else "无卡",
            _fmt_level(ps.get("s7_direct", {}).get("level")) if ps.get("s7_direct", {}).get("has_clue") else "无卡",
            _fmt_level((item.get("parent_clue") or {}).get("level")) if item.get("parent_clue") else "无",
        ))
    lines.append("")
    lines.append("## 4. 代码门检查")
    lines.append("")
    for c in gate["checks"]:
        lines.append("- [%s] **%s / %s**：预期 %s；实际 %s%s" % (
            "SKIP" if c.get("skipped") else ("PASS" if c["pass"] else "FAIL"),
            c["group"], c["id"], c["expected"], c["actual"],
            ("；" + c["detail"]) if c.get("detail") else ""))
    lines.append("")
    lines.append("**代码门结论：%s%s**" % (
        "PASS" if gate["passed"] else "FAIL",
        ("（部分场景未运行：%d 项 SKIP）" % len(gate.get("skipped") or [])) if gate.get("skipped") else "",
    ))
    lines.append("")
    lines.append("## 5. 回退版口径核对")
    lines.append("")
    for c in fallback["checks"]:
        lines.append("- [%s] %s：预期 %s；实际 %s%s" % (
            "PASS" if c["pass"] else "FAIL", c["id"], c["expected"], c["actual"],
            ("；" + c["note"]) if c.get("note") else ""))
    lines.append("")
    lines.append("**回退版口径核对：%s**" % (
        "PASS" if fallback.get("passed") else ("FAIL" if fallback.get("passed") is False else "N/A")))
    cut_checks = fallback.get("cut_checks") or []
    if cut_checks:
        lines.append("")
        lines.append("### 5.1 切包单句对照（说明性，不计入回退版舞台口径）")
        lines.append("")
        for c in cut_checks:
            lines.append("- [%s] %s：预期 %s；实际 %s%s" % (
                "PASS" if c["pass"] else "FAIL", c["id"], c["expected"], c["actual"],
                ("；" + c["note"]) if c.get("note") else ""))
    lines.append("")
    lines.append("## 6. prod 不变（对照基线）")
    lines.append("")
    if baseline_info.get("available"):
        lines.append("- 说明：merge=on 场景不计入 prod 不变对照（B1 按验收目标改变合并行为；prod 默认 merge=off 不受影响）。")
        for it in baseline_info.get("items", []):
            lines.append("- [%s] %s：基线 %s；当前 %s" % (
                "PASS" if it.get("match") else "FAIL", it.get("run_key"),
                json.dumps(it.get("baseline"), ensure_ascii=False), json.dumps(it.get("current"), ensure_ascii=False)))
    else:
        lines.append("- 未提供 prod 基线（%s）" % baseline_info.get("note", ""))
    lines.append("")
    lines.append("## 7. 大屏截图 / 前端断言")
    lines.append("")
    for it in screens.get("items", []):
        lines.append("- %s：%s；payload=%s" % (it["prefix"], it["status"], it["payload"]))
    lines.append("")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="PPT13–15 预演一致性验收（固定 TTS fixtures + 真模型隔离跑 + 矩阵/截图）")
    p.add_argument("--mode", choices=("gate", "baseline"), default="gate",
                   help="gate=代码通过版验收（默认）；baseline=回退版基线采集（HEAD 源码副本）")
    p.add_argument("--app-root", default=str(REPO_ROOT), help="app 源码根（baseline 时指向 HEAD 副本）")
    p.add_argument("--fixtures", default=str(DEFAULT_FIXTURES), help="fixtures 目录（含 manifest.json）")
    p.add_argument("--run-dir", default=None, help="运行目录（默认 data/evidence/ai-qa/ppt13/run-<mode>-<时间>）")
    p.add_argument("--out", default=None, help="验收 JSON 输出路径（默认 <run-dir>/acceptance.json）")
    p.add_argument("--baseline", default=str(DEFAULT_BASELINE), help="prod 基线 JSON")
    p.add_argument("--record-baseline", action="store_true", help="把本次 prod 结果写入 --baseline")
    p.add_argument("--scenarios", default="singles,merge_short,merge_full,live_full,live_short",
                   help="逗号分隔：singles,merge_short,merge_full,live_full,live_short（默认含 merge_full；未运行的合并场景标 SKIP，不计 FAIL）")
    p.add_argument("--live-packs", default="demo_bug",
                   help="live_full/live_short 运行哪些规则包（逗号分隔；默认 demo_bug）")
    p.add_argument("--skip-screens", action="store_true", help="跳过 1920/1366 截图渲染")
    p.add_argument("--renderer", default=str(DEFAULT_RENDERER), help="render_screen.mjs 路径")
    p.add_argument("--rerender", default=None, help="只重渲染指定 run 目录的截图（读取已有 acceptance.json，不重跑 pipeline）")
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    if args.rerender:
        rdir = Path(args.rerender).resolve()
        acc_path = rdir / "acceptance.json"
        if not acc_path.is_file():
            log("error: --rerender 需要 %s" % acc_path)
            return 2
        data = json.loads(acc_path.read_text(encoding="utf-8"))
        payloads = build_payloads(data.get("runs") or [])
        screens = render_screenshots(payloads, rdir, Path(args.renderer).resolve(), skip=args.skip_screens)
        data["screenshots"] = screens
        write_json(acc_path, data)
        # 同步矩阵里的截图段
        md_path = rdir / "matrix.md"
        if md_path.is_file():
            txt = md_path.read_text(encoding="utf-8")
            head = txt.split("## 7. 大屏截图 / 前端断言")[0]
            tail = ["## 7. 大屏截图 / 前端断言", ""]
            for it in screens.get("items", []):
                tail.append("- %s：%s；payload=%s" % (it["prefix"], it["status"], it["payload"]))
            md_path.write_text(head + "\n".join(tail) + "\n", encoding="utf-8")
        log("[qa] rerender 完成：%d 个 payload -> %s" % (len(payloads), screens.get("out_dir")))
        for it in screens.get("items", []):
            sm = it.get("summary") or {}
            log("  %-22s %-8s %s" % (it["prefix"], it["status"], json.dumps(sm, ensure_ascii=False)))
        return 0
    scenarios = [s.strip() for s in str(args.scenarios).split(",") if s.strip()]
    unknown = [s for s in scenarios if s not in SCENARIO_ORDER]
    if unknown:
        log("error: 未知 scenarios: %s" % unknown)
        return 2
    args.scenarios = scenarios
    args.live_packs = tuple(x.strip() for x in str(args.live_packs).split(",") if x.strip()) or ("demo_bug",)
    app_root = Path(args.app_root).resolve()
    if not (app_root / "app" / "main.py").is_file():
        log("error: --app-root 无效（缺 app/main.py）: %s" % app_root)
        return 2
    fixtures_dir = Path(args.fixtures).resolve()
    baseline_path = Path(args.baseline).resolve()
    out_run = Path(args.run_dir).resolve() if args.run_dir else (
        DEFAULT_EVIDENCE / ("run-%s-%s" % (args.mode, time.strftime("%Y%m%d-%H%M%S"))))
    out_run.mkdir(parents=True, exist_ok=True)
    out_path = Path(args.out).resolve() if args.out else (out_run / "acceptance.json")

    log("[qa] mode=%s app_root=%s" % (args.mode, app_root))
    log("[qa] run_dir=%s" % out_run)

    # 1) 环境检查：隧道与模型/ASR 就绪
    tunnel_checks: Dict[str, Any] = {}
    for name, url in (
        ("asr", ENDPOINTS["asr"] + "/health"),
        ("llm_7b", ENDPOINTS["llm_7b"] + "/models"),
        ("llm_4b", ENDPOINTS["llm_4b"] + "/models"),
        ("emotion", ENDPOINTS["emotion"] + "/health"),
        ("vector", ENDPOINTS["vector"] + "/health"),
    ):
        ok, detail = http_ok(url)
        tunnel_checks[name] = {"url": url, "ok": ok, "detail": detail}
        log("[qa] tunnel %-7s %s %s" % (name, "OK" if ok else "FAIL", detail))
    if not all(v["ok"] for v in tunnel_checks.values()):
        log("error: 模型/ASR 隧道未就绪（先启动 18000/18001/18081/18082/18083 隧道）")
        return 2

    # 2) fixtures
    fixtures = load_fixtures(fixtures_dir)
    hash_rows = validate_fixture_hashes(fixtures)
    hash_ok = all(r["match"] for r in hash_rows)
    log("[qa] fixtures manifest=%s（%d 个 fixture / %d 个音频文件校验 %s）" % (
        fixtures["path"], len(fixtures["fixtures"]), len(hash_rows), "PASS" if hash_ok else "FAIL"))
    for r in hash_rows:
        if not r["match"]:
            log("[qa]   SHA256 MISMATCH %s: manifest=%s actual=%s" % (r["id"], r["manifest_sha256"], r["sha256"]))

    # 3) 代码状态（用于把结果绑定到代码版本）
    files_to_hash = [
        "app/pipeline.py", "app/grading_context.py", "app/grading_runtime.py", "app/grading_decision.py",
        "app/config.py", "app/main.py",
        "config/rule_packs/demo_bug.yaml", "config/rule_packs/demo_fixed.yaml", "config/rule_packs/prod.yaml",
    ]
    file_hashes: Dict[str, Any] = {}
    for rel in files_to_hash:
        fp = app_root / rel
        file_hashes[rel] = {"sha256": sha256_file(fp), "mtime": datetime.fromtimestamp(fp.stat().st_mtime).isoformat(timespec="seconds")} if fp.is_file() else None
    git_info: Dict[str, Any] = {}
    if (REPO_ROOT / ".git").exists():
        git_info["head"] = run_cmd(["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"])["stdout"].strip()
        git_info["status"] = run_cmd(["git", "-C", str(REPO_ROOT), "status", "--short"])["stdout"].strip().splitlines()
        git_info["diff_stat"] = run_cmd(["git", "-C", str(REPO_ROOT), "diff", "--stat"])["stdout"].strip()
    code_state = {"app_root": str(app_root), "git": git_info, "files": file_hashes}
    write_json(out_run / "code_state.json", code_state)

    # 4) 运行（隔离环境；先 import app 前设置 env）
    os.environ.pop("WSCF_CONFIG", None)
    os.chdir(str(app_root))
    if str(app_root) not in sys.path:
        sys.path.insert(0, str(app_root))
    try:
        run_data = run_all(args, fixtures, out_run, code_state)
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001
        log("error: 运行失败: %s: %s" % (type(exc).__name__, exc))
        log(traceback.format_exc(limit=6))
        write_json(out_run / "run_error.json", {"error": str(exc), "traceback": traceback.format_exc()})
        return 1
    runs = run_data["runs"]
    matrix = build_matrix(runs)
    # 5) 基线：读取/写入 prod 基线
    baseline_data: Optional[Dict[str, Any]] = None
    if baseline_path.is_file() and not args.record_baseline:
        try:
            baseline_data = json.loads(baseline_path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            log("[qa] warn: 基线读取失败 %s: %s" % (baseline_path, exc))
            baseline_data = None
    if args.record_baseline:
        prod_rows: Dict[str, Any] = {}
        for row in matrix["rows"]:
            if row["pack"] != "prod":
                continue
            if row["kind"] == "single":
                prod_rows[row["run_key"]] = {
                    "kind": "single", "level": row["actual_level"], "risk_dir": row["actual_risk_dir"],
                    "has_clue": row["has_clue"], "evidence_quote": row["evidence_quote"],
                }
            else:
                a = row["actual"]
                prod_rows[row["run_key"]] = {
                    "kind": "merge", "clues_onscreen": a.get("clues_onscreen"),
                    "merged_count": a.get("merged_count"), "merged_from_n": a.get("merged_from_n"),
                    "merged_level": a.get("merged_level"), "onscreen_singles": a.get("onscreen_singles"),
                    "clues_total": a.get("clues_total"),
                }
        baseline_data = {
            "schema": "ppt13-baseline.v1", "generated_at": now_iso(), "label": "prod 基线（HEAD 源码副本）",
            "app_root": str(app_root), "code_state": code_state, "fixtures_sha256": {r["id"]: r["sha256"] for r in hash_rows},
            "prod": prod_rows,
        }
        write_json(baseline_path, baseline_data)
        log("[qa] 已记录 prod 基线: %s" % baseline_path)
    baseline_info = compare_prod_baseline(matrix, baseline_data)
    baseline_info["baseline"] = baseline_data
    baseline_info["path"] = str(baseline_path)

    gate = evaluate_gate(matrix, runs, baseline_info, args.mode)
    fallback = evaluate_fallback(matrix, runs)

    # 6) 大屏截图（1920/1366）
    payloads = build_payloads(runs)
    screens = render_screenshots(payloads, out_run, Path(args.renderer).resolve(), skip=args.skip_screens)

    # 7) 落盘
    meta = {
        "schema": SCHEMA, "generated_at": now_iso(), "mode": args.mode,
        "run_dir": str(out_run), "app_root": str(app_root),
        "fixtures_manifest": str(fixtures["path"]), "fixtures_sha256": {r["id"]: r["sha256"] for r in hash_rows},
        "fixtures_hash_ok": hash_ok,
        "code_state": code_state, "tunnels": tunnel_checks,
        "elapsed_s": run_data["elapsed_s"], "pipeline": run_data["pipeline"],
        "config": run_data["config"], "config_path": run_data["config_path"], "db_path": run_data["db_path"],
        "notes": [
            "隔离本地 pipeline：sqlite + 真实 ASR(18081)/7B(18000)/4B(18001)/emotion(18082)/vector(18083) 隧道；不写生产。",
            "慢路径定时器/批注线程 stub，由脚本显式 _finalize_context 触发；merge 通过运行时状态热切换。",
            "与生产配置差异：ai_review/shadow_ai 关闭、kws/aed disabled、demo_mode=false、数据库 sqlite（详见报告）。",
            "合并场景逐句注入 TTS（父音频+分段流式复现见 live_*）；合并卡上屏数按 grade_status 非空且未 suppressed 统计。",
        ],
    }
    output = {
        "schema": SCHEMA, "meta": meta, "fixtures": {
            "manifest": str(fixtures["path"]),
            "checks": hash_rows,
            "fixtures": {fid: {"file": str(item.get("file")), "duration_s": item.get("duration_s"),
                               "expected_text": item.get("expected_text"), "asr_transcript": item.get("asr_transcript"),
                               "sha256": item.get("sha256")} for fid, item in fixtures["fixtures"].items()},
        },
        "runs": runs, "matrix": matrix,
        "baseline": {k: v for k, v in baseline_info.items() if k != "baseline"},
        "gate": gate, "fallback": fallback, "screenshots": screens,
    }
    write_json(out_path, output)
    write_json(out_run / "matrix.json", {"schema": "ppt13-matrix.v1", "generated_at": meta["generated_at"],
                                         "rows": matrix["rows"], "live": matrix["live"], "gate": gate, "fallback": fallback,
                                         "baseline": {k: v for k, v in baseline_info.items() if k != "baseline"}})
    write_matrix_md(out_run / "matrix.md", meta, matrix, gate, fallback, baseline_info, screens)
    (out_run / "terminal.log").write_text("\n".join(_TERMINAL) + "\n", encoding="utf-8")

    # 8) 终端结论
    log("")
    log("=" * 78)
    log("代码门（代码通过版）：%s%s" % (
        "PASS" if gate["passed"] else "FAIL",
        ("（部分场景未运行：%d 项 SKIP）" % len(gate.get("skipped") or [])) if gate.get("skipped") else "",
    ))
    for c in gate["checks"]:
        log("  [%s] %s / %s" % ("SKIP" if c.get("skipped") else ("PASS" if c["pass"] else "FAIL"), c["group"], c["id"]))
    log("回退版口径核对：%s" % ("PASS" if fallback.get("passed") else "FAIL"))
    for c in fallback["checks"]:
        log("  [%s] %s（预期 %s；实际 %s）" % ("PASS" if c["pass"] else "FAIL", c["id"], c["expected"], c["actual"]))
    for c in fallback.get("cut_checks") or []:
        log("  [切包对照] [%s] %s（预期 %s；实际 %s）" % ("PASS" if c["pass"] else "FAIL", c["id"], c["expected"], c["actual"]))
    log("产物：%s" % out_path)
    log("矩阵：%s" % (out_run / "matrix.md"))
    log("终端日志：%s" % (out_run / "terminal.log"))
    log("=" * 78)
    errors = [r for r in runs if r.get("error")]
    if errors:
        log("注意：%d 个 run 有 error。" % len(errors))
    if args.mode == "baseline":
        return 0 if not errors and hash_ok else 1
    return 0 if gate["passed"] and hash_ok and not errors else 1


if __name__ == "__main__":
    raise SystemExit(main())
