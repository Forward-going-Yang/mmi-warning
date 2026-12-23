/**
 * 声线基准接口封装（8501 后台 /voice）。
 *
 * 契约（.deploy/REDESIGN_CONTRACT.md §B）：
 * - GET  /api/devices                      设备列表（portal 现有实现，含 baseline 摘要）；
 * - GET  /api/devices/{id}/baseline-info   设备 + 绑定犯人 + 基线（四维/质量/样本/更新时间），无基线也 200；
 * - PUT  /api/devices/{id}/baseline        现有 WAV 上传校准（注意：现有实现是 JSON + base64，不是 multipart：
 *                                          body {source:"wav", files:[{name,b64}]}，单段 <= 8MB，最多 10 段，
 *                                          见 app/portal/api/devices.py 的 save_device_baseline 与
 *                                          components/BaselineModal.tsx 的 collectWavFiles）；
 * - POST /api/devices/{id}/record-baseline 板子录制（body {seconds?:6}），服务端取边缘音频后建基线。
 * - GET  /api/devices/{id}/baseline-samples       样本库列表（samples[] + total/usable/min_required）；
 * - POST /api/devices/{id}/baseline-samples/record 板子录制并追加一段样本（body {seconds?:6}）；
 * - POST /api/devices/{id}/baseline-samples/upload 上传 WAV 并追加样本（body {files:[{name,b64}]}）；
 * - DELETE /api/devices/{id}/baseline-samples/{sample_id} 删除一段样本；
 * - DELETE /api/devices/{id}/baseline-samples       清空全部样本（可选入口，不影响已建基线）；
 * - POST /api/devices/{id}/baseline-build         用当前样本库显式建立 / 重建基线；
 * - POST /api/devices/{id}/baseline-profile       把当前样本另存为 Demo 档案（body {name}）。
 *
 * 双人对照（现场临时基线，只存后端内存、不写库）：
 * - POST /api/emotion/temp-baselines/{slot}/record 现场录 N 秒并追加到 A/B 临时基线（body {seconds}）；
 * - POST /api/emotion/temp-baselines/{slot}/build  用已录样本生成临时基线（样本不足后端 400）；
 * - GET  /api/emotion/temp-baselines               A / B 两个槽位当前状态（含已生成区间）；
 * - POST /api/emotion/compare-record               录一句，用 A/B 两条基线分别打分；
 * - POST /api/emotion/temp-baselines/reset         清空 A/B 临时基线。
 * 这组新接口统一返回 {ok, data} 信封（旧接口是裸 JSON），归一化时统一拆掉信封。
 *
 * 组件不直接拼 URL：所有路径只出现在本文件。
 */

import { ApiError, apiDelete, apiGet, apiPost, apiPut } from "@wscf/shared";
import { clearSession, getToken } from "./auth";
import { fetchDevices } from "./portal";
import type { DeviceWithBaseline, ItemsResponse } from "./portal";

/** 单次校准最多 WAV 段数 / 单段体积上限（与后端 BASELINE_MAX_FILES / BASELINE_MAX_BYTES 一致）。 */
export const MAX_WAV_FILES = 10;
export const MAX_WAV_BYTES = 8 * 1024 * 1024;

/** 板子录制默认时长（秒），后端 seconds 参数默认同为 6。 */
export const DEFAULT_RECORD_SECONDS = 6;

/** 建基线建议的最小可用样本数（后端 min_required 缺省时按 5 展示）。 */
export const DEFAULT_MIN_SAMPLES = 5;

/* ---------------- 请求底座（带 JWT；401 清会话回登录） ---------------- */

async function request<T>(
  method: "GET" | "POST" | "PUT" | "DELETE",
  path: string,
  body?: unknown,
  signal?: AbortSignal,
): Promise<T> {
  const options = { token: getToken(), signal };
  try {
    if (method === "GET") return await apiGet<T>(path, options);
    if (method === "POST") return await apiPost<T>(path, body, options);
    if (method === "DELETE") return await apiDelete<T>(path, options);
    return await apiPut<T>(path, body, options);
  } catch (error) {
    if (error instanceof ApiError && error.status === 401) {
      clearSession();
      if (typeof window !== "undefined" && !window.location.pathname.startsWith("/login")) {
        window.location.replace("/login");
      }
    }
    throw error;
  }
}

/**
 * 判断错误是否「后端还没有这个路由」（区别于业务 404 E_NOT_FOUND）：
 * FastAPI 未注册路由时返回 {"detail":"Not Found"}，@wscf/shared 会归一成 code=E_HTTP；
 * portal 自己的业务错误一律是 {error:{code:...}}。
 */
export function isRouteMissing(error: unknown): boolean {
  if (!(error instanceof ApiError)) return false;
  if (error.status !== 404 && error.status !== 405 && error.status !== 501) return false;
  return error.code === "E_HTTP" || error.code === "E_API";
}

/* ---------------- 归一化工具（后端字段在演进中，前端防御性解析） ---------------- */

function asRecord(value: unknown): Record<string, unknown> | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  return value as Record<string, unknown>;
}

function toText(value: unknown): string {
  if (value === null || value === undefined) return "";
  return String(value).trim();
}

function toNumber(value: unknown): number | null {
  if (typeof value === "number") return Number.isFinite(value) ? value : null;
  if (typeof value === "string" && value.trim()) {
    const parsed = Number(value);
    return Number.isFinite(parsed) ? parsed : null;
  }
  return null;
}

