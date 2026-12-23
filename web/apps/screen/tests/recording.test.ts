/**
 * 大屏板子录音 API 契约测试（8502 板子录音按钮，2026-12-20）。
 *
 * 锁定契约：
 * 1) 只有 available=true 且 state=on/off/mixed 才返回状态，其它一律 reject（不得回填开关）；
 * 2) POST 成功以服务端回读状态为准；失败只给错误、不给可回填状态；
 * 3) 按钮展示口径：无选中禁用并提示「请选择监室/犯人」；on/mixed/off 文案符合需求；
 * 4) 失败时按钮禁用/显示错误，不伪造 on/off；
 * 5) 请求范围参数（cell_id/inmate_id/device_id）只带非空项。
 *
 * 运行（仓库根目录，Node >= 22.18 原生类型剥离）：
 *   node --test web/apps/screen/tests/recording.test.ts
 */
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";

import {
  ScreenRecordingError,
  fetchScreenRecording,
  nextRecordingEnabled,
  parseScreenRecordingState,
  screenRecordingButtonView,
  screenRecordingErrorMessage,
  setScreenRecording,
  toggleScreenRecordingRemote,
} from "../src/lib/recording.ts";

type FetchHandler = (input: RequestInfo | URL, init?: RequestInit) => Response | Promise<Response>;

const realFetch = globalThis.fetch;
afterEach(() => {
  globalThis.fetch = realFetch;
});

function stubFetch(handler: FetchHandler): RequestInit[] {
  const calls: RequestInit[] = [];
  globalThis.fetch = ((input: RequestInfo | URL, init?: RequestInit) => {
    calls.push(init ?? {});
    return Promise.resolve(handler(input, init));
  }) as typeof fetch;
  return calls;
}

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function board(deviceId: string, recording: boolean | null, ok = true, error: string | null = null) {
  return {
    device_id: deviceId,
    device_sn: "SN-" + deviceId,
    node_id: "cell-07-bed-01",
    ip: "192.168.1.100",
    ok,
    recording,
    error,
  };
}

function payload(overrides: Record<string, unknown> = {}) {
  return {
    ok: true,
    available: true,
    state: "on",
    enabled: true,
    scope: { cell_id: null, inmate_id: "P-001", device_id: null },
    targets: 1,
    boards: [board("DV-008", true)],
    error: null,
    updated_at: 1797747154354,
    ...overrides,
  };
}

const BOARD_DOWN = payload({
  ok: false,
  available: false,
  state: "unknown",
  enabled: null,
  boards: [board("DV-008", null, false, "不可达：ConnectError")],
  error: "SN-DV-008：不可达：ConnectError",
});

test("GET 成功：按选中范围带 cell_id/inmate_id 参数，返回服务端状态", async () => {
  const calls = stubFetch(() => jsonResponse(payload()));
  const state = await fetchScreenRecording({ cellId: "C-M712e39bb", inmateId: "P-001" });
  assert.equal(state.available, true);
  assert.equal(state.state, "on");
  assert.equal(state.enabled, true);
  assert.equal(state.boards[0].deviceId, "DV-008");
  assert.equal(state.targets, 1);
  assert.equal(calls[0].method, undefined);
  assert.equal(calls[0].cache, "no-store");
});

test("GET available=false（板子不可达）必须 reject，且携带真实错误", async () => {
  stubFetch(() => jsonResponse(BOARD_DOWN));
  await assert.rejects(fetchScreenRecording({ inmateId: "P-001" }), (error: unknown) => {
    assert.ok(error instanceof ScreenRecordingError, "应为 ScreenRecordingError");
    assert.match(error.message, /^板子录音不可用：SN-DV-008：不可达/);
    assert.equal(error.state?.available, false);
    return true;
  });
});

test("GET HTTP 非 200 必须 reject（不得当作成功）", async () => {
  stubFetch(() => jsonResponse({ detail: "boom" }, 500));
  await assert.rejects(fetchScreenRecording({ cellId: "C-03" }), (error: unknown) => {
    assert.ok(error instanceof ScreenRecordingError);
    assert.match(error.message, /^板子录音不可用：HTTP 500/);
    return true;
  });
});

test("GET 响应不是 JSON 必须 reject", async () => {
  stubFetch(() => new Response("<html>bad gateway</html>", { status: 502 }));
  await assert.rejects(fetchScreenRecording({ cellId: "C-03" }), /响应不是 JSON/);
});

test("GET state=none（无板子设备）不得当成 off：reject 并给后端原因", async () => {
  stubFetch(() => jsonResponse(payload({
    available: false,
    state: "none",
    enabled: null,
    targets: 0,
    boards: [],
    error: "当前范围未绑定板子设备",
  })));
  await assert.rejects(fetchScreenRecording({ cellId: "C-EMPTY" }), /当前范围未绑定板子设备/);
});

test("POST 成功：body 只带 enabled 与非空范围，以服务端回读状态为准", async () => {
  const calls = stubFetch(() => jsonResponse(payload({ state: "off", enabled: false, boards: [board("DV-008", false)] })));
  const state = await setScreenRecording(false, { cellId: "C-M712e39bb", inmateId: "P-001" });
  assert.equal(calls[0].method, "POST");
  assert.deepEqual(JSON.parse(String(calls[0].body)), {
    enabled: false,
    cell_id: "C-M712e39bb",
    inmate_id: "P-001",
  });
  assert.equal(state.state, "off");
  assert.equal(state.enabled, false);
});

