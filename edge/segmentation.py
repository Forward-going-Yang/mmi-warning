"""能量/文本断句：把一条整句音频切成若干段，供中心判级逐段出线索。

合同依据：plan/判级口径统一与断句并发-总计划-2026-12-17.md §1.3
- 最小语音 0.3 s：孤立人声碎片短于该时长丢弃（不足 0.8 s 的停顿本就并入相邻段）；
- 最小静音 0.8 s：连续安静达到该时长才切段（不跨长静音合并）；
- 单段最长 12 s：达到上限强制切分（优先切在窗口内最安静的帧上）；
- 单段最长 80 字：ASR 文本超限时按标点切，找不到标点才按字数边界硬切；
- 每段带全局唯一 segment_id：node + base_ts + 序号 + 短哈希，一条音频可出多段。

设计约束：纯函数、纯 Python，不加载模型、不访问网络、不依赖 edge.config（避免
循环导入）；只有「波形 -> 能量帧」的便捷函数用到 numpy，且为延迟导入，纯文本
切分不需要 numpy。可直接在 ingest 收尾线程里同步调用，也可单测。

时间轴约定：split_frames 输出的 start_ms/end_ms 与输入 Frame 同一时间轴（ingest 用
0 起点的整句相对毫秒）；split_text 是纯文本，没有音频时间轴，输出的 start_ms/
end_ms 表示原文的字符下标（[start, end)），便于上层按比例映射回音频。
"""
from __future__ import annotations

import hashlib
import math
import re
from dataclasses import dataclass, fields
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

#: 与 edge.config.SAMPLE_RATE 一致；单独定义避免 segmentation 依赖 config（防循环导入）
DEFAULT_SAMPLE_RATE = 16000
#: 帧能量低于该值（dBFS）视为静音；与 ingest.silence_abs_db / trigger.silence_abs_db 默认一致
DEFAULT_SILENCE_DB = -40.0
_DB_FLOOR = -120.0
#: 强句末标点 / 弱停顿标点：文本超长时优先在标点后切
_STRONG_PUNCT = "。！？!?；;…\n"
_WEAK_PUNCT = "，,、：:"
_ALL_PUNCT = _STRONG_PUNCT + _WEAK_PUNCT
_SLUG_RE = re.compile(r"[^0-9A-Za-z_.-]+")


@dataclass
class SegmentationConfig:
    """断句参数（edge.yaml segmentation 段；字段名与合同一致）。

    默认值即合同 §1.3：0.3 s 最小语音、0.8 s 最小静音、12 s / 80 字上限。
    enabled 默认 True（合同要求真实生效）；关闭时 ingest 保持整句单段旧行为，
    便于现场一键回退。
    """

    enabled: bool = True
    min_speech_s: float = 0.3
    min_silence_s: float = 0.8
    max_segment_s: float = 12.0
    max_chars: int = 80
    mode: str = "punctuation"  # punctuation | fixed
    frame_ms: int = 30  # 能量帧长：与节点分片/触发帧同量级即可
    silence_db: float = DEFAULT_SILENCE_DB  # 帧能量静音阈值（dBFS）

    def to_dict(self) -> Dict[str, Any]:
        """可序列化快照（健康/日志/自检用，不含任何音频内容）。"""
        return {
            "enabled": bool(self.enabled),
            "min_speech_s": round(float(self.min_speech_s), 3),
            "min_silence_s": round(float(self.min_silence_s), 3),
            "max_segment_s": round(float(self.max_segment_s), 3),
            "max_chars": int(self.max_chars),
            "mode": str(self.mode),
            "frame_ms": int(self.frame_ms),
            "silence_db": round(float(self.silence_db), 2),
        }


@dataclass
class Frame:
    """一帧能量（可选附带该帧对应的 ASR 文本）。"""

    start_ms: int
    end_ms: int
    energy_db: float
    text: str = ""

    @property
    def duration_ms(self) -> int:
        """帧时长（毫秒）；非法区间返回 0。"""
        return max(0, int(self.end_ms) - int(self.start_ms))