function toInteger(value: unknown): number {
  const parsed = toNumber(value);
  return parsed === null ? 0 : Math.trunc(parsed);
}

function toBool(value: unknown, fallback: boolean): boolean {
  if (typeof value === "boolean") return value;
  if (typeof value === "number") return value !== 0;
  if (typeof value === "string") {
    const text = value.trim().toLowerCase();
    if (text === "true" || text === "1" || text === "yes") return true;
    if (text === "false" || text === "0" || text === "no") return false;
  }
  return fallback;
}

/** 时间戳防御性解析：兼容毫秒 / 秒 / ISO 字符串，统一返回毫秒。 */
function toTimestamp(value: unknown): number | null {
  if (typeof value === "number") {
    if (!Number.isFinite(value) || value <= 0) return null;
    // 秒级时间戳（< 1e11）按秒处理，避免把 1.7e9 当成 1970 年
    return value < 100_000_000_000 ? Math.round(value * 1000) : Math.round(value);
  }
  if (typeof value === "string") {
    const text = value.trim();
    if (!text) return null;
    const numeric = Number(text);
    if (Number.isFinite(numeric)) return toTimestamp(numeric);
    const parsed = Date.parse(text);
    return Number.isFinite(parsed) ? parsed : null;
  }
  return null;
}

/* ---------------- 类型 ---------------- */

/** 单个声学特征维度；后端新接口用 key，旧接口用 name，这里统一成 key。 */
export interface VoiceDim {
  key: string;
  label: string;
  unit: string;
  median: number | null;
  mad: number | null;
}

/** 基线概要（各接口字段并集，缺失的给 null/空串）。 */
export interface VoiceBaselineSummary {
  quality: string;
  sample_count: number;
  updated_at: number | null;
  created_at: number | null;
  source: string | null;
  key: string | null;
}

/** baseline-info 里的设备摘要（可能只有 device_id/node_id/inmate_id/inmate_name）。 */
export interface VoiceDeviceRef {
  device_id: string | null;
  node_id: string | null;
  inmate_id: string | null;
  inmate_name: string | null;
}

/** baseline-info 里的犯人摘要。 */
export interface VoiceInmateRef {
  inmate_id: string | null;
  inmate_no: string | null;
  name: string | null;
  room: string | null;
  bed: string | null;
  area_name: string | null;
}

/** GET /api/devices/{id}/baseline-info 归一化结果。 */
export interface VoiceBaselineInfo {
  device: VoiceDeviceRef | null;
  inmate: VoiceInmateRef | null;
  /** 无基线时为 null（后端也可能返回空对象，由页面按 sample_count/quality/dimensions 判断）。 */
  baseline: (VoiceBaselineSummary & { dimensions: VoiceDim[] }) | null;
  /** true = 后端还没提供 baseline-info，已回退到 GET /api/devices/{id}/baseline。 */
  fallback: boolean;
}

/** 单段待上传 WAV（base64 不含 data: 前缀）。 */
export interface VoiceWavFile {
  name: string;
  b64: string;
}

/** PUT /api/devices/{id}/baseline 归一化结果。 */
export interface VoiceBaselineSaveResult {
  ok: boolean;
  quality: string;
  sample_count: number;
  dimensions: VoiceDim[];
  warning: string | null;
}

/** POST /api/devices/{id}/record-baseline 归一化结果。 */
export interface VoiceRecordResult {
  quality: string;
  sample_count: number;
  dimensions: VoiceDim[];
  device: VoiceDeviceRef | null;
  warning: string | null;
}

/** 样本库中的一段样本（GET /baseline-samples 的 samples[]）。 */
export interface VoiceBaselineSample {
  sample_id: string;
  /** 毫秒时间戳；后端给 ISO 字符串或秒级数字时已归一。 */
  created_at: number | null;
  seconds: number | null;
  /** 规范化小写来源：record（板子录制）/ upload（WAV 上传）/ 其它原样。 */
  source: string;
  usable: boolean;
  reason: string | null;
}

/** GET /api/devices/{id}/baseline-samples 归一化结果。 */
export interface VoiceSampleList {
  device_id: string | null;
  key: string | null;
  total: number;
  usable: number;
  min_required: number;
  /** 单设备音轨上限（后端 MAX_SAMPLES，默认 5）。 */
  limit: number;
  samples: VoiceBaselineSample[];
  warning: string | null;
}

/** 增删样本后的计数变化（record / upload / delete 共用）。 */
export interface VoiceSampleCounts {
  total: number;
  usable: number;
  warning: string | null;
}

/** POST /baseline-samples/record 归一化结果。 */
export interface VoiceSampleRecordResult extends VoiceSampleCounts {
  ok: boolean;
  device_id: string | null;
  sample: VoiceBaselineSample | null;
}

/** 上传失败的单段 WAV。 */
export interface VoiceSampleUploadFailure {
  name: string;
  reason: string;
}

/** POST /baseline-samples/upload 归一化结果。 */
export interface VoiceSampleUploadResult extends VoiceSampleCounts {
  ok: boolean;
  added: number;
  failed: VoiceSampleUploadFailure[];
}

/** DELETE /baseline-samples/{sample_id} 归一化结果。 */
export interface VoiceSampleDeleteResult extends VoiceSampleCounts {
  ok: boolean;
  device_id: string | null;
  sample_id: string;
}

