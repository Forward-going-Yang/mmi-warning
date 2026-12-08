import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Alert,
  App as AntdApp,
  Button,
  Card,
  Col,
  InputNumber,
  Modal,
  Popconfirm,
  Progress,
  Radio,
  Row,
  Select,
  Space,
  Table,
  Tag,
  Tooltip,
  Upload,
} from "antd";
import type { TableColumnsType, UploadProps } from "antd";
import {
  AudioOutlined,
  CheckCircleOutlined,
  DeleteOutlined,
  ExperimentOutlined,
  HddOutlined,
  ReloadOutlined,
  SyncOutlined,
  UploadOutlined,
  WarningOutlined,
} from "@ant-design/icons";
import { ApiError, THEME, formatTs } from "@wscf/shared";
import type { DeviceWithInmate } from "@wscf/shared";
import { PageHeader } from "../components/PageHeader";
import { emptyLocale } from "../components/EmptyState";
import {
  deleteLiveBaseline,
  errorMessage,
  fetchDevices,
  fetchLiveBaselines,
  fetchLiveStatus,
  postLiveBaseline,
  postLiveScore,
  resetLiveSession,
} from "../lib/portal";
import type { LiveLabel, LiveScoreResponse, LiveStatusResponse, LiveStoredRecord } from "../lib/portal";
import { qualityLabel } from "../lib/labels";
import "../styles/live.css";

/**
 * 实时偏离监测。
 *
 * 链路：浏览器麦克风 → WebAudio 连续采集（ScriptProcessor）→ 30ms 帧算 RMS/dB
 *      → 语音活动检测（VAD）自动断句 → 降采样 16k 单声道 → 16bit PCM WAV
 *      → base64 POST /api/emotion/live/{baseline,score} → 后端复用 app.emotion_baseline
 *      计算「相对个人正常基线的偏离」→ 前端大字显示 亢奋 / 低落 / 正常。
 *
 * 约定：
 * - 不再固定 4 秒切片：一直录，连续超过阈值约 200ms 起录；有声继续，连续安静 5 秒断句；
 *   保留起录前 0.5 秒回听，单句最短 1 秒、最长 30 秒（到 30 秒在最后 2 秒的能量低点强制收尾）；
 * - 基线 = 个人正常说话的声音（target 句，每句一个 VAD 段），只做偏离提示，不做情绪分类、不自动报警；
 * - 校准与监测都按「句」串行发送（上一段返回后再发下一段），避免并发；
 * - 文案固定「仅供参考，需人工复核」；
 * - 非安全上下文（http + 局域网 IP）浏览器会禁止麦克风，页面给出替代方案与「上传 WAV 测试」。
 */

const TARGET_SAMPLE_RATE = 16000;
const DEFAULT_BASELINE_TARGET = 5;
const MAX_HISTORY = 20;
const MAX_QUEUE = 2;
const SESSION_STORAGE_KEY = "wscf.portal.live.session";
const SESSION_ID_RE = /^[A-Za-z0-9_-]{8,64}$/;
const DEVICE_STORAGE_KEY = "wscf.portal.live.device";
const VAD_STORAGE_KEY = "wscf.portal.live.vad.threshold";

/* ---------------- 连续 VAD 参数（用户口径：不要 4 秒切片） ---------------- */
/** 电平分析帧长：30ms 一帧算 RMS/dBFS。 */
const VAD_FRAME_MS = 30;
/** 起录阈值默认 -38 dBFS，UI 可调。 */
const VAD_DEFAULT_THRESHOLD_DB = -38;
const VAD_THRESHOLD_MIN_DB = -70;
const VAD_THRESHOLD_MAX_DB = -10;
/** 连续超过阈值多久开始录（避免碰响/咳嗽触发）。 */
const VAD_START_MS = 200;
/** 连续安静多久断句（用户口径：安静 5 秒断开）。 */
const VAD_SILENCE_HANGOVER_MS = 5000;
/** 起录时回听多久（用户口径：前面回听 0.5 秒；内部再留 200ms 起录判定窗，保证句首前 0.5 秒完整）。 */
const VAD_PREROLL_MS = 500;
/** 断句时保留最后一个有声帧之后多久（把 5 秒静音尾巴裁掉）。 */
const VAD_POSTROLL_MS = 500;
/** 单句最短「有效人声」时长（阈值以上的帧累计），不足则丢弃不上传。 */
const VAD_MIN_SEGMENT_MS = 1000;
/** 单句安全上限（用户口径：可超过 15 秒，上限 30 秒）。 */
const VAD_MAX_SEGMENT_MS = 30000;
/** 到达上限时，在最后这段时间里找能量低点断开，避免切在字中间。 */
const VAD_MAX_CUT_SEARCH_MS = 2000;
/** 电平/状态回调节流：约 4 次/秒（8 帧），避免每帧触发 React 重渲染。 */
const VAD_METER_INTERVAL_FRAMES = 8;

/** 设备 → 基线 key：优先 node_id，其次 ip_address，最后 device_id（与后端/流水线一致）。 */
function deviceNodeKey(device: DeviceWithInmate): string {
  return (device.node_id || "").trim() || (device.ip_address || "").trim() || device.device_id;
}

/** 下拉选项文案：设备号 · 名称 · node_key（有绑定罪犯时附姓名）。 */
function deviceOptionLabel(device: DeviceWithInmate): string {
  const parts = [device.device_sn];
  if (device.name && device.name !== device.device_sn) parts.push(device.name);
  parts.push(deviceNodeKey(device));
  const text = parts.join(" · ");
  return device.inmate_name ? text + "（" + device.inmate_name + "）" : text;
}

function loadStoredDeviceKey(): string {
  try {
    return (window.localStorage.getItem(DEVICE_STORAGE_KEY) || "").trim();
  } catch {
    return "";
  }
}

function persistDeviceKey(key: string): void {
  try {
    if (key) window.localStorage.setItem(DEVICE_STORAGE_KEY, key);
    else window.localStorage.removeItem(DEVICE_STORAGE_KEY);
  } catch {
    // localStorage 不可用时忽略
  }
}

function qualityText(quality: string | null | undefined): string {
  switch (quality) {
    case "ok":
      return "合格";
    case "insufficient":
      return "样本不足";
    case "collecting":
      return "采集中";
    case "empty":
      return "空";
    default:
      return quality || "未知";
  }
}

/** 已保存基线列表的本地合并（同一 key 覆盖，保留首次 created_at）。 */
function mergeStoredRecord(records: LiveStoredRecord[], record: LiveStoredRecord): LiveStoredRecord[] {
  const index = records.findIndex((item) => item.key === record.key);
  if (index < 0) return [record, ...records];
  const next = records.slice();
  next[index] = {
    ...next[index],
    ...record,
    created_at: next[index].created_at ?? record.created_at,
  };
  return next;
}

const LABEL_CLASS: Record<LiveLabel, string> = {
  亢奋: "high",
  低落: "low",
  正常: "normal",
};

const LEVEL_TEXT: Record<string, string> = {
  normal: "正常范围",
  warn: "轻度偏离",
  alarm: "显著偏离",
  invalid: "无效",
};

/** 特征名 → 展示名（与 app/emotion_baseline.py 的 FEATURE_NAMES 对应）。 */
const FEATURE_LABELS: Record<string, string> = {
  duration_s: "时长",
  voiced_ratio: "有声占比",
  pause_ratio: "停顿占比",
  rms_db_mean: "平均响度",
  rms_db_std: "响度波动",
  peak_db: "峰值电平",
  clipping_ratio: "削波占比",
  f0_median: "F0 中位数",
  f0_iqr: "F0 起伏",
  f0_std: "F0 标准差",
  syllable_rate: "音节速率",
  spectral_centroid_mean: "谱质心",
  char_rate: "字速率",
};

interface HistoryRow {
  key: string;
  ts: number;
  label: LiveLabel;
  deviation: number | null;
  direction: number | null;
  level: string | null;
}

type Mode = "idle" | "calibrating" | "monitoring";

/** VAD 状态文案：正在听 / 正在录第 N 句 / 等待声音。 */
function vadStatusText(vad: VadMeter, mode: Mode): string {
  if (mode === "idle" || vad.phase === "idle") {
    if (mode === "idle") return "未采集（点击下方按钮开始）";
    return "正在听 · 等待声音";
  }
  const seconds = (vad.durationMs / 1000).toFixed(1);
  if (vad.phase === "recording") {
    return "正在录第 " + vad.sentence + " 句 · 已录 " + seconds + "s";
  }
  return "正在听 · 等待声音" + (vad.sentence > 0 ? "（下一句第 " + (vad.sentence + 1) + " 句）" : "");
}

/* ============================== 会话 id ============================== */

function randomHex(length: number): string {
  const bytes = new Uint8Array(length);
  const cryptoObj = globalThis.crypto;
  if (cryptoObj && typeof cryptoObj.getRandomValues === "function") {
    cryptoObj.getRandomValues(bytes);
  } else {
    for (let index = 0; index < bytes.length; index += 1) bytes[index] = Math.floor(Math.random() * 256);
  }
  return Array.from(bytes, (value) => value.toString(16).padStart(2, "0")).join("");
}

