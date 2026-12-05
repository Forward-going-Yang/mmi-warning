"""边缘端推理（ASR + 情绪）与事件契约回归测试。

不加载真实模型：只验证配置解析、事件构造/校验、以及"文本/情绪随事件上行"的契约。
真实模型验证见 .deploy 下的端到端脚本（mock center + ingest 注入）。
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from edge.config import load_config
from edge.reporter import build_event, validate_event


def _event(**kwargs):
    base = dict(
        event_id="BOX01-1000-0001",
        ts=1000,
        node_id="cell-07-bed-01",
        box_id="BOX01",
        event_type="segment",
        trigger="segment",
        score=0.5,
        audio={"clip_ref": "BOX01/20261205/1000_001.wav", "duration_ms": 4000, "energy_db": -30.0},
    )
    base.update(kwargs)
    return build_event(**base)


def test_event_without_edge_fields():
    e = _event()
    assert "text" not in e and "emotion" not in e
    validate_event(e)


def test_event_with_text_and_emotion():
    e = _event(
        text="逻辑分区不能直接创建。",
        emotion={
            "usable": True,
            "reason": "",
            "deviation": 9.1,
            "direction": 4.0,
            "label": "亢奋",
            "level": "alarm",
            "top_features": [{"name": "f0_iqr", "z": 16.0, "direction": "up"}],
            "emotion_detail": {"primary": "愤怒"},
            "baseline_quality": "ok",
            "baseline_sample_count": 7,
            "source": "edge",
        },
    )
    assert e["text"] == "逻辑分区不能直接创建。"
    assert e["emotion"]["label"] == "亢奋"
    assert e["emotion"]["source"] == "edge"
    validate_event(e)


def test_text_too_long_rejected():
    try:
        _event(text="x" * 2001)
    except ValueError:
        return
    raise AssertionError("超长 text 应被拒绝")


def test_emotion_unknown_key_rejected():
    try:
        _event(emotion={"usable": True, "evil": 1})
    except ValueError:
        return
    raise AssertionError("契约外 emotion 字段应被拒绝")


def test_config_has_asr_and_emotion_sections():
    # 不依赖机器上是否有生产 edge.yaml：用 overrides 显式关闭，验证配置段存在且可覆盖
    cfg = load_config(None, overrides={"asr": {"enabled": False}, "emotion": {"enabled": False}})
    assert hasattr(cfg, "asr") and hasattr(cfg, "emotion")
    assert cfg.asr.enabled is False and cfg.emotion.enabled is False


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    failed = 0
    for fn in tests:
        try:
            fn()
            print("PASS", fn.__name__)
        except Exception as exc:
            failed += 1
            print("FAIL", fn.__name__, exc)
    print("")
    print("通过 %d/%d" % (len(tests) - failed, len(tests)))
    raise SystemExit(1 if failed else 0)
