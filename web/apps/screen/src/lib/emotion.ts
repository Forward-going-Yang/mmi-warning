import type {
  EmotionDetail,
  EmotionDim,
  EmotionRankRow,
  MessageItem,
} from "@wscf/shared";

/**
 * 新的「个人基线偏离」三态（中文）。
 * 旧 emotion2vec 标签（happy/sad/...）已停用、历史数据不展示。
 */
export type DeviationLabel = "亢奋" | "低落" | "正常";

/** 偏离徽标数据：label 必有；score 缺失（无基线/旧数据）时只显示标签。 */
export interface DeviationBadgeData {
  label: DeviationLabel;
  /** 偏离分（相对个人基线的稳健 z 偏离，约 0~20+）；无分数为 null。 */
  score: number | null;
}

export interface DeviationMeta {
  /** 主色：亢奋橙红 / 低落蓝 / 正常绿。 */
  color: string;
  bg: string;
  border: string;
}

/** 与 docs/emotion-baseline-integration.md §5 的配色约定一致。 */
export const DEVIATION_META: Record<DeviationLabel, DeviationMeta> = {
  亢奋: {
    color: "#f59e0b",
    bg: "rgba(245, 158, 11, 0.14)",
    border: "rgba(245, 158, 11, 0.5)",
  },
  低落: {
    color: "#38bdf8",
    bg: "rgba(56, 189, 248, 0.14)",
    border: "rgba(56, 189, 248, 0.5)",
  },
  正常: {
    color: "#3ddc97",
    bg: "rgba(61, 220, 151, 0.12)",
    border: "rgba(61, 220, 151, 0.42)",
  },
};

const LABELS: readonly string[] = ["亢奋", "低落", "正常"];

function isDeviationLabel(value: string): value is DeviationLabel {
  return LABELS.includes(value);
}

/** 防御性解析分数：仅接受有限数字；非法/缺失返回 null。 */
function readScore(value: unknown): number | null {
  if (typeof value !== "number") return null;
  return Number.isFinite(value) ? value : null;
}

/**
 * 消息 -> 偏离徽标数据。
 * emotion 不是「亢奋 / 低落 / 正常」三态中文（空值、旧 emotion2vec 标签、
 * 其他脏数据）时返回 null：大屏不显示任何旧情绪标签。
 */
export function deviationOf(
  item: Pick<MessageItem, "emotion" | "emotion_score"> | null | undefined,
): DeviationBadgeData | null {
  if (!item) return null;
  const label = typeof item.emotion === "string" ? item.emotion.trim() : "";
  if (!isDeviationLabel(label)) return null;
  return { label, score: readScore(item.emotion_score) };
}

/** 徽标文案：「偏离·亢奋 7.9」；无分数/不展示分数时只显示「偏离·亢奋」。 */
export function deviationText(deviation: DeviationBadgeData, showScore = true): string {
  const text = "偏离·" + deviation.label;
  if (!showScore || deviation.score === null) return text;
  return text + " " + deviation.score.toFixed(1);
}

/**
 * 是否属于真正的「偏离」（亢奋 / 低落）。
 *
 * 新分级下正常转写的 level 为 null（白字、无等级徽标），「正常」不算偏离：
 * 若继续画绿色的「偏离·正常」徽标，会被误读成 L3，因此大屏只在真偏离时显示徽标。
 */
export function isDeviation(
  deviation: DeviationBadgeData | null | undefined,
): deviation is DeviationBadgeData {
  return !!deviation && deviation.label !== "正常";
}

/** 犯人最近一条已见消息的偏离快照（大屏左栏卡片用，跨轮询缓存）。 */
export interface LatestDeviationRecord {
  /** 最近一条消息的时间戳/ID，用于判断后续消息是否更新。 */
  ts: number;
  message_id: number;
  /** 最近一条消息的偏离；该消息没有 emotion 时为 null（卡片隐藏徽标）。 */
  deviation: DeviationBadgeData | null;
}

/**
 * 把一批消息合并进「各犯人最近一条消息」缓存。
 * - 同一犯人只保留 ts（其次 message_id）最大的消息；
 * - 最新消息没有偏离时记为 null，避免旧徽标残留；
 * - 无更新时返回原对象，减少无谓重渲染。
 */
