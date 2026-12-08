"""判级 v3（P1+P2）单测：纯函数打分/封顶 + pipeline 快慢路径分支。

运行（仓库根目录）：
    .venv-portal/bin/python scripts/test_grading_context.py

特点：
- 纯函数部分（app/grading_context.py）不依赖任何外部服务；
- pipeline 分支用假 LLM / 假 DB / 假向量，不连真实模型与数据库；
- 本机 .venv-portal 未安装 langgraph（只用于旧 per_utterance 图）时自动注入最小
  StateGraph 桩，测试只调用新增的 _run_context / _finalize_context，不执行旧图。
"""
from __future__ import annotations

import sys
import time
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import grading_context as gc  # noqa: E402


def _install_langgraph_stub() -> None:
    """没有 langgraph 时注入最小桩：pipeline 构造会 compile 旧图，但测试不走旧图。"""
    try:
        import langgraph.graph  # noqa: F401

        return
    except ImportError:
        pass

    class _Compiled:
        def invoke(self, state):
            return state

    class _Builder:
        def __init__(self, *args, **kwargs):
            return None

        def add_node(self, *args, **kwargs):
            return None

        def add_edge(self, *args, **kwargs):
            return None

        def compile(self):
            return _Compiled()

    pkg = types.ModuleType("langgraph")
    graph = types.ModuleType("langgraph.graph")
    graph.StateGraph = _Builder
    graph.START = "__start__"
    graph.END = "__end__"
    pkg.graph = graph
    sys.modules.setdefault("langgraph", pkg)
    sys.modules.setdefault("langgraph.graph", graph)


_install_langgraph_stub()

from app import pipeline as pipeline_module  # noqa: E402
from app.config import AppConfig  # noqa: E402


# ---------- 纯函数：打分 / 阈值 / 封顶 / 决策 ----------


