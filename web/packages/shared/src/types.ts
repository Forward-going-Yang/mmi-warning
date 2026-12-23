/** 全站共用类型定义（后端 JSON 契约见 docs/portal-api.md）。 */

export type Level = 1 | 2 | 3;
export type DeviceStatus = "online" | "offline" | "maintenance";
export type ModelStatus = "online" | "offline" | "degraded" | "unknown";

export interface UserInfo {
  user_id: string;
  police_id: string;
  name: string;
  role: string;
  role_label: string;
  staff_id?: string;
  room_scope?: string;
}

export interface LoginResult {
  token: string;
  user: UserInfo;
}

export interface AreaRef {
  area_id: string;
  code: string;
  name: string;
}

export interface DeviceBrief {
  device_id: string;
  device_sn: string;
  name: string | null;
  ip_address: string | null;
  type: string | null;
  model: string | null;
  node_id: string | null;
  location: string | null;
  status: DeviceStatus;
  online: boolean;
  last_seen_at: number | null;
  area_id: string | null;
  /** 设备所在监室（v6 床位级设备；旧设备可能为空）。 */
  cell_id?: string | null;
  inmate_id: string | null;
}

export interface DeviceWithInmate extends DeviceBrief {
  inmate_no: string | null;
  inmate_name: string | null;
  area_name: string | null;
}

export interface StaffBrief {
  staff_id: string;
  police_no: string;
  name: string;
  gender: string | null;
  rank: string | null;
  role: string | null;
  phone: string | null;
  status: string;
  joined_at: number | null;
  areas: AreaRef[];
  inmate_count: number;
  device_count: number;
  online_device_count: number;
}

export interface InmateWithDevices {
  inmate_id: string;
  inmate_no: string;
  name: string;
  gender: string | null;
  area_id: string | null;
  area_name: string | null;
  area_code: string | null;
  room: string | null;
  /** 监室归属（后端 attach_inmate_extras 返回，旧缓存可能缺省）。 */
  cell_id?: string | null;
  cell_name?: string | null;
  bed: string | null;
  crime: string | null;
  sentence_start: string | null;
  sentence_end: string | null;
  risk_level: string | null;
  status: string;
  devices: DeviceBrief[];
  message_count: number;
  unread_count: number;
  last_message_at: number | null;
  last_level: Level | null;
}

export interface StaffDetail extends StaffBrief {
  areas: Array<AreaRef & { inmates: InmateWithDevices[]; devices: DeviceBrief[] }>;
}

export interface AreaBrief {
  area_id: string;
  code: string;
  name: string;
  building: string | null;
  floor: string | null;
  capacity: number | null;
  description: string | null;
  inmate_count: number;
  device_count: number;
  online_device_count: number;
  staff_count: number;
  unread_count: number;
  l1_count: number;
}

export interface AreaDetail {
  area: AreaBrief;
  staff: StaffBrief[];
  inmates: InmateWithDevices[];
  devices: DeviceWithInmate[];
}

export interface SlangHit {
  term: string;
  meaning: string;
}

/** 情绪五分类倾向（v10，来自 app/emotion_profile.py + pipeline 落库）。 */
export interface EmotionDim {
  /** 相对个人基线的稳健 z（单维截断在 ±4）。 */
  z: number | null;
  /** 接近基准 / 升高 / 显著升高 / 降低 / 显著降低 / 无数据。 */
  level: string;
  /** 相对变化文案，如 "+17.4%" / "+6.6 dB"。 */
  change: string | null;
}

export interface EmotionRankRow {
  state: string;
  /** 相对匹配度（softmax 后百分数，不是概率）。 */
  confidence: number;
}

export interface EmotionDetail {
  version?: number;
  /** 主分类：愤怒 / 喜悦 / 悲伤 / 焦虑 / 平静。 */
  primary: string;
  /** 主分类置信度（0~100）。 */
  confidence: number | null;
  /** 前 3 名：悲伤 99% ＞ 焦虑 0% ＞ 愤怒 0%。 */
  ranking: EmotionRankRow[];
  /** 依据：音高显著降低、语速降低 …… */
  evidence: string[];
  dims?: Record<string, EmotionDim>;
  deviation?: number | null;
  level?: string | null;
  tail_rise_hz?: number | null;
  needs_text?: boolean;
}

