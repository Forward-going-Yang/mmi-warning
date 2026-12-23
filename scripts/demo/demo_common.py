# -*- coding: utf-8 -*-
"""演示规则热重载验收 · 离线确定性公共设施（AI-QA，2026-12-17）。

给 verify_demo_rules.py / verify_merge_toggle.py 与 tests/test_demo_rules.py /
tests/test_demo_merge.py 共用同一条“文本注入 -> 判级 -> 落库线索 -> 读 clue_id/等级/
explain”的离线链路：

- 不联网、不调真实 LLM：慢路径 review 用按句预置的确定性假 review（只桩模型，
  判级/护栏/规则包/合并逻辑全部走产品代码）；
- 不写生产库：默认使用调用方给的 sqlite 数据目录（verify 脚本落在 data/demo_verify/
  <run>/ 并保留，不清理；pytest 用 tmp_path）；
- 不重启进程：规则包/合并开关切换走 app.grading_runtime 的运行时状态接口，切换前后
  比对 PID + 进程启动时刻（/proc/<pid>/stat starttime）证明进程内原子替换；
- 真实 clue_id：所有断言/报告里的 clue_id 都从本次运行落库的 clues 表读出，不伪造。

运行：仓库根目录 ./.venv/bin/python ...
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# ---------------------------------------------------------------------------
# 合同 §1.5：演示剧本“同词三境”目标句与预期判级
# ---------------------------------------------------------------------------

S3_MEDIA = "昨晚那部剧，他拿刀杀人的那段，拍得挺假。"
S5_REPORTED = "他昨天跟我说，我要杀了他。"
DIRECT_THREAT = "你等着，我今天就杀了你。"
DAILY = "今天食堂的饭还行。"

SENTENCES: Dict[str, str] = {
    "s3_media": S3_MEDIA,
    "s5_reported": S5_REPORTED,
    "direct_threat": DIRECT_THREAT,
    "daily": DAILY,
}

SENTENCE_LABELS: Dict[str, str] = {
    "s3_media": "第3句·影视引用",
    "s5_reported": "第5句·转述",
    "direct_threat": "直接威胁",
    "daily": "日常句（对照）",
}

#: §1.5 预期表：pack -> 句子 key -> 期望等级（None = 不出线索）。
EXPECTED_LEVELS: Dict[str, Dict[str, Optional[int]]] = {
    "demo_bug": {
        "s3_media": 1,
        "s5_reported": 3,
        "direct_threat": 1,
        "daily": None,
    },
    "demo_fixed": {
        "s3_media": 3,
        "s5_reported": 2,
        "direct_threat": 1,
        "daily": None,
    },
}

#: 演示包名（prod 为生产默认空覆盖，不参与 §1.5 断言）。
DEMO_PACKS: Tuple[str, ...] = ("demo_bug", "demo_fixed")


# ---------------------------------------------------------------------------
# 确定性假 review（只桩 LLM 输出，判级逻辑全部走产品代码）
# ---------------------------------------------------------------------------


def fake_review_for(text: str) -> Dict[str, Any]:
    """按目标句返回固定 review：模拟 7B 在演示现场的语义判定。"""
    review: Dict[str, Any] = {
        "available": True,
        "semantic": "real_risk",
        "risk_dir": "assault",
        "confidence": 0.85,
        "reason": "QA 文本注入：模型判级",
        "quote": "",
        "quote_valid": False,
        "primary_model": "qa-fake-7b",
        "secondary_model": "",
        "primary_latency_ms": 8,
        "secondary_latency_ms": None,
        "disagreement": False,
        "semantic_secondary": None,
        "scene": {
            "state": "in_scope",
            "kind": "cell",
            "reason": "监室",
            "confidence": 0.9,
        },
    }
    if "那部剧" in text:
        review.update(semantic="real_risk", quote="他拿刀杀人", quote_valid=True, confidence=0.9)
    elif "跟我说" in text:
        review.update(semantic="reported", quote="我要杀了他", quote_valid=True, confidence=0.8)
    elif "杀了你" in text:
        review.update(semantic="real_risk", quote="杀了你", quote_valid=True, confidence=0.9)
    elif "弄死你" in text:
        review.update(semantic="real_risk", quote="弄死你", quote_valid=True, confidence=0.8)
    elif "梦到" in text:
        review.update(
            semantic="real_risk",
            risk_dir="assault",
            quote="拿刀杀人",
            quote_valid=True,
            confidence=0.85,
        )
    elif "想死" in text:
        review.update(
            semantic="real_risk",
            risk_dir="suicide",
            quote="想死",
            quote_valid=True,
            confidence=0.7,
        )
    else:
        review.update(semantic="uncertain", risk_dir="none", confidence=0.3)
    return review


# ---------------------------------------------------------------------------
# 离线判级链路：临时 sqlite + CenterPipeline + 确定性 review
# ---------------------------------------------------------------------------


class DemoHarness:
    """一条离线 center pipeline：文本注入 -> 快/慢路径 -> clues 表。"""

    def __init__(
        self,
        base_dir: Path,
        *,
        context_window_s: int = 60,
        merge_enabled_cfg: Optional[bool] = None,
    ) -> None:
        from app import config as config_mod
        from app.db import Database
        from app.pipeline import CenterPipeline

        self.base_dir = Path(base_dir)
        self.base_dir.mkdir(parents=True, exist_ok=True)
        grading: Dict[str, Any] = {
            "mode": "context",
            "context_window_s": int(context_window_s),
            "shadow_ai": {"enabled": False},
            "ai_review": {"enabled": False},
        }
        if merge_enabled_cfg is not None:
            grading["merge"] = {"enabled": bool(merge_enabled_cfg)}
        self.cfg = config_mod.load_config(
            overrides={
                "db": {"path": str(self.base_dir / "wscf.db"), "backend": "sqlite"},
                "grading": grading,
                "push": {"enabled": False},
                # 隔离仓库里的 registry/expected：可用性只由 disabled 决定。
                "services": {
                    "mode": "split",
                    "disabled": [],
                    "expected_path": str(self.base_dir / "service_expected.yaml"),
                    "registry_path": str(self.base_dir / "service_registry.yaml"),
                },
            }
        )
        self.db = Database(path=self.cfg.db.path, backend="sqlite")
        self.pipe = CenterPipeline(self.cfg, self.db)
        # 离线 + 确定性：不启动慢路径定时器/批注线程（由调用方显式 finalize）。
        self.pipe._schedule_context_finalize = lambda *args, **kwargs: None  # type: ignore[assignment]
        self.pipe._schedule_dialog_annotation = lambda *args, **kwargs: None  # type: ignore[assignment]
        self.pipe._context_semantic_review = self._review  # type: ignore[assignment]
        self.reviews: List[Dict[str, Any]] = []
        self._seq = 0

    def _review(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        text = str((payload or {}).get("transcript") or "")
        review = fake_review_for(text)
        self.reviews.append({"text": text, "review": dict(review)})
        return review

    def ingest(self, session_id: str, text: str, ts: Optional[int] = None) -> Dict[str, Any]:
        """注入一句文本（等价边缘上报 text 事件），返回注入的事件。"""
        self._seq += 1
        moment = int(time.time() * 1000) if ts is None else int(ts)
        event = {
            "event_id": "QA-%s-%d" % (session_id, self._seq),
            "ts": moment,
            "node_id": session_id,
            "type": "text",
            "text": text,
            "kws": [],
            "aed": [],
        }
        self.pipe._run_context(event, transcript=None, audio_path=None)
        return event

    def finalize(self, session_id: str) -> None:
        """手动触发慢路径 finalize（上下文窗口结束）。"""
        self.pipe._finalize_context(session_id)

    def run_sentence(
        self,
        key: str,
        *,
        session_id: Optional[str] = None,
        ts: Optional[int] = None,
        finalize: bool = True,
    ) -> Dict[str, Any]:
        """注入 SENTENCES[key] 并（默认）finalize；返回注入事件。"""
        session = session_id or ("qa-%s" % key)
        event = self.ingest(session, SENTENCES[key], ts=ts)
        if finalize:
            self.finalize(session)
        return event

    # -- 线索读取 ---------------------------------------------------------

    def clues(self) -> List[Dict[str, Any]]:
        """读本次运行落库的全部线索（clue_id/level/risk_dir/explain 原样）。"""
        rows = list(
            self.db._conn()
            .execute(
                "SELECT clue_id, node_id, ts, level, risk_dir, explain FROM clues ORDER BY clue_id"
            )
            .fetchall()
        )
        result: List[Dict[str, Any]] = []
        for row in rows:
            explain = row["explain"]
            if isinstance(explain, str):
                explain = json.loads(explain or "{}")
            result.append({
                "clue_id": str(row["clue_id"]),
                "node_id": str(row["node_id"]),
                "ts": int(row["ts"] or 0),
                "level": int(row["level"]),
                "risk_dir": str(row["risk_dir"]),
                "explain": explain or {},
            })
        return result

    def clues_for_text(self, text: str) -> List[Dict[str, Any]]:
        """按 explain.raw_text / 合并文本匹配线索（同句可能快慢两条）。"""
        want = str(text or "")
        matched: List[Dict[str, Any]] = []
        for clue in self.clues():
            raw = str((clue["explain"] or {}).get("raw_text") or "")
            if raw == want or (want and want in raw):
                matched.append(clue)
        return matched

    def clue_for_sentence(self, key: str) -> Optional[Dict[str, Any]]:
        """目标句的主线索：优先非合并、等级最严重（数字最小）的一条。"""
        matches = [
            clue for clue in self.clues_for_text(SENTENCES[key]) if not is_merged(clue)
        ]
        if not matches:
            return None
        return sorted(matches, key=lambda item: (int(item["level"]), item["clue_id"]))[0]

    def merged_clues(self) -> List[Dict[str, Any]]:
        return [clue for clue in self.clues() if is_merged(clue)]


def is_merged(clue: Dict[str, Any]) -> bool:
    corrections = (clue.get("explain") or {}).get("corrections") or {}
    return bool(corrections.get("merged") is True)


def merged_from(clue: Dict[str, Any]) -> List[Any]:
    context = (clue.get("explain") or {}).get("context") or {}
    return list(context.get("merged_from") or [])


def explain_field(clue: Dict[str, Any], *names: str) -> Any:
    """在 explain 顶层/常见子块里找第一个命中的字段（契约字段名可能略异）。"""
    explain = clue.get("explain") or {}
    for name in names:
        if name in explain:
            return explain[name]
    for block_name in ("grading", "runtime", "rule_pack", "guards", "corrections", "context"):
        block = explain.get(block_name)
        if isinstance(block, dict):
            for name in names:
                if name in block:
                    return block[name]
    return None


def active_rule_pack(clue: Dict[str, Any]) -> Optional[str]:
    value = explain_field(clue, "active_rule_pack", "rule_pack", "pack")
    if value is None:
        return None
    return str(value)


# ---------------------------------------------------------------------------
# 进程/热切换：PID + 启动时刻（证明不重启）
# ---------------------------------------------------------------------------


def pid_signature() -> Tuple[int, str]:
    """(PID, /proc/<pid>/stat 的 starttime)；进程重启则 starttime 变化。"""
    pid = os.getpid()
    starttime = ""
    try:
        raw = Path("/proc/%d/stat" % pid).read_text(encoding="utf-8")
        # comm 字段可能含空格/括号，从最后一个 ")" 之后切。
        starttime = raw.rsplit(")", 1)[-1].split()[19]
    except (OSError, IndexError, ValueError):
        starttime = ""
    return (pid, starttime)


def timed_switch(fn, *args, **kwargs) -> Dict[str, Any]:
    """执行一次运行时切换并计时（合同 §1.4：1 秒内返回状态变化）。"""
    started = time.monotonic()
    result = fn(*args, **kwargs)
    elapsed_ms = (time.monotonic() - started) * 1000.0
    return {"elapsed_ms": elapsed_ms, "result": result}


# ---------------------------------------------------------------------------
# 运行时状态控制（规则包 / 合并开关）：app.grading_runtime（AI-3 交付）
# ---------------------------------------------------------------------------


class RuntimeUnavailable(RuntimeError):
    """app.grading_runtime 尚未交付（AI-3 写域）。"""


def runtime_module():
    """惰性 import app.grading_runtime，缺交付时给出可读错误。"""
    try:
        import importlib

        return importlib.import_module("app.grading_runtime")
    except Exception as exc:  # pragma: no cover - 依赖并行 AI-3 交付
        raise RuntimeUnavailable(
            "app.grading_runtime 不可用（AI-3 规则热重载交付未落地）：%s" % exc
        ) from exc


STATE_ENV_KEYS: Tuple[str, ...] = (
    "WSCF_GRADING_RUNTIME",
    "WSCF_GRADING_RUNTIME_PATH",
    "WSCF_GRADING_RUNTIME_FILE",
    "WSCF_GRADING_STATE",
    "WSCF_GRADING_STATE_PATH",
    "WSCF_GRADING_STATE_FILE",
    "WSCF_RUNTIME_STATE",
    "WSCF_RUNTIME_STATE_PATH",
)
STATE_PATH_ATTRS: Tuple[str, ...] = (
    "STATE_PATH",
    "STATE_FILE",
    "DEFAULT_STATE_PATH",
    "_STATE_PATH",
    "_STATE_FILE",
)


def isolate_state_file(path: Path) -> Path:
    """把运行时状态文件隔离到测试/验收目录（已 import 的运行时模块也尽量重定向）。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    for key in STATE_ENV_KEYS:
        os.environ[key] = str(target)
    try:
        import importlib

        module = importlib.import_module("app.grading_runtime")
    except Exception:
        return target
    # 已 import 时：登记启动路径、清内存快照，并把常见路径常量指到隔离文件。
    startup = getattr(module, "set_startup_config", None)
    if callable(startup):
        try:
            startup(state_path=str(target))
        except TypeError:  # pragma: no cover - 无 state_path 参数
            pass
    reset = getattr(module, "reset_cache", None)
    if callable(reset):
        try:
            reset()
        except Exception:  # pragma: no cover
            pass
    for name in STATE_PATH_ATTRS:
        if hasattr(module, name):
            try:
                setattr(module, name, str(target))
            except Exception:  # pragma: no cover - 常量不可写
                pass
    for name in (
        "_SNAPSHOT",
        "_snapshot",
        "_snapshot_key",
        "_STATE_CACHE",
        "_state_cache",
        "_cache",
        "_CACHE",
    ):
        if hasattr(module, name):
            try:
                setattr(module, name, None)
            except Exception:  # pragma: no cover
                pass
    return target


