"""补丁自检：不加载 bge-m3/FAISS，验证两个关键点。

用法（在仓库根目录执行，路径相对仓库根）：
    python scripts/verify_slang_patch.py

检查 1：_entry_text() 把 note（使用时间与场景）纳入编码文本。
检查 2：_load_persisted() 遇到旧 schema 版本时保留已存词条，不回退到内置词库。
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path

VECTOR = Path("app/adapters/vector.py")


def fail(msg: str) -> None:
    print("FAIL:", msg)
    sys.exit(1)


def source_of(tree: ast.Module, cls: str, func: str) -> str:
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == cls:
            for child in node.body:
                if isinstance(child, ast.FunctionDef) and child.name == func:
                    return ast.get_source_segment(VECTOR.read_text(encoding="utf-8"), child) or ""
    return ""


def main() -> None:
    if not VECTOR.is_file():
        fail("找不到 %s，请在仓库根目录运行" % VECTOR)
    text = VECTOR.read_text(encoding="utf-8")
    tree = ast.parse(text)

    # 检查常量存在
    if "INDEX_SCHEMA_VERSION = 2" not in text:
        fail("缺少 INDEX_SCHEMA_VERSION = 2（旧索引不会升级）")

    # 检查 1：把 _entry_text 抠出来单独执行（它是纯静态函数，无外部依赖）
    ns: dict = {"Dict": dict, "Any": object}
    code = source_of(tree, "SlangIndex", "_entry_text")
    if not code:
        fail("找不到 SlangIndex._entry_text")
    # code 是带 @staticmethod 装饰器的方法源码，缩进属于类体；
    # 去掉装饰器行并还原到顶层缩进后执行。
    lines = [line[4:] if line.startswith("    ") else line for line in code.splitlines()]
    lines = [line for line in lines if not line.strip().startswith("@staticmethod")]
    exec("\n".join(lines), ns)
    entry = {
        "term": "开饭",
        "meaning": "集合动手暗语",
        "aliases": ["开饭了"],
        "examples": ["今晚开饭"],
        "note": "夜间熄灯后；放风时用于约架",
    }
    out = ns["_entry_text"](entry)
    if "夜间熄灯后" not in out or "放风时" not in out:
        fail("note 未进入编码文本，实际为：%s" % out)
    print("OK 1/3 note（使用时间与场景）已纳入编码文本")

    # 检查 2：版本过期分支里，self._entries 被赋值（重建时不会丢词条）
    loader = source_of(tree, "SlangIndex", "_load_persisted")
    if "schema_version" not in loader:
        fail("_load_persisted 未检查 schema_version")
    if "self._entries = normalized" not in loader:
        fail("版本过期分支没有先把已存词条写入 self._entries（会丢词条）")
    print("OK 2/3 旧索引升级时保留已存词条，不回退内置词库")

    # 检查 3：build 写入 meta 时带 schema_version
    build = source_of(tree, "SlangIndex", "build")
    if '"schema_version": INDEX_SCHEMA_VERSION' not in build:
        fail("build() 未把 schema_version 写入 meta（每次重启都会重建）")
    print("OK 3/3 重建后写入新 schema_version，避免反复重建")

    print("\n补丁自检全部通过。")


if __name__ == "__main__":
    main()
