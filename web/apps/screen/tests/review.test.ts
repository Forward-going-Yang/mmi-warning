/**
 * 8502 复核页前端纯逻辑契约测试（合同 §4 / §5.2，2026-12-21）。
 * 覆盖：API URL/请求体构造、筛选/日期、列表与详情归一、状态/标签映射、动作影响文案、消息入口解析、树下拉。
 * 运行：node --test web/apps/screen/tests/review.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";

import {
  REVIEW_AI_LABEL_ZH,
  REVIEW_DECISION_OPTIONS,
  REVIEW_NO_AI_TEXT,
  REVIEW_NO_CLUE_TEXT,
  REVIEW_NOTE_MAX,
  REVIEW_PAGE_LIMIT,
  REVIEW_STATUS_FILTER_OPTIONS,
  buildReviewDetailPath,
  buildReviewSubmitBody,
  buildReviewSubmitPath,
  buildReviewsPath,
  createDefaultReviewFilters,
  formatReviewClock,
  formatReviewConfidence,
  formatReviewDateTime,
  formatReviewNumber,
  formatReviewPercent,
  mergeReviewItems,
  messageReviewTarget,
  normalizeReviewDecision,
  normalizeReviewDetail,
  normalizeReviewItem,
  normalizeReviewKind,
  normalizeReviewList,
  normalizeReviewStatus,
  parseReviewDateInput,
  reviewActionImpact,
  reviewActionShortImpact,
  reviewAiAnnotationStatusLabel,
  reviewAiAvailable,
  reviewAiHasContent,
  reviewAiLabelZh,
  reviewAiLevelHintLabel,
  reviewCellOptions,
  reviewClueRiskTitle,
  reviewClueRiskViews,
  reviewDateInputValue,
  reviewDecisionLabel,
  reviewDetailTitle,
  reviewDetailWho,
  reviewEmotionDimRows,
  reviewEmotionLevelLabel,
  reviewGradeStatusLabel,
  reviewHasRecord,
  reviewImpactSummary,
  reviewInmateOptions,
  reviewItemKey,
  reviewItemLevelLabel,
  reviewItemStatusLabel,
  reviewItemText,
  reviewItemWho,
  reviewKindLabel,
  reviewMachineSummary,
  reviewPushStatusLabel,
  reviewStatusLabel,
  reviewSubmitSuccessText,
} from "../src/lib/review.ts";
import type {
  ReviewActionShortOptions,
  ReviewAi,
  ReviewMachinePill,
  ReviewMachineSummary,
} from "../src/lib/review.ts";

const TS = new Date(2026, 11, 21, 19, 5, 30).getTime();

function rawClueItem(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    kind: "clue",
    id: "C-000827",
    ts: TS,
    level: 2,
    emotion: "亢奋",
    emotion_score: 14.36,
    risk_dir: "assault",
    risk_label: "伤人风险",
    status: "pending",
    status_label: "待复核",
    note: null,
    reviewer: null,
    reviewed_at: null,
    room: "07监室",
    inmate_id: "P-001",
    inmate_name: "张某某",
    node_id: "cell-07-bed-01",
    text: "他说再过来就捅死他",
    audio_available: true,
    audio_url: "/api/clues/C-000827/audio",
    clue_id: "C-000827",
    message_id: 7054,
    ...overrides,
  };
}

function rawEmotionItem(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    kind: "emotion",
    id: "7054",
    ts: TS,
    level: 3,
    emotion: "亢奋",
    emotion_score: 9.59,
    risk_dir: null,
    risk_label: null,
    status: "pending",
    status_label: "待复核",
    note: null,
    reviewer: null,
    reviewed_at: null,
    room: "07监室",
    inmate_id: "P-001",
    inmate_name: "张某某",
    node_id: "cell-07-bed-01",
    text: "到了，我真没事，那我先去核名单好。",
    audio_available: true,
    audio_url: "/api/screen/messages/7054/audio",
    clue_id: null,
    message_id: 7054,
    ...overrides,
  };
}

function rawEmotionBlock(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    message_id: 7052,
    label: "亢奋",
    deviation: 14.36,
    level: "alarm",
    primary: "愤怒",
    evidence: ["音高显著升高", "音量显著升高"],
    dims: {
      pitch: { z: 4.0, level: "显著升高", change: "+39.7%" },
      rate: { z: 0.4, level: "接近基准", change: "+8.0%" },
      loudness: { z: 4.0, level: "显著升高", change: "+4.2 dB" },
      intonation: { z: 1.918, level: "升高", change: "+417.7%" },
    },
    confidence: 47.6,
    thresholds: { warn: 5.0, alarm: 7.0 },
    ...overrides,
  };
}

function rawClueBlock(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    clue_id: "C-000827",
    level: 2,
    risk_dir: "assault",
    risk_label: "伤人风险",
    risk_dirs: ["assault", "suicide"],
    risk_labels: ["伤人风险", "自杀风险"],
    reason_standard: "原文明确威胁他人人身安全，且为实时语境。",
    evidence_quote: "再过来就捅死他",
    chair_summary: "张某某威胁同监室人员。",
    grade_status: "待复核",
    review_status: "pending",
    review_status_label: "待复核",
    push_status: "pending",
    ...overrides,
  };
}

function rawDetail(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    kind: "clue",
    id: "C-000827",
    ts: TS,
    room: "07监室",
    inmate_id: "P-001",
    inmate_name: "张某某",
    node_id: "cell-07-bed-01",
    transcript: "他说再过来就捅死他",
    messages: [
      {
        message_id: 7052,
        ts: TS - 5000,
        text: "他说再过来就捅死他",
        level: 2,
        emotion: "亢奋",
        emotion_score: 14.36,
        audio_available: true,
        audio_url: "/api/screen/messages/7052/audio",
      },
      {
        message_id: 7053,
        ts: TS - 3000,
        text: "你等着",
        level: 2,
        emotion: null,
        emotion_score: null,
        audio_available: false,
        audio_url: null,
      },
    ],
    audio: { available: true, url: "/api/clues/C-000827/audio", duration_ms: null },
    emotion: rawEmotionBlock(),
    clue: rawClueBlock(),
    ai: {
      available: true,
      semantic: {
        label: "real_risk",
        label_zh: "实时风险",
        model: "qwen3-7b",
        reason: "原文明确威胁，非转述。",
        confidence: 0.8,
        evidence_quotes: ["再过来就捅死他"],
      },
      committee: {
        label: "reported",
        label_zh: "转述",
        model: "qwen3-4b-awq",
        reason: "4B 认为可能是转述。",
        disagreement: true,
        risk_dir: "assault",
      },
      annotation: {
        status: "ready",
        valid: true,
        model: "qwen3-7b",
        reason: "对话有升级风险。",
        plan: "先言语警告",
        measures: ["加强巡查"],
        level_hint: "L2",
      },
    },
    review: {
      status: "pending",
      status_label: "待复核",
      decision: null,
      note: null,
      reviewer: null,
      reviewed_at: null,
    },
    push: { status: "pending" },
    ...overrides,
  };
}

/* ============================== 筛选 / URL / 请求体 ============================== */

test("默认筛选：待复核 / 全部类型 / 全部标签 / 不限时间与范围（合同 §5.2）", () => {
  const filters = createDefaultReviewFilters();
  assert.deepEqual(filters, {
    status: "pending",
    kind: "all",
    tag: "all",
    fromMs: null,
    toMs: null,
    areaId: null,
    cellId: null,
    inmateId: null,
  });
  assert.equal(buildReviewsPath(filters), "/api/reviews?status=pending&kind=all&limit=50&offset=0");
  assert.equal(REVIEW_PAGE_LIMIT, 50);
  // 状态/类型选项顺序与文案对齐合同。
  assert.deepEqual(
    REVIEW_STATUS_FILTER_OPTIONS.map((option) => option.label),
    ["待复核", "已确认", "误报", "待复查", "全部"],
  );
  assert.deepEqual(
    REVIEW_STATUS_FILTER_OPTIONS.map((option) => option.value),
    ["pending", "confirmed", "false_positive", "recheck", "all"],
  );
});

