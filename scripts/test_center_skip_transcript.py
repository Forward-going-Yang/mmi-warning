#!/usr/bin/env python3
"""center-skip-write 单测：中心停写 transcripts + portal-ingest 投影去重。

覆盖：
  1. 配置：grading.edge_writes_messages 默认 false，可用 WSCF_GRADING_EDGE_WRITES_MESSAGES 打开；
  2. pipeline（判级 v3 快路径）：开关 false 照旧写 transcript；true 时边缘已给文本则
     不写；text 为空（边缘 ASR 关闭）或边缘上报 meta.message_written=false（直写失败）
     时中心兜底写；硬信号/候选/上下文与线索等级不变；
  3. pipeline（旧 per_utterance demo 路径）：开关 true 且边缘已给文本时同样停写
     transcript，线索照常；中心 ASR 兜底仍写；
  4. 慢路径上下文：中心停写时用会话内存缓冲补齐上下文（DB 里缺的句子仍能读到）；
  5. portal-ingest：WSCF_INGEST_TRANSCRIPTS 默认 true / 显式 false 停用转写投影、线索投影保留；
     边缘直写（source='edge'）的消息按 (node_id, ts) / (node_id, ts, text) 幂等跳过投影；
     同 (source, source_id) 冲突仍 DO NOTHING，不覆盖边缘写入的 acoustic_tags/slang；
     线索投影可给 source='edge' 消息回填 level/category/clue_id，且不覆盖声学/黑话字段。

离线运行（仓库根目录；不连 PostgreSQL，也不调真实 LLM）：
    .venv-portal/bin/python scripts/test_center_skip_transcript.py

退出码：0 全部通过；1 有断言失败。
"""
from __future__ import annotations

import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 固定 JWT 密钥：避免 Portal 配置在 ~/.config 下写密钥文件（测试不出工作区）。
os.environ.setdefault("WSCF_JWT_SECRET", "wscf-center-skip-write-test-secret")


def _install_langgraph_stub() -> None:
    """本机 .venv-portal 未装 langgraph 时注入最小桩：测试只走代码分支，不跑旧图。"""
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

from app import grading_context as gc  # noqa: E402
from app import pipeline as pipeline_module  # noqa: E402
from app.config import AppConfig, DEFAULTS, GradingConfig, load_config  # noqa: E402
from app.portal import ingest as ingest_mod  # noqa: E402
from app.portal.config import PortalConfig  # noqa: E402


# ---------- 假对象（与 scripts/test_grading_context.py 同口径，另补必要方法） ----------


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


class FakeASR:
    """中心 ASR 桩：验证“边缘 ASR 关闭时中心兜底写 transcripts”。"""

    def __init__(self, text="中心兜底转写"):
        self.text = text
        self.calls = 0

    def transcribe(self, audio_path=None):
        self.calls += 1
        return {"text": self.text}


class FakeDB:
    """最小中心库桩：记录 transcripts/clues，并可按需返回窗口转写。"""

    def __init__(self, transcript_rows=None):
        self.transcript_rows = list(transcript_rows or [])
        self.transcripts = []
        self.clues = []
        self.vote_rows = []
        self.suppressed = []

    def add_transcript(self, **kwargs):
        self.transcripts.append(dict(kwargs))

    def list_recent_transcripts(self, limit=50, node_id=None):
        rows = [
            dict(item)
            for item in self.transcripts
            if not node_id or str(item.get("node_id") or "") == str(node_id)
        ]
        rows.sort(key=lambda item: int(item.get("ts") or 0), reverse=True)
        return rows[: int(limit)]

    def list_transcript_texts_since(self, node_id, since_ms, limit=400):
        return list(self.transcript_rows)

    def sum_demo_points(self, node_id, since_ms):
        return {"kw1": 0, "kw2": 0, "emo": 0}

    def add_suppressed(self, *args, **kwargs):
        self.suppressed.append((args, kwargs))

    def create_clue(self, clue, evidence, votes):
        stored = dict(clue)
        stored["clue_id"] = "C-%06d" % (len(self.clues) + 1)
        stored["evidence"] = list(evidence)
        stored["votes"] = {"round": 1, "objections": [], "chair_summary": clue.get("chair_summary")}
        self.clues.append(stored)
        self.vote_rows.append(list(votes))
        return stored


