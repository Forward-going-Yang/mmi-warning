/** 极简 API 客户端：portal 后端所有接口都返回裸 JSON，错误为 {error:{code,message}}。 */

export class ApiError extends Error {
  status: number;
  code: string;

  constructor(message: string, status = 0, code = "E_API") {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
  }
}

export interface RequestOptions {
  baseUrl?: string;
  token?: string | null;
  signal?: AbortSignal;
}

function buildHeaders(opts: RequestOptions, withBody: boolean): HeadersInit {
  const headers: Record<string, string> = { Accept: "application/json" };
  if (withBody) headers["Content-Type"] = "application/json";
  if (opts.token) headers["Authorization"] = "Bearer " + opts.token;
  return headers;
}

async function parseResponse<T>(res: Response): Promise<T> {
  const text = await res.text();
  let payload: unknown = null;
  if (text) {
    try {
      payload = JSON.parse(text);
    } catch {
      payload = text;
    }
  }
  if (!res.ok) {
    const obj = (payload || {}) as { error?: { code?: string; message?: string }; detail?: string };
    const message =
      obj.error?.message || obj.detail || (typeof payload === "string" ? payload : "") || "请求失败 HTTP " + res.status;
    throw new ApiError(message, res.status, obj.error?.code || "E_HTTP");
  }
  return payload as T;
}

export async function apiGet<T>(path: string, opts: RequestOptions = {}): Promise<T> {
  const res = await fetch((opts.baseUrl || "") + path, {
    method: "GET",
    headers: buildHeaders(opts, false),
    signal: opts.signal,
  });
  return parseResponse<T>(res);
}

export async function apiPost<T>(path: string, body: unknown, opts: RequestOptions = {}): Promise<T> {
  const res = await fetch((opts.baseUrl || "") + path, {
    method: "POST",
    headers: buildHeaders(opts, true),
    body: JSON.stringify(body ?? {}),
    signal: opts.signal,
  });
  return parseResponse<T>(res);
}

export async function apiPut<T>(path: string, body: unknown, opts: RequestOptions = {}): Promise<T> {
  const res = await fetch((opts.baseUrl || "") + path, {
    method: "PUT",
    headers: buildHeaders(opts, true),
    body: JSON.stringify(body ?? {}),
    signal: opts.signal,
  });
  return parseResponse<T>(res);
}

export async function apiDelete<T>(path: string, opts: RequestOptions = {}): Promise<T> {
  const res = await fetch((opts.baseUrl || "") + path, {
    method: "DELETE",
    headers: buildHeaders(opts, false),
    signal: opts.signal,
  });
  return parseResponse<T>(res);
}

export interface EtagResult<T> {
  data: T | null;
  etag: string | null;
  notModified: boolean;
}

/** 带 ETag 协商缓存的 GET：304 时 data 为 null。 */
export async function apiGetWithEtag<T>(
  path: string,
  etag: string | null,
  opts: RequestOptions = {},
): Promise<EtagResult<T>> {
  const headers = buildHeaders(opts, false) as Record<string, string>;
  if (etag) headers["If-None-Match"] = etag;
  const res = await fetch((opts.baseUrl || "") + path, { method: "GET", headers, signal: opts.signal });
  if (res.status === 304) return { data: null, etag, notModified: true };
  const data = await parseResponse<T>(res);
  return { data, etag: res.headers.get("ETag"), notModified: false };
}

const WEEKDAYS = ["周日", "周一", "周二", "周三", "周四", "周五", "周六"];

function pad2(n: number): string {
  return n < 10 ? "0" + n : String(n);
}

/** 毫秒时间戳 → "2026-12-02 12:03:45"（本地时区，24 小时制）。 */
export function formatTs(ts: number | null | undefined, withDate = true): string {
  if (!ts) return "-";
  const d = new Date(Number(ts));
  const time = pad2(d.getHours()) + ":" + pad2(d.getMinutes()) + ":" + pad2(d.getSeconds());
  if (!withDate) return time;
  return d.getFullYear() + "-" + pad2(d.getMonth() + 1) + "-" + pad2(d.getDate()) + " " + time;
}

/** 时钟用：返回日期、时间、星期几。 */
export function clockParts(input: Date = new Date()): { date: string; time: string; weekday: string } {
  const d = input;
  const date = d.getFullYear() + "-" + pad2(d.getMonth() + 1) + "-" + pad2(d.getDate());
  const time = pad2(d.getHours()) + ":" + pad2(d.getMinutes()) + ":" + pad2(d.getSeconds());
  return { date, time, weekday: WEEKDAYS[d.getDay()] };
}

/** 相对时间：刚刚 / N 分钟前 / N 小时前 / 日期。 */
export function relativeTs(ts: number | null | undefined): string {
  if (!ts) return "-";
  const diff = Date.now() - Number(ts);
  if (diff < 60_000) return "刚刚";
  if (diff < 3_600_000) return Math.floor(diff / 60_000) + " 分钟前";
  if (diff < 86_400_000) return Math.floor(diff / 3_600_000) + " 小时前";
  return formatTs(ts, true).slice(0, 10);
}