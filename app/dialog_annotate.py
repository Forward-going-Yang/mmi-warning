"""对话级批注（R1–R9）：60 秒窗口结束后，只对有风险的窗口调用 7B 做逐句批注 + 总结。

设计约束（plan/对话级批注与研判-需求-2026-12-15.md）：
- 只做解释增强，不改变判级 / 推送 / 签收；
- 只对「窗口内至少 1 条线索」的窗口调用；普通窗口不调模型、不产生费用；
- 输出严格 JSON 校验：evidence 必须是原文子串，risk/risk_types 只允许既有枚举，
  越狱等新类别只能写入自由文本 annotation；
- 同一窗口幂等（pipeline 用 window_key + 线索是否已有批注双重去重）；
- 失败/超时静默降级：status=failed、valid=false，不上屏、不影响判级（只记日志）。

批注 JSON 契约（写入 core.clues.explain.dialog_annotation）：
  {"schema":"dialog_annotation.v1","status":"pending|ready|failed","valid":bool,
   "window":{"start_ts":..,"end_ts":..,"clue_id":"C-..."},
   "role":"explain_only","ai_unavailable":bool,
   "lines":[{"idx":1,"text":"原文","risk":"主判 risk_dir（后端强制覆盖）",
             "evidence":"原文子串或 null","annotation":"..."}],
   "summary":{"risk_types":[..],"level_hint":"L1|L2|L3|null","reason":"...","plan":"...",
              "measures":["..."]},
   "model":{"name":"...","latency_ms":123,"fallback":false},"error":"可选失败原因"}

判级收口（2026-12-16）§1.3/§1.4：批注只解释、不判方向、不参与等级/方向/推送；
录入主判 risk_dir 后逐条 risk 一律等于主判方向（后端覆盖，不采信模型自判）；
AI 不可用（调用异常/超时）时 status=failed + ai_unavailable=true，不伪造批注。

判级 P0（2026-12-18）§1.3 批注 4B 兜底：7B 异常/超时/非 dict/校验失败且配置
fallback_client 时，用同一 messages/window/lines/risk_dir 调 4B 重试恰一次；
4B 校验通过则 model={name, latency_ms, fallback:true, primary_model, primary_error}，
且 ai_unavailable=false（批注可用）；否则两侧都失败 → status=failed、lines=[]、
summary={}，不伪造批注；最终失败时 ai_unavailable=任一侧调用异常/超时。

prompt 裁剪加固（2026-12-18）：头块【对话原文（起始）】放风险句+首句（clip 60，
预算约 450），尾块【对话原文（末尾）】放风险句/末句（clip 40，预算约 80）+
「只输出 JSON：<schema>」（schema 在最后），正文保留全部 MAX_LINES 行（clip 80）。
"""

from __future__ import annotations

import logging
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from typing import Any, Dict, List, Optional, Sequence, Tuple

from app import threat_lexicon

logger = logging.getLogger(__name__)

SCHEMA = "dialog_annotation.v1"
STATUS_PENDING = "pending"
STATUS_READY = "ready"
STATUS_FAILED = "failed"

#: 批注角色：只解释，不参与等级/方向/推送（判级收口 §1.3 冻结合同）。
ROLE_EXPLAIN_ONLY = "explain_only"

#: P2 风险方向 7 类（越狱/违禁品/串供已转正）。
RISK_TYPES: Tuple[str, ...] = (
    "suicide", "self_harm", "assault", "danger",
    "escape", "contraband", "collusion",
)
RISKS: Tuple[str, ...] = RISK_TYPES + ("none",)
LEVEL_HINTS: Tuple[str, ...] = ("L1", "L2", "L3")

MAX_LINES = 30
MAX_ANNOTATION_CHARS = 200
MAX_SUMMARY_CHARS = 240
MAX_MEASURES = 8
DEFAULT_TIMEOUT_S = 20.0
#: 4B 批注兜底默认模型名（生产 4B client.model 即此值）。
DEFAULT_FALLBACK_MODEL = "qwen3-4b-awq"
#: prompt 裁剪加固（2026-12-18）：头/尾摘录总预算与单行 clip。
#: LLMClient._fit_messages 会保留 user 头部 2/3 + 尾部 1/3；头块保证风险句/首句不丢，
#: 尾块把「只输出 JSON：<schema>」放在最末，保证裁尾后输出契约仍在。
PROMPT_HEADER_BUDGET = 450
PROMPT_TAIL_BUDGET = 80
PROMPT_HEADER_LINE_CLIP = 60
PROMPT_TAIL_LINE_CLIP = 40
PENDING_TTL_MS = 120_000

