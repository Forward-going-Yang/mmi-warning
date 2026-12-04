import {
  CATEGORY_LABELS,
  LEVEL_META,
  clockParts,
  formatTs,
  type VerdictItem,
} from "@wscf/shared";
import { useMemo } from "react";
import { useNow } from "../hooks/useNow";
import { parseLevel } from "../lib/level";
import { PanelDock, PanelWindowButtons, usePanelWindow } from "../lib/panelWindow";
import { LevelBadge } from "./LevelBadge";
import { Panel } from "./Panel";

interface RightColumnProps {
  verdicts: VerdictItem[];
}

const DOCK_WIDTH = 500;
const DOCK_HEIGHT = 960;

/** 右栏 · 大时钟（本地秒级）+ 三级判断倒序列表。 */
export function RightColumn({ verdicts }: RightColumnProps) {
  const panelWindow = usePanelWindow("三级判断", DOCK_WIDTH, DOCK_HEIGHT);
  const list = useMemo(() => [...verdicts].sort((a, b) => b.ts - a.ts), [verdicts]);

  const body = <RightBody verdicts={list} />;

  return (
    <>
      <Panel
        rootRef={panelWindow.anchorRef}
        title="三级判断"
        subtitle={"倒序 · 最近 " + list.length + " 条"}
        actions={<PanelWindowButtons api={panelWindow} />}
      >
        {body}
      </Panel>
      <PanelDock
        api={panelWindow}
        title="三级判断"
        floatWidth={DOCK_WIDTH}
        floatHeight={DOCK_HEIGHT - 200}
      >
        {body}
      </PanelDock>
    </>
  );
}

function RightBody({ verdicts }: { verdicts: VerdictItem[] }) {
  return (
    <>
      <ClockHero />
      {verdicts.length === 0 ? (
        <div className="empty">
          暂无三级判断
          <span className="empty-sub">疑似风险线索会在这里按时间倒序展示</span>
        </div>
      ) : (
        <div className="scroll-area verdict-list">
          {verdicts.map((verdict) => (
            <VerdictCard key={verdict.clue_id} verdict={verdict} />
          ))}
        </div>
      )}
    </>
  );
}

/** 本地时钟：24 小时制秒级，每秒更新，不依赖接口。 */
function ClockHero() {
  const now = useNow();
  const { date, time, weekday } = clockParts(now);

  return (
    <div className="clock-hero">
      <div className="clock-time">
        {time.slice(0, 5)}
        <span className="clock-seconds">:{time.slice(6)}</span>
      </div>
      <div className="clock-meta">
        <span>{date}</span>
        <span className="clock-weekday">{weekday}</span>
        <span className="clock-zone">本地时间</span>
      </div>
    </div>
  );
}

function VerdictCard({ verdict }: { verdict: VerdictItem }) {
  /** 线索 verdict 仍只有 L1 红 / L2 黄 / L3 绿；parseLevel 只做脏数据兜底。 */
  const level = parseLevel(verdict.level);
  const meta = level ? LEVEL_META[level] : null;
  const category =
    verdict.category_zh ||
    (verdict.category ? CATEGORY_LABELS[verdict.category] : null) ||
    "其他";

  return (
    <div className="verdict" style={meta ? { borderLeftColor: meta.color } : undefined}>
      <div className="verdict-head">
        <LevelBadge level={level} size="sm" />
        <span className="verdict-time">{formatTs(verdict.ts, false)}</span>
        <span className="verdict-inmate">
          {verdict.inmate_name || "未知"}
          {verdict.room ? " · " + verdict.room : ""}
        </span>
        <span className="verdict-cat">{category}</span>
      </div>
      <div className="verdict-summary" title={verdict.summary || undefined}>
        {verdict.summary || "（无摘要）"}
      </div>
    </div>
  );
}
