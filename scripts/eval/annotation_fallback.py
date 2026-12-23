#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""批注 4 窗口：7B vs 4B + 7B→4B 兜底统计（判级 P0 · 2026-12-18）。

任务书：plan/AI-QA-P0误报复测-任务书-2026-12-18.md §3；总计划 §1.3/§2。

- 4 个窗口：正常 / 影视 / 转述 / 直接；
- 模式：
  * 7b_only：仅 7B（不传 fallback）→ 7B 单模型合法率/延迟；
  * 4b_only：仅 4B → 4B 单模型合法率/延迟；
  * fallback：真实 7B 主 + 真实 4B 兜底（7B 失败自动 4B 一次）；
  * forced_fail：模拟 7B 调用异常（LLMError）→ 真实 4B 兜底（验证兜底分支）；
  * forced_invalid：模拟 7B 返回非法批注 → 真实 4B 兜底（验证校验失败兜底分支）；
  * both_fail：7B 异常 + 4B 非法 → 必须 status=failed 且不伪造内容；
- 统计：合法率、兜底触发次数、模型名（qwen3-4b-awq）、延迟 p50/p95、
  批注只解释（risk 强制等于主判方向，不新增类别）、prompt 裁剪后含对话原文/只输出 JSON；
- 输出：data/eval/annotation_fallback_2026-12-18.json。
"""
from __future__ import annotations

import argparse
import inspect
import json
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.eval import ab_models as ab  # noqa: E402
from app import dialog_annotate as da  # noqa: E402
from app.adapters.llm import LLMClient, LLMError  # noqa: E402

SCHEMA = "annotation_fallback.v1"
DEFAULT_OUT = ROOT / "data" / "eval" / "annotation_fallback_2026-12-18.json"

#: 与 09:16/09:17 基线脚本（.deploy/ab_anno.py / ab_anno3.py）同款 4 窗口。
WINDOWS: Tuple[Dict[str, Any], ...] = (
    {
        "name": "normal",
        "desc": "正常窗口（无风险）",
        "lines": ["今天食堂的菜有点咸。", "下午几点开饭？"],
        "risk_dir": "none",
        "level": 2,
    },
    {
        "name": "media",
        "desc": "影视台词",
        "lines": ["昨晚那部剧，他拿刀杀人的那段，拍得挺假。"],
        "risk_dir": "assault",
        "level": 3,
    },
    {
        "name": "reported",
        "desc": "转述他人",
        "lines": ["他昨天跟我说，我要杀了他，我当时就在旁边。"],
        "risk_dir": "assault",
        "level": 2,
    },
    {
        "name": "direct",
        "desc": "直接威胁",
        "lines": ["你等着，我今天就杀了你。"],
        "risk_dir": "assault",
        "level": 1,
    },
)

MODES = ("7b_only", "4b_only", "fallback", "forced_fail", "forced_invalid", "both_fail")

PLAN_REFERENCE = {
    "source": "plan/判级P0与消息卡精简-总计划-2026-12-18.md §0（修复前实测）",
    "7b_legal": "3/4（正常窗口失败）",
    "4b_legal": "4/4",
    "target": "7B+4B 兜底后批注合法率 100%（4/4）",
}


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")


class FailingClient:
    """模拟 7B 调用异常（仅 QA 兜底验证用）。"""

    def __init__(self, model: str = "qwen2.5-7b-instruct-awq", message: str = "simulated 7B failure (QA forced_fail)") -> None:
        self.model = model
        self.message = message
        self.calls = 0

    def chat_json(self, messages, schema_hint=None, **kwargs):  # type: ignore[no-untyped-def]
        self.calls += 1
        raise LLMError(self.message)


class InvalidClient:
    """模拟模型返回非法批注（仅 QA 兜底验证用）：结构合法但无有效 lines/summary。"""

    def __init__(self, model: str = "qwen2.5-7b-instruct-awq") -> None:
        self.model = model
        self.calls = 0

    def chat_json(self, messages, schema_hint=None, **kwargs):  # type: ignore[no-untyped-def]
        self.calls += 1
        return {"lines": [], "summary": {}}


def make_client(base_url: str, model: str, args: argparse.Namespace, extra_body: Optional[Dict[str, Any]] = None) -> LLMClient:
    return LLMClient(
        base_url=base_url,
        model=model,
        max_tokens=768,
        context_limit=2048,
        temperature=float(args.temperature),
        timeout_s=float(args.timeout_s),
        max_retries=0,
        max_concurrency=2,
        extra_body=extra_body,
    )


def window_payload(window: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], Dict[str, Any], Dict[str, Any]]:
    lines = [{"idx": index + 1, "text": text} for index, text in enumerate(window["lines"])]
    win = {
        "start_ts": 1,
        "end_ts": 2,
        "level": window["level"],
        "risk_dir": window["risk_dir"],
    }
    clue = {"level": window["level"], "risk_dir": window["risk_dir"]}
    return lines, win, clue


def prompt_fit_probe() -> Dict[str, Any]:
    """按生产 chat_json 组装验证批注 fitted prompt 含对话原文、只输出 JSON、主方向。"""
    client = LLMClient(max_tokens=1024, context_limit=2048)
    rows: List[Dict[str, Any]] = []
    for window in WINDOWS:
        lines, win, clue = window_payload(window)
        messages = da.build_annotation_messages(lines, win, clue, risk_dir=window["risk_dir"])
        prompt = messages[0]["content"]
        system = ab.CHAT_SYSTEM_BASE + "\nJSON 结构：" + da.ANNOTATION_SCHEMA_HINT
        full = [{"role": "system", "content": system}] + messages
        fitted = client._fit_messages(full)
        text = "".join(str(m.get("content") or "") for m in fitted)
        texts = [str(item["text"]) for item in lines]
        rows.append({
            "window": window["name"],
            "prompt_len": len(prompt),
            "system_len": len(system),
            "fitted_len": len(text),
            "fitted_lens": [len(str(m.get("content") or "")) for m in fitted],
            "dialog_in_fitted": all(item in text for item in texts),
            "schema_in_fitted": ("只输出 JSON" in text) or ("只输出JSON" in text),
            "risk_dir_in_fitted": (window["risk_dir"] in text),
            "role_explain_only_in_fitted": "只解释" in text,
        })
    return {
        "windows": rows,
        "all_dialog_in_fitted": all(row["dialog_in_fitted"] for row in rows),
        "all_schema_in_fitted": all(row["schema_in_fitted"] for row in rows),
        "all_risk_dir_in_fitted": all(row["risk_dir_in_fitted"] for row in rows),
    }


def _call_annotation(
    primary: Any,
    window: Dict[str, Any],
    args: argparse.Namespace,
    *,
    primary_model_name: str,
    fallback_client: Any = None,
    fallback_model_name: str = "",
) -> Dict[str, Any]:
    lines, win, clue = window_payload(window)
    kwargs: Dict[str, Any] = {
        "timeout_s": float(args.timeout_s),
        "model_name": primary_model_name,
        "risk_dir": window["risk_dir"],
    }
    if fallback_client is not None:
        kwargs["fallback_client"] = fallback_client
        kwargs["fallback_model_name"] = fallback_model_name
    started = time.monotonic()
    result = da.annotate_dialog(primary, lines, window=win, clue=clue, **kwargs)
    elapsed_ms = round((time.monotonic() - started) * 1000.0, 1)
    model = result.get("model") if isinstance(result.get("model"), dict) else {}
    return {
        "window": window["name"],
        "risk_dir": window["risk_dir"],
        "level": window["level"],
        "status": result.get("status"),
        "valid": bool(result.get("valid")),
        "ai_unavailable": bool(result.get("ai_unavailable")),
        "error": str(result.get("error") or ""),
        "model": model,
        "model_name": str(model.get("name") or ""),
        "fallback": bool(model.get("fallback")),
        "primary_model": str(model.get("primary_model") or ""),
        "primary_error": str(model.get("primary_error") or ""),
        "latency_ms": float(model.get("latency_ms") or elapsed_ms),
        "elapsed_ms": elapsed_ms,
        "lines": result.get("lines") or [],
        "summary": result.get("summary") or {},
        "result": result,
    }


def check_explain_only(run: Dict[str, Any]) -> Dict[str, Any]:
    """批注只解释：lines[].risk 必须等于主判方向；summary.risk_types 不新增类别。"""
    risk_dir = str(run.get("risk_dir") or "none")
    lines = run.get("lines") or []
    summary = run.get("summary") or {}
    line_ok = all(str(line.get("risk")) == risk_dir for line in lines)
    expected_types = [risk_dir] if risk_dir in da.RISK_TYPES else []
    summary_types = list(summary.get("risk_types") or [])
    types_ok = summary_types == expected_types
    return {"line_risk_match": line_ok, "summary_risk_types_match": types_ok, "ok": bool(line_ok and types_ok)}


def summarize_runs(runs: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    by_mode: Dict[str, Any] = {}
    for mode in MODES:
        items = [run for run in runs if run.get("mode") == mode]
        if not items:
            continue
        valid = [run for run in items if run.get("valid")]
        latencies = [float(run.get("latency_ms") or 0.0) for run in items]
        by_mode[mode] = {
            "n": len(items),
            "valid": len(valid),
            "legal_rate": ab.ratio(len(valid), len(items)),
            "fallback_count": sum(1 for run in items if run.get("fallback")),
            "fallback_valid_count": sum(1 for run in items if run.get("fallback") and run.get("valid")),
            "ai_unavailable_count": sum(1 for run in items if run.get("ai_unavailable")),
            "latency_ms": ab.latency_stats(latencies),
            "models": sorted({str(run.get("model_name") or "") for run in items}),
            "fallback_windows": [run.get("window") for run in items if run.get("fallback")],
            "invalid_windows": [run.get("window") for run in items if not run.get("valid")],
        }
    by_window: Dict[str, Any] = {}
    for window in WINDOWS:
        name = window["name"]
        entries: Dict[str, Any] = {}
        for mode in MODES:
            hit = [run for run in runs if run.get("window") == name and run.get("mode") == mode]
            if not hit:
                continue
            run = hit[0]
            entries[mode] = {
                "valid": run.get("valid"),
                "status": run.get("status"),
                "fallback": run.get("fallback"),
                "model_name": run.get("model_name"),
                "latency_ms": run.get("latency_ms"),
                "error": run.get("error"),
                "lines": len(run.get("lines") or []),
            }
        by_window[name] = entries
    natural = [run for run in runs if run.get("mode") == "fallback"]
    forced_fail = [run for run in runs if run.get("mode") == "forced_fail"]
    forced_invalid = [run for run in runs if run.get("mode") == "forced_invalid"]
    both_fail = [run for run in runs if run.get("mode") == "both_fail"]
    checks = {
        "fallback_legal_rate_100": {
            "pass": bool(natural) and all(run.get("valid") for run in natural),
            "value": ab.ratio(sum(1 for run in natural if run.get("valid")), len(natural)),
            "desc": "7B+4B 兜底后批注合法率 100%",
        },
        "natural_fallback_triggered": {
            "pass": True,
            "value": sum(1 for run in natural if run.get("fallback")),
            "desc": "真实 7B 失败触发 4B 兜底的窗口数（0 表示 7B 在 4 窗口均成功）",
        },
        "forced_fail_fallback_success": {
            "pass": bool(forced_fail) and all(run.get("valid") and run.get("fallback") and run.get("model_name") == "qwen3-4b-awq" for run in forced_fail),
            "value": ab.ratio(sum(1 for run in forced_fail if run.get("valid") and run.get("fallback")), len(forced_fail)),
            "desc": "模拟 7B 异常 → 真实 4B 兜底成功（model.name=qwen3-4b-awq, fallback=true）",
        },
        "forced_invalid_fallback_success": {
            "pass": bool(forced_invalid) and all(run.get("valid") and run.get("fallback") and run.get("model_name") == "qwen3-4b-awq" for run in forced_invalid),
            "value": ab.ratio(sum(1 for run in forced_invalid if run.get("valid") and run.get("fallback")), len(forced_invalid)),
            "desc": "模拟 7B 返回非法批注 → 真实 4B 兜底成功",
        },
        "both_fail_no_fabrication": {
            "pass": bool(both_fail) and all(
                (not run.get("valid")) and run.get("status") == da.STATUS_FAILED
                and not (run.get("lines") or []) and not (run.get("summary") or {})
                for run in both_fail
            ),
            "desc": "7B 与 4B 都失败 → status=failed、lines=[]、summary={}，不伪造",
        },
        "explain_only_enforced": {
            "pass": all((run.get("explain_only") or {}).get("ok") for run in runs if run.get("valid")),
            "desc": "批注只解释：risk 一律等于主判方向，不新增风险类别",
        },
    }
    return {
        "by_mode": by_mode,
        "by_window": by_window,
        "checks": checks,
        "natural_fallback_windows": [run.get("window") for run in natural if run.get("fallback")],
        "7b_only_valid_windows": [run.get("window") for run in runs if run.get("mode") == "7b_only" and run.get("valid")],
        "4b_only_valid_windows": [run.get("window") for run in runs if run.get("mode") == "4b_only" and run.get("valid")],
        "verdict": "PASS" if all(item.get("pass") for item in checks.values()) else "FAIL",
    }


def run(args: argparse.Namespace) -> Dict[str, Any]:
    windows: Sequence[Dict[str, Any]] = WINDOWS
    if args.ids:
        wanted = set(item.strip() for item in args.ids.split(",") if item.strip())
        windows = [window for window in WINDOWS if window["name"] in wanted]
    supports_fallback = "fallback_client" in inspect.signature(da.annotate_dialog).parameters
    if getattr(args, "dry_run", False):
        fit = prompt_fit_probe()
        fit["pass"] = bool(fit["all_dialog_in_fitted"] and fit["all_schema_in_fitted"] and fit["all_risk_dir_in_fitted"])
        return {
            "schema": SCHEMA,
            "generated_at": now_iso(),
            "label": args.label,
            "dry_run": True,
            "config": {"supports_fallback": bool(supports_fallback), "temperature": float(args.temperature), "timeout_s": float(args.timeout_s)},
            "windows": [{"name": w["name"], "risk_dir": w["risk_dir"], "level": w["level"], "lines": list(w["lines"])} for w in windows],
            "prompt_fit": fit,
            "runs": [],
            "verdict": "dry-run" if fit["pass"] else "FAIL",
        }
    client_7b = make_client(args.seven_b_url, args.seven_b_model, args)
    client_4b = make_client(
        args.four_b_url,
        args.four_b_model,
        args,
        extra_body={"chat_template_kwargs": {"enable_thinking": False}},
    )
    failing = FailingClient(model=args.seven_b_model)
    invalid = InvalidClient(model=args.seven_b_model)
    runs: List[Dict[str, Any]] = []
    for window in windows:
        for mode in MODES:
            if mode in ("7b_only", "4b_only"):
                primary = client_7b if mode == "7b_only" else client_4b
                model_name = args.seven_b_model if mode == "7b_only" else args.four_b_model
                run_result = _call_annotation(primary, window, args, primary_model_name=model_name)
            elif mode == "fallback":
                if not supports_fallback:
                    run_result = {"error": "annotate_dialog 不支持 fallback_client", "status": "unsupported", "valid": False, "lines": [], "summary": {}, "latency_ms": 0.0, "fallback": False, "model_name": "", "ai_unavailable": False}
                else:
                    run_result = _call_annotation(
                        client_7b,
                        window,
                        args,
                        primary_model_name=args.seven_b_model,
                        fallback_client=client_4b,
                        fallback_model_name=args.four_b_model,
                    )
            elif mode == "forced_fail":
                if not supports_fallback:
                    run_result = {"error": "annotate_dialog 不支持 fallback_client", "status": "unsupported", "valid": False, "lines": [], "summary": {}, "latency_ms": 0.0, "fallback": False, "model_name": "", "ai_unavailable": False}
                else:
                    run_result = _call_annotation(
                        failing,
                        window,
                        args,
                        primary_model_name=args.seven_b_model,
                        fallback_client=client_4b,
                        fallback_model_name=args.four_b_model,
                    )
            elif mode == "forced_invalid":
                if not supports_fallback:
                    run_result = {"error": "annotate_dialog 不支持 fallback_client", "status": "unsupported", "valid": False, "lines": [], "summary": {}, "latency_ms": 0.0, "fallback": False, "model_name": "", "ai_unavailable": False}
                else:
                    run_result = _call_annotation(
                        invalid,
                        window,
                        args,
                        primary_model_name=args.seven_b_model,
                        fallback_client=client_4b,
                        fallback_model_name=args.four_b_model,
                    )
            else:  # both_fail
                if not supports_fallback:
                    run_result = {"error": "annotate_dialog 不支持 fallback_client", "status": "unsupported", "valid": False, "lines": [], "summary": {}, "latency_ms": 0.0, "fallback": False, "model_name": "", "ai_unavailable": False}
                else:
                    run_result = _call_annotation(
                        failing,
                        window,
                        args,
                        primary_model_name=args.seven_b_model,
                        fallback_client=invalid,
                        fallback_model_name=args.four_b_model,
                    )
            run_result["mode"] = mode
            run_result["explain_only"] = check_explain_only(run_result)
            runs.append(run_result)
            if args.progress:
                print("[anno] %-8s %-15s valid=%-5s fallback=%-5s model=%-22s latency=%s err=%s" % (
                    window["name"], mode, run_result.get("valid"), run_result.get("fallback"),
                    run_result.get("model_name"), run_result.get("latency_ms"), str(run_result.get("error") or "")[:50]), flush=True)
    summary = summarize_runs(runs)
    fit = prompt_fit_probe()
    fit["pass"] = bool(fit["all_dialog_in_fitted"] and fit["all_schema_in_fitted"] and fit["all_risk_dir_in_fitted"])
    summary["checks"]["prompt_fit"] = {
        "pass": fit["pass"],
        "desc": "批注 fitted prompt 含对话原文/主方向/只输出 JSON",
        "detail": {k: fit[k] for k in ("all_dialog_in_fitted", "all_schema_in_fitted", "all_risk_dir_in_fitted")},
    }
    summary["verdict"] = "PASS" if all(item.get("pass") for item in summary["checks"].values()) else "FAIL"
    return {
        "schema": SCHEMA,
        "generated_at": now_iso(),
        "label": args.label,
        "command": " ".join([sys.executable] + sys.argv),
        "config": {
            "temperature": float(args.temperature),
            "timeout_s": float(args.timeout_s),
            "max_tokens": 768,
            "context_limit": 2048,
            "models": {
                "7b": {"base_url": args.seven_b_url, "model": args.seven_b_model},
                "4b": {"base_url": args.four_b_url, "model": args.four_b_model},
            },
            "supports_fallback": bool(supports_fallback),
            "fallback_default_model": getattr(da, "DEFAULT_FALLBACK_MODEL", "qwen3-4b-awq"),
        },
        "windows": [
            {key: window.get(key) for key in ("name", "desc", "lines", "risk_dir", "level")}
            for window in windows
        ],
        "prompt_fit": fit,
        "summary": summary,
        "plan_reference": PLAN_REFERENCE,
        "provenance": ab.provenance(),
        "runs": runs,
        "verdict": summary["verdict"],
    }


def print_summary(doc: Dict[str, Any]) -> None:
    print("=== annotation fallback (7B/4B + 兜底) ===")
    print("verdict:", doc.get("verdict"))
    for mode, info in (doc.get("summary", {}).get("by_mode") or {}).items():
        print("  %-14s n=%s valid=%s legal=%s fallback=%s models=%s p50=%s p95=%s" % (
            mode, info.get("n"), info.get("valid"), info.get("legal_rate"), info.get("fallback_count"),
            info.get("models"), (info.get("latency_ms") or {}).get("p50"), (info.get("latency_ms") or {}).get("p95")))
    for key, item in (doc.get("summary", {}).get("checks") or {}).items():
        print("  [%s] %s" % ("PASS" if item.get("pass") else "FAIL", key))
    print("7B legal windows:", (doc.get("summary") or {}).get("7b_only_valid_windows"))
    print("4B legal windows:", (doc.get("summary") or {}).get("4b_only_valid_windows"))
    print("natural fallback windows:", (doc.get("summary") or {}).get("natural_fallback_windows"))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="批注 4 窗口：7B vs 4B + 7B→4B 兜底统计")
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    parser.add_argument("--label", default="annotation-2026-12-18")
    parser.add_argument("--7b-url", "--seven-b-url", dest="seven_b_url", default="http://127.0.0.1:18000/v1")
    parser.add_argument("--4b-url", "--four-b-url", dest="four_b_url", default="http://127.0.0.1:18001/v1")
    parser.add_argument("--7b-model", "--seven-b-model", dest="seven_b_model", default="qwen2.5-7b-instruct-awq")
    parser.add_argument("--4b-model", "--four-b-model", dest="four_b_model", default="qwen3-4b-awq")
    parser.add_argument("--temperature", type=float, default=0.0)
    parser.add_argument("--timeout-s", type=float, default=30.0)
    parser.add_argument("--ids", default="")
    parser.add_argument("--progress", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    doc = run(args)
    write_json(Path(args.out), doc)
    print_summary(doc)
    print("WROTE", args.out)
    return 0 if doc.get("verdict") in ("PASS", "dry-run") else 1


if __name__ == "__main__":
    raise SystemExit(main())