/** DELETE /baseline-samples（清空全部）归一化结果。 */
export interface VoiceSampleClearResult extends VoiceSampleCounts {
  ok: boolean;
  device_id: string | null;
  removed: number;
}

/** POST /api/devices/{id}/baseline-build 归一化结果。 */
export interface VoiceBuildResult {
  ok: boolean;
  device_id: string | null;
  key: string | null;
  quality: string;
  sample_count: number;
  dimensions: VoiceDim[];
  warning: string | null;
}

/** POST /api/devices/{id}/baseline-profile 归一化结果。 */
export interface VoiceProfileResult {
  ok: boolean;
  name: string;
  samples: number;
  has_baseline: boolean;
}

/* ---------------- 归一化实现 ---------------- */

function normalizeDim(raw: unknown): VoiceDim | null {
  const obj = asRecord(raw);
  if (!obj) return null;
  const key = toText(obj.key) || toText(obj.name);
  if (!key) return null;
  return {
    key,
    label: toText(obj.label) || key,
    unit: toText(obj.unit),
    median: toNumber(obj.median),
    mad: toNumber(obj.mad),
  };
}

function normalizeDims(raw: unknown): VoiceDim[] {
  if (!Array.isArray(raw)) return [];
  const dims: VoiceDim[] = [];
  for (const item of raw) {
    const dim = normalizeDim(item);
    if (dim) dims.push(dim);
  }
  return dims;
}

function normalizeBaselineSummary(raw: unknown): VoiceBaselineSummary | null {
  const obj = asRecord(raw);
  if (!obj) return null;
  return {
    quality: toText(obj.quality),
    sample_count: toInteger(obj.sample_count),
    updated_at: toNumber(obj.updated_at),
    created_at: toNumber(obj.created_at),
    source: toText(obj.source) || null,
    key: toText(obj.key) || null,
  };
}

function emptySummary(): VoiceBaselineSummary {
  return { quality: "", sample_count: 0, updated_at: null, created_at: null, source: null, key: null };
}

function normalizeDeviceRef(raw: unknown): VoiceDeviceRef | null {
  const obj = asRecord(raw);
  if (!obj) return null;
  const ref: VoiceDeviceRef = {
    device_id: toText(obj.device_id) || null,
    node_id: toText(obj.node_id) || null,
    inmate_id: toText(obj.inmate_id) || null,
    inmate_name: toText(obj.inmate_name) || null,
  };
  if (!ref.device_id && !ref.node_id && !ref.inmate_id && !ref.inmate_name) return null;
  return ref;
}

function normalizeInmateRef(raw: unknown): VoiceInmateRef | null {
  const obj = asRecord(raw);
  if (!obj) return null;
  const ref: VoiceInmateRef = {
    inmate_id: toText(obj.inmate_id) || null,
    inmate_no: toText(obj.inmate_no) || null,
    name: toText(obj.name) || null,
    room: toText(obj.room) || null,
    bed: toText(obj.bed) || null,
    area_name: toText(obj.area_name) || null,
  };
  if (!ref.inmate_id && !ref.name && !ref.inmate_no) return null;
  return ref;
}

/** 从任意一层对象里取 dimensions/dims 数组（baseline-info 与旧 baseline 两种形状都兼容）。 */
function pickDims(...sources: Array<Record<string, unknown> | null>): VoiceDim[] {
  for (const source of sources) {
    if (!source) continue;
    const dims = normalizeDims(source.dimensions ?? source.dims);
    if (dims.length > 0) return dims;
  }
  return [];
}

/** GET /api/devices/{id}/baseline-info 响应 -> VoiceBaselineInfo。 */
function normalizeBaselineInfo(raw: unknown): VoiceBaselineInfo {
  const obj = asRecord(raw) ?? {};
  const baselineRaw = asRecord(obj.baseline);
  const summary = normalizeBaselineSummary(baselineRaw);
  const dimensions = pickDims(baselineRaw, obj);
  return {
    device: normalizeDeviceRef(obj.device),
    inmate: normalizeInmateRef(obj.inmate),
    baseline: summary || dimensions.length > 0 ? { ...(summary ?? emptySummary()), dimensions } : null,
    fallback: false,
  };
}

/** 旧 GET /api/devices/{id}/baseline 响应 -> VoiceBaselineInfo（回退路径）。 */
function normalizeLegacyBaseline(raw: unknown): VoiceBaselineInfo {
  const obj = asRecord(raw) ?? {};
  const exists = Boolean(obj.exists);
  const record = asRecord(obj.record);
  const dims = normalizeDims(obj.dims);
  if (!exists && !record) {
    return { device: null, inmate: null, baseline: null, fallback: true };
  }
  const summary = normalizeBaselineSummary(record) ?? emptySummary();
  return {
    device: {
      device_id: toText(obj.device_id) || null,
      node_id: toText(record?.node_id) || null,
      inmate_id: toText(record?.inmate_id) || null,
      inmate_name: null,
    },
    inmate: null,
    baseline: { ...summary, dimensions: dims },
    fallback: true,
  };
}

/* ---------------- 样本库归一化 ---------------- */

function normalizeSampleSource(value: unknown): string {
  return toText(value).toLowerCase();
}

