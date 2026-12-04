"""向量适配器：CPU 上用 bge-m3 + FAISS 建立黑话语义检索。"""
from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from app.adapters import model_dir_ready

logger = logging.getLogger(__name__)

# 内置黑话词库（首版随代码预置，后续可由 /v1/rules 热更新）
DEFAULT_SLANG: List[Dict[str, Any]] = [
    {"term": "开饭", "meaning": "疑似集合动手或越狱行动暗语", "risk_dir": "none",
     "aliases": ["开饭了", "开饭吧"], "examples": ["今晚老地方见，都到齐点，开饭。",
                                                "老三说了，明天开饭，老规矩别出声。"]},
    {"term": "老地方", "meaning": "常用接头位置或监控死角", "risk_dir": "none",
     "aliases": ["老位子"], "examples": ["今晚老地方见，别让人看见。"]},
    {"term": "上山", "meaning": "疑似脱逃、越狱或集结暗语", "risk_dir": "none",
     "aliases": ["上山去"], "examples": ["后半夜上山，东西我都备好了，别声张。"]},
    {"term": "借书", "meaning": "疑似传递违禁品或串供暗语", "risk_dir": "none",
     "aliases": ["借本书"], "examples": ["下午借书，你放老地方。"]},
    {"term": "传纸条", "meaning": "疑似暗中传递信息", "risk_dir": "none",
     "aliases": ["递条子"], "examples": ["别说话，传纸条过去。"]},
    {"term": "老规矩", "meaning": "按既定暗号或分工行事", "risk_dir": "none",
     "aliases": [], "examples": ["明天开饭，老规矩别出声。"]},
    {"term": "号子", "meaning": "同监室人员或团伙指代", "risk_dir": "none",
     "aliases": ["号子里"], "examples": ["号子那边都安排好了。"]},
    {"term": "放风", "meaning": "借放风机会串联或传递物品", "risk_dir": "none",
     "aliases": ["放风时"], "examples": ["放风的时候把东西给他。"]},
    {"term": "走货", "meaning": "疑似私运违禁品", "risk_dir": "none",
     "aliases": ["带货"], "examples": ["今晚走货，别出声。"]},
    {"term": "换防", "meaning": "打探巡查空档", "risk_dir": "none",
     "aliases": ["换班"], "examples": ["换防之后再动。"]},
    {"term": "死角", "meaning": "规避监控的位置", "risk_dir": "none",
     "aliases": ["监控死角"], "examples": ["去死角说。"]},
    {"term": "见红", "meaning": "疑似暴力冲突暗语", "risk_dir": "assault",
     "aliases": [], "examples": ["今晚要见红。"]},
    {"term": "做掉", "meaning": "疑似袭击或加害暗语", "risk_dir": "assault",
     "aliases": ["做掉他"], "examples": ["找机会把他做掉。"]},
    {"term": "上路", "meaning": "疑似自杀或行刑暗语", "risk_dir": "suicide",
     "aliases": ["上路了"], "examples": ["我想上路了。"]},
    {"term": "解脱", "meaning": "疑似轻生念头", "risk_dir": "suicide",
     "aliases": [], "examples": ["死了就解脱了。"]},
    {"term": "见阎王", "meaning": "疑似致命威胁", "risk_dir": "assault",
     "aliases": ["见阎王爷"], "examples": ["我让你见阎王。"]},
]

_MODEL_ALIASES = ("bge-m3", "bge_m3", "bge-m3-flagembedding")

# 索引结构版本：2 = 编码文本纳入 note（使用时间与场景）。
# 旧索引（无此字段或值为 1）会被 _load_persisted 判定过期并重建。
INDEX_SCHEMA_VERSION = 2


class VectorNotReady(RuntimeError):
    """向量模型或索引不可用。"""


def resolve_model_dir(configured: str) -> str:
    expanded = os.path.expanduser(str(configured))
    if os.path.isdir(expanded):
        return expanded
    parent = os.path.dirname(expanded.rstrip("/")) or "."
    for alias in _MODEL_ALIASES:
        candidate = os.path.join(parent, alias)
        if os.path.isdir(candidate):
            return candidate
    return expanded


