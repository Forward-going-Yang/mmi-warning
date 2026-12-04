"""模型适配器包：LLM、ASR、情绪与向量模型的统一封装。"""
from __future__ import annotations

from pathlib import Path
from typing import Iterable, Optional


def model_dir_ready(path: str, weight_patterns: Optional[Iterable[str]] = None) -> bool:
    """判断本地模型目录是否可用；存在 .incomplete 文件时视为未下载完。"""
    root = Path(str(path)).expanduser()
    if not root.is_dir():
        return False
    patterns = list(weight_patterns or ("*.bin", "*.safetensors", "*.pt", "*.onnx"))
    for pattern in patterns:
        for candidate in root.glob(pattern):
            if candidate.is_file() and not candidate.name.endswith(".incomplete"):
                return True
    return False
