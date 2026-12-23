/**
 * 8502 消息喇叭播放行为契约测试（合同 §3：单 Audio 实例；切条自动停上一条；失败提示）。
 * 用假 Audio + 假错误解析在 Node 下锁定行为（不依赖浏览器/扬声器）。
 * 运行：node --test web/apps/screen/tests/audioPlayer.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";

import {
  SingleAudioPlayer,
  type AudioElementLike,
  type AudioFailure,
  type AudioKey,
} from "../src/lib/audioPlayer.ts";

class FakeAudio implements AudioElementLike {
  src = "";
  onended: (() => void) | null = null;
  onerror: (() => void) | null = null;
  playCalls = 0;
  pauseCalls = 0;
  playImpl: () => Promise<void> = () => Promise.resolve();
  play(): Promise<void> {
    this.playCalls += 1;
    return this.playImpl();
  }
  pause(): void {
    this.pauseCalls += 1;
  }
  fireEnded(): void {
    this.onended?.();
  }
  fireError(): void {
    this.onerror?.();
  }
}

interface Change {
  key: AudioKey | null;
  error: AudioFailure<AudioKey> | null;
}

function setup(options: {
  resolveError?: (key: AudioKey) => Promise<string>;
  configure?: (audio: FakeAudio) => void;
} = {}) {
  const audios: FakeAudio[] = [];
  const changes: Change[] = [];
  const player = new SingleAudioPlayer<AudioKey>({
    createAudio: () => {
      const audio = new FakeAudio();
      options.configure?.(audio);
      audios.push(audio);
      return audio;
    },
    resolveError: options.resolveError ?? (async () => "音频播放失败，请重试"),
    onChange: (key, error) => changes.push({ key, error }),
  });
  return { player, audios, changes };
}

const flush = (): Promise<void> => new Promise((resolve) => setTimeout(resolve, 0));

test("单 Audio 实例：多次播放只创建 1 个 Audio；切条先暂停上一条再播新条", async () => {
  const { player, audios, changes } = setup();
  await player.toggle("m1", "/api/screen/messages/1/audio");
  assert.equal(audios.length, 1);
  const audio = audios[0];
  assert.equal(audio.src, "/api/screen/messages/1/audio");
  assert.equal(audio.playCalls, 1);
  assert.equal(player.playing, "m1");
  assert.deepEqual(changes.at(-1), { key: "m1", error: null });

  await player.toggle("m2", "/api/screen/messages/2/audio");
  assert.equal(audios.length, 1, "必须复用同一个 Audio 实例");
  assert.equal(player.element, audio);
  assert.equal(audio.src, "/api/screen/messages/2/audio");
  assert.equal(audio.playCalls, 2);
  assert.equal(audio.pauseCalls, 1, "切条时先 pause 上一条；首次播放无需冗余 pause");
  assert.equal(player.playing, "m2");
  assert.deepEqual(changes.at(-1), { key: "m2", error: null });
});

test("点同一条喇叭 = 停止；不重新播放，播放态清空", async () => {
  const { player, audios, changes } = setup();
  await player.toggle("m1", "/a");
  const audio = audios[0];
  await player.toggle("m1", "/a");
  assert.equal(audio.playCalls, 1);
  assert.equal(audio.pauseCalls, 1);
  assert.equal(player.playing, null);
  assert.deepEqual(changes.at(-1), { key: null, error: null });
});

test("播放自然结束：onended 清空播放态", async () => {
  const { player, audios, changes } = setup();
  await player.toggle("m1", "/a");
  audios[0].fireEnded();
  assert.equal(player.playing, null);
  assert.deepEqual(changes.at(-1), { key: null, error: null });
});

test("play() 失败：取可读错误文案回调（失败提示），并清空播放态", async () => {
  const { player, changes } = setup({
    configure: (audio) => {
      audio.playImpl = () => Promise.reject(new Error("NotSupportedError"));
    },
    resolveError: async () => "音频已过期（仅保留 7 天）",
  });
  await player.toggle(6475, "/api/screen/messages/6475/audio");
  await flush();
  assert.equal(player.playing, null);
  assert.deepEqual(changes.at(-1), {
    key: null,
    error: { key: 6475, text: "音频已过期（仅保留 7 天）" },
  });
  // 最后一次变化必须是错误态；中途播放态被清空（不会停在“播放中”假象）。
  assert.equal(changes.some((change) => change.key === 6475 && change.error === null), true);
});

test("onerror 与 play() reject 同时发生：只解析一次错误、只提示一次", async () => {
  let resolveCount = 0;
  const { player, changes } = setup({
    configure: (audio) => {
      audio.playImpl = () => {
        audio.fireError();
        return Promise.reject(new Error("network"));
      };
    },
    resolveError: async () => {
      resolveCount += 1;
      return "音频服务暂不可用，请稍后重试";
    },
  });
  await player.toggle("m1", "/a");
  await flush();
  assert.equal(resolveCount, 1, "onerror 与 reject 不得重复请求错误体/重复提示");
  const errors = changes.filter((change) => change.error !== null);
  assert.equal(errors.length, 1);
  assert.deepEqual(errors[0], {
    key: null,
    error: { key: "m1", text: "音频服务暂不可用，请稍后重试" },
  });
});

test("切条后旧播放的迟到失败被丢弃，不污染新播放", async () => {
  let resolveOld: ((text: string) => void) | null = null;
  let attempt = 0;
  const { player, changes } = setup({
    configure: (audio) => {
      audio.playImpl = () => {
        attempt += 1;
        if (attempt === 1) return Promise.reject(new Error("first failed"));
        return Promise.resolve();
      };
    },
    resolveError: (key) => {
      if (key === "m1") {
        return new Promise<string>((resolve) => {
          resolveOld = resolve;
        });
      }
      return Promise.resolve("不应出现");
    },
  });
  await player.toggle("m1", "/a");
  await flush();
  assert.equal(player.playing, null);

  await player.toggle("m2", "/b");
  assert.equal(player.playing, "m2");
  const beforeResolve = changes.length;
  resolveOld?.("旧错误");
  await flush();
  assert.equal(player.playing, "m2");
  assert.equal(changes.length, beforeResolve, "旧失败不得再发 onChange");
  assert.equal(changes.some((change) => change.error?.key === "m1"), false);
});

test("错误解析本身失败时回退默认提示；stop()/dispose() 暂停并阻止后续事件", async () => {
  const { player, audios, changes } = setup({
    configure: (audio) => {
      audio.playImpl = () => Promise.reject(new Error("bad"));
    },
    resolveError: async () => {
      throw new Error("error body unavailable");
    },
  });
  await player.toggle("m1", "/a");
  await flush();
  assert.deepEqual(changes.at(-1), { key: null, error: { key: "m1", text: "音频播放失败，请重试" } });

  const audio = audios[0];
  await player.toggle("m2", "/b");
  await flush();
  assert.equal(player.playing, null);
  const beforeStop = changes.length;
  player.stop();
  assert.equal(player.playing, null);
  assert.equal(changes.length, beforeStop + 1);
  const afterStop = changes.length;
  audio.fireEnded();
  audio.fireError();
  await flush();
  assert.equal(changes.length, afterStop, "stop 后旧事件不得再改状态");

  const pauseBeforeDispose = audio.pauseCalls;
  const duringDispose = changes.length;
  player.dispose();
  assert.equal(player.element, null);
  assert.equal(audio.pauseCalls, pauseBeforeDispose + 1);
  assert.equal(changes.length, duringDispose, "dispose 不回调（组件已卸载）");
  audio.fireEnded();
  audio.fireError();
  assert.equal(changes.length, duringDispose);
});
