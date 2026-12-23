"""断句模块 + split ingest 分段分发测试（离线、纯 Python/numpy，无模型/网络）。

覆盖合同 plan/判级口径统一与断句并发-总计划-2026-12-17.md §1.3 与
plan/AI-4-断句优化-任务书-2026-12-18.md：
- 正常短句 1 段；>=0.8 s 静音切段（3 段）；<0.8 s 停顿不切（不跨长静音合并）；
- 长独白 >12 s 强切，每段 <=12 s；<0.3 s 孤立碎片丢弃、不足 0.8 s 停顿并入相邻段；
- 文本超 80 字按标点切、fixed 模式按字数切、英文不切在词中间；
- segment_id 稳定唯一（node+base_ts+段序号+内容短哈希；同输入重跑 id 一致）；
- edge.yaml 的 segmentation 配置读取与非法值拒绝；
- split ingest：整句只发 kws/aed 一次，逐段只发 grading（桩 bus 记录每段 meta）；
- AudioBus 新增 targets 过滤不改变默认（三目标全发）行为。

运行：./.venv/bin/python -m pytest tests/test_segmentation.py -q
"""
from __future__ import annotations

import numpy as np
import pytest

from edge.audio_bus import AudioBus, DispatchResult
from edge.config import EdgeConfig, _validate, load_config
from edge.ingest_service import SplitEdgeService, SplitIngestApp
from edge.segmentation import (
    Frame,
    SegmentationConfig,
    Segment,
    make_segment_id,
    samples_energy_db,
    split_frames,
    split_samples,
    split_text,
    validate_config,
)
from edge.service_config import ServiceEndpoint, SplitConfig

SR = 16000
FRAME_MS = 30


def tone(seconds: float, amp: float = 0.2, freq: float = 440.0) -> np.ndarray:
    """生成 16 kHz 单声道正弦（amp=0.2 时 RMS 约 -17 dBFS，高于 -40 dBFS 阈值）。"""
    count = max(1, int(round(float(seconds) * SR)))
    timeline = np.arange(count, dtype=np.float32) / float(SR)
    return (amp * np.sin(2.0 * np.pi * freq * timeline)).astype(np.float32)


def silence(seconds: float) -> np.ndarray:
    """生成 16 kHz 单声道数字静音。"""
    return np.zeros(max(1, int(round(float(seconds) * SR))), dtype=np.float32)


def frames_of(specs) -> list:
    """按 [(时长毫秒, 能量 dBFS[, 文本]), ...] 生成 30 ms 连续帧。"""
    frames = []
    cursor = 0
    for spec in specs:
        duration_ms = int(spec[0])
        energy = float(spec[1])
        text = str(spec[2]) if len(spec) > 2 else ""
        count = max(1, int(round(duration_ms / float(FRAME_MS))))
        for _ in range(count):
            frames.append(Frame(cursor, cursor + FRAME_MS, energy, text))
            cursor += FRAME_MS
    return frames


def test_normal_short_sentence_single_segment() -> None:
    """正常短句（1 s 语音 + 前后静音）只出 1 段，时间贴合有声区间。"""
    stats = {}
    segments = split_frames(
        frames_of([(900, -70.0), (990, -20.0), (450, -70.0)]),
        node_id="cell-07-bed-01",
        base_ts_ms=1700000000000,
        stats=stats,
    )
    assert len(segments) == 1
    segment = segments[0]
    assert (segment.start_ms, segment.end_ms) == (900, 1890)
    assert segment.duration_ms == 990
    assert segment.reason == "end"
    assert stats["segments"] == 1 and stats["dropped_short"] == 0
    assert segment.segment_id.startswith("cell-07-bed-01_1700000000000_00_")


