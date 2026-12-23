"""边缘声学通道特征自测（P1-13..P1-16 的边缘部分）。

覆盖：
1. 检测器：窄带 300–3400 Hz 命中 phone_call；宽频/静音/过短/非 16 kHz/关闭全部不标；
2. 证据：置信度有界、对讲回声（延迟副本）抬升 intercom_echo、调试字段不随事件上报；
3. 配置：edge.yaml acoustic_channel.enabled/min_confidence 生效且有启动期校验；
4. 集成：EdgeService 把 tag 写进事件 meta.acoustic_channel，事件仍通过契约校验；
5. 降级：检测抛异常时事件照常上报、不写字段、不报错（判级侧纯内容判断的前提）。

运行（开发机需 numpy/PyYAML；不连生产库、不加载模型）：
    .venv/bin/python -m pytest edge/test_acoustic_channel.py -q
或：
    .venv/bin/python edge/test_acoustic_channel.py
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import numpy as np  # noqa: E402

from edge import acoustic_channel as ac  # noqa: E402
from edge.config import EdgeConfig, _validate, load_config  # noqa: E402
from edge.main import EdgeService  # noqa: E402
from edge.trigger import Segment  # noqa: E402

SR = ac.SAMPLE_RATE


# ---------------------------------------------------------------------------
# 合成音频：16 kHz 单声道，覆盖电话窄带 / 宽频 / 回声 / 静音
# ---------------------------------------------------------------------------


def band_limited_noise(
    seconds: float = 4.0,
    lo: float = 300.0,
    hi: float = 3400.0,
    amplitude: float = 0.06,
    seed: int = 7,
) -> np.ndarray:
    """带限白噪声：模拟电话通道（300–3400 Hz）内的语音能量分布。"""
    count = int(SR * seconds)
    rng = np.random.default_rng(seed)
    noise = rng.standard_normal(count).astype(np.float64)
    freqs = np.fft.rfftfreq(count, d=1.0 / SR)
    spectrum = np.fft.rfft(noise)
    spectrum[(freqs < lo) | (freqs > hi)] = 0.0
    signal = np.fft.irfft(spectrum, count)
    rms = float(np.sqrt(np.mean(signal**2)))
    return (signal / max(rms, 1e-9) * amplitude).astype(np.float32)


def fullband_noise(seconds: float = 4.0, amplitude: float = 0.06, seed: int = 7) -> np.ndarray:
    """宽频白噪声：模拟现场麦克风/宽频通道，不应被标成电话通道。"""
    count = int(SR * seconds)
    rng = np.random.default_rng(seed)
    return (rng.standard_normal(count) * amplitude).astype(np.float32)


def with_echo(samples: np.ndarray, delay_s: float = 0.3, gain: float = 0.6) -> np.ndarray:
    """叠一个延迟副本：模拟对讲扩音回采（扬声器声音再被麦克风拾取）。"""
    shift = int(round(delay_s * SR))
    out = samples.astype(np.float32).copy()
    out[shift:] += gain * samples[:-shift]
    peak = float(np.max(np.abs(out))) or 1.0
    if peak > 0.9:
        out = out / peak * 0.9
    return out.astype(np.float32)


def silent(seconds: float = 4.0) -> np.ndarray:
    return np.zeros(int(SR * seconds), dtype=np.float32)


def test_narrowband_tags_phone_call() -> str:
    """300–3400 Hz 窄带 + 3.4 kHz 陡滚降 -> tag phone_call。"""
    hint = ac.detect_phone_channel(band_limited_noise())
    assert hint is not None, "窄带信号应命中 phone_call"
    assert hint["tag"] == ac.TAG_PHONE_CALL, hint
    assert hint["schema"] == ac.SCHEMA
    assert 0.0 <= hint["confidence"] <= 1.0, hint
    evidence = hint["evidence"]
    assert evidence["narrowband"] >= 0.8, evidence
    assert evidence["mobile_quality"] >= 0.5, evidence
    json.dumps(hint)  # 可 JSON 序列化（随事件上报）
    return "窄带命中 tag=phone_call，conf=%.2f" % hint["confidence"]


def test_fullband_not_tagged() -> str:
    """宽频通道不应误标电话：两侧（<300 / >3400 Hz）都有能量。"""
    assert ac.detect_phone_channel(fullband_noise()) is None
    return "宽频白噪声不标 phone_call"


def test_silence_short_and_rate_gated() -> str:
    """静音、过短片段、非 16 kHz 均不给结论（宁漏不误）。"""
    assert ac.detect_phone_channel(silent()) is None
    short = band_limited_noise(seconds=0.2)
    assert ac.detect_phone_channel(short) is None
    assert ac.detect_phone_channel(band_limited_noise(), sample_rate=8000) is None
    # 低电平（-60 dBFS 左右）视为静音/底噪
    assert ac.detect_phone_channel(band_limited_noise(amplitude=0.001)) is None
    return "静音/0.2s/8kHz/低电平均不标"


def test_echo_evidence_and_confidence() -> str:
    """对讲回声：延迟副本抬升 intercom_echo 与综合置信度。"""
    plain = ac.detect_phone_channel(band_limited_noise())
    echoed = ac.detect_phone_channel(with_echo(band_limited_noise()))
    assert plain is not None and echoed is not None
    assert plain["evidence"]["intercom_echo"] < 0.5, plain
    assert echoed["evidence"]["intercom_echo"] >= 0.8, echoed
    assert echoed["confidence"] > plain["confidence"], (plain, echoed)
    assert 0.2 <= float(echoed.get("echo_delay_s", 0.0)) <= 0.45, echoed
    return "回声证据 %.2f -> %.2f，置信度 %.2f -> %.2f" % (
        plain["evidence"]["intercom_echo"],
        echoed["evidence"]["intercom_echo"],
        plain["confidence"],
        echoed["confidence"],
    )


def test_speech_prob_gate() -> str:
    """speech_prob 只用于「窄带证据不强」时排除非人声；窄带强时豁免。

    真实电话窄带会让 PANNs speech_prob 掉到 0，若继续门控会漏掉真正的电话通道。
    """
    signal = band_limited_noise()
    # 窄带足够强：即便 AED speech_prob=0 也应标出（回归 2026-12-15 真机电话 wav）
    assert ac.detect_phone_channel(signal, speech_prob=0.0) is not None
    assert ac.detect_phone_channel(signal, speech_prob=0.1) is not None
    assert ac.detect_phone_channel(signal, speech_prob=0.9) is not None
    # 宽频 + 低 speech_prob：不标
    assert ac.detect_phone_channel(fullband_noise(), speech_prob=0.1) is None
    return "窄带强豁免 speech_prob；宽频低概率仍拦截"


def test_disabled_and_threshold() -> str:
    """enabled=false / 门槛抬高时不标（配置开关与阈值生效）。"""
    signal = band_limited_noise()
    assert ac.detect_phone_channel(signal, enabled=False) is None
    assert ac.detect_phone_channel(signal, min_confidence=1.0) is None
    return "enabled/min_confidence 生效"


def test_bad_inputs_never_raise() -> str:
    """脏输入一律返回 None，不抛异常（边缘链路不允许被通道特征打断）。"""
    assert ac.detect_phone_channel(None) is None
    assert ac.detect_phone_channel([]) is None
    assert ac.detect_phone_channel(np.zeros((2, 100), dtype=np.float32)) is None
    bad = band_limited_noise()
    bad[10] = np.nan
    assert ac.detect_phone_channel(bad) is None
    assert ac.detect_phone_channel("not-audio") is None
    return "脏输入返回 None 且无异常"


def test_public_hint_strips_debug_fields() -> str:
    """上报只带契约字段：去掉以下划线开头的调试比值。"""
    hint = ac.detect_phone_channel(band_limited_noise())
    assert hint is not None and "_detail" in hint
    payload = ac.public_hint(hint)
    assert payload is not None
    assert "_detail" not in payload, payload
    assert set(payload) >= {"schema", "tag", "confidence", "evidence"}, payload
    assert ac.public_hint(None) is None and ac.public_hint({}) is None
    return "public_hint 去掉调试字段"


def test_config_section() -> str:
    """edge.yaml 的 acoustic_channel 节可配，非法值启动期报错。"""
    assert EdgeConfig().acoustic_channel.enabled is True
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "edge.yaml"
        path.write_text(
            "acoustic_channel:\n  enabled: false\n  min_confidence: 0.7\n", encoding="utf-8"
        )
        cfg = load_config(str(path))
    assert cfg.acoustic_channel.enabled is False
    assert cfg.acoustic_channel.min_confidence == 0.7
    cfg = EdgeConfig()
    cfg.acoustic_channel.min_confidence = 1.5
    try:
        _validate(cfg)
    except ValueError as exc:
        assert "acoustic_channel.min_confidence" in str(exc), exc
    else:  # pragma: no cover
        raise AssertionError("非法 min_confidence 应被启动期校验拒绝")
    return "配置节生效且校验 min_confidence"


# ---------------------------------------------------------------------------
# 集成：EdgeService -> 事件 meta.acoustic_channel（随 /v1/events 上报）
# ---------------------------------------------------------------------------


class FakeKws:
    def process(self, samples: Any) -> List[Any]:
        return []


class FakeAed:
    last_speech_prob = 0.9

    def process(self, samples: Any) -> List[Any]:
        return []


class FakeCache:
    outbox_count = 0

    def save_clip(self, samples: Any, sample_rate: int, box_id: str, ts_ms: int) -> Any:
        class Clip:
            clip_ref = "BOX01/20261215/120000_001.wav"

        return Clip()


class FakeReporter:
    failed = 0

    def __init__(self) -> None:
        self.events: List[Dict[str, Any]] = []

    def send(self, event: Dict[str, Any]) -> bool:
        self.events.append(event)
        return True

    def maybe_flush(self) -> int:
        return 0

    def flush_outbox(self) -> int:
        return 0


class FakeWriter:
    def write_event(self, event: Dict[str, Any]) -> str:
        return "written"

    def close(self) -> None:
        return None


def make_segment(samples: np.ndarray, trigger_ms: int = 1765771200000) -> Segment:
    return Segment(
        samples=samples,
        start_ms=trigger_ms - int(samples.size * 1000 / SR),
        trigger_ms=trigger_ms,
        duration_ms=int(samples.size * 1000 / SR),
        energy_db=-24.0,
        noise_floor_db=-60.0,
        extended=False,
        truncated=False,
        frame_db=-24.0,
    )


def run_service(samples: np.ndarray, *, enabled: bool = True) -> FakeReporter:
    cfg = EdgeConfig()
    cfg.ingest.report_all = True  # 演示模式：无 KWS/AED 命中也会构造并上报事件
    cfg.acoustic_channel.enabled = enabled
    reporter = FakeReporter()
    service = EdgeService(cfg, FakeCache(), reporter, FakeKws(), FakeAed())
    service.message_writer = FakeWriter()
    service.handle_segment(make_segment(samples), source_label="test")
    return reporter


def test_service_reports_tag_in_event_meta() -> str:
    """整句事件里带 meta.acoustic_channel={tag:phone_call,...}，仍通过契约校验。"""
    reporter = run_service(band_limited_noise())
    assert len(reporter.events) == 1, reporter.events
    event = reporter.events[0]
    assert event["type"] == "segment", event
    channel = (event.get("meta") or {}).get("acoustic_channel")
    assert isinstance(channel, dict), event.get("meta")
    assert channel["tag"] == "phone_call" and 0.0 <= channel["confidence"] <= 1.0, channel
    assert event["meta"]["edge_version"], event["meta"]
    json.dumps(event)  # 上报前必须可 JSON 序列化
    return "事件 meta.acoustic_channel.tag=phone_call"


def test_service_no_tag_for_wideband_or_disabled() -> str:
    """宽频片段/关闭开关时不写字段（判级侧按纯内容判断）。"""
    wideband = run_service(fullband_noise())
    assert len(wideband.events) == 1
    assert "acoustic_channel" not in (wideband.events[0].get("meta") or {})
    disabled = run_service(band_limited_noise(), enabled=False)
    assert len(disabled.events) == 1
    assert "acoustic_channel" not in (disabled.events[0].get("meta") or {})
    return "宽频/关闭时不写 acoustic_channel"


def test_service_channel_failure_degrades_silently(monkeypatch: Any = None) -> str:
    """检测抛异常时事件仍照常上报，不写字段、不报错（P1-16 降级）。"""
    original = ac.detect_phone_channel

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("模拟通道特征崩溃")

    ac.detect_phone_channel = boom
    try:
        reporter = run_service(band_limited_noise())
    finally:
        ac.detect_phone_channel = original
    assert len(reporter.events) == 1, "检测异常不应丢事件"
    assert "acoustic_channel" not in (reporter.events[0].get("meta") or {})
    return "检测异常时事件照常上报、字段缺失、无异常"


TESTS = [
    test_narrowband_tags_phone_call,
    test_fullband_not_tagged,
    test_silence_short_and_rate_gated,
    test_echo_evidence_and_confidence,
    test_speech_prob_gate,
    test_disabled_and_threshold,
    test_bad_inputs_never_raise,
    test_public_hint_strips_debug_fields,
    test_config_section,
    test_service_reports_tag_in_event_meta,
    test_service_no_tag_for_wideband_or_disabled,
    test_service_channel_failure_degrades_silently,
]


def main() -> int:
    """逐项运行并打印 PASS/FAIL；返回退出码。"""
    failures = 0
    print("== wscf edge acoustic-channel tests ==")
    for test in TESTS:
        try:
            detail = test()
            print("[PASS] %-46s %s" % (test.__name__, detail))
        except Exception as exc:  # 单测失败不影响其余项
            failures += 1
            print("[FAIL] %-46s %s: %s" % (test.__name__, type(exc).__name__, exc))
    print("RESULT %s（%d 项失败）" % ("PASS" if failures == 0 else "FAIL", failures))
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
