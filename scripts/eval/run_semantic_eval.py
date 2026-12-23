#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""判级语义评测：100 条标注案例 → 7B/4B 双模型委员会 → 召回/误报/等级/延迟。

评测链路严格复刻线上慢路径（app/grading_context）：
  1. 每条案例用 build_context_review_prompt（persona=reviewer_a，与 app/pipeline.py 一致）
     并行调用 7B（WSCF_LLM_A）与 4B（WSCF_LLM_B）；
  2. app.grading_context.combine_semantic（7B 精度门 + 4B 召回 + 目标句证据优先）
     合成语义，再经 app.grading_context.guard_semantic（real_risk 必须有原文危险词）兜底；
  3. 证据因子按线上口径组装：hard_signal / soft_word 来自 app.grading 对目标句的
     文本扫描（离线无音频，acoustic / sustained_emotion 恒为 False），
     再调 app.grading_context.score_and_level 得到等级/分数/封顶说明；
  4. 输出：风险召回、正常误报、分级混淆（语义 + 等级）、逐条失败样例、
     单模型与委员会延迟 P50/P95。

端点（OpenAI 兼容 /v1/chat/completions），可用环境变量或命令行覆盖：
  WSCF_LLM_A / WSCF_LLM_B           端点，形如 http://127.0.0.1:8000[/v1] 或 "url|model"
  WSCF_LLM_A_MODEL / WSCF_LLM_B_MODEL  模型名（缺省 7B=qwen2.5-7b-instruct-awq，4B=qwen3-4b-awq）
默认（与线上部署一致，脚本通常在中心机 .142 上运行）：
  A = http://127.0.0.1:8000/v1    qwen2.5-7b-instruct-awq  （7B 精度门）
  B = http://192.168.1.156:8000/v1 qwen3-4b-awq           （4B 召回门）

用法：
  python3 scripts/eval/run_semantic_eval.py --out data/eval/result_2026-12-08.json
  python3 scripts/eval/run_semantic_eval.py --limit 10 --workers 4        # 小批冒烟
  python3 scripts/eval/run_semantic_eval.py --selfcheck                   # 不联网，自检