def test_three_segments_split_at_0_8s_pause() -> None:
    """0.8 s 以上停顿切段：1 s 语音 / 0.9 s 静音 x2 -> 3 段。"""
    stats = {}
    segments = split_frames(
        frames_of(
            [
                (900, -20.0),
                (900, -70.0),
                (900, -20.0),
                (900, -70.0),
                (900, -20.0),
            ]
        ),
        node_id="node-3seg",
        stats=stats,
    )
    assert [segment.duration_ms for segment in segments] == [900, 900, 900]
    assert [segment.start_ms for segment in segments] == [0, 1800, 3600]
    assert [segment.end_ms for segment in segments] == [900, 2700, 4500]
    assert [segment.reason for segment in segments] == ["silence", "silence", "end"]
    assert stats["silence_cuts"] == 2
    assert stats["segments"] == 3


def test_short_gap_below_min_silence_merges() -> None:
    """0.6 s 停顿（<0.8 s）不切段：同一句内保留短停顿。"""
    segments = split_frames(frames_of([(900, -20.0), (600, -70.0), (900, -20.0)]))
    assert len(segments) == 1, "不足 min_silence_s 的停顿不能切段"
    assert (segments[0].start_ms, segments[0].end_ms) == (0, 2400)
    assert segments[0].duration_ms == 2400, "内部短停顿仍保留在段音频里"


def test_no_merge_across_long_silence() -> None:
    """>=0.8 s 长静音两侧语音不合并成一段。"""
    segments = split_frames(frames_of([(900, -20.0), (900, -70.0), (900, -20.0)]))
    assert len(segments) == 2
    assert segments[0].end_ms == 900
    assert segments[1].start_ms == 1800
    assert segments[1].start_ms - segments[0].end_ms == 900


def test_long_monologue_split_by_max_duration() -> None:
    """30 s 连续独白按 12 s 强切：3 段，每段 <=12 s。"""
    stats = {}
    frames = [Frame(i * FRAME_MS, (i + 1) * FRAME_MS, -20.0) for i in range(1000)]
    segments = split_frames(frames, node_id="node-long", stats=stats)
    assert [segment.duration_ms for segment in segments] == [12000, 12000, 6000]
    assert all(segment.duration_ms <= 12000 for segment in segments)
    assert stats["max_duration_cuts"] == 2


def test_short_fragments_dropped_and_merged() -> None:
    """<0.3 s 孤立碎片丢弃；与相邻语音间隔 <0.8 s 的碎片并入相邻段。"""
    dropped = split_frames(
        frames_of([(900, -70.0), (210, -20.0), (900, -70.0), (1200, -20.0)])
    )
    assert len(dropped) == 1, "210 ms 孤立碎片应被丢弃，只剩 1.2 s 语音段"
    assert dropped[0].start_ms == 2010

    merged = split_frames(
        frames_of([(1200, -20.0), (600, -70.0), (210, -20.0)])
    )
    assert len(merged) == 1, "碎片与主语音间只有 0.6 s 停顿，应并成一段"
    assert merged[0].duration_ms == 1200 + 600 + 210


def test_segment_ids_unique_and_prefixed() -> None:
    """segment_id 稳定唯一：同输入重跑 id 完全一致；同批唯一；不同 case 不撞 id。"""
    frames = []
    cursor = 0
    for _ in range(200):
        for _ in range(30):
            frames.append(Frame(cursor, cursor + FRAME_MS, -20.0))
            cursor += FRAME_MS
        for _ in range(30):
            frames.append(Frame(cursor, cursor + FRAME_MS, -70.0))
            cursor += FRAME_MS
    first = split_frames(frames, node_id="node-id", base_ts_ms=42)
    second = split_frames(frames, node_id="node-id", base_ts_ms=42)
    assert len(first) == 200 == len(second)
    first_ids = [segment.segment_id for segment in first]
    second_ids = [segment.segment_id for segment in second]
    assert len(set(first_ids)) == len(first_ids)
    assert all(item.startswith("node-id_42_") for item in first_ids)
    assert first_ids == second_ids, "同一输入 + 同一参数重跑必须得到同一批 segment_id"
    other = split_frames(frames, node_id="node-other", base_ts_ms=42)
    other_ids = [segment.segment_id for segment in other]
    assert set(first_ids).isdisjoint(set(other_ids)), "不同 node/base 的 segment_id 不能相撞"


