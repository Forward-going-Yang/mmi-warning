"""模拟边缘声学事件命中，注入一条带 aed[] 的事件（用于演示看板的声学辅助判读）。

背景：当前没有真实录音素材，合成音频触发不了 CED 声学事件模型（实测：合成撞击被判成
Drum/Music，TTS 喊叫被判成 Speech）。为了演示看板「声学事件 + 置信度」的展示效果，
本脚本直接按边缘上报契约构造一条带 aed[] 的事件发给中心。

注意：这是**演示注入**，不是真实识别结果；真实部署时 aed[] 由边缘盒产出。

用法（在中心执行，因为要读本地音频文件）：
    python3 scripts/inject_acoustic_event.py
    python3 scripts/inject_acoustic_event.py --aed scream:0.82 impact:0.61
    python3 scripts/inject_acoustic_event.py --no-audio      # 不带音频（就没有情绪证据）
"""
from __future__ import annotations

import argparse
import base64
import json
import time
import urllib.error
import urllib.request

DEFAULT_URL = "http://127.0.0.1:8080"
DEFAULT_AUDIO = "demo-inputs/audio/demo-anomaly.wav"
DEFAULT_AED = "scream:0.82,impact:0.61"

EVENT_ZH = {"scream": "尖叫", "impact": "撞击", "glass_break": "玻璃破碎", "metal_scrape": "金属摩擦"}


def parse_aed(spec: str) -> list:
    """把 scream:0.82,impact:0.61 解析成 aed 数组。"""
    items = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        name, _, conf = part.partition(":")
        name = name.strip()
        if name not in EVENT_ZH:
            raise SystemExit("未知声学事件类型：%s（可选 %s）" % (name, "/".join(EVENT_ZH)))
        items.append({"event": name, "conf": float(conf or 0.8)})
    if not items:
        raise SystemExit("至少要给一个声学事件")
    return items


def main() -> int:
    """入口。"""
    ap = argparse.ArgumentParser(description="模拟边缘声学事件命中")
    ap.add_argument("--url", default=DEFAULT_URL)
    ap.add_argument("--audio", default=DEFAULT_AUDIO, help="附带音频（中心据此算情绪与转写）；传空字符串则不带")
    ap.add_argument("--aed", default=DEFAULT_AED)
    ap.add_argument("--node", default="cell-07-bed-01")
    ap.add_argument("--box", default="BOX01")
    args = ap.parse_args()

    aed = parse_aed(args.aed)
    ts = int(time.time() * 1000)
    payload = {
        "event_id": "DEMO-AED-%d" % ts,
        "ts": ts,
        "node_id": args.node,
        "box_id": args.box,
        "type": "acoustic",
        "trigger": aed[0]["event"],
        "score": aed[0]["conf"],
        "audio": {"clip_ref": "", "duration_ms": 0, "energy_db": -18.0},
        "aed": aed,
        "meta": {"demo": True, "note": "模拟边缘声学命中，非真实识别"},
    }

    if args.audio:
        try:
            raw = open(args.audio, "rb").read()
        except OSError as exc:
            raise SystemExit("读不到音频 %s：%s" % (args.audio, exc))
        payload["audio"]["data_b64"] = base64.b64encode(raw).decode("ascii")
        payload["audio"]["filename"] = "demo-acoustic.wav"

    url = args.url.rstrip("/") + "/v1/events"
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    print("注入声学事件：%s" % "、".join("%s(%.2f)" % (EVENT_ZH[a["event"]], a["conf"]) for a in aed))
    try:
        with urllib.request.urlopen(request, timeout=180) as response:
            data = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise SystemExit("注入失败 HTTP %d：%s" % (exc.code, exc.read().decode("utf-8", "replace")[:300]))
    except (urllib.error.URLError, TimeoutError) as exc:
        raise SystemExit("连不上中心：%s\n排查：systemctl status wscf-api；curl %s/v1/health" % (exc, args.url))

    if not data.get("ok"):
        raise SystemExit("接口返回错误：%s" % json.dumps(data.get("error"), ensure_ascii=False))
    info = data["data"]
    print("线索 %s  level=%s  confidence=%s  risk=%s" % (
        info.get("clue_id"), info.get("level"), info.get("confidence"), info.get("risk_dir")))
    print("去详情看「辅助判读：声学事件 / 情绪」区块：")
    print("  curl -s %s/v1/clues/%s" % (args.url.rstrip("/"), info.get("clue_id")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
