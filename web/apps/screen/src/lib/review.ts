/**
 * 8502 复核页（情绪偏离 + 风险线索）前端纯逻辑（合同 §4 / §5.2，2026-12-21）。
 *
 * 这里集中：API 类型、URL/请求体构造、响应防御归一、状态/标签映射、动作影响文案、
 * 消息复核入口解析、树下拉选项。不依赖 React / @wscf/shared 运行时，node --test 可直接锁定。
 */
import type { Level } from "@wscf/shared";
import { audioUrl, messageAudioUrl } from "./audio.ts";
import { riskDirViewsFromArrays, riskMetaOf, type RiskDirView } from "./clues.ts";
import type { TreeArea } from "./screenTree.ts";

/* ============================== 基础类型 ============================== */

export type ReviewKind = "clue" | "emotion";
export type ReviewDecision = "confirmed" | "false_positive" | "recheck";
export type ReviewStatus = "pending" | "confirmed" | "false_positive" | "recheck";
export type ReviewStatusFilter = ReviewStatus | "all";
export type ReviewKindFilter = "all" | ReviewKind;
export type ReviewTag = "l1" | "l2" | "亢奋" | "低落";
export type ReviewTagFilter = "all" | ReviewTag;
export type ReviewPushStatus = "pending" | "acked" | "withdrawn";
export type ReviewEmotionLevel = "normal" | "warn" | "alarm";

/** 打开复核页时要选中的复核项（线索卡/消息入口）；null = 只打开列表。 */
export interface ReviewSeed {
  kind: ReviewKind;
  id: string;
}

/** 列表默认/最大条数（合同 §4.1：limit 默认 50，最大 200）。 */
export const REVIEW_PAGE_LIMIT = 50;
export const REVIEW_MAX_LIMIT = 200;
/** 备注最大长度（合同 §4.3：note <= 500 字）。 */
export const REVIEW_NOTE_MAX = 500;

export const REVIEW_STATUS_LABELS: Record<ReviewStatus, string> = {
  pending: "待复核",
  confirmed: "已确认",
  false_positive: "误报",
  recheck: "待复查",
};

export const REVIEW_KIND_LABELS: Record<ReviewKind, string> = {
  clue: "线索",
  emotion: "情绪",
};

/** 复核状态筛选（默认待复核；合同 §5.2 顺序：待复核/已确认/误报/待复查/全部）。 */
export const REVIEW_STATUS_FILTER_OPTIONS: ReadonlyArray<{
  value: ReviewStatusFilter;
  label: string;
}> = [
  { value: "pending", label: "待复核" },
  { value: "confirmed", label: "已确认" },
  { value: "false_positive", label: "误报" },
  { value: "recheck", label: "待复查" },
  { value: "all", label: "全部" },
];

/** 类型筛选（默认全部）。 */
export const REVIEW_KIND_FILTER_OPTIONS: ReadonlyArray<{
  value: ReviewKindFilter;
  label: string;
}> = [
  { value: "all", label: "全部" },
  { value: "clue", label: "线索" },
  { value: "emotion", label: "情绪" },
];

/** 标签筛选（默认全部；clue 标签 L1/L2，emotion 标签 亢奋/低落）。 */
export const REVIEW_TAG_FILTER_OPTIONS: ReadonlyArray<{
  value: ReviewTagFilter;
  label: string;
}> = [
  { value: "all", label: "全部" },
  { value: "l1", label: "L1" },
  { value: "l2", label: "L2" },
];

export const REVIEW_EMOTION_LEVEL_LABELS: Record<ReviewEmotionLevel, string> = {
  normal: "正常范围",
  warn: "轻度偏离",
  alarm: "显著偏离",
};

/** 合同 §4.2：AI 语义结论 label -> 中文。 */
export const REVIEW_AI_LABEL_ZH: Record<string, string> = {
  real_risk: "实时风险",
  reported: "转述",
  fiction: "影视虚构",
  test: "测试",
  uncertain: "不确定",
  unavailable: "不可用",
};

export const REVIEW_NO_AI_TEXT = "无 AI 复核/批注";
export const REVIEW_NO_CLUE_TEXT = "无关联线索 · 情绪标签仅作辅助证据，不单独判级";

/** 四维固定展示顺序（与情绪偏离口径一致）。 */
export const REVIEW_DIM_ORDER: ReadonlyArray<readonly [string, string]> = [
  ["pitch", "音高"],
  ["rate", "语速"],
  ["loudness", "音量"],
  ["intonation", "语调"],
];

/* ============================== 筛选 ============================== */

export interface ReviewFilters {
  /** 默认 pending（合同 §5.2）。 */
  status: ReviewStatusFilter;
  /** 默认 all。 */
  kind: ReviewKindFilter;
  /** 默认 all（请求时不传 tag）。 */
  tag: ReviewTagFilter;
  /** 起止本地日界转 ms（含端点），null = 不限。 */
  fromMs: number | null;
  toMs: number | null;
  /** 可选范围（来自左树）；UI 只暴露监室/犯人下拉。 */
  areaId: string | null;
  cellId: string | null;
  inmateId: string | null;
}

/** 默认筛选：待复核 / 全部类型 / 全部标签 / 不限时间与范围。 */
export function createDefaultReviewFilters(): ReviewFilters {
  return {
    status: "pending",
    kind: "all",
    tag: "all",
    fromMs: null,
    toMs: null,
    areaId: null,
    cellId: null,
    inmateId: null,
  };
}

/** 毫秒 -> date input 的 yyyy-mm-dd（本地时区）；null/非法返回空串。 */
export function reviewDateInputValue(ms: number | null): string {
  if (ms === null || !Number.isFinite(ms)) return "";
  const date = new Date(ms);
  if (Number.isNaN(date.getTime())) return "";
  const pad = (value: number): string => (value < 10 ? "0" + value : String(value));
  return date.getFullYear() + "-" + pad(date.getMonth() + 1) + "-" + pad(date.getDate());
}

/** yyyy-mm-dd -> 本地当日 00:00:00.000 / 23:59:59.999；非法输入返回 null。 */
export function parseReviewDateInput(value: string, end: boolean): number | null {
  const matched = /^(\d{4})-(\d{2})-(\d{2})$/.exec(value.trim());
  if (!matched) return null;
  const year = Number(matched[1]);
  const month = Number(matched[2]);
  const day = Number(matched[3]);
  const date = new Date(year, month - 1, day);
  if (Number.isNaN(date.getTime())) return null;
  // 拒绝 2026-02-31 这类被 Date 自动进位的脏输入。
  if (date.getFullYear() !== year || date.getMonth() !== month - 1 || date.getDate() !== day) {
    return null;
  }
  if (end) {
    date.setHours(23, 59, 59, 999);
  } else {
    date.setHours(0, 0, 0, 0);
  }
  return date.getTime();
}

/* ============================== URL / 请求体 ============================== */

