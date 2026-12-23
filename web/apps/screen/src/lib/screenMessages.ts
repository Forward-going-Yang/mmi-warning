/**
 * 大屏消息流数据层（8502 极简改造，合同 §2.3 / §3）：
 * - 普通模式：GET /api/screen/messages?area_id&cell_id&inmate_id&levels&before_*&limit；
 * - 聚焦模式（clueId 非空）：GET /api/screen/messages?clue_id=<id>&limit=100，
 *   按合同 §2.3 忽略 levels/before/area/cell/inmate；has_more=false，total=返回条数；
 * - 消息级音频字段（§2.1）：audio_available / audio_duration_ms 防御归一；
 * - reducer 收纳分页/实时合并逻辑，便于用 node --test 锁定（不依赖 React）。
 *
 * 本文件只依赖同目录纯模块（clues.ts / time.ts），不引用 React / @wscf/shared 运行时。
 */
import type { EmotionDetail, ExplainScene, Level, SlangHit } from "@wscf/shared";
import type { ScreenMessageItem } from "./clues.ts";

/** 普通模式首屏最新条数（R2/R5：打开即最新一页，向下再翻更早的历史）。 */
export const FIRST_PAGE_LIMIT = 60;
/** 普通模式向下触底每次追加的更早条数（R5）。 */
export const MORE_PAGE_LIMIT = 30;
/** 聚焦模式一次取回相关消息的条数（合同 §2.3 示例 limit=100）。 */
export const FOCUS_MESSAGES_LIMIT = 100;

/** 未选任何等级（全部）：保持引用稳定，避免 effect 反复触发。 */
const EMPTY_LEVELS: readonly Level[] = [];

/** GET /api/screen/messages 的游标：上一页 next_before_ts / next_before_message_id。 */
export interface MessagesCursor {
  ts: number;
  messageId: number;
}

/** 一页归一后的响应（字段全部做防御，缺字段不崩）。 */
export interface MessagesPage {
  items: ScreenMessageItem[];
  total: number;
  hasMore: boolean;
  next: MessagesCursor | null;
}

/** 消息流聚合状态。 */
export interface MessagesData {
  items: ScreenMessageItem[];
  total: number;
  hasMore: boolean;
}

export type MessagesAction =
  | { type: "reset" }
  | { type: "page"; page: MessagesPage; mode: "first" | "more" }
  | { type: "live"; messages: readonly ScreenMessageItem[]; focused?: boolean }
  | { type: "exhausted" };

export const EMPTY_MESSAGES_DATA: MessagesData = { items: [], total: 0, hasMore: false };

/** 消息查询范围：普通模式带 area/cell/inmate/levels；聚焦模式只带 clueId。 */
export interface ScreenMessagesScope {
  areaId?: string | null;
  cellId?: string | null;
  inmateId?: string | null;
  levels?: readonly Level[];
  clueId?: string | null;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null;
}

function readString(value: unknown): string | null {
  if (typeof value !== "string") return null;
  const text = value.trim();
  return text ? text : null;
}

function readId(value: unknown): string | null {
  if (typeof value === "number" && Number.isFinite(value)) return String(value);
  return readString(value);
}

/** 整数读取：接受 number 或纯数字字符串（兼容 JSON 里 id/ts 被序列化成字符串）。 */
function readInt(value: unknown): number | null {
  if (typeof value === "number" && Number.isFinite(value)) return value;
  if (typeof value === "string" && /^\d+$/.test(value.trim())) return Number(value.trim());
  return null;
}

function readNumber(value: unknown): number | null {
  if (typeof value !== "number" || !Number.isFinite(value)) return null;
  return value;
}

/** 关联等级读取（R3）：只认 1/2/3，脏值降级为 null（无等级）。 */
function readLevel(value: unknown): Level | null {
  const numeric = readInt(value);
  return numeric === 1 || numeric === 2 || numeric === 3 ? (numeric as Level) : null;
}

/**
 * 单条消息防御归一：缺 message_id / ts 的脏数据直接丢弃（无法排序、去重、做游标），
 * 其余字段缺失降级为 null / 空值，保证大屏渲染不崩（与 state.messages 同构）。
 * 8502：audio_available / audio_duration_ms 按合同 §2.1 归一；无字段视为无音频（不显示喇叭）。
 * 2026-12-21：review_kind / review_id 按复核合同 §1.3 归一（只认 clue/emotion，脏值为 null）。
 */
