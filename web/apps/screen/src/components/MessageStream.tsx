import {
  memo,
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type KeyboardEvent,
} from "react";
import { predictFineEmotion } from "../lib/fineEmotion";
import { describeMessageAudioError, messageAudioUrl } from "../lib/audio";
import { SingleAudioPlayer, type AudioElementLike } from "../lib/audioPlayer";
import {
  filterMessagesByLevels,
  normalizeAcousticTags,
  normalizeSlangNotes,
  type AcousticTag,
  type ClueLevelFilter,
  type ScreenMessageItem,
  type SlangNote,
} from "../lib/clues";
import { isCapabilityOff, type CapabilityMap } from "../lib/degradation";
import { focusBannerText, type FocusedClue } from "../lib/focus";
import {
  fetchScreenRecording,
  nextRecordingEnabled,
  screenRecordingButtonView,
  screenRecordingErrorMessage,
  toggleScreenRecordingRemote,
  type ScreenRecordingScope,
  type ScreenRecordingState,
} from "../lib/recording";
import { messageReviewTarget, type ReviewKind } from "../lib/review";
import { formatMsgTime, formatMsgTimeTitle } from "../lib/time";
import { isSceneExcluded, sceneExcludedTooltip } from "../lib/scene";
import { FineEmotionTag } from "./FineEmotionTag";
import { IconSpeaker, IconStop } from "./icons";
import { SlangText } from "./SlangText";

/** 距顶部不超过该值视为「停在顶部」（R2/R6：新消息自然置顶，不弹按钮）。 */
const TOP_THRESHOLD = 8;
/** 距底部不超过该值即触发加载更早历史（R5，约 400px）。 */
const LOAD_MORE_THRESHOLD = 400;
/** 黑话关闭（vector 能力关）时传给 SlangText 的空数组：正文照常，仅去掉高亮注释。 */
const NO_SLANG: SlangNote[] = [];

interface Props {
  /** 倒序消息（ts DESC, message_id DESC），最新在最上面（R1）。 */
  messages: readonly ScreenMessageItem[];
  /** 当前选中监室（App.filters.cellId）：板子录音按钮只控制该范围；为空表示未选中监室。 */
  cellId: string | null;
  /** 当前选中犯人（App.filters.inmateId）：与 cellId 都为空时按钮禁用并提示选择。 */
  inmateId: string | null;
  /**
   * AI-6 能力开关（null = 旧后端未知，不隐藏任何模块）：
   * emotion 关闭隐藏偏离徽标，acoustic 关闭隐藏声学 chips，vector 关闭隐藏黑话注释；
   * 转写正文始终保留。
   */
  capabilities: CapabilityMap | null;
  /** inmate_id -> 监室：消息本身不带监室，用树/犯人卡补齐。 */
  roomByInmate: Record<string, string | null | undefined>;
  /** 当前锁定的线索；其消息行高亮（消息本身不判级、不改色）。 */
  selectedClueId: string | null;
  /** 8502 聚焦：非空时只显示该线索的相关消息（顶部显示“正在查看 + 返回全部”）。 */
  focusedClue: FocusedClue | null;
  /** 退出聚焦（返回全部消息）。 */
  onExitFocus: () => void;
  /** 合并卡选中时，merged_messages 对应消息行一并高亮（P1-1 R7）。 */
  highlightMessageIds?: ReadonlySet<number>;
  /** 点击消息：仅带 clue_id 的消息可点，用于锁定/取消线索。 */
  onMessageClick: (clueId: string) => void;
  /** 当前监区/监室/犯人范围文案（null = 全部）。 */
  scopeLabel: string | null;
  /**
   * 等级多选（R2/R3）：历史页由后端过滤；实时消息合并前已过滤，
   * 这里再兜底一次「不命中不入列表」，消息行仍然不展示等级。
   */
  levels: ClueLevelFilter;
  /** 当前筛选范围总条数（R4：顶部「共 N 条」，不是已加载数）。 */
  total: number;
  /** 是否还有更早历史（R5）。 */
  hasMore: boolean;
  /** 首屏 / 切换范围加载中。 */
  loading: boolean;
  /** 向下翻页加载中。 */
  loadingMore: boolean;
  /** 消息加载错误（保留已加载数据，只在底部提示）。 */
  error: string | null;
  /** 触底加载更早 30 条（R5）。 */
  onLoadMore: () => void;
  /** 筛选范围标识：变化时滚动回顶并清空「有新消息」按钮（R2/R7）。 */
  scopeKey: string;
  /** 当前面板是否全屏。 */
  fullscreen?: boolean;
  /** 切换全屏。 */
  onToggleFullscreen?: () => void;
  /** 2026-12-21 复核页：点消息「复核」只打开复核页并选中对应复核项，不聚焦（合同 §5.1）。 */
  onMessageReview?: (kind: ReviewKind, id: string) => void;
  /** 2026-12-21 复核页：实时消息标题栏「复核」总入口，打开复核页列表（无 seed）。 */
  onOpenReview?: () => void;
}