def make_config(mode: str = "context", demo: bool = True, demo_mode: bool = False) -> AppConfig:
    cfg = AppConfig()
    cfg.grading.mode = mode
    cfg.grading.context_window_s = 60
    cfg.grading.context_prev = 2
    cfg.grading.context_next = 2
    cfg.grading.hard_signals = ["救命", "捅死", "自杀", "想死", "杀人了"]
    cfg.grading.keyword_levels_path = ""  # 不依赖 config/keywords.levels.tsv
    cfg.grading.demo = demo
    cfg.grading.demo_mode = demo_mode
    cfg.grading.edge_writes_messages = False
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
    moment = int(ts if ts is not None else 1_796_000_000_000)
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
        "emotion": {"usable": False, "level": "invalid", "deviation": 0.0, "direction": 0.0, "label": ""},
    }


# ---------- 1. 配置 ----------


class ConfigTest(unittest.TestCase):
    def test_default_is_false(self) -> None:
        self.assertIn("edge_writes_messages", DEFAULTS["grading"])
        self.assertIs(DEFAULTS["grading"]["edge_writes_messages"], False)
        self.assertFalse(GradingConfig().edge_writes_messages)
        self.assertFalse(AppConfig().grading.edge_writes_messages)

    def test_env_override_true(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "missing.yaml")
            with mock.patch.dict(
                os.environ, {"WSCF_GRADING_EDGE_WRITES_MESSAGES": "true"}, clear=False
            ):
                cfg = load_config(path=path)
        self.assertTrue(cfg.grading.edge_writes_messages)

    def test_env_override_false(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "missing.yaml")
            with mock.patch.dict(
                os.environ, {"WSCF_GRADING_EDGE_WRITES_MESSAGES": "0"}, clear=False
            ):
                cfg = load_config(path=path)
        self.assertFalse(cfg.grading.edge_writes_messages)


# ---------- 2. 判级 v3 快路径 ----------


