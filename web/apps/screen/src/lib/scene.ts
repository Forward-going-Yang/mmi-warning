import type { ExplainScene, ExplainV1, SceneKind, SceneState } from "@wscf/shared";

/**
 * 场景门控（P1 · in_scope 三态）前端工具：只做「字段读取 + 中文标签 + 灰显/角标判定」。
 *
 * 后端契约（plan/场景约束判级-需求-2026-12-15.md §2–§4、实施计划 P1-5/P1-9）：
 * - 线索：explain.scene = {state, kind, reason, confidence}；
 * - 场景外消息：message.category = "scene_excluded"、message.category_zh = "场景外"（无 clue，
 *   不隐藏、不参与判级、不推送）。
 *
 * 兼容滚动发布：消息侧场景原因可能用 message.scene 对象、平铺字段
 * （scene_state / scene_kind / scene_reason / scene_confidence）或 message.explain.scene 承载；
 * 全都读不到时 tooltip 退回「影视 / 新闻 / 朗读 / 闲聊」通用原因，字段缺失绝不让大屏崩溃。
 * 前端不写死案例，只做字段级降级。
 */

const SCENE_STATES: readonly SceneState[] = ["in_scope", "exception", "excluded", "unknown"];

/** 中文兜底：后端/脏数据直接给中文时也能归一。 */
const SCENE_STATE_TEXT: Record<string, SceneState> = {
  场景内: "in_scope",
  例外: "exception",
  场景外: "excluded",
  场景未识别: "unknown",
  未知: "unknown",
};

/** 场景状态中文：场景内 / 例外 / 场景外 / 场景未识别。 */
export const SCENE_STATE_LABELS: Record<SceneState, string> = {
  in_scope: "场景内",
  exception: "例外",
  excluded: "场景外",
  unknown: "场景未识别",
};

const SCENE_KINDS: readonly SceneKind[] = [
  "cell",
  "family_call",
  "lawyer",
  "staff",
  "media",
  "news",
  "chat",
  "other",
];

/** 场景类型中文（卡片角标「家属通话·例外」、抽屉「场景判断」共用）。 */
export const SCENE_KIND_LABELS: Record<SceneKind, string> = {
  cell: "监室",
  family_call: "家属通话",
  lawyer: "律师会见",
  staff: "工作人员",
  media: "影视",
  news: "新闻",
  chat: "闲聊",
  other: "其他",
};

/** 消息侧只给类型、没给原因时的原因兜底（tooltip 用，不是判级结论）。 */
const SCENE_KIND_REASONS: Record<SceneKind, string> = {
  cell: "监室内对话",
  family_call: "家属亲情电话",
  lawyer: "律师会见",
  staff: "工作人员对话",
  media: "影视 / 电视 / 广播台词",
  news: "新闻 / 播报内容",
  chat: "纯闲聊，无风险内容",
  other: "非监所场景内容",
};

/** 通用场景外原因（影视 / 新闻 / 朗读 / 闲聊）。 */
const GENERIC_SCENE_EXCLUDED_REASON = "影视 / 新闻 / 朗读 / 闲聊等场景外内容";

/** 兼容后端可能给的中文/别名场景类型。 */
const SCENE_KIND_ALIASES: Record<string, SceneKind> = {
  监室: "cell",
  家属: "family_call",
  家属通话: "family_call",
  亲情电话: "family_call",
  律师: "lawyer",
  律师会见: "lawyer",
  工作人员: "staff",
  干警: "staff",
  影视: "media",
  电视: "media",
  新闻: "news",
  闲聊: "chat",
  其他: "other",
};

export type ParsedScene = ExplainScene;

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function readText(value: unknown): string | null {
  if (typeof value !== "string") return null;
  const text = value.trim();
  return text ? text : null;
}