function acousticTitle(tag: AcousticTag): string {
  return tag.score === null ? "声学标签" : "声学标签 · 置信度 " + tag.score.toFixed(2);
}

/** 底部加载状态文案：加载中 / 加载更早 / 已加载全部（R5）。 */
function footText(
  error: string | null,
  loading: boolean,
  loadingMore: boolean,
  hasMore: boolean,
  count: number,
  focused: boolean,
): string {
  if (error) return "加载失败：" + error;
  if (loading) return "加载中…";
  if (loadingMore) return "正在加载更早消息…";
  if (hasMore) return "向下滚动加载更早消息";
  if (focused) return count > 0 ? "已显示全部相关消息" : "";
  if (count > 0) return "已加载全部历史消息";
  return "";
}

/** 喇叭按钮 title：播放中提示停止；有音频时长则标注秒数（仅提示，不影响播放）。 */
function audioButtonTitle(playing: boolean, durationMs: number | null): string {
  if (playing) return "停止播放";
  if (typeof durationMs === "number" && Number.isFinite(durationMs) && durationMs > 0) {
    return "播放音频（" + (durationMs / 1000).toFixed(1) + " 秒）";
  }
  return "播放音频";
}

/**
 * 实时消息流（P-002 三区之一）：只读全部转写，灰色行，不判级、不过滤、不隐藏。
 *
 * 2026-12-15 大屏消息流改造（需求 R1–R8）：
 * - R1 倒序渲染（最新在上），不再本地排序、不再按 300 行截断 DOM；
 * - R2 打开/切换范围停在顶部（最新），新范围重置滚动；
 * - R3 时间 `YYYY-MM-DD HH:MM`，悬停 title 到秒；
 * - R4 顶部「共 N 条」取筛选范围总数；
 * - R5 向下触底自动 onLoadMore，底部显示加载状态；
 * - R6 停在顶部时新消息自然出现在顶部；已下翻则补偿滚动保持可视内容不跳，
 *   并显示「↑ 有新消息」悬浮按钮，点击回顶（首次加载不显示）；
 * - R8 由 v2.css 的 content-visibility 兜底长列表滚动性能。
 * 每条消息仍展示「转写 + 情绪/偏离徽标 + 声学 chips + 黑话注释」，但不显示 L1/L2/L3。
 *
 * 2026-12-18 消息卡精简（总计划 §1.5）：删除消息头「命中线索」徽标与信息行右侧黑话 chip，
 * 保留正文黑话高亮、下方黑话注释框、点击锁定线索与选中/合并高亮，不加场景内标签。
 */