function clampLimit(limit: number): number {
  if (!Number.isFinite(limit)) return REVIEW_PAGE_LIMIT;
  return Math.min(REVIEW_MAX_LIMIT, Math.max(1, Math.trunc(limit)));
}

/**
 * GET /api/reviews 路径（合同 §4.1）：
 * status/kind/limit/offset 始终带；tag 仅非 all 时带（API 只接受 l1/l2/亢奋/低落）；
 * area/cell/inmate/from/to 仅非空时带（"任一筛选变化即重新请求"）。
 */
export function buildReviewsPath(
  filters: ReviewFilters,
  offset = 0,
  limit: number = REVIEW_PAGE_LIMIT,
): string {
  const params = new URLSearchParams();
  params.set("status", filters.status);
  params.set("kind", filters.kind);
  if (filters.tag !== "all") params.set("tag", filters.tag);
  if (filters.areaId) params.set("area_id", filters.areaId);
  if (filters.cellId) params.set("cell_id", filters.cellId);
  if (filters.inmateId) params.set("inmate_id", filters.inmateId);
  if (filters.fromMs !== null && Number.isFinite(filters.fromMs)) {
    params.set("from_ms", String(Math.trunc(filters.fromMs)));
  }
  if (filters.toMs !== null && Number.isFinite(filters.toMs)) {
    params.set("to_ms", String(Math.trunc(filters.toMs)));
  }
  params.set("limit", String(clampLimit(limit)));
  params.set("offset", String(Math.max(0, Math.trunc(Number.isFinite(offset) ? offset : 0))));
  return "/api/reviews?" + params.toString();
}

/** GET /api/reviews/{kind}/{id} 路径（合同 §4.2）。 */
export function buildReviewDetailPath(kind: ReviewKind, id: string): string {
  return "/api/reviews/" + kind + "/" + encodeURIComponent(id);
}

/** POST /api/reviews/{kind}/{id}/review 路径（合同 §4.3）。 */
export function buildReviewSubmitPath(kind: ReviewKind, id: string): string {
  return buildReviewDetailPath(kind, id) + "/review";
}

/** 提交复核请求体：decision + note（去首尾空白、截断到 500 字；空备注发送空串）。 */
export function buildReviewSubmitBody(
  decision: ReviewDecision,
  note: string,
): { decision: ReviewDecision; note: string } {
  return { decision, note: (note ?? "").trim().slice(0, REVIEW_NOTE_MAX) };
}

/* ============================== 防御读取 ============================== */

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function readText(value: unknown): string | null {
  if (typeof value !== "string") return null;
  const text = value.trim();
  return text ? text : null;
}

function readId(value: unknown): string | null {
  if (typeof value === "number" && Number.isFinite(value)) return String(value);
  return readText(value);
}

function readInt(value: unknown): number | null {
  if (typeof value === "number" && Number.isFinite(value)) return Math.trunc(value);
  if (typeof value === "string" && /^-?\d+$/.test(value.trim())) return Number(value.trim());
  return null;
}

function readNumber(value: unknown): number | null {
  if (typeof value === "number" && Number.isFinite(value)) return value;
  if (typeof value === "string" && value.trim() !== "") {
    const numeric = Number(value.trim());
    if (Number.isFinite(numeric)) return numeric;
  }
  return null;
}

function readLevel(value: unknown): Level | null {
  const numeric = readInt(value);
  return numeric === 1 || numeric === 2 || numeric === 3 ? (numeric as Level) : null;
}

function readStringList(value: unknown): string[] {
  if (!Array.isArray(value)) return [];
  const result: string[] = [];
  for (const item of value) {
    const text = readText(item);
    if (text) result.push(text);
  }
  return result;
}

/* ============================== 状态 / 标签映射 ============================== */

/** 复核状态归一：兼容英文枚举与中文标签；未知值回退 fallback（默认 pending）。 */
export function normalizeReviewStatus(
  value: unknown,
  fallback: ReviewStatus = "pending",
): ReviewStatus {
  const raw = (readText(value) ?? "").toLowerCase();
  if (raw === "pending" || raw === "待复核") return "pending";
  if (raw === "confirmed" || raw === "已确认" || raw === "确认") return "confirmed";
  if (raw === "false_positive" || raw === "false-positive" || raw === "误报") return "false_positive";
  if (raw === "recheck" || raw === "待复查") return "recheck";
  return fallback;
}

/** 人工复核动作归一：只认 confirmed / false_positive / recheck，其余 null。 */
export function normalizeReviewDecision(value: unknown): ReviewDecision | null {
  const raw = (readText(value) ?? "").toLowerCase();
  if (raw === "confirmed") return "confirmed";
  if (raw === "false_positive" || raw === "false-positive") return "false_positive";
  if (raw === "recheck") return "recheck";
  return null;
}

/** 复核对象类型归一：只认 clue / emotion。 */
export function normalizeReviewKind(value: unknown): ReviewKind | null {
  const raw = (readText(value) ?? "").toLowerCase();
  return raw === "clue" || raw === "emotion" ? raw : null;
}

export function reviewStatusLabel(status: ReviewStatus): string {
  return REVIEW_STATUS_LABELS[status] ?? status;
}

export function reviewKindLabel(kind: ReviewKind): string {
  return REVIEW_KIND_LABELS[kind] ?? kind;
}

export function reviewEmotionLevelLabel(level: ReviewEmotionLevel | null | undefined): string {
  if (!level) return "—";
  return REVIEW_EMOTION_LEVEL_LABELS[level] ?? level;
}

/** 线索 grade_status -> 中文（待复核 / 已复核 / 关闭）。 */
export function reviewGradeStatusLabel(value: string | null | undefined): string {
  const raw = (value ?? "").trim();
  if (!raw) return "—";
  const key = raw.toLowerCase();
  if (key === "pending" || raw === "待复核") return "待复核";
  if (key === "reviewed" || raw === "已复核") return "已复核";
  if (key === "closed" || raw === "关闭" || raw === "已关闭") return "关闭";
  return raw;
}

/** 推送状态 -> 中文（无推送 / 待签收 / 已签收 / 已撤回）。 */
export function reviewPushStatusLabel(status: string | null | undefined): string {
  const raw = (status ?? "").trim().toLowerCase();
  if (raw === "pending") return "待签收";
  if (raw === "acked") return "已签收";
  if (raw === "withdrawn") return "已撤回";
  return "无推送";
}

/* ============================== 归一：列表项 ============================== */

/** 列表项（合同 §4.1）。 */
export interface ReviewItem {
  kind: ReviewKind;
  id: string;
  ts: number;
  level: Level | null;
  emotion: string | null;
  emotion_score: number | null;
  risk_dir: string | null;
  risk_label: string | null;
  status: ReviewStatus;
  status_label: string;
  note: string | null;
  reviewer: string | null;
  reviewed_at: number | null;
  room: string | null;
  inmate_id: string | null;
  inmate_name: string | null;
  node_id: string | null;
  text: string;
  audio_available: boolean;
  audio_url: string | null;
  clue_id: string | null;
  message_id: number | null;
}