export function normalizeScreenMessage(raw: unknown): ScreenMessageItem | null {
  if (!isRecord(raw)) return null;
  const messageId = readInt(raw.message_id);
  const ts = readInt(raw.ts);
  if (messageId === null || ts === null || ts <= 0) return null;
  const level = readInt(raw.level);
  const hasAudioRef = readString(raw.audio_ref) !== null;
  // 2026-12-21 复核入口（合同 §1.3）：review_kind 只认 clue/emotion；review_id 兼容数字/字符串。
  const reviewKindRaw = readString(raw.review_kind ?? raw.reviewKind);
  const reviewKind = reviewKindRaw === "clue" || reviewKindRaw === "emotion" ? reviewKindRaw : null;
  return {
    message_id: messageId,
    ts,
    text: typeof raw.text === "string" ? raw.text : "",
    // 去规则化：source='clue' 的系统摘要后端已排除；这里保留字段供前端兜底过滤。
    source: readString(raw.source),
    level: level === 1 || level === 2 || level === 3 ? level : null,
    // R3：关联等级（后端 COALESCE 线索等级/消息等级），只用于筛选联动、不展示。
    link_level: readLevel(raw.link_level),
    category: readString(raw.category),
    category_zh: readString(raw.category_zh),
    inmate_id: readId(raw.inmate_id),
    inmate_name: readString(raw.inmate_name),
    device_id: readId(raw.device_id),
    device_sn: readString(raw.device_sn),
    node_id: readId(raw.node_id),
    emotion: readString(raw.emotion),
    emotion_score: readNumber(raw.emotion_score),
    // emotion_detail 结构由后端 explain/情绪流水透传，原样保留给偏离徽标解析。
    emotion_detail: isRecord(raw.emotion_detail)
      ? (raw.emotion_detail as unknown as EmotionDetail)
      : null,
    // slang 保留原始结构（含 match_type / category），由 normalizeSlangNotes 统一归一。
    slang: Array.isArray(raw.slang) ? (raw.slang as SlangHit[]) : [],
    clue_id: readId(raw.clue_id),
    review_kind: reviewKind,
    review_id: readId(raw.review_id ?? raw.reviewId),
    is_read: raw.is_read === true,
    // acoustic_tags 与 /api/screen/state 同构原样透传：真实数据是 [{event,label,conf}]
    // 对象数组（edge/message_writer.py），由 MessageStream 的 normalizeAcousticTags 归一，
    // 这里不能只保留字符串，否则历史分页消息的声学 chips 会全部丢失。
    acoustic_tags: Array.isArray(raw.acoustic_tags)
      ? (raw.acoustic_tags as unknown as string[])
      : undefined,
    room: readString(raw.room),
    // 8502 消息级音频：只有后端确认 audio_available=true（或带非空 audio_ref）才显示喇叭。
    audio_available:
      raw.audio_available === true || raw.audioAvailable === true || hasAudioRef,
    audio_duration_ms: readNumber(raw.audio_duration_ms ?? raw.audioDurationMs),
    // 场景门控（P1-9）：场景外消息的场景信息按对象/平铺两种形状原样保留，
    // 由 lib/scene.ts 统一解析（旧后端没有这些字段时保持 null）。
    scene: isRecord(raw.scene) ? (raw.scene as unknown as ExplainScene) : null,
    scene_state: readString(raw.scene_state ?? raw.sceneState ?? raw.in_scope),
    scene_kind: readString(raw.scene_kind ?? raw.sceneKind),
    scene_reason: readString(raw.scene_reason ?? raw.sceneReason),
    scene_confidence: readNumber(raw.scene_confidence ?? raw.sceneConfidence),
  };
}

/** R1：ts DESC, message_id DESC（最新在上）。 */
export function compareScreenMessages(a: ScreenMessageItem, b: ScreenMessageItem): number {
  return b.ts - a.ts || b.message_id - a.message_id;
}

/** 无 next_* 时用本页最旧一条兜底，保证 has_more=true 时还能继续翻。 */
function cursorFromItems(items: readonly ScreenMessageItem[]): MessagesCursor | null {
  const oldest = items[items.length - 1];
  return oldest ? { ts: oldest.ts, messageId: oldest.message_id } : null;
}

/**
 * 响应归一：items 去重 + 倒序；total/has_more/next_* 严格类型校验。
 * 聚焦模式（focused=true）：按合同 §2.3，total=返回条数、has_more=false、不再翻页。
 */
