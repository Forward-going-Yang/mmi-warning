"""ASR 适配器：CPU 上用 FunASR AutoModel 加载 SenseVoice-Small 做整句转写。"""
from __future__ import annotations

import logging
import os
import re
import tempfile
import threading
from typing import Any, Dict, Optional, Union

from app.adapters import model_dir_ready

logger = logging.getLogger(__name__)

_TAG_RE = re.compile(r"<\|([^|>]*)\|>")
_EMOTION_TAGS = {
    "HAPPY": "happy",
    "SAD": "sad",
    "ANGRY": "angry",
    "NEUTRAL": "neutral",
    "FEARFUL": "fearful",
    "DISGUSTED": "disgusted",
    "SURPRISED": "surprised",
    "EMO_UNKNOWN": "unknown",
}
_MODEL_ALIASES = ("SenseVoiceSmall", "sensevoice-small", "sensevoice")


class ASRNotReady(RuntimeError):
    """ASR 模型不可用。"""


def resolve_model_dir(configured: str) -> str:
    """容忍任务书旧路径与远程实际目录名差异。"""
    expanded = os.path.expanduser(str(configured))
    if os.path.isdir(expanded):
        return expanded
    parent = os.path.dirname(expanded.rstrip("/")) or "."
    for alias in _MODEL_ALIASES:
        candidate = os.path.join(parent, alias)
        if os.path.isdir(candidate):
            return candidate
    return expanded


class SenseVoiceASR:
    """SenseVoice-Small 整句转写封装；模型懒加载，推理串行。"""

    def __init__(
        self,
        model_dir: str = "~/wscf/models/SenseVoiceSmall",
        device: str = "cpu",
        language: str = "zh",
        use_itn: bool = True,
    ) -> None:
        self.model_dir = resolve_model_dir(model_dir)
        self.device = device or "cpu"
        self.language = language or "zh"
        self.use_itn = bool(use_itn)
        self._model: Any = None
        self._lock = threading.RLock()

    @property
    def loaded(self) -> bool:
        return self._model is not None

    def is_ready(self) -> bool:
        """只检查模型目录，不触发加载（供 /v1/health 使用）。"""
        return model_dir_ready(self.model_dir, ("model.pt", "*.bin", "*.safetensors"))

    def load(self) -> Any:
        """加载 FunASR AutoModel（CPU）。"""
        with self._lock:
            if self._model is not None:
                return self._model
            if not self.is_ready():
                raise ASRNotReady("SenseVoice 模型目录不可用: %s" % self.model_dir)
            try:
                from funasr import AutoModel  # 延迟导入，避免无依赖环境 import 失败
            except Exception as exc:  # pragma: no cover - 依赖缺失
                raise ASRNotReady("funasr 未安装: %s" % exc) from exc
            logger.info("加载 SenseVoice 模型: %s (device=%s)", self.model_dir, self.device)
            self._model = AutoModel(
                model=self.model_dir,
                device=self.device,
                disable_update=True,
                # 实测（2026-11-26）：funasr 默认锁 4 线程，显式给 8 线程可让单条转写
                # 从 112ms 降到 88ms；再往上（12/16）因 P/E 核混布反而劣化。
                ncpu=8,
            )
            return self._model

    def transcribe(
        self,
        audio_path: Optional[str] = None,
        audio_bytes: Optional[bytes] = None,
        sample_rate: int = 16000,
        language: Optional[str] = None,
    ) -> Dict[str, Any]:
        """转写单个切片，返回 text 与原始标签信息。"""
        if not audio_path and not audio_bytes:
            raise ASRNotReady("未提供音频输入")
        model = self.load()
        lang = language or self.language
        tmp_path: Optional[str] = None
        try:
            if audio_path:
                source = str(audio_path)
            else:
                suffix = ".wav"
                handle = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
                handle.write(audio_bytes or b"")
                handle.flush()
                handle.close()
                tmp_path = handle.name
                source = tmp_path
            with self._lock:
                result = model.generate(
                    input=source,
                    cache={},
                    language=lang,
                    use_itn=self.use_itn,
                    batch_size_s=60,
                    merge_vad=False,
                    merge_length_s=15,
                )
            return self._parse_result(result, source)
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    @staticmethod
    def _parse_result(result: Any, source: str) -> Dict[str, Any]:
        item: Dict[str, Any] = {}
        if isinstance(result, list) and result:
            item = result[0] if isinstance(result[0], dict) else {"text": str(result[0])}
        elif isinstance(result, dict):
            item = result
        raw_text = str(item.get("text", "") or "")
        tags = _TAG_RE.findall(raw_text)
        text = _TAG_RE.sub("", raw_text).strip()
        lang_tag = ""
        emotion_tag = "unknown"
        for tag in tags:
            upper = str(tag).upper()
            if upper in _EMOTION_TAGS:
                emotion_tag = _EMOTION_TAGS[upper]
            elif upper in {"ZH", "EN", "JA", "KO", "YUE"}:
                lang_tag = upper.lower()
        return {
            "text": text,
            "text_raw": raw_text,
            "lang": lang_tag,
            "emotion_tag": emotion_tag,
            "source": source,
            "tags": tags,
        }


_ASR: Dict[str, SenseVoiceASR] = {}
_ASR_LOCK = threading.Lock()


def get_asr(config: Any) -> SenseVoiceASR:
    """按配置返回进程内单例。"""
    key = "%s|%s" % (config.asr.model_dir, config.asr.device)
    with _ASR_LOCK:
        instance = _ASR.get(key)
        if instance is None:
            instance = SenseVoiceASR(
                model_dir=config.asr.model_dir,
                device=config.asr.device,
                language=config.asr.language,
                use_itn=config.asr.use_itn,
            )
            _ASR[key] = instance
        return instance