function normalizeSample(raw: unknown): VoiceBaselineSample | null {
  const obj = asRecord(raw);
  if (!obj) return null;
  const sampleId = toText(obj.sample_id) || toText(obj.id);
  if (!sampleId) return null;
  const reason = toText(obj.reason) || null;
  return {
    sample_id: sampleId,
    created_at: toTimestamp(obj.created_at ?? obj.ts ?? obj.time),
    seconds: toNumber(obj.seconds ?? obj.duration),
    source: normalizeSampleSource(obj.source),
    // 缺字段时按「可用」处理，只有明确 false / 0 才算不可用
    usable: toBool(obj.usable, true),
    reason,
  };
}

function normalizeSamples(raw: unknown): VoiceBaselineSample[] {
  if (!Array.isArray(raw)) return [];
  const samples: VoiceBaselineSample[] = [];
  for (const item of raw) {
    const sample = normalizeSample(item);
    if (sample) samples.push(sample);
  }
  return samples;
}

/** GET /baseline-samples 响应 -> VoiceSampleList（total/usable 缺失时按 samples 统计兜底）。 */
function normalizeSampleList(raw: unknown): VoiceSampleList {
  const obj = asRecord(raw) ?? {};
  const samples = normalizeSamples(obj.samples);
  const totalRaw = toNumber(obj.total);
  const usableRaw = toNumber(obj.usable);
  const minRaw = toInteger(obj.min_required);
  return {
    device_id: toText(obj.device_id) || null,
    key: toText(obj.key) || null,
    total: totalRaw === null ? samples.length : Math.max(0, Math.trunc(totalRaw)),
    usable:
      usableRaw === null
        ? samples.filter((sample) => sample.usable).length
        : Math.max(0, Math.trunc(usableRaw)),
    min_required: Math.max(1, minRaw || DEFAULT_MIN_SAMPLES),
    limit: Math.max(1, toInteger(obj.limit) || 5),
    samples,
    warning: toText(obj.warning) || null,
  };
}

/** record / upload / delete 三个接口共用的计数归一化。 */
function normalizeSampleCounts(raw: unknown): VoiceSampleCounts {
  const obj = asRecord(raw) ?? {};
  return {
    total: Math.max(0, toInteger(obj.total)),
    usable: Math.max(0, toInteger(obj.usable)),
    warning: toText(obj.warning) || null,
  };
}

function normalizeSampleFailures(raw: unknown): VoiceSampleUploadFailure[] {
  if (!Array.isArray(raw)) return [];
  const failures: VoiceSampleUploadFailure[] = [];
  for (const item of raw) {
    const obj = asRecord(item);
    const name = obj ? toText(obj.name) : toText(item);
    const reason = obj ? toText(obj.reason) || toText(obj.message) : "";
    if (!name && !reason) continue;
    failures.push({ name, reason });
  }
  return failures;
}

/** POST /baseline-build 响应 -> VoiceBuildResult。 */
function normalizeBuildResult(raw: unknown): VoiceBuildResult {
  const obj = asRecord(raw) ?? {};
  const baseline = asRecord(obj.baseline) ?? {};
  return {
    ok: toBool(obj.ok, true),
    device_id: toText(obj.device_id) || null,
    key: toText(obj.key) || toText(baseline.key) || null,
    quality: toText(obj.quality) || toText(baseline.quality),
    sample_count: toInteger(obj.sample_count) || toInteger(baseline.sample_count),
    dimensions: pickDims(obj, baseline),
    warning: toText(obj.warning) || null,
  };
}

/* ---------------- 对外接口 ---------------- */

/** 设备下拉数据源（GET /api/devices；含 baseline 摘要，便于标注是否已建基线）。 */
export function fetchVoiceDevices(signal?: AbortSignal): Promise<ItemsResponse<DeviceWithBaseline>> {
  return fetchDevices({}, signal);
}

/**
 * 基线详情：优先新接口 baseline-info；后端未上线该路由时自动回退旧 baseline 接口，
 * 保证页面在 be-data 合入前后都能看到四维/质量/样本。
 */
export async function fetchVoiceBaselineInfo(
  deviceId: string,
  signal?: AbortSignal,
): Promise<VoiceBaselineInfo> {
  const encoded = encodeURIComponent(deviceId);
  try {
    const raw = await request<unknown>("GET", "/api/devices/" + encoded + "/baseline-info", undefined, signal);
    return normalizeBaselineInfo(raw);
  } catch (error) {
    if (!isRouteMissing(error)) throw error;
    const legacy = await request<unknown>("GET", "/api/devices/" + encoded + "/baseline", undefined, signal);
    return normalizeLegacyBaseline(legacy);
  }
}

/**
 * 上传 WAV 校准基线（现有 PUT /api/devices/{id}/baseline）。
 * 该接口现网实现是 JSON + base64，不是 multipart；字段名 source/files/name/b64 与后端一致。
 */
export async function uploadVoiceBaselineWav(
  deviceId: string,
  files: VoiceWavFile[],
): Promise<VoiceBaselineSaveResult> {
  const raw = await request<unknown>(
    "PUT",
    "/api/devices/" + encodeURIComponent(deviceId) + "/baseline",
    { source: "wav", files },
  );
  const obj = asRecord(raw) ?? {};
  const record = asRecord(obj.record) ?? {};
  const summary = normalizeBaselineSummary(record) ?? emptySummary();
  return {
    ok: obj.ok !== false,
    quality: summary.quality,
    sample_count: summary.sample_count,
    dimensions: normalizeDims(obj.dims),
    warning: toText(obj.warning) || null,
  };
}