export function parseScreenMessagesPage(
  raw: unknown,
  options: { focused?: boolean } = {},
): MessagesPage {
  if (!isRecord(raw)) return { items: [], total: 0, hasMore: false, next: null };
  const list = Array.isArray(raw.items) ? raw.items : [];
  const items: ScreenMessageItem[] = [];
  const seen = new Set<number>();
  for (const entry of list) {
    const message = normalizeScreenMessage(entry);
    if (!message || seen.has(message.message_id)) continue;
    seen.add(message.message_id);
    items.push(message);
  }
  items.sort(compareScreenMessages);
  const nextTs = readInt(raw.next_before_ts);
  const nextId = readInt(raw.next_before_message_id);
  const next = nextTs !== null && nextId !== null ? { ts: nextTs, messageId: nextId } : cursorFromItems(items);
  if (options.focused) {
    return { items, total: readInt(raw.total) ?? items.length, hasMore: false, next };
  }
  const hasMore =
    typeof raw.has_more === "boolean" ? raw.has_more && items.length > 0 : next !== null && items.length > 0;
  return { items, total: readInt(raw.total) ?? 0, hasMore, next };
}

/**
 * 拼 GET /api/screen/messages 路径：
 * - 聚焦（clueId 非空）：只带 clue_id + limit，忽略 levels/before/area/cell/inmate（合同 §2.3）；
 * - 普通模式：按 area/cell/inmate/levels 过滤，带翻页游标。
 */
export function buildScreenMessagesPath(
  scope: ScreenMessagesScope,
  limit: number,
  cursor: MessagesCursor | null,
): string {
  const params = new URLSearchParams();
  if (scope.clueId) {
    params.set("clue_id", scope.clueId);
    params.set("limit", String(limit));
    return "/api/screen/messages?" + params.toString();
  }
  if (scope.areaId) params.set("area_id", scope.areaId);
  if (scope.cellId) params.set("cell_id", scope.cellId);
  if (scope.inmateId) params.set("inmate_id", scope.inmateId);
  const levels = scope.levels ?? EMPTY_LEVELS;
  // R3：等级多选由后端过滤（关联等级 COALESCE + total 同口径），前端不再硬筛历史页。
  if (levels.length > 0) params.set("levels", levels.join(","));
  if (cursor) {
    params.set("before_ts", String(cursor.ts));
    params.set("before_message_id", String(cursor.messageId));
  }
  params.set("limit", String(limit));
  return "/api/screen/messages?" + params.toString();
}

/**
 * 筛选范围标识：变化时 MessageStream 回到顶部并清空「有新消息」提示。
 * 聚焦模式用独立前缀，进入/退出聚焦与切换线索都会触发重置。
 */
export function messagesScopeKey(scope: ScreenMessagesScope): string {
  if (scope.clueId) return "clue|" + scope.clueId;
  const levelsKey = (scope.levels ?? EMPTY_LEVELS).join(",");
  return [scope.areaId, scope.cellId, scope.inmateId, levelsKey]
    .map((value) => value ?? "")
    .join("|");
}

/**
 * 消息列表 reducer：历史页/实时消息统一在这里去重合并。
 * - total 只用 Math.max 兜底，翻页不会让「共 N 条」回退；
 * - 实时新消息按未出现过的 message_id 计入 total（历史翻页不加）；
 * - 翻页返回空/全重复（游标异常）时判定没有更多，避免触底死循环；
 * - 聚焦模式（focused=true）：实时消息一律不合并（只显示 clue_id 查询结果）。
 */
export function screenMessagesReducer(state: MessagesData, action: MessagesAction): MessagesData {
  switch (action.type) {
    case "reset":
      return EMPTY_MESSAGES_DATA;
    case "exhausted":
      return state.hasMore ? { ...state, hasMore: false } : state;
    case "page": {
      const merged = new Map<number, ScreenMessageItem>();
      for (const item of state.items) merged.set(item.message_id, item);
      let added = 0;
      for (const item of action.page.items) {
        if (merged.has(item.message_id)) continue;
        merged.set(item.message_id, item);
        added += 1;
      }
      const items = [...merged.values()].sort(compareScreenMessages);
      const total = Math.max(state.total, action.page.total, items.length);
      const hasMore = action.mode === "more" && added === 0 ? false : action.page.hasMore;
      return { items, total, hasMore };
    }
    case "live": {
      if (action.focused) return state;
      const known = new Set(state.items.map((item) => item.message_id));
      const fresh: ScreenMessageItem[] = [];
      for (const item of action.messages) {
        // 实时数组自身也可能重复（窗口合并/重放），这里一并去重。
        if (known.has(item.message_id)) continue;
        known.add(item.message_id);
        fresh.push(item);
      }
      if (fresh.length === 0) return state;
      const items = [...fresh, ...state.items].sort(compareScreenMessages);
      return { items, total: Math.max(state.total, state.items.length) + fresh.length, hasMore: state.hasMore };
    }
  }
}

export { EMPTY_LEVELS };
