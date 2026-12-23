import { DEVICE_TYPE_LABELS, LEVEL_META, RISK_META, STAFF_ROLE_LABELS } from "@wscf/shared";
import type { Level } from "@wscf/shared";

export function staffRoleLabel(role: string | null | undefined): string {
  if (!role) return "-";
  return STAFF_ROLE_LABELS[role] ?? role;
}

export function deviceTypeLabel(type: string | null | undefined): string {
  if (!type) return "-";
  return DEVICE_TYPE_LABELS[type] ?? type;
}

export function riskMeta(level: string | null | undefined): { label: string; color: string } | null {
  if (!level) return null;
  return RISK_META[level] ?? { label: level, color: "#8ea0b8" };
}

export function genderLabel(gender: string | null | undefined): string {
  if (!gender) return "-";
  if (gender === "male" || gender === "男" || gender === "M" || gender === "m") return "男";
  if (gender === "female" || gender === "女" || gender === "F" || gender === "f") return "女";
  return gender;
}

export function deviceStatusLabel(status: string | null | undefined): string {
  switch (status) {
    case "online":
      return "在线";
    case "offline":
      return "离线";
    case "maintenance":
      return "维护中";
    default:
      return status || "-";
  }
}

export function levelMeta(level: Level | null | undefined) {
  if (level !== 1 && level !== 2 && level !== 3) return null;
  return LEVEL_META[level];
}

/* ---------------- 偏离三态（相对个人正常基线） ---------------- */

/** 与后端 message.emotion 契约一致：只承认「亢奋 / 低落 / 正常」三态。 */
export type DeviationLabel = "亢奋" | "低落" | "正常" | "未评估";

export interface DeviationMeta {
  key: "high" | "low" | "normal" | "unassessed";
  label: DeviationLabel;
  color: string;
  bg: string;
  border: string;
  hint: string;
}

const DEVIATION_META: Record<string, Omit<DeviationMeta, "label">> = {
  亢奋: {
    key: "high",
    color: "#ff7a45",
    bg: "rgba(255, 122, 69, 0.12)",
    border: "rgba(255, 122, 69, 0.42)",
    hint: "相对个人正常水平偏高，可能亢奋（仅供参考，需人工复核）",
  },
  低落: {
    key: "low",
    color: "#3f8cff",
    bg: "rgba(63, 140, 255, 0.12)",
    border: "rgba(63, 140, 255, 0.42)",
    hint: "相对个人正常水平偏低，可能低落 / 抑制（仅供参考，需人工复核）",
  },
  正常: {
    key: "normal",
    color: "#2fbf8f",
    bg: "rgba(47, 191, 143, 0.1)",
    border: "rgba(47, 191, 143, 0.35)",
    hint: "接近个人正常水平（仅供参考，需人工复核）",
  },
};

/** emotion 三态 → 展示元信息；空值或旧 emotion2vec 英文标签一律返回 null（不展示）。 */
export function deviationMeta(emotion: string | null | undefined): DeviationMeta | null {
  const label = (emotion || "").trim();
  const meta = DEVIATION_META[label];
  if (!meta) return null;
  return { ...meta, label: label as DeviationLabel };
}

/** 偏离分数展示：保留 1 位小数（契约示例「偏离·亢奋 7.9」）；非法值返回空串。 */
export function deviationScoreText(score: number | null | undefined): string {
  if (typeof score !== "number" || !Number.isFinite(score)) return "";
  return score.toFixed(1);
}

export function formatUptime(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined || Number.isNaN(seconds)) return "-";
  const total = Math.floor(seconds);
  const days = Math.floor(total / 86400);
  const hours = Math.floor((total % 86400) / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  if (days > 0) return days + " 天 " + hours + " 小时";
  if (hours > 0) return hours + " 小时 " + minutes + " 分";
  if (minutes > 0) return minutes + " 分钟";
  return total + " 秒";
}

export function sentenceText(start: string | null | undefined, end: string | null | undefined): string {
  if (!start && !end) return "-";
  return (start || "?") + " ~ " + (end || "?");
}

export function joinRoom(room: string | null | undefined, bed: string | null | undefined): string {
  const parts = [room, bed].filter((item): item is string => Boolean(item));
  return parts.length > 0 ? parts.join(" · ") : "-";
}

/** 基线质量三档（与后端 baseline_quality / quality 驼峰取值一致）：ok 良好 / insufficient 样本不足 / 空 未建立。 */
export function qualityLabel(quality: string | null | undefined): string {
  switch (quality) {
    case "ok":
      return "良好";
    case "insufficient":
      return "样本不足";
    case "":
    case "empty":
      return "未建立";
    case "good":
      return "良好";
    default:
      return quality || "未建立";
  }
}

/** 手机号脱敏：138****0101；非 11 位手机号原样返回。 */
export function maskPhone(phone: string | null | undefined): string {
  if (!phone) return "-";
  const digits = phone.replace(/\D/g, "");
  if (digits.length === 11) return digits.slice(0, 3) + "****" + digits.slice(7);
  return phone;
}
