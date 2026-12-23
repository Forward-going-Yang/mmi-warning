import type {
  DialogAnnotation,
  DialogAnnotationLine,
  DialogAnnotationSummary,
  DialogRisk,
  EvidenceStrength,
  ExplainGrade,
  ExplainV1,
  Level,
} from "@wscf/shared";
import { normalizeClues, riskMetaOf, type ClueItem } from "./clues.ts";

/**
 * F-002 统一解释对象（ExplainV1）前端工具。
 *
 * 原则：后端 `explain` 是唯一事实源，前端只做「字段读取 + 等级→色条令牌映射」，
 * 不按案例写死等级/颜色/摘要；旧线索没有 explain 时退回接口原有字段（兼容滚动发布）。
 */

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/**
 * 大屏侧 explain 扩展字段（2026-12-16 判级收口 §1.1/§1.3/§1.4）。
 *
 * 共享包 @wscf/shared 不在 AI-6 写域，按合同在 screen 侧补字段；
 * 后端未上线 / 旧线索时全部缺省，解析一律防御性降级（不崩、不伪造）。
 */
export interface ScreenExplainV1 extends ExplainV1 {
  /** 多风险：主方向在第一位、去重、最多 3 个（旧线索无该字段 = [risk_dir]）。 */
  risk_dirs?: string[] | null;
  /** 多风险中文标签（可选，与 risk_dirs 下标对齐）。 */
  risk_labels?: string[] | null;
  /** 规则 vs 主判冲突（§1.4）：前端只做提示，不参与判级。 */
  multi_source_conflict?: boolean | null;
  /** AI 不可用（§1.4）：模型理由被隐藏；卡片/抽屉标「AI 不可用」，不伪造批注。 */
  reason_model_hidden?: boolean | null;
  /** AI 不可用（§1.4，后端 2026-12-16 显式标记）：模型调用失败/超时。 */
  ai_unavailable?: boolean | null;
  /** 批注角色（§1.3）：explain_only = 只解释、不参与判级。 */
  dialog_annotation?: (DialogAnnotation & {
    role?: string | null;
    ai_unavailable?: boolean | null;
  }) | null;
}

/** 宽松解析：只认 `schema` 以 explain. 开头的对象，避免把脏字段当解释对象。 */
export function parseExplain(value: unknown): ExplainV1 | null {
  if (!isRecord(value)) return null;
  const schema = typeof value.schema === "string" ? value.schema : "";
  if (!schema.startsWith("explain.")) return null;
  return value as unknown as ExplainV1;
}

/** 从接口条目/解释接口里取 explain（顶层 explain 字段；兼容直接传 explain 对象）。 */
export function extractExplain(source: unknown): ExplainV1 | null {
  if (!isRecord(source)) return null;
  return parseExplain(source.explain) ?? parseExplain(source);
}

/** 把 `/api/clues`（数组或 {items|clues|data}）里的 explain 按 clue_id 建索引。 */
export function explainMapFromRaw(value: unknown): Record<string, ExplainV1> {
  const map: Record<string, ExplainV1> = {};
  let list: unknown[] = [];
  if (Array.isArray(value)) {
    list = value;
  } else if (isRecord(value)) {
    const nested = value.items ?? value.clues ?? value.data;
    if (Array.isArray(nested)) list = nested;
  }
  for (const item of list) {
    const explain = extractExplain(item);
    if (!explain) continue;
    const clueId = String(explain.clue_id || (isRecord(item) ? item.clue_id : "") || "");
    if (clueId) map[clueId] = explain;
  }
  return map;
}

/** ExplainV1.grade -> 数字等级；NONE/缺失为 null（不出线索）。 */
export function gradeToLevel(grade: ExplainGrade | null | undefined): Level | null {
  if (grade === "L1") return 1;
  if (grade === "L2") return 2;
  if (grade === "L3") return 3;
  return null;
}

/**
 * 线索等级：优先 explain.grade（唯一对象），旧线索退回线索自身 level。
 * 例外（复核合同 §2.2，2026-12-21）：复核误报把 core.clues.level 降为 3、grade_status=关闭，
 * 但 explain.grade 仍保留原判级（如 L1/L2，后端不在复核时改写 explain）。此时以线索自身 level=3 为准，
 * 否则主屏会显示旧等级「L1 已关闭」、L3 筛选/分段会按旧 explain 等级把已降级线索漏掉（真机 C-000821 实测）。
 */