export const MessageStream = memo(function MessageStream({
  messages,
  cellId,
  inmateId,
  capabilities,
  roomByInmate,
  selectedClueId,
  focusedClue,
  onExitFocus,
  highlightMessageIds,
  onMessageClick,
  scopeLabel,
  levels,
  total,
  hasMore,
  loading,
  loadingMore,
  error,
  onLoadMore,
  scopeKey,
  fullscreen = false,
  onToggleFullscreen,
  onMessageReview,
  onOpenReview,
}: Props) {
  /** AI-6 降级：能力明确关闭时隐藏对应模块；unknown（null / 缺 key）不隐藏。 */
  const emotionOff = isCapabilityOff(capabilities, "emotion");
  const acousticOff = isCapabilityOff(capabilities, "acoustic");
  const slangOff = isCapabilityOff(capabilities, "vector");
  const bodyRef = useRef<HTMLDivElement | null>(null);
  /**
   * 8502 消息级音频（合同 §3）：单 Audio 实例（SingleAudioPlayer 懒创建，只 new 一次）；
   * 点同一喇叭停止、点另一条自动停上一条；失败经 onChange 给出可读提示。
   */
  const [playingMessageId, setPlayingMessageId] = useState<number | null>(null);
  const [audioError, setAudioError] = useState<{ key: number; text: string } | null>(null);
  /** 隐藏挂载点：把 new Audio() 的单实例挂进来（脱离 DOM 也能播；挂载后播放态可观测）。 */
  const audioHostRef = useRef<HTMLDivElement | null>(null);
  const playerRef = useRef<SingleAudioPlayer<number> | null>(null);
  if (playerRef.current === null) {
    playerRef.current = new SingleAudioPlayer<number>({
      // 必须用 new Audio() 懒创建：单 Audio 实例；同一元素换 src，切条自动停上一条。
      createAudio: () => {
        const audio = new Audio();
        try {
          audioHostRef.current?.appendChild(audio);
        } catch {
          /* 保持脱离 DOM 的单实例（不影响播放） */
        }
        return audio as unknown as AudioElementLike;
      },
      resolveError: (messageId) => describeMessageAudioError(messageId),
      onChange: (key, failure) => {
        setPlayingMessageId(key);
        setAudioError(failure ? { key: failure.key, text: failure.text } : null);
      },
    });
  }
  /** 切换范围/聚焦线索时停止当前音频（避免继续播放已被筛掉的消息）。 */
  const lastScopeKeyRef = useRef(scopeKey);
  useEffect(() => {
    if (lastScopeKeyRef.current === scopeKey) return;
    lastScopeKeyRef.current = scopeKey;
    playerRef.current?.stop();
  }, [scopeKey]);
  useEffect(() => {
    return () => {
      playerRef.current?.dispose();
    };
  }, []);
  /** 清理当前显示：只隐藏当前屏、不删库；localStorage 记住清理时刻，刷新后仍隐藏旧消息。 */
  const CLEAR_KEY = "wscf.screen.messages.clearedAt";
  const [clearedAt, setClearedAt] = useState<number>(() => {
    try {
      return Number(window.localStorage.getItem(CLEAR_KEY) || 0) || 0;
    } catch {
      return 0;
    }
  });
  /**
   * 板子录音（2026-12-20）：大屏按钮只控制「当前选中监室/犯人」的板子，不控制边缘采集。
   * - 1s 轮询 /api/screen/recording 的真实状态，后台 1s 轮询 /api/recording，任一页面
   *   切换后另一页面下一轮就能看到真实状态（不缓存、不伪造）；
   * - 8502 合同 §3：仅选中犯人（inmateId 非空）时才渲染按钮；选监室不显示；
   * - 离线/读取失败：只显示“离线”且禁用，不展示技术错误长文案；
   * - 读取/操作失败：不更新开关状态（失败不得假切换），只显示明确错误。
   */
  const recordingScope = useMemo<ScreenRecordingScope>(
    () => (inmateId ? { cellId, inmateId } : { cellId: null, inmateId: null }),
    [cellId, inmateId],
  );
  /** 8502：按钮只在选中犯人时出现/轮询；仅选监室不显示。 */
  const hasRecordingScope = Boolean(inmateId);
  const [recording, setRecording] = useState<ScreenRecordingState | null>(null);
  const [recordingBusy, setRecordingBusy] = useState(false);
  const [recordingError, setRecordingError] = useState<string | null>(null);
  /** 请求序号：切换范围/切换后让在途轮询结果过期，避免旧状态覆盖新范围状态。 */
  const recordingSeqRef = useRef(0);
  const recordingBusyRef = useRef(false);
  /** 上一次轮询 GET 是否仍在途：1s 轮询 + 板子不可达（单次最长 3s）时不叠请求。 */
  const recordingFetchingRef = useRef(false);
  useEffect(() => {
    // 范围变化：清空上一范围状态，绝不把 A 监室的录音状态显示到 B 监室。
    recordingSeqRef.current += 1;
    setRecording(null);
    setRecordingError(null);
    if (!hasRecordingScope) return;
    let alive = true;
    const load = async (): Promise<void> => {
      // 切换请求在途时跳过轮询，避免旧状态回填把刚切换的按钮“改回去”。
      // 上一次读取未返回时也跳过（板子不可达时单次可到 3s，避免请求叠罗汉）。
      if (recordingBusyRef.current || recordingFetchingRef.current) return;
      recordingFetchingRef.current = true;
      const seq = ++recordingSeqRef.current;
      try {
        const state = await fetchScreenRecording(recordingScope);
        if (!alive || seq !== recordingSeqRef.current) return;
        setRecording(state);
        setRecordingError(null);
      } catch (error) {
        // 板子不可达 / available=false：清空已知状态（不展示可能过期的 on/off），只显示明确错误。
        if (!alive || seq !== recordingSeqRef.current) return;
        setRecording(null);
        setRecordingError(screenRecordingErrorMessage(error));
      } finally {
        recordingFetchingRef.current = false;
      }
    };
    void load();
    const timer = window.setInterval(() => {
      if (typeof document === "undefined" || !document.hidden) void load();
    }, 1_000);
    return () => {
      alive = false;
      window.clearInterval(timer);
    };
  }, [hasRecordingScope, recordingScope]);
  /**
   * R3：等级联动兜底过滤（后端历史页已过滤；实时消息在 hook 里已过滤）。
   * 8502 聚焦态：只显示 clue_id 查询返回的相关消息，忽略等级筛选与“清理当前显示”时刻。
   */
  const visibleMessages = useMemo(
    () =>
      filterMessagesByLevels(messages, focusedClue ? [] : levels).filter(
        // 去规则化（2026-12-15）：隐藏 source='clue' 的系统判级摘要；
        // 后端 SQL 已排除，这里兜底旧后端/脏数据（缺失 source 视为真实语音保留）。
        (message) => message.source !== "clue" && (focusedClue !== null || message.ts > clearedAt),
      ),
    [messages, levels, clearedAt, focusedClue],
  );
  /** 已下翻时出现「↑ 有新消息」（R6）；首次加载/回顶后清除。 */
  const [hasNew, setHasNew] = useState(false);

  const clearDisplay = useCallback(() => {
    const now = Date.now();
    setClearedAt(now);
    try {
      window.localStorage.setItem(CLEAR_KEY, String(now));
    } catch {
      // localStorage 不可用时仅当前会话生效
    }
    setHasNew(false);
    const body = bodyRef.current;
    if (body) body.scrollTop = 0;
  }, []);

  const toggleRecording = useCallback(async (): Promise<void> => {
    if (!hasRecordingScope || recordingBusy || recording === null || recording.available !== true) {
      return;
    }
    // off -> 启动；on/mixed -> 全部暂停（按钮文案见 screenRecordingButtonView）。
    const enabled = nextRecordingEnabled(recording);
    setRecordingBusy(true);
    recordingBusyRef.current = true;
    // 使在途 GET 结果过期（旧状态不能覆盖本次服务端结果）。
    const seq = ++recordingSeqRef.current;
    try {
      const result = await toggleScreenRecordingRemote(enabled, recordingScope);
      if (seq !== recordingSeqRef.current) return;
      if (result.ok) {
        // 成功：以服务端回读的聚合状态为准。
        setRecording(result.state);
        setRecordingError(null);
      } else {
        // 失败（含 HTTP 200 + available=false）：不回填开关，只显示明确错误。
        setRecordingError(result.error);
      }
    } finally {
      setRecordingBusy(false);
      recordingBusyRef.current = false;
    }
  }, [hasRecordingScope, recording, recordingBusy, recordingScope]);
  /** 8502 喇叭：仅播放/停止音频，不触发聚焦；同一 Audio 实例由 SingleAudioPlayer 管理。 */
  const toggleMessageAudio = useCallback((messageId: number): void => {
    void playerRef.current?.toggle(messageId, messageAudioUrl(messageId));
  }, []);
  /**
   * 上一帧的滚动高度与首条 message_id：
   * 新消息插到顶部时用 scrollHeight 差值补偿 scrollTop，保证可视内容不跳（R6）。
   */
  const metricsRef = useRef({
    scrollHeight: 0,
    firstId: null as number | null,
    scopeKey,
    hadMessages: false,
  });

  /** 回到顶部并清除「有新消息」（R6 按钮点击）。 */
  const scrollToTop = useCallback(() => {
    const body = bodyRef.current;
    if (body) body.scrollTop = 0;
    setHasNew(false);
  }, []);

  // R2/R6：范围切换回顶；新消息插入顶部时保持可视内容不跳 / 提示有新消息。
  useLayoutEffect(() => {
    const body = bodyRef.current;
    if (!body) return;
    const previous = metricsRef.current;
    const firstId =
      visibleMessages.length > 0 ? visibleMessages[0].message_id : null;
    const scrollHeight = body.scrollHeight;

    if (scopeKey !== previous.scopeKey) {
      // R2/R7：切换监区/监室/犯人 → 回到顶部（最新），清空新消息提示。
      body.scrollTop = 0;
      setHasNew(false);
      metricsRef.current = {
        scrollHeight,
        firstId,
        scopeKey,
        hadMessages: visibleMessages.length > 0,
      };
      return;
    }

    // 首次加载（上一帧为空）不算新消息，不弹按钮；一条消息都没加载出来时也不处理。
    const isNewMessage =
      previous.hadMessages && firstId !== null && firstId !== previous.firstId;
    if (isNewMessage) {
      if (body.scrollTop <= TOP_THRESHOLD) {
        // 原本停在顶部：保持 scrollTop=0，新消息自然出现在顶部。
        body.scrollTop = 0;
        setHasNew(false);
      } else {
        // 已下翻：按新增高度补偿，保持当前可视内容不跳（R6）；并提示有新消息。
        const delta = scrollHeight - previous.scrollHeight;
        if (delta > 0) body.scrollTop += delta;
        setHasNew(true);
      }
    }

    metricsRef.current = {
      scrollHeight,
      firstId,
      scopeKey,
      hadMessages: visibleMessages.length > 0,
    };
  }, [visibleMessages, scopeKey]);

  /** 滚动：回到顶部时清除「有新消息」；触底时加载更早历史（R5/R6）。 */
  const handleScroll = useCallback(() => {
    const body = bodyRef.current;
    if (!body) return;
    // content-visibility 会让离屏行在渲染后修正高度；滚动时刷新基准，
    // 避免后续「新消息补偿」用到过期的 scrollHeight（R6/R8）。
    metricsRef.current.scrollHeight = body.scrollHeight;
    if (body.scrollTop <= TOP_THRESHOLD) {
      setHasNew((value) => (value ? false : value));
    }
    if (body.scrollHeight - body.scrollTop - body.clientHeight <= LOAD_MORE_THRESHOLD) {
      onLoadMore();
    }
  }, [onLoadMore]);

  // R5：首屏/翻页后内容仍不足一屏（没有滚动条）时补一页，否则永远触发不了触底。
  useEffect(() => {
    const body = bodyRef.current;
    if (!body) return;
    if (error || loading || loadingMore || !hasMore || visibleMessages.length === 0) return;
    if (body.scrollHeight - body.scrollTop - body.clientHeight <= LOAD_MORE_THRESHOLD) {
      onLoadMore();
    }
  }, [visibleMessages, error, loading, loadingMore, hasMore, onLoadMore]);

  const focused = focusedClue !== null;
  const footer = footText(error, loading, loadingMore, hasMore, visibleMessages.length, focused);
  const displayTotal = focused || clearedAt > 0 ? visibleMessages.length : total;
  /** 按钮展示口径由纯函数统一决定（选中犯人才渲染；离线显示“离线”并禁用；失败不伪造 on/off）。 */
  const recordingView = screenRecordingButtonView({
    hasSelection: hasRecordingScope,
    busy: recordingBusy,
    state: recording,
    error: recordingError,
  });
  const recordingLabel = recordingView.status === "disabled" ? "离线" : recordingView.label;

  return (
    <section className="v2-panel v2-stream" aria-label="实时消息">
      <header className={"v2-p-head v2-stream-head" + (focused ? " is-focus" : "")}>
        {focusedClue ? (
          <div className="v2-focus-banner" data-testid="focus-banner">
            <h2 title={focusBannerText(focusedClue.label)}>
              {focusBannerText(focusedClue.label)}
            </h2>
            <span className="v2-focus-meta">仅显示相关消息 · 共 {displayTotal} 条</span>
            <button
              type="button"
              className="v2-focus-exit"
              data-testid="focus-exit"
              onClick={onExitFocus}
              title="返回全部实时消息（ESC）"
            >
              返回全部
            </button>
          </div>
        ) : (
          <>
            <h2>实时消息</h2>
            <span className="v2-tag">只读 · 全部转写</span>
            <span className="v2-mut">
              {(scopeLabel ? scopeLabel + " · " : "全部犯人 · ") + "共 " + displayTotal + " 条"}
              {clearedAt > 0 ? " · 已清理" : ""}
            </span>
          </>
        )}
        <div className="v2-stream-actions">
          {/* 2026-12-21 复核页总入口：打开复核列表（无 seed）；不改变主屏状态。 */}
          {onOpenReview ? (
            <button
              type="button"
              className="v2-review-entry"
              data-testid="open-review-btn"
              title="复核：情绪标签 + 风险线索"
              onClick={onOpenReview}
            >
              复核
            </button>
          ) : null}
          {onToggleFullscreen ? (
            <button type="button" className="v2-fullscreen-btn" onClick={onToggleFullscreen}>
              {fullscreen ? "⛶ 退出全屏" : "⛶ 全屏"}
            </button>
          ) : null}
          {/* 8502 合同 §3：板子按钮仅 filters.inmateId 非空才渲染；选监室隐藏；离线只显示“离线”且禁用。 */}
          {inmateId ? (
            <button
              type="button"
              className={"v2-capture-btn" + (recordingView.active ? " is-on" : "")}
              disabled={recordingView.disabled}
              title={recordingView.title}
              data-testid="board-record-btn"
              data-capture-state={recordingView.status}
              data-recording-state={recordingView.status}
              onClick={() => { void toggleRecording(); }}
            >
              <span className="v2-capture-dot" />
              {recordingLabel}
            </button>
          ) : null}
          {focused ? null : (
            <button
              type="button"
              className="v2-clear-btn"
              onClick={() => {
                if (clearedAt > 0) {
                  setClearedAt(0);
                  try { window.localStorage.removeItem(CLEAR_KEY); } catch { /* noop */ }
                  setHasNew(false);
                  const body = bodyRef.current;
                  if (body) body.scrollTop = 0;
                } else {
                  clearDisplay();
                }
              }}
              title={clearedAt > 0 ? "恢复被清理的消息（不改变数据库）" : "只清空当前显示，不删除数据库消息"}
            >
              {clearedAt > 0 ? "恢复显示" : "清理当前显示"}
            </button>
          )}
        </div>
      </header>
      <div className="v2-stream-body" ref={bodyRef} onScroll={handleScroll}>
        {visibleMessages.length === 0 ? (
          <div className="v2-empty">
            {loading
              ? focused
                ? "正在加载相关消息…"
                : "正在加载消息…"
              : error
                ? "消息加载失败"
                : focused
                  ? "该线索暂无相关消息"
                  : clearedAt > 0
                    ? "已清理，等待新消息…"
                    : levels.length > 0
                      ? "当前等级筛选下暂无消息"
                      : "暂无实时消息"}
          </div>
        ) : (
          visibleMessages.map((message, messageIndex) => {
            const clueId = message.clue_id ?? null;
            const mergedHot = highlightMessageIds?.has(message.message_id) === true;
            /**
             * 8502 聚焦：返回的相关消息全部属于当前线索（合并卡成员仍带旧 clue_id），
             * 聚焦态下不再用 message.clue_id 切换 focus（否则会跳到旧 suppressed 线索只剩 1 条）；
             * 仅在非聚焦态点击带线索消息正文 → 聚焦该线索。喇叭按钮 stopPropagation，只播音频。
             */
            const canActivate = !!clueId && focusedClue === null;
            const selected = focusedClue !== null || (!!clueId && clueId === selectedClueId) || mergedHot;
            const room = message.inmate_id ? roomByInmate[message.inmate_id] : null;
            const who = [room, message.inmate_name].filter(Boolean).join(" · ");
            // 细标签（单标签）：声学 + 文本一致才细分；证据不足/冲突统一落「平静」。
            // 历史消息若已有声学记录，即使当前 emotion 服务关闭也按存档展示；无记录且服务关闭则隐藏。
            const fineInput = {
              text: message.text,
              emotion: message.emotion,
              emotionScore: message.emotion_score,
              detail: message.emotion_detail ?? null,
            };
            const fineEmotion = predictFineEmotion(fineInput, {
              prev: visibleMessages
                .slice(Math.max(0, messageIndex - 2), messageIndex)
                .map((item) => item.text),
            });
            const acousticTags = normalizeAcousticTags(message.acoustic_tags);
            const slangNotes = normalizeSlangNotes(message.slang);
            /** 2026-12-21 复核入口：仅 review_kind 非空才显示；点击只打开复核页，不聚焦。 */
            const reviewTarget = messageReviewTarget(message);
            // P1-9：场景外消息灰显 + 角标（不隐藏、不参与判级）；原因放 title/tooltip。
            const excluded = isSceneExcluded(message);
            const sceneTooltip = excluded ? sceneExcludedTooltip(message) : null;
            const title = canActivate && clueId
              ? (sceneTooltip ? sceneTooltip + " 点击查看该线索 " + clueId : "点击查看该线索 " + clueId)
              : (sceneTooltip ?? (focusedClue ? "已聚焦当前线索" : "该消息无关联线索"));
            const className =
              "v2-msg" +
              (canActivate ? " is-clickable" : "") +
              (selected ? " is-hot" : "") +
              (mergedHot && clueId !== selectedClueId ? " is-merged-hot" : "") +
              (excluded ? " is-scene-excluded" : "");
            /** 点击带线索消息正文：进入该线索聚焦（聚焦态不切换，避免合并卡跳旧线索）。 */
            const activate = (event?: { stopPropagation: () => void }) => {
              if (!canActivate || !clueId) return;
              event?.stopPropagation();
              onMessageClick(clueId);
            };
            const audioPlaying = playingMessageId === message.message_id;
            const audioFailed = audioError?.key === message.message_id;
            return (
              <article
                key={message.message_id}
                className={className}
                data-message-id={message.message_id}
                data-audio-available={message.audio_available === true ? "1" : undefined}
                data-scene={excluded ? "excluded" : undefined}
                {...(canActivate && clueId
                  ? {
                      role: "button" as const,
                      tabIndex: 0,
                      title,
                      onClick: (event) => activate(event),
                      onKeyDown: (event: KeyboardEvent<HTMLElement>) => {
                        if (event.target !== event.currentTarget) return;
                        if (event.key === "Enter" || event.key === " ") {
                          event.preventDefault();
                          activate();
                        }
                      },
                    }
                  : { title })}
              >
                <div className="v2-msg-head">
                  <span className="v2-msg-ts" title={formatMsgTimeTitle(message.ts)}>
                    {formatMsgTime(message.ts)}
                  </span>
                  {excluded ? (
                    <span
                      className="v2-msg-scene"
                      data-state="excluded"
                      title={sceneTooltip ?? undefined}
                    >
                      场景外
                    </span>
                  ) : null}
                  <span className="v2-msg-who">{who || "未知犯人"}</span>
                  <span className="v2-msg-tags">
                    {/* AI-6 降级：能力明确关闭时隐藏对应模块，未知（null）照常展示。 */}
                    <FineEmotionTag label={fineEmotion.label} size="sm" />
                    {/* 2026-12-21：情绪徽标旁的「复核」入口（review_kind 非空才显示；stopPropagation 不聚焦）。 */}
                    {reviewTarget ? (
                      <button
                        type="button"
                        className="v2-msg-review"
                        data-testid="msg-review-btn"
                        data-review-kind={reviewTarget.kind}
                        data-review-id={reviewTarget.id}
                        title={
                          reviewTarget.kind === "clue"
                            ? "打开复核页复核该线索 " + reviewTarget.id
                            : "打开复核页复核该情绪标签"
                        }
                        onClick={(event) => {
                          event.stopPropagation();
                          onMessageReview?.(reviewTarget.kind, reviewTarget.id);
                        }}
                        onKeyDown={(event) => event.stopPropagation()}
                      >
                        复核
                      </button>
                    ) : null}
                    {acousticOff
                      ? null
                      : acousticTags.map((tag) => (
                          <span
                            key={tag.label}
                            className="v2-msg-acoustic"
                            title={acousticTitle(tag)}
                          >
                            {tag.label}
                          </span>
                        ))}
                  </span>
                  {/* 8502 合同 §3：每条消息右侧喇叭；仅 audio_available 才显示；点喇叭只播音频，不触发聚焦。 */}
                  {message.audio_available === true ? (
                    <button
                      type="button"
                      className={"v2-msg-audio" + (audioPlaying ? " is-playing" : "")}
                      data-testid="msg-audio"
                      data-message-id={message.message_id}
                      data-audio-url={messageAudioUrl(message.message_id)}
                      aria-label={audioPlaying ? "停止播放音频" : "播放消息音频"}
                      aria-pressed={audioPlaying}
                      title={audioButtonTitle(audioPlaying, message.audio_duration_ms ?? null)}
                      onClick={(event) => {
                        event.stopPropagation();
                        toggleMessageAudio(message.message_id);
                      }}
                      onKeyDown={(event) => event.stopPropagation()}
                    >
                      {audioPlaying ? <IconStop /> : <IconSpeaker />}
                    </button>
                  ) : null}
                </div>
                <div className="v2-msg-text" title={message.text}>
                  {/* AI-6：vector 关闭时正文照常输出，只去掉黑话高亮注释。 */}
                  <SlangText text={message.text} slang={slangOff ? NO_SLANG : slangNotes} />
                </div>
                {audioFailed ? (
                  <div className="v2-msg-audio-err" role="alert" data-audio-error="1">
                    播放失败：{audioError?.text}
                  </div>
                ) : null}
                {slangOff || slangNotes.length === 0 ? null : (
                  <div className="v2-msg-slang-note" aria-label="黑话注释">
                    <span className="v2-msg-slang-disclaimer">仅注释 · 0 分 · 不参与判级</span>
                    {slangNotes.map((note) => (
                      <span className="v2-slang-note-item" key={note.term}>
                        <span className="v2-slang-note-term">{note.term}</span>
                        <span className="v2-slang-note-meaning">{note.meaning || "暂无释义"}</span>
                      </span>
                    ))}
                  </div>
                )}
              </article>
            );
          })
        )}
        {footer ? <div className={"v2-stream-foot" + (error ? " is-error" : "")}>{footer}</div> : null}
      </div>
      {hasNew ? (
        <button type="button" className="v2-stream-new" onClick={scrollToTop} title="回到最新消息">
          ↑ 有新消息
        </button>
      ) : null}
      {/* 8502：单 Audio 实例挂载点（隐藏，不占布局；首次点喇叭才 new Audio，所有喇叭共用）。 */}
      <div ref={audioHostRef} hidden className="v2-audio-host" aria-hidden="true" />
    </section>
  );
});