@dataclass
class Segment:
    """一个语音段：segment_id 全局唯一，时间与输入帧同一时间轴。"""

    segment_id: str
    start_ms: int
    end_ms: int
    text: str = ""
    reason: str = ""

    @property
    def duration_ms(self) -> int:
        """段时长（毫秒）。"""
        return max(0, int(self.end_ms) - int(self.start_ms))

    def to_dict(self) -> Dict[str, Any]:
        """转成可直接 JSON 序列化的字典。"""
        return {
            "segment_id": str(self.segment_id),
            "start_ms": int(self.start_ms),
            "end_ms": int(self.end_ms),
            "duration_ms": self.duration_ms,
            "text": str(self.text),
            "reason": str(self.reason),
        }


def _coerce_config(cfg: Any) -> Any:
    """None -> 默认配置；dict -> SegmentationConfig；其它对象原样返回（鸭子类型）。"""
    if cfg is None:
        return SegmentationConfig()
    if isinstance(cfg, dict):
        allowed = {field.name for field in fields(SegmentationConfig)}
        return SegmentationConfig(**{key: value for key, value in cfg.items() if key in allowed})
    return cfg


def _config_number(cfg: Any, name: str) -> float:
    """读取数值型配置并拒绝 bool/非数值，非法值抛 ValueError。"""
    raw = getattr(cfg, name)
    if isinstance(raw, bool):
        raise ValueError("segmentation.%s 必须为数值: %r" % (name, raw))
    try:
        return float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError("segmentation.%s 必须为数值: %r" % (name, raw)) from exc


def validate_config(cfg: Any) -> None:
    """校验断句参数；非法值抛 ValueError（edge.config._validate 与切分入口共用）。"""
    if cfg is None:
        raise ValueError("segmentation 配置不能为空")
    if not isinstance(getattr(cfg, "enabled"), bool):
        raise ValueError("segmentation.enabled 必须为布尔值")
    min_speech = _config_number(cfg, "min_speech_s")
    if not (0.0 <= min_speech <= 10.0):
        raise ValueError("segmentation.min_speech_s 需在 0~10 秒之间: %s" % min_speech)
    min_silence = _config_number(cfg, "min_silence_s")
    if not (0.05 <= min_silence <= 30.0):
        raise ValueError("segmentation.min_silence_s 需在 0.05~30 秒之间: %s" % min_silence)
    max_segment = _config_number(cfg, "max_segment_s")
    if not (0.5 <= max_segment <= 120.0):
        raise ValueError("segmentation.max_segment_s 需在 0.5~120 秒之间: %s" % max_segment)
    if max_segment < min_speech:
        raise ValueError("segmentation.max_segment_s 不能小于 min_speech_s")
    raw_chars = getattr(cfg, "max_chars")
    if (
        isinstance(raw_chars, bool)
        or not isinstance(raw_chars, int)
        or not (1 <= raw_chars <= 1000)
    ):
        raise ValueError("segmentation.max_chars 需为 1~1000 的整数: %r" % (raw_chars,))
    if str(getattr(cfg, "mode")) not in ("punctuation", "fixed"):
        raise ValueError(
            "segmentation.mode 只能是 punctuation 或 fixed: %s" % (getattr(cfg, "mode"),)
        )
    raw_frame = getattr(cfg, "frame_ms")
    if (
        isinstance(raw_frame, bool)
        or not isinstance(raw_frame, int)
        or not (10 <= raw_frame <= 100)
    ):
        raise ValueError("segmentation.frame_ms 需为 10~100 的整数: %r" % (raw_frame,))
    silence_db = _config_number(cfg, "silence_db")
    if not (-120.0 <= silence_db <= -6.0):
        raise ValueError("segmentation.silence_db 需在 -120~-6 dBFS 之间: %s" % silence_db)


