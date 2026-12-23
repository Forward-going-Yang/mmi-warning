import type { ExplainV1 } from "@wscf/shared";
import { memo } from "react";
import type { ClueItem } from "../lib/clues";
import { simpleClueView } from "../lib/simpleClue";
import { formatMsgTimeTitle } from "../lib/time";

interface Props {
  clue: ClueItem;
  explain: ExplainV1 | null;
  selected: boolean;
  onSelect: (clueId: string) => void;
  /** 2026-12-21 复核页：不再直接 POST，改为打开复核页并选中该线索（合同 §5.1）。 */
  onReview: (clueId: string) => void;
}

/**
 * 8502 极简线索卡（合同 §1 / §3）：
 * 只显示：等级、时间、监室·犯人、一句原文/摘要、风险方向一个词、复核/留档动作。
 * 已移除：AI 主判/批注、置信度、耗时、模型、合并徽标/时间线、场景、证据强度。
 * 保留 selected 高亮与整卡点击（进入该线索的消息聚焦）。
 * 2026-12-21：复核按钮改为打开复核页（kind=clue,id=clue_id），不再直接提交复核。
 */
function SimpleClueCardImpl({ clue, explain, selected, onSelect, onReview }: Props) {
  const view = simpleClueView(clue, explain);
  const statusKind = clue.grade_status;

  return (
    <div
      className={
        "v2-card v2-simple-card v2-card--" + view.tone +
        (selected ? " is-selected" : "") +
        (statusKind === "reviewed" ? " is-reviewed" : "")
      }
      data-testid="clue-card"
      data-clue-id={clue.clue_id}
      data-level={view.level ?? ""}
      role="button"
      tabIndex={0}
      aria-label={view.badge + " 线索 " + clue.clue_id + "：" + view.who}
      onClick={() => onSelect(clue.clue_id)}
      onKeyDown={(event) => {
        // 只处理卡片自身按键；复核按钮的 Enter/Space 不触发聚焦。
        if (event.target !== event.currentTarget) return;
        if (event.key === "Enter" || event.key === " ") {
          event.preventDefault();
          onSelect(clue.clue_id);
        }
      }}
    >
      <div className="v2-simple-main">
        <div className="v2-simple-top">
          <span className="v2-badge" data-tone={view.tone}>
            {view.badge}
          </span>
          <span className="v2-simple-ts" title={formatMsgTimeTitle(clue.ts)}>
            {view.time}
          </span>
          <span className="v2-simple-who" title={view.who}>
            {view.who}
          </span>
          <span
            className="v2-simple-risk"
            data-risk-known={view.riskKnown ? "1" : "0"}
            style={{
              color: view.riskColor,
              borderColor: view.riskColor + "59",
              background: view.riskColor + "12",
            }}
            title={view.riskTitle}
          >
            {view.riskLabel}
          </span>
        </div>
        <div className="v2-simple-quote" title={view.quote}>
          {"「" + view.quote + "」"}
        </div>
      </div>
      <div
        className="v2-simple-action"
        onClick={(event) => event.stopPropagation()}
        onKeyDown={(event) => event.stopPropagation()}
      >
        {view.action.canReview ? (
          <button
            type="button"
            className="v2-action v2-simple-review"
            data-testid="clue-review-btn"
            data-clue-id={clue.clue_id}
            title="打开复核页复核该线索"
            onClick={(event) => {
              event.stopPropagation();
              onReview(clue.clue_id);
            }}
          >
            {view.action.label}
          </button>
        ) : (
          <span
            className={
              "v2-simple-status" +
              (statusKind === "reviewed" ? " is-reviewed" : "") +
              (statusKind === "closed" ? " is-closed" : "")
            }
            data-action={view.action.label}
          >
            {view.action.label}
          </span>
        )}
      </div>
    </div>
  );
}

/** memo：clue/explain/selected 不变时跳过重渲染（TriageBoard 轮询刷新时省开销）。 */
export const SimpleClueCard = memo(SimpleClueCardImpl, (prev, next) => {
  return (
    prev.clue === next.clue &&
    prev.explain === next.explain &&
    prev.selected === next.selected &&
    prev.onSelect === next.onSelect &&
    prev.onReview === next.onReview
  );
});