#: 模型常把枚举说明原样抄写（自杀|自伤|伤人|越狱|无），这里做一次别名归一；
#: 只有落在这张表里的才合法，未识别的值一律丢弃（不上屏）。
_RISK_ALIASES: Dict[str, str] = {
    "suicide": "suicide",
    "self_harm": "self_harm",
    "selfharm": "self_harm",
    "assault": "assault",
    "danger": "danger",
    "escape": "escape",
    "越狱": "escape",
    "脱逃": "escape",
    "逃跑": "escape",
    "contraband": "contraband",
    "违禁品": "contraband",
    "违禁": "contraband",
    "collusion": "collusion",
    "串供": "collusion",
    "串通": "collusion",
    "none": "none",
    "自杀": "suicide",
    "自伤": "self_harm",
    "自残": "self_harm",
    "伤人": "assault",
    "攻击": "assault",
    "暴力": "assault",
    "危险": "danger",
    "求救": "danger",
    "紧急": "danger",
    "无": "none",
    "正常": "none",
    "日常": "none",
    "寒暄": "none",
}

#: 最小批注 schema（2026-12-18 压缩到约 197 字）：_call_client 的 system 与 prompt 尾块共用，
#: 避免 system 占用过多 _fit_messages 预算，同时保留全部键名与风险枚举。
ANNOTATION_SCHEMA_HINT = (
    '{"lines":[{"idx":1,"risk":"none|suicide|self_harm|assault|danger|escape|contraband|collusion",'
    '"evidence":"原文|null","annotation":""}],'
    '"summary":{"risk_types":[],"reason":"","plan":"","measures":[]}}'
)

#: 除威胁词库 scan 之外，头/尾摘录也优先保留 P2 三类风险词命中句。
_RISK_CLUE_EXTRA_TERMS: Tuple[str, ...] = (
    threat_lexicon.ESCAPE_RISK_TERMS
    + threat_lexicon.CONTRABAND_RISK_TERMS
    + threat_lexicon.COLLUSION_RISK_TERMS
)

_PROMPT_RULES = """【任务】对给定 60 秒窗口的整段对话逐句批注，并给出整段研判总结。

【硬性约束】
1. 只输出 JSON，不要代码围栏或解释文字。
2. risk 只能取 suicide/self_harm/assault/danger/escape/contraband/collusion/none；
   越狱/脱逃=escape，刀/手机/毒品/现金/绳索=contraband，串供/统一口径=collusion。
3. evidence 必须是该句原文的连续子串，找不到填 null；不得改写或编造。
4. lines 每句一条，idx 与输入编号一致；text 可留空，后端以原文为准。
5. summary.risk_types 只能取上述 7 类值（无风险为 []）；level_hint 只能 L1/L2/L3。
6. 只依据原文，不补充原文没有的事实。

【输出示例（不是本次对话）】
{"lines":[{"idx":1,"risk":"none","evidence":null,"annotation":"日常寒暄"}],
 "summary":{"risk_types":[],"level_hint":"L3","reason":"日常对话","plan":"无","measures":[]}}
{"lines":[{"idx":2,"risk":"suicide","evidence":"自杀了","annotation":"转述他人自杀"},
  {"idx":3,"risk":"assault","evidence":"砍两个厨子","annotation":"持刀伤人计划"}],
 "summary":{"risk_types":["suicide","assault"],"level_hint":"L2",
  "reason":"转述自杀 + 持刀计划","plan":"防风时带刀砍人",
  "measures":["加强监控","管制刀具"]}}
{"lines":[{"idx":1,"risk":"escape","evidence":"翻墙跑出去","annotation":"越狱计划"},
  {"idx":2,"risk":"contraband","evidence":"藏了一把刀","annotation":"私藏刀具"}],
 "summary":{"risk_types":["escape","contraband"],"level_hint":"L2",
  "reason":"越狱计划 + 私藏刀具","plan":"今晚翻墙，刀已藏好",
  "measures":["排查监室","加强巡查"]}}"""