/**
 * 板子录制建基线（POST /api/devices/{id}/record-baseline，body {seconds}）。
 * 服务端经边缘 127.0.0.1:8765/record 取 N 秒音频后走与 PUT baseline 相同的建基线逻辑。
 */
export async function recordVoiceBaseline(
  deviceId: string,
  seconds: number = DEFAULT_RECORD_SECONDS,
): Promise<VoiceRecordResult> {
  const raw = await request<unknown>(
    "POST",
    "/api/devices/" + encodeURIComponent(deviceId) + "/record-baseline",
    { seconds },
  );
  const obj = asRecord(raw) ?? {};
  const baseline = asRecord(obj.baseline) ?? {};
  const dimensions = pickDims(baseline, obj);
  const device = normalizeDeviceRef(obj.device);
  return {
    quality: toText(obj.quality) || toText(baseline.quality),
    sample_count: toInteger(obj.sample_count) || toInteger(baseline.sample_count),
    dimensions,
    device,
    warning: toText(obj.warning) || null,
  };
}

/* ---------------- 样本库（累积样本 -> 显式建基线） ---------------- */

/** 样本库路径集中构造，保证路径只出现在本文件。 */
function samplesPath(deviceId: string, suffix = ""): string {
  return "/api/devices/" + encodeURIComponent(deviceId) + "/baseline-samples" + suffix;
}

/** 样本库列表：GET /api/devices/{id}/baseline-samples。 */
export async function fetchVoiceBaselineSamples(
  deviceId: string,
  signal?: AbortSignal,
): Promise<VoiceSampleList> {
  const raw = await request<unknown>("GET", samplesPath(deviceId), undefined, signal);
  return normalizeSampleList(raw);
}

/** 板子录制并追加一段样本：POST /baseline-samples/record（body {seconds}）。 */
export async function recordVoiceBaselineSample(
  deviceId: string,
  seconds: number = DEFAULT_RECORD_SECONDS,
  overwriteOldest: boolean = false,
): Promise<VoiceSampleRecordResult> {
  const raw = await request<unknown>("POST", samplesPath(deviceId, "/record"), { seconds, overwrite_oldest: overwriteOldest });
  const obj = asRecord(raw) ?? {};
  return {
    ok: toBool(obj.ok, true),
    device_id: toText(obj.device_id) || null,
    sample: normalizeSample(obj.sample),
    ...normalizeSampleCounts(obj),
  };
}

/** 上传 WAV 并追加样本：POST /baseline-samples/upload（body {files:[{name,b64}]}）。 */
export async function uploadVoiceBaselineSamples(
  deviceId: string,
  files: VoiceWavFile[],
  overwriteOldest: boolean = false,
): Promise<VoiceSampleUploadResult> {
  const raw = await request<unknown>("POST", samplesPath(deviceId, "/upload"), { files, overwrite_oldest: overwriteOldest });
  const obj = asRecord(raw) ?? {};
  const failed = normalizeSampleFailures(obj.failed);
  const addedRaw = toNumber(obj.added);
  const added =
    addedRaw === null ? Math.max(0, files.length - failed.length) : Math.max(0, Math.trunc(addedRaw));
  return {
    ok: toBool(obj.ok, true),
    added,
    failed,
    ...normalizeSampleCounts(obj),
  };
}

/** 删除一段样本：DELETE /baseline-samples/{sample_id}。 */
export async function deleteVoiceBaselineSample(
  deviceId: string,
  sampleId: string,
): Promise<VoiceSampleDeleteResult> {
  const raw = await request<unknown>(
    "DELETE",
    samplesPath(deviceId, "/" + encodeURIComponent(sampleId)),
  );
  const obj = asRecord(raw) ?? {};
  return {
    ok: toBool(obj.ok, true),
    device_id: toText(obj.device_id) || null,
    sample_id: toText(obj.sample_id) || sampleId,
    ...normalizeSampleCounts(obj),
  };
}

/** 清空该设备全部样本：DELETE /baseline-samples（不影响已建基线）。 */
export async function clearVoiceBaselineSamples(deviceId: string): Promise<VoiceSampleClearResult> {
  const raw = await request<unknown>("DELETE", samplesPath(deviceId));
  const obj = asRecord(raw) ?? {};
  const counts = normalizeSampleCounts(obj);
  return {
    ok: toBool(obj.ok, true),
    device_id: toText(obj.device_id) || null,
    removed: Math.max(0, toInteger(obj.removed)),
    ...counts,
  };
}

/** 用当前样本库显式建立 / 重建基线：POST /api/devices/{id}/baseline-build。 */
export async function buildVoiceBaseline(deviceId: string): Promise<VoiceBuildResult> {
  const raw = await request<unknown>(
    "POST",
    "/api/devices/" + encodeURIComponent(deviceId) + "/baseline-build",
  );
  return normalizeBuildResult(raw);
}

/** 把当前样本另存为 Demo 档案：POST /api/devices/{id}/baseline-profile（body {name}）。 */
export async function createVoiceBaselineProfile(
  deviceId: string,
  name: string,
): Promise<VoiceProfileResult> {
  const raw = await request<unknown>(
    "POST",
    "/api/devices/" + encodeURIComponent(deviceId) + "/baseline-profile",
    { name },
  );
  const obj = asRecord(raw) ?? {};
  return {
    ok: toBool(obj.ok, true),
    name: toText(obj.name) || name,
    samples: toInteger(obj.samples) || toInteger(obj.sample_count),
    has_baseline: toBool(obj.has_baseline, false),
  };
}


