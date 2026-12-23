/**
 * 大屏采集开关 API 契约测试（W1 采集按钮健壮性，2026-12-19）。
 *
 * 背景：portal 在边缘不可达 / 操作未生效时仍返回 HTTP 200 + {available:false,error}；
 * 前端若把这种响应当成功回填，就会出现“点击了但实际没切换”的假切换。本测试锁定契约：
 * 1) available=false、error、HTTP 非 200、非 JSON 一律 reject（调用方不得更新开关状态）；
 * 2) 只有 available=true 才返回状态，且返回的是服务端状态（POST 后为服务端回读）；
 * 3) toggleCaptureRemote 失败时只给错误、不给可回填状态；
 * 4) 错误文案可直接展示并包含后端原因。
 *
 * 运行（仓库根目录，Node ≥ 22.18 原生类型剥离，无额外依赖）：
 *   node --test web/apps/screen/tests/capture.test.ts
 */
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";

import {
  CaptureError,
  captureErrorMessage,
  fetchCapture,
  parseCaptureState,
  setCapture,
  toggleCaptureRemote,
} from "../src/lib/capture.ts";

type FetchHandler = (input: RequestInfo | URL, init?: RequestInit) => Response | Promise<Response>;

const realFetch = globalThis.fetch;
afterEach(() => {
  globalThis.fetch = realFetch;
});

/** 替换 globalThis.fetch，并记录每次请求的 init（方法/body 断言用）。 */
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

const EDGE_DOWN = {
  enabled: false,
  paused: true,
  available: false,
  error: "边缘不可达：ConnectError",
};

test("POST 返回 HTTP 200 + available=false 必须拒绝，且携带服务端原因（不得回填开关）", async () => {
  const calls = stubFetch(() => jsonResponse(EDGE_DOWN));
  await assert.rejects(
    setCapture(false),
    (error: unknown) => {
      assert.ok(error instanceof CaptureError, "应为 CaptureError");
      assert.match(error.message, /^采集操作未生效：边缘不可达/);
      assert.equal(error.state?.available, false);
      return true;
    },
  );
  assert.equal(calls.length, 1);
  assert.equal(calls[0].method, "POST");
  assert.equal(calls[0].body, JSON.stringify({ enabled: false }));
});

test("POST 成功时以服务端状态为准（即使与请求意图不同也不伪造）", async () => {
  // 请求 resume（enabled=true），服务端回读仍是 paused=true：必须采信服务端。
  stubFetch(() => jsonResponse({ enabled: false, paused: true, available: true, error: null }));
  const state = await setCapture(true);
  assert.deepEqual(state, { enabled: false, paused: true, available: true, error: null });
});

test("POST HTTP 非 200 必须拒绝（错误文案含状态码）", async () => {
  stubFetch(() => jsonResponse({ detail: "boom" }, 500));
  await assert.rejects(setCapture(true), (error: unknown) => {
    assert.ok(error instanceof CaptureError);
    assert.match(error.message, /^采集操作未生效：HTTP 500/);
    return true;
  });
});

test("POST 响应不是 JSON 必须拒绝（不得当作成功）", async () => {
  stubFetch(() => new Response("<html>bad gateway</html>", { status: 502 }));
  await assert.rejects(setCapture(false), (error: unknown) => {
    assert.ok(error instanceof CaptureError);
    assert.match(error.message, /响应不是 JSON/);
    return true;
  });
});

test("GET available=false 必须拒绝（读取失败不得更新 UI 状态）", async () => {
  stubFetch(() => jsonResponse(EDGE_DOWN));
  await assert.rejects(fetchCapture(), (error: unknown) => {
    assert.ok(error instanceof CaptureError);
    assert.match(error.message, /^采集不可用：边缘不可达/);
    return true;
  });
});

test("GET available=true 返回服务端状态", async () => {
  const calls = stubFetch(() => jsonResponse({ enabled: true, paused: false, available: true, error: null }));
  const state = await fetchCapture();
  assert.deepEqual(state, { enabled: true, paused: false, available: true, error: null });
  assert.equal(calls[0].method, undefined);
  assert.equal(calls[0].cache, "no-store");
});

test("available=true 但 error 非空 / enabled 缺失 也必须拒绝（防御脏响应）", async () => {
  stubFetch(() => jsonResponse({ enabled: true, paused: false, available: true, error: "半可用" }));
  await assert.rejects(fetchCapture(), /半可用/);
  stubFetch(() => jsonResponse({ available: true, error: null }));
  await assert.rejects(setCapture(true), /缺少采集状态/);
});

test("网络失败映射为可展示文案（不泄露为成功）", async () => {
  stubFetch(() => Promise.reject(new TypeError("fetch failed")));
  await assert.rejects(fetchCapture(), (error: unknown) => {
    assert.match(captureErrorMessage(error), /^无法连接采集接口：fetch failed/);
    return error instanceof TypeError;
  });
});

test("toggleCaptureRemote：失败只给错误、不给状态；成功给服务端状态", async () => {
  stubFetch(() => jsonResponse(EDGE_DOWN));
  const failed = await toggleCaptureRemote(true);
  assert.deepEqual(failed.ok, false);
  assert.match((failed as { ok: false; error: string }).error, /^采集操作未生效：/);
  assert.equal("state" in failed, false, "失败结果不得携带可回填状态");

  stubFetch(() => jsonResponse({ enabled: false, paused: true, available: true, error: null }));
  const succeeded = await toggleCaptureRemote(false);
  assert.deepEqual(succeeded, {
    ok: true,
    state: { enabled: false, paused: true, available: true, error: null },
  });
});

test("parseCaptureState：归一结构并拒绝无 available 的载荷", () => {
  assert.deepEqual(parseCaptureState({ available: true, enabled: true, paused: false, error: null }), {
    enabled: true,
    paused: false,
    available: true,
    error: null,
  });
  assert.deepEqual(parseCaptureState({ available: false, error: "  " }), {
    enabled: null,
    paused: null,
    available: false,
    error: null,
  });
  assert.equal(parseCaptureState({ enabled: true }), null);
  assert.equal(parseCaptureState("oops"), null);
  assert.equal(parseCaptureState(null), null);
});