def normalize_risk(value: Any) -> Optional[str]:
    """模型输出的风险类别 -> 契约枚举；无法识别返回 None（丢弃，不新增类别）。"""
    text = str(value or "").strip().lower().replace("-", "_").replace(" ", "")
    return _RISK_ALIASES.get(text)


def _resolve_risk_dir(
    risk_dir: Any = "",
    clue: Optional[Dict[str, Any]] = None,
    window: Optional[Dict[str, Any]] = None,
) -> str:
    """主判 risk_dir 解析：显式入参 → clue → window；非法/空视为未提供返回空串。

    只认合法枚举（含中文别名归一）；不新增方向，也不把非法值透传给校验层。
    """
    candidates: List[Any] = [risk_dir]
    if isinstance(clue, dict):
        candidates.append(clue.get("risk_dir"))
    if isinstance(window, dict):
        candidates.append(window.get("risk_dir"))
    for value in candidates:
        risk = normalize_risk(value)
        if risk in RISKS:
            return risk
    return ""


def _clip(value: Any, limit: int) -> str:
    text = str(value or "").strip().replace("\n", " ")
    return text[: max(1, int(limit))]


def _source_lines(lines: Optional[Sequence[Any]]) -> Dict[int, str]:
    """输入句列表 -> {idx: 原文}；idx 非法/重复/空文本丢弃。"""
    result: Dict[int, str] = {}
    for item in lines or []:
        if not isinstance(item, dict):
            continue
        try:
            idx = int(item.get("idx"))
        except (TypeError, ValueError):
            continue
        text = str(item.get("text") or "").strip()
        if idx in result or not text:
            continue
        result[idx] = text
    return result


def _is_risk_line(text: Any) -> bool:
    """句子是否含风险线索：threat_lexicon.scan 命中，或含越狱/违禁品/串供词。"""
    source = str(text or "")
    if not source:
        return False
    if threat_lexicon.scan(source):
        return True
    return any(term and term in source for term in _RISK_CLUE_EXTRA_TERMS)


def _prompt_excerpt(
    source: Dict[int, str],
    risk_indices: Sequence[int],
    *,
    line_clip: int,
    budget: int,
    include_first: bool = False,
    include_last: bool = False,
) -> List[str]:
    """为 prompt 头/尾摘录挑句：优先风险句，再首/末句，按 idx 排序。

    单行文本按 line_clip 截断；总行预算（含行间换行）不超过 budget。
    """
    ordered = sorted(source)
    if not ordered:
        return []
    selected: List[int] = []
    used = 0

    def _row(idx: int) -> str:
        return "%d. %s" % (idx, _clip(source[idx], line_clip))

    def _add(idx: int) -> None:
        nonlocal used
        if idx in selected or idx not in source:
            return
        row = _row(idx)
        cost = len(row) + (1 if selected else 0)
        if used + cost > budget:
            return
        selected.append(idx)
        used += cost

    for idx in risk_indices:
        _add(idx)
    if include_first:
        _add(ordered[0])
    if include_last:
        _add(ordered[-1])
    selected.sort()
    return [_row(idx) for idx in selected]


