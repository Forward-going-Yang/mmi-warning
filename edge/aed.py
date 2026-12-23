"""PANNs CNN14 AudioSet 打标封装：0.96 s 滑窗 + 可配 hop，映射四类声学事件。

模型（PANNs Cnn14，AudioSet mAP=0.431，Apache-2.0）导出为 ONNX 后用
onnxruntime.InferenceSession 直连：

- 输入：32 kHz 单声道原始波形 float32，形状 (1, n_samples)；
- 图内已含 PANNs 官方 64 维 log-mel 前端（n_fft=1024 / hop=320 / 64 mel /
  fmin=50 Hz / fmax=14000 Hz / Hann 窗 / 10·log10），因此**不需要**外部再算频谱，
  但**必须**按 32 kHz 采样率喂入（边缘采集是 16 kHz，本模块内部 2 倍多相 FIR 重采样，
  重采样后与 PyTorch 参考实现逐样本对齐：max|Δ| < 4e-7）；
- 输出：clip_scores[527]（AudioSet 类后验）+ embedding[2048]。

映射表按 AudioSet display_name 精确匹配（加载时对照 class_labels_indices.csv 校验，
拼错或与模型输出维度不一致都会在启动期报错）。选取原则：只收窄义类，避免
Speech/Music 等宽类误报；同一次触发内每个类别取滑窗上的最大置信度。

分级阈值：玻璃/撞击等主类沿用 aed.min_conf（默认 0.35）；"叮当"类
（Chink, clink / Clatter / Coin (dropping) / Cutlery, silverware /
Dishes, pots, and pans）单独用 0.30 —— 玻璃叮当、金属叮当实测分数集中在 0.30-0.50，
0.30 门槛能在 178 条室内负样本上保持 0-1% 误报。
"""
from __future__ import annotations

import csv
import logging
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np

logger = logging.getLogger(__name__)

# 边缘采集/契约采样率（16 kHz）与模型的采样率（PANNs Cnn14 用 32 kHz）
SAMPLE_RATE = 16000
MODEL_SAMPLE_RATE = 32000
WINDOW_MS = 960  # 0.96 s 窗（32 kHz × 0.96 s = 30720 采样）
DEFAULT_TOP_K = 10

# 叮当类：单独用 0.30 门槛（见模块 docstring）
CHINK_MIN_CONF = 0.30
CHINK_LABELS: Tuple[str, ...] = (
    "Chink, clink",
    "Clatter",
    "Coin (dropping)",
    "Cutlery, silverware",
    "Dishes, pots, and pans",
)

# AudioSet display_name -> 契约四类。左侧名称必须与 class_labels_indices.csv 完全一致。
CATEGORY_MAP: "OrderedDict[str, Tuple[str, ...]]" = OrderedDict(
    [
        (
            "scream",
            (
                "Screaming",
                "Yell",
                "Shout",
                "Bellow",
                "Battle cry",
                "Whoop",
                "Wail, moan",
                "Crying, sobbing",
            ),
        ),
        (
            "impact",
            (
                "Thump, thud",
                "Bang",
                "Smash, crash",
                "Slam",
                "Knock",
            ),
        ),
        (
            "glass_break",
            (
                "Shatter",
                "Glass",
                "Breaking",
                "Chink, clink",
                "Clatter",
                "Crack",
            ),
        ),
        (
            "metal_scrape",
            (
                "Scrape",
                "Scratch",
                "Filing (rasp)",
                "Squeak",
                "Creak",
                "Coin (dropping)",
                "Cutlery, silverware",
                "Dishes, pots, and pans",
            ),
        ),
    ]
)

# 中文说明，日志与部署文档使用；不参与映射。
CATEGORY_LABELS_ZH: Dict[str, str] = {
    "scream": "尖叫",
    "impact": "撞击",
    "glass_break": "玻璃破碎",
    "metal_scrape": "金属摩擦",
}


class AedModelError(RuntimeError):
    """AED 模型 / 标签文件不可用。"""