test("POST available=false 必须 reject，调用方不得回填开关", async () => {
  stubFetch(() => jsonResponse(BOARD_DOWN));
  await assert.rejects(setScreenRecording(true, { inmateId: "P-001" }), (error: unknown) => {
    assert.ok(error instanceof ScreenRecordingError);
    assert.match(error.message, /^板子录音操作未生效：/);
    assert.equal(error.state?.available, false);
    return true;
  });
});
test("toggleScreenRecordingRemote：失败只给错误、不给状态；成功给服务端状态", async () => {
  stubFetch(() => jsonResponse(BOARD_DOWN));
  const failed = await toggleScreenRecordingRemote(true, { inmateId: "P-001" });
  assert.equal(failed.ok, false);
  assert.match((failed as { ok: false; error: string }).error, /^板子录音操作未生效：/);
  assert.equal("state" in failed, false, "失败结果不得携带可回填状态");

  stubFetch(() => jsonResponse(payload({ state: "off", enabled: false, boards: [board("DV-008", false)] })));
  const succeeded = await toggleScreenRecordingRemote(false, { inmateId: "P-001" });
  assert.equal(succeeded.ok, true);
  assert.equal((succeeded as { ok: true; state: { state: string } }).state.state, "off");
});

test("网络失败映射为可展示文案（不泄露为成功）", async () => {
  stubFetch(() => Promise.reject(new TypeError("fetch failed")));
  await assert.rejects(fetchScreenRecording({ cellId: "C-03" }), (error: unknown) => {
    assert.match(screenRecordingErrorMessage(error), /^无法连接板子录音接口：fetch failed/);
    return error instanceof TypeError;
  });
});

test("parseScreenRecordingState：归一 boards/targets 并拒绝脏载荷", () => {
  const state = parseScreenRecordingState(payload({ targets: undefined }));
  assert.ok(state !== null);
  assert.equal(state.boards.length, 1);
  assert.equal(state.targets, 1);
  assert.equal(state.boards[0].deviceSn, "SN-DV-008");
  assert.equal(parseScreenRecordingState({ available: true }), null);
  assert.equal(parseScreenRecordingState({ available: "yes", state: "on" }), null);
  assert.equal(parseScreenRecordingState({ available: true, state: "bogus" }), null);
  assert.equal(parseScreenRecordingState("oops"), null);
  assert.equal(parseScreenRecordingState(null), null);
});

test("按钮口径：无选中不渲染（视图退化为 disabled/离线，不展示 technical hint）", () => {
  const view = screenRecordingButtonView({ hasSelection: false, busy: false, state: null, error: null });
  assert.equal(view.disabled, true);
  assert.equal(view.label, "离线");
  assert.equal(view.hint, null);
  assert.equal(view.status, "disabled");
});

test("按钮口径：on/mixed/off 三种文案与点击方向", () => {
  const onState = parseScreenRecordingState(payload())!;
  const on = screenRecordingButtonView({ hasSelection: true, busy: false, state: onState, error: null });
  assert.equal(on.label, "板子录音中");
  assert.equal(on.active, true);
  assert.equal(on.disabled, false);
  assert.equal(nextRecordingEnabled(onState), false);

  const offState = parseScreenRecordingState(payload({ state: "off", enabled: false, boards: [board("DV-008", false)] }))!;
  const off = screenRecordingButtonView({ hasSelection: true, busy: false, state: offState, error: null });
  assert.equal(off.label, "声音启动");
  assert.equal(off.disabled, false);
  assert.equal(nextRecordingEnabled(offState), true);

  const mixedState = parseScreenRecordingState(payload({
    state: "mixed",
    enabled: null,
    boards: [board("DV-008", true), board("DV-014", false)],
    targets: 2,
  }))!;
  const mixed = screenRecordingButtonView({ hasSelection: true, busy: false, state: mixedState, error: null });
  assert.equal(mixed.label, "部分录音中");
  assert.equal(mixed.active, true);
  assert.equal(nextRecordingEnabled(mixedState), false, "部分录音时点击应全部暂停");
});

test("按钮口径：离线/读取失败 -> 只显示“离线”且禁用，不展示技术错误长文案；处理中不伪造 on/off", () => {
  const unknown = screenRecordingButtonView({
    hasSelection: true,
    busy: false,
    state: null,
    error: "SN-DV-008：不可达：ConnectError",
  });
  assert.equal(unknown.disabled, true);
  assert.equal(unknown.active, false);
  // 8502 合同 §3：recordingView.status === 'disabled' 时显示“离线”，且不展示 technical error 长文案。
  assert.equal(unknown.status, "disabled");
  assert.equal(unknown.label, "离线");
  assert.equal(unknown.hint, null);
  assert.doesNotMatch(unknown.title, /ConnectError/);

  // 后端明确 available=false（板子不可达）：同样只显示“离线”。
  const down = screenRecordingButtonView({
    hasSelection: true,
    busy: false,
    state: {
      available: false,
      state: "unknown",
      enabled: null,
      boards: [],
      targets: 0,
      error: "SN-DV-008：不可达：ConnectError",
    },
    error: null,
  });
  assert.equal(down.status, "disabled");
  assert.equal(down.label, "离线");
  assert.equal(down.disabled, true);
  assert.equal(down.hint, null);

  const onState = parseScreenRecordingState(payload())!;
  const busy = screenRecordingButtonView({ hasSelection: true, busy: true, state: onState, error: null });
  assert.equal(busy.disabled, true);
  assert.equal(busy.label, "处理中…");
  assert.equal(busy.active, true);
  assert.equal(busy.status, "on");
});
