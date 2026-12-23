/**
 * 大屏「板子录音」开关（8502，代理 /api/screen/recording，2026-12-20）。
 *
 * 背景：
 * - 8501 设备页的「板子录音」与 8502 大屏按钮复用同一套 board 控制（后端 recording）；
 * - 大屏按钮只停「当前选中监室/犯人」的板子，绝不控制边缘采集（不调 /api/screen/capture）；
 * - 只有服务端确认 available=true 且 state=on/off/mixed 才视为读到真实状态；
 *   available=false / error / HTTP 非 200 / 非 JSON 一律抛 ScreenRecordingError，
 *   调用方不得回填开关，只能显示错误（失败不得假切换）；
 * - POST 成功后以服务端回读的聚合状态为准（不是请求意图）。
 */

const STATUSES = ["on", "off", "mixed", "none", "unknown"] as const;
export type ScreenRecordingStatus = (typeof STATUSES)[number];

export interface ScreenRecordingScope {
  /** 当前选中监室（App.filters.cellId）。 */
  cellId?: string | null;
  /** 当前选中犯人（App.filters.inmateId）；后端优先按犯人 1:1 绑定设备过滤。 */
  inmateId?: string | null;
  /** 单台设备（联调用），页面按钮不传。 */
  deviceId?: string | null;
}

export interface ScreenRecordingBoard {
  deviceId: string | null;
  deviceSn: string | null;
  nodeId: string | null;
  ip: string | null;
  ok: boolean;
  recording: boolean | null;
  error: string | null;
}

export interface ScreenRecordingState {
  available: boolean;
  state: ScreenRecordingStatus;
  enabled: boolean | null;
  boards: ScreenRecordingBoard[];
  targets: number;
  error: string | null;
}

/** 读/写失败；message 可直接展示，state 为后端原样响应（可能 available=false）。 */
export class ScreenRecordingError extends Error {
  readonly state: ScreenRecordingState | null;

  constructor(message: string, state: ScreenRecordingState | null = null) {
    super(message);
    this.name = "ScreenRecordingError";
    this.state = state;
  }
}

/** 一次切换的结果：成功带服务端聚合状态，失败只带可展示错误（不返回可回填状态）。 */
export type ScreenRecordingResult =
  | { ok: true; state: ScreenRecordingState }
  | { ok: false; error: string };

type RecordingAction = "read" | "write";

const ACTION_PREFIX: Record<RecordingAction, string> = {
  read: "板子录音不可用",
  write: "板子录音操作未生效",
};

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function readText(value: unknown): string | null {
  if (typeof value !== "string") return null;
  const text = value.trim();
  return text ? text : null;
}

function readStatus(value: unknown): ScreenRecordingStatus | null {
  return typeof value === "string" && (STATUSES as readonly string[]).includes(value)
    ? (value as ScreenRecordingStatus)
    : null;
}

function parseBoard(value: unknown): ScreenRecordingBoard | null {
  if (!isRecord(value)) return null;
  return {
    deviceId: readText(value.device_id),
    deviceSn: readText(value.device_sn),
    nodeId: readText(value.node_id),
    ip: readText(value.ip),
    ok: value.ok === true,
    recording: typeof value.recording === "boolean" ? value.recording : null,
    error: readText(value.error),
  };
}

/** 归一 /api/screen/recording 的 JSON；结构不符（非对象/available 非布尔/state 非法）返回 null。 */
export function parseScreenRecordingState(value: unknown): ScreenRecordingState | null {
  if (!isRecord(value) || typeof value.available !== "boolean") return null;
  const status = readStatus(value.state);
  if (status === null) return null;
  const boardsRaw = Array.isArray(value.boards) ? value.boards : [];
  const boards = boardsRaw
    .map(parseBoard)
    .filter((item): item is ScreenRecordingBoard => item !== null);
  return {
    available: value.available,
    state: status,
    enabled: typeof value.enabled === "boolean" ? value.enabled : null,
    boards,
    targets: typeof value.targets === "number" && Number.isFinite(value.targets) ? value.targets : boards.length,
    error: readText(value.error),
  };
}

function scopeQuery(scope: ScreenRecordingScope): string {
  const params = new URLSearchParams();
  if (scope.cellId) params.set("cell_id", scope.cellId);
  if (scope.inmateId) params.set("inmate_id", scope.inmateId);
  if (scope.deviceId) params.set("device_id", scope.deviceId);
  const query = params.toString();
  return query ? "?" + query : "";
}

function scopeBody(scope: ScreenRecordingScope): Record<string, string> {
  const body: Record<string, string> = {};
  if (scope.cellId) body.cell_id = scope.cellId;
  if (scope.inmateId) body.inmate_id = scope.inmateId;
  if (scope.deviceId) body.device_id = scope.deviceId;
  return body;
}

function recordingFailure(action: RecordingAction, detail: string, state: ScreenRecordingState | null): ScreenRecordingError {
  return new ScreenRecordingError(ACTION_PREFIX[action] + "：" + detail, state);
}

