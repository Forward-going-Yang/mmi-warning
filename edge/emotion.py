"""边缘端情绪画像：个人基线偏离（纯 numpy DSP，与中心同一套算法）。

复用 app.emotion_baseline / app.emotion_profile，产出与中心 baseline_assessment
同构的字段，随事件上行；中心优先使用边缘结果，缺省时再本地计算（fallback）。
"""
from __future__ import annotations

import logging
import os
import threading
from dataclasses import dataclass
from typing import Any, Dict, Optional

import numpy as np

logger = logging.getLogger(__name__)

# 与 app/pipeline.py BASELINE_DIRECTION_WEIGHTS / THRESHOLD 保持一致
DIRECTION_WEIGHTS = {"f0_median": 0.5, "f0_iqr": 0.3, "rms_db_mean": 0.2}


@dataclass
class EmotionConfig:
    enabled: bool = False
    baseline_dir: str = ""  # 留空则用 app.emotion_store 默认（sy_data/emotion_baselines）
    direction_threshold: float = 2.0


def _direction(feature_z: Dict[str, float]) -> Optional[float]:
    if not feature_z:
        return None
    total = 0.0
    for name, weight in DIRECTION_WEIGHTS.items():
        try:
            total += float(feature_z.get(name) or 0.0) * weight
        except (TypeError, ValueError):
            continue
    return round(total, 3)


def _label(direction: Optional[float], level: str, threshold: float) -> str:
    if direction is None:
        return "未评估"
    if level not in ("warn", "alarm"):
        return "正常" if level == "ok" else "未评估"
    if direction >= threshold:
        return "亢奋"
    if direction <= -threshold:
        return "低落"
    return "正常"


def _unassessed(reason: str) -> Dict[str, Any]:
    """统一返回「未评估」四态之一（不再返回 None，保证大屏每条消息都有角标）。"""
    return {
        "usable": False,
        "reason": reason,
        "deviation": None,
        "direction": None,
        "label": "未评估",
        "level": "invalid",
        "top_features": [],
        "emotion_detail": None,
        "baseline_quality": None,
        "baseline_sample_count": 0,
        "source": "edge",
    }


class EmotionEngine:
    def __init__(self, config: EmotionConfig, node_id: str) -> None:
        self.config = config
        self.node_id = str(node_id or "")
        self._lock = threading.Lock()
        self.last_error: Optional[str] = None
        if config.baseline_dir:
            os.environ.setdefault("WSCF_EMOTION_BASELINE_DIR", os.path.expanduser(config.baseline_dir))

    def assess(self, samples: np.ndarray, sample_rate: int = 16000) -> Optional[Dict[str, Any]]:
        """返回与中心 baseline_assessment 同构的 dict；无基线/失败返回 None。"""
        try:
            import io

            import soundfile as sf

            from app import emotion_baseline as eb
            from app import emotion_profile as ep
            from app import emotion_store

            with self._lock:
                baseline = emotion_store.load_baseline(self.node_id)
                if not baseline:
                    self.last_error = "未建立基线"
                    return _unassessed("未建立基线")
                buffer = io.BytesIO()
                sf.write(buffer, np.asarray(samples, dtype=np.float32), sample_rate, format="WAV", subtype="PCM_16")
                features = eb.extract_features(wav_bytes=buffer.getvalue())
                if not features.get("usable"):
                    self.last_error = str(features.get("reason") or "质量门控未通过")
                    return _unassessed(self.last_error)
                scored = eb.score_features(features, baseline)
                feature_z = scored.get("feature_z") or {}
                direction = _direction(feature_z)
                level = str(scored.get("level") or "invalid")
                detail = None
                try:
                    detail = ep.build_detail(features, baseline, None)
                except Exception:
                    detail = None
                self.last_error = None
                return {
                    "usable": bool(scored.get("usable")),
                    "reason": str(scored.get("reason") or ""),
                    "deviation": scored.get("deviation"),
                    "direction": direction,
                    "label": _label(direction, level, float(self.config.direction_threshold)),
                    "level": level,
                    "top_features": list(scored.get("top_features") or []),
                    "emotion_detail": detail,
                    "baseline_quality": scored.get("baseline_quality"),
                    "baseline_sample_count": int(scored.get("baseline_sample_count") or 0),
                    "source": "edge",
                }
        except Exception as exc:  # pragma: no cover
            self.last_error = str(exc)
            logger.warning("边缘情绪计算失败: %s", exc)
            return _unassessed("计算失败")