export function levelOf(clue: ClueItem, explain: ExplainV1 | null): Level | null {
  if (clue.grade_status === "closed" && clue.level === 3) return 3;
  const fromExplain = gradeToLevel(explain?.grade);
  return fromExplain ?? clue.level ?? null;
}

/** 修复 B：后端标准理由（主）；旧线索无该字段返回空串，调用方降级展示。 */
export function reasonStandardOf(explain: ExplainV1 | null | undefined): string {
  return readText((explain as { reason_standard?: unknown } | null)?.reason_standard);
}

/** 修复 B：模型理由（次/补充）；与 risk_dir 冲突时后端不返回，前端不自行拼接。 */
export function reasonModelOf(explain: ExplainV1 | null | undefined): string {
  return readText((explain as { reason_model?: unknown } | null)?.reason_model);
}

/**
 * P2 预谋标记：只认 explain.plan === true（兼容 risk_flags.plan === true）。
 * 缺省 / false / 脏值一律不展示，不伪造「预谋」。
 */
export function explainPlanFlag(explain: ExplainV1 | null | undefined): boolean {
  if (!explain) return false;
  if (explain.plan === true) return true;
  const flags = explain.risk_flags;
  return isRecord(flags) && flags.plan === true;
}

/* ------------------------------ 判级标准 v2：证据强度（高/中/低） ------------------------------ */

export interface EvidenceStrengthView {
  strength: EvidenceStrength;
  /** 中文：高 / 中 / 低。 */
  label: "高" | "中" | "低";
  /** 卡片 tooltip：说明判据（与需求书 §4 一致）。 */
  hint: string;
}

const EVIDENCE_STRENGTH_LABELS: Record<EvidenceStrength, "高" | "中" | "低"> = {
  high: "高",
  medium: "中",
  low: "低",
};

const EVIDENCE_STRENGTH_HINTS: Record<EvidenceStrength, string> = {
  high: "证据强度高：原文明确、有前后文、模型与规则一致（可 L1）",
  medium: "证据强度中：原文较明确但上下文不足，或模型/规则一方不确定（最高 L2）",
  low: "证据强度低：仅 KWS/情绪/模糊表述，或引用校验失败（最高 L3 或复核）",
};

const EVIDENCE_STRENGTH_ALIASES: Record<string, EvidenceStrength> = {
  high: "high",
  h: "high",
  strong: "high",
  高: "high",
  强: "high",
  medium: "medium",
  mid: "medium",
  m: "medium",
  中: "medium",
  一般: "medium",
  low: "low",
  l: "low",
  weak: "low",
  低: "low",
  弱: "low",
};

/** 证据强度字段可能使用的键名（v2 正式字段 confidence_strength 优先，其余为兼容别名）。 */
const EVIDENCE_STRENGTH_KEYS = [
  "confidence_strength",
  "confidenceStrength",
  "evidence_strength",
  "evidenceStrength",
  "evidence_level",
  "evidenceLevel",
  "confidence_level",
  "confidenceLevel",
];

function evidenceStrengthView(strength: EvidenceStrength): EvidenceStrengthView {
  return {
    strength,
    label: EVIDENCE_STRENGTH_LABELS[strength],
    hint: EVIDENCE_STRENGTH_HINTS[strength],
  };
}

/**
 * P2/S3：解析 explain 证据强度（高/中/低）。
 * - 正式字段 explain.confidence_strength（high/medium/low/unknown）；
 * - 兼容 evidence_strength / evidence_level / confidence_level 及中文值；
 * - 字段缺失但 v2 数值 explain.confidence 存在时，按 §4 阈值降级推导（≥0.8 高 / ≥0.6 中 / <0.6 低）；
 * - 旧线索（v1）无字段时返回 null，卡片显示「证据：—」并按字段降级，不崩、不伪造。
 */