test("筛选 URL：tag 仅非 all 传；监室/犯人/时间/area 按需传；分页与 limit 截断", () => {
  const from = new Date(2026, 11, 20, 0, 0, 0, 0).getTime();
  const to = new Date(2026, 11, 21, 23, 59, 59, 999).getTime();
  const path = buildReviewsPath(
    {
      status: "all",
      kind: "emotion",
      tag: "亢奋",
      fromMs: from,
      toMs: to,
      areaId: "A-01",
      cellId: "C-M712e39bb",
      inmateId: "P-001",
    },
    50,
    20,
  );
  const query = new URLSearchParams(path.split("?")[1]);
  assert.equal(path.startsWith("/api/reviews?"), true);
  assert.equal(query.get("status"), "all");
  assert.equal(query.get("kind"), "emotion");
  assert.equal(query.get("tag"), "亢奋");
  assert.equal(query.get("area_id"), "A-01");
  assert.equal(query.get("cell_id"), "C-M712e39bb");
  assert.equal(query.get("inmate_id"), "P-001");
  assert.equal(query.get("from_ms"), String(from));
  assert.equal(query.get("to_ms"), String(to));
  assert.equal(query.get("limit"), "20");
  assert.equal(query.get("offset"), "50");
  // URLSearchParams 对中文 tag 做百分号编码，后端解码后为 亢奋/低落。
  assert.equal(path.includes("%E4%BA%A2%E5%A5%8B"), true);

  // 默认/全空筛选不传 tag/area/cell/inmate/from/to。
  const plain = new URLSearchParams(buildReviewsPath(createDefaultReviewFilters()).split("?")[1]);
  for (const key of ["tag", "area_id", "cell_id", "inmate_id", "from_ms", "to_ms"]) {
    assert.equal(plain.has(key), false, "默认筛选不应带 " + key);
  }
  // limit 上限 200 / 最小 1；offset 负值收敛为 0。
  const clamped = new URLSearchParams(buildReviewsPath(createDefaultReviewFilters(), -3, 999).split("?")[1]);
  assert.equal(clamped.get("limit"), "200");
  assert.equal(clamped.get("offset"), "0");
  // 其余标签原样带出。
  for (const [tag, expected] of [["l1", "l1"], ["l2", "l2"], ["低落", "低落"]] as const) {
    const q = new URLSearchParams(
      buildReviewsPath({ ...createDefaultReviewFilters(), tag }, 0).split("?")[1],
    );
    assert.equal(q.get("tag"), expected);
  }
});

test("详情/提交路径：kind 拼路径、id 做 URL 编码；请求体去空白并截断 500 字", () => {
  assert.equal(buildReviewDetailPath("clue", "C-000827"), "/api/reviews/clue/C-000827");
  assert.equal(buildReviewDetailPath("emotion", "7054"), "/api/reviews/emotion/7054");
  assert.equal(buildReviewDetailPath("clue", "C 1/2"), "/api/reviews/clue/C%201%2F2");
  assert.equal(buildReviewSubmitPath("clue", "C-000827"), "/api/reviews/clue/C-000827/review");
  assert.equal(buildReviewSubmitPath("emotion", "7054"), "/api/reviews/emotion/7054/review");
  assert.deepEqual(buildReviewSubmitBody("confirmed", "  确认维持  "), {
    decision: "confirmed",
    note: "确认维持",
  });
  assert.deepEqual(buildReviewSubmitBody("false_positive", ""), { decision: "false_positive", note: "" });
  const long = buildReviewSubmitBody("recheck", "x".repeat(REVIEW_NOTE_MAX + 30));
  assert.equal(long.note.length, REVIEW_NOTE_MAX);
  assert.equal(REVIEW_NOTE_MAX, 500);
});

test("日期筛选：本地日界转 ms（起 00:00:00.000 / 止 23:59:59.999）；非法日期返回 null", () => {
  const start = parseReviewDateInput("2026-12-21", false);
  const end = parseReviewDateInput("2026-12-21", true);
  assert.equal(start, new Date(2026, 11, 21, 0, 0, 0, 0).getTime());
  assert.equal(end, new Date(2026, 11, 21, 23, 59, 59, 999).getTime());
  assert.equal(reviewDateInputValue(start), "2026-12-21");
  assert.equal(reviewDateInputValue(end), "2026-12-21");
  assert.equal(reviewDateInputValue(null), "");
  assert.equal(parseReviewDateInput("2026-02-31", false), null);
  assert.equal(parseReviewDateInput("2026-13-01", false), null);
  assert.equal(parseReviewDateInput("", false), null);
  assert.equal(parseReviewDateInput("2026/12/21", false), null);
});

/* ============================== 状态 / 标签映射 ============================== */

test("状态/动作/类型归一：英文枚举与中文标签都能识别，脏值回退", () => {
  for (const [raw, expected] of [
    ["pending", "pending"],
    ["待复核", "pending"],
    ["confirmed", "confirmed"],
    ["已确认", "confirmed"],
    ["false_positive", "false_positive"],
    ["false-positive", "false_positive"],
    ["误报", "false_positive"],
    ["recheck", "recheck"],
    ["待复查", "recheck"],
  ] as const) {
    assert.equal(normalizeReviewStatus(raw), expected, raw);
  }
  assert.equal(normalizeReviewStatus("weird"), "pending");
  assert.equal(normalizeReviewStatus(undefined, "confirmed"), "confirmed");

  assert.equal(normalizeReviewDecision("confirmed"), "confirmed");
  assert.equal(normalizeReviewDecision("false_positive"), "false_positive");
  assert.equal(normalizeReviewDecision("recheck"), "recheck");
  assert.equal(normalizeReviewDecision("pending"), null);
  assert.equal(normalizeReviewDecision("已确认"), null);
  assert.equal(normalizeReviewDecision(null), null);

  assert.equal(normalizeReviewKind("clue"), "clue");
  assert.equal(normalizeReviewKind("EMOTION"), "emotion");
  assert.equal(normalizeReviewKind("other"), null);
  assert.equal(normalizeReviewKind(null), null);
});

test("文案映射：状态/类型/等级/推送/情绪级别/AI 标签（合同 §4.2 label_zh）", () => {
  assert.equal(reviewStatusLabel("pending"), "待复核");
  assert.equal(reviewStatusLabel("confirmed"), "已确认");
  assert.equal(reviewStatusLabel("false_positive"), "误报");
  assert.equal(reviewStatusLabel("recheck"), "待复查");
  assert.equal(reviewKindLabel("clue"), "线索");
  assert.equal(reviewKindLabel("emotion"), "情绪偏离");
  assert.equal(reviewGradeStatusLabel("pending"), "待复核");
  assert.equal(reviewGradeStatusLabel("reviewed"), "已复核");
  assert.equal(reviewGradeStatusLabel("closed"), "关闭");
  assert.equal(reviewGradeStatusLabel("关闭"), "关闭");
  assert.equal(reviewGradeStatusLabel(null), "—");
  assert.equal(reviewPushStatusLabel("pending"), "待签收");
  assert.equal(reviewPushStatusLabel("acked"), "已签收");
  assert.equal(reviewPushStatusLabel("withdrawn"), "已撤回");
  assert.equal(reviewPushStatusLabel(null), "无推送");
  assert.equal(reviewPushStatusLabel("weird"), "无推送");
  assert.equal(reviewEmotionLevelLabel("warn"), "轻度偏离");
  assert.equal(reviewEmotionLevelLabel("alarm"), "显著偏离");
  assert.equal(reviewEmotionLevelLabel("normal"), "正常范围");
  assert.equal(reviewEmotionLevelLabel(null), "—");
  assert.deepEqual(REVIEW_AI_LABEL_ZH, {
    real_risk: "实时风险",
    reported: "转述",
    fiction: "影视虚构",
    test: "测试",
    uncertain: "不确定",
    unavailable: "不可用",
  });
  assert.equal(reviewAiLabelZh("real_risk"), "实时风险");
  assert.equal(reviewAiLabelZh("reported"), "转述");
  assert.equal(reviewAiLabelZh("fiction"), "影视虚构");
  assert.equal(reviewAiLabelZh("test"), "测试");
  assert.equal(reviewAiLabelZh("uncertain"), "不确定");
  assert.equal(reviewAiLabelZh("unavailable"), "不可用");
  assert.equal(reviewAiLabelZh("real_risk", "后端文案"), "后端文案");
  assert.equal(reviewAiLabelZh(null), "—");
  assert.equal(reviewAiAnnotationStatusLabel("ready"), "已完成");
  assert.equal(reviewAiAnnotationStatusLabel("pending"), "复核中");
  assert.equal(reviewAiAnnotationStatusLabel("failed"), "失败");
  assert.equal(reviewAiLevelHintLabel("NONE"), "不出线索");
  assert.equal(reviewAiLevelHintLabel("L1"), "L1");
  assert.equal(reviewAiLevelHintLabel(null), "—");
});

