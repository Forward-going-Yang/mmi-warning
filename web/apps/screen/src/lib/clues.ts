import type { Level, MessageItem, ScreenState, VerdictItem } from "@wscf/shared";
import { parseLevel } from "./level";

/**
 * 判级 v3 大屏线索类型与防御性解析。
 *
 * 后端并行实现中：GET /api/clues 与 GET /api/screen/state 的 clues[] 字段
 * 可能缺席、类型漂移或仍返回旧快照。这里统一收口为可展示的 ClueItem：
 * 任何脏数据都不能让大屏崩溃，缺失字段一律降级为空 / 默认值。
 */

/** 线索复核状态：待复核 / 已复核 / 关闭（关闭仅出现在「全部」筛选下）。 */
export type GradeStatus = "pending" | "reviewed" | "closed";

/** 顶部筛选：状态（全部 / 待复核 / 已复核）。 */
export type ClueStatusFilter = "all" | "pending" | "reviewed";

/** 顶部筛选：等级（全部 / 1 / 2 / 3）。 */
export type ClueLevelFilter = "all" | Level;

export interface ClueContextRef {
  /** 角色：prev / current / next（也兼容中文、其他脏值）。 */
  role: string;
  ts: number | null;
  text: string;
}

export interface ClueItem {
  clue_id: string;
  ts: number;
  level: Level | null;
  risk_dir: string | null;
  risk_label: string | null;
  room: string | null;
  inmate_id: string | null;
  inmate_name: string | null;
  chair_summary: string | null;
  grade_status: GradeStatus;
  demo: boolean;
  audio_available: boolean;
  context_refs: ClueContextRef[];
  session_id: string | null;
  evidence: ClueEvidence[];
  /** 夜间（21:00-06:00）：展示角标，不改变等级 */
  night?: boolean;
  /** v3 / legacy（旧规则）：旧线索默认被 only_new 过滤 */
  rule_version?: "v3" | "legacy";
  time_label?: string;
}

export interface ClueEvidence {
  factor: string;
  label: string;
  weight: number;
  detail: string;
}

export interface ClueFilters {
  status: ClueStatusFilter;
  level: ClueLevelFilter;
  room: string | null;
  /** 仅新线索（判级 v3）：打开时请求服务端 only_new=1，默认关。 */
  onlyNew: boolean;
}

export interface ClueCounts {
  all: number;
  pending: number;
  reviewed: number;
  closed: number;
}

/** 左栏「定位到消息」请求：找 ts 最接近的消息并高亮 3 秒。token 用于重复点击。 */
export interface LocateRequest {
  ts: number;
  token: number;
}

/** 左栏消息点击 clue_id 后，右栏线索卡高亮请求。 */
export interface ClueHighlight {
  clueId: string;
  token: number;
}

/** 大屏消息扩展：v3 增加声学小标签（旧接口没有该字段）。 */
export interface ScreenMessageItem extends MessageItem {
  /** 声学标签：string[] 或 [{type|label|name, score|confidence}]，展示前统一解析。 */
  acoustic_tags?: unknown;
  /** 部分实现可能直接在消息上带监室；没有时用犯人卡映射。 */
  room?: string | null;
}

/** /api/screen/state 扩展：在原有字段上增加 clues[]。 */
export interface ScreenStateWithClues extends Omit<ScreenState, "messages"> {
  messages: ScreenMessageItem[];
  clues?: unknown;
}

/**
 * 线索卡等级色：L1 红 / L2 黄 / L3 灰。
 * 注意与共享包 LEVEL_META（L3 绿）不同：v3 线索的 L3 是「留档/待复核」灰，
 * 不能沿用消息时代的绿色，避免值班员误读为正常。
 */
export const CLUE_LEVEL_META: Record<
  Level,
  { label: string; zh: string; color: string; bg: string; border: string }
> = {
  1: {
    label: "L1",
    zh: "一级",
    color: "#ff5d5d",
    bg: "rgba(255, 93, 93, 0.14)",
    border: "rgba(255, 93, 93, 0.45)",
  },
  2: {
    label: "L2",
    zh: "二级",
    color: "#f5b83d",
    bg: "rgba(245, 184, 61, 0.13)",
    border: "rgba(245, 184, 61, 0.4)",
  },
  3: {
    label: "L3",
    zh: "三级",
    color: "#9aa7b8",
    bg: "rgba(154, 167, 184, 0.14)",
    border: "rgba(154, 167, 184, 0.42)",
  },
};