export interface MessageItem {
  message_id: number;
  ts: number;
  text: string;
  /** 消息来源：transcript/edge=真实语音；clue=判级系统摘要（大屏已隐藏）。 */
  source?: string | null;
  level: Level | null;
  category: string | null;
  category_zh: string | null;
  inmate_id: string | null;
  inmate_name: string | null;
  device_id: string | null;
  device_sn: string | null;
  node_id: string | null;
  emotion: string | null;
  emotion_score: number | null;
  /** 情绪五分类倾向；无基线/旧数据为 null。 */
  emotion_detail?: EmotionDetail | null;
  slang: SlangHit[];
  acoustic_tags?: string[];
  clue_id: string | null;
  is_read: boolean;
}

/** 合并卡原始消息（P1-1）：按 clues.explain.context.merged_from 从 public.message 反查。 */
export interface MergedMessage {
  message_id: number | null;
  ts: number;
  text: string;
  inmate_name?: string | null;
  emotion?: string | null;
  acoustic_tags?: string[];
  level?: Level | null;
  category?: string | null;
  category_zh?: string | null;
}

export interface VerdictItem {
  clue_id: string;
  ts: number;
  level: Level;
  category: string | null;
  category_zh: string | null;
  summary: string | null;
  inmate_id: string | null;
  inmate_name: string | null;
  room: string | null;
  status: string | null;
  acked: boolean;
}

export interface ScreenInmate {
  inmate_id: string;
  inmate_no: string;
  name: string;
  area_name: string | null;
  room: string | null;
  bed: string | null;
  risk_level: string | null;
  device: DeviceBrief | null;
  message_count: number;
  unread_count: number;
  unread: { l1: number; l2: number; l3: number };
  last_message_at: number | null;
  last_level: Level | null;
}

export interface LevelStats {
  l1: number;
  l2: number;
  l3: number;
  total: number;
}

export interface ScreenState {
  generated_at: number;
  inmate_id: string | null;
  inmates: ScreenInmate[];
  messages: MessageItem[];
  verdicts: VerdictItem[];
  stats: LevelStats;
}

export interface ModelRuntimeStatus {
  code: string;
  name: string;
  role: string;
  location: "center" | "edge";
  port: number | null;
  status: ModelStatus;
  detail: string;
  latency_ms: number | null;
}

/** 实时控制分组 id：大模型 7B / 中心 CPU 三件套 / 边缘识别（与后端 GROUP_REGISTRY 一致）。 */
export type ControlGroupId = "m7b" | "mcpu" | "medge";

/** 组级控制动作：上线 / 关闭。 */
export type ControlAction = "up" | "down";

/** 组状态（后端按真实探测聚合，前端不用 job 返回值推断）。 */
export type ModelGroupState = "online" | "partial" | "offline";

/** GET /api/models/status 新增的 groups[] 单项（旧字段语义不变）。 */
export interface ModelGroup {
  id: ControlGroupId;
  label: string;
  /** 组内卡片 code：llm / asr / emotion / vector / kws / aed。 */
  cards: string[];
  state: ModelGroupState;
  detail: string;
}

/** 异步控制任务：POST 202 返回 running 起始态，随后轮询 GET jobs/{job_id} 直到终态。 */
export interface ModelControlJob {
  job_id: string;
  group: ControlGroupId;
  action: ControlAction;
  state: "running" | "succeeded" | "failed";
  /** 后端失败自动重试序号：1=首次，2=第 2 次尝试（§6.7；旧后端/首跑缺省按 1 处理）。 */
  attempt?: 1 | 2;
  exit_code: number | null;
  /** 脚本输出尾部（后端保留最后 200 行 / ≤32KB 的字符串）。 */
  output_tail: string;
  started_at: number;
  ended_at: number | null;
}

/** 单张 GPU 状态（中心机 .156 本机 / 判断机 .142 SSH，F-001 §6.8）。 */
export interface ModelGpuStatus {
  id: "center" | "judge" | string;
  label: string;
  /** local 或 SSH 目标（xb@192.168.1.142）。 */
  host: string;
  reachable: boolean;
  name: string | null;
  used_mib: number | null;
  total_mib: number | null;
  util: number | null;
  temp_c: number | null;
  power_w: number | null;
  /** 不可达时的原因；可达时为 null。 */
  error: string | null;
}

export interface ModelsStatus {
  generated_at: number;
  center: {
    healthy: boolean;
    version: string | null;
    uptime_s: number | null;
    flags: Record<string, boolean>;
    error: string | null;
  };
  edge: {
    healthy: boolean;
    uptime_s: number | null;
    error: string | null;
  };
  gpu: {
    name: string;
    used_mib: number;
    total_mib: number;
    util: number;
  } | null;
  /** 两张 GPU 卡（中心机本机 + 判断机 SSH）；旧后端无此字段。 */
  gpus?: ModelGpuStatus[];
  models: ModelRuntimeStatus[];
  /** 实时控制分组状态；旧后端无此字段时前端按卡片 phase 本地推导。 */
  groups?: ModelGroup[];
}

