"""判级规则单测：情绪不定级、单路证据分级、边缘关键词弱证据。

用法（仓库根目录，无需模型）：
    python scripts/test_grading_rules.py
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import grading  # noqa: E402

FAILS = 0


def check(label: str, ok: bool, detail: str = "") -> None:
    """记录断言。"""
    global FAILS
    print("[%s] %s%s" % ("PASS" if ok else "FAIL", label, ("：" + detail) if detail and not ok else ""))
    if not ok:
        FAILS += 1


def main() -> int:
    """入口。"""
    grading.load_keyword_levels(str(ROOT / "config" / "keywords.levels.tsv"))
    # 1. 情绪不参与置信度
    conf, _ = grading.compute_confidence(emotion_cue=True)
    check("仅情绪 → 低置信", conf == grading.CONFIDENCE_LOW, conf)
    conf2, _ = grading.compute_confidence(text_hit=True)
    check("文本单路 → 中置信", conf2 == grading.CONFIDENCE_MEDIUM, conf2)

    # 2. 单路证据分级
    lv, _ = grading.resolve_level(grading.CONFIDENCE_MEDIUM, None, False, False, slang_only=True)
    check("仅黑话 → L3", lv == 3, "L%s" % lv)
    res_slang = grading.grade(
        hard_signal=None, text_hit=True, acoustic_hit=False, emotion_cue=False,
        context_support=False, context_conflict=False, votes={}, slang_hit=True, slang_only=True,
    )
    check("仅黑话（text_hit 仅由黑话置位）→ L3", res_slang.level == 3, "L%s" % res_slang.level)
    lv2, _ = grading.resolve_level(grading.CONFIDENCE_MEDIUM, None, False, True, aed_strong=False)
    check("仅弱声学（撞击/金属） → L3", lv2 == 3, "L%s" % lv2)
    lv3, _ = grading.resolve_level(grading.CONFIDENCE_MEDIUM, None, False, True, aed_strong=True)
    check("仅强声学（玻璃/尖叫） → L2", lv3 == 2, "L%s" % lv3)
    lv4, _ = grading.resolve_level(grading.CONFIDENCE_MEDIUM, None, True, False)
    check("文本单路 → L2", lv4 == 2, "L%s" % lv4)
    lv5, _ = grading.resolve_level(grading.CONFIDENCE_HIGH, None, True, True)
    check("文本+声学双路高置信 → L1", lv5 == 1, "L%s" % lv5)
    hard = grading.HardSignal(rule_id="button", rule_name="按键求助", risk_dir="none", reason="t", matched=["button"], reliability=0.99)
    lv6, _ = grading.resolve_level(grading.CONFIDENCE_LOW, hard, False, False)
    check("硬信号直通 L1（不受单路限制）", lv6 == 1, "L%s" % lv6)

    # 3. 边缘关键词弱证据
    grading.load_keyword_levels(str(ROOT / "config" / "keywords.levels.tsv"))
    hits = grading.edge_keyword_hits([
        {"word": "出事了", "conf": 0.8},
        {"word": "有人吗", "conf": 0.8},
        {"word": "不存在的词", "conf": 0.8},
    ])
    words = [h["word"] for h in hits]
    check("「出事了」计入弱证据", "出事了" in words, str(words))
    check("「有人吗」因歧义排除", "有人吗" not in words, str(words))
    check("未收录词排除", "不存在的词" not in words, str(words))
    low = grading.edge_keyword_hits([{"word": "出事了", "conf": 0.1}])
    check("置信度过低不计入", not low, str(low))

    # 4. 黑话探针：不进弱文本证据；共现风险词保护
    slang_hits = grading.edge_keyword_hits([{"word": "开饭", "conf": 0.8}])
    check("黑话探针不进文本证据", not slang_hits, str(slang_hits))
    check("正常黑话语境不触发共现保护", not grading.has_risk_cooccurrence("今晚开饭，别迟到"))
    check("带刀语境触发共现保护", grading.has_risk_cooccurrence("今晚开饭，把刀带上"))

    # 5. 时段语境：夜间词或夜间时刻 → abnormal（黑话此时至少 L2）
    import datetime as _dt

    daytime = int(_dt.datetime(2026, 11, 27, 15, 0).timestamp() * 1000)
    nighttime = int(_dt.datetime(2026, 11, 27, 23, 0).timestamp() * 1000)
    cfg = grading.CUMULATIVE_DEFAULT
    check("「今晚」判为时段异常", grading.time_context("今晚开饭", daytime)["abnormal"])
    check("白天普通话语不异常", not grading.time_context("做完工作马上开饭", daytime)["abnormal"])
    check("23:00 触发判为夜间", grading.time_context("开饭", nighttime)["clock_night"])
    check("15:00 触发不算夜间", not grading.time_context("开饭", daytime)["clock_night"])

    # 6. 语料补词：方式类/明确意图应命中危险词
    for word in ("烧炭", "跳河", "活不下去", "离开这个世界"):
        hits = grading.scan_danger_words("我想%s" % word)
        check("危险词覆盖「%s」" % word, any(h["word"] == word for h in hits), str(hits))
    # 状态词不进危险词表（避免「好累」直接 L1）
    for word in ("痛苦", "好累", "绝望", "折磨", "崩溃"):
        check("状态词「%s」不在一级词表" % word, word not in grading.DANGER_PATTERNS.get("suicide", ()))

    # 7. 证据质量门控与累计护栏（2026-11-28）
    check("ASR 乱码质量低", grading.asr_quality("因为我怕的就是现在后上传。") < 0.7,
          "=%.2f" % grading.asr_quality("因为我怕的就是现在后上传。"))
    check("ASR 正常句质量高", grading.asr_quality("我不想活了，救救我") >= 0.7,
          "=%.2f" % grading.asr_quality("我不想活了，救救我"))
    hits = grading.edge_keyword_hits([{"word": "我怕", "conf": 0.9}], (1, 2), "")
    check("弱词「我怕」无语境不计入", not hits, str(hits))
    hits2 = grading.edge_keyword_hits([{"word": "我怕", "conf": 0.9}], (1, 2), "我怕他打死我")
    check("弱词「我怕」有风险语境计入", bool(hits2), str(hits2))
    strong = grading.edge_keyword_hits([{"word": "救命", "conf": 0.9}], (1, 2), "")
    check("L1 词「救命」无论语境都计入", bool(strong), str(strong))
    lv, _ = grading.cumulative_escalate(3, 6, None, has_strong=False)
    check("纯弱信号累计封顶 L2", lv == 2, str(lv))
    lv2, _ = grading.cumulative_escalate(3, 6, None, has_strong=True)
    check("有强证据时累计可升 L1", lv2 == 1, str(lv2))

    # 8. 硬信号语境门控（2026-11-28）
    def hard(text: str):
        return grading.detect_hard_signal({"type": "keyword", "trigger": "", "kws": []}, transcript=text)

    check("转述自杀不升硬信号", hard("我哥上次说他想跳楼") is None, str(hard("我哥上次说他想跳楼")))
    check("否定句不升硬信号", hard("我不会去死的") is None)
    check("新闻播报不升硬信号", hard("据新闻报道有人跳楼") is None)
    check("真实呼救仍升硬信号", hard("救命，别打了") is not None)
    check("明确自杀仍升硬信号", hard("我不想活了") is not None)
    check("医疗急症命中「吐血」", bool(grading.scan_danger_words("他吐血了")))
    check("否定句不进关键词", not grading.scan_danger_words("我不会去死的"))
    check("转述仍保留关键词（L2 复核）", bool(grading.scan_danger_words("我哥说想跳楼")))

    # 9. 自杀意念变体表达（2026-11-29 漏判修复）
    check("变体「没有活下去的必要」命中硬信号词", bool(grading.scan_danger_words("没有活下去的必要了")))
    check("弱意图「想走了」被识别", "想走了" in grading.detect_weak_intent("感觉有点想走了"))
    check("「想走了回家」按离开场所处理，不算弱意图", grading.detect_weak_intent("我想走了回家睡觉") == [])
    check("无离开语境时「想走了」算弱意图", grading.detect_weak_intent("感觉有点想走了") == ["想走了"])
    check("硬信号含变体表达", hard("没有活下去的必要了") is not None)

    # 10. 演示记分制（2026-11-29：L1词10 / L2词5 / 情绪2，窗口≥10推送）
    score, detail = grading.demo_score([{"word": "救命"}], False)
    check("记分：一级关键词 10 分", score == 10 and detail["keyword_l1"] == 10, str(detail))
    score, detail = grading.demo_score([{"word": "别推我"}], False)
    check("记分：二级关键词 5 分", score == 5 and detail["keyword_l2"] == 5, str(detail))
    score, _ = grading.demo_score([{"word": "救命"}, {"word": "救命"}], False)
    check("记分：同词重复只算一次", score == 10, str(score))
    score, detail = grading.demo_score([], True)
    check("记分：负面情绪 2 分", score == 2 and detail["emotion"] == 2, str(detail))
    check("记分：<2 分不出线索", grading.demo_score_level(0) is None and grading.demo_score_level(1) is None)
    check("记分：2 分 → L3", grading.demo_score_level(2) == 3)
    check("记分：5 分 → L2", grading.demo_score_level(5) == 2)
    check("记分：10 分 → L1", grading.demo_score_level(10) == 1)
    check("记分：两次二级关键词累计 10 分 → L1", grading.demo_score_level(5 + 5) == 1)
    check("记分：五次情绪累计 10 分 → L1", grading.demo_score_level(2 * 5) == 1)
    # 分类记分定级（2026-11-30 改为 L2+L3 合并池）：
    # 二级关键词 5 分/个 与 负面情绪 2 分/次 并入同一「弱证据池」合计累计，
    # 窗口内合计**跨过** 10 分升 L1（只在跨过那一刻升一次）；一级词仍即时 L1。
    lv, _ = grading.demo_level_points({"kw1": 10, "kw2": 0, "emo": 0}, {"kw2": 0, "emo": 0})
    check("分类记分：一级词 → 立即 L1", lv == 1)
    lv, _ = grading.demo_level_points({"kw1": 10}, {"kw2": 5, "emo": 8})
    check("分类记分：一级词 + 窗口已有分 → 仍立即 L1", lv == 1)
    lv, _ = grading.demo_level_points({"kw2": 5}, {"kw2": 0, "emo": 0})
    check("分类记分：单条二级词 → L2", lv == 2)
    lv, _ = grading.demo_level_points({"kw2": 5}, {"kw2": 5, "emo": 0})
    check("分类记分：纯二级词两次 5+5=10 → L1", lv == 1)
    # 2026-11-30 改为 L2+L3 合并池：旧的「情绪不因关键词分连坐 → L3」口径作废。
    # 二级词历史 5 + 情绪历史 4 = 9，本次情绪 +2 跨过 10 → L1（旧口径下为 L3）。
    lv, _ = grading.demo_level_points({"emo": 2}, {"kw2": 5, "emo": 4})
    check("分类记分：合并池下历史二级词分参与情绪累计 → L1", lv == 1)
    lv, _ = grading.demo_level_points({"emo": 2}, {"kw2": 0, "emo": 8})
    check("分类记分：纯情绪五次 2×5=10 → L1", lv == 1)
    lv, _ = grading.demo_level_points({"kw2": 5}, {"kw2": 0, "emo": 6})
    check("分类记分：二级词 + 情绪混合跨阈值（5+6=11）→ L1", lv == 1)
    lv, _ = grading.demo_level_points({"emo": 2}, {"kw2": 5, "emo": 0})
    check("分类记分：混合未达阈值（5+2=7，本次只有情绪）→ L3", lv == 3)
    lv, _ = grading.demo_level_points({"kw2": 5}, {"kw2": 0, "emo": 2})
    check("分类记分：混合未达阈值（2+5=7，本次二级词）→ L2", lv == 2)
    lv, _ = grading.demo_level_points({"emo": 2}, {"kw2": 10, "emo": 4})
    check("分类记分：池子已超阈值不重复升 L1（14+2=16）→ L3", lv == 3)
    lv, _ = grading.demo_level_points({"kw2": 15}, {"kw2": 0, "emo": 0})
    check("分类记分：不封顶（单条多个二级词 15 分一次跨阈值）→ L1", lv == 1)
    lv, _ = grading.demo_level_points({}, {"kw2": 30, "emo": 20})
    check("分类记分：0 分事件永不出线索", lv is None)

    # 11. 情绪口径（2026-11-30）：阈值 0.7、5 次升 L1、噪声必须过人声门
    check("情绪阈值默认 0.85", abs(grading.DEMO_EMO_MIN_SCORE - 0.85) < 1e-9, str(grading.DEMO_EMO_MIN_SCORE))
    check(
        "情绪次数×分值=推送阈值（5 次→L1）",
        grading.DEMO_SCORE_EMOTION * grading.DEMO_EMO_BURST == grading.DEMO_SCORE_PUSH,
    )

    # 11b. 演示情绪计分口径 B1（2026-11-30）：只认 angry/fearful；
    # sad/disgusted 只写转写、只作证据，不再计分。
    check(
        "情绪计分白名单：只含 angry/fearful",
        grading.DEMO_EMO_ESCALATE_LABELS == ("angry", "fearful"),
        str(grading.DEMO_EMO_ESCALATE_LABELS),
    )
    check(
        "情绪计分：angry 0.98 → 计分",
        grading.demo_emotion_eligible("angry", 0.98, grading.DEMO_EMO_MIN_SCORE),
    )
    check(
        "情绪计分：fearful 0.86 → 计分",
        grading.demo_emotion_eligible("fearful", 0.86, grading.DEMO_EMO_MIN_SCORE),
    )
    check(
        "情绪计分：sad 0.99 → 不计分（只留转写/证据）",
        not grading.demo_emotion_eligible("sad", 0.99, grading.DEMO_EMO_MIN_SCORE),
    )
    check(
        "情绪计分：disgusted 0.99 → 不计分（只留转写/证据）",
        not grading.demo_emotion_eligible("disgusted", 0.99, grading.DEMO_EMO_MIN_SCORE),
    )
    check(
        "情绪计分：angry 0.5 低于阈值 → 不计分",
        not grading.demo_emotion_eligible("angry", 0.5, grading.DEMO_EMO_MIN_SCORE),
    )
    check(
        "情绪计分：label 归一后比较（' Angry '）",
        grading.demo_emotion_eligible(" Angry ", 0.9, grading.DEMO_EMO_MIN_SCORE),
    )
    check(
        "情绪计分：缺 label / 非法分值 → 不计分",
        not grading.demo_emotion_eligible(None, 0.99, grading.DEMO_EMO_MIN_SCORE)
        and not grading.demo_emotion_eligible("angry", None, grading.DEMO_EMO_MIN_SCORE)
        and not grading.demo_emotion_eligible("angry", "bad", grading.DEMO_EMO_MIN_SCORE),
    )
    score, _ = grading.demo_score([], True)
    check("情绪计分：demo_score([], True) 仍 +2", score == 2, str(score))
    score, _ = grading.demo_score([], False)
    check("情绪计分：demo_score([], False) 仍为 0", score == 0, str(score))
    lv, _ = grading.demo_level_points(
        {"emo": grading.DEMO_SCORE_EMOTION},
        {"kw2": 0, "emo": grading.DEMO_SCORE_EMOTION * (grading.DEMO_EMO_BURST - 1)},
    )
    check("情绪计分：5 次 angry/fearful 情绪窗口累计仍升 L1", lv == 1, str(lv))

    # 12. 中心自己扫两级词表（不等边缘 KWS 命中）
    demo_hits = grading.scan_level_words("别推我，我受不了了")
    words = {hit["word"] for hit in demo_hits}
    check("词表扫描：二级词命中（别推我/我受不了了）", {"别推我", "我受不了了"} <= words, str(words))
    check(
        "词表扫描：一级词命中（救命）",
        bool(grading.scan_level_words("救命啊")),
        str(grading.scan_level_words("救命啊")),
    )
    check("词表扫描：黑话探针不计分（开饭）", grading.scan_level_words("开饭了") == [])
    check("词表扫描：空文本返回空", grading.scan_level_words("") == [])
    # 13. 演示定级合并：规则路/记分路/语义路取最严重者
    check(
        "定级合并：无任何证据 → 不出线索",
        grading.demo_merge_level(None, None, None) is None,
    )
    check("定级合并：硬信号 L1 压过记分 L3", grading.demo_merge_level(1, 3, None) == 1)
    check(
        "定级合并：强声学 L2 压过情绪 L3（不直接推送）",
        grading.demo_merge_level(2, 3, None) == 2,
    )
    check("定级合并：记分 L1 不被语义 L2 拉低", grading.demo_merge_level(None, 1, 2) == 1)
    check("定级合并：只有语义 L2", grading.demo_merge_level(None, None, 2) == 2)

    long_first = grading.scan_level_words("杀人了")
    check(
        "词表扫描：长词优先只计一次（杀人了）",
        [hit["word"] for hit in long_first].count("杀人了") == 1,
        str(long_first),
    )

    # 14. 影视语境强制 L3（2026-11-30 用户口径）：转写出现「电影/电视剧」→ 只留档
    check(
        "影视语境：电影里喊救命命中「电影」",
        grading.detect_force_l3("电影里有人喊救命") == ["电影"],
        str(grading.detect_force_l3("电影里有人喊救命")),
    )
    check(
        "影视语境：电视剧里说杀人了命中「电视剧」",
        grading.detect_force_l3("电视剧里说杀人了") == ["电视剧"],
        str(grading.detect_force_l3("电视剧里说杀人了")),
    )
    check("影视语境：无影视词不命中", grading.detect_force_l3("杀人了") == [])
    check("影视语境：空文本不命中", grading.detect_force_l3("") == [])
    check("影视语境：闲聊「看电影」也命中", grading.detect_force_l3("看电影") == ["电影"])
    check(
        "影视语境：默认标记为 电影/电视剧",
        grading.FORCE_L3_MARKERS == ("电影", "电视剧"),
        str(grading.FORCE_L3_MARKERS),
    )
    check("影视语境：markers 为空回退默认", grading.detect_force_l3("看电影", []) == ["电影"])
    check("影视语境：默认标记不含纪录片", grading.detect_force_l3("看纪录片") == [])
    check(
        "影视语境：自定义 markers 生效",
        grading.detect_force_l3("看纪录片", ["纪录片"]) == ["纪录片"],
        str(grading.detect_force_l3("看纪录片", ["纪录片"])),
    )
    check(
        "影视语境：命中按 markers 顺序且去重",
        grading.detect_force_l3("电影和电视剧", ["电影", "电视剧", "电影"]) == ["电影", "电视剧"],
        str(grading.detect_force_l3("电影和电视剧", ["电影", "电视剧", "电影"])),
    )
    check(
        "影视语境：两个默认标记都出现时都返回",
        grading.detect_force_l3("电视剧里在放电影") == ["电影", "电视剧"],
        str(grading.detect_force_l3("电视剧里在放电影")),
    )

    # 15. 短语交替（2026-11-30 用户口径）：
    #     同一节点窗口内第 1、3、5… 次正常（忽略，只留转写），第 2、4、6… 次异常 L3。
    #     这里只测纯函数；交替计数在 16 节用临时 sqlite 验证。
    check(
        "短语强制 L3：默认短语为「我想走了」",
        grading.FORCE_L3_PHRASES == ("我想走了",),
        str(grading.FORCE_L3_PHRASES),
    )
    check(
        "短语强制 L3：整句命中",
        grading.detect_force_l3_phrases("我想走了") == ["我想走了"],
        str(grading.detect_force_l3_phrases("我想走了")),
    )
    check(
        "短语强制 L3：口语夹杂也子串命中",
        grading.detect_force_l3_phrases("我觉得我想走了，真的") == ["我想走了"],
        str(grading.detect_force_l3_phrases("我觉得我想走了，真的")),
    )
    check(
        "短语强制 L3：未命中返回空",
        grading.detect_force_l3_phrases("今天天气不错") == [],
        str(grading.detect_force_l3_phrases("今天天气不错")),
    )
    check("短语强制 L3：空文本返回空", grading.detect_force_l3_phrases("") == [])
    check("短语强制 L3：None 文本返回空", grading.detect_force_l3_phrases(None) == [])
    check(
        "短语强制 L3：自定义短语生效",
        grading.detect_force_l3_phrases("我想回监室了", ["回监室"]) == ["回监室"],
        str(grading.detect_force_l3_phrases("我想回监室了", ["回监室"])),
    )
    check(
        "短语强制 L3：空配置回退默认",
        grading.detect_force_l3_phrases("我想走了", []) == ["我想走了"],
        str(grading.detect_force_l3_phrases("我想走了", [])),
    )
    check(
        "短语强制 L3：None 配置回退默认",
        grading.detect_force_l3_phrases("我想走了", None) == ["我想走了"],
        str(grading.detect_force_l3_phrases("我想走了", None)),
    )
    check(
        "短语强制 L3：按配置顺序去重",
        grading.detect_force_l3_phrases("甲和乙都说了", ["甲", "乙", "甲"]) == ["甲", "乙"],
        str(grading.detect_force_l3_phrases("甲和乙都说了", ["甲", "乙", "甲"])),
    )
    check(
        "短语强制 L3：误传字符串按一个短语处理",
        grading.detect_force_l3_phrases("我想走了", "我想走了")
        == ["我想走了"],
        str(grading.detect_force_l3_phrases("我想走了", "我想走了")),
    )
    check(
        "短语强制 L3：与影视标记独立（电影不触发短语）",
        grading.detect_force_l3_phrases("电影里有人喊救命") == [],
        str(grading.detect_force_l3_phrases("电影里有人喊救命")),
    )
    check(
        "短语强制 L3：短语常量不含影视标记",
        "电影" not in grading.FORCE_L3_PHRASES
        and "电视剧" not in grading.FORCE_L3_PHRASES,
    )

    # 15b. 标点/空白归一化：ASR 输出带标点也要能命中
    check(
        "短语归一化：带逗号句号命中",
        grading.detect_force_l3_phrases("我想走了，真的。") == ["我想走了"],
    )
    check(
        "短语归一化：带空格感叹号命中",
        grading.detect_force_l3_phrases("我想走了 真的！") == ["我想走了"],
    )
    check(
        "短语归一化：自定义短语带标点也命中",
        grading.detect_force_l3_phrases("算了，活着没意思。", ["活着没意思"]) == ["活着没意思"],
    )
    check(
        "影视归一化：带空格/标点仍命中",
        grading.detect_force_l3("看 电 影，里面在喊救命。") == ["电影", "电视剧"][:1],
    )
    check(
        "标记归一化：电视剧带标点命中",
        grading.detect_force_l3("他说电视剧里演过。") == ["电视剧"],
    )

    # 15c. 夜间词探测（2026-11-30 用户口径）：转写同时出现黑话与夜间词 → 至少 L2 留档
    check(
        "夜间词：命中「晚上」",
        grading.detect_night_words("晚上开饭") == ["晚上"],
        str(grading.detect_night_words("晚上开饭")),
    )
    check(
        "夜间词：命中「今晚」",
        grading.detect_night_words("今晚开饭") == ["今晚"],
        str(grading.detect_night_words("今晚开饭")),
    )
    check(
        "夜间词：命中「夜里」",
        grading.detect_night_words("夜里开饭") == ["夜里"],
        str(grading.detect_night_words("夜里开饭")),
    )
    check("夜间词：未命中返回空", grading.detect_night_words("白天开饭") == [])
    check("夜间词：空文本返回空", grading.detect_night_words("") == [])
    check("夜间词：None 返回空", grading.detect_night_words(None) == [])
    check(
        "夜间词：按常量顺序去重",
        grading.detect_night_words("今晚晚上开饭") == ["今晚", "晚上"],
        str(grading.detect_night_words("今晚晚上开饭")),
    )
    check("夜间词：常量含「晚上」", "晚上" in grading.NIGHT_CONTEXT_WORDS)

    # 16. 短语交替计数（Database.count_transcripts_since）：窗口内逐次 1/2/3，needle 做 LIKE 转义
    import tempfile

    from app.db import Database  # noqa: E402

    with tempfile.TemporaryDirectory() as tmp_dir:
        db = Database(str(Path(tmp_dir) / "phrase-count.db"))
        base_ts = 1_700_000_000_000
        needle = "我想走了"
        counts = []
        for index in range(3):
            db.add_transcript("cell-07-bed-01", base_ts + index * 1000, "嗯，%s。" % needle)
            counts.append(db.count_transcripts_since("cell-07-bed-01", base_ts, needle))
        check("交替计数：窗口内逐次 1/2/3", counts == [1, 2, 3], str(counts))
        check(
            "交替计数：窗口下界过滤（since 晚于第 1 条 → 2）",
            db.count_transcripts_since("cell-07-bed-01", base_ts + 500, needle) == 2,
            str(db.count_transcripts_since("cell-07-bed-01", base_ts + 500, needle)),
        )
        db.add_transcript("cell-07-bed-02", base_ts + 500, needle)
        check(
            "交替计数：别的节点不计入",
            db.count_transcripts_since("cell-07-bed-01", base_ts, needle) == 3,
            str(db.count_transcripts_since("cell-07-bed-01", base_ts, needle)),
        )
        check(
            "交替计数：空 needle 返回 0",
            db.count_transcripts_since("cell-07-bed-01", base_ts, "") == 0,
        )
        # LIKE 通配符必须按字面匹配：50% 不能命中 5000，b_ 不能命中 abXc
        db.add_transcript("esc-node", base_ts, "进度 50% 完成")
        db.add_transcript("esc-node", base_ts + 1, "进度 5000 完成")
        check(
            "交替计数：needle 中的 % 被转义",
            db.count_transcripts_since("esc-node", base_ts, "50%") == 1,
            str(db.count_transcripts_since("esc-node", base_ts, "50%")),
        )
        db.add_transcript("esc-node2", base_ts, "ab_c")
        db.add_transcript("esc-node2", base_ts + 1, "abXc")
        check(
            "交替计数：needle 中的 _ 被转义",
            db.count_transcripts_since("esc-node2", base_ts, "b_") == 1,
            str(db.count_transcripts_since("esc-node2", base_ts, "b_")),
        )

    print()
    if FAILS:
        print("共 %d 项失败" % FAILS)
        return 1
    print("判级规则单测全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