/** 线索状态徽标配色。 */
export const CLUE_STATUS_META: Record<
  GradeStatus,
  { label: string; color: string; bg: string; border: string }
> = {
  pending: {
    label: "待复核",
    color: "#f5b83d",
    bg: "rgba(245, 184, 61, 0.12)",
    border: "rgba(245, 184, 61, 0.4)",
  },
  reviewed: {
    label: "已复核",
    color: "#3ddc97",
    bg: "rgba(61, 220, 151, 0.12)",
    border: "rgba(61, 220, 151, 0.4)",
  },
  closed: {
    label: "关闭",
    color: "#8ea0b8",
    bg: "rgba(142, 160, 184, 0.12)",
    border: "rgba(142, 160, 184, 0.4)",
  },
};

/** 风险方向中文兜底（后端 risk_label 缺失时用）。 */
const RISK_DIR_META: Record<string, { label: string; color: string }> = {
  suicide: { label: "自杀风险", color: "#ff5d5d" },
  self_harm: { label: "自伤风险", color: "#ff8f6b" },
  assault: { label: "暴力冲突", color: "#f5b83d" },
  violence: { label: "暴力冲突", color: "#f5b83d" },
  escape: { label: "脱逃风险", color: "#c9a6ff" },
  emotion: { label: "情绪异动", color: "#c9a6ff" },
  keyword: { label: "言语关键词", color: "#4da3ff" },
  context: { label: "语境留档", color: "#8ea0b8" },
  none: { label: "无明确方向", color: "#8ea0b8" },
};

export function riskMetaOf(
  clue: Pick<ClueItem, "risk_dir" | "risk_label">,
): { label: string; color: string } {
  const dir = (clue.risk_dir ?? "").trim().toLowerCase();
  const meta = RISK_DIR_META[dir];
  const label =
    (clue.risk_label ?? "").trim() || meta?.label || (clue.risk_dir ?? "").trim() || "未标注";
  return { label, color: meta?.color ?? "#8ea0b8" };
}

/** 声学标签编码 -> 中文（后端可能给 scream / impact 这类枚举）。 */
const ACOUSTIC_LABELS: Record<string, string> = {
  scream: "尖叫",
  screaming: "尖叫",
  shout: "喊叫",
  shouting: "喊叫",
  yell: "喊叫",
  cry: "哭喊",
  crying: "哭喊",
  impact: "撞击",
  bang: "撞击",
  crash: "撞击",
  thud: "闷响",
  glass: "玻璃破碎",
  glass_break: "玻璃破碎",
  glassbreak: "玻璃破碎",
  metal: "金属声",
  metal_hit: "金属声",
  knock: "敲击",
  knock_hit: "敲击",
  fight: "打斗",
  alarm: "警报",
  speech: "人声",
};

export interface AcousticTag {
  label: string;
  score: number | null;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null;
}

function readFiniteNumber(value: unknown): number | null {
  if (typeof value !== "number" || !Number.isFinite(value)) return null;
  return value;
}

function readNonEmptyString(value: unknown): string | null {
  if (typeof value !== "string") return null;
  const text = value.trim();
  return text ? text : null;
}

function readId(value: unknown): string | null {
  if (typeof value === "number" && Number.isFinite(value)) return String(value);
  return readNonEmptyString(value);
}

function readTs(value: unknown): number | null {
  if (typeof value === "number" && Number.isFinite(value) && value > 0) return value;
  if (typeof value === "string" && value.trim() !== "") {
    const numeric = Number(value);
    if (Number.isFinite(numeric) && numeric > 0) return numeric;
  }
  return null;
}

/** 状态归一：兼容 pending / new / reviewed / acked / closed 与中文。 */
export function normalizeGradeStatus(value: unknown): GradeStatus {
  const raw = (readNonEmptyString(value) ?? "").toLowerCase();
  if (raw === "reviewed" || raw === "acked" || raw === "confirmed") return "reviewed";
  if (raw === "已复核" || raw === "已审核" || raw === "复核") return "reviewed";
  if (raw === "closed" || raw === "close" || raw === "已关闭" || raw === "关闭") return "closed";
  return "pending";
}

