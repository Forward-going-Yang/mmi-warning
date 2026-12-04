"""关键词等级表校验（两级制，2026-11-29）：词表与等级表一致的 L1/L2。

用法（仓库根目录）：
    python scripts/test_keyword_levels.py
"""
from __future__ import annotations

import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
KEYWORDS = ROOT / "config" / "keywords.zh.txt"
LEVELS = ROOT / "config" / "keywords.levels.tsv"

FAILS = 0


def check(label: str, ok: bool, detail: str = "") -> None:
    """记录断言。"""
    global FAILS
    print("[%s] %s%s" % ("PASS" if ok else "FAIL", label, ("：" + detail) if detail and not ok else ""))
    if not ok:
        FAILS += 1


def parse_keywords(path: Path) -> list:
    """读词表正文（跳过注释与空行）。"""
    items = []
    for line in path.read_text(encoding="utf-8").splitlines():
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        if "@" not in text:
            continue
        items.append(text.rsplit("@", 1)[1].strip())
    return items


def parse_levels(path: Path) -> dict:
    """读等级表。"""
    table = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        parts = line.rstrip().split("\t")
        if len(parts) < 2 or parts[0] == "phrase":
            continue
        table[parts[0]] = int(parts[1])
    return table


def main() -> int:
    """入口。"""
    check("词表文件存在", KEYWORDS.is_file(), str(KEYWORDS))
    check("等级文件存在", LEVELS.is_file(), str(LEVELS))
    if FAILS:
        return 1

    keywords = parse_keywords(KEYWORDS)
    levels = parse_levels(LEVELS)
    check("词表条数不少于 200", len(keywords) >= 200, "实际 %d" % len(keywords))

    missing = [w for w in keywords if w not in levels]
    extra = [w for w in levels if w not in set(keywords)]
    # 黑话探针不计分，允许不在等级表（约定 <=15 条，由 gen_keywords 维护）
    check("未分级词只允许黑话探针", len(missing) <= 15, "缺 %d 条：%s" % (len(missing), missing[:5]))
    check("等级表无多余项", not extra, "多 %s" % extra[:5])

    bad = [w for w, lv in levels.items() if lv not in (1, 2)]
    check("等级取值只有 1/2（两级制）", not bad, "异常 %s" % bad[:5])

    counts = Counter(levels.values())
    print("   等级分布：L1=%d  L2=%d  未计分（黑话）=%d" % (counts.get(1, 0), counts.get(2, 0), len(missing)))
    check("两级都有内容", all(counts.get(k, 0) > 0 for k in (1, 2)), str(dict(counts)))

    if FAILS:
        print("共 %d 项失败" % FAILS)
        return 1
    print("关键词等级校验通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
