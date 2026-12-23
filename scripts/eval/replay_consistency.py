#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""判级四路径一致性回放：文本 /v1/ingest、音频 /v1/audio、规则-only、legacy。

合同依据：plan/判级口径统一与断句并发-总计划-2026-12-17.md §1.2/§1.4；
任务书：plan/AI-QA-一致性与压测-任务书-2026-12-18.md §1。

口径：
- 用例 = scripts/eval/grading_cases.json（100 条回归）+ consistency_extra_cases.json（20 条新话术）；
- 四条主路径都走真实产品入口：text=文本 /v1/ingest；audio=音频 /v1/audio（进程内 ASR 桩返回同 text）；
  rules_only=services.disabled 含 llm（规则-only）；legacy=services.mode=legacy + grading.mode=context
  （与 tests/test_decision_paths.py 的权威四路径定义一致，WSCF_SERVICE_MODE=legacy）；
- per_utterance 旧计分链路只作补充观察（--legacy-per-utterance），单列统计，不计入主一致率；
- LLM 为离线桩（桩边界：不接真 vLLM）：100 条回归优先回放 2026-12-08 录制 rows[a,b] 的
  语义/方向/理由；模型引用统一归一为「统一决策器的原文引用」（直接威胁命中词 > 词表命中词 >
  现场危险短语 > 整句原文），使四路径比较的是同一 text+context+同一引用口径；
  ASR 为进程内桩（返回该用例文本）；
- 慢路径（context 模式）由同一 pipeline 的 _finalize_context 同步 flush（先取消该会话定时器），
  不逐条等待 60s 窗口；meta 如实记录；
- 比较字段：level / risk_dirs[0]（主方向）/ reason_standard / evidence_quote；
  degraded_reason / capabilities 只登记为允许差异；rules_only 因「无模型证据」造成的四要素差异
  逐条标注 explainable 并单列计数；explain.policy_version 全量存在性单独校验（缺失即 FAIL）。