/** 生成会话 id：优先 crypto.randomUUID（安全上下文），非安全上下文回退随机 hex。 */
function newSessionId(): string {
  const cryptoObj = globalThis.crypto;
  if (cryptoObj && typeof cryptoObj.randomUUID === "function") return cryptoObj.randomUUID();
  return "live-" + Date.now().toString(36) + randomHex(12);
}

function loadSessionId(): string {
  try {
    const saved = window.sessionStorage.getItem(SESSION_STORAGE_KEY);
    if (saved && SESSION_ID_RE.test(saved)) return saved;
  } catch {
    // sessionStorage 不可用时忽略
  }
  const created = newSessionId();
  try {
    window.sessionStorage.setItem(SESSION_STORAGE_KEY, created);
  } catch {
    // ignore
  }
  return created;
}

/* ============================== 音频工具 ============================== */

/** 浏览器端降采样到 16k（线性插值；后端也会统一重采样，这里先降以减少传输量）。 */
function resampleTo16k(input: Float32Array, sourceRate: number): Float32Array {
  if (sourceRate === TARGET_SAMPLE_RATE || input.length === 0) return input;
  const ratio = TARGET_SAMPLE_RATE / sourceRate;
  const outputLength = Math.max(1, Math.round(input.length * ratio));
  const output = new Float32Array(outputLength);
  const lastIndex = input.length - 1;
  for (let index = 0; index < outputLength; index += 1) {
    const position = index / ratio;
    const left = Math.min(Math.floor(position), lastIndex);
    const right = Math.min(left + 1, lastIndex);
    const fraction = position - left;
    output[index] = input[left] * (1 - fraction) + input[right] * fraction;
  }
  return output;
}

/** 16k / 单声道 / 16bit PCM → 标准 44 字节 WAV 头 + PCM 数据。 */
function encodeWav16kMono(samples: Float32Array): ArrayBuffer {
  const buffer = new ArrayBuffer(44 + samples.length * 2);
  const view = new DataView(buffer);
  const writeText = (offset: number, text: string) => {
    for (let index = 0; index < text.length; index += 1) view.setUint8(offset + index, text.charCodeAt(index));
  };
  writeText(0, "RIFF");
  view.setUint32(4, 36 + samples.length * 2, true);
  writeText(8, "WAVE");
  writeText(12, "fmt ");
  view.setUint32(16, 16, true); // fmt chunk size
  view.setUint16(20, 1, true); // PCM
  view.setUint16(22, 1, true); // mono
  view.setUint32(24, TARGET_SAMPLE_RATE, true);
  view.setUint32(28, TARGET_SAMPLE_RATE * 2, true); // byte rate
  view.setUint16(32, 2, true); // block align
  view.setUint16(34, 16, true); // bits per sample
  writeText(36, "data");
  view.setUint32(40, samples.length * 2, true);
  let offset = 44;
  for (let index = 0; index < samples.length; index += 1, offset += 2) {
    const sample = Math.max(-1, Math.min(1, samples[index]));
    view.setInt16(offset, sample < 0 ? sample * 0x8000 : sample * 0x7fff, true);
  }
  return buffer;
}

/** Uint8Array → base64（分块拼接，避免大数组展开导致栈溢出）。 */
function bytesToBase64(bytes: Uint8Array): string {
  let binary = "";
  const chunkSize = 0x2000;
  for (let index = 0; index < bytes.length; index += chunkSize) {
    binary += String.fromCharCode(...bytes.subarray(index, index + chunkSize));
  }
  return window.btoa(binary);
}

function formatSigned(value: number | null | undefined, digits = 2): string {
  if (value === null || value === undefined || Number.isNaN(value)) return "-";
  return (value >= 0 ? "+" : "") + value.toFixed(digits);
}

function micErrorMessage(error: unknown): string {
  if (error instanceof DOMException) {
    switch (error.name) {
      case "NotAllowedError":
        return "麦克风权限被拒绝。请点击地址栏的权限图标允许麦克风后重试。";
      case "NotFoundError":
        return "没有找到可用的麦克风设备（请检查是否接入麦克风）。";
      case "NotReadableError":
        return "麦克风被其他程序占用或硬件不可用（请关闭其他录音程序后重试）。";
      case "OverconstrainedError":
        return "当前麦克风不支持所需的采集参数。";
      case "SecurityError":
        return "浏览器因安全上下文限制阻止了麦克风采集（需要 HTTPS 或 localhost）。";
      default:
        return "麦克风启动失败：" + error.name + " " + error.message;
    }
  }
  if (error instanceof Error) return error.message;
  return "麦克风启动失败，请检查权限与安全上下文。";
}

/* ============================== 连续 VAD 采集 ============================== */

type VadPhase = "idle" | "listening" | "recording";

/** 采集器推送给页面的实时状态（约 4Hz，避免每帧都触发 React 重渲染）。 */
interface VadMeter {
  phase: VadPhase;
  /** recording 时为正在录制的句号；listening 时为已开始采集的句数。 */
  sentence: number;
  /** 当前段已录制时长（毫秒；listening 为 0）。 */
  durationMs: number;
  /** 当前 30ms 帧的 RMS 电平（dBFS，极小值用 -160 表示静音）。 */
  db: number;
}

interface VadCallbacks {
  /** 一句话结束（静音 5 秒 / 30 秒强制收尾）且通过最短 1 秒门限。 */
  onSegment: (wavBase64: string, durationSeconds: number, sentence: number) => void;
  /** 段落有效人声短于 1 秒（多为一声音响 / 咳嗽），已丢弃、不上传。 */
  onTooShort: (voicedSeconds: number, sentence: number) => void;
  /** 实时电平 / 状态（节流到约 4Hz）。 */
  onMeter: (meter: VadMeter) => void;
}

interface VadOptions {
  thresholdDb: number;
}

interface AudioContextWindow extends Window {
  webkitAudioContext?: typeof AudioContext;
}

/** 把任意值夹到可调阈值范围；非法值回退默认 -38 dBFS。 */
function clampThresholdDb(value: number): number {
  if (!Number.isFinite(value)) return VAD_DEFAULT_THRESHOLD_DB;
  return Math.min(VAD_THRESHOLD_MAX_DB, Math.max(VAD_THRESHOLD_MIN_DB, value));
}

function loadStoredVadThreshold(): number {
  try {
    const raw = window.localStorage.getItem(VAD_STORAGE_KEY);
    const parsed = raw === null ? Number.NaN : Number(raw);
    return Number.isFinite(parsed) ? clampThresholdDb(parsed) : VAD_DEFAULT_THRESHOLD_DB;
  } catch {
    return VAD_DEFAULT_THRESHOLD_DB;
  }
}

function persistVadThreshold(value: number): void {
  try {
    window.localStorage.setItem(VAD_STORAGE_KEY, String(value));
  } catch {
    // localStorage 不可用时忽略
  }
}

/** 30ms 帧的 RMS → dBFS（0 dBFS = 满幅；低于 1e-8 视为静音）。 */
function frameLevelDb(samples: Float32Array): number {
  let sum = 0;
  for (let index = 0; index < samples.length; index += 1) {
    sum += samples[index] * samples[index];
  }
  const rms = Math.sqrt(sum / Math.max(1, samples.length));
  if (rms <= 1e-8) return -160;
  return 20 * Math.log10(rms);
}

/**
 * 连续采集 + VAD 自动断句（替代固定 4 秒切片）。
 *
 * 状态机：
 * - idle/listening：每 30ms 帧算 dBFS；低于阈值只保留最近 0.5 秒回听缓冲；
 *   连续超过阈值约 200ms 进入 recording（起录时把回听缓冲一起带上）；
 * - recording：有声音继续录；连续安静 5 秒断句；满 30 秒时在最后 2 秒找能量最低的帧，
 *   从该低点断开强制收尾；断句时把最后一个有声帧之后的静音裁到 0.5 秒；
 * - 断句后 16k 单声道 PCM WAV → base64 交给页面；不足 1 秒的段直接丢弃。
 */
class ContinuousVadRecorder {
  private stream: MediaStream | null = null;
  private context: AudioContext | null = null;
  private source: MediaStreamAudioSourceNode | null = null;
  private processor: ScriptProcessorNode | null = null;
  private mute: GainNode | null = null;
  private stopped = false;

  private sampleRate = TARGET_SAMPLE_RATE;
  private frameSamples = Math.max(1, Math.round(TARGET_SAMPLE_RATE * (VAD_FRAME_MS / 1000)));
  private frameBuffer = new Float32Array(this.frameSamples);
  private frameOffset = 0;
  private frameDurationSec = VAD_FRAME_MS / 1000;
  private thresholdDb: number;

  private frameCounter = 0;
  private phase: VadPhase = "idle";
  private voicedRunFrames = 0;
  private sentenceCount = 0;
  private lastVoicedFrame = 0;
  private segmentFrames: Float32Array[] = [];
  private segmentDbs: number[] = [];
  private preRollFrames: Float32Array[] = [];
  private preRollDbs: number[] = [];
  private preRollFrameCount = 23;
  private postRollFrameCount = 17;
  private searchFrameCount = 67;
  private lastMeterFrame = -VAD_METER_INTERVAL_FRAMES;
  private lastDb = -160;

