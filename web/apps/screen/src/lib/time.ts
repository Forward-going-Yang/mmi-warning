/**
 * 大屏消息时间格式（需求 R3）：本地时区展示。
 * 列表只到分钟（`2026-12-15 00:45`），悬停 title 到秒。
 *
 * 不复用 @wscf/shared 的 formatTs：这里对空值 / 非法时间戳严格返回 "-"，
 * 避免消息行（以及滚动锚定）被 NaN / Invalid Date 污染。
 */

function pad2(value: number): string {
  return value < 10 ? "0" + value : String(value);
}

/** 时间戳 -> Date；空值 / 非有限数字 / 非正数 / 非法日期统一返回 null。 */
function toMsgDate(ts: number | null | undefined): Date | null {
  if (typeof ts !== "number" || !Number.isFinite(ts) || ts <= 0) return null;
  const date = new Date(ts);
  return Number.isNaN(date.getTime()) ? null : date;
}

/** 消息时间：本地时区 "YYYY-MM-DD HH:MM"；无效/空返回 "-"（R3）。 */
export function formatMsgTime(ts: number | null | undefined): string {
  const date = toMsgDate(ts);
  if (!date) return "-";
  return (
    date.getFullYear() +
    "-" +
    pad2(date.getMonth() + 1) +
    "-" +
    pad2(date.getDate()) +
    " " +
    pad2(date.getHours()) +
    ":" +
    pad2(date.getMinutes())
  );
}

/** 消息时间完整版：本地时区 "YYYY-MM-DD HH:MM:SS"（悬停 title 用）。 */
export function formatMsgTimeTitle(ts: number | null | undefined): string {
  const date = toMsgDate(ts);
  if (!date) return "-";
  return formatMsgTime(ts) + ":" + pad2(date.getSeconds());
}

/** 时钟时间：本地时区 "HH:MM:SS"（极简线索卡时间用，无效/空返回 "-"）。 */
export function formatClockTime(ts: number | null | undefined): string {
  const date = toMsgDate(ts);
  if (!date) return "-";
  return pad2(date.getHours()) + ":" + pad2(date.getMinutes()) + ":" + pad2(date.getSeconds());
}
