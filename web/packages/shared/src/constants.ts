import type { Level, ModelStatus } from "./types";

/** 三档配色：L1 红 / L2 黄 / L3 绿（与 8080/demo 大屏一致）。 */
export const LEVEL_META: Record<Level, {
  label: string;
  zh: string;
  color: string;
  bg: string;
  border: string;
  weight: number;
}> = {
  1: { label: "L1", zh: "一级", color: "#e5544b", bg: "rgba(229,84,75,.14)", border: "rgba(229,84,75,.45)", weight: 800 },
  2: { label: "L2", zh: "二级", color: "#e8a33d", bg: "rgba(232,163,61,.13)", border: "rgba(232,163,61,.40)", weight: 800 },
  3: { label: "L3", zh: "三级", color: "#2fbf8f", bg: "rgba(47,191,143,.12)", border: "rgba(47,191,143,.35)", weight: 400 },
};

/** 大屏黑话标记色：玫红。 */
export const SLANG_COLOR = "#ff4d8f";

export const RISK_META: Record<string, { label: string; color: string }> = {
  high: { label: "高风险", color: "#e5544b" },
  medium: { label: "中风险", color: "#e8a33d" },
  low: { label: "低风险", color: "#2fbf8f" },
};

export const CATEGORY_LABELS: Record<string, string> = {
  suicide: "自杀风险",
  assault: "暴力冲突",
  self_harm: "自伤风险",
  emotion: "情绪异动",
  keyword: "言语关键词",
  context: "语境留档",
  other: "其他",
};

export const STAFF_ROLE_LABELS: Record<string, string> = {
  root: "系统管理员",
  leader: "带班领导",
  officer: "民警",
  duty_officer: "值班民警",
  shift_leader: "带班领导",
  command_center: "指挥中心",
  medical: "医护岗",
  maintenance: "设备维护岗",
  instructor: "教导员",
  deputy: "副监区长",
};

export const DEVICE_TYPE_LABELS: Record<string, string> = {
  microphone: "拾音终端",
  wristband: "智能手环",
  mattress: "床垫传感器",
  camera: "摄像头",
  gateway: "网关",
};

export const MODEL_STATUS_META: Record<ModelStatus, { zh: string; color: string }> = {
  online: { zh: "运行中", color: "#2fbf8f" },
  degraded: { zh: "部分就绪", color: "#e8a33d" },
  offline: { zh: "未上线", color: "#e5544b" },
  unknown: { zh: "未知", color: "#8ea0b8" },
};

/** 大屏暗色主题基础色（与 8080/demo 同一套）。 */
export const THEME = {
  bg: "#0a0e16",
  panel: "#131b28",
  panel2: "#182333",
  line: "#243247",
  text: "#e9eff8",
  muted: "#8ea0b8",
  blue: "#3f8cff",
  red: "#e5544b",
  amber: "#e8a33d",
  green: "#2fbf8f",
  purple: "#c9a6ff",
} as const;