class ScoreAndLevelTest(unittest.TestCase):
    def test_l1_minimum_combo_semantic_plus_hard(self) -> None:
        level, score, caps, trace = gc.score_and_level(
            {"semantic": gc.SEMANTIC_REAL_RISK, "hard_signal": True}
        )
        self.assertEqual((level, score), (gc.LEVEL_L1, 65))
        self.assertEqual(caps, [])
        self.assertEqual(trace["semantic"], gc.SEMANTIC_REAL_RISK)
        self.assertEqual(
            [item["factor"] for item in trace["applied"]], ["semantic", "hard_signal"]
        )

    def test_l1_without_hard_uses_semantic_acoustic_emotion(self) -> None:
        # 例 2：语义 40 + 声学 20 + 持续情绪 10 = 70 → L1
        level, score, _, _ = gc.score_and_level(
            {
                "semantic": gc.SEMANTIC_REAL_RISK,
                "acoustic": True,
                "sustained_emotion": True,
            }
        )
        self.assertEqual((level, score), (gc.LEVEL_L1, 70))

    def test_l2_minimum_combo_semantic_plus_soft_word(self) -> None:
        # 例 3：语义 40 + 软词 5 = 45 → L2
        level, score, caps, _ = gc.score_and_level(
            {"semantic": gc.SEMANTIC_REAL_RISK, "soft_word": True}
        )
        self.assertEqual((level, score), (gc.LEVEL_L2, 45))
        self.assertEqual(caps, [])

    def test_l3_semantic_only(self) -> None:
        # 例 4：语义 40 → L3
        level, score, _, _ = gc.score_and_level({"semantic": gc.SEMANTIC_REAL_RISK})
        self.assertEqual((level, score), (gc.LEVEL_L3, 40))

    def test_below_20_no_clue(self) -> None:
        # 语义 0（玩笑/转述）+ 黑话 5 = 5 < 20 → 不出线索
        level, score, _, _ = gc.score_and_level(
            {"semantic": gc.SEMANTIC_JOKE, "slang": True}
        )
        self.assertIsNone(level)
        self.assertEqual(score, 5)
        # 分数够 20 但语义不确定且无硬信号/声学：只打标签，同样不出线索
        level2, score2, caps2, _ = gc.score_and_level(
            {"semantic": gc.SEMANTIC_UNCERTAIN, "slang": True}
        )
        self.assertIsNone(level2)
        self.assertEqual(score2, 20)
        self.assertTrue(any("只打标签" in item for item in caps2))

    def test_reported_cap_l3_and_no_clue_without_strong_acoustic(self) -> None:
        # 例 5：转述/影视 → 语义 0；软词 5；无强声学 → 不出线索
        level, score, caps, _ = gc.score_and_level(
            {"semantic": gc.SEMANTIC_FICTION, "soft_word": True}
        )
        self.assertIsNone(level)
        self.assertEqual(score, 5)
        self.assertTrue(any("不出线索" in item for item in caps))
        # 即使分数堆到 50，仍封顶 L3（有强声学事件时留档 L3，而不是不出线索）
        level2, score2, caps2, _ = gc.score_and_level(
            {
                "semantic": gc.SEMANTIC_REPORTED,
                "hard_signal": True,
                "acoustic": True,
                "acoustic_strong": True,
                "soft_word": True,
            }
        )
        self.assertEqual((level2, score2), (gc.LEVEL_L3, 50))
        self.assertTrue(any("最高 L3" in item for item in caps2))

    def test_reported_with_strong_acoustic_is_l3(self) -> None:
        # 例 5 后半：转述 + 真实撞击声 → L3 留档、不推送
        level, score, _, _ = gc.score_and_level(
            {"semantic": gc.SEMANTIC_FICTION, "acoustic": True, "acoustic_strong": True}
        )
        self.assertEqual((level, score), (gc.LEVEL_L3, 20))

    def test_uncertain_rules(self) -> None:
        # 不确定 + 声学 → L3
        level, score, _, _ = gc.score_and_level(
            {"semantic": gc.SEMANTIC_UNCERTAIN, "acoustic": True}
        )
        self.assertEqual((level, score), (gc.LEVEL_L3, 35))
        # 不确定 + 只有持续情绪 → 只打标签，不出线索
        level2, score2, caps2, _ = gc.score_and_level(
            {"semantic": gc.SEMANTIC_UNCERTAIN, "sustained_emotion": True}
        )
        self.assertIsNone(level2)
        self.assertEqual(score2, 25)
        self.assertTrue(any("只打标签" in item for item in caps2))
        # 不确定 + 硬信号 → 封顶 L3
        level3, score3, _, _ = gc.score_and_level(
            {"semantic": gc.SEMANTIC_UNCERTAIN, "hard_signal": True}
        )
        self.assertEqual((level3, score3), (gc.LEVEL_L3, 40))

    def test_llm_unavailable_caps_l3(self) -> None:
        level, score, caps, _ = gc.score_and_level(
            {
                "semantic": gc.SEMANTIC_REAL_RISK,
                "hard_signal": True,
                "acoustic": True,
                "llm_available": False,
            }
        )
        self.assertEqual((level, score), (gc.LEVEL_L3, 60))
        self.assertTrue(any("最高 L3" in item for item in caps))

    def test_time_context_does_not_change_level(self) -> None:
        base = {"semantic": gc.SEMANTIC_REAL_RISK, "soft_word": True}
        with_time = dict(
            base,
            time_context="2027-02-10 23:41:00 周三",
            night=True,
            hour=23,
        )
        plain = gc.score_and_level(base)
        timed = gc.score_and_level(with_time)
        self.assertEqual(plain[0], timed[0])
        self.assertEqual(plain[1], timed[1])
        self.assertEqual(timed[3]["context"]["hour"], 23)  # 只记录，不参与打分

    def test_slang_and_soft_word_weights(self) -> None:
        self.assertEqual(
            gc.score_and_level({"semantic": gc.SEMANTIC_REAL_RISK, "slang": False})[0:2],
            (gc.LEVEL_L3, 40),
        )
        self.assertEqual(
            gc.score_and_level({"semantic": gc.SEMANTIC_REAL_RISK, "slang": True})[0:2],
            (gc.LEVEL_L2, 45),
        )
        self.assertEqual(
            gc.score_and_level({"semantic": gc.SEMANTIC_REAL_RISK, "slang": True, "soft_word": True})[0:2],
            (gc.LEVEL_L2, 50),
        )

    def test_decide_returns_full_decision(self) -> None:
        decision = gc.decide(gc.SEMANTIC_REAL_RISK, {"hard_signal": True})
        self.assertEqual(decision["level"], gc.LEVEL_L1)
        self.assertEqual(decision["score"], 65)
        self.assertIn("一级线索", decision["summary"])

    def test_normalize_semantic_aliases(self) -> None:
        self.assertEqual(gc.normalize_semantic("实时风险"), gc.SEMANTIC_REAL_RISK)
        self.assertEqual(gc.normalize_semantic("电影"), gc.SEMANTIC_FICTION)
        self.assertEqual(gc.normalize_semantic(""), gc.SEMANTIC_UNCERTAIN)
        self.assertEqual(gc.normalize_semantic("nonsense"), gc.SEMANTIC_UNCERTAIN)

    def test_match_hard_signals_substring(self) -> None:
        hits = gc.match_hard_signals("救命啊，别打了", ["救命", "别打了", "自杀"])
        self.assertEqual(hits, ["救命", "别打了"])
        self.assertEqual(gc.match_hard_signals("今天食堂吃什么", ["救命"]), [])


