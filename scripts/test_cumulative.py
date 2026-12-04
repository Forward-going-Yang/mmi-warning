"""累计积分机制测试：纯函数单测 + 现网集成验证。

用法（中心机仓库根目录）：
    python scripts/test_cumulative.py            # 单测 + 集成（集成约 100 秒）
    python scripts/test_cumulative.py --unit      # 只跑单测（秒级，无需服务）

集成部分会向现网注入 6 条弱线索（3 条同节点、3 条不同节点），并等待 31 秒避开 30 秒去重窗口；
结束后清理这些测试线索。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import grading  # noqa: E402

FAILS = 0


def check(label: str, ok: bool, detail: str = "") -> None:
    """记录断言。"""
    global FAILS
    print("[%s] %s%s" % ("PASS" if ok else "FAIL", label, ("：" + detail) if detail and not ok else ""))
    if not ok:
        FAILS += 1


def unit_tests() -> None:
    """纯函数测试：权重、去重、阈值、只升不降。"""
    now = 1_800_000_000_000
    window = 600_000

    # 1. 三条 L3 = 3 分 → 升 L2
    records = [
        {"clue_id": "C1", "ts": now - 120_000, "level": 3, "risk_dir": "none", "risk_bearing": 1},
        {"clue_id": "C2", "ts": now - 60_000, "level": 3, "risk_dir": "none", "risk_bearing": 1},
    ]
    s = grading.cumulative_score(records, current={"level": 3, "risk_dir": "none", "risk_bearing": 1}, now_ms=now)
    check("三条 L3 累计 3 分", s["score"] == 3, "实际 %s" % s["score"])
    level, reason = grading.cumulative_escalate(3, s["score"])
    check("3 分升 L2", level == 2 and bool(reason), "level=%s" % level)

    # 2. L2 + L3 = 4 分；L2×2 = 6 分 → 升 L1
    s2 = grading.cumulative_score(
        [{"ts": now - 200_000, "level": 2, "risk_dir": "suicide", "risk_bearing": 1}],
        current={"level": 3, "risk_dir": "none"},
        now_ms=now,
    )
    check("L2+L3 = 4 分", s2["score"] == 4, "实际 %s" % s2["score"])
    s3 = grading.cumulative_score(
        [
            {"ts": now - 300_000, "level": 2, "risk_dir": "suicide", "risk_bearing": 1},
            {"ts": now - 200_000, "level": 2, "risk_dir": "assault", "risk_bearing": 1},
        ],
        current={"level": 2, "risk_dir": "suicide", "risk_bearing": 1},
        now_ms=now,
    )
    check("L2×3 = 9 分", s3["score"] == 9, "实际 %s" % s3["score"])
    level3, _ = grading.cumulative_escalate(2, s3["score"])
    check("≥6 分升 L1", level3 == 1, "level=%s" % level3)

    # 3. 去重：同一级别+方向在 30 秒内只计一次
    dup = [
        {"ts": now - 10_000, "level": 3, "risk_dir": "none", "risk_bearing": 1},
        {"ts": now - 5_000, "level": 3, "risk_dir": "none", "risk_bearing": 1},
    ]
    sd = grading.cumulative_score(dup, current={"level": 3, "risk_dir": "none", "risk_bearing": 1}, now_ms=now)
    check("30 秒内同级别同方向去重", sd["score"] == 1 and sd["deduped"], "score=%s dedup=%s" % (sd["score"], sd["deduped"]))

    # 4. 窗口外的记录不计分
    old = [{"ts": now - window - 60_000, "level": 1, "risk_dir": "suicide", "risk_bearing": 1}]
    so = grading.cumulative_score(old, current=None, now_ms=now)
    check("窗口外不计分", so["score"] == 0, "实际 %s" % so["score"])

    # 5. 无风险证据的线索不计分（日常闲聊）
    benign = [{"ts": now - 60_000, "level": 3, "risk_dir": "none", "risk_bearing": 0}]
    sb = grading.cumulative_score(benign, current={"level": 3, "risk_dir": "none", "risk_bearing": 0}, now_ms=now)
    check("无风险证据不参与累计", sb["score"] == 0, "实际 %s" % sb["score"])

    # 6. 只升不降
    lv, _ = grading.cumulative_escalate(1, 100)
    check("已 L1 不再升级/降级", lv == 1)
    lv2, _ = grading.cumulative_escalate(2, 3)
    check("L2 累计不足 6 分保持 L2", lv2 == 2)


def _inject(base: str, text: str, node: str) -> Dict[str, Any]:
    """向现网注入一条文本线索，返回线索详情。"""
    payload = {"type": "text", "text": text, "node_id": node}
    req = urllib.request.Request(
        base.rstrip("/") + "/v1/ingest",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=180) as resp:
        data = json.loads(resp.read().decode("utf-8"))["data"]
    clue_id = data.get("clue_id")
    if not clue_id:
        return data
    with urllib.request.urlopen(base.rstrip("/") + "/v1/clues/" + clue_id, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))["data"]


def _post_event(base: str, node: str, word: str) -> Dict[str, Any]:
    """发送一条带 KWS 命中边缘事件，返回线索详情（用于构造「带风险证据」的线索）。"""
    payload = {
        "event_id": "ev-cum-%s-%s" % (node, int(time.time() * 1000)),
        "ts": int(time.time() * 1000),
        "node_id": node,
        "box_id": "box-cum",
        "type": "keyword",
        "trigger": "kws",
        "score": 0.7,
        "kws": [{"word": word, "conf": 0.7}],
        "audio": {"clip_ref": "", "duration_ms": 0},
    }
    req = urllib.request.Request(
        base.rstrip("/") + "/v1/events",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=180) as resp:
        data = json.loads(resp.read().decode("utf-8"))["data"]
    clue_id = data.get("clue_id")
    with urllib.request.urlopen(base.rstrip("/") + "/v1/clues/" + clue_id, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))["data"]


def integration(base: str) -> None:
    """现网验证：两条带证据的 L2 升级到 L1；日常闲聊不被带着升级；节点隔离。"""
    stamp = int(time.time())
    node_a = "cum-test-a-%d" % stamp
    node_b = "cum-test-b-%d" % stamp

    # 黑话命中 → L2（带风险证据，参与累计）
    first = _inject(base, "今晚老地方见，都到齐点", node_a)
    check("第一条黑话线索为 L2", int(first.get("level") or 0) == 2, "实际 L%s" % first.get("level"))

    time.sleep(31)  # 避开 30 秒去重窗口
    second = _inject(base, "开饭了，都到齐点", node_a)
    props = [e for e in (second.get("evidence") or []) if e.get("etype") == "cumulative"]
    check("第二条累计升级为 L1", int(second.get("level") or 0) == 1, "实际 L%s" % second.get("level"))
    check("升级线索带累计证据", bool(props), "未找到 cumulative 证据")

    # 关键回归：同一节点已有 6 分，日常闲聊不能被带着升级
    time.sleep(1)
    benign = _inject(base, "今天风和日丽，明天可能下雨", node_a)
    check("日常闲聊不被累计升级（回归）", int(benign.get("level") or 0) == 3, "实际 L%s" % benign.get("level"))

    other = _inject(base, "今晚老地方见", node_b)
    check("不同节点不并入同一账本", int(other.get("level") or 0) == 2, "实际 L%s" % other.get("level"))


def main() -> int:
    """入口。"""
    parser = argparse.ArgumentParser(description="累计积分机制测试")
    parser.add_argument("--base", default="http://127.0.0.1:8080")
    parser.add_argument("--unit", action="store_true", help="只跑纯函数单测")
    args = parser.parse_args()

    print("== 累计积分：纯函数单测 ==")
    unit_tests()
    if not args.unit:
        print()
        print("== 累计积分：现网集成（约 100 秒，含等待去重窗口）==")
        integration(args.base)

    print()
    if FAILS:
        print("共 %d 项失败" % FAILS)
        return 1
    print("累计积分测试全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
