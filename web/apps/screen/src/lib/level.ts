import type { Level } from "@wscf/shared";

/**
 * 防御性解析消息 / 犯人卡 / 线索的等级。
 *
 * portal-ingest 把正常转写的 message.level 置为 NULL（正常消息白字、不显示等级徽标），
 * 只有偏离转写或线索才带 1/2/3。接口类型允许 null，但历史数据或脏数据可能给出
 * "3"、0、"" 之类的值：这里统一收口为 1 | 2 | 3 | null，避免出现 Lnull / 空徽标，
 * 也避免 LEVEL_META[undefined] 直接崩溃。
 */
export function parseLevel(value: unknown): Level | null {
  const numeric =
    typeof value === "number"
      ? value
      : typeof value === "string" && value.trim() !== ""
        ? Number(value)
        : Number.NaN;
  return numeric === 1 || numeric === 2 || numeric === 3 ? (numeric as Level) : null;
}
