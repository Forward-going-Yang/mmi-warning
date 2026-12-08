import { ApiError, clockParts, formatTs } from "@wscf/shared";
import { useEffect, useMemo, useRef, useState } from "react";
import { useNow } from "../hooks/useNow";
import type { ClueFeed } from "../hooks/useClues";
import { audioUrl, describeAudioPlaybackError } from "../lib/audio";
import {
  CLUE_LEVEL_META,
  CLUE_STATUS_META,
  contextRoleLabel,
  isCurrentContextRole,
  riskMetaOf,
  type ClueContextRef,
  type ClueHighlight,
  type ClueItem,
} from "../lib/clues";
import { PanelDock, PanelWindowButtons, usePanelWindow } from "../lib/panelWindow";
import { LevelBadge } from "./LevelBadge";
import { Panel } from "./Panel";

interface RightColumnProps {
  feed: ClueFeed;
  /** 左栏点击带 clue_id 的消息后，滚动并高亮对应线索卡 3 秒。 */
  highlight: ClueHighlight | null;
  onLocateMessage: (clue: ClueItem) => void;
  onReview: (clueId: string) => Promise<void>;
  /** 音频播放失败提示（区分已过期 / 不可用）。 */
  onAudioError: (message: string) => void;
}

const DOCK_WIDTH = 620;
const DOCK_HEIGHT = 980;
const HIGHLIGHT_MS = 3000;