/** 对照档案（sy_data/emotion_demo/profiles/<name>）。 */
export interface EmotionProfileItem {
  name: string;
  quality: string;
  samples: number;
}

/** GET /api/emotion/profiles 响应。 */
export interface EmotionProfilesResponse {
  items: EmotionProfileItem[];
}

/** 实时消息（带音频）候选。 */
export interface EmotionVoiceItem {
  message_id: number;
  ts: number;
  text: string;
  level: number | null;
  node_id: string;
  has_audio: boolean;
}

/** GET /api/emotion/recent-voice：最近可回听的消息。 */
export async function fetchRecentVoice(
  limit = 15,
  signal?: AbortSignal,
): Promise<EmotionVoiceItem[]> {
  const payload = await request<unknown>(
    "GET",
    "/api/emotion/recent-voice?limit=" + encodeURIComponent(String(limit)),
    undefined,
    signal,
  );
  const body = unwrapEmotionPayload(payload) as { items?: unknown } | null;
  const rows = Array.isArray(body?.items) ? body?.items ?? [] : [];
  return rows
    .map((row) => {
      const item = (row ?? {}) as Record<string, unknown>;
      const messageId = toInteger(item.message_id);
      if (!messageId) return null;
      return {
        message_id: messageId,
        ts: toTimestamp(item.ts) ?? 0,
        text: toText(item.text),
        level:
          item.level === null || item.level === undefined
            ? null
            : Number(item.level),
        node_id: toText(item.node_id),
        has_audio: toBool(item.has_audio, false),
      } satisfies EmotionVoiceItem;
    })
    .filter((item): item is EmotionVoiceItem => item !== null);
}

/** 用一条实时消息的原始录音分别按 A/B 基线打分。 */
export async function compareEmotionMessage(
  messageId: number,
  signal?: AbortSignal,
): Promise<EmotionCompareResponse> {
  const payload = await request<unknown>(
    "POST",
    "/api/emotion/compare-message",
    { message_id: messageId },
    signal,
  );
  const data = unwrapEmotionPayload(payload);
  const results: EmotionCompareResult[] = [];
  if (Array.isArray(data.results)) {
    for (const item of data.results) {
      const result = normalizeCompareResult(item);
      if (result) results.push(result);
    }
  }
  const rangesRaw = asRecord(data.ranges) ?? {};
  const ranges: Partial<Record<EmotionSlot, EmotionRanges>> = {};
  const rangeA = normalizeEmotionRanges(rangesRaw.A);
  const rangeB = normalizeEmotionRanges(rangesRaw.B);
  if (rangeA) ranges.A = rangeA;
  if (rangeB) ranges.B = rangeB;
  const warning = toText(data.warning);
  return warning ? { results, ranges, warning } : { results, ranges };
}

/** 一键演示：自动挑一条「A 正常、B 偏离」的实时消息。 */
export interface EmotionContrastResult {
  message_id: number;
  ts: number;
  text: string;
  results: EmotionCompareResult[];
  ranges: Partial<Record<EmotionSlot, EmotionRanges>>;
  warning?: string;
  scanned?: number;
}

export async function findContrastMessage(
  limit = 12,
  signal?: AbortSignal,
): Promise<EmotionContrastResult> {
  const payload = await request<unknown>("POST", "/api/emotion/find-contrast?limit=" + limit, {}, signal);
  const data = unwrapEmotionPayload(payload);
  const results: EmotionCompareResult[] = [];
  if (Array.isArray(data.results)) {
    for (const item of data.results) {
      const result = normalizeCompareResult(item);
      if (result) results.push(result);
    }
  }
  const rangesRaw = asRecord(data.ranges) ?? {};
  const ranges: Partial<Record<EmotionSlot, EmotionRanges>> = {};
  const rangeA = normalizeEmotionRanges(rangesRaw.A);
  const rangeB = normalizeEmotionRanges(rangesRaw.B);
  if (rangeA) ranges.A = rangeA;
  if (rangeB) ranges.B = rangeB;
  return {
    message_id: toInteger(data.message_id),
    ts: toTimestamp(data.ts) ?? 0,
    text: toText(data.text),
    results,
    ranges,
    warning: toText(data.warning) || undefined,
    scanned: typeof data.scanned === "number" ? data.scanned : undefined,
  };
}

/** 用档案覆盖 A/B 临时基线。 */
export async function loadTempBaseline(
  slot: EmotionSlot,
  profile: string,
  signal?: AbortSignal,
): Promise<TempBaselineSnapshot> {
  const payload = await request<unknown>(
    "POST",
    "/api/emotion/temp-baselines/" + slot + "/load",
    { profile },
    signal,
  );
  return normalizeTempBaseline(unwrapEmotionPayload(payload), slot);
}

/** 取可用对照档案列表。 */
export async function fetchEmotionProfiles(
  signal?: AbortSignal,
): Promise<EmotionProfileItem[]> {
  const payload = await request<unknown>("GET", "/api/emotion/profiles", undefined, signal);
  const body = unwrapEmotionPayload(payload) as { items?: unknown } | null;
  const rows = Array.isArray(body?.items) ? body?.items ?? [] : [];
  return rows
    .map((row) => {
      const item = (row ?? {}) as Record<string, unknown>;
      const name = typeof item.name === "string" ? item.name.trim() : "";
      if (!name) return null;
      return {
        name,
        quality: typeof item.quality === "string" ? item.quality : "missing",
        samples: typeof item.samples === "number" ? item.samples : 0,
      } satisfies EmotionProfileItem;
    })
    .filter((item): item is EmotionProfileItem => item !== null);
}

