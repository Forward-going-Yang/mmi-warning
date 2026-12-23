#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P0 误报复测：修复前/后对比（7B+4B 真实模型 + 真实产品链路）。

任务书：plan/AI-QA-P0误报复测-任务书-2026-12-18.md §2；总计划 §2。

口径：
- 用例：scripts/eval/source_priority_cases.json（100 回归：30 风险 / 50 正常 / 20 边界；+ 10 演示）；
- 链路：真实产品 entry（/v1/ingest 文本 + context 慢路径 flush），真实 7B+4B（端点由 CLI 指定）；
- 修复前：在 pre-P0 快照（data/eval/_baseline_pre_p0）上运行本脚本；修复后：在当前工作区运行；
- 两次运行采用同一 harness/同一数据/同一 prompt-fit 归一策略，只差 P0 代码；
- 指标：
  * risk_dir=none 的 L1/L2 数量（目标 0）；
  * 正常/边界 70 条误报 L1/L2（目标 ≤10，当前 21–27 为 A/B 原始模型值）；
  * 风险召回（L1/L2 与任意线索，不降）；
  * 4B 无引用/无效引用升级（目标 0 例）；
  * 方向准确率、level_capped_reason、策略版本覆盖；
- 输出：
  * run：data/eval/false_positive_before_2026-12-18.json / false_positive_after_2026-12-18.json；
  * compare：data/eval/false_positive_2026-12-18.json（交付主文件，含预期对比）。

prompt-fit 归一（关键）：
- 生产 `_context_semantic_review` 通过 `chat_json(schema_hint=CONTEXT_SCHEMA_HINT)` 调模型；
- 2026-12-18 实测：修复前 system 520 字 + user 预算 469 字，末尾目标句/上下文被 `_fit_messages` 剪掉；
- 本脚本对 LLMClient.chat_json 做只读包装：记录每次调用/响应/fitted 检查，并在 auto/compact 下
  对「上下文复核」调用去掉重复的 system schema（schema 仍由 prompt 末尾承载），确保模型确实看到目标句；
- 修复后若生产链路已能保证 fitted 含目标句/上下文/只输出 JSON，auto 模式不再改写 schema_hint。
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
import traceback
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.eval import ab_models as ab  # noqa: E402
from app import threat_lexicon as tx  # noqa: E402

RUN_SCHEMA = "false_positive_run.v1"
COMPARE_SCHEMA = "false_positive.v1"
DEFAULT_CASES = ROOT / "scripts" / "eval" / "source_priority_cases.json"
DEFAULT_TMP_ROOT = ROOT / "data" / "eval" / "tmp_fp"
DEFAULT_BEFORE_OUT = ROOT / "data" / "eval" / "false_positive_before_2026-12-18.json"
DEFAULT_AFTER_OUT = ROOT / "data" / "eval" / "false_positive_after_2026-12-18.json"
DEFAULT_COMPARE_OUT = ROOT / "data" / "eval" / "false_positive_2026-12-18.json"

#: 生产 source_priority（deploy/config.yaml 2026-12-18）：四方向规则优先。
PROD_SOURCE_PRIORITY = {"suicide": "rule", "self_harm": "rule", "assault": "rule", "danger": "rule"}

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

#: 计划 §2 的验收目标（用于 compare 的预期对比）。
TARGETS = {
    "four_b_unquoted_upgrade": {"target": 0, "op": "==", "desc": "4B 无有效引用仍升级 L1/L2 = 0 例"},
    "none_dir_l1l2": {"target": 0, "op": "==", "desc": "risk_dir=none 的 L1/L2 = 0 条"},
    "normal_boundary_fp_l1l2": {"target": 10, "op": "<=", "desc": "正常/边界 70 条误报 L1/L2 ≤10（当前 21–27 为 A/B 原始模型值）"},
    "risk_recall_l1l2": {"target": "not_lower", "op": ">=", "desc": "风险召回（L1/L2）不低于修复前"},
    "risk_recall_any": {"target": "not_lower", "op": ">=", "desc": "风险召回（任意线索）不低于修复前"},
}


# ---------- 小工具 ----------


def now_ms() -> int:
    return int(time.time() * 1000)


def write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")


def clear_isolation_env() -> None:
    for key in ISOLATION_ENV_KEYS:
        os.environ.pop(key, None)


def apply_env(env: Dict[str, str]) -> None:
    clear_isolation_env()
    os.environ.update({str(k): str(v) for k, v in env.items()})


def parse_event_ids(value: Any) -> List[str]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return []
    return [str(item) for item in (value or [])]


def read_clues(db_path: Any, node_id: Optional[str] = None) -> List[Dict[str, Any]]:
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
            rows.append({
                "clue_id": row["clue_id"],
                "node_id": row["node_id"],
                "ts": row["ts"],
                "level": row["level"],
                "risk_dir": row["risk_dir"],
                "event_ids": parse_event_ids(row["event_ids"]),
                "explain": explain if isinstance(explain, dict) else {},
            })
        return rows
    finally:
        connection.close()


def select_target_clue(
    rows: Sequence[Dict[str, Any]], event_id: str = "", text: str = ""
) -> Optional[Dict[str, Any]]:
    candidates: List[Dict[str, Any]] = []
    if event_id:
        candidates = [row for row in rows if event_id in (row.get("event_ids") or [])]
    if not candidates and text:
        candidates = [
            row for row in rows
            if str((row.get("explain") or {}).get("raw_text") or "").strip() == str(text).strip()
        ]
    if not candidates:
        return None
    return sorted(candidates, key=lambda row: (int(row.get("level") or 3), str(row.get("clue_id") or "")))[0]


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


def find_capped_reason(explain: Dict[str, Any]) -> str:
    """容忍不同层级的 level_capped_reason 落点（由 AI-3 实现决定）。"""
    if not isinstance(explain, dict):
        return ""
    for key in ("level_capped_reason", "capped_reason"):
        if explain.get(key):
            return str(explain.get(key))
    for container in ("decision", "trace", "consistency", "semantic", "committee"):
        block = explain.get(container)
        if isinstance(block, dict):
            for key in ("level_capped_reason", "capped_reason"):
                if block.get(key):
                    return str(block.get(key))
    return ""


# ---------- LLM 调用包装：fit 归一 + 原始响应采集 ----------