/** 场景状态归一：英文三态（下划线/连字符/空格）与中文兜底；非法值返回 null。 */
export function normalizeSceneState(value: unknown): SceneState | null {
  const text = readText(value);
  if (!text) return null;
  const normalized = text.toLowerCase().replace(/[-\s]+/g, "_");
  if ((SCENE_STATES as readonly string[]).includes(normalized)) {
    return normalized as SceneState;
  }
  return SCENE_STATE_TEXT[text] ?? null;
}

/** 场景类型归一：枚举 + 常见中文别名；非法值返回 null（不伪造类型）。 */
export function normalizeSceneKind(value: unknown): SceneKind | null {
  const text = readText(value);
  if (!text) return null;
  const normalized = text.toLowerCase().replace(/[-\s]+/g, "_");
  if ((SCENE_KINDS as readonly string[]).includes(normalized)) {
    return normalized as SceneKind;
  }
  return SCENE_KIND_ALIASES[text] ?? SCENE_KIND_ALIASES[normalized] ?? null;
}

/** 置信度归一为 0~1：接受 0.86 / 86 / "0.86"；越界截断，非法值 null。 */
export function normalizeSceneConfidence(value: unknown): number | null {
  const numeric =
    typeof value === "number"
      ? value
      : typeof value === "string" && /^\d+(?:\.\d+)?$/.test(value.trim())
        ? Number(value.trim())
        : null;
  if (numeric === null || !Number.isFinite(numeric)) return null;
  const unit = numeric > 1 && numeric <= 100 ? numeric / 100 : numeric;
  return Math.min(1, Math.max(0, unit));
}

/**
 * 解析 explain.scene / message.scene 形状；兼容 scene 本身是字符串（"excluded"）。
 * 四个字段全缺失时返回 null（不伪造 in_scope）。
 */
export function parseScene(value: unknown): ParsedScene | null {
  if (typeof value === "string") {
    const state = normalizeSceneState(value);
    return state ? { state, kind: null, reason: null, confidence: null } : null;
  }
  if (!isRecord(value)) return null;
  const state = normalizeSceneState(value.state ?? value.in_scope ?? value.scene_state);
  const kind = normalizeSceneKind(value.kind ?? value.scene_kind);
  const reason = readText(value.reason ?? value.scene_reason);
  const confidence = normalizeSceneConfidence(value.confidence ?? value.scene_confidence);
  if (state === null && kind === null && reason === null && confidence === null) return null;
  return { state: state ?? "unknown", kind, reason, confidence };
}

/** 线索侧场景判断：explain.scene；旧线索无该字段时返回 null（抽屉/卡片降级）。 */
export function sceneOfExplain(explain: ExplainV1 | null | undefined): ParsedScene | null {
  return parseScene(explain?.scene);
}

/** 读消息侧场景：对象 > 平铺字段 > message.explain.scene（兼容滚动发布）。 */
function readMessageScene(record: Record<string, unknown>): ParsedScene | null {
  const direct = parseScene(record.scene);
  if (direct) return direct;
  const flat = parseScene({
    state: record.scene_state ?? record.sceneState ?? record.in_scope ?? record.inScope,
    kind: record.scene_kind ?? record.sceneKind,
    reason: record.scene_reason ?? record.sceneReason,
    confidence: record.scene_confidence ?? record.sceneConfidence,
  });
  if (flat) return flat;
  return isRecord(record.explain) ? parseScene(record.explain.scene) : null;
}

/** 消息是否场景外（后端写 category='scene_excluded' / category_zh='场景外'，或显式 state=excluded）。 */
export function isSceneExcluded(message: unknown): boolean {
  if (!isRecord(message)) return false;
  const category = (readText(message.category) ?? "").toLowerCase().replace(/[-\s]+/g, "_");
  if (category === "scene_excluded") return true;
  const categoryZh = readText(message.category_zh) ?? readText(message.categoryZh);
  if (categoryZh !== null && categoryZh.startsWith("场景外")) return true;
  return readMessageScene(message)?.state === "excluded";
}

