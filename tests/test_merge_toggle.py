# -*- coding: utf-8 -*-
"""合并开关 + 判级收口配置测试（合同 §1.2 / §1.4 / §1.6）。

覆盖两层：

1) 配置层（app/config.py）：
   - ``grading.merge`` 默认 ``enabled=False`` / ``window_sec=60``；overrides 覆盖生效；
     非法 ``window_sec``（0/-5/"abc"）回落 60；整个 merge 被写成 bool/str（环境变量或
     简写）时容错；YAML 路径同样生效；
   - ``grading.source_priority``：合法 risk_dir / default / "*"→default 保留，非法键值丢弃；
     输出顺序先按 ``threat_lexicon.RISK_DIRS`` 再 default；非 dict 输入回落到 ``{}``；
   - ``grading.long_utterance_split`` 默认 ``enabled=False`` / ``max_chars=60`` /
     ``max_audio_s=20.0``；覆盖生效；非法值回落。

2) pipeline 行为层（app/pipeline.py 由 Lead 集成，本文件只断言合同行为）：
   - ``merge.enabled=False``：finalize 不调用 ``_emit_window_merge``，不出合并卡、
     不写 ``explain.context.merged_from``；
   - ``merge.enabled=True``：保持原行为（合并卡 ``corrections.merged=True`` +
     ``context.merged_from`` 非空），合并窗口取 ``merge.window_sec``；
   - 开关不影响上下文：``_context_semantic_review`` 收到的 payload 仍含
     ``context_prev`` / ``context_next``，且开关前后内容一致。

全部离线、确定性：不调真实 LLM / 网络；慢路径定时器 ``_schedule_context_finalize``
与对话批注后台线程 ``_schedule_dialog_annotation`` 都 patch 成 no-op，不 sleep。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest import mock

import pytest

from app import config as config_mod
from app.db import Database
from app.pipeline import CenterPipeline

#: 同会话两句：第一句是弱风险候选（慢路径 L3 留档），第二句是威胁候选（慢路径 L2）；
#: 两句 30 秒间隔，落在 60 秒 / 30 秒合并窗口内。都避开快通道 L1 与直接威胁 AI 主判。
SESSION_ID = "cell-07-bed-01"
FIRST_TEXT = "我有点想死"
FIRST_TS = 1000
SECOND_TEXT = "信不信我弄死你"
SECOND_TS = 31000


# ---------------------------------------------------------------------------
# 公共桩：假 review / 离线 pipeline / 事件与 finalize
# ---------------------------------------------------------------------------


def _review(**overrides: Any) -> Dict[str, Any]:
    """慢路径假 review（不联网）：real_risk + 有效引用 + 监室场景。"""
    base: Dict[str, Any] = {
        "available": True,
        "semantic": "real_risk",
        "risk_dir": "assault",
        "confidence": 0.8,
        "reason": "复核",
        "quote": "弄死你",
        "quote_valid": True,
        "primary_model": "fake-7b",
        "secondary_model": "",
        "primary_latency_ms": 10,
        "secondary_latency_ms": None,
        "disagreement": False,
        "semantic_secondary": None,
        "scene": {"state": "in_scope", "kind": "cell", "reason": "监室", "confidence": 0.9},
    }
    base.update(overrides)
    return base


def _make_pipeline(base_path: Path, merge: Any = None):
    """建一条离线 center pipeline：临时 sqlite + 临时 expected/registry + push 关闭。"""
    base_path = Path(base_path)
    base_path.mkdir(parents=True, exist_ok=True)
    grading: Dict[str, Any] = {
        "mode": "context",
        "shadow_ai": {"enabled": False},
        "ai_review": {"enabled": False},
    }
    if merge is not None:
        grading["merge"] = merge
    cfg = config_mod.load_config(
        overrides={
            "db": {"path": str(base_path / "wscf.db"), "backend": "sqlite"},
            "grading": grading,
            "push": {"enabled": False},
            # 隔离仓库里的 service_expected.yaml/registry：可用性只由 disabled 决定。
            "services": {
                "mode": "split",
                "disabled": [],
                "expected_path": str(base_path / "service_expected.yaml"),
                "registry_path": str(base_path / "service_registry.yaml"),
            },
        }
    )
    db = Database(path=cfg.db.path, backend="sqlite")
    pipe = CenterPipeline(cfg, db)
    # 离线 + 确定性：不启动慢路径定时器，也不启动对话批注后台线程（会调真实 LLM）。
    pipe._schedule_context_finalize = lambda *args, **kwargs: None  # type: ignore[assignment]
    pipe._schedule_dialog_annotation = lambda *args, **kwargs: None  # type: ignore[assignment]
    return cfg, db, pipe


def _event(text: str, ts: int) -> Dict[str, Any]:
    return {
        "event_id": "E-%s" % ts,
        "ts": ts,
        "node_id": SESSION_ID,
        "type": "text",
        "text": text,
        "kws": [],
        "aed": [],
    }


def _feed(pipe: CenterPipeline) -> None:
    """用 _run_context 灌两条同会话句子，断言两句都进入候选缓冲。

    快通道是否立即出线索不在本用例断言范围（合并开关只看 finalize 行为），
    只要求两句都进 candidates —— 否则 finalize 窗口覆盖不到两句。
    """
    pipe._run_context(_event(FIRST_TEXT, FIRST_TS), transcript=None, audio_path=None)
    pipe._run_context(_event(SECOND_TEXT, SECOND_TS), transcript=None, audio_path=None)
    with pipe._ctx_lock:
        session = pipe._ctx_sessions.get(SESSION_ID) or {}
        candidates = list(session.get("candidates") or [])
    assert [item.get("ts") for item in candidates] == [FIRST_TS, SECOND_TS], (
        "候选句入会话缓冲异常：%r" % ([(item.get("ts"), item.get("text")) for item in candidates],)
    )


def _finalize(
    pipe: CenterPipeline, review: Optional[Dict[str, Any]] = None
) -> List[Dict[str, Any]]:
    """patch _context_semantic_review 后调 _finalize_context，返回各次 review 收到的 payload。"""
    payloads: List[Dict[str, Any]] = []

    def _fake(payload: Dict[str, Any]) -> Dict[str, Any]:
        payloads.append(dict(payload))
        return dict(review) if review is not None else _review()

    pipe._context_semantic_review = _fake  # type: ignore[assignment]
    pipe._finalize_context(SESSION_ID)
    return payloads


def _clues(db: Database) -> List[Dict[str, Any]]:
    """读取落库线索（clue_id / level / explain）。"""
    rows = list(
        db._conn()
        .execute("SELECT clue_id, level, explain FROM clues ORDER BY clue_id")
        .fetchall()
    )
    result: List[Dict[str, Any]] = []
    for row in rows:
        explain = row["explain"]
        if isinstance(explain, str):
            explain = json.loads(explain)
        result.append(
            {"clue_id": row["clue_id"], "level": row["level"], "explain": explain or {}}
        )
    return result


def _is_merged(clue: Dict[str, Any]) -> bool:
    corrections = clue["explain"].get("corrections") or {}
    return corrections.get("merged") is True


def _called_window_ms(emit_mock: Any) -> int:
    """从 _emit_window_merge 的 spy 调用里取 window_ms（兼容位置参数/关键字参数）。"""
    call = emit_mock.call_args
    assert call is not None, "未调用 _emit_window_merge"
    if "window_ms" in call.kwargs:
        return int(call.kwargs["window_ms"])
    assert len(call.args) >= 4, "无法从 _emit_window_merge 调用参数定位 window_ms: %r" % (call,)
    return int(call.args[3])


def _context_signature(payloads: List[Dict[str, Any]]) -> Dict[str, Any]:
    """payload 的上下文指纹：target text -> (context_prev, context_next)。"""
    return {
        str(payload.get("transcript")): (
            [(item.get("ts"), item.get("text")) for item in (payload.get("context_prev") or [])],
            [(item.get("ts"), item.get("text")) for item in (payload.get("context_next") or [])],
        )
        for payload in payloads
    }


# ---------------------------------------------------------------------------
# 配置层：grading.merge
# ---------------------------------------------------------------------------


def test_defaults_merge_disabled_window_60() -> None:
    cfg = config_mod.load_config()
    assert isinstance(cfg.grading.merge, config_mod.MergeConfig)
    assert cfg.grading.merge.enabled is False
    assert cfg.grading.merge.window_sec == 60


def test_defaults_contract_keys_present() -> None:
    grading_defaults = config_mod.DEFAULTS["grading"]
    assert grading_defaults["merge"] == {"enabled": False, "window_sec": 60}
    assert grading_defaults["source_priority"] == {}
    assert grading_defaults["long_utterance_split"] == {
        "enabled": False,
        "max_chars": 60,
        "max_audio_s": 20.0,
    }


def test_merge_overrides_enabled_and_window() -> None:
    cfg = config_mod.load_config(
        overrides={"grading": {"merge": {"enabled": True, "window_sec": 120}}}
    )
    assert cfg.grading.merge.enabled is True
    assert cfg.grading.merge.window_sec == 120


@pytest.mark.parametrize("bad_window", [0, -5, "abc", None, "", False, 0.5])
def test_merge_invalid_window_falls_back_to_60(bad_window: Any) -> None:
    cfg = config_mod.load_config(
        overrides={"grading": {"merge": {"enabled": True, "window_sec": bad_window}}}
    )
    assert cfg.grading.merge.enabled is True
    assert cfg.grading.merge.window_sec == 60


def test_merge_string_window_coerced_to_int() -> None:
    cfg = config_mod.load_config(
        overrides={"grading": {"merge": {"enabled": True, "window_sec": "90"}}}
    )
    assert cfg.grading.merge.window_sec == 90

    cfg = config_mod.load_config(
        overrides={"grading": {"merge": {"enabled": True, "window_sec": "90.0"}}}
    )
    assert cfg.grading.merge.window_sec == 90


@pytest.mark.parametrize(
    "value,expected",
    [
        (True, True),
        (False, False),
        ("true", True),
        ("off", False),
        ("on", True),
        ("disabled", False),
        (1, True),
        (0, False),
    ],
)
def test_merge_scalar_shorthand_tolerated(value: Any, expected: bool) -> None:
    """merge 被写成 bool/str（简写或环境变量）时只当 enabled 开关，不崩。"""
    cfg = config_mod.load_config(overrides={"grading": {"merge": value}})
    assert cfg.grading.merge.enabled is expected
    assert cfg.grading.merge.window_sec == 60


def test_merge_env_var_string_does_not_crash(monkeypatch: pytest.MonkeyPatch) -> None:
    """_env_overrides 会把嵌套 dict 覆盖成字符串（WSCF_GRADING_MERGE），必须容错。"""
    monkeypatch.setenv("WSCF_GRADING_MERGE", "true")
    cfg = config_mod.load_config()
    assert isinstance(cfg.grading.merge, config_mod.MergeConfig)
    assert cfg.grading.merge.enabled is True
    assert cfg.grading.merge.window_sec == 60

    monkeypatch.setenv("WSCF_GRADING_MERGE", "not-a-bool")
    cfg = config_mod.load_config()
    assert cfg.grading.merge.enabled is False


def test_merge_yaml_override(tmp_path: Path) -> None:
    path = tmp_path / "wscf-test.yaml"
    path.write_text(
        "grading:\n"
        "  merge:\n"
        "    enabled: true\n"
        "    window_sec: 90\n",
        encoding="utf-8",
    )
    cfg = config_mod.load_config(path=str(path))
    assert cfg.grading.merge.enabled is True
    assert cfg.grading.merge.window_sec == 90


# ---------------------------------------------------------------------------
# 配置层：grading.source_priority
# ---------------------------------------------------------------------------


def test_source_priority_default_empty() -> None:
    cfg = config_mod.load_config()
    assert cfg.grading.source_priority == {}


def test_source_priority_normalization_and_order() -> None:
    cfg = config_mod.load_config(
        overrides={
            "grading": {
                "source_priority": {
                    "bogus": "rule",  # 非法键：丢弃
                    "danger": "规则",  # 中文值 -> rule
                    "assault": "MODEL",  # 大小写不敏感 -> model
                    "suicide": "maybe",  # 非法值：丢弃
                    "*": "rule",  # "*" -> default
                    "escape": " model ",  # 空白容忍 -> model
                }
            }
        }
    )
    assert cfg.grading.source_priority == {
        "assault": "model",
        "danger": "rule",
        "escape": "model",
        "default": "rule",
    }
    # 顺序稳定：先 RISK_DIRS 顺序，再 default
    assert list(cfg.grading.source_priority) == ["assault", "danger", "escape", "default"]


def test_source_priority_only_default_key() -> None:
    cfg = config_mod.load_config(overrides={"grading": {"source_priority": {"*": "model"}}})
    assert cfg.grading.source_priority == {"default": "model"}


@pytest.mark.parametrize("value", [None, [], ["rule"], "rule", 1, True, 1.5])
def test_source_priority_non_dict_dropped(value: Any) -> None:
    cfg = config_mod.load_config(overrides={"grading": {"source_priority": value}})
    assert cfg.grading.source_priority == {}


def test_source_priority_env_scalar_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WSCF_GRADING_SOURCE_PRIORITY", "rule")
    cfg = config_mod.load_config()
    assert isinstance(cfg.grading.source_priority, dict)
    assert cfg.grading.source_priority == {}


def test_source_priority_yaml_override(tmp_path: Path) -> None:
    path = tmp_path / "wscf-test.yaml"
    path.write_text(
        "grading:\n"
        "  source_priority:\n"
        "    danger: rule\n"
        "    assault: model\n",
        encoding="utf-8",
    )
    cfg = config_mod.load_config(path=str(path))
    assert cfg.grading.source_priority == {"assault": "model", "danger": "rule"}
    assert list(cfg.grading.source_priority) == ["assault", "danger"]


# ---------------------------------------------------------------------------
# 配置层：grading.long_utterance_split
# ---------------------------------------------------------------------------


def test_long_utterance_split_defaults() -> None:
    cfg = config_mod.load_config()
    split = cfg.grading.long_utterance_split
    assert isinstance(split, config_mod.LongUtteranceSplitConfig)
    assert split.enabled is False
    assert split.max_chars == 60
    assert split.max_audio_s == 20.0


def test_long_utterance_split_overrides() -> None:
    cfg = config_mod.load_config(
        overrides={
            "grading": {
                "long_utterance_split": {
                    "enabled": True,
                    "max_chars": 80,
                    "max_audio_s": 12.5,
                }
            }
        }
    )
    split = cfg.grading.long_utterance_split
    assert split.enabled is True
    assert split.max_chars == 80
    assert split.max_audio_s == 12.5


@pytest.mark.parametrize("bad", [0, -5, "abc", None, False])
def test_long_utterance_split_invalid_falls_back(bad: Any) -> None:
    cfg = config_mod.load_config(
        overrides={
            "grading": {
                "long_utterance_split": {
                    "enabled": True,
                    "max_chars": bad,
                    "max_audio_s": bad,
                }
            }
        }
    )
    split = cfg.grading.long_utterance_split
    assert split.enabled is True
    assert split.max_chars == 60
    assert split.max_audio_s == 20.0


def test_long_utterance_split_scalar_shorthand() -> None:
    cfg = config_mod.load_config(
        overrides={"grading": {"long_utterance_split": "on"}}
    )
    split = cfg.grading.long_utterance_split
    assert split.enabled is True
    assert split.max_chars == 60
    assert split.max_audio_s == 20.0


# ---------------------------------------------------------------------------
# pipeline 层：合并开关行为
# ---------------------------------------------------------------------------


def test_merge_disabled_skips_window_merge(tmp_path: Path) -> None:
    """默认关：finalize 不调用 _emit_window_merge、不出合并卡、不写 merged_from。"""
    cfg, db, pipe = _make_pipeline(tmp_path)
    assert cfg.grading.merge.enabled is False
    _feed(pipe)
    with mock.patch.object(
        pipe, "_emit_window_merge", wraps=pipe._emit_window_merge
    ) as emit_mock:
        _finalize(pipe)
        emit_mock.assert_not_called()
    clues = _clues(db)
    assert len(clues) == 2, "关合并后两句应各自成卡：%r" % ([c["clue_id"] for c in clues],)
    for clue in clues:
        corrections = clue["explain"].get("corrections") or {}
        context = clue["explain"].get("context") or {}
        assert corrections.get("merged") is not True, clue["clue_id"]
        assert not context.get("merged_from"), clue["clue_id"]
    db.close()


def test_merge_enabled_keeps_merged_card(tmp_path: Path) -> None:
    """开合并：保持原行为 —— 合并卡 corrections.merged=True 且 context.merged_from 非空。"""
    _cfg, db, pipe = _make_pipeline(tmp_path, merge={"enabled": True, "window_sec": 60})
    _feed(pipe)
    with mock.patch.object(
        pipe, "_emit_window_merge", wraps=pipe._emit_window_merge
    ) as emit_mock:
        _finalize(pipe)
        emit_mock.assert_called_once()
        assert _called_window_ms(emit_mock) == 60_000
    clues = _clues(db)
    merged = [clue for clue in clues if _is_merged(clue)]
    singles = [clue for clue in clues if not _is_merged(clue)]
    assert len(merged) == 1, "开合并应生成一条合并卡：%r" % (clues,)
    assert len(singles) == 2, "单条卡应保留：%r" % ([c["clue_id"] for c in singles],)
    merged_context = merged[0]["explain"].get("context") or {}
    assert merged_context.get("merged_from") == ["E-%s" % FIRST_TS, "E-%s" % SECOND_TS]
    db.close()


def test_merge_window_sec_controls_merge_window(tmp_path: Path) -> None:
    """合并窗口取 merge.window_sec（不是 context_window_s）：30 秒 -> 30000ms。"""
    _cfg, db, pipe = _make_pipeline(tmp_path, merge={"enabled": True, "window_sec": 30})
    _feed(pipe)
    with mock.patch.object(
        pipe, "_emit_window_merge", wraps=pipe._emit_window_merge
    ) as emit_mock:
        _finalize(pipe)
        emit_mock.assert_called_once()
        assert _called_window_ms(emit_mock) == 30_000
    merged = [clue for clue in _clues(db) if _is_merged(clue)]
    assert len(merged) == 1
    db.close()


def test_merge_toggle_does_not_change_model_context(tmp_path: Path) -> None:
    """开关不影响上下文：关闭时 payload 仍含 context_prev/context_next，且开/关一致。"""
    _cfg_off, db_off, pipe_off = _make_pipeline(tmp_path / "off", merge={"enabled": False})
    _feed(pipe_off)
    payloads_off = _finalize(pipe_off)

    _cfg_on, db_on, pipe_on = _make_pipeline(tmp_path / "on", merge={"enabled": True})
    _feed(pipe_on)
    payloads_on = _finalize(pipe_on)

    assert payloads_off, "关合并时慢路径仍应调用语义审查（上下文判级不受开关影响）"
    for payload in payloads_off:
        assert "context_prev" in payload
        assert "context_next" in payload
    second = next(
        (payload for payload in payloads_off if payload.get("transcript") == SECOND_TEXT),
        None,
    )
    assert second is not None
    assert any(
        item.get("text") == FIRST_TEXT for item in (second.get("context_prev") or [])
    ), "第二句的上下文应能看到第一句（开关不影响上下文传递）"
    assert _context_signature(payloads_off) == _context_signature(payloads_on)
    db_off.close()
    db_on.close()
