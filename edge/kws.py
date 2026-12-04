"""sherpa-onnx KeywordSpotter 流式封装：加载关键词文件，产出命中词与时间偏移。

适配 sherpa-onnx 2.0.3 实测 API：
- KeywordSpotter 只接受 keywords_file（没有 keywords=[...] 参数）；
- get_result() 返回 str，空串表示未命中；运行时只返回词，不返回后验分，
  因此 kws[].conf 取配置的标称置信度 default_conf（在事件 meta 中标注为估算）；
- 关键词文件每行是“拼音 token 序列 [@中文显示词]”，token 必须出现在模型
  tokens.txt 中（声母 + 带调韵母分开，如 j iù m ìng @救命）。本模块启动时会
  逐 token 校验，拼写错误在加载阶段即报错，而不是运行期静默不命中。

偏移说明：2.0.3 未导出逐词时间戳（timestamps() 实测为空），offset_ms 用
“检测帧累计时长 - detection_latency_ms” 估算，误差约一个模型 chunk（640 ms）。
"""
from __future__ import annotations

import logging
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np

logger = logging.getLogger(__name__)

SAMPLE_RATE = 16000


class KwsModelError(RuntimeError):
    """KWS 模型或关键词文件不可用。"""


@dataclass
class KeywordHit:
    word: str
    conf: float
    offset_ms: int


def _normalize_pinyin(text: str) -> str:
    """去掉空格/声调/数字，便于把模型输出与关键词文件做宽松比对。"""
    decomposed = unicodedata.normalize("NFD", str(text))
    stripped = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")
    return re.sub(r"[^0-9a-zA-Z]", "", stripped).lower()


def _tokens_of(pinyin: str) -> List[str]:
    return [token for token in str(pinyin).strip().split() if token]