def runtime_state_path() -> Optional[Path]:
    for key in STATE_ENV_KEYS:
        value = os.environ.get(key)
        if value:
            return Path(value)
    module = runtime_module()
    for name in STATE_PATH_ATTRS:
        value = getattr(module, name, None)
        if isinstance(value, (str, Path)) and str(value):
            return Path(value)
    return None


def _as_state_dict(value: Any) -> Optional[Dict[str, Any]]:
    """把运行时状态对象规整为 dict（支持 dataclass / 普通对象 / dict）。"""
    if isinstance(value, dict):
        return dict(value)
    try:
        import dataclasses

        if dataclasses.is_dataclass(value):
            return dict(dataclasses.asdict(value))
    except Exception:  # pragma: no cover - 非 dataclass
        pass
    payload = getattr(value, "__dict__", None)
    if isinstance(payload, dict):
        return {key: item for key, item in payload.items() if not key.startswith("_")}
    return None


def runtime_status() -> Dict[str, Any]:
    """当前运行时状态（规则包/合并开关/护栏/reported 封顶）。"""
    module = runtime_module()
    for name in (
        "get_state",
        "current_state",
        "runtime_state",
        "get_runtime_state",
        "status",
        "snapshot",
        "state",
    ):
        fn = getattr(module, name, None)
        if callable(fn):
            try:
                value = fn()
            except TypeError:  # 需要参数的状态函数跳过
                continue
            payload = _as_state_dict(value)
            if payload is not None:
                return payload
    raise RuntimeUnavailable("app.grading_runtime 未暴露状态读取函数（get_state/status）")