export interface HealthStatus {
  ok: boolean;
  db: boolean;
  sqlite: boolean;
  version: string;
  ts: number;
}

/* ------------------------------ F-002 统一解释对象 ExplainV1 ------------------------------ */

/** 判级等级；NONE = 不出线索（只留消息）。 */
export type ExplainGrade = "L1" | "L2" | "L3" | "NONE";

/** 60s 上下文窗口覆盖：前后句数、被丢弃超窗句、是否退化为单句。 */
export interface ExplainWindowCoverage {
  window_s?: number;
  prev_n?: number;
  next_n?: number;
  dropped_prev?: number;
  dropped_next?: number;
  dropped_out_of_window?: number;
  degraded_to_single?: boolean;
}

export interface ExplainContextRefItem {
  ts?: number | null;
  text: string;
}

export interface ExplainContext {
  prev?: ExplainContextRefItem[];
  next?: ExplainContextRefItem[];
  window_sec?: number;
  window_coverage?: ExplainWindowCoverage | null;
  merged_from?: string[];
  merged_into?: string | null;
  merged_level_before?: ExplainGrade | null;
}

export interface ExplainScoreLines {
  l1?: number;
  l2?: number;
  l3?: number;
}

export interface ExplainScoreParts {
  semantic?: number | null;
  hard_signal?: number;
  acoustic?: number;
  emotion?: number;
  soft_word?: number;
  plan?: number;
  jargon?: number;
}

export interface ExplainScore {
  total?: number | null;
  threshold_profile?: string | null;
  lines?: ExplainScoreLines;
  parts?: ExplainScoreParts;
}

export interface ExplainSemantic {
  label?: string | null;
  model?: string | null;
  evidence_quotes?: string[];
  reason?: string | null;
  confidence?: number | null;
  latency_ms?: number | null;
  available?: boolean;
}

export interface ExplainCommittee {
  model_4b?: string | null;
  label?: string | null;
  reason?: string | null;
  confidence?: number | null;
  latency_ms?: number | null;
  disagreement?: boolean;
  conservative_choice?: ExplainGrade | null;
}

export interface ExplainFactors {
  hard_signal?: Record<string, unknown>;
  acoustic?: unknown[];
  emotion?: Record<string, unknown>;
  soft_word?: string[];
  plan?: string[];
  jargon?: unknown[];
}

/** 九类语境守卫；quote_valid=false 时不得 L1。 */
export interface ExplainGuards {
  quote_valid?: boolean;
  negation?: boolean;
  quotation?: boolean;
  media?: boolean;
  dream?: boolean;
  hypothetical?: boolean;
  past?: boolean;
  joke?: boolean;
  third_person?: boolean;
  attempted?: boolean;
}

export interface ExplainCorrections {
  capped_to?: ExplainGrade | null;
  floor_l2?: boolean;
  cooldown?: boolean;
  fast_path?: boolean;
  ai_called?: boolean;
  hard_signal_direct?: boolean;
  merged?: boolean;
}

export interface ExplainMeasures {
  color?: string | null;
  push?: boolean;
  sign_required?: boolean;
  sign_timeout_sec?: number | null;
  review_required?: boolean;
  archive?: boolean;
  priority?: string | null;
  text?: string | null;
}

export interface ExplainFastPath {
  matched_phrase?: string | null;
  rule_id?: string | null;
  gate_result?: string | null;
  direct_threat_conditions?: Record<string, boolean>;
  ai_called?: boolean;
}

/* ---------- 场景门控（P1：同一 7B 判级调用内输出 in_scope 三态） ---------- */

/** 场景状态：场景内正常判级 / 例外（可判但默认不出线索）/ 场景外（不判不推送）/ 未识别（按原规则判）。 */
export type SceneState = "in_scope" | "exception" | "excluded" | "unknown";

/** 场景类型：监室 / 家属通话 / 律师会见 / 工作人员 / 影视 / 新闻 / 闲聊 / 其他。 */
export type SceneKind =
  | "cell"
  | "family_call"
  | "lawyer"
  | "staff"
  | "media"
  | "news"
  | "chat"
  | "other";

