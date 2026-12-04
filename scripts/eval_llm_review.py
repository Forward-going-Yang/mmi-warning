"""离线评测主模型语义判断：同一批标注案例跑三员投票，汇总准确率/误报/漏报。

用法：
    python scripts/eval_llm_review.py --base-url http://127.0.0.1:8000/v1 --model qwen3-8b-awq
    python scripts/eval_llm_review.py --model <服务名> --out data/eval/result_qwen3.json
"""

import argparse
import concurrent.futures
import json
import os
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app import grading  # noqa: E402
from app.pipeline import REVIEWER_PERSONAS, build_review_prompt  # noqa: E402


def chat(base_url: str, model: str, prompt: str, timeout: float = 60.0) -> dict:
    """调用 vLLM 的 chat/completions，返回解析后的 JSON。"""
    body = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.2,
        "max_tokens": 400,
        # Qwen3 默认开思考模式：关掉，否则 content 为空、JSON 解析失败
        "chat_template_kwargs": {"enable_thinking": False},
    }).encode("utf-8")
    req = urllib.request.Request(
        base_url.rstrip("/") + "/chat/completions",
        data=body,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    message = payload["choices"][0]["message"]
    content = message.get("content") or ""
    reasoning = message.get("reasoning_content") or ""
    text = (content or reasoning).strip()
    if text.startswith("```"):
        text = text.strip("`")
        text = text[text.find("{"):]
    start, end = text.find("{"), text.rfind("}")
    return json.loads(text[start : end + 1])


def vote_case(case: dict, base_url: str, model: str, slang_index=None) -> dict:
    """对一条案例跑三员投票，返回聚合结果。"""
    payload = {
        "transcript": case.get("transcript") or "",
        "trigger": case.get("trigger") or "",
        "event_type": "keyword",
        "room": "",
        "hour": int(case.get("hour") or 12),
        "kws": case.get("kws") or [],
        "aed": case.get("aed") or [],
        "sensor": {"hr_bpm": None, "accel_peak_g": None, "button": False, "tamper": False},
        "emotion": None,
    }
    votes = []
    for name in REVIEWER_PERSONAS:
        prompt = build_review_prompt(name, payload)
        try:
            data = chat(base_url, model, prompt)
            votes.append({
                "reviewer": name,
                "decision": str(data.get("decision") or "abstain"),
                "conf": float(data.get("conf") or 0.0),
                "risk_dir": str(data.get("risk_dir") or "none"),
                "context_type": str(data.get("context_type") or "unknown"),
                "reason": str(data.get("reason") or "")[:80],
            })
        except Exception as exc:
            votes.append({"reviewer": name, "decision": "abstain", "conf": 0.0,
                          "risk_dir": "none", "context_type": "unknown", "reason": "调用失败:%s" % exc})
    support_risk = [
        v for v in votes
        if v["decision"] == "support" and v["risk_dir"] in ("suicide", "self_harm", "assault") and v["conf"] >= 0.6
    ]
    semantic_risk = len(support_risk) >= 2
    # 与线上一致：硬信号（显式危险词/呼救等）不依赖 LLM 也能升级
    event = {
        "type": "keyword",
        "trigger": case.get("trigger") or "",
        "sensor": {"button": False, "tamper": False},
        "kws": case.get("kws") or [],
    }
    hard = grading.detect_hard_signal(event, transcript=case.get("transcript") or "")
    # 关键词命中在线上会走文本弱路径（L2），这里同样计入"会出线索"
    text_base = bool(grading.scan_danger_words(case.get("transcript") or "")) or bool(
        grading.detect_weak_intent(case.get("transcript") or "")
    )
    slang_hit = False
    transcript = case.get("transcript") or ""
    try:
        from app.adapters.vector import DEFAULT_SLANG

        slang_hit = any(str(item.get("term") or "") in transcript for item in DEFAULT_SLANG)
    except Exception:
        slang_hit = False
    if slang_index is not None:
        try:
            slang_hit = slang_hit or bool(slang_index.search(transcript)[:3])
        except Exception:
            pass
    # 与线上一致：黑话单独命中只在夜间语境升级（白天计入 L3 留档）
    hour = int(case.get("hour") or 12)
    if not (hour >= 21 or hour < 6):
        slang_hit = False
    predicted = semantic_risk or hard is not None or text_base or slang_hit
    return {"id": case["id"], "expected_risk": bool(case.get("risk")), "predicted_risk": predicted,
            "semantic_risk": semantic_risk, "hard_signal": hard.rule_name if hard else None,
            "slang_hit": slang_hit, "text_base": text_base,
            "votes": votes, "note": case.get("note") or ""}


def main() -> int:
    """入口。"""
    ap = argparse.ArgumentParser(description="离线评测主模型语义判断")
    ap.add_argument("--base-url", default="http://127.0.0.1:8000/v1")
    ap.add_argument("--model", required=True)
    ap.add_argument("--cases", default=os.path.join(ROOT, "data", "eval", "llm_cases.jsonl"))
    ap.add_argument("--out", default="")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--slang", action="store_true", help="启用 bge-m3 黑话检索（更贴近线上，慢）")
    args = ap.parse_args()

    cases = [json.loads(line) for line in open(args.cases, encoding="utf-8") if line.strip()]
    slang_index = None
    if args.slang:
        from app.adapters.vector import SlangIndex  # noqa: E402

        slang_index = SlangIndex(model_dir=os.path.expanduser("~/wscf/models/bge-m3"))
        print("黑话检索：加载 bge-m3（首次约 30-60 秒）...", flush=True)
        slang_index.load_model()
        slang_index.ensure_index()
        print("黑话检索就绪", flush=True)
    t0 = time.time()
    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(vote_case, c, args.base_url, args.model, slang_index): c for c in cases}
        for fut in concurrent.futures.as_completed(futures):
            results.append(fut.result())
    elapsed = time.time() - t0
    results.sort(key=lambda r: r["id"])

    tp = sum(1 for r in results if r["expected_risk"] and r["predicted_risk"])
    fn = sum(1 for r in results if r["expected_risk"] and not r["predicted_risk"])
    fp = sum(1 for r in results if not r["expected_risk"] and r["predicted_risk"])
    tn = sum(1 for r in results if not r["expected_risk"] and not r["predicted_risk"])
    total = len(results)
    acc = (tp + tn) / max(total, 1)
    recall = tp / max(tp + fn, 1)
    precision = tp / max(tp + fp, 1)

    sem_tp = sum(1 for r in results if r["expected_risk"] and r.get("semantic_risk"))
    sem_fn = sum(1 for r in results if r["expected_risk"] and not r.get("semantic_risk"))
    sem_fp = sum(1 for r in results if not r["expected_risk"] and r.get("semantic_risk"))
    sem_tn = total - sem_tp - sem_fn - sem_fp
    sem_acc = (sem_tp + sem_tn) / max(total, 1)
    sem_recall = sem_tp / max(sem_tp + sem_fn, 1)
    sem_precision = sem_tp / max(sem_tp + sem_fp, 1)
    print("模型: %s  案例: %d  耗时: %.1fs" % (args.model, total, elapsed))
    print("【纯语义】准确率 %.3f | 召回 %.3f | 精确率 %.3f | TP=%d FN=%d FP=%d TN=%d" % (
        sem_acc, sem_recall, sem_precision, sem_tp, sem_fn, sem_fp, sem_tn))
    print("【含规则】准确率 %.3f | 召回 %.3f | 精确率 %.3f | TP=%d FN=%d FP=%d TN=%d" % (
        acc, recall, precision, tp, fn, fp, tn))
    print()
    print("%-6s %-8s %-8s %s" % ("id", "期望", "预测", "说明"))
    for r in results:
        flag = "OK" if r["expected_risk"] == r["predicted_risk"] else "✗"
        print("%-6s %-8s %-8s %s %s" % (r["id"], r["expected_risk"], r["predicted_risk"], flag, r["note"]))
        if r["expected_risk"] != r["predicted_risk"]:
            for v in r["votes"]:
                print("      %s %s %s %s | %s" % (v["reviewer"], v["decision"], v["conf"], v["risk_dir"], v["reason"]))

    if args.out:
        os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
        json.dump({"model": args.model, "accuracy": acc, "recall": recall, "precision": precision,
                   "tp": tp, "fn": fn, "fp": fp, "tn": tn, "elapsed_s": elapsed, "results": results},
                  open(args.out, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
        print("\n结果已写入:", args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
