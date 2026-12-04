"""演示脚本：按 samples.json 逐条注入 /v1/ingest，并对照 expected_level 打印返回级别。"""
from __future__ import annotations

import argparse
import base64
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import wave
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SAMPLES = ROOT / "demo-inputs" / "samples" / "samples.json"
DEFAULT_URL = "http://127.0.0.1:8080"


def _normalize_ingest_url(value: str) -> str:
    url = value.rstrip("/")
    if url.endswith("/v1/ingest"):
        return url
    if url.endswith("/v1"):
        return url + "/ingest"
    return url + "/v1/ingest"


def _api_base(ingest_url: str) -> str:
    return ingest_url[: -len("/v1/ingest")]


def _post_json(url: str, payload: Dict[str, Any], timeout: float) -> Dict[str, Any]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url, data=body, headers={"Content-Type": "application/json"}, method="POST"
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8", "replace"))


def _get_json(url: str, timeout: float) -> Dict[str, Any]:
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8", "replace"))


def _audio_payload(path: Path) -> Dict[str, Any]:
    data = path.read_bytes()
    suffix = path.suffix.lower().lstrip(".")
    mime = {"wav": "audio/wav", "mp3": "audio/mpeg"}.get(suffix, "application/octet-stream")
    sample_rate, channels = 16000, 1
    if suffix == "wav":
        try:
            with wave.open(str(path), "rb") as handle:
                channels = handle.getnchannels()
                sample_rate = handle.getframerate()
        except Exception:
            pass
    return {
        "filename": path.name,
        "sample_rate": sample_rate,
        "channels": channels,
        "mime": mime,
        "data_b64": base64.b64encode(data).decode("ascii"),
    }


def _build_payload(sample: Dict[str, Any], demo_root: Path, with_audio: bool) -> Dict[str, Any]:
    meta = {
        "category": sample.get("category"),
        "expected_level": sample.get("expected_level"),
        "speaker": sample.get("speaker", ""),
        "emotion": sample.get("emotion", ""),
        "note": sample.get("note", ""),
        "sample_id": sample.get("id"),
    }
    payload: Dict[str, Any] = {
        "schema_version": "1.0",
        "type": "text",
        "ts_ms": int(time.time() * 1000),
        "source": {
            "node_id": "SIM-N01",
            "edge_id": "EDGE-01",
            "room_id": "监室-101",
            "kind": "simulated",
        },
        "text": sample.get("text", ""),
        "meta": meta,
    }
    audio_rel = sample.get("audio_path")
    if with_audio and audio_rel:
        audio_path = (demo_root / audio_rel).resolve()
        if audio_path.is_file():
            payload["type"] = "audio"
            payload["audio"] = _audio_payload(audio_path)
    return payload


def _extract_level(data: Dict[str, Any], base: str, timeout: float) -> Tuple[Optional[int], Optional[str]]:
    level = data.get("level")
    clue_id = data.get("clue_id")
    if level is None and clue_id:
        try:
            detail = _get_json("%s/v1/clues/%s" % (base, urllib.parse.quote(str(clue_id), safe="")), timeout)
            level = (detail.get("data") or {}).get("level")
        except (urllib.error.URLError, ValueError):
            level = None
    return level, clue_id


def _level_label(level: Any) -> str:
    try:
        return "L%d" % int(level)
    except (TypeError, ValueError):
        return "-"


