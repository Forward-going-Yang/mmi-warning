"""自测：边缘连续语音合并（4 s 分片 -> 整句）+ 阈值/高通配置。

运行（开发机需 numpy/PyYAML，无需 KWS/AED 模型；边缘机可直接用 python3）：
    python -m edge.test_utterance_merge
或：
    python edge/test_utterance_merge.py

覆盖：
1. 2 s 静音 + 2 s 语音 + 1 s 静音 + 2 s 语音 + 6 s 静音，按 4 s 片喂入：
   静音间隔 < 1.5 s（断句阈值），应只收尾 1 个合并整句，且时长覆盖两段语音；
2. 静音间隔 6 s > 1.5 s：应按静音切成两段；
3. 连续 8 s 语音 + max_s=5：封顶为 1 个 truncated 片段（安全上限生效）；
4. < min_s 的碎片丢弃；断流 flush 能把进行中的半句交出去；
5. 轻量高通（80 Hz）对 50 Hz 抑制、对 400 Hz 基本无损；
6. 配置默认值/校验：utterance_merge 默认开、安静 1.5 s、最长 30 s、Speech 0.45、
   静音下限 -35 dBFS、Trigger.open_db=12；非法配置启动期报错；
7. IngestApp 端到端（假 EdgeService，不加载模型）：
   - 合并模式：4 次 4 s 上传只调用 1 次 handle_segment，整句时长正确；
   - 回退模式 utterance_merge=false：每片都走旧逻辑（2 片 -> 2 次调用）；
   - 服务退出 stop() 会 flush 进行中的半句，不丢最后一句；
8. 绝对静音：底噪 -60 dB 下持续 -45 dB 低位噪声，片段按 silence_abs_db=-40 自然收尾，
   不会被默认 max_clip_s=15 封顶；关闭绝对静音时同一音频确被 15 s 截断（对照）。
"""
from __future__ import annotations

import base64
import json
import logging
import os
import sys
import tempfile
import threading
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import numpy as np  # noqa: E402

from edge.config import EdgeConfig, _validate, load_config  # noqa: E402
from edge.ingest_server import IngestApp, _IngestHTTPServer, classify_action  # noqa: E402
from edge.trigger import EnergyTrigger  # noqa: E402
from edge.utterance import HighPassFilter, UtteranceBuffer, UtteranceParams  # noqa: E402

SR = 16000
logging.getLogger("edge.utterance").setLevel(logging.WARNING)
logging.getLogger("edge.ingest_server").setLevel(logging.WARNING)


# ---------- 合成音频 ----------

def silence(seconds: float, rms: float = 0.0005, seed: int = 1) -> np.ndarray:
    """低电平白噪声静音段（约 -66 dBFS），用于估计噪声地板。"""
    count = max(1, int(round(SR * seconds)))
    rng = np.random.default_rng(seed)
    return (rng.standard_normal(count) * rms).astype(np.float32)


def speech(seconds: float, seed: int = 2) -> np.ndarray:
    """合成“人声”：180/360 Hz 谐波 + 3 Hz 音节包络 + 少量噪声，RMS 约 -25 dBFS。"""
    count = max(1, int(round(SR * seconds)))
    t = np.arange(count, dtype=np.float64) / SR
    envelope = 0.6 + 0.4 * np.sin(2.0 * np.pi * 3.0 * t)
    rng = np.random.default_rng(seed)
    signal = (
        0.08 * np.sin(2.0 * np.pi * 180.0 * t)
        + 0.04 * np.sin(2.0 * np.pi * 360.0 * t)
        + 0.01 * rng.standard_normal(count)
    ) * envelope
    return signal.astype(np.float32)


def feed_chunks(
    buffer: UtteranceBuffer, audio: np.ndarray, chunk_s: float = 4.0
) -> list:
    """把整段音频按 chunk_s 切片喂给缓冲区，返回所有收尾 Segment。"""
    chunk = int(round(SR * chunk_s))
    finished = []
    base_ts = 1732514046000
    for start in range(0, audio.size, chunk):
        piece = audio[start : start + chunk]
        ts = base_ts + int(round((start + piece.size) * 1000.0 / SR))
        finished.extend(buffer.feed(piece, ts))
    return finished


