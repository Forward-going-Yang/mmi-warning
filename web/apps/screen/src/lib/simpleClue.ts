/**
 * 8502 极简线索卡视图（合同 §1 / §3）：
 * 只保留：等级、时间、监室·犯人、一句原文/摘要、风险方向一个词、复核/留档动作。
 * 显式不包含：AI 主判/批注、置信、耗时、模型、合并徽标/时间线、场景、证据强度。
 *
 * 纯函数（不依赖 React），node --test 直接锁定提取口径。
 */
import type { ExplainV1, Level } from "@wscf/shared";
import {
  isCurrentContextRole,
  riskDirViewsOf,
  riskMetaOf,
  riskTitleOf,
  type ClueItem,
  type RiskDirView,
} from "./clues.ts";
import { levelOf } from "./explain.ts";
import { formatClockTime } from "./time.ts";

export type SimpleClueTone = "l1" | "l2" | "l3";

/** 动作区：pending 的 L1/L2 显示“复核”按钮；其余只显示状态词（L3 为“留档”）。 */
export interface SimpleClueAction {
  kind: "review" | "status";
  label: string;
  /** 仅 kind=review 时为 true（渲染 data-testid=clue-review-btn 的按钮）。 */
  canReview: boolean;
}

/** 极简卡全部可见字段（模板逐项渲染，不再取 explain 的其他字段）。 */
export interface SimpleClueView {
  clueId: string;
  level: Level | null;
  tone: SimpleClueTone;
  /** "L1" / "L2" / "L3"；无等级为 "—"。 */
  badge: string;
  /** 本地时间 HH:MM:SS。 */
  time: string;
  /** "监室 · 犯人"；都缺时为 "未知犯人"。 */
  who: string;
  /** 一句原文/摘要（优先 context_refs current/原文，否则 chair_summary）。 */
  quote: string;
  /** 风险方向一个词（多风险只取主方向）。 */
  riskLabel: string;
  riskColor: string;
  riskKnown: boolean;
  riskTitle: string;
  action: SimpleClueAction;
}

/**
 * 原文/摘要（一句）：
 * 1) context_refs 中 role=current 的句子（原文命中句）；
 * 2) explain.raw_text（后端原文）；
 * 3) context_refs 首句；
 * 4) clue.chair_summary（旧线索/摘要兜底）；
 * 5) 都没有返回 "—"。
 */
export function simpleClueQuote(
  clue: Pick<ClueItem, "context_refs" | "chair_summary">,
  explain: ExplainV1 | null | undefined,
): string {
  const refs = Array.isArray(clue.context_refs) ? clue.context_refs : [];
  const clean = (value: unknown): string => (typeof value === "string" ? value.trim() : "");
  const current = refs.find((ref) => isCurrentContextRole(ref.role) && clean(ref.text));
  if (current) return clean(current.text);
  const raw = clean(explain?.raw_text);
  if (raw) return raw;
  const first = refs.find((ref) => clean(ref.text));
  if (first) return clean(first.text);
  const summary = clean(clue.chair_summary);
  return summary || "—";
}

/** 风险方向一个词：多风险只取主方向；缺失/未知按既有 danger 降级（不伪造具体方向）。 */
export function simpleClueRisk(
  clue: Pick<ClueItem, "risk_dir" | "risk_label" | "risk_dirs" | "risk_labels">,
  explain: ExplainV1 | null | undefined,
): Pick<SimpleClueView, "riskLabel" | "riskColor" | "riskKnown" | "riskTitle"> {
  const views: RiskDirView[] = riskDirViewsOf(clue, explain);
  const primary = views.length > 0 ? views[0] : null;
  const meta = riskMetaOf(clue);
  if (primary) {
    const multi = views.length > 1;
    // 只显示一个词：兼容后端把多方向写进同一 label（如「自杀/自伤」）时取第一段。
    const word = primary.label.split(/[\/、]/)[0].trim() || primary.label;
    return {
      riskLabel: word,
      riskColor: primary.color,
      riskKnown: primary.known,
      riskTitle:
        (multi ? "风险方向（主判）：" : "风险方向：") +
        word +
        (multi ? " · 另有 " + (views.length - 1) + " 个次方向（仅解释，不参与判级）" : ""),
    };
  }
  return {
    riskLabel: meta.label,
    riskColor: meta.color,
    riskKnown: meta.known,
    riskTitle: riskTitleOf(clue, meta),
  };
}

/**
 * 动作（合同 §1 / §3）：
 * - L3 只显示“留档”（无论复核状态；8502 极简口径 L3 不做复核按钮）；
 * - L1/L2 待复核 -> “复核”按钮；已复核/已关闭 -> 状态词。
 */
export function simpleClueAction(clue: Pick<ClueItem, "grade_status">, level: Level | null): SimpleClueAction {
  if (level === 3) {
    return { kind: "status", label: "留档", canReview: false };
  }
  if (clue.grade_status === "pending" && (level === 1 || level === 2)) {
    return { kind: "review", label: "复核", canReview: true };
  }
  if (clue.grade_status === "reviewed") {
    return { kind: "status", label: "已复核", canReview: false };
  }
  if (clue.grade_status === "closed") {
    return { kind: "status", label: "已关闭", canReview: false };
  }
  // 无等级的旧线索只留档，不出复核按钮。
  return { kind: "status", label: "留档", canReview: false };
}

/** 组合极简卡视图。 */
export function simpleClueView(clue: ClueItem, explain: ExplainV1 | null | undefined): SimpleClueView {
  const level = levelOf(clue, explain ?? null);
  const tone: SimpleClueTone = level === 1 ? "l1" : level === 2 ? "l2" : "l3";
  const who = [clue.room, clue.inmate_name].filter(Boolean).join(" · ") || "未知犯人";
  const risk = simpleClueRisk(clue, explain);
  return {
    clueId: clue.clue_id,
    level,
    tone,
    badge: level ? "L" + level : "—",
    time: formatClockTime(clue.ts),
    who,
    quote: simpleClueQuote(clue, explain),
    ...risk,
    action: simpleClueAction(clue, level),
  };
}
