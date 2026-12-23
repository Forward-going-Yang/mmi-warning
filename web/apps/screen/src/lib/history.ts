import type { Level, RiskDir } from "@wscf/shared";
import { normalizeRiskDirList, normalizeRiskLabelList } from "./clues.ts";

/**
 * 历史记录（值班复盘）数据层 —— 对应 plan/大屏去规则化与历史记录-需求-2026-12-15.md §2/§3。
 *
 * 后端契约（实现 AI 并行落地）：
 *   GET /api/history/clues    筛选 + 分页 + summary
 *   GET /api/history/messages 筛选 + 分页（排除 source='clue'）
 *   GET /api/history/rules    规则清单/命中统计/最近样例/按天趋势
 *   GET /api/history/export?type=clues|messages|rules  同筛选，返回 CSV(UTF-8 BOM)
 * 参数：from_ms / to_ms / area_id / cell_id / inmate_name / levels / risk_dir / status / page / page_size。
 *
 * 这里做防御性归一：接口字段缺失/类型漂移时降级为空，不让历史页崩溃；旧 v1 线索标注「旧 v1」。
 */

export type HistoryTab = "clues" | "messages" | "rules";

export interface HistoryFilters {
  /** 起止时间（含当天；前端用日期输入框转毫秒）。 */
  fromMs: number;
  toMs: number;
  areaId: string | null;
  cellId: string | null;
  inmateName: string;
  /** 等级多选：空 = 全部。 */
  levels: Level[];
  riskDir: RiskDir | null;
  status: "all" | "pending" | "reviewed" | "closed";
}

export const HISTORY_PAGE_SIZE = 50;

function startOfDay(ms: number): number {
  const date = new Date(ms);
  date.setHours(0, 0, 0, 0);
  return date.getTime();
}

function endOfDay(ms: number): number {
  const date = new Date(ms);
  date.setHours(23, 59, 59, 999);
  return date.getTime();
}

/** 默认最近 7 天（含今天）。 */
export function defaultHistoryFilters(now: number = Date.now()): HistoryFilters {
  return {
    fromMs: startOfDay(now - 6 * 24 * 60 * 60 * 1000),
    toMs: endOfDay(now),
    areaId: null,
    cellId: null,
    inmateName: "",
    levels: [],
    riskDir: null,
    status: "all",
  };
}

/** 毫秒 -> <input type="date"> 的 yyyy-mm-dd（本地时区）。 */
export function dateInputValue(ms: number): string {
  const date = new Date(ms);
  const pad = (value: number) => String(value).padStart(2, "0");
  return date.getFullYear() + "-" + pad(date.getMonth() + 1) + "-" + pad(date.getDate());
}

/** yyyy-mm-dd -> 当日 00:00 / 23:59:59.999；非法输入返回 null。 */
export function parseDateInput(value: string, end: boolean): number | null {
  const matched = /^(\d{4})-(\d{2})-(\d{2})$/.exec(value.trim());
  if (!matched) return null;
  const date = new Date(Number(matched[1]), Number(matched[2]) - 1, Number(matched[3]));
  if (!Number.isFinite(date.getTime())) return null;
  return end ? endOfDay(date.getTime()) : startOfDay(date.getTime());
}

export interface HistoryQueryOptions {
  page?: number;
  pageSize?: number;
  type?: HistoryTab;
}

/** 组装筛选请求参数（clues/messages 带分页；rules/export 不带 page，export 带 type）。 */
export function buildHistoryParams(
  tab: HistoryTab | "export",
  filters: HistoryFilters,
  options: HistoryQueryOptions = {},
): URLSearchParams {
  const params = new URLSearchParams();
  params.set("from_ms", String(Math.trunc(filters.fromMs)));
  params.set("to_ms", String(Math.trunc(filters.toMs)));
  if (filters.areaId) params.set("area_id", filters.areaId);
  if (filters.cellId) params.set("cell_id", filters.cellId);
  const name = filters.inmateName.trim();
  if (name) params.set("inmate_name", name);
  if (filters.levels.length > 0) {
    params.set("levels", [...filters.levels].sort((a, b) => a - b).join(","));
  }
  if (filters.riskDir) params.set("risk_dir", filters.riskDir);
  if (filters.status !== "all") params.set("status", filters.status);
  if (tab === "export") {
    params.set("type", String(options.type ?? "clues"));
  } else if (tab === "clues" || tab === "messages") {
    params.set("page", String(options.page ?? 1));
    params.set("page_size", String(options.pageSize ?? HISTORY_PAGE_SIZE));
  }
  return params;
}

