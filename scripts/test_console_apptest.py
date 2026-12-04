"""看板无头测试：用 Streamlit AppTest 跑「实时」与「历史」两个看板，断言标签页与异常。

用法（在中心机仓库根目录）：
    WSCF_CONSOLE_NO_AUTOREFRESH=1 python scripts/test_console_apptest.py

退出码：0 全部通过；1 有断言失败。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

# 仓库根目录：看板脚本与 config 都相对于它解析
ROOT = Path(__file__).resolve().parent.parent
os.chdir(ROOT)
os.environ.setdefault("WSCF_CONSOLE_NO_AUTOREFRESH", "1")
os.environ.setdefault("WSCF_CONSOLE_NO_AUTH", "1")
os.environ.setdefault("WSCF_SERVICE_TOKEN", "wscf-service-local")

from streamlit.testing.v1 import AppTest  # noqa: E402

# root 视角：6/7 个标签页；officer 视角只保留线索与健康
EXPECT_LIVE = ["实时线索", "能力与置信度", "黑话词库", "作息设置", "健康状态", "账号管理"]
EXPECT_HISTORY = ["历史线索", "能力与置信度", "黑话词库", "台账", "作息设置", "健康状态", "账号管理"]
EXPECT_LIVE_OFFICER = ["实时线索", "能力与置信度", "健康状态"]
EXPECT_HISTORY_OFFICER = ["历史线索", "能力与置信度", "健康状态"]


def check(label: str, ok: bool, detail: str = "") -> bool:
    """打印一条断言结果并返回是否通过。"""
    print("[%s] %s%s" % ("PASS" if ok else "FAIL", label, ("：" + detail) if detail and not ok else ""))
    return ok


def main() -> int:
    """入口。"""
    failures = 0

    at = AppTest.from_file(str(ROOT / "app" / "console.py"), default_timeout=90)
    at.run()
    failures += 0 if check("实时看板无运行时异常", len(at.exception) == 0, str(at.exception[:1])) else 1
    for exc in at.exception:
        print("  EXC:", str(getattr(exc, "value", exc))[:300])

    tabs = [t.label for t in at.tabs]
    failures += 0 if check("实时看板标签页", tabs == EXPECT_LIVE, "实际 %s" % tabs) else 1

    notice = [m.value for m in at.markdown if "辅助判断" in (m.value or "")]
    failures += 0 if check("顶部辅助判断声明", bool(notice)) else 1

    # 能力页应包含当前引擎名，避免文档/代码漂移
    caps_text = " ".join((m.value or "") for m in at.markdown)
    # 注意：不能对 DataFrame 直接 str()，pandas 会把长单元格截断成 "..."；
    # 要逐单元格取原始值。
    cells = []
    for element in at.dataframe:
        value = getattr(element, "value", None)
        if value is None:
            continue
        try:
            cells.extend(str(item) for item in value.values.ravel())
        except AttributeError:
            cells.append(str(value))
    joined = caps_text + " ".join(cells)
    failures += 0 if check("能力页提到 PANNs（声学事件当前引擎）", "PANNs" in joined) else 1
    failures += 0 if check("能力页提到分级推送", "推送" in joined) else 1

    # 历史看板
    if at.radio:
        at.radio[0].set_value("历史看板（数据库留存）").run()
        failures += 0 if check("历史看板无运行时异常", len(at.exception) == 0, str(at.exception[:1])) else 1
        tabs_h = [t.label for t in at.tabs]
        failures += 0 if check("历史看板标签页", tabs_h == EXPECT_HISTORY, "实际 %s" % tabs_h) else 1
    else:
        failures += 1
        print("[FAIL] 找不到看板切换单选控件")

    # officer 视角：不应出现台账/作息/账号
    os.environ["WSCF_CONSOLE_ROLE"] = "officer"
    at_officer = AppTest.from_file(str(ROOT / "app" / "console.py"), default_timeout=90)
    at_officer.run()
    tabs_o = [t.label for t in at_officer.tabs]
    failures += 0 if check("officer 实时看板标签页", tabs_o == EXPECT_LIVE_OFFICER, "实际 %s" % tabs_o) else 1
    if at_officer.radio:
        at_officer.radio[0].set_value("历史看板（数据库留存）").run()
        tabs_oh = [t.label for t in at_officer.tabs]
        failures += 0 if check("officer 历史看板标签页", tabs_oh == EXPECT_HISTORY_OFFICER, "实际 %s" % tabs_oh) else 1
    del os.environ["WSCF_CONSOLE_ROLE"]

    print()
    if failures:
        print("共 %d 项失败" % failures)
        return 1
    print("看板测试全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
