"""黑话匹配器离线单测（unittest，不联网、不依赖服务器）。

用法（仓库根目录）：
    .venv-portal/bin/python scripts/test_slang_matcher.py
    .venv-portal/bin/python -m unittest scripts.test_slang_matcher -v
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import slang_matcher as sm  # noqa: E402

ALL_CONDITIONS_OFF = {
    "months": False,
    "festival": False,
    "time_window": False,
    "room": False,
    "required": False,
    "exclude": False,
}


def local_ms(year: int, month: int, day: int, hour: int = 0, minute: int = 0, second: int = 0) -> int:
    """构造 Asia/Shanghai 本地时间的毫秒时间戳。"""
    moment = datetime(year, month, day, hour, minute, second, tzinfo=sm.SHANGHAI_TZ)
    return int(moment.timestamp() * 1000)


def utc_ms(year: int, month: int, day: int, hour: int = 0, minute: int = 0, second: int = 0) -> int:
    """构造 UTC 时间的毫秒时间戳（用于验证时区换算）。"""
    moment = datetime(year, month, day, hour, minute, second, tzinfo=timezone.utc)
    return int(moment.timestamp() * 1000)


def make_entry(**overrides):
    """最小可用条目；overrides 覆盖字段。"""
    entry = {
        "id": "slang-test",
        "term": "回家",
        "category": "escape",
        "risk_dir": "escape",
        "severity": "medium",
        "weight": 5,
        "match": {"mode": "substring", "case_sensitive": False},
        "season_note": "测试条目",
        "enabled": True,
    }
    entry.update(overrides)
    return entry


class SlangMatcherTest(unittest.TestCase):
    """黑话语料加载、归一化、条件激活与容错。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)

    # ---- 工具 ----

    def write_corpus(self, data, name: str = "slang.json") -> Path:
        path = Path(self._tmp.name) / name
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return path

    def write_raw(self, text: str, name: str = "slang.json") -> Path:
        path = Path(self._tmp.name) / name
        path.write_text(text, encoding="utf-8")
        return path

    def load(self, data) -> sm.SlangCorpus:
        return sm.load_corpus(str(self.write_corpus(data)))

    def match(self, data, text: str, **ctx):
        return sm.match_slang(text, ctx, self.load(data))

    # ---- 容错加载 ----

    def test_missing_file_returns_empty_corpus(self) -> None:
        missing = Path(self._tmp.name) / "no-such-file.json"
        corpus = sm.load_corpus(str(missing))
        self.assertEqual(len(corpus), 0)
        self.assertTrue(corpus.warnings)
        self.assertIn("不存在", corpus.warnings[0])
        self.assertEqual(sm.match_slang("回家", {"ts": local_ms(2026, 2, 17)}, corpus), [])

    def test_empty_array_and_none_corpus(self) -> None:
        corpus = self.load([])
        self.assertEqual(len(corpus), 0)
        self.assertEqual(corpus.warnings, [])
        self.assertEqual(sm.match_slang("回家", {}, corpus), [])
        self.assertEqual(sm.match_slang("回家", {}, None), [])
        self.assertEqual(sm.match_slang("回家", {}, sm.SlangCorpus()), [])

    def test_blank_file_and_broken_json_tolerated(self) -> None:
        blank = sm.load_corpus(str(self.write_raw("   \n", "blank.json")))
        self.assertEqual(len(blank), 0)
        self.assertTrue(blank.warnings)

        broken = sm.load_corpus(str(self.write_raw("{not json", "broken.json")))
        self.assertEqual(len(broken), 0)
        self.assertTrue(any("JSON" in warning for warning in broken.warnings))

        wrong_type = sm.load_corpus(str(self.write_raw('"just a string"', "wrong.json")))
        self.assertEqual(len(wrong_type), 0)
        self.assertTrue(wrong_type.warnings)

    def test_alternate_top_level_key(self) -> None:
        corpus = self.load({"entries": [make_entry()]})
        self.assertEqual(len(corpus), 1)

    def test_no_id_generates_auto_id(self) -> None:
        corpus = self.load([make_entry(id=None)])
        self.assertEqual(len(corpus), 1)
        self.assertTrue(any("id" in warning for warning in corpus.warnings))
        hits = sm.match_slang("回家", {}, corpus)
        self.assertTrue(hits[0]["id"].startswith("slang-auto-"))

    def test_disabled_entry_is_ignored(self) -> None:
        corpus = self.load([make_entry(enabled=False)])
        self.assertEqual(len(corpus), 0)
        self.assertEqual(sm.match_slang("回家", {}, corpus), [])

    def test_bad_entries_are_skipped_with_warnings(self) -> None:
        data = [
            "not-an-object",
            123,
            None,
            {},
            {"term": ""},
            {"term": 5},
            {"term": "坏条件1", "conditions": "not-dict"},
            {"term": "坏条件2", "conditions": {"months": "2"}},
            {"term": "坏条件3", "conditions": {"months": [0, 13]}},
            {"term": "坏条件4", "conditions": {"time_windows": ["25:00-99:00"]}},
            {"term": "坏条件5", "conditions": {"festivals": [{"name": "spring_festival", "offset_days": "x"}]}},
            {"term": "好词", "id": "good", "severity": "low", "weight": 1, "conditions": {}},
        ]
        corpus = self.load(data)
        self.assertEqual(len(corpus), 1)
        self.assertEqual(corpus.terms[0].term, "好词")
        self.assertGreaterEqual(len(corpus.warnings), 8)
        hits = sm.match_slang("好词", {}, corpus)
        self.assertEqual([hit["id"] for hit in hits], ["good"])

    def test_alias_and_variant_list_tolerance(self) -> None:
        corpus = self.load(
            [make_entry(aliases=[1, "", "回老家"], asr_variants="回加，会家", conditions=None)]
        )
        self.assertEqual(len(corpus), 1)
        self.assertEqual(len(sm.match_slang("回加", {}, corpus)), 1)
        self.assertEqual(len(sm.match_slang("回老家", {}, corpus)), 1)

    # ---- 命中结构与归一化 ----

    def test_basic_hit_payload(self) -> None:
        corpus = self.load([make_entry()])
        hits = sm.match_slang("他说他今天要回家", {"ts": local_ms(2026, 6, 1, 12)}, corpus)
        self.assertEqual(len(hits), 1)
        hit = hits[0]
        self.assertEqual(
            set(hit),
            {
                "id",
                "term",
                "matched_text",
                "category",
                "risk_dir",
                "severity",
                "weight",
                "note",
                "conditions_applied",
            },
        )
        self.assertEqual(hit["id"], "slang-test")
        self.assertEqual(hit["term"], "回家")
        self.assertEqual(hit["matched_text"], "回家")
        self.assertEqual(hit["category"], "escape")
        self.assertEqual(hit["risk_dir"], "escape")
        self.assertEqual(hit["severity"], "medium")
        self.assertEqual(hit["weight"], 5)
        self.assertEqual(hit["note"], "测试条目")
        self.assertEqual(hit["conditions_applied"], ALL_CONDITIONS_OFF)

    def test_normalization_fullwidth_and_punctuation(self) -> None:
        corpus = self.load([make_entry(term="回家", conditions=None)])
        hits = sm.match_slang("他 回 家！", {}, corpus)
        self.assertEqual(len(hits), 1)
        self.assertEqual(sm.normalize_text(hits[0]["matched_text"]), "回家")

        english = self.load([make_entry(id="en", term="abc", conditions=None)])
        self.assertEqual(len(sm.match_slang("ＡＢＣ", {}, english)), 1)
        self.assertEqual(len(sm.match_slang("Ａ，Ｂ，Ｃ！", {}, english)), 1)
        self.assertEqual(len(sm.match_slang("A B C", {}, english)), 1)

        sensitive = self.load(
            [
                make_entry(
                    id="en-case",
                    term="ABC",
                    match={"mode": "substring", "case_sensitive": True},
                    conditions=None,
                )
            ]
        )
        self.assertEqual(sm.match_slang("abc", {}, sensitive), [])
        self.assertEqual(len(sm.match_slang("ABC", {}, sensitive)), 1)

    def test_asr_variant_matches_canonical_term(self) -> None:
        corpus = self.load([make_entry(term="回家", asr_variants=["回加", "会家"], conditions=None)])
        hits = sm.match_slang("他说回加了", {}, corpus)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["term"], "回家")
        self.assertEqual(hits[0]["matched_text"], "回加")
        self.assertEqual(len(sm.match_slang("会家咯", {}, corpus)), 1)

    def test_aliases_match_and_prefer_longest(self) -> None:
        corpus = self.load([make_entry(term="回家", aliases=["回老家", "回家过年"], conditions=None)])
        self.assertEqual(sm.match_slang("他想回老家", {}, corpus)[0]["matched_text"], "回老家")
        self.assertEqual(sm.match_slang("回家过年了", {}, corpus)[0]["matched_text"], "回家过年")

    def test_unrelated_text_no_hit(self) -> None:
        self.assertEqual(self.match([make_entry()], "今天食堂吃什么"), [])

    def test_exact_mode_requires_whole_segment(self) -> None:
        corpus = self.load(
            [make_entry(term="开饭", match={"mode": "exact", "case_sensitive": False}, conditions=None)]
        )
        self.assertEqual(sm.match_slang("今晚开饭", {}, corpus), [])
        hits = sm.match_slang("今晚 开饭！", {}, corpus)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["matched_text"], "开饭")
        self.assertEqual(len(sm.match_slang("开饭", {}, corpus)), 1)

        english = self.load([make_entry(term="open", match={"mode": "exact"}, conditions=None)])
        self.assertEqual(len(sm.match_slang("open the door", {}, english)), 1)
        self.assertEqual(sm.match_slang("opendoor", {}, english), [])

    def test_result_order_is_corpus_order(self) -> None:
        corpus = self.load(
            [
                make_entry(id="a", term="开饭", conditions=None),
                make_entry(id="b", term="回家", conditions=None),
            ]
        )
        hits = sm.match_slang("回家开饭", {}, corpus)
        self.assertEqual([hit["term"] for hit in hits], ["开饭", "回家"])

    def test_severity_and_weight_are_passed_through(self) -> None:
        corpus = self.load([make_entry(severity="high", weight=2.5, conditions=None)])
        hit = sm.match_slang("回家", {}, corpus)[0]
        self.assertEqual(hit["severity"], "high")
        self.assertEqual(hit["weight"], 2.5)

        corpus = self.load([make_entry(severity="weird", weight="7", conditions=None)])
        hit = sm.match_slang("回家", {}, corpus)[0]
        self.assertEqual(hit["severity"], "weird")
        self.assertEqual(hit["weight"], 7)
        self.assertTrue(corpus.warnings)

    # ---- 季节 / 节日 ----

    def test_months_activation(self) -> None:
        corpus = self.load([make_entry(conditions={"months": [1, 2, 12]})])
        self.assertEqual(len(self.match([make_entry(conditions={"months": [1, 2, 12]})], "回家", ts=local_ms(2026, 2, 10, 12))), 1)
        self.assertEqual(len(self.match([make_entry(conditions={"months": [1, 2, 12]})], "回家", ts=local_ms(2026, 12, 31, 12))), 1)
        self.assertEqual(sm.match_slang("回家", {"ts": local_ms(2026, 6, 15, 12)}, corpus), [])
        self.assertEqual(sm.match_slang("回家", {}, corpus), [])

    def test_timezone_month_boundary(self) -> None:
        corpus = self.load([make_entry(conditions={"months": [2]})])
        # UTC 2026-01-31 16:30 == 上海 2026-02-01 00:30
        self.assertEqual(len(sm.match_slang("回家", {"ts": utc_ms(2026, 1, 31, 16, 30)}, corpus)), 1)
        # UTC 2026-02-28 16:30 == 上海 2026-03-01 00:30
        self.assertEqual(sm.match_slang("回家", {"ts": utc_ms(2026, 2, 28, 16, 30)}, corpus), [])

    def test_spring_festival_window(self) -> None:
        corpus = self.load(
            [
                make_entry(
                    conditions={
                        "festivals": [{"name": "spring_festival", "offset_days": [-10, 20]}]
                    }
                )
            ]
        )

        def hit(year: int, month: int, day: int) -> bool:
            return bool(sm.match_slang("回家", {"ts": local_ms(year, month, day, 12)}, corpus))

        self.assertTrue(hit(2026, 2, 10), "节前 7 天应命中")
        self.assertTrue(hit(2026, 2, 17), "春节当天应命中")
        self.assertTrue(hit(2026, 3, 9), "节后第 20 天应命中")
        self.assertFalse(hit(2026, 3, 10), "节后第 21 天不应命中")
        self.assertFalse(hit(2026, 1, 20), "节前第 28 天不应命中")
        self.assertFalse(hit(2026, 6, 1), "6 月不应命中")
        self.assertTrue(hit(2027, 2, 6), "内置日历应覆盖 2027 春节")

    def test_festival_day_uses_shanghai_timezone(self) -> None:
        corpus = self.load(
            [make_entry(conditions={"festivals": [{"name": "spring_festival", "offset_days": [0, 0]}]})]
        )
        # UTC 2026-02-16 17:00 == 上海 2026-02-17 01:00（春节当天）
        self.assertEqual(len(sm.match_slang("回家", {"ts": utc_ms(2026, 2, 16, 17, 0)}, corpus)), 1)
        # UTC 2026-02-17 17:00 == 上海 2026-02-18 01:00（节后一天）
        self.assertEqual(sm.match_slang("回家", {"ts": utc_ms(2026, 2, 17, 17, 0)}, corpus), [])
        # UTC 2026-02-16 12:00 == 上海 2026-02-16 20:00（节前一天）
        self.assertEqual(sm.match_slang("回家", {"ts": utc_ms(2026, 2, 16, 12, 0)}, corpus), [])

    def test_builtin_mid_autumn_and_national_day(self) -> None:
        corpus = self.load(
            [
                make_entry(
                    id="mid",
                    term="月饼",
                    conditions={"festivals": [{"name": "mid_autumn", "offset_days": [0, 0]}]},
                ),
                make_entry(
                    id="nat",
                    term="升旗",
                    conditions={"festivals": [{"name": "national_day", "offset_days": [0, 0]}]},
                ),
            ]
        )
        self.assertEqual(len(sm.match_slang("月饼", {"ts": local_ms(2026, 9, 25, 12)}, corpus)), 1)
        self.assertEqual(sm.match_slang("月饼", {"ts": local_ms(2026, 9, 24, 12)}, corpus), [])
        self.assertEqual(len(sm.match_slang("升旗", {"ts": local_ms(2026, 10, 1, 12)}, corpus)), 1)
        self.assertEqual(sm.match_slang("升旗", {"ts": local_ms(2026, 9, 30, 12)}, corpus), [])
        self.assertEqual(len(sm.match_slang("升旗", {"ts": local_ms(2027, 10, 1, 12)}, corpus)), 1)

    def test_top_level_festival_override(self) -> None:
        data = {
            "festivals": {"spring_festival": ["2027-03-01"]},
            "terms": [
                make_entry(
                    conditions={"festivals": [{"name": "spring_festival", "offset_days": [0, 0]}]}
                )
            ],
        }
        corpus = self.load(data)
        self.assertEqual(len(sm.match_slang("回家", {"ts": local_ms(2027, 3, 1, 12)}, corpus)), 1)
        self.assertEqual(sm.match_slang("回家", {"ts": local_ms(2027, 2, 6, 12)}, corpus), [])

        # 只覆盖了春节，中秋仍走内置日历
        data2 = {
            "festivals": {"spring_festival": ["2027-03-01"]},
            "terms": [
                make_entry(
                    id="mid",
                    term="月饼",
                    conditions={"festivals": [{"name": "mid_autumn", "offset_days": [0, 0]}]},
                )
            ],
        }
        corpus2 = self.load(data2)
        self.assertEqual(len(sm.match_slang("月饼", {"ts": local_ms(2026, 9, 25, 12)}, corpus2)), 1)

    def test_bad_festival_override_keeps_builtin(self) -> None:
        data = {
            "festivals": {"spring_festival": ["not-a-date"]},
            "terms": [
                make_entry(
                    conditions={"festivals": [{"name": "spring_festival", "offset_days": [0, 0]}]}
                )
            ],
        }
        corpus = self.load(data)
        self.assertTrue(corpus.warnings)
        self.assertEqual(len(sm.match_slang("回家", {"ts": local_ms(2026, 2, 17, 12)}, corpus)), 1)

    def test_unknown_festival_never_satisfied(self) -> None:
        corpus = self.load(
            [make_entry(conditions={"festivals": [{"name": "unknown_festival", "offset_days": [0, 0]}]})]
        )
        self.assertTrue(any("未知节日" in warning for warning in corpus.warnings))
        self.assertEqual(sm.match_slang("回家", {"ts": local_ms(2026, 2, 17, 12)}, corpus), [])

    def test_festival_offset_swapped_is_tolerated(self) -> None:
        corpus = self.load(
            [
                make_entry(
                    conditions={"festivals": [{"name": "spring_festival", "offset_days": [20, -10]}]}
                )
            ]
        )
        self.assertTrue(corpus.warnings)
        self.assertEqual(len(sm.match_slang("回家", {"ts": local_ms(2026, 2, 10, 12)}, corpus)), 1)

    # ---- 时段 ----

    def test_cross_midnight_time_window(self) -> None:
        corpus = self.load([make_entry(conditions={"time_windows": ["21:00-06:00"]})])

        def hit(hour: int, minute: int = 0) -> bool:
            return bool(sm.match_slang("回家", {"ts": local_ms(2026, 12, 1, hour, minute)}, corpus))

        for hour, minute in [(21, 0), (23, 59), (0, 0), (3, 0), (5, 59), (6, 0)]:
            self.assertTrue(hit(hour, minute), "应命中 %02d:%02d" % (hour, minute))
        for hour, minute in [(6, 1), (12, 0), (20, 59)]:
            self.assertFalse(hit(hour, minute), "不应命中 %02d:%02d" % (hour, minute))

    def test_time_window_uses_shanghai_time(self) -> None:
        corpus = self.load([make_entry(conditions={"time_windows": ["21:00-06:00"]})])
        # UTC 2026-12-01 13:30 == 上海 21:30 → 命中
        self.assertEqual(len(sm.match_slang("回家", {"ts": utc_ms(2026, 12, 1, 13, 30)}, corpus)), 1)
        # UTC 2026-12-01 22:30 == 上海次日 06:30 → 不命中
        self.assertEqual(sm.match_slang("回家", {"ts": utc_ms(2026, 12, 1, 22, 30)}, corpus), [])

        moment = sm.local_datetime(utc_ms(2026, 12, 1, 13, 30))
        self.assertIsNotNone(moment)
        self.assertEqual(moment.tzinfo.key, "Asia/Shanghai")
        self.assertEqual((moment.hour, moment.minute), (21, 30))

    def test_parse_time_window_helper(self) -> None:
        self.assertEqual(sm.parse_time_window("21:00-06:00"), (1260, 1800))
        self.assertEqual(sm.parse_time_window("11:00-13:00"), (660, 780))
        self.assertIsNone(sm.parse_time_window("abc"))
        self.assertIsNone(sm.parse_time_window("25:00-26:00"))
        self.assertTrue(sm.in_time_windows(["21:00-06:00"], local_ms(2026, 12, 1, 1, 30)))
        self.assertFalse(sm.in_time_windows(["21:00-06:00"], local_ms(2026, 12, 1, 12, 0)))
        self.assertIsNone(sm.local_datetime(None))

    # ---- 上下文 / 场域 ----

    def test_required_context(self) -> None:
        corpus = self.load([make_entry(conditions={"required_context": ["看守", "门"]})])
        ts = local_ms(2026, 6, 1, 12)
        self.assertEqual(sm.match_slang("我得回家了", {"ts": ts}, corpus), [])

        hits = sm.match_slang("我得回家了", {"ts": ts, "recent_texts": ["门那边我看过了"]}, corpus)
        self.assertEqual(len(hits), 1)
        self.assertTrue(hits[0]["conditions_applied"]["required"])

        self.assertEqual(len(sm.match_slang("门边我得回家了", {"ts": ts}, corpus)), 1)
        # 近文与当前句逐句匹配，不跨句拼接
        self.assertEqual(sm.match_slang("守，回家", {"ts": ts, "recent_texts": ["看"]}, corpus), [])
        # recent_texts 传单个字符串也接受
        self.assertEqual(
            len(sm.match_slang("回家", {"ts": ts, "recent_texts": "门那边看过了"}, corpus)), 1
        )

    def test_exclude_context(self) -> None:
        corpus = self.load([make_entry(conditions={"exclude_context": ["想家", "思念"]})])
        ts = local_ms(2026, 6, 1, 12)
        self.assertEqual(len(sm.match_slang("我想回家", {"ts": ts}, corpus)), 1)
        self.assertEqual(sm.match_slang("我想家，也想回家", {"ts": ts}, corpus), [])
        self.assertEqual(
            sm.match_slang("回家", {"ts": ts, "recent_texts": ["他有点想家"]}, corpus), []
        )

    def test_room_restriction(self) -> None:
        corpus = self.load([make_entry(conditions={"rooms": ["监室", "禁闭"]})])
        ts = local_ms(2026, 6, 1, 12)
        self.assertEqual(len(sm.match_slang("回家", {"ts": ts, "room": "07监室"}, corpus)), 1)
        self.assertEqual(len(sm.match_slang("回家", {"ts": ts, "room": "禁闭室A"}, corpus)), 1)
        self.assertEqual(sm.match_slang("回家", {"ts": ts, "room": "活动室"}, corpus), [])
        self.assertEqual(sm.match_slang("回家", {"ts": ts, "room": ""}, corpus), [])
        self.assertEqual(sm.match_slang("回家", {"ts": ts}, corpus), [])

    def test_invalid_ts_is_tolerated(self) -> None:
        corpus = self.load([make_entry(conditions={"months": [2]})])
        self.assertEqual(sm.match_slang("回家", {"ts": "not-a-number"}, corpus), [])
        self.assertEqual(sm.match_slang("回家", {"ts": None}, corpus), [])
        plain = self.load([make_entry(conditions=None)])
        self.assertEqual(len(sm.match_slang("回家", {"ts": None, "room": None}, plain)), 1)

    def test_now_ms_overrides_event_ts(self) -> None:
        corpus = self.load([make_entry(conditions={"months": [2]})])
        june = local_ms(2026, 6, 1, 12)
        february = local_ms(2026, 2, 1, 12)
        self.assertEqual(sm.match_slang("回家", {"ts": june}, corpus), [])
        self.assertEqual(len(sm.match_slang("回家", {"ts": june, "now_ms": february}, corpus)), 1)

    # ---- 条件标记 / 参数形态 ----

    def test_conditions_applied_flags(self) -> None:
        corpus = self.load(
            [
                make_entry(
                    conditions={
                        "months": [2],
                        "festivals": [{"name": "spring_festival", "offset_days": [-10, 20]}],
                        "time_windows": ["00:00-23:59"],
                        "rooms": ["监室"],
                        "required_context": ["门"],
                        "exclude_context": ["想家"],
                    }
                )
            ]
        )
        hits = sm.match_slang(
            "门没锁，回家",
            {"ts": local_ms(2026, 2, 17, 10), "room": "07监室"},
            corpus,
        )
        self.assertEqual(len(hits), 1)
        self.assertEqual(
            hits[0]["conditions_applied"],
            {
                "months": True,
                "festival": True,
                "time_window": True,
                "room": True,
                "required": True,
                "exclude": True,
            },
        )

    def test_corpus_argument_forms(self) -> None:
        plain = [make_entry(conditions=None)]
        self.assertEqual(len(sm.match_slang("回家", {}, plain)), 1)
        self.assertEqual(len(sm.match_slang("回家", {}, {"terms": plain})), 1)
        path = self.write_corpus(plain)
        self.assertEqual(len(sm.match_slang("回家", {}, str(path))), 1)
        self.assertEqual(sm.match_slang("回家", {}, None), [])

    def test_pipeline_style_raw_entries_roundtrip(self) -> None:
        # pipeline 会把 load_corpus 结果过滤成 List[dict] 再回传给 match_slang，
        # 因此迭代语料必须给出原始条目 dict。
        corpus = self.load([make_entry(conditions=None)])
        raw = [item for item in corpus if isinstance(item, dict)]
        self.assertEqual(len(raw), 1)
        self.assertEqual(raw[0]["term"], "回家")
        self.assertEqual(len(sm.match_slang("回家", {}, raw)), 1)

        disabled = self.load([make_entry(enabled=False)])
        raw_disabled = [item for item in disabled if isinstance(item, dict)]
        self.assertEqual(len(raw_disabled), 1)
        self.assertEqual(sm.match_slang("回家", {}, raw_disabled), [])

    def test_empty_text_no_hit(self) -> None:
        corpus = self.load([make_entry(conditions=None)])
        self.assertEqual(sm.match_slang("", {}, corpus), [])
        self.assertEqual(sm.match_slang("，！？", {}, corpus), [])
        self.assertEqual(sm.match_slang(None, {}, corpus), [])

    def test_corpus_match_convenience_method(self) -> None:
        corpus = self.load([make_entry(conditions=None)])
        self.assertEqual(len(corpus.match("回家", {})), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