def feed_trigger(trigger: EnergyTrigger, audio: np.ndarray) -> list:
    """把整段音频按触发器帧长喂入，返回所有收尾 Segment（含 flush 尾部）。"""
    frame = trigger.frame_samples
    base_ts = 1732514046000
    finished = []
    for start in range(0, audio.size, frame):
        block = audio[start : start + frame]
        if block.size < frame:
            block = np.concatenate([block, np.zeros(frame - block.size, dtype=np.float32)])
        finished.extend(trigger.feed(block, base_ts + int(round(start * 1000.0 / SR))))
    tail = trigger.flush()
    if tail is not None:
        finished.append(tail)
    return finished


def default_params(**overrides: object) -> UtteranceParams:
    """默认合并参数（与 edge.config 默认值一致），可按测试覆盖。"""
    params = UtteranceParams()
    for key, value in overrides.items():
        setattr(params, key, value)
    return params


# ---------- 缓冲区单测 ----------

def test_short_gap_merges_one_utterance() -> str:
    """1 s 静音间隔 < 1.5 s 断句阈值：两段语音合并成一个整句、只上报一次。"""
    audio = np.concatenate(
        [silence(2.0, seed=11), speech(2.0, seed=12), silence(1.0, seed=13),
         speech(2.0, seed=14), silence(6.0, seed=15)]
    )
    buffer = UtteranceBuffer("cell-test", default_params())
    finished = feed_chunks(buffer, audio)
    assert len(finished) == 1, "1 s 静音间隔应合并为 1 个整句，实际 %d 个" % len(finished)
    segment = finished[0]
    duration_s = segment.duration_ms / 1000.0
    assert 5.8 <= duration_s <= 7.0, "合并整句应覆盖两段语音，实际 %.2fs" % duration_s
    assert segment.samples.size == int(round(segment.duration_ms * SR / 1000.0))
    # 两段语音（合并音频内约 0.8~2.8 s、3.8~5.8 s）都应保留
    for offset_s, label in ((1.0, "第一段语音"), (4.5, "第二段语音")):
        start = int(offset_s * SR)
        window = segment.samples[start : start + int(0.6 * SR)]
        rms = float(np.sqrt(np.mean(np.square(window.astype(np.float64)))))
        assert rms > 0.01, "合并音频丢失%s（RMS %.4f）" % (label, rms)
    assert segment.extended is True, "合并整句应标记 extended=True"
    assert buffer.stats["utterances"] == 1
    return "1 个整句 %.2fs，两段语音均保留，extended=True" % duration_s


def test_long_gap_splits_two_utterances() -> str:
    """静音间隔 6 s > 5 s 断句阈值：按静音切成两个整句。"""
    audio = np.concatenate(
        [silence(1.0, seed=21), speech(1.0, seed=22), silence(6.0, seed=23),
         speech(1.0, seed=24), silence(6.0, seed=25)]
    )
    buffer = UtteranceBuffer("cell-test", default_params())
    finished = feed_chunks(buffer, audio, chunk_s=3.0)
    assert len(finished) == 2, "6 s 静音间隔应切成 2 个整句，实际 %d 个" % len(finished)
    durations = [segment.duration_ms / 1000.0 for segment in finished]
    for duration in durations:
        assert 1.8 <= duration <= 3.0, "单句时长异常：%.2fs（期望约 2.2 s）" % duration
    return "2 个整句 %s" % (" / ".join("%.2fs" % item for item in durations))


def test_max_length_caps_segment() -> str:
    """连续语音超过 max_s：按安全上限截断，且只产生 1 个片段。"""
    audio = np.concatenate([speech(8.0, seed=31), silence(6.0, seed=32)])
    buffer = UtteranceBuffer("cell-test", default_params(max_s=5.0))
    finished = feed_chunks(buffer, audio)
    assert len(finished) == 1, "封顶后应只产生 1 个片段，实际 %d 个" % len(finished)
    segment = finished[0]
    duration_s = segment.duration_ms / 1000.0
    assert segment.truncated is True, "封顶片段应标记 truncated=True"
    assert 4.8 <= duration_s <= 5.2, "封顶片段应约 5.0 s，实际 %.2fs" % duration_s
    return "1 个 truncated 片段 %.2fs（max_s=5）" % duration_s


