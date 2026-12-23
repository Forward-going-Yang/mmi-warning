import { formatTs } from "@wscf/shared";
import { useEffect, useMemo, useRef, useState, type KeyboardEvent } from "react";
import { deviationOf, tendencyOf } from "../lib/emotion";
import {
  normalizeAcousticTags,
  normalizeSlangNotes,
  RELATED_ROLE_LABEL,
  RELATED_ROLE_META,
  type AcousticTag,
  type LocateRequest,
  type MessageClickPayload,
  type RelatedMessageView,
  type ScreenMessageItem,
} from "../lib/clues";
import { PanelDock, PanelWindowButtons, usePanelWindow } from "../lib/panelWindow";
import { DeviationBadge } from "./DeviationBadge";
import { EmotionTendency } from "./EmotionTendency";
import { Panel } from "./Panel";
import { SlangNotes } from "./SlangNotes";
import { SlangText } from "./SlangText";

/** 底部解释面板「逐条播放」联动：滚动并高亮该消息（token 变化即重放）。 */
export interface PlayTarget {
  messageId: number | string;
  token: number;
}

/** 选中线索后的中间列聚焦态：只渲染该线索的关联消息（trigger / evidence）。 */
export interface ClueFocusView {
  clueId: string;
  loading: boolean;
  messages: RelatedMessageView[];
  /** 线索摘要（L1 · 张某某 · 12:00:01），用于面板副标题。 */
  label: string | null;
}

