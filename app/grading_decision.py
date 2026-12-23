"""统一判级决策器（判级口径统一 A · 2026-12-18）。

合同见 plan/判级口径统一与断句并发-总计划-2026-12-17.md §1.1/§1.2：

- context 模式的所有入口（硬信号快通道 / 直接威胁 / 慢路径 LLM / 规则-only / 文本注入 /
  legacy）最终只调用 decide() 产出 level / risk_dirs / reason_standard /
  evidence_quote；任何入口不得自己写最终四要素；
- 所有封顶/兜底集中在本模块；每条线索 explain 带 policy_version；
- 同一 text + context + evidence 在音频/文本/规则-only/legacy 四条路径结果一致
  （仅 degraded_reason/capabilities 允许差异）。

decide() 内部固定顺序：

1) 证据归一：quote 归一（去引号/去占位/≤30 字）、quote_valid、in_transcript、服务可用性；
2) 场景 + 护栏（excluded/exception 交给 grading_context 的 v2 / rules-only 口径）；
3) 方向：多风险列表（主方向在前）+ source_priority 选源；
4) 等级阶梯：decide_level_v2（LLM 可用）或 decide_rules_only（LLM 关闭/规则-only）；
   慢路径等入口可在 raw.precomputed 传入已算好的基础等级（保留既有输入计算，
   最终裁决仍在本模块）；
5) 统一封顶/兜底：服务降级 cap、L1 quote cap（四要素一致门）、直接威胁最低 L2、窗口合并升级；
6) 输出 Decision（raw.caps / raw.standard_v2 供 explain 兼容）。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional

from app import grading, grading_context, threat_lexicon

#: 统一判级口径版本：写入每条线索 explain.policy_version（任务书 A 节）。
POLICY_VERSION = "v3-2026-12-18"

#: Decision.raw 的 schema 标识（调试/回放用，不落库）。
DECISION_SCHEMA = "grading.decision.v1"

#: 证据引用最长 30 字（合同 §1.2 四要素 / LLM prompt 同口径）。
QUOTE_LIMIT = 30

#: 模型/规则给出的占位引用（不算证据）。
_PLACEHOLDER_QUOTES = frozenset(
    ["", "无", "暂无", "未知", "none", "null", "n/a", "na", "-", "—", "未识别", "无引用"]
)

#: 引用首尾可能出现的成对引号/尖括号（写成十六进制转义，避免源文件引号嵌套）。
_QUOTE_CHARS = "\u0022\u0027\u201c\u201d\u2018\u2019\u300c\u300d\u300e\u300f\u300a\u300b\u3008\u3009\u003c\u003e"

_CONFIDENCE_LABELS = (
    grading_context.CONFIDENCE_HIGH,
    grading_context.CONFIDENCE_MEDIUM,
    grading_context.CONFIDENCE_LOW,
    grading_context.CONFIDENCE_UNKNOWN,
)

_SERVICE_DEFAULTS: Dict[str, bool] = {
    "llm": True,
    "asr": True,
    "emotion": True,
    "vector": True,
    "kws": True,
    "aed": True,
    "grading": True,
    "ingest": True,
}


def _as_bool(value: Any, default: bool = False) -> bool:
    """容错布尔归一：None/无法识别按默认值，不抛异常。"""
    if value is None:
        return bool(default)
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on", "是", "有"):
        return True
    if text in ("0", "false", "no", "off", "否", "无"):
        return False
    return bool(default)


def _coerce_level(value: Any) -> Optional[int]:
    """等级归一：只认 1/2/3；None/空/非法值一律 None。"""
    if value is None or value == "":
        return None
    try:
        grade = int(value)
    except (TypeError, ValueError):
        return None
    return grade if grade in (grading.LEVEL_L1, grading.LEVEL_L2, grading.LEVEL_L3) else None


def _coerce_dir(value: Any) -> str:
    """风险方向归一：合法方向原样返回，其余一律 none（不臆造方向）。"""
    text = str(value or "none").strip().lower()
    if text in grading.RISK_DIRS:
        return text
    return "none"


def _norm_services(services: Any) -> Dict[str, bool]:
    """服务可用性归一：缺省/未知按可用处理（不因未知键误降级）。"""
    data = services if isinstance(services, Mapping) else {}
    result: Dict[str, bool] = {}
    for key, default in _SERVICE_DEFAULTS.items():
        if key in data:
            result[key] = _as_bool(data.get(key), default)
        else:
            result[key] = bool(default)
    return result


def _norm_guards(guards: Any) -> Dict[str, bool]:
    """护栏归一：键名保持 threat_lexicon/explain 契约名，值转 bool。"""
    try:
        raw = dict(guards or {})
    except (TypeError, ValueError):
        return {}
    return {str(key): _as_bool(value) for key, value in raw.items()}


def _clean_quote(value: Any) -> str:
    """引用归一：去首尾空白与成对引号、占位值视为空、最长 QUOTE_LIMIT 字。"""
    text = str(value or "").strip()
    if not text:
        return ""
    while len(text) >= 2 and text[0] in _QUOTE_CHARS and text[-1] in _QUOTE_CHARS:
        text = text[1:-1].strip()
    if text.strip().lower() in _PLACEHOLDER_QUOTES:
        return ""
    return text[:QUOTE_LIMIT]


def _quote_candidates(
    text: str,
    review: Mapping[str, Any],
    hard: Mapping[str, Any],
    evidence: Mapping[str, Any],
) -> List[Any]:
    """候选引用（按可信度）：显式 quote → 模型 quote → 硬信号命中词 → 词库扫描。"""
    values: List[Any] = [
        evidence.get("quote"),
        review.get("evidence_quote"),
        review.get("quote"),
        hard.get("quote"),
    ]
    for key in ("matched", "terms"):
        for source in (hard, review):
            seq = source.get(key)
            if isinstance(seq, (list, tuple)):
                values.extend(seq)
    for key in ("hard_terms", "threat_terms"):
        seq = evidence.get(key)
        if isinstance(seq, (list, tuple)):
            values.extend(seq)
    try:
        values.extend(getattr(hit, "term", "") for hit in threat_lexicon.scan(text)[:5])
    except Exception:  # 词库异常不影响判级：退回已有候选
        pass
    try:
        onsite = grading_context.onsite_danger_phrase(text)
    except Exception:
        onsite = ""
    if onsite:
        values.append(onsite)
    return [value for value in values if str(value or "").strip()]


def _resolve_quote(
    text: str,
    review: Mapping[str, Any],
    hard: Mapping[str, Any],
    evidence: Mapping[str, Any],
) -> Dict[str, Any]:
    """引用归一 + 可核验标记：只把「真出现在目标句原文」的片段作为 evidence_quote。"""
    in_transcript = _as_bool(evidence.get("in_transcript"), True)
    raw_quote = ""
    verified = ""
    for value in _quote_candidates(text, review, hard, evidence):
        cleaned = _clean_quote(value)
        if not cleaned:
            continue
        if not raw_quote:
            raw_quote = cleaned
        if cleaned in text:
            verified = cleaned
            break
    explicit = evidence.get("quote_valid")
    if explicit is None:
        gate_valid = bool(verified) and in_transcript
    else:
        gate_valid = (
            _as_bool(explicit)
            and in_transcript
            and bool(raw_quote)
            and raw_quote in text
        )
    return {
        "raw_quote": raw_quote,
        "evidence_quote": verified,
        "quote_valid": gate_valid,
        "in_transcript": in_transcript,
    }


def _pick_primary_dir(
    model_dir: str,
    rule_dir: str,
    priority: Mapping[str, Any],
) -> str:
    """方向选源（合同 §1.4）：priority[rule_dir] → priority[default] → model。"""
    if model_dir == "none" and rule_dir == "none":
        return "none"
    if model_dir == "none":
        return rule_dir
    if rule_dir == "none":
        return model_dir
    if model_dir == rule_dir:
        return model_dir
    source = ""
    for key in (rule_dir, "default"):
        value = str(priority.get(key) or "").strip().lower()
        if value in ("rule", "model"):
            source = value
            break
    return rule_dir if source == "rule" else model_dir


@dataclass
class GradingInput:
    """统一判级输入（合同 §1.1）。

    raw 是扩展字段（合同允许扩展）：慢路径入口可在 raw.precomputed 传入已算好的基础
    等级/caps；raw.source_priority / raw.risk_dirs_extra 提供方向选源与次方向。
    """

    text: str = ""
    context: List[str] = field(default_factory=list)
    hard_signal: Optional[Dict[str, Any]] = None
    model_review: Optional[Dict[str, Any]] = None
    scene: str = "in_scope"
    guards: Dict[str, Any] = field(default_factory=dict)
    services: Dict[str, Any] = field(default_factory=dict)
    evidence: Dict[str, Any] = field(default_factory=dict)
    merge_flag: bool = False
    raw: Dict[str, Any] = field(default_factory=dict)


@dataclass
class Decision:
    """统一判级输出（合同 §1.1）；四要素 + policy_version 是唯一落库口径。"""

    level: Optional[int]
    risk_dirs: List[str]
    reason_standard: str
    evidence_quote: str
    confidence: str
    degraded_reason: List[str]
    policy_version: str = POLICY_VERSION
    raw: Dict[str, Any] = field(default_factory=dict)

    @property
    def risk_dir(self) -> str:
        """主方向（risk_dirs 第一位）。"""
        return self.risk_dirs[0] if self.risk_dirs else "none"

    @property
    def caps(self) -> List[str]:
        """各入口写入 explain/caps 的封顶说明（来自 Decision.raw）。"""
        return list(self.raw.get("caps") or [])

    @property
    def rules_only(self) -> bool:
        return bool(self.raw.get("rules_only"))

    @property
    def level_capped_reason(self) -> str:
        """等级封顶原因（判级 P0 §1.2）：当前仅 no_risk_dir；未封顶为空串。"""
        return str(self.raw.get("level_capped_reason") or "")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "level": self.level,
            "level_label": grading_context.level_label(self.level),
            "risk_dirs": list(self.risk_dirs),
            "risk_dir": self.risk_dir,
            "reason_standard": self.reason_standard,
            "evidence_quote": self.evidence_quote,
            "confidence": self.confidence,
            "degraded_reason": list(self.degraded_reason),
            "policy_version": self.policy_version,
            "raw": dict(self.raw),
        }


def _base_decision(
    *,
    text: str,
    context: List[str],
    review: Mapping[str, Any],
    hard: Mapping[str, Any],
    evidence: Mapping[str, Any],
    guards: Mapping[str, bool],
    scene: str,
    services: Mapping[str, bool],
    rules_only: bool,
    quote: Mapping[str, Any],
) -> Dict[str, Any]:
    """基础等级：LLM 关闭走 rules-only，否则 v2；异常时降级为「不出线索」。"""
    try:
        if rules_only:
            return dict(
                grading_context.decide_rules_only(
                    target_text=text,
                    evidence_in_transcript=bool(quote.get("in_transcript")),
                    quote_valid=bool(quote.get("quote_valid")),
                    hard_signal=_as_bool(evidence.get("hard_signal", hard.get("bool"))),
                    direct_threat=_as_bool(evidence.get("direct_threat", hard.get("direct_threat"))),
                    onsite_danger=(
                        _as_bool(evidence.get("onsite_danger"))
                        if "onsite_danger" in evidence
                        else None
                    ),
                    reported=_as_bool(evidence.get("reported")),
                    guards=guards,
                    scene_state=scene,
                    acoustic_hit=_as_bool(evidence.get("acoustic")),
                    acoustic_strong=_as_bool(evidence.get("acoustic_strong")),
                    sustained_emotion=_as_bool(evidence.get("sustained")),
                    soft_word=_as_bool(evidence.get("soft_word")),
                    kws_only=_as_bool(evidence.get("kws_only")),
                    asr_available=bool(services.get("asr", True)),
                    merged_level=(
                        _coerce_level(evidence.get("merged_level"))
                        if evidence.get("merged_level") is not None
                        else None
                    ),
                    reported_max_level=evidence.get("reported_max_level"),
                )
            )
        return dict(
            grading_context.decide_level_v2(
                semantic=review.get("semantic"),
                raw_semantic=review.get("raw_semantic"),
                confidence=review.get("confidence"),
                quote_valid=bool(quote.get("quote_valid")),
                evidence_in_transcript=bool(quote.get("in_transcript")),
                target_text=text,
                context_texts=context,
                guards=guards,
                plan=_as_bool(review.get("plan", evidence.get("plan"))),
                hard_signal=_as_bool(evidence.get("hard_signal", hard.get("bool"))),
                acoustic_strong=_as_bool(evidence.get("acoustic_strong")),
                scene_state=scene,
                kws_only=_as_bool(evidence.get("kws_only")),
                ai_available=_as_bool(review.get("available"), True),
                reported_max_level=evidence.get("reported_max_level"),
            )
        )
    except Exception as exc:  # 决策器绝不抛异常：降级为「不出线索」并记录原因
        return {
            "level": None,
            "caps": ["判级决策异常：%s" % type(exc).__name__],
            "confidence": None,
            "confidence_strength": grading_context.CONFIDENCE_UNKNOWN,
            "reasons": [],
            "observable": {},
            "standard_version": (
                grading_context.RULES_ONLY_VERSION if rules_only else grading_context.STANDARD_VERSION
            ),
            "risk_dir": "none",
            "risk_dirs": ["none"],
            "risk_ambiguous": False,
            "error": str(exc)[:160],
        }


def _precomputed_decision(precomputed: Mapping[str, Any]) -> Dict[str, Any]:
    """把调用方已算好的基础等级/caps 归一成基础裁决（保留既有输入计算）。"""
    level = _coerce_level(precomputed.get("level"))
    caps = [
        str(item) for item in (precomputed.get("caps") or []) if str(item or "").strip()
    ]
    risk_dir = _coerce_dir(precomputed.get("risk_dir"))
    risk_dirs = [
        _coerce_dir(item)
        for item in (precomputed.get("risk_dirs") or [])
        if _coerce_dir(item) != "none"
    ]
    return {
        "level": level,
        "caps": caps,
        "confidence": precomputed.get("confidence"),
        "confidence_strength": str(precomputed.get("confidence_strength") or ""),
        "reasons": list(precomputed.get("reasons") or []),
        "observable": precomputed.get("observable"),
        "standard_version": str(precomputed.get("standard_version") or ""),
        "standard_v2": precomputed.get("standard_v2"),
        "risk_dir": risk_dir,
        "risk_dirs": risk_dirs,
        "risk_ambiguous": bool(precomputed.get("risk_ambiguous")),
        "risk_scores": precomputed.get("risk_scores"),
        "rules_only": bool(precomputed.get("rules_only")),
        "reported_capped": bool(precomputed.get("reported_capped")),
        "reported_cap_to": precomputed.get("reported_cap_to"),
    }


def _build_input(inp: Any, overrides: Mapping[str, Any]) -> GradingInput:
    """兼容 decide(GradingInput) 与 decide(text=..., evidence=...) 两种调用。"""
    data = inp if isinstance(inp, GradingInput) else GradingInput()
    if not overrides:
        return data
    values: Dict[str, Any] = {}
    for key in (
        "text",
        "context",
        "hard_signal",
        "model_review",
        "scene",
        "guards",
        "services",
        "evidence",
        "merge_flag",
        "raw",
    ):
        values[key] = overrides[key] if key in overrides else getattr(data, key)
    return GradingInput(**values)


def decide(inp: Optional[GradingInput] = None, **overrides: Any) -> Decision:
    """统一判级决策入口（context 模式所有入口最终都调这里）。

    入参可以是 GradingInput（推荐），也可用关键字覆盖其字段：
    decide(text=..., evidence={...})。永远返回 Decision，不抛异常。
    """
    data = _build_input(inp, overrides)
    text = str(data.text or "")
    try:
        context = [str(item) for item in (data.context or []) if str(item or "").strip()]
    except TypeError:
        context = []
    review = dict(data.model_review) if isinstance(data.model_review, Mapping) else {}
    hard = dict(data.hard_signal) if isinstance(data.hard_signal, Mapping) else {}
    evidence = dict(data.evidence) if isinstance(data.evidence, Mapping) else {}
    guards = _norm_guards(data.guards)
    services = _norm_services(data.services)
    extra = dict(data.raw) if isinstance(data.raw, Mapping) else {}
    try:
        scene = grading_context.normalize_scene_state(data.scene)
    except Exception:
        scene = "unknown"

    # ---- 1) 证据归一：quote 归一 / 可核验标记 / 规则-only 判定 ----
    quote = _resolve_quote(text, review, hard, evidence)
    explicit_rules_only = (
        _as_bool(extra.get("rules_only")) or _as_bool(evidence.get("rules_only"))
    )
    rules_only = bool(explicit_rules_only or not services.get("llm", True))

    # ---- 2) 基础裁决：precomputed（入口已算）或 v2 / rules-only（统一算法）----
    precomputed = extra.get("precomputed")
    if isinstance(precomputed, Mapping) and precomputed:
        base = _precomputed_decision(precomputed)
    else:
        base = _base_decision(
            text=text,
            context=context,
            review=review,
            hard=hard,
            evidence=evidence,
            guards=guards,
            scene=scene,
            services=services,
            rules_only=rules_only,
            quote=quote,
        )
    caps: List[str] = [
        str(item) for item in (base.get("caps") or []) if str(item or "").strip()
    ]
    level = _coerce_level(base.get("level"))

    # ---- 3) 方向：多风险（主方向在前）+ source_priority ----
    model_dir = _coerce_dir(review.get("risk_dir"))
    try:
        rule_dir = grading_context.risk_dir_for_text(text)
        if rule_dir == "none":
            rule_dir = grading_context.risk_dir_strong_rule(text)
    except Exception:
        rule_dir = "none"
    primary = _coerce_dir(base.get("risk_dir"))
    if primary == "none":
        priority = extra.get("source_priority")
        if not isinstance(priority, Mapping):
            priority = evidence.get("source_priority")
        if not isinstance(priority, Mapping):
            priority = {}
        primary = _pick_primary_dir(model_dir, rule_dir, priority)
    extras: List[Any] = []
    for item in extra.get("risk_dirs_extra") or []:
        extras.append(item)
    extras.extend(base.get("risk_dirs") or [])
    extras.extend([rule_dir, model_dir, base.get("risk_dir")])
    try:
        risk_dirs = grading_context.risk_dirs_for(primary, text=text, extras=extras)
    except Exception:
        risk_dirs = [primary] if primary != "none" else ["none"]
    if not risk_dirs:
        risk_dirs = ["none"]
    primary = risk_dirs[0]
    risk_ambiguous = bool(base.get("risk_ambiguous"))

    # ---- 3b) 客观触发例外（判级 P0 §1.2）：硬信号/直接威胁可 L1，但 risk_dir 必须写具体方向；
    # 否则 risk_dir=none 的线索一律最高 L3（见 4b）。 ----
    objective_trigger = bool(
        _as_bool(evidence.get("objective_trigger"))
        or _as_bool(evidence.get("hard_signal", hard.get("bool")))
        or _as_bool(evidence.get("direct_threat", hard.get("direct_threat")))
        or _as_bool(evidence.get("onsite_danger"))
    )
    objective_dir_filled = ""
    if primary == "none" and objective_trigger:
        objective_terms: List[Any] = []
        for source in (
            hard.get("matched"),
            evidence.get("hard_terms"),
            hard.get("terms"),
            evidence.get("threat_terms"),
        ):
            if isinstance(source, (list, tuple)):
                objective_terms.extend(source)
        derived_dir = grading_context.risk_dir_for_objective_trigger(
            text,
            hard_terms=objective_terms,
            direct_threat=_as_bool(evidence.get("direct_threat", hard.get("direct_threat"))),
        )
        if derived_dir != "none":
            primary = derived_dir
            objective_dir_filled = derived_dir
            try:
                risk_dirs = grading_context.risk_dirs_for(primary, text=text, extras=extras)
            except Exception:
                risk_dirs = [primary]
            if not risk_dirs:
                risk_dirs = [primary]
            primary = risk_dirs[0]
            caps.append(
                "无方向硬信号/直接威胁：按「%s」方向归因（L1 例外；risk_dir 不得为 none）"
                % grading_context.risk_label(primary)
            )

    # ---- 4) 等级阶梯：窗口合并升级 / 直接威胁最低 L2 / 服务降级封顶 ----
    if data.merge_flag and (level is None or int(level) > grading.LEVEL_L2):
        level = grading.LEVEL_L2
        caps.append("窗口合并升级：合并线索按 L2 复核")
    if _as_bool(evidence.get("floor_l2")) and (
        level is None or int(level) > grading.LEVEL_L2
    ):
        level = grading.LEVEL_L2
    degraded_reason: List[str] = []
    if not rules_only and not _as_bool(review.get("available"), True):
        degraded_reason.append("AI 主判不可用：按规则/可观察条件复核")
    try:
        level, degrade_caps = grading_context.cap_level_by_degradation(
            level,
            asr_available=bool(services.get("asr", True)),
            kws_available=bool(services.get("kws", True)),
            aed_available=bool(services.get("aed", True)),
        )
    except Exception:
        degrade_caps = []
    for item in degrade_caps or []:
        text_item = str(item or "")
        if not text_item:
            continue
        if text_item not in caps:
            caps.append(text_item)
        if (
            ("ASR" in text_item or "KWS" in text_item or "AED" in text_item)
            and text_item not in degraded_reason
        ):
            degraded_reason.append(text_item)
    if (
        not services.get("asr", True)
        and not any("ASR" in item for item in degraded_reason)
    ):
        degraded_reason.append("ASR 不可用：无转写证据，最高 L2")
    if not services.get("llm", True):
        degraded_reason.append("LLM 关闭：规则-only 判级")

    # ---- 4b) 4B 证据门等级约束（判级 P0 §1.1）：7B 未判 real_risk、4B 凭引用+方向升级时，
    # 4B 不直接抬 L1；仅硬信号/直接威胁等客观触发才允许 L1。 ----
    if _as_bool(evidence.get("four_b_escalated")) and not objective_trigger and level is not None:
        if int(level) < grading.LEVEL_L2:
            level = grading.LEVEL_L2
            caps.append(
                "4B 证据门升级：7B 未判 real_risk，4B 仅凭引用+方向最高 L2（不直接抬 L1）"
            )

    # ---- 4b2) 假设语境护栏（与规则-only 口径一致）：非客观触发/非真实威胁时 L2 → L3；
    # 真实威胁由 pipeline 的 apply_context_guard_cap 标 context_cap_mode=threat 豁免。 ----
    if (
        _as_bool(guards.get("hypothetical"))
        and not objective_trigger
        and str(evidence.get("context_cap_mode") or "") != "threat"
        and level is not None
        and int(level) < grading.LEVEL_L3
    ):
        level = grading.LEVEL_L3
        caps.append("假设语境（如果/要是）：按 L3 封顶灰卡留档（不告警）")

    # ---- 4c) 无方向禁止 L1/L2（判级 P0 §1.2）：risk_dir=none 最高 L3 ----
    level_capped_reason = ""
    if primary == "none" and level is not None and int(level) < grading.LEVEL_L3:
        level = grading.LEVEL_L3
        level_capped_reason = "no_risk_dir"
        caps.append("无风险方向（risk_dir=none）：最高 L3（no_risk_dir）")

    # ---- 5) 四要素一致门（含 L1 quote cap）：不一致 L1 直接降 L2 ----
    reason_standard = grading.reason_standard_for(primary)
    level_before_gate = level
    if _as_bool(evidence.get("objective_trigger")):
        # 客观触发（硬信号快通道 / legacy KWS 单路）：等级来自客观规则而不是模型引用，
        # 边缘 KWS 命中的词可能不在转写里（合同 §8 legacy 口径），不做 L1 quote 降级；
        # 其余入口（慢路径/直接威胁/规则-only）仍必须过四要素门。
        check = {
            "consistent": True,
            "consistency": "ok",
            "violations": [],
            "level": level,
        }
    else:
        try:
            check = grading_context.check_four_elements(
                level=level,
                risk_dir=primary,
                reason_standard=reason_standard,
                quote_valid=bool(quote.get("quote_valid")),
                evidence_quote=quote.get("raw_quote") or "",
                target_text=text,
            )
        except Exception:
            check = {
                "consistent": False,
                "consistency": "violated",
                "violations": ["四要素一致门异常"],
                "level": level,
            }
    new_level = _coerce_level(check.get("level"))
    if new_level != level:
        violations = [str(item) for item in (check.get("violations") or [])]
        caps.append(
            "四要素不一致：%s；L1 降为 L2 复核"
            % ("；".join(violations) or "等级/方向/理由/引用不一致")
        )
        level = new_level

    # ---- 6) 输出：confidence / degraded_reason / raw（explain 兼容） ----
    strength = str(base.get("confidence_strength") or "")
    if strength not in _CONFIDENCE_LABELS:
        strength = grading_context.confidence_strength_label(
            review.get("confidence", evidence.get("confidence"))
        )
    standard_v2 = base.get("standard_v2")
    if not isinstance(standard_v2, Mapping):
        standard_v2 = {
            "level": level,
            "confidence": base.get("confidence"),
            "confidence_strength": strength,
            "observable": base.get("observable"),
            "standard_version": str(
                base.get("standard_version")
                or (
                    grading_context.RULES_ONLY_VERSION
                    if rules_only
                    else grading_context.STANDARD_VERSION
                )
            ),
            "risk_ambiguous": risk_ambiguous,
        }
    else:
        standard_v2 = dict(standard_v2)
        standard_v2.setdefault("risk_ambiguous", risk_ambiguous)
    raw_block: Dict[str, Any] = {
        "schema": DECISION_SCHEMA,
        "caps": list(caps),
        "standard_v2": standard_v2,
        "consistency": {
            "consistent": bool(check.get("consistent")),
            "consistency": str(check.get("consistency") or "ok"),
            "violations": [str(item) for item in (check.get("violations") or [])],
            "level_before_gate": level_before_gate,
            "level": level,
        },
        "rules_only": bool(rules_only),
        "risk_ambiguous": risk_ambiguous,
        "risk_scores": (
            dict(base.get("risk_scores"))
            if isinstance(base.get("risk_scores"), Mapping)
            else {}
        ),
        "observable": base.get("observable"),
        "score": base.get("score"),
        "scene": scene,
        "guards": guards,
        "quote": dict(quote),
        "precomputed": bool(isinstance(precomputed, Mapping) and precomputed),
        "reported_capped": bool(base.get("reported_capped")),
        "reported_cap_to": base.get("reported_cap_to"),
        "level_capped_reason": level_capped_reason,
        "objective_trigger": objective_trigger,
        "objective_dir_filled": objective_dir_filled,
        "four_b_escalated": _as_bool(evidence.get("four_b_escalated")),
    }
    return Decision(
        level=level,
        risk_dirs=list(risk_dirs),
        reason_standard=reason_standard,
        evidence_quote=str(quote.get("evidence_quote") or ""),
        confidence=strength,
        degraded_reason=degraded_reason,
        policy_version=POLICY_VERSION,
        raw=raw_block,
    )


__all__ = [
    "POLICY_VERSION",
    "DECISION_SCHEMA",
    "QUOTE_LIMIT",
    "GradingInput",
    "Decision",
    "decide",
]