def test_short_fragment_dropped() -> str:
    """短于 min_s 的碎片不产生整句（远处/极短脉冲不触发上报）。"""
    # 尾部必须留够 >5 s 静音，触发才会按“连续安静”收尾（否则要等 flush）
    audio = np.concatenate(
        [silence(1.0, seed=41), speech(0.2, seed=42), silence(6.0, seed=43)]
    )
    params = default_params(pre_roll_s=0.5, tail_s=0.5, min_s=2.0)
    buffer = UtteranceBuffer("cell-test", params)
    finished = feed_chunks(buffer, audio, chunk_s=2.0)
    assert finished == [], "短于 min_s 的碎片不应上报，实际 %d 个" % len(finished)
    assert buffer.stats["short"] == 1, "应记录 1 次短碎片丢弃，实际 %d" % buffer.stats["short"]
    return "0 个整句，short=%d（min_s=2.0）" % buffer.stats["short"]


def test_low_energy_source_not_triggered() -> str:
    """绝对起始门限：远处/低能量音源不开启新句；关闭该门限时同一音频会触发。"""
    quiet_voice = (_tone_amp(2.0, 440.0, 0.004))
    audio = np.concatenate([silence(2.0, seed=91), quiet_voice, silence(6.0, seed=92)])
    gated = UtteranceBuffer("cell-test", default_params(start_min_db=-35.0))
    assert feed_chunks(gated, audio) == [], "低能量音源（约 -48 dBFS）不应开启新句"
    ungated = UtteranceBuffer("cell-test", default_params(start_min_db=None))
    segments = feed_chunks(ungated, audio)
    assert len(segments) == 1, "关闭绝对门限后同一音频应触发 1 句，实际 %d 句" % len(segments)
    return "低能量音源 0 触发（start_min_db=-35）；关闭后触发 1 句"


def _tone_amp(seconds: float, freq: float, amplitude: float) -> np.ndarray:
    """合成固定频率正弦（测试用，避免依赖 edge.main 的 _tone）。"""
    t = np.arange(int(round(SR * seconds)), dtype=np.float64) / SR
    return (amplitude * np.sin(2.0 * np.pi * freq * t)).astype(np.float32)


def test_absolute_silence_ends_low_noise_clip() -> str:
    """绝对静音：底噪 -60 dB 下持续 -45 dB 低位噪声不再把片段拖到 max_clip_s 封顶。

    场景：3 s 底噪（约 -66 dBFS）+ 20 s 低位噪声（约 -45 dBFS）+ 2 s 语音 + 8 s 底噪。
    修复前：-45 dBFS 一直高于“噪声地板 + close_db(6)”，片段永远等不到释放，只能被
    默认 15 s 封顶截断；修复后：-45 dBFS < silence_abs_db(-40)，计入连续安静帧，
    约 4 s（预录 2 s + 触发后 2 s）自然收尾。
    """
    low_noise = silence(20.0, rms=10.0 ** (-45.0 / 20.0), seed=101)
    audio = np.concatenate(
        [silence(3.0, seed=99), low_noise, speech(2.0, seed=102), silence(8.0, seed=103)]
    )
    segments = feed_trigger(EnergyTrigger(), audio)  # 默认 max_clip_s=15、silence_abs_db=-40
    assert segments, "低位持续噪声 + 语音应触发至少 1 个片段"
    first = segments[0]
    assert first.truncated is False, "绝对静音应让片段自然收尾，实际被 max_clip_s 封顶"
    assert first.duration_ms < 10000, "自然收尾片段应约 4 s，实际 %d ms" % first.duration_ms

    # 对照：关闭绝对静音（-120 dB 等效关闭）时，同一音频按默认 15 s 封顶截断
    capped = feed_trigger(EnergyTrigger(silence_abs_db=-120.0), audio)
    assert len(capped) == 1, "关闭绝对静音时应只产生 1 个封顶片段，实际 %d 个" % len(capped)
    assert capped[0].truncated is True, "关闭绝对静音后片段应被 max_clip_s 截断"
    assert abs(capped[0].duration_ms - 15000) <= 30, (
        "默认封顶片段应约 15000 ms，实际 %d ms" % capped[0].duration_ms
    )
    return "绝对静音收尾 %.2fs（truncated=False）；关闭后封顶 %.2fs（对照）" % (
        first.duration_ms / 1000.0,
        capped[0].duration_ms / 1000.0,
    )


