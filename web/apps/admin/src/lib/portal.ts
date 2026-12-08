import { ApiError, apiDelete, apiGet, apiPost, apiPut } from "@wscf/shared";
import type {
  AreaBrief,
  AreaDetail,
  DeviceWithInmate,
  HealthStatus,
  InmateWithDevices,
  LoginResult,
  MessageItem,
  ModelsStatus,
  RequestOptions,
  StaffBrief,
  StaffDetail,
  UserInfo,
  VerdictItem,
} from "@wscf/shared";
import { clearSession, getToken } from "./auth";

export interface ItemsResponse<T> {
  items: T[];
  total?: number;
}

export interface InmateOption {
  inmate_id: string;
  inmate_no: string;
  name: string;
  area_name: string | null;
}

export interface InmateDetailResponse {
  inmate: InmateWithDevices;
  recent_messages: MessageItem[];
  recent_verdicts: VerdictItem[];
}

function buildQuery(params: Record<string, string | null | undefined>): string {
  const search = new URLSearchParams();
  Object.keys(params).forEach((key) => {
    const value = params[key];
    if (value === null || value === undefined) return;
    const text = String(value).trim();
    if (!text) return;
    search.set(key, text);
  });
  const suffix = search.toString();
  return suffix ? "?" + suffix : "";
}

type UnauthorizedHandler = () => void;

let unauthorizedHandler: UnauthorizedHandler | null = null;

/**
 * 独立入口（如 /live 监控页）可注册 401 处理：清 token 后切回登录态，
 * 而不是像后台 SPA 那样整页跳转 /login。返回取消注册函数。
 */
export function setUnauthorizedHandler(handler: UnauthorizedHandler | null): () => void {
  unauthorizedHandler = handler;
  return () => {
    if (unauthorizedHandler === handler) unauthorizedHandler = null;
  };
}

function handleUnauthorized(): void {
  clearSession();
  if (typeof window === "undefined") return;
  if (unauthorizedHandler) {
    try {
      unauthorizedHandler();
    } catch {
      // 处理方异常时退回默认跳转，避免 401 后卡死
    }
    return;
  }
  if (!window.location.pathname.startsWith("/login")) {
    window.location.replace("/login");
  }
}

async function request<T>(method: "GET" | "POST" | "PUT" | "DELETE", path: string, body?: unknown, signal?: AbortSignal): Promise<T> {
  const options: RequestOptions = { token: getToken(), signal };
  try {
    if (method === "GET") return await apiGet<T>(path, options);
    if (method === "POST") return await apiPost<T>(path, body, options);
    if (method === "DELETE") return await apiDelete<T>(path, options);
    return await apiPut<T>(path, body, options);
  } catch (error) {
    if (error instanceof ApiError && error.status === 401) {
      handleUnauthorized();
    }
    throw error;
  }
}

export function errorMessage(error: unknown): string {
  if (error instanceof ApiError) return error.message;
  if (error instanceof Error) return error.message;
  if (typeof error === "string") return error;
  return "网络异常，请稍后重试";
}

export function isForbidden(error: unknown): boolean {
  return error instanceof ApiError && (error.status === 403 || error.code === "E_FORBIDDEN");
}

/* ---------------- 鉴权 ---------------- */

export function login(policeId: string, password: string): Promise<LoginResult> {
  return apiPost<LoginResult>("/api/auth/login", { police_id: policeId, password });
}

export function fetchMe(): Promise<UserInfo> {
  return request<UserInfo>("GET", "/api/auth/me");
}

export function fetchHealth(): Promise<HealthStatus> {
  return apiGet<HealthStatus>("/api/health");
}

/* ---------------- 模型上线 ---------------- */

export function fetchModelsStatus(force?: boolean, signal?: AbortSignal): Promise<ModelsStatus> {
  return request<ModelsStatus>("GET", "/api/models/status" + (force ? "?force=1" : ""), undefined, signal);
}

/* ---------------- 民警 ---------------- */

export function fetchStaffList(q: string, signal?: AbortSignal): Promise<ItemsResponse<StaffBrief>> {
  return request<ItemsResponse<StaffBrief>>("GET", "/api/staff" + buildQuery({ q }), undefined, signal);
}

export function fetchStaffDetail(staffId: string, signal?: AbortSignal): Promise<StaffDetail> {
  return request<StaffDetail>("GET", "/api/staff/" + encodeURIComponent(staffId), undefined, signal);
}

/* ---------------- 监区 ---------------- */

