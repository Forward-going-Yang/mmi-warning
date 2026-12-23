/**
 * 8502 聚焦模式（合同 §1 / §3）纯函数：
 * - 聚焦标题“正在查看：{等级} · {监室/犯人}”；
 * - 线索缺失（例如复核后从当前筛选掉出）时退回 clueId，避免标题空掉；
 * - 与 React 解耦，node --test 可直接锁定格式。
 */
import type { ExplainV1 } from "@wscf/shared";
import type { ClueItem } from "./clues.ts";
import { levelOf } from "./explain.ts";

/** 聚焦态展示数据（MessageStream 的 focusedClue prop）。 */
export interface FocusedClue {
  clueId: string;
  /** 形如 "L2 · 07监室 · 张三"（有哪段拼哪段）。 */
  label: string;
}

/** 聚焦标题文案："正在查看：" + label（含全角冒号）。 */
export function focusBannerText(label: string): string {
  return "正在查看：" + label;
}

/**
 * 线索 -> 聚焦 label：等级 + 监室 + 犯人；缺失字段跳过，全缺时退回 clueId。
 * 例：L2 · 07监室 · 张三；房间缺失：L2 · 张三；clue 缺失：C-000725。
 */
export function focusLabelOf(
  clue: Pick<ClueItem, "room" | "inmate_name" | "level"> | null | undefined,
  explain: ExplainV1 | null | undefined,
  fallbackId = "线索",
): string {
  if (!clue) return fallbackId || "线索";
  const level = levelOf(clue as ClueItem, explain ?? null);
  const parts: string[] = [];
  if (level) parts.push("L" + level);
  if (clue.room) parts.push(clue.room);
  if (clue.inmate_name) parts.push(clue.inmate_name);
  return parts.length > 0 ? parts.join(" · ") : fallbackId || "线索";
}