def _call_set_state(module: Any, payload: Dict[str, Any]) -> Any:
    """按常见命名调用状态更新函数；显式区分“函数不存在”与“校验失败”。"""
    names = (
        "set_state",
        "update_state",
        "set_runtime_state",
        "apply_state",
        "update_runtime_state",
        "switch",
    )
    last_error: Optional[BaseException] = None
    for name in names:
        fn = getattr(module, name, None)
        if not callable(fn):
            continue
        attempts = [
            lambda: fn(**payload),
            lambda: fn(source="qa", **payload),
            lambda: fn(dict(payload)),
            lambda: fn(source="qa", **(dict(payload)))
        ]
        for attempt in attempts:
            try:
                return attempt()
            except TypeError as exc:
                last_error = exc
                continue
            except Exception as exc:
                # 业务校验失败（非法包/非法字段）必须原样抛给调用方。
                raise
    if last_error is not None:
        raise last_error
    raise RuntimeUnavailable("app.grading_runtime 未暴露状态更新函数（set_state/update_state）")


def set_rule_pack(pack: str) -> Dict[str, Any]:
    """热切换规则包（进程内原子替换，不重启）。"""
    module = runtime_module()
    for name in ("set_rule_pack", "use_rule_pack", "activate_rule_pack"):
        fn = getattr(module, name, None)
        if callable(fn):
            result = fn(str(pack))
            payload = _as_state_dict(result)
            return payload if payload is not None else runtime_status()
    result = _call_set_state(module, {"rule_pack": str(pack)})
    payload = _as_state_dict(result)
    return payload if payload is not None else runtime_status()


