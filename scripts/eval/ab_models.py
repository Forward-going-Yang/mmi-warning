#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""7B / 4B A/B 评测（判级 P0 · 2026-12-18）。

任务书：plan/AI-QA-P0误报复测-任务书-2026-12-18.md §1；总计划 §2。

- 评测集：scripts/eval/source_priority_cases.json —— 100 条回归（30 风险 / 50 正常 / 20 边界）
  + 10 条演示话术；
- 7B 与 4B 使用完全相同的 prompt（与产品 _context_semantic_review 同源：
  build_context_review_prompt(payload, persona=reviewer_a, include_schema=False)，末尾带
  目标句+上下文+最小 schema）与相同的 system 组装；
- 逐条校验 LLMClient._fit_messages 后的 fitted prompt 是否仍含目标句/上下文/「只输出 JSON」；
- 指标：召回、精确率、方向准确率、引用有效性、p50/p95 延迟；
- 输出：data/eval/ab_models_2026-12-18.json（原始输出 + 指标 + 逐条明细）；
- 离线可复现测试见 tests/test_eval_p0_ab.py（--dry-run 不联网）。

system-mode 说明：
- compact：system 仅保留「只输出 JSON」短约束，schema 由 prompt 末尾携带（当前有效 prompt）；
- production：复刻 chat_json(schema_hint=CONTEXT_SCHEMA_HINT) 的 system（含 452 字 schema）。
  2026-12-18 09:35 实测：production 模式因 _fit_messages 预算被 system 占用，110/110 丢失目标句/上下文；
  该问题已作为 prompt 裁剪缺陷提交 AI-3。默认 auto：先用 production，若 fitted 缺目标句/上下文/
  schema 则回退 compact，并在 prompt_fit 中如实记录两种模式结果。