test("动作选项/影响文案/成功提示（合同 §5.2：确认=维持并签收推送；误报=关闭并降 L3 留档；待复查=保持待复核）", () => {
  assert.deepEqual(
    REVIEW_DECISION_OPTIONS.map((option) => option.label),
    ["确认（维持）", "误报（关闭/不计）", "待复查"],
  );
  assert.deepEqual(
    REVIEW_DECISION_OPTIONS.map((option) => option.decision),
    ["confirmed", "false_positive", "recheck"],
  );
  assert.equal(reviewDecisionLabel("confirmed"), "确认（维持）");
  assert.equal(reviewDecisionLabel("false_positive"), "误报（关闭/不计）");
  assert.equal(reviewDecisionLabel("recheck"), "待复查");
  assert.equal(reviewDecisionLabel(null), "—");

  const clueConfirm = reviewActionImpact("clue", "confirmed");
  assert.match(clueConfirm, /维持/);
  assert.match(clueConfirm, /签收/);
  assert.match(clueConfirm, /推送/);
  const clueFalse = reviewActionImpact("clue", "false_positive");
  assert.match(clueFalse, /关闭/);
  assert.match(clueFalse, /L3/);
  assert.match(clueFalse, /撤回/);
  assert.match(clueFalse, /统计/);
  const clueRecheck = reviewActionImpact("clue", "recheck");
  assert.match(clueRecheck, /待复核/);
  assert.match(clueRecheck, /不改变/);

  const emotionConfirm = reviewActionImpact("emotion", "confirmed");
  assert.match(emotionConfirm, /关联 L3/);
  assert.match(emotionConfirm, /不单独判级/);
  const emotionFalse = reviewActionImpact("emotion", "false_positive");
  assert.match(emotionFalse, /移出统计/);
  assert.match(emotionFalse, /关闭/);
  const emotionRecheck = reviewActionImpact("emotion", "recheck");
  assert.match(emotionRecheck, /待复核/);

  assert.match(reviewImpactSummary("clue"), /维持并签收推送/);
  assert.match(reviewImpactSummary("clue"), /关闭并降 L3 留档/);
  assert.match(reviewImpactSummary("clue"), /保持待复核/);
  assert.match(reviewImpactSummary("emotion"), /不单独判级/);
  assert.match(reviewImpactSummary("emotion"), /移出统计/);
  assert.match(reviewImpactSummary("emotion"), /保持待复核/);

  assert.equal(reviewSubmitSuccessText("confirmed"), "复核提交成功：确认（维持）");
  assert.equal(reviewSubmitSuccessText("false_positive"), "复核提交成功：误报（关闭/不计）");
  assert.equal(reviewSubmitSuccessText("recheck"), "复核提交成功：待复查");
  assert.equal(REVIEW_NO_AI_TEXT, "无 AI 复核/批注");
  assert.equal(REVIEW_NO_CLUE_TEXT, "无关联线索 · 情绪偏离仅作辅助证据，不单独判级");
});

/* ============================== 列表归一 ============================== */

test("列表项归一：clue/emotion 字段完整保留；缺 kind/id 丢弃；缺字段降级不伪造", () => {
  const clue = normalizeReviewItem(rawClueItem());
  assert.ok(clue);
  assert.equal(clue.kind, "clue");
  assert.equal(clue.id, "C-000827");
  assert.equal(clue.level, 2);
  assert.equal(clue.emotion, "亢奋");
  assert.equal(clue.emotion_score, 14.36);
  assert.equal(clue.risk_dir, "assault");
  assert.equal(clue.risk_label, "伤人风险");
  assert.equal(clue.status, "pending");
  assert.equal(clue.status_label, "待复核");
  assert.equal(clue.room, "07监室");
  assert.equal(clue.inmate_name, "张某某");
  assert.equal(clue.text, "他说再过来就捅死他");
  assert.equal(clue.audio_available, true);
  assert.equal(clue.audio_url, "/api/clues/C-000827/audio");
  assert.equal(clue.clue_id, "C-000827");
  assert.equal(clue.message_id, 7054);

  const emotion = normalizeReviewItem(rawEmotionItem());
  assert.ok(emotion);
  assert.equal(emotion.kind, "emotion");
  assert.equal(emotion.id, "7054");
  assert.equal(emotion.level, 3);
  assert.equal(emotion.emotion, "亢奋");
  assert.equal(emotion.clue_id, null);
  assert.equal(emotion.message_id, 7054);
  assert.equal(emotion.audio_url, "/api/screen/messages/7054/audio");

  assert.equal(normalizeReviewItem(null), null);
  assert.equal(normalizeReviewItem({ kind: "clue" }), null, "缺 id 丢弃");
  assert.equal(normalizeReviewItem({ id: "X" }), null, "缺 kind 丢弃");
  assert.equal(normalizeReviewItem({ kind: "other", id: "X" }), null, "未知 kind 丢弃");
  assert.equal(normalizeReviewItem(rawClueItem({ kind: "emotion", clue_id: null, message_id: null })), null);

  // 未知状态回退 pending；缺 status_label 用映射；脏 level 降级 null。
  const messy = normalizeReviewItem(
    rawClueItem({ status: "weird", status_label: undefined, level: "9", ts: "1797840000000" }),
  );
  assert.ok(messy);
  assert.equal(messy.status, "pending");
  assert.equal(messy.status_label, "待复核");
  assert.equal(messy.level, null);
  assert.equal(messy.ts, 1797840000000);

  // 缺 audio_url 但 audio_available=true：按合同路径兜底；旧后端无音频字段：false/null。
  const clueAudio = normalizeReviewItem(rawClueItem({ audio_url: undefined, audio_available: true }));
  assert.equal(clueAudio?.audio_available, true);
  assert.equal(clueAudio?.audio_url, "/api/clues/C-000827/audio");
  const emotionAudio = normalizeReviewItem(rawEmotionItem({ audio_url: undefined, audio_available: true }));
  assert.equal(emotionAudio?.audio_available, true);
  assert.equal(emotionAudio?.audio_url, "/api/screen/messages/7054/audio");
  const legacy = normalizeReviewItem(
    rawClueItem({ audio_url: undefined, audio_available: undefined }),
  );
  assert.equal(legacy?.audio_available, false);
  assert.equal(legacy?.audio_url, null);
  // 有 audio_url 但未声明 available：不擅自当可播（不伪造）。
  const explicitOff = normalizeReviewItem(rawClueItem({ audio_available: false }));
  assert.equal(explicitOff?.audio_available, false);
});

test("列表响应归一：去重、total/limit/offset 兜底、裸数组兼容、脏项跳过", () => {
  const data = normalizeReviewList({
    items: [
      rawClueItem(),
      rawClueItem(),
      rawEmotionItem(),
      { kind: "clue" },
      null,
      "bad",
    ],
    total: 123,
    limit: 50,
    offset: 0,
  });
  assert.equal(data.items.length, 2);
  assert.deepEqual(data.items.map((item) => reviewItemKey(item.kind, item.id)), [
    "clue:C-000827",
    "emotion:7054",
  ]);
  assert.equal(data.total, 123);
  assert.equal(data.limit, 50);
  assert.equal(data.offset, 0);

  const bare = normalizeReviewList([rawClueItem(), rawEmotionItem()]);
  assert.equal(bare.items.length, 2);
  assert.equal(bare.total, 2);
  assert.equal(bare.limit, 50);
  assert.equal(bare.offset, 0);

  const empty = normalizeReviewList(null);
  assert.deepEqual(empty, { items: [], total: 0, limit: 50, offset: 0 });
  // total 缺失/小于条数：取条数兜底；limit 越界截断。
  const fallback = normalizeReviewList({ items: [rawClueItem()], total: 0, limit: 999, offset: -5 });
  assert.equal(fallback.total, 1);
  assert.equal(fallback.limit, 200);
  assert.equal(fallback.offset, 0);
  assert.deepEqual(normalizeReviewList({ items: [], total: 0 }), {
    items: [],
    total: 0,
    limit: 50,
    offset: 0,
  });
});

test("加载更多合并：按 kind:id 去重追加，保持已有顺序", () => {
  const a = normalizeReviewItem(rawClueItem())!;
  const b = normalizeReviewItem(rawEmotionItem())!;
  const c = normalizeReviewItem(rawClueItem({ id: "C-000999", clue_id: "C-000999" }))!;
  const merged = mergeReviewItems([a], [a, b, c]);
  assert.deepEqual(merged.map((item) => item.id), ["C-000827", "7054", "C-000999"]);
  assert.equal(mergeReviewItems([], []).length, 0);
});

/* ============================== 详情归一 ============================== */