export interface ReviewListData {
  items: ReviewItem[];
  total: number;
  limit: number;
  offset: number;
}

function fallbackAudioUrl(kind: ReviewKind, clueId: string | null, messageId: number | null): string | null {
  if (kind === "clue") return clueId ? audioUrl(clueId) : null;
  return messageId !== null ? messageAudioUrl(messageId) : null;
}

/** 单条列表项防御归一：缺 kind/id 的脏数据丢弃，其余缺字段降级（不伪造）。 */
export function normalizeReviewItem(raw: unknown): ReviewItem | null {
  if (!isRecord(raw)) return null;
  const kind = normalizeReviewKind(raw.kind);
  if (!kind) return null;
  const clueId = readId(raw.clue_id);
  const messageId = readInt(raw.message_id ?? (kind === "emotion" ? raw.id : null));
  // 合同 §1.2/§4.1：emotion 的 id 恒为 str(message_id)；clue 的 id 为 clue_id。
  const id =
    kind === "emotion"
      ? messageId !== null
        ? String(messageId)
        : null
      : readId(raw.id ?? clueId);
  if (!id) return null;
  const ts = readInt(raw.ts) ?? 0;
  const status = normalizeReviewStatus(raw.status ?? raw.review_status, "pending");
  const audioUrlRaw = readText(raw.audio_url);
  const audioAvailable =
    raw.audio_available === true || (raw.audio_available === undefined && audioUrlRaw !== null);
  return {
    kind,
    id,
    ts,
    level: readLevel(raw.level),
    emotion: readText(raw.emotion),
    emotion_score: readNumber(raw.emotion_score),
    risk_dir: readText(raw.risk_dir),
    risk_label: readText(raw.risk_label),
    status,
    status_label: readText(raw.status_label) ?? REVIEW_STATUS_LABELS[status],
    note: readText(raw.note),
    reviewer: readText(raw.reviewer),
    reviewed_at: readInt(raw.reviewed_at),
    room: readText(raw.room),
    inmate_id: readId(raw.inmate_id),
    inmate_name: readText(raw.inmate_name),
    node_id: readId(raw.node_id),
    text: readText(raw.text) ?? "",
    audio_available: audioAvailable,
    audio_url:
      audioUrlRaw ??
      (audioAvailable
        ? fallbackAudioUrl(kind, clueId ?? (kind === "clue" ? id : null), messageId)
        : null),
    clue_id: kind === "clue" ? clueId ?? id : clueId,
    message_id: messageId,
  };
}

/** 列表响应归一：items 去重（kind:id）、total 兜底、limit/offset 兜底；兼容裸数组。 */
export function normalizeReviewList(raw: unknown): ReviewListData {
  const empty: ReviewListData = { items: [], total: 0, limit: REVIEW_PAGE_LIMIT, offset: 0 };
  let list: unknown[] = [];
  let totalRaw: unknown = null;
  let limitRaw: unknown = null;
  let offsetRaw: unknown = null;
  if (Array.isArray(raw)) {
    list = raw;
  } else if (isRecord(raw)) {
    list = Array.isArray(raw.items) ? raw.items : Array.isArray(raw.reviews) ? raw.reviews : [];
    totalRaw = raw.total;
    limitRaw = raw.limit;
    offsetRaw = raw.offset;
  } else {
    return empty;
  }
  const items: ReviewItem[] = [];
  const seen = new Set<string>();
  for (const entry of list) {
    const item = normalizeReviewItem(entry);
    if (!item) continue;
    const key = reviewItemKey(item.kind, item.id);
    if (seen.has(key)) continue;
    seen.add(key);
    items.push(item);
  }
  const total = Math.max(readInt(totalRaw) ?? items.length, items.length);
  const limit = clampLimit(readInt(limitRaw) ?? REVIEW_PAGE_LIMIT);
  const offset = Math.max(0, readInt(offsetRaw) ?? 0);
  return { items, total, limit, offset };
}

export function reviewItemKey(kind: ReviewKind, id: string): string {
  return kind + ":" + id;
}

/** 加载更多：按 kind:id 去重后追加，保持服务端顺序。 */
export function mergeReviewItems(
  existing: readonly ReviewItem[],
  incoming: readonly ReviewItem[],
): ReviewItem[] {
  const seen = new Set(existing.map((item) => reviewItemKey(item.kind, item.id)));
  const result = [...existing];
  for (const item of incoming) {
    const key = reviewItemKey(item.kind, item.id);
    if (seen.has(key)) continue;
    seen.add(key);
    result.push(item);
  }
  return result;
}

/* ============================== 归一：详情 ============================== */

export interface ReviewMessage {
  message_id: number;
  ts: number;
  text: string;
  level: Level | null;
  emotion: string | null;
  emotion_score: number | null;
  audio_available: boolean;
  audio_url: string | null;
}

export interface ReviewEmotionDim {
  z: number | null;
  level: string;
  change: string | null;
}

/** 情绪偏离（合同 §4.2 emotion，无情绪证据时为 null）。 */
export interface ReviewEmotion {
  message_id: number | null;
  label: string | null;
  deviation: number | null;
  level: ReviewEmotionLevel | null;
  primary: string | null;
  evidence: string[];
  dims: Record<string, ReviewEmotionDim>;
  confidence: number | null;
  thresholds: { warn: number | null; alarm: number | null } | null;
}

export interface ReviewClue {
  clue_id: string;
  level: Level | null;
  risk_dir: string | null;
  risk_label: string | null;
  risk_dirs: string[];
  risk_labels: string[];
  reason_standard: string | null;
  evidence_quote: string | null;
  chair_summary: string | null;
  grade_status: string | null;
  review_status: ReviewStatus;
  review_status_label: string;
  push_status: ReviewPushStatus | null;
}

export interface ReviewAiSemantic {
  label: string | null;
  label_zh: string;
  model: string | null;
  reason: string | null;
  confidence: number | null;
  evidence_quotes: string[];
}

export interface ReviewAiCommittee {
  label: string | null;
  label_zh: string;
  model: string | null;
  reason: string | null;
  disagreement: boolean;
  risk_dir: string | null;
}

export interface ReviewAiAnnotation {
  status: string | null;
  status_label: string;
  valid: boolean | null;
  model: string | null;
  reason: string | null;
  plan: string | null;
  measures: string[];
  level_hint: string | null;
}

export interface ReviewAi {
  available: boolean;
  semantic: ReviewAiSemantic | null;
  committee: ReviewAiCommittee | null;
  annotation: ReviewAiAnnotation | null;
}

export interface ReviewRecordState {
  status: ReviewStatus;
  status_label: string;
  decision: ReviewDecision | null;
  note: string | null;
  reviewer: string | null;
  reviewed_at: number | null;
}

