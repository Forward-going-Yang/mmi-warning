"""生成边缘 KWS 词表：中文短语 -> 拼音 token 序列，并校验 token 是否在模型词表内。

背景：sherpa-onnx KWS 模型的 tokens.txt 只有 227 个 token（声母 + 带调韵母），
每个关键词的每个音节都必须拆成「声母 + 韵母」且两段都在 token 表里，否则静默失效。

用法：
    python3 scripts/gen_keywords.py --tokens /path/to/tokens.txt --out keywords.zh.txt
    python3 scripts/gen_keywords.py --tokens ... --extra 张三 --extra 李四   # 追加自定义短语

依赖：pypinyin（pip install pypinyin）
"""
from __future__ import annotations

import argparse
import sys
from typing import Dict, List, Tuple

def _pinyin_module():
    """惰性导入 pypinyin：只生成等级文件/只读分类时不需要它。"""
    try:
        from pypinyin import Style, pinyin
    except ImportError:  # pragma: no cover
        print("缺少 pypinyin：pip install pypinyin", file=sys.stderr)
        raise SystemExit(2)
    return Style, pinyin

INITIALS = [
    "zh", "ch", "sh", "b", "p", "m", "f", "d", "t", "n", "l", "g", "k", "h",
    "j", "q", "x", "r", "z", "c", "s", "y", "w", "",
]

# 分类候选词表：按场景组织，方便按需裁剪
CATEGORIES: Dict[str, List[str]] = {
    "呼救": [
        "救命", "救命啊", "救救我", "快救我", "来人", "来人啊", "快来人", "有人吗",
        "有没有人", "帮帮我", "快帮我", "求求你", "求你了", "快报警", "报警", "叫人",
        "快叫人", "叫医生", "快过来", "我不行了", "撑不住了", "快救我出去", "救火",
        "快来救人", "快点来人", "快救命", "快来帮忙", "快打电话", "打一一零", "打一二零",
        "谁救我", "快喊人", "救我啊", "帮我叫人", "快过来帮忙", "有人吗有人吗", "快报警啊", "叫人救命",
    ],
    "暴力": [
        "别打了", "别打我", "别打他", "别踢了", "打死人了", "打死我了", "打死他", "杀人了",
        "要杀我", "放开我", "放开他", "松手", "住手", "别动", "别过来", "不要过来",
        "你别过来", "滚开", "打起来了", "有人打架", "出人命了", "见血了", "流血了",
        "弄死你", "打死你", "揍死你", "别揍我", "别推我", "你敢", "你敢动", "我错了",
        "饶了我", "别杀我", "别碰我", "别抢我", "把刀放下", "放下刀", "他拿刀", "有刀",
        "别踢我", "别掐我", "掐我脖子", "踹我", "他打我", "他们打我", "打我头", "拿棍子",
        "有棍子", "有铁器", "别用刀", "快拦住", "别让他打", "他动手了", "把我按倒", "掐脖子", "勒我脖子",
    ],
    "自伤": [
        "我不想活了", "想死", "我想死", "去死", "让我死", "自杀", "我要自杀", "跳楼",
        "跳下去", "割腕", "上吊", "一了百了", "活着没意思", "活着太累", "死了算了",
        "结束生命", "遗书", "遗言", "永别", "解脱", "寻死", "不想活", "不如死了",
        "别拦我", "让我死吧", "我去死", "我去跳楼", "我想跳楼", "我要死了", "活着没意义",
        "不如去死", "我想结束", "别再管我", "我走了算了", "遗书写好了", "我上吊了",
        "我割腕了", "我吞药了", "吃药了", "我喝药了",
        # 2026-11-28 由公开自杀文本语料（1099 条真人样本）补入的高频缺口词
        "烧炭", "跳河", "活不下去", "离开这个世界", "好想死", "很想死",
    ],
    "恐惧": [
        "我害怕", "好怕", "别伤害我", "我不敢了", "放过我", "我错了", "我很怕",
        "别打我脸", "别打我头", "我不敢说", "别逼我", "我受不了了", "崩溃了", "别吓我",
        "我怕", "别过来别过来", "我怕他", "他威胁我", "他掐我", "别勒死我", "我快不行了",
        "喘不上气", "我害怕他", "我不敢睡", "我怕被杀",
    ],
    "火灾事故": [
        "着火了", "起火了", "冒烟了", "爆炸了", "有人倒下", "有人晕倒", "有人抽了",
        "犯病了", "吐血了", "快救人", "叫救护车", "触电了", "漏电了", "煤气漏了",
        "烧起来了", "快跑", "着火了快跑", "烟很大", "火很大", "快灭火", "着火啦",
        "有焦味", "短路了", "有人触电", "烧着了", "快去灭火",
    ],
    "监所异常": [
        "越狱", "逃跑", "有人逃跑", "有人打架", "藏东西", "藏刀", "拿刀", "见血",
        "出血了", "装病", "有人受伤", "报告管教", "报告队长", "管教救我", "出事了",
        "出大事了", "快来人啊", "他要杀我", "有人要杀我", "他们打我", "我不活了", "打架了",
        "有人打人", "快拦着", "别让他跑", "举报", "有人藏刀", "有人在传东西", "有人撬门",
        "撬锁", "砸门", "撞门", "有人上吊", "有人自杀", "发现遗书", "有人逃", "越狱了",
        "翻墙", "我要报告政府", "我要见管教", "报告警官", "我要举报", "有人吸毒",
        "有违禁品", "他在藏东西",
    ],
}