export function fetchAreas(signal?: AbortSignal): Promise<ItemsResponse<AreaBrief>> {
  return request<ItemsResponse<AreaBrief>>("GET", "/api/areas", undefined, signal);
}

export function fetchAreaDetail(areaId: string, signal?: AbortSignal): Promise<AreaDetail> {
  return request<AreaDetail>("GET", "/api/areas/" + encodeURIComponent(areaId), undefined, signal);
}

/* ---------------- 罪犯 ---------------- */

export function fetchInmates(
  params: { q?: string; area_id?: string | null },
  signal?: AbortSignal,
): Promise<ItemsResponse<InmateWithDevices>> {
  return request<ItemsResponse<InmateWithDevices>>("GET", "/api/inmates" + buildQuery(params), undefined, signal);
}

export function fetchInmateOptions(signal?: AbortSignal): Promise<ItemsResponse<InmateOption>> {
  return request<ItemsResponse<InmateOption>>("GET", "/api/inmates/options", undefined, signal);
}

export function fetchInmateDetail(inmateId: string, signal?: AbortSignal): Promise<InmateDetailResponse> {
  return request<InmateDetailResponse>("GET", "/api/inmates/" + encodeURIComponent(inmateId), undefined, signal);
}

/* ---------------- 设备 ---------------- */

/** 设备基线摘要（GET /api/devices 每台设备内联的 baseline 字段，未建立时为 null）。 */
export interface DeviceBaseline {
  key: string;
  node_id: string | null;
  inmate_id: string | null;
  /** 建立来源，如 device-page:profile:demo / device-page:upload。 */
  source: string | null;
  sample_count: number;
  /** ok / insufficient 等，非 ok 时列表用 warning 色提示。 */
  quality: string;
  created_at: number | null;
  updated_at: number | null;
}

/** 基线特征维（median / mad 是稳健中位数与绝对中位差）。 */
export interface BaselineDim {
  name: string;
  label: string;
  unit: string;
  median: number | null;
  mad: number | null;
}

/** sy_data/emotion_demo/profiles 下可导入的 Demo 档案。 */
export interface BaselineProfile {
  name: string;
  samples: number;
  usable: number;
  quality: string;
}

/** 设备列表项：后端在 DeviceWithInmate 基础上内联 baseline 摘要。 */
export type DeviceWithBaseline = DeviceWithInmate & { baseline: DeviceBaseline | null };

/** GET /api/devices/{device_id}/baseline 响应。 */
export interface DeviceBaselineDetail {
  device_id: string;
  key: string;
  exists: boolean;
  record: DeviceBaseline | null;
  dims: BaselineDim[];
}

/** GET /api/devices/baseline-profiles 响应。 */
export interface BaselineProfilesResponse {
  items: BaselineProfile[];
  total: number;
  root: string;
}

/** PUT /api/devices/{device_id}/baseline 响应；warning 非空时需 message.warning。 */
export interface BaselineSaveResult {
  ok: boolean;
  device_id: string;
  key: string;
  record: DeviceBaseline | null;
  dims: BaselineDim[];
  warning: string | null;
}

/** 校准上传的单段 WAV（base64 不含 data: 前缀，单段 <= 8MB，最多 10 段）。 */
export interface BaselineWavFile {
  name: string;
  b64: string;
}

export function fetchDevices(
  params: { q?: string; inmate_id?: string | null; area_id?: string | null },
  signal?: AbortSignal,
): Promise<ItemsResponse<DeviceWithBaseline>> {
  return request<ItemsResponse<DeviceWithBaseline>>("GET", "/api/devices" + buildQuery(params), undefined, signal);
}

export function bindDevice(deviceId: string, inmateId: string | null): Promise<DeviceWithInmate> {
  return request<DeviceWithInmate>("PUT", "/api/devices/" + encodeURIComponent(deviceId) + "/bind", { inmate_id: inmateId });
}

/* ---------------- 设备基准线（查看 / 校准 / 删除） ---------------- */

export function fetchDeviceBaseline(deviceId: string, signal?: AbortSignal): Promise<DeviceBaselineDetail> {
  return request<DeviceBaselineDetail>(
    "GET",
    "/api/devices/" + encodeURIComponent(deviceId) + "/baseline",
    undefined,
    signal,
  );
}

export function fetchBaselineProfiles(signal?: AbortSignal): Promise<BaselineProfilesResponse> {
  return request<BaselineProfilesResponse>("GET", "/api/devices/baseline-profiles", undefined, signal);
}