  constructor(
    private readonly callbacks: VadCallbacks,
    options: VadOptions,
  ) {
    this.thresholdDb = clampThresholdDb(options.thresholdDb);
  }

  async start(): Promise<void> {
    if (!navigator.mediaDevices || typeof navigator.mediaDevices.getUserMedia !== "function") {
      throw new Error("当前浏览器不支持麦克风采集（需要 getUserMedia，且页面必须在安全上下文中）。");
    }
    const stream = await navigator.mediaDevices.getUserMedia({
      audio: {
        channelCount: 1,
        echoCancellation: false,
        noiseSuppression: false,
        autoGainControl: false,
      },
    });
    const scope = window as AudioContextWindow;
    const AudioContextCtor = window.AudioContext || scope.webkitAudioContext;
    if (!AudioContextCtor) {
      stream.getTracks().forEach((track) => track.stop());
      throw new Error("当前浏览器不支持 Web Audio API。");
    }
    const context = new AudioContextCtor();
    if (context.state === "suspended") {
      try {
        await context.resume();
      } catch {
        // 忽略：createScriptProcessor 仍可能工作
      }
    }
    if (typeof context.createScriptProcessor !== "function") {
      stream.getTracks().forEach((track) => track.stop());
      void context.close().catch(() => undefined);
      throw new Error("当前浏览器不支持 ScriptProcessor 音频采集。");
    }

    this.stream = stream;
    this.context = context;
    this.sampleRate = context.sampleRate || TARGET_SAMPLE_RATE;
    this.frameSamples = Math.max(1, Math.round(this.sampleRate * (VAD_FRAME_MS / 1000)));
    this.frameDurationSec = this.frameSamples / this.sampleRate;
    this.frameBuffer = new Float32Array(this.frameSamples);
    this.frameOffset = 0;
    // 回听缓冲 = 0.5s（句首之前）+ 200ms（起录判定窗），起录时一起带上。
    this.preRollFrameCount = Math.max(
      1,
      Math.round((VAD_PREROLL_MS + VAD_START_MS) / 1000 / this.frameDurationSec),
    );
    this.postRollFrameCount = Math.max(1, Math.round(VAD_POSTROLL_MS / 1000 / this.frameDurationSec));
    this.searchFrameCount = Math.max(1, Math.round(VAD_MAX_CUT_SEARCH_MS / 1000 / this.frameDurationSec));

    const source = context.createMediaStreamSource(stream);
    // 1024 帧 ≈ 21ms@48k：每个 30ms 分析帧由 1~2 次回调拼成，既保证 30ms 粒度又不断音。
    const processor = context.createScriptProcessor(1024, 1, 1);
    const mute = context.createGain();
    mute.gain.value = 0; // 仅用于让 processor 持续触发，不播回扬声器（避免啸叫）

    processor.onaudioprocess = (event: AudioProcessingEvent) => {
      if (this.stopped) return;
      const input = event.inputBuffer.getChannelData(0);
      let read = 0;
      while (read < input.length) {
        const need = this.frameSamples - this.frameOffset;
        const take = Math.min(need, input.length - read);
        this.frameBuffer.set(input.subarray(read, read + take), this.frameOffset);
        this.frameOffset += take;
        read += take;
        if (this.frameOffset >= this.frameSamples) {
          const frame = this.frameBuffer.slice();
          this.frameOffset = 0;
          this.processFrame(frame);
          if (this.stopped) return;
        }
      }
    };

    source.connect(processor);
    processor.connect(mute);
    mute.connect(context.destination);
    this.source = source;
    this.processor = processor;
    this.mute = mute;
  }

  /** 运行中调整起录阈值（dBFS），下一帧立即生效。 */
  setThresholdDb(value: number): void {
    this.thresholdDb = clampThresholdDb(value);
  }

  stop(): void {
    if (this.stopped) return;
    this.stopped = true;
    const { stream, context, source, processor, mute } = this;
    this.stream = null;
    this.context = null;
    this.source = null;
    this.processor = null;
    this.mute = null;
    this.segmentFrames = [];
    this.segmentDbs = [];
    this.preRollFrames = [];
    this.preRollDbs = [];
    if (processor) {
      processor.onaudioprocess = null;
      try {
        processor.disconnect();
      } catch {
        // ignore
      }
    }
    if (source) {
      try {
        source.disconnect();
      } catch {
        // ignore
      }
    }
    if (mute) {
      try {
        mute.disconnect();
      } catch {
        // ignore
      }
    }
    if (stream) stream.getTracks().forEach((track) => track.stop());
    if (context) void context.close().catch(() => undefined);
  }

  /* ---------------------- 帧级状态机 ---------------------- */

  private processFrame(frame: Float32Array): void {
    const db = frameLevelDb(frame);
    this.lastDb = db;
    this.frameCounter += 1;
    const voiced = db >= this.thresholdDb;

    if (this.phase === "idle") {
      // 等待声音：保留最近 0.5s + 起录判定窗，作为起录时的回听。
      this.preRollFrames.push(frame);
      this.preRollDbs.push(db);
      while (this.preRollFrames.length > this.preRollFrameCount) {
        this.preRollFrames.shift();
        this.preRollDbs.shift();
      }
      if (voiced) {
        this.voicedRunFrames += 1;
        if (this.voicedRunFrames * this.frameDurationSec * 1000 + 1e-6 >= VAD_START_MS) {
          this.beginSegment(db);
        }
      } else {
        this.voicedRunFrames = 0;
      }
    } else {
      this.segmentFrames.push(frame);
      this.segmentDbs.push(db);
      if (voiced) this.lastVoicedFrame = this.frameCounter;
      const segmentMs = this.segmentFrames.length * this.frameDurationSec * 1000;
      const silenceMs = (this.frameCounter - this.lastVoicedFrame) * this.frameDurationSec * 1000;
      if (silenceMs + 1e-6 >= VAD_SILENCE_HANGOVER_MS) {
        this.finishSegment();
        return;
      }
      if (segmentMs + 1e-6 >= VAD_MAX_SEGMENT_MS) {
        this.forceFinishSegment();
        return;
      }
    }
    this.emitMeter(false, db);
  }

  /** 持续有声达到 200ms：把回听缓冲 + 当前有声帧转为一段，进入 recording。 */
  private beginSegment(db: number): void {
    this.phase = "recording";
    this.sentenceCount += 1;
    this.segmentFrames = this.preRollFrames.slice();
    this.segmentDbs = this.preRollDbs.slice();
    this.preRollFrames = [];
    this.preRollDbs = [];
    this.voicedRunFrames = 0;
    this.lastVoicedFrame = this.frameCounter;
    this.emitMeter(true, db);
  }

  /** 连续安静 5 秒：正常断句（尾部静音裁到 0.5 秒）。 */
  private finishSegment(): void {
    const sentence = this.sentenceCount;
    const trailingFrames = this.frameCounter - this.lastVoicedFrame;
    const cutFrames = Math.max(0, trailingFrames - this.postRollFrameCount);
    const end = Math.max(1, this.segmentFrames.length - cutFrames);
    const frames = this.segmentFrames.slice(0, end);
    this.keepTailAsPreRoll();
    this.resetSegment();
    this.deliver(frames, sentence);
    this.emitMeter(true);
  }

  /** 满 30 秒：在最后 2 秒找能量最低帧，从低点断开，避免切在字中间。 */
  private forceFinishSegment(): void {
    const sentence = this.sentenceCount;
    const total = this.segmentFrames.length;
    const searchFrames = Math.min(total, Math.max(1, this.searchFrameCount));
    const searchStart = total - searchFrames;
    let cutIndex = Math.max(1, searchStart);
    let minDb = Number.POSITIVE_INFINITY;
    for (let index = searchStart; index < total; index += 1) {
      const value = this.segmentDbs[index];
      if (value < minDb) {
        minDb = value;
        cutIndex = index;
      }
    }
    // 最后 2 秒全都在阈值以上（没有能量低点）时硬切在 30 秒，不为了找低点提前砍掉 2 秒。
    if (minDb >= this.thresholdDb) cutIndex = total;
    const frames = this.segmentFrames.slice(0, Math.max(1, cutIndex));
    this.keepTailAsPreRoll();
    this.resetSegment();
    this.deliver(frames, sentence);
    this.emitMeter(true);
  }

  /** 断句后把回听窗口留给下一句（避免下一句开头丢字）。 */
  private keepTailAsPreRoll(): void {
    this.preRollFrames = this.segmentFrames.slice(-this.preRollFrameCount);
    this.preRollDbs = this.segmentDbs.slice(-this.preRollFrameCount);
  }

  private resetSegment(): void {
    this.phase = "idle";
    this.voicedRunFrames = 0;
    this.lastVoicedFrame = 0;
    this.segmentFrames = [];
    this.segmentDbs = [];
  }