test("clue 详情归一：转写/相关消息/音频/情绪偏离/线索/AI/复核/推送全字段", () => {
  const detail = normalizeReviewDetail(rawDetail());
  assert.ok(detail);
  assert.equal(detail.kind, "clue");
  assert.equal(detail.id, "C-000827");
  assert.equal(detail.ts, TS);
  assert.equal(detail.transcript, "他说再过来就捅死他");
  assert.equal(reviewDetailWho(detail), "07监室 · 张某某");
  assert.equal(detail.messages.length, 2);
  assert.deepEqual(detail.messages.map((message) => message.message_id), [7052, 7053]);
  assert.equal(detail.messages[1].audio_available, false);
  assert.equal(detail.audio.available, true);
  assert.equal(detail.audio.url, "/api/clues/C-000827/audio");
  assert.equal(detail.audio.duration_ms, null);

  assert.ok(detail.emotion);
  assert.equal(detail.emotion.label, "亢奋");
  assert.equal(detail.emotion.deviation, 14.36);
  assert.equal(detail.emotion.level, "alarm");
  assert.equal(detail.emotion.primary, "愤怒");
  assert.equal(detail.emotion.confidence, 47.6);
  assert.deepEqual(detail.emotion.thresholds, { warn: 5, alarm: 7 });
  assert.deepEqual(detail.emotion.evidence, ["音高显著升高", "音量显著升高"]);
  assert.equal(reviewEmotionLevelLabel(detail.emotion.level), "显著偏离");
  const dims = reviewEmotionDimRows(detail.emotion);
  assert.deepEqual(dims.map((row) => row.label), ["音高", "语速", "音量", "语调"]);
  assert.equal(dims[0].level, "显著升高");
  assert.equal(dims[0].change, "+39.7%");
  assert.equal(dims[0].z, 4);

  assert.ok(detail.clue);
  assert.equal(detail.clue.clue_id, "C-000827");
  assert.equal(detail.clue.level, 2);
  assert.equal(detail.clue.risk_dir, "assault");
  assert.equal(detail.clue.risk_label, "伤人风险");
  assert.deepEqual(detail.clue.risk_dirs, ["assault", "suicide"]);
  assert.equal(detail.clue.grade_status, "待复核");
  assert.equal(detail.clue.review_status, "pending");
  assert.equal(detail.clue.push_status, "pending");
  assert.equal(detail.clue.reason_standard, "原文明确威胁他人人身安全，且为实时语境。");
  assert.equal(detail.clue.evidence_quote, "再过来就捅死他");

  const risks = reviewClueRiskViews(detail.clue);
  assert.equal(risks.length, 2);
  assert.equal(risks[0].dir, "assault");
  assert.equal(risks[0].primary, true);
  assert.equal(risks[1].primary, false);
  assert.equal(reviewClueRiskTitle(detail.clue), "伤人风险");
  assert.equal(reviewDetailTitle(detail), "线索 L2 · 伤人风险");

  assert.ok(detail.ai);
  assert.equal(reviewAiHasContent(detail.ai), true);
  assert.equal(reviewAiAvailable(detail.ai), true);
  assert.equal(detail.ai.semantic?.label_zh, "实时风险");
  assert.equal(detail.ai.semantic?.model, "qwen3-7b");
  assert.equal(detail.ai.semantic?.confidence, 0.8);
  assert.deepEqual(detail.ai.semantic?.evidence_quotes, ["再过来就捅死他"]);
  assert.equal(detail.ai.committee?.label_zh, "转述");
  assert.equal(detail.ai.committee?.disagreement, true);
  assert.equal(detail.ai.committee?.risk_dir, "assault");
  assert.equal(detail.ai.annotation?.status_label, "已完成");
  assert.equal(detail.ai.annotation?.valid, true);
  assert.equal(detail.ai.annotation?.level_hint, "L2");
  assert.deepEqual(detail.ai.annotation?.measures, ["加强巡查"]);

  assert.equal(detail.review.status, "pending");
  assert.equal(detail.review.status_label, "待复核");
  assert.equal(detail.review.decision, null);
  assert.equal(reviewHasRecord(detail.review), false);
  assert.deepEqual(detail.push, { status: "pending" });
  assert.equal(reviewPushStatusLabel(detail.push?.status), "待签收");
});

test("emotion 详情（无线索）：clue=null、ai=null、push=null；无关联线索文案/无 AI 文案常量", () => {
  const detail = normalizeReviewDetail(
    rawDetail({
      kind: "emotion",
      id: "7054",
      transcript: "到了，我真没事，那我先去核名单好。",
      messages: [
        {
          message_id: 7054,
          ts: TS,
          text: "到了，我真没事，那我先去核名单好。",
          level: 3,
          emotion: "亢奋",
          emotion_score: 9.59,
          audio_available: true,
          audio_url: "/api/screen/messages/7054/audio",
        },
      ],
      audio: { available: true, url: "/api/screen/messages/7054/audio", duration_ms: 3960 },
      emotion: rawEmotionBlock({ message_id: 7054, deviation: 9.59, level: "alarm" }),
      clue: null,
      ai: null,
      review: {
        status: "pending",
        status_label: "待复核",
        decision: null,
        note: null,
        reviewer: null,
        reviewed_at: null,
      },
      push: null,
    }),
  );
  assert.ok(detail);
  assert.equal(detail.kind, "emotion");
  assert.equal(detail.id, "7054");
  assert.equal(detail.clue, null);
  assert.equal(detail.ai, null);
  assert.equal(detail.push, null);
  assert.equal(detail.transcript, "到了，我真没事，那我先去核名单好。");
  assert.equal(detail.messages.length, 1);
  assert.equal(detail.messages[0].message_id, 7054);
  assert.equal(detail.messages[0].level, 3);
  assert.equal(detail.audio.available, true);
  assert.equal(detail.audio.url, "/api/screen/messages/7054/audio");
  assert.equal(detail.audio.duration_ms, 3960);
  assert.equal(detail.emotion?.label, "亢奋");
  assert.equal(detail.emotion?.deviation, 9.59);
  assert.equal(reviewDetailTitle(detail), "情绪偏离 · 亢奋");
  assert.equal(reviewHasRecord(detail.review), false);
  assert.equal(reviewAiHasContent(detail.ai), false);
  assert.equal(reviewAiAvailable(detail.ai), false);
  // 前端不伪造：无关联线索/无 AI 时用合同固定文案。
  assert.equal(REVIEW_NO_CLUE_TEXT, "无关联线索 · 情绪偏离仅作辅助证据，不单独判级");
  assert.equal(REVIEW_NO_AI_TEXT, "无 AI 复核/批注");
});

test("emotion 详情（关联 L3 线索）：clue 为 L3（含方向/理由/引用/推送 null）；AI 取 L3 explain", () => {
  const detail = normalizeReviewDetail(
    rawDetail({
      kind: "emotion",
      id: "7058",
      transcript: "别拦我，我现在就去找他。",
      messages: [
        {
          message_id: 7058,
          ts: TS,
          text: "别拦我，我现在就去找他。",
          level: 3,
          emotion: "亢奋",
          emotion_score: 8.1,
          audio_available: true,
          audio_url: "/api/screen/messages/7058/audio",
        },
      ],
      audio: { available: true, url: "/api/screen/messages/7058/audio", duration_ms: 2100 },
      emotion: rawEmotionBlock({ message_id: 7058, deviation: 8.1, level: "alarm" }),
      clue: rawClueBlock({
        clue_id: "C-000829",
        level: 3,
        risk_dir: "assault",
        risk_label: "伤人风险",
        risk_dirs: ["assault"],
        risk_labels: ["伤人风险"],
        grade_status: "待复核",
        review_status: "pending",
        review_status_label: "待复核",
        push_status: null,
      }),
      ai: {
        available: true,
        semantic: {
          label: "uncertain",
          label_zh: "不确定",
          model: "qwen3-7b",
          reason: "语境不足。",
          confidence: 0.4,
          evidence_quotes: [],
        },
        committee: null,
        annotation: null,
      },
      push: null,
    }),
  );
  assert.ok(detail);
  assert.equal(detail.kind, "emotion");
  assert.ok(detail.clue);
  assert.equal(detail.clue.clue_id, "C-000829");
  assert.equal(detail.clue.level, 3);
  assert.equal(detail.clue.risk_label, "伤人风险");
  assert.equal(detail.clue.reason_standard, "原文明确威胁他人人身安全，且为实时语境。");
  assert.equal(detail.clue.evidence_quote, "再过来就捅死他");
  assert.equal(detail.clue.push_status, null);
  assert.equal(detail.push, null);
  // 标题仍按情绪偏离（线索只是关联）。
  assert.equal(reviewDetailTitle(detail), "情绪偏离 · 亢奋");
  assert.equal(reviewAiAvailable(detail.ai), true);
  assert.equal(detail.ai?.semantic?.label_zh, "不确定");
  assert.equal(detail.ai?.committee, null);
  assert.equal(detail.ai?.annotation, null);
});

test("AI 可用性：annotation failed + available=false 视为无可用 AI（不伪造）；仅 ready 批注可用", () => {
  const failedAi = normalizeReviewDetail(
    rawDetail({
      kind: "emotion",
      id: "7060",
      clue: null,
      ai: {
        available: false,
        semantic: null,
        committee: null,
        annotation: {
          status: "failed",
          valid: false,
          model: "qwen3-7b",
          reason: "timeout",
          plan: null,
          measures: [],
          level_hint: null,
        },
      },
    }),
  );
  assert.ok(failedAi?.ai);
  assert.equal(reviewAiHasContent(failedAi.ai), true);
  assert.equal(reviewAiAvailable(failedAi.ai), false, "available=false + failed 批注不算可用 AI");
  assert.equal(failedAi.ai.annotation?.status_label, "失败");
  assert.equal(failedAi.ai.annotation?.valid, false);

  const readyAnnotationOnly = normalizeReviewDetail(
    rawDetail({
      kind: "clue",
      ai: {
        available: true,
        semantic: null,
        committee: null,
        annotation: { status: "ready", valid: true, model: "qwen3-7b", reason: "ok" },
      },
    }),
  );
  assert.equal(reviewAiAvailable(readyAnnotationOnly?.ai), true);
  // 没有 ai 字段 → null → 显示「无 AI 复核/批注」。
  const noAi = normalizeReviewDetail(rawDetail({ ai: null }));
  assert.equal(noAi?.ai, null);
  assert.equal(reviewAiAvailable(noAi?.ai), false);
  // 只有空壳对象也不伪造。
  const emptyAi = normalizeReviewDetail(rawDetail({ ai: { available: true, semantic: {}, committee: null, annotation: null } }));
  assert.equal(emptyAi?.ai, null);
});