/** 从 Demo 档案导入基线。 */
export function saveDeviceBaselineFromProfile(deviceId: string, profile: string): Promise<BaselineSaveResult> {
  return request<BaselineSaveResult>("PUT", "/api/devices/" + encodeURIComponent(deviceId) + "/baseline", {
    source: "profile",
    profile,
  });
}

/** 用 1~10 段 WAV（base64）现场校准基线。 */
export function saveDeviceBaselineFromWav(
  deviceId: string,
  files: BaselineWavFile[],
): Promise<BaselineSaveResult> {
  return request<BaselineSaveResult>("PUT", "/api/devices/" + encodeURIComponent(deviceId) + "/baseline", {
    source: "wav",
    files,
  });
}

export function deleteDeviceBaseline(deviceId: string): Promise<OkResponse> {
  return request<OkResponse>("DELETE", "/api/devices/" + encodeURIComponent(deviceId) + "/baseline");
}

/* ---------------- 管理端 CRUD（v2：真实业务逻辑） ---------------- */

export interface OkResponse {
  ok: boolean;
}

export interface StaffPayload {
  police_no: string;
  name: string;
  gender?: string | null;
  rank?: string | null;
  role?: string | null;
  phone?: string | null;
  status?: string;
  area_ids?: string[];
  primary_area_id?: string | null;
}

export function createStaff(payload: StaffPayload): Promise<StaffBrief> {
  return request<StaffBrief>("POST", "/api/staff", payload);
}

export function updateStaff(staffId: string, payload: StaffPayload): Promise<StaffBrief> {
  return request<StaffBrief>("PUT", "/api/staff/" + encodeURIComponent(staffId), payload);
}

export function deleteStaff(staffId: string): Promise<OkResponse> {
  return request<OkResponse>("DELETE", "/api/staff/" + encodeURIComponent(staffId));
}

export interface AreaPayload {
  code: string;
  name: string;
  building?: string | null;
  floor?: string | null;
  capacity?: number | null;
  description?: string | null;
}

export function createArea(payload: AreaPayload): Promise<AreaBrief> {
  return request<AreaBrief>("POST", "/api/areas", payload);
}

export function updateArea(areaId: string, payload: AreaPayload): Promise<AreaBrief> {
  return request<AreaBrief>("PUT", "/api/areas/" + encodeURIComponent(areaId), payload);
}

export function deleteArea(areaId: string): Promise<OkResponse> {
  return request<OkResponse>("DELETE", "/api/areas/" + encodeURIComponent(areaId));
}

export interface InmatePayload {
  inmate_no: string;
  name: string;
  gender?: string | null;
  birth_date?: string | null;
  crime?: string | null;
  sentence_start?: string | null;
  sentence_end?: string | null;
  area_id?: string | null;
  room?: string | null;
  bed?: string | null;
  risk_level?: string | null;
  status?: string;
}

export function createInmate(payload: InmatePayload): Promise<InmateWithDevices> {
  return request<InmateWithDevices>("POST", "/api/inmates", payload);
}

export function updateInmate(inmateId: string, payload: InmatePayload): Promise<InmateWithDevices> {
  return request<InmateWithDevices>("PUT", "/api/inmates/" + encodeURIComponent(inmateId), payload);
}

export function deleteInmate(inmateId: string): Promise<OkResponse> {
  return request<OkResponse>("DELETE", "/api/inmates/" + encodeURIComponent(inmateId));
}

export interface DevicePayload {
  device_sn: string;
  name?: string | null;
  ip_address: string;
  node_id?: string | null;
  area_id?: string | null;
  inmate_id?: string | null;
  location?: string | null;
  model?: string | null;
}

export interface DeviceSuggest {
  ip_address: string;
  device_sn: string;
  node_id: string;
  taken_ips: string[];
}

export function fetchDeviceSuggest(
  params: { area_id?: string | null; inmate_id?: string | null },
  signal?: AbortSignal,
): Promise<DeviceSuggest> {
  return request<DeviceSuggest>("GET", "/api/devices/suggest" + buildQuery(params), undefined, signal);
}

export function createDevice(payload: DevicePayload): Promise<DeviceWithInmate> {
  return request<DeviceWithInmate>("POST", "/api/devices", payload);
}

export function updateDevice(deviceId: string, payload: DevicePayload): Promise<DeviceWithInmate> {
  return request<DeviceWithInmate>("PUT", "/api/devices/" + encodeURIComponent(deviceId), payload);
}

