import type {
  EmotionDetail,
  EmotionDim,
  EmotionRankRow,
  MessageItem,
} from "@wscf/shared";
import {
  hasFineEmotionEvidence,
  predictFineEmotion,
  type FineEmotionLabel,
} from "./fineEmotion";

/**
 * 新的「个人基线偏离」三态（中文）。
 * 旧 emotion2vec 标签（happy/sad/...）已停用、历史数据不展示。
 */
export type DeviationLabel = "亢奋" | "低落" | "正常" | "未评估";

/** 偏离徽标数据：label 必有；score 缺失（无基线/旧数据）时只显示标签。 */
export interface DeviationBadgeData {
  label: DeviationLabel;
  /** 偏离分（相对个人基线的稳健 z 偏离，约 0~20+）；无分数为 null。 */
  score: number | null;
  /** 「未评估」的原因（无基线/音频太短/噪声大…），用于 tooltip。 */
  reason?: string | null;
  /** 四维明细（emotion_detail.dims，音高/语速/音量/语调），只用于悬停提示。 */
  dims?: Record<string, EmotionDim> | null;
}

/** 必须出现在徽标 title 里的免责声明（R1：悬停补充四维明细）。 */
export const DEVIATION_HINT = "相对个人正常水平的偏离，仅供参考、需人工复核，不自动报警";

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
  未评估: {
    color: "#8ea0b8",
    bg: "rgba(142, 160, 184, 0.12)",
    border: "rgba(142, 160, 184, 0.4)",
  },
};

const LABELS: readonly string[] = ["亢奋", "低落", "正常", "未评估"];

function isDeviationLabel(value: string): value is DeviationLabel {
  return LABELS.includes(value);
}

/** 防御性解析分数：仅接受有限数字；非法/缺失返回 null。 */
function readScore(value: unknown): number | null {
  if (typeof value !== "number") return null;
  return Number.isFinite(value) ? value : null;
}

/** 偏离方向中文前缀：亢奋 = 偏高、低落 = 偏低（「正常」不带方向）。 */
const DEVIATION_DIRECTION: Record<"亢奋" | "低落", string> = {
  亢奋: "偏高",
  低落: "偏低",
};

/**
 * 消息 -> 偏离徽标数据（R1：情绪三态常显，每条消息必须有且只有三态之一）。
 *
 * - 标签是「亢奋 / 低落 / 正常」：原样展示，分数存在就带上；
 * - 「未评估」、无基线、旧 emotion2vec 标签、空值、脏数据：一律按「正常」渲染
 *   （绿色、不带分数），原因保留到 tooltip；
 * - 返回值不再为 null，避免消息行出现空标签。
 */
export function deviationOf(
  item: Pick<MessageItem, "emotion" | "emotion_score" | "emotion_detail"> | null | undefined,
): DeviationBadgeData {
  if (!item) {
    // 没有消息数据时也按「正常」兜底，保证调用方永远拿到三态之一。
    return { label: "正常", score: null, reason: "无消息数据", dims: null };
  }
  const raw = item;
  const rawDetail: unknown = raw.emotion_detail;
  const detail = isRecord(rawDetail) ? rawDetail : null;
  // 四维明细与「未评估」原因都从 emotion_detail 里防御性读取。
  const dims = readDims(detail?.dims);
  const evidence = readEvidence(detail?.evidence);
  const reason = evidence.length > 0 ? evidence.join("；") : null;
  const label = typeof raw.emotion === "string" ? raw.emotion.trim() : "";
  if (label === "亢奋" || label === "低落" || label === "正常") {
    return { label, score: readScore(raw.emotion_score), reason, dims };
  }
  // 未评估 / 无基线 / 旧数据：显示「正常」（绿色），不带分数（R1）。
  return {
    label: "正常",
    score: null,
    reason: reason ?? "未评估（无基线 / 旧数据），按正常展示",
    dims,
  };
}