/** explain.scene：场景判断（后端 P1-5 落 explain；旧线索无此字段）。 */
export interface ExplainScene {
  state: SceneState;
  kind: SceneKind | null;
  /** 一句话说明为什么这样判场景。 */
  reason: string | null;
  /** 模型置信度 0~1；缺失为 null。 */
  confidence: number | null;
}

/* ---------- 风险分类转正（P2：risk_dir 4 类扩 7 类，plan 只做标记） ---------- */

/**
 * 风险方向（P2 七类）：后端 risk_dir 白名单。
 * 旧线索仍是 4 类值；未知/缺失值前端降级 danger，不崩。
 */
export type RiskDir =
  | "suicide"
  | "self_harm"
  | "assault"
  | "danger"
  | "escape"
  | "contraband"
  | "collusion";

/** 判级标准 v2：证据强度（置信度独立一列，不是可能性）。 */
export type EvidenceStrength = "high" | "medium" | "low";

/* ---------- 对话级批注（R1–R9：explain.dialog_annotation，只做解释增强） ---------- */

/** 批注风险类别：只允许现有四类 + none（不得新增“越狱”等类别）。 */
export type DialogRisk = "suicide" | "self_harm" | "assault" | "danger" | "none";

export type DialogAnnotationStatus = "pending" | "ready" | "failed";

export interface DialogAnnotationWindow {
  start_ts?: number | null;
  end_ts?: number | null;
  clue_id?: string | null;
}

export interface DialogAnnotationLine {
  idx: number;
  text: string;
  risk: DialogRisk;
  /** 原文子串（后端已校验）；无引用时为 null。 */
  evidence?: string | null;
  annotation?: string;
}

export interface DialogAnnotationSummary {
  risk_types?: DialogRisk[];
  level_hint?: ExplainGrade | null;
  reason?: string;
  plan?: string;
  measures?: string[];
}

export interface DialogAnnotationModel {
  name?: string;
  latency_ms?: number | null;
}

export interface DialogAnnotation {
  schema: string;
  status: DialogAnnotationStatus;
  valid?: boolean;
  window?: DialogAnnotationWindow;
  lines?: DialogAnnotationLine[];
  summary?: DialogAnnotationSummary;
  model?: DialogAnnotationModel;
  error?: string;
}

/** 后端唯一判级解释对象（core.clues.explain 原样透传；旧线索为 null）。 */
export interface ExplainV1 {
  schema: string;
  clue_id?: string;
  trace_id?: string | null;
  ts?: number;
  session_id?: string | null;
  raw_text?: string | null;
  context?: ExplainContext;
  grade?: ExplainGrade;
  score?: ExplainScore;
  semantic?: ExplainSemantic | null;
  committee?: ExplainCommittee | null;
  factors?: ExplainFactors;
  guards?: ExplainGuards;
  corrections?: ExplainCorrections;
  measures?: ExplainMeasures;
  fast_path?: ExplainFastPath | null;
  review_status?: string | null;
  /** 对话级批注（R7）：旧线索/普通窗口无此字段，前端降级。 */
  dialog_annotation?: DialogAnnotation | null;
  /** 场景门控（P1-11）：场景内 / 例外 / 场景外 / 未识别；旧线索无此字段，前端降级。 */
  scene?: ExplainScene | null;
  /** P2 预谋标记：true = 模型判定有预谋/计划；false/缺省不展示（不伪造）。 */
  plan?: boolean | null;
  /** P2 plan 的兼容承载：后端也可能写 risk_flags.plan。 */
  risk_flags?: { plan?: boolean | null } | null;
  /**
   * 判级标准 v2：证据强度（高/中/低）；旧线索（v1）无该字段，前端按「—」降级。
   * 兼容后端字段名 evidence_strength / evidence_level / confidence_level / 中文值。
   */
  evidence_strength?: EvidenceStrength | string | null;
  /** 判级标准 v2：数值置信度 0~1（旧线索 null）；前端可在 confidence_strength 缺失时按阈值降级。 */
  confidence?: number | null;
  /** 判级标准 v2 正式字段：high / medium / low / unknown（由 explain.confidence 映射）。 */
  confidence_strength?: EvidenceStrength | "unknown" | string | null;
  /** 「v2」= 新标准线索；旧线索为 null/缺省。 */
  standard_version?: string | null;
  /** 修复 B（2026-12-15）：后端按 risk_dir + 可观察条件生成的标准理由（主理由）。 */
  reason_standard?: string | null;
  /** 修复 B：模型输出理由（补充/次要）；与 risk_dir 冲突时后端不返回。 */
  reason_model?: string | null;
}