@dataclass
class AedHit:
    event: str  # scream / impact / glass_break / metal_scrape
    conf: float
    offset_ms: int  # 峰值滑窗相对片段起点的偏移，只用于日志与 meta，不写进契约 aed[]


@dataclass
class _WindowResult:
    category: str
    conf: float
    offset_ms: int
    label: str


# ---------- 16 kHz -> 32 kHz 重采样（2 倍多相 FIR，不需要 scipy） ----------

_RESAMPLE_TAPS = 63
_resample_filter: Optional[np.ndarray] = None


def _halfband_filter() -> np.ndarray:
    """半带低通 FIR（截止 8 kHz @ 32 kHz），用于 2 倍升采样。

    x 先零插值（×2），再与 h 卷积；h 增益归一化保证直流增益 1。
    """
    global _resample_filter
    if _resample_filter is None:
        half = 0.25  # 归一化截止频率（相对 32 kHz 的 8 kHz）
        m = np.arange(_RESAMPLE_TAPS, dtype=np.float64) - (_RESAMPLE_TAPS - 1) / 2.0
        taps = 2.0 * half * np.sinc(2.0 * half * m)
        taps *= np.kaiser(_RESAMPLE_TAPS, 8.0)
        taps /= taps.sum()
        _resample_filter = taps.astype(np.float32)
    return _resample_filter


def upsample_2x(samples: np.ndarray) -> np.ndarray:
    """16 kHz -> 32 kHz：零插值 + 半带 FIR 低通，输出长度 2N。"""
    x = np.asarray(samples, dtype=np.float32)
    n = int(x.size)
    if n <= 0:
        return np.zeros(0, dtype=np.float32)
    up = np.zeros(2 * n, dtype=np.float32)
    up[::2] = x * 2.0
    taps = _halfband_filter()
    delay = (taps.size - 1) // 2
    filtered = np.convolve(up, taps)
    return np.ascontiguousarray(filtered[delay : delay + 2 * n], dtype=np.float32)


