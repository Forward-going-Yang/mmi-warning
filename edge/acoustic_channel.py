"""声学通道特征（P1-13）：窄带 / 手机音质 / 对讲回声 -> acoustic tag phone_call。

背景：现场没有通道元数据（设备/线路都不标识电话、对讲），而判级侧需要一条物理线索
来判断「这句话是不是电话通道」——家属通话、律师会见、亲情电话通常走电话线，对讲则
可能是监室/通道扩音回采。本模块从边缘 4 s 片段波形估计三类通道特征，给出 tag 并随
`POST /v1/events` 的 `meta.acoustic_channel` 上报：

    {"schema": 1, "tag": "phone_call", "confidence": 0.78,
     "evidence": {"narrowband": 0.93, "mobile_quality": 0.62, "intercom_echo": 0.11}}

口径（与需求书 §5.5 第 3 层一致）：
- tag 只是「场景强提示」，不参与定罪，也不单独决定场景；是否家属/律师通话仍由 7B
  结合内容判断（见 P1-15）；
- 边缘未升级 / 检测失败 / 静音 / 非 16 kHz：**不写该字段**，判级侧必须降级为纯内容
  判断（P1-16），不报错、不阻断；
- 纯 numpy 统计声学，无模型依赖，4 s 片段单次 ~15 ms（开发机，vs AED ~300 ms）；阈值按「可现场标定」的原则集中
  在本文件常量里，先给保守默认值，不追求实验室指标。

三类证据：
1) 窄带：长期平均谱（LTAS）中 300–3400 Hz 占主导，且 <300 Hz / >3400 Hz 两侧能量低；
2) 手机音质：3.4 kHz 以上滚降陡（通话带宽/编码后的典型频谱形状）；
3) 对讲回声：波形在 160–640 ms 延迟上的归一化自相关峰（扩音回采的延迟副本）。
"""

from __future__ import annotations

import math
from typing import Any, Dict, Optional, Tuple

import numpy as np

#: 边缘采集/契约采样率（与 api-contract 一致）
SAMPLE_RATE = 16000
#: tag 枚举：目前只有电话通道一类，后续如加对讲/广播只需扩枚举
TAG_PHONE_CALL = "phone_call"
#: 字段结构版本：判级侧按 schema 兼容解析，未知版本降级为「无提示」
SCHEMA = 1

# 帧参数（512 点 @16 kHz = 32 ms，频率分辨率 31.25 Hz，够分辨 300/3400 Hz 边沿）
FRAME_SIZE = 512
FRAME_HOP = 256
#: 太短（<0.5 s）不给结论，避免半句话/噪声片段误标
MIN_SAMPLES = int(0.5 * SAMPLE_RATE)
#: 片段 RMS 低于该值视为静音/纯底噪，不分析（与边缘静音预筛量级一致）
SILENCE_RMS_DBFS = -45.0

PASS_LO_HZ = 300.0
PASS_HI_HZ = 3400.0
#: 手机音质看 3.4 kHz 边沿：3400–4200 Hz 与 2600–3300 Hz 的能量比
EDGE_ABOVE_LO_HZ = 3500.0
EDGE_ABOVE_HI_HZ = 4200.0
EDGE_CORE_LO_HZ = 2600.0
EDGE_CORE_HI_HZ = 3300.0

# 对讲回声：波形自相关在 160–640 ms 延迟上的峰（扩音回采的延迟副本）
ECHO_LAG_MIN_MS = 160
ECHO_LAG_MAX_MS = 640
#: 归一化自相关峰 <0.10 视为无回声，>=0.35 记满分
#: （实测：正常录音/白噪声 0.01–0.06；人为加 300 ms/0.6 增益回声约 0.45）
ECHO_ACF_MIN = 0.10
ECHO_ACF_FULL = 0.35

# 决策阈值
#: 窄带证据低于该值直接不给 tag（两侧能量必须都被切掉）
MIN_NARROWBAND = 0.55
#: 综合置信度阈值（默认值可被 edge.yaml acoustic_channel.min_confidence 覆盖）
DEFAULT_MIN_CONFIDENCE = 0.55
#: AED 的 speech_prob 低于该值时跳过（AED 未启用时不传该参数，不做门控）
MIN_SPEECH_PROB = 0.35
#: 窄带证据达到该值即视为电话通道，不再依赖 AED 的 speech_prob
NARROWBAND_TRUST = 0.80


def _clip01(value: float) -> float:
    return float(min(1.0, max(0.0, float(value))))


def _rms_dbfs(samples: np.ndarray) -> float:
    if samples.size == 0:
        return -120.0
    rms = float(np.sqrt(np.mean(np.square(samples.astype(np.float64)))))
    return 20.0 * math.log10(max(rms, 1e-8))


