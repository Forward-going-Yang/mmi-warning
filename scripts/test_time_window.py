"""允许时段（时段修正）测试：纯函数单测 + 现网降档验证。

用法（中心机仓库根目录）：
    python scripts/test_time_window.py --unit     # 纯函数，秒级
    python scripts/test_time_window.py            # 单测 + 现网验证（需 API 与配置，约 10 秒）

现网验证需要临时在 config.yaml 里配置一个测试短语（脚本会提示，不自动改配置）。
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import grading  # noqa: E402
from app.config import GradingConfig  # noqa: E402

FAILS = 0


def check(label: str, ok: bool, detail: str = "") -> None:
    """记录断言。"""
    global FAILS
    print("[%s] %s%s" % ("PASS" if ok else "FAIL", label, ("：" + detail) if detail and not ok else ""))
    if not ok:
        FAILS += 1


def unit_tests() -> None:
    """纯函数测试：解析、跨零点、容差、命中与未命中。"""
    check("解析 HH:MM-HH:MM", grading.parse_time_window("11:00-13:00") == (660, 780))
    check("解析跨零点 21:00-06:00", grading.parse_time_window("21:00-06:00") == (1260, 1800))
    check("非法格式返回 None", grading.parse_time_window("abc") is None)

    # 固定时间点：2026-11-27 12:00
    noon = int(dt.datetime(2026, 11, 27, 12, 0).timestamp() * 1000)
    check("12:00 落在 11:00-13:00", grading.in_allowed_window(["11:00-13:00"], noon))
    check("12:00 不在 14:00-16:00", not grading.in_allowed_window(["14:00-16:00"], noon))
    # 容差：13:10 对 11:00-13:00，容差 20 分钟应算命中；容差 0 不算
    late = int(dt.datetime(2026, 11, 27, 13, 10).timestamp() * 1000)
    check("容差 20 分钟命中", grading.in_allowed_window(["11:00-13:00"], late, 20))
    check("容差 0 不命中", not grading.in_allowed_window(["11:00-13:00"], late, 0))
    # 跨零点：01:30 落在 21:00-06:00
    night = int(dt.datetime(2026, 11, 27, 1, 30).timestamp() * 1000)
    check("跨零点窗口命中", grading.in_allowed_window(["21:00-06:00"], night))

    cfg = GradingConfig()
    cfg.allowed_hours = {"吃饭了没": ["11:00-13:00"]}
    cfg.time_tolerance_min = 20
    mod = grading.time_modifier("今天吃饭了没", noon, cfg)
    check("命中短语且时段内", mod.get("applied") and mod.get("in_window"), str(mod))
    mod2 = grading.time_modifier("今天吃了没", noon, cfg)
    check("未命中短语不参与", not mod2.get("applied"))


def _inject(base: str, text: str) -> Dict[str, Any]:
    """注入文本并返回线索详情。"""
    payload = {"type": "text", "text": text, "node_id": "time-window-test"}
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


def integration(base: str) -> None:
    """现网验证：配置中开启时段短语后，L2 应被降为 L3，且硬信号不被降级。"""
    print("提示：需先在中心 config.yaml 的 grading 段配置：")
    print("  allowed_hours:")
    print("    \"测试时段用语\": [\"00:00-23:59\"]")
    print()
    clue = _inject(base, "测试时段用语，今晚老地方见，都到齐点，开饭")
    level = int(clue.get("level") or 0)
    props = [e for e in (clue.get("evidence") or []) if e.get("etype") == "time_window"]
    check("时段内命中：黑话线索由 L2 降为 L3", level == 3, "实际 L%d" % level)
    check("证据链带时段修正说明", bool(props), "未找到 time_window 证据")

    hard = _inject(base, "测试时段用语，我不想活了")
    check("硬信号不因时段降级（仍 L1）", int(hard.get("level") or 0) == 1, "实际 L%s" % hard.get("level"))


def main() -> int:
    """入口。"""
    parser = argparse.ArgumentParser(description="允许时段修正测试")
    parser.add_argument("--base", default="http://127.0.0.1:8080")
    parser.add_argument("--unit", action="store_true", help="只跑纯函数单测")
    args = parser.parse_args()

    print("== 时段修正：纯函数单测 ==")
    unit_tests()
    if not args.unit:
        print()
        print("== 时段修正：现网验证 ==")
        integration(args.base)

    print()
    if FAILS:
        print("共 %d 项失败" % FAILS)
        return 1
    print("时段修正测试全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
