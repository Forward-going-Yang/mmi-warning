/**
 * 单 Audio 实例播放器（8502 合同 §3：单 Audio 实例；切条自动停上一条；失败提示）。
 *
 * - createAudio 只在首次播放时调用一次，之后复用同一个 Audio 元素；
 * - 切到另一条：先 pause 上一条，再换 src 播放；同一键再次点击 = 停止；
 * - play() reject 或 onerror 只触发一次失败回调：再次请求错误体拿可读文案（resolveError），
 *   旧播放的迟到失败（已切走/已停止）用请求序号丢弃，不污染当前状态；
 * - 不直接依赖 DOM：Audio 由调用方注入，node --test 可用假 Audio 锁定行为。
 */

export type AudioKey = string | number;

/** Audio 元素的最小接口（浏览器 HTMLAudioElement 满足；测试注入假对象）。 */
export interface AudioElementLike {
  src: string;
  onended: (() => void) | null;
  onerror: (() => void) | null;
  play(): Promise<void>;
  pause(): void;
}

export interface AudioFailure<K extends AudioKey = AudioKey> {
  key: K;
  text: string;
}

export interface SingleAudioPlayerOptions<K extends AudioKey = AudioKey> {
  createAudio: () => AudioElementLike;
  /** 播放失败后取可读文案（例如请求 JSON 错误体）；失败时退回 fallbackErrorText。 */
  resolveError: (key: K) => Promise<string>;
  /** 播放态/错误态变化回调：playingKey=null 表示停止；error 非空表示失败提示。 */
  onChange?: (playingKey: K | null, error: AudioFailure<K> | null) => void;
  fallbackErrorText?: string;
}

export class SingleAudioPlayer<K extends AudioKey = AudioKey> {
  private readonly opts: SingleAudioPlayerOptions<K>;
  private audio: AudioElementLike | null = null;
  private playingKey: K | null = null;
  /** 当前播放/停止序号：切条、停止、重播都会自增，用于丢弃迟到回调。 */
  private seq = 0;
  /** 已处理过失败的序号：onerror 与 play() reject 只触发一次 resolveError。 */
  private failedSeq = -1;

  constructor(opts: SingleAudioPlayerOptions<K>) {
    this.opts = opts;
  }

  /** 当前正在播放的键（null = 停止）。 */
  get playing(): K | null {
    return this.playingKey;
  }

  /** 已创建的 Audio 实例（未播放过为 null；单测断言“只有一个实例”用）。 */
  get element(): AudioElementLike | null {
    return this.audio;
  }

  /**
   * 点同一键：停止；点另一键：停上一条并播新条。
   * 返回的 Promise 在 play() 启动/失败处理后 resolve（不抛出，错误经 onChange 给出）。
   */
  async toggle(key: K, url: string): Promise<void> {
    if (this.playingKey !== null && this.playingKey === key) {
      this.stop();
      return;
    }
    const audio = this.audio ?? (this.audio = this.opts.createAudio());
    const seq = ++this.seq;
    this.failedSeq = -1;
    audio.onended = () => {
      if (seq !== this.seq) return;
      this.playingKey = null;
      this.emit(null, null);
    };
    audio.onerror = () => {
      this.fail(key, seq);
    };
    // 切条：单实例先暂停上一条，再换 src；不会出现两条同时播放。
    // 首次播放（之前没有播放态）无需冗余 pause；失败后重试同理。
    if (this.playingKey !== null) audio.pause();
    audio.src = url;
    this.playingKey = key;
    this.emit(key, null);
    try {
      await audio.play();
    } catch {
      this.fail(key, seq);
    }
  }

  /** 停止当前音频并清空播放/错误态（切换范围、折叠详情、卸载前调用）。 */
  stop(): void {
    this.seq += 1;
    this.playingKey = null;
    const audio = this.audio;
    if (audio) {
      audio.onended = null;
      audio.onerror = null;
      audio.pause();
    }
    this.emit(null, null);
  }

  /** 卸载：暂停并释放引用（不再触发 onChange）。 */
  dispose(): void {
    this.seq += 1;
    this.playingKey = null;
    const audio = this.audio;
    this.audio = null;
    if (audio) {
      audio.onended = null;
      audio.onerror = null;
      audio.pause();
    }
  }

  private fail(key: K, seq: number): void {
    if (seq !== this.seq || this.failedSeq === seq) return;
    this.failedSeq = seq;
    this.playingKey = null;
    // 先清播放态（喇叭停止高亮），再异步取可读文案；期间若已切条/重播则丢弃。
    this.emit(null, null);
    void this.opts
      .resolveError(key)
      .catch(() => this.opts.fallbackErrorText || "音频播放失败，请重试")
      .then((text) => {
        if (seq !== this.seq) return;
        this.emit(null, { key, text: text || this.opts.fallbackErrorText || "音频播放失败，请重试" });
      });
  }

  private emit(playingKey: K | null, error: AudioFailure<K> | null): void {
    this.opts.onChange?.(playingKey, error);
  }
}
