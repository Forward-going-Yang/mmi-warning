/**
 * 8501 管理模块（狱警 / 监区 / 监室 / 犯人 / 设备兜底）的接口封装。
 *
 * 契约见 .deploy/REDESIGN_CONTRACT.md §A：
 * - public.cell：GET/POST /api/cells、PUT/DELETE /api/cells/{id}（有犯人 409 E_CELL_NOT_EMPTY）；
 * - inmate 新增 cell_id/cell_name，GET /api/inmates 支持 ?area_id=&cell_id=，POST/PUT 接受 cell_id；
 * - GET /api/staff 返回脱敏的 name/police_no/phone + masked（root 为 full，masked=false）。
 *
 * lib/portal.ts 的 request 未导出，这里按同一约定单独封装（401 清会话回登录页），
 * 组件不直接拼 URL；旧 portal.ts 不改动（避免与 shell 的追加冲突）。
 */
import { ApiError, apiDelete, apiGet, apiPost, apiPut } from "@wscf/shared";
import type {
  InmateWithDevices,
  RequestOptions,
  StaffBrief,
  StaffDetail,
} from "@wscf/shared";
import { clearSession, getToken } from "./auth";

export interface ItemsResponse<T> {
  items: T[];
  total?: number;
}

function buildQuery(params: Record<string, string | number | null | undefined>): string {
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

function handleUnauthorized(): void {
  clearSession();
  if (typeof window === "undefined") return;
  if (!window.location.pathname.startsWith("/login")) {
    window.location.replace("/login");
  }
}

async function request<T>(
  method: "GET" | "POST" | "PUT" | "DELETE",
  path: string,
  body?: unknown,
  signal?: AbortSignal,
): Promise<T> {
  const options: RequestOptions = { token: getToken(), signal };
  try {
    if (method === "GET") return await apiGet<T>(path, options);
    if (method === "POST") return await apiPost<T>(path, body, options);
    if (method === "DELETE") return await apiDelete<T>(path, options);
    return await apiPut<T>(path, body, options);
  } catch (error) {
    if (error instanceof ApiError && error.status === 401) handleUnauthorized();
    throw error;
  }
}

export interface OkResponse {
  ok: boolean;
}

/* ---------------- 狱警（后端脱敏视图） ---------------- */

/**
 * 狱警列表项：后端在非 root 角色下把 name/police_no/phone 换成脱敏值，
 * 并在 item 上带 masked=true；root 返回全量且 masked=false。
 * 顶层响应也可能带 masked（兼容两种返回），用 resolveStaffMasked 统一判断。
 */
export type StaffRecord = StaffBrief & { masked?: boolean };

/** 狱警详情：同样可能带 masked（兼容 dispatch 成详情对象的后端）。 */
export type StaffDetailRecord = StaffDetail & { masked?: boolean };

export interface StaffListResponse extends ItemsResponse<StaffRecord> {
  masked?: boolean;
}

/** 列表/详情是否处于脱敏视图：兼容 item 级与顶层 masked 两种返回。 */
export function resolveStaffMasked(
  payload: { masked?: boolean } | undefined,
  items: Array<{ masked?: boolean }> | undefined,
): boolean {
  if (payload?.masked === true) return true;
  return Boolean(items?.some((item) => item.masked === true));
}

export function fetchStaffList(q: string, signal?: AbortSignal): Promise<StaffListResponse> {
  return request<StaffListResponse>("GET", "/api/staff" + buildQuery({ q }), undefined, signal);
}

export function fetchStaffDetail(staffId: string, signal?: AbortSignal): Promise<StaffDetailRecord> {
  return request<StaffDetailRecord>(
    "GET",
    "/api/staff/" + encodeURIComponent(staffId),
    undefined,
    signal,
  );
}

/* ---------------- 监室 cell ---------------- */

/** GET /api/cells 列表项（后端另附 area_code/area_name/created_at，前端按需读取）。 */
export interface CellItem {
  cell_id: string;
  area_id: string;
  name: string;
  capacity: number | null;
  status: string;
  /** 当前该监室在押犯人数（后端统计）。 */
  inmate_count: number;
  area_code?: string | null;
  area_name?: string | null;
  created_at?: number | null;
}

export interface CellListResponse extends ItemsResponse<CellItem> {}

/** POST /api/cells 请求体。 */
export interface CellCreatePayload {
  area_id: string;
  name: string;
  capacity?: number | null;
  status?: string;
}

/** PUT /api/cells/{id} 支持部分字段。 */
export interface CellUpdatePayload {
  name?: string;
  capacity?: number | null;
  status?: string;
}

/** 监室状态下拉（后端不校验枚举，未知值按原样展示）。 */
export const CELL_STATUS_OPTIONS = [
  { value: "normal", label: "正常" },
  { value: "maintenance", label: "维护中" },
  { value: "disabled", label: "停用" },
];

export function cellStatusLabel(status: string | null | undefined): string {
  if (!status) return "正常";
  const hit = CELL_STATUS_OPTIONS.find((option) => option.value === status);
  return hit ? hit.label : status;
}

export function fetchCells(
  params: { area_id?: string | null } = {},
  signal?: AbortSignal,
): Promise<CellListResponse> {
  return request<CellListResponse>("GET", "/api/cells" + buildQuery(params), undefined, signal);
}

export function createCell(payload: CellCreatePayload): Promise<CellItem> {
  return request<CellItem>("POST", "/api/cells", payload);
}

export function updateCell(cellId: string, payload: CellUpdatePayload): Promise<CellItem> {
  return request<CellItem>("PUT", "/api/cells/" + encodeURIComponent(cellId), payload);
}

export function deleteCell(cellId: string): Promise<OkResponse> {
  return request<OkResponse>("DELETE", "/api/cells/" + encodeURIComponent(cellId));
}

/* ---------------- 犯人（带监室） ---------------- */

/**
 * 犯人行：在 InmateWithDevices 基础上补后端 v3 新增字段。
 * cell_name 为监室名（旧数据可能为 null，此时退回 room 文本）。
 */
export type InmateRecord = InmateWithDevices & {
  cell_id?: string | null;
  cell_name?: string | null;
};

export interface InmateListResponse extends ItemsResponse<InmateRecord> {}

/** POST/PUT /api/inmates 请求体：cell_id 存在时 area_id 由后端按监室推导。 */
export interface InmateSavePayload {
  inmate_no: string;
  name: string;
  gender?: string | null;
  birth_date?: string | null;
  crime?: string | null;
  sentence_start?: string | null;
  sentence_end?: string | null;
  area_id?: string | null;
  cell_id?: string | null;
  room?: string | null;
  bed?: string | null;
  risk_level?: string | null;
  status?: string;
}

export function fetchInmates(
  params: { q?: string; area_id?: string | null; cell_id?: string | null },
  signal?: AbortSignal,
): Promise<InmateListResponse> {
  return request<InmateListResponse>(
    "GET",
    "/api/inmates" + buildQuery(params),
    undefined,
    signal,
  );
}

export function createInmate(payload: InmateSavePayload): Promise<InmateRecord> {
  return request<InmateRecord>("POST", "/api/inmates", payload);
}

export function updateInmate(inmateId: string, payload: InmateSavePayload): Promise<InmateRecord> {
  return request<InmateRecord>("PUT", "/api/inmates/" + encodeURIComponent(inmateId), payload);
}
