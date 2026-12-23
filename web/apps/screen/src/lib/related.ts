import type { ExplainV1, MergedMessage } from "@wscf/shared";
import { audioUrl } from "./audio";
import { parseExplain } from "./explain";
import {
  normalizeClue,
  normalizeContextRefs,
  normalizeMergedMessages,
  type ClueContextRef,
  type ClueItem,
} from "./clues";

/**
 * 线索解释（判级依据）类型与防御性解析 —— 对应契约 §D：
 *   GET /api/clues/{clue_id}/related
 *   { clue, factors, messages, context_refs, audio_url }
 *
 * 口径：
 * - factors 为「导致该等级」的权重因子（core.evidence / context_trace 解析结果）；
 * - messages 只含触发句与证据句（role=trigger|evidence），上下文句只进 context_refs；
 * - 双模型委员会结论（7B/4B/一致性/原文引用）从 evidence proposition 解析，
 *   解析不到时为 null，由解释面板降级展示；
 * - 后端未就绪 / 字段漂移时一律降级为空数组，任何脏数据都不能让大屏崩溃。
 */

/** 相关消息角色：触发该线索的句子 / 支撑判级的证据句子。 */
export type RelatedRole = "trigger" | "evidence";

/** 判级因子（权重为 0~1 的原始权重，展示时再换算占比）。 */
export interface RelatedFactor {
  factor: string;
  label: string;
  weight: number;
  detail: string;
}

/** 相关消息（逐条播放用 audio_url / audio_available）。 */
export interface RelatedMessage {
  message_id: string;
  ts: number;
  text: string;
  node_id: string | null;
  role: RelatedRole;
  audio_available: boolean;
  audio_url: string | null;
}

/** 上下文引用（与线索卡的 context_refs 同构，不参与「相关消息」播放）。 */
export type RelatedContextRef = ClueContextRef;

/**
 * 双模型委员会结论（7B 精度门 + 4B 召回）：
 * 从 evidence semantic proposition 的「7B=…；4B=…；原文引用：「…」」解析。
 */
export interface ModelCommittee {
  /** 7B（主模型）结论中文标签；null 表示证据未提供 / 模型不可用。 */
  primary: string | null;
  /** 4B（次模型）结论中文标签；null 表示证据未提供 / 模型不可用。 */
  secondary: string | null;
  /** true 一致 / false 不一致 / null 仅单模型可用（无法比较）。 */
  consistent: boolean | null;
  /** 原文引用（后端已做原文校验；无可用引用时为 null）。 */
  quote: string | null;
}

/** 解释面板的一次完整数据。 */
export interface RelatedPayload {
  clue: ClueItem;
  factors: RelatedFactor[];
  messages: RelatedMessage[];
  context_refs: RelatedContextRef[];
  audio_url: string | null;
  /** 双模型委员会结论；旧线索 / 无 semantic evidence 时为 null。 */
  committee: ModelCommittee | null;
  /** F-002 统一解释对象；后端未透传 / 旧线索时为 null（前端降级到旧字段）。 */
  explain: ExplainV1 | null;
  /** P1-1 合并卡原始消息（related 接口按 merged_from 反查）；旧线索为空数组。 */
  merged_messages: MergedMessage[];
}

/** 因子 + 占比（0~100）。 */
export interface FactorShare extends RelatedFactor {
  share: number;
}

/** 解释接口路径（组件不直接拼 URL）。 */
export function relatedPath(clueId: string): string {
  return "/api/clues/" + encodeURIComponent(clueId) + "/related";
}

/** 单条相关消息的播放地址：消息自带 audio_url > 整条音频 > /api/clues/{id}/audio。 */
export function resolveMessageAudioUrl(
  message: Pick<RelatedMessage, "audio_url">,
  payload: RelatedPayload | null,
  clueId: string,
): string {
  return message.audio_url || payload?.audio_url || audioUrl(clueId);
}

/** 相关消息角色中文。 */
export function relatedRoleLabel(role: RelatedRole): string {
  return role === "trigger" ? "触发句" : "证据句";
}