export interface ReviewDetail {
  kind: ReviewKind;
  id: string;
  ts: number;
  room: string | null;
  inmate_id: string | null;
  inmate_name: string | null;
  node_id: string | null;
  transcript: string;
  messages: ReviewMessage[];
  audio: { available: boolean; url: string | null; duration_ms: number | null };
  emotion: ReviewEmotion | null;
  clue: ReviewClue | null;
  ai: ReviewAi | null;
  review: ReviewRecordState;
  push: { status: ReviewPushStatus } | null;
  /** 标题/列表口径：clue 等级、emotion 标签、风险词。 */
  level: Level | null;
  emotion_label: string | null;
  risk_dir: string | null;
  risk_label: string | null;
}

function normalizeReviewMessage(raw: unknown): ReviewMessage | null {
  if (!isRecord(raw)) return null;
  const messageId = readInt(raw.message_id ?? raw.id);
  if (messageId === null) return null;
  const audioUrlRaw = readText(raw.audio_url);
  const audioAvailable =
    raw.audio_available === true || (raw.audio_available === undefined && audioUrlRaw !== null);
  return {
    message_id: messageId,
    ts: readInt(raw.ts) ?? 0,
    text: readText(raw.text) ?? readText(raw.content) ?? "",
    level: readLevel(raw.level),
    emotion: readText(raw.emotion),
    emotion_score: readNumber(raw.emotion_score),
    audio_available: audioAvailable,
    audio_url: audioUrlRaw ?? (audioAvailable ? messageAudioUrl(messageId) : null),
  };
}

function normalizeReviewEmotion(value: unknown): ReviewEmotion | null {
  if (!isRecord(value)) return null;
  const dims: Record<string, ReviewEmotionDim> = {};
  if (isRecord(value.dims)) {
    for (const [key, rawDim] of Object.entries(value.dims)) {
      if (!isRecord(rawDim)) continue;
      dims[key] = {
        z: readNumber(rawDim.z),
        level: readText(rawDim.level) ?? "",
        change: readText(rawDim.change),
      };
    }
  }
  const rawLevel = (readText(value.level) ?? "").toLowerCase();
  const level: ReviewEmotionLevel | null =
    rawLevel === "normal" || rawLevel === "warn" || rawLevel === "alarm"
      ? (rawLevel as ReviewEmotionLevel)
      : null;
  let thresholds: { warn: number | null; alarm: number | null } | null = null;
  if (isRecord(value.thresholds)) {
    const warn = readNumber(value.thresholds.warn);
    const alarm = readNumber(value.thresholds.alarm);
    if (warn !== null || alarm !== null) thresholds = { warn, alarm };
  }
  const result: ReviewEmotion = {
    message_id: readInt(value.message_id),
    label: readText(value.label),
    deviation: readNumber(value.deviation),
    level,
    primary: readText(value.primary),
    evidence: readStringList(value.evidence),
    dims,
    confidence: readNumber(value.confidence),
    thresholds,
  };
  const hasContent =
    result.label !== null ||
    result.deviation !== null ||
    result.level !== null ||
    result.primary !== null ||
    result.evidence.length > 0 ||
    Object.keys(result.dims).length > 0 ||
    result.confidence !== null;
  return hasContent ? result : null;
}

function normalizeReviewClue(value: unknown): ReviewClue | null {
  if (!isRecord(value)) return null;
  const clueId = readId(value.clue_id ?? value.id);
  if (!clueId) return null;
  const reviewStatus = normalizeReviewStatus(value.review_status ?? value.status, "pending");
  const pushRaw = (readText(value.push_status) ?? "").toLowerCase();
  const pushStatus: ReviewPushStatus | null =
    pushRaw === "pending" || pushRaw === "acked" || pushRaw === "withdrawn"
      ? (pushRaw as ReviewPushStatus)
      : null;
  return {
    clue_id: clueId,
    level: readLevel(value.level ?? value.grade),
    risk_dir: readText(value.risk_dir),
    risk_label: readText(value.risk_label),
    risk_dirs: readStringList(value.risk_dirs),
    risk_labels: readStringList(value.risk_labels),
    reason_standard: readText(value.reason_standard),
    evidence_quote: readText(value.evidence_quote),
    chair_summary: readText(value.chair_summary),
    grade_status: readText(value.grade_status),
    review_status: reviewStatus,
    review_status_label:
      readText(value.review_status_label) ?? REVIEW_STATUS_LABELS[reviewStatus],
    push_status: pushStatus,
  };
}

function normalizeAiSemantic(value: unknown): ReviewAiSemantic | null {
  if (!isRecord(value)) return null;
  const label = readText(value.label);
  const labelZh = readText(value.label_zh) ?? reviewAiLabelZh(label);
  const reason = readText(value.reason);
  const model = readText(value.model);
  const evidenceQuotes = readStringList(value.evidence_quotes ?? value.evidenceQuotes);
  const confidence = readNumber(value.confidence);
  const hasContent =
    label !== null || reason !== null || model !== null || evidenceQuotes.length > 0 || confidence !== null;
  if (!hasContent) return null;
  return { label, label_zh: labelZh, model, reason, confidence, evidence_quotes: evidenceQuotes };
}

function normalizeAiCommittee(value: unknown): ReviewAiCommittee | null {
  if (!isRecord(value)) return null;
  const label = readText(value.label);
  const labelZh = readText(value.label_zh) ?? reviewAiLabelZh(label);
  const reason = readText(value.reason);
  const model = readText(value.model) ?? readText(value.model_4b);
  const riskDir = readText(value.risk_dir);
  const hasContent = label !== null || reason !== null || model !== null || riskDir !== null;
  if (!hasContent) return null;
  return {
    label,
    label_zh: labelZh,
    model,
    reason,
    disagreement: value.disagreement === true,
    risk_dir: riskDir,
  };
}

function normalizeAiAnnotation(value: unknown): ReviewAiAnnotation | null {
  if (!isRecord(value)) return null;
  const summary = isRecord(value.summary) ? value.summary : null;
  const status = readText(value.status);
  const valid = typeof value.valid === "boolean" ? value.valid : null;
  const modelRaw = value.model;
  const model = isRecord(modelRaw) ? readText(modelRaw.name) : readText(modelRaw);
  const reason = readText(value.reason) ?? readText(summary?.reason);
  const plan = readText(value.plan) ?? readText(summary?.plan);
  const measures = readStringList(value.measures ?? summary?.measures);
  const levelHint = readText(value.level_hint) ?? readText(summary?.level_hint);
  const hasContent =
    status !== null || reason !== null || plan !== null || measures.length > 0 || levelHint !== null || model !== null;
  if (!hasContent) return null;
  return {
    status,
    status_label: reviewAiAnnotationStatusLabel(status),
    valid,
    model,
    reason,
    plan,
    measures,
    level_hint: levelHint,
  };
}

function normalizeReviewAi(value: unknown): ReviewAi | null {
  if (!isRecord(value)) return null;
  const semantic = normalizeAiSemantic(value.semantic);
  const committee = normalizeAiCommittee(value.committee);
  const annotation = normalizeAiAnnotation(value.annotation);
  if (!semantic && !committee && !annotation) return null;
  return { available: value.available !== false, semantic, committee, annotation };
}