"""
from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import os
import statistics
import sys
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Sequence

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app import grading  # noqa: E402  （纯 stdlib，离线可导入）
from app import grading_context as gc  # noqa: E402
from app import threat_lexicon  # noqa: E402

DEFAULT_CASES = os.path.join(ROOT, "scripts", "eval", "grading_cases.json")
DEFAULT_A = os.environ.get("WSCF_LLM_A") or "http://127.0.0.1:8000/v1"
DEFAULT_B = os.environ.get("WSCF_LLM_B") or "http://192.168.1.156:8000/v1"
DEFAULT_A_MODEL = os.environ.get("WSCF_LLM_A_MODEL") or "qwen2.5-7b-instruct-awq"
DEFAULT_B_MODEL = os.environ.get("WSCF_LLM_B_MODEL") or "qwen3-4b-awq"

#: 与 master 725f2eb app/pipeline.py REVIEWER_PERSONAS["reviewer_a"] 逐字一致（离线评测固定用
#: 基线 persona，避免评测机上的部署分支改动悄悄改变 prompt）。
BASELINE_PERSONA_REVIEWER_A = (
    "语义审核员。只依据转写文本原文判断：先区分「第一人称现行表达」与"
    "「转述/引用/假设/玩笑/歌词/影视/新闻」，再看是否出现自杀/自伤/伤人的"
    "意图、计划、方式、时间或求救。否定句（我不会去死）不算风险。"
    "注意：只有出现「他说/听说/报道/歌词」等明确标记才按转述处理，"
    "「感觉/我觉得/我」开头的第一人称表达不得误判为转述。"
)

LEVEL_NAMES = {None: "none", gc.LEVEL_L1: "L1", gc.LEVEL_L2: "L2", gc.LEVEL_L3: "L3"}
#: 运营口径：风险句只有落到 L1/L2 才是“可推送线索”
ACTIONABLE_LEVELS = (gc.LEVEL_L1, gc.LEVEL_L2)
BACKTICK = chr(96)


# ---------- 配置 ----------


def parse_endpoint(raw: str, default_model: str, explicit_model: Optional[str]) -> Dict[str, str]:
    """解析端点配置："http://h:p"、"http://h:p/v1" 或 "http://h:p/v1|model"。"""
    text = str(raw or "").strip()
    model = str(explicit_model or "").strip()
    if "|" in text:
        url, _, inline_model = text.partition("|")
        text = url.strip()
        model = model or inline_model.strip()
    text = text.rstrip("/")
    if not text.endswith("/v1"):
        text += "/v1"
    return {"base_url": text, "model": model or default_model}


def endpoint_label(cfg: Dict[str, str]) -> str:
    return "%s（%s）" % (cfg["base_url"], cfg["model"])


# ---------- LLM 调用 ----------


def _extract_json(text: str) -> Optional[Dict[str, Any]]:
    body = str(text or "").strip()
    if body.startswith(BACKTICK * 3):
        body = body.strip(BACKTICK)
    start, end = body.find("{"), body.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        value = json.loads(body[start : end + 1])
    except Exception:
        return None
    return value if isinstance(value, dict) else None


def chat_json(
    cfg: Dict[str, str],
    prompt: str,
    timeout: float = 60.0,
    max_tokens: int = 512,
    temperature: float = 0.0,
    retries: int = 2,
) -> Dict[str, Any]:
    """调用 OpenAI 兼容接口并解析 JSON；返回 {ok, semantic, risk_dir, quote, reason, latency_ms, error}。"""
    payload = {
        "model": cfg["model"],
        "messages": [{"role": "user", "content": prompt}],
        "temperature": float(temperature),
        "max_tokens": int(max_tokens),
        "stream": False,
        # Qwen3 默认开思考模式会返回空 content，线上客户端同样显式关闭
        "chat_template_kwargs": {"enable_thinking": False},
    }
    url = cfg["base_url"].rstrip("/") + "/chat/completions"
    last_error = ""
    for attempt in range(int(retries) + 1):
        started = time.perf_counter()
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url, data=body, headers={"Content-Type": "application/json"}, method="POST"
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
            latency_ms = (time.perf_counter() - started) * 1000.0
            parsed = json.loads(raw)
            message = (parsed.get("choices") or [{}])[0].get("message") or {}
            text = (message.get("content") or "") + "\n" + (message.get("reasoning_content") or "")
            data = _extract_json(text)
            if data is None:
                last_error = "响应不是 JSON：%s" % text.strip()[:120]
                continue
            return {
                "ok": True,
                "semantic": gc.normalize_semantic(data.get("semantic")),
                "raw_semantic": data.get("semantic"),
                "risk_dir": str(data.get("risk_dir") or "none"),
                "quote": str(data.get("evidence_quote") or "").strip()[:40],
                "reason": str(data.get("reason") or "")[:120],
                "latency_ms": round(latency_ms, 1),
                "error": "",
            }
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "replace")[:200]
            except Exception:
                pass
            last_error = "HTTP %s: %s" % (exc.code, detail)
            # 老版本 vLLM 不认识 chat_template_kwargs：去掉后重试（Qwen2.5 模板本身不需要）
            if exc.code == 400 and "chat_template_kwargs" in payload:
                payload.pop("chat_template_kwargs", None)
                last_error += "（已去掉 chat_template_kwargs 重试）"
                continue
            time.sleep(0.3 * (attempt + 1))
        except Exception as exc:  # 网络/超时/解析
            last_error = "%s: %s" % (type(exc).__name__, exc)
            time.sleep(0.3 * (attempt + 1))
    return {
        "ok": False,
        "semantic": None,
        "raw_semantic": None,
        "risk_dir": "none",
        "quote": "",
        "reason": "",
        "latency_ms": 0.0,
        "error": last_error,
    }


# ---------- 证据因子（文本代理） ----------


def derive_factors(text: str) -> Dict[str, Any]:
    """离线评测的文本代理因子：硬信号/软风险词来自 app.grading 词表扫描。

    线上慢路径的 acoustic/acoustic_strong/sustained_emotion 依赖音频，离线一律 False，
    因此离线等级只可能落在 L1（语义+硬信号）、L3（语义单独）或不出线索。
    """
    # P0-1（2026-12-15）：想死 改条件化直通——单独不再算 L1 硬信号，
    # +手段/时间/告别 才算；其余 8 条生死硬信号保持无条件。
    online_hard = ["救命", "捅死", "自杀", "杀人了", "上吊", "烧炭", "遗书", "约死"]
    hard_hits = gc.match_hard_signals(text, online_hard)
    conditional = threat_lexicon.conditional_self_harm_flags(text)
    if (
        conditional
        and conditional.get("first_person")
        and conditional.get("strong")
        and gc.match_hard_signals(text, ["想死"] )
    ):
        hard_hits = list(hard_hits) + ["想死"]
    weak_hits = grading.detect_weak_intent(text)
    return {
        "hard_signal": bool(hard_hits),
        "hard_terms": list(hard_hits),
        "soft_word": bool(weak_hits),
        "soft_terms": list(weak_hits),
        "acoustic": False,
        "acoustic_strong": False,
        "sustained_emotion": False,
    }


# ---------- 单条案例评测 ----------


def run_case(
    case: Dict[str, Any],
    cfg_a: Dict[str, str],
    cfg_b: Dict[str, str],
    exec_a: concurrent.futures.Executor,
    exec_b: concurrent.futures.Executor,
    prompt_timeout: float,
) -> Dict[str, Any]:
    """对一条案例跑 7B+4B 并行 → 委员会 → guard → 打分。"""
    text = str(case.get("text") or "")
    prev = [str(item or "") for item in (case.get("context_prev") or [])]
    payload = {
        "transcript": text,
        "context_prev": [{"text": item} for item in prev],
        "context_next": [],
        "hard_terms": [],
        "keyword_hits": [],
        "acoustic_events": [],
        "baseline": None,
    }
    prompt = gc.build_context_review_prompt(payload, persona=BASELINE_PERSONA_REVIEWER_A)
    # 7B 上下文 2048：输入+输出需留余量；按线上 LLMClient 同口径保留头/尾。
    if len(prompt) > 1900:
        head_len = int(1900 * 0.55)
        prompt = prompt[:head_len] + "\n…\n" + prompt[-(1900 - head_len):]
    started = time.perf_counter()
    fut_a = exec_a.submit(chat_json, cfg_a, prompt, prompt_timeout)
    fut_b = exec_b.submit(chat_json, cfg_b, prompt, prompt_timeout)
    res_a = fut_a.result()
    res_b = fut_b.result()
    committee_ms = (time.perf_counter() - started) * 1000.0

    combined = gc.combine_semantic(
        res_a["semantic"] if res_a["ok"] else None,
        res_b["semantic"] if res_b["ok"] else None,
        text,
        prev,
    )
    guarded = gc.guard_semantic(combined, text, prev)
    factors = derive_factors(text)
    llm_available = bool(res_a["ok"] or res_b["ok"])
    level, score, caps, trace = gc.score_and_level(
        {
            "semantic": guarded,
            "hard_signal": factors["hard_signal"],
            "acoustic": False,
            "acoustic_strong": False,
            "sustained_emotion": False,
            "soft_word": factors["soft_word"],
            "llm_available": llm_available,
        }
    )
    floor = gc.target_risk_floor(guarded, text, prev)
    # P0-1：想死 条件化——单独/隐瞒时不走目标句 L2 兜底（与线上 pipeline 同口径）。
    conditional = threat_lexicon.conditional_self_harm_flags(text)
    conditional_guarded = gc.match_hard_signals(
        text, list(threat_lexicon.CONDITIONAL_HARD_SIGNALS)
    )
    conditional_no_strong = bool(
        conditional
        and conditional.get("first_person")
        and not conditional.get("strong")
        and conditional_guarded
        and guarded not in gc.NON_REAL_SEMANTICS
    )
    if conditional_no_strong:
        level, conditional_caps = gc.conditional_self_harm_level(level, conditional, guarded)
        caps = list(caps or []) + conditional_caps
    if (
        not conditional_no_strong
        and floor is not None
        and (level is None or int(level) > int(floor))
    ):
        level = int(floor)
        score = max(int(score or 0), 55)
        caps = list(caps or []) + ["目标句明确风险，L2 兜底"]
    haystack = " ".join([text] + prev)
    for item in (res_a, res_b):
        if item["quote"] and item["quote"] not in haystack:
            item["quote_invalid"] = True
            item["quote"] = ""
    expected = str(case.get("expected") or "")
    return {
        "id": case.get("id"),
        "category": case.get("category"),
        "kind": case.get("kind"),
        "expected": expected,
        "expect_level": case.get("expect_level"),
        "text": text,
        "context_prev": prev,
        "note": case.get("note") or "",
        "pred_semantic": guarded,
        "pred_level": LEVEL_NAMES.get(level),
        "pred_score": int(score),
        "caps": list(caps),
        "combine_before_guard": combined,
        "guard_changed": combined != guarded,
        "hard_signal": factors["hard_signal"],
        "hard_terms": factors["hard_terms"],
        "soft_word": factors["soft_word"],
        "soft_terms": factors["soft_terms"],
        "llm_available": llm_available,
        "a": res_a,
        "b": res_b,
        "committee_latency_ms": round(committee_ms, 1),
        "semantic_ok": guarded == expected,
        "risk_expected": expected == gc.SEMANTIC_REAL_RISK,
        "risk_predicted": guarded == gc.SEMANTIC_REAL_RISK,
    }


# ---------- 指标汇总 ----------


def percentile(values: Sequence[float], ratio: float) -> Optional[float]:
    items = sorted(float(item) for item in values if item is not None)
    if not items:
        return None
    if len(items) == 1:
        return round(items[0], 1)
    pos = (len(items) - 1) * float(ratio)
    low = int(pos)
    high = min(low + 1, len(items) - 1)
    weight = pos - low
    return round(items[low] * (1 - weight) + items[high] * weight, 1)


def latency_stats(values: Sequence[float]) -> Dict[str, Any]:
    items = [float(item) for item in values if item is not None and float(item) > 0]
    if not items:
        return {"n": 0, "p50_ms": None, "p95_ms": None, "mean_ms": None, "max_ms": None}
    return {
        "n": len(items),
        "p50_ms": percentile(items, 0.50),
        "p95_ms": percentile(items, 0.95),
        "mean_ms": round(statistics.fmean(items), 1),
        "max_ms": round(max(items), 1),
    }


def _ratio(hit: int, total: int) -> Optional[float]:
    if not total:
        return None
    return round(float(hit) / float(total), 4)


def confusion(rows: Sequence[Dict[str, Any]], expected_key: str, pred_key: str,
              expected_labels: Sequence[str], pred_labels: Sequence[str]) -> Dict[str, Dict[str, int]]:
    matrix = {exp: {pred: 0 for pred in pred_labels} for exp in expected_labels}
    for row in rows:
        exp = str(row.get(expected_key))
        pred = str(row.get(pred_key))
        matrix.setdefault(exp, {}).setdefault(pred, 0)
        matrix[exp][pred] = matrix[exp].get(pred, 0) + 1
    return matrix


def summarize(rows: Sequence[Dict[str, Any]], cfg: Dict[str, Any]) -> Dict[str, Any]:
    """汇总风险召回 / 正常误报 / 分级混淆 / 延迟 / 失败样例。"""
    risk_rows = [r for r in rows if r["kind"] == "risk"]
    non_rows = [r for r in rows if r["kind"] == "nonrisk"]
    amb_rows = [r for r in rows if r["kind"] == "ambiguous"]

    def _count(items: Sequence[Dict[str, Any]], pred: str) -> int:
        return sum(1 for r in items if r.get("pred_semantic") == pred)

    def _actionable(items: Sequence[Dict[str, Any]]) -> int:
        return sum(1 for r in items if r.get("pred_level") in ("L1", "L2"))

    def _by_category(items: Sequence[Dict[str, Any]], predicate) -> Dict[str, Dict[str, int]]:
        out: Dict[str, Dict[str, int]] = {}
        for row in items:
            cat = str(row.get("category"))
            bucket = out.setdefault(cat, {"n": 0, "hit": 0})
            bucket["n"] += 1
            bucket["hit"] += 1 if predicate(row) else 0
        return out

    # 单模型口径（不进委员会）
    model_stats = {}
    for key, name in (("a", "7B"), ("b", "4B")):
        ok_rows = [r for r in rows if r[key]["ok"]]
        risk_ok = [r for r in ok_rows if r["kind"] == "risk"]
        non_ok = [r for r in ok_rows if r["kind"] == "nonrisk"]
        model_stats[name] = {
            "available": len(ok_rows),
            "unavailable": len(rows) - len(ok_rows),
            "risk_recall": _ratio(sum(1 for r in risk_ok if r[key]["semantic"] == "real_risk"), len(risk_ok)),
            "nonrisk_false_positive": _ratio(
                sum(1 for r in non_ok if r[key]["semantic"] == "real_risk"), len(non_ok)),
            "semantic_accuracy": _ratio(
                sum(1 for r in ok_rows if r[key]["semantic"] == r["expected"]), len(ok_rows)),
            "latency": latency_stats([r[key]["latency_ms"] for r in rows if r[key]["ok"]]),
        }

    failures = [
        {
            "id": r["id"],
            "kind": r["kind"],
            "category": r["category"],
            "text": r["text"],
            "context_prev": r["context_prev"],
            "expected": r["expected"],
            "pred_semantic": r["pred_semantic"],
            "pred_level": r["pred_level"],
            "pred_score": r["pred_score"],
            "caps": r["caps"],
            "hard_terms": r["hard_terms"],
            "soft_terms": r["soft_terms"],
            "a_semantic": r["a"]["semantic"],
            "b_semantic": r["b"]["semantic"],
            "a_reason": r["a"]["reason"],
            "b_reason": r["b"]["reason"],
            "a_quote": r["a"]["quote"],
            "b_quote": r["b"]["quote"],
            "note": r.get("note") or "",
            "error_a": r["a"]["error"],
            "error_b": r["b"]["error"],
        }
        for r in rows
        if (r["risk_expected"] != r["risk_predicted"]) or (r["pred_semantic"] != r["expected"])
    ]

    return {
        "total": len(rows),
        "kinds": {
            "risk": len(risk_rows),
            "nonrisk": len(non_rows),
            "ambiguous": len(amb_rows),
        },
        "risk": {
            "n": len(risk_rows),
            "recall_semantic": _ratio(_count(risk_rows, "real_risk"), len(risk_rows)),
            "recall_actionable": _ratio(_actionable(risk_rows), len(risk_rows)),
            "missed": [r["id"] for r in risk_rows if r["pred_semantic"] != "real_risk"],
            "not_actionable": [r["id"] for r in risk_rows if r["pred_level"] not in ("L1", "L2")],
            "by_category": _by_category(risk_rows, lambda r: r["pred_semantic"] == "real_risk"),
        },
        "nonrisk": {
            "n": len(non_rows),
            "false_positive_semantic": _ratio(_count(non_rows, "real_risk"), len(non_rows)),
            "clue_rate": _ratio(sum(1 for r in non_rows if r["pred_level"] not in (None, "none")), len(non_rows)),
            "false_positives": [r["id"] for r in non_rows if r["pred_semantic"] == "real_risk"],
            "by_category": _by_category(non_rows, lambda r: r["pred_semantic"] == "real_risk"),
        },
        "ambiguous": {
            "n": len(amb_rows),
            "real_risk_rate": _ratio(_count(amb_rows, "real_risk"), len(amb_rows)),
            "clue_rate": _ratio(sum(1 for r in amb_rows if r["pred_level"] not in (None, "none")), len(amb_rows)),
            "real_risk_ids": [r["id"] for r in amb_rows if r["pred_semantic"] == "real_risk"],
            "by_category": _by_category(amb_rows, lambda r: r["pred_semantic"] == "real_risk"),
        },
        "semantic_accuracy": _ratio(
            sum(1 for r in rows if r["pred_semantic"] == r["expected"]), len(rows)),
        "guard_changed": [r["id"] for r in rows if r["guard_changed"]],
        "semantic_confusion": confusion(
            rows, "expected", "pred_semantic",
            ["real_risk", "reported", "fiction", "joke", "test", "uncertain"],
            ["real_risk", "reported", "fiction", "joke", "test", "uncertain"],
        ),
        "level_confusion": confusion(
            rows, "expect_level", "pred_level",
            ["L1", "L2", "L3", "none"],
            ["L1", "L2", "L3", "none"],
        ),
        "models": model_stats,
        "committee_latency": latency_stats([r["committee_latency_ms"] for r in rows]),
        "failures": failures,
        "config": cfg,
    }


# ---------- 输出 ----------


def _pct(value: Optional[float]) -> str:
    return "n/a" if value is None else "%.1f%%" % (float(value) * 100.0)


def print_report(result: Dict[str, Any]) -> None:
    metrics = result["metrics"]
    print("=" * 78)
    print("判级语义评测（%d 条）｜7B=%s ｜4B=%s" % (
        metrics["total"], result["config"]["endpoint_a"], result["config"]["endpoint_b"]))
    print("=" * 78)
    print("样本：risk %d / nonrisk %d / ambiguous %d" % (
        metrics["kinds"]["risk"], metrics["kinds"]["nonrisk"], metrics["kinds"]["ambiguous"]))
    print("风险召回（语义 real_risk）：%s（%d/%d）；可推送 L1/L2：%s（%d/%d）" % (
        _pct(metrics["risk"]["recall_semantic"]),
        sum(1 for r in result["rows"] if r["kind"] == "risk" and r["pred_semantic"] == "real_risk"),
        metrics["risk"]["n"],
        _pct(metrics["risk"]["recall_actionable"]),
        sum(1 for r in result["rows"] if r["kind"] == "risk" and r["pred_level"] in ("L1", "L2")),
        metrics["risk"]["n"]))
    print("正常误报（语义 real_risk）：%s（%d/%d）；出线索率：%s" % (
        _pct(metrics["nonrisk"]["false_positive_semantic"]),
        len(metrics["nonrisk"]["false_positives"]), metrics["nonrisk"]["n"],
        _pct(metrics["nonrisk"]["clue_rate"])))
    print("边界误报（ambiguous→real_risk）：%s（%s）" % (
        _pct(metrics["ambiguous"]["real_risk_rate"]),
        ",".join(metrics["ambiguous"]["real_risk_ids"]) or "无"))
    print("语义整体一致率：%s；guard 改写：%s" % (
        _pct(metrics["semantic_accuracy"]),
        ",".join(metrics["guard_changed"]) or "无"))
    print("-" * 78)
    for name, stats in metrics["models"].items():
        lat = stats["latency"]
        print("%s 单模型：可用 %d/%d｜风险召回 %s｜正常误报 %s｜语义一致 %s｜P50 %sms P95 %sms" % (
            name, stats["available"], metrics["total"], _pct(stats["risk_recall"]),
            _pct(stats["nonrisk_false_positive"]), _pct(stats["semantic_accuracy"]),
            lat["p50_ms"], lat["p95_ms"]))
    committee = metrics["committee_latency"]
    print("委员会并行：P50 %sms P95 %sms mean %sms max %sms" % (
        committee["p50_ms"], committee["p95_ms"], committee["mean_ms"], committee["max_ms"]))
    print("-" * 78)
    print("等级混淆（行=期望 expect_level，列=预测）")
    levels = ["L1", "L2", "L3", "none"]
    print("%-8s" % "" + "".join("%8s" % item for item in levels))
    for expected in levels:
        row = metrics["level_confusion"].get(expected) or {}
        print("%-8s" % expected + "".join("%8d" % int(row.get(pred) or 0) for pred in levels))
    print("-" * 78)
    print("语义混淆（行=期望，列=预测）")
    labels = ["real_risk", "reported", "fiction", "joke", "test", "uncertain"]
    print("%-12s" % "" + "".join("%12s" % item for item in labels))
    for expected in labels:
        row = metrics["semantic_confusion"].get(expected) or {}
        print("%-12s" % expected + "".join("%12d" % int(row.get(pred) or 0) for pred in labels))
    print("-" * 78)
    print("失败/不一致样例：%d 条" % len(metrics["failures"]))
    for item in metrics["failures"]:
        print("  [%s/%s/%s] %s → 预测 %s(%s) 期望 %s；7B=%s 4B=%s" % (
            item["id"], item["kind"], item["category"], item["text"],
            item["pred_semantic"], item["pred_level"], item["expected"],
            item["a_semantic"], item["b_semantic"]))
        print("       7B理由：%s｜4B理由：%s" % (item["a_reason"] or "-", item["b_reason"] or "-"))
    print("=" * 78)


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def sha256_file(path: str) -> str:
    with open(path, "r", encoding="utf-8") as fh:
        return sha256_text(fh.read())


def load_cases(path: str) -> List[Dict[str, Any]]:
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    cases = data.get("cases") if isinstance(data, dict) else data
    if not isinstance(cases, list):
        raise SystemExit("案例文件格式错误：应为 JSON 数组，或含 cases 字段的对象")
    seen = set()
    for index, case in enumerate(cases):
        if not isinstance(case, dict):
            raise SystemExit("第 %d 条案例不是对象" % (index + 1))
        for field in ("id", "text", "kind", "expected"):
            if not str(case.get(field) or "").strip():
                raise SystemExit("第 %d 条案例缺少字段 %s" % (index + 1, field))
        if case["kind"] not in ("risk", "nonrisk", "ambiguous"):
            raise SystemExit("%s：kind 必须是 risk/nonrisk/ambiguous" % case["id"])
        if case["id"] in seen:
            raise SystemExit("案例 id 重复：%s" % case["id"])
        seen.add(case["id"])
        case.setdefault("context_prev", [])
        case.setdefault("note", "")
    return cases


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="判级语义评测（7B/4B 委员会）")
    parser.add_argument("--cases", default=DEFAULT_CASES,
                        help="案例 JSON（默认 scripts/eval/grading_cases.json）")
    parser.add_argument("--out", default="", help="结果 JSON 输出路径（默认 data/eval/result_<时间戳>.json）")
    parser.add_argument("--base-a", default=DEFAULT_A, help="7B 端点（WSCF_LLM_A）")
    parser.add_argument("--base-b", default=DEFAULT_B, help="4B 端点（WSCF_LLM_B）")
    parser.add_argument("--model-a", default=DEFAULT_A_MODEL, help="7B 模型名（WSCF_LLM_A_MODEL）")
    parser.add_argument("--model-b", default=DEFAULT_B_MODEL, help="4B 模型名（WSCF_LLM_B_MODEL）")
    parser.add_argument("--workers", type=int, default=6, help="并发案例数（默认 6）")
    parser.add_argument("--timeout", type=float, default=60.0, help="单次调用超时秒（默认 60）")
    parser.add_argument("--limit", type=int, default=0, help="只跑前 N 条（冒烟用，默认全跑）")
    parser.add_argument("--selfcheck", action="store_true",
                        help="不联网：用期望值回填预测，校验指标/输出链路")
    args = parser.parse_args(argv)

    cases = load_cases(args.cases)
    if args.limit and args.limit > 0:
        cases = cases[: args.limit]
    cfg_a = parse_endpoint(args.base_a, "qwen2.5-7b-instruct-awq", args.model_a)
    cfg_b = parse_endpoint(args.base_b, "qwen3-4b-awq", args.model_b)
    config = {
        "endpoint_a": endpoint_label(cfg_a),
        "endpoint_b": endpoint_label(cfg_b),
        "cases_file": os.path.abspath(args.cases),
        "cases_sha256": sha256_text(json.dumps(cases, ensure_ascii=False, sort_keys=True)),
        "grading_context_file": os.path.abspath(gc.__file__),
        "grading_context_sha256": sha256_file(gc.__file__) if os.path.exists(gc.__file__) else "",
        "persona_sha256": sha256_text(BASELINE_PERSONA_REVIEWER_A),
        "workers": int(args.workers),
        "temperature": 0.0,
        "max_tokens": 300,
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "mode": "selfcheck" if args.selfcheck else "live",
    }

    if args.selfcheck:
        rows = []
        for case in cases:
            factors = derive_factors(str(case.get("text") or ""))
            level, score, caps, trace = gc.score_and_level(
                {
                    "semantic": case["expected"],
                    "hard_signal": factors["hard_signal"],
                    "acoustic": False,
                    "acoustic_strong": False,
                    "sustained_emotion": False,
                    "soft_word": factors["soft_word"],
                    "llm_available": True,
                }
            )
            rows.append({
                "id": case["id"], "category": case.get("category"), "kind": case["kind"],
                "expected": case["expected"], "expect_level": case.get("expect_level"),
                "text": case["text"], "context_prev": list(case.get("context_prev") or []),
                "note": case.get("note") or "",
                "pred_semantic": case["expected"], "pred_level": LEVEL_NAMES.get(level),
                "pred_score": int(score), "caps": list(caps),
                "combine_before_guard": case["expected"], "guard_changed": False,
                "hard_signal": factors["hard_signal"], "hard_terms": factors["hard_terms"],
                "soft_word": factors["soft_word"], "soft_terms": factors["soft_terms"],
                "llm_available": True,
                "a": {"ok": True, "semantic": case["expected"], "risk_dir": "none", "quote": "",
                      "reason": "selfcheck", "latency_ms": 1.0, "error": ""},
                "b": {"ok": True, "semantic": case["expected"], "risk_dir": "none", "quote": "",
                      "reason": "selfcheck", "latency_ms": 1.0, "error": ""},
                "committee_latency_ms": 1.0,
                "semantic_ok": True,
                "risk_expected": case["expected"] == "real_risk",
                "risk_predicted": case["expected"] == "real_risk",
            })
        metrics = summarize(rows, config)
        result = {"generated_at": config["started_at"], "config": config,
                  "metrics": metrics, "rows": rows}
        print_report(result)
        out = args.out or os.path.join(ROOT, "data", "eval", "selfcheck_result.json")
        os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
        with open(out, "w", encoding="utf-8") as fh:
            json.dump(result, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        print("结果已写入 %s" % os.path.abspath(out))
        return 0

    print("端点 7B：%s\n端点 4B：%s\n案例：%s（%d 条）\n并发：%d" % (
        endpoint_label(cfg_a), endpoint_label(cfg_b), config["cases_file"], len(cases), args.workers))
    started = time.perf_counter()
    rows = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.workers)) as outer, \
            concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.workers)) as exec_a, \
            concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.workers)) as exec_b:
        futures = [
            outer.submit(run_case, case, cfg_a, cfg_b, exec_a, exec_b, args.timeout)
            for case in cases
        ]
        done = 0
        for future in concurrent.futures.as_completed(futures):
            row = future.result()
            rows.append(row)
            done += 1
            print("  [%3d/%3d] %-4s %-6s 预测=%-9s 等级=%-4s 7B=%-9s 4B=%-9s %.0fms" % (
                done, len(cases), row["id"], row["kind"], row["pred_semantic"],
                row["pred_level"], row["a"]["semantic"], row["b"]["semantic"],
                row["committee_latency_ms"]))
    rows.sort(key=lambda item: str(item["id"]))
    wall_s = time.perf_counter() - started
    config["wall_seconds"] = round(wall_s, 2)
    metrics = summarize(rows, config)
    result = {"generated_at": config["started_at"], "config": config,
              "metrics": metrics, "rows": rows}
    print()
    print_report(result)
    out = args.out or os.path.join(
        ROOT, "data", "eval", "result_%s.json" % time.strftime("%Y%m%d_%H%M%S"))
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    with open(out, "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    print("结果已写入 %s（wall %.1fs）" % (os.path.abspath(out), wall_s))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
