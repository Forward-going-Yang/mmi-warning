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
  clue_id: string | null;
  is_read: boolean;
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
  models: ModelRuntimeStatus[];
}

export interface HealthStatus {
  ok: boolean;
  db: boolean;
  sqlite: boolean;
  version: string;
  ts: number;
}