def main() -> int:
    parser = argparse.ArgumentParser(description="演示样例注入与预期级别对照")
    parser.add_argument("--url", default=DEFAULT_URL, help="中心地址或完整 /v1/ingest 地址")
    parser.add_argument("--samples", default=str(DEFAULT_SAMPLES), help="samples.json 路径")
    parser.add_argument("--category", help="只跑指定类别，如 SUICIDE / SLANG / NORMAL")
    parser.add_argument("--limit", type=int, help="最多注入条数")
    parser.add_argument("--delay", type=float, default=0.5, help="每条间隔秒数")
    parser.add_argument("--with-audio", action="store_true", help="样例音频存在时附带 audio 字段")
    parser.add_argument("--dry-run", action="store_true", help="只打印 payload，不发送")
    parser.add_argument("--json", action="store_true", help="最终输出 JSON 汇总")
    parser.add_argument("--timeout", type=float, default=120.0, help="单次请求超时秒数")
    args = parser.parse_args()

    samples_path = Path(args.samples).expanduser().resolve()
    if not samples_path.is_file():
        print("样例集不存在: %s" % samples_path)
        return 2
    document = json.loads(samples_path.read_text(encoding="utf-8"))
    samples: List[Dict[str, Any]] = list(document.get("samples") or [])
    if args.category:
        samples = [item for item in samples if item.get("category") == args.category]
    if args.limit:
        samples = samples[: max(0, args.limit)]
    if not samples:
        print("没有可注入的样例。")
        return 2

    demo_root = samples_path.parent.parent
    ingest_url = _normalize_ingest_url(args.url)
    base_url = _api_base(ingest_url)
    print("=" * 96)
    print("注入目标: %s" % ingest_url)
    print("样例文件: %s（%d 条）" % (samples_path, len(samples)))
    print("=" * 96)

    rows: List[Dict[str, Any]] = []
    passed = 0
    for index, sample in enumerate(samples, 1):
        payload = _build_payload(sample, demo_root, args.with_audio)
        expected = str(sample.get("expected_level") or "-")
        if args.dry_run:
            print("[%d/%d] %s 预期 %s" % (index, len(samples), sample.get("id"), expected))
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            rows.append({"id": sample.get("id"), "expected": expected, "actual": None, "match": None})
            continue
        try:
            envelope = _post_json(ingest_url, payload, args.timeout)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:200]
            print("[%d/%d] %s 注入失败 HTTP %s: %s" % (index, len(samples), sample.get("id"), exc.code, detail))
            rows.append({"id": sample.get("id"), "expected": expected, "actual": None, "match": False})
            continue
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            print("中心服务不可达: %s" % exc)
            return 2
        if not envelope.get("ok"):
            error = envelope.get("error") or {}
            print(
                "[%d/%d] %s 注入失败 %s: %s"
                % (index, len(samples), sample.get("id"), error.get("code"), error.get("message"))
            )
            rows.append({"id": sample.get("id"), "expected": expected, "actual": None, "match": False})
            continue
        data = envelope.get("data") or {}
        level, clue_id = _extract_level(data, base_url, args.timeout)
        actual = _level_label(level)
        match = actual == expected
        if match:
            passed += 1
        rows.append(
            {
                "id": sample.get("id"),
                "category": sample.get("category"),
                "expected": expected,
                "actual": actual,
                "match": match,
                "clue_id": clue_id,
                "text": sample.get("text"),
            }
        )
        print(
            "[%d/%d] %-7s 预期 %-2s 实际 %-2s %s  clue=%s  %s"
            % (
                index,
                len(samples),
                sample.get("id"),
                expected,
                actual,
                "PASS" if match else "FAIL",
                clue_id,
                sample.get("text", ""),
            )
        )
        if args.delay and index < len(samples):
            time.sleep(args.delay)

    print("-" * 96)
    if args.dry_run:
        print("dry-run 完成，共 %d 条。" % len(rows))
        return 0

    total = len(rows)
    accuracy = (passed / total * 100.0) if total else 0.0
    summary = {
        "ingest_url": ingest_url,
        "total": total,
        "passed": passed,
        "failed": total - passed,
        "accuracy": round(accuracy, 1),
        "mismatches": [
            {
                "id": item.get("id"),
                "expected": item.get("expected"),
                "actual": item.get("actual"),
                "text": item.get("text"),
            }
            for item in rows
            if item.get("match") is False
        ],
    }
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print("对照结果：%d/%d 一致（%.1f%%）" % (passed, total, accuracy))
        if summary["mismatches"]:
            print("不一致样例：")
            for item in summary["mismatches"]:
                print(
                    "  - %s 预期 %s 实际 %s | %s"
                    % (item["id"], item["expected"], item["actual"], item["text"])
                )
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())