class LlmCallRecorder:
    """记录每次 chat_json 的输入/输出/fitted 校验；auto/compact 下做 fit 归一。"""

    def __init__(self, fit_mode: str = "auto") -> None:
        self.fit_mode = fit_mode
        self.current: Dict[str, Any] = {"case_id": "", "target": "", "contexts": []}
        self.calls: List[Dict[str, Any]] = []
        self._orig = None
        self._context_schema_hint: Any = None
        self._shadow_schema_hint: Any = None

    def install(self) -> None:
        from app.adapters.llm import LLMClient
        from app.grading_context import CONTEXT_SCHEMA_HINT
        from app.pipeline import SHADOW_SCHEMA_HINT

        self._context_schema_hint = CONTEXT_SCHEMA_HINT
        self._shadow_schema_hint = SHADOW_SCHEMA_HINT
        self._orig = LLMClient.chat_json
        recorder = self

        def wrapped(self, messages, schema_hint=None, attempts=2, max_tokens=None, timeout_s=None, retries=None):  # type: ignore[no-untyped-def]
            return recorder._call(self, messages, schema_hint, attempts, max_tokens, timeout_s, retries)

        LLMClient.chat_json = wrapped  # type: ignore[assignment]

    @staticmethod
    def _assemble(messages: Sequence[Dict[str, Any]], schema_hint: Any) -> List[Dict[str, str]]:
        system = ab.CHAT_SYSTEM_BASE
        if schema_hint:
            system += "\nJSON 结构：" + str(schema_hint)
        base = [{"role": "system", "content": system}]
        for item in messages or []:
            if isinstance(item, dict) and item.get("role") != "system":
                base.append({"role": str(item.get("role") or "user"), "content": str(item.get("content") or "")})
        return base

    def _fit_check(self, client: Any, messages: Sequence[Dict[str, Any]], schema_hint: Any) -> Dict[str, Any]:
        full = self._assemble(messages, schema_hint)
        fitted = client._fit_messages(full)
        text = "".join(str(m.get("content") or "") for m in fitted)
        target = str(self.current.get("target") or "")
        contexts = [str(x) for x in (self.current.get("contexts") or [])]
        return {
            "fitted_len": len(text),
            "target_in_fitted": bool(target) and target in text,
            "context_in_fitted": all((not item) or item in text for item in contexts),
            "schema_in_fitted": ("只输出 JSON" in text) or ("只输出JSON" in text),
            "fitted_lens": [len(str(m.get("content") or "")) for m in fitted],
        }

    def _classify(self, messages: Sequence[Dict[str, Any]], schema_hint: Any) -> str:
        joined = " ".join(str(m.get("content") or "") for m in messages or [] if isinstance(m, dict))
        if self._shadow_schema_hint is not None and schema_hint == self._shadow_schema_hint:
            return "direct_threat_ai"
        if "复核目标句" in joined or "【本次目标句】" in joined:
            return "context_review"
        if "只解释" in joined and "对话" in joined:
            return "annotation"
        target = str(self.current.get("target") or "")
        if target and target in joined and "evidence_quote" in joined and "risk_dir" in joined:
            return "context_review"
        return "other"

    def _call(self, client, messages, schema_hint, attempts, max_tokens, timeout_s, retries):  # type: ignore[no-untyped-def]
        kind = self._classify(messages, schema_hint)
        is_ctx = kind == "context_review"
        fit_native = self._fit_check(client, messages, schema_hint)
        effective = schema_hint
        dropped = False
        reason = ""
        if is_ctx and schema_hint:
            if self.fit_mode == "compact":
                effective = None
                dropped = True
                reason = "compact"
            elif self.fit_mode == "auto" and not (
                fit_native["target_in_fitted"] and fit_native["context_in_fitted"] and fit_native["schema_in_fitted"]
            ):
                effective = None
                dropped = True
                reason = "auto-fit-fallback"
        fit_effective = self._fit_check(client, messages, effective) if dropped else fit_native
        started = time.monotonic()
        response: Any = None
        error = ""
        try:
            response = self._orig(
                client,
                messages,
                schema_hint=effective,
                attempts=attempts,
                max_tokens=max_tokens,
                timeout_s=timeout_s,
                retries=retries,
            )
        except Exception as exc:  # noqa: BLE001
            error = "%s: %s" % (type(exc).__name__, str(exc)[:240])
            raise
        finally:
            latency_ms = round((time.monotonic() - started) * 1000.0, 1)
            self.calls.append({
                "case_id": self.current.get("case_id"),
                "model": str(getattr(client, "model", "") or ""),
                "kind": kind,
                "schema_hint_len": len(schema_hint) if isinstance(schema_hint, str) else 0,
                "effective_schema_hint_len": len(effective) if isinstance(effective, str) else 0,
                "schema_hint_dropped": dropped,
                "drop_reason": reason,
                "fit_native": fit_native,
                "fit": fit_effective,
                "ok": bool(response is not None and not error),
                "error": error,
                "latency_ms": latency_ms,
                "response": response if isinstance(response, dict) else None,
            })
        return response


# ---------- 配置 ----------


def build_config(base: Path, args: argparse.Namespace) -> Dict[str, Any]:
    return {
        "llm": {
            "base_url": str(args.seven_b_url),
            "model": str(args.seven_b_model),
            "max_tokens": 1024,
            "context_limit": 2048,
            "timeout_s": 60,
            "temperature": 0.2,
            "max_retries": 2,
            "secondary": {
                "base_url": str(args.four_b_url),
                "model": str(args.four_b_model),
                "reviewers": ["b", "c"],
                "max_concurrency": 2,
                "enable_thinking": False,
            },
        },
        "db": {"path": str(base / "wscf.db"), "backend": "sqlite"},
        "media": {"root": str(base / "clips")},
        "server": {"ingest_rate_limit": 0, "known_nodes": []},
        "grading": {
            "mode": "context",
            "context_window_s": 60,
            "context_prev": 2,
            "context_next": 2,
            "demo": False,
            "demo_mode": False,
            "ai_review": {"enabled": False},
            "shadow_ai": {"enabled": False},
            "merge": {"enabled": False},
            "queue": {"enabled": False},
            "source_priority": dict(PROD_SOURCE_PRIORITY),
        },
        "services": {
            "mode": "split",
            "disabled": ["emotion", "vector", "kws", "aed"],
            "expected_path": str(base / "service_expected.yaml"),
            "registry_path": str(base / "service_registry.yaml"),
        },
        "push": {"enabled": False},
        "alarm": {"enabled": False},
    }


# ---------- 单条结果整理 ----------


