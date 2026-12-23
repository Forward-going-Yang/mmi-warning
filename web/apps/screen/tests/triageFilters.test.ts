/**
 * 8502 三堂研判筛选契约测试（合同 §1 / §3）。
 * - 默认 onlyNew=false、riskDir=null；
 * - 等级单选（全部/L1/L2/L3）：点 L2 只保留 L2，再点 L1 替换为 L1，点全部清空；
 * - 两行筛选对应的状态值/分段行为不变。
 * 运行：node --test web/apps/screen/tests/triageFilters.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";

import {
  buildTriageSections,
  createDefaultClueFilters,
  matchesClueFilters,
  selectLevelFilter,
  withClueFilters,
  type ClueFilters,
  type ClueItem,
} from "../src/lib/clues.ts";
import { levelOf } from "../src/lib/explain.ts";

function clue(id: string, ts: number, level: ClueItem["level"], grade_status: ClueItem["grade_status"] = "pending"): ClueItem {
  return {
    clue_id: id,
    ts,
    level,
    risk_dir: "suicide",
    risk_label: "自杀风险",
    room: "07监室",
    inmate_id: "P-001",
    inmate_name: "张三",
    chair_summary: "摘要",
    grade_status,
    demo: false,
    audio_available: false,
    context_refs: [],
    session_id: null,
    evidence: [],
    merged_messages: [],
  };
}

test("默认筛选：onlyNew=false、riskDir=null（不再默认仅新线索/风险方向）", () => {
  const filters = createDefaultClueFilters();
  assert.equal(filters.onlyNew, false);
  assert.equal(filters.riskDir, null);
  assert.deepEqual(filters.levels, []);
  assert.equal(filters.status, "all");
  assert.equal(filters.areaId, null);
  assert.equal(filters.cellId, null);
  assert.equal(filters.inmateId, null);
});

test("等级筛选单选：L1/L2/L3 互斥，全部清空；其余筛选原样保留", () => {
  const base: ClueFilters = {
    ...createDefaultClueFilters(),
    status: "pending",
    areaId: "A-01",
    cellId: "C-07",
    inmateId: "P-001",
    onlyNew: false,
    riskDir: null,
  };
  const l1 = selectLevelFilter(base, 1);
  assert.deepEqual(l1.levels, [1]);
  assert.equal(l1.status, "pending");
  assert.equal(l1.areaId, "A-01");
  assert.equal(l1.cellId, "C-07");
  assert.equal(l1.inmateId, "P-001");

  // 再点 L2：替换为 [2]，不是多选 [1,2]。
  const l2 = selectLevelFilter(l1, 2);
  assert.deepEqual(l2.levels, [2]);
  assert.equal(l2.areaId, "A-01");
  // 原对象不被修改。
  assert.deepEqual(l1.levels, [1]);

  // 点「全部」清空等级。
  const all = selectLevelFilter(l2, null);
  assert.deepEqual(all.levels, []);
});

test("单选等级后：buildTriageSections 只出该等级分段；全部时按时间倒序一条流", () => {
  const items = [
    clue("C-1", 1000, 2),
    clue("C-2", 3000, 1),
    clue("C-3", 2000, 3),
    clue("C-4", 4000, 2),
  ];
  const levelOf = (item: ClueItem) => item.level;
  const all = buildTriageSections(items, levelOf, []);
  assert.equal(all.length, 1);
  assert.equal(all[0].level, null);
  assert.deepEqual(all[0].clues.map((item) => item.clue_id), ["C-4", "C-2", "C-3", "C-1"]);

  const onlyL2 = buildTriageSections(items, levelOf, [2]);
  assert.equal(onlyL2.length, 1);
  assert.equal(onlyL2[0].level, 2);
  assert.deepEqual(onlyL2[0].clues.map((item) => item.clue_id), ["C-4", "C-1"]);

  const onlyL1 = buildTriageSections(items, levelOf, [1]);
  assert.deepEqual(onlyL1[0].clues.map((item) => item.clue_id), ["C-2"]);
});

test("复核误报线索（level=3/关闭，explain 仍为旧等级）在 L3 筛选/分段中不丢失", () => {
  // 真机 C-000821：API 按 clue.level=3 返回；若分段仍用 explain.grade=L1 会被分到 L1 桶，导致 L3 筛选少卡。
  const misreported = clue("C-821", 3000, 3, "closed");
  const normalL3 = clue("C-827", 2000, 3, "pending");
  const items = [misreported, normalL3];
  const filters = selectLevelFilter(createDefaultClueFilters(), 3);
  const filtered = items.filter((item) => matchesClueFilters(item, filters));
  assert.deepEqual(filtered.map((item) => item.clue_id), ["C-821", "C-827"]);
  const sections = buildTriageSections(
    filtered,
    (item) => levelOf(item, { grade: item.clue_id === "C-821" ? "L1" : "L3" } as never),
    [3],
  );
  assert.equal(sections.length, 1);
  assert.equal(sections[0].level, 3);
  assert.deepEqual(sections[0].clues.map((item) => item.clue_id), ["C-821", "C-827"], "误报降级线索仍留在 L3 分段");
});

test("客户端兜底过滤与单选等级/状态一致；风险方向与 onlyNew 默认不参与", () => {
  const items = [clue("C-1", 1000, 1), clue("C-2", 2000, 2), clue("C-3", 3000, 3, "reviewed")];
  const filters = selectLevelFilter(createDefaultClueFilters(), 2);
  assert.deepEqual(
    items.filter((item) => matchesClueFilters(item, filters)).map((item) => item.clue_id),
    ["C-2"],
  );
  // onlyNew / riskDir 默认关闭：不误吞旧线索或非风险方向线索。
  const legacy = { ...clue("C-9", 500, null), rule_version: "legacy" as const, risk_dir: null, risk_label: null };
  assert.equal(matchesClueFilters(legacy, createDefaultClueFilters()), true);
  // 状态筛选（第二行）：待复核 / 已复核。
  const pending = withClueFilters(createDefaultClueFilters(), { status: "pending" });
  assert.deepEqual(
    items.filter((item) => matchesClueFilters(item, pending)).map((item) => item.clue_id),
    ["C-1", "C-2"],
  );
  const reviewed = withClueFilters(createDefaultClueFilters(), { status: "reviewed" });
  assert.deepEqual(
    items.filter((item) => matchesClueFilters(item, reviewed)).map((item) => item.clue_id),
    ["C-3"],
  );
});