def test_idle_flush_emits_active_utterance() -> str:
    """节点断流：flush_if_idle 在超时后把进行中的半句交出去，未超时不动作。"""
    audio = np.concatenate([speech(2.0, seed=51), silence(1.0, seed=52)])
    buffer = UtteranceBuffer("cell-test", default_params())
    assert buffer.feed(audio, 1732514046000) == []
    assert buffer.active is True, "2 s 语音 + 1 s 静音后应仍在进行中"
    assert buffer.flush_if_idle(10.0) == [], "未超过断流阈值不应 flush"
    finished = buffer.flush_if_idle(0.0)
    assert len(finished) == 1, "断流 flush 应交出 1 个整句，实际 %d 个" % len(finished)
    duration_s = finished[0].duration_ms / 1000.0
    assert 1.8 <= duration_s <= 3.2, "断流整句时长异常：%.2fs" % duration_s
    assert buffer.active is False
    return "断流 flush 交出 %.2fs 整句；未超时不动" % duration_s


def test_highpass_filter() -> str:
    """80 Hz 二阶高通：抑制 50 Hz 低频，对 400 Hz 语音几乎无影响。"""
    seconds = 2.0
    t = np.arange(int(SR * seconds), dtype=np.float64) / SR
    low = (0.5 * np.sin(2.0 * np.pi * 50.0 * t)).astype(np.float32)
    mid = (0.5 * np.sin(2.0 * np.pi * 400.0 * t)).astype(np.float32)
    filtered_low = HighPassFilter(SR, 80.0).process(low)
    filtered_mid = HighPassFilter(SR, 80.0).process(mid)
    ratio_low = float(np.sqrt(np.mean(np.square(filtered_low))) / np.sqrt(np.mean(np.square(low))))
    ratio_mid = float(np.sqrt(np.mean(np.square(filtered_mid))) / np.sqrt(np.mean(np.square(mid))))
    assert ratio_low < 0.6, "50 Hz 应被明显压制，实际保留 %.2f（约 -%.1f dB）" % (
        ratio_low, -20.0 * np.log10(max(ratio_low, 1e-9)),
    )
    assert ratio_mid > 0.9, "400 Hz 应基本无损，实际保留 %.2f" % ratio_mid
    return "50Hz 保留 %.1f%%，400Hz 保留 %.1f%%" % (ratio_low * 100.0, ratio_mid * 100.0)


# ---------- 配置 ----------

