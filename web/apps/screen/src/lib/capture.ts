/** 大屏实时消息采集开关（代理边缘 ingest /admin/pause|resume）。
 *
 * 2026-12-19 采集按钮健壮性（W1）：
 * - 边缘不可达/操作未生效时，portal 仍返回 HTTP 200 + {available:false, error}；
 *   旧实现把这种“没有生效”的响应当成功回填，界面出现“假切换”；
 * - 现在只有服务端确认 available=true、无 error 且带 enabled 布尔值才视为成功，
 *   否则一律抛 CaptureError：调用方（MessageStream）不得更新开关状态，只显示错误；
 * - POST 成功后返回的是服务端回读的 /admin/state，即“成功以服务端状态为准”。
 */

export interface CaptureState {
  enabled: boolean | null;
  paused: boolean | null;
  available: boolean;
  error: string | null;
}

/** 采集读取/操作失败；message 可直接展示，state 为后端原样响应（可能 available=false）。 */
export class CaptureError extends Error {
  readonly state: CaptureState | null;

  constructor(message: string, state: CaptureState | null = null) {
    super(message);
    this.name = "CaptureError";
    this.state = state;
  }
}

/** 一次采集切换的结果：成功带服务端状态，失败只带可展示错误（不返回任何开关状态）。 */
export type CaptureResult =
  | { ok: true; state: CaptureState }
  | { ok: false; error: string };

type CaptureAction = "read" | "write";

const ACTION_PREFIX: Record<CaptureAction, string> = {
  read: "采集不可用",
  write: "采集操作未生效",
};

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null;
}

function captureFailure(action: CaptureAction, detail: string, state: CaptureState | null): CaptureError {
  return new CaptureError(ACTION_PREFIX[action] + "：" + detail, state);
}

/** 归一 /api/screen/capture 的 JSON；结构不符（非对象/available 非布尔）返回 null。 */
export function parseCaptureState(value: unknown): CaptureState | null {
  if (!isRecord(value) || typeof value.available !== "boolean") return null;
  const enabled = typeof value.enabled === "boolean" ? value.enabled : null;
  const paused = typeof value.paused === "boolean" ? value.paused : null;
  const error = typeof value.error === "string" && value.error.trim() ? value.error.trim() : null;
  return { enabled, paused, available: value.available, error };
}

/** 只有服务端确认可用、无 error 且带 enabled 布尔值才返回状态；否则抛 CaptureError。 */
function assertSucceeded(state: CaptureState | null, action: CaptureAction): CaptureState {
  if (state === null) throw captureFailure(action, "响应格式异常", null);
  if (state.available !== true) throw captureFailure(action, state.error || "边缘采集不可用", state);
  if (state.error !== null) throw captureFailure(action, state.error, state);
  if (state.enabled === null) throw captureFailure(action, "缺少采集状态", state);
  return state;
}

async function readCaptureResponse(response: Response, action: CaptureAction): Promise<CaptureState> {
  let payload: unknown;
  try {
    payload = (await response.json()) as unknown;
  } catch {
    throw captureFailure(action, "HTTP " + response.status + " 响应不是 JSON", null);
  }
  const state = parseCaptureState(payload);
  if (!response.ok) throw captureFailure(action, state?.error || "HTTP " + response.status, state);
  return assertSucceeded(state, action);
}

export async function fetchCapture(signal?: AbortSignal): Promise<CaptureState> {
  const response = await fetch("/api/screen/capture", { signal, cache: "no-store" });
  return readCaptureResponse(response, "read");
}

export async function setCapture(enabled: boolean): Promise<CaptureState> {
  const response = await fetch("/api/screen/capture", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ enabled }),
  });
  return readCaptureResponse(response, "write");
}

/** 把任意错误映射成可直接展示的采集错误文案。 */
export function captureErrorMessage(error: unknown): string {
  if (error instanceof CaptureError) return error.message;
  if (error instanceof Error && error.name === "AbortError") return "采集请求已取消";
  if (error instanceof Error && error.message) return "无法连接采集接口：" + error.message;
  return "无法连接采集接口";
}

/** 点击采集开关的一次尝试：失败时只返回错误，绝不返回可回填的开关状态。 */
export async function toggleCaptureRemote(enabled: boolean): Promise<CaptureResult> {
  try {
    return { ok: true, state: await setCapture(enabled) };
  } catch (error) {
    return { ok: false, error: captureErrorMessage(error) };
  }
}