def test_text_split_by_punctuation_and_max_chars() -> None:
    """250 字中文按标点切：每段 <=80 字、串起来与原文一致、切点尽量落在标点后。"""
    text = "天气很好。" * 50
    segments = split_text(text, node_id="node-text", base_ts_ms=7)
    assert [len(segment.text) for segment in segments] == [80, 80, 80, 10]
    assert all(len(segment.text) <= 80 for segment in segments)
    assert all(segment.text.endswith("。") for segment in segments)
    assert "".join(segment.text for segment in segments) == text
    assert all(segment.segment_id.startswith("node-text_7_") for segment in segments)


def test_fixed_mode_cuts_by_exact_char_count() -> None:
    """mode=fixed 时严格按 max_chars 字数切。"""
    cfg = SegmentationConfig(mode="fixed", max_chars=80)
    text = "甲" * 200
    segments = split_text(text, cfg)
    assert [len(segment.text) for segment in segments] == [80, 80, 40]
    assert "".join(segment.text for segment in segments) == text
    assert all(segment.reason == "fixed" for segment in segments)


def test_english_text_not_cut_inside_word() -> None:
    """英文文本超长时回退到词边界，不把单词切两半。"""
    text = "hello world " * 30
    segments = split_text(text, SegmentationConfig(max_chars=80))
    assert "".join(segment.text for segment in segments) == text
    for segment in segments:
        cleaned = segment.text.strip()
        assert cleaned, "不能出现纯空白段"
        assert all(word in ("hello", "world") for word in cleaned.split(" ")), cleaned


def test_frame_text_over_80_chars_resplit() -> None:
    """帧带 ASR 文本时，单段文本超 80 字要按标点/字数再切，时间按比例映射。"""
    chars = "字" * 300
    frames = [
        Frame(i * FRAME_MS, (i + 1) * FRAME_MS, -20.0, chars[i] if i < len(chars) else "")
        for i in range(300)
    ]
    segments = split_frames(frames, node_id="node-asr")
    assert len(segments) >= 4
    assert all(len(segment.text) <= 80 for segment in segments)
    assert "".join(segment.text for segment in segments) == chars
    assert segments[-1].end_ms == 300 * FRAME_MS


def test_rejects_invalid_config_and_frames() -> None:
    """非法断句参数在入口处抛 ValueError（启动期就能发现）。"""
    for kwargs in (
        {"min_silence_s": 0.0},
        {"max_segment_s": 0.1},
        {"max_chars": 0},
        {"max_chars": True},
        {"mode": "bad"},
        {"frame_ms": 5},
        {"silence_db": 0.0},
        {"enabled": "yes"},
    ):
        cfg = SegmentationConfig(**kwargs) if kwargs.get("enabled") != "yes" else SegmentationConfig()
        if kwargs.get("enabled") == "yes":
            cfg.enabled = "yes"
        with pytest.raises(ValueError):
            validate_config(cfg)
    with pytest.raises(TypeError):
        split_frames([object()])


