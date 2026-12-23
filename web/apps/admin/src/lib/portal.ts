import { ApiError, apiDelete, apiGet, apiPost, apiPut } from "@wscf/shared";
import type {
  AreaBrief,
  AreaDetail,
  ControlGroupId,
  DeviceWithInmate,
  HealthStatus,
  InmateWithDevices,
  LoginResult,
  MessageItem,
  ModelControlJob,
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

/** 实时控制：启动一组服务（POST 返回 202 + running job，需轮询 job 状态直到终态）。 */
export function startModelGroup(group: ControlGroupId): Promise<ModelControlJob> {
  return request<ModelControlJob>("POST", "/api/models/control/groups/" + group + "/up");
}

/** 实时控制：关闭一组服务（后端调用现成 -down 脚本）。 */
export function stopModelGroup(group: ControlGroupId): Promise<ModelControlJob> {
  return request<ModelControlJob>("POST", "/api/models/control/groups/" + group + "/down");
}

/** 实时控制：查询 job 状态（running 时每 600ms 轮询，output_tail 实时增长）。 */
export function fetchModelControlJob(jobId: string, signal?: AbortSignal): Promise<ModelControlJob> {
  return request<ModelControlJob>(
    "GET",
    "/api/models/control/jobs/" + encodeURIComponent(jobId),
    undefined,
    signal,
  );
}

/** 实时控制：现场 flag 文件解锁状态（页面每 2s 轮询；源码常量只作构建默认值）。 */
export function fetchControlUnlock(signal?: AbortSignal): Promise<{ enabled: boolean }> {
  return request<{ enabled: boolean }>("GET", "/api/models/control/unlock", undefined, signal);
}

/** SPA 构建指纹（F-001 §6.8）：前端每 30s 比对 token，变化后 reload（任务中延后、?demo=1 只提示）。 */
export interface AppBuildInfo {
  token: string | null;
  size: number | null;
  mtime: number | null;
  error?: string | null;
}

export function fetchAppBuild(signal?: AbortSignal): Promise<AppBuildInfo> {
  return request<AppBuildInfo>("GET", "/api/app/build", undefined, signal);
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
  params: { q?: string; area_id?: string | null; cell_id?: string | null },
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
  /** 设备所在监室（床位级设备；前端由 监区→监室→床位 级联带出）。 */
  cell_id?: string | null;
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

/* ---------------- 8501 ⇄ 8502 大屏切换（shell） ---------------- */

/** 后台（管理端）默认端口。 */
export const ADMIN_PORT = 8501;
/** 大屏默认端口。 */
export const SCREEN_PORT = 8502;

export interface PortalSwitchTarget {
  /** 目标端口。 */
  port: number;
  /** 来源端，写进 ?from=，供目标端展示返回路径。 */
  from: "8501" | "8502";
}

/**
 * 当前入口端口 → 对端端口映射。
 * 生产（8501/8502）、本地 preview（8081/8082）、vite dev（5173/5174）都要能互相跳，
 * 否则用 8081 打开后台时会拼出 localhost:8502 → 拒绝访问。
 */
const PORT_SWITCH: Record<string, { screen: number; admin: number }> = {
  "8501": { screen: 8502, admin: 8501 },
  "8502": { screen: 8502, admin: 8501 },
  "8081": { screen: 8082, admin: 8081 },
  "8082": { screen: 8082, admin: 8081 },
  "5173": { screen: 5174, admin: 5173 },
  "5174": { screen: 5174, admin: 5173 },
};

function currentPort(): string {
  if (typeof window === "undefined") return "";
  return window.location.port || (window.location.protocol === "https:" ? "443" : "80");
}

/** 环境变量覆盖（SSH 隧道/反向代理等端口不在映射表时用）。 */
function envOrigin(key: "VITE_SCREEN_ORIGIN" | "VITE_ADMIN_ORIGIN"): string {
  try {
    const env = (import.meta as { env?: Record<string, string | undefined> }).env;
    return (env && env[key]) || "";
  } catch {
    return "";
  }
}

/**
 * 生成同标签页切换地址：<当前协议>://<当前 host>:<对端端口>/?from=<from>。
 *
 * 端口按 PORT_SWITCH 映射（8501↔8502、8081↔8082、5173↔5174）；
 * 不在映射表时优先用 VITE_SCREEN_ORIGIN / VITE_ADMIN_ORIGIN，最后回退默认端口。
 * 无 window（构建期/SSR/单测）时回退 127.0.0.1；IPv6 字面量按 URL 规范加方括号。
 */
export function buildPortalSwitchUrl(target: PortalSwitchTarget): string {
  const fallbackHost = "127.0.0.1";
  const loc = typeof window === "undefined" ? null : window.location;
  const raw = (loc && loc.hostname) || fallbackHost;
  const host = raw.includes(":") && !raw.startsWith("[") ? "[" + raw + "]" : raw;
  const protocol = (loc && loc.protocol) || "http:";
  return protocol + "//" + host + ":" + target.port + "/?from=" + target.from;
}

/** 后台 → 大屏。 */
export function buildScreenSwitchUrl(): string {
  const override = envOrigin("VITE_SCREEN_ORIGIN");
  if (override) return override.replace(/\/$/, "") + "/?from=8501";
  const mapped = PORT_SWITCH[currentPort()];
  return buildPortalSwitchUrl({ port: mapped ? mapped.screen : SCREEN_PORT, from: "8501" });
}

/** 大屏 → 后台，供大屏端复用。 */
export function buildAdminSwitchUrl(): string {
  const override = envOrigin("VITE_ADMIN_ORIGIN");
  if (override) return override.replace(/\/$/, "") + "/?from=8502";
  const mapped = PORT_SWITCH[currentPort()];
  return buildPortalSwitchUrl({ port: mapped ? mapped.admin : ADMIN_PORT, from: "8502" });
}

/* ---------------- 服务拆分（8501 六开关 / 套餐 / 一致性） ---------------- */

/**
 * 服务运行态（合同 §5：`GET /api/services` 的 state 字段）。
 * starting / stopping 对应 systemd 的 activating / deactivating；探测失败或未安装为 unknown。
 */
export type ServiceState = "running" | "stopped" | "starting" | "stopping" | "failed" | "unknown";

/**
 * `GET /api/services` 单项（字段严格按合同 §5，`plan/服务拆分-接口合同-2026-12-16.md` §5）。
 * port 为 null 表示注册表未配置端口；backend 仅 llm/asr/emotion/vector 有意义（cuda/hygon/ascend/cpu）。
 */
export interface ServiceInfo {
  id: string;
  state: ServiceState;
  host: string;
  port: number | null;
  healthy: boolean;
  backend: string | null;
  requires: string[];
  always_on: boolean;
}

/** `POST /api/services/{id}/start|stop` 的 202 响应：异步 job，只保证 job_id（其余为兼容可选字段）。 */
export interface ServiceControlAccepted {
  job_id: string;
  service?: string;
  action?: "start" | "stop";
  state?: string;
}

/** 套餐档位（合同 §5：small 小监狱 / standard 标准 / big 大监狱 / custom 自定义）。 */
export type ServicePreset = "small" | "standard" | "big" | "custom";

/** `POST /api/services/preset` 请求体（只写期望状态，不启停）。 */
export interface ServicePresetPayload {
  preset: ServicePreset;
  services: string[];
}

/** `POST /api/services/preset` 响应：回显套餐与期望服务列表，**不代表已启停**（合同 §5 + 需求 §3）。 */
export interface ServicePresetResult {
  ok?: boolean;
  preset?: ServicePreset;
  expected?: string[];
  /** AI-1 实际响应（build/ai1-spec/INTERFACE.md §6.1）：期望上线 / 期望关闭的 id 列表。 */
  on?: string[];
  off?: string[];
  file?: string;
}

/** `GET /api/services/consistency`：期望（service_expected.yaml）与实际状态差异（合同 §5）。 */
export interface ServicesConsistency {
  expected: string[];
  actual: string[];
}

/**
 * 服务列表与状态（合同 §5，8501 六开关的数据源）。
 *
 * 先按 mock JSON 开发（AI-5 任务书 §2「先用 mock JSON 开发」）；AI-1 的
 * `app/portal/api/services.py` 上线后本 client 即直连，无需改动 UI。
 * 页面按 2s 轮询，切页/卸载时用同一个 AbortSignal 取消在途请求。
 */
export function fetchServices(signal?: AbortSignal): Promise<ServiceInfo[]> {
  return request<ServiceInfo[]>("GET", "/api/services", undefined, signal);
}

/** 模型卡片子行（7B 主判 / 4B 复核），来自 `GET /api/services/models`，真实探测 /v1/models。 */
export interface ModelCardInfo {
  id: string;
  service: string;
  name: string;
  role: string;
  host: string;
  port: number;
  model: string;
  healthy: boolean;
  error: string;
}

/** 语义卡片的模型子行；不是独立服务，不参与启停。 */
export function fetchModelCards(signal?: AbortSignal): Promise<ModelCardInfo[]> {
  return request<ModelCardInfo[]>("GET", "/api/services/models", undefined, signal);
}

/**
 * 启动单个服务：`POST /api/services/{id}/start` → 202 + {job_id}。
 * 接口本身不等待 job 结束；always_on 服务由后端以 409（E_SERVICE_ALWAYS_ON）拒绝。
 */
export function startService(serviceId: string): Promise<ServiceControlAccepted> {
  return request<ServiceControlAccepted>("POST", "/api/services/" + encodeURIComponent(serviceId) + "/start");
}

/** 关闭单个服务：`POST /api/services/{id}/stop`，响应同 startService；常开服务不可关（UI 灰置）。 */
export function stopService(serviceId: string): Promise<ServiceControlAccepted> {
  return request<ServiceControlAccepted>("POST", "/api/services/" + encodeURIComponent(serviceId) + "/stop");
}

/**
 * 应用套餐：`POST /api/services/preset` body {preset, services}。
 * 只写期望状态（config/service_expected.yaml）并回显 expected，**不启动/停止任何服务**（合同 §5 + 需求 §3）。
 */
export function applyPreset(preset: ServicePreset, services: string[]): Promise<ServicePresetResult> {
  const payload: ServicePresetPayload = { preset, services };
  return request<ServicePresetResult>("POST", "/api/services/preset", payload);
}

/** 期望状态 vs 实际状态（合同 §5，供六开关页一致性提示；建议 30s 轮询一次）。 */
export function fetchServicesConsistency(signal?: AbortSignal): Promise<ServicesConsistency> {
  return request<ServicesConsistency>("GET", "/api/services/consistency", undefined, signal);
}

/**
 * 启停 job 快照（AI-1 `GET /api/services/jobs/{job_id}`，INTERFACE.md §1.9 / §6.1）：
 * 命令终端用它展示真实 systemctl 输出；旧后端没有该端点时页面自动退回状态轮询。
 */
export interface ServiceJob {
  job_id: string;
  action: "start" | "stop" | string;
  services: string[];
  state: "queued" | "running" | "succeeded" | "failed" | string;
  started_at: number;
  finished_at: number | null;
  output: string[];
  error: string | null;
}

/** 查询启停 job（600ms 轮询 output 增量，供命令终端跟随真实脚本输出）。 */
export function fetchServiceJob(jobId: string, signal?: AbortSignal): Promise<ServiceJob> {
  return request<ServiceJob>("GET", "/api/services/jobs/" + encodeURIComponent(jobId), undefined, signal);
}
