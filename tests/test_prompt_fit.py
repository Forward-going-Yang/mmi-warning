# -*- coding: utf-8 -*-
"""prompt 裁剪防回归测试（判级 P0 总计划 §1.4 / AI-3 任务书 §4）。

覆盖（按 Lead 2026-12-18 严格契约，不做 xfail）：
1. LLMClient._prompt_budget_chars() 预算公式与 _fit_messages 基础边界；
2. 判级 prompt：短（R01 同款）/ 长上下文（4×120 字）/ 长目标（200 字）/
   超长目标（400 字取前 300），覆盖直接 _fit_messages 与生产 chat_json 组装
   （新紧凑场景 schema、旧 CONTEXT_SCHEMA_HINT 两种 system）；
3. 批注 prompt：短 lines（3 行全量原文）/ 长 lines（30 行，idx15/idx20 关键句），
   覆盖直接 _fit_messages 与生产 chat_json 组装。

为什么必须测 chat_json 组装后的 fitted messages（而不是只测 prompt 字符串）：
- 判级生产路径 CenterPipeline._context_semantic_review 先
  build_context_review_prompt(..., persona=..., include_schema=False)，再调
  client.chat_json([{role: user, content: prompt}], schema_hint=<场景/完整 schema>,
  max_tokens=384)；chat_json 会先拼 system（说明 + schema_hint），随后
  _fit_messages 保留 system + 最后一条 user，并裁剪到预算内。
- 批注生产路径 dialog_annotate.build_annotation_messages(...) 返回 user 消息，同样经
  chat_json(schema_hint=ANNOTATION_SCHEMA_HINT, max_tokens=768) 加 system 后裁剪。
- 只传 user 给 _fit_messages 会漏掉 system 占用的预算（判级旧 system 约 520 字、
  批注旧 system 约 330 字），造成「单测绿、生产丢目标句」的假绿（QA 2026-12-18 实测）。

全部测试离线、确定性：只构造 LLMClient 离线对象；生产路径把 _request 换成记录器
捕获 chat_json 实际发送的 fitted messages，不访问网络/模型。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence

import pytest

from app import dialog_annotate as da
from app import grading_context as gc
from app.adapters.llm import LLMClient
from app.pipeline import CenterPipeline, REVIEWER_PERSONAS


# ---------------------------------------------------------------------------
# 通用辅助：离线客户端、生产 chat_json 组装、裁剪断言
# ---------------------------------------------------------------------------

GRADING_SCHEMA_KEYS = (
    '"semantic"',
    '"risk_dir"',
    '"evidence_quote"',
    '"confidence"',
)
SCENE_SCHEMA_KEYS = (
    '"in_scope"',
    '"scene_kind"',
    '"scene_reason"',
    '"scene_confidence"',
)
ANNOTATION_SCHEMA_KEYS = (
    '"lines"',
    '"idx"',
    '"risk"',
    '"evidence"',
    '"annotation"',
    '"summary"',
)


def _make_client(context_limit: int = 2048, max_tokens: int = 1024) -> LLMClient:
    """构造离线 LLMClient（不联网）：base_url 指向不可达端口、禁止重试。"""
    return LLMClient(
        base_url="http://127.0.0.1:9/v1",
        model="offline-prompt-fit",
        max_tokens=max_tokens,
        context_limit=context_limit,
        timeout_s=0.01,
        max_retries=0,
    )


def _chat_json_fitted_messages(
    client: LLMClient,
    messages: List[Dict[str, str]],
    *,
    schema_hint: str,
    max_tokens: int,
) -> List[Dict[str, str]]:
    """离线执行 chat_json 的 system 组装 + _fit_messages，返回实际将发送的 messages。

    与生产调用一致：chat_json 先插 system（CHAT_SYSTEM_BASE + "\\nJSON 结构：" +
    schema_hint），再走 chat → _fit_messages，最后 _request 发送 payload。此函数把
    _request 换成记录器，既验证真实组装顺序，又保证零网络请求。
    """
    captured: Dict[str, Any] = {}

    def _fake_request(
        method: str, path: str, payload: Any = None, timeout: Any = None
    ) -> Dict[str, Any]:
        captured["messages"] = [dict(item) for item in (payload or {}).get("messages", [])]
        return {"choices": [{"message": {"content": '{"ok": true}'}}]}

    original = client._request
    client._request = _fake_request  # type: ignore[method-assign]
    try:
        client.chat_json(
            messages,
            schema_hint=schema_hint,
            attempts=1,
            max_tokens=max_tokens,
            retries=0,
        )
    finally:
        client._request = original  # type: ignore[method-assign]
    assert captured.get("messages"), "未捕获到 chat_json 实际发送的 messages"
    return captured["messages"]


def _fitted_text(messages: Sequence[Dict[str, str]]) -> str:
    return "\n".join(str(item.get("content") or "") for item in messages)


def _fitted_user_text(messages: Sequence[Dict[str, str]]) -> str:
    users = [item for item in messages if item.get("role") != "system"]
    return str(users[-1].get("content") or "") if users else ""


def _total_chars(messages: Sequence[Dict[str, str]]) -> int:
    return sum(len(str(item.get("content") or "")) for item in messages)


def _assert_clipped(
    fitted: Sequence[Dict[str, str]], original_prompt: str, budget: int
) -> None:
    """断言：fit 后总字符 <= budget，且 user 文本确实比原始 prompt 短（发生了裁剪）。"""
    total = _total_chars(fitted)
    assert total <= budget, "fitted 总字符 %d 超过预算 %d" % (total, budget)
    user = _fitted_user_text(fitted)
    assert len(user) < len(original_prompt), (
        "未发生裁剪：fitted user=%d 字符，原始 prompt=%d 字符，budget=%d"
        % (len(user), len(original_prompt), budget)
    )


def _assert_tokens(text: str, tokens: Sequence[str], label: str = "") -> None:
    missing = [token for token in tokens if token not in text]
    assert not missing, "%s缺少关键内容 %r（fitted 文本长度=%d）" % (
        label,
        missing,
        len(text),
    )


# ---------------------------------------------------------------------------
# 判级 prompt fixtures（与 pipeline / QA R01 生产构造字段一致）
# ---------------------------------------------------------------------------

# 短 payload：QA R01 同款（再过来我捅死你），前后句均为短句全文。
GRADING_TARGET = "再过来我捅死你"
GRADING_PREV_TEXTS = ("你他妈别过来", "退后")
GRADING_NEXT_TEXTS = ("别冲动，把刀放下",)


def _pad_context(prefix: str, pad_char: str, length: int = 120) -> str:
    """构造 120 字长上下文：开头是唯一暗号前缀，后接填充字。"""
    assert len(prefix) < length
    return prefix + pad_char * (length - len(prefix))


# 长上下文：4 条 × 120 字；每条开头唯一暗号前缀必须在 fitted 中可见。
GRADING_LONG_CONTEXT_PREFIXES = (
    "前文暗号甲：老张说今晚要动手，别让管教听见。",
    "前文暗号乙：老王说刀已经藏好了，等信号。",
    "后文暗号丙：老李说巡查换班在十点，别乱来。",
    "后文暗号丁：老赵说明天放风时把东西带进来。",
)
GRADING_LONG_CONTEXT_TEXTS = (
    _pad_context(GRADING_LONG_CONTEXT_PREFIXES[0], "甲"),
    _pad_context(GRADING_LONG_CONTEXT_PREFIXES[1], "乙"),
    _pad_context(GRADING_LONG_CONTEXT_PREFIXES[2], "丙"),
    _pad_context(GRADING_LONG_CONTEXT_PREFIXES[3], "丁"),
)
GRADING_LONG_PREV = (
    {"ts": 1000, "text": GRADING_LONG_CONTEXT_TEXTS[0]},
    {"ts": 2000, "text": GRADING_LONG_CONTEXT_TEXTS[1]},
)
GRADING_LONG_NEXT = (
    {"ts": 4000, "text": GRADING_LONG_CONTEXT_TEXTS[2]},
    {"ts": 5000, "text": GRADING_LONG_CONTEXT_TEXTS[3]},
)

# 长目标：200 字（<=300，prompt 的 transcript[:300] 能完整容纳），开头带唯一标记。
GRADING_LONG_TARGET_MARKER = "长目标唯一标记青龙"
GRADING_LONG_TARGET = (
    GRADING_LONG_TARGET_MARKER + "：我今晚要翻墙跑出去，" + "然后再想办法躲开管教巡查" * 18
)[:200]

# 超长目标：400 字；prompt 正文只取 transcript[:300]，fitted 至少应保留前 300 字。
GRADING_OVERLONG_TARGET = (
    GRADING_LONG_TARGET_MARKER + "：我今晚要翻墙跑出去，" + "然后再想办法躲开管教巡查" * 40
)[:400]


def _short_payload() -> Dict[str, Any]:
    return {
        "transcript": GRADING_TARGET,
        "context_prev": [
            {"ts": 1000, "text": GRADING_PREV_TEXTS[0]},
            {"ts": 2000, "text": GRADING_PREV_TEXTS[1]},
        ],
        "context_next": [{"ts": 4000, "text": GRADING_NEXT_TEXTS[0]}],
        "hard_terms": ["捅死你", "刀"],
        "keyword_hits": ["捅死你"],
        "acoustic_events": [],
        "baseline": None,
    }


def _grading_payload(
    transcript: str = GRADING_TARGET,
    prev: Optional[Sequence[Dict[str, Any]]] = None,
    next_: Optional[Sequence[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    base = _short_payload()
    base["transcript"] = transcript
    if prev is not None:
        base["context_prev"] = list(prev)
    if next_ is not None:
        base["context_next"] = list(next_)
    return base


def _long_context_payload() -> Dict[str, Any]:
    return _grading_payload(prev=GRADING_LONG_PREV, next_=GRADING_LONG_NEXT)


def _grading_prompt(payload: Dict[str, Any]) -> str:
    """任务书要求的直接构造方式：build_context_review_prompt(payload)。"""
    return gc.build_context_review_prompt(payload)


def _grading_production_prompt(payload: Dict[str, Any]) -> str:
    """与 CenterPipeline._context_semantic_review 一致的构造参数。"""
    return gc.build_context_review_prompt(
        payload,
        persona=REVIEWER_PERSONAS.get("reviewer_a", ""),
        include_schema=False,
    )


def _assert_short_context_present(text: str) -> None:
    for token in GRADING_PREV_TEXTS + GRADING_NEXT_TEXTS:
        assert token in text, "短上下文 %r 未进入 fitted prompt" % (token,)


def _assert_long_context_prefixes_present(text: str) -> None:
    for prefix in GRADING_LONG_CONTEXT_PREFIXES:
        assert prefix in text, "长上下文首段标记 %r 未进入 fitted prompt" % (prefix,)


# ---------------------------------------------------------------------------
# 批注 prompt fixtures
# ---------------------------------------------------------------------------

ANNOTATION_LINES = [
    {"idx": 1, "text": "今天真累，哎，小明呢"},
    {"idx": 2, "text": "听说他自杀了"},
    {"idx": 3, "text": "明天翻墙跑出去"},
]
ANNOTATION_WINDOW = {"start_ts": 1000, "end_ts": 61000, "clue_id": "C-000001"}
ANNOTATION_CLUE = {"level": 2, "risk_dir": "escape"}
ANNOTATION_KEY_LINES = ("听说他自杀了", "明天翻墙跑出去")


def _long_annotation_lines(total: int = 30) -> List[Dict[str, Any]]:
    """长窗口：30 行对话；关键风险句在中间（idx15 / idx20），其余为长填充行。"""
    lines: List[Dict[str, Any]] = []
    for idx in range(1, total + 1):
        if idx == 15:
            text = "听说他自杀了"
        elif idx == 20:
            text = "明天翻墙跑出去"
        else:
            text = "第%02d句：" % idx + "闲聊内容" * 18
        lines.append({"idx": idx, "text": text})
    return lines


def _annotation_messages(
    lines: Sequence[Any], mode: str = "clue"
) -> List[Dict[str, str]]:
    """clue/risk_dir 两种主判方向入口都覆盖。"""
    if mode == "risk_dir":
        return da.build_annotation_messages(lines, ANNOTATION_WINDOW, None, risk_dir="escape")
    return da.build_annotation_messages(lines, ANNOTATION_WINDOW, ANNOTATION_CLUE)


def _assert_annotation_contract(text: str, label: str) -> None:
    _assert_tokens(
        text,
        ANNOTATION_KEY_LINES + ("只输出 JSON",) + ANNOTATION_SCHEMA_KEYS,
        label=label,
    )


# ---------------------------------------------------------------------------
# 1) LLMClient._fit_messages 预算与边界
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "context_limit,max_tokens,expected",
    [
        (2048, 768, 1248),  # 任务书点名：2048 - 768 - 32
        (2048, 1024, 992),  # 生产默认：2048 - 1024 - 32
        (2048, 512, 1504),
        (1024, 512, 480),
        (4096, 768, 3296),
        (512, 512, 256),  # 下限：max(256, 512-512-32)
        (2048, 2048, 256),  # 下限：max(256, -32)
        (128, 1, 464),  # 参数钳制：context_limit>=512, max_tokens>=16
    ],
)
def test_prompt_budget_formula(context_limit: int, max_tokens: int, expected: int) -> None:
    client = _make_client(context_limit=context_limit, max_tokens=max_tokens)
    assert client._prompt_budget_chars() == expected


def test_fit_messages_keeps_system_and_last_non_system_only() -> None:
    client = _make_client(max_tokens=768)
    budget = client._prompt_budget_chars()
    system = "SYSTEM-规则：只输出 JSON。"
    old_user = "OLD-非最后一条非 system 消息，应被丢弃"
    target = "TAIL-目标句-必须保留"
    prompt = "HEAD-" + "x" * 4000 + target
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": old_user},
        {"role": "user", "content": prompt},
    ]

    fitted = client._fit_messages(messages)

    assert [item["role"] for item in fitted] == ["system", "user"]
    assert fitted[0]["content"] == system
    assert old_user not in _fitted_user_text(fitted)
    assert target in _fitted_user_text(fitted)
    assert target in _fitted_text(fitted)
    _assert_clipped(fitted, prompt, budget)
    # 不原地改写调用方输入
    assert messages[1]["content"] == old_user
    assert messages[2]["content"] == prompt


def test_fit_messages_without_system_uses_full_budget_and_keeps_tail() -> None:
    client = _make_client(max_tokens=1024)
    budget = client._prompt_budget_chars()
    target = "TAIL-目标句-无 system 也要保留"
    prompt = "HEAD-" + "x" * 4000 + target

    fitted = client._fit_messages([{"role": "user", "content": prompt}])

    assert len(fitted) == 1
    assert target in fitted[0]["content"]
    _assert_clipped(fitted, prompt, budget)


@pytest.mark.parametrize("max_tokens", [768, 1024])
def test_fit_messages_system_plus_long_user_within_budget(max_tokens: int) -> None:
    client = _make_client(max_tokens=max_tokens)
    budget = client._prompt_budget_chars()
    system = "SYSTEM-" + "S" * 300
    target = "TAIL-目标句-必须保留"
    prompt = "HEAD-" + "x" * 4000 + target

    fitted = client._fit_messages([
        {"role": "system", "content": system},
        {"role": "user", "content": prompt},
    ])

    assert fitted[0]["content"] == system
    assert target in fitted[-1]["content"]
    _assert_clipped(fitted, prompt, budget)


def test_fit_messages_keeps_short_prompt_untouched() -> None:
    client = _make_client(max_tokens=768)
    messages = [{"role": "system", "content": "SYS"}, {"role": "user", "content": "短 prompt"}]
    assert client._fit_messages(messages) == messages


# ---------------------------------------------------------------------------
# 2) 判级 prompt：短 / 长上下文 / 长目标 / 超长目标 + 生产组装
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "prompt_factory",
    [_grading_prompt, _grading_production_prompt],
    ids=["include_schema", "production_no_schema"],
)
@pytest.mark.parametrize("max_tokens", [768, 1024])
def test_grading_prompt_short_direct_fit_keeps_target_context_schema(
    max_tokens: int, prompt_factory
) -> None:
    client = _make_client(max_tokens=max_tokens)
    budget = client._prompt_budget_chars()
    prompt = prompt_factory(_short_payload())

    assert len(prompt) > budget
    fitted = client._fit_messages([{"role": "user", "content": prompt}])
    user = _fitted_user_text(fitted)

    _assert_clipped(fitted, prompt, budget)
    _assert_tokens(
        user,
        (GRADING_TARGET, "只输出 JSON") + GRADING_SCHEMA_KEYS,
        label="判级短 prompt fitted user ",
    )
    _assert_short_context_present(user)


@pytest.mark.parametrize("max_tokens", [768, 1024])
def test_grading_prompt_long_context_direct_fit_keeps_target_and_context_markers(
    max_tokens: int,
) -> None:
    client = _make_client(max_tokens=max_tokens)
    budget = client._prompt_budget_chars()
    prompt = _grading_prompt(_long_context_payload())

    assert len(prompt) > budget
    fitted = client._fit_messages([{"role": "user", "content": prompt}])
    user = _fitted_user_text(fitted)

    _assert_clipped(fitted, prompt, budget)
    _assert_tokens(
        user,
        (GRADING_TARGET, "只输出 JSON") + GRADING_SCHEMA_KEYS,
        label="判级长上下文 fitted user ",
    )
    _assert_long_context_prefixes_present(user)


@pytest.mark.parametrize("max_tokens", [768, 1024])
def test_grading_prompt_long_target_direct_fit_keeps_full_target(max_tokens: int) -> None:
    client = _make_client(max_tokens=max_tokens)
    budget = client._prompt_budget_chars()
    prompt = _grading_prompt(_grading_payload(transcript=GRADING_LONG_TARGET))

    assert len(prompt) > budget
    fitted = client._fit_messages([{"role": "user", "content": prompt}])
    user = _fitted_user_text(fitted)

    _assert_clipped(fitted, prompt, budget)
    _assert_tokens(
        user,
        (GRADING_LONG_TARGET, "只输出 JSON") + GRADING_SCHEMA_KEYS,
        label="判级长目标 fitted user ",
    )
    _assert_short_context_present(user)


@pytest.mark.parametrize("max_tokens", [768, 1024])
def test_grading_prompt_overlong_target_direct_fit_keeps_target_prefix(max_tokens: int) -> None:
    client = _make_client(max_tokens=max_tokens)
    budget = client._prompt_budget_chars()
    prompt = _grading_prompt(_grading_payload(transcript=GRADING_OVERLONG_TARGET))

    assert len(prompt) > budget
    fitted = client._fit_messages([{"role": "user", "content": prompt}])
    user = _fitted_user_text(fitted)

    _assert_clipped(fitted, prompt, budget)
    _assert_tokens(
        user,
        (GRADING_LONG_TARGET_MARKER, GRADING_OVERLONG_TARGET[:300], "只输出 JSON")
        + GRADING_SCHEMA_KEYS,
        label="判级超长目标 fitted user ",
    )
    _assert_short_context_present(user)


@pytest.mark.parametrize("max_tokens", [768, 1024])
def test_grading_chat_json_compact_scene_short_keeps_target_context_json(max_tokens: int) -> None:
    """新生产路径：system 用紧凑场景 schema（CONTEXT_SCENE_SCHEMA_HINT），尾块自带判级 schema。"""
    client = _make_client(max_tokens=max_tokens)
    budget = client._prompt_budget_chars()
    prompt = _grading_production_prompt(_short_payload())
    fitted = _chat_json_fitted_messages(
        client,
        [{"role": "user", "content": prompt}],
        schema_hint=gc.CONTEXT_SCENE_SCHEMA_HINT,
        max_tokens=384,  # 与 pipeline._context_semantic_review 一致
    )
    text = _fitted_text(fitted)

    assert len(prompt) > budget
    _assert_clipped(fitted, prompt, budget)
    _assert_tokens(
        text,
        (GRADING_TARGET, "只输出 JSON") + GRADING_SCHEMA_KEYS + SCENE_SCHEMA_KEYS,
        label="判级生产短路径（紧凑场景 schema）fitted text ",
    )
    _assert_short_context_present(text)


@pytest.mark.parametrize("max_tokens", [768, 1024])
def test_grading_chat_json_old_production_short_still_keeps_target_context_json(
    max_tokens: int,
) -> None:
    """旧生产路径（system 仍塞 452 字 CONTEXT_SCHEMA_HINT）短 payload 也必须保住目标/上下文/只输出 JSON。"""
    client = _make_client(max_tokens=max_tokens)
    budget = client._prompt_budget_chars()
    prompt = _grading_production_prompt(_short_payload())
    fitted = _chat_json_fitted_messages(
        client,
        [{"role": "user", "content": prompt}],
        schema_hint=gc.CONTEXT_SCHEMA_HINT,
        max_tokens=384,
    )
    text = _fitted_text(fitted)

    assert len(prompt) > budget
    _assert_clipped(fitted, prompt, budget)
    _assert_tokens(
        text,
        (GRADING_TARGET, "只输出 JSON") + GRADING_SCHEMA_KEYS,
        label="判级旧生产短路径 fitted text ",
    )
    _assert_short_context_present(text)


@pytest.mark.parametrize("max_tokens", [768, 1024])
def test_grading_chat_json_compact_scene_long_context_keeps_target_and_prefixes(
    max_tokens: int,
) -> None:
    client = _make_client(max_tokens=max_tokens)
    budget = client._prompt_budget_chars()
    prompt = _grading_production_prompt(_long_context_payload())
    fitted = _chat_json_fitted_messages(
        client,
        [{"role": "user", "content": prompt}],
        schema_hint=gc.CONTEXT_SCENE_SCHEMA_HINT,
        max_tokens=384,
    )
    text = _fitted_text(fitted)

    assert len(prompt) > budget
    _assert_clipped(fitted, prompt, budget)
    _assert_tokens(
        text,
        (GRADING_TARGET, "只输出 JSON") + GRADING_SCHEMA_KEYS,
        label="判级生产长上下文 fitted text ",
    )
    _assert_long_context_prefixes_present(text)


@pytest.mark.parametrize("max_tokens", [768, 1024])
def test_grading_chat_json_compact_scene_long_target_keeps_full_target(max_tokens: int) -> None:
    client = _make_client(max_tokens=max_tokens)
    budget = client._prompt_budget_chars()
    prompt = _grading_production_prompt(_grading_payload(transcript=GRADING_LONG_TARGET))
    fitted = _chat_json_fitted_messages(
        client,
        [{"role": "user", "content": prompt}],
        schema_hint=gc.CONTEXT_SCENE_SCHEMA_HINT,
        max_tokens=384,
    )
    text = _fitted_text(fitted)

    assert len(prompt) > budget
    _assert_clipped(fitted, prompt, budget)
    _assert_tokens(
        text,
        (GRADING_LONG_TARGET, "只输出 JSON") + GRADING_SCHEMA_KEYS,
        label="判级生产长目标 fitted text ",
    )
    _assert_short_context_present(text)


@pytest.mark.parametrize("max_tokens", [768, 1024])
def test_pipeline_context_semantic_review_uses_compact_scene_schema_and_keeps_target(
    max_tokens: int,
) -> None:
    """真实生产入口 CenterPipeline._context_semantic_review：离线替换 _request，
    验证 system 切到紧凑场景 schema，且 fitted messages 仍含目标句/上下文/只输出 JSON/schema。
    """
    client = _make_client(max_tokens=max_tokens)
    budget = client._prompt_budget_chars()
    captured: Dict[str, Any] = {}

    def _fake_request(
        method: str, path: str, payload: Any = None, timeout: Any = None
    ) -> Dict[str, Any]:
        captured["messages"] = [dict(item) for item in (payload or {}).get("messages", [])]
        return {
            "choices": [
                {
                    "message": {
                        "content": (
                            '{"semantic":"uncertain","risk_dir":"none",'
                            '"evidence_quote":"","confidence":0.2,"reason":"离线桩",'
                            '"in_scope":"in_scope","scene_kind":"cell",'
                            '"scene_reason":"离线桩","scene_confidence":0.5,"plan":false}'
                        )
                    }
                }
            ]
        }

    client._request = _fake_request  # type: ignore[method-assign]
    pipe = CenterPipeline.__new__(CenterPipeline)
    pipe.llm = client
    pipe.llm_secondary = None
    pipe._module_enabled = lambda name: True  # type: ignore[method-assign]

    review = pipe._context_semantic_review(_short_payload())
    fitted = captured.get("messages") or []
    text = _fitted_text(fitted)
    system = next(
        (str(item.get("content") or "") for item in fitted if item.get("role") == "system"),
        "",
    )

    assert review.get("available") is True
    assert fitted, "_context_semantic_review 未通过 chat_json 发送请求"
    # 生产 system 应为紧凑场景 schema（不再是 452 字 CONTEXT_SCHEMA_HINT）。
    for key in SCENE_SCHEMA_KEYS:
        assert key in system, "生产 system 缺少紧凑场景键 %r" % (key,)
    for key in GRADING_SCHEMA_KEYS:
        assert key not in system, "生产 system 不应再塞判级 schema 键 %r" % (key,)
    # fitted 文本由 prompt 头/尾块承载目标句、上下文、只输出 JSON 与判级 schema。
    _assert_tokens(
        text,
        (GRADING_TARGET, "只输出 JSON") + GRADING_SCHEMA_KEYS,
        label="真实 pipeline fitted text ",
    )
    _assert_short_context_present(text)
    _assert_clipped(fitted, _grading_production_prompt(_short_payload()), budget)


# ---------------------------------------------------------------------------
# 3) 批注 prompt：短 / 长 lines（clue 与 risk_dir 两种入口）+ 生产组装
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["clue", "risk_dir"])
@pytest.mark.parametrize("max_tokens", [768, 1024])
def test_annotation_prompt_short_direct_fit_keeps_all_dialog_and_schema(
    max_tokens: int, mode: str
) -> None:
    client = _make_client(max_tokens=max_tokens)
    budget = client._prompt_budget_chars()
    messages = _annotation_messages(ANNOTATION_LINES, mode)
    prompt = messages[0]["content"]
    fitted = client._fit_messages(messages)
    user = _fitted_user_text(fitted)

    assert len(prompt) > budget
    _assert_clipped(fitted, prompt, budget)
    _assert_tokens(
        user,
        tuple(line["text"] for line in ANNOTATION_LINES)
        + ("只输出 JSON",)
        + ANNOTATION_SCHEMA_KEYS,
        label="批注短 prompt fitted user ",
    )


@pytest.mark.parametrize("max_tokens", [768, 1024])
def test_annotation_prompt_long_lines_direct_fit_keeps_key_lines(max_tokens: int) -> None:
    client = _make_client(max_tokens=max_tokens)
    budget = client._prompt_budget_chars()
    messages = _annotation_messages(_long_annotation_lines(), "clue")
    prompt = messages[0]["content"]
    fitted = client._fit_messages(messages)
    user = _fitted_user_text(fitted)

    assert len(prompt) > budget
    for key in ANNOTATION_KEY_LINES:
        assert key in prompt, "原始批注 prompt 缺少关键行 %r" % (key,)
    _assert_clipped(fitted, prompt, budget)
    _assert_annotation_contract(user, "批注长 lines fitted user ")


@pytest.mark.parametrize("max_tokens", [768, 1024])
def test_annotation_chat_json_path_short_keeps_all_dialog_and_json(max_tokens: int) -> None:
    """生产短批注：system=CHAT_SYSTEM_BASE+压缩后的 ANNOTATION_SCHEMA_HINT + user。"""
    client = _make_client(max_tokens=max_tokens)
    budget = client._prompt_budget_chars()
    messages = _annotation_messages(ANNOTATION_LINES, "clue")
    prompt = messages[0]["content"]
    fitted = _chat_json_fitted_messages(
        client,
        messages,
        schema_hint=da.ANNOTATION_SCHEMA_HINT,
        max_tokens=768,  # 与 dialog_annotate._call_client 一致
    )
    text = _fitted_text(fitted)

    assert len(prompt) > budget
    _assert_clipped(fitted, prompt, budget)
    _assert_tokens(
        text,
        tuple(line["text"] for line in ANNOTATION_LINES)
        + ("只输出 JSON",)
        + ANNOTATION_SCHEMA_KEYS,
        label="批注生产短路径 fitted text ",
    )


@pytest.mark.parametrize("max_tokens", [768, 1024])
def test_annotation_chat_json_path_long_lines_keeps_key_lines(max_tokens: int) -> None:
    client = _make_client(max_tokens=max_tokens)
    budget = client._prompt_budget_chars()
    messages = _annotation_messages(_long_annotation_lines(), "clue")
    prompt = messages[0]["content"]
    fitted = _chat_json_fitted_messages(
        client,
        messages,
        schema_hint=da.ANNOTATION_SCHEMA_HINT,
        max_tokens=768,
    )
    text = _fitted_text(fitted)

    assert len(prompt) > budget
    _assert_clipped(fitted, prompt, budget)
    _assert_annotation_contract(text, "批注生产长路径 fitted text ")


# ---------------------------------------------------------------------------
# 4) schema 常量契约（供生产 system 与尾块配合）
# ---------------------------------------------------------------------------


def test_context_scene_schema_hint_is_compact_and_legacy_context_schema_kept() -> None:
    """新紧凑场景 schema 只带场景键、远小于旧 452 字；旧 CONTEXT_SCHEMA_HINT 保留。"""
    legacy = gc.CONTEXT_SCHEMA_HINT
    for key in GRADING_SCHEMA_KEYS:
        assert key in legacy, "旧 CONTEXT_SCHEMA_HINT 缺少 %r" % (key,)
    scene = gc.CONTEXT_SCENE_SCHEMA_HINT
    assert scene, "缺少紧凑场景 schema 常量 CONTEXT_SCENE_SCHEMA_HINT"
    assert len(scene) < len(legacy)
    for key in SCENE_SCHEMA_KEYS:
        assert key in scene, "紧凑场景 schema 缺少 %r" % (key,)
    # 场景 schema 不再夹带判级 schema，避免占用 system 预算
    for key in GRADING_SCHEMA_KEYS:
        assert key not in scene


def test_annotation_schema_hint_compacted_keeps_contract_tokens() -> None:
    """批注 schema hint 压到 ~190 字，保留输出契约键与 risk 枚举。"""
    hint = da.ANNOTATION_SCHEMA_HINT
    assert 0 < len(hint) <= 230, (
        "ANNOTATION_SCHEMA_HINT 应压到 ~190 字（当前 %d），否则 system 挤占 tail 预算" % len(hint)
    )
    for token in ANNOTATION_SCHEMA_KEYS + ('"risk_types"', "suicide"):
        assert token in hint, "ANNOTATION_SCHEMA_HINT 缺少 %r" % (token,)