/**
 * 因子权重 -> 占比（0~100）。
 * weight 可能是 0~1 的可信度，也可能是 0~100 的分值；统一按「相对占比」换算，
 * 全部为 0 时退化为等分，保证条形图不空白。
 */
export function factorShares(factors: readonly RelatedFactor[]): FactorShare[] {
  if (factors.length === 0) return [];
  const rows = factors.map((item) => ({
    ...item,
    weight: Number.isFinite(item.weight) ? Math.max(0, item.weight) : 0,
  }));
  const total = rows.reduce((sum, item) => sum + item.weight, 0);
  return rows.map((item) => ({
    ...item,
    share: total > 0 ? (item.weight / total) * 100 : 100 / rows.length,
  }));
}

/** 由权重最高的 1~2 个因子汇总一句「判断摘要」（后端未给 chair_summary 时兜底）。 */
export function summarizeFactors(factors: readonly RelatedFactor[]): string {
  const top = factorShares(factors)
    .filter((item) => item.weight > 0)
    .sort((a, b) => b.weight - a.weight)
    .slice(0, 2);
  if (top.length === 0) return "";
  return top
    .map((item) => "「" + (item.label || item.factor) + "」 " + Math.round(item.share) + "%")
    .join("；");
}

// ---------- 双模型委员会（7B / 4B）解析 ----------

/** 语义结论枚举 -> 中文展示标签。 */
const SEMANTIC_LABELS: Record<string, string> = {
  real_risk: "实时风险",
  uncertain: "不确定",
  reported: "转述",
  fiction: "影视",
  joke: "玩笑",
  test: "测试",
  unavailable: "语义不可用",
};

/** 后端可能返回英文枚举 / 中文别名 / 旧字段名，统一归一到上面的枚举键。 */
const SEMANTIC_ALIASES: Record<string, string> = {
  real_risk: "real_risk",
  real: "real_risk",
  live: "real_risk",
  risk: "real_risk",
  实时风险: "real_risk",
  现场风险: "real_risk",
  现行风险: "real_risk",
  uncertain: "uncertain",
  unknown: "uncertain",
  unsure: "uncertain",
  不确定: "uncertain",
  不明: "uncertain",
  reported: "reported",
  report: "reported",
  quote: "reported",
  转述: "reported",
  引用: "reported",
  fiction: "fiction",
  film: "fiction",
  movie: "fiction",
  tv: "fiction",
  lyric: "fiction",
  影视: "fiction",
  电影: "fiction",
  歌词: "fiction",
  joke: "joke",
  joking: "joke",
  玩笑: "joke",
  开玩笑: "joke",
  test: "test",
  testing: "test",
  测试: "test",
  演练: "test",
  unavailable: "unavailable",
  unavailable_llm: "unavailable",
  不可用: "unavailable",
  语义不可用: "unavailable",
};

/** 7B=… / 4B=…：抓取值到下一个分号/逗号/换行为止（形如「7B=实时风险」）。 */
const MODEL_PRIMARY_RE = /7B\s*[=＝:：]\s*([^；;，,\n]+)/;
const MODEL_SECONDARY_RE = /4B\s*[=＝:：]\s*([^；;，,\n]+)/;
/** 原文引用：「…」/ 原文引用「…」；无引用时后端写「无可用原文引用」不会命中。 */
const MODEL_QUOTE_RE = /原文引用\s*[：:]?\s*「([^」]*)」/;

function canonicalSemantic(value: string): string {
  const text = value.trim().toLowerCase().replace(/\s+/g, "");
  if (!text) return "";
  return SEMANTIC_ALIASES[text] ?? text;
}

function semanticDisplayLabel(value: string): string {
  return SEMANTIC_LABELS[canonicalSemantic(value)] ?? value.trim();
}

/** 解析一侧模型结论；空值 / 「不可用」一律视为未提供（null）。 */
function readModelValue(match: RegExpMatchArray | null): string | null {
  const text = (match?.[1] ?? "").replace(/[。；;，,\s]+$/g, "").trim();
  if (!text) return null;
  if (canonicalSemantic(text) === "unavailable") return null;
  return semanticDisplayLabel(text);
}