test("详情防御：缺字段/脏值不崩；audio.url 有但 available=false 不可播；无 transcript 时兜底", () => {
  // 最小 emotion 详情：只有 kind/id/ts + message_id；补出 transcript/messages/audio。
  const minimal = normalizeReviewDetail({ kind: "emotion", id: "7001", message_id: 7001, ts: TS });
  assert.ok(minimal);
  assert.equal(minimal.kind, "emotion");
  assert.equal(minimal.id, "7001");
  assert.equal(minimal.audio.available, false);
  assert.equal(minimal.audio.url, "/api/screen/messages/7001/audio");
  assert.equal(minimal.messages.length, 1);
  assert.equal(minimal.messages[0].message_id, 7001);
  assert.equal(minimal.clue, null);
  assert.equal(minimal.emotion, null);
  assert.equal(minimal.review.status, "pending");
  assert.equal(minimal.push, null);
  assert.equal(reviewDetailTitle(minimal), "情绪偏离");

  // audio.url 返回但 available=false：不可播、不假播放。
  const unavailable = normalizeReviewDetail(
    rawDetail({ audio: { available: false, url: "/api/clues/C-000827/audio", duration_ms: null } }),
  );
  assert.equal(unavailable?.audio.available, false);
  assert.equal(unavailable?.audio.url, "/api/clues/C-000827/audio");
  assert.equal(unavailable?.audio.duration_ms, null);

  // 顶层无 clue 对象时，clue 项用同名顶层字段兜底（不丢等级/风险方向）。
  const flatClue = normalizeReviewDetail({
    kind: "clue",
    id: "C-000900",
    ts: TS,
    level: 1,
    risk_dir: "suicide",
    risk_label: "自杀风险",
    grade_status: "reviewed",
    review_status: "confirmed",
    push_status: "acked",
    audio_available: true,
    transcript: "我不想活了",
  });
  assert.ok(flatClue);
  assert.equal(flatClue.clue?.clue_id, "C-000900");
  assert.equal(flatClue.clue?.level, 1);
  assert.equal(flatClue.clue?.risk_label, "自杀风险");
  assert.equal(flatClue.push?.status, "acked");
  assert.equal(flatClue.audio.available, true);
  assert.equal(flatClue.audio.url, "/api/clues/C-000900/audio");
  assert.equal(reviewDetailTitle(flatClue), "线索 L1 · 自杀风险");
  // 无 review 对象时由 clue.review_status 推导有效状态（无 record → decision=null）。
  assert.equal(flatClue.review.status, "confirmed");
  assert.equal(flatClue.review.decision, null);

  // review 对象存在但 decision 显式为 null（无 review_record，仅由关联线索 grade_status 推出有效状态）
  // 时，decision 必须保持 null，供 UI 显示「尚未人工复核（当前状态：误报/已确认）」。
  const derivedStatus = normalizeReviewDetail(
    rawDetail({
      kind: "emotion",
      id: "7040",
      clue: rawClueBlock({ clue_id: "C-000831", level: 3, grade_status: "关闭", review_status: "false_positive", review_status_label: "误报", push_status: "withdrawn" }),
      review: { status: "false_positive", status_label: "误报", decision: null, note: null, reviewer: null, reviewed_at: null },
      push: null,
    }),
  );
  assert.equal(derivedStatus?.review.status, "false_positive");
  assert.equal(derivedStatus?.review.decision, null, "无 review_record 时 decision 必须为 null");
  assert.equal(reviewHasRecord(derivedStatus!.review), false, "仅有效状态派生不算已有复核记录");
  assert.equal(derivedStatus?.clue?.review_status, "false_positive");
  // 旧后端只在 review 里给 status 不给 decision：仍可推出 decision。
  const legacyRecord = normalizeReviewDetail(
    rawDetail({ review: { status: "confirmed", status_label: "已确认", reviewer: "screen", reviewed_at: TS, note: "ok" } }),
  );
  assert.equal(legacyRecord?.review.status, "confirmed");
  assert.equal(legacyRecord?.review.decision, "confirmed");
  assert.equal(reviewHasRecord(legacyRecord!.review), true);

  // emotion 项：无 clue 且无 clue_id → clue 必须保持 null；顶层 risk_label 不伪造关联线索。
  const noClue = normalizeReviewDetail({
    kind: "emotion",
    id: "7002",
    ts: TS,
    message_id: 7002,
    risk_dir: "assault",
    risk_label: "伤人风险",
  });
  assert.equal(noClue?.clue, null);
  assert.equal(noClue?.risk_label, "伤人风险");

  // 脏输入：null / 非对象 / 缺 kind 与 id → null。
  assert.equal(normalizeReviewDetail(null), null);
  assert.equal(normalizeReviewDetail("x"), null);
  assert.equal(normalizeReviewDetail({ kind: "clue" }), null);
  assert.equal(normalizeReviewDetail({ kind: "other", id: "X" }), null);
  assert.equal(normalizeReviewDetail({ kind: "emotion", id: "x", message_id: null }), null);

  // 脏字段类型：audio/emotion/clue/ai/messages/review/push 全部防御。
  const dirty = normalizeReviewDetail({
    kind: "clue",
    id: "C-1",
    ts: "bad",
    messages: "bad",
    audio: "bad",
    emotion: "亢奋",
    clue: { clue_id: "C-1", level: "x", risk_dirs: "bad", push_status: "weird" },
    ai: { available: true, semantic: "bad", committee: null, annotation: "bad" },
    review: { status: "weird", decision: "bogus" },
    push: "bad",
  });
  assert.ok(dirty);
  assert.equal(dirty.ts, 0);
  assert.deepEqual(dirty.messages, []);
  // emotion 被误写成字符串：只保留标签，不伪造分数/四维。
  assert.equal(dirty.emotion?.label, "亢奋");
  assert.equal(dirty.emotion?.deviation, null);
  assert.equal(dirty.emotion?.dims && Object.keys(dirty.emotion.dims).length, 0);
  assert.equal(dirty.clue?.level, null);
  assert.equal(dirty.clue?.push_status, null);
  assert.equal(dirty.ai, null);
  assert.equal(dirty.review.status, "pending");
  assert.equal(dirty.review.decision, null);
  assert.equal(dirty.push, null);
});

/* ============================== 视图辅助 ============================== */

test("列表展示辅助：等级/情绪标签、时间 HH:MM、监室·犯人、单行文本、状态", () => {
  const clue = normalizeReviewItem(rawClueItem())!;
  const emotion = normalizeReviewItem(rawEmotionItem())!;
  assert.equal(reviewItemLevelLabel(clue), "L2");
  assert.equal(reviewItemLevelLabel(emotion), "亢奋");
  assert.equal(reviewItemLevelLabel({ kind: "clue", level: null, emotion: null }), "L—");
  assert.equal(reviewItemLevelLabel({ kind: "emotion", level: null, emotion: null }), "情绪偏离");
  assert.equal(reviewItemWho(clue), "07监室 · 张某某");
  assert.equal(reviewItemWho({ room: null, inmate_name: "张三" }), "张三");
  assert.equal(reviewItemWho({ room: null, inmate_name: null }), "未知犯人");
  assert.equal(reviewItemText(clue), "他说再过来就捅死他");
  assert.equal(reviewItemText({ text: "   " }), "—");
  assert.equal(reviewItemStatusLabel(clue), "待复核");
  assert.equal(reviewItemStatusLabel({ status: "false_positive", status_label: "" }), "误报");
  assert.equal(formatReviewClock(TS), "19:05");
  assert.equal(formatReviewClock(null), "-");
  assert.equal(formatReviewDateTime(TS), "2026-12-21 19:05:30");
  assert.equal(formatReviewDateTime(0), "-");
  assert.equal(reviewDetailWho({ room: "07监室", inmate_name: null }), "07监室");
  assert.equal(reviewDetailWho({ room: null, inmate_name: null }), "未知犯人");
  assert.equal(reviewItemKey("clue", "C-1"), "clue:C-1");
});

test("数值/置信度格式化：偏离分/阈值 2 位或 1 位、置信度 0~1 归一百分数", () => {
  assert.equal(formatReviewNumber(14.36), "14.36");
  assert.equal(formatReviewNumber(9.586), "9.59");
  assert.equal(formatReviewNumber(5), "5");
  assert.equal(formatReviewNumber(5, 1), "5");
  assert.equal(formatReviewNumber(null), "—");
  assert.equal(formatReviewNumber(Number.NaN), "—");
  assert.equal(formatReviewConfidence(0.8), "80%");
  assert.equal(formatReviewConfidence(1), "100%");
  assert.equal(formatReviewConfidence(0.4), "40%");
  assert.equal(formatReviewConfidence(47.6), "48%");
  assert.equal(formatReviewConfidence(null), "—");
  assert.equal(formatReviewPercent(47.6), "47.6%");
  assert.equal(formatReviewPercent(50), "50%");
  assert.equal(formatReviewPercent(null), "—");
});

test("情绪四维顺序：音高/语速/音量/语调；缺维不渲染；未知维度追加不丢", () => {
  const rows = reviewEmotionDimRows({
    dims: {
      loudness: { z: 2, level: "升高", change: "+3.0 dB" },
      pitch: { z: 1, level: "升高", change: "+5%" },
      custom: { z: 0, level: "接近基准", change: null },
    },
  });
  assert.deepEqual(rows.map((row) => row.key), ["pitch", "loudness", "custom"]);
  assert.deepEqual(rows.map((row) => row.label), ["音高", "音量", "custom"]);
  assert.deepEqual(reviewEmotionDimRows(null), []);
  assert.deepEqual(reviewEmotionDimRows({ dims: {} }), []);
});

