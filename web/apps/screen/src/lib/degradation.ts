/**
 * AI-6 大屏降级展示 · 能力 / 服务离线解析（接口合同 2026-12-16 §8–§9）。
 *
 * 数据源（缺失 = unknown，一律不隐藏、不标注、不伪造在线/离线）：
 *  - `GET /api/services`（AI-1）：`[{id,state,host,port,healthy,backend,requires,always_on}]`；
 *  - `/api/screen/state.capabilities`（AI-3，先用 fixture）：`{llm,asr,emotion,vector,acoustic,...}`；
 *  - `explain.standard_version === "rules-only"`：逐线索「规则判级（无 LLM）」。
 *
 * 本文件只做纯解析，不依赖 React / 网络，便于 fixture 与历史页共用。
 */

export type CapabilityKey =
  | "llm"
  | "asr"
  | "emotion"
  | "vector"
  | "acoustic"
  | "grading"
  | "ingest";

/** 能力开关：只记录明确下发的字段；缺省 key = 未知（旧后端不降级）。 */
export type CapabilityMap = Partial<Record<CapabilityKey, boolean>>;

export const CAPABILITY_KEYS: readonly CapabilityKey[] = [
  "llm",
  "asr",
  "emotion",
  "vector",
  "acoustic",
  "grading",
  "ingest",
];

/** 服务中文短名（顶栏 / 工具提示用）。 */
export const CAPABILITY_LABELS: Record<CapabilityKey, string> = {
  llm: "LLM",
  asr: "ASR",
  emotion: "情绪",
  vector: "黑话",
  acoustic: "声学",
  grading: "判级",
  ingest: "音频入口",
};

/** 降级矩阵（合同 §8）：关服务后大屏卡片 / 状态的固定文案。 */
export const CAPABILITY_HINTS: Record<CapabilityKey, string> = {
  llm: "规则判级（无 LLM）",
  asr: "无转写证据",
  emotion: "情绪未启用",
  vector: "黑话未启用",
  acoustic: "声学未启用",
  grading: "只存不判",
  ingest: "服务不可用",
};

/** 服务 id → 能力开关；kws/aed 共用声学证据（任一离线 → 声学未启用）。 */
const SERVICE_CAPABILITY: Record<string, CapabilityKey> = {
  ingest: "ingest",
  kws: "acoustic",
  aed: "acoustic",
  asr: "asr",
  emotion: "emotion",
  vector: "vector",
  llm: "llm",
  grading: "grading",
};

/** 服务 id → 顶栏短名（合同 §1 服务清单）。 */
const SERVICE_LABELS: Record<string, string> = {
  ingest: "音频入口",
  kws: "KWS",
  aed: "AED",
  asr: "ASR",
  emotion: "情绪",
  vector: "黑话",
  llm: "LLM",
  grading: "判级",
};

/** 合同 §1 的服务顺序：顶栏离线列表按此排序，阅读顺序稳定。 */
const SERVICE_ORDER: readonly string[] = [
  "ingest",
  "kws",
  "aed",
  "asr",
  "emotion",
  "vector",
  "llm",
  "grading",
];

/** 明确表示「服务不可用 / 已停」的状态值。 */
const OFFLINE_STATES: ReadonlySet<string> = new Set([
  "stopped",
  "stop",
  "inactive",
  "failed",
  "failure",
  "error",
  "offline",
  "down",
  "dead",
  "exited",
  "disabled",
  "unavailable",
  "not_running",
  "not-running",
  "not_ready",
  "not-ready",
  "off",
  "停止",
  "离线",
  "未启动",
]);

const TRUE_TEXTS: ReadonlySet<string> = new Set([
  "true",
  "1",
  "on",
  "yes",
  "enabled",
  "enable",
  "running",
  "ready",
  "ok",
  "healthy",
  "online",
  "active",
  "up",
  "available",
  "started",
]);

