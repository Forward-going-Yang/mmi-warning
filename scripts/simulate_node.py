"""模拟感知采集节点：读 wav -> 算 RMS -> 越过能量门限则上传片段到边缘 ingest。

行为对齐真实节点：节点侧先做能量门限判断，未越限就不占用网络；越限后把片段
（本脚本直接上传整段 wav，演示素材约 4~6 s）以 JSON + base64 发到边缘。

只依赖标准库（wave/urllib/base64/array），可在任意 Python 3.10 环境运行。
边缘地址默认 http://127.0.0.1:8765，对应 edge.yaml 的 ingest.host/port。

退出码：0 = 发送成功或未越限（节点不上传）；1 = 连接/服务端错误；2 = 参数或音频文件错误。
"""
from __future__ import annotations

import argparse
import array
import base64
import json
import math
import os
import sys
import time
import urllib.error
import urllib.request
import wave
from typing import Any, Dict, List, Optional, Tuple

SAMPLE_RATE = 16000
DEFAULT_EDGE = "http://127.0.0.1:8765"
USER_AGENT = "wscf-sim-node/0.1"


class ConnectionFailure(RuntimeError):
    """请求边缘服务失败（连接拒绝、超时、DNS 等），需要打印排查建议。"""


def _load_wav(path: str) -> Tuple[bytes, array.array]:
    """读取并校验 16 kHz 单声道 16-bit wav，返回 (原始文件字节, int16 采样数组)。"""
    try:
        with open(path, "rb") as handle:
            raw = handle.read()
    except OSError as exc:
        raise ValueError("读取音频文件失败: %s（%s）" % (path, exc)) from exc
    try:
        with wave.open(path, "rb") as wav:
            channels = int(wav.getnchannels())
            width = int(wav.getsampwidth())
            rate = int(wav.getframerate())
            frames = wav.readframes(wav.getnframes())
    except (wave.Error, EOFError, OSError) as exc:
        raise ValueError("不是可读的 PCM WAV: %s（%s）" % (path, exc)) from exc
    if channels != 1:
        raise ValueError("wav 声道数=%d，必须为单声道（channels=1）" % channels)
    if width != 2:
        raise ValueError("wav 位宽=%d 字节，必须为 16-bit PCM" % width)
    if rate != SAMPLE_RATE:
        raise ValueError("wav 采样率=%d，必须为 %d" % (rate, SAMPLE_RATE))
    if not frames:
        raise ValueError("wav 没有音频采样数据: %s" % path)
    samples = array.array("h")
    samples.frombytes(frames)
    if sys.byteorder != "little":
        samples.byteswap()
    return raw, samples


def _rms_dbfs(samples: array.array) -> float:
    """计算整段采样的 RMS 能量（dBFS）；全静音返回 -120 dB。"""
    if not samples:
        return -120.0
    total = 0.0
    for value in samples:
        total += float(value) * float(value)
    rms = math.sqrt(total / float(len(samples))) / 32768.0
    if rms <= 1e-12:
        return -120.0
    return 20.0 * math.log10(rms)


def _build_payload(
    raw_wav: bytes, samples: array.array, node_id: str, box_id: str, energy_db: float
) -> Dict[str, Any]:
    """构造 /v1/node/audio 请求体（wav 格式；meta 带模拟盒号便于溯源）。"""
    return {
        "node_id": node_id,
        "ts": int(time.time() * 1000),
        "energy_db": round(float(energy_db), 2),
        "sample_rate": SAMPLE_RATE,
        "channels": 1,
        "audio_format": "wav",
        "audio_b64": base64.b64encode(raw_wav).decode("ascii"),
        "meta": {"edge_box": box_id, "source": "simulate_node"},
    }