def make_segment_id(
    node_id: str = "",
    base_ts_ms: int = 0,
    index: int = 0,
    start_ms: int = 0,
    end_ms: int = 0,
    text: str = "",
) -> str:
    """生成可复现且段内唯一的 segment_id：node + base_ts + 段序号 + 内容短哈希。

    不再掺入进程内自增序号：同一音频 + 同一参数重跑（含进程重启）得到同一批 id，
    便于中心按 segment_id 做幂等/去重；同一批内由 index 保证不重复，
    跨批由 node_id + base_ts_ms（整句起点/时间戳）与内容摘要区分。
    """
    slug = _SLUG_RE.sub("-", str(node_id or "node")).strip("-")[:24] or "node"
    token = "%s|%d|%d|%d|%d|%s" % (
        slug, int(base_ts_ms), int(index), int(start_ms), int(end_ms), str(text)[:256]
    )
    digest = hashlib.sha1(token.encode("utf-8")).hexdigest()[:8]
    return "%s_%d_%02d_%s" % (slug, int(base_ts_ms), int(index), digest)


def _normalize_frames(frames: Iterable[Any]) -> List[Frame]:
    """过滤非法/空帧并按起始时间排序（不改写合法帧的数值）。"""
    items: List[Frame] = []
    for frame in frames or ():
        try:
            start = int(getattr(frame, "start_ms"))
            end = int(getattr(frame, "end_ms"))
            energy = float(getattr(frame, "energy_db"))
        except (AttributeError, TypeError, ValueError) as exc:
            raise TypeError(
                "frames 必须是 Frame 序列（含 start_ms/end_ms/energy_db）"
            ) from exc
        if end <= start:
            continue
        text = str(getattr(frame, "text", "") or "")
        items.append(Frame(start, end, energy, text))
    items.sort(key=lambda item: (item.start_ms, item.end_ms))
    return items


def _is_voiced(frame: Frame, silence_db: float) -> bool:
    """帧能量达到静音阈值以上视为有声。"""
    return float(frame.energy_db) >= float(silence_db)


def _trim_to_voiced(frames: Sequence[Frame], silence_db: float) -> List[Frame]:
    """裁掉首尾静音帧（保留内部短停顿），没有有声帧时返回空列表。"""
    first = -1
    last = -1
    for index, frame in enumerate(frames):
        if _is_voiced(frame, silence_db):
            if first < 0:
                first = index
            last = index
    if first < 0:
        return []
    return list(frames[first : last + 1])


def _speech_ms(frames: Sequence[Frame], silence_db: float) -> int:
    """一段帧里有声帧的累计时长（毫秒）。"""
    return sum(frame.duration_ms for frame in frames if _is_voiced(frame, silence_db))


def _preferred_cut_index(
    frames: Sequence[Frame],
    start_index: int,
    fit_end: int,
    cut_time_ms: float,
    silence_db: float,
    window_ms: float = 1000.0,
) -> int:
    """12 s 强切时在最后 window_ms 内优先切在最安静的帧前；没有静音帧则按上限切。

    返回下一段的起始帧下标（严格大于 start_index，避免死循环）。
    """
    low_ms = float(cut_time_ms) - float(window_ms)
    best: Optional[int] = None
    for index in range(start_index + 1, len(frames)):
        frame = frames[index]
        if index > fit_end:
            # 已经到了无法放进本段的第一帧：只能在它之前切
            if not _is_voiced(frame, silence_db) and frame.start_ms >= low_ms:
                best = index
            break
        if frame.start_ms < low_ms:
            continue
        if not _is_voiced(frame, silence_db):
            best = index  # 越靠后的静音帧越接近上限，优先取最后找到的（段更长）
    if best is not None and best > start_index:
        return best
    return max(start_index + 1, min(fit_end + 1, len(frames)))


def _split_by_max_duration(
    frames: Sequence[Frame], max_ms: int, silence_db: float
) -> List[List[Frame]]:
    """把超长语音 run 按 max_segment_s 硬切（尽量切在静音帧前）。"""
    if not frames:
        return []
    if frames[-1].end_ms - frames[0].start_ms <= max_ms:
        return [list(frames)]
    pieces: List[List[Frame]] = []
    start_index = 0
    total = len(frames)
    while start_index < total:
        piece_start_ms = frames[start_index].start_ms
        fit_end = start_index
        probe = start_index
        while probe < total and frames[probe].end_ms - piece_start_ms <= max_ms:
            fit_end = probe
            probe += 1
        if fit_end >= total - 1:
            pieces.append(list(frames[start_index:]))
            break
        cut_index = _preferred_cut_index(
            frames, start_index, fit_end, piece_start_ms + max_ms, silence_db
        )
        if cut_index <= start_index:
            cut_index = start_index + 1
        pieces.append(list(frames[start_index:cut_index]))
        start_index = cut_index
    return pieces