export function evidenceStrengthOf(
  explain: ExplainV1 | null | undefined,
): EvidenceStrengthView | null {
  if (!explain) return null;
  const record = explain as unknown as Record<string, unknown>;
  let raw: unknown = null;
  for (const key of EVIDENCE_STRENGTH_KEYS) {
    if (record[key] !== undefined && record[key] !== null) {
      raw = record[key];
      break;
    }
  }
  // 兼容 explain.confidence 直接给「高/中/低」；数字置信度走下方阈值推导。
  if (raw === null && typeof record.confidence === "string") raw = record.confidence;
  const text = typeof raw === "string" ? raw.trim().toLowerCase() : "";
  const direct = EVIDENCE_STRENGTH_ALIASES[text];
  if (direct) return evidenceStrengthView(direct);
  // 后端明确标 unknown/未知时不为「—」强行推导（不伪造）。
  if (text === "unknown" || text === "未知" || text === "none") return null;
  const numeric =
    typeof record.confidence === "number" && Number.isFinite(record.confidence)
      ? record.confidence
      : null;
  if (numeric === null) return null;
  const derived: EvidenceStrength =
    numeric >= 0.8 ? "high" : numeric >= 0.6 ? "medium" : "low";
  return evidenceStrengthView(derived);
}


/** 合并卡识别（P1-1 R1）：corrections.merged 或 context.merged_from 非空。 */
export function isMergedClue(explain: ExplainV1 | null | undefined): boolean {
  if (!explain) return false;
  if (explain.corrections?.merged === true) return true;
  const mergedFrom = explain.context?.merged_from;
  return Array.isArray(mergedFrom) && mergedFrom.length > 0;
}

/** 合并前等级（合并卡专用；旧线索/普通卡返回 null）。 */
export function mergedLevelBefore(explain: ExplainV1 | null | undefined): ExplainGrade | null {
  const before = explain?.context?.merged_level_before;
  if (before === "L1" || before === "L2" || before === "L3") return before;
  return null;
}

/** 合并卡数量：优先 merged_from 条数，后端消息缺失时退回已解析 merged_messages 条数。 */
export function mergedMessageCount(
  clue: ClueItem | null | undefined,
  explain: ExplainV1 | null | undefined,
): number {
  const mergedFrom = explain?.context?.merged_from;
  const fromCount = Array.isArray(mergedFrom) ? mergedFrom.length : 0;
  const messageCount = clue?.merged_messages?.length ?? 0;
  return Math.max(fromCount, messageCount);
}

/** 合并前后等级文案：L3 → L2；含 L1 时「合并后维持 L1」；旧数据缺 before 时显示合并后等级。 */
export function mergedLevelText(explain: ExplainV1 | null | undefined): string {
  if (!isMergedClue(explain)) return "";
  const before = mergedLevelBefore(explain);
  const after = explain?.grade ?? null;
  if (before && after && before === after) return "合并后维持 " + after;
  if (before && after) return before + " → " + after;
  return after ? "合并后 " + after : "窗口合并";
}

/** 合并卡时间线兜底行：merged_messages 未落库时用 context_refs 文本渲染。 */
export interface MergedContextRow {
  key: string;
  ts: number | null;
  text: string;
  label: string;
}

const CONTEXT_ROLE_LABELS: Record<string, string> = {
  prev: "前句",
  current: "当前句",
  next: "后句",
  context: "上下文",
};

/**
 * 合并卡时间线兜底（P1-1 补充）：merged_messages 为空时用 context_refs 文本渲染，
 * 不让时间线静默为空；limit<=0 表示不限条数。
 */
export function mergedContextRows(
  clue: ClueItem | null | undefined,
  limit = 5,
): MergedContextRow[] {
  const refs = clue?.context_refs ?? [];
  const rows: MergedContextRow[] = [];
  for (const [index, ref] of refs.entries()) {
    const text = String(ref.text || "").trim();
    if (!text) continue;
    rows.push({
      key: "ctx-" + index + "-" + (ref.role || "context"),
      ts: typeof ref.ts === "number" ? ref.ts : null,
      text,
      label: CONTEXT_ROLE_LABELS[ref.role] ?? "上下文",
    });
    if (limit > 0 && rows.length >= limit) break;
  }
  return rows;
}

