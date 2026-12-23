import type {
  ExplainScene,
  Level,
  MergedMessage,
  MessageItem,
  RiskDir,
  ScreenState,
  VerdictItem,
} from "@wscf/shared";
import { parseLevel } from "./level.ts";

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

/**
 * 等级筛选选中集合（R2）：空数组 = 全部；L1/L2/L3 可同时选中。
 * 由 filters.levels 承载，不再有 "all" 哨兵值。
 */
export type ClueLevelFilter = readonly Level[];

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
  /**
   * 多风险（判级收口 §1.1）：主方向在第一位、去重、最多 3 个；
   * 旧线索无该字段（或空数组）= 按 risk_dir 单方向展示。
   */
  risk_dirs?: string[];
  /** 多风险中文标签（可选，与 risk_dirs 下标对齐；缺省用内置方向中文名）。 */
  risk_labels?: string[];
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
  /** 合并卡原始消息（P1-1）：explain.context.merged_from 反查 public.message；旧线索为 []。 */
  merged_messages: MergedMessage[];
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

/** demo 演示案例筛选：全部 / 只看演示 / 排除演示。 */
export type ClueDemoFilter = "all" | "demo" | "real";

export interface ClueFilters {
  status: ClueStatusFilter;
  /** 等级多选：空数组 = 全部；可同时选中 L1/L2/L3（R2）。 */
  levels: ClueLevelFilter;
  /** 风险方向（P2-9 单选）：null = 全部；与等级筛选取交集，请求带 risk_dir。 */
  riskDir: RiskDir | null;
  /** 旧版监室文本筛选（兼容保留；新左树/筛选条用 cellId）。 */
  room: string | null;
  /** 左树/筛选：监区（GET /api/screen/state?area_id=）。 */
  areaId: string | null;
  /** 左树/筛选：监室（GET /api/screen/state?cell_id=）。 */
  cellId: string | null;
  /** 左树/筛选：犯人（GET /api/screen/state?inmate_id=）。 */
  inmateId: string | null;
  /** demo=1 案例回放筛选。 */
  demo: ClueDemoFilter;
  /** 仅新线索（判级 v3）：打开时请求服务端 only_new=1，默认关。 */
  onlyNew: boolean;
}

/** 默认筛选：全部等级 / 不限定监区监室犯人 / 包含演示案例 / 仅新线索。 */
export function createDefaultClueFilters(): ClueFilters {
  return {
    status: "all",
    levels: [],
    riskDir: null,
    room: null,
    areaId: null,
    cellId: null,
    inmateId: null,
    demo: "all",
    onlyNew: false,
  };
}

/**
 * 8502 极简改造（合同 §3）：三堂研判等级筛选改为单选。
 * - level=null 表示「全部」（清空等级）；
 * - L1/L2/L3 只保留当前点击的一个等级（不再多选）。
 */
export function selectLevelFilter(filters: ClueFilters, level: Level | null): ClueFilters {
  return { ...filters, levels: level === null ? [] : [level] };
}

/** R4 研判区分段数据（level=null 表示「全部」的一条时间流，不分段）。 */
export interface TriageSectionData {
  level: Level | null;
  clues: ClueItem[];
}

/** 推送时间 = clue.ts；同一毫秒用 clue_id 倒序决胜，避免顺序抖动。 */
export function compareClueByTimeDesc(a: ClueItem, b: ClueItem): number {
  return b.ts - a.ts || b.clue_id.localeCompare(a.clue_id);
}

/**
 * R4 研判区排序：
 * - 未选等级（全部）：一条按时间的线索流，最新在最上（不分段）；
 * - 选中等级（可多选）：按选中等级分段，段内时间倒序；
 *   段与段之间按各自最新一条线索的时间倒序（空段排最后）。
 */
export function buildTriageSections(
  clues: readonly ClueItem[],
  levelOf: (clue: ClueItem) => Level | null,
  levels: readonly Level[],
): TriageSectionData[] {
  if (levels.length === 0) {
    const flow = [...clues].sort(compareClueByTimeDesc);
    return flow.length > 0 ? [{ level: null, clues: flow }] : [];
  }
  const buckets: Record<Level, ClueItem[]> = { 1: [], 2: [], 3: [] };
  for (const clue of clues) {
    const level = levelOf(clue);
    if (level) buckets[level].push(clue);
  }
  for (const level of [1, 2, 3] as Level[]) {
    buckets[level].sort(compareClueByTimeDesc);
  }
  const sections: TriageSectionData[] = [...levels]
    .sort((a, b) => a - b)
    .map((level) => ({ level, clues: buckets[level] }));
  sections.sort((a, b) => {
    const latestA = a.clues.length > 0 ? a.clues[0].ts : Number.NEGATIVE_INFINITY;
    const latestB = b.clues.length > 0 ? b.clues[0].ts : Number.NEGATIVE_INFINITY;
    const diff = latestB - latestA;
    // 段间按各自最新线索时间倒序；空段（-Infinity）与同时间再按等级升序兜底。
    if (Number.isFinite(diff) && diff !== 0) return diff;
    return (a.level ?? 0) - (b.level ?? 0);
  });
  return sections;
}