class PipelineContextSkipTest(unittest.TestCase):
    def test_switch_off_keeps_old_write(self) -> None:
        db = FakeDB()
        pipeline = make_pipeline(make_config(demo=False), db)
        with mock.patch.object(pipeline, "_schedule_context_finalize"):
            pipeline.run(make_event("今天食堂吃什么"), transcript="今天食堂吃什么")
        self.assertEqual(len(db.transcripts), 1)
        self.assertEqual(db.transcripts[0]["text"], "今天食堂吃什么")

    def test_switch_on_skips_write_but_hard_signal_clue_unchanged(self) -> None:
        cfg = make_config(demo=False)
        cfg.grading.edge_writes_messages = True
        db = FakeDB()
        pipeline = make_pipeline(cfg, db)
        self.assertTrue(pipeline._skip_center_transcript_write())
        with mock.patch.object(pipeline, "_schedule_context_finalize") as schedule:
            clue = pipeline.run(make_event("自杀"), transcript="自杀")
        # 不写中心库 transcripts
        self.assertEqual(db.transcripts, [])
        # 但硬信号快通道/线索逻辑照常：立即 L1 待复核
        self.assertIsNotNone(clue)
        assert clue is not None
        self.assertEqual(clue["level"], 1)
        self.assertEqual(clue["grade_status"], "待复核")
        self.assertIn("即时告警", clue["chair_summary"])
        # 候选/上下文仍记录在本进程会话缓冲里
        session = pipeline._ctx_sessions["sess-07"]
        self.assertTrue(session["candidates"])
        self.assertEqual(session["candidates"][0]["text"], "自杀")
        self.assertTrue(schedule.called)

    def test_switch_on_keeps_center_asr_fallback_write(self) -> None:
        """边缘 ASR 关闭（事件无 text、中心本地 ASR）：中心必须兜底写，避免无人写消息。"""
        cfg = make_config(demo=False)
        cfg.grading.edge_writes_messages = True
        db = FakeDB()
        pipeline = make_pipeline(cfg, db)
        pipeline.asr = FakeASR("中心兜底转写")
        with mock.patch.object(pipeline, "_schedule_context_finalize"):
            pipeline.run(
                make_event(""),
                transcript=None,
                audio_path="/tmp/fake-clip.wav",
            )
        self.assertEqual(pipeline.asr.calls, 1)
        self.assertEqual(len(db.transcripts), 1)
        self.assertEqual(db.transcripts[0]["text"], "中心兜底转写")

    def test_switch_on_skips_when_event_carries_edge_text(self) -> None:
        cfg = make_config(demo=False)
        cfg.grading.edge_writes_messages = True
        db = FakeDB()
        pipeline = make_pipeline(cfg, db)
        event = make_event("")
        event["text"] = "边缘转写"
        with mock.patch.object(pipeline, "_schedule_context_finalize"):
            pipeline.run(event, transcript=None, audio_path=None)
        self.assertEqual(db.transcripts, [])

    def test_switch_on_edge_write_failure_falls_back_to_center(self) -> None:
        """边缘明确上报 meta.message_written=false：即使有 text 中心也要兜底写。"""
        cfg = make_config(demo=False)
        cfg.grading.edge_writes_messages = True
        db = FakeDB()
        pipeline = make_pipeline(cfg, db)
        event = make_event("自杀")
        event["text"] = "自杀"
        event["meta"]["message_written"] = False
        with mock.patch.object(pipeline, "_schedule_context_finalize"):
            clue = pipeline.run(event, transcript="自杀")
        self.assertEqual(len(db.transcripts), 1)
        self.assertEqual(db.transcripts[0]["text"], "自杀")
        # 线索仍照常出（写不写 transcripts 不影响判级）
        self.assertEqual(len(db.clues), 1)
        self.assertIsNotNone(clue)

    def test_switch_on_edge_written_flag_keeps_skip(self) -> None:
        cfg = make_config(demo=False)
        cfg.grading.edge_writes_messages = True
        db = FakeDB()
        pipeline = make_pipeline(cfg, db)
        event = make_event("自杀")
        event["text"] = "自杀"
        event["meta"]["message_written"] = True
        with mock.patch.object(pipeline, "_schedule_context_finalize"):
            pipeline.run(event, transcript="自杀")
        self.assertEqual(db.transcripts, [])

    def test_switch_on_slow_path_context_reads_memory_when_db_missing(self) -> None:
        """DB 里只有别的句子（边缘写入滞后/中心库非边缘库）时，慢路径上下文仍含内存缓冲。"""
        llm = FakeLLM(
            {
                "semantic": gc.SEMANTIC_REAL_RISK,
                "risk_dir": "assault",
                "level_hint": "L2",
                "reason": "第一人称现行威胁",
            }
        )
        cfg = make_config(demo=False)
        cfg.grading.edge_writes_messages = True
        db = FakeDB(["后句二"])  # DB 窗口里没有前句一/当前句
        pipeline = make_pipeline(cfg, db, llm=llm)
        with mock.patch.object(pipeline, "_schedule_context_finalize"):
            pipeline.run(make_event("前句一", ts=1_796_000_000_000), transcript="前句一")
            pipeline.run(make_event("我要弄死你", ts=1_796_000_001_000), transcript="我要弄死你")
        self.assertEqual(db.transcripts, [])
        pipeline._finalize_context("sess-07")
        self.assertEqual(len(db.clues), 1)
        refs = db.clues[0]["context_refs"]
        texts = [item["text"] for item in refs]
        self.assertIn("前句一", texts)
        self.assertIn("我要弄死你", texts)
        # 线索等级不因停写改变：威胁句 + 软词 -> L2 兜底
        self.assertEqual(db.clues[0]["level"], 2)
        self.assertEqual(len(llm.calls), 1)


# ---------- 3. 旧 per_utterance demo 路径 ----------


def _install_sequential_graph(pipeline) -> None:
    """旧图在无 langgraph 的测试环境里是空桩：按图中顺序真实执行三个节点。"""

    def _invoke(state):
        for node in (pipeline._node_slang_check, pipeline._node_emotion_infer):
            pipeline._merge_state_update(state, node(state))
        update = pipeline._node_vote_grade(state)
        for key, value in (update or {}).items():
            state[key] = value
        return state

    pipeline._graph = types.SimpleNamespace(invoke=_invoke)


