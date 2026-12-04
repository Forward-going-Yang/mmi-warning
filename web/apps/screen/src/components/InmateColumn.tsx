import {
  LEVEL_META,
  RISK_META,
  THEME,
  formatTs,
  type Level,
  type ScreenInmate,
} from "@wscf/shared";
import { useMemo } from "react";
import {
  isDeviation,
  latestDeviationOf,
  type DeviationBadgeData,
  type LatestDeviationRecord,
} from "../lib/emotion";
import { parseLevel } from "../lib/level";
import { PanelDock, PanelWindowButtons, usePanelWindow } from "../lib/panelWindow";
import { DeviationBadge } from "./DeviationBadge";
import { LevelBadge } from "./LevelBadge";
import { Panel } from "./Panel";

interface InmateColumnProps {
  inmates: ScreenInmate[];
  /** 各犯人最近一条消息的偏离（无基线/无 emotion 时为空，卡片隐藏徽标）。 */
  latestDeviations: Record<string, LatestDeviationRecord>;
  selectedId: string | null;
  onSelect: (inmateId: string) => void;
}

const DOCK_WIDTH = 430;
const DOCK_HEIGHT = 900;

/** 左栏 · 犯人：总人数/未读合计 + 犯人卡片（绑定设备 + 未读气泡）。 */
export function InmateColumn({
  inmates,
  latestDeviations,
  selectedId,
  onSelect,
}: InmateColumnProps) {
  const panelWindow = usePanelWindow("犯人 · 监室", DOCK_WIDTH, DOCK_HEIGHT);
  /** 未读合计：正常消息 level=null 也计入（unread_count 为总数，分级桶可为 0）。 */
  const unreadTotal = useMemo(
    () => inmates.reduce((sum, inmate) => sum + (inmate.unread_count || 0), 0),
    [inmates],
  );

  const subtitle = (
    <>
      总人数 <b>{inmates.length}</b>
      <span className="sub-sep">·</span>
      未读合计 <b className={unreadTotal > 0 ? "danger" : ""}>{unreadTotal}</b>
    </>
  );

  const body = (
    <InmateList
      inmates={inmates}
      latestDeviations={latestDeviations}
      selectedId={selectedId}
      onSelect={onSelect}
    />
  );

  return (
    <>
      <Panel
        rootRef={panelWindow.anchorRef}
        title="犯人 · 监室"
        subtitle={subtitle}
        actions={<PanelWindowButtons api={panelWindow} />}
      >
        {body}
      </Panel>
      <PanelDock
        api={panelWindow}
        title="犯人 · 监室"
        floatWidth={DOCK_WIDTH}
        floatHeight={DOCK_HEIGHT - 200}
      >
        {body}
      </PanelDock>
    </>
  );
}

interface InmateListProps {
  inmates: ScreenInmate[];
  latestDeviations: Record<string, LatestDeviationRecord>;
  selectedId: string | null;
  onSelect: (inmateId: string) => void;
}

function InmateList({ inmates, latestDeviations, selectedId, onSelect }: InmateListProps) {
  if (inmates.length === 0) {
    return (
      <div className="empty">
        暂无犯人数据
        <span className="empty-sub">等待后台同步…</span>
      </div>
    );
  }
  return (
    <div className="scroll-area inmate-list">
      {inmates.map((inmate) => (
        <InmateCard
          key={inmate.inmate_id}
          inmate={inmate}
          deviation={latestDeviationOf(latestDeviations, inmate.inmate_id)}
          selected={inmate.inmate_id === selectedId}
          onSelect={onSelect}
        />
      ))}
    </div>
  );
}

interface InmateCardProps {
  inmate: ScreenInmate;
  /** 该犯人最近一条消息的偏离；null / 「正常」时不显示徽标。 */
  deviation: DeviationBadgeData | null;
  selected: boolean;
  onSelect: (inmateId: string) => void;
}

/**
 * 未读气泡取最高未读等级颜色：L1 红 / L2 黄 / L3 绿。
 * 正常消息 level=null，不计入任何分级桶，返回 null（气泡用中性色，不能借用 L3 绿）。
 */