/** 右栏 · 三级判断（线索卡）：线索按时间倒序，点击可定位消息、标记已复核。 */
export function RightColumn({
  feed,
  highlight,
  onLocateMessage,
  onReview,
  onAudioError,
}: RightColumnProps) {
  const panelWindow = usePanelWindow("三级判断", DOCK_WIDTH, DOCK_HEIGHT);
  const list = useMemo(
    () => [...feed.clues].sort((a, b) => b.ts - a.ts || a.clue_id.localeCompare(b.clue_id)),
    [feed.clues],
  );

  const subtitle =
    "线索卡 · 倒序 · 当前 " + list.length + " 条" + (feed.source === "state" && feed.error ? " · 快照数据" : "");

  const body = (
    <RightBody
      clues={list}
      feed={feed}
      highlight={highlight}
      onLocateMessage={onLocateMessage}
      onReview={onReview}
      onAudioError={onAudioError}
    />
  );

  return (
    <>
      <Panel
        rootRef={panelWindow.anchorRef}
        title="三级判断"
        subtitle={subtitle}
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

interface RightBodyProps {
  clues: ClueItem[];
  feed: ClueFeed;
  highlight: ClueHighlight | null;
  onLocateMessage: (clue: ClueItem) => void;
  onReview: (clueId: string) => Promise<void>;
  onAudioError: (message: string) => void;
}

function RightBody({
  clues,
  feed,
  highlight,
  onLocateMessage,
  onReview,
  onAudioError,
}: RightBodyProps) {
  const cardRefs = useRef(new Map<string, HTMLElement>());
  const consumedToken = useRef(-1);
  const flashTimer = useRef<number | undefined>(undefined);
  const [flashId, setFlashId] = useState<string | null>(null);

  useEffect(() => {
    return () => window.clearTimeout(flashTimer.current);
  }, []);

  // 左栏点击消息 -> 右栏高亮线索卡；若线索暂未进入当前筛选结果，等下一轮数据到齐再高亮。
  useEffect(() => {
    if (!highlight || highlight.token === consumedToken.current) return;
    if (!clues.some((clue) => clue.clue_id === highlight.clueId)) return;
    consumedToken.current = highlight.token;
    const clueId = highlight.clueId;
    setFlashId(clueId);
    window.clearTimeout(flashTimer.current);
    flashTimer.current = window.setTimeout(() => setFlashId(null), HIGHLIGHT_MS);
    window.requestAnimationFrame(() => {
      cardRefs.current.get(clueId)?.scrollIntoView({ block: "center", behavior: "smooth" });
    });
  }, [highlight, clues]);

  return (
    <>
      <ClockHero />
      {feed.error && clues.length > 0 ? (
        <div className="clue-source-hint">线索接口不可用，当前显示大屏快照数据</div>
      ) : null}
      {clues.length === 0 ? (
        <div className="empty">
          暂无线索
          <span className="empty-sub">
            {feed.loading
              ? "正在加载线索…"
              : feed.error
                ? "线索接口未就绪，等待后端接入…"
                : "需要复核的线索会在这里按时间倒序展示"}
          </span>
        </div>
      ) : (
        <div className="scroll-area clue-list">
          {clues.map((clue) => (
            <ClueCard
              key={clue.clue_id}
              clue={clue}
              flashing={flashId === clue.clue_id}
              cardRef={(element) => {
                if (element) cardRefs.current.set(clue.clue_id, element);
                else cardRefs.current.delete(clue.clue_id);
              }}
              onLocateMessage={onLocateMessage}
              onReview={onReview}
              onAudioError={onAudioError}
            />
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

interface ClueCardProps {
  clue: ClueItem;
  flashing: boolean;
  cardRef: (element: HTMLElement | null) => void;
  onLocateMessage: (clue: ClueItem) => void;
  onReview: (clueId: string) => Promise<void>;
  onAudioError: (message: string) => void;
}

/**
 * 线索卡（判级 v3）：
 * 等级色块 L1 红 / L2 黄 / L3 灰 + 风险方向 + 犯人/监室/时间 + 状态
 * + 一行 chair_summary + 可展开 context_refs（前一句/当前句/后一句）
 * + 播放（Audio 播放 /api/clues/{id}/audio，再次点击停止）/ 定位到消息 / 已复核。
 */
function ClueCard({
  clue,
  flashing,
  cardRef,
  onLocateMessage,
  onReview,
  onAudioError,
}: ClueCardProps) {
  const [expanded, setExpanded] = useState(false);
  const [reviewing, setReviewing] = useState(false);
  const [reviewError, setReviewError] = useState<string | null>(null);
  const [playing, setPlaying] = useState(false);
  const audioRef = useRef<HTMLAudioElement | null>(null);
  const audioFailedRef = useRef(false);

  /** 停止并释放当前 Audio 对象（再次点击 / 播放结束 / 卸载共用）。 */
  const stopAudio = () => {
    const element = audioRef.current;
    if (element) {
      element.onplaying = null;
      element.onended = null;
      element.onerror = null;
      element.pause();
      element.removeAttribute("src");
      element.load();
    }
    audioRef.current = null;
    setPlaying(false);
  };

  useEffect(() => {
    return () => {
      const element = audioRef.current;
      if (element) {
        element.pause();
        element.removeAttribute("src");
        element.load();
      }
      audioRef.current = null;
    };
  }, []);

  /** 播放失败：停止并取错误体，弹区分过期/不可用的 toast（只报一次）。 */
  const reportAudioFailure = () => {
    if (audioFailedRef.current) return;
    audioFailedRef.current = true;
    stopAudio();
    void describeAudioPlaybackError(clue.clue_id).then(onAudioError);
  };

  const handleAudio = () => {
    if (!clue.audio_available) return;
    if (playing) {
      stopAudio();
      return;
    }
    stopAudio();
    audioFailedRef.current = false;
    setPlaying(true); // 点击即进「播放中…」，缓冲期间再次点击可直接停止
    const element = new Audio(audioUrl(clue.clue_id));
    audioRef.current = element;
    element.onplaying = () => setPlaying(true);
    element.onended = () => stopAudio();
    element.onerror = () => reportAudioFailure();
    element.play().catch(() => reportAudioFailure());
  };

  const levelMeta = clue.level ? CLUE_LEVEL_META[clue.level] : null;
  const statusMeta = CLUE_STATUS_META[clue.grade_status];
  const risk = riskMetaOf(clue);
  const canReview = clue.grade_status === "pending";
  const reviewLabel = canReview
    ? reviewing
      ? "复核中…"
      : "已复核"
    : clue.grade_status === "reviewed"
      ? "已复核 ✓"
      : "已关闭";

  const handleReview = () => {
    if (!canReview || reviewing) return;
    setReviewing(true);
    setReviewError(null);
    onReview(clue.clue_id)
      .catch((err: unknown) => {
        if (err instanceof ApiError && err.status === 401) {
          setReviewError("后端要求登录后才能复核（大屏免登录，等待后端放开或注入 token）");
          return;
        }
        setReviewError(err instanceof Error ? err.message : String(err));
      })
      .finally(() => setReviewing(false));
  };

  return (
    <article
      className={
        "clue" +
        (clue.level ? " clue--lv" + clue.level : "") +
        (flashing ? " clue--flash" : "")
      }
      ref={cardRef}
      style={levelMeta ? { borderLeftColor: levelMeta.color } : undefined}
    >
      <div className="clue-head">
        <LevelBadge level={clue.level} size="sm" tone="clue" />
        <span className="clue-risk" style={{ color: risk.color }}>
          {risk.label}
        </span>
        <span className="clue-who">
          {clue.inmate_name || "未知犯人"}
          {clue.room ? " · " + clue.room : " · 监室未定"}
        </span>
        <span className="clue-time">{formatTs(clue.ts, false)}</span>
        {clue.demo ? <span className="clue-demo">案例回放</span> : null}
        <span
          className="clue-status"
          style={{
            color: statusMeta.color,
            background: statusMeta.bg,
            borderColor: statusMeta.border,
          }}
        >
          {statusMeta.label}
        </span>
      </div>

      <div className="clue-summary" title={clue.chair_summary ?? undefined}>
        {clue.chair_summary || "（无依据摘要）"}
      </div>

      {clue.time_label || clue.rule_version === "legacy" || clue.evidence.length > 0 ? (
        <div className="clue-chips">
          {clue.time_label ? <span className="clue-chip clue-chip--time">{clue.time_label}</span> : null}
          {clue.rule_version === "legacy" ? (
            <span className="clue-chip clue-chip--legacy" title="旧规则线索，默认被“仅新线索”过滤">
              旧规则
            </span>
          ) : null}
          {clue.evidence.slice(0, 3).map((item, index) => (
            <span
              className="clue-chip"
              key={item.factor + "-" + index}
              title={item.detail || item.label}
            >
              {item.label}
            </span>
          ))}
        </div>
      ) : null}

      {expanded ? <ClueContext refs={clue.context_refs} /> : null}

      <div className="clue-actions">
        <button
          type="button"
          className={"clue-btn clue-btn--audio" + (playing ? " active" : "")}
          disabled={!clue.audio_available}
          aria-pressed={playing}
          title={
            !clue.audio_available
              ? "无音频"
              : playing
                ? "停止播放"
                : "播放该线索的音频片段（边缘保留 7 天）"
          }
          onClick={handleAudio}
        >
          {!clue.audio_available ? "无音频" : playing ? "播放中…" : "播放"}
        </button>
        <button
          type="button"
          className="clue-btn"
          title="在左栏实时消息中定位并高亮最接近的一句"
          onClick={() => onLocateMessage(clue)}
        >
          定位到消息
        </button>
        {clue.context_refs.length > 0 ? (
          <button
            type="button"
            className={"clue-btn" + (expanded ? " active" : "")}
            aria-expanded={expanded}
            onClick={() => setExpanded((previous) => !previous)}
          >
            {expanded ? "收起上下文" : "展开上下文"}
          </button>
        ) : null}
        <button
          type="button"
          className={"clue-btn clue-btn--review" + (canReview ? "" : " done")}
          disabled={!canReview || reviewing}
          title={canReview ? "标记为已复核" : "该线索已处理"}
          onClick={handleReview}
        >
          {reviewLabel}
        </button>
      </div>

      {reviewError ? <div className="clue-error">复核失败：{reviewError}</div> : null}
    </article>
  );
}

function ClueContext({ refs }: { refs: ClueContextRef[] }) {
  if (refs.length === 0) {
    return <div className="clue-context clue-context--empty">（无上下文引用）</div>;
  }
  return (
    <div className="clue-context">
      {refs.map((ref, index) => (
        <div
          key={index}
          className={"clue-context-row" + (isCurrentContextRole(ref.role) ? " current" : "")}
        >
          <span className="clue-context-role">{contextRoleLabel(ref.role)}</span>
          {ref.ts !== null ? (
            <span className="clue-context-time">{formatTs(ref.ts, false)}</span>
          ) : null}
          <span className="clue-context-text">{ref.text || "（空）"}</span>
        </div>
      ))}
    </div>
  );
}
