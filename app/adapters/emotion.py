"""情绪适配器：CPU 上用 emotion2vec+ base 输出 9 类情绪与置信度。"""
from __future__ import annotations

import logging
import os
import tempfile
import threading
from typing import Any, Dict, List, Optional

from app.adapters import model_dir_ready

logger = logging.getLogger(__name__)

# emotion2vec+ base 的 9 类标签（英文归一化）
EMOTION_CLASSES = (
    "angry",
    "disgusted",
    "fearful",
    "happy",
    "neutral",
    "other",
    "sad",
    "surprised",
    "unknown",
)

_ZH_LABELS = {
    "angry": "愤怒",
    "disgusted": "厌恶",
    "fearful": "恐惧",
    "happy": "开心",
    "neutral": "中立",
    "other": "其他",
    "sad": "低落",
    "surprised": "惊讶",
    "unknown": "未知",
}
_MODEL_ALIASES = ("emotion2vec-base", "emotion2vec_plus_base", "emotion2vec-base-plus", "emotion2vec")


class EmotionNotReady(RuntimeError):
    """情绪模型不可用。"""


def resolve_model_dir(configured: str) -> str:
    """容忍 models/emotion2vec-base 与实际下载目录名差异。"""
    expanded = os.path.expanduser(str(configured))
    if os.path.isdir(expanded):
        return expanded
    parent = os.path.dirname(expanded.rstrip("/")) or "."
    for alias in _MODEL_ALIASES:
        candidate = os.path.join(parent, alias)
        if os.path.isdir(candidate):
            return candidate
    return expanded


def _normalize_label(raw: str) -> str:
    text = str(raw or "").strip().lower()
    for name in EMOTION_CLASSES:
        if name in text:
            return name
    zh_map = {"愤怒": "angry", "生气": "angry", "厌恶": "disgusted", "恐惧": "fearful",
              "害怕": "fearful", "开心": "happy", "高兴": "happy", "中立": "neutral",
              "其他": "other", "低落": "sad", "难过": "sad", "悲伤": "sad",
              "惊讶": "surprised", "吃惊": "surprised", "未知": "unknown"}
    for key, value in zh_map.items():
        if key in text:
            return value
    return "unknown"


class EmotionTagger:
    """emotion2vec+ base 封装；懒加载，CPU 串行推理。"""

    def __init__(self, model_dir: str = "~/wscf/models/emotion2vec-base", device: str = "cpu") -> None:
        self.model_dir = resolve_model_dir(model_dir)
        self.device = device or "cpu"
        self._model: Any = None
        self._lock = threading.RLock()

    @property
    def loaded(self) -> bool:
        return self._model is not None

    def is_ready(self) -> bool:
        return model_dir_ready(self.model_dir, ("model.pt", "*.bin", "*.safetensors"))

    def load(self) -> Any:
        with self._lock:
            if self._model is not None:
                return self._model
            if not self.is_ready():
                raise EmotionNotReady("情绪模型目录不可用: %s" % self.model_dir)
            try:
                from funasr import AutoModel  # 延迟导入
            except Exception as exc:  # pragma: no cover
                raise EmotionNotReady("funasr 未安装: %s" % exc) from exc
            logger.info("加载 emotion2vec 模型: %s (device=%s)", self.model_dir, self.device)
            self._model = AutoModel(
                model=self.model_dir,
                device=self.device,
                disable_update=True,
                # 实测：显式 8 线程让单条情绪推理从 166ms 降到 110ms
                ncpu=8,
            )
            return self._model

    def infer(
        self,
        audio_path: Optional[str] = None,
        audio_bytes: Optional[bytes] = None,
    ) -> Dict[str, Any]:
        """返回 top-1 情绪及其分数；供证据链使用。"""
        if not audio_path and not audio_bytes:
            raise EmotionNotReady("未提供音频输入")
        model = self.load()
        tmp_path: Optional[str] = None
        try:
            if audio_path:
                source = str(audio_path)
            else:
                handle = tempfile.NamedTemporaryFile(delete=False, suffix=".wav")
                handle.write(audio_bytes or b"")
                handle.flush()
                handle.close()
                tmp_path = handle.name
                source = tmp_path
            with self._lock:
                result = model.generate(
                    input=source,
                    granularity="utterance",
                    extract_embedding=False,
                )
            return self._parse_result(result)
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    @staticmethod
    def _parse_result(result: Any) -> Dict[str, Any]:
        item: Dict[str, Any] = {}
        if isinstance(result, list) and result:
            item = result[0] if isinstance(result[0], dict) else {}
        elif isinstance(result, dict):
            item = result
        labels: List[str] = [str(x) for x in (item.get("labels") or [])]
        scores: List[float] = [float(x) for x in (item.get("scores") or [])]
        if not labels:
            return {"label": "unknown", "label_zh": _ZH_LABELS["unknown"], "score": 0.0,
                    "scores": {}, "ready": True}
        pairs = list(zip(labels, scores, strict=False)) if len(scores) == len(labels) else [(labels[0], 0.0)]
        normalized: Dict[str, float] = {}
        for raw_label, score in pairs:
            normalized[_normalize_label(raw_label)] = max(
                normalized.get(_normalize_label(raw_label), 0.0), float(score)
            )
        top_label = max(normalized.items(), key=lambda kv: kv[1])[0] if normalized else "unknown"
        return {
            "label": top_label,
            "label_zh": _ZH_LABELS.get(top_label, "未知"),
            "score": float(normalized.get(top_label, 0.0)),
            "scores": normalized,
            "ready": True,
        }


_EMOTION: Dict[str, EmotionTagger] = {}
_EMOTION_LOCK = threading.Lock()


def get_emotion(config: Any) -> EmotionTagger:
    """按配置返回进程内单例。"""
    key = "%s|%s" % (config.emotion.model_dir, config.emotion.device)
    with _EMOTION_LOCK:
        instance = _EMOTION.get(key)
        if instance is None:
            instance = EmotionTagger(
                model_dir=config.emotion.model_dir,
                device=config.emotion.device,
            )
            _EMOTION[key] = instance
        return instance