export function buildHistoryPath(
  tab: HistoryTab | "export",
  filters: HistoryFilters,
  options: HistoryQueryOptions = {},
): string {
  const base = "/api/history/" + tab;
  const params = buildHistoryParams(tab, filters, options);
  return base + (params.size > 0 ? "?" + params.toString() : "");
}

/* ------------------------------ 防御性读取 ------------------------------ */

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function readText(value: unknown): string {
  if (typeof value === "string") return value.trim();
  if (typeof value === "number" && Number.isFinite(value)) return String(value);
  return "";
}

function readNumber(value: unknown): number | null {
  if (typeof value === "number" && Number.isFinite(value)) return value;
  if (typeof value === "string" && /^-?\d+(?:\.\d+)?$/.test(value.trim())) {
    return Number(value.trim());
  }
  return null;
}

function readTs(value: unknown): number | null {
  const numeric = readNumber(value);
  return numeric !== null && numeric > 0 ? numeric : null;
}

function readArray(value: unknown): unknown[] {
  return Array.isArray(value) ? value : [];
}

function readLevel(value: unknown): Level | null {
  const numeric = readNumber(value);
  return numeric === 1 || numeric === 2 || numeric === 3 ? (numeric as Level) : null;
}

/** 日期/时间显示：yyyy-mm-dd HH:MM。 */
export function formatHistoryTime(ts: number | null): string {
  if (ts === null) return "—";
  const date = new Date(ts);
  const pad = (value: number) => String(value).padStart(2, "0");
  return (
    date.getFullYear() +
    "-" +
    pad(date.getMonth() + 1) +
    "-" +
    pad(date.getDate()) +
    " " +
    pad(date.getHours()) +
    ":" +
    pad(date.getMinutes())
  );
}

/* ------------------------------ 汇总 ------------------------------ */

export interface HistorySummary {
  total: number;
  l1: number;
  l2: number;
  l3: number;
  ruleHits: number;
}

export function emptyHistorySummary(): HistorySummary {
  return { total: 0, l1: 0, l2: 0, l3: 0, ruleHits: 0 };
}

function parseSummary(value: unknown): HistorySummary {
  const record = isRecord(value) ? value : {};
  return {
    total: readNumber(record.total ?? record.total_clues ?? record.all) ?? 0,
    l1: readNumber(record.l1 ?? record.level1 ?? record.L1) ?? 0,
    l2: readNumber(record.l2 ?? record.level2 ?? record.L2) ?? 0,
    l3: readNumber(record.l3 ?? record.level3 ?? record.L3) ?? 0,
    ruleHits:
      readNumber(record.rule_hits ?? record.ruleHits ?? record.hits ?? record.total_hits) ?? 0,
  };
}

function readList(raw: unknown, keys: readonly string[]): unknown[] {
  if (Array.isArray(raw)) return raw;
  if (!isRecord(raw)) return [];
  for (const key of keys) {
    const value = raw[key];
    if (Array.isArray(value)) return value;
  }
  return [];
}

function readPaging(raw: unknown): { page: number; total: number | null } {
  const record = isRecord(raw) ? raw : {};
  const total = readNumber(record.total ?? record.count);
  const page = readNumber(record.page) ?? 1;
  return { page: page >= 1 ? Math.floor(page) : 1, total };
}

/* ------------------------------ 线索 tab ------------------------------ */