# ---------- 纯函数：上下文窗口 ----------


class ContextWindowTest(unittest.TestCase):
    def test_normalize_rows_forms(self) -> None:
        rows = [
            "只有文本",
            {"ts": 1000, "text": "字典文本"},
            (2000, "元组先 ts"),
            ("元组先文本", 3000),
            None,
        ]
        items = gc.normalize_context_rows(rows)
        self.assertEqual(len(items), 4)
        self.assertEqual(items[0], {"ts": None, "text": "只有文本"})
        self.assertEqual(items[1], {"ts": 1000, "text": "字典文本"})
        self.assertEqual(items[2], {"ts": 2000, "text": "元组先 ts"})
        self.assertEqual(items[3], {"ts": 3000, "text": "元组先文本"})

    def test_select_context_with_plain_text_rows(self) -> None:
        # DB 约定新的在前；无 ts 时按输入顺序倒序还原
        rows = ["后句二", "后句一", "当前句", "前句一", "前句二"]
        selected = gc.select_context(rows, 1_700_000_000_000, "当前句", prev_n=2, next_n=2)
        self.assertEqual(selected["current"]["text"], "当前句")
        # prev/next 都按时间正序（旧 → 新）
        self.assertEqual([item["text"] for item in selected["prev"]], ["前句二", "前句一"])
        self.assertEqual([item["text"] for item in selected["next"]], ["后句一", "后句二"])

    def test_select_context_with_dict_rows_uses_ts(self) -> None:
        rows = [
            {"ts": 500, "text": "后句一"},
            {"ts": 400, "text": "当前句"},
            {"ts": 300, "text": "前句一"},
        ]
        selected = gc.select_context(rows, 400, "当前句", prev_n=2, next_n=2)
        self.assertEqual(selected["current"]["text"], "当前句")
        self.assertEqual([item["text"] for item in selected["prev"]], ["前句一"])
        self.assertEqual([item["text"] for item in selected["next"]], ["后句一"])

    def test_build_context_refs_roles(self) -> None:
        selected = {
            "prev": [{"ts": 100, "text": "前句"}],
            "current": {"ts": 200, "text": "当前句"},
            "next": [{"ts": 300, "text": "后句"}],
        }
        refs = gc.build_context_refs(selected)
        self.assertEqual([item["role"] for item in refs], ["prev", "current", "next"])
        self.assertEqual([item["ts"] for item in refs], [100, 200, 300])

    def test_context_prompt_contains_context_and_schema(self) -> None:
        prompt = gc.build_context_review_prompt(
            {
                "transcript": "我要弄死你",
                "ts": 1_700_000_000_000,
                "context_prev": [{"ts": 1_699_999_999_000, "text": "前句一"}],
                "context_next": [{"ts": 1_700_000_001_000, "text": "后句一"}],
                "hard_terms": ["弄死你"],
            }
        )
        self.assertIn("前句一", prompt)
        self.assertIn("后句一", prompt)
        self.assertIn("real_risk", prompt)
        self.assertIn(gc.CONTEXT_SCHEMA_HINT, prompt)