/** 左树点选 / 筛选下拉共用的选中范围（null = 该层级不限制）。 */
export interface ClueScope {
  areaId: string | null;
  cellId: string | null;
  inmateId: string | null;
}

/** 等级筛选是否生效（未选任何等级 = 全部）。 */
export function hasLevelFilter(filters: Pick<ClueFilters, "levels">): boolean {
  return filters.levels.length > 0;
}

/**
 * 点等级 chip 的选中语义（R2）：
 * - 点 L1/L2/L3：未选则加入、已选则取消；
 * - 点「全部」传 null：清空所有等级（= 全部）。
 */
export function toggleLevelFilter(filters: ClueFilters, level: Level | null): ClueFilters {
  if (level === null) return { ...filters, levels: [] };
  const current = filters.levels;
  const next = current.includes(level)
    ? current.filter((item) => item !== level)
    : [...current, level];
  next.sort((a, b) => a - b);
  return { ...filters, levels: next };
}

/** 只改筛选条的某一个维度，其余（含扩展字段）原样保留；上级变化时收敛下级。 */
export function withClueFilters(
  filters: ClueFilters,
  patch: Partial<ClueFilters>,
): ClueFilters {
  const next: ClueFilters = { ...filters, ...patch };
  const areaChanged = patch.areaId !== undefined && patch.areaId !== filters.areaId;
  const cellChanged = patch.cellId !== undefined && patch.cellId !== filters.cellId;
  if (areaChanged) {
    if (patch.cellId === undefined) next.cellId = null;
    if (patch.inmateId === undefined) next.inmateId = null;
  }
  if (cellChanged) {
    if (patch.inmateId === undefined) next.inmateId = null;
  }
  if (patch.areaId === null) {
    next.cellId = null;
    next.inmateId = null;
  } else if (patch.cellId === null && patch.inmateId === undefined) {
    next.inmateId = null;
  }
  return next;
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

/**
 * 大屏消息扩展：v3 增加声学小标签（旧接口没有该字段）。
 * MessageItem 本体在 @wscf/shared（本任务写域之外），大屏按契约在此补字段；
 * 运行时仍用 normalizeAcousticTags 兼容 [{type,score}] 等脏结构。
 */
export interface ScreenMessageItem extends MessageItem {
  /** 消息级音频（8502 合同 §2.1）：true 才渲染喇叭；旧消息/无 clip 为 false。 */
  audio_available?: boolean;
  /** 复核入口（2026-12-21 合同 §1.3）：clue/emotion 非空才在消息行显示「复核」。 */
  review_kind?: "clue" | "emotion" | null;
  /** 复核对象 id：clue_id 或 str(message_id)；旧后端为 null。 */
  review_id?: string | null;
  /** 消息音频时长（毫秒，可选；仅用于提示，不参与判级）。 */
  audio_duration_ms?: number | null;
  /** 声学标签：尖叫 / 撞击 / 玻璃破碎 / 金属声；空数组 = 无标签，不渲染。 */
  acoustic_tags?: string[];
  /** 部分实现可能直接在消息上带监室；没有时用犯人卡映射。 */
  room?: string | null;
  /**
   * 关联等级（R3）：后端按 COALESCE(线索等级, 消息等级) 解析后下发。
   * 只用于等级筛选联动，消息行不展示（不上行）。
   */
  link_level?: Level | null;
  /**
   * 场景门控（P1-9）：场景外消息无线索，场景信息可能随消息下发；
   * 旧后端无该字段，全部可选，由 lib/scene.ts 统一做防御性解析。
   */
  scene?: ExplainScene | null;
  scene_state?: string | null;
  scene_kind?: string | null;
  scene_reason?: string | null;
  scene_confidence?: number | null;
}

/**
 * 消息关联等级（R3）：message.clue_id 命中线索时取线索等级，否则取消息自身等级；
 * 两者都没有 = 无等级（等级筛选时隐藏）。
 */
export function messageLinkLevel(
  message: Pick<ScreenMessageItem, "link_level" | "level">,
): Level | null {
  const linked = message.link_level;
  if (linked === 1 || linked === 2 || linked === 3) return linked;
  const own = message.level;
  return own === 1 || own === 2 || own === 3 ? own : null;
}

/** 消息是否命中等级多选：未选等级 = 全部；无关联等级的消息在筛选时隐藏。 */
export function messageMatchesLevels(
  message: Pick<ScreenMessageItem, "link_level" | "level">,
  levels: readonly Level[],
): boolean {
  if (levels.length === 0) return true;
  const level = messageLinkLevel(message);
  return level !== null && levels.includes(level);
}

/** 按等级多选过滤消息（R3：不命中不入列表；空筛选原样返回，避免无谓复制）。 */
export function filterMessagesByLevels<T extends Pick<ScreenMessageItem, "link_level" | "level">>(
  items: readonly T[],
  levels: readonly Level[],
): readonly T[] {
  if (levels.length === 0) return items;
  return items.filter((item) => messageMatchesLevels(item, levels));
}

/** /api/screen/state 扩展：在原有字段上增加 clues[]。 */
export interface ScreenStateWithClues extends Omit<ScreenState, "messages"> {
  messages: ScreenMessageItem[];
  clues?: unknown;
  /** AI-6：服务能力（AI-3 下发，先用 fixture）；旧后端无该字段 = unknown，不降级/不隐藏。 */
  capabilities?: unknown;
  /** AI-6：判级标准版本（rules-only 时 LLM 关闭；兼容顶层下发）。 */
  standard_version?: string | null;
  /** AI-6：规则-only 标记（兼容顶层下发）。 */
  rules_only?: boolean | null;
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

/**
 * 风险方向中文/颜色（P2 七类）：
 * - 新增 escape 越狱（紫）、contraband 违禁品（橙）、collusion 串供（青）；
 * - 现有 suicide/self_harm/assault/danger 颜色保持不变；
 * - violence/emotion/keyword/context/none 为旧线索/历史值兼容别名，不算未知。
 */
const RISK_DIR_META: Record<string, { label: string; color: string }> = {
  suicide: { label: "自杀风险", color: "#ff5d5d" },
  self_harm: { label: "自伤风险", color: "#ff8f6b" },
  assault: { label: "伤人风险", color: "#f5b83d" },
  danger: { label: "危险", color: "#8ea0b8" },
  escape: { label: "越狱风险", color: "#c084fc" },
  contraband: { label: "违禁品", color: "#ffa94d" },
  collusion: { label: "串供风险", color: "#2ad8f0" },
  // 兼容旧线索 / 历史脏值（保持既有展示，不按未知降级）
  violence: { label: "暴力冲突", color: "#f5b83d" },
  emotion: { label: "情绪异动", color: "#c9a6ff" },
  keyword: { label: "言语关键词", color: "#4da3ff" },
  context: { label: "语境留档", color: "#8ea0b8" },
  none: { label: "无风险指向", color: "#8ea0b8" },
};

/** 风险方向展示数据：dir=null 表示后端没给方向；known=false 表示未知值已降级 danger。 */
export interface RiskMeta {
  dir: string | null;
  label: string;
  color: string;
  /** false = 未知/缺失 risk_dir，已按 danger 降级展示（不崩，不伪造具体方向）。 */
  known: boolean;
}

/**
 * risk_dir -> 展示元数据（P2-7/P2-11）。
 * 已知七类用各自颜色；未知值或缺失统一降级 danger（灰），
 * 后端若已给 risk_label（例如新枚举先于前端上线）仍展示该文案，避免丢信息。
 */
export function riskMetaOf(
  clue: Pick<ClueItem, "risk_dir" | "risk_label">,
): RiskMeta {
  const rawDir = (clue.risk_dir ?? "").trim().toLowerCase();
  const backendLabel = (clue.risk_label ?? "").trim();
  const meta = rawDir ? RISK_DIR_META[rawDir] : undefined;
  if (meta) {
    return { dir: rawDir, label: backendLabel || meta.label, color: meta.color, known: true };
  }
  return {
    dir: rawDir || null,
    label: backendLabel || RISK_DIR_META.danger.label,
    color: RISK_DIR_META.danger.color,
    known: false,
  };
}

/** 风险方向 tooltip：未知/缺失值明确标注「按危险降级」，避免静默展示错误方向。 */
export function riskTitleOf(
  clue: Pick<ClueItem, "risk_dir" | "risk_label">,
  meta: RiskMeta = riskMetaOf(clue),
): string {
  if (meta.known) return "风险方向：" + meta.label;
  return clue.risk_dir
    ? "未知风险方向「" + clue.risk_dir + "」，按危险降级展示"
    : "旧线索未提供风险方向，按危险降级展示";
}

/** 多风险上限（判级收口 §1.1：主方向 + 最多 2 个次方向）。 */
export const MAX_RISK_DIRS = 3;

/** 多风险单个方向（卡片 chip / 历史行 / 筛选计数共用）。 */
export interface RiskDirView {
  /** 归一后的方向值；未知值保留原值（known=false），空值不出现。 */
  dir: string;
  label: string;
  color: string;
  /** false = 未知方向，已按 danger 降级展示（不伪造具体方向）。 */
  known: boolean;
  /** true = 主方向（= core.clues.risk_dir；判级/推送以它为准，次方向只做解释展示）。 */
  primary: boolean;
}

/** 方向数组归一：字符串、去空、小写比较、去重、最多 MAX_RISK_DIRS 个；脏值跳过。 */
export function normalizeRiskDirList(value: unknown): string[] {
  if (!Array.isArray(value)) return [];
  const result: string[] = [];
  for (const raw of value) {
    const dir = typeof raw === "string" ? raw.trim().toLowerCase() : "";
    if (!dir || result.includes(dir)) continue;
    result.push(dir);
    if (result.length >= MAX_RISK_DIRS) break;
  }
  return result;
}

/** 中文标签数组归一：与方向数组按下标对齐（缺位补空串，脏值转空串）。 */
export function normalizeRiskLabelList(value: unknown): string[] {
  if (!Array.isArray(value)) return [];
  return value.map((item) => (typeof item === "string" ? item.trim() : ""));
}

/**
 * 多风险展示数据（判级收口 §1.1）：
 * - 主方向以 clue.risk_dir 为准（core.clues.risk_dir 不变，后端保证 risk_dirs[0] === risk_dir）；
 * - 后端列表缺失/漏主方向时把主方向补到第一位，避免把主判展示成次方向；
 * - 次方向最多 2 个（列表超 3 个截断），顺序跟随后端；
 * - 单方向时返回 1 项，行为与旧 riskMetaOf 一致。
 */
export function riskDirViewsFromArrays(
  primaryDir: string | null | undefined,
  primaryLabel: string | null | undefined,
  dirs: readonly string[],
  labels: readonly string[] = [],
): RiskDirView[] {
  const list = normalizeRiskDirList(dirs);
  const primary = (primaryDir ?? "").trim().toLowerCase();
  const labelMap = new Map<string, string>();
  list.forEach((dir, index) => {
    const label = (labels[index] ?? "").trim();
    if (label) labelMap.set(dir, label);
  });
  const ordered: string[] = [];
  if (primary) ordered.push(primary);
  for (const dir of list) {
    if (!ordered.includes(dir)) ordered.push(dir);
  }
  return ordered.slice(0, MAX_RISK_DIRS).map((dir, index) => {
    const label =
      dir === primary ? primaryLabel ?? labelMap.get(dir) ?? null : labelMap.get(dir) ?? null;
    const meta = riskMetaOf({ risk_dir: dir, risk_label: label });
    return {
      dir: meta.dir ?? dir,
      label: meta.label,
      color: meta.color,
      known: meta.known,
      primary: primary ? dir === primary : index === 0,
    };
  });
}

/**
 * 线索多风险展示：优先线索归一阶段的 risk_dirs（含 explain.risk_dirs），
 * 兼容绕过 normalizeClue 的兜底路径（直接把 explain 传进来）；
 * 都没有时旧线索回落 [risk_dir]（返回 1 项），risk_dir 也缺失时返回 []（由卡片按危险降级）。
 */
export function riskDirViewsOf(
  clue: Pick<ClueItem, "risk_dir" | "risk_label" | "risk_dirs" | "risk_labels"> | null | undefined,
  explain?: unknown,
): RiskDirView[] {
  if (!clue) return [];
  const record = isRecord(explain) ? explain : null;
  const clueDirs = normalizeRiskDirList(clue.risk_dirs);
  if (clueDirs.length > 0) {
    return riskDirViewsFromArrays(
      clue.risk_dir,
      clue.risk_label,
      clueDirs,
      normalizeRiskLabelList(clue.risk_labels),
    );
  }
  const explainDirs = normalizeRiskDirList(record?.risk_dirs ?? record?.riskDirs);
  if (explainDirs.length > 0) {
    return riskDirViewsFromArrays(
      clue.risk_dir,
      clue.risk_label,
      explainDirs,
      normalizeRiskLabelList(record?.risk_labels ?? record?.riskLabels),
    );
  }
  return riskDirViewsFromArrays(clue.risk_dir, clue.risk_label, [], []);
}

/** 风险方向筛选（P2-9）：研判区单选，null = 全部；label 用短名，颜色与卡片一致。 */
export interface RiskFilterOption {
  dir: RiskDir | null;
  label: string;
}

export const RISK_FILTER_OPTIONS: readonly RiskFilterOption[] = [
  { dir: null, label: "全部" },
  { dir: "suicide", label: "自杀" },
  { dir: "self_harm", label: "自伤" },
  { dir: "assault", label: "伤人" },
  { dir: "danger", label: "危险" },
  { dir: "escape", label: "越狱" },
  { dir: "contraband", label: "违禁" },
  { dir: "collusion", label: "串供" },
];

/** 七类 risk_dir 白名单（与后端 RISK_DIRS 对齐，不含 none）。 */
const RISK_FILTER_DIRS: ReadonlySet<string> = new Set([
  "suicide",
  "self_harm",
  "assault",
  "danger",
  "escape",
  "contraband",
  "collusion",
]);

/**
 * 线索参与「风险方向」筛选时归一（P2-11）：
 * - 已知七类原样返回；
 * - none / 缺字段 → null（不属于任何方向，选方向时隐藏）；
 * - 未知值 → danger（与后端 normalize_risk_dir 及卡片降级展示一致）。
 */
export function riskFilterDirOf(clue: Pick<ClueItem, "risk_dir">): RiskDir | null {
  const dir = (clue.risk_dir ?? "").trim().toLowerCase();
  if (!dir || dir === "none") return null;
  return (RISK_FILTER_DIRS.has(dir) ? dir : "danger") as RiskDir;
}

/**
 * 线索参与「风险方向」筛选的全部方向（判级收口 §1.1：主方向或次方向任一命中即保留）。
 * 旧线索无 risk_dirs 时等价于 [riskFilterDirOf]；none/缺失不计入。
 */
export function riskFilterDirsOf(
  clue: Pick<ClueItem, "risk_dir" | "risk_dirs">,
): RiskDir[] {
  const dirs = normalizeRiskDirList(clue.risk_dirs);
  const sources = dirs.length > 0 ? dirs : [(clue.risk_dir ?? "").trim().toLowerCase()];
  const result: RiskDir[] = [];
  for (const dir of sources) {
    const normalized = riskFilterDirOf({ risk_dir: dir });
    if (normalized && !result.includes(normalized)) result.push(normalized);
  }
  return result;
}

/** 风险方向计数（S3 类型 chips）：七类各多少条，none/缺字段不计入。 */
export type RiskDirCounts = Record<RiskDir, number>;

export function emptyRiskDirCounts(): RiskDirCounts {
  return {
    suicide: 0,
    self_harm: 0,
    assault: 0,
    danger: 0,
    escape: 0,
    contraband: 0,
    collusion: 0,
  };
}

export function tallyRiskDirCounts(
  items: readonly Pick<ClueItem, "risk_dir" | "risk_dirs">[],
): RiskDirCounts {
  const counts = emptyRiskDirCounts();
  for (const item of items) {
    // 主+次任一命中都计入，保证多风险线索在七类 chip 里各自可被筛到。
    for (const dir of riskFilterDirsOf(item)) counts[dir] += 1;
  }
  return counts;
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
  metal_scrape: "金属摩擦",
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

/** 合并卡原始消息归一（P1-1）：缺失/脏值跳过；message_id 兼容数字/数字字符串。 */
export function normalizeMergedMessages(value: unknown): MergedMessage[] {
  if (!Array.isArray(value)) return [];
  const result: MergedMessage[] = [];
  for (const raw of value) {
    if (!isRecord(raw)) continue;
    const text = readNonEmptyString(raw.text) ?? readNonEmptyString(raw.content) ?? "";
    if (!text) continue;
    const messageIdRaw = raw.message_id ?? raw.messageId;
    const messageId =
      typeof messageIdRaw === "number" && Number.isFinite(messageIdRaw)
        ? messageIdRaw
        : typeof messageIdRaw === "string" && /^\d+$/.test(messageIdRaw.trim())
          ? Number(messageIdRaw.trim())
          : null;
    const tagsRaw = raw.acoustic_tags ?? raw.acousticTags;
    result.push({
      message_id: messageId,
      ts: readTs(raw.ts ?? raw.timestamp) ?? 0,
      text,
      inmate_name: readNonEmptyString(raw.inmate_name) ?? null,
      emotion: readNonEmptyString(raw.emotion) ?? null,
      acoustic_tags: Array.isArray(tagsRaw)
        ? tagsRaw.filter((item): item is string => typeof item === "string")
        : [],
      level: parseLevel(raw.level),
      category: readNonEmptyString(raw.category) ?? null,
      category_zh: readNonEmptyString(raw.category_zh) ?? null,
    });
  }
  return result;
}

/** 单条线索归一；缺少 clue_id 的脏数据直接丢弃（无法作为 React key / 复核对象）。 */
export function normalizeClue(raw: unknown): ClueItem | null {
  if (!isRecord(raw)) return null;
  const clueId = readId(raw.clue_id ?? raw.clueId ?? raw.id);
  if (!clueId) return null;
  const ts = readTs(raw.ts ?? raw.event_ts ?? raw.created_at) ?? 0;
  const audioRef = readNonEmptyString(raw.audio_ref) ?? readNonEmptyString(raw.audioRef);
  // 多风险（判级收口 §1.1）：explain.risk_dirs 为合同字段，线索级同名字段做兼容透传。
  const explainRaw = isRecord(raw.explain) ? raw.explain : null;
  const riskDirs = normalizeRiskDirList(
    raw.risk_dirs ?? raw.riskDirs ?? explainRaw?.risk_dirs ?? explainRaw?.riskDirs,
  );
  const riskLabels = normalizeRiskLabelList(
    raw.risk_labels ?? raw.riskLabels ?? explainRaw?.risk_labels ?? explainRaw?.riskLabels,
  );
  return {
    clue_id: clueId,
    ts,
    level: parseLevel(raw.level ?? raw.grade),
    risk_dir: readNonEmptyString(raw.risk_dir) ?? readNonEmptyString(raw.riskDir),
    risk_label:
      readNonEmptyString(raw.risk_label) ??
      readNonEmptyString(raw.risk_label_zh) ??
      readNonEmptyString(raw.risk_title),
    risk_dirs: riskDirs.length > 0 ? riskDirs : undefined,
    risk_labels: riskLabels.length > 0 ? riskLabels : undefined,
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
    merged_messages: normalizeMergedMessages(
      raw.merged_messages ?? raw.mergedMessages,
    ),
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
    merged_messages: [],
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
        readFiniteNumber(raw.conf) ??
        readFiniteNumber(raw.prob) ??
        readFiniteNumber(raw.probability);
      tags.push({ label: localizeAcoustic(label), score });
    }
    return dedupeAcoustic(tags);
  }
  if (isRecord(value)) {
    return dedupeAcoustic(
      Object.entries(value).flatMap(([label, score]) => {
        if (!label) return [];
        return [{ label: localizeAcoustic(label), score: readFiniteNumber(score) }];
      }),
    );
  }
  return [];
}

/** 同一标签只保留首个（后端可能同时给 scream / 尖叫，避免重复 chips）。 */
function dedupeAcoustic(tags: AcousticTag[]): AcousticTag[] {
  const seen = new Set<string>();
  return tags.filter((tag) => {
    if (seen.has(tag.label)) return false;
    seen.add(tag.label);
    return true;
  });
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

/* ============================================================
   黑话注释（message.slang）：消息卡片内展示「黑话 N 项 · 仅注释（0 分）」
   ============================================================ */

/**
 * 黑话命中方式：
 * - exact：词表命中（语料 term / aliases 精确匹配）；
 * - semantic：语义命中（向量检索兜底）。
 * 后端未携带 match_type 时一律按 exact 处理（旧数据 / 旧接口兼容）。
 */
export type SlangMatchType = "exact" | "semantic";

/** 黑话注释（term / meaning 已 trim；列表按 term 去重、词表命中优先、词表在前语义在后）。 */
export interface SlangNote {
  term: string;
  meaning: string;
  matchType: SlangMatchType;
  /** 语料类别（escape / contraband / lookout / meeting …）；缺失为 null，卡片不渲染类别。 */
  category: string | null;
}

/** 同一条消息内排序：词表命中在前、语义命中在后。 */
const SLANG_MATCH_ORDER: Record<SlangMatchType, number> = {
  exact: 0,
  semantic: 1,
};

/** match_type 归一：只认 semantic（兼容中文），缺省 / 脏值按 exact。 */
function normalizeSlangMatchType(value: unknown): SlangMatchType {
  const raw = (readNonEmptyString(value) ?? "").toLowerCase();
  return raw === "semantic" || raw === "语义" || raw === "语义命中" ? "semantic" : "exact";
}

/**
 * 黑话归一：SlangHit[] / 字符串（"词：解释" / "词（解释）" / "词"）/ 脏对象均接受。
 * 正文高亮（SlangText）与卡片注释共用同一份归一结果，避免脏数据把大屏打崩。
 * message.slang 由后端补 match_type（exact / semantic），这里同时保留可选的 category。
 */
export function normalizeSlangNotes(value: unknown): SlangNote[] {
  if (!Array.isArray(value)) return [];
  const byTerm = new Map<string, SlangNote>();
  for (const raw of value) {
    const note = normalizeSlangNote(raw);
    if (!note) continue;
    const existing = byTerm.get(note.term);
    // 同一词同时被词表与语义命中时保留词表命中（证据更强）；同类型保留先出现的。
    if (!existing || (existing.matchType === "semantic" && note.matchType === "exact")) {
      byTerm.set(note.term, note);
    }
  }
  // Map 保序 + sort 稳定：词表命中整体排在语义命中之前。
  return [...byTerm.values()].sort(
    (a, b) => SLANG_MATCH_ORDER[a.matchType] - SLANG_MATCH_ORDER[b.matchType],
  );
}

function normalizeSlangNote(raw: unknown): SlangNote | null {
  if (typeof raw === "string") return parseSlangText(raw);
  if (!isRecord(raw)) return null;
  const term =
    readNonEmptyString(raw.term) ??
    readNonEmptyString(raw.word) ??
    readNonEmptyString(raw.text) ??
    readNonEmptyString(raw.name);
  if (!term) return null;
  const meaning =
    readNonEmptyString(raw.meaning) ??
    readNonEmptyString(raw.explain) ??
    readNonEmptyString(raw.explanation) ??
    readNonEmptyString(raw.note) ??
    "";
  return {
    term,
    meaning,
    matchType: normalizeSlangMatchType(raw.match_type ?? raw.matchType),
    category: readNonEmptyString(raw.category) ?? readNonEmptyString(raw.category_zh),
  };
}

function parseSlangText(raw: string): SlangNote | null {
  const text = raw.trim();
  if (!text) return null;
  const colon = text.search(/[：:]/);
  if (colon > 0) {
    const term = text.slice(0, colon).trim();
    if (!term) return null;
    return {
      term,
      meaning: text.slice(colon + 1).trim(),
      matchType: "exact",
      category: null,
    };
  }
  const bracket = /^(.+?)\s*[（(]\s*(.*?)\s*[)）]\s*$/.exec(text);
  if (bracket && bracket[1].trim()) {
    return {
      term: bracket[1].trim(),
      meaning: (bracket[2] ?? "").trim(),
      matchType: "exact",
      category: null,
    };
  }
  return { term: text, meaning: "", matchType: "exact", category: null };
}

/**
 * 是否匹配当前筛选（客户端兜底过滤 / 复核后即时更新共用）。
 * inmateScope：左树选中范围解析出的犯人集合（null = 不限制）；线索缺 inmate_id 时保留，避免误吞。
 */
export function matchesClueFilters(
  clue: ClueItem,
  filters: ClueFilters,
  inmateScope?: ReadonlySet<string> | null,
): boolean {
  if (filters.status !== "all" && clue.grade_status !== filters.status) return false;
  if (filters.levels.length > 0) {
    // 等级多选（R2）：无等级的线索在筛选时隐藏。
    if (clue.level === null || !filters.levels.includes(clue.level)) return false;
  }
  // P2-9 风险方向单选：与等级/状态/范围取交集（后端 risk_dir 参数之外的客户端兜底）。
  // 判级收口 §1.1：主方向或次方向任一命中即保留。
  if (filters.riskDir && !riskFilterDirsOf(clue).includes(filters.riskDir)) return false;
  if (filters.room && clue.room !== filters.room) return false;
  if (filters.demo === "demo" && !clue.demo) return false;
  if (filters.demo === "real" && clue.demo) return false;
  if (inmateScope && clue.inmate_id && !inmateScope.has(clue.inmate_id)) return false;
  return true;
}

export function filterClues(
  items: readonly ClueItem[],
  filters: ClueFilters,
  inmateScope?: ReadonlySet<string> | null,
): ClueItem[] {
  return items.filter((item) => matchesClueFilters(item, filters, inmateScope));
}

/** 点击消息反选线索：按 ts 找最近的一条（超出容忍窗口视为无关联）。 */
export function nearestClueByTs(
  items: readonly ClueItem[],
  ts: number,
  toleranceMs = 5000,
): ClueItem | null {
  if (!Number.isFinite(ts) || ts <= 0 || items.length === 0) return null;
  let best: ClueItem | null = null;
  let bestDiff = Infinity;
  for (const item of items) {
    const diff = Math.abs(item.ts - ts);
    if (diff < bestDiff) {
      bestDiff = diff;
      best = item;
    }
  }
  return best && bestDiff <= toleranceMs ? best : null;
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

/* ============================================================
   线索关联消息（GET /api/clues/{id}/related，契约 §D）
   中间列选中线索后只渲染 data.messages，并按 message_id / ts 与实时消息匹配。
   ============================================================ */

/** 关联消息角色：导致该等级的触发句 / 证据句（上下文句只在 context_refs）。 */
export type RelatedMessageRole = "trigger" | "evidence" | "context";

/** 关联消息的展示视图（字段归一，脏数据不崩）。 */
export interface RelatedMessageView {
  /** React key：message_id 优先，缺失时用 ts + 序号。 */
  key: string;
  message_id: number | null;
  ts: number;
  text: string;
  node_id: string | null;
  role: RelatedMessageRole;
  audio_available: boolean;
  audio_url: string | null;
}

function normalizeRelatedRole(value: unknown): RelatedMessageRole {
  const raw = (readNonEmptyString(value) ?? "").toLowerCase();
  if (raw === "trigger" || raw === "触发" || raw === "触发句") return "trigger";
  if (raw === "evidence" || raw === "证据" || raw === "证据句") return "evidence";
  return "context";
}

/** 把 useClueRelated 的 data（unknown 结构）归一成中间列可渲染的消息列表。 */
export function normalizeRelatedMessages(data: unknown): RelatedMessageView[] {
  if (!isRecord(data)) return [];
  const list = Array.isArray(data.messages) ? data.messages : [];
  const result: RelatedMessageView[] = [];
  list.forEach((raw, index) => {
    if (!isRecord(raw)) return;
    const messageIdRaw = raw.message_id ?? raw.messageId ?? raw.id;
    const messageId =
      typeof messageIdRaw === "number" && Number.isFinite(messageIdRaw)
        ? messageIdRaw
        : typeof messageIdRaw === "string" && /^\d+$/.test(messageIdRaw.trim())
          ? Number(messageIdRaw.trim())
          : null;
    const ts = readTs(raw.ts ?? raw.event_ts ?? raw.timestamp) ?? 0;
    const text = readNonEmptyString(raw.text) ?? readNonEmptyString(raw.content) ?? "";
    // 既没有 id 也没有文本的记录无法展示，直接丢弃；只有 ts 的脏数据同理。
    if (!text && messageId === null) return;
    result.push({
      key: messageId !== null ? "m-" + messageId : "ts-" + ts + "-" + index,
      message_id: messageId,
      ts,
      text,
      node_id: readId(raw.node_id ?? raw.nodeId),
      role: normalizeRelatedRole(raw.role),
      audio_available: raw.audio_available === true || raw.audioAvailable === true,
      audio_url: readNonEmptyString(raw.audio_url) ?? readNonEmptyString(raw.audioUrl),
    });
  });
  return result.sort((a, b) => b.ts - a.ts || a.key.localeCompare(b.key));
}

/** 关联消息与实时消息是否同一句：message_id 优先，其次 ts 容忍窗口。 */
export function relatedMatchesMessage(
  related: RelatedMessageView,
  message: { message_id: number; ts: number },
  toleranceMs = 1500,
): boolean {
  if (related.message_id !== null) return related.message_id === message.message_id;
  if (!related.ts || !message.ts) return false;
  return Math.abs(related.ts - message.ts) <= toleranceMs;
}

/** 中间列点击消息的回调载荷：带关联线索时用于选中/反选。 */
export interface MessageClickPayload {
  /** 该消息关联的线索（实时消息上的 clue_id / 聚焦句所属线索）。 */
  clueId: string | null;
  ts: number;
  messageId: number | null;
}

/** 关联消息角色中文。 */
export const RELATED_ROLE_LABEL: Record<RelatedMessageRole, string> = {
  trigger: "触发句",
  evidence: "证据句",
  context: "上下文",
};

/** 线索关联消息角色配色（中间列高亮）。 */
export const RELATED_ROLE_META: Record<
  RelatedMessageRole,
  { color: string; bg: string; border: string }
> = {
  trigger: { color: "#ff5d5d", bg: "rgba(255, 93, 93, 0.12)", border: "rgba(255, 93, 93, 0.45)" },
  evidence: { color: "#4da3ff", bg: "rgba(77, 163, 255, 0.12)", border: "rgba(77, 163, 255, 0.42)" },
  context: { color: "#8ea0b8", bg: "rgba(142, 160, 184, 0.12)", border: "rgba(142, 160, 184, 0.38)" },
};