# ---------- 等级（两级制，2026-11-29 改；与 docs/grading-model.md 一致） ----------
# L1 = 正在出事 / 明确致命（记 10 分）：呼救、正在发生的暴力、自伤自杀、火灾事故
# L2 = 有威胁或求救信号，需复核（记 5 分）：扬言、恐惧求助、越狱/藏刀/撬锁、
#      原三级弱线索（申报/转述/轻恐惧）并入二级
# 黑话探针 = 0 分：只负责让边缘放行到中心，语义/黑话判断在中心
LEVEL_DEFAULTS: Dict[str, int] = {
    "呼救": 1,
    "暴力": 2,      # 默认按「扬言」；正在发生的暴力由下面的覆盖清单提为 L1
    "自伤": 1,
    "恐惧": 2,
    "火灾事故": 1,
    "监所异常": 2,
    "黑话探针": 0,  # 不计分
    "自定义": 2,
}

# 黑话探针：把中心黑话库的词放进边缘 KWS，只负责「听见后放行到中心」，
# 语义判断由中心做（正常语境跳过、异常才推送）。等级记 3（弱线索）。
# 显式给出 token，避免依赖 pypinyin；新增时须先用 tokens.txt 校验，否则静默失效。
SLANG_PROBE: Dict[str, List[str]] = {
    "开饭": ["k", "āi", "f", "àn"],
    "老地方": ["l", "ǎo", "d", "ì", "f", "āng"],
    "上山": ["sh", "àng", "sh", "ān"],
    "借书": ["j", "iè", "sh", "ū"],
    "传纸条": ["ch", "uán", "zh", "ǐ", "t", "iáo"],
    "老规矩": ["l", "ǎo", "g", "uī", "j", "ǔ"],
    "号子": ["h", "ào", "z", "i"],
    "放风": ["f", "àng", "f", "ēng"],
    "走货": ["z", "ǒu", "h", "uò"],
    "换防": ["h", "uàn", "f", "áng"],
    "死角": ["s", "ǐ", "j", "iǎo"],
    "见红": ["j", "iàn", "h", "óng"],
    "做掉": ["z", "uò", "d", "iào"],
    "上路": ["sh", "àng", "l", "ù"],
    "解脱": ["j", "iě", "t", "uō"],
    "见阎王": ["j", "iàn", "y", "án", "w", "áng"],
}