/**
 * 徽标文案：「偏高·亢奋 24.7」/「偏低·低落 30.1」/「正常」。
 * 分数存在且 showScore 时一直显示；「未评估」按正常渲染（无分数）。
 */
export function deviationText(deviation: DeviationBadgeData, showScore = true): string {
  const label = deviation.label === "未评估" ? "正常" : deviation.label;
  const score = label === "正常" && deviation.label === "未评估" ? null : deviation.score;
  const suffix = showScore && score !== null ? " " + score.toFixed(1) : "";
  if (label === "正常") return "正常" + suffix;
  return DEVIATION_DIRECTION[label] + "·" + label + suffix;
}

/**
 * 是否属于真正的「偏离」（亢奋 / 低落）。
 *
 * 「正常」（含未评估兜底）不算偏离：绿色徽标只表示基线偏离在正常区间，
 * 不参与等级判断，也不再被误读成 L3。
 */
export function isDeviation(
  deviation: DeviationBadgeData | null | undefined,
): deviation is DeviationBadgeData {
  return !!deviation && deviation.label !== "正常" && deviation.label !== "未评估";
}

/** 犯人最近一条已见消息的偏离快照（大屏左栏卡片用，跨轮询缓存）。 */
export interface LatestDeviationRecord {
  /** 最近一条消息的时间戳/ID，用于判断后续消息是否更新。 */
  ts: number;
  message_id: number;
  /** 最近一条消息的偏离；该消息没有 emotion 时为 null（卡片隐藏徽标）。 */
  deviation: DeviationBadgeData | null;
  /** 细标签（8 类，单标签）；无声学证据时为 null（卡片不显示）。 */
  fineLabel: FineEmotionLabel | null;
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
    const fineInput = {
      text: message.text,
      emotion: message.emotion,
      emotionScore: message.emotion_score,
      detail: message.emotion_detail ?? null,
    };
    next[key] = {
      ts: message.ts,
      message_id: message.message_id,
      deviation: deviationOf(message),
      fineLabel: hasFineEmotionEvidence(fineInput)
        ? predictFineEmotion(fineInput).label
        : null,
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

/** 取某犯人最近一条消息的细标签；无记录/无证据返回 null。 */
export function latestFineLabelOf(
  records: Record<string, LatestDeviationRecord>,
  inmateId: string,
): FineEmotionLabel | null {
  return records[inmateId]?.fineLabel ?? null;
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

/* ============================================================
   偏离徽标悬停明细（R1）：分数存在一直显示，悬停补充四维明细。
   ============================================================ */

/** 四维明细文案：音高/语速/音量/语调 + level（change）；无数据返回空串。 */
export function deviationDimText(
  dims: Record<string, EmotionDim> | null | undefined,
): string {
  if (!dims) return "";
  const parts: string[] = [];
  for (const [key, label] of DIM_ORDER) {
    const dim = dims[key];
    if (!dim || !dim.level) continue;
    parts.push(label + " " + dim.level + (dim.change ? "（" + dim.change + "）" : ""));
  }
  return parts.join("｜");
}

/**
 * 偏离徽标悬浮文案：三态文案 + 偏离分 + 四维明细 + 原因 + 免责声明。
 * 只在 title 里展开，消息行始终只有一行三态文案。
 */
export function deviationTitle(deviation: DeviationBadgeData): string {
  const label = deviation.label === "未评估" ? "正常" : deviation.label;
  const score = deviation.label === "未评估" ? null : deviation.score;
  const lines: string[] = [deviationText(deviation, true)];
  if (score !== null) {
    lines.push("偏离分 " + score.toFixed(1) + "（相对个人基线，越大偏离越明显）");
  } else if (label !== "正常") {
    lines.push("无偏离分");
  }
  const dimText = deviationDimText(deviation.dims);
  if (dimText) lines.push("四维：" + dimText);
  if (deviation.reason) lines.push("说明：" + deviation.reason);
  lines.push(DEVIATION_HINT);
  return lines.join("\n");
}