/** 消息侧场景判断：命中场景外时强制归一为 excluded（category 是灰显唯一事实源）。 */
export function sceneOfMessage(message: unknown): ParsedScene | null {
  if (!isRecord(message)) return null;
  const scene = readMessageScene(message);
  if (!isSceneExcluded(message)) return scene;
  return {
    state: "excluded",
    kind: scene?.kind ?? null,
    reason: scene?.reason ?? null,
    confidence: scene?.confidence ?? null,
  };
}

/** category_zh 扩展形状「场景外 · 影视」里的原因后缀；标准「场景外」返回 null。 */
function categorySuffixReason(record: Record<string, unknown>): string | null {
  const categoryZh = readText(record.category_zh) ?? readText(record.categoryZh);
  if (!categoryZh) return null;
  const matched = /^场景外\s*[·:：\-—]\s*(.+)$/.exec(categoryZh);
  return matched ? matched[1].trim() : null;
}

/** 场景外消息原因：显式 reason > 类型推断 > 分类后缀 > 通用原因。 */
export function sceneExcludedReason(message: unknown): string {
  const record = isRecord(message) ? message : {};
  const scene = sceneOfMessage(record);
  const explicit = scene?.reason?.trim();
  if (explicit) return explicit;
  if (scene?.kind) return SCENE_KIND_REASONS[scene.kind];
  const suffix = categorySuffixReason(record);
  if (suffix) return suffix;
  return GENERIC_SCENE_EXCLUDED_REASON;
}

/** 场景外消息 tooltip：灰显但不隐藏、不判级、不推送（需求 R3）。 */
export function sceneExcludedTooltip(message: unknown): string {
  return (
    "场景外 · " +
    sceneExcludedReason(message) +
    "。灰显但不隐藏；不参与判级、不推送线索。"
  );
}

/** 卡片角标：例外卡「家属通话·例外」；未识别卡「场景未识别」；场景内正常卡不出角标。 */
export function sceneCardBadge(scene: ParsedScene | null): string | null {
  if (!scene) return null;
  if (scene.state === "exception") {
    return scene.kind ? SCENE_KIND_LABELS[scene.kind] + "·例外" : "可判场景·例外";
  }
  if (scene.state === "unknown") return "场景未识别";
  return null;
}

/** 场景判断 tooltip：状态 / 类型 / 置信度 / 原因（卡片角标与抽屉行共用）。 */
export function sceneTooltip(scene: ParsedScene | null): string | null {
  if (!scene) return null;
  const parts: string[] = ["场景判断", SCENE_STATE_LABELS[scene.state]];
  if (scene.kind) parts.push(SCENE_KIND_LABELS[scene.kind]);
  const percent = sceneConfidencePercent(scene);
  if (percent !== null) parts.push("置信 " + percent + "%");
  let text = parts.join(" · ");
  if (scene.reason) text += "；原因：" + scene.reason;
  return text;
}

/** 置信度 0~1 -> 百分数；缺失返回 null。 */
export function sceneConfidencePercent(scene: ParsedScene | null): number | null {
  if (!scene || scene.confidence === null) return null;
  return Math.round(scene.confidence * 100);
}

/* ---------- 顶部场景条（P1-8） ---------- */

/** 夜间时段：21:00–06:00（监所夜间值班口径）。 */
export const NIGHT_START_HOUR = 21;
export const NIGHT_END_HOUR = 6;

/** 当前时段：夜间 / 日间（由本机时间推导，不依赖后端字段）。 */
export function scenePeriodLabel(date: Date = new Date()): string {
  const hour = date.getHours();
  return hour >= NIGHT_START_HOUR || hour < NIGHT_END_HOUR ? "夜间" : "日间";
}

/**
 * 顶部场景条文案：未选范围 → 「监所 · 夜间监室」；选中监室/监区 → 「监所 · 夜间 · 07监室」。
 * 场景类型由「机构 + 时段 + 当前判级范围」推导，不伪造 AI 结论。
 */
export function sceneBarText(period: string, scopeName: string | null): string {
  const scope = scopeName?.trim();
  return scope ? "监所 · " + period + " · " + scope : "监所 · " + period + "监室";
}