export interface HistoryClueRow {
  clueId: string;
  ts: number | null;
  areaName: string;
  cellName: string;
  inmateName: string;
  level: Level | null;
  riskDir: string;
  riskLabel: string;
  /** 多风险（判级收口 §1.1）：主方向第一位、去重、≤3；旧数据回落 [riskDir]（riskDir 也缺失时为空）。 */
  riskDirs: string[];
  /** 多风险中文标签（与 riskDirs 下标对齐；旧数据回落 [riskLabel] 或空）。 */
  riskLabels: string[];
  summary: string;
  version: string;
  status: string;
  evidence: string[];
  reason: string;
  measure: string;
  /** 修复 B：标准理由（主）/ 模型理由（次）。 */
  reasonStandard: string;
  reasonModel: string;
  /** 修复 D/E：AI 判级（AI 主判/复核 + 7B/4B + 置信/耗时）；旧线索为 null。 */
  ai: HistoryAiDetail | null;
  /** 修复 D/E：对话批注（逐句+总结）；旧线索/单句窗口为 null。 */
  annotation: HistoryAnnotationDetail | null;
  /** AI 不可用（判级收口 §1.4）：reason_model_hidden / ai_unavailable / semantic.available=false。 */
  aiUnavailable: boolean;
  /** 8502 历史回听（合同 §2.5）：线索有音频（clue audio_ref 或首个 event clip_ref）才显示“回听音频”。 */
  audioAvailable: boolean;
}

/** 线索展开的 AI 判级块（扁平化，便于模板直接渲染）。 */
export interface HistoryAiDetail {
  semanticLabel: string;
  semanticReason: string;
  semanticConfidence: number | null;
  semanticLatencyMs: number | null;
  semanticModel: string;
  committeeLabel: string;
  committeeReason: string;
  committeeConfidence: number | null;
  committeeLatencyMs: number | null;
  committeeModel: string;
  committeeDisagreement: boolean;
  reviewStatus: string;
  reviewSemantic: string;
  reviewConfidence: number | null;
  reviewLatencyMs: number | null;
  reviewModel: string;
  reviewReason: string;
  reviewError: string;
  confidence: number | null;
  confidenceStrength: string;
}

/** 线索展开的对话批注块（后端 dialog_annotation 防御性归一）。 */
export interface HistoryAnnotationDetail {
  status: "pending" | "ready" | "failed";
  /** §1.3：批注角色（explain_only = 只解释、不参与判级；旧批注缺字段为空串）。 */
  role: string;
  valid: boolean;
  error: string;
  windowStart: number | null;
  windowEnd: number | null;
  lines: Array<{
    idx: number;
    text: string;
    risk: string;
    evidence: string;
    annotation: string;
  }>;
  riskTypes: string[];
  levelHint: string;
  summaryReason: string;
  plan: string;
  measures: string[];
  modelName: string;
  latencyMs: number | null;
}

const REVIEW_STATUSES = new Set(["pending", "ready", "failed"]);

function normalizeAiDetail(source: Record<string, unknown>): HistoryAiDetail | null {
  const explain = isRecord(source.explain) ? source.explain : source;
  const semantic = isRecord(explain.semantic) ? explain.semantic : null;
  const committee = isRecord(explain.committee) ? explain.committee : null;
  const review = isRecord(explain.ai_review) ? explain.ai_review : null;
  const confidence = readNumber(explain.confidence);
  const confidenceStrength = readText(explain.confidence_strength).toLowerCase();
  if (!semantic && !committee && !review && confidence === null) return null;
  const text = (record: Record<string, unknown> | null, ...keys: string[]): string => {
    for (const key of keys) {
      const value = readText(record?.[key]);
      if (value) return value;
    }
    return "";
  };
  return {
    semanticLabel: text(semantic, "label", "semantic"),
    semanticReason: text(semantic, "reason"),
    semanticConfidence: readNumber(semantic?.confidence),
    semanticLatencyMs: readNumber(semantic?.latency_ms),
    semanticModel: text(semantic, "model"),
    committeeLabel: text(committee, "label"),
    committeeReason: text(committee, "reason"),
    committeeConfidence: readNumber(committee?.confidence),
    committeeLatencyMs: readNumber(committee?.latency_ms),
    committeeModel: text(committee, "model_4b"),
    committeeDisagreement: committee?.disagreement === true,
    reviewStatus: text(review, "status").toLowerCase(),
    reviewSemantic: text(review, "semantic"),
    reviewConfidence: readNumber(review?.confidence),
    reviewLatencyMs: readNumber(review?.latency_ms),
    reviewModel: text(review, "model"),
    reviewReason: text(review, "reason"),
    reviewError: text(review, "error"),
    confidence,
    confidenceStrength,
  };
}