  /** 拼接 → 降采样 16k → 最短有效人声门控（≥1 秒）→ WAV/base64 回调。 */
  private deliver(frames: Float32Array[], sentence: number): void {
    if (frames.length === 0) return;
    let length = 0;
    let voicedFrames = 0;
    for (const frame of frames) {
      length += frame.length;
      if (frameLevelDb(frame) >= this.thresholdDb) voicedFrames += 1;
    }
    const voicedSeconds = voicedFrames * this.frameDurationSec;
    const merged = new Float32Array(length);
    let offset = 0;
    for (const frame of frames) {
      merged.set(frame, offset);
      offset += frame.length;
    }
    if (voicedSeconds * 1000 + 1e-6 < VAD_MIN_SEGMENT_MS) {
      this.callbacks.onTooShort(voicedSeconds, sentence);
      return;
    }
    const samples16k = resampleTo16k(merged, this.sampleRate);
    const durationSeconds = samples16k.length / TARGET_SAMPLE_RATE;
    const wav = encodeWav16kMono(samples16k);
    this.callbacks.onSegment(bytesToBase64(new Uint8Array(wav)), durationSeconds, sentence);
  }

  private emitMeter(force: boolean, db: number = this.lastDb): void {
    if (!force && this.frameCounter - this.lastMeterFrame < VAD_METER_INTERVAL_FRAMES) return;
    this.lastMeterFrame = this.frameCounter;
    this.callbacks.onMeter({
      phase: this.phase,
      sentence: this.sentenceCount,
      durationMs: this.phase === "recording" ? this.segmentFrames.length * this.frameDurationSec * 1000 : 0,
      db,
    });
  }
}

/* ============================== 页面 ============================== */