/** 用档案样本做一次比对（不录音）。 */
export async function compareEmotionSample(
  profile: string,
  index?: number | null,
  signal?: AbortSignal,
): Promise<EmotionCompareResponse> {
  const payload = await request<unknown>(
    "POST",
    "/api/emotion/compare-sample",
    index === undefined || index === null ? { profile } : { profile, index },
    signal,
  );
  const data = unwrapEmotionPayload(payload);
  const results: EmotionCompareResult[] = [];
  if (Array.isArray(data.results)) {
    for (const item of data.results) {
      const result = normalizeCompareResult(item);
      if (result) results.push(result);
    }
  }
  const rangesRaw = asRecord(data.ranges) ?? {};
  const ranges: Partial<Record<EmotionSlot, EmotionRanges>> = {};
  const rangeA = normalizeEmotionRanges(rangesRaw.A);
  const rangeB = normalizeEmotionRanges(rangesRaw.B);
  if (rangeA) ranges.A = rangeA;
  if (rangeB) ranges.B = rangeB;
  return { results, ranges };
}

/* ---------------- 双人对照：现场临时基线（/api/emotion，不写库） ---------------- */

/** 临时基线的两个槽位：A = 采集对象，B = 系统声线。 */
export type EmotionSlot = "A" | "B";

/** 「录 5 秒 / 录一句」固定时长（秒），与后端 RECORD_SECONDS 一致。 */
export const TEMP_BASELINE_RECORD_SECONDS = 5;

/** 生成临时基线所需的最小样本数（后端 emotion_baseline.MIN_BASELINE_SAMPLES = 5）。 */
export const TEMP_BASELINE_MIN_SAMPLES = DEFAULT_MIN_SAMPLES;

/** 区间条展示的三条维度。 */
export type EmotionRangeKey = "f0_median" | "f0_iqr" | "rms_db_mean";

/** 单个特征的稳健区间：中位数 + low / high（后端按 median ± 2×scale 计算）。 */
export interface EmotionRange {
  median: number | null;
  low: number | null;
  high: number | null;
}

/** 三条区间；后端 feature_stats 缺项时对应键可能不存在。 */
export interface EmotionRanges {
  f0_median?: EmotionRange;
  f0_iqr?: EmotionRange;
  rms_db_mean?: EmotionRange;
}

/** A/B 槽位临时基线的当前状态（record / build / GET 归一化后的并集）。 */
export interface TempBaselineSnapshot {
  slot: EmotionSlot | null;
  sample_count: number;
  /** ok（≥5 段）/ insufficient（<5 段）/ 空串（未采集）。 */
  quality: string;
  /** true = 该槽位已生成基线（可参与比对）；录新样本后后端会清空，需重新 build。 */
  usable: boolean;
  ranges: EmotionRanges | null;
  updated_at: number | null;  /** 已载入的档案名（现场录制时为空串）。 */
  source?: string;
}

/** POST /api/emotion/temp-baselines/{slot}/record 归一化结果。 */
export interface TempBaselineRecordResult {
  slot: EmotionSlot | null;
  sample_count: number;
  quality: string;
  usable: boolean;
  dims: Record<string, number | null>;
  reason: string | null;
}

/** GET /api/emotion/temp-baselines 归一化结果。 */
export interface TempBaselineList {
  slots: Partial<Record<EmotionSlot, TempBaselineSnapshot>>;
}

/** 单个槽位的比对结论。 */
export interface EmotionCompareResult {
  slot: EmotionSlot;
  /** 正常 / 亢奋 / 低落 / 未评估（后端 _label）。 */
  label: string;
  deviation: number | null;
  direction: number | null;
  /** normal / warn / alarm；未评估时为 null。 */
  level: string;
  /** 基线质量 ok / insufficient；未建基线时后端给 missing。 */
  quality: string;
}

/** POST /api/emotion/compare-record 归一化结果。 */
export interface EmotionCompareResponse {
  /** 质量提示（如削波/偏响），有值表示结果仅供参考。 */
  warning?: string;
  results: EmotionCompareResult[];
  /** 后端按槽位返回的区间（未建基线为空对象），当前页面不展示，保留以便后续扩展。 */
  ranges: Partial<Record<EmotionSlot, EmotionRanges>>;
}

function normalizeEmotionSlot(value: unknown): EmotionSlot | null {
  const text = toText(value).toUpperCase();
  return text === "A" || text === "B" ? text : null;
}

function normalizeEmotionRange(raw: unknown): EmotionRange | null {
  const obj = asRecord(raw);
  if (!obj) return null;
  const range: EmotionRange = {
    median: toNumber(obj.median),
    low: toNumber(obj.low),
    high: toNumber(obj.high),
  };
  if (range.median === null && range.low === null && range.high === null) return null;
  return range;
}

function normalizeEmotionRanges(raw: unknown): EmotionRanges | null {
  const obj = asRecord(raw);
  if (!obj) return null;
  const ranges: EmotionRanges = {};
  const f0Median = normalizeEmotionRange(obj.f0_median);
  const f0Iqr = normalizeEmotionRange(obj.f0_iqr);
  const rmsDbMean = normalizeEmotionRange(obj.rms_db_mean);
  if (f0Median) ranges.f0_median = f0Median;
  if (f0Iqr) ranges.f0_iqr = f0Iqr;
  if (rmsDbMean) ranges.rms_db_mean = rmsDbMean;
  if (!f0Median && !f0Iqr && !rmsDbMean) return null;
  return ranges;
}