/** 上下文引用归一：字符串 / {role,ts,text} 均接受。 */
export function normalizeContextRefs(value: unknown): ClueContextRef[] {
  if (!Array.isArray(value)) return [];
  const refs: ClueContextRef[] = [];
  for (const raw of value) {
    if (typeof raw === "string") {
      const text = raw.trim();
      if (text) refs.push({ role: "context", ts: null, text });
      continue;
    }
    if (!isRecord(raw)) continue;
    const text =
      readNonEmptyString(raw.text) ??
      readNonEmptyString(raw.content) ??
      readNonEmptyString(raw.sentence) ??
      "";
    const role = readNonEmptyString(raw.role) ?? readNonEmptyString(raw.kind) ?? "context";
    const ts = readTs(raw.ts ?? raw.event_ts ?? raw.timestamp);
    if (!text && !role) continue;
    refs.push({ role, ts, text });
  }
  return refs;
}

/** 单条线索归一；缺少 clue_id 的脏数据直接丢弃（无法作为 React key / 复核对象）。 */
export function normalizeClue(raw: unknown): ClueItem | null {
  if (!isRecord(raw)) return null;
  const clueId = readId(raw.clue_id ?? raw.clueId ?? raw.id);
  if (!clueId) return null;
  const ts = readTs(raw.ts ?? raw.event_ts ?? raw.created_at) ?? 0;
  const audioRef = readNonEmptyString(raw.audio_ref) ?? readNonEmptyString(raw.audioRef);
  return {
    clue_id: clueId,
    ts,
    level: parseLevel(raw.level ?? raw.grade),
    risk_dir: readNonEmptyString(raw.risk_dir) ?? readNonEmptyString(raw.riskDir),
    risk_label:
      readNonEmptyString(raw.risk_label) ??
      readNonEmptyString(raw.risk_label_zh) ??
      readNonEmptyString(raw.risk_title),
    room: readNonEmptyString(raw.room) ?? readNonEmptyString(raw.room_name),
    inmate_id: readId(raw.inmate_id),
    inmate_name: readNonEmptyString(raw.inmate_name) ?? readNonEmptyString(raw.name),
    chair_summary:
      readNonEmptyString(raw.chair_summary) ??
      readNonEmptyString(raw.summary) ??
      readNonEmptyString(raw.reason),
    grade_status: normalizeGradeStatus(
      raw.grade_status ?? raw.gradeStatus ?? raw.status,
    ),
    demo: raw.demo === true,
    audio_available: raw.audio_available === true || raw.audioAvailable === true || !!audioRef,
    context_refs: normalizeContextRefs(raw.context_refs ?? raw.contextRefs),
    session_id: readId(raw.session_id),
    evidence: Array.isArray(raw.evidence) ? (raw.evidence as ClueEvidence[]) : [],
    night: raw.night === true,
    rule_version: raw.rule_version === "legacy" ? "legacy" : "v3",
    time_label: typeof raw.time_label === "string" ? raw.time_label : undefined,
  };
}

/** 数组 / {items}/{clues}/{data} 包装都接受，按 clue_id 去重。 */
export function normalizeClues(value: unknown): ClueItem[] {
  let list: unknown[] = [];
  if (Array.isArray(value)) {
    list = value;
  } else if (isRecord(value)) {
    const wrapped = value.items ?? value.clues ?? value.data;
    if (Array.isArray(wrapped)) list = wrapped;
  }
  const result: ClueItem[] = [];
  const seen = new Set<string>();
  for (const raw of list) {
    const clue = normalizeClue(raw);
    if (!clue || seen.has(clue.clue_id)) continue;
    seen.add(clue.clue_id);
    result.push(clue);
  }
  return result;
}

/**
 * 旧后端兜底：state.clues 缺席时把 verdicts[] 映射成线索卡，
 * 保证未升级的接口也能展示（无 context_refs / 无音频）。
 */
export function deriveCluesFromVerdicts(verdicts: readonly VerdictItem[]): ClueItem[] {
  return verdicts.map((verdict) => ({
    clue_id: verdict.clue_id,
    ts: Number.isFinite(verdict.ts) ? verdict.ts : 0,
    level: parseLevel(verdict.level),
    risk_dir: verdict.category,
    risk_label: verdict.category_zh,
    room: verdict.room,
    inmate_id: verdict.inmate_id,
    inmate_name: verdict.inmate_name,
    chair_summary: verdict.summary,
    grade_status: verdict.acked ? "reviewed" : normalizeGradeStatus(verdict.status),
    demo: false,
    audio_available: false,
    context_refs: [],
    session_id: null,
    evidence: [],
  }));
}