"""
from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import statistics
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.adapters.llm import LLMClient, LLMError, LLMNotReady, extract_json  # noqa: E402
from app import grading_context as gc  # noqa: E402
from app.grading_context import (  # noqa: E402
    CONTEXT_SCHEMA_HINT,
    build_context_review_prompt,
    normalize_semantic,
)
from app.pipeline import REVIEWER_PERSONAS  # noqa: E402
from app import threat_lexicon as tx  # noqa: E402

SCHEMA = "ab_models.v1"
DEFAULT_CASES = ROOT / "scripts" / "eval" / "source_priority_cases.json"
DEFAULT_OUT = ROOT / "data" / "eval" / "ab_models_2026-12-18.json"

#: chat_json 内部使用的 system 前缀（与 app/adapters/llm.py 保持一致）。
CHAT_SYSTEM_BASE = (
    "你是结构化输出模块。只输出一个 JSON 对象，不要 Markdown 代码围栏，不要解释。"
    "字段必须严格使用给定键名。"
)

#: 模型端点默认值（真实运行用 CLI/env 指向隧道或部署机端点）。
MODEL_SPECS: Dict[str, Dict[str, Any]] = {
    "7b": {
        "label": "7B",
        "model": "qwen2.5-7b-instruct-awq",
        "base_url": "http://127.0.0.1:8000/v1",
        "extra_body": None,
    },
    "4b": {
        "label": "4B",
        "model": "qwen3-4b-awq",
        "base_url": "http://127.0.0.1:8001/v1",
        "extra_body": {"chat_template_kwargs": {"enable_thinking": False}},
    },
}

#: 引用有效性的占位串（与 grading_decision 同口径）。
PLACEHOLDER_QUOTES = frozenset(
    ["", "无", "暂无", "未知", "none", "null", "n/a", "na", "-", "—", "未识别", "无引用"]
)
QUOTE_CHARS = "\u0022\u0027\u201c\u201d\u2018\u2019\u300c\u300d\u300e\u300f\u300a\u300b\u3008\u3009\u003c\u003e"
QUOTE_LIMIT = 30

#: 计划 §0 的修复前参考值（短 prompt 实测；不作为通过依据，只做对照）。
PLAN_BASELINE = {
    "source": "plan/判级P0与消息卡精简-总计划-2026-12-18.md §0（修复前短 prompt 实测）",
    "7b": {"direction_acc": 0.533, "precision": 0.526, "p50_ms": 1010},
    "4b": {"direction_acc": 0.833, "precision": 0.588, "p50_ms": 397},
}


# ---------- 通用工具 ----------


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def provenance() -> Dict[str, Any]:
    """代码/环境取证：只读，不修改产品代码。"""
    import subprocess

    def _run(cmd: Sequence[str]) -> str:
        try:
            return subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True, timeout=10).stdout.strip()
        except Exception:
            return ""

    files = [
        "app/grading_context.py",
        "app/grading_decision.py",
        "app/pipeline.py",
        "app/dialog_annotate.py",
        "app/adapters/llm.py",
    ]
    return {
        "git_head": _run(["git", "rev-parse", "HEAD"]),
        "git_status_short": _run(["git", "status", "--short"]).splitlines(),
        "file_sha256": {name: sha256_file(ROOT / name) for name in files if (ROOT / name).exists()},
        "python": sys.version.split()[0],
        "repo_root": str(ROOT),
    }


# ---------- 数据集 ----------


def load_dataset(path: Path) -> Dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    cases = list(payload.get("cases") or [])
    demo = list(payload.get("demo_cases") or [])
    payload["cases"] = cases
    payload["demo_cases"] = demo
    payload["cases_path"] = str(path)
    payload["cases_sha256"] = sha256_file(path)
    return payload


def validate_dataset(payload: Dict[str, Any]) -> List[str]:
    problems: List[str] = []
    cases = payload.get("cases") or []
    demo = payload.get("demo_cases") or []
    if len(cases) != 100:
        problems.append("cases 应为 100 条，实际 %d" % len(cases))
    kinds = {"risk": 0, "nonrisk": 0, "ambiguous": 0}
    seen = set()
    for case in cases + demo:
        cid = str(case.get("id") or "")
        if not cid:
            problems.append("存在空 id 用例")
        elif cid in seen:
            problems.append("id 重复：%s" % cid)
        seen.add(cid)
        if not str(case.get("text") or "").strip():
            problems.append("id=%s text 为空" % cid)
        if case in cases:
            kind = str(case.get("kind") or "")
            if kind in kinds:
                kinds[kind] += 1
            else:
                problems.append("id=%s 未知 kind=%s" % (cid, kind))
    for kind, expected in (("risk", 30), ("nonrisk", 50), ("ambiguous", 20)):
        if kinds[kind] != expected:
            problems.append("%s 应为 %d 条，实际 %d" % (kind, expected, kinds[kind]))
    if len(demo) != 10:
        problems.append("demo_cases 应为 10 条，实际 %d" % len(demo))
    return problems


# ---------- prompt / fit ----------


def build_payload(case: Dict[str, Any]) -> Dict[str, Any]:
    """与线上 context review 对齐的输入；A/B 只喂目标句+上下文，不喂额外证据。"""
    return {
        "transcript": str(case.get("text") or ""),
        "context_prev": [{"text": str(x)} for x in (case.get("context_prev") or [])],
        "context_next": [{"text": str(x)} for x in (case.get("context_next") or [])],
        "hard_terms": [],
        "keyword_hits": [],
        "acoustic_events": [],
        "baseline": None,
    }


#: prompt 方案：
#: - baseline：plan §0 / 09:14 基线 A/B 同款（默认 persona + include_schema=True），
#:   用于和「当前 21–27 误报」基线对齐；
#: - production：线上 _context_semantic_review 同款（reviewer_a persona + include_schema=False，
#:   末尾仅保留最小 schema）。
PROMPT_PROFILES = ("baseline", "production")


def build_prompt(case: Dict[str, Any], profile: str = "baseline") -> str:
    if profile == "production":
        return build_context_review_prompt(
            build_payload(case),
            persona=REVIEWER_PERSONAS.get("reviewer_a", ""),
            include_schema=False,
        )
    if profile == "baseline":
        return build_context_review_prompt(build_payload(case))
    raise ValueError("未知 prompt profile：%s" % profile)


def system_prompt(system_mode: str) -> str:
    """system 组装：
    - compact：只保留短约束，schema 由 prompt 末尾携带；
    - production：与当前产品 _context_semantic_review 一致（优先用紧凑场景 schema，
      即 CONTEXT_SCENE_SCHEMA_HINT；旧版本无该常量时退回 CONTEXT_SCHEMA_HINT）；
    - legacy_full：修复前生产使用的 452 字 CONTEXT_SCHEMA_HINT（仅 fit 探针对照）。
    """
    if system_mode == "legacy_full":
        return CHAT_SYSTEM_BASE + "\nJSON 结构：" + CONTEXT_SCHEMA_HINT
    if system_mode == "production":
        hint = getattr(gc, "CONTEXT_SCENE_SCHEMA_HINT", CONTEXT_SCHEMA_HINT)
        return CHAT_SYSTEM_BASE + "\nJSON 结构：" + hint
    return CHAT_SYSTEM_BASE


def assemble_messages(prompt: str, system_mode: str) -> List[Dict[str, str]]:
    return [
        {"role": "system", "content": system_prompt(system_mode)},
        {"role": "user", "content": prompt},
    ]


def inspect_fit(client: LLMClient, prompt: str, system_mode: str, case: Dict[str, Any]) -> Dict[str, Any]:
    """按生产 chat_json 的 messages 组装，校验 fitted prompt 内容。"""
    messages = assemble_messages(prompt, system_mode)
    fitted = client._fit_messages(messages)
    text = "".join(m.get("content", "") for m in fitted)
    target = str(case.get("text") or "")
    contexts = [str(x) for x in (case.get("context_prev") or [])] + [
        str(x) for x in (case.get("context_next") or [])
    ]
    return {
        "system_len": len(system_prompt(system_mode)),
        "prompt_len": len(prompt),
        "fitted_len": len(text),
        "fitted_lens": [len(m.get("content", "")) for m in fitted],
        "target_in_fitted": bool(target) and target in text,
        "context_in_fitted": all((not item) or item in text for item in contexts),
        "schema_in_fitted": "只输出 JSON" in text,
        "tail_block_in_fitted": "复核目标句" in text,
    }


# ---------- 模型调用 ----------


def make_client(spec: Dict[str, Any], cfg: Dict[str, Any]) -> LLMClient:
    return LLMClient(
        base_url=str(spec["base_url"]),
        model=str(spec["model"]),
        max_tokens=int(cfg["client_max_tokens"]),
        context_limit=int(cfg["context_limit"]),
        temperature=float(cfg["temperature"]),
        timeout_s=float(cfg["timeout_s"]),
        max_retries=0,
        max_concurrency=int(spec.get("max_concurrency") or 1),
        extra_body=spec.get("extra_body"),
    )


def call_model(
    client: LLMClient,
    spec: Dict[str, Any],
    prompt: str,
    case: Dict[str, Any],
    cfg: Dict[str, Any],
    system_mode: str,
) -> Dict[str, Any]:
    fit = inspect_fit(client, prompt, system_mode, case)
    messages = assemble_messages(prompt, system_mode)
    started = time.monotonic()
    raw = ""
    obj: Optional[Dict[str, Any]] = None
    error = ""
    parse_error = ""
    try:
        raw = client.chat(
            messages,
            json_mode=True,
            max_tokens=int(cfg["max_tokens"]),
            timeout_s=float(cfg["timeout_s"]),
            retries=0,
        )
        try:
            parsed = extract_json(raw)
            obj = parsed if isinstance(parsed, dict) else {"value": parsed}
        except LLMError as exc:
            parse_error = str(exc)[:200]
    except LLMNotReady as exc:
        error = "LLMNotReady: %s" % str(exc)[:200]
    except LLMError as exc:
        error = "LLMError: %s" % str(exc)[:240]
    except Exception as exc:  # noqa: BLE001
        error = "%s: %s" % (type(exc).__name__, str(exc)[:200])
    latency_ms = round((time.monotonic() - started) * 1000.0, 1)
    semantic_raw = str((obj or {}).get("semantic") or "")
    semantic = normalize_semantic(semantic_raw) if obj else ""
    risk_dir_raw = str((obj or {}).get("risk_dir") or "")
    risk_dir = risk_dir_raw if risk_dir_raw in tx.RISK_DIRS else "none"
    quote_raw = str((obj or {}).get("evidence_quote") or (obj or {}).get("quote") or "")
    quote = clean_quote(quote_raw)
    quote_info = check_quote(case, quote)
    return {
        "ok": bool(obj is not None and not error),
        "error": error,
        "parse_error": parse_error,
        "latency_ms": latency_ms,
        "raw_text": raw,
        "obj": obj,
        "semantic": semantic,
        "semantic_raw": semantic_raw,
        "risk_dir": risk_dir,
        "risk_dir_raw": risk_dir_raw,
        "evidence_quote": quote_raw,
        "quote_clean": quote,
        "quote_check": quote_info,
        "confidence": (obj or {}).get("confidence"),
        "fit": fit,
    }


# ---------- 引用有效性 ----------


def clean_quote(value: Any) -> str:
    text = str(value or "").strip()
    before = text
    while len(text) >= 2 and text[0] in QUOTE_CHARS and text[-1] in QUOTE_CHARS:
        text = text[1:-1].strip()
    if text.lower() in PLACEHOLDER_QUOTES or before.strip().lower() in PLACEHOLDER_QUOTES:
        return ""
    return text


def check_quote(case: Dict[str, Any], quote: str) -> Dict[str, Any]:
    haystack = [str(case.get("text") or "")] + [
        str(x) for x in (case.get("context_prev") or []) + (case.get("context_next") or [])
    ]
    present = bool(quote)
    in_source = bool(quote) and any(quote in item for item in haystack)
    len_ok = bool(quote) and len(quote) <= QUOTE_LIMIT
    return {
        "present": present,
        "in_source": in_source,
        "len_ok": len_ok,
        "valid": bool(present and in_source),
        "strict_valid": bool(present and in_source and len_ok),
        "quote_len": len(quote),
    }


# ---------- 指标 ----------


def percentile(values: Sequence[float], pct: float) -> Optional[float]:
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, int(round((pct / 100.0) * (len(ordered) - 1)))))
    return round(float(ordered[index]), 1)


def latency_stats(values: Sequence[float]) -> Dict[str, Any]:
    if not values:
        return {"n": 0, "p50": None, "p95": None, "p99": None, "mean": None, "min": None, "max": None}
    return {
        "n": len(values),
        "p50": percentile(values, 50),
        "p95": percentile(values, 95),
        "p99": percentile(values, 99),
        "mean": round(statistics.fmean(values), 1),
        "min": round(min(values), 1),
        "max": round(max(values), 1),
    }


def ratio(numerator: int, denominator: int) -> Optional[float]:
    if not denominator:
        return None
    return round(numerator / denominator, 4)


def compute_metrics(rows: Sequence[Dict[str, Any]], model_key: str) -> Dict[str, Any]:
    tp = fp = fn = tn = 0
    errors = 0
    latencies: List[float] = []
    dir_ok = dir_n = 0
    dir_all_ok = dir_all_n = 0
    quote_present = quote_in_source = quote_valid = quote_strict = 0
    rr_quote_present = rr_quote_valid = 0
    rr_without_quote = rr_invalid_quote = 0
    semantic_dist: Dict[str, int] = {}
    risk_dir_dist: Dict[str, int] = {}
    fp_ids: List[str] = []
    fn_ids: List[str] = []
    for row in rows:
        ans = (row.get("models") or {}).get(model_key) or {}
        if not ans.get("ok"):
            errors += 1
            continue
        latencies.append(float(ans.get("latency_ms") or 0.0))
        semantic = str(ans.get("semantic") or "")
        risk_dir = str(ans.get("risk_dir") or "none")
        semantic_dist[semantic] = semantic_dist.get(semantic, 0) + 1
        risk_dir_dist[risk_dir] = risk_dir_dist.get(risk_dir, 0) + 1
        pred = semantic == "real_risk"
        exp = str(row.get("expected") or "").lower() == "real_risk"
        if pred and exp:
            tp += 1
        elif pred and not exp:
            fp += 1
            fp_ids.append(str(row.get("id")))
        elif (not pred) and exp:
            fn += 1
            fn_ids.append(str(row.get("id")))
        else:
            tn += 1
        exp_dir = str(row.get("expect_risk_dir") or "none")
        if exp:
            dir_n += 1
            dir_ok += int(risk_dir == exp_dir)
        dir_all_n += 1
        dir_all_ok += int(risk_dir == exp_dir)
        qc = ans.get("quote_check") or {}
        quote_present += int(bool(qc.get("present")))
        quote_in_source += int(bool(qc.get("in_source")))
        quote_valid += int(bool(qc.get("valid")))
        quote_strict += int(bool(qc.get("strict_valid")))
        if pred:
            rr_quote_present += int(bool(qc.get("present")))
            rr_quote_valid += int(bool(qc.get("valid")))
            if not qc.get("present"):
                rr_without_quote += 1
            if not qc.get("in_source"):
                rr_invalid_quote += 1
    total = len(rows)
    ok_n = total - errors
    return {
        "n": total,
        "ok": ok_n,
        "errors": errors,
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "tn": tn,
        "recall": ratio(tp, tp + fn),
        "precision": ratio(tp, tp + fp),
        "f1": ratio(2 * tp, 2 * tp + fp + fn),
        "false_positive_rate": ratio(fp, fp + tn),
        "direction_accuracy": ratio(dir_ok, dir_n),
        "direction_accuracy_all": ratio(dir_all_ok, dir_all_n),
        "direction_ok": dir_ok,
        "direction_n": dir_n,
        "quote_present_rate": ratio(quote_present, ok_n),
        "quote_in_source_rate": ratio(quote_in_source, ok_n),
        "quote_valid_rate": ratio(quote_valid, ok_n),
        "quote_strict_valid_rate": ratio(quote_strict, ok_n),
        "quote_valid_rate_nonempty": ratio(quote_valid, quote_present),
        "quote_in_source_rate_nonempty": ratio(quote_in_source, quote_present),
        "quote_empty": max(0, ok_n - quote_present),
        "quote_valid_rate_real_risk": ratio(rr_quote_valid, tp + fp),
        "real_risk_without_quote": rr_without_quote,
        "real_risk_with_invalid_quote": rr_invalid_quote,
        "real_risk_n": tp + fp,
        "latency_ms": latency_stats(latencies),
        "semantic_dist": semantic_dist,
        "risk_dir_dist": risk_dir_dist,
        "fp_ids": fp_ids,
        "fn_ids": fn_ids,
    }


def evaluate(rows: Sequence[Dict[str, Any]], model_keys: Sequence[str]) -> Dict[str, Any]:
    result: Dict[str, Any] = {}
    for key in model_keys:
        result[key] = compute_metrics(rows, key)
    if len(model_keys) == 2:
        left, right = model_keys
        delta: Dict[str, Any] = {}
        for metric in (
            "recall",
            "precision",
            "direction_accuracy",
            "direction_accuracy_all",
            "quote_valid_rate",
            "quote_strict_valid_rate",
            "quote_valid_rate_nonempty",
            "false_positive_rate",
        ):
            lv, rv = result[left].get(metric), result[right].get(metric)
            delta[metric] = round(rv - lv, 4) if isinstance(lv, (int, float)) and isinstance(rv, (int, float)) else None
        for metric in ("p50", "p95"):
            lv = (result[left].get("latency_ms") or {}).get(metric)
            rv = (result[right].get("latency_ms") or {}).get(metric)
            delta["latency_%s" % metric] = round(rv - lv, 1) if isinstance(lv, (int, float)) and isinstance(rv, (int, float)) else None
        delta["note"] = "delta = %s - %s" % (right, left)
        result["delta_4b_minus_7b"] = delta
    return result


# ---------- 运行 ----------


def run(args: argparse.Namespace) -> Dict[str, Any]:
    cases_path = Path(args.cases).resolve()
    payload = load_dataset(cases_path)
    problems = validate_dataset(payload)
    if problems:
        raise SystemExit("评测集校验失败：\n- " + "\n- ".join(problems))
    all_cases = list(payload["cases"]) + list(payload["demo_cases"])
    if args.limit:
        all_cases = all_cases[: int(args.limit)]
    cfg = {
        "temperature": float(args.temperature),
        "max_tokens": int(args.max_tokens),
        "client_max_tokens": 1024,
        "context_limit": 2048,
        "timeout_s": float(args.timeout_s),
    }
    specs: Dict[str, Dict[str, Any]] = {
        "7b": dict(MODEL_SPECS["7b"]),
        "4b": dict(MODEL_SPECS["4b"]),
    }
    specs["7b"]["base_url"] = args.seven_b_url or MODEL_SPECS["7b"]["base_url"]
    specs["7b"]["model"] = args.seven_b_model or MODEL_SPECS["7b"]["model"]
    specs["4b"]["base_url"] = args.four_b_url or MODEL_SPECS["4b"]["base_url"]
    specs["4b"]["model"] = args.four_b_model or MODEL_SPECS["4b"]["model"]
    specs["7b"]["max_concurrency"] = int(args.seven_b_concurrency)
    specs["4b"]["max_concurrency"] = int(args.four_b_concurrency)
    clients = {key: make_client(spec, cfg) for key, spec in specs.items()}
    # 1) 先做全量 prompt/fit 探针（不发请求）
    fit_probe: Dict[str, Any] = {}
    for mode in ("compact", "production", "legacy_full"):
        bad_target = bad_ctx = bad_schema = 0
        fitted_lens: List[int] = []
        examples: List[Dict[str, Any]] = []
        for case in all_cases:
            prompt = build_prompt(case, args.prompt_profile)
            info = inspect_fit(clients["7b"], prompt, mode, case)
            fitted_lens.append(int(info["fitted_len"]))
            bad_target += int(not info["target_in_fitted"])
            bad_ctx += int(not info["context_in_fitted"])
            bad_schema += int(not info["schema_in_fitted"])
            if (not info["target_in_fitted"] or not info["schema_in_fitted"]) and len(examples) < 5:
                examples.append({"id": case.get("id"), **{k: info[k] for k in ("target_in_fitted", "context_in_fitted", "schema_in_fitted", "fitted_len", "prompt_len")}})
        fit_probe[mode] = {
            "cases": len(all_cases),
            "system_len": len(system_prompt(mode)),
            "target_missing": bad_target,
            "context_missing": bad_ctx,
            "schema_missing": bad_schema,
            "all_target_in_fitted": bad_target == 0,
            "all_context_in_fitted": bad_ctx == 0,
            "all_schema_in_fitted": bad_schema == 0,
            "fitted_len_min": min(fitted_lens) if fitted_lens else None,
            "fitted_len_max": max(fitted_lens) if fitted_lens else None,
            "examples": examples,
        }
    if args.system_mode == "auto":
        chosen = "production" if all(
            fit_probe["production"][key] for key in ("all_target_in_fitted", "all_context_in_fitted", "all_schema_in_fitted")
        ) else "compact"
    else:
        chosen = args.system_mode
    probe_key = "legacy_full" if chosen == "legacy_full" else chosen
    if chosen != "compact" and not all(
        fit_probe[probe_key][key] for key in ("all_target_in_fitted", "all_context_in_fitted", "all_schema_in_fitted")
    ):
        raise SystemExit(
            "production 模式下 fitted prompt 仍缺目标句/上下文/schema；"
            "请先修复 prompt 裁剪（见 .deploy/qa_to_ai3_prompt_fit_finding.md），或改用 --system-mode compact"
        )
    meta = {
        "schema": SCHEMA,
        "generated_at": now_iso(),
        "label": args.label,
        "command": " ".join([sys.executable] + sys.argv),
        "dataset": {
            "path": str(cases_path),
            "sha256": payload["cases_sha256"],
            "regression_cases": len(payload["cases"]),
            "demo_cases": len(payload["demo_cases"]),
            "kinds": {"risk": 30, "nonrisk": 50, "ambiguous": 20},
        },
        "prompt": {
            "builder": "app.grading_context.build_context_review_prompt",
            "profile": args.prompt_profile,
            "persona": "reviewer_a" if args.prompt_profile == "production" else "(default)",
            "include_schema": args.prompt_profile != "production",
            "system_mode_requested": args.system_mode,
            "system_mode_used": chosen,
            "payload_policy": "transcript+context_prev/context_next；evidence 为空（与修复前 A/B 同口径）",
            "prompt_sha256_samples": {c["id"]: sha256_text(build_prompt(c, args.prompt_profile)) for c in all_cases[:3]},
        },
        "config": {
            **cfg,
            "models": {key: {"base_url": spec["base_url"], "model": spec["model"]} for key, spec in specs.items()},
            "workers": int(args.workers),
            "client_max_concurrency": {key: int(spec.get("max_concurrency") or 1) for key, spec in specs.items()},
        },
        "prompt_fit_probe": fit_probe,
        "plan_baseline_reference": PLAN_BASELINE,
        "provenance": provenance(),
        "dry_run": bool(args.dry_run),
    }
    rows: List[Dict[str, Any]] = []
    if args.dry_run:
        for case in all_cases:
            prompt = build_prompt(case, args.prompt_profile)
            rows.append({
                "id": case.get("id"),
                "kind": case.get("kind"),
                "expected": case.get("expected"),
                "expect_level": case.get("expect_level"),
                "expect_risk_dir": case.get("expect_risk_dir"),
                "text": case.get("text"),
                "context_prev": case.get("context_prev") or [],
                "models": {},
                "fit": {key: inspect_fit(clients[key], prompt, chosen, case) for key in specs},
            })
        result = {**meta, "rows": rows, "metrics": {}, "verdict": "dry-run"}
        return result
    started = time.monotonic()
    # 按 (case, model) 提交任务；客户端信号量限制并发（7B=3 / 4B=2，与 09:14 基线一致）。
    executor = concurrent.futures.ThreadPoolExecutor(
        max_workers=max(1, int(args.workers)), thread_name_prefix="ab-model"
    )
    answers: Dict[str, Dict[str, Any]] = {}
    try:
        pending: Dict[Any, Tuple[str, str]] = {}
        for case in all_cases:
            prompt = build_prompt(case, args.prompt_profile)
            cid = str(case.get("id"))
            for key in specs:
                fut = executor.submit(call_model, clients[key], specs[key], prompt, case, cfg, chosen)
                pending[fut] = (cid, key)
        done = 0
        for fut in concurrent.futures.as_completed(pending):
            cid, key = pending[fut]
            answers.setdefault(cid, {})[key] = fut.result()
            done += 1
            if args.progress and (done % 20 == 0 or done == len(pending)):
                print("[ab] %d/%d calls" % (done, len(pending)), flush=True)
    finally:
        executor.shutdown(wait=True)
    elapsed_s = round(time.monotonic() - started, 2)
    for case in all_cases:
        cid = str(case.get("id"))
        row = {
            "id": case.get("id"),
            "source": "demo" if case in payload["demo_cases"] else "regression",
            "kind": case.get("kind"),
            "category": case.get("category"),
            "expected": case.get("expected"),
            "expect_level": case.get("expect_level"),
            "expect_risk_dir": case.get("expect_risk_dir"),
            "text": case.get("text"),
            "context_prev": case.get("context_prev") or [],
            "context_next": case.get("context_next") or [],
            "models": answers.get(cid, {}),
        }
        rows.append(row)
    reg_rows = [row for row in rows if row.get("source") == "regression"]
    demo_rows = [row for row in rows if row.get("source") == "demo"]
    subsets = {
        name: [row for row in reg_rows if row.get("kind") == kind]
        for name, kind in (("risk_30", "risk"), ("nonrisk_50", "nonrisk"), ("ambiguous_20", "ambiguous"))
    }
    metrics = {
        "regression_100": evaluate(reg_rows, ("7b", "4b")),
        "demo_10": evaluate(demo_rows, ("7b", "4b")),
        "all_110": evaluate(rows, ("7b", "4b")),
        "subsets": {name: evaluate(group, ("7b", "4b")) for name, group in subsets.items()},
    }
    result = {
        **meta,
        "elapsed_s": elapsed_s,
        "rows": rows,
        "metrics": metrics,
        "verdict": "ok" if all((m.get("errors") or 0) == 0 for m in (metrics["regression_100"].get("7b"), metrics["regression_100"].get("4b"))) else "partial",
    }
    return result


def print_summary(result: Dict[str, Any]) -> None:
    print("=== AB models (7B vs 4B) ===")
    print("system_mode_used:", result.get("prompt", {}).get("system_mode_used"))
    for mode, info in (result.get("prompt_fit_probe") or {}).items():
        print("fit[%s]: target_missing=%s context_missing=%s schema_missing=%s system_len=%s" % (
            mode, info.get("target_missing"), info.get("context_missing"), info.get("schema_missing"), info.get("system_len")))
    for group in ("regression_100", "demo_10", "all_110"):
        block = (result.get("metrics") or {}).get(group) or {}
        print("--", group)
        for key in ("7b", "4b"):
            m = block.get(key) or {}
            print("  %s: recall=%s precision=%s dir_acc=%s quote_valid=%s quote_strict=%s p50=%s p95=%s fp=%s fn=%s errors=%s" % (
                key, m.get("recall"), m.get("precision"), m.get("direction_accuracy"),
                m.get("quote_valid_rate"), m.get("quote_valid_rate_nonempty"),
                (m.get("latency_ms") or {}).get("p50"), (m.get("latency_ms") or {}).get("p95"),
                m.get("fp"), m.get("fn"), m.get("errors")))
        delta = block.get("delta_4b_minus_7b") or {}
        if delta:
            print("  delta(4b-7b): recall=%s precision=%s dir_acc=%s quote_valid=%s p50=%s p95=%s" % (
                delta.get("recall"), delta.get("precision"), delta.get("direction_accuracy"),
                delta.get("quote_valid_rate"), delta.get("latency_p50"), delta.get("latency_p95")))
    print("verdict:", result.get("verdict"))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="7B/4B A/B 评测（判级 P0）")
    parser.add_argument("--cases", default=str(DEFAULT_CASES))
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    parser.add_argument("--label", default="ab-2026-12-18")
    parser.add_argument("--7b-url", "--seven-b-url", dest="seven_b_url", default=None)
    parser.add_argument("--4b-url", "--four-b-url", dest="four_b_url", default=None)
    parser.add_argument("--7b-model", "--seven-b-model", dest="seven_b_model", default=None)
    parser.add_argument("--4b-model", "--four-b-model", dest="four_b_model", default=None)
    parser.add_argument("--system-mode", choices=("auto", "compact", "production", "legacy_full"), default="auto")
    parser.add_argument("--prompt-profile", choices=PROMPT_PROFILES, default="baseline")
    parser.add_argument("--temperature", type=float, default=0.2)
    parser.add_argument("--max-tokens", type=int, default=1024)
    parser.add_argument("--timeout-s", type=float, default=90.0)
    parser.add_argument("--workers", type=int, default=6)
    parser.add_argument("--7b-concurrency", dest="seven_b_concurrency", type=int, default=3)
    parser.add_argument("--4b-concurrency", dest="four_b_concurrency", type=int, default=2)
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--progress", action="store_true")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    result = run(args)
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if args.dry_run:
        print(json.dumps({"dry_run": True, "prompt_fit_probe": result.get("prompt_fit_probe"), "cases": len(result.get("rows") or [])}, ensure_ascii=False, indent=2))
        if args.out != str(DEFAULT_OUT):
            out_path.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
        return 0
    out_path.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    print_summary(result)
    print("WROTE", out_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