export function EmotionLivePage() {
  const { message } = AntdApp.useApp();
  const [sessionId] = useState<string>(() => loadSessionId());
  const [mode, setMode] = useState<Mode>("idle");
  const [target, setTarget] = useState(DEFAULT_BASELINE_TARGET);
  const [sampleCount, setSampleCount] = useState(0);
  const [ready, setReady] = useState(false);
  const [quality, setQuality] = useState("empty");
  const [baselineNote, setBaselineNote] = useState("");
  const [latest, setLatest] = useState<LiveScoreResponse | null>(null);
  const [history, setHistory] = useState<HistoryRow[]>([]);
  const [segmentsSent, setSegmentsSent] = useState(0);
  const [unusableCount, setUnusableCount] = useState(0);
  const [unusableNote, setUnusableNote] = useState("");
  const [errorNote, setErrorNote] = useState("");
  const [micError, setMicError] = useState("");
  const [busyText, setBusyText] = useState("");
  const [uploading, setUploading] = useState(false);
  //: 「亢奋 / 低落」的方向阈值由后端下发（不在前端写死）。
  const [labelThreshold, setLabelThreshold] = useState<number | null>(null);

  /* ---------- 连续 VAD（30ms 帧 / 自动断句） ---------- */
  //: 起录阈值（dBFS），默认 -38，UI 可调并写入 localStorage。
  const [vadThresholdDb, setVadThresholdDb] = useState<number>(() => loadStoredVadThreshold());
  //: 采集器回推的实时状态（正在听 / 正在录第 N 句 / 当前电平）。
  const [vad, setVad] = useState<VadMeter>({ phase: "idle", sentence: 0, durationMs: 0, db: -160 });
  //: 短于 1 秒被丢弃的段数（不上传）。
  const [skippedShort, setSkippedShort] = useState(0);
  const [vadNote, setVadNote] = useState("");

  /* ---------- 绑定设备（node_key）与设备持久化基线 ---------- */
  //: 当前绑定的设备节点；校准 / 监测 / 状态查询共用，持久化在 localStorage。
  const [nodeKey, setNodeKey] = useState<string>(() => loadStoredDeviceKey());
  const [devices, setDevices] = useState<DeviceWithInmate[]>([]);
  const [devicesLoading, setDevicesLoading] = useState(true);
  const [devicesError, setDevicesError] = useState("");
  //: GET /api/emotion/live/baselines 返回的已保存设备基线。
  const [storedRecords, setStoredRecords] = useState<LiveStoredRecord[]>([]);
  const [baselinesLoading, setBaselinesLoading] = useState(false);
  const [baselinesError, setBaselinesError] = useState("");
  //: 上次校准的持久化结果（用于校准卡片提示）。
  const [baselineSaveState, setBaselineSaveState] = useState<"idle" | "saved" | "failed" | "unsupported">("idle");
  const [resetModalOpen, setResetModalOpen] = useState(false);
  const [deleteStoredOnReset, setDeleteStoredOnReset] = useState(false);
  const [resetting, setResetting] = useState(false);

  const modeRef = useRef<Mode>("idle");
  const readyRef = useRef(false);
  const nodeKeyRef = useRef(nodeKey);
  nodeKeyRef.current = nodeKey;
  const recorderRef = useRef<ContinuousVadRecorder | null>(null);
  const vadThresholdRef = useRef(vadThresholdDb);
  vadThresholdRef.current = vadThresholdDb;
  const queueRef = useRef<string[]>([]);
  const sendingRef = useRef(false);
  const rowSeqRef = useRef(0);
  const processRef = useRef<(wavBase64: string) => Promise<void>>(async () => undefined);

  const secureContext = typeof window !== "undefined" ? window.isSecureContext : false;

  /* ---------- 派生：设备节点 ↔ 持久化基线 ---------- */
  const deviceByNodeKey = useMemo(() => {
    const map = new Map<string, DeviceWithInmate>();
    for (const device of devices) {
      const key = deviceNodeKey(device);
      if (key && !map.has(key)) map.set(key, device);
    }
    return map;
  }, [devices]);

  const selectedDevice = nodeKey ? deviceByNodeKey.get(nodeKey) ?? null : null;
  const selectedInmateId = selectedDevice?.inmate_id ?? null;

  const deviceOptions = useMemo(() => {
    const seen = new Set<string>();
    const options: { value: string; label: string }[] = [];
    for (const device of devices) {
      const key = deviceNodeKey(device);
      if (!key || seen.has(key)) continue;
      seen.add(key);
      options.push({ value: key, label: deviceOptionLabel(device) });
    }
    return options;
  }, [devices]);

  const storedRecord = useMemo(
    () => (nodeKey ? storedRecords.find((record) => record.key === nodeKey) ?? null : null),
    [nodeKey, storedRecords],
  );
  const hasStoredBaseline = Boolean(storedRecord);
  const canMonitor = Boolean(nodeKey) && (ready || hasStoredBaseline);

  /* ---------- 设备 / 基线数据加载 ---------- */

  const refreshDevices = useCallback(async () => {
    setDevicesLoading(true);
    try {
      const response = await fetchDevices({});
      const items = response.items ?? [];
      setDevices(items);
      setDevicesError("");
      // 本地记住的节点已不在设备列表中（设备被删除/改绑）时清空选择。
      setNodeKey((current) => {
        if (!current) return current;
        if (items.some((device) => deviceNodeKey(device) === current)) return current;
        persistDeviceKey("");
        return "";
      });
    } catch (error) {
      setDevicesError(errorMessage(error));
    } finally {
      setDevicesLoading(false);
    }
  }, []);

  const refreshStoredBaselines = useCallback(async () => {
    setBaselinesLoading(true);
    try {
      const response = await fetchLiveBaselines();
      setStoredRecords(response.items ?? []);
      setBaselinesError("");
    } catch (error) {
      setBaselinesError(errorMessage(error));
    } finally {
      setBaselinesLoading(false);
    }
  }, []);

  /** 把 /status 结果写回页面（供首次加载、刷新、切换设备复用）。 */
  const applyStatus = useCallback((status: LiveStatusResponse) => {
    setTarget(status.target || DEFAULT_BASELINE_TARGET);
    if (typeof status.threshold === "number") setLabelThreshold(status.threshold);
    setSampleCount(status.sample_count);
    setQuality(status.quality);
    readyRef.current = status.ready;
    setReady(status.ready);
    if (status.ready) {
      setBaselineSaveState("saved");
      setBaselineNote(
        "已恢复本次会话基线（基线质量：" + qualityLabel(status.quality) + "，样本 " + status.sample_count + " 段）",
      );
    } else if (status.stored_baseline && status.stored_record) {
      const record = status.stored_record;
      // /status 已回传设备基线记录：先合并到列表，避免 baselines 接口不可用时状态不一致。
      setStoredRecords((previous) => mergeStoredRecord(previous, record));
      setBaselineSaveState("saved");
      setBaselineNote(
        "设备已保存基线可用（基线质量：" +
          qualityLabel(record.quality) +
          "，样本 " +
          record.sample_count +
          " 段），可直接开始监测或重新校准覆盖",
      );
    } else {
      setBaselineSaveState("idle");
      setBaselineNote("");
    }
  }, []);

  const stopCapture = useCallback(() => {
    recorderRef.current?.stop();
    recorderRef.current = null;
    setVad({ phase: "idle", sentence: 0, durationMs: 0, db: -160 });
  }, []);

  const enterIdle = useCallback(() => {
    modeRef.current = "idle";
    setMode("idle");
    setBusyText("");
  }, []);

  const abortCapture = useCallback(() => {
    stopCapture();
    queueRef.current = [];
    enterIdle();
  }, [enterIdle, stopCapture]);

  const applyScoreResult = useCallback((result: LiveScoreResponse) => {
    if (typeof result.threshold === "number") setLabelThreshold(result.threshold);
    if (!result.usable) {
      setUnusableNote(result.reason || "本段音频不可用（质量门控未通过）");
      setUnusableCount((count) => count + 1);
      return;
    }
    const label = result.label;
    if (!label) return;
    setUnusableNote("");
    setLatest(result);
    rowSeqRef.current += 1;
    const row: HistoryRow = {
      key: "seg-" + rowSeqRef.current,
      ts: Date.now(),
      label,
      deviation: result.deviation ?? null,
      direction: result.direction ?? null,
      level: result.level ?? null,
    };
    setHistory((previous) => [row, ...previous].slice(0, MAX_HISTORY));
  }, []);

  const handleCalibrationSegment = useCallback(
    async (wavBase64: string) => {
      try {
        const response = await postLiveBaseline(sessionId, wavBase64, {
          nodeKey: nodeKeyRef.current || undefined,
          inmateId: selectedInmateId,
        });
        setTarget(response.target || DEFAULT_BASELINE_TARGET);
        if (typeof response.threshold === "number") setLabelThreshold(response.threshold);
        setSampleCount(response.sample_count);
        setQuality(response.quality);
        setSegmentsSent((count) => count + 1);
        if (response.ready) {
          readyRef.current = true;
          setReady(true);
          if (response.saved === true) {
            const savedKey = response.key || nodeKeyRef.current;
            const savedAt = response.saved_at ?? Date.now();
            if (savedKey) {
              setStoredRecords((previous) =>
                mergeStoredRecord(previous, {
                  key: savedKey,
                  node_id: response.node_id ?? savedKey,
                  inmate_id: response.inmate_id ?? null,
                  sample_count: response.sample_count,
                  quality: response.quality,
                  created_at: savedAt,
                  updated_at: savedAt,
                }),
              );
            }
            setBaselineSaveState("saved");
            setBaselineNote(
              "已保存到设备基线（key=" +
                (savedKey || "-") +
                "，基线质量：" +
                qualityLabel(response.quality) +
                "，样本 " +
                response.sample_count +
                " 段）",
            );
            message.success("基线已建立，已保存到设备基线");
            void refreshStoredBaselines();
          } else if (response.saved === false) {
            setBaselineSaveState("failed");
            setBaselineNote("基线已在本次会话建立，但保存到设备基线失败；请重试校准");
            message.warning("基线已建立，但保存到设备基线失败");
          } else {
            setBaselineSaveState("unsupported");
            setBaselineNote("基线已建立（后端未返回持久化状态）");
            message.success("基线已建立，可以开始监测");
          }
          abortCapture();
        } else {
          setBusyText(
            "校准中：已采集 " + response.sample_count + "/" + response.target + " 段（请继续自然说话）",
          );
        }
      } catch (error) {
        if (error instanceof ApiError && error.code === "E_AUDIO_UNUSABLE") {
          setUnusableCount((count) => count + 1);
          message.warning("本段音频不可用，已跳过：" + error.message);
          return;
        }
        if (error instanceof ApiError && error.code === "E_NODE_KEY_REQUIRED") {
          abortCapture();
          setErrorNote(
            "完成校准前需要先选择绑定设备：最后一段会把基线保存到该设备节点。请在上方选择设备后重新校准。",
          );
          message.error(error.message);
          return;
        }
        abortCapture();
        setMicError(errorMessage(error));
        message.error(errorMessage(error));
      }
    },
    [abortCapture, message, refreshStoredBaselines, selectedInmateId, sessionId],
  );

  const handleScoreSegment = useCallback(
    async (wavBase64: string) => {
      try {
        const response = await postLiveScore(sessionId, wavBase64, {
          nodeKey: nodeKeyRef.current || undefined,
        });
        setSegmentsSent((count) => count + 1);
        applyScoreResult(response);
      } catch (error) {
        if (error instanceof ApiError && error.code === "E_NO_BASELINE") {
          readyRef.current = false;
          setReady(false);
          setQuality("empty");
          setBaselineNote("");
          setBaselineSaveState("idle");
        }
        abortCapture();
        setErrorNote(errorMessage(error));
        message.error(errorMessage(error));
      }
    },
    [abortCapture, applyScoreResult, message, sessionId],
  );

  processRef.current = async (wavBase64: string) => {
    if (modeRef.current === "calibrating") await handleCalibrationSegment(wavBase64);
    else if (modeRef.current === "monitoring") await handleScoreSegment(wavBase64);
  };

  /** 串行发送队列：同一时刻最多一个请求；积压超过 2 段时丢最旧的。 */
  const drainQueue = useCallback(async () => {
    if (sendingRef.current) return;
    sendingRef.current = true;
    try {
      while (queueRef.current.length > 0 && modeRef.current !== "idle") {
        const wavBase64 = queueRef.current.shift();
        if (wavBase64) await processRef.current(wavBase64);
      }
    } finally {
      sendingRef.current = false;
    }
  }, []);

  const handleSegment = useCallback(
    (wavBase64: string) => {
      const queue = queueRef.current;
      if (queue.length >= MAX_QUEUE) queue.shift();
      queue.push(wavBase64);
      void drainQueue();
    },
    [drainQueue],
  );

  /** 创建连续 VAD 采集器：一句话结束就入队、串行 POST（校准 / 监测共用）。 */
  const createRecorder = useCallback(
    () =>
      new ContinuousVadRecorder(
        {
          onSegment: (wavBase64) => {
            setVadNote("");
            handleSegment(wavBase64);
          },
          onTooShort: (voicedSeconds, sentence) => {
            setSkippedShort((count) => count + 1);
            setVadNote(
              "第 " + sentence + " 句有效人声仅 " + voicedSeconds.toFixed(1) + "s（短于 1 秒），已忽略",
            );
          },
          onMeter: (meter) => setVad(meter),
        },
        { thresholdDb: vadThresholdRef.current },
      ),
    [handleSegment],
  );

  /** 调整起录阈值：立即生效（运行中也可调），并持久化到 localStorage。 */
  const handleVadThresholdChange = useCallback((value: number | null) => {
    if (value === null || !Number.isFinite(Number(value))) return;
    const next = clampThresholdDb(Number(value));
    setVadThresholdDb(next);
    persistVadThreshold(next);
    recorderRef.current?.setThresholdDb(next);
  }, []);

  const refreshStatus = useCallback(async () => {
    try {
      const status = await fetchLiveStatus(sessionId, { nodeKey: nodeKeyRef.current || undefined });
      applyStatus(status);
      void refreshStoredBaselines();
    } catch (error) {
      message.error(errorMessage(error));
    }
  }, [applyStatus, message, refreshStoredBaselines, sessionId]);

  /** 切换绑定设备：重置本次页面会话（设备基线不受影响），并按新 node_key 拉状态。 */
  const handleDeviceChange = useCallback(
    async (nextKey?: string) => {
      if (modeRef.current !== "idle") {
        message.warning("请先停止校准 / 监测，再切换绑定设备");
        return;
      }
      const key = (nextKey || "").trim();
      if (key === nodeKeyRef.current) return;
      nodeKeyRef.current = key;
      setNodeKey(key);
      persistDeviceKey(key);

      stopCapture();
      queueRef.current = [];
      modeRef.current = "idle";
      setMode("idle");
      setBusyText("");
      readyRef.current = false;
      setReady(false);
      setSampleCount(0);
      setQuality("empty");
      setBaselineNote("");
      setBaselineSaveState("idle");
      setLatest(null);
      setHistory([]);
      setSegmentsSent(0);
      setUnusableCount(0);
      setUnusableNote("");
      setErrorNote("");
      setMicError("");
      setSkippedShort(0);
      setVadNote("");

      // 会话基线属于上一个设备，切换时清空（已保存的设备基线文件不受影响）。
      await resetLiveSession(sessionId).catch(() => undefined);
      if (!key) return;
      try {
        const status = await fetchLiveStatus(sessionId, { nodeKey: key });
        applyStatus(status);
      } catch {
        // 状态刷新失败不影响重新校准
      }
    },
    [applyStatus, message, sessionId, stopCapture],
  );

  useEffect(() => {
    let cancelled = false;
    fetchLiveStatus(sessionId, { nodeKey: nodeKeyRef.current || undefined })
      .then((status) => {
        if (!cancelled) applyStatus(status);
      })
      .catch(() => undefined);
    void refreshDevices();
    void refreshStoredBaselines();
    return () => {
      cancelled = true;
      recorderRef.current?.stop();
    };
    // 仅首次挂载时加载设备 / 基线 / 会话状态；设备切换由 handleDeviceChange 处理。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sessionId]);

  const startCalibration = async () => {
    if (modeRef.current !== "idle") return;
    if (!nodeKeyRef.current) {
      message.warning("请先在上方「绑定设备」中选择设备节点，再开始校准（基线会保存到该设备）");
      return;
    }
    setMicError("");
    setErrorNote("");
    setUnusableNote("");
    setUnusableCount(0);
    setSegmentsSent(0);
    setBaselineNote("");
    setBaselineSaveState("idle");
    modeRef.current = "calibrating";
    setMode("calibrating");
    setBusyText("正在请求麦克风权限…");
    setSkippedShort(0);
    setVadNote("");
    setVad({ phase: "idle", sentence: 0, durationMs: 0, db: -160 });
    try {
      const recorder = createRecorder();
      recorderRef.current = recorder;
      await recorder.start();
      await resetLiveSession(sessionId).catch(() => undefined);
      readyRef.current = false;
      setReady(false);
      setQuality("empty");
      setSampleCount(0);
      setLatest(null);
      setVad({ phase: "listening", sentence: 0, durationMs: 0, db: -160 });
      setBusyText(
        "校准中：请一次说一句正常话，每句后停顿约 5 秒自动断句（已采集 0/" + target + " 句）",
      );
    } catch (error) {
      abortCapture();
      setMicError(micErrorMessage(error));
    }
  };

  const startMonitoring = async () => {
    if (modeRef.current !== "idle") return;
    if (!nodeKey) {
      message.warning("请先在上方「绑定设备」中选择设备节点，再开始监测");
      return;
    }
    if (!ready && !hasStoredBaseline) {
      message.warning(
        "请先完成基线校准（连续 " + target + " 段正常说话），或选择已有保存基线的设备",
      );
      return;
    }
    setMicError("");
    setErrorNote("");
    setUnusableNote("");
    setUnusableCount(0);
    setSegmentsSent(0);
    setSkippedShort(0);
    setVadNote("");
    setVad({ phase: "idle", sentence: 0, durationMs: 0, db: -160 });
    modeRef.current = "monitoring";
    setMode("monitoring");
    setBusyText(
      "监测中：连续采集，每句话说完自动分析（安静 5 秒自动断句，单句最长 30 秒）；使用设备 " +
        nodeKey +
        " 的基线，请保持与校准时相同的距离 / 音量",
    );
    try {
      const recorder = createRecorder();
      recorderRef.current = recorder;
      await recorder.start();
      setVad({ phase: "listening", sentence: 0, durationMs: 0, db: -160 });
    } catch (error) {
      abortCapture();
      setMicError(micErrorMessage(error));
    }
  };

  const stopMonitoring = () => {
    abortCapture();
    message.info("已停止监测");
  };

  const cancelCalibration = () => {
    abortCapture();
    message.info("已取消校准（未保存；重新校准会清空本次已采集样本）");
  };

  const openResetDialog = () => {
    if (modeRef.current !== "idle") {
      message.warning("请先停止校准 / 监测，再重置基线");
      return;
    }
    setDeleteStoredOnReset(Boolean(storedRecord));
    setResetModalOpen(true);
  };

  const confirmReset = async () => {
    if (resetting) return;
    setResetting(true);
    abortCapture();
    try {
      await resetLiveSession(sessionId);
    } catch (error) {
      message.error(errorMessage(error));
      setResetting(false);
      return;
    }
    let storedRemoved = false;
    if (deleteStoredOnReset && nodeKeyRef.current) {
      try {
        const result = await deleteLiveBaseline(nodeKeyRef.current);
        storedRemoved = Boolean(result.removed);
        setStoredRecords((previous) => previous.filter((record) => record.key !== nodeKeyRef.current));
      } catch (error) {
        message.error("删除设备已保存基线失败：" + errorMessage(error));
      }
    }
    readyRef.current = false;
    setReady(false);
    setSampleCount(0);
    setQuality("empty");
    setBaselineNote("");
    setBaselineSaveState("idle");
    setLatest(null);
    setHistory([]);
    setSegmentsSent(0);
    setUnusableCount(0);
    setUnusableNote("");
    setErrorNote("");
    setSkippedShort(0);
    setVadNote("");
    setBusyText("");
    setResetModalOpen(false);
    setResetting(false);
    void refreshStoredBaselines();
    if (deleteStoredOnReset) {
      message.success(
        storedRemoved ? "已重置本次会话，并删除设备已保存基线" : "已重置本次会话（该设备没有可删除的基线文件）",
      );
    } else {
      message.success("已重置本次会话的样本与基线（设备已保存基线保留）");
    }
  };

  const handleDeleteStored = async (record: LiveStoredRecord) => {
    try {
      await deleteLiveBaseline(record.key);
      setStoredRecords((previous) => previous.filter((item) => item.key !== record.key));
      if (record.key === nodeKeyRef.current) {
        setBaselineSaveState("idle");
        setBaselineNote("");
      }
      message.success("已删除设备基线：" + record.key);
    } catch (error) {
      message.error(errorMessage(error));
    }
  };

  const handleUpload: UploadProps["beforeUpload"] = async (file) => {
    if (modeRef.current !== "idle") {
      message.warning("请先停止校准/监测，再上传 WAV 测试");
      return Upload.LIST_IGNORE;
    }
    if (!nodeKey) {
      message.warning("请先在上方「绑定设备」中选择设备节点，上传的 WAV 会按该设备基线打分");
      return Upload.LIST_IGNORE;
    }
    if (!readyRef.current && !hasStoredBaseline) {
      message.warning("请先完成基线校准（连续 " + target + " 段）或选择已有保存基线的设备，上传的 WAV 才能用于打分");
      return Upload.LIST_IGNORE;
    }
    setUploading(true);
    setErrorNote("");
    try {
      const buffer = await file.arrayBuffer();
      const response = await postLiveScore(sessionId, bytesToBase64(new Uint8Array(buffer)), {
        nodeKey,
      });
      setSegmentsSent((count) => count + 1);
      applyScoreResult(response);
      if (!response.usable) {
        message.warning("该 WAV 不可用：" + (response.reason || "质量门控未通过"));
      }
    } catch (error) {
      setErrorNote(errorMessage(error));
      message.error(errorMessage(error));
    } finally {
      setUploading(false);
    }
    return Upload.LIST_IGNORE;
  };

  const hasBaseline = ready || hasStoredBaseline;
  const sessionPercent = Math.min(100, Math.round((sampleCount / Math.max(1, target)) * 100));
  // 正在重新校准时优先展示本次采集进度，而不是已有设备基线的 100%。
  const percent = mode === "calibrating" ? sessionPercent : hasBaseline ? 100 : sessionPercent;
  const progressCount =
    mode === "calibrating"
      ? sampleCount
      : ready
        ? target
        : hasStoredBaseline
          ? storedRecord?.sample_count ?? target
          : sampleCount;
  const baselineNoteType: "success" | "warning" | "info" =
    baselineSaveState === "failed" ? "warning" : baselineSaveState === "unsupported" ? "info" : "success";
  const labelClass = latest?.label ? LABEL_CLASS[latest.label] : "idle";
  const levelText = latest?.level ? LEVEL_TEXT[latest.level] || latest.level : "-";
  const hint =
    latest?.hint || "开始监测后，每句话说完自动显示一次相对个人正常水平的偏离提示（仅供参考，需人工复核）。";

  const columns: TableColumnsType<HistoryRow> = [
    {
      title: "时间",
      dataIndex: "ts",
      width: 92,
      render: (value: number) => <span className="mono">{formatTs(value, false)}</span>,
    },
    {
      title: "标签",
      dataIndex: "label",
      width: 90,
      render: (value: LiveLabel) => (
        <span className={"live-chip live-chip-" + LABEL_CLASS[value]}>{value}</span>
      ),
    },
    {
      title: "偏离分",
      dataIndex: "deviation",
      width: 92,
      render: (value: number | null) =>
        value === null ? <span className="muted">-</span> : <span className="mono">{value.toFixed(2)}</span>,
    },
    {
      title: "方向",
      dataIndex: "direction",
      width: 92,
      render: (value: number | null) => <span className="mono">{formatSigned(value)}</span>,
    },
    {
      title: "级别",
      dataIndex: "level",
      render: (value: string | null) => (
        <span className="muted">{value ? LEVEL_TEXT[value] || value : "-"}</span>
      ),
    },
  ];

  const storedColumns: TableColumnsType<LiveStoredRecord> = [
    {
      title: "节点 key",
      dataIndex: "key",
      width: 190,
      render: (value: string) => <span className="mono">{value}</span>,
    },
    {
      title: "设备",
      key: "device",
      render: (_, record) => {
        const device = deviceByNodeKey.get(record.key);
        return device ? (
          <span>
            {device.device_sn}
            {device.name ? <span className="muted"> · {device.name}</span> : null}
          </span>
        ) : (
          <span className="muted">-</span>
        );
      },
    },
    {
      title: "绑定罪犯",
      key: "inmate",
      width: 140,
      render: (_, record) => {
        const device = deviceByNodeKey.get(record.key);
        if (device?.inmate_name) {
          return (
            <span>
              {device.inmate_name}
              <span className="muted mono"> {device.inmate_no}</span>
            </span>
          );
        }
        return record.inmate_id ? (
          <span className="mono muted">{record.inmate_id}</span>
        ) : (
          <span className="muted">-</span>
        );
      },
    },
    {
      title: "样本",
      dataIndex: "sample_count",
      width: 76,
      render: (value: number) => <span className="mono">{value}</span>,
    },
    {
      title: "质量",
      dataIndex: "quality",
      width: 100,
      render: (value: string) => (
        <Tag color={value === "ok" ? "green" : "orange"}>{qualityText(value)}</Tag>
      ),
    },
    {
      title: "更新时间",
      dataIndex: "updated_at",
      width: 162,
      render: (value: number | null) => <span className="mono muted">{formatTs(value)}</span>,
    },
    {
      title: "操作",
      key: "action",
      width: 92,
      render: (_, record) => (
        <Popconfirm
          title="删除设备基线"
          description={
            "确认删除节点「" +
            record.key +
            "」已保存的基线文件？删除后后端流水线需重新校准才能得到偏离结果。"
          }
          okText="删除"
          cancelText="取消"
          okButtonProps={{ danger: true }}
          onConfirm={() => void handleDeleteStored(record)}
        >
          <Button type="link" size="small" danger icon={<DeleteOutlined />}>
            删除
          </Button>
        </Popconfirm>
      ),
    },
  ];

  return (
    <div className="page-stack live-page">
      <PageHeader
        title="实时偏离监测"
        subtitle={
          <>
            <span>先选择「绑定设备」：基线按设备节点 node_key 保存，供后端流水线读取</span>
            <span>连续 VAD：连续有声约 200ms 起录，安静 5 秒自动断句，单句 1~30 秒（可超过 15 秒）</span>
            <span>基线 = 您个人正常说话的声音（同一设备 / 场景，{target} 句话）</span>
            <span>输出仅表示相对个人正常水平的偏离：亢奋 / 低落 / 正常</span>
            <span>不做情绪分类、不自动报警</span>
            <span className="danger">仅供参考，需人工复核</span>
          </>
        }
        extra={
          <Space size={10} wrap>
            <span className="live-session">
              会话 <span className="mono">{sessionId.slice(0, 8)}…</span>
            </span>
            <Button icon={<SyncOutlined />} onClick={() => void refreshStatus()}>
              刷新状态
            </Button>
          </Space>
        }
      />

      <div className="live-device-bar">
        <div className="live-device-pick">
          <span className="live-device-label">
            <HddOutlined /> 绑定设备
          </span>
          <Select
            className="live-device-select"
            allowClear
            showSearch
            optionFilterProp="label"
            placeholder="选择设备节点（用于校准、监测与基线保存）"
            value={nodeKey || undefined}
            options={deviceOptions}
            loading={devicesLoading}
            disabled={mode !== "idle"}
            notFoundContent={devicesLoading ? "正在加载设备…" : devicesError ? "设备列表加载失败" : "暂无设备"}
            onChange={(value?: string) => void handleDeviceChange(value)}
          />
          <Button
            icon={<ReloadOutlined />}
            loading={devicesLoading}
            disabled={mode !== "idle"}
            onClick={() => {
              void refreshDevices();
              void refreshStatus();
            }}
          >
            刷新设备
          </Button>
        </div>
        {selectedDevice ? (
          <div className="live-device-meta">
            <span>
              设备号 <span className="mono">{selectedDevice.device_sn}</span>
            </span>
            {selectedDevice.name ? <span>名称 {selectedDevice.name}</span> : null}
            <span>
              节点 key <span className="mono">{nodeKey}</span>
            </span>
            {selectedDevice.inmate_name ? (
              <span>
                绑定罪犯 {selectedDevice.inmate_name}
                {selectedDevice.inmate_no ? (
                  <span className="muted mono"> {selectedDevice.inmate_no}</span>
                ) : null}
              </span>
            ) : (
              <span className="muted">未绑定罪犯</span>
            )}
            {storedRecord ? (
              <span className="live-device-saved">
                <CheckCircleOutlined /> 设备基线已保存：基线质量 {qualityLabel(storedRecord.quality)} · 样本{" "}
                {storedRecord.sample_count} 段 · 更新 {formatTs(storedRecord.updated_at)}
              </span>
            ) : baselinesError ? (
              <span className="muted">设备基线列表暂不可用（{baselinesError}）</span>
            ) : (
              <span className="muted">该设备暂无已保存基线，请先完成校准</span>
            )}
          </div>
        ) : (
          <div className="live-device-meta muted">
            先选择绑定设备：校准结果会保存为该设备节点的个人基线，监测与后端流水线使用同一 node_key；未选择设备时不能校准 /
            监测。
          </div>
        )}
      </div>

      <div className="live-vad-bar">
        <span
          className={
            "live-vad-dot" +
            (mode !== "idle" && vad.phase === "recording" ? " live-vad-dot-recording" : "") +
            (mode !== "idle" && vad.phase !== "recording" ? " live-vad-dot-listening" : "")
          }
        />
        <span className="live-vad-state">{vadStatusText(vad, mode)}</span>
        <span className="live-vad-db">
          当前电平{" "}
          <span className="mono">{vad.db <= -150 ? "-∞" : vad.db.toFixed(1)}</span> dBFS
        </span>
        <span className="live-vad-threshold">
          VAD 阈值
          <InputNumber
            size="small"
            className="live-vad-input"
            min={VAD_THRESHOLD_MIN_DB}
            max={VAD_THRESHOLD_MAX_DB}
            step={1}
            value={vadThresholdDb}
            onChange={handleVadThresholdChange}
            suffix="dBFS"
          />
          <Button type="link" size="small" onClick={() => handleVadThresholdChange(VAD_DEFAULT_THRESHOLD_DB)}>
            恢复默认 -{Math.abs(VAD_DEFAULT_THRESHOLD_DB)}
          </Button>
        </span>
        <span className="live-vad-spec">30ms 帧 · 起录 ≥200ms · 静音 5s 断句 · 回听 0.5s · 单句 1~30s</span>
        {skippedShort > 0 ? <span className="live-vad-skip">过短忽略 {skippedShort} 句</span> : null}
        {vadNote ? <span className="live-vad-skip">{vadNote}</span> : null}
      </div>

      {devicesError ? (
        <Alert
          type="warning"
          showIcon
          message="设备列表加载失败，无法选择绑定设备"
          description={devicesError + "（可点击「刷新设备」重试）"}
        />
      ) : null}

      {!secureContext ? (
        <Alert
          type="warning"
          showIcon
          icon={<WarningOutlined />}
          message="当前页面不是安全上下文（HTTP + 局域网 IP），浏览器会禁止麦克风采集"
          description={
            <div className="live-help">
              <span>方案 1：用 http://127.0.0.1:8501 直接打开（localhost 视为安全上下文）。</span>
              <span>
                方案 2：Chrome 打开 chrome://flags/#unsafely-treat-insecure-origin-as-secure，把本站加入白名单并重启浏览器。
              </span>
              <span>方案 3：通过 SSH 隧道把后端映射到本机 127.0.0.1 后用 localhost 打开。</span>
              <span>没有麦克风时，可先用 curl / 其他方式建好基线，再用下方「上传 WAV 测试」打分。</span>
            </div>
          }
        />
      ) : null}

      {micError ? (
        <Alert
          type="error"
          showIcon
          message="麦克风不可用"
          description={<span>{micError}（也可使用「上传 WAV 测试」在不接麦克风的情况下演示打分）</span>}
          closable
          onClose={() => setMicError("")}
        />
      ) : null}

      <Row gutter={[16, 16]}>
        <Col xs={24} xl={10}>
          <Card
            className="live-card"
            title={
              <span className="live-card-title">
                <ExperimentOutlined /> 个人基线校准
              </span>
            }
            extra={<Tag>目标 {target} 句 · VAD 自动断句</Tag>}
          >
            <div className="live-calib">
              <Progress
                type="circle"
                size={104}
                percent={percent}
                strokeColor={hasBaseline ? THEME.green : THEME.blue}
                trailColor="rgba(36, 50, 71, 0.65)"
                format={() => (
                  <span className="live-calib-count">
                    <strong>{progressCount}</strong>
                    <span>/{target}</span>
                  </span>
                )}
              />
              <div className="live-calib-info">
                <div className="live-calib-status">
                  {mode === "calibrating" ? (
                    "校准中：已采集 " + sampleCount + "/" + target + " 句"
                  ) : ready ? (
                    <span className="live-ok">本次会话基线已建立（基线质量：{qualityLabel(quality)}）</span>
                  ) : hasStoredBaseline ? (
                    <span className="live-ok">
                      已加载设备已保存基线（基线质量：{qualityLabel(storedRecord?.quality)}，样本 {storedRecord?.sample_count} 段）
                    </span>
                  ) : sampleCount > 0 ? (
                    "校准未完成：本次已采集 " + sampleCount + "/" + target + " 段（未保存，重新校准会清空）"
                  ) : (
                    "尚未建立基线"
                  )}
                </div>
                <p className="live-calib-desc">
                  基线 = 您个人正常说话的声音。请一次说一句正常话，每句后停顿约 5 秒自动断句；起录带 0.5 秒回听，
                  单句 1~30 秒。校准与监测请在所选设备节点、同一距离、相近音量下进行；采满 {target}{" "}
                  句后会自动保存到设备基线，供后端流水线使用。
                </p>
                <div className="live-calib-meta">
                  已发送 {segmentsSent} 段 · 质量门控未通过 {unusableCount} 段 · 过短忽略 {skippedShort} 句
                </div>
                <div className="live-calib-device">
                  {nodeKey ? (
                    <>
                      设备节点 <span className="mono">{nodeKey}</span>
                      {hasStoredBaseline ? (
                        <span className="live-ok"> · 已保存（{formatTs(storedRecord?.updated_at)} 更新）</span>
                      ) : (
                        <span className="muted"> · 未保存设备基线</span>
                      )}
                    </>
                  ) : (
                    <span className="danger">未选择绑定设备：请先在上方选择设备，才能校准 / 监测</span>
                  )}
                </div>
              </div>
            </div>

            {busyText && mode === "calibrating" ? (
              <Alert className="live-inline-alert" type="info" showIcon message={busyText} />
            ) : null}
            {baselineNote ? (
              <Alert className="live-inline-alert" type={baselineNoteType} showIcon message={baselineNote} />
            ) : null}

            <Space size={10} wrap className="live-actions">
              {mode === "calibrating" ? (
                <Button danger onClick={cancelCalibration}>
                  取消校准
                </Button>
              ) : (
                <Button
                  type="primary"
                  icon={<AudioOutlined />}
                  onClick={() => void startCalibration()}
                  disabled={mode !== "idle" || !nodeKey}
                >
                  开始校准（{target} 句正常话）
                </Button>
              )}
              <Button icon={<ReloadOutlined />} disabled={mode !== "idle"} onClick={openResetDialog}>
                重置基线
              </Button>
              {!nodeKey ? <span className="live-action-hint">请先选择绑定设备</span> : null}
            </Space>
          </Card>
        </Col>

        <Col xs={24} xl={14}>
          <Card
            className="live-card live-result-card"
            title={
              <span className="live-card-title">
                <AudioOutlined /> 实时偏离结果
              </span>
            }
            extra={
              <Space size={6} wrap>
                {latest?.baseline_source ? (
                  <Tag color={latest.baseline_source === "store" ? "green" : "blue"}>
                    {latest.baseline_source === "store" ? "设备基线" : "会话基线"}
                  </Tag>
                ) : null}
                {nodeKey ? <Tag>节点 {nodeKey}</Tag> : null}
                <Tag color={mode === "monitoring" ? "processing" : undefined}>
                  {mode === "monitoring" ? "监测中" : mode === "calibrating" ? "校准中" : "未监测"}
                </Tag>
              </Space>
            }
          >
            <div className={"live-big live-big-" + labelClass}>
              <span className="live-big-label">{latest?.label || "待监测"}</span>
              <span className="live-big-hint">{hint}</span>
            </div>

            <div className="live-metrics">
              <div className="live-metric">
                <span className="live-metric-label">偏离分</span>
                <span className="live-metric-value mono">
                  {latest?.deviation === null || latest?.deviation === undefined
                    ? "-"
                    : latest.deviation.toFixed(2)}
                </span>
              </div>
              <div className="live-metric">
                <span className="live-metric-label">方向</span>
                <span className="live-metric-value mono">{formatSigned(latest?.direction)}</span>
              </div>
              <div className="live-metric">
                <span className="live-metric-label">级别</span>
                <span className="live-metric-value">{levelText}</span>
              </div>
              <div className="live-metric">
                <span className="live-metric-label">基线准确度</span>
                <span className="live-metric-value">{qualityLabel(latest?.baseline_quality || quality)}</span>
              </div>
            </div>

            {mode === "monitoring" && busyText ? (
              <div className="live-threshold-note">{busyText}</div>
            ) : null}

            <div className="live-threshold-note">
              {labelThreshold !== null
                ? "展示阈值由后端统一给出：方向 ≥ +" +
                  labelThreshold +
                  " 判「亢奋」，≤ -" +
                  labelThreshold +
                  " 判「低落」，其余为「正常」；"
                : "展示阈值由后端下发；"}
              偏离分仅作参考，不触发任何报警或处置。
            </div>

            {latest?.top_features && latest.top_features.length > 0 ? (
              <div className="live-top-features">
                <span className="live-top-title">主要偏离特征</span>
                <Space size={6} wrap>
                  {latest.top_features.map((feature) => (
                    <Tooltip key={feature.name} title={"稳健 z 分数：" + feature.z.toFixed(2)}>
                      <Tag color={feature.z >= 0 ? "orange" : "blue"}>
                        {FEATURE_LABELS[feature.name] || feature.name} {formatSigned(feature.z, 1)}
                        {feature.z >= 0 ? "↑" : "↓"}
                      </Tag>
                    </Tooltip>
                  ))}
                </Space>
              </div>
            ) : null}

            {unusableNote ? (
              <Alert
                className="live-inline-alert"
                type="warning"
                showIcon
                message={"本段未给出偏离结果：" + unusableNote}
              />
            ) : null}
            {errorNote ? (
              <Alert
                className="live-inline-alert"
                type="error"
                showIcon
                message={errorNote}
                closable
                onClose={() => setErrorNote("")}
              />
            ) : null}

            <Space size={10} wrap className="live-actions">
              {mode === "monitoring" ? (
                <Button danger onClick={stopMonitoring}>
                  停止监测
                </Button>
              ) : (
                <Button
                  type="primary"
                  icon={<AudioOutlined />}
                  onClick={() => void startMonitoring()}
                  disabled={!canMonitor || mode !== "idle"}
                >
                  开始监测
                </Button>
              )}
              <Upload
                accept=".wav,audio/wav,audio/x-wav"
                showUploadList={false}
                beforeUpload={handleUpload}
                disabled={uploading || mode !== "idle"}
              >
                <Button icon={<UploadOutlined />} loading={uploading} disabled={!canMonitor || mode !== "idle"}>
                  上传 WAV 测试
                </Button>
              </Upload>
              <span className="live-sent-note">已处理 {segmentsSent} 段（VAD 自动断句）</span>
              {!nodeKey ? (
                <span className="live-action-hint">请先在上方选择绑定设备</span>
              ) : !canMonitor ? (
                <span className="live-action-hint">请先完成基线校准或选择已有基线的设备</span>
              ) : null}
            </Space>
          </Card>
        </Col>
      </Row>

      <Card
        className="live-card"
        title={
          <span className="live-card-title">
            <ExperimentOutlined /> 最近 {MAX_HISTORY} 条记录
          </span>
        }
        extra={<span className="muted">按时间倒序 · 仅保留可用片段</span>}
      >
        <Table<HistoryRow>
          rowKey="key"
          size="small"
          columns={columns}
          dataSource={history}
          pagination={false}
          locale={emptyLocale("暂无记录：完成基线校准并开始监测后，这里会显示每段的偏离结果")}
          scroll={{ y: 300 }}
        />
      </Card>

      <Card
        className="live-card live-baseline-card"
        title={
          <span className="live-card-title">
            <CheckCircleOutlined /> 设备基线（已持久化）
          </span>
        }
        extra={
          <Space size={8} wrap>
            <span className="muted">保存于 data/emotion_baselines/，后端流水线按 node_key 读取</span>
            <Button size="small" icon={<ReloadOutlined />} loading={baselinesLoading} onClick={() => void refreshStoredBaselines()}>
              刷新
            </Button>
          </Space>
        }
      >
        {baselinesError ? (
          <Alert
            type="info"
            showIcon
            message="设备基线列表暂不可用"
            description={
              baselinesError +
              "（后端升级到支持 GET /api/emotion/live/baselines 的版本后，可在此查看 / 删除已保存基线）"
            }
          />
        ) : (
          <Table<LiveStoredRecord>
            rowKey="key"
            size="small"
            columns={storedColumns}
            dataSource={storedRecords}
            loading={baselinesLoading}
            pagination={false}
            locale={emptyLocale("暂无已保存的设备基线：在上方选择设备并完成校准（" + target + " 段）后会自动保存")}
            rowClassName={(record) => (record.key === nodeKey ? "live-baseline-row-active" : "")}
            scroll={{ x: 980 }}
          />
        )}
        <div className="live-threshold-note">
          校准采满 {target} 段后会自动覆盖同一节点旧基线（created_at 保留、updated_at 更新）；删除仅移除持久化文件，不影响本次页面会话内已建立的基线。
          偏离结果仅供参考，需人工复核。
        </div>
      </Card>

      <Modal
        title="重置基线"
        open={resetModalOpen}
        onCancel={() => {
          if (!resetting) setResetModalOpen(false);
        }}
        onOk={() => void confirmReset()}
        okText="确认重置"
        cancelText="取消"
        okButtonProps={{ danger: true, loading: resetting }}
        maskClosable={!resetting}
      >
        <div className="live-reset-body">
          <p className="live-reset-desc">重置会清空本次页面会话的校准样本与基线，之后需要重新校准才能监测。</p>
          <Radio.Group
            className="live-reset-options"
            value={deleteStoredOnReset ? "both" : "session"}
            onChange={(event) => setDeleteStoredOnReset(event.target.value === "both")}
          >
            <Radio value="session">仅重置本次页面会话（保留设备已保存基线）</Radio>
            <Radio value="both" disabled={!storedRecord}>
              同时删除设备已保存基线（node_key：{nodeKey || "-"}）
            </Radio>
          </Radio.Group>
          <p className="live-reset-hint">
            设备基线文件供后端流水线读取；删除后该设备需重新校准才会有「偏离」结果。也可在页面下方「设备基线（已持久化）」列表中单独删除。
          </p>
        </div>
      </Modal>
    </div>
  );
}