def _frames(samples: np.ndarray, frame: int, hop: int) -> np.ndarray:
    """把一维波形切成帧矩阵；不足一帧时补零，保证总有输入。"""
    if samples.size <= frame:
        padded = np.zeros(frame, dtype=np.float32)
        padded[: samples.size] = samples
        return padded[None, :]
    count = 1 + (samples.size - frame) // hop
    index = np.arange(frame)[None, :] + hop * np.arange(count)[:, None]
    return samples[index]


def _ltas(samples: np.ndarray, sample_rate: int) -> Tuple[np.ndarray, np.ndarray]:
    """长期平均谱（LTAS）：只统计有声帧，避免静音帧把谱拉平成白噪声。

    规则与「有没有人说话」无关：以各帧总能量峰值向下 25 dB 为门，保留仍有内容的帧，
    这样电话窄带里的低电平高频底噪不会被静音帧放大。
    """
    frames = _frames(samples, FRAME_SIZE, FRAME_HOP)
    window = np.hanning(FRAME_SIZE).astype(np.float32)
    spectrum = np.fft.rfft(frames * window, n=FRAME_SIZE, axis=1)
    power = np.abs(spectrum) ** 2
    freqs = np.fft.rfftfreq(FRAME_SIZE, d=1.0 / float(sample_rate))
    energy = power.sum(axis=1)
    peak = float(energy.max()) if energy.size else 0.0
    if peak <= 0.0:
        return freqs, np.zeros(freqs.shape[0], dtype=np.float64)
    keep = energy >= peak * (10.0 ** (-25.0 / 10.0))
    if not bool(keep.any()):
        keep = energy >= peak
    return freqs, power[keep].mean(axis=0).astype(np.float64)


def _band_energy(freqs: np.ndarray, power: np.ndarray, lo_hz: float, hi_hz: float) -> float:
    if freqs.size == 0 or power.size != freqs.size:
        return 0.0
    nyquist = float(freqs[-1])
    lo = max(0.0, float(lo_hz))
    hi = min(nyquist, float(hi_hz))
    if hi <= lo:
        return 0.0
    mask = (freqs >= lo) & (freqs < hi)
    if not bool(mask.any()):
        return 0.0
    return float(power[mask].sum())


def _narrowband_evidence(freqs: np.ndarray, power: np.ndarray) -> Tuple[float, Dict[str, float]]:
    """窄带 300–3400 Hz 证据：通带占比高 + 两侧能量低，取三者最小值。"""
    total = _band_energy(freqs, power, 0.0, 1e9) + 1e-20
    pass_band = _band_energy(freqs, power, PASS_LO_HZ, PASS_HI_HZ)
    low = _band_energy(freqs, power, 0.0, PASS_LO_HZ)
    high = _band_energy(freqs, power, PASS_HI_HZ, 1e9)
    pass_ratio = pass_band / total
    low_ratio = low / total
    high_ratio = high / total
    pass_score = _clip01((pass_ratio - 0.70) / 0.25)
    low_score = _clip01((0.10 - low_ratio) / 0.08)
    high_score = _clip01((0.035 - high_ratio) / 0.025)
    return min(pass_score, low_score, high_score), {
        "pass_ratio": round(pass_ratio, 4),
        "low_ratio": round(low_ratio, 4),
        "high_ratio": round(high_ratio, 4),
    }


def _mobile_quality_evidence(
    freqs: np.ndarray, power: np.ndarray
) -> Tuple[float, Dict[str, float]]:
    """手机音质证据：3.4 kHz 以上滚降陡（通话带宽/编码后的典型频谱）。"""
    core = _band_energy(freqs, power, EDGE_CORE_LO_HZ, EDGE_CORE_HI_HZ) + 1e-20
    above = _band_energy(freqs, power, EDGE_ABOVE_LO_HZ, EDGE_ABOVE_HI_HZ)
    ratio = above / core
    return _clip01((0.05 - ratio) / 0.04), {"rolloff_ratio": round(ratio, 4)}