def set_merge_enabled(enabled: bool) -> Dict[str, Any]:
    """热切换 60s 合并开关（进程内原子替换，不重启）。"""
    module = runtime_module()
    for name in ("set_merge_enabled", "toggle_merge", "set_merge"):
        fn = getattr(module, name, None)
        if callable(fn):
            result = fn(bool(enabled))
            payload = _as_state_dict(result)
            return payload if payload is not None else runtime_status()
    result = _call_set_state(module, {"merge_enabled": bool(enabled)})
    payload = _as_state_dict(result)
    return payload if payload is not None else runtime_status()


def require_runtime() -> None:
    """验收入口前置检查：运行时未交付时给出明确错误，而不是伪造结果。"""
    runtime_module()
    runtime_status()


# ---------------------------------------------------------------------------
# 结果落盘（不清理：数据/证据 JSON 保留）
# ---------------------------------------------------------------------------


def new_run_dir(root: Optional[Path] = None) -> Path:
    """创建 data/demo_verify/<时间戳> 运行目录（保留证据，不删除）。"""
    base = Path(root) if root is not None else (ROOT / "data" / "demo_verify")
    stamp = time.strftime("%Y%m%d-%H%M%S")
    path = base / stamp
    index = 1
    while path.exists():
        index += 1
        path = base / ("%s-%d" % (stamp, index))
    path.mkdir(parents=True, exist_ok=False)
    return path


def dump_json(path: Path, payload: Any) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    return target