def test_edge_config_segmentation_defaults_yaml_and_validation(tmp_path) -> None:
    """EdgeConfig 默认值符合合同；edge.yaml 新键可读取；非法值在 _validate 拒绝。"""
    default = EdgeConfig()
    assert default.segmentation.enabled is True
    assert default.segmentation.min_speech_s == 0.3
    assert default.segmentation.min_silence_s == 0.8
    assert default.segmentation.max_segment_s == 12.0
    assert default.segmentation.max_chars == 80
    assert default.segmentation.mode == "punctuation"
    dumped = default.to_dict()["segmentation"]
    assert dumped["enabled"] is True and dumped["frame_ms"] == 30

    path = tmp_path / "edge.yaml"
    path.write_text(
        "center_url: http://127.0.0.1:8080\n"
        "node_id: cell-yaml\n"
        "box_id: BOXYAML\n"
        "audio:\n  source: none\n"
        "cache:\n  dir: %s\n"
        "crypto:\n  key_env: WSCF_CACHE_KEY\n"
        "segmentation:\n"
        "  enabled: false\n"
        "  min_silence_s: 1.2\n"
        "  max_segment_s: 10\n"
        "  max_chars: 60\n"
        "  mode: fixed\n" % (tmp_path / "cache"),
        encoding="utf-8",
    )
    loaded = load_config(str(path))
    assert loaded.segmentation.enabled is False
    assert loaded.segmentation.min_silence_s == 1.2
    assert loaded.segmentation.max_segment_s == 10.0
    assert loaded.segmentation.max_chars == 60
    assert loaded.segmentation.mode == "fixed"

    rejected = 0
    for field, value in (
        ("min_silence_s", 0.0),
        ("max_segment_s", 0.1),
        ("max_chars", 0),
        ("mode", "bad"),
        ("frame_ms", 5),
        ("silence_db", 0.0),
        ("enabled", "yes"),
    ):
        broken = EdgeConfig()
        setattr(broken.segmentation, field, value)
        try:
            _validate(broken)
        except ValueError:
            rejected += 1
    assert rejected == 7, "非法 segmentation 配置应全部拒绝，实际 %d/7" % rejected


class _RecordingBus:
    """桩音频总线：记录每次 dispatch 的 samples/meta/targets，并按 target 返回成功。"""

    def __init__(self) -> None:
        self.calls = []

    def dispatch(self, *, samples, node_id, ts_ms, meta=None, clip_ref="", duration_ms=0,
                 energy_db=-120.0, targets=None):
        """记录一次分发并返回成功结果（grading 只在目标包含 grading 时成功）。"""
        selected = tuple(targets) if targets is not None else ("kws", "aed", "grading")
        self.calls.append(
            {
                "samples": np.asarray(samples).copy(),
                "node_id": str(node_id),
                "ts_ms": int(ts_ms),
                "meta": dict(meta or {}),
                "clip_ref": str(clip_ref),
                "duration_ms": int(duration_ms),
                "energy_db": float(energy_db),
                "targets": tuple(targets) if targets is not None else None,
            }
        )
        return DispatchResult(
            kws_hits=[{"word": "救命", "conf": 0.9, "offset_ms": 100}] if "kws" in selected else [],
            aed_hits=[],
            kws_ok="kws" in selected,
            aed_ok="aed" in selected,
            grading_ok="grading" in selected,
            speech_prob=0.6 if "aed" in selected else 0.0,
            targets=selected,
        )


def _make_app(bus, *, enabled: bool = True) -> SplitIngestApp:
    """构造不启动线程的 SplitIngestApp（桩 bus / 无缓存）。"""
    cfg = EdgeConfig()
    cfg.segmentation = SegmentationConfig(enabled=enabled)
    service = SplitEdgeService(cfg)
    return SplitIngestApp(cfg, service, bus, SplitConfig())


def _multi_segment_audio() -> np.ndarray:
    """1 s 语音 + 1 s 静音 + 1 s 语音 + 1 s 静音 + 0.8 s 语音 + 0.5 s 尾静音。"""
    return np.concatenate(
        [tone(1.0), silence(1.0), tone(1.0), silence(1.0), tone(0.8), silence(0.5)]
    ).astype(np.float32)