def test_config_defaults_and_validation() -> str:
    """默认阈值符合本次口径；非法参数在启动期被拒绝。"""
    cfg = EdgeConfig()
    assert cfg.trigger.open_db == 12.0, "trigger.open_db 应为 12，实际 %s" % cfg.trigger.open_db
    assert cfg.trigger.close_db == 6.0, "trigger.close_db 应为 6，实际 %s" % cfg.trigger.close_db
    assert cfg.trigger.max_clip_s == 15.0, "trigger.max_clip_s 应为 15，实际 %s" % cfg.trigger.max_clip_s
    assert cfg.trigger.silence_abs_db == -40.0, (
        "trigger.silence_abs_db 应为 -40，实际 %s" % cfg.trigger.silence_abs_db
    )
    ic = cfg.ingest
    assert ic.utterance_merge is True
    assert ic.utterance_silence_s == 1.5
    assert ic.utterance_pre_roll_s == 0.8
    assert ic.utterance_max_s == 30.0
    assert ic.utterance_min_s == 1.0
    assert abs(ic.speech_prob_min - 0.45) < 1e-9
    assert abs(ic.silence_abs_db + 35.0) < 1e-9
    assert ic.highpass_enabled is True and ic.highpass_hz == 80.0
    # 三分类门控：0.40 被新阈值 0.45 挡掉，0.50 放行
    assert classify_action([], [], 0.40, True) == "drop"
    assert classify_action([], [], 0.50, True) == "segment"
    assert classify_action([], [], 0.40, True, speech_prob_min=0.35) == "segment"
    # 非法配置：安静阈值过短 / 最长上限过大 / 人声门限越界 / 高通频率越界
    cases = (
        ("utterance_silence_s", 0.1),
        ("utterance_max_s", 90.0),
        ("speech_prob_min", 1.5),
        ("highpass_hz", 9000.0),
        ("utterance_min_s", 40.0),
    )
    rejected = 0
    for name, value in cases:
        broken = EdgeConfig()
        setattr(broken.ingest, name, value)
        try:
            _validate(broken)
        except ValueError:
            rejected += 1
    # 绝对静音门限越界（trigger.silence_abs_db 需在 -120 ~ -6 dBFS）
    for value in (-121.0, -5.0):
        broken = EdgeConfig()
        broken.trigger.silence_abs_db = value
        try:
            _validate(broken)
        except ValueError:
            rejected += 1
    expected_rejected = len(cases) + 2
    assert rejected == expected_rejected, "非法配置应全部被拒绝，实际 %d/%d" % (
        rejected, expected_rejected,
    )

    # YAML 新键能被识别并生效（否则现场调参会静默回退默认值）
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "edge.yaml")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(
                "center_url: http://127.0.0.1:8080\n"
                "node_id: cell-yaml\n"
                "box_id: BOXYAML\n"
                "audio:\n  source: none\n"
                "cache:\n  dir: %s\n"
                "crypto:\n  key_env: WSCF_CACHE_KEY\n"
                "trigger:\n  open_db: 13.0\n  max_clip_s: 20.0\n  silence_abs_db: -42.0\n"
                "ingest:\n"
                "  utterance_merge: true\n"
                "  utterance_silence_s: 6.5\n"
                "  utterance_max_s: 25.0\n"
                "  speech_prob_min: 0.5\n"
                "  silence_abs_db: -38.0\n"
                "  highpass_hz: 100.0\n" % tmp
            )
        loaded = load_config(path)
        assert loaded.ingest.utterance_silence_s == 6.5
        assert loaded.ingest.utterance_max_s == 25.0
        assert loaded.ingest.speech_prob_min == 0.5
        assert loaded.ingest.silence_abs_db == -38.0
        assert loaded.ingest.highpass_hz == 100.0
        assert loaded.trigger.open_db == 13.0
        assert loaded.trigger.max_clip_s == 20.0
        assert loaded.trigger.silence_abs_db == -42.0
    return (
        "open_db=12、close_db=6、最长 15s、绝对静音 -40dBFS；ingest 安静 1.5s、最长 30s、"
        "Speech 0.45、静音 -35dBFS；%d 组非法配置均拒绝；YAML 新键生效" % rejected
    )


# ---------- IngestApp 端到端（假 EdgeService，不加载模型） ----------

class FakeCache:
    """最小缓存替身：门控丢弃时会调 delete_clip。"""

    def delete_clip(self, clip_ref: str) -> None:
        return None


class FakeKws:
    """KWS 替身：本测试只关心“是否逐片调用”，固定返回无命中。"""

    def process(self, samples: np.ndarray, start_ms: object = None) -> list:
        return []


class FakeAed:
    """AED 替身：固定给出高 Speech 概率，走 segment 上报分支。"""

    def __init__(self) -> None:
        self.last_speech_prob = 0.9
        self.max_audio_s = 4.0

    def process(self, samples: np.ndarray, start_ms: object = None) -> list:
        self.last_speech_prob = 0.9
        return []


class FakeReporter:
    """上报器替身：记录事件并返回成功。"""

    failed = 0
    permanent_failures = 0
    outbox_enabled = False

    def __init__(self) -> None:
        self.events: list = []

    def send(self, event: dict) -> bool:
        self.events.append(dict(event))
        return True


class FakeService:
    """假 EdgeService：记录 handle_segment 调用，复现“识别 + 上报”计数。"""

    def __init__(self, cfg: EdgeConfig) -> None:
        self.cfg = cfg
        self.counters = {"segments": 0, "events": 0, "reported": 0}
        self.kws = FakeKws()
        self.aed = FakeAed()
        self.reporter = FakeReporter()
        self.cache = FakeCache()
        self.processed: list = []

    def handle_segment(self, segment, source_label: str = "mic", report: bool = True) -> None:
        """按 EdgeService 的关键行为记录一次片段处理（不碰模型/磁盘）。"""
        self.counters["segments"] += 1
        self.kws.process(segment.samples)
        self.aed.process(segment.samples)
        self.counters["events"] += 1
        self.processed.append((source_label, segment))
        event = {
            "event_id": "evt-test",
            "node_id": self.cfg.node_id,
            "audio": {"clip_ref": ""},
            "meta": {},
        }
        if report and self.reporter.send(event):
            self.counters["reported"] += 1