/**
 * 从 related 的 factors / clue.evidence / clue 摘要里解析双模型委员会结论。
 *
 * 后端 evidence（etype=semantic）proposition 形如：
 *   上下文语义判定为「实时风险」：7B=实时风险；4B=转述；原文引用：「他说再过来就捅死他」
 * 解析不出任何模型结论时返回 null（面板显示「未包含双模型结论」，不崩）。
 */
export function parseModelCommittee(
  payload: Pick<RelatedPayload, "clue" | "factors">,
): ModelCommittee | null {
  const texts: string[] = [];
  for (const factor of payload.factors) {
    if (factor.detail) texts.push(factor.detail);
    if (factor.label) texts.push(factor.label);
  }
  const clue = payload.clue;
  for (const item of clue.evidence ?? []) {
    if (!item || typeof item !== "object") continue;
    if (typeof item.detail === "string" && item.detail) texts.push(item.detail);
    if (typeof item.label === "string" && item.label) texts.push(item.label);
  }
  if (clue.chair_summary) texts.push(clue.chair_summary);

  let primary: string | null = null;
  let secondary: string | null = null;
  let quote: string | null = null;
  for (const text of texts) {
    if (!text) continue;
    const primaryValue = readModelValue(MODEL_PRIMARY_RE.exec(text));
    const secondaryValue = readModelValue(MODEL_SECONDARY_RE.exec(text));
    const quoteMatch = MODEL_QUOTE_RE.exec(text);
    if (!primary && primaryValue) primary = primaryValue;
    if (!secondary && secondaryValue) secondary = secondaryValue;
    if (!quote && quoteMatch) {
      const value = quoteMatch[1].replace(/\s+/g, " ").trim();
      if (value) quote = value;
    }
    if (primary && secondary && quote) break;
  }
  // 只有原文引用、没有任何模型结论：按「未包含双模型结论」降级。
  if (!primary && !secondary) return null;
  return {
    primary,
    secondary,
    consistent:
      primary && secondary
        ? canonicalSemantic(primary) === canonicalSemantic(secondary)
        : null,
    quote,
  };
}

// ---------- 解析工具（防御性：任何类型漂移都不抛异常） ----------

const EMPTY_CLUE: ClueItem = {
  clue_id: "",
  ts: 0,
  level: null,
  risk_dir: null,
  risk_label: null,
  room: null,
  inmate_id: null,
  inmate_name: null,
  chair_summary: null,
  grade_status: "pending",
  demo: false,
  audio_available: false,
  context_refs: [],
  session_id: null,
  evidence: [],
  merged_messages: [],
  rule_version: "v3",
};

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null;
}

function readString(value: unknown): string | null {
  if (typeof value !== "string") return null;
  const text = value.trim();
  return text ? text : null;
}

function readNumber(value: unknown): number | null {
  if (typeof value === "number" && Number.isFinite(value)) return value;
  if (typeof value === "string" && value.trim() !== "") {
    const numeric = Number(value);
    if (Number.isFinite(numeric)) return numeric;
  }
  return null;
}

function readId(value: unknown): string | null {
  if (typeof value === "number" && Number.isFinite(value)) return String(value);
  return readString(value);
}

function readBool(value: unknown): boolean | null {
  if (typeof value === "boolean") return value;
  if (typeof value === "number") return value !== 0;
  const text = (readString(value) ?? "").toLowerCase();
  if (text === "true" || text === "1" || text === "yes") return true;
  if (text === "false" || text === "0" || text === "no") return false;
  return null;
}

/** {ok,data} 包装 / 裸 payload 都接受；只有 data 里确实是解释结构时才解包。 */
function unwrapRelated(raw: unknown): unknown {
  if (!isRecord(raw)) return raw;
  const inner = raw.data;
  if (!isRecord(inner)) return raw;
  const looksLikePayload =
    "clue" in inner ||
    "factors" in inner ||
    "messages" in inner ||
    "context_refs" in inner ||
    "contextRefs" in inner;
  return looksLikePayload ? inner : raw;
}