# ---------- pipeline 分支（假 LLM / 假 DB / 假向量） ----------


class FakeVector:
    entries = []

    def search(self, text):
        return []

    def is_ready(self):
        return True

    def prime(self, items):
        return None

    def reload(self, items):
        return None


class FakeLLM:
    def __init__(self, payload=None, error=None):
        self.payload = dict(payload or {})
        self.error = error
        self.calls = []

    def chat_json(self, messages, schema_hint=None, **kwargs):
        self.calls.append({"messages": messages, "schema_hint": schema_hint})
        if self.error is not None:
            raise self.error
        return dict(self.payload)

    def is_ready(self, timeout=0.0):
        return True


class FakeDB:
    def __init__(self, transcript_rows=None):
        self.transcript_rows = list(transcript_rows or [])
        self.transcripts = []
        self.clues = []
        self.vote_rows = []

    def add_transcript(self, **kwargs):
        self.transcripts.append(dict(kwargs))

    def list_transcript_texts_since(self, node_id, since_ms, limit=400):
        return list(self.transcript_rows)

    def create_clue(self, clue, evidence, votes):
        stored = dict(clue)
        stored["clue_id"] = "C-%06d" % (len(self.clues) + 1)
        stored["evidence"] = list(evidence)
        stored["votes"] = {"round": 1, "objections": [], "chair_summary": clue.get("chair_summary")}
        self.clues.append(stored)
        self.vote_rows.append(list(votes))
        return stored


def make_config(mode: str = "context", demo: bool = True) -> AppConfig:
    cfg = AppConfig()
    cfg.grading.mode = mode
    cfg.grading.context_window_s = 60
    cfg.grading.context_prev = 2
    cfg.grading.context_next = 2
    cfg.grading.hard_signals = [
        "救命", "我不行了", "别打了", "打死", "捅死", "流血", "自杀", "想死",
    ]
    cfg.grading.keyword_levels_path = ""  # 单测不依赖 config/keywords.levels.tsv
    cfg.grading.demo_mode = False
    cfg.grading.demo = demo
    cfg.llm.model = "fake-model"
    cfg.llm.base_url = "http://fake.invalid/v1"
    cfg.llm.secondary = {}
    return cfg


def make_pipeline(config: AppConfig, db: FakeDB, llm=None):
    fake_llm = llm or FakeLLM()
    with mock.patch.object(pipeline_module, "get_llm", return_value=fake_llm), mock.patch.object(
        pipeline_module, "get_vector", return_value=FakeVector()
    ):
        pipeline = pipeline_module.CenterPipeline(config, db)
    pipeline.llm = fake_llm
    return pipeline


def make_event(text: str, node_id: str = "node-07", ts=None, aed=None) -> dict:
    moment = int(ts if ts is not None else time.time() * 1000)
    return {
        "event_id": "EV-test-%d" % moment,
        "ts": moment,
        "node_id": node_id,
        "box_id": "BOX-1",
        "type": "keyword",
        "trigger": "",
        "score": 1.0,
        "audio": {"clip_ref": "clips/test.wav", "duration_ms": 4000},
        "kws": [],
        "aed": list(aed or []),
        "meta": {"session_id": "sess-07"},
        # 边缘情绪块（不可用）→ 中心不读基线文件，测试不碰磁盘
        "emotion": {"usable": False, "level": "invalid", "deviation": 0.0, "direction": 0.0, "label": ""},
    }