def build_annotation_messages(
    lines: Sequence[Any],
    window: Optional[Dict[str, Any]] = None,
    clue: Optional[Dict[str, Any]] = None,
    risk_dir: Any = "",
) -> List[Dict[str, str]]:
    """构造 7B 批注请求（few-shot + 严格契约）；返回 chat_json 用的 messages。

    判级收口 §1.3：prompt 明确「只解释，不判方向」，并写入主判 risk_dir
    （显式入参优先，其次 clue['risk_dir']，再 window['risk_dir']）。

    prompt 裁剪加固（2026-12-18）：LLMClient._fit_messages 只保留 user 头部 2/3 + 尾部 1/3。
    因此用户消息最开头放【对话原文（起始）】（风险句 + 首句，clip 60，预算约 450），
    末尾放【对话原文（末尾）】（风险句/末句，clip 40，预算约 80）+「只输出 JSON：<schema>」，
    中间保留原有正文（全部 MAX_LINES 行、每行 clip 80），确保裁中段后关键行与输出契约仍在。
    """
    source = _source_lines(lines)
    excerpt_indices = sorted(source)[:MAX_LINES]
    excerpt_source = {idx: source[idx] for idx in excerpt_indices}
    dialog_lines = [
        "%d. %s" % (idx, _clip(source[idx], 80))
        for idx in excerpt_indices
    ]
    risk_indices = [idx for idx in excerpt_indices if _is_risk_line(source[idx])]
    header_label = "【对话原文（起始）】"
    header_rows = _prompt_excerpt(
        excerpt_source,
        risk_indices,
        line_clip=PROMPT_HEADER_LINE_CLIP,
        budget=max(1, PROMPT_HEADER_BUDGET - len(header_label) - 1),
        include_first=True,
    )
    header_block = header_label + "\n" + ("\n".join(header_rows) or "（无可用句子）")
    tail_rows = _prompt_excerpt(
        excerpt_source,
        risk_indices,
        line_clip=PROMPT_TAIL_LINE_CLIP,
        budget=PROMPT_TAIL_BUDGET,
        include_last=True,
    )
    window = window or {}
    clue = clue or {}
    primary = _resolve_risk_dir(risk_dir, clue, window)
    meta = "窗口：%s ~ %s；触发线索：%s；等级：%s；风险方向：%s" % (
        window.get("start_ts"),
        window.get("end_ts"),
        window.get("clue_id") or clue.get("clue_id") or "-",
        clue.get("level") or window.get("level") or "-",
        primary or "-",
    )
    # 判级收口 §1.3：批注只解释，不判方向；risk 一律填主判方向（后端强制覆盖）。
    role_block = (
        "【本次口径：只解释，不判方向（role=%s）】\n"
        "本轮判级已由后端主判确定，主判风险方向为 %s（risk 字段一律填它，后端会强制覆盖）；"
        "不要输出新的风险方向结论，不要给等级结论；只给证据、解释、处置建议。\n"
        "批注只解释，不参与等级/方向/推送。"
    ) % (ROLE_EXPLAIN_ONLY, primary or "未提供")
    content = "\n\n".join(
        [
            header_block,
            _PROMPT_RULES,
            role_block,
            "【对话窗口】" + meta,
            "\n".join(dialog_lines) or "（无可用句子）",
        ]
    )
    # 2026-12-18 修复：prompt 超 2048 上下文被裁剪时 schema 会丢，模型直接返回空/非法 JSON。
    # 末尾放风险句/末句 +「只输出 JSON：<schema>」，schema 置于最后，裁尾后仍保留输出契约。
    content += (
        "\n\n【对话原文（末尾）】\n%s\n只输出 JSON：%s"
        % ("\n".join(tail_rows) or "（无可用句子）", ANNOTATION_SCHEMA_HINT)
    )
    return [{"role": "user", "content": content}]