# 正在发生的暴力（L1）：出现这些词说明已经在打，不只是扬言
LEVEL1_VIOLENCE = {
    "别打了", "别打我", "别打他", "别踢了", "打死人了", "打死我了", "打死他",
    "杀人了", "要杀我", "放开我", "放开他", "松手", "住手", "别动", "别过来",
    "不要过来", "你别过来", "滚开", "打起来了", "有人打架", "出人命了", "见血了",
    "流血了", "别杀我", "别碰我", "别抢我", "把刀放下", "放下刀", "他拿刀", "有刀",
    "别踢我", "别掐我", "掐我脖子", "踹我", "他打我", "他们打我", "打我头",
    "拿棍子", "有棍子", "有铁器", "别用刀", "快拦住", "别让他打", "他动手了",
    "把我按倒", "掐脖子", "勒我脖子",
}

# 恐惧类里实际是「正在被打」的，提为 L1
LEVEL1_FEAR = {"别打我脸", "别打我头", "他掐我", "别勒死我"}
# 恐惧类里语气较轻的，降为 L3
LEVEL3_FEAR = {"好怕", "我错了", "别逼我"}

# 监所异常：已发生伤害/越狱/自杀的提为 L1；申报/转述类降为 L3
LEVEL1_ANOMALY = {
    "见血", "出血了", "有人受伤", "他要杀我", "有人要杀我", "他们打我", "我不活了",
    "打架了", "有人打人", "有人藏刀", "有人上吊", "有人自杀", "发现遗书", "越狱了",
    "有人逃", "出大事了", "管教救我",
}
LEVEL3_ANOMALY = {
    "装病", "报告管教", "报告队长", "举报", "我要报告政府", "我要见管教",
    "报告警官", "我要举报", "有人在传东西", "他在藏东西", "藏东西",
}


def level_of(category: str, phrase: str) -> int:
    """返回短语等级：1=正在出事/致命（10 分），2=需复核（5 分），0=不计分。"""
    base = int(LEVEL_DEFAULTS.get(category, 2))
    if category == "暴力":
        return 1 if phrase in LEVEL1_VIOLENCE else 2
    if category == "恐惧":
        if phrase in LEVEL1_FEAR:
            return 1
        if phrase in LEVEL3_FEAR:
            return 2  # 两级制：原三级弱线索并入二级
        return 2
    if category == "监所异常":
        if phrase in LEVEL1_ANOMALY:
            return 1
        if phrase in LEVEL3_ANOMALY:
            return 2  # 两级制：申报/转述类并入二级
        return 2
    return base


KEYWORD_HEADER = [
    "# 监所音频关键词词表（%d 条）—— 供边缘 KWS 使用，注释行与空行会被加载器过滤",
    "#",
    "# 等级口径（两级制，见 docs/grading-model.md）：",
    "#   L1 正在出事 / 明确致命（记 10 分）：呼救、正在发生的暴力、自伤自杀、火灾事故",
    "#   L2 有威胁或求救信号，需复核（记 5 分）：扬言、恐惧求助、越狱/藏刀/撬锁、原弱线索",
    "#   黑话探针（开饭/老地方等）只放行不计分，语义由中心判断",
    "#",
    "# 等级明细见 config/keywords.levels.tsv（短语<TAB>等级<TAB>场景），本文件只放 KWS 格式：",
    "#   拼音 token @中文短语",
    "# 修改词表请用 scripts/gen_keywords.py 重新生成，不要手工增删行。",
    "#",
]