function highestUnreadLevel(inmate: ScreenInmate): Level | null {
  const unread = inmate.unread ?? { l1: 0, l2: 0, l3: 0 };
  if (unread.l1 > 0) return 1;
  if (unread.l2 > 0) return 2;
  if (unread.l3 > 0) return 3;
  return null;
}

/** 未读全是正常消息（无分级）时的气泡色：中性蓝，避免被误读为 L3 绿。 */
const NEUTRAL_UNREAD_COLOR = THEME.blue;

function InmateCard({ inmate, deviation, selected, onSelect }: InmateCardProps) {
  const device = inmate.device;
  const deviceOnline = !!device && (device.online || device.status === "online");
  const risk = inmate.risk_level ? RISK_META[inmate.risk_level] : undefined;
  const unreadLevel = highestUnreadLevel(inmate);
  const unreadCount = inmate.unread_count || 0;
  const lastLevel = parseLevel(inmate.last_level);
  const bubbleColor = unreadLevel ? LEVEL_META[unreadLevel].color : NEUTRAL_UNREAD_COLOR;
  const unreadTitle = unreadLevel
    ? "未读 " + unreadCount + " 条（最高等级 L" + unreadLevel + "）"
    : "未读 " + unreadCount + " 条（正常消息，未分级）";
  /** 只显示真偏离（亢奋/低落）；「正常」不画绿色徽标。 */
  const deviationBadge = isDeviation(deviation) ? deviation : null;
  const location = [inmate.area_name, inmate.room, inmate.bed].filter(Boolean).join(" · ");

  const activate = () => onSelect(inmate.inmate_id);

  return (
    <div
      className={"inmate-card" + (selected ? " selected" : "")}
      role="button"
      tabIndex={0}
      aria-pressed={selected}
      onClick={activate}
      onKeyDown={(event) => {
        if (event.key === "Enter" || event.key === " ") {
          event.preventDefault();
          activate();
        }
      }}
    >
      {unreadCount > 0 ? (
        <span
          className={"unread-bubble" + (unreadLevel === 1 ? " level-1" : "")}
          style={{
            background: bubbleColor,
            boxShadow: "0 0 0 3px rgba(10,14,22,.55), 0 0 14px " + bubbleColor,
          }}
          title={unreadTitle}
        >
          {unreadCount > 99 ? "99+" : unreadCount}
        </span>
      ) : null}

      <div className="inmate-avatar" aria-hidden="true">
        {(inmate.name || "?").slice(0, 1)}
      </div>

      <div className="inmate-main">
        <div className="inmate-name-row">
          <span className="inmate-name">{inmate.name}</span>
          {risk ? (
            <span className="risk-chip" style={{ color: risk.color }}>
              {risk.label}
            </span>
          ) : null}
        </div>
        <div className="inmate-meta">
          {inmate.inmate_no}
          {location ? " · " + location : ""}
        </div>
        <div className="device-line">
          <span className={"device-dot " + (deviceOnline ? "on" : "off")} aria-hidden="true" />
          {device ? (
            <>
              <span className="device-sn">{device.device_sn}</span>
              {device.name ? <span className="device-name">· {device.name}</span> : null}
              {deviceOnline ? null : <span className="device-offline">离线</span>}
            </>
          ) : (
            <span className="device-empty">未绑定设备</span>
          )}
        </div>
        <div className="inmate-foot">
          <span>最近 {inmate.last_message_at ? formatTs(inmate.last_message_at, false) : "—"}</span>
          <span className="foot-sep">·</span>
          <span>{inmate.message_count || 0} 条</span>
          {deviationBadge ? (
            <DeviationBadge deviation={deviationBadge} size="xs" showScore={false} />
          ) : null}
          {lastLevel ? (
            <span className="last-level">
              <LevelBadge level={lastLevel} size="sm" />
            </span>
          ) : null}
        </div>
      </div>
    </div>
  );
}