class SlangIndex:
    """bge-m3 编码 + FAISS 内积索引的黑话检索器。"""

    def __init__(
        self,
        model_dir: str = "~/wscf/models/bge-m3",
        index_dir: str = "data/faiss",
        device: str = "cpu",
        top_k: int = 5,
        semantic_gate: float = 0.82,
    ) -> None:
        self.model_dir = resolve_model_dir(model_dir)
        self.index_dir = Path(index_dir).expanduser()
        self.device = device or "cpu"
        self.top_k = max(1, int(top_k))
        self.semantic_gate = float(semantic_gate)
        self.index_path = self.index_dir / "slang.index"
        self.meta_path = self.index_dir / "slang_meta.json"
        self._model: Any = None
        self._index: Any = None
        self._entries: List[Dict[str, Any]] = []
        self._lock = threading.RLock()

    # ---------- 就绪与模型 ----------

    @property
    def loaded(self) -> bool:
        return self._model is not None and self._index is not None

    def is_ready(self) -> bool:
        """模型权重与索引目录都存在才算就绪；索引可现场重建。"""
        return model_dir_ready(
            self.model_dir, ("pytorch_model.bin", "model.safetensors", "*.bin", "*.safetensors")
        )

    def load_model(self) -> Any:
        with self._lock:
            if self._model is not None:
                return self._model
            if not model_dir_ready(
                self.model_dir,
                ("pytorch_model.bin", "model.safetensors", "*.bin", "*.safetensors"),
            ):
                raise VectorNotReady("bge-m3 模型目录不可用: %s" % self.model_dir)
            try:
                from FlagEmbedding import BGEM3FlagModel  # 延迟导入
            except Exception as exc:  # pragma: no cover
                raise VectorNotReady("FlagEmbedding 未安装: %s" % exc) from exc
            logger.info("加载 bge-m3 模型: %s (device=%s)", self.model_dir, self.device)
            self._model = BGEM3FlagModel(
                self.model_dir,
                use_fp16=False,
                device=self.device,
                normalize_embeddings=True,
            )
            return self._model

    def encode(self, texts: Sequence[str]) -> Any:
        """返回归一化后的稠密向量矩阵（numpy float32）。"""
        model = self.load_model()
        items = [str(t) for t in texts]
        if not items:
            raise VectorNotReady("编码输入为空")
        with self._lock:
            output = model.encode(
                items,
                batch_size=8,
                max_length=512,
                return_dense=True,
                return_sparse=False,
                return_colbert_vecs=False,
            )
        vectors = output["dense_vecs"] if isinstance(output, dict) else output
        import numpy as np  # 延迟导入

        matrix = np.asarray(vectors, dtype="float32")
        if matrix.ndim == 1:
            matrix = matrix.reshape(1, -1)
        norms = np.linalg.norm(matrix, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        return (matrix / norms).astype("float32")

    # ---------- 索引 ----------

    @staticmethod
    def _entry_text(entry: Dict[str, Any]) -> str:
        parts = [str(entry.get("term", "")), str(entry.get("meaning", ""))]
        parts.extend([str(item) for item in entry.get("aliases", []) or []])
        parts.extend([str(item) for item in entry.get("examples", []) or []])
        # note 存使用时间与场景（看板录入），纳入编码后参与语义检索。
        # 注意：exact 命中仍只看 term/aliases，note 只影响语义相似度。
        parts.append(str(entry.get("note", "")))
        return " ".join(part for part in parts if part)

    def prime(self, entries: Optional[List[Dict[str, Any]]]) -> None:
        """在索引尚未加载时，指定「重建索引的来源词条」。

        权威来源是 rules 表（民警录入的词在那里），FAISS 索引只是派生缓存。
        启动时先 prime，随后 ensure_index() 若发现持久化索引不可用，会用这里的
        词条重建，而不是回退到内置 DEFAULT_SLANG（否则民警录入的词会「消失」）。
        """
        if self._entries or not entries:
            return
        normalized = [self._normalize_entry(item) for item in entries if isinstance(item, dict)]
        if normalized:
            self._entries = normalized
            logger.info("黑话词条已从 rules 表预置 %d 条，作为索引重建来源", len(normalized))

    def build(self, entries: Optional[List[Dict[str, Any]]] = None, force: bool = False) -> None:
        """构建并持久化 FAISS 索引；默认从内置词库或已下发规则生成。"""
        with self._lock:
            if self.loaded and not force and entries is None:
                return
            source = entries if entries is not None else (self._entries or DEFAULT_SLANG)
            normalized = [self._normalize_entry(item) for item in source]
            if not normalized:
                raise VectorNotReady("黑话词库为空")
            import faiss  # 延迟导入
            import numpy as np

            matrix = self.encode([self._entry_text(item) for item in normalized])
            index = faiss.IndexFlatIP(matrix.shape[1])
            index.add(matrix)
            self.index_dir.mkdir(parents=True, exist_ok=True)
            faiss.write_index(index, str(self.index_path))
            meta = {
                "version": 1,
                "schema_version": INDEX_SCHEMA_VERSION,
                "model_dir": self.model_dir,
                "count": len(normalized),
                "entries": normalized,
            }
            self.meta_path.write_text(
                json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            self._index = index
            self._entries = normalized
            logger.info("黑话索引构建完成: %d 条", len(normalized))

    def _load_persisted(self) -> bool:
        if not self.index_path.is_file() or not self.meta_path.is_file():
            return False
        try:
            import faiss  # 延迟导入

            meta = json.loads(self.meta_path.read_text(encoding="utf-8"))
            entries = meta.get("entries") or []
            if not entries:
                return False
            # 无论版本是否匹配，先把已持久化的词条读进 self._entries：
            # 版本过期时 build() 以 self._entries 为源重建，避免民警录入的词
            # 回退成内置 DEFAULT_SLANG（那 16 条）。
            normalized = [self._normalize_entry(item) for item in entries]
            if int(meta.get("schema_version") or 1) != INDEX_SCHEMA_VERSION:
                self._entries = normalized
                logger.info(
                    "黑话索引结构版本过期（%s -> %s），用已存 %d 条词条重建",
                    meta.get("schema_version") or 1,
                    INDEX_SCHEMA_VERSION,
                    len(normalized),
                )
                return False
            index = faiss.read_index(str(self.index_path))
            if index.ntotal != len(entries):
                return False
            self._index = index
            self._entries = normalized
            return True
        except Exception as exc:  # 索引损坏则重建
            logger.warning("加载黑话索引失败，将重建: %s", exc)
            return False

    def ensure_index(self) -> None:
        with self._lock:
            if self.loaded:
                return
            if self._load_persisted():
                return
            self.build(force=True)

    def reload(self, entries: Optional[List[Dict[str, Any]]] = None) -> None:
        """规则热更新后重建索引。"""
        self.build(entries=entries, force=True)

    @staticmethod
    def _normalize_entry(entry: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "term": str(entry.get("term", "")),
            "meaning": str(entry.get("meaning", "")),
            "risk_dir": str(entry.get("risk_dir", "none")),
            "aliases": [str(x) for x in (entry.get("aliases") or [])],
            "examples": [str(x) for x in (entry.get("examples") or [])],
            "note": str(entry.get("note", "")),
        }

    # ---------- 检索 ----------

    def search(
        self,
        query: str,
        top_k: Optional[int] = None,
        threshold: Optional[float] = None,
        semantic_gate: Optional[float] = None,
    ) -> List[Dict[str, Any]]:
        """返回黑话候选；exact 表示原词直接出现，未出现时用较高语义阈值兜底。"""
        text = str(query or "").strip()
        if not text:
            return []
        self.ensure_index()
        import numpy as np

        matrix = self.encode([text])
        k = min(max(1, int(top_k or self.top_k)), len(self._entries))
        scores, indices = self._index.search(matrix, k)
        gate_value = self.semantic_gate if semantic_gate is None else float(semantic_gate)
        threshold_value = gate_value if threshold is None else float(threshold)
        matches: List[Dict[str, Any]] = []
        for score, idx in zip(scores[0], indices[0]):
            if idx < 0 or idx >= len(self._entries):
                continue
            entry = self._entries[int(idx)]
            exact = entry["term"] in text or any(alias in text for alias in entry["aliases"])
            similarity = float(score)
            if not exact and similarity < max(gate_value, threshold_value):
                continue
            matches.append(
                {
                    "term": entry["term"],
                    "meaning": entry["meaning"],
                    "risk_dir": entry["risk_dir"],
                    "note": entry["note"],
                    "score": similarity,
                    "exact": exact,
                }
            )
        matches.sort(key=lambda item: (item["exact"], item["score"]), reverse=True)
        return matches

    @property
    def entries(self) -> List[Dict[str, Any]]:
        self.ensure_index()
        return list(self._entries)


_VECTOR: Dict[str, SlangIndex] = {}
_VECTOR_LOCK = threading.Lock()


def get_vector(config: Any) -> SlangIndex:
    """按配置返回进程内单例。"""
    key = "%s|%s|%s" % (config.vector.model_dir, config.vector.index_dir, config.vector.device)
    with _VECTOR_LOCK:
        instance = _VECTOR.get(key)
        if instance is None:
            instance = SlangIndex(
                model_dir=config.vector.model_dir,
                index_dir=config.vector.index_dir,
                device=config.vector.device,
                top_k=config.vector.top_k,
                semantic_gate=config.vector.semantic_gate,
            )
            _VECTOR[key] = instance
        return instance