function normalizeAnnotationDetail(
  source: Record<string, unknown>,
): HistoryAnnotationDetail | null {
  const explain = isRecord(source.explain) ? source.explain : source;
  const raw = isRecord(explain.dialog_annotation) ? explain.dialog_annotation : null;
  if (!raw) return null;
  const statusText = readText(raw.status).toLowerCase();
  const status =
    statusText === "pending" || statusText === "ready" ? statusText : "failed";
  const windowRecord = isRecord(raw.window) ? raw.window : null;
  const summary = isRecord(raw.summary) ? raw.summary : null;
  const model = isRecord(raw.model) ? raw.model : null;
  return {
    status: REVIEW_STATUSES.has(status) ? (status as HistoryAnnotationDetail["status"]) : "failed",
    role: readText(raw.role).toLowerCase(),
    valid: raw.valid === true,
    error: readText(raw.error),
    windowStart: readTs(windowRecord?.start_ts),
    windowEnd: readTs(windowRecord?.end_ts),
    lines: readArray(raw.lines)
      .map((line) => {
        if (!isRecord(line)) return null;
        return {
          idx: readNumber(line.idx) ?? 0,
          text: readText(line.text),
          risk: readText(line.risk).toLowerCase(),
          evidence: readText(line.evidence),
          annotation: readText(line.annotation),
        };
      })
      .filter((line): line is HistoryAnnotationDetail["lines"][number] => line !== null),
    riskTypes: readArray(summary?.risk_types).map((item) => readText(item)).filter(Boolean),
    levelHint: readText(summary?.level_hint),
    summaryReason: readText(summary?.reason),
    plan: readText(summary?.plan),
    measures: readArray(summary?.measures).map((item) => readText(item)).filter(Boolean),
    modelName: readText(model?.name),
    latencyMs: readNumber(model?.latency_ms),
  };
}

function readExplainDetail(record: Record<string, unknown>): {
  evidence: string[];
  reason: string;
  measure: string;
} {
  const explain = isRecord(record.explain) ? record.explain : {};
  const semantic = isRecord(explain.semantic) ? explain.semantic : {};
  const measures = isRecord(explain.measures) ? explain.measures : {};
  const quotes = readArray(semantic.evidence_quotes)
    .map((item) => readText(item))
    .filter(Boolean);
  const evidenceFromExplain = quotes;
  const rawText = readText(explain.raw_text);
  const matched = isRecord(explain.fast_path) ? readText(explain.fast_path.matched_phrase) : "";
  const flatQuote = readText(record.evidence_quote ?? record.evidence);
  // 后端历史接口 clue_history_item 的 evidence 为 [{factor,label,weight,detail}]（core.evidence 摘要）。
  const evidenceSummaries = readArray(record.explain === undefined ? record.evidence : undefined)
    .map((item) => {
      if (typeof item === "string") return item.trim();
      if (!isRecord(item)) return "";
      return readText(item.detail ?? item.proposition ?? item.label ?? item.summary);
    })
    .filter(Boolean);
  const evidence: string[] = [];
  const addEvidence = (value: string) => {
    const text = value.trim();
    if (text && !evidence.includes(text)) evidence.push(text);
  };
  for (const quote of evidenceFromExplain) addEvidence(quote);
  addEvidence(flatQuote);
  for (const quote of evidenceSummaries) addEvidence(quote);
  if (evidence.length === 0 && matched) addEvidence(matched);
  if (evidence.length === 0 && rawText) addEvidence(rawText);
  return {
    evidence,
    reason: readText(semantic.reason) || readText(record.reason),
    measure:
      readText(measures.text) ||
      readText(record.measure ?? record.suggested_action ?? record.measures_text),
  };
}