def test_split_ingest_dispatches_each_segment_with_meta() -> None:
    """一条音频多段：整句只发 kws/aed 一次，逐段只发 grading 且 meta 带段信息。"""
    bus = _RecordingBus()
    app = _make_app(bus, enabled=True)
    samples = _multi_segment_audio()
    parent_duration = int(round(samples.size * 1000.0 / SR))
    start_abs = 1700000000000
    app._handle_inner(
        node_id="node-seg",
        samples=samples,
        ts_ms=start_abs + parent_duration,
        energy_db=-20.0,
        meta={"case": "multi"},
        extended=False,
        source_label="node:node-seg:utterance",
        start_ms=start_abs,
    )
    assert len(bus.calls) == 4, "1 次整句(kws/aed) + 3 次分段(grading)"
    parent_call = bus.calls[0]
    assert parent_call["targets"] == ("kws", "aed")
    assert "segment_id" not in parent_call["meta"]
    assert parent_call["meta"]["segment_count"] == 3
    assert parent_call["meta"]["parent_duration_ms"] == parent_duration
    assert parent_call["meta"]["segmented"] is True

    grading_calls = bus.calls[1:]
    assert all(call["targets"] == ("grading",) for call in grading_calls)
    ids = [call["meta"]["segment_id"] for call in grading_calls]
    assert len(set(ids)) == 3
    assert [call["meta"]["segment_index"] for call in grading_calls] == [0, 1, 2]
    assert [call["meta"]["segment_count"] for call in grading_calls] == [3, 3, 3]
    assert [call["meta"]["parent_duration_ms"] for call in grading_calls] == [
        parent_duration,
        parent_duration,
        parent_duration,
    ]
    # 断句帧长 30 ms：段边界按帧对齐，允许 ±1 帧（30 ms + 半帧取整）误差
    relative_starts = [call["meta"]["segment_start_ms"] for call in grading_calls]
    durations = [call["duration_ms"] for call in grading_calls]
    for actual, expected in zip(relative_starts, [0, 2000, 4000]):
        assert abs(actual - expected) <= 45, (relative_starts, durations)
    for actual, expected in zip(durations, [1000, 1000, 810]):
        assert abs(actual - expected) <= 60, (relative_starts, durations)
    for call, offset in zip(grading_calls, relative_starts):
        assert call["meta"]["start_ms"] == start_abs + offset
    assert all(call["meta"]["energy_db"] > -40.0 for call in grading_calls)
    # 每段音频与整句按 meta 段边界切片逐样本一致
    for call in grading_calls:
        begin = int(round(call["meta"]["segment_start_ms"] * SR / 1000.0))
        finish = int(round(call["meta"]["segment_end_ms"] * SR / 1000.0))
        assert np.array_equal(call["samples"], samples[begin:finish])
    counters = app.service.counters
    assert counters["segments"] == 3, "segments 应按真实段数累加"
    assert counters["audio_segments"] == 3
    assert counters["reported"] == 3
    assert app._last_segmentation["count"] == 3
    assert len(app._last_segmentation["segments"]) == 3


def test_split_ingest_single_segment_keeps_whole_audio() -> None:
    """短句只切出 1 段时保持旧行为：整句逐字节分发一次，只补段 meta。"""
    bus = _RecordingBus()
    app = _make_app(bus, enabled=True)
    samples = np.concatenate([tone(1.0), silence(0.5)]).astype(np.float32)
    duration_ms = int(round(samples.size * 1000.0 / SR))
    app._handle_inner(
        node_id="node-single",
        samples=samples,
        ts_ms=1700000000000 + duration_ms,
        energy_db=-20.0,
        meta={},
        extended=False,
        source_label="node:node-single:utterance",
        start_ms=1700000000000,
    )
    assert len(bus.calls) == 1
    call = bus.calls[0]
    assert call["targets"] is None, "单段走旧的「全部分发」行为"
    assert np.array_equal(call["samples"], samples)
    assert call["meta"]["segment_count"] == 1
    assert call["meta"]["segment_start_ms"] == 0
    assert call["meta"]["segment_end_ms"] == duration_ms
    assert call["meta"]["duration_ms"] == duration_ms
    assert call["meta"]["parent_duration_ms"] == duration_ms
    assert call["meta"]["segment_id"].startswith("node-single_")
    assert app.service.counters["segments"] == 1