class PipelineContextTest(unittest.TestCase):
    def test_per_utterance_mode_keeps_old_path(self) -> None:
        cfg = make_config(mode="per_utterance")
        pipeline = make_pipeline(cfg, FakeDB())
        self.assertEqual(pipeline.grading_mode(), "per_utterance")
        with mock.patch.object(
            pipeline, "_run_context", side_effect=AssertionError("不应走 v3 快慢路径")
        ):
            with self.assertRaises(pipeline_module.PipelineError):
                pipeline.run(make_event("今天食堂吃什么"), transcript="今天食堂吃什么")

    def test_hard_signal_fast_channel_creates_l1_without_llm(self) -> None:
        llm = FakeLLM({"semantic": gc.SEMANTIC_FICTION})
        db = FakeDB()
        pipeline = make_pipeline(make_config(demo=True), db, llm=llm)
        with mock.patch.object(pipeline, "_schedule_context_finalize") as schedule:
            clue = pipeline.run(make_event("我不行了"), transcript="我不行了")
        # 快通道：立即 L1、待复核、demo/session/context_refs 落库
        self.assertIsNotNone(clue)
        assert clue is not None
        self.assertEqual(clue["level"], 1)
        self.assertEqual(clue["grade_status"], "待复核")
        self.assertEqual(clue["session_id"], "sess-07")
        self.assertTrue(clue["demo"])
        self.assertIn("即时告警", clue["chair_summary"])
        self.assertEqual(clue["context_refs"][0]["text"], "我不行了")
        # 快路径不调三员 LLM，也不存在三员投票
        self.assertEqual(llm.calls, [])
        self.assertEqual(db.vote_rows, [[]])
        # 转写（即实时消息来源）已落库，且不带 level
        self.assertEqual(len(db.transcripts), 1)
        self.assertNotIn("level", db.transcripts[0])
        self.assertTrue(schedule.called)

    def test_slow_path_llm_json_realtime_risk_creates_l2_with_context(self) -> None:
        llm = FakeLLM(
            {
                "semantic": gc.SEMANTIC_REAL_RISK,
                "risk_dir": "assault",
                "level_hint": "L2",
                "reason": "第一人称现行威胁",
            }
        )
        # finalize 时窗口内转写（新的在前）：后句二/后句一/当前句/前句一/前句二
        db = FakeDB(["后句二", "后句一", "我要弄死你", "前句一", "前句二"])
        pipeline = make_pipeline(make_config(demo=True), db, llm=llm)
        with mock.patch.object(pipeline, "_schedule_context_finalize"):
            pipeline.run(make_event("我要弄死你"), transcript="我要弄死你")
        self.assertEqual(len(db.clues), 0)  # 快路径不出线索
        pipeline._finalize_context("sess-07")

        self.assertEqual(len(db.clues), 1)
        clue = db.clues[0]
        # 语义实时风险 40 + 软风险词（弄死你）5 = 45 → L2
        self.assertEqual(clue["level"], 2)
        trace_items = [
            item for item in clue["evidence"] if item.get("etype") == "context_trace"
        ]
        self.assertTrue(trace_items)
        self.assertIn("45/100", trace_items[0]["proposition"])
        self.assertEqual(db.vote_rows, [[]])  # 慢路径也不写三员投票
        self.assertEqual(clue["risk_dir"], "assault")
        self.assertEqual(clue["grade_status"], "待复核")
        self.assertEqual(clue["session_id"], "sess-07")
        self.assertTrue(clue["demo"])
        self.assertEqual(len(llm.calls), 1)  # 每线索一次 LLM，而不是三员投票
        refs = clue["context_refs"]
        texts = [item["text"] for item in refs]
        self.assertIn("前句一", texts)
        self.assertIn("后句二", texts)
        self.assertEqual([item["role"] for item in refs].count("prev"), 2)
        self.assertEqual([item["role"] for item in refs].count("next"), 2)
        # prompt 里带上了前后文
        prompt = llm.calls[0]["messages"][0]["content"]
        self.assertIn("前句一", prompt)
        self.assertIn("后句二", prompt)
        self.assertIn("real_risk", prompt)

        # 同一轮 finalize 已消费候选：再次调用不会重复出线索
        pipeline._finalize_context("sess-07")
        self.assertEqual(len(db.clues), 1)

    def test_slow_path_fiction_no_clue_only_realtime(self) -> None:
        llm = FakeLLM(
            {"semantic": gc.SEMANTIC_FICTION, "risk_dir": "none", "reason": "影视台词"}
        )
        db = FakeDB(["我要弄死你"])
        pipeline = make_pipeline(make_config(), db, llm=llm)
        with mock.patch.object(pipeline, "_schedule_context_finalize"):
            pipeline.run(make_event("我要弄死你"), transcript="我要弄死你")
        pipeline._finalize_context("sess-07")
        # 转述/影视 → 语义 0；只有软词 5 → <20 不出线索
        self.assertEqual(db.clues, [])
        self.assertEqual(len(db.transcripts), 1)
        session = pipeline._ctx_sessions["sess-07"]
        self.assertEqual(len(session["reviews"]), 1)
        self.assertIn("未达出线索门槛", session["reviews"][0]["suggestion"])

    def test_hard_signal_slow_review_records_downgrade_without_new_clue(self) -> None:
        llm = FakeLLM(
            {"semantic": gc.SEMANTIC_FICTION, "risk_dir": "none", "reason": "引用影视台词"}
        )
        db = FakeDB()
        pipeline = make_pipeline(make_config(), db, llm=llm)
        with mock.patch.object(pipeline, "_schedule_context_finalize"):
            clue = pipeline.run(make_event("我不行了"), transcript="我不行了")
        self.assertEqual(len(db.clues), 1)
        assert clue is not None
        pipeline._finalize_context("sess-07")
        # 不给硬信号 L1 重复出线索，只记录“建议关闭/降级”
        self.assertEqual(len(db.clues), 1)
        reviews = pipeline._ctx_sessions["sess-07"]["reviews"]
        self.assertEqual(len(reviews), 1)
        self.assertEqual(reviews[0]["hard_clue_id"], clue["clue_id"])
        self.assertIn("关闭", reviews[0]["suggestion"])

    def test_no_candidate_no_finalize_schedule(self) -> None:
        cfg = make_config()
        db = FakeDB()
        pipeline = make_pipeline(cfg, db)
        with mock.patch.object(pipeline, "_schedule_context_finalize") as schedule:
            clue = pipeline.run(make_event("今晚老地方见"), transcript="今晚老地方见")
        self.assertIsNone(clue)
        self.assertFalse(schedule.called)  # 黑话条件未命中/无候选 → 不计分、不安排慢路径
        self.assertEqual(db.clues, [])
        self.assertEqual(len(db.transcripts), 1)

    def test_timer_thread_runs_finalize(self) -> None:
        cfg = make_config()
        cfg.grading.context_window_s = 1  # 1 秒窗口，测试不必真等 60 秒
        llm = FakeLLM(
            {"semantic": gc.SEMANTIC_REAL_RISK, "risk_dir": "assault", "reason": "现行威胁"}
        )
        db = FakeDB(["我要弄死你", "前句一"])
        pipeline = make_pipeline(cfg, db, llm=llm)
        pipeline.run(make_event("我要弄死你"), transcript="我要弄死你")
        # 慢路径由 daemon Timer 在窗口结束后执行（真实线程，不 mock 调度）
        deadline = time.time() + 4.0
        while time.time() < deadline and not db.clues:
            time.sleep(0.05)
        self.assertEqual(len(db.clues), 1)
        self.assertEqual(db.clues[0]["level"], 2)
        self.assertFalse(any(timer.is_alive() for timer in [
            session.get("timer") for session in pipeline._ctx_sessions.values()
            if session.get("timer") is not None
        ]))

    def test_same_session_cooldown_suppresses_second_clue(self) -> None:
        llm = FakeLLM(
            {"semantic": gc.SEMANTIC_REAL_RISK, "risk_dir": "assault", "reason": "威胁"}
        )
        db = FakeDB(["我要弄死你"])
        pipeline = make_pipeline(make_config(), db, llm=llm)
        with mock.patch.object(pipeline, "_schedule_context_finalize"):
            pipeline.run(make_event("我要弄死你"), transcript="我要弄死你")
        pipeline._finalize_context("sess-07")
        self.assertEqual(len(db.clues), 1)
        # 30~60s 冷却内再来一条候选：不重复出线索，只记录复核
        with mock.patch.object(pipeline, "_schedule_context_finalize"):
            pipeline.run(
                make_event("我要弄死你", ts=int(time.time() * 1000) + 1000),
                transcript="我要弄死你",
            )
        pipeline._finalize_context("sess-07")
        self.assertEqual(len(db.clues), 1)
        self.assertTrue(
            any("冷却" in str(item.get("suggestion")) for item in pipeline._ctx_sessions["sess-07"]["reviews"])
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