def _post_json(url: str, payload: Dict[str, Any], timeout_s: float) -> Tuple[int, Optional[Dict[str, Any]], str]:
    """POST JSON 到边缘；返回 (HTTP 状态码, 解析后的 JSON 或 None, 原始文本)。"""
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=float(timeout_s)) as response:
            status = int(response.getcode() or 0)
            text = response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        status = int(exc.code or 0)
        try:
            text = exc.read().decode("utf-8", errors="replace")
        except Exception:
            text = ""
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ConnectionFailure(str(exc)) from exc
    try:
        parsed = json.loads(text) if text.strip() else None
    except ValueError:
        parsed = None
    return status, parsed, text


def _print_hits(kws: List[Dict[str, Any]], aed: List[Dict[str, Any]]) -> None:
    """以表格形式打印边缘本次识别到的关键词与声学事件。"""
    print("  关键词命中：%d 条" % len(kws))
    if kws:
        print("    %-14s %8s %10s" % ("词", "置信度", "offset_ms"))
        print("    %-14s %8s %10s" % ("-" * 12, "-" * 7, "-" * 9))
        for item in kws:
            print(
                "    %-14s %8.3f %10d"
                % (
                    str(item.get("word", "")),
                    float(item.get("conf", 0.0) or 0.0),
                    int(item.get("offset_ms", 0) or 0),
                )
            )
    else:
        print("    （无）")
    print("  声学事件：%d 条" % len(aed))
    if aed:
        print("    %-14s %8s" % ("事件", "置信度"))
        print("    %-14s %8s" % ("-" * 12, "-" * 7))
        for item in aed:
            print(
                "    %-14s %8.3f"
                % (str(item.get("event", "")), float(item.get("conf", 0.0) or 0.0))
            )
    else:
        print("    （无）")


def _print_connection_help(edge_url: str, reason: str) -> None:
    """打印连接失败时的排查建议。"""
    print("连接边缘失败：%s" % reason, file=sys.stderr)
    print("请依次排查：", file=sys.stderr)
    print("  1) 边缘 ingest 服务是否启动：systemctl status wscf-edge-ingest", file=sys.stderr)
    print("     或前台启动：cd ~/wscf && python3 -m edge.ingest_server --config edge.yaml", file=sys.stderr)
    print("     日志：tail -f ~/wscf/logs/edge-ingest.log", file=sys.stderr)
    print("  2) 端口是否放行：ss -lntp | grep 8765；sudo ufw status", file=sys.stderr)
    print("  3) 地址是否写错：--edge http://<边缘IP>:8765（当前 %s）" % edge_url, file=sys.stderr)
    print("  4) 来源 IP 是否在白名单：edge.yaml 的 ingest.allow_cidrs", file=sys.stderr)