/* ------------------------------ 版本归一 ------------------------------ */

/** AI-6：规则-only 判级（LLM 离线）在历史页的统一版本文案。 */
export const HISTORY_RULES_ONLY_LABEL = "规则判级（无 LLM）";

function normalizeVersion(record: Record<string, unknown>): string {
  const raw = readText(
    record.standard_version ?? record.source_version ?? record.version ?? record.rule_version,
  ).toLowerCase();
  // AI-6：规则-only 判级（LLM 离线）优先识别；旧数据无该字段时照旧走 v1/v2 降级。
  if (raw.includes("rules-only") || raw.includes("rules_only") || raw.includes("rulesonly")) {
    return HISTORY_RULES_ONLY_LABEL;
  }
  if (raw === "v2") return "v2";
  if (raw.includes("rerun") || raw.includes("replay") || raw.includes("重跑")) return "历史重跑";
  if (!raw) return "旧 v1";
  return raw;
}

/**
 * 多风险（判级收口 §1.1）：item 顶层 risk_dirs/risk_labels 优先（后端合同），
 * 回落 explain.risk_dirs/risk_labels；旧数据无列表时回落 [risk_dir] / [risk_label]。
 * 归一失败/脏值一律降级为空，不让历史页崩溃。
 */
function readRiskDirs(
  record: Record<string, unknown>,
  riskDir: string,
): { dirs: string[]; labels: string[] } {
  const explain = isRecord(record.explain) ? record.explain : record;
  const topDirs = normalizeRiskDirList(record.risk_dirs ?? record.riskDirs);
  const explainDirs = normalizeRiskDirList(explain.risk_dirs ?? explain.riskDirs);
  const topLabels = normalizeRiskLabelList(record.risk_labels ?? record.riskLabels);
  const explainLabels = normalizeRiskLabelList(explain.risk_labels ?? explain.riskLabels);
  // 顶层字段优先；顶层空数组时回落 explain（后端兼容新旧两种下发形状）。
  const dirs = topDirs.length > 0 ? topDirs : explainDirs;
  const labels = topDirs.length > 0
    ? topLabels
    : explainLabels.length > 0
      ? explainLabels
      : topLabels;
  if (dirs.length > 0) return { dirs, labels };
  const dir = riskDir.trim().toLowerCase();
  if (!dir) return { dirs: [], labels: [] };
  const label = readText(record.risk_label ?? record.riskLabel ?? record.category_zh);
  return { dirs: [dir], labels: label ? [label] : [] };
}

/**
 * AI 不可用（判级收口 §1.4）：
 * - 后端显式标记 explain.reason_model_hidden=true / explain.ai_unavailable=true（2026-12-16 新增）；
 * - 兼容 semantic.available=false（早期字段）；
 * - 批注侧 dialog_annotation.ai_unavailable=true 同样视为 AI 不可用。
 * 用途：历史页标「AI 不可用」，批注 failed 时不显示伪造内容。
 */
function readAiUnavailable(record: Record<string, unknown>): boolean {
  const explain = isRecord(record.explain) ? record.explain : record;
  if (explain.reason_model_hidden === true || explain.ai_unavailable === true) return true;
  const semantic = isRecord(explain.semantic) ? explain.semantic : null;
  if (semantic !== null && semantic.available === false) return true;
  const annotation = isRecord(explain.dialog_annotation) ? explain.dialog_annotation : null;
  return annotation !== null && annotation.ai_unavailable === true;
}