test("线索风险方向：多方向主方向在前；缺失按危险降级；无线索标题不伪造", () => {
  const multi = reviewClueRiskViews({
    risk_dir: "escape",
    risk_label: "越狱风险",
    risk_dirs: ["escape", "suicide", "assault", "contraband"],
    risk_labels: ["越狱风险", "自杀风险", "伤人风险", "违禁品"],
  });
  assert.equal(multi.length, 3, "最多 3 个方向");
  assert.equal(multi[0].dir, "escape");
  assert.equal(multi[0].primary, true);
  assert.equal(reviewClueRiskTitle({ risk_dir: "escape", risk_label: "越狱风险", risk_dirs: [], risk_labels: [] }), "越狱风险");
  assert.equal(reviewClueRiskTitle({ risk_dir: null, risk_label: null, risk_dirs: [], risk_labels: [] }), "危险");
  assert.equal(reviewClueRiskTitle(null), "未标注方向");
  assert.deepEqual(reviewClueRiskViews(null), []);
  assert.equal(reviewDetailTitle({ kind: "clue", level: null, emotion_label: null, clue: null }), "线索 L— · 未标注方向");
  assert.equal(reviewDetailTitle({ kind: "emotion", level: null, emotion_label: null, clue: null }), "情绪偏离");
});

test("已有复核记录判定：decision/reviewer/reviewed_at/note 任一非空即为已有记录", () => {
  assert.equal(
    reviewHasRecord({ decision: null, note: null, reviewer: null, reviewed_at: null }),
    false,
  );
  assert.equal(reviewHasRecord({ decision: "confirmed", note: null, reviewer: null, reviewed_at: null }), true);
  assert.equal(reviewHasRecord({ decision: null, note: "备注", reviewer: null, reviewed_at: null }), true);
  assert.equal(reviewHasRecord({ decision: null, note: " ", reviewer: null, reviewed_at: null }), false, "空白备注不算记录");
  assert.equal(reviewHasRecord({ decision: null, note: null, reviewer: "screen", reviewed_at: null }), true);
  assert.equal(reviewHasRecord({ decision: null, note: null, reviewer: null, reviewed_at: TS }), true);
});

test("旧复核数据回退（后端 074a52e 口径）：decision=null + reviewer/reviewed_at/note 显示记录、不伪造 decision", () => {
  // 旧 /api/clues/{id}/review 写入 reviewed_by/reviewed_at/review_result：列表项回退字段。
  const oldList = normalizeReviewItem(
    rawClueItem({ status: "confirmed", status_label: "已确认", note: null, reviewer: "screen", reviewed_at: 111 }),
  );
  assert.ok(oldList);
  assert.equal(oldList.status, "confirmed");
  assert.equal(oldList.status_label, "已确认");
  assert.equal(oldList.reviewer, "screen");
  assert.equal(oldList.reviewed_at, 111);
  assert.equal(oldList.note, null);
  const oldClosed = normalizeReviewItem(
    rawClueItem({ status: "false_positive", status_label: "误报", note: "旧备注", reviewer: "900003", reviewed_at: 222 }),
  );
  assert.equal(oldClosed?.note, "旧备注");
  assert.equal(oldClosed?.reviewer, "900003");

  // 详情：review.decision 显式 null（只有 review_record 才有 decision）；reviewer/reviewed_at 仍来自旧字段。
  const oldDetail = normalizeReviewDetail(
    rawDetail({ review: { status: "confirmed", status_label: "已确认", decision: null, note: null, reviewer: "screen", reviewed_at: 111 } }),
  );
  assert.ok(oldDetail);
  assert.equal(oldDetail.review.status, "confirmed");
  assert.equal(oldDetail.review.decision, null, "旧数据无 decision，不得由 status 推导成 confirmed");
  assert.equal(oldDetail.review.reviewer, "screen");
  assert.equal(oldDetail.review.reviewed_at, 111);
  assert.equal(oldDetail.review.note, null);
  assert.equal(reviewHasRecord(oldDetail.review), true, "reviewer/reviewed_at 非空 → 显示已有记录，不预选动作");

  const oldClosedDetail = normalizeReviewDetail(
    rawDetail({ review: { status: "false_positive", status_label: "误报", decision: null, note: "旧备注", reviewer: "900003", reviewed_at: 222 } }),
  );
  assert.equal(oldClosedDetail?.review.status, "false_positive");
  assert.equal(oldClosedDetail?.review.decision, null);
  assert.equal(oldClosedDetail?.review.note, "旧备注");
  assert.equal(oldClosedDetail?.review.reviewer, "900003");
  assert.equal(reviewHasRecord(oldClosedDetail!.review), true);

  // 有 review_record：记录优先。
  const recorded = normalizeReviewDetail(
    rawDetail({ review: { status: "confirmed", status_label: "已确认", decision: "confirmed", note: "新备注", reviewer: "screen", reviewed_at: 333 } }),
  );
  assert.equal(recorded?.review.decision, "confirmed");
  assert.equal(recorded?.review.note, "新备注");
  assert.equal(recorded?.review.reviewer, "screen");
  assert.equal(recorded?.review.reviewed_at, 333);

  // 情绪项无旧字段：无 review_record 时即使关联 L3 线索已复核，顶层 reviewer/note/reviewed_at 仍 null。
  const derivedEmotion = normalizeReviewDetail(
    rawDetail({
      kind: "emotion",
      id: "7052",
      clue: rawClueBlock({ clue_id: "C-000829", level: 3, grade_status: "已复核", review_status: "confirmed", review_status_label: "已确认", push_status: null }),
      review: { status: "confirmed", status_label: "已确认", decision: null, note: null, reviewer: null, reviewed_at: null },
      push: null,
    }),
  );
  assert.equal(derivedEmotion?.review.status, "confirmed");
  assert.equal(derivedEmotion?.review.decision, null);
  assert.equal(derivedEmotion?.review.reviewer, null);
  assert.equal(derivedEmotion?.review.reviewed_at, null);
  assert.equal(derivedEmotion?.clue?.review_status, "confirmed");
  assert.equal(reviewHasRecord(derivedEmotion!.review), false, "仅有效状态派生且无旧字段 → 尚无人工复核记录");
});

test("emotion 与关联 L3 线索状态独立（顶层 recheck vs clue.review_status=pending）；escalated/未知推送防御为无推送", () => {
  const emotionRecheck = normalizeReviewDetail(
    rawDetail({
      kind: "emotion",
      id: "7058",
      clue: rawClueBlock({ clue_id: "C-000829", level: 3, grade_status: "待复核", review_status: "pending", review_status_label: "待复核", push_status: null }),
      review: { status: "recheck", status_label: "待复查", decision: "recheck", note: "需回看监控", reviewer: "screen", reviewed_at: TS },
      push: null,
    }),
  );
  assert.ok(emotionRecheck);
  // 顶层 review = emotion 自己的复核记录（recheck）；clue 块 = 关联 L3 线索自身状态（pending），互不覆盖。
  assert.equal(emotionRecheck.review.status, "recheck");
  assert.equal(emotionRecheck.review.decision, "recheck");
  assert.equal(emotionRecheck.review.note, "需回看监控");
  assert.equal(emotionRecheck.clue?.review_status, "pending");
  assert.equal(emotionRecheck.clue?.grade_status, "待复核");
  assert.equal(emotionRecheck.push, null);

  // 推送枚举：后端已把 escalated 归一为 pending；前端对 escalated/未知防御为 null → 文案「无推送」。
  const escalated = normalizeReviewDetail(
    rawDetail({ clue: rawClueBlock({ push_status: "escalated" }), push: { status: "escalated" } }),
  );
  assert.equal(escalated?.clue?.push_status, null);
  assert.equal(escalated?.push, null);
  assert.equal(reviewPushStatusLabel(escalated?.push?.status ?? escalated?.clue?.push_status), "无推送");
  const unknown = normalizeReviewDetail(
    rawDetail({ clue: rawClueBlock({ push_status: "weird" }), push: { status: "weird" } }),
  );
  assert.equal(unknown?.clue?.push_status, null);
  assert.equal(unknown?.push, null);
  const acked = normalizeReviewDetail(
    rawDetail({ clue: rawClueBlock({ push_status: "acked" }), push: { status: "acked" } }),
  );
  assert.deepEqual(acked?.push, { status: "acked" });
  assert.equal(acked?.clue?.push_status, "acked");
  assert.equal(reviewPushStatusLabel(acked?.push?.status), "已签收");
  const pending = normalizeReviewDetail(
    rawDetail({ clue: rawClueBlock({ push_status: "pending" }), push: { status: "pending" } }),
  );
  assert.equal(reviewPushStatusLabel(pending?.push?.status), "待签收");
});

