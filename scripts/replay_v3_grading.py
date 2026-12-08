#!/usr/bin/env python3
"""P0b: 用同一批真实转写离线回放判级 v3，输出新旧对比。

仅用于评测，不写生产库。运行位置：.142（本地 vLLM + 可访问 .156 PG）。

用法：
  /home/xb/wscf/.venv/bin/python scripts/replay_v3_grading.py \
    --dsn 'postgresql://wscf:***@192.168.1.156:5432/wscf_portal' \
    --llm http://127.0.0.1:8000/v1 --model qwen2.5-7b-instruct-awq \
    --days 30 --out /tmp/replay_v3.json --limit 900
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime
from zoneinfo import ZoneInfo

sys.path.insert(0, "/home/xb/wscf")

from app import grading  # noqa: E402
from app.grading_context import (  # noqa: E402
    build_context_review_prompt,
    match_hard_signals,
    score_and_level,
    sustained_emotion_hit,
)
from app.slang_matcher import load_corpus, match_slang  # noqa: E402

TZ = ZoneInfo("Asia/Shanghai")
HARD_SIGNALS = ["救命", "我不行了", "别打了", "捅死", "流血", "自杀", "想死"]
REPORTED_MARKERS = ("他说", "她说", "以前", "电影", "电视", "剧情", "假如", "如果", "测试", "玩笑", "故事")
SEMANTIC_RE = re.compile(r"\{.*\}", re.S)


def ts_text(ms: int) -> str:
    return datetime.fromtimestamp(int(ms) / 1000.0, TZ).strftime("%m-%d %H:%M:%S")


def call_llm(base: str, model: str, prompt: str, retries: int = 2) -> dict:
    body = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.0,
        "max_tokens": 220,
    }
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(
                base.rstrip("/") + "/chat/completions",
                data=json.dumps(body).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=60) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            text = data["choices"][0]["message"]["content"]
            match = SEMANTIC_RE.search(text)
            if not match:
                return {"semantic": "uncertain", "reason": "parse_fail"}
            obj = json.loads(match.group(0))
            if not isinstance(obj, dict):
                return {"semantic": "uncertain", "reason": "parse_fail"}
            return obj
        except Exception as exc:  # 网络/解析失败按 uncertain，不中断
            if attempt >= retries:
                return {"semantic": "uncertain", "reason": "llm_error:%s" % str(exc)[:60]}
            time.sleep(0.5)
    return {"semantic": "uncertain", "reason": "llm_error"}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="判级 v3 离线回放（P0b）")
    parser.add_argument("--dsn", required=True)
    parser.add_argument("--llm", default="http://127.0.0.1:8000/v1")
    parser.add_argument("--model", default="qwen2.5-7b-instruct-awq")
    parser.add_argument("--days", type=int, default=30)
    parser.add_argument("--limit", type=int, default=0, help="最多处理多少条转写（0=全部）")
    parser.add_argument("--out", default="/tmp/replay_v3.json")
    parser.add_argument("--quiet-every", type=int, default=25)
    args = parser.parse_args(argv)

    import psycopg
    from psycopg.rows import dict_row

    corpus = load_corpus("/home/xb/wscf/config/slang_terms.json")

    with psycopg.connect(args.dsn, autocommit=True, row_factory=dict_row) as conn:
        rows = conn.execute(
            """SELECT id, node_id, ts, text, emotion_label, emotion_score
               FROM core.transcripts
               WHERE ts >= (EXTRACT(epoch FROM now()) * 1000 - %s)
               ORDER BY node_id, ts, id""",
            (int(args.days) * 86400 * 1000,),
        ).fetchall()
    if args.limit:
        rows = rows[-int(args.limit):]

    by_node = defaultdict(list)
    for row in rows:
        by_node[str(row["node_id"])].append(row)

    total = 0
    candidates = 0
    emitted = []
    level_counter = Counter()
    reported_total = 0
    reported_clues = 0
    hard_total = 0
    hard_clues = 0
    samples = []

    for node_id, items in by_node.items():
        for index, row in enumerate(items):
            total += 1
            ts = int(row["ts"])
            text = str(row.get("text") or "")
            prev_rows = items[max(0, index - 2):index]
            next_rows = items[index + 1:index + 3]
            prev_items = [{"ts": int(r["ts"]), "text": str(r.get("text") or "")} for r in prev_rows]
            next_items = [{"ts": int(r["ts"]), "text": str(r.get("text") or "")} for r in next_rows]

            recent_texts = [p["text"] for p in prev_items] + [text]
            hard_terms = match_hard_signals(text, HARD_SIGNALS)
            slang_hits = match_slang(text, {"ts": ts, "room": None, "recent_texts": recent_texts}, corpus)
            # 持续情绪：窗口 300s 内情绪标记 >=2（含本句）
            emo_ts = [
                int(r["ts"])
                for r in items
                if int(r["ts"]) <= ts and ts - int(r["ts"]) <= 300000 and (str(r.get("emotion_label") or "").strip())
            ]
            sustained = sustained_emotion_hit(emo_ts, ts, 300000, min_hits=2)
            weak_hits = grading.detect_weak_intent(text) or []
            soft_word = bool(weak_hits)
            is_reported_heuristic = any(marker in text for marker in REPORTED_MARKERS)
            if is_reported_heuristic:
                reported_total += 1
            if hard_terms:
                hard_total += 1

            if not (hard_terms or soft_word or sustained or slang_hits or is_reported_heuristic):
                continue
            candidates += 1

            payload = {
                "transcript": text,
                "ts": ts,
                "event_time": ts_text(ts),
                "room": "",
                "context_prev": prev_items,
                "context_next": next_items,
                "hard_terms": hard_terms,
                "keyword_hits": [{"word": w} for w in weak_hits[:6]],
                "acoustic_events": [],
                "baseline": None,
                "slang": [{"term": s.get("term")} for s in slang_hits[:5]],
            }
            prompt = build_context_review_prompt(payload)
            review = call_llm(args.llm, args.model, prompt)
            semantic = str(review.get("semantic") or "uncertain").strip().lower()
            if semantic not in ("real_risk", "reported", "fiction", "joke", "test", "uncertain"):
                semantic = "uncertain"

            factors = {
                "semantic": semantic,
                "hard_signal": bool(hard_terms),
                "acoustic": False,
                "acoustic_strong": False,
                "sustained_emotion": bool(sustained),
                "soft_word": soft_word,
                "slang": bool(slang_hits),
                "llm_available": bool(review),
                "time_context": payload["event_time"],
                "night": int(datetime.fromtimestamp(ts / 1000.0, TZ).hour) in (21, 22, 23, 0, 1, 2, 3, 4, 5, 6),
                "room": "",
            }
            # 硬信号快通道：v3 生产逻辑先出 L1；离线回放按同一口径计入
            if hard_terms:
                level = 1
                score = 25
            else:
                level, score, caps, trace = score_and_level(factors)
            if level is not None:
                emitted.append({"ts": ts, "level": level, "text": text, "semantic": semantic,
                                "reason": str(review.get("reason") or "")[:80], "reported": is_reported_heuristic})
                level_counter[int(level)] += 1
                if is_reported_heuristic:
                    reported_clues += 1
                if hard_terms:
                    hard_clues += 1
                if len(samples) < 15:
                    samples.append({"time": ts_text(ts), "level": int(level), "semantic": semantic,
                                    "text": text[:60], "reason": str(review.get("reason") or "")[:60]})
            if candidates % max(1, args.quiet_every) == 0:
                print("... %d/%d candidates, %d clues" % (candidates, total, len(emitted)), flush=True)

    per100 = round(len(emitted) * 100.0 / max(1, total), 2)
    report = {
        "generated_at": datetime.now(TZ).isoformat(),
        "window_days": args.days,
        "total_transcripts": total,
        "candidates": candidates,
        "clues": len(emitted),
        "clues_per_100": per100,
        "level_distribution": {str(k): v for k, v in sorted(level_counter.items())},
        "reported_heuristic": {
            "sentences": reported_total,
            "clues": reported_clues,
            "ratio": round(reported_clues * 100.0 / max(1, reported_total), 2),
        },
        "hard_signal": {"sentences": hard_total, "clues_l1": hard_clues,
                        "recall_l1": round(hard_clues * 100.0 / max(1, hard_total), 2)},
        "baseline_v2": {"total": 997, "clues": 398, "per100": 39.92,
                        "levels": {"1": 79, "2": 7, "3": 312},
                        "reported_ratio": 61.54, "hard_recall": 90.0},
        "samples": samples,
        "note": "离线回放：无声学事件输入（transcripts 无 AED），硬信号仅文本；转述为关键词启发式。",
    }
    with open(args.out, "w", encoding="utf-8") as handle:
        json.dump(report, handle, ensure_ascii=False, indent=2)
    print(json.dumps({k: report[k] for k in ("total_transcripts", "candidates", "clues",
                                              "clues_per_100", "level_distribution",
                                              "reported_heuristic", "hard_signal")},
                     ensure_ascii=False, indent=2))
    print("saved ->", args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