function normalizeClueRow(raw: unknown): HistoryClueRow | null {
  if (!isRecord(raw)) return null;
  const clueId = readText(raw.clue_id ?? raw.clueId ?? raw.id);
  if (!clueId) return null;
  const detail = readExplainDetail(raw);
  const explain = isRecord(raw.explain) ? raw.explain : raw;
  const riskDir = readText(raw.risk_dir ?? raw.riskDir);
  const riskLabel = readText(raw.risk_label ?? raw.riskLabel ?? raw.category_zh);
  const risk = readRiskDirs(raw, riskDir);
  return {
    clueId,
    ts: readTs(raw.ts ?? raw.created_at),
    areaName: readText(raw.area_name ?? raw.areaName),
    cellName: readText(raw.cell_name ?? raw.cellName ?? raw.room),
    inmateName: readText(raw.inmate_name ?? raw.inmateName ?? raw.name),
    level: readLevel(raw.level ?? raw.grade),
    riskDir,
    riskLabel,
    riskDirs: risk.dirs,
    riskLabels: risk.labels,
    summary: readText(raw.summary ?? raw.chair_summary ?? raw.reason),
    version: normalizeVersion(raw),
    status: readText(raw.grade_status ?? raw.status) || "pending",
    evidence: detail.evidence,
    reason: detail.reason,
    measure: detail.measure,
    reasonStandard: readText(explain.reason_standard) || readText(raw.reason_standard),
    reasonModel: readText(explain.reason_model) || readText(raw.reason_model),
    ai: normalizeAiDetail(raw),
    annotation: normalizeAnnotationDetail(raw),
    aiUnavailable: readAiUnavailable(raw),
    audioAvailable:
      raw.audio_available === true ||
      raw.audioAvailable === true ||
      readText(raw.audio_ref ?? raw.audioRef) !== "",
  };
}

export interface HistoryCluesData {
  items: HistoryClueRow[];
  total: number;
  page: number;
  summary: HistorySummary;
}

export function parseHistoryClues(raw: unknown): HistoryCluesData {
  const record = isRecord(raw) ? raw : {};
  const items = readList(raw, ["items", "clues", "data"])
    .map(normalizeClueRow)
    .filter((item): item is HistoryClueRow => item !== null);
  const paging = readPaging(raw);
  return {
    items,
    total: paging.total ?? items.length,
    page: paging.page,
    summary: record.summary !== undefined ? parseSummary(record.summary) : emptyHistorySummary(),
  };
}

/* ------------------------------ 消息 tab ------------------------------ */

export interface HistoryMessageRow {
  messageId: string;
  ts: number | null;
  cellName: string;
  inmateName: string;
  text: string;
  emotion: string;
  emotionScore: number | null;
  acoustic: string[];
  clueId: string;
}

function normalizeMessageRow(raw: unknown): HistoryMessageRow | null {
  if (!isRecord(raw)) return null;
  const messageId = readText(raw.message_id ?? raw.messageId ?? raw.id);
  if (!messageId) return null;
  return {
    messageId,
    ts: readTs(raw.ts),
    cellName: readText(raw.cell_name ?? raw.cellName ?? raw.room),
    inmateName: readText(raw.inmate_name ?? raw.inmateName),
    text: readText(raw.text),
    emotion: readText(raw.emotion),
    emotionScore: readNumber(raw.emotion_score ?? raw.emotionScore),
    acoustic: readArray(raw.acoustic_tags ?? raw.acousticTags)
      .map((item) => {
        if (typeof item === "string") return item;
        if (isRecord(item)) return readText(item.label ?? item.type ?? item.event);
        return "";
      })
      .filter(Boolean),
    clueId: readText(raw.clue_id ?? raw.clueId),
  };
}

export interface HistoryMessagesData {
  items: HistoryMessageRow[];
  total: number;
  page: number;
  summary: HistorySummary;
}