def test_split_ingest_disabled_keeps_legacy_behavior() -> None:
    """segmentation.enabled=false：多段音频也按整句单段分发（旧行为，回退用）。"""
    bus = _RecordingBus()
    app = _make_app(bus, enabled=False)
    samples = _multi_segment_audio()
    app._handle_inner(
        node_id="node-off",
        samples=samples,
        ts_ms=1700000000000 + int(round(samples.size * 1000.0 / SR)),
        energy_db=-20.0,
        meta={},
        extended=False,
        source_label="node:node-off:utterance",
        start_ms=1700000000000,
    )
    assert len(bus.calls) == 1
    assert bus.calls[0]["targets"] is None
    assert "segment_id" not in bus.calls[0]["meta"]
    assert np.array_equal(bus.calls[0]["samples"], samples)
    assert app.service.counters["segments"] == 1


def test_split_ingest_silence_falls_back_single_dispatch() -> None:
    """整句没有有声帧时退化为整句单段（不因断句丢失音频）。"""
    bus = _RecordingBus()
    app = _make_app(bus, enabled=True)
    samples = silence(1.0)
    app._handle_inner(
        node_id="node-silent",
        samples=samples,
        ts_ms=1700000001000,
        energy_db=-120.0,
        meta={},
        extended=False,
        source_label="node:node-silent:utterance",
        start_ms=1700000000000,
    )
    assert len(bus.calls) == 1
    call = bus.calls[0]
    assert call["meta"]["segmentation_fallback"] == "no_speech_frames"
    assert np.array_equal(call["samples"], samples)


def test_audio_bus_targets_filter_keeps_default_behavior() -> None:
    """AudioBus targets 过滤：默认仍三目标全发；显式过滤只提交列出的目标。"""
    bus = AudioBus(
        kws=ServiceEndpoint("kws", "http://127.0.0.1:1", True, 0.2),
        aed=ServiceEndpoint("aed", "http://127.0.0.1:2", True, 0.2),
        grading=ServiceEndpoint("grading", "http://127.0.0.1:3", True, 0.2),
        box_id="BOX01",
    )
    called = []

    def fake_call(name, payload, timeout_s):
        """替代真实 HTTP 调用：只记录目标名并返回空成功响应。"""
        del payload, timeout_s
        called.append(name)
        return True, {}, ""

    bus._call_target = fake_call  # type: ignore[assignment]
    try:
        default = bus.dispatch(samples=tone(0.2), node_id="n", ts_ms=1)
        assert sorted(called) == ["aed", "grading", "kws"], "默认必须三目标全发"
        assert default.targets == ("kws", "aed", "grading")
        called.clear()
        only_grading = bus.dispatch(samples=tone(0.2), node_id="n", ts_ms=2, targets=("grading",))
        assert called == ["grading"], "显式 targets 只提交列出的目标"
        assert only_grading.targets == ("grading",)
        assert only_grading.grading_ok is True
        assert only_grading.kws_ok is False and only_grading.aed_ok is False
        assert only_grading.errors == {} and only_grading.skipped == []
        with pytest.raises(ValueError):
            bus.dispatch(samples=tone(0.2), node_id="n", ts_ms=3, targets=("bad",))
        with pytest.raises(ValueError):
            bus.dispatch(samples=tone(0.2), node_id="n", ts_ms=4, targets=())
    finally:
        bus.close()


def test_split_samples_and_energy_helper() -> None:
    """split_samples 便捷入口与 samples_energy_db 的能量口径可用。"""
    samples = _multi_segment_audio()
    stats = {}
    segments = split_samples(samples, node_id="node-helper", stats=stats)
    assert len(segments) == 3
    assert stats["segments"] == 3
    assert -40.0 < samples_energy_db(tone(0.3)) < 0.0
    assert samples_energy_db(silence(0.3)) == -120.0
    assert isinstance(make_segment_id("n", 1, 0), str)
    assert Segment(segment_id="seg-x", start_ms=0, end_ms=10).to_dict()["duration_ms"] == 10