def _parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    """解析模拟节点参数。"""
    parser = argparse.ArgumentParser(
        prog="python3 scripts/simulate_node.py", description="WSCF 模拟采集节点（wav -> 边缘 ingest）"
    )
    parser.add_argument("--file", required=True, help="16 kHz 单声道 16-bit wav 路径")
    parser.add_argument("--edge", default=DEFAULT_EDGE, help="边缘 ingest 地址（默认 %s）" % DEFAULT_EDGE)
    parser.add_argument("--node", default="cell-07-bed-01", help="节点编号（请求 node_id）")
    parser.add_argument("--box", default="BOX01", help="边缘盒编号（写入 meta.edge_box 便于溯源）")
    parser.add_argument(
        "--threshold-db", type=float, default=-45.0, help="能量门限 dBFS；低于该值节点不上传"
    )
    parser.add_argument("--repeat", type=int, default=1, help="重复发送次数，默认 1，间隔 1 秒")
    parser.add_argument("--dry-run", action="store_true", help="只打印将发送的报文摘要，不发请求")
    parser.add_argument(
        "--timeout",
        type=float,
        default=120.0,
        help="单次请求超时秒数，默认 120（边缘识别 4~7 s 片段约需 10~20 s）",
    )
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    """脚本入口：读音频、判断门限、构造报文并按次数上报边缘。"""
    args = _parse_args(argv)
    if args.repeat < 1:
        print("--repeat 必须 >= 1: %s" % args.repeat, file=sys.stderr)
        return 2
    if not math.isfinite(float(args.threshold_db)):
        print("--threshold-db 必须是有限数值", file=sys.stderr)
        return 2
    edge = str(args.edge).rstrip("/")
    if not (edge.startswith("http://") or edge.startswith("https://")):
        print("--edge 必须是 http:// 或 https:// 地址: %s" % edge, file=sys.stderr)
        return 2
    url = edge + "/v1/node/audio"

    try:
        raw_wav, samples = _load_wav(args.file)
    except ValueError as exc:
        print("音频文件不可用: %s" % exc, file=sys.stderr)
        return 2

    duration_ms = int(round(len(samples) * 1000.0 / SAMPLE_RATE))
    energy_db = _rms_dbfs(samples)
    print(
        "音频: %s（%d Hz 单声道 16-bit，%d ms，%d 字节）"
        % (args.file, SAMPLE_RATE, duration_ms, len(raw_wav))
    )
    print(
        "RMS 能量: %.2f dBFS（节点门限 %.2f dBFS）" % (energy_db, float(args.threshold_db))
    )
    if energy_db < float(args.threshold_db):
        print("未越限，节点不上传")
        return 0

    if args.dry_run:
        payload = _build_payload(raw_wav, samples, args.node, args.box, energy_db)
        print("[dry-run] 将发送 POST %s" % url)
        print("  node_id=%s box=%s（写入 meta.edge_box）" % (args.node, args.box))
        print("  sample_rate=%d channels=1 audio_format=wav" % SAMPLE_RATE)
        print(
            "  音频字节=%d base64 字符=%d 时长=%d ms"
            % (len(raw_wav), len(payload["audio_b64"]), duration_ms)
        )
        print(
            "  ts=%d energy_db=%.2f meta=%s"
            % (payload["ts"], payload["energy_db"], json.dumps(payload["meta"], ensure_ascii=False))
        )
        print("  未发送请求（去掉 --dry-run 才会真正上报）")
        return 0

    for index in range(1, args.repeat + 1):
        payload = _build_payload(raw_wav, samples, args.node, args.box, energy_db)
        print(
            "[%d/%d] POST %s（node=%s，ts=%d）"
            % (index, args.repeat, url, args.node, payload["ts"])
        )
        started = time.perf_counter()
        try:
            status, body, text = _post_json(url, payload, float(args.timeout))
        except ConnectionFailure as exc:
            _print_connection_help(url, str(exc))
            return 1
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        print("HTTP %d，耗时 %.1f ms" % (status, elapsed_ms))
        if status < 200 or status >= 300 or not isinstance(body, dict) or not body.get("ok"):
            error = body.get("error") if isinstance(body, dict) else None
            if isinstance(error, dict):
                print(
                    "边缘返回错误：%s: %s" % (error.get("code"), error.get("message")),
                    file=sys.stderr,
                )
            else:
                print("边缘返回非预期响应：%s" % (text[:500] or "<空>"), file=sys.stderr)
            return 1
        data = body.get("data") or {}
        print(
            "响应：accepted=%s segments=%s events=%s reported=%s reporter_error=%s"
            % (
                data.get("accepted"),
                data.get("segments"),
                data.get("events"),
                data.get("reported"),
                data.get("reporter_error"),
            )
        )
        _print_hits(data.get("kws") or [], data.get("aed") or [])
        events = int(data.get("events") or 0)
        reported = int(data.get("reported") or 0)
        if events > 0 and reported == 0:
            print(
                "【注意】事件已生成但未上报中心：%s"
                % (data.get("reporter_error") or "中心不可达/拒绝，详见边缘日志")
            )
        elif events == 0:
            print("本次无 KWS/AED 命中：边缘仅加密留档、未生成事件（events=0，属正常）")
        if index < args.repeat:
            time.sleep(1.0)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