export function parseHistoryMessages(raw: unknown): HistoryMessagesData {
  const record = isRecord(raw) ? raw : {};
  const items = readList(raw, ["items", "messages", "data"])
    .map(normalizeMessageRow)
    .filter((item): item is HistoryMessageRow => item !== null);
  const paging = readPaging(raw);
  return {
    items,
    total: paging.total ?? items.length,
    page: paging.page,
    summary: record.summary !== undefined ? parseSummary(record.summary) : emptyHistorySummary(),
  };
}

/** 情绪三态文案（与消息流同口径：偏高·亢奋 / 偏低·低落 / 正常）。 */
export function emotionTriadLabel(emotion: string, score: number | null): string {
  const value = emotion.trim();
  if (value === "亢奋") return score === null ? "偏高·亢奋" : "偏高·亢奋 " + score.toFixed(1);
  if (value === "低落") return score === null ? "偏低·低落" : "偏低·低落 " + score.toFixed(1);
  return "正常";
}

/* ------------------------------ 规则命中 tab ------------------------------ */

export interface HistoryRuleRow {
  key: string;
  label: string;
  count: number;
  ratio: number;
  lastTs: number | null;
}

export interface HistorySampleRow {
  clueId: string;
  /** 命中规则 key/文案（规则样例归属）。 */
  rule: string;
  ts: number | null;
  inmateName: string;
  cellName: string;
  level: Level | null;
  text: string;
  evidence: string;
  reason: string;
  measure: string;
}

export interface HistoryTrendPoint {
  label: string;
  count: number;
}

export interface HistoryRulesData {
  rules: HistoryRuleRow[];
  samples: HistorySampleRow[];
  trend: HistoryTrendPoint[];
  totalHits: number;
  summary: HistorySummary;
}

function normalizeRuleRow(raw: unknown): HistoryRuleRow | null {
  if (!isRecord(raw)) return null;
  const key = readText(raw.key ?? raw.rule_id ?? raw.ruleId ?? raw.id ?? raw.label);
  if (!key) return null;
  let ratio = readNumber(raw.ratio ?? raw.share ?? raw.percent) ?? 0;
  // 后端可能给 0~1 或 0~100，统一归一为 0~1。
  if (ratio > 1) ratio = ratio / 100;
  return {
    key,
    label: readText(raw.label ?? raw.name ?? raw.title) || key,
    count: readNumber(raw.count ?? raw.hits ?? raw.hit_count) ?? 0,
    ratio: Math.max(0, Math.min(1, ratio)),
    lastTs: readTs(raw.last_ts ?? raw.last_hit_ts ?? raw.latest_ts),
  };
}

function normalizeSampleRow(raw: unknown): HistorySampleRow | null {
  if (!isRecord(raw)) return null;
  const clueId = readText(raw.clue_id ?? raw.clueId ?? raw.id);
  if (!clueId) return null;
  return {
    clueId,
    rule: readText(raw.rule ?? raw.rule_key ?? raw.ruleKey ?? raw.rule_label),
    ts: readTs(raw.ts),
    inmateName: readText(raw.inmate_name ?? raw.inmateName),
    cellName: readText(raw.cell_name ?? raw.cellName ?? raw.room),
    level: readLevel(raw.level ?? raw.grade),
    text: readText(raw.text ?? raw.summary ?? raw.raw_text),
    evidence: readText(raw.evidence_quote ?? raw.evidence),
    reason: readText(raw.reason),
    measure: readText(raw.measure ?? raw.measures_text),
  };
}

function normalizeTrend(raw: unknown): HistoryTrendPoint[] {
  return readArray(raw)
    .map((item) => {
      if (!isRecord(item)) return null;
      const label = readText(item.date ?? item.day ?? item.label);
      const count = readNumber(item.count ?? item.hits ?? item.value);
      if (!label || count === null) return null;
      return { label: label.length > 5 ? label.slice(5) : label, count };
    })
    .filter((item): item is HistoryTrendPoint => item !== null);
}