const FALSE_TEXTS: ReadonlySet<string> = new Set([
  "false",
  "0",
  "off",
  "no",
  "disabled",
  "disable",
  "stopped",
  "stop",
  "inactive",
  "failed",
  "error",
  "offline",
  "down",
  "dead",
  "exited",
  "unavailable",
  "missing",
  "not_running",
  "not-ready",
]);

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/** 宽松三态：bool / 0-1 / on-off 文案 / {enabled|state|status} 对象。无法判断返回 null（不猜）。 */
export function readTriState(value: unknown): boolean | null {
  if (typeof value === "boolean") return value;
  if (typeof value === "number") return Number.isFinite(value) ? value > 0 : null;
  if (typeof value === "string") {
    const text = value.trim().toLowerCase();
    if (!text) return null;
    if (TRUE_TEXTS.has(text)) return true;
    if (FALSE_TEXTS.has(text)) return false;
    return null;
  }
  if (isRecord(value)) {
    for (const key of [
      "enabled",
      "enable",
      "running",
      "available",
      "ready",
      "online",
      "healthy",
      "ok",
      "active",
      "up",
    ]) {
      if (value[key] === undefined) continue;
      const parsed = readTriState(value[key]);
      if (parsed !== null) return parsed;
    }
    if (value.state !== undefined) return readTriState(value.state);
    if (value.status !== undefined) return readTriState(value.status);
    return null;
  }
  return null;
}

/** 能力字段别名（AI-3 可能用不同键名；只认明确布尔）。 */
const CAPABILITY_ALIASES: Record<CapabilityKey, readonly string[]> = {
  llm: ["llm", "local_llm", "chat", "chat_model", "qwen", "7b"],
  asr: ["asr", "transcribe", "transcription", "speech"],
  emotion: ["emotion", "affect", "ser"],
  vector: ["vector", "slang", "vector_search", "black_slang"],
  acoustic: ["acoustic", "kws", "aed", "sound", "audio_event"],
  grading: ["grading", "grade", "judge"],
  ingest: ["ingest", "audio", "audio_ingest"],
};

const CAPABILITY_WRAPPERS = [
  "capabilities",
  "stages",
  "services",
  "service_capabilities",
  "stage_capabilities",
];

/**
 * 解析 capabilities（对象 / {capabilities:{...}} 包装 / {llm:{enabled:false}}）。
 * 返回 null = 没有可用字段（旧后端），调用方不得据此隐藏或标注。
 */
export function parseCapabilities(value: unknown): CapabilityMap | null {
  if (!isRecord(value)) return null;
  const sources: Array<Record<string, unknown>> = [value];
  for (const wrapper of CAPABILITY_WRAPPERS) {
    if (isRecord(value[wrapper])) sources.push(value[wrapper] as Record<string, unknown>);
  }

  const result: CapabilityMap = {};
  let found = false;
  /** 声学：acoustic / kws / aed 任一明确 false → false；至少一个 true 且无 false → true。 */
  let acousticExplicit: boolean | null = null;

  for (const source of sources) {
    for (const key of CAPABILITY_KEYS) {
      if (result[key] !== undefined) continue;
      let rawValue: unknown;
      for (const alias of CAPABILITY_ALIASES[key]) {
        if (source[alias] === undefined) continue;
        rawValue = source[alias];
        break;
      }
      if (rawValue === undefined) continue;
      const parsed = readTriState(rawValue);
      if (parsed === null) continue;
      if (key === "acoustic") {
        acousticExplicit = acousticExplicit === false ? false : parsed;
        continue;
      }
      result[key] = parsed;
      found = true;
    }
    // 兼容 state/explain 顶层 standard_version=rules-only（AI-3 合同字段）。
    const version = String(source.standard_version ?? source.standardVersion ?? "")
      .trim()
      .toLowerCase();
    if (
      source.rules_only === true ||
      source.rulesOnly === true ||
      version.startsWith("rules-only") ||
      version === "rules_only"
    ) {
      result.llm = false;
      found = true;
    }
  }

  if (acousticExplicit !== null) {
    result.acoustic = acousticExplicit;
    found = true;
  }
  return found ? result : null;
}

