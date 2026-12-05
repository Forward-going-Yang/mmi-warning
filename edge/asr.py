"""边缘端实时转写（SenseVoice-Small，FunASR，CPU）。

设计：
- 懒加载模型（首次使用时加载，避免启动慢）；线程锁保护（边缘推理线程串行调用）；
- 输入是 float32 单声道 16k 采样，转临时 WAV 后交给 FunASR；
- 输出纯文本；失败返回 None 并记日志，绝不影响事件上报。
"""
from __future__ import annotations

import logging
import os
import re
import tempfile
import threading
from dataclasses import dataclass
from typing import Any, Optional

import numpy as np

logger = logging.getLogger(__name__)

_TAG_RE = re.compile(r"<\|[^|]*\|>")


@dataclass
class AsrConfig:
    enabled: bool = False
    model_dir: str = "~/wscf/models/SenseVoiceSmall"
    language: str = "zh"
    use_itn: bool = True


class AsrEngine:
    def __init__(self, config: AsrConfig) -> None:
        self.config = config
        self._model: Any = None
        self._lock = threading.Lock()
        self.last_error: Optional[str] = None

    @property
    def ready(self) -> bool:
        return self._model is not None

    def _ensure_model(self) -> Any:
        if self._model is not None:
            return self._model
        from funasr import AutoModel  # 延迟导入，未启用 ASR 时不加载 torch

        model_dir = os.path.expanduser(self.config.model_dir)
        self._model = AutoModel(model=model_dir, device="cpu", disable_update=True)
        logger.info("SenseVoice 已加载：%s", model_dir)
        return self._model

    def transcribe(self, samples: np.ndarray, sample_rate: int = 16000) -> Optional[str]:
        if samples is None or len(samples) == 0:
            return None
        try:
            import soundfile as sf
        except Exception as exc:  # pragma: no cover
            self.last_error = "soundfile 不可用: %s" % exc
            logger.warning(self.last_error)
            return None
        tmp_path = ""
        try:
            with self._lock:
                model = self._ensure_model()
                with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as handle:
                    tmp_path = handle.name
                sf.write(tmp_path, np.asarray(samples, dtype=np.float32), sample_rate, subtype="PCM_16")
                result = model.generate(
                    input=tmp_path,
                    language=self.config.language,
                    use_itn=bool(self.config.use_itn),
                )
            text = ""
            if isinstance(result, list) and result:
                text = str(result[0].get("text") or "")
            text = _TAG_RE.sub("", text).strip()
            self.last_error = None
            return text or None
        except Exception as exc:  # pragma: no cover - 模型/磁盘异常只降级
            self.last_error = str(exc)
            logger.warning("边缘转写失败: %s", exc)
            return None
        finally:
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