export function mergeLatestDeviations(
  previous: Record<string, LatestDeviationRecord>,
  messages: readonly MessageItem[],
): Record<string, LatestDeviationRecord> {
  let next: Record<string, LatestDeviationRecord> | null = null;
  for (const message of messages) {
    const inmateId = message?.inmate_id;
    if (!inmateId) continue;
    const key = String(inmateId);
    const current = (next ?? previous)[key];
    if (
      current &&
      (message.ts < current.ts ||
        (message.ts === current.ts && message.message_id <= current.message_id))
    ) {
      continue;
    }
    if (!next) next = { ...previous };
    next[key] = {
      ts: message.ts,
      message_id: message.message_id,
      deviation: deviationOf(message),
    };
  }
  return next ?? previous;
}

/** 取某犯人最近一条消息的偏离；无记录/无偏向返回 null。 */
export function latestDeviationOf(
  records: Record<string, LatestDeviationRecord>,
  inmateId: string,
): DeviationBadgeData | null {
  return records[inmateId]?.deviation ?? null;
}

/* ============================================================
   情绪五分类倾向（v10）：main 分类 + 置信度 + 依据。
   只做展示解析：字段缺失 / 非法值一律降级，不抛错、不显示脏数据。
   ============================================================ */

/** 情绪五分类主状态（与后端 primary 一致）。 */
export type TendencyState = "愤怒" | "喜悦" | "悲伤" | "焦虑" | "平静";

export interface TendencyMeta {
  /** 主色：愤怒橙红 / 喜悦金黄 / 悲伤蓝 / 焦虑紫 / 平静灰绿。 */
  color: string;
  bg: string;
  border: string;
}

/** 五分类配色：低饱和胶囊标签，与 DEVIATION_META 视觉一致。 */
export const TENDENCY_META: Record<TendencyState, TendencyMeta> = {
  愤怒: {
    color: "#ff6b4a",
    bg: "rgba(255, 107, 74, 0.14)",
    border: "rgba(255, 107, 74, 0.48)",
  },
  喜悦: {
    color: "#f5c542",
    bg: "rgba(245, 197, 66, 0.14)",
    border: "rgba(245, 197, 66, 0.48)",
  },
  悲伤: {
    color: "#4da3ff",
    bg: "rgba(77, 163, 255, 0.14)",
    border: "rgba(77, 163, 255, 0.48)",
  },
  焦虑: {
    color: "#c9a6ff",
    bg: "rgba(201, 166, 255, 0.14)",
    border: "rgba(201, 166, 255, 0.48)",
  },
  平静: {
    color: "#8fae9f",
    bg: "rgba(143, 174, 159, 0.12)",
    border: "rgba(143, 174, 159, 0.4)",
  },
};

const TENDENCY_STATES: readonly string[] = ["愤怒", "喜悦", "悲伤", "焦虑", "平静"];

function isTendencyState(value: string): value is TendencyState {
  return TENDENCY_STATES.includes(value);
}

/** 情绪倾向徽标数据：state/confidence 用于消息卡一行文案，detail 用于悬浮完整分析。 */
export interface EmotionTendencyData {
  state: TendencyState;
  confidence: number | null;
  detail: EmotionDetail;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null;
}