export function parseHistoryRules(raw: unknown): HistoryRulesData {
  const record = isRecord(raw) ? raw : {};
  const ruleRawList = readList(raw, ["rules", "items", "data"]);
  const rules = ruleRawList
    .map(normalizeRuleRow)
    .filter((item): item is HistoryRuleRow => item !== null);
  // 兼容「每条例题内嵌 samples」与「顶层 samples 列表」两种后端形状。
  const nestedSamples: unknown[] = [];
  for (const ruleRaw of ruleRawList) {
    if (!isRecord(ruleRaw)) continue;
    const ruleKey = readText(ruleRaw.key ?? ruleRaw.rule_id ?? ruleRaw.label);
  for (const sample of readArray(ruleRaw.recent ?? ruleRaw.samples ?? ruleRaw.recent_samples)) {
      nestedSamples.push(isRecord(sample) ? { ...sample, rule: readText(sample.rule) || ruleKey } : sample);
    }
  }
  const samples = [...readList(record.samples ?? record.recent_samples, ["samples", "items"]), ...nestedSamples]
    .map(normalizeSampleRow)
    .filter((item): item is HistorySampleRow => item !== null);
  const trend = normalizeTrend(record.trend ?? record.daily ?? record.days);
  const totalHits =
    readNumber(record.total_hits ?? record.totalHits ?? record.hits) ??
    rules.reduce((sum, rule) => sum + rule.count, 0);
  return {
    rules,
    samples,
    trend,
    totalHits,
    summary: record.summary !== undefined ? parseSummary(record.summary) : emptyHistorySummary(),
  };
}

/* ------------------------------ CSV 导出 ------------------------------ */

export const HISTORY_EXPORT_LIMIT = 5000;

/**
 * 导出当前 tab + 当前筛选的 CSV（后端返回 UTF-8 BOM）。
 * 返回下载文件名；失败抛出 Error（由页面提示缩小范围/稍后重试）。
 */
export async function exportHistoryCsv(
  tab: HistoryTab,
  filters: HistoryFilters,
): Promise<string> {
  const response = await fetch(buildHistoryPath("export", filters, { type: tab }), {
    method: "GET",
    headers: { Accept: "text/csv, application/json" },
  });
  if (!response.ok) {
    let message = "导出失败 HTTP " + response.status;
    try {
      const payload: unknown = await response.json();
      if (isRecord(payload) && isRecord(payload.error)) {
        message = readText(payload.error.message) || message;
      }
    } catch {
      /* 非 JSON 错误体忽略 */
    }
    throw new Error(message);
  }
  const blob = await response.blob();
  if (blob.size === 0) throw new Error("导出内容为空");
  const suffix = dateInputValue(filters.fromMs) + "_" + dateInputValue(filters.toMs);
  const filename = "history-" + tab + "-" + suffix + ".csv";
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = filename;
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
  return filename;
}

/* ------------------------------ 筛选选项 ------------------------------ */

export const HISTORY_TABS: ReadonlyArray<{ key: HistoryTab; label: string }> = [
  { key: "clues", label: "线索判级" },
  { key: "messages", label: "消息" },
  { key: "rules", label: "规则命中" },
];

export const HISTORY_STATUS_OPTIONS: ReadonlyArray<{ value: HistoryFilters["status"]; label: string }> = [
  { value: "all", label: "全部状态" },
  { value: "pending", label: "待复核" },
  { value: "reviewed", label: "已复核" },
  { value: "closed", label: "已关闭" },
];

export const HISTORY_RISK_LABELS: Record<string, string> = {
  suicide: "自杀",
  self_harm: "自伤",
  assault: "伤人",
  danger: "危险",
  escape: "越狱",
  contraband: "违禁",
  collusion: "串供",
};

export const HISTORY_STATUS_LABELS: Record<string, string> = {
  pending: "待复核",
  reviewed: "已复核",
  closed: "已关闭",
};

export function historyStatusLabel(status: string): string {
  return HISTORY_STATUS_LABELS[status] ?? status ?? "—";
}

export function historyRiskLabel(dir: string, label: string): string {
  return label || HISTORY_RISK_LABELS[dir] || "—";
}