/** 只有服务端确认可用、无 error 且 state 为 on/off/mixed 才返回状态；否则抛错。 */
function assertSucceeded(state: ScreenRecordingState | null, action: RecordingAction): ScreenRecordingState {
  if (state === null) throw recordingFailure(action, "响应格式异常", null);
  if (state.available !== true) throw recordingFailure(action, state.error || "板子录音不可用", state);
  if (state.state === "unknown" || state.state === "none") {
    throw recordingFailure(action, state.error || "板子状态未知", state);
  }
  if (state.error !== null) throw recordingFailure(action, state.error, state);
  return state;
}

async function readResponse(response: Response, action: RecordingAction): Promise<ScreenRecordingState> {
  let payload: unknown;
  try {
    payload = (await response.json()) as unknown;
  } catch {
    throw recordingFailure(action, "HTTP " + response.status + " 响应不是 JSON", null);
  }
  const state = parseScreenRecordingState(payload);
  if (!response.ok) throw recordingFailure(action, state?.error || "HTTP " + response.status, state);
  return assertSucceeded(state, action);
}

/** GET 当前范围的板子录音真实状态；失败抛错（不得更新 UI 开关）。 */
export async function fetchScreenRecording(scope: ScreenRecordingScope, signal?: AbortSignal): Promise<ScreenRecordingState> {
  const response = await fetch("/api/screen/recording" + scopeQuery(scope), { signal, cache: "no-store" });
  return readResponse(response, "read");
}

/** POST 切换当前范围的板子录音；返回的是服务端回读的聚合状态。 */
export async function setScreenRecording(enabled: boolean, scope: ScreenRecordingScope): Promise<ScreenRecordingState> {
  const response = await fetch("/api/screen/recording", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ enabled, ...scopeBody(scope) }),
  });
  return readResponse(response, "write");
}

/** 把任意错误映射成可直接展示的板子录音错误文案。 */
export function screenRecordingErrorMessage(error: unknown): string {
  if (error instanceof ScreenRecordingError) return error.message;
  if (error instanceof Error && error.name === "AbortError") return "板子录音请求已取消";
  if (error instanceof Error && error.message) return "无法连接板子录音接口：" + error.message;
  return "无法连接板子录音接口";
}

/** 点击板子录音按钮的一次尝试：失败时只返回错误，绝不返回可回填的开关状态。 */
export async function toggleScreenRecordingRemote(
  enabled: boolean,
  scope: ScreenRecordingScope,
): Promise<ScreenRecordingResult> {
  try {
    return { ok: true, state: await setScreenRecording(enabled, scope) };
  } catch (error) {
    return { ok: false, error: screenRecordingErrorMessage(error) };
  }
}

/** 按钮下一次点击的方向：off -> 启动；on/mixed -> 暂停（部分录音时全部暂停）。 */
export function nextRecordingEnabled(state: ScreenRecordingState | null): boolean {
  return state !== null && state.available === true && state.state === "off";
}

export type ScreenRecordingButtonStatus = ScreenRecordingStatus | "disabled";

export interface ScreenRecordingButtonView {
  label: string;
  title: string;
  disabled: boolean;
  active: boolean;
  status: ScreenRecordingButtonStatus;
  /** 8502 极简：离线不再展示技术长文案，恒为 null（保留字段兼容旧调用）。 */
  hint: string | null;
}

/**
 * 按钮展示口径（纯函数，单测锁定）：
 * - 仅选中犯人时按钮才渲染（MessageStream 负责）；无选中/离线/读取失败一律
 *   `status="disabled"` + label="离线" + 禁用，不显示技术错误长文案；
 * - 成功读到真实状态才显示 on/off/mixed 文案，失败不伪造 on/off；
 * - 请求处理中显示「处理中…」并禁用。
 */
export function screenRecordingButtonView(args: {
  hasSelection: boolean;
  busy: boolean;
  state: ScreenRecordingState | null;
  error: string | null;
}): ScreenRecordingButtonView {
  const { hasSelection, busy, state } = args;
  if (!hasSelection) {
    return {
      label: "离线",
      title: "请先选择犯人",
      disabled: true,
      active: false,
      status: "disabled",
      hint: null,
    };
  }
  const known =
    state !== null &&
    state.available === true &&
    state.error === null &&
    state.state !== "unknown" &&
    state.state !== "none";
  const status: ScreenRecordingButtonStatus = known ? state.state : "disabled";
  const active = known && (state.state === "on" || state.state === "mixed");
  if (busy) {
    return {
      label: "处理中…",
      title: "正在切换当前犯人的板子录音…",
      disabled: true,
      active,
      status: known ? state.state : "unknown",
      hint: null,
    };
  }
  if (!known) {
    // 离线/不可达/读取失败：只显示“离线”且禁用；error 不上屏（不展示技术长文案）。
    return {
      label: "离线",
      title: "板子离线：暂时无法读取板子状态",
      disabled: true,
      active: false,
      status: "disabled",
      hint: null,
    };
  }
  if (state.state === "on") {
    return { label: "板子录音中", title: "当前犯人的板子正在录音，点击暂停", disabled: false, active: true, status: "on", hint: null };
  }
  if (state.state === "mixed") {
    return { label: "部分录音中", title: "当前范围部分板子在录音，点击全部暂停", disabled: false, active: true, status: "mixed", hint: null };
  }
  return { label: "声音启动", title: "点击启动当前犯人的板子录音", disabled: false, active: false, status: "off", hint: null };
}