class PipelinePerUtteranceSkipTest(unittest.TestCase):
    def test_demo_path_switch_off_writes_transcript_and_clue(self) -> None:
        cfg = make_config(mode="per_utterance", demo=True, demo_mode=True)
        db = FakeDB()
        pipeline = make_pipeline(cfg, db)
        _install_sequential_graph(pipeline)
        self.assertEqual(pipeline.grading_mode(), "per_utterance")
        clue = pipeline.run(make_event("自杀"), transcript="自杀")
        self.assertEqual(len(db.transcripts), 1)
        self.assertIsNotNone(clue)
        assert clue is not None
        self.assertEqual(clue["level"], 1)

    def test_demo_path_switch_on_edge_write_failure_falls_back(self) -> None:
        cfg = make_config(mode="per_utterance", demo=True, demo_mode=True)
        cfg.grading.edge_writes_messages = True
        db = FakeDB()
        pipeline = make_pipeline(cfg, db)
        _install_sequential_graph(pipeline)
        event = make_event("自杀")
        event["text"] = "自杀"
        event["meta"]["message_written"] = "false"
        pipeline.run(event, transcript="自杀")
        self.assertEqual(len(db.transcripts), 1)
        self.assertEqual(db.transcripts[0]["text"], "自杀")

    def test_demo_path_switch_on_keeps_center_asr_fallback_write(self) -> None:
        cfg = make_config(mode="per_utterance", demo=True, demo_mode=True)
        cfg.grading.edge_writes_messages = True
        db = FakeDB()
        pipeline = make_pipeline(cfg, db)
        _install_sequential_graph(pipeline)
        pipeline.asr = FakeASR("中心兜底转写")
        pipeline.run(make_event(""), transcript=None, audio_path="/tmp/fake-clip.wav")
        self.assertEqual(pipeline.asr.calls, 1)
        self.assertEqual(len(db.transcripts), 1)
        self.assertEqual(db.transcripts[0]["text"], "中心兜底转写")

    def test_demo_path_switch_on_skips_transcript_but_keeps_clue(self) -> None:
        cfg = make_config(mode="per_utterance", demo=True, demo_mode=True)
        cfg.grading.edge_writes_messages = True
        db = FakeDB()
        pipeline = make_pipeline(cfg, db)
        _install_sequential_graph(pipeline)
        clue = pipeline.run(make_event("自杀"), transcript="自杀")
        self.assertEqual(db.transcripts, [])
        self.assertIsNotNone(clue)
        assert clue is not None
        self.assertEqual(clue["level"], 1)
        self.assertIn("一级线索", clue["chair_summary"])


# ---------- 4. portal-ingest：边缘消息去重 / 字段不覆盖 ----------


class IngestFakePG:
    """最小 PortalDB 桩：按顺序返回预置 fetch_one 结果，记录 execute。"""

    def __init__(self, ones=None):
        self._ones = list(ones or [])
        self.fetch_calls = []
        self.executes = []

    def fetch_one(self, sql, params=None):
        self.fetch_calls.append((sql, params))
        return self._ones.pop(0) if self._ones else None

    def execute(self, sql, params=None):
        self.executes.append((sql, params))
        return 1


def transcript_row(**overrides):
    row = {
        "id": 101,
        "node_id": "SIM-N01",
        "ts": 1_796_183_900_000,
        "text": "别过来",
        "emotion_label": "亢奋",
        "emotion_score": 0.8,
        "emotion_detail": None,
    }
    row.update(overrides)
    return row


DEVICES = {"SIM-N01": {"device_id": "D-001", "inmate_id": "P-001"}}


def make_worker(**kwargs):
    worker = ingest_mod.IngestWorker(
        PortalConfig(dsn="postgresql://stub/stub"), source="sqlite", core_dsn=""
    )
    worker.pg = IngestFakePG(**kwargs)
    return worker