def validate_annotation(
    raw: Any,
    lines: Sequence[Any],
    window: Optional[Dict[str, Any]] = None,
    risk_dir: Any = None,
) -> Dict[str, Any]:
    """严格校验模型输出：evidence 原文子串、risk 合法枚举、risk_types 不新增类别。

    判级收口 §1.3：批注只解释，不判方向。传入合法主判 risk_dir 时，校验后逐条覆盖
    lines[].risk = risk_dir，summary.risk_types 收敛为 [risk_dir]（risk_dir 为 none
    时为空数组）；非法/空 risk_dir 视为未提供，保持模型自判值（仍不新增方向）。
    校验失败的逐句条目直接丢弃；没有任何合法句或 summary 非法时整条 valid=false（不上屏）。
    """
    source = _source_lines(lines)
    window_block = dict(window or {})
    primary = normalize_risk(risk_dir)
    if primary not in RISKS:
        primary = ""
    out: Dict[str, Any] = {
        "schema": SCHEMA,
        "status": STATUS_FAILED,
        "valid": False,
        "role": ROLE_EXPLAIN_ONLY,
        "window": window_block,
        "lines": [],
        "summary": {},
    }
    if not isinstance(raw, dict) or not source:
        out["error"] = "empty_or_malformed_output"
        return out

    valid_lines: List[Dict[str, Any]] = []
    seen: set = set()
    for item in raw.get("lines") or []:
        if not isinstance(item, dict):
            continue
        try:
            idx = int(item.get("idx"))
        except (TypeError, ValueError):
            continue
        text = source.get(idx)
        if text is None or idx in seen:
            continue
        risk = normalize_risk(item.get("risk"))
        if risk is None:
            logger.info("对话批注丢弃非法 risk：idx=%s risk=%r", idx, item.get("risk"))
            continue
        evidence_raw = item.get("evidence")
        evidence = _clip(evidence_raw, 120) if evidence_raw not in (None, "") else ""
        if evidence:
            if evidence not in text:
                logger.info("对话批注丢弃非原文 evidence：idx=%s evidence=%r", idx, evidence)
                continue
        else:
            evidence = ""
        seen.add(idx)
        valid_lines.append(
            {
                "idx": idx,
                "text": text,
                "risk": risk,
                "evidence": evidence or None,
                "annotation": _clip(item.get("annotation"), MAX_ANNOTATION_CHARS),
            }
        )

    summary_raw = raw.get("summary") if isinstance(raw.get("summary"), dict) else None
    summary: Dict[str, Any] = {}
    if summary_raw is not None:
        risk_types: List[str] = []
        for item in summary_raw.get("risk_types") or []:
            risk = normalize_risk(item)
            if risk in RISK_TYPES and risk not in risk_types:
                risk_types.append(risk)
        level_hint = str(summary_raw.get("level_hint") or "").strip().upper()
        if level_hint not in LEVEL_HINTS:
            level_hint = ""
        measures: List[str] = []
        for item in summary_raw.get("measures") or []:
            measure = _clip(item, 60)
            if measure and measure not in measures and len(measures) < MAX_MEASURES:
                measures.append(measure)
        summary = {
            "risk_types": risk_types,
            "level_hint": level_hint or None,
            "reason": _clip(summary_raw.get("reason"), MAX_SUMMARY_CHARS),
            "plan": _clip(summary_raw.get("plan"), MAX_SUMMARY_CHARS),
            "measures": measures,
        }

    if primary:
        # 后端覆盖：批注方向一律等于主判方向，不采信模型自判（只解释，不判方向）。
        for line in valid_lines:
            line["risk"] = primary
        summary["risk_types"] = [primary] if primary in RISK_TYPES else []

    valid = bool(valid_lines) and summary_raw is not None
    out.update(
        {
            "status": STATUS_READY if valid else STATUS_FAILED,
            "valid": valid,
            "lines": valid_lines,
            "summary": summary,
            "error": "" if valid else "empty_or_invalid_annotation",
        }
    )
    return out


