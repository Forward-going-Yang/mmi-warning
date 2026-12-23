/**
 * 8502 消息查询/聚焦相关消息契约测试（合同 §2.1 / §2.3 / §3）。
 * 运行：node --test web/apps/screen/tests/screenMessages.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";

import {
  EMPTY_MESSAGES_DATA,
  FIRST_PAGE_LIMIT,
  FOCUS_MESSAGES_LIMIT,
  MORE_PAGE_LIMIT,
  buildScreenMessagesPath,
  messagesScopeKey,
  normalizeScreenMessage,
  parseScreenMessagesPage,
  screenMessagesReducer,
} from "../src/lib/screenMessages.ts";

function rawMessage(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    message_id: 101,
    ts: 1797747000000,
    text: "你等着我今天就杀了你",
    source: "transcript",
    level: 1,
    link_level: 2,
    inmate_id: "P-001",
    inmate_name: "张三",
    clue_id: "C-000725",
    audio_available: true,
    audio_duration_ms: 4200,
    ...overrides,
  };
}

test("聚焦路径：只带 clue_id + limit=100，忽略 levels/before/area/cell/inmate（合同 §2.3）", () => {
  const path = buildScreenMessagesPath(
    {
      clueId: "C-000704",
      areaId: "A-01",
      cellId: "C-07",
      inmateId: "P-001",
      levels: [1, 2],
    },
    FOCUS_MESSAGES_LIMIT,
    { ts: 123, messageId: 9 },
  );
  assert.equal(path, "/api/screen/messages?clue_id=C-000704&limit=100");
  assert.equal(FOCUS_MESSAGES_LIMIT, 100);
  const query = new URLSearchParams(path.split("?")[1]);
  assert.deepEqual([...query.keys()].sort(), ["clue_id", "limit"]);
  assert.equal(query.get("clue_id"), "C-000704");
  assert.equal(query.get("limit"), "100");
});

test("普通路径：保留 area/cell/inmate/levels/before 游标/limit；默认 60/30", () => {
  assert.equal(FIRST_PAGE_LIMIT, 60);
  assert.equal(MORE_PAGE_LIMIT, 30);
  const first = buildScreenMessagesPath(
    { areaId: "A-01", cellId: "C-07", inmateId: "P-001", levels: [1, 3], clueId: null },
    FIRST_PAGE_LIMIT,
    null,
  );
  const q1 = new URLSearchParams(first.split("?")[1]);
  assert.equal(q1.get("area_id"), "A-01");
  assert.equal(q1.get("cell_id"), "C-07");
  assert.equal(q1.get("inmate_id"), "P-001");
  assert.equal(q1.get("levels"), "1,3");
  assert.equal(q1.get("limit"), "60");
  assert.equal(q1.has("before_ts"), false);
  assert.equal(q1.has("clue_id"), false);

  const more = buildScreenMessagesPath(
    { areaId: null, cellId: "C-07", inmateId: null, levels: [], clueId: null },
    MORE_PAGE_LIMIT,
    { ts: 1797746000000, messageId: 77 },
  );
  const q2 = new URLSearchParams(more.split("?")[1]);
  assert.equal(q2.get("cell_id"), "C-07");
  assert.equal(q2.get("before_ts"), "1797746000000");
  assert.equal(q2.get("before_message_id"), "77");
  assert.equal(q2.get("limit"), "30");
  assert.equal(q2.has("levels"), false);
});

test("提示范围标识：聚焦用 clue|<id>，进入/退出/切换线索都会变；普通范围保持原格式", () => {
  assert.equal(messagesScopeKey({ clueId: "C-000704" }), "clue|C-000704");
  assert.notEqual(messagesScopeKey({ clueId: "C-000704" }), messagesScopeKey({ clueId: "C-000725" }));
  assert.notEqual(messagesScopeKey({ clueId: "C-000704" }), messagesScopeKey({}));
  assert.equal(messagesScopeKey({ areaId: "A-01", cellId: "C-07", inmateId: null, levels: [1, 2] }), "A-01|C-07||1,2");
  assert.equal(messagesScopeKey({}), "|||");
});

test("消息音频字段归一（§2.1）：audio_available / audio_duration_ms 防御读取", () => {
  const withAudio = normalizeScreenMessage(rawMessage());
  assert.ok(withAudio);
  assert.equal(withAudio.audio_available, true);
  assert.equal(withAudio.audio_duration_ms, 4200);

  const noAudio = normalizeScreenMessage(rawMessage({ audio_available: false, audio_duration_ms: null }));
  assert.equal(noAudio?.audio_available, false);
  assert.equal(noAudio?.audio_duration_ms, null);

  // 旧后端/缺字段：不得误显示喇叭。
  const legacy = normalizeScreenMessage(
    rawMessage({ audio_available: undefined, audio_duration_ms: undefined, audio_ref: undefined }),
  );
  assert.equal(legacy?.audio_available, false);
  assert.equal(legacy?.audio_duration_ms, null);

  // 兼容 camelCase 与 audio_ref 兜底（有 clip_ref 即有音频）。
  const camel = normalizeScreenMessage(
    rawMessage({ audio_available: undefined, audio_duration_ms: undefined, audioAvailable: true, audioDurationMs: 900 }),
  );
  assert.equal(camel?.audio_available, true);
  assert.equal(camel?.audio_duration_ms, 900);
  const refOnly = normalizeScreenMessage(rawMessage({ audio_available: undefined, audio_ref: "clip-1" }));
  assert.equal(refOnly?.audio_available, true);

  // 脏音频字段不崩。
  const dirty = normalizeScreenMessage(rawMessage({ audio_available: "yes", audio_duration_ms: "4200" }));
  assert.equal(dirty?.audio_available, false);
  assert.equal(dirty?.audio_duration_ms, null);
});

test("聚焦响应：total=返回条数、has_more 强制 false、去重倒序、保留音频字段", () => {
  const page = parseScreenMessagesPage(
    {
      items: [
        rawMessage({ message_id: 1, ts: 1000, audio_available: false, audio_duration_ms: null }),
        rawMessage({ message_id: 2, ts: 3000 }),
        rawMessage({ message_id: 2, ts: 3000 }),
        rawMessage({ message_id: 3, ts: 2000 }),
        rawMessage({ message_id: 4, ts: 4000 }),
        rawMessage({ message_id: 5, ts: 5000 }),
      ],
      total: 5,
      has_more: true,
      next_before_ts: 1000,
      next_before_message_id: 1,
    },
    { focused: true },
  );
  assert.deepEqual(page.items.map((item) => item.message_id), [5, 4, 2, 3, 1]);
  assert.equal(page.total, 5);
  assert.equal(page.hasMore, false, "传 clue_id 时合同要求 has_more=false，前端不翻页");
  assert.equal(page.items.find((item) => item.message_id === 5)?.audio_available, true);
  assert.equal(page.items.find((item) => item.message_id === 1)?.audio_available, false);

  // 合并卡 C-000704：成员消息 clue_id 指向旧 suppressed clue，前端原样保留（不重写）。
  const mergedPage = parseScreenMessagesPage(
    {
      items: [
        rawMessage({ message_id: 6475, clue_id: "C-000699" }),
        rawMessage({ message_id: 6479, clue_id: "C-000703" }),
      ],
      total: 2,
      has_more: false,
      next_before_ts: null,
      next_before_message_id: null,
    },
    { focused: true },
  );
  assert.equal(mergedPage.items.length, 2);
  assert.equal(mergedPage.total, 2);
  assert.equal(mergedPage.hasMore, false);
  // ts 相同时按 message_id DESC（6479 在 6475 前）。
  assert.deepEqual(mergedPage.items.map((item) => item.clue_id), ["C-000703", "C-000699"]);
});

test("聚焦响应缺 total 时用返回条数兜底；普通响应 total 缺失为 0", () => {
  const focused = parseScreenMessagesPage({ items: [rawMessage()], has_more: false }, { focused: true });
  assert.equal(focused.total, 1);
  assert.equal(focused.hasMore, false);
  const normal = parseScreenMessagesPage({ items: [rawMessage()], has_more: false });
  assert.equal(normal.total, 0);
});

test("普通响应：respect has_more；下一页游标由 next_before_* 决定", () => {
  const page = parseScreenMessagesPage({
    items: [rawMessage({ message_id: 10, ts: 1000 }), rawMessage({ message_id: 11, ts: 2000 })],
    total: 120,
    has_more: true,
    next_before_ts: 1000,
    next_before_message_id: 10,
  });
  assert.equal(page.hasMore, true);
  assert.equal(page.total, 120);
  assert.deepEqual(page.next, { ts: 1000, messageId: 10 });
  const last = parseScreenMessagesPage({ items: [rawMessage()], total: 1, has_more: false });
  assert.equal(last.hasMore, false);
});

test("reducer：聚焦态忽略实时合并；普通态实时合并去重并计入 total", () => {
  const focusedState = screenMessagesReducer(EMPTY_MESSAGES_DATA, {
    type: "page",
    mode: "first",
    page: {
      items: [normalizeScreenMessage(rawMessage({ message_id: 6475, ts: 1000 }))!],
      total: 1,
      hasMore: false,
      next: null,
    },
  });
  assert.equal(focusedState.items.length, 1);
  const live = [normalizeScreenMessage(rawMessage({ message_id: 9999, ts: 9000, clue_id: null }))!];
  const afterFocusedLive = screenMessagesReducer(focusedState, { type: "live", messages: live, focused: true });
  assert.equal(afterFocusedLive, focusedState, "聚焦态实时合并必须被忽略（只显示 clue_id 查询结果）");

  const normalState = screenMessagesReducer(
    { ...focusedState },
    { type: "live", messages: live, focused: false },
  );
  assert.deepEqual(normalState.items.map((item) => item.message_id), [9999, 6475]);
  assert.equal(normalState.total, 2);
  // 重复实时消息不再计入。
  const same = screenMessagesReducer(normalState, { type: "live", messages: live, focused: false });
  assert.equal(same, normalState);
});

test("reducer：聚焦首屏 total=返回条数，翻页动作不会把 hasMore 变 true", () => {
  const page = parseScreenMessagesPage(
    { items: [rawMessage({ message_id: 1 }), rawMessage({ message_id: 2 })], total: 2, has_more: false },
    { focused: true },
  );
  const state = screenMessagesReducer(EMPTY_MESSAGES_DATA, { type: "page", page, mode: "first" });
  assert.equal(state.total, 2);
  assert.equal(state.hasMore, false);
  assert.equal(state.items.length, 2);
});

test("消息复核入口字段归一（§1.3）：review_kind 只认 clue/emotion；review_id 兼容数字/字符串；旧后端为 null", () => {
  const clue = normalizeScreenMessage(
    rawMessage({ review_kind: "clue", review_id: "C-000725", clue_id: "C-000725" }),
  );
  assert.equal(clue?.review_kind, "clue");
  assert.equal(clue?.review_id, "C-000725");

  const emotion = normalizeScreenMessage(
    rawMessage({ review_kind: "emotion", review_id: 7054, clue_id: null }),
  );
  assert.equal(emotion?.review_kind, "emotion");
  assert.equal(emotion?.review_id, "7054");

  // 旧后端 / 普通消息：缺字段或 null → review_kind=null（不显示复核按钮）。
  const legacy = normalizeScreenMessage(rawMessage({ review_kind: undefined, review_id: undefined }));
  assert.equal(legacy?.review_kind, null);
  assert.equal(legacy?.review_id, null);
  const explicitNull = normalizeScreenMessage(rawMessage({ review_kind: null, review_id: null }));
  assert.equal(explicitNull?.review_kind, null);
  assert.equal(explicitNull?.review_id, null);

  // 脏值：未知 kind / 非字符串 id → 降级 null，不让大屏崩。
  const dirty = normalizeScreenMessage(
    rawMessage({ review_kind: "other", review_id: "", clue_id: undefined }),
  );
  assert.equal(dirty?.review_kind, null);
  assert.equal(dirty?.review_id, null);

  // 兼容 camelCase。
  const camel = normalizeScreenMessage(
    rawMessage({ review_kind: undefined, reviewKind: "emotion", review_id: undefined, reviewId: 9001 }),
  );
  assert.equal(camel?.review_kind, "emotion");
  assert.equal(camel?.review_id, "9001");
});

test("消息分页/实时合并保留 review 字段（列表项带复核入口）", () => {
  const page = parseScreenMessagesPage({
    items: [
      rawMessage({ message_id: 801, review_kind: "clue", review_id: "C-000725" }),
      rawMessage({ message_id: 802, review_kind: "emotion", review_id: "802", clue_id: null }),
      rawMessage({ message_id: 803, review_kind: null, review_id: null, clue_id: null }),
    ],
    total: 3,
    has_more: false,
  });
  assert.deepEqual(
    page.items.map((item) => [item.message_id, item.review_kind, item.review_id]),
    [
      [803, null, null],
      [802, "emotion", "802"],
      [801, "clue", "C-000725"],
    ],
  );
  const state = screenMessagesReducer(EMPTY_MESSAGES_DATA, { type: "page", page, mode: "first" });
  assert.equal(state.items.find((item) => item.message_id === 801)?.review_kind, "clue");
  assert.equal(state.items.find((item) => item.message_id === 802)?.review_kind, "emotion");
});
