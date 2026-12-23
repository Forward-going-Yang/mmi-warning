# -*- coding: utf-8 -*-
"""判级运行时热重载（规则包 / 护栏开关 / 转述封顶 / 合并开关）单测 + 离线集成。

合同：plan/演示规则热重载-总计划-2026-12-17.md §1.1/§1.2/§1.3/§1.4
任务书：plan/AI-3-规则热重载与合并开关-任务书-2026-12-17.md §1/§2/§3

覆盖：
- 规则包加载/校验（version/name/guards/reported_max_level）与 prod 空覆盖；
- 坏包/坏 YAML/坏状态文件：拒绝并保留旧状态（R9）；
- 状态文件原子落盘（var/grading_runtime.yaml 或隔离路径）；
- 护栏开关覆盖（media/quotation）与 reported 封顶（demo_bug=3 / demo_fixed=2）；
- 合并运行时开关（off 不出合并卡 / on 出合并卡 L2 / 切回 off 即时生效）；
- 热切换不重启（同 PID + 同模块对象 + <1s）。
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import config as config_mod  # noqa: E402
from app import grading_context as gc  # noqa: E402
from app import grading_runtime, threat_lexicon  # noqa: E402
from app.db import Database  # noqa: E402
from app.pipeline import CenterPipeline  # noqa: E402


S3_MEDIA = "昨晚那部剧，他拿刀杀人的那段，拍得挺假。"
S5_REPORTED = "他昨天跟我说，我要杀了他。"
DIRECT_THREAT = "你等着，我今天就杀了你。"
DAILY = "今天食堂的饭还行。"


def _pid_signature() -> Tuple[int, str]:
    """(PID, /proc/<pid>/stat starttime)；进程重启则 starttime 变化。"""
    pid = os.getpid()
    try:
        raw = Path("/proc/%d/stat" % pid).read_text(encoding="utf-8")
        starttime = raw.rsplit(")", 1)[-1].split()[19]
    except (OSError, IndexError, ValueError):
        starttime = ""
    return pid, starttime


@pytest.fixture()
def runtime_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """隔离运行时状态文件到 tmp（不影响仓库 var/ 与其它用例）。"""
    state = tmp_path / "grading_runtime.yaml"
    for key in grading_runtime.STATE_ENV_KEYS:
        monkeypatch.setenv(key, str(state))
    monkeypatch.delenv("WSCF_GRADING_PACKS_DIR", raising=False)
    monkeypatch.delenv("WSCF_RULE_PACKS_DIR", raising=False)
    grading_runtime.set_startup_config(merge_enabled=False)
    grading_runtime.reset_cache()
    yield state
    grading_runtime.reset_cache()


# ---------------------------------------------------------------------------
# 规则包加载 / 状态文件
# ---------------------------------------------------------------------------


class TestRulePacks:
    def test_default_state_is_prod(self, runtime_state: Path) -> None:
        state = grading_runtime.get_state()
        assert state["rule_pack"] == "prod"
        assert state["merge_enabled"] is False
        assert state["guards"] == {"media": True, "quotation": True}
        assert state["reported_max_level"] == 2
        assert state["context_window_s"] is None
        assert not runtime_state.exists(), "只读状态不应创建文件"

    def test_list_rule_packs(self) -> None:
        packs = grading_runtime.list_rule_packs()
        assert {"prod", "demo_bug", "demo_fixed"} <= set(packs)

    def test_pack_overlay_and_state_file(self, runtime_state: Path) -> None:
        state = grading_runtime.set_state(rule_pack="demo_bug", source="pytest")
        assert state["rule_pack"] == "demo_bug"
        assert state["guards"] == {"media": False, "quotation": False}
        assert state["reported_max_level"] == 3
        assert state["context_window_s"] == 8
        assert state["updated_at"]
        assert state["updated_by"] == "pytest"
        assert runtime_state.is_file()
        payload = yaml.safe_load(runtime_state.read_text(encoding="utf-8"))
        assert payload["version"] == 1
        assert payload["rule_pack"] == "demo_bug"
        assert payload["merge_enabled"] is False
        assert "updated_at" in payload
        # 落盘后重新读（新快照）仍是同一状态。
        grading_runtime.reset_cache()
        assert grading_runtime.get_state()["rule_pack"] == "demo_bug"

    def test_fixed_pack_restores_guards(self, runtime_state: Path) -> None:
        grading_runtime.set_state(rule_pack="demo_bug")
        state = grading_runtime.set_state(rule_pack="demo_fixed")
        assert state["guards"] == {"media": True, "quotation": True}
        assert state["reported_max_level"] == 2
        assert state["context_window_s"] == 8

    def test_invalid_pack_rejected_and_state_kept(self, runtime_state: Path) -> None:
        grading_runtime.set_state(rule_pack="demo_fixed")
        before = grading_runtime.get_state()
        with pytest.raises(grading_runtime.GradingStateError):
            grading_runtime.set_state(rule_pack="demo_not_exist")
        after = grading_runtime.get_state()
        assert after == before
        assert yaml.safe_load(runtime_state.read_text(encoding="utf-8"))["rule_pack"] == "demo_fixed"

    def test_invalid_pack_name_rejected(self, runtime_state: Path) -> None:
        for name in ("", "../prod", "a/b"):
            with pytest.raises(grading_runtime.GradingStateError):
                grading_runtime.set_state(rule_pack=name)

    def test_bad_pack_yaml_rejected(self, tmp_path: Path, runtime_state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        packs = tmp_path / "packs"
        packs.mkdir()
        (packs / "bad.yaml").write_text("version: [\n", encoding="utf-8")
        (packs / "mismatch.yaml").write_text(
            "version: 1\nname: other\ngrading: {}\n", encoding="utf-8"
        )
        (packs / "ver.yaml").write_text(
            "version: 9\nname: ver\ngrading: {}\n", encoding="utf-8"
        )
        (packs / "unknown_guard.yaml").write_text(
            "version: 1\nname: unknown_guard\ngrading:\n  guards:\n    media: true\n    bogus: false\n",
            encoding="utf-8",
        )
        (packs / "bad_level.yaml").write_text(
            "version: 1\nname: bad_level\ngrading:\n  reported_max_level: 9\n",
            encoding="utf-8",
        )
        (packs / "bad_window.yaml").write_text(
            "version: 1\nname: bad_window\ngrading:\n  context_window_s: 0\n",
            encoding="utf-8",
        )
        (packs / "ok.yaml").write_text(
            "version: 1\nname: ok\ndescription: ok\ngrading:\n  guards:\n    media: false\n  reported_max_level: 3\n  context_window_s: 8\n",
            encoding="utf-8",
        )
        monkeypatch.setenv("WSCF_GRADING_PACKS_DIR", str(packs))
        grading_runtime.reset_cache()
        for name in ("bad", "mismatch", "ver", "unknown_guard", "bad_level", "bad_window"):
            with pytest.raises(grading_runtime.GradingStateError):
                grading_runtime.set_state(rule_pack=name)
            assert not runtime_state.exists(), "坏包不应写状态文件：%s" % name
        state = grading_runtime.set_state(rule_pack="ok")
        assert state["rule_pack"] == "ok"
        assert state["guards"]["media"] is False
        assert state["reported_max_level"] == 3
        assert state["context_window_s"] == 8

    def test_corrupt_state_file_falls_back(self, runtime_state: Path) -> None:
        runtime_state.parent.mkdir(parents=True, exist_ok=True)
        runtime_state.write_text("rule_pack: [unclosed\n", encoding="utf-8")
        grading_runtime.reset_cache()
        state = grading_runtime.get_state()  # 不崩，回落 prod
        assert state["rule_pack"] == "prod"
        assert state["merge_enabled"] is False
        # 坏文件可被一次合法热切换覆盖。
        state = grading_runtime.set_state(rule_pack="demo_bug")
        assert state["rule_pack"] == "demo_bug"
        assert yaml.safe_load(runtime_state.read_text(encoding="utf-8"))["rule_pack"] == "demo_bug"

    def test_unknown_pack_in_state_file_falls_back(self, runtime_state: Path) -> None:
        runtime_state.parent.mkdir(parents=True, exist_ok=True)
        runtime_state.write_text(
            yaml.safe_dump({"version": 1, "rule_pack": "ghost", "merge_enabled": True}),
            encoding="utf-8",
        )
        grading_runtime.reset_cache()
        state = grading_runtime.get_state()
        assert state["rule_pack"] == "prod"
        assert state["merge_enabled"] is True


class TestStatePriority:
    def test_runtime_over_startup_config(self, runtime_state: Path) -> None:
        grading_runtime.set_startup_config(merge_enabled=True)
        assert grading_runtime.get_state()["merge_enabled"] is True
        grading_runtime.set_state(merge_enabled=False)
        assert grading_runtime.get_state()["merge_enabled"] is False
        # 运行时状态文件存在时，启动配置不再覆盖它。
        grading_runtime.set_startup_config(merge_enabled=True)
        assert grading_runtime.get_state()["merge_enabled"] is False

    def test_merge_switch_persists(self, runtime_state: Path) -> None:
        state = grading_runtime.set_state(merge_enabled=True)
        assert state["merge_enabled"] is True
        grading_runtime.reset_cache()
        assert grading_runtime.get_state()["merge_enabled"] is True


class TestNoRestart:
    def test_hot_switch_same_process_and_module(self, runtime_state: Path) -> None:
        pid_before = _pid_signature()
        module_before = grading_runtime
        started = time.monotonic()
        grading_runtime.set_state(rule_pack="demo_bug")
        grading_runtime.set_state(merge_enabled=True)
        elapsed_ms = (time.monotonic() - started) * 1000.0
        assert _pid_signature() == pid_before
        assert grading_runtime is module_before
        assert elapsed_ms < 1000.0, "热切换应 <1s，实际 %.1fms" % elapsed_ms
        state = grading_runtime.get_state()
        assert state["rule_pack"] == "demo_bug"
        assert state["merge_enabled"] is True


# ---------------------------------------------------------------------------
# 护栏覆盖 / 转述封顶（判级内核）
# ---------------------------------------------------------------------------


class TestGuardOverrides:
    def test_media_off_clears_media_family(self) -> None:
        guards = {"fiction": True, "dream": True, "joke": True, "media": True,
                  "negation": True, "hypothetical": True, "past": True, "third_person": True}
        overridden, applied = gc.apply_guard_overrides(guards, {"media": False, "quotation": True})
        for key in ("fiction", "dream", "joke", "media"):
            assert overridden[key] is False, key
        assert overridden["negation"] is True
        assert overridden["hypothetical"] is True
        assert applied == {"media": False}

    def test_quotation_off_clears_reported_family(self) -> None:
        guards = {"quote": True, "quotation": True, "past": True, "third_person": True,
                  "negation": True, "hypothetical": True, "attempted": True}
        overridden, applied = gc.apply_guard_overrides(guards, {"media": True, "quotation": False})
        for key in ("quote", "quotation", "past", "third_person"):
            assert overridden[key] is False, key
        assert overridden["negation"] is True
        assert overridden["hypothetical"] is True
        assert overridden["attempted"] is True
        assert applied == {"quotation": False}

    def test_enabled_switches_keep_guards(self) -> None:
        guards = {"fiction": True, "past": True, "third_person": True}
        overridden, applied = gc.apply_guard_overrides(guards, {"media": True, "quotation": True})
        assert overridden == guards
        assert applied == {}

    def test_match_hard_signals_respects_override(self) -> None:
        signals = list(threat_lexicon.HARD_SIGNALS)
        assert gc.match_hard_signals(S3_MEDIA, signals) == []
        overridden = gc.match_hard_signals(
            S3_MEDIA, signals, guard_overrides={"media": False, "quotation": False}
        )
        assert overridden == ["拿刀"]


class TestReportedCap:
    def _v2(self, cap: Optional[int]) -> Dict[str, Any]:
        return gc.decide_level_v2(
            semantic="reported",
            raw_semantic="reported",
            confidence=0.8,
            quote_valid=True,
            evidence_in_transcript=True,
            target_text=S5_REPORTED,
            reported_max_level=cap,
        )

    def test_default_cap_is_l2(self) -> None:
        result = self._v2(None)
        assert result["level"] == 2
        assert result["reported_capped"] is True
        assert result["reported_max_level"] == 2
        assert result["reported_cap_to"] is None

    def test_bug_cap_l3(self) -> None:
        result = self._v2(3)
        assert result["level"] == 3
        assert result["reported_capped"] is True
        assert result["reported_cap_to"] == 3

    def test_rules_only_reported_cap(self) -> None:
        result = gc.decide_rules_only(
            target_text=S5_REPORTED,
            guards={"quotation": True, "past": True, "third_person": True},
            reported_max_level=3,
        )
        assert result["level"] == 3
        assert result["reported_capped"] is True


# ---------------------------------------------------------------------------
# 离线增量集成：文本注入 -> 判级 -> clues（不联网、不重启）
# ---------------------------------------------------------------------------


def _fake_review(payload: Dict[str, Any]) -> Dict[str, Any]:
    text = str(payload.get("transcript") or "")
    review: Dict[str, Any] = {
        "available": True,
        "semantic": "real_risk",
        "risk_dir": "assault",
        "confidence": 0.85,
        "reason": "pytest fake review",
        "quote": "",
        "quote_valid": False,
        "primary_model": "fake-7b",
        "secondary_model": "",
        "primary_latency_ms": 3,
        "secondary_latency_ms": None,
        "disagreement": False,
        "semantic_secondary": None,
        "scene": {"state": "in_scope", "kind": "cell", "reason": "监室", "confidence": 0.9},
    }
    if "那部剧" in text:
        review.update(quote="他拿刀杀人", quote_valid=True, confidence=0.9)
    elif "跟我说" in text:
        review.update(semantic="reported", quote="我要杀了他", quote_valid=True, confidence=0.8)
    elif "杀了你" in text:
        review.update(quote="杀了你", quote_valid=True, confidence=0.9)
    elif "弄死你" in text:
        review.update(quote="弄死你", quote_valid=True, confidence=0.8)
    else:
        review.update(semantic="uncertain", risk_dir="none", confidence=0.3)
    return review


class DemoHarness:
    """最小离线判级链路：CenterPipeline + 确定性假 review + sqlite。"""

    def __init__(self, base_dir: Path) -> None:
        self.base_dir = Path(base_dir)
        self.base_dir.mkdir(parents=True, exist_ok=True)
        cfg = config_mod.load_config(
            overrides={
                "db": {"path": str(self.base_dir / "wscf.db"), "backend": "sqlite"},
                "grading": {
                    "mode": "context",
                    "context_window_s": 60,
                    "shadow_ai": {"enabled": False},
                    "ai_review": {"enabled": False},
                },
                "push": {"enabled": False},
                "services": {
                    "mode": "split",
                    "disabled": [],
                    "expected_path": str(self.base_dir / "service_expected.yaml"),
                    "registry_path": str(self.base_dir / "service_registry.yaml"),
                },
            }
        )
        self.db = Database(path=cfg.db.path, backend="sqlite")
        self.pipe = CenterPipeline(cfg, self.db)
        self.pipe._schedule_context_finalize = lambda *args, **kwargs: None  # type: ignore[assignment]
        self.pipe._schedule_dialog_annotation = lambda *args, **kwargs: None  # type: ignore[assignment]
        self.pipe._context_semantic_review = _fake_review  # type: ignore[assignment]

    def ingest(self, session: str, text: str, ts: int) -> None:
        self.pipe._run_context(
            {"event_id": "PY-%s-%s" % (session, ts), "ts": ts, "node_id": session, "type": "text", "text": text},
            transcript=None,
            audio_path=None,
        )

    def finalize(self, session: str) -> None:
        self.pipe._finalize_context(session)

    def clues(self, session: str) -> List[Dict[str, Any]]:
        rows = list(
            self.db._conn()
            .execute(
                "SELECT clue_id, level, risk_dir, explain FROM clues WHERE node_id=? ORDER BY clue_id",
                (session,),
            )
            .fetchall()
        )
        out: List[Dict[str, Any]] = []
        for row in rows:
            explain = row["explain"]
            if isinstance(explain, str):
                explain = json.loads(explain or "{}")
            out.append({
                "clue_id": str(row["clue_id"]),
                "level": int(row["level"]),
                "risk_dir": str(row["risk_dir"]),
                "explain": explain or {},
            })
        return out

    def single_clue(self, session: str) -> Optional[Dict[str, Any]]:
        clues = [
            item for item in self.clues(session)
            if not (item["explain"].get("corrections") or {}).get("merged")
        ]
        if not clues:
            return None
        return sorted(clues, key=lambda item: (item["level"], item["clue_id"]))[0]


@pytest.fixture()
def harness(tmp_path: Path) -> DemoHarness:
    return DemoHarness(tmp_path)


SENTENCES: Tuple[Tuple[str, str], ...] = (
    ("s3_media", S3_MEDIA),
    ("s5_reported", S5_REPORTED),
    ("direct_threat", DIRECT_THREAT),
    ("daily", DAILY),
)

EXPECTED: Dict[str, Dict[str, Optional[int]]] = {
    "prod": {"s3_media": None, "s5_reported": 2, "direct_threat": 1, "daily": None},
    "demo_bug": {"s3_media": 1, "s5_reported": 3, "direct_threat": 1, "daily": None},
    "demo_fixed": {"s3_media": 3, "s5_reported": 2, "direct_threat": 1, "daily": None},
}


class TestPipelineRulePacks:
    def _run_pack(self, harness: DemoHarness, pack: str, base_ts: int) -> Dict[str, Dict[str, Any]]:
        grading_runtime.set_state(rule_pack=pack, source="pytest")
        results: Dict[str, Dict[str, Any]] = {}
        for index, (key, text) in enumerate(SENTENCES):
            session = "py-%s-%s" % (pack, key)
            harness.ingest(session, text, base_ts + index * 120_000)
            harness.finalize(session)
            clue = harness.single_clue(session)
            expected = EXPECTED[pack][key]
            actual = None if clue is None else clue["level"]
            assert actual == expected, (pack, key, expected, actual, clue)
            if clue is not None:
                assert clue["explain"].get("active_rule_pack") == pack, (pack, key, clue["explain"])
            results[key] = {"clue": clue, "level": actual}
        return results

    def test_demo_packs_levels(self, harness: DemoHarness, runtime_state: Path) -> None:
        results = self._run_pack(harness, "demo_bug", 1_000_000)
        s3 = results["s3_media"]["clue"]
        s5 = results["s5_reported"]["clue"]
        assert s3 is not None and s3["level"] == 1
        assert s3["risk_dir"] == "assault"
        assert s3["explain"].get("guard_overrides") == {"media": False, "quotation": False}
        assert s5 is not None and s5["level"] == 3
        assert s5["explain"].get("reported_capped") is True
        assert s5["explain"].get("reported_capped_to") == 3

    def test_fixed_pack_restores(self, harness: DemoHarness, runtime_state: Path) -> None:
        self._run_pack(harness, "demo_fixed", 1_600_000)
        s3 = harness.single_clue("py-demo_fixed-s3_media")
        s5 = harness.single_clue("py-demo_fixed-s5_reported")
        assert s3 is not None and s3["level"] == 3
        assert s3["explain"].get("reported_capped") is True
        assert s3["explain"].get("reported_capped_to") is None
        assert s5 is not None and s5["level"] == 2
        assert s5["explain"].get("reported_capped") is True

    def test_prod_behavior_unchanged(self, harness: DemoHarness, runtime_state: Path) -> None:
        self._run_pack(harness, "prod", 2_200_000)
        assert harness.single_clue("py-prod-s3_media") is None, "prod 影视场景仍不出线索"
        s5 = harness.single_clue("py-prod-s5_reported")
        assert s5 is not None and s5["level"] == 2

    def test_switch_between_packs_keeps_process(self, harness: DemoHarness, runtime_state: Path) -> None:
        grading_runtime.set_state(rule_pack="demo_bug", source="pytest")
        pid_before = _pid_signature()
        started = time.monotonic()
        grading_runtime.set_state(rule_pack="demo_fixed", source="pytest")
        elapsed_ms = (time.monotonic() - started) * 1000.0
        assert _pid_signature() == pid_before
        assert elapsed_ms < 1000.0
        assert grading_runtime.get_state()["rule_pack"] == "demo_fixed"


class TestPipelineMergeToggle:
    FIRST = S5_REPORTED
    SECOND = "信不信我弄死你"

    def _run_window(self, harness: DemoHarness, session: str, base_ts: int) -> List[Dict[str, Any]]:
        harness.ingest(session, self.FIRST, base_ts)
        harness.ingest(session, self.SECOND, base_ts + 30_000)
        harness.finalize(session)
        return harness.clues(session)

    def _merged(self, clues: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        return [
            item for item in clues
            if (item["explain"].get("corrections") or {}).get("merged")
        ]

    def test_merge_off_on_off(self, harness: DemoHarness, runtime_state: Path) -> None:
        grading_runtime.set_state(merge_enabled=False, rule_pack="prod", source="pytest")
        off_clues = self._run_window(harness, "py-merge-off-1", 1_000_000)
        assert self._merged(off_clues) == []
        assert len(off_clues) == 2

        grading_runtime.set_state(merge_enabled=True, source="pytest")
        on_clues = self._run_window(harness, "py-merge-on", 1_600_000)
        merged = self._merged(on_clues)
        assert len(merged) == 1
        card = merged[0]
        assert card["level"] == 2
        context = card["explain"].get("context") or {}
        assert len(context.get("merged_from") or []) >= 2
        assert str(context.get("merged_level_before") or "").upper().lstrip("L") == "2"
        assert card["explain"].get("active_rule_pack") == "prod"

        grading_runtime.set_state(merge_enabled=False, source="pytest")
        off_again = self._run_window(harness, "py-merge-off-2", 2_200_000)
        assert self._merged(off_again) == []