test("AI 真实形态（review-api 074a52e 口径）：语义可用+批注失败→展示 7B/4B/失败批注；不可用/仅 pending 批注→无 AI", () => {
  // C-000827 形态：semantic=uncertain 可用、committee=real_risk、annotation failed(valid=false, model=x) → available=true，仍展示 AI。
  const c827 = normalizeReviewDetail(
    rawDetail({
      ai: {
        available: true,
        semantic: { label: "uncertain", label_zh: "不确定", model: "qwen2.5-7b-instruct-awq", reason: "语境不足", confidence: 0.41, evidence_quotes: [] },
        committee: { label: "real_risk", label_zh: "实时风险", model: "", model_4b: "qwen2.5-4b", reason: "4B 认为存在现实风险", disagreement: false, risk_dir: "none" },
        annotation: { status: "failed", valid: false, model: "qwen2.5-7b-instruct-awq", reason: "", plan: "", measures: [], level_hint: null },
      },
    }),
  );
  assert.ok(c827?.ai);
  assert.equal(reviewAiHasContent(c827.ai), true);
  assert.equal(reviewAiAvailable(c827.ai), true, "semantic 可用 → 有可用 AI（不显示「无 AI」）");
  assert.equal(c827.ai.semantic?.label_zh, "不确定");
  assert.equal(c827.ai.committee?.label_zh, "实时风险");
  assert.equal(c827.ai.committee?.model, "qwen2.5-4b", "兼容后端 model_4b 字段名");
  assert.equal(c827.ai.committee?.risk_dir, "none");
  assert.equal(c827.ai.annotation?.status_label, "失败");
  assert.equal(c827.ai.annotation?.valid, false);
  assert.equal(c827.ai.annotation?.model, "qwen2.5-7b-instruct-awq");
  assert.equal(c827.ai.annotation?.reason, null, "空串归一为 null，不渲染空理由");
  assert.equal(c827.ai.annotation?.plan, null);
  assert.deepEqual(c827.ai.annotation?.measures, []);
  assert.equal(c827.ai.annotation?.level_hint, null);

  // AI 不可用（semantic=unavailable + ai_unavailable + failed 批注）：available=false → 显示「无 AI 复核/批注」。
  const unavailable = normalizeReviewDetail(
    rawDetail({
      ai: {
        available: false,
        semantic: { label: "unavailable", label_zh: "不可用", model: "", reason: "规则兜底", confidence: null, evidence_quotes: [] },
        committee: null,
        annotation: { status: "failed", valid: false, model: "m", reason: "", plan: "", measures: [], level_hint: null },
      },
    }),
  );
  assert.equal(unavailable?.ai?.available, false);
  assert.equal(reviewAiAvailable(unavailable?.ai), false);
  assert.equal(REVIEW_NO_AI_TEXT, "无 AI 复核/批注");
  // 仅 pending 批注：ai 对象存在但 available=false → 同样按无可用 AI 处理。
  const pendingOnly = normalizeReviewDetail(
    rawDetail({ ai: { available: false, semantic: null, committee: null, annotation: { status: "pending", valid: false, model: "", reason: "", plan: "", measures: [], level_hint: null } } }),
  );
  assert.equal(reviewAiAvailable(pendingOnly?.ai), false);
  // 旧合并卡 C-000704 形态：ai=null → 无 AI。
  const c704 = normalizeReviewDetail(rawDetail({ ai: null }));
  assert.equal(c704?.ai, null);
  assert.equal(reviewAiAvailable(c704?.ai), false);
});

/* ============================== 消息复核入口 ============================== */

test("消息复核入口：仅 review_kind 非空返回；clue 用 review_id 或 clue_id；emotion 用 review_id 或 str(message_id)", () => {
  assert.equal(messageReviewTarget({ message_id: 7001, review_kind: null, review_id: null }), null);
  assert.equal(messageReviewTarget({ message_id: 7001 }), null);
  assert.equal(messageReviewTarget({ message_id: 7001, review_kind: "weird", review_id: "x" }), null);
  assert.deepEqual(
    messageReviewTarget({ message_id: 7054, review_kind: "emotion", review_id: "7054" }),
    { kind: "emotion", id: "7054" },
  );
  assert.deepEqual(
    messageReviewTarget({ message_id: 7054, review_kind: "emotion", review_id: null }),
    { kind: "emotion", id: "7054" },
  );
  assert.deepEqual(
    messageReviewTarget({ message_id: 7054, review_kind: "emotion", review_id: 7054 }),
    { kind: "emotion", id: "7054" },
  );
  assert.deepEqual(
    messageReviewTarget({ message_id: 7010, review_kind: "clue", review_id: "C-000827", clue_id: "C-000827" }),
    { kind: "clue", id: "C-000827" },
  );
  assert.deepEqual(
    messageReviewTarget({ message_id: 7010, review_kind: "clue", review_id: null, clue_id: "C-000827" }),
    { kind: "clue", id: "C-000827" },
  );
  assert.equal(messageReviewTarget({ message_id: 7010, review_kind: "clue", review_id: null, clue_id: null }), null);
});

/* ============================== 树下拉选项 ============================== */

function treeFixture() {
  return [
    {
      area_id: "A-01",
      code: "JQ-01",
      name: "一监区",
      cells: [
        {
          cell_id: "C-07",
          name: "07监室",
          status: "normal",
          inmates: [{ inmate_id: "P-001", inmate_no: "1", name: "张某某", status: "in_custody", risk_level: null }],
        },
      ],
    },
    {
      area_id: "A-02",
      code: "JQ-02",
      name: "二监区",
      cells: [
        {
          cell_id: "C-03",
          name: "03监室",
          status: "normal",
          inmates: [
            { inmate_id: "P-010", inmate_no: "2", name: "李四", status: "in_custody", risk_level: null },
            { inmate_id: "P-011", inmate_no: "3", name: "王五", status: "in_custody", risk_level: null },
          ],
        },
      ],
    },
  ];
}

test("监室/犯人下拉：来自 tree；多监区标签带监区名；选监室后犯人只列该监室", () => {
  const tree = treeFixture();
  assert.deepEqual(reviewCellOptions(tree), [
    { value: "C-07", label: "一监区 · 07监室" },
    { value: "C-03", label: "二监区 · 03监室" },
  ]);
  assert.deepEqual(
    reviewInmateOptions(tree, "C-07").map((option) => option.label),
    ["张某某"],
  );
  assert.deepEqual(
    reviewInmateOptions(tree, "C-03").map((option) => option.label),
    ["李四", "王五"],
  );
  assert.deepEqual(
    reviewInmateOptions(tree, null).map((option) => option.value),
    ["P-001", "P-010", "P-011"],
  );
  assert.deepEqual(reviewCellOptions([]), []);
  assert.deepEqual(reviewInmateOptions([], null), []);
  // 单监区不加前缀。
  assert.deepEqual(reviewCellOptions([tree[0]]), [{ value: "C-07", label: "07监室" }]);
});

/* ============================== 动作短后果 & 机器意见摘要（2026-12-22 改版） ============================== */

function aiSemantic(overrides: Record<string, unknown> = {}): NonNullable<ReviewAi["semantic"]> {
  return {
    label: "real_risk",
    label_zh: "实时风险",
    model: "qwen2.5-7b-instruct-awq",
    reason: "明确威胁",
    confidence: 0.9,
    evidence_quotes: ["杀了你"],
    ...overrides,
  } as NonNullable<ReviewAi["semantic"]>;
}

function aiCommittee(overrides: Record<string, unknown> = {}): NonNullable<ReviewAi["committee"]> {
  return {
    label: "real_risk",
    label_zh: "实时风险",
    model: "qwen2.5-4b",
    reason: "4B 认为存在现实风险",
    disagreement: false,
    risk_dir: "assault",
    ...overrides,
  } as NonNullable<ReviewAi["committee"]>;
}

function aiAnnotation(overrides: Record<string, unknown> = {}): NonNullable<ReviewAi["annotation"]> {
  return {
    status: "ready",
    status_label: "已完成",
    valid: true,
    model: "qwen2.5-7b-instruct-awq",
    reason: "批注理由",
    plan: null,
    measures: [],
    level_hint: null,
    ...overrides,
  } as NonNullable<ReviewAi["annotation"]>;
}

function aiFixture(overrides: Partial<ReviewAi> = {}): ReviewAi {
  return {
    available: true,
    semantic: null,
    committee: null,
    annotation: null,
    ...overrides,
  };
}

function pillOf(
  summary: ReviewMachineSummary,
  key: ReviewMachinePill["key"],
): ReviewMachinePill | undefined {
  return summary.pills.find((pill) => pill.key === key);
}

