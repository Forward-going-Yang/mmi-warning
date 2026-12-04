import type { MessageItem } from "@wscf/shared";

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