const TRIGGER_ROLES = new Set([
  "trigger",
  "trigger_sentence",
  "current",
  "cur",
  "self",
  "触发",
  "触发句",
  "当前句",
]);

/** 角色归一：trigger* / 当前句 / 触发 -> trigger；其余（evidence/context/未知）-> evidence。 */
function normalizeRelatedRole(value: unknown): RelatedRole {
  const text = (readString(value) ?? "").toLowerCase();
  return TRIGGER_ROLES.has(text) ? "trigger" : "evidence";
}

function normalizeRelatedClue(raw: unknown, clueId: string): ClueItem {
  const base: Record<string, unknown> = isRecord(raw) ? { ...raw } : {};
  if (!readId(base.clue_id) && !readId(base.clueId) && !readId(base.id)) {
    base.clue_id = clueId;
  }
  const clue = normalizeClue(base);
  return clue ?? { ...EMPTY_CLUE, clue_id: clueId };
}

function normalizeFactors(raw: unknown): RelatedFactor[] {
  if (!Array.isArray(raw)) return [];
  const factors: RelatedFactor[] = [];
  for (const item of raw) {
    if (!isRecord(item)) continue;
    const factor = readString(item.factor) ?? readString(item.key) ?? readString(item.type) ?? "factor";
    const label = readString(item.label) ?? readString(item.name) ?? factor;
    const weight =
      readNumber(item.weight) ?? readNumber(item.score) ?? readNumber(item.value) ?? 0;
    const detail =
      readString(item.detail) ??
      readString(item.proposition) ??
      readString(item.reason) ??
      readString(item.text) ??
      "";
    factors.push({ factor, label, weight, detail });
  }
  return factors;
}

function normalizeMessages(raw: unknown, clue: ClueItem): RelatedMessage[] {
  if (!Array.isArray(raw)) return [];
  const messages: RelatedMessage[] = [];
  raw.forEach((item, index) => {
    if (!isRecord(item)) return;
    const text =
      readString(item.text) ??
      readString(item.transcript) ??
      readString(item.content) ??
      readString(item.sentence) ??
      "";
    const ts =
      readNumber(item.ts) ?? readNumber(item.timestamp) ?? readNumber(item.created_at) ?? 0;
    const messageId =
      readId(item.message_id) ??
      readId(item.messageId) ??
      readId(item.id) ??
      "related-" + index;
    // 既无文本也无时间戳的脏项直接丢弃（无法展示也无法定位）。
    if (!text && ts <= 0) return;
    const audioHref = readString(item.audio_url) ?? readString(item.audioUrl);
    messages.push({
      message_id: messageId,
      ts,
      text,
      node_id: readString(item.node_id) ?? readString(item.nodeId),
      role: normalizeRelatedRole(item.role),
      // 后端未给 audio_available 时：有 audio_url 或整条线索有音频即可播放（逐条先共用同一段）。
      audio_available: readBool(item.audio_available) ?? (!!audioHref || clue.audio_available),
      audio_url: audioHref,
    });
  });
  return messages;
}

/**
 * 接口原始响应 -> RelatedPayload；无法识别时返回 null（面板显示空态，不崩）。
 * clueId 用于补齐后端漏掉的 clue_id 与空态兜底。
 */
export function normalizeRelated(raw: unknown, clueId: string): RelatedPayload | null {
  const payload = unwrapRelated(raw);
  if (!isRecord(payload)) return null;

  const clueRaw = isRecord(payload.clue) ? payload.clue : payload;
  const clue = normalizeRelatedClue(clueRaw, clueId);
  const factors = normalizeFactors(payload.factors ?? payload.evidence);
  const audioUrlValue = readString(payload.audio_url) ?? readString(payload.audioUrl);

  return {
    clue,
    factors,
    messages: normalizeMessages(payload.messages, clue),
    context_refs: normalizeContextRefs(payload.context_refs ?? payload.contextRefs),
    audio_url: audioUrlValue,
    committee: parseModelCommittee({ clue, factors }),
    explain: parseExplain(payload.explain),
    merged_messages: normalizeMergedMessages(
      payload.merged_messages ?? payload.mergedMessages,
    ),
  };
}