function normalizeReviewRecord(value: unknown, fallbackStatus: ReviewStatus): ReviewRecordState {
  if (!isRecord(value)) {
    return {
      status: fallbackStatus,
      status_label: REVIEW_STATUS_LABELS[fallbackStatus],
      decision: null,
      note: null,
      reviewer: null,
      reviewed_at: null,
    };
  }
  const status = normalizeReviewStatus(value.status ?? fallbackStatus, fallbackStatus);
  // 注意：decision 显式为 null 时不得回退成 status：
  // - 无 review_record，仅由关联线索 grade_status 推出有效状态；
  // - 旧 /api/clues/{id}/review 数据回退（后端 ≥074a52e：reviewer/reviewed_at/note 来自旧字段，decision 仍 null）。
  const rawDecision = value.decision !== undefined ? value.decision : value.status;
  return {
    status,
    status_label: readText(value.status_label) ?? REVIEW_STATUS_LABELS[status],
    decision: normalizeReviewDecision(rawDecision),
    note: readText(value.note),
    reviewer: readText(value.reviewer),
    reviewed_at: readInt(value.reviewed_at),
  };
}

/**
 * 详情防御归一（合同 §4.2）。
 * - clue 项：raw.clue 为自身；缺失时用顶层同名字段兜底（不伪造方向/等级）。
 * - emotion 项：raw.clue 为关联 L3 线索或 null（缺失 clue 且无 clue_id 时保持 null）。
 * - transcript/messages/audio/ai/review/push 全部防御读取；脏数据不崩。
 */
export function normalizeReviewDetail(raw: unknown): ReviewDetail | null {
  if (!isRecord(raw)) return null;
  const clueObj = isRecord(raw.clue) ? raw.clue : null;
  const clueIdRaw = readId(raw.clue_id ?? clueObj?.clue_id);
  const kind =
    normalizeReviewKind(raw.kind) ??
    (clueIdRaw && raw.message_id === undefined ? "clue" : raw.message_id !== undefined ? "emotion" : null);
  if (!kind) return null;
  const messageIdRaw = readInt(raw.message_id ?? (kind === "emotion" ? raw.id : null));
  // 合同 §1.2：emotion 的 id 恒为 str(message_id)；无 message_id 的 emotion 脏数据丢弃。
  const id =
    kind === "emotion"
      ? messageIdRaw !== null
        ? String(messageIdRaw)
        : null
      : readId(raw.id ?? clueIdRaw);
  if (!id) return null;
  const ts = readInt(raw.ts) ?? 0;
  const room = readText(raw.room);
  const inmateId = readId(raw.inmate_id);
  const inmateName = readText(raw.inmate_name);
  const nodeId = readId(raw.node_id);

  // 音频：优先 audio 对象；缺失时用顶层 audio_url/audio_available 兜底；仍缺用合同路径。
  const audioRaw = isRecord(raw.audio) ? raw.audio : null;
  const audioFallback =
    kind === "clue"
      ? clueIdRaw || id
        ? audioUrl(clueIdRaw ?? id)
        : null
      : messageIdRaw !== null
        ? messageAudioUrl(messageIdRaw)
        : null;
  const audioAvailable =
    audioRaw !== null
      ? audioRaw.available === true
      : raw.audio_available === true || readText(raw.audio_url) !== null;
  // 合同 §4.2 + review-api 口径：audio.url 恒返回对应音频接口路径，available 才决定是否可播。
  const resolvedAudioUrl = readText(audioRaw?.url) ?? readText(raw.audio_url) ?? audioFallback;
  const audio = {
    available: audioAvailable && resolvedAudioUrl !== null,
    url: resolvedAudioUrl,
    duration_ms: readNumber(audioRaw?.duration_ms ?? raw.audio_duration_ms),
  };

  // 情绪偏离：合同为对象或 null；若后端误把字符串放在 emotion 上，仅保留标签（不伪造分数/四维）。
  let emotion: ReviewEmotion | null = normalizeReviewEmotion(raw.emotion);
  const emotionLabelFallback =
    typeof raw.emotion === "string" ? readText(raw.emotion) : readText(raw.emotion_label);
  if (!emotion && emotionLabelFallback) {
    emotion = {
      message_id: messageIdRaw,
      label: emotionLabelFallback,
      deviation: null,
      level: null,
      primary: null,
      evidence: [],
      dims: {},
      confidence: null,
      thresholds: null,
    };
  }

  // 线索：clue 项自身；emotion 项为关联 L3 线索或 null。
  let clue: ReviewClue | null = null;
  if (clueObj) {
    clue = normalizeReviewClue(clueObj);
  }
  if (!clue && (kind === "clue" || clueIdRaw)) {
    clue = normalizeReviewClue({ ...raw, clue_id: clueIdRaw ?? id });
  }

  const messages: ReviewMessage[] = [];
  if (Array.isArray(raw.messages)) {
    const seen = new Set<number>();
    for (const entry of raw.messages) {
      const message = normalizeReviewMessage(entry);
      if (!message || seen.has(message.message_id)) continue;
      seen.add(message.message_id);
      messages.push(message);
    }
  }

  const rawTranscript = readText(raw.transcript) ?? readText(raw.text) ?? "";
  const transcript = rawTranscript || clue?.chair_summary || messages[0]?.text || "";
  if (messages.length === 0 && kind === "emotion") {
    const fallbackMessageId = messageIdRaw;
    if (fallbackMessageId !== null) {
      messages.push({
        message_id: fallbackMessageId,
        ts,
        text: transcript,
        level: readLevel(raw.level),
        emotion: emotion?.label ?? emotionLabelFallback,
        emotion_score: emotion?.deviation ?? readNumber(raw.emotion_score),
        audio_available: audio.available,
        audio_url: audio.url,
      });
    }
  }

  // 复核记录：优先 raw.review；否则由顶层 status / clue.review_status 推导。
  const fallbackStatus = normalizeReviewStatus(
    raw.status ?? raw.review_status ?? clue?.review_status,
    "pending",
  );
  const review = normalizeReviewRecord(raw.review, fallbackStatus);

  // 推送：优先 raw.push；否则顶层 push_status / clue.push_status（仅 clue 项）。
  let push: { status: ReviewPushStatus } | null = null;
  const pushObj = isRecord(raw.push) ? raw.push : null;
  const pushRaw = (
    readText(pushObj?.status) ??
    readText(raw.push_status) ??
    (kind === "clue" ? clue?.push_status ?? null : null) ??
    ""
  ).toLowerCase();
  if (pushRaw === "pending" || pushRaw === "acked" || pushRaw === "withdrawn") {
    push = { status: pushRaw as ReviewPushStatus };
  }

  const level = readLevel(raw.level) ?? clue?.level ?? null;
  const emotionLabel = emotion?.label ?? emotionLabelFallback;
  const riskDir = readText(raw.risk_dir) ?? clue?.risk_dir ?? null;
  const riskLabel = readText(raw.risk_label) ?? clue?.risk_label ?? null;

  return {
    kind,
    id,
    ts,
    room,
    inmate_id: inmateId,
    inmate_name: inmateName,
    node_id: nodeId,
    transcript,
    messages,
    audio,
    emotion,
    clue,
    ai: normalizeReviewAi(raw.ai),
    review,
    push,
    level,
    emotion_label: emotionLabel,
    risk_dir: riskDir,
    risk_label: riskLabel,
  };
}

