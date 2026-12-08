import { formatTs } from "@wscf/shared";
import { useEffect, useMemo, useRef, useState } from "react";
import { tendencyOf } from "../lib/emotion";
import {
  normalizeAcousticTags,
  type AcousticTag,
  type LocateRequest,
  type ScreenMessageItem,
} from "../lib/clues";
import { PanelDock, PanelWindowButtons, usePanelWindow } from "../lib/panelWindow";
import { EmotionTendency } from "./EmotionTendency";
import { Panel } from "./Panel";
import { SlangText } from "./SlangText";

interface MessageColumnProps {
  messages: ScreenMessageItem[];
  /** inmate_id -> 监室：消息本身不带监室，用犯人卡映射补齐「犯人/监室」。 */
  roomByInmate: Record<string, string | null | undefined>;
  /** 点击带 clue_id 的消息：右栏高亮对应线索卡。 */
  onMessageClick: (clueId: string) => void;
  /** 右栏「定位到消息」：滚动到 ts 最接近的消息并高亮 3 秒。 */
  locate: LocateRequest | null;
}

const DOCK_WIDTH = 660;
const DOCK_HEIGHT = 960;
const HIGHLIGHT_MS = 3000;

/** 左栏 · 实时消息：时间 / 犯人·监室 / 转写 / 情绪 / 声学标签；不显示 L1/L2/L3。 */
export function MessageColumn({
  messages,
  roomByInmate,
  onMessageClick,
  locate,
}: MessageColumnProps) {
  const panelWindow = usePanelWindow("实时消息", DOCK_WIDTH, DOCK_HEIGHT);

  const list = useMemo(
    () =>
      [...messages].sort(
        (a, b) => b.ts - a.ts || b.message_id - a.message_id,
      ),
    [messages],
  );

  const subtitle = "全部犯人 · 共 " + list.length + " 条";

  const body = (
    <MessageList
      messages={list}
      roomByInmate={roomByInmate}
      onMessageClick={onMessageClick}
      locate={locate}
    />
  );

  return (
    <>
      <Panel
        rootRef={panelWindow.anchorRef}
        title="实时消息"
        subtitle={subtitle}
        actions={<PanelWindowButtons api={panelWindow} />}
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
  messages: ScreenMessageItem[];
  roomByInmate: Record<string, string | null | undefined>;
  onMessageClick: (clueId: string) => void;
  locate: LocateRequest | null;
}

function MessageList({ messages, roomByInmate, onMessageClick, locate }: MessageListProps) {
  const listRef = useRef<HTMLDivElement>(null);
  const [flashId, setFlashId] = useState<number | null>(null);
  const flashTimer = useRef<number | undefined>(undefined);
  const consumedToken = useRef(-1);

  useEffect(() => {
    return () => window.clearTimeout(flashTimer.current);
  }, []);

  // 定位到 ts 最接近的消息：滚动到可视区中间并高亮 3 秒。
  useEffect(() => {
    if (!locate || locate.token === consumedToken.current || messages.length === 0) return;
    consumedToken.current = locate.token;
    let best = messages[0];
    for (const message of messages) {
      if (Math.abs(message.ts - locate.ts) < Math.abs(best.ts - locate.ts)) best = message;
    }
    const targetId = best.message_id;
    setFlashId(targetId);
    window.clearTimeout(flashTimer.current);
    flashTimer.current = window.setTimeout(() => setFlashId(null), HIGHLIGHT_MS);
    window.requestAnimationFrame(() => {
      const element = listRef.current?.querySelector<HTMLElement>(
        '[data-message-id="' + targetId + '"]',
      );
      element?.scrollIntoView({ block: "center", behavior: "smooth" });
    });
  }, [locate, messages]);

  if (messages.length === 0) {
    return (
      <div className="empty">
        暂无消息
        <span className="empty-sub">等待语音转写接入…</span>
      </div>
    );
  }

  return (
    <div className="scroll-area msg-list" ref={listRef}>
      {messages.map((message) => (
        <MessageCard
          key={message.message_id}
          message={message}
          room={
            message.room ??
            (message.inmate_id ? (roomByInmate[message.inmate_id] ?? null) : null)
          }
          flashing={message.message_id === flashId}
          onMessageClick={onMessageClick}
        />
      ))}
    </div>
  );
}

interface MessageCardProps {
  message: ScreenMessageItem;
  room: string | null;
  flashing: boolean;
  onMessageClick: (clueId: string) => void;
}

/**
 * 实时消息卡（判级 v3）：
 * - 不再渲染等级徽标、不再按等级染色 / 加粗；
 * - 只显示时间、犯人/监室、转写文本、情绪徽标（>50% 且非平静）、声学小标签；
 * - 带 clue_id 的消息可点击，联动右栏线索卡高亮。
 */
function MessageCard({ message, room, flashing, onMessageClick }: MessageCardProps) {
  const acousticTags = normalizeAcousticTags(message.acoustic_tags);
  const tendency = tendencyOf(message);
  const clueId = message.clue_id;
  const clickable = !!clueId;

  const activate = () => {
    if (clueId) onMessageClick(clueId);
  };

  return (
    <article
      className={
        "msg" +
        (clickable ? " msg--clickable" : "") +
        (flashing ? " msg--flash" : "")
      }
      data-message-id={message.message_id}
      role={clickable ? "button" : undefined}
      tabIndex={clickable ? 0 : undefined}
      title={clickable ? "点击在右栏定位关联线索" : undefined}
      onClick={clickable ? activate : undefined}
      onKeyDown={
        clickable
          ? (event) => {
              if (event.key === "Enter" || event.key === " ") {
                event.preventDefault();
                activate();
              }
            }
          : undefined
      }
    >
      <div className="msg-head">
        <span className="msg-time">{formatTs(message.ts, false)}</span>
        <span className="msg-inmate">
          {message.inmate_name || "未知犯人"}
          {room ? " · " + room : ""}
        </span>
        <EmotionTendency tendency={tendency} size="sm" />
        {acousticTags.map((tag, index) => (
          <span
            key={tag.label + "-" + index}
            className="msg-acoustic-chip"
            title={acousticTitle(tag)}
          >
            {tag.label}
          </span>
        ))}
      </div>

      <div className="msg-text">
        <SlangText text={message.text} slang={message.slang ?? []} />
      </div>
    </article>
  );
}

function acousticTitle(tag: AcousticTag): string {
  return tag.score === null
    ? "声学标签"
    : "声学标签 · 置信度 " + tag.score.toFixed(2);
}