/** 双人对照新接口统一 {ok, data} 信封；兼容后端直接返回裸对象的实现。 */
function unwrapEmotionPayload(raw: unknown): Record<string, unknown> {
  const obj = asRecord(raw);
  if (!obj) return {};
  return asRecord(obj.data) ?? obj;
}

function normalizeDimValues(raw: unknown): Record<string, number | null> {
  const obj = asRecord(raw);
  if (!obj) return {};
  const dims: Record<string, number | null> = {};
  for (const [key, value] of Object.entries(obj)) dims[key] = toNumber(value);
  return dims;
}

/** record / build / GET 的槽位状态归一化（缺字段给安全默认值）。 */
function normalizeTempBaseline(raw: unknown, fallbackSlot: EmotionSlot | null = null): TempBaselineSnapshot {
  const obj = asRecord(raw) ?? {};
  return {
    source: toText(obj.source),
    slot: normalizeEmotionSlot(obj.slot) ?? fallbackSlot,
    sample_count: Math.max(0, toInteger(obj.sample_count)),
    quality: toText(obj.quality),
    usable: toBool(obj.usable, false),
    ranges: normalizeEmotionRanges(obj.ranges),
    updated_at: toTimestamp(obj.updated_at),
  };
}

function normalizeTempBaselineRecord(raw: unknown, slot: EmotionSlot): TempBaselineRecordResult {
  const obj = asRecord(raw) ?? {};
  return {
    slot: normalizeEmotionSlot(obj.slot) ?? slot,
    sample_count: Math.max(0, toInteger(obj.sample_count)),
    quality: toText(obj.quality),
    usable: toBool(obj.usable, true),
    dims: normalizeDimValues(obj.dims),
    reason: toText(obj.reason) || null,
  };
}

function normalizeCompareResult(raw: unknown): EmotionCompareResult | null {
  const obj = asRecord(raw);
  if (!obj) return null;
  const slot = normalizeEmotionSlot(obj.slot);
  if (!slot) return null;
  return {
    slot,
    label: toText(obj.label) || "未评估",
    deviation: toNumber(obj.deviation),
    direction: toNumber(obj.direction),
    level: toText(obj.level),
    quality: toText(obj.quality),
  };
}

function tempBaselinesPath(suffix = ""): string {
  return "/api/emotion/temp-baselines" + suffix;
}

/** 现场录一段（默认 5 秒）追加到 A/B 临时基线。 */
export async function recordTempBaseline(
  slot: EmotionSlot,
  seconds: number = TEMP_BASELINE_RECORD_SECONDS,
): Promise<TempBaselineRecordResult> {
  const raw = await request<unknown>("POST", tempBaselinesPath("/" + encodeURIComponent(slot) + "/record"), {
    seconds,
  });
  return normalizeTempBaselineRecord(unwrapEmotionPayload(raw), slot);
}

/** 用已录样本生成临时基线；后端样本不足时会抛 400（E_SAMPLES）。 */
export async function buildTempBaseline(slot: EmotionSlot): Promise<TempBaselineSnapshot> {
  const raw = await request<unknown>("POST", tempBaselinesPath("/" + encodeURIComponent(slot) + "/build"));
  return normalizeTempBaseline(unwrapEmotionPayload(raw), slot);
}

/** 读取 A/B 两条临时基线的当前状态（GET 一定会返回两个槽位）。 */
export async function fetchTempBaselines(signal?: AbortSignal): Promise<TempBaselineList> {
  const raw = await request<unknown>("GET", tempBaselinesPath(), undefined, signal);
  const data = unwrapEmotionPayload(raw);
  const slotsRaw = asRecord(data.slots) ?? {};
  return {
    slots: {
      A: normalizeTempBaseline(slotsRaw.A, "A"),
      B: normalizeTempBaseline(slotsRaw.B, "B"),
    },
  };
}

/** 现场录一句（默认 5 秒），分别用 A/B 两条临时基线打分。 */
export async function compareEmotionRecord(
  seconds: number = TEMP_BASELINE_RECORD_SECONDS,
): Promise<EmotionCompareResponse> {
  const raw = await request<unknown>("POST", "/api/emotion/compare-record", { seconds });
  const data = unwrapEmotionPayload(raw);
  const results: EmotionCompareResult[] = [];
  if (Array.isArray(data.results)) {
    for (const item of data.results) {
      const result = normalizeCompareResult(item);
      if (result) results.push(result);
    }
  }
  const rangesRaw = asRecord(data.ranges) ?? {};
  const ranges: Partial<Record<EmotionSlot, EmotionRanges>> = {};
  const rangeA = normalizeEmotionRanges(rangesRaw.A);
  const rangeB = normalizeEmotionRanges(rangesRaw.B);
  if (rangeA) ranges.A = rangeA;
  if (rangeB) ranges.B = rangeB;
  return { results, ranges };
}

/** 清空 A/B 两条临时基线（不写库，服务重启也会清空）。 */
export async function resetTempBaselines(): Promise<void> {
  await request<unknown>("POST", tempBaselinesPath("/reset"));
}