def build_app(merge: bool = True) -> tuple:
    """构造 IngestApp + 假服务（不加载任何模型/密钥）。"""
    cfg = EdgeConfig()
    cfg.ingest.utterance_merge = merge
    cfg.ingest.serialize = True
    service = FakeService(cfg)
    app = IngestApp(cfg, service)  # type: ignore[arg-type]
    return app, service


def node_payload(samples: np.ndarray, node_id: str = "cell-test") -> bytes:
    """构造节点上传 JSON（PCM16LE base64，与固件 STREAM_MODE=1 报文一致）。"""
    pcm = (np.clip(samples, -1.0, 1.0) * 32767.0).astype("<i2")
    body = {
        "node_id": node_id,
        "energy_db": -20.0,
        "sample_rate": SR,
        "channels": 1,
        "audio_format": "pcm_s16le",
        "phase": "primary",
        "supports_continuation": False,
        "meta": {"firmware": "selftest"},
        "audio_b64": base64.b64encode(pcm.tobytes()).decode("ascii"),
    }
    return json.dumps(body, separators=(",", ":")).encode("utf-8")


def post_chunks(app: IngestApp, audio: np.ndarray, chunk_s: float = 4.0) -> list:
    """按 4 s 片调用 handle_audio，返回各次 (status, response)。"""
    chunk = int(round(SR * chunk_s))
    responses = []
    for start in range(0, audio.size, chunk):
        piece = audio[start : start + chunk]
        responses.append(app.handle_audio(node_payload(piece), "127.0.0.1"))
    return responses


def test_ingest_app_merges_chunks() -> str:
    """端到端：4 次 4 s 上传只触发 1 次 handle_segment，整句时长正确。

    silence 阈值 1.5 s：末段语音结束于 11 s，+1.5 s 收尾落在最后一片（12~16 s），
    因此前三片均为 buffering、仅末片 finished（与旧 5 s 阈值的时序一致）。
    """
    audio = np.concatenate(
        [silence(6.0, seed=61), speech(2.0, seed=62), silence(1.0, seed=63),
         speech(2.0, seed=64), silence(5.0, seed=65)]
    )
    app, service = build_app(merge=True)
    app.start()
    try:
        chunk = int(round(SR * 4.0))
        pieces = [audio[start : start + chunk] for start in range(0, audio.size, chunk)]
        assert len(pieces) == 4
        responses = []
        for index, piece in enumerate(pieces):
            response = app.handle_audio(node_payload(piece), "127.0.0.1")
            responses.append(response)
            status, payload = response
            assert status == 200 and payload["ok"] is True
            data = payload["data"]
            assert data["mode"] == "utterance_merge"
            assert data["action"] in ("buffering", "finished")
            if index < len(pieces) - 1:
                # 前三片不应触发逐片识别/上报（第 4 片收尾后由异步线程处理，不能在此断言）
                assert data["action"] == "buffering"
                assert service.processed == [], "第 %d 片不应逐片识别/上报" % (index + 1)
        assert responses[-1][1]["data"]["action"] == "finished"
    finally:
        app.stop()
    assert len(service.processed) == 1, "整句应只调用 1 次 handle_segment，实际 %d 次" % len(
        service.processed
    )
    label, segment = service.processed[0]
    assert label == "node:cell-test:utterance", "来源标签应标明整句合并，实际 %s" % label
    duration_s = segment.duration_ms / 1000.0
    assert 5.8 <= duration_s <= 7.0, "整句时长异常：%.2fs" % duration_s
    assert len(service.reporter.events) == 1, "应上报 1 个事件，实际 %d" % len(
        service.reporter.events
    )
    return "4 片 -> 1 次 handle_segment（%.2fs），上报 %d 条" % (
        duration_s, len(service.reporter.events)
    )


def test_ingest_app_fallback_per_chunk() -> str:
    """回退开关 utterance_merge=false：恢复逐片识别/上报（2 片 -> 2 次调用）。"""
    audio = np.concatenate([speech(4.0, seed=71), speech(4.0, seed=72)])
    app, service = build_app(merge=False)
    app.start()
    try:
        responses = post_chunks(app, audio)
        for status, payload in responses:
            assert status == 200 and payload["ok"] is True
            assert payload["data"].get("mode") is None, "回退模式不应标记 utterance_merge"
        assert len(service.processed) == 2, "回退模式应逐片处理 2 次，实际 %d 次" % len(
            service.processed
        )
    finally:
        app.stop()
    return "回退模式逐片处理 %d 片（未合并）" % len(service.processed)