def _intercom_echo_evidence(samples: np.ndarray, sample_rate: int) -> Tuple[float, Optional[float]]:
    """对讲回声证据：波形自相关在 160–640 ms 延迟上的归一化峰（扩音回采）。

    为什么不用语音包络自相关：正常说话的包络本身就有 3–5 Hz 音节节律，在 200–400 ms
    上天然有峰，会把普通录音误判成「有回声」；波形自相关在 >160 ms 对语音几乎没有峰
    （基频只有 ~10 ms），只有真实延迟副本才会抬起，特异性明显更好。

    返回 (0–1 证据分, 最佳回声延迟秒)；延迟无意义时第二项为 None。
    """
    if samples.size < int(0.25 * sample_rate):
        return 0.0, None
    signal = samples.astype(np.float64)
    signal = signal - float(signal.mean())
    norm = float(np.sqrt(np.dot(signal, signal)))
    if norm <= 1e-12:
        return 0.0, None
    lag_min = max(1, int(round(ECHO_LAG_MIN_MS * sample_rate / 1000.0)))
    lag_max = min(
        int(round(ECHO_LAG_MAX_MS * sample_rate / 1000.0)),
        signal.size // 2,
    )
    if lag_max <= lag_min:
        return 0.0, None
    n_fft = 1 << int(np.ceil(np.log2(signal.size * 2)))
    spectrum = np.fft.rfft(signal, n_fft)
    autocorr = np.fft.irfft(spectrum * np.conj(spectrum), n_fft)[: signal.size]
    autocorr = autocorr / (norm * norm)
    window = autocorr[lag_min : lag_max + 1]
    if window.size == 0:
        return 0.0, None
    index = int(np.argmax(window))
    best_corr = float(window[index])
    score = _clip01((best_corr - ECHO_ACF_MIN) / (ECHO_ACF_FULL - ECHO_ACF_MIN))
    delay_s = round((lag_min + index) / float(sample_rate), 3)
    return score, delay_s


def detect_phone_channel(
    samples: Any,
    sample_rate: int = SAMPLE_RATE,
    *,
    speech_prob: Optional[float] = None,
    enabled: bool = True,
    min_confidence: float = DEFAULT_MIN_CONFIDENCE,
) -> Optional[Dict[str, Any]]:
    """估计片段是否来自电话/对讲通道；是则返回 acoustic tag，否则 None。

    参数：
    - samples：一维 float32 波形（-1~1），边缘固定 16 kHz；
    - speech_prob：AED 的 AudioSet Speech 概率，可选；传入且偏低时跳过（非人声不标）；
    - enabled / min_confidence：来自 edge.yaml acoustic_channel 配置；

    本函数不抛异常（脏输入一律返回 None），调用方仍建议再包一层 try/except，
    因为「通道特征失败」绝不允许影响识别与上报。
    """
    if not enabled:
        return None
    try:
        audio = np.asarray(samples, dtype=np.float32).reshape(-1)
    except (TypeError, ValueError):
        return None
    if audio.size < MIN_SAMPLES or not bool(np.all(np.isfinite(audio))):
        return None
    try:
        sample_rate = int(sample_rate)
    except (TypeError, ValueError):
        return None
    if sample_rate != SAMPLE_RATE:
        # 口径固定 16 kHz，避免上游重采样差异让 3.4 kHz 边沿漂移、误标。
        return None
    try:
        if _rms_dbfs(audio) <= SILENCE_RMS_DBFS:
            return None
    except (FloatingPointError, ValueError):
        return None
    freqs, power = _ltas(audio, sample_rate)
    if power.size == 0 or float(power.sum()) <= 0.0:
        return None
    narrowband, narrowband_detail = _narrowband_evidence(freqs, power)
    # 电话窄带音频会让 AED（PANNs，按全带宽训练）的 speech_prob 掉到 0，
    # 若仍用 speech_prob 门控，恰好会漏掉真正的电话通道。这里改成：
    # 窄带证据足够强时跳过 speech_prob 门控；窄带不强时才用 AED 判「是不是人声」。
    if speech_prob is not None and narrowband < NARROWBAND_TRUST:
        try:
            prob = float(speech_prob)
        except (TypeError, ValueError):
            prob = None
        if prob is not None and prob < MIN_SPEECH_PROB:
            return None
    mobile, mobile_detail = _mobile_quality_evidence(freqs, power)
    echo, echo_delay_s = _intercom_echo_evidence(audio, sample_rate)
    confidence = 0.75 * narrowband + 0.15 * mobile + 0.10 * echo
    try:
        threshold = float(min_confidence)
    except (TypeError, ValueError):
        threshold = DEFAULT_MIN_CONFIDENCE
    threshold = min(1.0, max(0.0, threshold))
    if narrowband < MIN_NARROWBAND or confidence < threshold:
        return None
    evidence: Dict[str, float] = {
        "narrowband": round(narrowband, 3),
        "mobile_quality": round(mobile, 3),
        "intercom_echo": round(echo, 3),
    }
    hint: Dict[str, Any] = {
        "schema": SCHEMA,
        "tag": TAG_PHONE_CALL,
        "confidence": round(confidence, 3),
        "evidence": evidence,
    }
    if echo_delay_s is not None:
        hint["echo_delay_s"] = echo_delay_s
    # 详细比值只用于边缘日志/排查，不随事件上报（控制 jsonb 体积）。
    hint["_detail"] = {
        "narrowband": narrowband_detail,
        "mobile_quality": mobile_detail,
    }
    return hint


def public_hint(hint: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """剥掉以下划线开头的调试字段，得到可上报的 meta.acoustic_channel。"""
    if not isinstance(hint, dict):
        return None
    clean = {key: value for key, value in hint.items() if not str(key).startswith("_")}
    return clean or None
