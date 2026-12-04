"""四维情绪画像：在「个人基线偏离」之上再落一层可解释的四指标与情绪倾向。

设计说明
--------
- 底层特征与基线完全复用 app/emotion_baseline.py（同一套 12 项特征、同一个 robust z、
  同一套质量门控），本模块不重新实现 DSP，只做两件事：
  1) 把零散特征归并成用户关心的四维：音高 / 语速 / 音量 / 语调；
  2) 按「个人基线 + 四维偏离方向」给出情绪倾向（愤怒 / 喜悦 / 悲伤 / 焦虑 / 平静）。
- 输出仍然是「倾向」，不是结论：声学上 愤怒 与 喜悦 高度重叠，
  两者只能靠尾音趋势（上扬 → 更像喜悦）与文本语义区分。
- 全模块只依赖 numpy（emotion_baseline 已依赖），纯 CPU，单段几十毫秒。

对外 API
--------
build_profile(features, baseline) -> dict
    features: emotion_baseline.extract_features 的返回
    baseline: emotion_baseline.build_baseline 的返回
    返回 {usable, reason, dims{...}, component_z{...}, baseline_quality, ...}

classify_emotion(profile, tail_trend=None) -> dict
    返回 {primary, confidence, ranking[], ambiguous[], needs_text, notes[], evidence{}}

estimate_tail_trend(wav_path) -> dict | None
    估算「尾音趋势」：结尾有声段基频相对前段的升降（Hz）。用于 愤怒/喜悦 二选一。

format_report(profile, classification) -> str
    把上面两个结果排成给人看的中文报告。
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

from app import emotion_baseline as eb

__all__ = [
    "DIMENSION_SPECS",
    "EMOTION_RULES",
    "DIMENSION_LABELS",
    "LEVEL_UP",
    "LEVEL_DOWN",
    "LEVEL_FLAT",
    "build_profile",
    "build_detail",
    "classify_emotion",
    "estimate_tail_trend",
    "format_report",
]

# ---------------------------------------------------------------------------
# 四维定义：每一维由哪些底层特征合成（权重带符号，正=该维升高）
# ---------------------------------------------------------------------------

DIMENSION_SPECS: Dict[str, Dict[str, Any]] = {
    "pitch": {
        "label": "音高 Pitch",
        "unit": "Hz",
        "components": {"f0_median": 1.0},
        "from_feature": "f0_median",
    },
    "rate": {
        # 语速维只表达「快慢」；停顿多少是焦虑的独立证据（见 EMOTION_RULES["焦虑"]["extra"]），
        # 若在这里给 pause 大权重，会出现「音节率 +17% 却显示语速降低」的自相矛盾。
        "label": "语速 Rate",
        "unit": "音节/秒",
        "components": {"syllable_rate": 0.85, "pause_ratio": -0.15},
        "from_feature": "syllable_rate",
    },
    "loudness": {
        "label": "音量 Loudness",
        "unit": "dB",
        "components": {"rms_db_mean": 1.0},
        "from_feature": "rms_db_mean",
    },
    "intonation": {
        "label": "语调 Intonation",
        "unit": "Hz",
        "components": {"f0_iqr": 0.5, "f0_std": 0.3, "rms_db_std": 0.2},
        "from_feature": "f0_iqr",
    },
}

DIMENSION_LABELS = {key: spec["label"] for key, spec in DIMENSION_SPECS.items()}

#: 四维标签：|z| < FLAT 记「接近基准」，< STRONG 记「升高/降低」，否则「显著…」
#: 2026-12-04：F0/音量的尺度下限（5Hz、0.5dB）会让 ±3% 的日常波动算出 0.6~0.8σ，
#: 所以「接近基准」的门槛提到 1.0，「显著」提到 2.5。
LEVEL_FLAT = 1.0
LEVEL_STRONG = 2.5
LEVEL_UP = "升高"
LEVEL_DOWN = "降低"
LEVEL_NEAR = "接近基准"

# ---------------------------------------------------------------------------
# 情绪规则表：与用户给的表格一一对应
#   sign: +1 = 该维应升高/增大/加快；-1 = 应降低/减弱/减慢；0 = 不敏感（可能升也可能降）
#   weight: 该维对该情绪的区分力
# 焦虑额外看 pause_ratio（多停顿）与 f0_std（起伏不定），所以单列 components。
# ---------------------------------------------------------------------------

EMOTION_RULES: Dict[str, Dict[str, Any]] = {
    "愤怒": {
        "dims": {"pitch": +1.0, "rate": +0.7, "loudness": +0.8, "intonation": +1.0},
        "extra": {},
        "note": "音高显著升高、语速加快、音量增大、语调起伏剧烈",
    },
    "喜悦": {
        "dims": {"pitch": +0.8, "rate": +0.7, "loudness": +0.8, "intonation": +0.7},
        "extra": {},
        "note": "音高升高、语速加快、音量增大、起伏较大且尾音上扬",
    },
    "悲伤": {
        "dims": {"pitch": -1.0, "rate": -0.8, "loudness": -1.0, "intonation": -0.8},
        "extra": {},
        "note": "音高降低、语速减慢、音量减弱、语调平缓尾音下沉",
    },
    "焦虑": {
        "dims": {"pitch": +0.7, "rate": +1.0, "loudness": 0.0, "intonation": +0.8},
        "extra": {"pause_ratio": +0.6, "f0_std": +0.5},
        "note": "语速显著加快、停顿增多、语调起伏不定",
    },
    "平静": {
        "dims": {"pitch": 0.0, "rate": 0.0, "loudness": 0.0, "intonation": 0.0},
        "extra": {},
        "note": "各维接近个人基准线",
    },
}

#: 高能激活里最容易混的两类
CONFUSABLE_PAIRS: Tuple[Tuple[str, str], ...] = (("愤怒", "喜悦"), ("焦虑", "愤怒"))


def _finite(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


def _component_z(features: Dict[str, Any], baseline: Dict[str, Any]) -> Dict[str, float]:
    """用基线里的 (median, mad) 算逐特征稳健 z，尺度下限与 emotion_baseline 一致。"""
    stats = (baseline or {}).get("feature_stats") or {}
    result: Dict[str, float] = {}
    for name, stat in stats.items():
        if not isinstance(stat, dict):
            continue
        value = _finite(features.get(name))
        median = _finite(stat.get("median"))
        if value is None or median is None:
            continue
        raw_scale = _finite(stat.get("mad"))
        floor = eb.FEATURE_SCALE_FLOORS.get(name, eb.MIN_ROBUST_SCALE)
        scale = max(abs(raw_scale), floor) if raw_scale is not None else floor
        if scale <= 0:
            scale = floor
        z = (value - median) / scale
        if math.isfinite(z):
            result[name] = round(float(z), 3)
    return result


def _dimension_z(component_z: Dict[str, float], components: Dict[str, float]) -> Optional[float]:
    total = 0.0
    weight_total = 0.0
    for name, weight in components.items():
        z = component_z.get(name)
        if z is None:
            continue
        # 单特征 z 先截到 ±4：一个极端特征（如长停顿）不应把整维的符号拽反
        total += weight * max(-4.0, min(4.0, z))
        weight_total += abs(weight)
    if weight_total <= 0:
        return None
    return round(total / weight_total, 3)


def _level_label(z: Optional[float]) -> str:
    if z is None:
        return "无数据"
    if abs(z) < LEVEL_FLAT:
        return LEVEL_NEAR
    word = LEVEL_UP if z > 0 else LEVEL_DOWN
    if abs(z) >= LEVEL_STRONG:
        return "显著" + word
    return word


def build_profile(features: Dict[str, Any], baseline: Dict[str, Any]) -> Dict[str, Any]:
    """把一段特征与个人基线比较，产出四维画像。

    返回
    ----
    usable: 是否可解释（质量门控 + 基线可用）
    dims: {dim: {z, level, value, baseline, change, change_text}}
    component_z: 逐特征 z（诊断用）
    """
    if not isinstance(features, dict):
        raise ValueError("features 必须是 dict")
    if not isinstance(baseline, dict):
        raise ValueError("baseline 必须是 dict")

    quality = str(baseline.get("quality") or "insufficient")
    sample_count = int(_finite(baseline.get("sample_count")) or 0)
    usable = bool(features.get("usable", True))
    reason = str(features.get("reason") or "") or None
    if not usable:
        return {
            "usable": False,
            "reason": reason or "质量门控未通过",
            "dims": {},
            "component_z": {},
            "baseline_quality": quality,
            "baseline_sample_count": sample_count,
        }
    if not (baseline.get("feature_stats") or {}):
        return {
            "usable": False,
            "reason": "基线缺少 feature_stats（先采集基准线）",
            "dims": {},
            "component_z": {},
            "baseline_quality": quality,
            "baseline_sample_count": sample_count,
        }

    component_z = _component_z(features, baseline)
    stats = baseline.get("feature_stats") or {}
    dims: Dict[str, Dict[str, Any]] = {}
    for key, spec in DIMENSION_SPECS.items():
        z = _dimension_z(component_z, spec["components"])
        from_feature = spec["from_feature"]
        value = _finite(features.get(from_feature))
        base_value = _finite((stats.get(from_feature) or {}).get("median"))
        change = None
        change_text = "—"
        if value is not None and base_value is not None:
            if spec["unit"] == "dB":
                change = round(value - base_value, 2)
                change_text = "%+0.1f dB" % change
            elif base_value > 0:
                pct = (value - base_value) / base_value * 100.0
                change = round(pct, 1)
                change_text = "%+0.1f%%" % pct
        dims[key] = {
            "z": z,
            "level": _level_label(z),
            "value": value,
            "baseline": base_value,
            "unit": spec["unit"],
            "change": change,
            "change_text": change_text,
            "label": spec["label"],
        }

    usable = all(item["z"] is not None for item in dims.values()) and quality == "ok"
    if quality != "ok":
        reason = "基线样本不足（sample_count=%d），结果只作参考" % sample_count

    # 与主链路（emotion_baseline.score_features）同口径的整体偏离分：top3 |z| 均值
    scored = {
        name: value
        for name, value in component_z.items()
        if name not in eb.SCORING_EXCLUDED_FEATURES
    }
    top = sorted(scored.items(), key=lambda pair: abs(pair[1]), reverse=True)[:3]
    deviation = round(float(np.mean([abs(z) for _, z in top])), 3) if top else None
    if deviation is None:
        level = "invalid"
    elif deviation >= eb.DEFAULT_ALARM_THRESHOLD:
        level = "alarm"
    elif deviation >= eb.DEFAULT_WARN_THRESHOLD:
        level = "warn"
    else:
        level = "normal"

    return {
        "usable": bool(usable),
        "reason": reason,
        "dims": dims,
        "component_z": component_z,
        "deviation": deviation,
        "level": level,
        "baseline_quality": quality,
        "baseline_sample_count": sample_count,
    }


# ---------------------------------------------------------------------------
# 情绪倾向
# ---------------------------------------------------------------------------


def _fit(z: Optional[float], sign: float) -> float:
    """单个维度对某情绪的匹配度：方向对得越多、幅度越大越接近 1；方向相反为 0。"""
    if z is None:
        return 0.0
    if sign == 0:
        # 该维对这条规则不敏感（如焦虑时音量可大可小）：给中性分，不奖不罚
        return 0.6
    aligned = z * sign
    if aligned <= 0:
        return 0.0
    return min(1.0, aligned / 1.5)


def _state_score(
    state: str,
    dims: Dict[str, Dict[str, Any]],
    component_z: Dict[str, float],
) -> float:
    rule = EMOTION_RULES[state]
    total = 0.0
    weight_total = 0.0
    for key, weight in rule["dims"].items():
        z = (dims.get(key) or {}).get("z")
        fit = _fit(z, weight)
        # 权重带符号：0 表示不敏感，用其绝对值当权重
        scale = abs(weight) if weight != 0 else 0.3
        total += scale * fit
        weight_total += scale
    for name, weight in (rule.get("extra") or {}).items():
        z = component_z.get(name)
        fit = _fit(z, weight)
        total += abs(weight) * fit
        weight_total += abs(weight)
    if state == "平静":
        # 平静：四维都接近基准线才给高分
        zs = [abs((dims.get(k) or {}).get("z") or 0.0) for k in DIMENSION_SPECS]
        spread = float(np.mean(zs)) if zs else 0.0
        total = max(0.0, 1.0 - spread / 2.0) * weight_total
    if weight_total <= 0:
        return 0.0
    return round(total / weight_total, 3)


def classify_emotion(
    profile: Dict[str, Any],
    tail_trend: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """按四维偏离给情绪倾向排序。

    返回
    ----
    primary / confidence / ranking / ambiguous / needs_text / notes / evidence
    """
    if not profile.get("usable"):
        return {
            "primary": None,
            "confidence": 0.0,
            "ranking": [],
            "ambiguous": [],
            "needs_text": False,
            "notes": [profile.get("reason") or "特征不可用，无法给出倾向"],
            "evidence": {},
        }

    dims = profile.get("dims") or {}
    component_z = profile.get("component_z") or {}
    scores = {state: _state_score(state, dims, component_z) for state in EMOTION_RULES}
    # softmax 锐化：规则分数差异很小（0~1），直接归一化会让第一名只有 30%，
    # 读起来像「都不像」；温度 0.15 让差距拉开，但仍是相对匹配度而非概率。
    temperature = 0.15
    exps = {state: math.exp(value / temperature) for state, value in scores.items()}
    total = sum(exps.values()) or 1.0
    ranking = [
        {
            "state": state,
            "score": round(scores[state], 3),
            "confidence": round(exps[state] / total * 100.0, 1),
        }
        for state, _ in sorted(exps.items(), key=lambda pair: pair[1], reverse=True)
    ]
    primary = ranking[0]["state"] if ranking else None

    evidence: Dict[str, List[str]] = {}
    for state, rule in EMOTION_RULES.items():
        hits: List[str] = []
        for key, weight in rule["dims"].items():
            if weight == 0:
                continue
            label = DIMENSION_LABELS.get(key, key)
            level = (dims.get(key) or {}).get("level") or "无数据"
            if level in (LEVEL_NEAR, "无数据"):
                continue
            same_direction = (level.endswith(LEVEL_UP) and weight > 0) or (
                level.endswith(LEVEL_DOWN) and weight < 0
            )
            if same_direction:
                hits.append("%s%s" % (label.split()[0], level))
        for name, weight in (rule.get("extra") or {}).items():
            z = component_z.get(name)
            if z is None or abs(z) < LEVEL_FLAT:
                continue
            if (z > 0 and weight > 0) or (z < 0 and weight < 0):
                hits.append("停顿增多" if name == "pause_ratio" else "音高波动增大")
        evidence[state] = hits

    ambiguous: List[List[str]] = []
    notes: List[str] = []
    needs_text = False
    if len(ranking) >= 2:
        top, second = ranking[0]["state"], ranking[1]["state"]
        gap = ranking[0]["confidence"] - ranking[1]["confidence"]
        if gap < 12.0 and tuple(sorted((top, second))) in {
            tuple(sorted(pair)) for pair in CONFUSABLE_PAIRS
        }:
            ambiguous.append([top, second])
            needs_text = True
            notes.append("%s 与 %s 的声学特征高度重叠，需结合说话内容判断" % (top, second))

    # 尾音趋势只用来拆 愤怒/喜悦
    if tail_trend and tail_trend.get("tail_rise_hz") is not None:
        rise = _finite(tail_trend.get("tail_rise_hz"))
        if rise is not None and ambiguous:
            pair = set(ambiguous[0])
            if pair == {"愤怒", "喜悦"}:
                if rise >= 2.0:
                    primary = "喜悦"
                    notes.append("尾音上扬 %+0.1f Hz → 偏向喜悦" % rise)
                elif rise <= -2.0:
                    primary = "愤怒"
                    notes.append("尾音下沉 %+0.1f Hz → 偏向愤怒" % rise)
                else:
                    notes.append("尾音趋势不明显（%+0.1f Hz），两类并列" % rise)

    # 尾音改判后把第一名挪到最前，避免「报告显示愤怒、结论写喜悦」的不一致
    if primary and ranking and ranking[0]["state"] != primary:
        for index, item in enumerate(ranking):
            if item["state"] == primary:
                ranking.insert(0, ranking.pop(index))
                break
        notes.append("声学两类并列，按尾音趋势定为 %s" % primary)

    if primary == "平静":
        notes.append("四维均接近个人基准，未检出明显偏离")
    if ranking[0]["confidence"] >= 40 and primary in ("愤怒", "喜悦"):
        notes.append("高能激活类（愤怒/喜悦/激动）在声学上不可区分，仅文本能拆开")

    return {
        "primary": primary,
        "confidence": ranking[0]["confidence"] if ranking else 0.0,
        "ranking": ranking,
        "ambiguous": ambiguous,
        "needs_text": needs_text,
        "notes": notes,
        "evidence": evidence,
    }


# ---------------------------------------------------------------------------
# 尾音趋势（可选增强：区分「尾音上扬」与「尾音下沉」）
# ---------------------------------------------------------------------------


def estimate_tail_trend(wav_path: str) -> Optional[Dict[str, Any]]:
    """估算尾音趋势：结尾 25% 有声段的基频均值 − 前 40% 有声段的基频均值（Hz）。

    复用 emotion_baseline 的内部帧/F0 计算，保证与特征提取口径一致。
    任何异常都返回 None（不阻塞主流程）。
    """
    try:
        samples, sample_rate = eb._read_wav(wav_path=wav_path)  # noqa: SLF001
        frame_len = max(1, int(round(eb.FRAME_MS / 1000.0 * sample_rate)))
        hop_len = max(1, int(round(eb.HOP_MS / 1000.0 * sample_rate)))
        frames = eb._frame_matrix(samples, frame_len, hop_len)  # noqa: SLF001
        frame_rms = np.sqrt(np.mean(frames * frames, axis=1))
        frame_db = np.maximum(20.0 * np.log10(np.maximum(frame_rms, eb.ENERGY_EPS)), eb.MIN_DB)
        noise_floor = max(
            float(np.percentile(frame_db, eb.NOISE_FLOOR_PERCENTILE)), eb.MIN_NOISE_FLOOR_DB
        )
        voiced = frame_db >= (noise_floor + eb.SPEECH_GATE_DB)
        if int(np.count_nonzero(voiced)) < 8:
            return None
        indices = np.flatnonzero(voiced)
        values = eb._frame_f0_values(  # noqa: SLF001
            samples, sample_rate, voiced, hop_len, frame_len
        )
        if len(values) < 8:
            return None
        # _frame_f0_values 只返回成功取到 F0 的帧（按时间顺序），这里按比例切头尾
        count = len(values)
        head_end = max(1, int(count * 0.4))
        tail_start = max(head_end, count - max(1, int(count * 0.25)))
        head = values[:head_end]
        tail = values[tail_start:]
        if not head or not tail:
            return None
        head_mean = float(np.mean(head))
        tail_mean = float(np.mean(tail))
        return {
            "head_hz": round(head_mean, 1),
            "tail_hz": round(tail_mean, 1),
            "tail_rise_hz": round(tail_mean - head_mean, 1),
            "voiced_frames": int(indices.size),
        }
    except Exception:  # pragma: no cover - 兜底，不影响主流程
        return None


# ---------------------------------------------------------------------------
# 给前端/落库用的压缩结构
# ---------------------------------------------------------------------------


def build_detail(
    features: Dict[str, Any],
    baseline: Dict[str, Any],
    audio_path: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """四维画像 + 五分类倾向，压缩成给前端存的 JSON（不可用时返回 None）。

    结构：
        {version, primary, confidence, ranking[{state,confidence}], evidence[],
         dims{pitch/rate/loudness/intonation: {z, level, change}},
         deviation, level, tail_rise_hz, needs_text}

    大屏只显示 primary + confidence 一行，其余字段放悬浮/详情。
    """
    try:
        profile = build_profile(features, baseline)
        if not profile.get("usable"):
            return None
        tail = estimate_tail_trend(audio_path) if audio_path else None
        result = classify_emotion(profile, tail_trend=tail)
        primary = result.get("primary")
        if not primary:
            return None
        dims: Dict[str, Dict[str, Any]] = {}
        for key, item in (profile.get("dims") or {}).items():
            dims[key] = {
                "z": item.get("z"),
                "level": item.get("level"),
                "change": item.get("change_text"),
            }
        return {
            "version": 1,
            "primary": primary,
            "confidence": result.get("confidence"),
            "ranking": [
                {"state": row.get("state"), "confidence": row.get("confidence")}
                for row in (result.get("ranking") or [])[:3]
            ],
            "evidence": (result.get("evidence") or {}).get(primary) or [],
            "dims": dims,
            "deviation": profile.get("deviation"),
            "level": profile.get("level"),
            "tail_rise_hz": (tail or {}).get("tail_rise_hz"),
            "needs_text": bool(result.get("needs_text")),
        }
    except Exception:  # pragma: no cover - 展示层信息，失败不影响判级
        return None


# ---------------------------------------------------------------------------
# 文本报告
# ---------------------------------------------------------------------------


def format_report(profile: Dict[str, Any], classification: Dict[str, Any]) -> str:
    """把四维画像 + 情绪倾向排成中文报告（给人看，也可直接贴到聊天里）。"""
    lines: List[str] = []
    if not profile.get("usable"):
        lines.append("⚠ 无法评估：%s" % (profile.get("reason") or "未知原因"))
        if profile.get("baseline_sample_count") is not None:
            lines.append("  基线样本数：%d" % int(profile.get("baseline_sample_count") or 0))
        return "\n".join(lines)

    lines.append("【四维偏离｜相对你的个人基线】")
    for key in ("pitch", "rate", "loudness", "intonation"):
        item = profile["dims"].get(key) or {}
        level = item.get("level") or ""
        if level == LEVEL_NEAR:
            arrow = "·"
        else:
            arrow = "↑" if (item.get("z") or 0) > 0 else "↓"
        value = item.get("value")
        base = item.get("baseline")
        unit = item.get("unit") or ""
        if value is None:
            continue
        lines.append(
            "  %-14s %7.1f %-6s (基准 %6.1f) %8s  %s %s  z=%+.2f"
            % (
                item.get("label") or key,
                float(value),
                unit,
                float(base) if base is not None else float("nan"),
                item.get("change_text") or "",
                arrow,
                item.get("level") or "",
                float(item.get("z") or 0.0),
            )
        )

    deviation = profile.get("deviation")
    level = profile.get("level")
    if deviation is not None:
        words = {"normal": "正常范围内", "warn": "明显偏离", "alarm": "显著偏离", "invalid": "不可用"}
        lines.append("  整体偏离分 %.2f（%s）" % (float(deviation), words.get(str(level), str(level))))

    lines.append("【情绪倾向｜仅供复核，不是结论】")
    if classification.get("ranking"):
        top = classification["ranking"][0]
        others = " ＞ ".join(
            "%s %.0f%%" % (item["state"], item["confidence"])
            for item in classification["ranking"][1:3]
        )
        lines.append("  %s  %.0f%%%s" % (top["state"], top["confidence"], ("  ＞ " + others) if others else ""))
    evidence = (classification.get("evidence") or {}).get(classification.get("primary") or "", [])
    if evidence:
        lines.append("  依据：%s" % "、".join(evidence))
    for note in classification.get("notes") or []:
        lines.append("  说明：%s" % note)
    lines.append("  基线样本 %d 段（quality=%s）" % (
        int(profile.get("baseline_sample_count") or 0), profile.get("baseline_quality") or "?"))
    if classification.get("needs_text"):
        lines.append("  ⚠ 建议结合转写文本复核（声学不足以区分该类情绪）")
    return "\n".join(lines)