/* ============================== 视图辅助 ============================== */

function pad2(value: number): string {
  return value < 10 ? "0" + value : String(value);
}

function toDate(ts: number | null | undefined): Date | null {
  if (typeof ts !== "number" || !Number.isFinite(ts) || ts <= 0) return null;
  const date = new Date(ts);
  return Number.isNaN(date.getTime()) ? null : date;
}

/** 列表时间：本地 HH:MM（无效返回 "-"）。 */
export function formatReviewClock(ts: number | null | undefined): string {
  const date = toDate(ts);
  if (!date) return "-";
  return pad2(date.getHours()) + ":" + pad2(date.getMinutes());
}

/** 详情/复核记录时间：本地 YYYY-MM-DD HH:MM:SS（无效返回 "-"）。 */
export function formatReviewDateTime(ts: number | null | undefined): string {
  const date = toDate(ts);
  if (!date) return "-";
  return (
    date.getFullYear() +
    "-" +
    pad2(date.getMonth() + 1) +
    "-" +
    pad2(date.getDate()) +
    " " +
    pad2(date.getHours()) +
    ":" +
    pad2(date.getMinutes()) +
    ":" +
    pad2(date.getSeconds())
  );
}

/** 数值展示：最多 digits 位小数，去掉尾随 0；缺失返回 "—"。 */
export function formatReviewNumber(value: number | null | undefined, digits = 2): string {
  if (typeof value !== "number" || !Number.isFinite(value)) return "—";
  return String(Number(value.toFixed(digits)));
}

/** 置信度：0~1 归一为百分数（四舍五入）；>1 视为已是百分数；缺失返回 "—"。 */
export function formatReviewConfidence(value: number | null | undefined): string {
  if (typeof value !== "number" || !Number.isFinite(value)) return "—";
  const percent = value >= 0 && value <= 1 ? value * 100 : value;
  return String(Math.round(percent)) + "%";
}

/** 情绪置信度（0~100 百分数）展示：保留 1 位小数，如 47.6%。 */
export function formatReviewPercent(value: number | null | undefined): string {
  if (typeof value !== "number" || !Number.isFinite(value)) return "—";
  return String(Number(value.toFixed(1))) + "%";
}

/** 列表项「监室 · 犯人」；都缺时 "未知犯人"。 */
export function reviewItemWho(item: Pick<ReviewItem, "room" | "inmate_name">): string {
  return [item.room, item.inmate_name].filter(Boolean).join(" · ") || "未知犯人";
}

/** 详情「监室 · 犯人」；都缺时 "未知犯人"。 */
export function reviewDetailWho(
  detail: Pick<ReviewDetail, "room" | "inmate_name">,
): string {
  return [detail.room, detail.inmate_name].filter(Boolean).join(" · ") || "未知犯人";
}

/** 列表项等级/情绪标签：clue = L1/L2/L3/—；emotion = 亢奋/低落/情绪偏离。 */
export function reviewItemLevelLabel(item: Pick<ReviewItem, "kind" | "level" | "emotion">): string {
  if (item.kind === "clue") return item.level ? "L" + item.level : "L—";
  return "情绪";
}

/** 列表项状态文案（优先服务端 status_label）。 */
export function reviewItemStatusLabel(item: Pick<ReviewItem, "status" | "status_label">): string {
  return item.status_label || REVIEW_STATUS_LABELS[item.status];
}

/** 列表项文本：空文本降级为 "—"。 */
export function reviewItemText(item: Pick<ReviewItem, "text">): string {
  return item.text.trim() || "—";
}

/** 线索风险方向视图（主方向在前，最多 3 个；未知/缺失按危险降级，不伪造）。 */
export function reviewClueRiskViews(
  clue: Pick<ReviewClue, "risk_dir" | "risk_label" | "risk_dirs" | "risk_labels"> | null | undefined,
): RiskDirView[] {
  if (!clue) return [];
  return riskDirViewsFromArrays(clue.risk_dir, clue.risk_label, clue.risk_dirs, clue.risk_labels);
}

/** 线索标题里的风险词：主方向 label；都缺时与极简卡一致按危险降级。 */
export function reviewClueRiskTitle(
  clue: Pick<ReviewClue, "risk_dir" | "risk_label" | "risk_dirs" | "risk_labels"> | null | undefined,
): string {
  if (!clue) return "未标注方向";
  const views = reviewClueRiskViews(clue);
  if (views.length > 0) return views[0].label;
  return riskMetaOf({ risk_dir: clue.risk_dir, risk_label: clue.risk_label }).label;
}

/** 详情标题：线索 Lx · 风险词 / 情绪标签（合同 §5.2；细标签在情绪区块单独显示）。 */
export function reviewDetailTitle(
  detail: Pick<ReviewDetail, "kind" | "level" | "emotion_label" | "clue">,
): string {
  if (detail.kind === "clue") {
    const level = detail.clue?.level ?? detail.level;
    return "线索 " + (level ? "L" + level : "L—") + " · " + reviewClueRiskTitle(detail.clue);
  }
  return "情绪标签";
}

/** 情绪四维行（固定顺序：音高/语速/音量/语调；缺该维不渲染，不伪造）。 */
export interface ReviewDimRow {
  key: string;
  label: string;
  z: number | null;
  level: string;
  change: string | null;
}

export function reviewEmotionDimRows(
  emotion: Pick<ReviewEmotion, "dims"> | null | undefined,
): ReviewDimRow[] {
  if (!emotion) return [];
  const rows: ReviewDimRow[] = [];
  const known = new Set<string>();
  for (const [key, label] of REVIEW_DIM_ORDER) {
    known.add(key);
    const dim = emotion.dims[key];
    if (!dim) continue;
    rows.push({ key, label, z: dim.z, level: dim.level, change: dim.change });
  }
  for (const [key, dim] of Object.entries(emotion.dims)) {
    if (known.has(key) || !dim) continue;
    rows.push({ key, label: key, z: dim.z, level: dim.level, change: dim.change });
  }
  return rows;
}

/** AI 语义结论中文：优先服务端 label_zh，否则按合同映射，再否则原值。 */
export function reviewAiLabelZh(label: string | null | undefined, provided?: string | null): string {
  const given = readText(provided);
  if (given) return given;
  const text = readText(label);
  if (!text) return "—";
  return REVIEW_AI_LABEL_ZH[text.toLowerCase()] ?? text;
}