class KeywordSpotterEngine:
    """流式关键词识别器；load() 一次加载，process() 可重复调用。"""

    def __init__(
        self,
        model_dir: str,
        keywords: str,
        model_prefix: str = "epoch-12-avg-2-chunk-16-left-64",
        int8: bool = False,
        provider: str = "cpu",
        num_threads: int = 2,
        keywords_score: float = 1.0,
        keywords_threshold: float = 0.25,
        max_active_paths: int = 4,
        num_trailing_blanks: int = 1,
        default_conf: float = 0.8,
        detection_latency_ms: int = 640,
        dedupe_ms: int = 1000,
        max_hits: int = 8,
        work_dir: Optional[str] = None,
        enabled: bool = True,
    ) -> None:
        self.model_dir = Path(model_dir).expanduser()
        self.keywords_path = Path(keywords).expanduser()
        self.model_prefix = str(model_prefix)
        self.int8 = bool(int8)
        self.provider = str(provider)
        self.num_threads = int(num_threads)
        self.keywords_score = float(keywords_score)
        self.keywords_threshold = float(keywords_threshold)
        self.max_active_paths = int(max_active_paths)
        self.num_trailing_blanks = int(num_trailing_blanks)
        self.default_conf = float(default_conf)
        self.detection_latency_ms = int(detection_latency_ms)
        self.dedupe_ms = int(dedupe_ms)
        self.max_hits = int(max_hits)
        self.work_dir = Path(work_dir).expanduser() if work_dir else self.keywords_path.parent
        self.enabled = bool(enabled)
        self.sample_rate = SAMPLE_RATE

        self._spotter = None
        self._keywords: List[Tuple[str, str]] = []  # (规范化拼音, 显示词)
        self._display_map: Dict[str, str] = {}
        self._normalized_map: Dict[str, str] = {}
        self._unknown_conf = round(max(0.0, self.default_conf * 0.7), 3)

    # ---------- 加载 ----------

    @property
    def loaded(self) -> bool:
        return self._spotter is not None

    @property
    def keywords(self) -> List[str]:
        return [display for _pinyin, display in self._keywords]

    def load(self) -> None:
        if not self.enabled:
            logger.info("KWS 已在配置中关闭")
            return
        if self._spotter is not None:
            return
        try:
            import sherpa_onnx  # 依赖缺失不阻塞 py_compile，运行期给出明确信息
        except Exception as exc:  # pragma: no cover
            raise KwsModelError(
                "缺少 sherpa-onnx，无法加载 KWS：%s（pip install --user sherpa-onnx）" % exc
            ) from exc

        tokens_path = self.model_dir / "tokens.txt"
        suffix = ".int8.onnx" if self.int8 else ".onnx"
        encoder = self.model_dir / ("encoder-%s%s" % (self.model_prefix, suffix))
        decoder = self.model_dir / ("decoder-%s%s" % (self.model_prefix, suffix))
        joiner = self.model_dir / ("joiner-%s%s" % (self.model_prefix, suffix))
        missing = [str(p) for p in (tokens_path, encoder, decoder, joiner) if not p.is_file()]
        if missing:
            raise KwsModelError(
                "KWS 模型文件缺失（model_dir=%s, prefix=%s, int8=%s）：\n  %s\n"
                "请检查 kws.model_dir 与 kws.model_prefix；模型目录应包含 tokens.txt 与 "
                "encoder/decoder/joiner-<prefix>[.int8].onnx"
                % (self.model_dir, self.model_prefix, self.int8, "\n  ".join(missing))
            )

        token_set = self._read_tokens(tokens_path)
        keyword_file = self._prepare_keywords_file(token_set)
        logger.info(
            "加载 KWS：model_dir=%s keywords=%s 条数=%d provider=%s threads=%d",
            self.model_dir,
            keyword_file,
            len(self._keywords),
            self.provider,
            self.num_threads,
        )
        try:
            self._spotter = sherpa_onnx.KeywordSpotter(
                tokens=str(tokens_path),
                encoder=str(encoder),
                decoder=str(decoder),
                joiner=str(joiner),
                keywords_file=str(keyword_file),
                num_threads=self.num_threads,
                provider=self.provider,
                keywords_score=self.keywords_score,
                keywords_threshold=self.keywords_threshold,
                max_active_paths=self.max_active_paths,
                num_trailing_blanks=self.num_trailing_blanks,
            )
        except TypeError as exc:
            raise KwsModelError(
                "KeywordSpotter 初始化失败（请确认 sherpa-onnx 2.0.3 API 与模型配置）：%s" % exc
            ) from exc
        logger.info("KWS 加载完成，关键词 %d 条", len(self._keywords))

    def _read_tokens(self, tokens_path: Path) -> set:
        token_set = set()
        try:
            with tokens_path.open("r", encoding="utf-8") as handle:
                for line in handle:
                    parts = line.strip().split()
                    if parts:
                        token_set.add(parts[0])
        except OSError as exc:
            raise KwsModelError("读取 tokens.txt 失败: %s" % exc) from exc
        if not token_set:
            raise KwsModelError("tokens.txt 为空: %s" % tokens_path)
        return token_set

    def _prepare_keywords_file(self, token_set: set) -> Path:
        """解析并校验关键词文件；有注释/空行时写一份过滤后的副本给 sherpa。"""
        if not self.keywords_path.is_file():
            raise KwsModelError("关键词文件不存在: %s" % self.keywords_path)
        try:
            raw_lines = self.keywords_path.read_text(encoding="utf-8").splitlines()
        except UnicodeDecodeError as exc:
            raise KwsModelError(
                "关键词文件必须为 UTF-8 编码: %s（%s）" % (self.keywords_path, exc)
            ) from exc

        keywords: List[Tuple[str, str]] = []
        cleaned_lines: List[str] = []
        dirty = False
        for line_no, line in enumerate(raw_lines, 1):
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                dirty = True
                continue
            if "@" in stripped:
                pinyin_part, display = stripped.split("@", 1)
            else:
                pinyin_part, display = stripped, stripped
            pinyin_part = pinyin_part.strip()
            display = display.strip() or pinyin_part
            tokens = _tokens_of(pinyin_part)
            if not tokens:
                raise KwsModelError("关键词文件第 %d 行缺少拼音 token：%r" % (line_no, line))
            bad_tokens = [token for token in tokens if token not in token_set]
            if bad_tokens:
                raise KwsModelError(
                    "关键词文件第 %d 行含非法拼音 token %s（显示词：%s）。\n"
                    "token 必须取自模型 tokens.txt（声母与带调韵母分开，如 j iù m ìng @救命）；"
                    "该模型用带调拼音而非 xiao3 数字声调格式。"
                    % (line_no, bad_tokens, display)
                )
            normalized = _normalize_pinyin(pinyin_part)
            keywords.append((normalized, display))
            cleaned_lines.append("%s @%s" % (" ".join(tokens), display))

        if len(keywords) < 1:
            raise KwsModelError("关键词文件为空或只有注释: %s" % self.keywords_path)
        if len(keywords) > 500:
            raise KwsModelError("关键词数量 %d 过多（上限 500）: %s" % (len(keywords), self.keywords_path))

        self._keywords = keywords
        self._display_map = {}
        self._normalized_map = {}
        for normalized, display in keywords:
            self._display_map[display] = display
            self._normalized_map.setdefault(normalized, display)
            self._normalized_map.setdefault(_normalize_pinyin(display), display)
        if len(keywords) < 10:
            logger.warning("关键词仅 %d 条，建议至少 10 条（见 config/keywords.zh.txt）", len(keywords))

        if not dirty:
            return self.keywords_path
        try:
            self.work_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise KwsModelError("无法创建关键词工作目录 %s: %s" % (self.work_dir, exc)) from exc
        prepared = self.work_dir / "keywords.prepared.txt"
        try:
            prepared.write_text("\n".join(cleaned_lines) + "\n", encoding="utf-8")
        except OSError as exc:
            raise KwsModelError("写入过滤后关键词文件失败: %s" % exc) from exc
        logger.info("关键词文件含注释/空行，已生成过滤副本: %s", prepared)
        return prepared

    # ---------- 推理 ----------

    def _resolve_word(self, raw: str) -> str:
        text = raw.strip()
        if text in self._display_map:
            return self._display_map[text]
        normalized = _normalize_pinyin(text)
        if normalized in self._normalized_map:
            return self._normalized_map[normalized]
        # 模型输出既不是显示词也不是已知拼音序列时，保留原文（截断防止异常长串）
        logger.warning("KWS 输出未在关键词表中登记，按原文上报: %r", text[:64])
        return text[:32]

    def _conf_for(self, word: str) -> float:
        # 2.0.3 不返回后验分：登记词取标称值，未知输出取更低标称值
        return self.default_conf if word in self._display_map else self._unknown_conf

    def process(self, samples: np.ndarray, start_ms: Optional[int] = None) -> List[KeywordHit]:
        """对一段 float32 16 kHz 音频做流式 KWS，返回命中列表（可能为空）。"""
        del start_ms  # 偏移相对片段起点，调用方负责把 offset_ms 用于事件
        if not self.enabled or self._spotter is None:
            return []
        audio = np.asarray(samples, dtype=np.float32)
        if audio.ndim != 1 or audio.size == 0:
            return []
        stream = self._spotter.create_stream()
        step = max(1, int(self.sample_rate * 0.1))  # 100 ms 一送，检测粒度约 100 ms
        hits: List[KeywordHit] = []
        last_hit_at: Dict[str, int] = {}
        fed = 0
        try:
            for offset_samples in range(0, len(audio), step):
                chunk = np.ascontiguousarray(audio[offset_samples : offset_samples + step], dtype=np.float32)
                if chunk.size == 0:
                    break
                stream.accept_waveform(self.sample_rate, chunk)
                fed += chunk.size
                while self._spotter.is_ready(stream):
                    self._spotter.decode_stream(stream)
                    raw = self._spotter.get_result(stream)
                    if not isinstance(raw, str):
                        raw = str(getattr(raw, "keyword", "") or "")
                    raw = raw.strip()
                    if not raw:
                        continue
                    word = self._resolve_word(raw)
                    fed_ms = int(round(fed * 1000.0 / self.sample_rate))
                    offset_ms = max(0, fed_ms - self.detection_latency_ms)
                    self._spotter.reset_stream(stream)
                    previous = last_hit_at.get(word)
                    if previous is not None and offset_ms - previous < self.dedupe_ms:
                        continue
                    last_hit_at[word] = offset_ms
                    conf = round(self._conf_for(word), 3)
                    hits.append(KeywordHit(word=word, conf=conf, offset_ms=int(offset_ms)))
                    logger.info("KWS 命中: %s offset≈%d ms conf=%.2f", word, offset_ms, conf)
                    if len(hits) >= self.max_hits:
                        return hits
        except Exception as exc:  # 单片段解码异常不应让服务退出
            logger.warning("KWS 解码异常，本片段返回已有命中: %s", exc)
        return hits

    def describe(self) -> Dict[str, object]:
        """--selftest 展示用信息。"""
        return {
            "enabled": self.enabled,
            "loaded": self.loaded,
            "model_dir": str(self.model_dir),
            "keywords_file": str(self.keywords_path),
            "keywords": len(self._keywords),
            "threshold": self.keywords_threshold,
            "provider": self.provider,
        }