/** 等级 → 色条令牌（presentation token，不是案例文案映射）。 */
export function toneOf(level: Level | null): "l1" | "l2" | "l3" | "none" {
  if (level === 1) return "l1";
  if (level === 2) return "l2";
  if (level === 3) return "l3";
  return "none";
}

/** 兼容旧列表兜底：把 explain 按 clue_id 塞回 ClueItem（只读渲染用）。 */
export interface ExplainClueItem extends ClueItem {
  explain: ExplainV1 | null;
}

/** 从 /api/screen/state.clues 之类的原始值构建带 explain 的线索列表（旧后端无 explain 时为 null）。 */
export function normalizeCluesWithExplain(value: unknown): ExplainClueItem[] {
  const map = explainMapFromRaw(value);
  return normalizeClues(value).map((item) => ({
    ...item,
    explain: map[item.clue_id] ?? null,
  }));
}

/* ------------------------------ 对话级批注（R1–R9） ------------------------------ */

/**
 * 批注角色（判级收口 §1.3）：explain_only = 只解释、不参与判级。
 * 后端会把逐条 risk 覆盖为主判 risk_dir；前端不再展示批注自己的方向结论。
 */
export const DIALOG_ANNOTATION_EXPLAIN_ONLY = "explain_only";

/** 大屏侧批注（在共享类型上补 role/ai_unavailable；旧批注缺字段按旧数据兼容展示）。 */
export interface ScreenDialogAnnotation extends DialogAnnotation {
  role: string;
  /** true = 模型调用失败/超时（后端 failed_annotation(ai_unavailable=True)），不是校验失败。 */
  ai_unavailable: boolean;
}

const DIALOG_RISKS: ReadonlyArray<DialogRisk> = [
  "suicide",
  "self_harm",
  "assault",
  "danger",
  "none",
];
const DIALOG_LEVELS: ReadonlyArray<ExplainGrade> = ["L1", "L2", "L3"];
/** pending 批注兜底 TTL：超时仍为 pending（服务重启/崩溃）时前端按无批注降级。 */
const PENDING_TTL_MS = 120_000;

function readText(value: unknown): string {
  return typeof value === "string" ? value.trim() : "";
}