export function reviewAiAnnotationStatusLabel(status: string | null | undefined): string {
  const raw = (status ?? "").trim().toLowerCase();
  if (raw === "ready") return "已完成";
  if (raw === "pending") return "复核中";
  if (raw === "failed") return "失败";
  return readText(status) ?? "—";
}

/** 批注 level_hint：NONE -> 不出线索；其余原样。 */
export function reviewAiLevelHintLabel(value: string | null | undefined): string {
  const raw = (value ?? "").trim();
  if (!raw) return "—";
  return raw.toUpperCase() === "NONE" ? "不出线索" : raw;
}

/** 是否有任何 AI 复核/批注内容；false 时 UI 必须显示「无 AI 复核/批注」，不得伪造。 */
export function reviewAiHasContent(ai: ReviewAi | null | undefined): boolean {
  return !!ai && (!!ai.semantic || !!ai.committee || !!ai.annotation);
}

/**
 * 是否有「可用」AI 结论（合同 §4.2 + review-api 口径）：
 * - ai 为 null 或 available=false → 无可用 AI（如仅一条 failed 批注）；
 * - 有 7B 主判 / 4B 复核 → 可用；
 * - 仅批注：ready/pending（非 failed）或显式 valid=true 才算可用；旧数据缺 status 视为可用。
 * 不可用时 UI 显示「无 AI 复核/批注」，不把失败批注伪装成 AI 结论。
 */
export function reviewAiAvailable(ai: ReviewAi | null | undefined): boolean {
  if (!ai || ai.available === false) return false;
  if (ai.semantic || ai.committee) return true;
  if (!ai.annotation) return false;
  if (ai.annotation.valid === true) return true;
  if (ai.annotation.status === null) return true;
  return ai.annotation.status !== "failed";
}

/**
 * 是否已有复核记录（用于「已有复核结果显示 reviewer/时间/备注」）。
 * 旧复核回退（后端 ≥074a52e）：无 decision 但 reviewer/reviewed_at/note 非空也算已有记录；
 * 仅由 grade_status 推出的有效状态（三者皆空）不算，UI 显示「尚未人工复核（当前状态：…）」。
 */
export function reviewHasRecord(review: Pick<ReviewRecordState, "decision" | "note" | "reviewer" | "reviewed_at">): boolean {
  return (
    review.decision !== null ||
    review.reviewer !== null ||
    review.reviewed_at !== null ||
    (review.note ?? "").trim() !== ""
  );
}

/* ============================== 动作与影响文案 ============================== */

export interface ReviewDecisionOption {
  decision: ReviewDecision;
  label: string;
  shortLabel: string;
}

/** 三个复核动作（合同 §5.2：确认（维持）/ 误报（关闭/不计）/ 待复查）。 */
export const REVIEW_DECISION_OPTIONS: ReadonlyArray<ReviewDecisionOption> = [
  { decision: "confirmed", label: "确认（维持）", shortLabel: "确认" },
  { decision: "false_positive", label: "误报（关闭/不计）", shortLabel: "误报" },
  { decision: "recheck", label: "待复查", shortLabel: "待复查" },
];

export function reviewDecisionLabel(decision: ReviewDecision | null | undefined): string {
  const found = REVIEW_DECISION_OPTIONS.find((option) => option.decision === decision);
  return found ? found.label : "—";
}

/**
 * 动作影响（合同 §2.2 / §5.2）：
 * clue：确认=维持并签收推送；误报=关闭并降 L3 留档（相关消息降 L3、未签收推送撤回）；待复查=保持待复核；
 * emotion：确认=维持（关联 L3 线索一并已复核）；误报=关闭/不计（移出统计、关联 L3 线索关闭）；待复查=保持待复核。
 */
export function reviewActionImpact(kind: ReviewKind, decision: ReviewDecision): string {
  if (kind === "clue") {
    if (decision === "confirmed") {
      return "确认（维持）：维持线索等级，签收该线索的待处理推送（pending/escalated → acked），等级不变。";
    }
    if (decision === "false_positive") {
      return "误报（关闭/不计）：关闭线索并降为 L3 留档，相关消息等级同步降为 L3，未签收推送撤回；L1/L2 统计减少。";
    }
    return "待复查：保持待复核状态，不改变等级与推送；稍后继续复核。";
  }
  if (decision === "confirmed") {
    return "确认（维持）：保留该情绪偏离；若关联 L3 线索则一并标记为已复核；情绪偏离不单独判级、不改变消息等级。";
  }
  if (decision === "false_positive") {
    return "误报（关闭/不计）：关闭该情绪偏离并移出统计（消息等级置空）；若关联 L3 线索则一并关闭。";
  }
  return "待复查：保持待复核状态，不改变等级；若关联 L3 线索则标记为待复核。";
}

/** 动作旁影响提示（三项并列，合同 §5.2）；与 reviewActionImpact 一起展示。 */
export function reviewImpactSummary(kind: ReviewKind): string {
  if (kind === "clue") {
    return "确认=维持并签收推送；误报=关闭并降 L3 留档（相关消息同步降 L3、未签收推送撤回）；待复查=保持待复核、不改等级与推送。";
  }
  return "确认=维持（不单独判级，等级/统计不变）；误报=关闭/不计（移出统计，关联 L3 线索一并关闭）；待复查=保持待复核。";
}

/** 提交成功提示文案。 */
export function reviewSubmitSuccessText(decision: ReviewDecision): string {
  return "复核提交成功：" + reviewDecisionLabel(decision);
}

/* ============================== 动作短后果（动作卡片副文案） ============================== */

export interface ReviewActionShortOptions {
  /** 线索当前等级；缺省显示「当前等级」。 */
  level?: Level | null;
  /** 线索最新推送状态（pending/escalated 视为有待签收推送）。 */
  pushStatus?: string | null;
  /** 情绪偏离是否关联 L3 留档线索。 */
  linkedClue?: boolean;
}

/**
 * 动作卡副文案：用一句人话说明「点这个结论会发生什么」。
 *
 * 与 reviewActionImpact 的完整说明互补（不影响后端动作语义）：
 * - 线索：确认=维持并签收推送/标记已复核；误报=关闭并降 L3 留档；待复查=先不判、稍后再看（记录进入「待复查」）；
 * - 情绪：确认=保留记录（关联 L3 同步已复核）；误报=移出统计（关联 L3 一并关闭）；待复查=先不判、稍后再看。
 */
export function reviewActionShortImpact(
  kind: ReviewKind,
  decision: ReviewDecision,
  options: ReviewActionShortOptions = {},
): string {
  if (kind === "clue") {
    if (decision === "confirmed") {
      const level = options?.level;
      const levelText =
        level === 1 || level === 2 || level === 3 ? " L" + level : "当前等级";
      const pushStatus = (options?.pushStatus ?? "").trim().toLowerCase();
      const signsPush = pushStatus === "pending" || pushStatus === "escalated";
      return "维持" + levelText + "，" + (signsPush ? "并签收推送" : "标记已复核");
    }
    if (decision === "false_positive") {
      return "关闭线索，降为 L3 留档";
    }
    return "先不判，稍后再看";
  }
  if (decision === "confirmed") {
    return options?.linkedClue
      ? "保留记录，关联 L3 同步已复核"
      : "保留记录，维持当前状态";
  }
  if (decision === "false_positive") {
    return options?.linkedClue ? "移出统计，关联 L3 一并关闭" : "移出统计";
  }
  return "先不判，稍后再看";
}