/** 从 /api/screen/state 取能力：state.capabilities（AI-3）+ 顶层 rules-only 兼容。 */
export function capabilitiesFromScreenState(state: unknown): CapabilityMap | null {
  if (!isRecord(state)) return null;
  const direct = parseCapabilities(
    state.capabilities ??
      state.service_capabilities ??
      state.stage_capabilities ??
      state.level_capabilities ??
      null,
  );
  const result: CapabilityMap = direct ? { ...direct } : {};
  let found = direct !== null;
  if (state.rules_only === true || state.rulesOnly === true) {
    result.llm = false;
    found = true;
  }
  const version = String(state.standard_version ?? state.standardVersion ?? "")
    .trim()
    .toLowerCase();
  if (version.startsWith("rules-only") || version === "rules_only") {
    result.llm = false;
    found = true;
  }
  return found ? result : null;
}

/** 合并能力：后传的明确字段覆盖先传的；全部 null → null（unknown）。 */
export function mergeCapabilities(
  ...sources: Array<CapabilityMap | null | undefined>
): CapabilityMap | null {
  const result: CapabilityMap = {};
  let found = false;
  for (const source of sources) {
    if (!source) continue;
    for (const key of CAPABILITY_KEYS) {
      if (source[key] === undefined) continue;
      result[key] = source[key];
      found = true;
    }
  }
  return found ? result : null;
}

/** 能力是否明确关闭；unknown（null / 缺 key）一律 false = 不隐藏不标注。 */
export function isCapabilityOff(
  capabilities: CapabilityMap | null | undefined,
  key: CapabilityKey,
): boolean {
  return !!capabilities && capabilities[key] === false;
}

/** explain 是否规则-only（AI-3：standard_version=rules-only / 逐线索 capabilities.llm=false）。 */
export function explainRulesOnly(explain: unknown): boolean {
  if (!isRecord(explain)) return false;
  const version = String(explain.standard_version ?? explain.standardVersion ?? "")
    .trim()
    .toLowerCase();
  if (version.startsWith("rules-only") || version === "rules_only") return true;
  if (explain.rules_only === true || explain.rulesOnly === true) return true;
  const local = parseCapabilities(explain.capabilities);
  return !!local && local.llm === false;
}

/** 卡片级降级标记：规则-only 角标 / 无转写证据 / 情绪-黑话-声学模块隐藏。 */
export interface CardDegradation {
  rulesOnly: boolean;
  noTranscript: boolean;
  emotionOff: boolean;
  vectorOff: boolean;
  acousticOff: boolean;
}

export function cardDegradationOf(
  explain: unknown,
  capabilities: CapabilityMap | null | undefined,
): CardDegradation {
  return {
    rulesOnly: explainRulesOnly(explain) || isCapabilityOff(capabilities, "llm"),
    noTranscript: isCapabilityOff(capabilities, "asr"),
    emotionOff: isCapabilityOff(capabilities, "emotion"),
    vectorOff: isCapabilityOff(capabilities, "vector"),
    acousticOff: isCapabilityOff(capabilities, "acoustic"),
  };
}

/* ------------------------------ /api/services 合同解析 ------------------------------ */

export interface ServiceEntry {
  id: string;
  state: string;
  /** 接口明确下发的健康标记；未下发为 null（不猜）。 */
  healthy: boolean | null;
  always_on: boolean;
}

export interface OfflineService {
  id: string;
  /** 顶栏短名（LLM / ASR / 情绪 …）。 */
  label: string;
  /** 原始状态（stopped / failed / unknown）。 */
  state: string;
  /** 受影响的大屏能力文案（规则判级（无 LLM） / 无转写证据 …）；无映射为空串。 */
  hint: string;
}

