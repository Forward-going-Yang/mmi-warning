import type { ExplainV1, Level } from "@wscf/shared";
import { useMemo } from "react";
import {
  buildTriageSections,
  selectLevelFilter,
  withClueFilters,
  type ClueFilters,
  type ClueItem,
  type ClueStatusFilter,
  type TriageSectionData,
} from "../lib/clues";
import { levelOf } from "../lib/explain";
import { SimpleClueCard } from "./SimpleClueCard";

/** 等级筛选（合同 §3）：全部 / L1 / L2 / L3 单选。 */
const LEVEL_TABS: ReadonlyArray<{ level: Level | null; label: string }> = [
  { level: null, label: "全部" },
  { level: 1, label: "L1" },
  { level: 2, label: "L2" },
  { level: 3, label: "L3" },
];

/** R4 分段标题。 */
const SECTION_TITLE: Record<Level, string> = {
  1: "L1 · 立即处置",
  2: "L2 · 待复核",
  3: "L3 · 留档",
};

/** 复核状态筛选（合同 §3）：全部 / 待复核 / 已复核。 */
const STATUS_TABS: Array<{ key: ClueStatusFilter; label: string }> = [
  { key: "all", label: "全部" },
  { key: "pending", label: "待复核" },
  { key: "reviewed", label: "已复核" },
];

interface Props {
  clues: readonly ClueItem[];
  /** clue_id -> explain（后端 explain 唯一对象；旧线索为 null）。 */
  explainFor: (clueId: string) => ExplainV1 | null;
  filters: ClueFilters;
  /** 接口 total（R4：总条数用服务端 total，不是已加载条数）。 */
  total: number;
  onFiltersChange: (next: ClueFilters) => void;
  selectedClueId: string | null;
  loading: boolean;
  error: string | null;
  /** 点卡：进入该线索聚焦（合同 §3）。 */
  onSelect: (clueId: string) => void;
  /** 2026-12-21：打开复核页并选中该线索（合同 §5.1；不再直接 POST）。 */
  onReview: (clueId: string) => void;
  /** 当前面板是否全屏。 */
  fullscreen?: boolean;
  /** 切换全屏。 */
  onToggleFullscreen?: () => void;
}

/**
 * 三堂研判区（8502 极简改造，合同 §1 / §3）：
 * - 只留两行筛选：全部/L1/L2/L3（单选）+ 全部/待复核/已复核；
 * - 风险方向与旧版新线索筛选已删除（默认 riskDir=null、onlyNew=false）；
 * - 卡片改用 SimpleClueCard（等级/时间/监室·犯人/一句原文或摘要/风险方向一个词/复核或留档）；
 * - 「全部」按时间倒序一条流；选中等级按该等级分段（段内时间倒序）。
 */
export function TriageBoard({
  clues,
  explainFor,
  filters,
  total,
  onFiltersChange,
  selectedClueId,
  loading,
  error,
  onSelect,
  onReview,
  fullscreen = false,
  onToggleFullscreen,
}: Props) {
  const levels = filters.levels;
  const { sections } = useMemo(
    () => ({
      sections: buildTriageSections(
        clues,
        (clue) => levelOf(clue, explainFor(clue.clue_id)),
        levels,
      ),
    }),
    [clues, explainFor, levels],
  );

  const allActive = levels.length === 0;
  /** S3 空态：写清缺的是哪个等级（如「当前范围内没有 L2」）。 */
  const emptyText =
    levels.length > 0
      ? "当前范围内没有 " + levels.map((level) => "L" + level).join("+")
      : "当前范围内没有线索";

  const renderCard = (clue: ClueItem) => (
    <SimpleClueCard
      key={clue.clue_id}
      clue={clue}
      explain={explainFor(clue.clue_id)}
      selected={selectedClueId === clue.clue_id}
      onSelect={onSelect}
      onReview={onReview}
    />
  );

  return (
    <section className="v2-panel v2-triage" aria-label="三堂研判">
      <header className="v2-p-head">
        <h2>三堂研判</h2>
        <span className="v2-tag">{allActive ? "全部 · 时间倒序" : "分段 · 按最新线索"}</span>
        <span className="v2-mut">共 {total}</span>
        {onToggleFullscreen ? (
          <button type="button" className="v2-fullscreen-btn" onClick={onToggleFullscreen}>
            {fullscreen ? "⛶ 退出全屏" : "⛶ 全屏"}
          </button>
        ) : null}
      </header>

      <div className="v2-triage-filters">
        <div className="v2-filter-row" role="group" aria-label="等级筛选（单选）">
          {LEVEL_TABS.map((tab) => {
            const active = tab.level === null ? allActive : levels.includes(tab.level);
            return (
              <button
                key={tab.level === null ? "all" : String(tab.level)}
                type="button"
                className={"v2-fchip" + (active ? " is-on" : "")}
                aria-pressed={active}
                data-testid="triage-filter-level"
                data-level={tab.level === null ? "all" : String(tab.level)}
                title={
                  tab.level === null
                    ? "查看全部等级"
                    : "只看 L" + tab.level + "（单选）"
                }
                onClick={() => onFiltersChange(selectLevelFilter(filters, tab.level))}
              >
                {tab.label}
              </button>
            );
          })}
        </div>
        <div className="v2-filter-row" role="group" aria-label="复核状态筛选">
          {STATUS_TABS.map((tab) => {
            const active = filters.status === tab.key;
            return (
              <button
                key={tab.key}
                type="button"
                className={"v2-fchip" + (active ? " is-on" : "")}
                aria-pressed={active}
                data-testid="triage-filter-status"
                data-status={tab.key}
                onClick={() => onFiltersChange(withClueFilters(filters, { status: tab.key }))}
              >
                {tab.label}
              </button>
            );
          })}
        </div>
      </div>

      <div className="v2-triage-body">
        {error ? <div className="v2-warn">线索接口异常：{error}</div> : null}
        {loading && clues.length === 0 ? <div className="v2-empty">线索加载中…</div> : null}
        {!loading && clues.length === 0 && sections.length === 0 ? (
          <div className="v2-empty">{emptyText}</div>
        ) : null}
        {!(loading && clues.length === 0)
          ? sections.map((section: TriageSectionData) =>
              section.level === null ? (
                <div key="all" className="v2-triage-flow">
                  {section.clues.map(renderCard)}
                </div>
              ) : (
                <div key={section.level} className={"v2-sec v2-sec--l" + section.level}>
                  <div className="v2-sec-h">
                    <i className="v2-dot" />
                    <span>{SECTION_TITLE[section.level]}</span>
                    <span className="v2-sec-n">{section.clues.length}</span>
                  </div>
                  {section.clues.length === 0 ? (
                    <div className="v2-sec-empty">当前范围内没有 L{section.level}</div>
                  ) : (
                    section.clues.map(renderCard)
                  )}
                </div>
              ),
            )
          : null}
      </div>
    </section>
  );
}
