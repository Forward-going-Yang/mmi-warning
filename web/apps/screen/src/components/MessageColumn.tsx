import {
  LEVEL_META,
  formatTs,
  type MessageItem,
  type ScreenInmate,
} from "@wscf/shared";
import { useMemo } from "react";
import { deviationOf, isDeviation, tendencyOf } from "../lib/emotion";
import { parseLevel } from "../lib/level";
import { PanelDock, PanelWindowButtons, usePanelWindow } from "../lib/panelWindow";
import { DeviationBadge } from "./DeviationBadge";
import { EmotionTendency } from "./EmotionTendency";
import { LevelBadge } from "./LevelBadge";
import { Panel } from "./Panel";
import { SlangText } from "./SlangText";

interface MessageColumnProps {
  messages: MessageItem[];
  selected: ScreenInmate | null;
  onClearSelection: () => void;
}

const DOCK_WIDTH = 560;
const DOCK_HEIGHT = 940;

/** 中栏 · 消息：选中犯人的消息流，未选中时全部犯人混排并带犯人名标签。 */
export function MessageColumn({ messages, selected, onClearSelection }: MessageColumnProps) {
  const panelWindow = usePanelWindow("实时消息", DOCK_WIDTH, DOCK_HEIGHT);

  const list = useMemo(() => {
    const filtered = selected
      ? messages.filter((message) => message.inmate_id === selected.inmate_id)
      : messages;
    return [...filtered].sort((a, b) => b.ts - a.ts || b.message_id - a.message_id);
  }, [messages, selected]);

  const subtitle = selected
    ? selected.name + " · " + (selected.room ?? "监室未定") + " · 共 " + list.length + " 条"
    : "全部犯人 · 共 " + list.length + " 条";

  const actions = (
    <>
      {selected ? (
        <button type="button" className="ghost-btn" onClick={onClearSelection}>
          全部犯人
        </button>
      ) : null}
      <PanelWindowButtons api={panelWindow} />
    </>
  );

  const body = <MessageList messages={list} showInmate={!selected} />;

  return (
    <>
      <Panel
        rootRef={panelWindow.anchorRef}
        title="实时消息"
        subtitle={subtitle}
        actions={actions}
      >
        {body}
      </Panel>
      <PanelDock
        api={panelWindow}
        title="实时消息"
        floatWidth={DOCK_WIDTH}
        floatHeight={DOCK_HEIGHT - 200}
      >
        {body}
      </PanelDock>
    </>
  );
}

interface MessageListProps {
  messages: MessageItem[];
  showInmate: boolean;
}

function MessageList({ messages, showInmate }: MessageListProps) {
  if (messages.length === 0) {
    return (
      <div className="empty">
        暂无消息
        <span className="empty-sub">等待语音转写接入…</span>
      </div>
    );
  }
  return (
    <div className="scroll-area msg-list">
      {messages.map((message) => (
        <MessageCard key={message.message_id} message={message} showInmate={showInmate} />
      ))}
    </div>
  );
}

interface MessageCardProps {
  message: MessageItem;
  showInmate: boolean;
}

function MessageCard({ message, showInmate }: MessageCardProps) {
  /**
   * level=null：正常转写（白字，不显示等级徽标）；
   * level=3：只有情绪偏离等弱证据才留档，绿色 L3 + 偏离徽标；
   * L1/L2 保持红色 / 黄色不变。
   */
  const level = parseLevel(message.level);
  const meta = level ? LEVEL_META[level] : null;
  const slang = message.slang ?? [];
  const deviation = deviationOf(message);
  // 2026-12-04 用户口径：情绪只显示「最高且置信度 >50% 的非平静分类」；
  // 平静不显示徽标，也不再挂悬浮提示。
  const tendency = tendencyOf(message);

  return (
    <article className={"msg lv" + (level ?? 0)}>
      <div className="msg-head">
        <span className="msg-time">{formatTs(message.ts, false)}</span>
        {level ? <LevelBadge level={level} size="sm" /> : null}
        {isDeviation(deviation) ? <DeviationBadge deviation={deviation} size="sm" /> : null}
        <EmotionTendency tendency={tendency} size="sm" />
        {showInmate && message.inmate_name ? (
          <span className="msg-inmate">{message.inmate_name}</span>
        ) : null}
        {!showInmate && message.device_sn ? (
          <span className="msg-device">{message.device_sn}</span>
        ) : null}
        {slang.length > 0 ? <span className="msg-slang-chip">黑话</span> : null}
        {!message.is_read ? <span className="msg-unread-dot" title="未读" /> : null}
      </div>

      <div
        className="msg-text"
        style={meta ? { color: meta.color, fontWeight: meta.weight } : undefined}
      >
        <SlangText text={message.text} slang={slang} />
      </div>

      {slang.length > 0 ? (
        <div className="slang-note">
          黑话：
          {slang.map((hit, index) => (
            <span key={hit.term + "-" + index}>
              {index > 0 ? "；" : ""}
              <b>「{hit.term}」</b>
              {hit.meaning || "未标注含义"}
            </span>
          ))}
        </div>
      ) : null}
    </article>
  );
}