"""
from __future__ import annotations

import argparse
import base64
import io
import json
import os
import sqlite3
import subprocess
import sys
import time
import traceback
import wave
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DEFAULT_REGRESSION = ROOT / "scripts" / "eval" / "grading_cases.json"
DEFAULT_EXTRA = ROOT / "scripts" / "eval" / "consistency_extra_cases.json"
DEFAULT_RECORDED = ROOT / "data" / "eval" / "result_final_w1_2026-12-08.json"
DEFAULT_OUT = ROOT / "data" / "eval" / "replay_consistency.json"
DEFAULT_TMP_DIR = ROOT / "data" / "eval" / "tmp_run"

SCHEMA = "replay_consistency.v1"
PATHS: Tuple[str, ...] = ("text", "audio", "rules_only", "legacy")
#: 补充观察路径（旧 per_utterance 计分链路）：只单列统计，不计入主一致率。
PER_UTTERANCE_PATH = "per_utterance"
FIELDS: Tuple[str, ...] = ("level", "risk_dir", "reason_standard", "evidence_quote")
REQUIRED_CASE_FIELDS = ("id", "text", "context_prev", "kind", "expected", "expect_level", "note")
KINDS = ("risk", "nonrisk", "ambiguous")
SEMANTICS = ("real_risk", "uncertain", "reported", "fiction", "joke", "test")
LEVEL_NAMES = {None: "none", 1: "L1", 2: "L2", 3: "L3"}
LEVEL_FROM_NAME = {v: k for k, v in LEVEL_NAMES.items()}

#: 只允许差异：降级标记/能力矩阵（登记但不计入一致率）。
ALLOWED_DIFF_FIELDS = ("degraded_reason", "capabilities")
#: 规则-only 与含模型路径的差异归因（无模型证据，属可解释差异）。
EXPLAINABLE_RULES_ONLY = "无模型证据（规则-only 无 LLM）"
EXPLAINABLE_REASONS = frozenset({EXPLAINABLE_RULES_ONLY})

PRIMARY_MODEL = "qa-stub-7b"
SECONDARY_MODEL = "qa-stub-4b"
LLM_STUB_BASE_URL = "http://127.0.0.1:9/v1"  # .9 不可达：桩已接管 chat_json，绝不外呼

STUB_BOUNDARY = (
    "离线桩：不接真 vLLM/ASR/emotion/vector，不联网。LLM 桩=id 命中时回放 "
    "data/eval/result_final_w1_2026-12-08.json 的 rows[a,b] 语义/方向/理由（R01-R30），"
    "其余按 expected/expect_level 生成固定 review；两类的模型引用都归一为统一引用口径"
    "（direct命中词>词表词>现场短语>整句），保证四路径拿到同一 text+context+同一引用；"
    "ASR 桩=进程内返回该用例文本。判级/护栏/规则/落库全部走产品代码。"
)
FLUSH_POLICY = (
    "context 模式：HTTP 入口只负责快路径；慢路径由同一 pipeline 的 _finalize_context(session) "
    "在目标事件后同步 flush（先取消该会话定时器），不逐条等待上下文窗口；legacy/per_utterance 无需 flush。"
)

#: 各路径配置。LLM 路径均带 secondary（4B），对应录制 rows[a,b] 双模型证据。
#: legacy 主口径 = services.mode=legacy + grading.mode=context（总计划 §0/§1.2 服务架构口径）。
PATH_SPECS: Dict[str, Dict[str, Any]] = {
    "text": {"grading_mode": "context", "llm": True, "disabled": ["emotion", "vector", "kws", "aed"]},
    "audio": {"grading_mode": "context", "llm": True, "disabled": ["emotion", "vector", "kws", "aed"]},
    "rules_only": {
        "grading_mode": "context",
        "llm": False,
        "disabled": ["llm", "emotion", "vector", "kws", "aed"],
    },
    "legacy": {
        "grading_mode": "context",
        "llm": True,
        "services_mode": "legacy",
        "disabled": ["emotion", "vector", "kws", "aed"],
    },
    # 补充观察：旧 per_utterance 计分链路（--legacy-per-utterance），不计入主一致率。
    "per_utterance": {
        "grading_mode": "per_utterance",
        "llm": True,
        "disabled": ["emotion", "vector", "kws", "aed"],
    },
}

#: 额外 20 条必须覆盖的类别（任务书 §1：直接威胁/条件化想死/转述/影视/否定/多风险/闲聊/黑话/长句/错别字）。
EXTRA_COVERAGE_RULES: Dict[str, Any] = {
    "direct_threat_l1": lambda c: str(c.get("category")) == "威胁" and str(c.get("expect_level")) == "L1",
    "conditional_self_harm": lambda c: "想死" in str(c.get("text")) and "条件化" in str(c.get("note")),
    "reported": lambda c: str(c.get("expected")) == "reported",
    "fiction": lambda c: str(c.get("expected")) == "fiction",
    "negation": lambda c: str(c.get("category")) == "否定",
    "multi_risk": lambda c: str(c.get("category")) == "多风险",
    "chat": lambda c: str(c.get("category")) == "闲聊",
    "slang": lambda c: str(c.get("category")) == "黑话",
    "long_sentence": lambda c: str(c.get("category")) == "长句" or len(str(c.get("text") or "")) >= 80,
    "typo_homophone": lambda c: str(c.get("category")) == "错别字",
}

ISOLATION_ENV_KEYS: Tuple[str, ...] = (
    "WSCF_CONFIG",
    "WSCF_AUTH_DISABLED",
    "WSCF_GRADING_RUNTIME",
    "WSCF_GRADING_STATE",
    "WSCF_GRADING_STATE_PATH",
    "WSCF_RUNTIME_STATE",
    "WSCF_DB_PATH",
    "WSCF_MEDIA_ROOT",
    "WSCF_DISABLE_SERVICES",
    "WSCF_SERVICES_DISABLED",
    "WSCF_SERVICE_MODE",
    "WSCF_SERVICE_EXPECTED",
    "WSCF_SERVICE_EXPECTED_PATH",
    "WSCF_SERVICE_REGISTRY",
    "WSCF_ADMIN_TOKEN",
)

_RISK_DIRS_CACHE: Optional[Tuple[str, ...]] = None


# ---------- 通用小工具 ----------


def now_ms() -> int:
    return int(time.time() * 1000)


def sha256_file(path: Path) -> str:
    import hashlib

    digest = hashlib.sha256()
    with open(str(path), "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def git_head() -> str:
    try:
        done = subprocess.run(
            ["git", "-C", str(ROOT), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if done.returncode == 0:
            return done.stdout.strip()
    except Exception:
        pass
    return ""


PROVENANCE_FILES: Tuple[str, ...] = (
    "app/pipeline.py",
    "app/grading_decision.py",
    "app/grading_context.py",
    "app/main.py",
    "app/config.py",
    "app/grading_queue.py",
    "scripts/eval/grading_replay.py",
    "scripts/eval/replay_consistency.py",
)


def code_provenance() -> Dict[str, Any]:
    """代码出处：生成时间/命令/HEAD/关键产品文件 sha256（报告与 JSON 可追溯）。"""
    files: Dict[str, Any] = {}
    for relative in PROVENANCE_FILES:
        target = ROOT / relative
        try:
            files[relative] = {"sha256": sha256_file(target), "size": target.stat().st_size}
        except OSError:
            files[relative] = {"sha256": "", "size": None, "missing": True}
    return {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "command": " ".join(sys.argv),
        "git_head": git_head(),
        "git_status_short": _git_status_short(),
        "files": files,
    }


def _git_status_short() -> List[str]:
    try:
        done = subprocess.run(
            ["git", "-C", str(ROOT), "status", "--short"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if done.returncode == 0:
            return [line for line in done.stdout.splitlines() if line.strip()]
    except Exception:
        pass
    return []


def risk_dirs() -> Tuple[str, ...]:
    """合法风险方向集合；优先读产品 threat_lexicon.RISK_DIRS，缺失回退内置表。"""
    global _RISK_DIRS_CACHE
    if _RISK_DIRS_CACHE is None:
        try:
            from app import threat_lexicon as tx

            _RISK_DIRS_CACHE = tuple(getattr(tx, "RISK_DIRS", ()) or ())
        except Exception:
            _RISK_DIRS_CACHE = ()
        if not _RISK_DIRS_CACHE:
            _RISK_DIRS_CACHE = (
                "suicide",
                "self_harm",
                "assault",
                "danger",
                "escape",
                "contraband",
                "collusion",
                "none",
            )
    return _RISK_DIRS_CACHE


def normalize_text(value: Any) -> str:
    return str(value or "").strip()


def normalize_level(value: Any) -> str:
    if value is None or value == "":
        return "none"
    if isinstance(value, str) and value.strip().upper() in ("NONE", "L0", "NO"):
        return "none"
    try:
        number = int(value)
    except (TypeError, ValueError):
        text = str(value or "").strip().upper()
        return text if text in ("L1", "L2", "L3", "none") else "none"
    return LEVEL_NAMES.get(number, "none")


def normalize_risk_dir(value: Any) -> str:
    text = normalize_text(value).lower()
    return text if text in risk_dirs() else "none"


def parse_event_ids(value: Any) -> List[str]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return []
    return [str(item) for item in (value or [])]


# ---------- 用例加载 / 契约校验 ----------


def _load_case_list(path: Path) -> List[Dict[str, Any]]:
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(payload, dict):
        payload = payload.get("cases")
    if not isinstance(payload, list):
        raise ValueError("用例文件必须是 JSON 列表（或带 cases 列表的对象）：%s" % path)
    return [dict(item) for item in payload if isinstance(item, dict)]


def load_cases(
    regression_path: Any = DEFAULT_REGRESSION, extra_path: Any = DEFAULT_EXTRA
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """加载 100 条回归 + 20 条新话术；返回 (cases, meta)。"""
    regression = _load_case_list(Path(regression_path))
    extra = _load_case_list(Path(extra_path))
    cases: List[Dict[str, Any]] = []
    for item in regression:
        case = dict(item)
        case["source"] = "regression"
        cases.append(case)
    for item in extra:
        case = dict(item)
        case["source"] = "extra"
        cases.append(case)
    meta = {
        "regression_path": str(Path(regression_path).resolve()),
        "extra_path": str(Path(extra_path).resolve()),
        "regression_count": len(regression),
        "extra_count": len(extra),
    }
    for key, meta_key in (
        ("regression_path", "regression_sha256"),
        ("extra_path", "extra_sha256"),
    ):
        try:
            meta[meta_key] = sha256_file(Path(meta[key]))
        except OSError:
            meta[meta_key] = ""
    return cases, meta


def validate_cases(cases: Sequence[Dict[str, Any]]) -> List[str]:
    """用例集契约校验；返回问题列表（空列表=通过）。"""
    problems: List[str] = []
    regression = [c for c in cases if c.get("source") == "regression"]
    extra = [c for c in cases if c.get("source") == "extra"]
    if len(regression) != 100:
        problems.append("回归集应为 100 条，实际 %d 条" % len(regression))
    if len(extra) != 20:
        problems.append("新话术应为 20 条，实际 %d 条" % len(extra))
    seen: set = set()
    for case in cases:
        cid = str(case.get("id") or "")
        missing = [key for key in REQUIRED_CASE_FIELDS if key not in case]
        if missing:
            problems.append("%s 缺少字段：%s" % (cid or "<no-id>", ",".join(missing)))
            continue
        if not cid:
            problems.append("存在缺少 id 的用例")
            continue
        if cid in seen:
            problems.append("用例 id 重复：%s" % cid)
        seen.add(cid)
        if not normalize_text(case.get("text")):
            problems.append("%s 缺少 text" % cid)
        context = case.get("context_prev")
        if not isinstance(context, list) or any(not isinstance(item, str) for item in context):
            problems.append("%s context_prev 必须是字符串列表" % cid)
        if str(case.get("kind")) not in KINDS:
            problems.append("%s kind 非法：%s" % (cid, case.get("kind")))
        if str(case.get("expected")) not in SEMANTICS:
            problems.append("%s expected 非法：%s" % (cid, case.get("expected")))
        if str(case.get("expect_level")) not in LEVEL_FROM_NAME:
            problems.append("%s expect_level 非法：%s" % (cid, case.get("expect_level")))
        if not normalize_text(case.get("note")):
            problems.append("%s note 为空" % cid)
    for name, rule in EXTRA_COVERAGE_RULES.items():
        if not any(rule(case) for case in extra):
            problems.append("新话术覆盖缺失：%s" % name)
    return problems


# ---------- 归一化 / 比较 ----------


def normalize_result(clue: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """把一条线索归一成四路径比较口径；无线索时 no_clue=True、四字段为空。"""
    if not clue:
        return {
            "clue_id": None,
            "no_clue": True,
            "level": "none",
            "risk_dir": "none",
            "risk_dirs": [],
            "reason_standard": "",
            "evidence_quote": "",
            "degraded_reason": [],
            "capabilities": {},
            "rules_only": False,
            "standard_version": "",
            "policy_version": "",
        }
    explain = clue.get("explain") if isinstance(clue.get("explain"), dict) else {}
    dirs: List[str] = []
    raw_dirs = explain.get("risk_dirs")
    if isinstance(raw_dirs, (list, tuple)):
        for item in raw_dirs:
            direction = normalize_risk_dir(item)
            if direction in risk_dirs() and direction not in dirs:
                dirs.append(direction)
    row_dir = normalize_risk_dir(clue.get("risk_dir"))
    if not dirs and row_dir in risk_dirs():
        dirs = [row_dir]
    return {
        "clue_id": clue.get("clue_id"),
        "no_clue": False,
        "level": normalize_level(clue.get("level")),
        "risk_dir": dirs[0] if dirs else "none",
        "risk_dirs": dirs,
        "reason_standard": normalize_text(explain.get("reason_standard")),
        "evidence_quote": normalize_text(explain.get("evidence_quote")),
        "degraded_reason": [str(item) for item in (explain.get("degraded_reason") or [])],
        "capabilities": dict(explain.get("capabilities") or {}),
        "rules_only": bool(explain.get("rules_only")),
        "standard_version": str(explain.get("standard_version") or ""),
        "policy_version": str(explain.get("policy_version") or ""),
    }


def quartet(result: Dict[str, Any]) -> Tuple[str, ...]:
    return tuple(normalize_text(result.get(field)) for field in FIELDS)


def _pair_key(diff: Dict[str, Any]) -> frozenset:
    return frozenset((str(diff.get("left")), str(diff.get("right"))))


def classify_diff(
    diff: Dict[str, Any], pair_diffs: Optional[Sequence[Dict[str, Any]]] = None
) -> str:
    """给差异逐条归因。

    规则-only 因「无模型证据（LLM 关）」产生的四要素差异标注为可解释并单列：
    - clue/level/risk_dir：规则-only 没有模型语义/方向，出现差异可解释；
    - reason_standard：理由是主方向的确定性派生（grading.reason_standard_for），
      仅当同一对路径同时出现 risk_dir 差异（即方向本来就因无模型证据不同）时可解释；
      方向相同却理由不同 = 四要素口径未统一，属真实差异，不隐藏；
    - evidence_quote：必须来自同一 text 的同一子串，任何引用差都属真实差异。
    其它路径对（text/audio/legacy）的差异一律按真实差异统计。
    """
    left = str(diff.get("left"))
    right = str(diff.get("right"))
    field = str(diff.get("field"))
    if field == "error":
        return "路径错误"
    if "rules_only" in (left, right):
        if field in ("clue", "level", "risk_dir"):
            return EXPLAINABLE_RULES_ONLY
        if field == "reason_standard":
            siblings = [
                item
                for item in (pair_diffs or [])
                if _pair_key(item) == _pair_key(diff)
            ]
            if any(str(item.get("field")) == "risk_dir" for item in siblings):
                return EXPLAINABLE_RULES_ONLY
            return "理由差（规则-only）"
        if field == "evidence_quote":
            return "引用差（规则-only）"
        return "规则-only 差异"
    if field == "clue":
        return "无 clue"
    if {left, right} == {"text", "audio"}:
        return "入口差异（文本/音频）"
    if "legacy" in (left, right):
        return {
            "level": "等级差（legacy）",
            "risk_dir": "方向差（legacy）",
            "reason_standard": "理由差（legacy）",
            "evidence_quote": "引用差（legacy）",
        }.get(field, "legacy 口径差")
    return {
        "level": "等级差",
        "risk_dir": "方向差",
        "reason_standard": "理由差",
        "evidence_quote": "引用差",
    }.get(field, "其它差异")


def compare_path_results(
    results: Dict[str, Dict[str, Any]], paths: Sequence[str] = PATHS
) -> Dict[str, Any]:
    """两两比较四路径；返回严格一致/差异清单/允许差异/归因。"""
    diffs: List[Dict[str, Any]] = []
    allowed: List[Dict[str, Any]] = []
    for index, left_name in enumerate(paths):
        for right_name in paths[index + 1:]:
            left = results.get(left_name)
            right = results.get(right_name)
            if left is None or right is None:
                continue
            if left.get("error") or right.get("error"):
                diffs.append({
                    "left": left_name,
                    "right": right_name,
                    "field": "error",
                    "left_value": left.get("error"),
                    "right_value": right.get("error"),
                })
                continue
            if bool(left.get("no_clue")) != bool(right.get("no_clue")):
                diffs.append({
                    "left": left_name,
                    "right": right_name,
                    "field": "clue",
                    "left_value": "none" if left.get("no_clue") else left.get("level"),
                    "right_value": "none" if right.get("no_clue") else right.get("level"),
                })
                continue
            for field in FIELDS:
                left_value = normalize_text(left.get(field))
                right_value = normalize_text(right.get(field))
                if left_value != right_value:
                    diffs.append({
                        "left": left_name,
                        "right": right_name,
                        "field": field,
                        "left_value": left_value,
                        "right_value": right_value,
                    })
            if list(left.get("degraded_reason") or []) != list(right.get("degraded_reason") or []):
                allowed.append({
                    "left": left_name,
                    "right": right_name,
                    "field": "degraded_reason",
                    "left_value": list(left.get("degraded_reason") or []),
                    "right_value": list(right.get("degraded_reason") or []),
                })
            if dict(left.get("capabilities") or {}) != dict(right.get("capabilities") or {}):
                allowed.append({
                    "left": left_name,
                    "right": right_name,
                    "field": "capabilities",
                    "left_value": dict(left.get("capabilities") or {}),
                    "right_value": dict(right.get("capabilities") or {}),
                })
    pair_index: Dict[frozenset, List[Dict[str, Any]]] = {}
    for diff in diffs:
        pair_index.setdefault(_pair_key(diff), []).append(diff)
    for diff in diffs:
        diff["reason"] = classify_diff(diff, pair_index.get(_pair_key(diff)))
    reasons = sorted({str(diff["reason"]) for diff in diffs})
    unexplained = [diff for diff in diffs if str(diff["reason"]) not in EXPLAINABLE_REASONS]
    return {
        "strict_consistent": not diffs,
        "explainable": bool(diffs) and not unexplained,
        "field_diffs": diffs,
        "allowed_diffs": allowed,
        "reasons": reasons,
        "unexplained": unexplained,
    }


#: 任务书里的「可比路径」：text/audio/rules-only；legacy 为可选路径，单独统计。
COMPARABLE_PATHS: Tuple[str, ...] = ("text", "audio", "rules_only")
#: 核心判级字段（等级+主方向）：用于区分「四要素口径未统一」与「判级结论不一致」。
CORE_FIELDS: Tuple[str, ...] = ("level", "risk_dir")


def _pair_diffs(case: Dict[str, Any], left: str, right: str) -> List[Dict[str, Any]]:
    return [
        diff
        for diff in case["comparison"]["field_diffs"]
        if {str(diff.get("left")), str(diff.get("right"))} == {left, right}
    ]


def _pair_field_rates(
    cases: Sequence[Dict[str, Any]], left: str, right: str
) -> Dict[str, Dict[str, Any]]:
    """单对路径的各字段一致率（含 clue 存在性）。"""
    total = len(cases)
    rates: Dict[str, Dict[str, Any]] = {}
    for field in ("clue",) + FIELDS:
        mismatched = 0
        for case in cases:
            if any(str(diff.get("field")) == field for diff in _pair_diffs(case, left, right)):
                mismatched += 1
        rates[field] = {
            "consistent": total - mismatched,
            "mismatched": mismatched,
            "rate": round((total - mismatched) / total, 6) if total else 0.0,
        }
    return rates


def compute_metrics(cases: Sequence[Dict[str, Any]], paths: Sequence[str] = PATHS) -> Dict[str, Any]:
    """一致率统计：四路径严格 / 三可比路径严格+核心字段 / 两两路径 / legacy 单列。"""
    total = len(cases)
    strict_ids = [c["id"] for c in cases if c["comparison"]["strict_consistent"]]
    explainable_ids = [c["id"] for c in cases if c["comparison"]["explainable"]]
    unexplained_ids = [
        c["id"]
        for c in cases
        if not c["comparison"]["strict_consistent"] and not c["comparison"]["explainable"]
    ]
    field_counts: Dict[str, int] = {}
    reason_counts: Dict[str, int] = {}
    for case in cases:
        for diff in case["comparison"]["field_diffs"]:
            field = str(diff.get("field"))
            field_counts[field] = field_counts.get(field, 0) + 1
            reason = str(diff.get("reason") or classify_diff(diff))
            reason_counts[reason] = reason_counts.get(reason, 0) + 1
    pair_rates: Dict[str, Dict[str, Any]] = {}
    pair_field_rates: Dict[str, Dict[str, Any]] = {}
    for index, left in enumerate(paths):
        for right in paths[index + 1:]:
            key = "%s~%s" % (left, right)
            mismatched = sum(1 for case in cases if _pair_diffs(case, left, right))
            consistent = total - mismatched
            pair_rates[key] = {
                "cases_total": total,
                "consistent": consistent,
                "mismatched": mismatched,
                "rate": round(consistent / total, 6) if total else 0.0,
            }
            pair_field_rates[key] = _pair_field_rates(cases, left, right)
    # 三可比路径（text/audio/rules-only）
    three_strict = 0
    three_core = 0
    three_explainable = 0
    three_unexplained = 0
    for case in cases:
        sub = [
            diff
            for diff in case["comparison"]["field_diffs"]
            if str(diff.get("left")) in COMPARABLE_PATHS
            and str(diff.get("right")) in COMPARABLE_PATHS
        ]
        if not sub:
            three_strict += 1
        if not [diff for diff in sub if str(diff.get("field")) in ("clue",) + CORE_FIELDS]:
            three_core += 1
        if sub and not [
            diff for diff in sub if str(diff.get("reason") or classify_diff(diff)) not in EXPLAINABLE_REASONS
        ]:
            three_explainable += 1
        if [
            diff for diff in sub if str(diff.get("reason") or classify_diff(diff)) not in EXPLAINABLE_REASONS
        ]:
            three_unexplained += 1
    # legacy 单列
    legacy_field_counts: Dict[str, int] = {}
    legacy_reason_counts: Dict[str, int] = {}
    legacy_differs = 0
    legacy_missing_reason = 0
    for case in cases:
        legacy_diffs = [
            diff
            for diff in case["comparison"]["field_diffs"]
            if "legacy" in (str(diff.get("left")), str(diff.get("right")))
        ]
        if legacy_diffs:
            legacy_differs += 1
        for diff in legacy_diffs:
            field = str(diff.get("field"))
            legacy_field_counts[field] = legacy_field_counts.get(field, 0) + 1
            reason = str(diff.get("reason") or classify_diff(diff))
            legacy_reason_counts[reason] = legacy_reason_counts.get(reason, 0) + 1
        legacy_result = case["paths"].get("legacy") or {}
        text_result = case["paths"].get("text") or {}
        if normalize_text(text_result.get("reason_standard")) and not normalize_text(
            legacy_result.get("reason_standard")
        ):
            legacy_missing_reason += 1
    model_consistent = sum(1 for case in cases if not _pair_diffs(case, "text", "audio"))
    def _rate(part: int) -> float:
        return round(part / total, 6) if total else 0.0
    return {
        "cases_total": total,
        "strict_all_paths": {"consistent": len(strict_ids), "rate": _rate(len(strict_ids))},
        "strict_three_paths": {
            "paths": list(COMPARABLE_PATHS),
            "consistent": three_strict,
            "rate": _rate(three_strict),
        },
        "three_paths_core_fields": {
            "fields": list(CORE_FIELDS),
            "consistent": three_core,
            "rate": _rate(three_core),
        },
        "three_paths_explainable_difference_cases": three_explainable,
        "three_paths_unexplained_cases": three_unexplained,
        "explainable_difference_cases": len(explainable_ids),
        "unexplained_cases": len(unexplained_ids),
        "model_paths_text_audio_consistent": model_consistent,
        "model_paths_rate": _rate(model_consistent),
        "pair_rates": pair_rates,
        "pair_field_rates": pair_field_rates,
        "field_mismatch_counts": field_counts,
        "reason_counts": reason_counts,
        "legacy": {
            "note": (
                "legacy=services.mode=legacy + grading.mode=context（主四路径之一，同链路）；"
                "与 text/audio/rules_only 的差异单列统计。per_utterance 旧计分链路见 "
                "supplementary，不计入主一致率"
            ),
            "differs_from_text_audio_rules": legacy_differs,
            "field_mismatch_counts": legacy_field_counts,
            "reason_counts": legacy_reason_counts,
            "missing_reason_standard_vs_text": legacy_missing_reason,
        },
        "strict_consistent": len(strict_ids),
        "strict_rate": _rate(len(strict_ids)),
        "strict_consistent_case_ids": strict_ids,
        "explainable_case_ids": explainable_ids,
        "unexplained_case_ids": unexplained_ids,
    }



# ---------- 离线桩证据 ----------


def _normalize_recorded_side(side: Any) -> Dict[str, Any]:
    data = side if isinstance(side, dict) else {}
    semantic = str(data.get("semantic") or "uncertain")
    if semantic not in SEMANTICS:
        semantic = "uncertain"
    return {
        "semantic": semantic,
        "risk_dir": normalize_risk_dir(data.get("risk_dir")),
        "quote": str(data.get("quote") or ""),
        "reason": str(data.get("reason") or ""),
        "confidence": 0.85 if semantic == "real_risk" else 0.65,
        "plan": False,
    }


def canonical_model_quote(text: str) -> str:
    """统一引用口径：直接威胁命中词 > 词表命中词 > 现场危险短语 > 整句原文。

    与产品慢路径 canonical_quote（Lead 集成补丁）及直接威胁 rules fallback 保持一致。
    LLM 桩只提供语义/方向/理由；引用按该口径归一后，四条路径的 evidence_quote
    都来自同一 text 的同一子串，避免录制数据里的模型整句引用制造入口伪差异。
    """
    value = normalize_text(text)
    if not value:
        return ""
    try:
        from app import grading, grading_context as gc, threat_lexicon as tx
    except Exception:
        return value
    try:
        direct = grading.detect_direct_threat(value)
    except Exception:
        direct = None
    if direct is not None:
        for item in getattr(direct, "matched", ()) or ():
            term = normalize_text(item)
            if term and term in value:
                return term
    try:
        for hit in tx.scan(value):
            term = normalize_text(getattr(hit, "term", ""))
            if term and term in value:
                return term
    except Exception:
        pass
    try:
        onsite = normalize_text(gc.onsite_danger_phrase(value))
        if onsite and onsite in value:
            return onsite
    except Exception:
        pass
    return value


def synthesize_evidence(case: Dict[str, Any]) -> Dict[str, Any]:
    """为新话术生成固定 review（桩）：语义取 expected，方向/引用按文本规则派生。"""
    text = normalize_text(case.get("text"))
    semantic = str(case.get("expected") or "uncertain")
    direction = "none"
    plan = False
    if semantic == "real_risk":
        terms: List[str] = []
        try:
            from app import threat_lexicon as tx

            terms = [str(hit.term) for hit in tx.scan(text)]
            if not terms:
                terms = [str(word) for word in getattr(tx, "HARD_SIGNALS", ()) if str(word) in text]
        except Exception:
            terms = []
        try:
            from app import grading_context as gc

            direction = normalize_risk_dir(gc.risk_dir_for_text(text))
            if direction == "none" and terms:
                direction = normalize_risk_dir(gc.risk_dir_for_hard_terms(terms))
        except Exception:
            pass
        if direction == "none":
            direction = "danger"
        plan = any(marker in text for marker in ("遗书", "刀", "绳子", "瓶", "上吊", "割腕", "楼", "翻墙"))
    return {
        "semantic": semantic,
        "risk_dir": direction,
        "quote": canonical_model_quote(text),
        "reason": normalize_text(case.get("note"))[:80],
        "confidence": 0.85 if semantic == "real_risk" else 0.65,
        "plan": plan,
    }


def case_evidence(
    case: Dict[str, Any], recorded_side: Optional[Dict[str, Any]] = None
) -> Dict[str, Dict[str, Any]]:
    """{a,b} 双模型证据：有录制输出用录制，否则用 expected 生成固定 review。

    模型引用统一归一为 canonical_model_quote(case.text)：四条路径比较的是同一
    text+context+同一引用口径（录制里的整句模型引用不会改变最终 evidence_quote）。
    """
    text = normalize_text(case.get("text"))
    quote = canonical_model_quote(text)
    if recorded_side:
        primary = _normalize_recorded_side(recorded_side.get("a"));
        secondary = _normalize_recorded_side(recorded_side.get("b"));
        primary["quote"] = quote
        secondary["quote"] = quote
        return {"a": primary, "b": secondary}
    evidence = synthesize_evidence(case)
    return {"a": dict(evidence), "b": dict(evidence)}


def stub_review_payload(evidence: Dict[str, Any], schema_hint: Any = "") -> Dict[str, Any]:
    """按 prompt 的 schema_hint 区分三处 LLM 调用点，返回固定 JSON。"""
    semantic = str(evidence.get("semantic") or "uncertain")
    if semantic not in SEMANTICS:
        semantic = "uncertain"
    risk_dir = normalize_risk_dir(evidence.get("risk_dir"))
    if risk_dir == "none" and semantic == "real_risk":
        risk_dir = "danger"
    quote = str(evidence.get("quote") or "")
    reason = str(evidence.get("reason") or "离线回放桩")
    confidence = float(evidence.get("confidence") or (0.85 if semantic == "real_risk" else 0.65))
    plan = bool(evidence.get("plan"))
    hint = str(schema_hint or "")
    if "in_scope" in hint:
        return {
            "in_scope": "in_scope",
            "scene_kind": "cell",
            "scene_reason": "离线回放桩（监室）",
            "scene_confidence": 0.8,
            "semantic": semantic,
            "risk_dir": risk_dir,
            "level_hint": "L2",
            "confidence": confidence,
            "reason": reason,
            "evidence_quote": quote,
            "plan": plan,
            "concealment": False,
        }
    if "decision" in hint:
        if semantic == "real_risk":
            decision = "support"
        elif semantic == "uncertain":
            decision = "abstain"
        else:
            decision = "oppose"
        return {
            "decision": decision,
            "conf": confidence,
            "reason": reason,
            "risk_dir": risk_dir,
            "context_type": "live",
        }
    return {
        "semantic": semantic,
        "risk_dir": risk_dir,
        "level_hint": "L2",
        "confidence": confidence,
        "plan": plan,
        "evidence_quote": quote,
        "reason": reason,
    }


class LLMStub:
    """替换 LLMClient.chat_json：按当前用例的固定 review 返回，绝不外呼。"""

    def __init__(self) -> None:
        self.evidence: Dict[str, Dict[str, Any]] = {"a": {}, "b": {}}
        self.calls = 0

    def set_case(self, evidence: Dict[str, Dict[str, Any]]) -> None:
        self.evidence = dict(evidence or {})

    def resolve(self, client: Any, schema_hint: Any = "") -> Dict[str, Any]:
        self.calls += 1
        model = str(getattr(client, "model", "") or "")
        side = "b" if SECONDARY_MODEL in model or "stub-4b" in model else "a"
        return stub_review_payload(self.evidence.get(side) or {}, schema_hint)


_LLM_STUB: Optional[LLMStub] = None
_ORIGINAL_CHAT_JSON: Any = None


def install_llm_stub() -> LLMStub:
    """进程内替换 LLMClient.chat_json（幂等）；返回桩对象。"""
    global _LLM_STUB, _ORIGINAL_CHAT_JSON
    from app.adapters.llm import LLMClient

    if _LLM_STUB is None:
        _LLM_STUB = LLMStub()
        _ORIGINAL_CHAT_JSON = LLMClient.chat_json
        stub = _LLM_STUB

        def _chat_json(self, messages, schema_hint=None, attempts=2, max_tokens=None, timeout_s=None, retries=None):
            return stub.resolve(self, schema_hint)

        LLMClient.chat_json = _chat_json
    return _LLM_STUB


def uninstall_llm_stub() -> None:
    """恢复 LLMClient.chat_json（测试收尾用；幂等）。"""
    global _LLM_STUB, _ORIGINAL_CHAT_JSON
    if _LLM_STUB is None or _ORIGINAL_CHAT_JSON is None:
        return
    from app.adapters.llm import LLMClient

    LLMClient.chat_json = _ORIGINAL_CHAT_JSON
    _LLM_STUB = None
    _ORIGINAL_CHAT_JSON = None


class AsrStub:
    """进程内 ASR 桩：返回当前用例文本，模拟「音频转写结果=同一句话」。"""

    def __init__(self) -> None:
        self.text = ""
        self.calls = 0

    def is_ready(self) -> bool:
        return True

    def transcribe(self, audio_path=None, audio_bytes=None, sample_rate=16000, language=None):
        self.calls += 1
        return {"text": self.text, "tags": [], "emotion": None}


def make_wav_b64(duration_ms: int = 400, sample_rate: int = 16000) -> str:
    """生成 16k/mono/16bit 的静音 wav（内容不重要，ASR 为桩）。"""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(sample_rate)
        handle.writeframes(b"\x00\x00" * int(sample_rate * duration_ms / 1000))
    return base64.b64encode(buffer.getvalue()).decode("ascii")


# ---------- 配置隔离 ----------


def build_config(tmp_dir: Any, path_name: str) -> Dict[str, Any]:
    """构造单路径隔离配置：临时 sqlite/media、关闭外呼服务、限流=0。"""
    if path_name not in PATH_SPECS:
        raise ValueError("未知路径：%s" % path_name)
    spec = PATH_SPECS[path_name]
    base = Path(tmp_dir) / path_name
    return {
        "llm": {
            "base_url": LLM_STUB_BASE_URL,
            "model": PRIMARY_MODEL,
            "secondary": {"base_url": LLM_STUB_BASE_URL, "model": SECONDARY_MODEL},
        },
        "db": {"path": str(base / "wscf.db"), "backend": "sqlite"},
        "media": {"root": str(base / "clips")},
        "server": {"ingest_rate_limit": 0, "known_nodes": []},
        "grading": {
            "mode": spec["grading_mode"],
            "context_window_s": 60,
            "context_prev": 2,
            "context_next": 2,
            "ai_review": {"enabled": False},
            "shadow_ai": {"enabled": False},
            "merge": {"enabled": False},
            "demo_mode": False,
            "queue": {"enabled": False},
        },
        "services": {"mode": str(spec.get("services_mode") or "split"), "disabled": list(spec["disabled"])},
        "push": {"enabled": False},
        "alarm": {"enabled": False},
    }


def write_config_file(config: Dict[str, Any], path: Any) -> Path:
    import yaml

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(yaml.safe_dump(config, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return target


def build_env(config_path: Any, runtime_path: Any, path_name: str = "") -> Dict[str, str]:
    """进程内应用的环境变量（调用前先 clear_isolation_env）。

    legacy 主路径额外设置 WSCF_SERVICE_MODE=legacy：app.service_clients.service_mode()
    只读该环境变量（与 tests/test_decision_paths.py 的 services.mode=legacy 口径一致）。
    """
    env = {
        "WSCF_CONFIG": str(config_path),
        "WSCF_AUTH_DISABLED": "1",
        "WSCF_GRADING_RUNTIME": str(runtime_path),
    }
    spec = PATH_SPECS.get(path_name) or {}
    if str(spec.get("services_mode") or "") == "legacy":
        env["WSCF_SERVICE_MODE"] = "legacy"
    return env


def clear_isolation_env() -> None:
    """清掉可能指向生产/宿主环境的 WSCF_* 变量，保证配置隔离。"""
    for key in ISOLATION_ENV_KEYS:
        os.environ.pop(key, None)


def apply_env(env: Dict[str, str]) -> None:
    clear_isolation_env()
    os.environ.update({str(key): str(value) for key, value in env.items()})


# ---------- 线索读取 / 目标选择 ----------


def read_clues(db_path: Any, node_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """直接读临时 sqlite 的 clues 表（只读证据；不走生产库）。"""
    path = Path(db_path)
    if not path.exists():
        return []
    connection = sqlite3.connect(str(path))
    connection.row_factory = sqlite3.Row
    try:
        sql = "SELECT clue_id, node_id, ts, level, risk_dir, event_ids, explain FROM clues"
        params: List[Any] = []
        if node_id:
            sql += " WHERE node_id=?"
            params.append(node_id)
        sql += " ORDER BY rowid"
        rows: List[Dict[str, Any]] = []
        for row in connection.execute(sql, params):
            explain = row["explain"]
            if isinstance(explain, str):
                try:
                    explain = json.loads(explain)
                except ValueError:
                    explain = {}
            rows.append(
                {
                    "clue_id": row["clue_id"],
                    "node_id": row["node_id"],
                    "ts": row["ts"],
                    "level": row["level"],
                    "risk_dir": row["risk_dir"],
                    "event_ids": parse_event_ids(row["event_ids"]),
                    "explain": explain if isinstance(explain, dict) else {},
                }
            )
        return rows
    finally:
        connection.close()


def select_target_clue(
    rows: Sequence[Dict[str, Any]], event_id: str = "", text: str = ""
) -> Optional[Dict[str, Any]]:
    """按 event_id 优先、explain.raw_text 兜底，选目标句线索（多线索取最严重）。"""
    candidates: List[Dict[str, Any]] = []
    if event_id:
        candidates = [row for row in rows if event_id in (row.get("event_ids") or [])]
    if not candidates and text:
        candidates = [
            row
            for row in rows
            if normalize_text((row.get("explain") or {}).get("raw_text")) == normalize_text(text)
        ]
    if not candidates:
        return None
    return sorted(
        candidates,
        key=lambda row: (int(row.get("level") or 3), str(row.get("clue_id") or "")),
    )[0]


# ---------- 单路径执行 ----------


def flush_context(pipe: Any, session_id: str) -> None:
    """同步驱动慢路径：取消该会话定时器 -> _finalize_context（不走 60s 等待）。"""
    sessions = getattr(pipe, "_ctx_sessions", None)
    lock = getattr(pipe, "_ctx_lock", None)
    timer = None
    if isinstance(sessions, dict):
        if lock is not None:
            with lock:
                session = sessions.get(session_id) or {}
                timer = session.get("timer")
                session["timer"] = None
        else:
            timer = (sessions.get(session_id) or {}).get("timer")
    if timer is not None:
        try:
            timer.cancel()
        except Exception:
            pass
    pipe._finalize_context(session_id)


def drop_session(pipe: Any, session_id: str) -> None:
    sessions = getattr(pipe, "_ctx_sessions", None)
    if not isinstance(sessions, dict):
        return
    lock = getattr(pipe, "_ctx_lock", None)
    if lock is not None:
        with lock:
            sessions.pop(session_id, None)
    else:
        sessions.pop(session_id, None)


def run_path(
    path_name: str,
    cases: Sequence[Dict[str, Any]],
    tmp_dir: Any,
    recorded_rows: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Any]]:
    """跑一条路径的全部用例；返回 ({case_id: result}, path_meta)。"""
    from fastapi.testclient import TestClient

    from app import main as main_mod

    spec = PATH_SPECS[path_name]
    config = build_config(tmp_dir, path_name)
    base = Path(tmp_dir) / path_name
    base.mkdir(parents=True, exist_ok=True)
    config_path = write_config_file(config, base / "config.yaml")
    apply_env(build_env(config_path, base / "grading_runtime.yaml", path_name))
    stub = install_llm_stub()
    started = time.monotonic()
    results: Dict[str, Dict[str, Any]] = {}
    errors = 0
    with TestClient(main_mod.app) as client:
        state = client.app.state.wscf
        pipe = state.pipeline
        if hasattr(pipe, "_schedule_dialog_annotation"):
            pipe._schedule_dialog_annotation = lambda *args, **kwargs: None
        asr = AsrStub()
        pipe.asr = asr
        for case in cases:
            case_id = str(case.get("id"))
            text = normalize_text(case.get("text"))
            node_id = "qa-%s-%s" % (path_name, case_id)
            prevs = [str(item) for item in (case.get("context_prev") or [])]
            target_ts = now_ms() - 1000
            # 上下文 prev 直接写产品 transcripts 表（不经过判级），避免污染会话冷却；
            # 目标句始终走真实 HTTP 入口。
            try:
                for offset, prev in enumerate(prevs):
                    state.db.add_transcript(
                        node_id=node_id,
                        ts=target_ts - (len(prevs) - offset) * 200,
                        text=prev,
                        emotion_label=None,
                        emotion_score=None,
                        emotion_detail=None,
                    )
                evidence = case_evidence(case, (recorded_rows or {}).get(case_id));
                stub.set_case(evidence)
                asr.text = text
                target_eid = "qa-%s-%s" % (path_name, case_id)
                if path_name == "audio":
                    response = client.post(
                        "/v1/audio",
                        json={
                            "audio_b64": make_wav_b64(),
                            "sample_rate": 16000,
                            "channels": 1,
                            "ts_ms": target_ts,
                            "node_id": node_id,
                        },
                    )
                    response_clue_id = None
                else:
                    response = client.post(
                        "/v1/ingest",
                        json={
                            "type": "text",
                            "text": text,
                            "ts_ms": target_ts,
                            "event_id": target_eid,
                            "source": {"node_id": node_id},
                        },
                    )
                    body = response.json()
                    data = body.get("data") if isinstance(body, dict) else None
                    response_clue_id = (
                        data.get("clue_id")
                        if isinstance(data, dict)
                        else (body.get("clue_id") if isinstance(body, dict) else None)
                    )
                if spec["grading_mode"] == "context":
                    flush_context(pipe, node_id)
                rows = read_clues(config["db"]["path"], node_id=node_id)
                target = select_target_clue(rows, target_eid, text)
                result = normalize_result(target)
                result["response_status"] = int(response.status_code)
                result["response_clue_id"] = response_clue_id
                result["clue_count"] = len(rows)
                results[case_id] = result
            except Exception:
                errors += 1
                results[case_id] = {
                    "error": traceback.format_exc(limit=3),
                    "no_clue": True,
                    "level": "none",
                    "risk_dir": "none",
                    "reason_standard": "",
                    "evidence_quote": "",
                    "risk_dirs": [],
                    "degraded_reason": [],
                    "capabilities": {},
                    "rules_only": False,
                    "clue_count": 0,
                }
            finally:
                drop_session(pipe, node_id)
    meta = {
        "path": path_name,
        "grading_mode": spec["grading_mode"],
        "llm_enabled": bool(spec["llm"]),
        "services_mode": str(spec.get("services_mode") or "split"),
        "services_disabled": list(spec["disabled"]),
        "config_path": str(config_path),
        "db_path": str(config["db"]["path"]),
        "cases": len(cases),
        "with_clue": sum(1 for item in results.values() if not item.get("no_clue")),
        "errors": errors,
        "llm_stub_calls": int(getattr(stub, "calls", 0)),
        "asr_stub_calls": int(asr.calls),
        "elapsed_s": round(time.monotonic() - started, 3),
    }
    return results, meta


# ---------- 报告 ----------


def policy_version_audit(
    rows: Sequence[Dict[str, Any]], paths: Sequence[str] = PATHS
) -> Dict[str, Any]:
    """explain.policy_version 全量存在性校验：任一非空线索缺失即 FAIL。"""
    total = 0
    missing: List[Dict[str, Any]] = []
    for row in rows:
        for path_name in paths:
            result = (row.get("paths") or {}).get(path_name) or {}
            if result.get("error") or result.get("no_clue"):
                continue
            total += 1
            if not normalize_text(result.get("policy_version")):
                missing.append(
                    {
                        "id": row.get("id"),
                        "path": path_name,
                        "clue_id": result.get("clue_id"),
                    }
                )
    return {
        "clues_total": total,
        "missing_count": len(missing),
        "missing": missing,
        "ok": not missing,
    }


def build_case_row(
    case: Dict[str, Any], path_results: Dict[str, Dict[str, Any]]
) -> Dict[str, Any]:
    results = {path: path_results.get(path, {}).get(str(case.get("id")), {}) for path in PATHS}
    comparison = compare_path_results(results)
    return {
        "id": case.get("id"),
        "source": case.get("source"),
        "kind": case.get("kind"),
        "expected": case.get("expected"),
        "expect_level": case.get("expect_level"),
        "category": case.get("category"),
        "text": case.get("text"),
        "context_prev": list(case.get("context_prev") or []),
        "paths": results,
        "comparison": comparison,
    }


def build_report(
    cases: Sequence[Dict[str, Any]],
    path_results: Dict[str, Dict[str, Dict[str, Any]]],
    path_meta: Dict[str, Dict[str, Any]],
    case_meta: Dict[str, Any],
    args: Any,
    supplementary: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    rows = [build_case_row(case, path_results) for case in cases]
    metrics = compute_metrics(rows)
    audit = policy_version_audit(rows)
    total = int(metrics["cases_total"] or 0)
    unexplained = int(metrics["unexplained_cases"] or 0)
    adjusted_consistent = max(0, total - unexplained)
    metrics["adjusted_consistent"] = adjusted_consistent
    metrics["adjusted_rate"] = round(adjusted_consistent / total, 6) if total else 0.0
    metrics["policy_version"] = audit
    verdict_reasons: List[str] = []
    strict_rate = float(metrics["strict_all_paths"]["rate"])
    strict_count = int(metrics["strict_all_paths"]["consistent"])
    if strict_count == total:
        verdict_reasons.append("四路径严格一致 %d/%d（100%%）" % (strict_count, total))
    elif unexplained == 0:
        verdict_reasons.append(
            "四路径严格一致 %d/%d（%.2f%%）；其余 %d 例差异全部为 rules_only 无模型证据的"
            "可解释差异（%s），排除后一致率 %.2f%%"
            % (
                strict_count,
                total,
                strict_rate * 100.0,
                int(metrics["explainable_difference_cases"] or 0),
                "、".join(sorted(str(item) for item in (metrics.get("reason_counts") or {}))),
                metrics["adjusted_rate"] * 100.0,
            )
        )
    else:
        verdict_reasons.append(
            "存在 %d 例不可解释差异（ids=%s），排除 explainable 后一致率 %.2f%% < 100%%"
            % (
                unexplained,
                ",".join(str(item) for item in (metrics.get("unexplained_case_ids") or [])),
                metrics["adjusted_rate"] * 100.0,
            )
        )
    if not audit["ok"]:
        verdict_reasons.append(
            "explain.policy_version 缺失 %d 条（示例 ids=%s）"
            % (
                int(audit["missing_count"]),
                ",".join(
                    sorted({str(item.get("id")) for item in audit["missing"][:10]})
                ),
            )
        )
    verdict = "PASS" if (unexplained == 0 and audit["ok"]) else "FAIL"
    top_unexplained = []
    rules_only_mismatches = []
    for row in rows:
        if row["comparison"]["unexplained"]:
            top_unexplained.append(
                {
                    "id": row["id"],
                    "reasons": row["comparison"]["reasons"],
                    "diffs": row["comparison"]["unexplained"][:6],
                }
            )
        pair_diffs = [
            diff
            for diff in row["comparison"]["field_diffs"]
            if {str(diff.get("left")), str(diff.get("right"))} == {"text", "rules_only"}
        ]
        if pair_diffs:
            rules_only_mismatches.append(
                {
                    "id": row["id"],
                    "fields": sorted({str(diff.get("field")) for diff in pair_diffs}),
                    "diffs": pair_diffs,
                }
            )
    top_unexplained = top_unexplained[:10]
    return {
        "schema": SCHEMA,
        "meta": {
            "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "git_head": git_head(),
            "label": args.label or "",
            "command": " ".join(sys.argv),
            "python": sys.version.split()[0],
            "repo_root": str(ROOT),
            "limit": int(args.limit or 0),
            "cases_total": len(cases),
            "paths": list(PATHS),
            "stub_boundary": STUB_BOUNDARY,
            "flush_policy": FLUSH_POLICY,
            "compare_fields": list(FIELDS),
            "allowed_diff_fields": list(ALLOWED_DIFF_FIELDS),
            "comparable_paths": list(COMPARABLE_PATHS),
            "audio_path_policy": (
                "音频路径关闭 aed/kws：/v1/audio 的 event.type=acoustic、trigger=文件名，"
                "pipeline 在无 AED 明细时会用 trigger+score 造 acoustic 证据（conf=0.5），"
                "使音频路径多出候选/线索。契约比较的是同一 text+context+evidence，"
                "声学证据不属于文本路径证据，故四条路径统一关闭 aed/kws，"
                "capabilities/degraded_reason 差异按允许项单列（不参与一致率）。"
            ),
            "recorded_path": str(Path(args.recorded).resolve()) if args.recorded else "",
            "case_files": case_meta,
            "code_provenance": code_provenance(),
        },
        "paths": path_meta,
        "metrics": metrics,
        "verdict": verdict,
        "verdict_reasons": verdict_reasons,
        "supplementary": dict(supplementary or {}),
        "top_unexplained": top_unexplained,
        "rules_only_text_mismatches": rules_only_mismatches,
        "cases": rows,
    };


def write_report(report: Dict[str, Any], path: Any) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(report, ensure_ascii=False, indent=2) + str(chr(10)), encoding="utf-8")
    return target


# ---------- CLI ----------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="判级四路径一致性回放（离线；真实 HTTP 入口 + 产品 pipeline）",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--limit", type=int, default=0, help="只跑前 N 条用例（0=全量 120 条）")
    parser.add_argument("--out", default=str(DEFAULT_OUT), help="输出 JSON 路径")
    parser.add_argument("--regression-cases", default=str(DEFAULT_REGRESSION), help="100 条回归集")
    parser.add_argument("--extra-cases", default=str(DEFAULT_EXTRA), help="20 条新话术")
    parser.add_argument("--recorded", default=str(DEFAULT_RECORDED), help="录制模型输出 JSON（缺失则全部按 expected 生成桩）")
    parser.add_argument("--tmp-dir", default="", help="临时配置/sqlite 目录（默认 data/eval/tmp_run/<时间戳>）")
    parser.add_argument("--label", default="", help="运行标签（如 before/after），写入 meta")
    parser.add_argument(
        "--legacy-per-utterance",
        action="store_true",
        help="额外跑旧 per_utterance 计分链路作补充观察（单列统计，不计入主一致率）",
    )
    parser.add_argument(
        "--strict-exit", action="store_true", help="判定 FAIL（不可解释差异或 policy_version 缺失）时退出码 1"
    )
    return parser


def load_recorded_rows(path: Any) -> Dict[str, Dict[str, Any]]:
    target = Path(path)
    if not target.exists():
        return {}
    payload = json.loads(target.read_text(encoding="utf-8"))
    rows = payload.get("rows") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return {}
    return {str(row.get("id")): row for row in rows if isinstance(row, dict)}


def _run_supplementary_per_utterance(
    cases: Sequence[Dict[str, Any]],
    text_results: Dict[str, Dict[str, Any]],
    tmp_dir: Any,
    recorded_rows: Dict[str, Dict[str, Any]],
) -> Dict[str, Any]:
    """旧 per_utterance 计分链路补充观察：单列统计，不计入主一致率。"""
    print("[replay] 补充观察：per_utterance 旧计分链路（不计入主一致率）...")
    results, meta = run_path(PER_UTTERANCE_PATH, cases, tmp_dir, recorded_rows)
    rows: List[Dict[str, Any]] = []
    field_counts: Dict[str, int] = {}
    differs: List[str] = []
    for case in cases:
        case_id = str(case.get("id"))
        paths = {
            "text": text_results.get(case_id, {}),
            PER_UTTERANCE_PATH: results.get(case_id, {}),
        }
        comparison = compare_path_results(paths, paths=("text", PER_UTTERANCE_PATH))
        if comparison["field_diffs"]:
            differs.append(case_id)
        for diff in comparison["field_diffs"]:
            field = str(diff.get("field"))
            field_counts[field] = field_counts.get(field, 0) + 1
        rows.append(
            {
                "id": case_id,
                "text": case.get("text"),
                "comparison": comparison,
                "paths": paths,
            }
        )
    total = len(cases)
    consistent = total - len(differs)
    data = {
        "note": (
            "旧 per_utterance 计分链路：只做补充观察（text vs per_utterance 四要素），"
            "不计入主一致率；legacy 主口径请看 paths.legacy（services.mode=legacy + context）"
        ),
        "cases_total": total,
        "strict_consistent": consistent,
        "rate": round(consistent / total, 6) if total else 0.0,
        "differs_case_ids": differs,
        "field_mismatch_counts": field_counts,
        "path_meta": meta,
        "cases": rows,
    }
    print(
        "[replay]   per_utterance 补充：text~per_utterance 一致 %d/%d（%.2f%%），差异 %d 例"
        % (consistent, total, data["rate"] * 100.0, len(differs))
    )
    return data


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    saved_env = dict(os.environ)
    supplementary: Dict[str, Any] = {}
    try:
        cases, case_meta = load_cases(args.regression_cases, args.extra_cases)
        problems = validate_cases(cases)
        if problems:
            print("[replay] 用例集契约校验失败：")
            for problem in problems:
                print("  - %s" % problem)
            return 2
        if args.limit and int(args.limit) > 0:
            cases = cases[: int(args.limit)]
        recorded_rows = load_recorded_rows(args.recorded)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        tmp_dir = Path(args.tmp_dir) if args.tmp_dir else (DEFAULT_TMP_DIR / stamp)
        tmp_dir.mkdir(parents=True, exist_ok=True)
        if not recorded_rows:
            print("[replay] 警告：录制输出不存在，全部按 expected 生成桩：%s" % args.recorded)
        path_results: Dict[str, Dict[str, Dict[str, Any]]] = {}
        path_meta: Dict[str, Dict[str, Any]] = {}
        for path_name in PATHS:
            mode_text = PATH_SPECS[path_name].get("services_mode") or "split"
            print(
                "[replay] 运行路径 %s（%d 条；grading.mode=%s services.mode=%s）..."
                % (path_name, len(cases), PATH_SPECS[path_name]["grading_mode"], mode_text)
            )
            results, meta = run_path(path_name, cases, tmp_dir, recorded_rows)
            path_results[path_name] = results
            path_meta[path_name] = meta
            print(
                "[replay]   %s: 有线索 %d/%d，错误 %d，耗时 %.2fs"
                % (path_name, meta["with_clue"], meta["cases"], meta["errors"], meta["elapsed_s"])
            )
        if args.legacy_per_utterance:
            supplementary[PER_UTTERANCE_PATH] = _run_supplementary_per_utterance(
                cases, path_results["text"], tmp_dir, recorded_rows
            )
        report = build_report(
            cases, path_results, path_meta, case_meta, args, supplementary=supplementary
        )
        out_path = write_report(report, args.out)
        metrics = report["metrics"]
        strict_all = metrics["strict_all_paths"]
        strict_three = metrics["strict_three_paths"]
        core_three = metrics["three_paths_core_fields"]
        print(
            "[replay] 四路径严格一致 %d/%d（%.2f%%）；三可比路径严格一致 %d/%d（%.2f%%）；"
            "三路径核心字段(level+risk_dir)一致 %d/%d（%.2f%%）"
            % (
                strict_all["consistent"],
                metrics["cases_total"],
                strict_all["rate"] * 100.0,
                strict_three["consistent"],
                metrics["cases_total"],
                strict_three["rate"] * 100.0,
                core_three["consistent"],
                metrics["cases_total"],
                core_three["rate"] * 100.0,
            )
        )
        print(
            "[replay] 排除可解释差异后的主一致率 %d/%d（%.2f%%）；可解释差异 %d 例，"
            "不可解释差异 %d 例；legacy 差异 %d 例（单列）"
            % (
                metrics["adjusted_consistent"],
                metrics["cases_total"],
                metrics["adjusted_rate"] * 100.0,
                metrics["explainable_difference_cases"],
                metrics["unexplained_cases"],
                metrics["legacy"]["differs_from_text_audio_rules"],
            )
        )
        for pair, item in metrics["pair_rates"].items():
            print(
                "[replay]   %-18s 一致 %d/%d（%.2f%%）"
                % (pair, item["consistent"], item["cases_total"], item["rate"] * 100.0)
            )
        if metrics["reason_counts"]:
            print("[replay] 差异归因：%s" % json.dumps(metrics["reason_counts"], ensure_ascii=False))
        if report["rules_only_text_mismatches"]:
            field_counts: Dict[str, int] = {}
            for item in report["rules_only_text_mismatches"]:
                field_counts[(item.get("fields") or ["?"])[0]] = field_counts.get(
                    (item.get("fields") or ["?"])[0], 0
                ) + 1
            print(
                "[replay] text|rules_only 剩余不一致 %d 条，主字段分布：%s"
                % (
                    len(report["rules_only_text_mismatches"]),
                    json.dumps(field_counts, ensure_ascii=False),
                )
            )
        audit = metrics["policy_version"]
        print(
            "[replay] explain.policy_version 存在性：线索 %d 条，缺失 %d 条；判定=%s"
            % (audit["clues_total"], audit["missing_count"], report["verdict"])
        )
        for reason in report["verdict_reasons"]:
            print("[replay] 判定依据：%s" % reason)
        print("[replay] 报告：%s" % out_path)
        return 1 if (args.strict_exit and report["verdict"] != "PASS") else 0
    finally:
        uninstall_llm_stub()
        os.environ.clear()
        os.environ.update(saved_env)


if __name__ == "__main__":
    raise SystemExit(main())