def _word_char(char: str) -> bool:
    """是否英文/数字词字符（中文 isalnum 为 True，用 isascii 排除）。"""
    return bool(char) and char.isascii() and (char.isalnum() or char == "_")


def _word_safe_cut(text: str, pos: int, limit: int) -> int:
    """把切点回退到英文/数字词边界，避免切在词中间；无边界时返回 limit。"""
    if limit >= len(text):
        return len(text)
    cut = max(pos + 1, int(limit))
    while cut > pos + 1 and _word_char(text[cut - 1]) and _word_char(text[cut]):
        cut -= 1
    return cut if cut > pos else max(pos + 1, int(limit))


def _punctuation_cut(text: str, pos: int, limit: int) -> Optional[int]:
    """在 (pos, limit] 内找最后一个标点后的切点；切出的段太短则放弃（改用硬切）。"""
    best: Optional[int] = None
    for index in range(min(limit, len(text)) - 1, pos - 1, -1):
        if text[index] in _ALL_PUNCT:
            best = index + 1
            break
    if best is None:
        return None
    budget = max(1, int(limit) - int(pos))
    if best - pos < max(4, budget // 4):
        return None
    return best


def _split_text_spans(text: str, cfg: Any) -> List[Tuple[int, int]]:
    """把超长文本切成 (char_start, char_end) 列表：mode=fixed 按字数，否则优先标点。"""
    max_chars = max(1, int(cfg.max_chars))
    total = len(text)
    if total <= max_chars:
        return [(0, total)] if total else []
    spans: List[Tuple[int, int]] = []
    pos = 0
    while pos < total:
        if total - pos <= max_chars:
            spans.append((pos, total))
            break
        limit = pos + max_chars
        if str(cfg.mode) == "fixed":
            cut = _word_safe_cut(text, pos, limit)
        else:
            cut = _punctuation_cut(text, pos, limit)
            if cut is None:
                cut = _word_safe_cut(text, pos, limit)
        if cut <= pos:
            cut = limit
        spans.append((pos, cut))
        pos = cut
    return spans


def _text_reason(chunk: str, cfg: Any) -> str:
    """文本段的切分原因：fixed / punctuation / max_chars。"""
    if str(cfg.mode) == "fixed":
        return "fixed"
    if chunk and chunk[-1] in _ALL_PUNCT:
        return "punctuation"
    return "max_chars"


def _build_segments(
    pieces: Sequence[Tuple[int, int, List[Frame], str]],
    cfg: Any,
    *,
    node_id: str,
    base_ts_ms: int,
) -> List[Segment]:
    """把时间片转成 Segment：若帧带 ASR 文本，超 max_chars 时按标点/字数再切。"""
    refined: List[Tuple[int, int, str, str]] = []
    for start_ms, end_ms, frames, reason in pieces:
        joined = "".join(str(frame.text or "") for frame in frames)
        if not joined:
            refined.append((int(start_ms), int(end_ms), "", str(reason)))
            continue
        spans = _split_text_spans(joined, cfg)
        if len(spans) <= 1:
            refined.append((int(start_ms), int(end_ms), joined, str(reason)))
            continue
        span_ms = max(1, int(end_ms) - int(start_ms))
        total_chars = len(joined)
        for index, (char_start, char_end) in enumerate(spans):
            piece_start = int(start_ms) + int(
                round(span_ms * char_start / float(total_chars))
            )
            if index == len(spans) - 1:
                piece_end = int(end_ms)
            else:
                piece_end = int(start_ms) + int(
                    round(span_ms * char_end / float(total_chars))
                )
            if piece_end <= piece_start:
                piece_end = piece_start + 1
            chunk = joined[char_start:char_end]
            refined.append((piece_start, piece_end, chunk, _text_reason(chunk, cfg)))
    segments: List[Segment] = []
    for index, (start_ms, end_ms, text, reason) in enumerate(refined):
        segments.append(
            Segment(
                segment_id=make_segment_id(node_id, base_ts_ms, index, start_ms, end_ms, text),
                start_ms=int(start_ms),
                end_ms=int(end_ms),
                text=text,
                reason=str(reason),
            )
        )
    return segments


def split_frames(
    frames: Iterable[Frame],
    cfg: Any = None,
    *,
    node_id: str = "",
    base_ts_ms: Optional[int] = None,
    stats: Optional[Dict[str, int]] = None,
) -> List[Segment]:
    """按能量帧切分语音段（主入口，纯函数）。

    规则：连续安静 >= min_silence_s 切段（更短的停顿并入同一段）；孤立有声碎片
    短于 min_speech_s 丢弃；单段超过 max_segment_s 强切；帧 text 超 max_chars 时
    再按标点/字数切分。返回段按时间升序，每段 segment_id 全局唯一。

    stats 可选：传入 dict 时写入 segments/dropped_short/silence_cuts/
    max_duration_cuts/text_cuts 计数（日志与测试用）。
    """
    config = _coerce_config(cfg)
    validate_config(config)
    items = _normalize_frames(frames)
    counters: Dict[str, int] = {
        "segments": 0,
        "dropped_short": 0,
        "silence_cuts": 0,
        "max_duration_cuts": 0,
        "text_cuts": 0,
    }
    if not items:
        if stats is not None:
            stats.update(counters)
        return []
    base_ts = int(base_ts_ms) if base_ts_ms is not None else int(items[0].start_ms)
    silence_db = float(config.silence_db)
    min_silence_ms = max(1, int(round(float(config.min_silence_s) * 1000.0)))
    min_speech_ms = max(0, int(round(float(config.min_speech_s) * 1000.0)))
    max_ms = max(1, int(round(float(config.max_segment_s) * 1000.0)))
    # 帧量化宽容差：语音首尾各有一帧会因含少量语音能量被判为有声，实测静音
    # 最多比真实值短约 2 帧（30 ms 帧下恰好 0.80 s 停顿常被测成 0.78 s）。
    # 加一帧宽容差，保证合同要求的 0.80 s 停顿必切，同时 0.75 s 及更短停顿仍合并。
    split_tolerance_ms = max(1, int(round(float(config.frame_ms))))
    pieces: List[Tuple[int, int, List[Frame], str]] = []
    current: List[Frame] = []
    last_voiced_end: Optional[int] = None
    dropped = 0

    def flush(reason: str) -> None:
        """收尾当前 run：丢碎片、超长硬切、裁静音后放入 pieces。"""
        nonlocal current, dropped
        run = current
        current = []
        if not run:
            return
        if _speech_ms(run, silence_db) < min_speech_ms:
            dropped += 1
            return
        sub_pieces = _split_by_max_duration(run, max_ms, silence_db)
        for position, piece in enumerate(sub_pieces):
            trimmed = _trim_to_voiced(piece, silence_db)
            if not trimmed:
                continue
            piece_speech = _speech_ms(trimmed, silence_db)
            if piece_speech < min_speech_ms:
                dropped += 1
                continue
            piece_reason = reason if position == len(sub_pieces) - 1 else "max_duration"
            pieces.append(
                (
                    int(trimmed[0].start_ms),
                    int(trimmed[-1].end_ms),
                    trimmed,
                    str(piece_reason),
                )
            )

    index = 0
    total = len(items)
    while index < total:
        frame = items[index]
        if _is_voiced(frame, silence_db):
            current.append(frame)
            last_voiced_end = int(frame.end_ms)
            index += 1
            continue
        probe = index
        while probe < total and not _is_voiced(items[probe], silence_db):
            probe += 1
        if not current:
            index = probe  # 句首/段间静音：直接跳过
            continue
        if probe >= total:
            flush("end")
            index = probe
            break
        gap_ms = int(items[probe].start_ms) - int(
            last_voiced_end if last_voiced_end is not None else items[probe].start_ms
        )
        if gap_ms + split_tolerance_ms >= min_silence_ms:
            flush("silence")
        else:
            current.extend(items[index:probe])  # 短停顿并入同一段
        index = probe
    if current:
        flush("end")
    segments = _build_segments(pieces, config, node_id=node_id, base_ts_ms=base_ts)
    counters["segments"] = len(segments)
    counters["dropped_short"] = dropped
    counters["silence_cuts"] = sum(1 for item in pieces if item[3] == "silence")
    counters["max_duration_cuts"] = sum(1 for item in pieces if item[3] == "max_duration")
    counters["text_cuts"] = sum(
        1 for segment in segments if segment.reason in ("punctuation", "max_chars", "fixed")
    )
    if stats is not None:
        stats.update(counters)
    return segments


def split_text(
    text: str,
    cfg: Any = None,
    *,
    node_id: str = "",
    base_ts_ms: int = 0,
) -> List[Segment]:
    """纯文本切分入口：超 max_chars 时按标点/字数边界切，不切在英文词中间。

    输出的 start_ms/end_ms 表示原文的字符下标（[start, end)），不是毫秒。
    """
    config = _coerce_config(cfg)
    validate_config(config)
    if not isinstance(text, str):
        raise TypeError("text 必须是字符串")
    if not text:
        return []
    spans = _split_text_spans(text, config)
    segments: List[Segment] = []
    for index, (char_start, char_end) in enumerate(spans):
        chunk = text[char_start:char_end]
        segments.append(
            Segment(
                segment_id=make_segment_id(
                    node_id, base_ts_ms, index, char_start, char_end, chunk
                ),
                start_ms=int(char_start),
                end_ms=int(char_end),
                text=chunk,
                reason=_text_reason(chunk, config),
            )
        )
    return segments


def frames_from_samples(
    samples: Any,
    cfg: Any = None,
    *,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    start_ms: int = 0,
) -> List[Frame]:
    """把 16 kHz 单声道 float32 波形按 frame_ms 切帧并计算 RMS 能量（dBFS）。"""
    config = _coerce_config(cfg)
    validate_config(config)
    import numpy as np  # 延迟导入：纯文本切分不依赖 numpy

    arr = np.asarray(samples, dtype=np.float32).reshape(-1)
    frame_samples = max(1, int(round(float(sample_rate) * int(config.frame_ms) / 1000.0)))
    frames: List[Frame] = []
    for offset in range(0, int(arr.size), frame_samples):
        chunk = arr[offset : offset + frame_samples]
        if chunk.size <= 0:
            break
        power = float(np.mean(np.square(chunk.astype(np.float64))))
        db = 10.0 * math.log10(power) if power > 1e-12 else _DB_FLOOR
        item_start = int(start_ms) + int(round(offset * 1000.0 / float(sample_rate)))
        item_end = int(start_ms) + int(
            round((offset + chunk.size) * 1000.0 / float(sample_rate))
        )
        frames.append(Frame(item_start, item_end, round(max(_DB_FLOOR, min(db, 0.0)), 2)))
    return frames


def split_samples(
    samples: Any,
    cfg: Any = None,
    *,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    start_ms: int = 0,
    node_id: str = "",
    base_ts_ms: Optional[int] = None,
    stats: Optional[Dict[str, int]] = None,
) -> List[Segment]:
    """便捷入口：波形 -> 能量帧 -> segments（ingest 用）。"""
    config = _coerce_config(cfg)
    frames = frames_from_samples(
        samples, config, sample_rate=int(sample_rate), start_ms=int(start_ms)
    )
    return split_frames(
        frames, config, node_id=node_id, base_ts_ms=base_ts_ms, stats=stats
    )


def samples_energy_db(samples: Any) -> float:
    """一段波形的整体 RMS 能量（dBFS），供逐段派发时写 meta.energy_db。"""
    import numpy as np

    arr = np.asarray(samples, dtype=np.float32).reshape(-1)
    if arr.size <= 0:
        return _DB_FLOOR
    power = float(np.mean(np.square(arr.astype(np.float64))))
    if power <= 1e-12:
        return _DB_FLOOR
    return round(max(_DB_FLOOR, min(10.0 * math.log10(power), 0.0)), 2)
