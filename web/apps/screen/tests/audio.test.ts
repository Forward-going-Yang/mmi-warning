/**
 * 8502 音频地址与失败文案契约测试（合同 §2.2 / §3）。
 * 运行：node --test web/apps/screen/tests/audio.test.ts
 */
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";

import {
  audioErrorText,
  audioUrl,
  describeAudioPlaybackError,
  describeMessageAudioError,
  messageAudioUrl,
} from "../src/lib/audio.ts";

type FetchHandler = (input: RequestInfo | URL, init?: RequestInit) => Response | Promise<Response>;
const realFetch = globalThis.fetch;
afterEach(() => {
  globalThis.fetch = realFetch;
});

function stubFetch(handler: FetchHandler): { url: string; init: RequestInit | undefined }[] {
  const calls: { url: string; init: RequestInit | undefined }[] = [];
  globalThis.fetch = ((input: RequestInfo | URL, init?: RequestInit) => {
    calls.push({ url: String(input), init });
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

test("音频地址：消息级 /api/screen/messages/{id}/audio；线索级 /api/clues/{id}/audio（含转义）", () => {
  assert.equal(messageAudioUrl(6475), "/api/screen/messages/6475/audio");
  assert.equal(messageAudioUrl("6479"), "/api/screen/messages/6479/audio");
  assert.equal(messageAudioUrl("a/b"), "/api/screen/messages/a%2Fb/audio");
  assert.equal(audioUrl("C-000725"), "/api/clues/C-000725/audio");
  assert.equal(audioUrl("C 1"), "/api/clues/C%201/audio");
});

test("错误码文案：过期/不可用/无音频分别给出可读提示，未知码回退", () => {
  assert.equal(audioErrorText("E_NO_AUDIO", "x"), "该消息没有音频片段");
  assert.equal(audioErrorText("E_AUDIO_EXPIRED", "x"), "音频已过期（仅保留 7 天）");
  assert.equal(audioErrorText("E_AUDIO_UNAVAILABLE", "x"), "音频服务暂不可用，请稍后重试");
  assert.equal(audioErrorText("E_OTHER", "后端说明"), "后端说明");
});

test("消息音频失败：再请求一次 JSON 错误体并映射（404 E_AUDIO_EXPIRED / 502 E_AUDIO_UNAVAILABLE）", async () => {
  const calls = stubFetch(() =>
    jsonResponse({ error: { code: "E_AUDIO_EXPIRED", message: "clip expired" } }, 404),
  );
  const text = await describeMessageAudioError(6475);
  assert.equal(text, "音频已过期（仅保留 7 天）");
  assert.equal(calls.length, 1);
  assert.equal(calls[0].url, "/api/screen/messages/6475/audio");
  assert.equal(calls[0].init?.cache, "no-store");
  assert.equal((calls[0].init?.headers as Record<string, string>)?.Accept, "application/json");

  stubFetch(() => jsonResponse({ error: { code: "E_AUDIO_UNAVAILABLE", message: "edge down" } }, 502));
  assert.equal(await describeMessageAudioError(6475), "音频服务暂不可用，请稍后重试");
  stubFetch(() => jsonResponse({ error: { code: "E_NO_AUDIO" } }, 404));
  assert.equal(await describeMessageAudioError(6475), "该消息没有音频片段");
});

test("音频失败兜底：无错误码返回 HTTP 文案；非 JSON 返回 HTTP；网络失败返回不可达；200 返回重试", async () => {
  stubFetch(() => jsonResponse({ detail: "boom" }, 404));
  assert.equal(await describeMessageAudioError(1), "音频加载失败（HTTP 404）");

  stubFetch(() => new Response("<html>bad gateway</html>", { status: 502 }));
  assert.equal(await describeAudioPlaybackError("C-000725"), "音频加载失败（HTTP 502）");

  stubFetch(() => jsonResponse({ error: { code: "E_OTHER", message: "后端说明" } }, 500));
  assert.equal(await describeMessageAudioError(1), "后端说明");

  stubFetch(() => Promise.reject(new TypeError("fetch failed")));
  assert.equal(await describeMessageAudioError(1), "音频服务不可达，请检查网络或稍后重试");

  stubFetch(() => new Response("RIFF", { status: 200, headers: { "Content-Type": "audio/wav" } }));
  assert.equal(await describeMessageAudioError(1), "音频播放失败，请重试");
});

test("线索回听失败：请求 /api/clues/{id}/audio 并映射错误码", async () => {
  const calls = stubFetch(() => jsonResponse({ error: { code: "E_AUDIO_NOT_FOUND" } }, 404));
  assert.equal(await describeAudioPlaybackError("C-000725"), "音频不存在或已过期（保留 7 天）");
  assert.equal(calls[0].url, "/api/clues/C-000725/audio");
});