function readNumber(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function normalizeDialogLine(value: unknown): DialogAnnotationLine | null {
  if (!isRecord(value)) return null;
  const idx = readNumber(value.idx);
  const risk = readText(value.risk);
  const text = readText(value.text);
  if (idx === null || !text || !(DIALOG_RISKS as readonly string[]).includes(risk)) return null;
  return {
    idx,
    text,
    risk: risk as DialogRisk,
    evidence: readText(value.evidence) || null,
    annotation: readText(value.annotation),
  };
}

function normalizeDialogSummary(value: unknown): DialogAnnotationSummary {
  const raw = isRecord(value) ? value : {};
  const riskTypes: DialogRisk[] = [];
  if (Array.isArray(raw.risk_types)) {
    for (const item of raw.risk_types) {
      const risk = readText(item);
      if (risk === "none" || !(DIALOG_RISKS as readonly string[]).includes(risk)) continue;
      if (!riskTypes.includes(risk as DialogRisk)) riskTypes.push(risk as DialogRisk);
    }
  }
  const levelHint = readText(raw.level_hint).toUpperCase();
  return {
    risk_types: riskTypes,
    level_hint: (DIALOG_LEVELS as readonly string[]).includes(levelHint)
      ? (levelHint as ExplainGrade)
      : null,
    reason: readText(raw.reason),
    plan: readText(raw.plan),
    measures: Array.isArray(raw.measures)
      ? raw.measures.map(readText).filter((item) => item.length > 0)
      : [],
  };
}

/** 防御性解析 explain.dialog_annotation；旧线索/普通窗口返回 null（前端降级）。 */
export function parseDialogAnnotation(
  explain: ExplainV1 | null | undefined,
): ScreenDialogAnnotation | null {
  if (!explain) return null;
  const raw = (explain as { dialog_annotation?: unknown }).dialog_annotation;
  if (!isRecord(raw)) return null;
  const schema = readText(raw.schema);
  if (!schema.startsWith("dialog_annotation.")) return null;
  const windowRaw = isRecord(raw.window) ? raw.window : {};
  const rawStatus = readText(raw.status);
  const status: DialogAnnotation["status"] =
    rawStatus === "pending" || rawStatus === "ready" || rawStatus === "failed"
      ? rawStatus
      : raw.valid === true
        ? "ready"
        : "failed";
  const modelRaw = isRecord(raw.model) ? raw.model : {};
  const windowEnd = readNumber(windowRaw.end_ts);
  if (status === "pending" && windowEnd !== null && Date.now() > windowEnd + PENDING_TTL_MS) {
    // 服务在批注执行中重启时 pending 可能残留：超过 TTL 按无批注降级（不显示「批注中」）。
    return null;
  }
  return {
    schema,
    status,
    /** §1.3：explain_only = 只解释；旧批注/缺失为空串。 */
    role: readText(raw.role).toLowerCase(),
    /** §1.4：模型调用失败/超时（AI 不可用），不是「输出非法」。 */
    ai_unavailable: raw.ai_unavailable === true,
    valid: raw.valid === true,
    window: {
      start_ts: readNumber(windowRaw.start_ts),
      end_ts: readNumber(windowRaw.end_ts),
      clue_id: readText(windowRaw.clue_id) || null,
    },
    lines: Array.isArray(raw.lines)
      ? raw.lines
          .map(normalizeDialogLine)
          .filter((item): item is DialogAnnotationLine => item !== null)
      : [],
    summary: normalizeDialogSummary(raw.summary),
    model: {
      name: readText(modelRaw.name),
      latency_ms: readNumber(modelRaw.latency_ms),
    },
    error: readText(raw.error),
  };
}

/** 卡片角标 / 抽屉自动展开用：pending | ready | failed | null（无批注）。 */
export function dialogAnnotationStatus(
  explain: ExplainV1 | null | undefined,
): DialogAnnotation["status"] | null {
  return parseDialogAnnotation(explain)?.status ?? null;
}

/* ------------------------------ L1 AI 可见性（R4） ------------------------------ */

/** 卡片 AI 角标四态：AI 主判 / AI 复核中 / AI 已复核 / 规则兜底（有且只有一种）。 */
export type AiCardState = "primary" | "reviewing" | "reviewed" | "fallback";

/** explain.ai_review（R3 异步复核）防御性解析结果。 */
export interface AiReviewData {
  status: "pending" | "ready" | "failed";
  role: string;
  semantic: string | null;
  risk_dir: string | null;
  /** 0~100 的置信度（后端可能给 0~1 或 0~100，统一归一）。 */
  confidence: number | null;
  reason: string;
  evidence_quote: string;
  latency_ms: number | null;
  model: string | null;
  error: string | null;
}

/** 卡片默认展示的 AI 结论（缺字段时按规则降级，不伪造调用）。 */
export interface AiCardView {
  state: AiCardState;
  badge: string;
  conclusion: string;
  reason: string;
  evidence_quote: string | null;
  confidence: number | null;
  latency_ms: number | null;
  model: string | null;
  /** 角标 tooltip：保留「快通道直通 / AI 复核中」等说明，不占主文案。 */
  title: string;
}

const AI_BADGE: Record<AiCardState, string> = {
  primary: "AI 主判",
  reviewing: "AI 复核中…",
  reviewed: "AI 已复核",
  fallback: "规则兜底",
};

/** 语义模型输出 -> 中文结论（未知值原样展示，不写死案例）。 */
const SEMANTIC_ZH: Record<string, string> = {
  real_risk: "真实风险",
  not_risk: "非真实风险",
  uncertain: "不确定",
  fast_channel: "硬信号直通",
};

export function semanticLabelZh(value: unknown): string {
  const text = readText(value);
  if (!text) return "";
  return SEMANTIC_ZH[text.toLowerCase()] ?? text;
}

/** 置信度归一：0~1 -> 百分数；0~100 原样；非法/缺失 null。 */
export function readConfidencePercent(value: unknown): number | null {
  const num = readNumber(value);
  if (num === null) return null;
  const percent = num <= 1 ? num * 100 : num;
  return Math.max(0, Math.min(100, Math.round(percent)));
}

/**
 * 解析 explain.ai_review（R3：快通道 L1 异步复核）。
 * 兼容「后端尚未上线 / 旧线索无该字段」：不是对象或缺 status 时返回 null。
 */
export function parseAiReview(
  explain: ExplainV1 | null | undefined,
): AiReviewData | null {
  if (!explain) return null;
  const raw = (explain as { ai_review?: unknown }).ai_review;
  if (!isRecord(raw)) return null;
  const statusText = readText(raw.status).toLowerCase();
  if (statusText !== "pending" && statusText !== "ready" && statusText !== "failed") {
    return null;
  }
  return {
    status: statusText,
    role: readText(raw.role).toLowerCase() || "review",
    semantic: readText(raw.semantic) || null,
    risk_dir: readText(raw.risk_dir) || null,
    confidence: readConfidencePercent(raw.confidence),
    reason: readText(raw.reason),
    evidence_quote: readText(raw.evidence_quote),
    latency_ms: readNumber(raw.latency_ms),
    model: readText(raw.model) || null,
    error: readText(raw.error) || null,
  };
}

/**
 * AI 不可用（判级收口 §1.4）：`reason_model_hidden=true`（模型理由被后端隐藏）
 * 或 `semantic.available=false`（明确下发不可用）。
 * 用途：卡片/抽屉标「AI 不可用」，批注 failed 时不展示伪造内容。
 * 注意与 `capabilities.llm=false`（人工关闭 LLM）区分：后者走「规则判级（无 LLM）」降级。
 */
export function aiUnavailableOf(explain: ExplainV1 | null | undefined): boolean {
  if (!explain) return false;
  const ext = explain as ScreenExplainV1;
  // 后端 2026-12-16 口径：reason_model_hidden=true 与 ai_unavailable=true 同时下发。
  if (ext.reason_model_hidden === true || ext.ai_unavailable === true) return true;
  const semantic = explain.semantic;
  if (semantic && semantic.available === false) return true;
  // 批注侧兜底：模型调用失败/超时（failed_annotation(ai_unavailable=True)）。
  return ext.dialog_annotation?.ai_unavailable === true;
}

/** 规则 vs 主判冲突（§1.4）：只做展示提示，前端不据此改等级/方向。 */
export function multiSourceConflictOf(explain: ExplainV1 | null | undefined): boolean {
  return (explain as ScreenExplainV1 | null | undefined)?.multi_source_conflict === true;
}

function aiConfidenceText(value: number | null): string {
  return value === null ? "置信 —" : "置信 " + value + "%";
}

function aiLatencyText(value: number | null): string {
  return value === null ? "" : Math.round(value) + "ms";
}

/**
 * 线索/消息 -> 卡片 AI 角标 + 默认展示数据（R4 四态）。
 *
 * 判定顺序（后端 R1–R3 契约）：
 * 1. ai_review.role=primary -> AI 主判（兼容未来主判也写 ai_review）；
 * 2. ai_review.status=pending -> AI 复核中…（快通道 L1 异步复核）；
 * 3. ai_review.status=ready   -> AI 已复核；
 * 4. ai_review.status=failed / role=fallback -> 规则兜底（AI 超时/不可用）；
 * 5. semantic 存在且 fast_path.ai_called≠false -> AI 主判（7B 同步主判）；
 * 6. 其余（快通道直通且无复核结果 / 旧线索）-> 规则兜底（不伪造调用）。
 */
export function aiCardView(
  clue: Pick<ClueItem, "risk_label" | "risk_dir"> | null | undefined,
  explain: ExplainV1 | null | undefined,
  level: Level | null,
): AiCardView {
  const review = parseAiReview(explain);
  const semantic = explain?.semantic ?? null;
  const fastAiCalled = explain?.fast_path?.ai_called;
  const grade = explain?.grade ?? (level ? "L" + level : "");
  const ruleRisk =
    readText(clue?.risk_label) ||
    (readText(clue?.risk_dir)
      ? riskMetaOf({ risk_dir: clue?.risk_dir ?? null, risk_label: clue?.risk_label ?? null }).label
      : "") ||
    "规则判定";
  const ruleQuote = readText(explain?.fast_path?.matched_phrase) || null;

  if (review && (review.role === "primary" || review.role === "main")) {
    const conclusion = semanticLabelZh(review.semantic) || ruleRisk;
    const confidence = review.confidence;
    return {
      state: "primary",
      badge: AI_BADGE.primary,
      conclusion,
      reason: review.reason || "AI 主判（7B）",
      evidence_quote: review.evidence_quote || ruleQuote,
      confidence,
      latency_ms: review.latency_ms,
      model: review.model,
      title:
        "AI 主判 · " +
        conclusion +
        " · " +
        aiConfidenceText(confidence) +
        (review.latency_ms !== null ? " · " + aiLatencyText(review.latency_ms) : ""),
    };
  }

  if (review && review.status === "pending") {
    return {
      state: "reviewing",
      badge: AI_BADGE.reviewing,
      conclusion: "复核中",
      reason: "快通道直通，7B 异步复核中（不阻塞告警）",
      evidence_quote: ruleQuote,
      confidence: null,
      latency_ms: null,
      model: review.model,
      title: "快通道直通 L1；7B 异步 AI 复核中…（不阻塞告警，完成后角标变为「AI 已复核」）",
    };
  }

  if (review && review.status === "ready") {
    const conclusion =
      semanticLabelZh(review.semantic) ||
      riskMetaOf({ risk_dir: review.risk_dir, risk_label: null }).label ||
      ruleRisk;
    const confidence = review.confidence;
    const quote = review.evidence_quote || ruleQuote;
    return {
      state: "reviewed",
      badge: AI_BADGE.reviewed,
      conclusion,
      reason: review.reason || "AI 复核完成",
      evidence_quote: quote,
      confidence,
      latency_ms: review.latency_ms,
      model: review.model,
      title:
        "AI 已复核（7B）· " +
        conclusion +
        (quote ? " · 引用「" + quote + "」" : "") +
        " · " +
        aiConfidenceText(confidence) +
        (review.latency_ms !== null ? " · " + aiLatencyText(review.latency_ms) : ""),
    };
  }

  if (review && (review.status === "failed" || review.role === "fallback")) {
    const error = review.error || review.reason || "AI 超时/不可用";
    const errorText = /^AI/i.test(error) ? error : "AI 不可用：" + error;
    return {
      state: "fallback",
      badge: AI_BADGE.fallback,
      conclusion: ruleRisk,
      reason: errorText + "，按规则判定",
      evidence_quote: ruleQuote,
      confidence: null,
      latency_ms: review.latency_ms,
      model: review.model,
      title: "规则兜底：" + error + "；未调 AI 主判，等级按规则判定",
      // 说明仅放 tooltip（保留“未调 AI”解释），不占卡片主文案
    };
  }

  if (semantic?.label && fastAiCalled !== false) {
    const conclusion = semanticLabelZh(semantic.label) || ruleRisk;
    const confidence = readConfidencePercent(semantic.confidence);
    const quote = readText(semantic.evidence_quotes?.[0]) || ruleQuote;
    const latency = readNumber(semantic.latency_ms);
    return {
      state: "primary",
      badge: AI_BADGE.primary,
      conclusion,
      reason: readText(semantic.reason) || "AI 主判（7B）",
      evidence_quote: quote,
      confidence,
      latency_ms: latency,
      model: readText(semantic.model) || null,
      title:
        "AI 主判（7B）· " +
        conclusion +
        " · " +
        aiConfidenceText(confidence) +
        (latency !== null ? " · " + aiLatencyText(latency) : ""),
    };
  }

  const legacyReason =
    fastAiCalled === false
      ? "快通道直通，AI 复核未就绪/未启用；按规则判定"
      : "无 AI 解释（旧线索）；按规则判定";
  return {
    state: "fallback",
    badge: AI_BADGE.fallback,
    conclusion: grade ? "规则 " + grade : ruleRisk,
    reason: legacyReason,
    evidence_quote: ruleQuote,
    confidence: null,
    latency_ms: null,
    model: null,
    title: "规则兜底：" + legacyReason,
  };
}