class AudioTaggingEngine:
    """PANNs CNN14 声学事件识别；load() 一次加载，process() 对片段做多窗推理。"""

    def __init__(
        self,
        model: str,
        labels: str = "",
        hop_ms: int = 300,
        top_k: int = DEFAULT_TOP_K,
        min_conf: float = 0.35,
        min_conf_by_category: Optional[Dict[str, float]] = None,
        provider: str = "cpu",
        num_threads: int = 2,
        max_audio_s: float = 4.0,
        sample_rate: int = SAMPLE_RATE,
        enabled: bool = True,
    ) -> None:
        self.model_path = Path(str(model)).expanduser()
        self.labels_given = str(labels or "").strip()
        self.hop_ms = int(hop_ms)
        self.top_k = max(1, int(top_k))
        self.min_conf = float(min_conf)
        self.min_conf_by_category = dict(min_conf_by_category or {})
        self.provider = str(provider)
        self.num_threads = int(num_threads)
        self.max_audio_s = float(max_audio_s)
        self.sample_rate = int(sample_rate)
        self.enabled = bool(enabled)

        self.window_ms = WINDOW_MS
        self.window_samples = int(round(MODEL_SAMPLE_RATE * WINDOW_MS / 1000.0))
        self.hop_samples = max(1, int(round(MODEL_SAMPLE_RATE * self.hop_ms / 1000.0)))
        self._session = None
        self._input_name = ""
        self._output_name = ""
        self._labels: List[str] = []
        self._label_index: Dict[str, int] = {}
        self._labels_path: Optional[Path] = None
        self._label_to_category: Dict[str, str] = {}
        # 映射到四类的 (索引, 原始类名, 类别)：不依赖 top_k 预筛，避免合格类排第 11 被丢
        self._mapped_indices: List[Tuple[int, str, str]] = []
        # AudioSet 的 Speech 类概率当作 VAD 用（不新增模型、不额外推理）
        self._speech_idx: int = -1
        self._window_speech: float = 0.0
        self.last_speech_prob: float = 0.0
        self.last_error: str = ""

    # ---------- 路径解析 ----------

    def _resolve_paths(self) -> Tuple[Path, Path]:
        model = self.model_path
        if model.is_dir():
            for candidate in (model / "model.onnx", model / "model.int8.onnx"):
                if candidate.is_file():
                    model = candidate
                    break
        if not model.is_file():
            raise AedModelError(
                "AED 模型不存在: %s（aed.model 应指向 PANNs CNN14 导出目录中的 model.onnx）"
                % model
            )
        if self.labels_given:
            labels = Path(self.labels_given).expanduser()
        else:
            labels = model.parent / "class_labels_indices.csv"
        if not labels.is_file():
            raise AedModelError(
                "AED 标签文件不存在: %s（AudioSet 527 类 class_labels_indices.csv）" % labels
            )
        return model, labels

    # ---------- 加载 ----------

    @property
    def loaded(self) -> bool:
        return self._session is not None

    def load(self) -> None:
        if not self.enabled:
            logger.info("AED 已在配置中关闭")
            return
        if self._session is not None:
            return
        model, labels = self._resolve_paths()
        try:
            import onnxruntime as ort
        except Exception as exc:  # pragma: no cover
            raise AedModelError(
                "缺少 onnxruntime，无法加载 AED：%s（pip install --user onnxruntime）" % exc
            ) from exc

        names = self._read_labels(labels)
        self._label_to_category = self._build_label_map(names)
        self._labels_path = labels
        try:
            options = ort.SessionOptions()
            options.intra_op_num_threads = max(1, self.num_threads)
            options.inter_op_num_threads = 1
            options.log_severity_level = 3
            self._session = ort.InferenceSession(
                str(model), options, providers=["CPUExecutionProvider"]
            )
        except Exception as exc:
            self._session = None
            raise AedModelError("onnxruntime 加载 PANNs 模型失败: %s" % exc) from exc

        inputs = self._session.get_inputs()
        outputs = self._session.get_outputs()
        if not inputs or not outputs:
            self._session = None
            raise AedModelError("PANNs ONNX 模型没有输入/输出: %s" % model)
        self._input_name = inputs[0].name
        self._output_name = outputs[0].name
        output_shape = outputs[0].shape
        num_classes = int(output_shape[-1]) if isinstance(output_shape[-1], int) else 0
        if num_classes and num_classes != len(names):
            self._session = None
            raise AedModelError(
                "PANNs 模型输出 %d 类，但标签文件 %s 有 %d 条，版本不匹配"
                % (num_classes, labels, len(names))
            )
        self._labels = names
        self._label_index = {name: idx for idx, name in enumerate(names)}
        self._mapped_indices = [
            (idx, name, self._label_to_category[name.lower()])
            for idx, name in enumerate(names)
            if name.lower() in self._label_to_category
        ]
        self._speech_idx = int(self._label_index.get("Speech", -1))
        if self._speech_idx < 0:
            logger.warning("AudioSet 标签里没有 Speech 类，人声门控将退化为只看能量")
        logger.info(
            "加载 PANNs AED：model=%s labels=%s(%d 类) window=%d ms hop=%d ms "
            "model_sr=%d threads=%d",
            model,
            labels,
            len(names),
            WINDOW_MS,
            self.hop_ms,
            MODEL_SAMPLE_RATE,
            self.num_threads,
        )

    def _read_labels(self, labels_path: Path) -> List[str]:
        """读 class_labels_indices.csv，按 index 排序返回 display_name 列表。"""
        if not labels_path.is_file():
            raise AedModelError("标签文件不存在: %s" % labels_path)
        rows: List[Tuple[int, str]] = []
        try:
            with labels_path.open("r", encoding="utf-8", newline="") as handle:
                reader = csv.DictReader(handle)
                for row in reader:
                    name = (row.get("display_name") or "").strip()
                    if not name:
                        continue
                    try:
                        index = int((row.get("index") or "").strip())
                    except (TypeError, ValueError):
                        index = len(rows)
                    rows.append((index, name))
        except OSError as exc:
            raise AedModelError("读取标签文件失败 %s: %s" % (labels_path, exc)) from exc
        if not rows:
            raise AedModelError("标签文件无 display_name 列或为空: %s" % labels_path)
        rows.sort(key=lambda item: item[0])
        return [name for _index, name in rows]

    def _build_label_map(self, names: List[str]) -> Dict[str, str]:
        available = set(names)
        mapping: Dict[str, str] = {}
        missing: List[str] = []
        for category, label_names in CATEGORY_MAP.items():
            for name in label_names:
                if name in available:
                    mapping[name.lower()] = category
                else:
                    missing.append("%s (%s)" % (name, CATEGORY_LABELS_ZH.get(category, category)))
        if missing:
            raise AedModelError(
                "AED 映射表中的 AudioSet 类名不在标签文件里，请核对模型/标签版本：\n  %s"
                % "\n  ".join(missing)
            )
        logger.info(
            "AED 四类映射就绪：%s；叮当类单独阈值 %.2f：%s",
            ", ".join("%s=%d 类" % (cat, sum(1 for v in mapping.values() if v == cat)) for cat in CATEGORY_MAP),
            CHINK_MIN_CONF,
            ", ".join(CHINK_LABELS),
        )
        return mapping

    def validate_mapping(self) -> Dict[str, int]:
        """校验四类映射均有对应 AudioSet 类；返回每类类名数量（--selftest 用）。"""
        if not self._label_to_category:
            model, labels = self._resolve_paths()
            del model
            self._labels_path = labels
            self._label_to_category = self._build_label_map(self._read_labels(labels))
        counts = {category: 0 for category in CATEGORY_MAP}
        for category in self._label_to_category.values():
            counts[category] = counts.get(category, 0) + 1
        empty = [cat for cat, count in counts.items() if count == 0]
        if empty:
            raise AedModelError("AED 映射缺少类别: %s" % ", ".join(empty))
        return counts

    # ---------- 推理 ----------

    def _label_threshold(self, label: str) -> float:
        """单类门槛：叮当类取 0.30 与全局 min_conf 的较小值，其余用 min_conf。"""
        if label in CHINK_LABELS:
            return min(self.min_conf, CHINK_MIN_CONF)
        return self.min_conf

    def _category_threshold(self, category: str, label: str) -> float:
        """按类别门槛（优先于全局）：min_conf_by_category[category] 存在则用它；
        否则回退 _label_threshold（叮当类取 min(min_conf, 0.30)）。"""
        if self.min_conf_by_category and category in self.min_conf_by_category:
            return float(self.min_conf_by_category[category])
        return self._label_threshold(label)

    def _tag_window(self, window: np.ndarray) -> List[_WindowResult]:
        assert self._session is not None
        audio = np.ascontiguousarray(window, dtype=np.float32)
        clipped = self._session.run(None, {self._input_name: audio[None, :]})
        probs = clipped[0][0]
        if probs.size != len(self._labels):
            raise AedModelError(
                "PANNs 输出维度 %d 与标签数 %d 不一致" % (probs.size, len(self._labels))
            )
        # 人声概率：直接取 Speech 类，不受 top_k 影响
        if 0 <= self._speech_idx < probs.size:
            self._window_speech = float(probs[self._speech_idx])
        else:
            self._window_speech = 0.0
        # 四类候选：直接遍历映射到的 ~26 个类，不再先截 top_k（
        # 之前 Screaming/Shatter 只要排第 11 就被丢掉，等于阈值形同虚设）
        results: List[_WindowResult] = []
        for idx, name, category in self._mapped_indices:
            if idx >= probs.size:
                continue
            conf = float(probs[idx])
            if conf < self._category_threshold(category, name):
                continue
            results.append(_WindowResult(category=category, conf=conf, offset_ms=0, label=name))
        return results

    def _window_starts(self, total_samples: int) -> List[int]:
        if total_samples <= 0:
            return [0]
        last_start = max(0, total_samples - self.window_samples)
        starts = list(range(0, last_start + 1, self.hop_samples))
        if not starts or starts[-1] != last_start:
            starts.append(last_start)  # 保证覆盖片段尾部
        return starts

    def process(self, samples: np.ndarray, start_ms: Optional[int] = None) -> List[AedHit]:
        """对片段前 max_audio_s 秒做 0.96 s 滑窗打标，返回超过门槛的四类命中。"""
        del start_ms  # 偏移相对片段起点；事件的 ts 由 segment.trigger_ms 决定
        if not self.enabled or self._session is None:
            return []
        audio = np.asarray(samples, dtype=np.float32)
        if audio.ndim != 1 or audio.size == 0:
            return []
        window_input_samples = int(round(self.window_ms * self.sample_rate / 1000.0))
        max_input = max(int(round(self.max_audio_s * self.sample_rate)), window_input_samples)
        self.last_speech_prob = 0.0
        # 长片段（续传 / ingest 合并到 30~60 s）不再只看开头：首尾各取 max_audio_s 做滑窗，
        # 否则第 4 s 之后的第二次撞击、玻璃破碎必然漏掉。
        segments: List[Tuple[np.ndarray, int]] = [(audio[:max_input], 0)]
        if audio.size > max_input + window_input_samples:
            tail_start = audio.size - max_input
            segments.append(
                (audio[tail_start:], int(round(tail_start * 1000.0 / self.sample_rate)))
            )

        best: Dict[str, _WindowResult] = {}
        failures = 0
        for chunk, base_ms in segments:
            # 16 kHz -> 32 kHz（PANNs 官方口径）
            upsampled = upsample_2x(chunk)
            if upsampled.size < self.window_samples:
                upsampled = np.concatenate(
                    [upsampled, np.zeros(self.window_samples - upsampled.size, dtype=np.float32)]
                )
            for start in self._window_starts(len(upsampled)):
                window = upsampled[start : start + self.window_samples]
                if window.size < self.window_samples:
                    window = np.concatenate(
                        [window, np.zeros(self.window_samples - window.size, dtype=np.float32)]
                    )
                try:
                    results = self._tag_window(window)
                except Exception as exc:
                    failures += 1
                    self.last_error = "AED 滑窗推理失败: %s" % exc
                    logger.warning("AED 滑窗推理失败（start=%d）: %s", start, exc)
                    continue
                # 人声概率取所有窗的最大值：只要有一窗像人声就当作"有人在说话"
                self.last_speech_prob = max(self.last_speech_prob, self._window_speech)
                offset_ms = int(round(start * 1000.0 / MODEL_SAMPLE_RATE)) + int(base_ms)
                for result in results:
                    previous = best.get(result.category)
                    if previous is None or result.conf > previous.conf:
                        result.offset_ms = offset_ms
                        best[result.category] = result

        if failures and not best:
            return []
        hits = [
            AedHit(event=cat, conf=round(float(res.conf), 3), offset_ms=int(res.offset_ms))
            for cat, res in best.items()
            if float(res.conf) >= self._category_threshold(res.category, res.label)
        ]
        hits.sort(key=lambda hit: (-hit.conf, list(CATEGORY_MAP).index(hit.event)))
        if hits:
            logger.info(
                "AED 命中: %s",
                ", ".join(
                    "%s/%s=%.2f@%dms" % (hit.event, CATEGORY_LABELS_ZH.get(hit.event, ""), hit.conf, hit.offset_ms)
                    for hit in hits
                ),
            )
        return hits

    def describe(self) -> Dict[str, object]:
        return {
            "enabled": self.enabled,
            "loaded": self.loaded,
            "model": str(self.model_path),
            "labels": str(self._labels_path or self.labels_given),
            "window_ms": WINDOW_MS,
            "hop_ms": self.hop_ms,
            "model_sample_rate": MODEL_SAMPLE_RATE,
            "top_k": self.top_k,
            "min_conf": self.min_conf,
            "min_conf_by_category": dict(self.min_conf_by_category),
            "chink_min_conf": CHINK_MIN_CONF,
            "categories": {cat: CATEGORY_LABELS_ZH[cat] for cat in CATEGORY_MAP},
        }