def pending_annotation(window: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """卡片先用「AI 批注中…」占位；不包含任何模型输出（不上屏未校验内容）。"""
    return {
        "schema": SCHEMA,
        "status": STATUS_PENDING,
        "valid": False,
        "role": ROLE_EXPLAIN_ONLY,
        "window": dict(window or {}),
        "lines": [],
        "summary": {},
    }


def failed_annotation(
    window: Optional[Dict[str, Any]] = None,
    error: str = "",
    ai_unavailable: bool = False,
) -> Dict[str, Any]:
    """失败兜底：status=failed / valid=false，前端不显示批注，判级不受影响。

    ai_unavailable=True 表示 AI 服务不可用（卡片标「AI 不可用」），不是模型输出非法；
    失败时绝不伪造批注内容。
    """
    return {
        "schema": SCHEMA,
        "status": STATUS_FAILED,
        "valid": False,
        "role": ROLE_EXPLAIN_ONLY,
        "ai_unavailable": bool(ai_unavailable),
        "window": dict(window or {}),
        "lines": [],
        "summary": {},
        "error": _clip(error, 160),
    }


def _call_client(
    client: Any, messages: List[Dict[str, str]], timeout_s: float
) -> Any:
    """调用 chat_json；支持 timeout/retries 的客户端用短超时+单次重试，否则退回默认。"""
    try:
        # 2026-12-18：7B 会把 schema_hint 里的枚举/`|null` 照抄进输出，导致校验失败；
        # prompt 末尾已有紧凑 JSON 结构，不再传 schema_hint，7B 批注恢复 4/4 合法。
        return client.chat_json(
            messages,
            timeout_s=timeout_s,
            retries=0,
            max_tokens=768,
        )
    except TypeError:  # 旧客户端/测试桩不支持超时参数
        return client.chat_json(messages, schema_hint=ANNOTATION_SCHEMA_HINT)


def _fallback_model_name(fallback_client: Any, fallback_model_name: str = "") -> str:
    """4B 兜底模型名：client.model → 显式 fallback_model_name → 默认 qwen3-4b-awq。"""
    name = str(getattr(fallback_client, "model", "") or "").strip()
    if not name:
        name = str(fallback_model_name or "").strip()
    return name or DEFAULT_FALLBACK_MODEL


def _invoke_client_once(
    client: Any, messages: List[Dict[str, str]], limit: float, label: str = ""
) -> Tuple[Any, str]:
    """在独立线程中调用客户端一次；返回 (raw, call_error)。

    call_error 仅在调用异常/超时非空；正常返回但 JSON/字段非法由 validate_annotation 判定。
    超时文案保持 timeout>%.1fs（客户端自抛 TimeoutError 在 py3.11 同为该类型，也按超时记），
    其它异常文案保持 TypeName: message（兼容既有测试）。
    """
    raw: Any = None
    error = ""
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="dialog-anno")
    try:
        future = executor.submit(_call_client, client, messages, limit)
        # 客户端自身超时为 limit；这里只多留 0.2s 兜底，避免整体等待被拖长
        raw = future.result(timeout=limit + 0.2)
    except FutureTimeoutError:
        error = "timeout>%.1fs" % limit
        logger.warning("对话批注%s超时（>%.1fs）", label, limit)
    except Exception as exc:  # 模型不可用/客户端自身超时等：静默失败
        error = "%s: %s" % (type(exc).__name__, _clip(exc, 120))
        logger.warning("对话批注%s失败：%s", label, error)
    finally:
        executor.shutdown(wait=False)
    return raw, error


