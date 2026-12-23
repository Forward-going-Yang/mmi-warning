/**
 * 8502 历史回听契约测试（合同 §2.5 / §3）：/api/history/clues 行解析 audio_available，
 * 仅 audio_available=true（或带 audio_ref）的历史线索才展示“回听音频”。
 * 运行：node --test web/apps/screen/tests/history.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";

import { parseHistoryClues } from "../src/lib/history.ts";

function row(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    clue_id: "C-000725",
    ts: 1797747000000,
    level: 2,
    risk_dir: "suicide",
    risk_label: "自杀风险",
    room: "07监室",
    inmate_name: "张三",
    chair_summary: "他说不想活了",
    grade_status: "pending",
    explain: {
      raw_text: "你等着我今天就杀了你",
      reason_standard: "标准理由",
      evidence: ["你等着我今天就杀了你"],
      measures: { text: "立即处置" },
    },
    ...overrides,
  };
}

test("历史线索行解析 audio_available=true/false（合同 §2.5）", () => {
  const data = parseHistoryClues({
    items: [
      row({ clue_id: "C-1", audio_available: true }),
      row({ clue_id: "C-2", audio_available: false }),
      row({ clue_id: "C-3" }),
    ],
    total: 3,
    page: 1,
    summary: { total: 3, l1: 0, l2: 3, l3: 0, rule_hits: 0 },
  });
  assert.equal(data.items.length, 3);
  assert.equal(data.items[0].audioAvailable, true);
  assert.equal(data.items[1].audioAvailable, false);
  assert.equal(data.items[2].audioAvailable, false, "旧后端缺 audio_available 时默认不显示回听");
});

test("历史线索行音频兜底：camelCase / 非空 audio_ref 视为有音频；空串不算", () => {
  const data = parseHistoryClues({
    items: [
      row({ clue_id: "C-1", audioAvailable: true }),
      row({ clue_id: "C-2", audio_ref: "clip-abc" }),
      row({ clue_id: "C-3", audio_ref: "   " }),
      row({ clue_id: "C-4", audio_available: "yes" }),
    ],
    total: 4,
  });
  assert.deepEqual(
    data.items.map((item) => [item.clueId, item.audioAvailable]),
    [
      ["C-1", true],
      ["C-2", true],
      ["C-3", false],
      ["C-4", false],
    ],
  );
});

test("历史页既有字段/完整解释保持不变（证据/理由/处置/AI 判级/批注仍解析）", () => {
  const data = parseHistoryClues({
    items: [
      row({
        clue_id: "C-000725",
        audio_available: true,
        explain: {
          raw_text: "你等着我今天就杀了你",
          reason_standard: "标准理由",
          evidence: ["你等着我今天就杀了你"],
          measures: { text: "立即处置" },
          semantic: { label: "suicide", confidence: 0.92, latency_ms: 800, available: true },
          dialog_annotation: {
            status: "ready",
            valid: true,
            role: "window",
            model: { name: "7b", latency_ms: 500 },
            lines: [{ idx: 1, text: "你等着我今天就杀了你", annotation: "威胁" }],
            summary: { reason: "总结" },
          },
        },
      }),
    ],
    total: 1,
    page: 1,
  });
  const item = data.items[0];
  assert.equal(item.clueId, "C-000725");
  assert.equal(item.audioAvailable, true);
  assert.deepEqual(item.evidence, ["你等着我今天就杀了你"]);
  assert.equal(item.reasonStandard, "标准理由");
  assert.equal(item.measure, "立即处置");
  assert.equal(item.ai?.semanticConfidence, 0.92);
  assert.equal(item.annotation?.lines[0]?.annotation, "威胁");
  assert.equal(item.annotation?.summaryReason, "总结");
});