interface MessageColumnProps {
  messages: ScreenMessageItem[];
  /** inmate_id -> 监室：消息本身不带监室，用犯人卡映射补齐「犯人/监室」。 */
  roomByInmate: Record<string, string | null | undefined>;
  /** 点击消息：仅带 clue_id 的消息可点击，用于选中/反选对应线索。 */
  onMessageClick: (payload: MessageClickPayload) => void;
  /** 右栏「定位到消息」：滚动到 ts 最接近的消息并高亮 3 秒。 */
  locate: LocateRequest | null;
  /** 选中线索时只显示关联消息；null 表示实时消息。 */
  focus: ClueFocusView | null;
  /** 退出聚焦（恢复全部实时消息）。 */
  onClearFocus: () => void;
  /** 底部解释面板逐条播放时，中间列联动高亮该消息。 */
  playTarget: PlayTarget | null;
  /** 当前监区/监室/犯人范围文案（null = 全部）。 */
  scopeLabel: string | null;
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
  focus,
  onClearFocus,
  playTarget,
  scopeLabel,
}: MessageColumnProps) {
  const panelWindow = usePanelWindow("实时消息", DOCK_WIDTH, DOCK_HEIGHT);

  const list = useMemo(
    () => [...messages].sort((a, b) => b.ts - a.ts || b.message_id - a.message_id),
    [messages],
  );

  const subtitle = focus
    ? "线索关联消息 · 共 " + focus.messages.length + " 条"
    : (scopeLabel ? scopeLabel + " · " : "全部犯人 · ") + "共 " + list.length + " 条";

  const body = focus ? (
    <FocusMessages
      focus={focus}
      onClear={onClearFocus}
      onMessageClick={onMessageClick}
      locate={locate}
      playTarget={playTarget}
    />
  ) : (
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
  onMessageClick: (payload: MessageClickPayload) => void;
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
  onMessageClick: (payload: MessageClickPayload) => void;
}

/**
 * 实时消息卡（判级 v3）：
 * - 不再渲染等级徽标、不再按等级染色 / 加粗；
 * - 只显示时间、犯人/监室、转写文本、情绪徽标（>50% 且非平静）、声学 chips；
 * - 黑话注释作为卡片内的「摘要 + 明细」块跟在正文后（黑话 N 项 · 仅注释（0 分）/ 不参与定级），
 *   不新增右侧栏；正文命中词由 SlangText 高亮并 hover 提示含义；
 * - 空 acoustic_tags / slang 不渲染任何空节点；
 * - 只有带 clue_id 的消息可点击（联动右栏线索卡选中/高亮）；无 clue_id 的消息不可点击，
 *   不渲染 role=button / tabIndex，也不绑定点击或键盘事件（样式保持不变）。
 */
function MessageCard({ message, room, flashing, onMessageClick }: MessageCardProps) {
  const acousticTags = normalizeAcousticTags(message.acoustic_tags);
  const slangNotes = normalizeSlangNotes(message.slang);
  const tendency = tendencyOf(message);
  const deviation = deviationOf(message);
  const clueId = message.clue_id;

  const activate = () => {
    if (!clueId) return;
    onMessageClick({ clueId, ts: message.ts, messageId: message.message_id });
  };

  return (
    <article
      className={
        "msg" +
        (message.level ? " msg--l" + message.level : "") +
        (clueId ? " msg--clickable" : " msg--clickable-neutral") +
        (flashing ? " msg--flash" : "")
      }
      data-message-id={message.message_id}
      {...(clueId
        ? {
            role: "button" as const,
            tabIndex: 0,
            title: "点击选中/反选关联线索",
            onClick: activate,
            onKeyDown: (event: KeyboardEvent<HTMLElement>) => {
              if (event.key === "Enter" || event.key === " ") {
                event.preventDefault();
                activate();
              }
            },
          }
        : {})}
    >
      <div className="msg-head">
        <span className="msg-time">{formatTs(message.ts, false)}</span>
        {message.level ? (
          <span className={"msg-level msg-level--l" + message.level}>L{message.level}</span>
        ) : clueId ? (
          <span className="msg-hit-pill">命中线索</span>
        ) : null}
        <span className="msg-inmate">
          {message.inmate_name || "未知犯人"}
          {room ? " · " + room : ""}
        </span>
        {deviation ? (
          <DeviationBadge deviation={deviation} size="sm" showScore={deviation.label === "亢奋" || deviation.label === "低落"} />
        ) : (
          <EmotionTendency tendency={tendency} size="sm" />
        )}
        {acousticTags.length > 0
          ? acousticTags.map((tag) => (
              <span key={tag.label} className="msg-acoustic-chip" title={acousticTitle(tag)}>
                {tag.label}
              </span>
            ))
          : null}
      </div>

      <div className="msg-text">
        <SlangText text={message.text} slang={slangNotes} />
      </div>

      {slangNotes.length > 0 ? <SlangNotes notes={slangNotes} /> : null}
    </article>
  );
}

interface FocusMessagesProps {
  focus: ClueFocusView;
  onClear: () => void;
  onMessageClick: (payload: MessageClickPayload) => void;
  locate: LocateRequest | null;
  playTarget: PlayTarget | null;
}

/**
 * 选中线索后的中间列：只渲染 RelatedPayload.messages（trigger / evidence），
 * 按 message_id / ts 与实时消息对齐；点任意一条 = 反选该线索（恢复全部消息）。
 */
function FocusMessages({ focus, onClear, onMessageClick, locate, playTarget }: FocusMessagesProps) {
  const listRef = useRef<HTMLDivElement>(null);
  const [flashKey, setFlashKey] = useState<string | null>(null);
  const flashTimer = useRef<number | undefined>(undefined);
  const locateToken = useRef(-1);
  const playToken = useRef(-1);
  const { messages } = focus;

  useEffect(() => {
    return () => window.clearTimeout(flashTimer.current);
  }, []);

  const flash = (key: string) => {
    setFlashKey(key);
    window.clearTimeout(flashTimer.current);
    flashTimer.current = window.setTimeout(() => setFlashKey(null), HIGHLIGHT_MS);
    window.requestAnimationFrame(() => {
      const element = listRef.current?.querySelector<HTMLElement>('[data-msg-key="' + key + '"]');
      element?.scrollIntoView({ block: "center", behavior: "smooth" });
    });
  };

  // 右栏「定位到消息」：在关联消息里找 ts 最近的一条。
  useEffect(() => {
    if (!locate || locate.token === locateToken.current || messages.length === 0) return;
    locateToken.current = locate.token;
    let best = messages[0];
    for (const message of messages) {
      if (Math.abs(message.ts - locate.ts) < Math.abs(best.ts - locate.ts)) best = message;
    }
    flash(best.key);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [locate, messages]);

  // 底部解释面板「逐条播放」：按 message_id 高亮对应句。
  useEffect(() => {
    if (!playTarget || playTarget.token === playToken.current || messages.length === 0) return;
    playToken.current = playTarget.token;
    const wanted = String(playTarget.messageId);
    const target = messages.find((message) => String(message.message_id ?? "") === wanted);
    if (target) flash(target.key);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [playTarget, messages]);

  if (focus.loading && messages.length === 0) {
    return (
      <div className="empty">
        正在加载线索关联消息…
        <span className="empty-sub">按 message_id / ts 与实时消息匹配</span>
      </div>
    );
  }

  if (messages.length === 0) {
    return (
      <div className="empty">
        该线索没有关联消息
        <span className="empty-sub">上下文句只在右侧解释面板展示</span>
        <button type="button" className="ghost-btn" onClick={onClear}>
          返回全部消息
        </button>
      </div>
    );
  }

  return (
    <>
      <div className="msg-focus-bar">
        <span className="msg-focus-dot" aria-hidden="true" />
        <span className="msg-focus-text">
          仅显示该线索的关联消息{focus.label ? " · " + focus.label : ""}
          <span className="msg-focus-hint"> · 点击任意一条可反选，恢复全部消息</span>
        </span>
        <button type="button" className="ghost-btn" onClick={onClear}>
          返回全部消息
        </button>
      </div>

      <div className="scroll-area msg-list" ref={listRef}>
        {messages.map((message) => (
          <FocusMessageCard
            key={message.key}
            message={message}
            flashing={flashKey === message.key}
            onClick={() =>
              onMessageClick({
                clueId: focus.clueId,
                ts: message.ts,
                messageId: message.message_id,
              })
            }
          />
        ))}
      </div>
    </>
  );
}

interface FocusMessageCardProps {
  message: RelatedMessageView;
  flashing: boolean;
  onClick: () => void;
}

/** 关联消息卡：角色（触发句/证据句）+ 时间 + 转写；整条高亮，点击反选线索。 */
function FocusMessageCard({ message, flashing, onClick }: FocusMessageCardProps) {
  const meta = RELATED_ROLE_META[message.role];

  return (
    <article
      className={
        "msg msg--clickable" +
        (message.role === "trigger" ? " msg--related-trigger" : " msg--related") +
        (flashing ? " msg--flash msg--related-flash" : "")
      }
      data-msg-key={message.key}
      style={{
        borderLeftColor: meta.color,
        background:
          message.role === "trigger"
            ? "linear-gradient(90deg, rgba(255,93,93,0.12), rgba(22,31,46,0.92) 60%)"
            : "linear-gradient(90deg, rgba(77,163,255,0.1), rgba(22,31,46,0.92) 60%)",
      }}
      role="button"
      tabIndex={0}
      title="点击反选该线索，恢复全部实时消息"
      onClick={onClick}
      onKeyDown={(event) => {
        if (event.key === "Enter" || event.key === " ") {
          event.preventDefault();
          onClick();
        }
      }}
    >
      <div className="msg-head">
        <span
          className="msg-role-chip"
          style={{ color: meta.color, background: meta.bg, borderColor: meta.border }}
        >
          {RELATED_ROLE_LABEL[message.role]}
        </span>
        <span className="msg-time">{message.ts ? formatTs(message.ts, false) : "—"}</span>
        {message.node_id ? <span className="msg-device">节点 {message.node_id}</span> : null}
        {message.audio_available ? <span className="msg-audio-dot" title="有音频" /> : null}
      </div>

      <div className="msg-text">{message.text || "（空转写）"}</div>
    </article>
  );
}

function acousticTitle(tag: AcousticTag): string {
  return tag.score === null ? "声学标签" : "声学标签 · 置信度 " + tag.score.toFixed(2);
}