def load_tokens(path: str) -> set:
    """读取模型 tokens.txt 的 token 集合。"""
    tokens = set()
    with open(path, "r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if line:
                tokens.add(line.split()[0])
    if not tokens:
        raise SystemExit("tokens.txt 为空: %s" % path)
    return tokens


def split_syllable(syllable: str, tokens: set) -> List[str] | None:
    """把一个带调音节拆成 [声母, 韵母]；两段都必须在 tokens 里。"""
    for initial in sorted(INITIALS, key=len, reverse=True):
        if not syllable.startswith(initial):
            continue
        final = syllable[len(initial):]
        if not final:
            continue
        if initial and initial not in tokens:
            continue
        if final in tokens:
            return [initial, final] if initial else [final]
    return None


def phrase_to_tokens(phrase: str, tokens: set) -> Tuple[List[str] | None, str]:
    """中文短语 -> 拼音 token 列表；失败返回 (None, 原因)。"""
    Style, pinyin = _pinyin_module()
    syllables = [item[0] for item in pinyin(phrase, style=Style.TONE, heteronym=False, errors="ignore")]
    if not syllables:
        return None, "无拼音"
    result: List[str] = []
    for syllable in syllables:
        parts = split_syllable(syllable, tokens)
        if parts is None:
            return None, "音节 %r 不在 token 表内" % syllable
        result.extend(parts)
    return result, ""


def main() -> int:
    """入口。"""
    parser = argparse.ArgumentParser(description="生成 KWS 词表并校验 token")
    parser.add_argument("--tokens", required=True, help="模型的 tokens.txt 路径")
    parser.add_argument("--out", default="keywords.zh.txt", help="输出文件")
    parser.add_argument("--extra", action="append", default=[], help="追加自定义短语（可多次）")
    parser.add_argument("--category", action="append", default=[], help="只输出指定分类（可多次）")
    parser.add_argument("--levels-out", default="keywords.levels.tsv", help="等级明细输出文件")
    args = parser.parse_args()

    tokens = load_tokens(args.tokens)
    print("模型 token 数: %d" % len(tokens))

    candidates: List[Tuple[str, str]] = []
    for category, phrases in CATEGORIES.items():
        if args.category and category not in args.category:
            continue
        for phrase in phrases:
            candidates.append((category, phrase))
    for phrase in args.extra:
        candidates.append(("自定义", phrase))

    seen = set()
    valid: List[Tuple[str, str, str]] = []
    failed: List[Tuple[str, str, str]] = []
    for category, phrase in candidates:
        if phrase in seen:
            continue
        seen.add(phrase)
        token_list, reason = phrase_to_tokens(phrase, tokens)
        if token_list:
            valid.append((category, phrase, " ".join(token_list)))
        else:
            failed.append((category, phrase, reason))

    with open(args.out, "w", encoding="utf-8") as handle:
        for line in KEYWORD_HEADER:
            handle.write((line % len(valid) if "%d" in line else line) + "\n")
        for _category, phrase, token_text in valid:
            handle.write("%s @%s\n" % (token_text, phrase))

    # 等级明细单独一份：中心展示与文档引用用，KWS 本身不需要
    with open(args.levels_out, "w", encoding="utf-8") as handle:
        handle.write("# 关键词等级（两级制）：短语<TAB>等级<TAB>场景\n")
        handle.write("# L1=正在出事/明确致命（10分）  L2=有威胁或求救（5分）  黑话探针不计分（不写入本表）\n")
        handle.write("# 由 scripts/gen_keywords.py 生成，请勿手工编辑\n")
        handle.write("\t".join(["phrase", "level", "category"]) + "\n")
        for category, phrase, _token_text in valid:
            level = level_of(category, phrase)
            if level <= 0:
                continue  # 黑话探针不计分
            handle.write("%s\t%d\t%s\n" % (phrase, level, category))

    print("候选 %d 条 -> 有效 %d 条，失败 %d 条" % (len(candidates), len(valid), len(failed)))
    for category, phrase, reason in failed:
        print("  [失败] %-6s %-12s %s" % (category, phrase, reason))
    counts: Dict[str, int] = {}
    for category, _p, _t in valid:
        counts[category] = counts.get(category, 0) + 1
    print("分类统计:", ", ".join("%s=%d" % item for item in counts.items()))
    print("已写入: %s" % args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