export interface ServiceSnapshot {
  capabilities: CapabilityMap;
  offline: OfflineService[];
}

/** 顶栏状态条 / 轮询 hook 的共享状态；旧后端（404）时 known=false，UI 不渲染。 */
export interface ServiceStatusState {
  offline: OfflineService[];
  capabilities: CapabilityMap | null;
  /** 成功解析过 /api/services 数组。 */
  known: boolean;
  /** 最近一次成功轮询时间（ms）。 */
  checkedAt: number | null;
  /** 最近一次请求错误文案（不影响大屏主链路）。 */
  error: string | null;
}

export function emptyServiceStatus(): ServiceStatusState {
  return { offline: [], capabilities: null, known: false, checkedAt: null, error: null };
}

/** 兼容数组 / {services:[...]} / {items:[...]} / {data:[...]}；null = 不是服务列表（旧后端）。 */
export function parseServiceList(value: unknown): ServiceEntry[] | null {
  let list: unknown[] | null = null;
  if (Array.isArray(value)) {
    list = value;
  } else if (isRecord(value)) {
    for (const key of ["services", "items", "data"]) {
      if (Array.isArray(value[key])) {
        list = value[key] as unknown[];
        break;
      }
    }
  }
  if (!list) return null;
  const entries: ServiceEntry[] = [];
  for (const item of list) {
    if (!isRecord(item)) continue;
    const id = String(item.id ?? item.service ?? "").trim().toLowerCase();
    if (!id) continue;
    const stateRaw = String(item.state ?? item.status ?? "").trim().toLowerCase();
    const healthyRaw = item.healthy ?? item.health;
    entries.push({
      id,
      state: stateRaw || "unknown",
      healthy: typeof healthyRaw === "boolean" ? healthyRaw : readTriState(healthyRaw),
      always_on: item.always_on === true || item.alwaysOn === true,
    });
  }
  return entries;
}

/** 服务是否离线：healthy=false 优先；state 命中停止集合。unknown 不判离线（不伪造）。 */
export function isServiceOffline(entry: ServiceEntry): boolean {
  if (entry.healthy === false) return true;
  return OFFLINE_STATES.has(entry.state);
}

/** 服务列表 → 能力开关 + 离线服务（供顶栏与卡片共用）。 */
export function snapshotFromServices(entries: readonly ServiceEntry[]): ServiceSnapshot {
  const capabilities: CapabilityMap = {};
  const offline: OfflineService[] = [];
  const acoustic: boolean[] = [];
  for (const entry of entries) {
    const capability = SERVICE_CAPABILITY[entry.id];
    if (!capability) continue;
    const down = isServiceOffline(entry);
    if (capability === "acoustic") {
      acoustic.push(!down);
    } else {
      capabilities[capability] = !down;
    }
    if (down) {
      offline.push({
        id: entry.id,
        label: SERVICE_LABELS[entry.id] ?? entry.id,
        state: entry.state,
        hint: CAPABILITY_HINTS[capability],
      });
    }
  }
  if (acoustic.length > 0) capabilities.acoustic = acoustic.every(Boolean);
  offline.sort((a, b) => {
    const left = SERVICE_ORDER.indexOf(a.id);
    const right = SERVICE_ORDER.indexOf(b.id);
    return (left < 0 ? 999 : left) - (right < 0 ? 999 : right);
  });
  return { capabilities, offline };
}

export function parseServiceSnapshot(value: unknown): ServiceSnapshot | null {
  const entries = parseServiceList(value);
  return entries ? snapshotFromServices(entries) : null;
}

/** 顶栏 chip 文案：如「LLM 离线 · 规则判级（无 LLM）」「ASR 离线 · 无转写证据」。 */
export function offlineChipText(service: Pick<OfflineService, "id" | "hint">): string {
  const label = SERVICE_LABELS[service.id] ?? service.id;
  return service.hint ? label + " 离线 · " + service.hint : label + " 离线";
}