export function deleteDevice(deviceId: string): Promise<OkResponse> {
  return request<OkResponse>("DELETE", "/api/devices/" + encodeURIComponent(deviceId));
}

/** 单台设备的主动探测结果：method=ping 表示 ICMP 可达；tcp 表示 ping 失败但端口可连。 */
export interface DeviceProbeItem {
  device_id: string;
  ip: string;
  online: boolean;
  method: "ping" | "tcp" | "none";
}

/** POST /api/devices/probe 响应：探测并回写 device.status 后的汇总。 */
export interface DeviceProbeResult {
  items: DeviceProbeItem[];
  total: number;
  online_count: number;
  offline_count: number;
  elapsed_ms: number;
  probed_at: number;
}

/** 主动探测全部设备真实在线状态（ping + TCP 兜底；仅 root / leader 可调用）。 */
export function probeDevices(): Promise<DeviceProbeResult> {
  return request<DeviceProbeResult>("POST", "/api/devices/probe");
}

/* ---------------- 实时偏离监测 ---------------- */

/** 后端返回的三种展示标签（不做情绪分类，只表示相对个人基线的方向）。 */
export type LiveLabel = "亢奋" | "低落" | "正常";

export interface LiveTopFeature {
  name: string;
  z: number;
  direction: "up" | "down";
}

/**
 * /live 链路里设备节点的可选参数（后端契约见 docs/emotion-baseline-integration.md）：
 * - nodeKey：设备节点标识，优先 device.node_id，其次 ip_address / device_id；
 * - inmateId：设备当前绑定的罪犯 id，仅校准保存基线时写入记录。
 */
export interface LiveTarget {
  nodeKey?: string;
  inmateId?: string | null;
}

/** 已持久化到 emotion_store 的设备基线记录（GET /api/emotion/live/baselines 单项）。 */
export interface LiveStoredRecord {
  key: string;
  node_id: string | null;
  inmate_id: string | null;
  sample_count: number;
  quality: string;
  created_at: number | null;
  updated_at: number | null;
}

export interface LiveBaselineListResponse {
  items: LiveStoredRecord[];
  total: number;
}

export interface LiveStatusResponse {
  session_id: string;
  exists: boolean;
  sample_count: number;
  need: number;
  ready: boolean;
  quality: string;
  target: number;
  threshold: number;
  max_sessions?: number;
  max_audio_bytes?: number;
  /** 回显请求里的设备节点（未传为 null）。 */
  node_key?: string | null;
  /** 该节点是否已有持久化基线（页面刷新 / 服务重启后仍可用）。 */
  stored_baseline?: boolean;
  /** 持久化基线记录（stored_baseline=false 时为 null）。 */
  stored_record?: LiveStoredRecord | null;
}

export interface LiveBaselineResponse {
  ready: boolean;
  sample_count: number;
  need: number;
  quality: string;
  accepted: boolean;
  target: number;
  threshold: number;
  message?: string;
  /** 第 5 段采满后是否已写入设备基线（node_key 必传）。 */
  saved?: boolean;
  key?: string | null;
  node_id?: string | null;
  inmate_id?: string | null;
  saved_at?: number | null;
  node_key?: string | null;
}

export interface LiveScoreResponse {
  ready: boolean;
  usable: boolean;
  reason?: string | null;
  deviation?: number | null;
  direction?: number | null;
  label?: LiveLabel | null;
  level?: string | null;
  hint?: string | null;
  top_features?: LiveTopFeature[];
  thresholds?: { warn: number; alarm: number } | null;
  threshold?: number;
  baseline_quality?: string | null;
  baseline_sample_count?: number | null;
  direction_label?: string | null;
  /** 本次打分的节点标识。 */
  node_key?: string | null;
  /** 基线来源：session=本次会话内存基线；store=按 node_key 从设备持久化基线加载。 */
  baseline_source?: "session" | "store" | null;
}

export function fetchLiveStatus(
  sessionId: string,
  target: LiveTarget = {},
  signal?: AbortSignal,
): Promise<LiveStatusResponse> {
  return request<LiveStatusResponse>(
    "GET",
    "/api/emotion/live/status" + buildQuery({ session_id: sessionId, node_key: target.nodeKey }),
    undefined,
    signal,
  );
}