def annotate_dialog(
    client: Any,
    lines: Sequence[Any],
    window: Optional[Dict[str, Any]] = None,
    clue: Optional[Dict[str, Any]] = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    model_name: str = "",
    risk_dir: Any = "",
    fallback_client: Any = None,
    fallback_model_name: str = "",
) -> Dict[str, Any]:
    """调用 7B 批注 + 严格校验；7B 失败且配置 4B 时同 prompt 兜底重试一次。

    判级收口 §1.3/§1.4 + P0 §1.3：
    - 主判 risk_dir（显式入参 → clue → window）透传给 prompt 与校验，批注 risk 强制覆盖；
    - 模型异常/超时 → status=failed + ai_unavailable=true（AI 不可用，不伪造批注）；
    - 正常返回但校验失败 → status=failed + ai_unavailable=false；
    - 7B 失败（异常/超时/非 dict/校验失败）且 fallback_client 非空 → 用同一
      messages/window/lines/risk_dir 调 4B 恰一次；4B 合法则返回 4B 批注并标
      model.fallback=true（name 为 4B 模型名，默认 qwen3-4b-awq）；
    - 两侧都失败 → status=failed、lines=[]、summary={}，error 保留主/4B 失败原因；
    - ai_unavailable：仅最终失败时按「任一侧调用异常/超时为 true、两侧都只是
      返回非法 JSON 为 false」；4B 兜底成功（ready/valid）恒为 false，避免误标整卡 AI 不可用；
    - 不传 fallback_client 时保持旧行为（7B 成功时 model 补充 fallback=false）。
    """
    primary = _resolve_risk_dir(risk_dir, clue, window)
    started = time.monotonic()
    try:
        limit = max(0.1, float(timeout_s))
    except (TypeError, ValueError):
        limit = DEFAULT_TIMEOUT_S
    messages = build_annotation_messages(lines, window, clue, risk_dir=primary)
    primary_name = str(model_name or "")
    # 兜底批注/失败元数据里追溯 7B：显式 model_name 优先，缺省回退主客户端 client.model。
    primary_model_ref = primary_name or str(getattr(client, "model", "") or "")

    raw, error = _invoke_client_once(client, messages, limit)
    annotation = validate_annotation(raw, lines, window, risk_dir=primary)
    if error:
        annotation["status"] = STATUS_FAILED
        annotation["valid"] = False
        annotation["error"] = error
    primary_ok = bool(annotation.get("valid")) and not error
    primary_error = (
        "" if primary_ok else str(annotation.get("error") or error or "invalid_annotation")
    )

    if fallback_client is None:
        # 未配置 4B：保持旧失败行为（error/model 原样）；7B 成功补 fallback=false。
        latency_ms = round((time.monotonic() - started) * 1000.0, 1)
        # AI 不可用（异常/超时）必须打标；正常返回但校验失败不是「AI 不可用」。
        annotation["ai_unavailable"] = bool(error)
        annotation["model"] = {
            "name": primary_name,
            "latency_ms": latency_ms,
        }
        if primary_ok:
            annotation["model"]["fallback"] = False
        return annotation

    if primary_ok:
        latency_ms = round((time.monotonic() - started) * 1000.0, 1)
        annotation["ai_unavailable"] = False
        annotation["model"] = {
            "name": primary_name,
            "latency_ms": latency_ms,
            "fallback": False,
        }
        return annotation

    # 7B 失败：同一 messages/window/lines/risk_dir 用 4B 重试恰一次（不循环）。
    fb_name = _fallback_model_name(fallback_client, fallback_model_name)
    fb_raw, fb_error = _invoke_client_once(
        fallback_client, messages, limit, label="（4B 兜底）"
    )
    fb_annotation = validate_annotation(fb_raw, lines, window, risk_dir=primary)
    if fb_error:
        fb_annotation["status"] = STATUS_FAILED
        fb_annotation["valid"] = False
        fb_annotation["error"] = fb_error
    fb_ok = bool(fb_annotation.get("valid")) and not fb_error
    fb_reason = (
        "" if fb_ok else str(fb_annotation.get("error") or fb_error or "invalid_annotation")
    )
    latency_ms = round((time.monotonic() - started) * 1000.0, 1)
    # 最终失败时才按「任一侧调用异常/超时 → AI 不可用；两侧都只是非法 JSON → 否」。
    ai_unavailable = bool(error or fb_error)

    if fb_ok:
        # 4B 兜底成功：批注可用，不把整卡标成 AI 不可用（primary_model/primary_error 仍可追溯）。
        fb_annotation["ai_unavailable"] = False
        fb_annotation["model"] = {
            "name": fb_name,
            "latency_ms": latency_ms,
            "fallback": True,
            "primary_model": primary_model_ref,
            "primary_error": primary_error,
        }
        return fb_annotation

    # 两侧都失败：不伪造任何批注内容（lines=[]、summary={}），error 保留两侧原因。
    combined_error = "primary(7B): %s; fallback(4B): %s" % (primary_error, fb_reason)
    failed = failed_annotation(window, error=combined_error, ai_unavailable=ai_unavailable)
    failed["error"] = combined_error  # 避免 failed_annotation 的 160 截断丢掉 4B 原因
    failed["model"] = {
        "name": primary_name,
        "latency_ms": latency_ms,
        "fallback": True,
        "primary_model": primary_model_ref,
        "primary_error": primary_error,
        "fallback_model": fb_name,
        "fallback_error": fb_reason,
    }
    return failed


def window_from_candidates(
    candidates: Sequence[Dict[str, Any]], window_ms: int
) -> Optional[Dict[str, Any]]:
    """由窗口候选句推导 60s 窗口 [start_ts, start_ts+window_ms]。"""
    timestamps: List[int] = []
    for item in candidates or []:
        try:
            timestamps.append(int(item.get("ts")))
        except (TypeError, ValueError):
            continue
    if not timestamps:
        return None
    start = min(timestamps)
    try:
        span = max(1, int(window_ms))
    except (TypeError, ValueError):
        span = 60_000
    return {"start_ts": start, "end_ts": start + span}


