import { ApiError } from "@wscf/shared";

/** 把接口异常整理成大屏可展示的一句话（不重复拼 HTTP 状态码）。 */
export function describeApiError(err: unknown): string {
  if (err instanceof ApiError) {
    if (!err.status || /HTTP\s*\d+/i.test(err.message)) return err.message;
    return err.message + "（HTTP " + err.status + "）";
  }
  if (err instanceof Error) return err.message || err.name;
  return String(err);
}