/* ============================== 机器意见摘要（7B/4B/批注 → 一行） ============================== */

export interface ReviewMachinePill {
  key: "semantic" | "committee" | "annotation";
  label: string;
  value: string;
  tone: "ok" | "warn" | "muted";
}

export interface ReviewMachineSummary {
  tone: "none" | "consistent" | "different" | "partial";
  text: string;
  pills: ReviewMachinePill[];
}

/** 取机器结论的可见中文标签：优先 label_zh，其次 label 的映射；占位「—」/缺失 → 空串。 */
function reviewMachineVisibleLabel(block: {
  label?: unknown;
  label_zh?: unknown;
} | null | undefined): string {
  if (!block) return "";
  const zh = readText(block.label_zh);
  if (zh && zh !== "—") return zh;
  const raw = readText(block.label);
  if (!raw) return "";
  const mapped = reviewAiLabelZh(raw);
  return mapped && mapped !== "—" ? mapped : "";
}

/**
 * 机器意见摘要（供复核页顶部「机器意见」一行展示；纯函数、不改入参）。
 *
 * 关键口径：7B/4B 的「一致/不同」只由两边的可见结论计算——即使后端
 * committee.disagreement=false，只要可见 label 不同（如 7B 不确定、4B 实时风险），
 * 也按「不同」提示，避免出现「7B 不确定 + 4B 实时风险·一致」的观感矛盾。
 * 批注失败只影响批注 pill 的 tone/value，不改变整体一致/不同/不完整判定。
 */
export function reviewMachineSummary(ai: ReviewAi | null | undefined): ReviewMachineSummary {
  if (!ai || !reviewAiHasContent(ai) || !reviewAiAvailable(ai)) {
    return { tone: "none", text: REVIEW_NO_AI_TEXT, pills: [] };
  }

  const semantic = ai.semantic ?? null;
  const committee = ai.committee ?? null;
  const annotation = ai.annotation ?? null;
  const semanticLabel = reviewMachineVisibleLabel(semantic);
  const committeeLabel = reviewMachineVisibleLabel(committee);
  const hasSemanticLabel = !!semantic && !!semanticLabel;
  const hasCommitteeLabel = !!committee && !!committeeLabel;
  const different = !!(semanticLabel && semanticLabel !== committeeLabel);

  const pills: ReviewMachinePill[] = [];
  if (hasSemanticLabel) {
    pills.push({
      key: "semantic",
      label: "机器初判（7B）",
      value: semanticLabel || "—",
      tone: semanticLabel === "不确定" ? "muted" : "ok",
    });
  }
  if (hasCommitteeLabel) {
    pills.push({
      key: "committee",
      label: "机器复核（4B）",
      value: committeeLabel + (different ? "（与初判不同）" : ""),
      tone:
        different || committee?.disagreement === true ? "warn" : "ok",
    });
  }
  if (annotation) {
    const annotationStatus = readText(annotation.status);
    const annotationLabel =
      readText(annotation.status_label) || reviewAiAnnotationStatusLabel(annotationStatus);
    const validSuffix =
      annotation.valid === false
        ? "·未通过引用校验"
        : annotation.valid === true
          ? "·引用有效"
          : "";
    const annotationFailed =
      (annotationStatus ?? "").toLowerCase() === "failed" || annotation.valid === false;
    pills.push({
      key: "annotation",
      label: "机器批注（AI）",
      value: annotationLabel + validSuffix,
      tone: annotationFailed ? "warn" : "ok",
    });
  }

  if (hasSemanticLabel && hasCommitteeLabel) {
    if (semanticLabel === committeeLabel) {
      return {
        tone: "consistent",
        text: "机器初判与复核一致：" + semanticLabel,
        pills,
      };
    }
    return {
      tone: "different",
      text: "机器初判与复核结论不同，请以原声和证据为准",
      pills,
    };
  }
  if (pills.length > 0) {
    return { tone: "partial", text: "机器意见不完整，仅供参考", pills };
  }
  return { tone: "none", text: REVIEW_NO_AI_TEXT, pills };
}

/* ============================== 消息复核入口 ============================== */

export interface ReviewTarget {
  kind: ReviewKind;
  id: string;
}

/**
 * 消息上的复核入口（合同 §1.3 / §5.1）：仅 review_kind 非空时返回目标；
 * review_id 缺失时按合同口径兜底：clue 用 clue_id，emotion 用 str(message_id)。
 */
export function messageReviewTarget(message: {
  message_id: number;
  review_kind?: string | null;
  review_id?: string | number | null;
  clue_id?: string | null;
}): ReviewTarget | null {
  const kind = normalizeReviewKind(message.review_kind);
  if (!kind) return null;
  if (kind === "clue") {
    const id = readId(message.review_id) ?? readId(message.clue_id);
    return id ? { kind, id } : null;
  }
  const id = readId(message.review_id) ?? String(message.message_id);
  return id ? { kind, id } : null;
}

/* ============================== 树下拉选项 ============================== */

export interface ReviewOption {
  value: string;
  label: string;
}

/** 监室下拉：来自 tree；多个监区时标签带监区名，避免重名。 */
export function reviewCellOptions(tree: readonly TreeArea[]): ReviewOption[] {
  const areas = tree.filter((area) => Array.isArray(area.cells) && area.cells.length > 0);
  const multiArea = areas.length > 1;
  const result: ReviewOption[] = [];
  const seen = new Set<string>();
  for (const area of areas) {
    for (const cell of area.cells) {
      if (seen.has(cell.cell_id)) continue;
      seen.add(cell.cell_id);
      const label = multiArea && area.name ? area.name + " · " + cell.name : cell.name;
      result.push({ value: cell.cell_id, label });
    }
  }
  return result;
}

/** 犯人下拉：来自 tree；选中监室时只列该监室犯人，否则列全部（按 inmate_id 去重）。 */
export function reviewInmateOptions(
  tree: readonly TreeArea[],
  cellId: string | null,
): ReviewOption[] {
  const result: ReviewOption[] = [];
  const seen = new Set<string>();
  for (const area of tree) {
    for (const cell of area.cells) {
      if (cellId && cell.cell_id !== cellId) continue;
      for (const inmate of cell.inmates) {
        if (seen.has(inmate.inmate_id)) continue;
        seen.add(inmate.inmate_id);
        result.push({ value: inmate.inmate_id, label: inmate.name || inmate.inmate_id });
      }
    }
  }
  return result;
}