class IngestDedupTest(unittest.TestCase):
    def test_env_switch_default_true_and_explicit_false(self) -> None:
        self.assertTrue(ingest_mod.ingest_transcripts_enabled(env={}))
        for raw in ("false", "0", "no", "off", " FALSE "):
            self.assertFalse(ingest_mod.ingest_transcripts_enabled(env={ingest_mod.ENV_INGEST_TRANSCRIPTS: raw}))
        for raw in ("true", "1", "yes", "on"):
            self.assertTrue(ingest_mod.ingest_transcripts_enabled(env={ingest_mod.ENV_INGEST_TRANSCRIPTS: raw}))

    def test_worker_reads_env_switch(self) -> None:
        settings = ingest_mod.resolve_ingest_settings(
            env={ingest_mod.ENV_INGEST_TRANSCRIPTS: "false"}
        )
        self.assertFalse(settings.transcripts)
        self.assertTrue(
            ingest_mod.resolve_ingest_settings(env={}).transcripts
        )
        with mock.patch.dict(os.environ, {ingest_mod.ENV_INGEST_TRANSCRIPTS: "false"}, clear=False):
            worker = ingest_mod.IngestWorker(
                PortalConfig(dsn="postgresql://stub/stub"), source="sqlite", core_dsn=""
            )
        self.assertFalse(worker.transcripts_enabled)

    def test_projection_skips_when_edge_message_same_node_ts(self) -> None:
        worker = make_worker(ones=[{"message_id": 1}])
        inserted = worker._insert_transcript(transcript_row(), DEVICES)
        self.assertEqual(inserted, 0)
        self.assertEqual(worker.pg.executes, [])
        sql, params = worker.pg.fetch_calls[0]
        self.assertIn("source = 'edge'", sql)
        self.assertIn("node_id = %s AND ts BETWEEN", sql)
        self.assertEqual(params, ("SIM-N01", 1_796_183_899_999, 1_796_183_900_001))

    def test_projection_skips_when_edge_message_text_fallback(self) -> None:
        worker = make_worker(ones=[None, {"message_id": 2}])
        inserted = worker._insert_transcript(transcript_row(), DEVICES)
        self.assertEqual(inserted, 0)
        self.assertEqual(worker.pg.executes, [])
        sql, params = worker.pg.fetch_calls[1]
        self.assertIn("source = 'edge'", sql)
        self.assertIn("text = %s", sql)
        self.assertEqual(params[0], "SIM-N01")
        self.assertEqual(params[1], "别过来")

    def test_projection_conflict_is_do_nothing_and_preserves_edge_fields(self) -> None:
        worker = make_worker(ones=[None, None])
        inserted = worker._insert_transcript(transcript_row(), DEVICES)
        self.assertEqual(inserted, 1)
        self.assertEqual(len(worker.pg.executes), 1)
        sql, params = worker.pg.executes[0]
        # 同 (source, source_id) 已存在时幂等跳过：不 UPDATE，因此不会覆盖
        # 边缘写入的 acoustic_tags / slang。
        self.assertIn("ON CONFLICT (source, source_id) DO NOTHING", sql)
        self.assertNotIn("DO UPDATE", sql)
        self.assertIn("acoustic_tags", sql)
        self.assertIn("slang", sql)
        self.assertIn("source, source_id", sql)

    def test_clue_projection_backfills_edge_message_without_touching_edge_fields(self) -> None:
        # fetch_one 顺序：existing clue 检查 -> None；_find_clue_message before -> edge 行
        worker = make_worker(ones=[None, {"message_id": 5, "emotion": "亢奋", "emotion_score": 0.8}])
        worker._attach_clue_message(
            "C-000001",
            "SIM-N01",
            {"device_id": "D-001", "inmate_id": "P-001"},
            1_796_183_900_000,
            1,
            "suicide",
            "自杀风险",
            "线索：自杀风险",
        )
        find_sqls = [sql for sql, _ in worker.pg.fetch_calls]
        self.assertTrue(any("source IN ('transcript', 'edge')" in sql for sql in find_sqls))
        self.assertEqual(len(worker.pg.executes), 1)
        update_sql, update_params = worker.pg.executes[0]
        self.assertIn("UPDATE message SET level = %s, category = %s, category_zh = %s, clue_id = %s", update_sql)
        self.assertNotIn("acoustic_tags", update_sql)
        self.assertNotIn("slang", update_sql)
        self.assertEqual(update_params[-2:], ("C-000001", 5))


# ---------- 5. ingest 循环：转写投影可停、线索投影保留 ----------


class IngestCycleSwitchTest(unittest.TestCase):
    def _run_cycle(self, transcripts_enabled: bool):
        worker = ingest_mod.IngestWorker(
            PortalConfig(dsn="postgresql://stub/stub"), source="sqlite", core_dsn=""
        )
        worker.transcripts_enabled = transcripts_enabled
        calls = {"transcripts": 0, "clues": 0}

        worker._open_source = lambda: object()
        worker._close_source = lambda conn: None
        worker._load_devices = lambda: {}
        worker._migrate_message_levels_once = lambda: None
        worker._maybe_sync_slang = lambda conn, force=False: None
        worker._update_device_status = lambda: None

        def _sync_transcripts(conn, devices):
            calls["transcripts"] += 1
            return 2

        def _sync_clues(conn, devices):
            calls["clues"] += 1
            return 1

        worker._sync_transcripts = _sync_transcripts
        worker._sync_clues = _sync_clues
        worker.cycle()
        return calls

    def test_cycle_default_projects_transcripts_and_clues(self) -> None:
        calls = self._run_cycle(True)
        self.assertEqual(calls, {"transcripts": 1, "clues": 1})

    def test_cycle_switch_off_keeps_clue_projection(self) -> None:
        calls = self._run_cycle(False)
        self.assertEqual(calls, {"transcripts": 0, "clues": 1})


def main() -> int:
    loader = unittest.TestLoader()
    suite = loader.loadTestsFromModule(sys.modules[__name__])
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