export function postLiveBaseline(
  sessionId: string,
  audioBase64: string,
  target: LiveTarget = {},
): Promise<LiveBaselineResponse> {
  return request<LiveBaselineResponse>("POST", "/api/emotion/live/baseline", {
    session_id: sessionId,
    audio_base64: audioBase64,
    node_key: target.nodeKey,
    inmate_id: target.inmateId,
  });
}

export function postLiveScore(
  sessionId: string,
  audioBase64: string,
  target: LiveTarget = {},
): Promise<LiveScoreResponse> {
  return request<LiveScoreResponse>("POST", "/api/emotion/live/score", {
    session_id: sessionId,
    audio_base64: audioBase64,
    node_key: target.nodeKey,
  });
}

export function resetLiveSession(sessionId: string): Promise<{ ok: boolean; removed: boolean; session_id: string }> {
  return request<{ ok: boolean; removed: boolean; session_id: string }>(
    "DELETE",
    "/api/emotion/live/session/" + encodeURIComponent(sessionId),
  );
}

/** 列出已持久化的设备基线（可传 nodeKey 精确过滤）。 */
export function fetchLiveBaselines(
  params: { nodeKey?: string } = {},
  signal?: AbortSignal,
): Promise<LiveBaselineListResponse> {
  return request<LiveBaselineListResponse>(
    "GET",
    "/api/emotion/live/baselines" + buildQuery({ node_key: params.nodeKey }),
    undefined,
    signal,
  );
}

/** 删除某个节点已保存的基线文件（幂等：不存在也返回 removed=false）。 */
export function deleteLiveBaseline(
  key: string,
): Promise<{ ok: boolean; removed: boolean; key: string }> {
  return request<{ ok: boolean; removed: boolean; key: string }>(
    "DELETE",
    "/api/emotion/live/baseline/" + encodeURIComponent(key),
  );
}
/* ---------------- 演示案例（P5：只读案例回放） ---------------- */

/** 单条判级依据（后端由 risk_dir / chair_summary 生成，weight 为 0~1 展示权重）。 */
export interface DemoEvidence {
  factor: string;
  label: string;
  weight: number | null;
  detail: string;
}

/** context_refs 是 core.clues 的 JSONB，前端按"防御性渲染"处理，不约束具体键。 */
export type DemoContextRef = Record<string, unknown>;

/** GET /api/demo/cases 列表项。 */
export interface DemoCaseItem {
  clue_id: string;
  ts: number;
  level: number | null;
  risk_dir: string;
  risk_label: string;
  room: string | null;
  inmate_name: string | null;
  chair_summary: string;
  context_refs: DemoContextRef[];
  grade_status: string;
  demo: boolean;
  evidence: DemoEvidence[];
}

export interface DemoCasesResponse {
  items: DemoCaseItem[];
  total: number;
}

/** 演示案例列表（后台只读；limit 默认 50，后端上限 200）。 */
export function fetchDemoCases(limit = 50, signal?: AbortSignal): Promise<DemoCasesResponse> {
  return request<DemoCasesResponse>(
    "GET",
    "/api/demo/cases" + buildQuery({ limit: String(limit) }),
    undefined,
    signal,
  );
}

/* ---------------- 黑话规则（P5：只读语料） ---------------- */

export interface SlangFestivalCondition {
  name: string;
  offset_days?: number[] | null;
  [key: string]: unknown;
}

/** conditions 的已知键：月份 / 节日 / 时段 / 房间 / 同现 / 排除（其余键原样透传）。 */
export interface SlangConditions {
  months?: number[];
  festivals?: Array<SlangFestivalCondition | string>;
  time_windows?: string[];
  rooms?: string[];
  required_context?: string[];
  exclude_context?: string[];
  [key: string]: unknown;
}

export interface SlangTerm {
  id: string;
  term: string;
  aliases: string[];
  category: string;
  severity: string;
  weight: number | null;
  conditions: SlangConditions;
  season_note: string;
  source: string;
  enabled: boolean;
}

/** GET /api/rules/slang 响应；文件缺失/损坏时 terms 为空、warnings 说明原因。 */
export interface SlangRulesResponse {
  path: string;
  updated_at: string | null;
  festivals: Record<string, string[]>;
  terms: SlangTerm[];
  warnings: string[];
}

/** 黑话规则只读列表（语料文件缺失/损坏时后端降级返回 warnings，不会 5xx）。 */
export function fetchSlangRules(signal?: AbortSignal): Promise<SlangRulesResponse> {
  return request<SlangRulesResponse>("GET", "/api/rules/slang", undefined, signal);
}