def _boundary_audio(pause_s: float) -> np.ndarray:
    """0.3 s 静音 + 0.5 s 语音 + pause + 0.6 s 语音 + pause + 0.5 s 语音 + 0.3 s 静音。"""
    return np.concatenate(
        [
            silence(0.3),
            tone(0.5),
            silence(pause_s),
            tone(0.6),
            silence(pause_s),
            tone(0.5),
            silence(0.3),
        ]
    ).astype(np.float32)


@pytest.mark.parametrize(
    "pause_s, expected_count",
    [
        (0.60, 1),
        (0.75, 1),
        (0.78, 1),
        (0.80, 3),
        (0.82, 3),
        (0.90, 3),
    ],
)
def test_min_silence_audio_boundary_table(pause_s: float, expected_count: int) -> None:
    """无失败 GAP-01 回归：真实音频路径下 0.80 s 停顿必切，<0.80 s 停顿合并。"""
    segments = split_samples(_boundary_audio(pause_s), node_id="node-boundary")
    assert len(segments) == expected_count, (
        "pause=%.2fs 期望 %d 段，实际 %d 段" % (pause_s, expected_count, len(segments))
    )
    ids = [segment.segment_id for segment in segments]
    assert len(set(ids)) == len(ids)
    assert all(isinstance(item, str) and item.startswith("node-boundary_") for item in ids)


def test_lead_verify_synthetic_3_utts_0_8s() -> None:
    """Lead 独立复核用例：3 段语音各隔 0.80 s 停顿 -> 3 段（修复前为 1 段）。"""
    samples = np.concatenate(
        [
            tone(0.5, amp=0.35, freq=440.0),
            silence(0.8),
            tone(0.6, amp=0.35, freq=520.0),
            silence(0.8),
            tone(0.5, amp=0.35, freq=660.0),
        ]
    ).astype(np.float32)
    segments = split_samples(
        samples, node_id="cell-07-bed-01", base_ts_ms=1797521000000
    )
    assert len(segments) == 3
    assert [segment.duration_ms for segment in segments] == [510, 630, 500]
    assert [segment.reason for segment in segments] == ["silence", "silence", "end"]
    ids = [segment.segment_id for segment in segments]
    assert len(set(ids)) == 3
    assert all(item.startswith("cell-07-bed-01_1797521000000_") for item in ids)


def test_segment_id_stable_across_runs_for_audio() -> None:
    """同一音频 + 同一 node/base_ts 重跑两次，segment_id 必须完全一致（GAP-02）。"""
    samples = _multi_segment_audio()
    first = split_samples(samples, node_id="node-stable", base_ts_ms=1797521000000)
    second = split_samples(samples, node_id="node-stable", base_ts_ms=1797521000000)
    first_ids = [segment.segment_id for segment in first]
    second_ids = [segment.segment_id for segment in second]
    assert len(first_ids) == len(second_ids) == 3
    assert first_ids == second_ids
    assert len(set(first_ids)) == 3


def test_short_fragment_audio_regression() -> None:
    """<0.3 s 碎片：被 >=1.2 s 长静音隔开时丢弃；近邻（0.6 s）时并入相邻段。"""
    isolated = np.concatenate(
        [tone(0.15), silence(1.2), tone(2.0), silence(0.8), tone(0.15)]
    ).astype(np.float32)
    dropped = split_samples(isolated, node_id="node-fragment")
    assert len(dropped) == 1, "两端 0.15 s 碎片应被丢弃，只保留 2 s 主语音段"
    assert dropped[0].duration_ms >= 1900
    assert dropped[0].duration_ms < 3000

    merged = np.concatenate([tone(1.0), silence(0.6), tone(0.15)]).astype(np.float32)
    merged_segments = split_samples(merged, node_id="node-fragment")
    assert len(merged_segments) == 1, "0.6 s 停顿 <0.8 s，碎片应并入主语音段"
    assert merged_segments[0].duration_ms >= 1700
