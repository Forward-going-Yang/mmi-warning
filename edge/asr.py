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
import time
from dataclasses import dataclass
from typing import Any, Optional

import numpy as np

logger = logging.getLogger(__name__)

_TAG_RE = re.compile(r"<\|[^|]*\|>")

# ===== 链路时延打点开关（speed-latency，2026-12-08）=====
# 环境变量优先（便于临时排查，无需改配置）；其次看传入的 config.latency_trace。
# edge.yaml 的 ingress 侧开关是 log.latency_trace，edge/config.py 会把它传播到 AsrConfig。
LATENCY_TRACE_ENV = "WSCF_LATENCY_TRACE"
_TRACE_TRUE = ("1", "true", "yes", "on")
_TRACE_FALSE = ("0", "false", "no", "off")


def latency_trace_env() -> Optional[bool]:
    """读取 WSCF_LATENCY_TRACE：True/False；未配置或无法识别时返回 None。"""
    raw = str(os.environ.get(LATENCY_TRACE_ENV) or "").strip().lower()
    if raw in _TRACE_TRUE:
        return True
    if raw in _TRACE_FALSE:
        return False
    return None


def latency_trace_enabled(config: Any = None) -> bool:
    """时延打点是否打开：环境变量 > config.latency_trace（AsrConfig / LogConfig 同名字段）。"""
    env_flag = latency_trace_env()
    if env_flag is not None:
        return env_flag
    return bool(getattr(config, "latency_trace", False))


@dataclass
class AsrConfig:
    enabled: bool = False
    model_dir: str = "~/wscf/models/SenseVoiceSmall"
    language: str = "zh"
    use_itn: bool = True
    # 时延打点：由 edge/config.py 按 log.latency_trace 传播；也可用 WSCF_LATENCY_TRACE=1。
    latency_trace: bool = False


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
        trace = latency_trace_enabled(self.config)
        audio_ms = float(len(samples) * 1000.0 / float(sample_rate or 16000))
        queued_at = time.monotonic()
        if trace:
            # 只打点音频时长/采样率，绝不打印音频内容或转写文本。
            logger.info(
                "LATENCY stage=edge_asr_start audio_ms=%.1f sr=%s", audio_ms, sample_rate
            )
        try:
            import soundfile as sf
        except Exception as exc:  # pragma: no cover
            self.last_error = "soundfile 不可用: %s" % exc
            logger.warning(self.last_error)
            return None
        tmp_path = ""
        try:
            with self._lock:
                lock_wait_ms = (time.monotonic() - queued_at) * 1000.0
                model = self._ensure_model()
                with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as handle:
                    tmp_path = handle.name
                infer_started = time.monotonic()
                sf.write(tmp_path, np.asarray(samples, dtype=np.float32), sample_rate, subtype="PCM_16")
                result = model.generate(
                    input=tmp_path,
                    language=self.config.language,
                    use_itn=bool(self.config.use_itn),
                )
                infer_ms = (time.monotonic() - infer_started) * 1000.0
            text = ""
            if isinstance(result, list) and result:
                text = str(result[0].get("text") or "")
            text = _TAG_RE.sub("", text).strip()
            self.last_error = None
            if trace:
                # infer_ms 含临时 WAV 写盘 + 模型推理；lock_wait_ms 是等串行锁的排队时间。
                logger.info(
                    "LATENCY stage=edge_asr_end audio_ms=%.1f infer_ms=%.1f "
                    "lock_wait_ms=%.1f total_ms=%.1f chars=%d ok=%s",
                    audio_ms,
                    infer_ms,
                    lock_wait_ms,
                    (time.monotonic() - queued_at) * 1000.0,
                    len(text),
                    bool(text),
                )
            return text or None
        except Exception as exc:  # pragma: no cover - 模型/磁盘异常只降级
            self.last_error = str(exc)
            logger.warning("边缘转写失败: %s", exc)
            if trace:
                logger.info(
                    "LATENCY stage=edge_asr_error audio_ms=%.1f elapsed_ms=%.1f error=%s",
                    audio_ms,
                    (time.monotonic() - queued_at) * 1000.0,
                    type(exc).__name__,
                )
            return None
        finally:
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