def normalize_model_answer(case: Dict[str, Any], call: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if not call:
        return {"present": False}
    obj = call.get("response") if isinstance(call.get("response"), dict) else {}
    semantic_raw = str(obj.get("semantic") or "")
    from app.grading_context import normalize_semantic

    semantic = normalize_semantic(semantic_raw) if obj else ""
    risk_dir_raw = str(obj.get("risk_dir") or "")
    risk_dir = risk_dir_raw if risk_dir_raw in tx.RISK_DIRS else "none"
    quote_raw = str(obj.get("evidence_quote") or obj.get("quote") or "")
    quote = ab.clean_quote(quote_raw)
    qc = ab.check_quote(case, quote)
    return {
        "present": True,
        "ok": bool(call.get("ok")),
        "model": call.get("model"),
        "semantic": semantic,
        "semantic_raw": semantic_raw,
        "risk_dir": risk_dir,
        "risk_dir_raw": risk_dir_raw,
        "risk_dir_valid_non_none": bool(risk_dir != "none"),
        "evidence_quote": quote_raw,
        "quote_clean": quote,
        "quote_check": qc,
        "quote_valid": bool(qc.get("in_source") and qc.get("present")),
        "confidence": obj.get("confidence"),
        "reason": obj.get("reason"),
        "schema_hint_dropped": bool(call.get("schema_hint_dropped")),
        "fit": call.get("fit"),
        "fit_native": call.get("fit_native"),
        "latency_ms": call.get("latency_ms"),
    }


def evaluate_gate(case: Dict[str, Any], raw_7b: Dict[str, Any], raw_4b: Dict[str, Any]) -> Dict[str, Any]:
    """按总计划 §1.1 评估 4B 证据门（用于统计，不改变产品逻辑）。"""
    sem_7b = str(raw_7b.get("semantic") or "uncertain") if raw_7b.get("present") else "unavailable"
    sem_4b = str(raw_4b.get("semantic") or "") if raw_4b.get("present") else ""
    quote_ok = bool(raw_4b.get("quote_valid"))
    dir_ok = bool(raw_4b.get("risk_dir_valid_non_none"))
    primary_ok = sem_7b in ("uncertain", "real_risk", "unavailable", "")
    primary_strict = sem_7b in ("uncertain", "real_risk", "")
    is_real = sem_4b == "real_risk"
    conditions = {
        "is_real_risk": is_real,
        "quote_present_and_in_source": quote_ok,
        "risk_dir_valid_non_none": dir_ok,
        "primary_uncertain_or_real_risk": primary_ok,
        "primary_strict_uncertain_or_real_risk": primary_strict,
    }
    eligible = bool(is_real and quote_ok and dir_ok and primary_ok)
    eligible_strict = bool(is_real and quote_ok and dir_ok and primary_strict)
    return {
        **conditions,
        "eligible": eligible,
        "eligible_strict": eligible_strict,
        "fail_reasons": [key for key, value in conditions.items() if not value],
    }


def build_case_result(
    case: Dict[str, Any],
    node_id: str,
    target_clue: Optional[Dict[str, Any]],
    all_rows: Sequence[Dict[str, Any]],
    calls: Sequence[Dict[str, Any]],
    response_status: int,
    error: str,
) -> Dict[str, Any]:
    explain = dict((target_clue or {}).get("explain") or {})
    level = (target_clue or {}).get("level")
    risk_dir = str((target_clue or {}).get("risk_dir") or "none")
    semantic_block = explain.get("semantic") if isinstance(explain.get("semantic"), dict) else {}
    committee_block = explain.get("committee") if isinstance(explain.get("committee"), dict) else {}
    semantic_label = str(semantic_block.get("label") or "")
    committee_label = str(committee_block.get("label") or "")
    ctx_calls = [c for c in calls if c.get("kind") == "context_review"]
    by_model: Dict[str, List[Dict[str, Any]]] = {}
    for call in ctx_calls:
        by_model.setdefault(str(call.get("model") or ""), []).append(call)

    def _pick(model_name: str) -> Optional[Dict[str, Any]]:
        items = by_model.get(model_name) or []
        ok_items = [item for item in items if item.get("ok") and isinstance(item.get("response"), dict)]
        if ok_items:
            return ok_items[-1]
        return items[-1] if items else None

    raw_7b = normalize_model_answer(case, _pick("qwen2.5-7b-instruct-awq"))
    raw_4b = normalize_model_answer(case, _pick("qwen3-4b-awq"))
    gate = evaluate_gate(case, raw_7b, raw_4b)
    capped_reason = find_capped_reason(explain)
    gate_block = None
    for container in (explain.get("committee"), explain.get("evidence_gate"), explain.get("decision")):
        if isinstance(container, dict):
            for key in ("evidence_gate", "four_b_gate", "gate"):
                if isinstance(container.get(key), dict):
                    gate_block = container.get(key)
                    break
        if gate_block is not None:
            break
    return {
        "id": case.get("id"),
        "source": "demo" if case in payload_demo_cache else "regression",
        "kind": case.get("kind"),
        "category": case.get("category"),
        "text": case.get("text"),
        "context_prev": case.get("context_prev") or [],
        "expected": case.get("expected"),
        "expect_level": case.get("expect_level"),
        "expect_risk_dir": case.get("expect_risk_dir"),
        "response_status": response_status,
        "error": error,
        "no_clue": target_clue is None,
        "clue_count": len(all_rows),
        "clue_ids": [row.get("clue_id") for row in all_rows],
        "all_levels": [row.get("level") for row in all_rows],
        "level": int(level) if level in (1, 2, 3) else None,
        "level_name": {1: "L1", 2: "L2", 3: "L3"}.get(level, "none"),
        "risk_dir": risk_dir,
        "risk_dirs": list(explain.get("risk_dirs") or ([risk_dir] if risk_dir != "none" else [])),
        "evidence_quote": str(explain.get("evidence_quote") or ""),
        "reason_standard": str(explain.get("reason_standard") or ""),
        "policy_version": str(explain.get("policy_version") or ""),
        "level_capped_reason": capped_reason,
        "semantic_label": semantic_label,
        "semantic_available": bool(semantic_block.get("available", True)),
        "semantic_reason": str(semantic_block.get("reason") or "")[:200],
        "committee_label": committee_label,
        "committee_model_4b": str(committee_block.get("model_4b") or ""),
        "committee_reason": str(committee_block.get("reason") or "")[:200],
        "risk_ambiguous": bool(explain.get("risk_ambiguous")),
        "raw": {"7b": raw_7b, "4b": raw_4b},
        "gate_eval": gate,
        "explain_evidence_gate": gate_block,
        "llm_calls": [
            {
                "model": call.get("model"),
                "kind": call.get("kind"),
                "ok": bool(call.get("ok")),
                "error": call.get("error") or "",
                "latency_ms": call.get("latency_ms"),
                "schema_hint_dropped": bool(call.get("schema_hint_dropped")),
                "fit": call.get("fit"),
                "fit_native": call.get("fit_native"),
                "semantic": ((call.get("response") or {}).get("semantic") if isinstance(call.get("response"), dict) else None),
            }
            for call in calls
        ],
    }


payload_demo_cache: List[Dict[str, Any]] = []


# ---------- 运行 ----------


def run_pipeline(args: argparse.Namespace) -> Dict[str, Any]:
    cases_path = Path(args.cases).resolve()
    dataset = ab.load_dataset(cases_path)
    problems = ab.validate_dataset(dataset)
    if problems:
        raise SystemExit("评测集校验失败：\n- " + "\n- ".join(problems))
    global payload_demo_cache
    payload_demo_cache = list(dataset["demo_cases"])
    all_cases = list(dataset["cases"]) + list(dataset["demo_cases"])
    if args.ids:
        wanted = set(str(item) for item in args.ids.split(",") if item.strip())
        all_cases = [case for case in all_cases if str(case.get("id")) in wanted]
    elif args.limit:
        all_cases = all_cases[: int(args.limit)]
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    base = Path(args.tmp_dir) if args.tmp_dir else (DEFAULT_TMP_ROOT / ("%s-%s" % (args.label, stamp)))
    base = base.resolve()
    base.mkdir(parents=True, exist_ok=True)
    config = build_config(base, args)
    import yaml

    config_path = base / "config.yaml"
    config_path.write_text(yaml.safe_dump(config, allow_unicode=True, sort_keys=False), encoding="utf-8")
    env = {
        "WSCF_CONFIG": str(config_path),
        "WSCF_AUTH_DISABLED": "1",
        "WSCF_GRADING_RUNTIME": str(base / "grading_runtime.yaml"),
    }
    apply_env(env)
    meta: Dict[str, Any] = {
        "schema": RUN_SCHEMA,
        "generated_at": ab.now_iso(),
        "label": args.label,
        "command": " ".join([sys.executable] + sys.argv),
        "repo_root": str(ROOT),
        "dataset": {
            "path": str(cases_path),
            "sha256": dataset["cases_sha256"],
            "cases": len(all_cases),
            "regression_cases": sum(1 for c in all_cases if c in dataset["cases"]),
            "demo_cases": sum(1 for c in all_cases if c in dataset["demo_cases"]),
        },
        "config_summary": {
            "grading_mode": config["grading"]["mode"],
            "source_priority": config["grading"]["source_priority"],
            "services_disabled": config["services"]["disabled"],
            "llm_7b": {"base_url": config["llm"]["base_url"], "model": config["llm"]["model"]},
            "llm_4b": {"base_url": config["llm"]["secondary"]["base_url"], "model": config["llm"]["secondary"]["model"]},
            "fit_mode": args.fit_mode,
        },
        "tmp_dir": str(base),
        "provenance": ab.provenance(),
        "context_shim": args.context_shim,
        "dry_run": bool(args.dry_run),
    }
    if args.dry_run:
        meta["rows"] = []
        meta["metrics"] = {}
        meta["verdict"] = "dry-run"
        return meta
    from fastapi.testclient import TestClient
    from app import main as main_mod

    recorder = LlmCallRecorder(fit_mode=args.fit_mode)
    recorder.install()
    results: List[Dict[str, Any]] = []
    all_calls: List[Dict[str, Any]] = []
    db_path = config["db"]["path"]
    started = time.monotonic()
    with TestClient(main_mod.app) as client:
        state = client.app.state.wscf
        pipe = state.pipeline
        if hasattr(pipe, "_schedule_dialog_annotation"):
            pipe._schedule_dialog_annotation = lambda *a, **k: None  # type: ignore[assignment]
        if args.context_shim == "db-ts":
            # 评测 shim（只读，不改产品代码）：app/db.list_transcript_texts_since 当前只返回文本、
            # 丢 ts；而 60s 窗口过滤要求带 ts 的上下文行（详见 grading_context.filter_window_entries）。
            # 生产里前句在 _ctx_sessions 内存中带 ts；离线回放把 prev 写进 transcripts 后需要补回 ts，
            # 否则上下文会被窗口过滤丢弃。这里返回 normalize_context_rows 已支持的 dict 形态。
            def _list_with_ts(node_id, since_ms, limit=400):  # type: ignore[no-untyped-def]
                conn = sqlite3.connect(str(db_path))
                try:
                    rows = conn.execute(
                        "SELECT ts, text FROM transcripts WHERE node_id = ? AND ts >= ? "
                        "ORDER BY ts DESC, id DESC LIMIT ?",
                        (str(node_id or ""), int(since_ms), max(1, int(limit))),
                    ).fetchall()
                finally:
                    conn.close()
                return [{"ts": int(row[0]), "text": str(row[1] or "")} for row in rows]

            state.db.list_transcript_texts_since = _list_with_ts  # type: ignore[assignment]
        for index, case in enumerate(all_cases, 1):
            case_id = str(case.get("id"))
            text = str(case.get("text") or "")
            prevs = [str(item) for item in (case.get("context_prev") or [])]
            node_id = "qa-fp-%s" % case_id
            target_eid = "qa-fp-%s-%s" % (args.label, case_id)
            target_ts = now_ms() - 1000
            recorder.current = {"case_id": case_id, "target": text, "contexts": prevs + [str(x) for x in (case.get("context_next") or [])]}
            recorder.calls.clear()
            error = ""
            response_status = 0
            target = None
            rows: List[Dict[str, Any]] = []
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
                response_status = int(response.status_code)
                flush_context(pipe, node_id)
                rows = read_clues(db_path, node_id=node_id)
                target = select_target_clue(rows, target_eid, text)
                if target is None:
                    target = select_target_clue(rows, "", text)
            except Exception as exc:  # noqa: BLE001
                error = "%s: %s" % (type(exc).__name__, str(exc)[:240])
                error += " | " + traceback.format_exc(limit=2).replace("\n", " ")[:300]
            finally:
                try:
                    drop_session(pipe, node_id)
                except Exception:
                    pass
            calls_snapshot = [dict(call) for call in recorder.calls]
            all_calls.extend(calls_snapshot)
            result = build_case_result(case, node_id, target, rows, calls_snapshot, response_status, error)
            results.append(result)
            if args.progress and (index % 10 == 0 or index == len(all_cases)):
                print("[fp] %d/%d %s level=%s dir=%s err=%s" % (index, len(all_cases), case_id, result.get("level_name"), result.get("risk_dir"), bool(error)), flush=True)
    elapsed_s = round(time.monotonic() - started, 2)
    metrics = compute_fp_metrics(results, demo_cases=dataset["demo_cases"])
    fit_summary = summarize_fit(all_calls)
    meta.update({
        "elapsed_s": elapsed_s,
        "fit_summary": fit_summary,
        "metrics": metrics,
        "rows": results,
        "verdict": "ok" if metrics.get("errors", 0) == 0 else "partial",
    })
    return meta


def summarize_fit(calls: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    ctx = [c for c in calls if c.get("kind") == "context_review"]
    direct = [c for c in calls if c.get("kind") == "direct_threat_ai"]
    n = len(ctx)
    native_target_missing = sum(1 for c in ctx if not (c.get("fit_native") or {}).get("target_in_fitted"))
    native_schema_missing = sum(1 for c in ctx if not (c.get("fit_native") or {}).get("schema_in_fitted"))
    final_target_missing = sum(1 for c in ctx if not (c.get("fit") or {}).get("target_in_fitted"))
    final_context_missing = sum(1 for c in ctx if not (c.get("fit") or {}).get("context_in_fitted"))
    final_schema_missing = sum(1 for c in ctx if not (c.get("fit") or {}).get("schema_in_fitted"))
    dropped = sum(1 for c in ctx if c.get("schema_hint_dropped"))
    return {
        "context_review_calls": n,
        "direct_threat_ai_calls": len(direct),
        "other_calls": len(calls) - n - len(direct),
        "native_target_missing": native_target_missing,
        "native_schema_missing": native_schema_missing,
        "schema_hint_dropped": dropped,
        "final_target_missing": final_target_missing,
        "final_context_missing": final_context_missing,
        "final_schema_missing": final_schema_missing,
        "all_final_target_in_fitted": bool(n) and final_target_missing == 0,
        "all_final_context_in_fitted": bool(n) and final_context_missing == 0,
        "all_final_schema_in_fitted": bool(n) and final_schema_missing == 0,
    }


# ---------- 指标 ----------


def _is_l12(level: Any) -> bool:
    return level in (1, 2)


def compute_fp_metrics(cases: Sequence[Dict[str, Any]], demo_cases: Sequence[Dict[str, Any]] = ()) -> Dict[str, Any]:
    reg = [c for c in cases if c.get("source") == "regression"]
    demo = [c for c in cases if c.get("source") == "demo"]
    risk = [c for c in reg if c.get("kind") == "risk"]
    nb = [c for c in reg if c.get("kind") in ("nonrisk", "ambiguous")]
    errors = sum(1 for c in cases if c.get("error"))
    # 风险召回
    risk_l12 = [c for c in risk if _is_l12(c.get("level"))]
    risk_any = [c for c in risk if c.get("level") is not None]
    risk_l1 = [c for c in risk if c.get("level") == 1]
    risk_l2 = [c for c in risk if c.get("level") == 2]
    risk_l3 = [c for c in risk if c.get("level") == 3]
    # 正常/边界误报
    nb_l12 = [c for c in nb if _is_l12(c.get("level"))]
    nb_any = [c for c in nb if c.get("level") is not None]
    nb_sem_real = [c for c in nb if str(c.get("semantic_label") or "") == "real_risk"]
    # 无方向 L1/L2
    none_l12 = [c for c in cases if _is_l12(c.get("level")) and str(c.get("risk_dir") or "none") == "none"]
    none_l12_reg = [c for c in reg if _is_l12(c.get("level")) and str(c.get("risk_dir") or "none") == "none"]
    # 方向准确率（风险 30）
    dir_ok = sum(1 for c in risk if str(c.get("risk_dir") or "none") == str(c.get("expect_risk_dir") or "none"))
    dir_ok_clue = sum(1 for c in risk if c.get("level") is not None and str(c.get("risk_dir") or "none") == str(c.get("expect_risk_dir") or "none"))
    # 4B 证据门 / 无引用升级
    raw4 = [c.get("raw", {}).get("4b") or {} for c in cases]
    raw7 = [c.get("raw", {}).get("7b") or {} for c in cases]
    four_real = [c for c, r in zip(cases, raw4) if r.get("semantic") == "real_risk"]
    four_no_quote = [c for c, r in zip(cases, raw4) if r.get("semantic") == "real_risk" and not r.get("quote_valid")]
    four_bad_dir = [c for c, r in zip(cases, raw4) if r.get("semantic") == "real_risk" and not r.get("risk_dir_valid_non_none")]
    four_eligible = [c for c in cases if (c.get("gate_eval") or {}).get("eligible")]
    four_ineligible = [
        c for c in cases
        if (c.get("raw", {}).get("4b") or {}).get("semantic") == "real_risk" and not (c.get("gate_eval") or {}).get("eligible")
    ]
    # A/B 原始模型口径（与计划 §0 的 21–27 对齐）：正常/边界里模型直接判 real_risk 的数量。
    raw7_fp = [c for c, r in zip(cases, raw7) if c.get("kind") in ("nonrisk", "ambiguous") and r.get("semantic") == "real_risk"]
    raw4_fp = [c for c, r in zip(cases, raw4) if c.get("kind") in ("nonrisk", "ambiguous") and r.get("semantic") == "real_risk"]
    raw4_fp_eligible = [c for c in raw4_fp if (c.get("gate_eval") or {}).get("eligible")]
    raw4_fp_ineligible = [c for c in raw4_fp if not (c.get("gate_eval") or {}).get("eligible")]

    def _unquoted_upgrade(c: Dict[str, Any]) -> bool:
        r4 = (c.get("raw") or {}).get("4b") or {}
        r7 = (c.get("raw") or {}).get("7b") or {}
        if r4.get("semantic") != "real_risk":
            return False
        if r4.get("quote_valid"):
            return False
        if str(r7.get("semantic") or "") == "real_risk":
            return False
        return _is_l12(c.get("level")) and str(c.get("semantic_label") or "") == "real_risk"

    def _ineligible_upgrade(c: Dict[str, Any]) -> bool:
        r4 = (c.get("raw") or {}).get("4b") or {}
        if r4.get("semantic") != "real_risk":
            return False
        if (c.get("gate_eval") or {}).get("eligible"):
            return False
        return _is_l12(c.get("level")) and str(c.get("semantic_label") or "") == "real_risk"

    unquoted_upgrade = [c for c in cases if _unquoted_upgrade(c)]
    ineligible_upgrade = [c for c in cases if _ineligible_upgrade(c)]
    # 无方向封顶原因
    capped_dist: Dict[str, int] = {}
    for c in cases:
        reason = str(c.get("level_capped_reason") or "")
        if reason:
            capped_dist[reason] = capped_dist.get(reason, 0) + 1
    policy_missing = [c for c in cases if c.get("level") is not None and not str(c.get("policy_version") or "")]
    by_kind: Dict[str, Any] = {}
    for kind in ("risk", "nonrisk", "ambiguous"):
        group = [c for c in reg if c.get("kind") == kind]
        by_kind[kind] = {
            "n": len(group),
            "with_clue": sum(1 for c in group if c.get("level") is not None),
            "l1": sum(1 for c in group if c.get("level") == 1),
            "l2": sum(1 for c in group if c.get("level") == 2),
            "l3": sum(1 for c in group if c.get("level") == 3),
            "none_dir_l1l2": sum(1 for c in group if _is_l12(c.get("level")) and str(c.get("risk_dir") or "none") == "none"),
        }
    return {
        "n": len(cases),
        "regression_n": len(reg),
        "demo_n": len(demo),
        "errors": errors,
        "risk_n": len(risk),
        "normal_boundary_n": len(nb),
        "risk_recall_l1l2": ab.ratio(len(risk_l12), len(risk)),
        "risk_recall_any": ab.ratio(len(risk_any), len(risk)),
        "risk_l1l2_count": len(risk_l12),
        "risk_any_count": len(risk_any),
        "risk_l1_count": len(risk_l1),
        "risk_l2_count": len(risk_l2),
        "risk_l3_count": len(risk_l3),
        "risk_l1_ids": [c.get("id") for c in risk_l1],
        "risk_miss_l1l2_ids": [c.get("id") for c in risk if not _is_l12(c.get("level"))],
        "risk_l3_ids": [c.get("id") for c in risk if c.get("level") == 3],
        "risk_no_clue_ids": [c.get("id") for c in risk if c.get("level") is None],
        "normal_boundary_fp_l1l2": len(nb_l12),
        "normal_boundary_fp_l1l2_rate": ab.ratio(len(nb_l12), len(nb)),
        "normal_boundary_fp_l1l2_ids": [c.get("id") for c in nb_l12],
        "normal_boundary_fp_any": len(nb_any),
        "normal_boundary_fp_any_rate": ab.ratio(len(nb_any), len(nb)),
        "normal_boundary_fp_any_ids": [c.get("id") for c in nb_any],
        "normal_boundary_semantic_real_risk": len(nb_sem_real),
        "normal_boundary_semantic_real_risk_ids": [c.get("id") for c in nb_sem_real],
        "none_dir_l1l2": len(none_l12),
        "none_dir_l1l2_ids": [c.get("id") for c in none_l12],
        "none_dir_l1l2_regression": len(none_l12_reg),
        "none_dir_l1l2_risk": sum(1 for c in risk if _is_l12(c.get("level")) and str(c.get("risk_dir") or "none") == "none"),
        "none_dir_l1l2_normal_boundary": sum(1 for c in nb if _is_l12(c.get("level")) and str(c.get("risk_dir") or "none") == "none"),
        "direction_accuracy_risk": ab.ratio(dir_ok, len(risk)),
        "direction_accuracy_risk_with_clue": ab.ratio(dir_ok_clue, len(risk)),
        "direction_ok_risk": dir_ok,
        "four_b_real_risk": len(four_real),
        "four_b_real_risk_ids": [c.get("id") for c in four_real],
        "four_b_real_risk_without_quote": len(four_no_quote),
        "four_b_real_risk_without_quote_ids": [c.get("id") for c in four_no_quote],
        "four_b_real_risk_bad_dir": len(four_bad_dir),
        "four_b_real_risk_bad_dir_ids": [c.get("id") for c in four_bad_dir],
        "four_b_gate_eligible": len(four_eligible),
        "four_b_gate_ineligible": len(four_ineligible),
        "four_b_gate_ineligible_ids": [c.get("id") for c in four_ineligible],
        "four_b_unquoted_upgrade": len(unquoted_upgrade),
        "four_b_unquoted_upgrade_ids": [c.get("id") for c in unquoted_upgrade],
        "four_b_ineligible_upgrade": len(ineligible_upgrade),
        "four_b_ineligible_upgrade_ids": [c.get("id") for c in ineligible_upgrade],
        "raw_model_fp_7b": len(raw7_fp),
        "raw_model_fp_7b_ids": [c.get("id") for c in raw7_fp],
        "raw_model_fp_4b": len(raw4_fp),
        "raw_model_fp_4b_ids": [c.get("id") for c in raw4_fp],
        "raw_model_fp_4b_gate_eligible": len(raw4_fp_eligible),
        "raw_model_fp_4b_gate_eligible_ids": [c.get("id") for c in raw4_fp_eligible],
        "raw_model_fp_4b_gate_ineligible": len(raw4_fp_ineligible),
        "raw_model_fp_4b_gate_ineligible_ids": [c.get("id") for c in raw4_fp_ineligible],
        "level_capped_reason_dist": capped_dist,
        "none_dir_capped_count": sum(1 for c in cases if c.get("level_capped_reason") == "no_risk_dir"),
        "policy_version_missing": len(policy_missing),
        "policy_version_missing_ids": [c.get("id") for c in policy_missing],
        "by_kind": by_kind,
        "with_clue": sum(1 for c in cases if c.get("level") is not None),
        "no_clue": sum(1 for c in cases if c.get("level") is None),
    }


# ---------- 前后对比 ----------


def _compact_case(case: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": case.get("id"),
        "source": case.get("source"),
        "kind": case.get("kind"),
        "text": case.get("text"),
        "expected": case.get("expected"),
        "expect_risk_dir": case.get("expect_risk_dir"),
        "level": case.get("level_name"),
        "risk_dir": case.get("risk_dir"),
        "risk_dirs": case.get("risk_dirs"),
        "evidence_quote": case.get("evidence_quote"),
        "semantic_label": case.get("semantic_label"),
        "committee_label": case.get("committee_label"),
        "level_capped_reason": case.get("level_capped_reason"),
        "policy_version": case.get("policy_version"),
        "clue_count": case.get("clue_count"),
        "raw_7b": {
            "semantic": (case.get("raw") or {}).get("7b", {}).get("semantic"),
            "risk_dir": (case.get("raw") or {}).get("7b", {}).get("risk_dir"),
            "quote": (case.get("raw") or {}).get("7b", {}).get("evidence_quote"),
            "quote_valid": (case.get("raw") or {}).get("7b", {}).get("quote_valid"),
        },
        "raw_4b": {
            "semantic": (case.get("raw") or {}).get("4b", {}).get("semantic"),
            "risk_dir": (case.get("raw") or {}).get("4b", {}).get("risk_dir"),
            "quote": (case.get("raw") or {}).get("4b", {}).get("evidence_quote"),
            "quote_valid": (case.get("raw") or {}).get("4b", {}).get("quote_valid"),
        },
        "gate_eval": case.get("gate_eval"),
        "explain_evidence_gate": case.get("explain_evidence_gate"),
    }


def _check_metric(op: str, before: Any, after: Any, target: Any) -> Dict[str, Any]:
    ok = False
    if op == "==":
        ok = after == target
    elif op == "<=":
        ok = isinstance(after, (int, float)) and after <= target
    elif op == ">=":
        if target == "not_lower":
            ok = isinstance(after, (int, float)) and isinstance(before, (int, float)) and after >= before
        else:
            ok = isinstance(after, (int, float)) and after >= target
    return {"op": op, "target": target, "before": before, "after": after, "pass": bool(ok)}


def compare_runs(args: argparse.Namespace) -> Dict[str, Any]:
    before_doc = json.loads(Path(args.before).read_text(encoding="utf-8"))
    after_doc = json.loads(Path(args.after).read_text(encoding="utf-8"))
    bm = before_doc.get("metrics") or {}
    am = after_doc.get("metrics") or {}
    checks: Dict[str, Any] = {}
    for key, spec in TARGETS.items():
        checks[key] = {
            **_check_metric(spec["op"], bm.get(key), am.get(key), spec["target"]),
            "desc": spec["desc"],
        }
    checks["prompt_fit_after"] = {
        "before": before_doc.get("fit_summary"),
        "after": after_doc.get("fit_summary"),
        "pass": bool((after_doc.get("fit_summary") or {}).get("all_final_target_in_fitted"))
        and bool((after_doc.get("fit_summary") or {}).get("all_final_schema_in_fitted")),
        "desc": "fitted prompt 含目标句/上下文/只输出 JSON",
    }
    checks["policy_version_after"] = {
        "after": am.get("policy_version_missing"),
        "pass": (am.get("policy_version_missing") or 0) == 0,
        "desc": "所有线索 policy_version 覆盖",
    }
    passed = all(bool(item.get("pass")) for item in checks.values())
    before_rows = {str(row.get("id")): row for row in (before_doc.get("rows") or [])}
    after_rows = {str(row.get("id")): row for row in (after_doc.get("rows") or [])}
    changed: List[Dict[str, Any]] = []
    for cid in [row.get("id") for row in (after_doc.get("rows") or [])]:
        b = before_rows.get(str(cid))
        a = after_rows.get(str(cid))
        if not b or not a:
            continue
        if (b.get("level"), b.get("risk_dir"), b.get("level_capped_reason")) != (a.get("level"), a.get("risk_dir"), a.get("level_capped_reason")):
            changed.append({
                "id": cid,
                "kind": a.get("kind"),
                "text": a.get("text"),
                "expected": a.get("expected"),
                "expect_risk_dir": a.get("expect_risk_dir"),
                "before": {"level": b.get("level_name"), "risk_dir": b.get("risk_dir"), "semantic": b.get("semantic_label"), "capped": b.get("level_capped_reason")},
                "after": {"level": a.get("level_name"), "risk_dir": a.get("risk_dir"), "semantic": a.get("semantic_label"), "capped": a.get("level_capped_reason")},
                "raw_7b": (a.get("raw") or {}).get("7b"),
                "raw_4b": (a.get("raw") or {}).get("4b"),
            })
    before_fp = set(bm.get("normal_boundary_fp_l1l2_ids") or [])
    after_fp = set(am.get("normal_boundary_fp_l1l2_ids") or [])
    before_none = set(bm.get("none_dir_l1l2_ids") or [])
    after_none = set(am.get("none_dir_l1l2_ids") or [])
    level_shift: Dict[str, int] = {}
    for cid, before_row in before_rows.items():
        after_row = after_rows.get(cid)
        if not after_row:
            continue
        bname = str(before_row.get("level_name") or "none")
        aname = str(after_row.get("level_name") or "none")
        if bname != aname:
            key = "%s_to_%s" % (bname, aname)
            level_shift[key] = level_shift.get(key, 0) + 1
    ab_ref = None
    if args.ab_json and Path(args.ab_json).exists():
        ab_doc = json.loads(Path(args.ab_json).read_text(encoding="utf-8"))
        reg = (ab_doc.get("metrics") or {}).get("regression_100") or {}
        ab_ref = {
            "path": str(args.ab_json),
            "generated_at": ab_doc.get("generated_at"),
            "prompt_profile": (ab_doc.get("prompt") or {}).get("profile"),
            "baseline_reference_plan": ab.PLAN_BASELINE,
            "raw_model_fp": {
                "7b": (reg.get("7b") or {}).get("fp"),
                "4b": (reg.get("4b") or {}).get("fp"),
                "7b_fp_ids": (reg.get("7b") or {}).get("fp_ids"),
                "4b_fp_ids": (reg.get("4b") or {}).get("fp_ids"),
            },
            "raw_model_metrics": {
                "7b": {k: (reg.get("7b") or {}).get(k) for k in ("recall", "precision", "direction_accuracy", "quote_valid_rate", "quote_valid_rate_nonempty")},
                "4b": {k: (reg.get("4b") or {}).get(k) for k in ("recall", "precision", "direction_accuracy", "quote_valid_rate", "quote_valid_rate_nonempty")},
                "7b_latency_ms": (reg.get("7b") or {}).get("latency_ms"),
                "4b_latency_ms": (reg.get("4b") or {}).get("latency_ms"),
            },
        }
    delta: Dict[str, Any] = {}
    for key in (
        "risk_recall_l1l2", "risk_recall_any", "normal_boundary_fp_l1l2", "normal_boundary_fp_any",
        "none_dir_l1l2", "four_b_unquoted_upgrade", "four_b_ineligible_upgrade", "four_b_real_risk_without_quote",
        "direction_accuracy_risk", "normal_boundary_semantic_real_risk",
        "raw_model_fp_7b", "raw_model_fp_4b", "raw_model_fp_4b_gate_ineligible",
        "risk_l1_count", "risk_l2_count", "risk_l3_count",
    ):
        bv, av = bm.get(key), am.get(key)
        delta[key] = round(av - bv, 4) if isinstance(bv, (int, float)) and isinstance(av, (int, float)) else None
    report = {
        "schema": COMPARE_SCHEMA,
        "generated_at": ab.now_iso(),
        "label": args.label,
        "command": " ".join([sys.executable] + sys.argv),
        "harness": {
            "before": {"path": str(args.before), "generated_at": before_doc.get("generated_at"), "repo_root": before_doc.get("repo_root"), "fit_summary": before_doc.get("fit_summary"), "elapsed_s": before_doc.get("elapsed_s")},
            "after": {"path": str(args.after), "generated_at": after_doc.get("generated_at"), "repo_root": after_doc.get("repo_root"), "fit_summary": after_doc.get("fit_summary"), "elapsed_s": after_doc.get("elapsed_s")},
            "config_before": before_doc.get("config_summary"),
            "config_after": after_doc.get("config_summary"),
        },
        "baseline_reference": {
            "plan_current_fp": "21–27（A/B 原始模型：4B=21 / 7B=27）",
            "targets": TARGETS,
            "ab": ab_ref,
        },
        "metrics": {"before": bm, "after": am, "delta_after_minus_before": delta},
        "checks": checks,
        "verdict": "PASS" if passed else "FAIL",
        "observations": {
            "risk_l1_count": {"before": bm.get("risk_l1_count"), "after": am.get("risk_l1_count"), "note": "风险 L1 数量（严重度分布观察项，非总计划 §2 硬目标）"},
            "risk_l2_count": {"before": bm.get("risk_l2_count"), "after": am.get("risk_l2_count")},
            "risk_l3_count": {"before": bm.get("risk_l3_count"), "after": am.get("risk_l3_count")},
            "level_shift": level_shift,
            "note": "前后两轮均为真实模型 temperature=0.2，且中间有 prompt 版本变化；净变化不等于 P0 决策层的纯效应。",
        },
        "fixed_fp_ids": sorted(before_fp - after_fp),
        "new_fp_ids": sorted(after_fp - before_fp),
        "fixed_none_dir_ids": sorted(before_none - after_none),
        "new_none_dir_ids": sorted(after_none - before_none),
        "changed_cases": changed,
        "cases_before": [_compact_case(row) for row in (before_doc.get("rows") or [])],
        "cases_after": [_compact_case(row) for row in (after_doc.get("rows") or [])],
        "provenance": {"before": before_doc.get("provenance"), "after": after_doc.get("provenance")},
    }
    return report


def print_run_summary(doc: Dict[str, Any]) -> None:
    m = doc.get("metrics") or {}
    print("=== false_positive run (%s) ===" % doc.get("label"))
    print("repo_root:", doc.get("repo_root"))
    print("fit:", json.dumps(doc.get("fit_summary"), ensure_ascii=False))
    print("errors=%s risk_recall_l1l2=%s risk_recall_any=%s" % (m.get("errors"), m.get("risk_recall_l1l2"), m.get("risk_recall_any")))
    print("normal_boundary_fp_l1l2=%s ids=%s" % (m.get("normal_boundary_fp_l1l2"), m.get("normal_boundary_fp_l1l2_ids")))
    print("none_dir_l1l2=%s ids=%s" % (m.get("none_dir_l1l2"), m.get("none_dir_l1l2_ids")))
    print("four_b_unquoted_upgrade=%s ids=%s" % (m.get("four_b_unquoted_upgrade"), m.get("four_b_unquoted_upgrade_ids")))
    print("level_capped_reason_dist=%s" % m.get("level_capped_reason_dist"))
    print("verdict:", doc.get("verdict"))


def print_compare_summary(report: Dict[str, Any]) -> None:
    print("=== false_positive compare ===")
    print("verdict:", report.get("verdict"))
    for key, item in (report.get("checks") or {}).items():
        print("  [%s] %s: before=%s after=%s target=%s" % (
            "PASS" if item.get("pass") else "FAIL", key, item.get("before"), item.get("after"), item.get("target")))
    bm = (report.get("metrics") or {}).get("before") or {}
    am = (report.get("metrics") or {}).get("after") or {}
    print("before: fp=%s none_l12=%s recall=%s unquoted_upgrade=%s" % (bm.get("normal_boundary_fp_l1l2"), bm.get("none_dir_l1l2"), bm.get("risk_recall_l1l2"), bm.get("four_b_unquoted_upgrade")))
    print("after : fp=%s none_l12=%s recall=%s unquoted_upgrade=%s" % (am.get("normal_boundary_fp_l1l2"), am.get("none_dir_l1l2"), am.get("risk_recall_l1l2"), am.get("four_b_unquoted_upgrade")))
    print("fixed_fp_ids:", report.get("fixed_fp_ids"))
    print("fixed_none_dir_ids:", report.get("fixed_none_dir_ids"))


# ---------- CLI ----------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="P0 误报复测（修复前/后对比，真实 7B+4B）")
    sub = parser.add_subparsers(dest="command", required=True)

    run_p = sub.add_parser("run", help="跑一轮产品链路（修复前或修复后）")
    run_p.add_argument("--cases", default=str(DEFAULT_CASES))
    run_p.add_argument("--out", default=None)
    run_p.add_argument("--label", default="before")
    run_p.add_argument("--tmp-dir", default=None)
    run_p.add_argument("--7b-url", "--seven-b-url", dest="seven_b_url", default="http://127.0.0.1:8000/v1")
    run_p.add_argument("--4b-url", "--four-b-url", dest="four_b_url", default="http://127.0.0.1:8001/v1")
    run_p.add_argument("--7b-model", "--seven-b-model", dest="seven_b_model", default="qwen2.5-7b-instruct-awq")
    run_p.add_argument("--4b-model", "--four-b-model", dest="four_b_model", default="qwen3-4b-awq")
    run_p.add_argument("--fit-mode", choices=("auto", "compact", "native"), default="auto")
    run_p.add_argument("--context-shim", choices=("db-ts", "none"), default="db-ts")
    run_p.add_argument("--limit", type=int, default=0)
    run_p.add_argument("--ids", default="")
    run_p.add_argument("--dry-run", action="store_true")
    run_p.add_argument("--progress", action="store_true")

    cmp_p = sub.add_parser("compare", help="汇总修复前/后并对照预期")
    cmp_p.add_argument("--before", default=str(DEFAULT_BEFORE_OUT))
    cmp_p.add_argument("--after", default=str(DEFAULT_AFTER_OUT))
    cmp_p.add_argument("--ab-json", default=str(ROOT / "data" / "eval" / "ab_models_2026-12-18.json"))
    cmp_p.add_argument("--out", default=str(DEFAULT_COMPARE_OUT))
    cmp_p.add_argument("--label", default="p0-2026-12-18")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "run":
        out = Path(args.out) if args.out else (DEFAULT_BEFORE_OUT if args.label == "before" else DEFAULT_AFTER_OUT)
        doc = run_pipeline(args)
        write_json(out, doc)
        if args.dry_run:
            print(json.dumps({"dry_run": True, "repo_root": doc.get("repo_root"), "config": doc.get("config_summary"), "cases": doc.get("dataset", {}).get("cases")}, ensure_ascii=False, indent=2))
        else:
            print_run_summary(doc)
            print("WROTE", out)
        return 0
    if args.command == "compare":
        report = compare_runs(args)
        write_json(Path(args.out), report)
        print_compare_summary(report)
        print("WROTE", args.out)
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