def dialogue_lines(
    entries: Sequence[Any],
    window: Dict[str, Any],
    max_lines: int = MAX_LINES,
) -> List[Dict[str, Any]]:
    """窗口内整段对话（按 ts 正序、去重、最多 max_lines 句），idx 从 1 开始。"""
    try:
        start = int(window.get("start_ts"))
        end = int(window.get("end_ts"))
    except (TypeError, ValueError, AttributeError):
        return []
    rows: List[Tuple[int, str]] = []
    for item in entries or []:
        if not isinstance(item, dict):
            continue
        text = str(item.get("text") or "").strip()
        try:
            ts = int(item.get("ts"))
        except (TypeError, ValueError):
            continue
        if not text or not (start <= ts <= end):
            continue
        rows.append((ts, text))
    rows.sort(key=lambda pair: pair[0])
    seen: set = set()
    result: List[Dict[str, Any]] = []
    for ts, text in rows:
        if (ts, text) in seen:
            continue
        seen.add((ts, text))
        result.append({"idx": len(result) + 1, "ts": ts, "text": text})
        if len(result) >= max(1, int(max_lines)):
            break
    return result


def has_annotation(clue: Optional[Dict[str, Any]]) -> bool:
    """该线索是否已经写入 pending/ready 批注（幂等去重）。

    pending 只在 TTL 内视为已批注：服务在批注线程执行中被重启时，超时 pending
    不再阻止下一轮重试，避免卡片永远停在「AI 批注中…」。
    """
    explain = (clue or {}).get("explain")
    if not isinstance(explain, dict):
        return False
    annotation = explain.get("dialog_annotation")
    if not isinstance(annotation, dict):
        return False
    status = str(annotation.get("status") or "")
    if status == STATUS_READY:
        return True
    if status != STATUS_PENDING:
        return False
    window = annotation.get("window") if isinstance(annotation.get("window"), dict) else {}
    try:
        end_ts = int(window.get("end_ts"))
    except (TypeError, ValueError):
        return True  # 无窗口信息：保守视为已批注，交给 window_key 兜底
    return int(time.time() * 1000) <= end_ts + PENDING_TTL_MS


def pick_trigger_clue(
    clues: Optional[Sequence[Dict[str, Any]]],
) -> Optional[Dict[str, Any]]:
    """窗口内选择触发线索：未被批注的优先，等级高（L1>L2>L3）优先，同级取最新。

    返回 None 表示普通窗口（无线索）或窗口内线索都已有批注（幂等：不再调模型）。
    """
    candidates = [
        dict(item)
        for item in (clues or [])
        if isinstance(item, dict)
        and str(item.get("clue_id") or "").strip()
        and not has_annotation(item)
    ]
    if not candidates:
        return None

    def sort_key(item: Dict[str, Any]) -> Tuple[int, int]:
        try:
            level = int(item.get("level") or 3)
        except (TypeError, ValueError):
            level = 3
        try:
            ts = int(item.get("ts") or 0)
        except (TypeError, ValueError):
            ts = 0
        return (level, -ts)

    return sorted(candidates, key=sort_key)[0]


def window_key(session_id: str, start_ts: Any) -> str:
    """同窗口幂等键：会话 + 窗口起点。"""
    try:
        start = int(start_ts)
    except (TypeError, ValueError):
        start = 0
    return "%s|%d" % (str(session_id or ""), start)


def merge_annotation(
    explain: Any, annotation: Optional[Dict[str, Any]]
) -> Dict[str, Any]:
    """把批注合并进 explain（保留原判级解释字段，不改动任何判级字段）。"""
    base = dict(explain) if isinstance(explain, dict) else {}
    if isinstance(annotation, dict):
        base["dialog_annotation"] = annotation
    return base


__all__ = [
    "SCHEMA",
    "STATUS_PENDING",
    "STATUS_READY",
    "STATUS_FAILED",
    "ROLE_EXPLAIN_ONLY",
    "RISK_TYPES",
    "RISKS",
    "LEVEL_HINTS",
    "DEFAULT_TIMEOUT_S",
    "DEFAULT_FALLBACK_MODEL",
    "PROMPT_HEADER_BUDGET",
    "PROMPT_TAIL_BUDGET",
    "PROMPT_HEADER_LINE_CLIP",
    "PROMPT_TAIL_LINE_CLIP",
    "MAX_LINES",
    "ANNOTATION_SCHEMA_HINT",
    "normalize_risk",
    "build_annotation_messages",
    "validate_annotation",
    "pending_annotation",
    "failed_annotation",
    "annotate_dialog",
    "window_from_candidates",
    "dialogue_lines",
    "has_annotation",
    "pick_trigger_clue",
    "window_key",
    "merge_annotation",
]