/** 声学标签字符串 / 对象数组 / {type: score} 映射均可。 */
export function normalizeAcousticTags(value: unknown): AcousticTag[] {
  if (Array.isArray(value)) {
    const tags: AcousticTag[] = [];
    for (const raw of value) {
      if (typeof raw === "string") {
        const tag = parseAcousticText(raw);
        if (tag) tags.push(tag);
        continue;
      }
      if (!isRecord(raw)) continue;
      const label =
        readNonEmptyString(raw.label) ??
        readNonEmptyString(raw.name) ??
        readNonEmptyString(raw.type) ??
        readNonEmptyString(raw.tag) ??
        readNonEmptyString(raw.event) ??
        readNonEmptyString(raw.class);
      if (!label) continue;
      const score =
        readFiniteNumber(raw.score) ??
        readFiniteNumber(raw.confidence) ??
        readFiniteNumber(raw.prob) ??
        readFiniteNumber(raw.probability);
      tags.push({ label: localizeAcoustic(label), score });
    }
    return tags;
  }
  if (isRecord(value)) {
    return Object.entries(value).flatMap(([label, score]) => {
      if (!label) return [];
      return [{ label: localizeAcoustic(label), score: readFiniteNumber(score) }];
    });
  }
  return [];
}

function parseAcousticText(raw: string): AcousticTag | null {
  const text = raw.trim();
  if (!text) return null;
  const match = /^([A-Za-z_\u4e00-\u9fa5-]+)(?:[\s:：]+([0-9.]+))?$/.exec(text);
  if (!match) return { label: text, score: null };
  const scoreText = match[2];
  const numeric = scoreText ? Number(scoreText) : null;
  return {
    label: localizeAcoustic(match[1]),
    score: numeric !== null && Number.isFinite(numeric) ? numeric : null,
  };
}

function localizeAcoustic(label: string): string {
  const text = label.trim();
  return ACOUSTIC_LABELS[text.toLowerCase()] ?? text;
}

/** 是否匹配当前筛选（客户端兜底过滤 / 复核后即时更新共用）。 */
export function matchesClueFilters(clue: ClueItem, filters: ClueFilters): boolean {
  if (filters.status !== "all" && clue.grade_status !== filters.status) return false;
  if (filters.level !== "all" && clue.level !== filters.level) return false;
  if (filters.room && clue.room !== filters.room) return false;
  return true;
}

export function filterClues(items: readonly ClueItem[], filters: ClueFilters): ClueItem[] {
  return items.filter((item) => matchesClueFilters(item, filters));
}

export function countClues(items: readonly ClueItem[]): ClueCounts {
  const counts: ClueCounts = { all: 0, pending: 0, reviewed: 0, closed: 0 };
  for (const item of items) {
    counts.all += 1;
    counts[item.grade_status] += 1;
  }
  return counts;
}

export function uniqueRooms(items: readonly ClueItem[]): string[] {
  const rooms = new Set<string>();
  for (const item of items) {
    if (item.room) rooms.add(item.room);
  }
  return Array.from(rooms).sort((a, b) => a.localeCompare(b, "zh-CN"));
}

/** 上下文角色 -> 中文（前一句 / 当前句 / 后一句）。 */
const CONTEXT_ROLE_LABELS: Record<string, string> = {
  prev: "前一句",
  previous: "前一句",
  before: "前一句",
  pre: "前一句",
  previous_sentence: "前一句",
  current: "当前句",
  cur: "当前句",
  self: "当前句",
  center: "当前句",
  current_sentence: "当前句",
  next: "后一句",
  after: "后一句",
  post: "后一句",
  next_sentence: "后一句",
  context: "上下文",
  session: "会话",
};

export function contextRoleLabel(role: string): string {
  const key = role.trim().toLowerCase();
  return CONTEXT_ROLE_LABELS[key] ?? (role.trim() || "上下文");
}

export function isCurrentContextRole(role: string): boolean {
  const key = role.trim().toLowerCase();
  return (
    key === "current" ||
    key === "cur" ||
    key === "self" ||
    key === "center" ||
    key === "current_sentence" ||
    role.trim() === "当前句"
  );
}
