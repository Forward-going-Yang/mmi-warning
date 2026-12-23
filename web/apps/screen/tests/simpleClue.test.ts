/**
 * 8502 极简线索卡 / 聚焦标题契约测试（合同 §1 / §3）。
 * 运行：node --test web/apps/screen/tests/simpleClue.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";

import type { ClueItem } from "../src/lib/clues.ts";
import { levelOf } from "../src/lib/explain.ts";
import { focusBannerText, focusLabelOf } from "../src/lib/focus.ts";
import {
  simpleClueAction,
  simpleClueQuote,
  simpleClueRisk,
  simpleClueView,
} from "../src/lib/simpleClue.ts";

function clue(overrides: Partial<ClueItem> = {}): ClueItem {
  return {
    clue_id: "C-000725",
    ts: new Date(2026, 11, 20, 19, 45, 30).getTime(),
    level: 2,
    risk_dir: "suicide",
    risk_label: "自杀风险",
    room: "07监室",
    inmate_id: "P-001",
    inmate_name: "张三",
    chair_summary: "他说不想活了",
    grade_status: "pending",
    demo: false,
    audio_available: true,
    context_refs: [
      { role: "prev", ts: 1, text: "前一句" },
      { role: "current", ts: 2, text: "你等着我今天就杀了你" },
      { role: "next", ts: 3, text: "后一句" },
    ],
    session_id: null,
    evidence: [{ factor: "x", label: "证据因子", weight: 1, detail: "d" }],
    merged_messages: [],
    ...overrides,
  };
}

test("极简卡只输出约定字段：等级/时间/监室·犯人/一句原文/风险方向一个词/复核", () => {
  const view = simpleClueView(clue(), null);
  assert.equal(view.badge, "L2");
  assert.equal(view.tone, "l2");
  assert.equal(view.time, "19:45:30");
  assert.equal(view.who, "07监室 · 张三");
  assert.equal(view.quote, "你等着我今天就杀了你");
  assert.equal(view.riskLabel, "自杀风险");
  assert.equal(view.riskColor, "#ff5d5d");
  assert.equal(view.riskKnown, true);
  assert.deepEqual(view.action, { kind: "review", label: "复核", canReview: true });
  // 合同明确删除的字段不得进入视图（无 AI 主判/置信/耗时/模型/合并/场景/证据强度）。
  assert.deepEqual(Object.keys(view).sort(), [
    "action",
    "badge",
    "clueId",
    "level",
    "quote",
    "riskColor",
    "riskKnown",
    "riskLabel",
    "riskTitle",
    "time",
    "tone",
    "who",
  ]);
  const serialized = JSON.stringify(view);
  for (const forbidden of ["AI", "置信", "耗时", "模型", "合并", "证据", "场景", "时间线"]) {
    assert.equal(serialized.includes(forbidden), false, "极简卡不得包含：" + forbidden);
  }
});

test("L1/L2 待复核显示复核按钮；L3 只显示留档；已复核/已关闭只显示状态词", () => {
  assert.equal(simpleClueAction({ grade_status: "pending" }, 1).label, "复核");
  assert.equal(simpleClueAction({ grade_status: "pending" }, 1).canReview, true);
  assert.equal(simpleClueAction({ grade_status: "pending" }, 2).canReview, true);
  const l3 = simpleClueAction({ grade_status: "pending" }, 3);
  assert.deepEqual(l3, { kind: "status", label: "留档", canReview: false });
  assert.deepEqual(simpleClueAction({ grade_status: "reviewed" }, 2), {
    kind: "status",
    label: "已复核",
    canReview: false,
  });
  assert.deepEqual(simpleClueAction({ grade_status: "closed" }, 1), {
    kind: "status",
    label: "已关闭",
    canReview: false,
  });
  // 无等级旧线索：pending 也不能出复核按钮。
  assert.deepEqual(simpleClueAction({ grade_status: "pending" }, null), {
    kind: "status",
    label: "留档",
    canReview: false,
  });
});

test("L3 待复核卡：badge L3 / tone l3 / 留档（无复核）", () => {
  const view = simpleClueView(clue({ level: 3, risk_dir: "none", risk_label: "无风险指向" }), null);
  assert.equal(view.badge, "L3");
  assert.equal(view.tone, "l3");
  assert.equal(view.action.canReview, false);
  assert.equal(view.action.label, "留档");
});

test("L3 任何状态都只显示“留档”（合同：L3 只留档，不出复核按钮）", () => {
  for (const grade_status of ["pending", "reviewed", "closed"] as const) {
    assert.deepEqual(simpleClueAction({ grade_status }, 3), {
      kind: "status",
      label: "留档",
      canReview: false,
    });
  }
});

test("风险词含分隔符时只取一个词（兼容后端多方向 label）", () => {
  const risk = simpleClueRisk(
    { risk_dir: "suicide", risk_label: "自杀/自伤", risk_dirs: ["suicide"], risk_labels: ["自杀/自伤"] },
    null,
  );
  assert.equal(risk.riskLabel, "自杀");
  assert.equal(risk.riskLabel.includes("/"), false);
});

test("原文/摘要优先级：context current -> raw_text -> context 首句 -> chair_summary -> —", () => {
  const base = clue();
  assert.equal(simpleClueQuote(base, null), "你等着我今天就杀了你");
  // 无 current 时用 explain.raw_text。
  const noCurrent = clue({ context_refs: [{ role: "prev", ts: 1, text: "前一句" }] });
  assert.equal(simpleClueQuote(noCurrent, { raw_text: "后端原文" } as never), "后端原文");
  // 无 current / raw_text 时用 context_refs 首句。
  assert.equal(simpleClueQuote(noCurrent, null), "前一句");
  // 无 context_refs 时退回 chair_summary。
  assert.equal(simpleClueQuote(clue({ context_refs: [] }), null), "他说不想活了");
  // 全空返回 —。
  assert.equal(
    simpleClueQuote(clue({ context_refs: [], chair_summary: null }), { raw_text: "  " } as never),
    "—",
  );
  // 空白 current 被跳过。
  assert.equal(
    simpleClueQuote(clue({ context_refs: [{ role: "current", ts: null, text: "   " }, { role: "prev", ts: null, text: "有效句" }] }), null),
    "有效句",
  );
});

test("风险方向只显示一个词：多风险取主方向；缺失按危险降级且不伪造", () => {
  const multi = clue({
    risk_dir: "escape",
    risk_label: "越狱风险",
    risk_dirs: ["escape", "suicide"],
    risk_labels: ["越狱风险", "自杀风险"],
  });
  const view = simpleClueView(multi, null);
  assert.equal(view.riskLabel, "越狱风险");
  assert.equal(view.riskLabel.includes("/"), false);
  assert.match(view.riskTitle, /主判/);
  assert.match(view.riskTitle, /次方向/);

  const missing = simpleClueRisk({ risk_dir: null, risk_label: null, risk_dirs: undefined, risk_labels: undefined }, null);
  assert.equal(missing.riskLabel, "危险");
  assert.equal(missing.riskKnown, false);
  assert.match(missing.riskTitle, /按危险降级/);
});

test("等级优先取 explain.grade（唯一事实源）；无等级降级为 — / l3", () => {
  const fromExplain = simpleClueView(
    clue({ level: 3, context_refs: [] }),
    { grade: "L1", raw_text: "主判原文" } as never,
  );
  assert.equal(fromExplain.badge, "L1");
  assert.equal(fromExplain.tone, "l1");
  assert.equal(fromExplain.quote, "主判原文");
  assert.equal(fromExplain.action.canReview, true);

  const noLevel = simpleClueView(clue({ level: null }), null);
  assert.equal(noLevel.badge, "—");
  assert.equal(noLevel.tone, "l3");
  assert.equal(noLevel.action.canReview, false);
  assert.equal(noLevel.action.label, "留档");
});

test("复核误报线索（level=3/关闭，explain.grade 仍为原判级）：显示 L3 留档，不按旧 explain 等级漏出 L3 筛选", () => {
  // 真机 C-000821 形态：误报后 core.clues.level=3、grade_status=关闭，explain.grade 仍为 L1。
  const misreported = clue({ level: 3, grade_status: "closed", risk_dir: "assault", risk_label: "伤人风险" });
  const staleExplain = { grade: "L1", raw_text: "主判原文" } as never;
  assert.equal(levelOf(misreported, staleExplain), 3, "关闭且 level=3 的线索以线索自身等级为准");
  const view = simpleClueView(misreported, staleExplain);
  assert.equal(view.badge, "L3");
  assert.equal(view.tone, "l3");
  assert.deepEqual(view.action, { kind: "status", label: "留档", canReview: false });
  // 聚焦标题同步为 L3。
  assert.equal(focusLabelOf(misreported, staleExplain, "C-000821"), "L3 · 07监室 · 张三");
  // 非关闭（待复核）线索仍保持 explain.grade 优先（原合同语义不变）。
  assert.equal(levelOf(clue({ level: 3, grade_status: "pending" }), staleExplain), 1);
  // 旧关闭但 level 非 3 的线索仍按 explain.grade/自身等级展示，不强行改 L3。
  assert.equal(levelOf(clue({ level: 1, grade_status: "closed" }), { grade: "L2" } as never), 2);
  assert.equal(focusLabelOf(clue({ level: 1, grade_status: "closed" }), null, "C-1"), "L1 · 07监室 · 张三");
});

test("监室/犯人缺失时降级：只有犯人/未知犯人", () => {
  assert.equal(simpleClueView(clue({ room: null }), null).who, "张三");
  assert.equal(simpleClueView(clue({ room: null, inmate_name: null }), null).who, "未知犯人");
});

test("聚焦标题：正在查看：等级 · 监室 · 犯人；缺字段/缺线索安全降级", () => {
  assert.equal(focusLabelOf(clue(), null, "C-000725"), "L2 · 07监室 · 张三");
  assert.equal(focusLabelOf(clue({ room: null }), null, "C-000725"), "L2 · 张三");
  assert.equal(focusLabelOf(clue({ level: 1 }), { grade: "L3" } as never, "C-000725"), "L3 · 07监室 · 张三");
  assert.equal(focusLabelOf(null, null, "C-000725"), "C-000725");
  assert.equal(focusLabelOf(clue({ room: null, inmate_name: null, level: null }), null, "C-000725"), "C-000725");
  assert.equal(focusBannerText("L2 · 07监室 · 张三"), "正在查看：L2 · 07监室 · 张三");
});