function readFinite(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

/** 百分数兜底：仅接受有限数字并夹到 0~100；非法返回 null。 */
function readPercent(value: unknown): number | null {
  const num = readFinite(value);
  if (num === null) return null;
  return Math.min(100, Math.max(0, num));
}

function readRanking(value: unknown): EmotionRankRow[] {
  if (!Array.isArray(value)) return [];
  const rows: EmotionRankRow[] = [];
  for (const row of value) {
    if (!isRecord(row)) continue;
    const state = typeof row.state === "string" ? row.state.trim() : "";
    if (!state) continue;
    rows.push({ state, confidence: readPercent(row.confidence) ?? 0 });
  }
  return rows;
}

function readEvidence(value: unknown): string[] {
  if (!Array.isArray(value)) return [];
  const evidence: string[] = [];
  for (const item of value) {
    if (typeof item !== "string") continue;
    const text = item.trim();
    if (text) evidence.push(text);
  }
  return evidence;
}

function readDim(value: unknown): EmotionDim | null {
  if (!isRecord(value)) return null;
  return {
    z: readFinite(value.z),
    level: typeof value.level === "string" ? value.level : "",
    change: typeof value.change === "string" ? value.change : null,
  };
}

function readDims(value: unknown): Record<string, EmotionDim> {
  const dims: Record<string, EmotionDim> = {};
  if (!isRecord(value)) return dims;
  for (const [key, rawDim] of Object.entries(value)) {
    const dim = readDim(rawDim);
    if (dim) dims[key] = dim;
  }
  return dims;
}

/**
 * 消息 -> 情绪倾向。
 * emotion_detail 缺失、primary 非五分类、非对象时返回 null（大屏不显示徽标）。
 * 其余字段逐项做类型守卫，保证 title 渲染不会读到 undefined / 非法值。
 */
export function tendencyOf(
  message: Pick<MessageItem, "emotion_detail"> | null | undefined,
): EmotionTendencyData | null {
  if (!message) return null;
  const raw: unknown = message.emotion_detail;
  if (!isRecord(raw)) return null;
  const primary = typeof raw.primary === "string" ? raw.primary.trim() : "";
  if (!isTendencyState(primary)) return null;
  const ranking = readRanking(raw.ranking);
  const confidence =
    readPercent(raw.confidence) ??
    ranking.find((row) => row.state === primary)?.confidence ??
    null;
  const detail: EmotionDetail = {
    version:
      typeof raw.version === "number" && Number.isFinite(raw.version)
        ? raw.version
        : undefined,
    primary,
    confidence,
    ranking,
    evidence: readEvidence(raw.evidence),
    dims: readDims(raw.dims),
    deviation: readFinite(raw.deviation),
    level: typeof raw.level === "string" ? raw.level : null,
    tail_rise_hz: readFinite(raw.tail_rise_hz),
    needs_text: typeof raw.needs_text === "boolean" ? raw.needs_text : undefined,
  };
  return { state: primary, confidence, detail };
}

/** 悬浮提示里四维的展示顺序与中文名。 */
const DIM_ORDER: readonly (readonly [string, string])[] = [
  ["pitch", "音高"],
  ["rate", "语速"],
  ["loudness", "音量"],
  ["intonation", "语调"],
];

/** 必须出现在徽标 title 里的免责声明。 */
const TENDENCY_HINT = "相对个人基线，仅供参考，需人工复核，不自动报警";

function formatPercent(value: number | null): string {
  return value === null ? "—" : Math.round(value) + "%";
}

/** 徽标文案：「悲伤 99%」；无置信度时只显示主分类。 */
/** 大屏展示门槛（2026-12-04 用户口径）：置信度必须 >50%。 */
export const TENDENCY_DISPLAY_MIN_CONFIDENCE = 50;

/**
 * 大屏是否展示这条情绪倾向：
 * - 必须是五分类之一且不是「平静」；
 * - 置信度必须 > 50%（只显示最高的那一类，低置信的一律不显示）。
 */
export function shouldDisplayTendency(
  tendency: EmotionTendencyData | null,
): tendency is EmotionTendencyData {
  if (!tendency) return false;
  if (tendency.state === "平静") return false;
  const confidence = tendency.confidence;
  if (confidence === null || !Number.isFinite(confidence)) return false;
  return confidence > TENDENCY_DISPLAY_MIN_CONFIDENCE;
}

export function tendencyText(tendency: EmotionTendencyData): string {
  if (tendency.confidence === null) return tendency.state;
  return tendency.state + " " + formatPercent(tendency.confidence);
}

/**
 * 徽标悬浮文案（多行）：
 * 主分类 + 置信度、前 3 排名、依据、四维（level + change）、偏离分、免责声明。
 * 只在 title 里展开，消息卡上始终只有一行。
 */
export function tendencyTitle(tendency: EmotionTendencyData): string {
  const detail = tendency.detail;
  const lines: string[] = [
    "情绪倾向：" + tendency.state + " " + formatPercent(tendency.confidence),
    "（置信度为相对个人基线的匹配度，不是概率）",
  ];

  const ranking = detail.ranking.slice(0, 3);
  if (ranking.length > 0) {
    lines.push(
      "排名：" +
        ranking
          .map((row) => row.state + " " + formatPercent(row.confidence))
          .join(" ＞ "),
    );
  }

  if (detail.evidence.length > 0) {
    lines.push("依据：" + detail.evidence.join("、"));
  }

  const dims = detail.dims ?? {};
  const dimTexts: string[] = [];
  for (const [key, label] of DIM_ORDER) {
    const dim = dims[key];
    if (!dim || !dim.level) continue;
    dimTexts.push(
      label + " " + dim.level + (dim.change ? "（" + dim.change + "）" : ""),
    );
  }
  if (dimTexts.length > 0) {
    lines.push("四维：" + dimTexts.join("｜"));
  }

  if (detail.deviation !== null && detail.deviation !== undefined) {
    lines.push("偏离分：" + Number(detail.deviation.toFixed(2)).toString());
  }

  lines.push(TENDENCY_HINT);
  return lines.join("\n");
}