test("动作短后果（reviewActionShortImpact）：线索确认按推送/等级；误报/待复查；情绪按关联 L3", () => {
  // 线索·确认：pending / escalated 签收推送；其他状态标记已复核。
  assert.equal(reviewActionShortImpact("clue", "confirmed", { level: 2, pushStatus: "pending" }), "维持 L2，并签收推送");
  assert.equal(reviewActionShortImpact("clue", "confirmed", { level: 1, pushStatus: "escalated" }), "维持 L1，并签收推送");
  assert.equal(reviewActionShortImpact("clue", "confirmed", { level: 3, pushStatus: "acked" }), "维持 L3，标记已复核");
  assert.equal(reviewActionShortImpact("clue", "confirmed", { level: 2, pushStatus: "withdrawn" }), "维持 L2，标记已复核");
  assert.equal(reviewActionShortImpact("clue", "confirmed", { level: 2 }), "维持 L2，标记已复核");
  // 空等级用「当前等级」；推送状态大小写/空白容错。
  assert.equal(reviewActionShortImpact("clue", "confirmed", { level: null, pushStatus: "pending" }), "维持当前等级，并签收推送");
  assert.equal(reviewActionShortImpact("clue", "confirmed", { pushStatus: " PENDING " }), "维持当前等级，并签收推送");
  assert.equal(reviewActionShortImpact("clue", "confirmed", {}), "维持当前等级，标记已复核");
  // 线索·误报 / 待复查：等级与推送不影响短后果。
  assert.equal(reviewActionShortImpact("clue", "false_positive", { level: 1, pushStatus: "pending" }), "关闭线索，降为 L3 留档");
  assert.equal(reviewActionShortImpact("clue", "recheck", { level: 1 }), "先不判，稍后再看");
  // 情绪：无关联 L3。
  assert.equal(reviewActionShortImpact("emotion", "confirmed", { linkedClue: false }), "保留记录，维持当前状态");
  assert.equal(reviewActionShortImpact("emotion", "false_positive"), "移出统计");
  assert.equal(reviewActionShortImpact("emotion", "recheck"), "先不判，稍后再看");
  // 情绪：有关联 L3。
  assert.equal(reviewActionShortImpact("emotion", "confirmed", { linkedClue: true }), "保留记录，关联 L3 同步已复核");
  assert.equal(reviewActionShortImpact("emotion", "false_positive", { linkedClue: true }), "移出统计，关联 L3 一并关闭");
  assert.equal(reviewActionShortImpact("emotion", "recheck", { linkedClue: true }), "先不判，稍后再看");
  // 纯函数：不修改 options。
  const options: ReviewActionShortOptions = { level: 2, pushStatus: "pending" };
  reviewActionShortImpact("clue", "confirmed", options);
  assert.deepEqual(options, { level: 2, pushStatus: "pending" });
});

test("机器意见摘要：无 AI / 空壳 / 可用性 false（含仅 failed 批注）→ none + 固定文案", () => {
  const none: ReviewMachineSummary = { tone: "none", text: REVIEW_NO_AI_TEXT, pills: [] };
  assert.deepEqual(reviewMachineSummary(null), none);
  assert.deepEqual(reviewMachineSummary(undefined), none);
  assert.deepEqual(reviewMachineSummary(aiFixture()), none, "空壳 AI 不伪造");
  // 仅 failed 批注且 available=false（review-api 口径）：无可用 AI。
  assert.deepEqual(
    reviewMachineSummary(
      aiFixture({
        available: false,
        annotation: aiAnnotation({ status: "failed", status_label: "失败", valid: false }),
      }),
    ),
    none,
  );
  // 有 semantic 但 available=false：同样不回显。
  assert.deepEqual(
    reviewMachineSummary(
      aiFixture({
        available: false,
        semantic: aiSemantic({ label: "unavailable", label_zh: "不可用" }),
      }),
    ),
    none,
  );
});

test("机器意见摘要：一致/不同由可见结论决定（disagreement=false 仍应不同）；批注失败不改变整体 tone", () => {
  const consistent = reviewMachineSummary(aiFixture({ semantic: aiSemantic(), committee: aiCommittee() }));
  assert.deepEqual(consistent, {
    tone: "consistent",
    text: "机器初判与复核一致：实时风险",
    pills: [
      { key: "semantic", label: "机器初判（7B）", value: "实时风险", tone: "ok" },
      { key: "committee", label: "机器复核（4B）", value: "实时风险", tone: "ok" },
    ],
  });
  // 截图场景：7B=不确定、4B=实时风险、disagreement=false → 必须“结论不同”。
  const different = reviewMachineSummary(
    aiFixture({
      semantic: aiSemantic({ label: "uncertain", label_zh: "不确定" }),
      committee: aiCommittee({ disagreement: false }),
    }),
  );
  assert.equal(different.tone, "different");
  assert.equal(different.text, "机器初判与复核结论不同，请以原声和证据为准");
  assert.deepEqual(pillOf(different, "semantic"), {
    key: "semantic", label: "机器初判（7B）", value: "不确定", tone: "muted",
  });
  assert.deepEqual(pillOf(different, "committee"), {
    key: "committee", label: "机器复核（4B）", value: "实时风险（与初判不同）", tone: "warn",
  });
  // 批注 failed + 7B/4B 不同：整体仍 different（批注不改变整体）；批注 pill 自身 warn。
  const differentWithFailed = reviewMachineSummary(
    aiFixture({
      semantic: aiSemantic({ label: "uncertain", label_zh: "不确定" }),
      committee: aiCommittee(),
      annotation: aiAnnotation({ status: "failed", status_label: "失败", valid: false }),
    }),
  );
  assert.equal(differentWithFailed.tone, "different");
  assert.equal(differentWithFailed.text, "机器初判与复核结论不同，请以原声和证据为准");
  assert.equal(pillOf(differentWithFailed, "annotation")?.value, "失败·未通过引用校验");
  assert.equal(pillOf(differentWithFailed, "annotation")?.tone, "warn");
  // disagreement=true 但两个可见 label 相同：摘要仍一致，仅 4B pill warn。
  const fieldDisagree = reviewMachineSummary(
    aiFixture({ semantic: aiSemantic(), committee: aiCommittee({ disagreement: true }) }),
  );
  assert.equal(fieldDisagree.tone, "consistent");
  assert.equal(fieldDisagree.text, "机器初判与复核一致：实时风险");
  assert.equal(pillOf(fieldDisagree, "committee")?.tone, "warn");
  // 批注 failed 在 7B/4B 一致时也不改变整体 tone。
  const consistentWithFailed = reviewMachineSummary(
    aiFixture({
      semantic: aiSemantic(),
      committee: aiCommittee(),
      annotation: aiAnnotation({ status: "failed", status_label: "失败", valid: false }),
    }),
  );
  assert.equal(consistentWithFailed.tone, "consistent");
  assert.equal(consistentWithFailed.text, "机器初判与复核一致：实时风险");
  assert.equal(pillOf(consistentWithFailed, "annotation")?.value, "失败·未通过引用校验");
  assert.equal(pillOf(consistentWithFailed, "annotation")?.tone, "warn");
});

test("机器意见摘要：仅 4B / 仅 7B / 仅批注 → partial；批注 valid、status_label 缺失与 label 映射", () => {
  const onlyCommittee = reviewMachineSummary(aiFixture({ committee: aiCommittee() }));
  assert.equal(onlyCommittee.tone, "partial");
  assert.equal(onlyCommittee.text, "机器意见不完整，仅供参考");
  assert.deepEqual(onlyCommittee.pills, [
    { key: "committee", label: "机器复核（4B）", value: "实时风险", tone: "ok" },
  ]);
  const onlySemantic = reviewMachineSummary(
    aiFixture({ semantic: aiSemantic({ label: "uncertain", label_zh: "不确定" }) }),
  );
  assert.equal(onlySemantic.tone, "partial");
  assert.equal(onlySemantic.text, "机器意见不完整，仅供参考");
  assert.deepEqual(onlySemantic.pills, [
    { key: "semantic", label: "机器初判（7B）", value: "不确定", tone: "muted" },
  ]);
  // 仅批注（ready + valid=true）→ 可用、partial；引用有效。
  const annotationOnly = reviewMachineSummary(
    aiFixture({ annotation: aiAnnotation({ status: "ready", status_label: "已完成", valid: true }) }),
  );
  assert.equal(annotationOnly.tone, "partial");
  assert.equal(annotationOnly.text, "机器意见不完整，仅供参考");
  assert.deepEqual(annotationOnly.pills, [
    { key: "annotation", label: "机器批注（AI）", value: "已完成·引用有效", tone: "ok" },
  ]);
  // status_label 缺失：回退 reviewAiAnnotationStatusLabel(status)；valid=null 无后缀。
  const noLabel = reviewMachineSummary(
    aiFixture({
      semantic: aiSemantic(),
      committee: aiCommittee(),
      annotation: aiAnnotation({ status: "failed", status_label: "", valid: null }),
    }),
  );
  assert.equal(noLabel.tone, "consistent");
  assert.equal(pillOf(noLabel, "annotation")?.value, "失败");
  assert.equal(pillOf(noLabel, "annotation")?.tone, "warn");
  // label_zh 缺失：用 label 映射（reported → 转述）。
  const mapped = reviewMachineSummary(
    aiFixture({
      semantic: aiSemantic({ label: "reported", label_zh: "" }),
      committee: aiCommittee({ label: "reported", label_zh: "" }),
    }),
  );
  assert.equal(mapped.tone, "consistent");
  assert.equal(mapped.text, "机器初判与复核一致：转述");
  assert.deepEqual(mapped.pills.map((pill) => pill.value), ["转述", "转述"]);
  // 纯函数：不修改入参。
  const input = aiFixture({
    semantic: aiSemantic({ label: "uncertain", label_zh: "不确定" }),
    committee: aiCommittee(),
    annotation: aiAnnotation({ status: "failed", status_label: "失败", valid: false }),
  });
  const snapshot = JSON.parse(JSON.stringify(input));
  reviewMachineSummary(input);
  assert.deepEqual(input, snapshot);
});
