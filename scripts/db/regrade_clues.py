"""按判级标准 v2 重跑历史线索并回写等级（运维脚本，2026-12-15）。

用途：用户要求“让 LLM 把所有判级跑一遍重新定级”。
做法：对每条历史线索，用慢通道同一套 prompt 重新问 7B，
      用 grading_context.decide_level_v2 重新定级，回写 core.clues + public.verdict。

安全：--dry-run 只打印不写库；正式跑前必须 pg_dump 备份；
      单条失败跳过并记录；默认只处理板子节点 cell-07-bed-01。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from typing import Any, Dict, List, Optional

sys.path.insert(0, '/home/xb/wscf')

import psycopg

from app import grading_context, threat_lexicon
from app.adapters.llm import LLMClient
from app.config import load_config

CONFIG = '/home/xb/wscf/config/config.yaml'
NODE = 'cell-07-bed-01'


def _load_clues(conn: psycopg.Connection, limit: Optional[int]) -> List[Dict[str, Any]]:
    sql = (
        "SELECT c.clue_id, c.ts, c.level, c.risk_dir, c.explain, c.context_refs, "
        "(SELECT t.text FROM core.transcripts t WHERE t.node_id = c.node_id "
        "AND abs(t.ts - c.ts) < 15000 ORDER BY abs(t.ts - c.ts) LIMIT 1) AS transcript_text "
        "FROM core.clues c WHERE c.node_id = %s ORDER BY c.ts DESC"
    )
    if limit:
        sql += " LIMIT %s"
        params: tuple = (NODE, int(limit))
    else:
        params = (NODE,)
    with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
        cur.execute(sql, params)
        return list(cur.fetchall())


def _context_texts(context_refs: Any) -> tuple[List[str], List[str]]:
    prev: List[str] = []
    nxt: List[str] = []
    for item in context_refs or []:
        if not isinstance(item, dict):
            continue
        role = str(item.get("role") or "")
        text = str(item.get("text") or "")
        if not text:
            continue
        if role == "prev":
            prev.append(text)
        elif role == "next":
            nxt.append(text)
    return prev[-2:], nxt[:2]


def _build_payload(clue: Dict[str, Any]) -> Dict[str, Any]:
    explain = clue.get("explain") or {}
    text = str(explain.get("raw_text") or "")
    if not text:
        for item in clue.get("context_refs") or []:
            if isinstance(item, dict) and str(item.get("role") or "") == "current":
                text = str(item.get("text") or "")
                break
    if not text:
        for item in clue.get("context_refs") or []:
            if isinstance(item, dict):
                text = str(item.get("text") or "")
                break
    if not text:
        text = str(clue.get("transcript_text") or "")
    prev, nxt = _context_texts(clue.get("context_refs"))
    factors = explain.get("factors") or {}
    hard = (factors.get("hard_signal") or {})
    hard_terms = list(hard.get("matched") or [])
    return {
        "transcript": text,
        "context_prev": [{"text": t} for t in prev],
        "context_next": [{"text": t} for t in nxt],
        "hard_terms": hard_terms,
        "keyword_hits": [],
        "acoustic_events": list((factors.get("acoustic") or [])),
        "baseline": None,
    }


def _parse_confidence(value: Any) -> float:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return 0.0
    return max(0.0, min(1.0, num))


def _review_clue(client: LLMClient, clue: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    payload = _build_payload(clue)
    text = payload["transcript"]
    if not text.strip():
        return None
    prompt = grading_context.build_context_review_prompt(payload)
    started = time.time()
    data = client.chat_json(
        [{"role": "user", "content": prompt}],
        schema_hint=grading_context.CONTEXT_SCHEMA_HINT,
        max_tokens=384,
        retries=1,
        timeout_s=45,
    )
    latency = round((time.time() - started) * 1000.0, 1)
    ctx = " ".join([text] + payload["context_prev"] * 0 + [i["text"] for i in payload["context_prev"] + payload["context_next"]])
    quote = str(data.get("evidence_quote") or data.get("quote") or "")
    quote_valid = bool(quote and quote in ctx)
    semantic = grading_context.normalize_semantic(data.get("semantic"))
    guards = threat_lexicon.text_guard_hits(text)
    if guards.get("quote"):
        guards["quotation"] = True
    guards = grading_context.explain_guards(guards, quote_valid)
    scene_raw = str(data.get("in_scope") or "").strip().lower()
    scene_state = scene_raw if scene_raw in ("in_scope", "exception", "excluded") else "in_scope"
    v2 = grading_context.decide_level_v2(
        semantic=semantic,
        raw_semantic=str(data.get("semantic") or ""),
        confidence=_parse_confidence(data.get("confidence")),
        quote_valid=quote_valid,
        evidence_in_transcript=bool(quote and quote in text),
        target_text=text,
        context_texts=[i["text"] for i in payload["context_prev"] + payload["context_next"]],
        guards=guards,
        plan=bool(data.get("plan")),
        hard_signal=bool(payload["hard_terms"]),
        scene_state=scene_state,
        kws_only=False,
        ai_available=True,
    )
    level = v2["level"]
    if not quote_valid and semantic in ("uncertain", "none", "reported", "fiction", "joke", "test"):
        level = 3
    return {
        "semantic": semantic,
        "risk_dir": str(data.get("risk_dir") or "none"),
        "level": level,
        "text": text,
        "confidence": v2["confidence"],
        "confidence_strength": v2["confidence_strength"],
        "quote": quote,
        "quote_valid": quote_valid,
        "reason": str(data.get("reason") or ""),
        "plan": bool(data.get("plan")),
        "scene_state": scene_state,
        "latency_ms": latency,
    }


def _apply(conn: psycopg.Connection, clue: Dict[str, Any], result: Dict[str, Any]) -> None:
    explain = dict(clue.get("explain") or {})
    level = int(result["level"] or 3)
    risk_dir = str(result["risk_dir"]) if result["risk_dir"] in (
        "suicide","self_harm","assault","danger","escape","contraband","collusion") else "danger"
    explain["raw_text"] = result.get("text") or explain.get("raw_text") or ""
    explain["standard_version"] = "v2"
    explain["confidence"] = result["confidence"]
    explain["confidence_strength"] = result["confidence_strength"]
    explain["v2_reason"] = result["reason"]
    explain["v2_quote"] = result["quote"]
    explain["plan"] = result["plan"]
    explain["scene"] = {"state": result["scene_state"], "kind": "other", "reason": "历史重跑", "confidence": None}
    explain["regraded_at"] = int(time.time() * 1000)
    explain["regrade"] = {"semantic": result["semantic"], "latency_ms": result["latency_ms"], "quote_valid": result["quote_valid"]}
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE core.clues SET level=%s, risk_dir=%s, explain=%s::jsonb WHERE clue_id=%s",
            (level, risk_dir, json.dumps(explain, ensure_ascii=False), clue["clue_id"]),
        )
        cur.execute(
            "UPDATE public.verdict SET level=%s, category=%s WHERE clue_id=%s",
            (level, risk_dir, clue["clue_id"]),
        )
    conn.commit()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    cfg = load_config(CONFIG)
    dsn = str(getattr(cfg.db, "dsn", "") or "")
    if not dsn:
        raise SystemExit("db.dsn 为空")
    client = LLMClient(
        base_url=str(cfg.llm.base_url),
        model=str(cfg.llm.model),
        max_tokens=384,
        timeout_s=45,
        temperature=0.1,
        max_retries=1,
        max_concurrency=2,
    )
    print("llm", cfg.llm.base_url, cfg.llm.model, flush=True)
    with psycopg.connect(dsn) as conn:
        clues = _load_clues(conn, args.limit or None)
        print("clues", len(clues), flush=True)
        before: Dict[int, int] = {}
        after: Dict[int, int] = {}
        ok = fail = 0
        for index, clue in enumerate(clues, 1):
            before[int(clue["level"])] = before.get(int(clue["level"]), 0) + 1
            try:
                result = _review_clue(client, clue)
            except Exception as exc:
                fail += 1
                print("FAIL", clue["clue_id"], repr(exc), flush=True)
                continue
            if result is None:
                continue
            ok += 1
            new_level = int(result["level"] or 3)
            after[new_level] = after.get(new_level, 0) + 1
            if not args.dry_run:
                _apply(conn, clue, result)
            if index % 20 == 0 or index == len(clues):
                print(f"progress {index}/{len(clues)} ok={ok} fail={fail}", flush=True)
        print("before", before, flush=True)
        print("after", after, flush=True)
        print("done", {"ok": ok, "fail": fail, "dry_run": args.dry_run}, flush=True)


if __name__ == "__main__":
    main()