def test_ingest_app_stop_flushes_active() -> str:
    """服务退出：stop() flush 进行中的半句，最后一句不丢。"""
    audio = np.concatenate([speech(2.0, seed=81), silence(1.0, seed=82)])
    app, service = build_app(merge=True)
    app.start()
    try:
        status, payload = app.handle_audio(node_payload(audio), "127.0.0.1")
        assert status == 200 and payload["data"]["action"] == "buffering"
        time.sleep(0.05)
        assert service.processed == [], "半句尚未结束，不应提前识别"
    finally:
        app.stop()
    assert len(service.processed) == 1, "stop() 应 flush 出 1 个整句，实际 %d 次" % len(
        service.processed
    )
    label, segment = service.processed[0]
    assert label == "node:cell-test:utterance"
    assert segment.duration_ms >= 1000, "flush 出的整句过短：%d ms" % segment.duration_ms
    return "stop() flush 出 %.2fs 整句" % (segment.duration_ms / 1000.0)


def test_http_server_returns_fast() -> str:
    """HTTP 层：节点每片都快速拿到 200（action=buffering/finished），识别异步进行。"""
    audio = np.concatenate(
        [silence(6.0, seed=61), speech(2.0, seed=62), silence(1.0, seed=63),
         speech(2.0, seed=64), silence(5.0, seed=65)]
    )
    app, service = build_app(merge=True)
    server = _IngestHTTPServer(("127.0.0.1", 0), app)  # type: ignore[arg-type]
    port = int(server.server_address[1])
    app.start()
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True
    )
    thread.start()
    actions = []
    elapsed_ms = []
    try:
        url = "http://127.0.0.1:%d/v1/node/audio" % port
        chunk = int(round(SR * 4.0))
        for start in range(0, audio.size, chunk):
            piece = audio[start : start + chunk]
            request = urllib.request.Request(
                url,
                data=node_payload(piece),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            began = time.perf_counter()
            with urllib.request.urlopen(request, timeout=20) as response:
                body = json.loads(response.read().decode("utf-8"))
            elapsed_ms.append((time.perf_counter() - began) * 1000.0)
            assert int(response.status) == 200
            actions.append(body["data"]["action"])
        assert actions == ["buffering", "buffering", "buffering", "finished"], actions
        assert max(elapsed_ms) < 1000.0, "节点请求不应等待整句识别，最慢 %.0f ms" % max(
            elapsed_ms
        )
    finally:
        server.shutdown()
        server.server_close()
        app.stop()
    assert len(service.processed) == 1, "HTTP 路径也只应产生 1 次整句识别，实际 %d" % len(
        service.processed
    )
    return "4 片响应 %s，最慢 %.0f ms，整句识别 1 次" % (
        actions, max(elapsed_ms),
    )


TESTS = [
    test_short_gap_merges_one_utterance,
    test_long_gap_splits_two_utterances,
    test_max_length_caps_segment,
    test_short_fragment_dropped,
    test_low_energy_source_not_triggered,
    test_absolute_silence_ends_low_noise_clip,
    test_idle_flush_emits_active_utterance,
    test_highpass_filter,
    test_config_defaults_and_validation,
    test_ingest_app_merges_chunks,
    test_ingest_app_fallback_per_chunk,
    test_ingest_app_stop_flushes_active,
    test_http_server_returns_fast,
]


def main() -> int:
    """逐项运行并打印 PASS/FAIL；返回退出码。"""
    failures = 0
    started = time.monotonic()
    print("== wscf edge utterance-merge tests ==")
    for test in TESTS:
        try:
            detail = test()
            print("[PASS] %-46s %s" % (test.__name__, detail))
        except Exception as exc:  # 单测失败不影响其余项
            failures += 1
            print("[FAIL] %-46s %s: %s" % (test.__name__, type(exc).__name__, exc))
    print(
        "RESULT %s（%d 项失败，耗时 %.2fs）"
        % ("PASS" if failures == 0 else "FAIL", failures, time.monotonic() - started)
    )
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
