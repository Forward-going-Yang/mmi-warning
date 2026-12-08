import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ClueFilterBar } from "./components/ClueFilterBar";
import { ErrorBar } from "./components/ErrorBar";
import { Header } from "./components/Header";
import { MessageColumn } from "./components/MessageColumn";
import { RightColumn } from "./components/RightColumn";
import { Toast, type ToastMessage } from "./components/Toast";
import { useClues } from "./hooks/useClues";
import { useScreenFeed } from "./hooks/useScreenFeed";
import {
  deriveCluesFromVerdicts,
  normalizeClues,
  type ClueFilters,
  type ClueHighlight,
  type ClueItem,
  type LocateRequest,
} from "./lib/clues";

/**
 * 大屏 · 判级 v3：
 *   顶部：线索筛选（状态 / 等级 / 监室 + 计数）
 *   左栏：实时消息（无等级，情绪 + 声学标签）
 *   右栏：三级判断 -> 线索卡（定位消息 / 上下文 / 复核）
 */
export default function App() {
  const [filters, setFilters] = useState<ClueFilters>({
    status: "all",
    level: "all",
    room: null,
    onlyNew: true,
  });
  /** 左栏“定位到消息”请求；token 变化即重新定位（同一句可重复点）。 */
  const [locate, setLocate] = useState<LocateRequest | null>(null);
  /** 右栏线索卡高亮请求（左栏点消息 clue_id 触发）。 */
  const [highlight, setHighlight] = useState<ClueHighlight | null>(null);
  const requestToken = useRef(0);
  /** 底部一次性提示（音频过期 / 不可用等）。 */
  const [toast, setToast] = useState<ToastMessage | null>(null);
  const toastTimer = useRef<number | undefined>(undefined);
  /** 用户手动关闭的轮询错误，避免同一条错误反复弹出。 */
  const [dismissedError, setDismissedError] = useState<string | null>(null);

  const { state, error, online } = useScreenFeed(null);

  /**
   * 大屏快照里的线索：
   * - 新接口：state.clues = {items,total} 或裸数组；
   * - 旧接口（后端未升级）：state.clues 缺席，退回 verdicts[] 映射，保证不空白。
   */
  const feedClues = useMemo<ClueItem[]>(() => {
    if (!state) return [];
    if (state.clues !== undefined) return normalizeClues(state.clues);
    return deriveCluesFromVerdicts(state.verdicts);
  }, [state]);

  const clueFeed = useClues(filters, feedClues);

  /** 消息只有 inmate_name，没有监室；用犯人卡补齐「犯人/监室」。 */
  const roomByInmate = useMemo<Record<string, string | null>>(() => {
    const map: Record<string, string | null> = {};
    for (const inmate of state?.inmates ?? []) map[inmate.inmate_id] = inmate.room ?? null;
    return map;
  }, [state?.inmates]);

  useEffect(() => {
    if (!error) setDismissedError(null);
  }, [error]);

  const pollError = error && error !== dismissedError ? "数据加载失败：" + error : null;

  const showToast = useCallback((text: string, kind: "error" | "info" = "error") => {
    setToast({ kind, text });
    window.clearTimeout(toastTimer.current);
    toastTimer.current = window.setTimeout(() => setToast(null), 5000);
  }, []);

  const dismissToast = useCallback(() => {
    window.clearTimeout(toastTimer.current);
    setToast(null);
  }, []);

  useEffect(() => {
    return () => window.clearTimeout(toastTimer.current);
  }, []);

  const dismissError = useCallback(() => {
    if (pollError) setDismissedError(pollError.slice("数据加载失败：".length));
  }, [pollError]);

  const handleFiltersChange = useCallback((next: ClueFilters) => {
    setFilters(next);
  }, []);

  /** 左栏点击消息：右栏高亮关联线索；若当前筛选看不到它，先回到全部筛选。 */
  const handleMessageClick = useCallback(
    (clueId: string) => {
      requestToken.current += 1;
      setHighlight({ clueId, token: requestToken.current });
      const visible = clueFeed.clues.some((clue) => clue.clue_id === clueId);
      if (!visible) {
        setFilters({ status: "all", level: "all", room: null, onlyNew: true });
      }
    },
    [clueFeed.clues],
  );

  /** 右栏「定位到消息」：左栏滚动到 ts 最接近的消息并高亮 3 秒。 */
  const handleLocateMessage = useCallback((clue: ClueItem) => {
    requestToken.current += 1;
    setLocate({ ts: clue.ts, token: requestToken.current });
  }, []);

  return (
    <div className="app">
      <Header stats={state?.stats ?? null} online={online} hasData={!!state} />

      {pollError ? (
        <ErrorBar message={pollError} stale={!!state} onDismiss={dismissError} />
      ) : null}

      <ClueFilterBar
        filters={filters}
        counts={clueFeed.counts}
        rooms={clueFeed.rooms}
        onChange={handleFiltersChange}
      />

      <main className="main">
        <div className="col col-mid col-messages">
          <MessageColumn
            messages={state?.messages ?? []}
            roomByInmate={roomByInmate}
            onMessageClick={handleMessageClick}
            locate={locate}
          />
        </div>
        <div className="col col-right col-clues">
          <RightColumn
            feed={clueFeed}
            highlight={highlight}
            onLocateMessage={handleLocateMessage}
            onReview={clueFeed.review}
            onAudioError={showToast}
          />
        </div>
      </main>

      <Toast toast={toast} onClose={dismissToast} />
    </div>
  );
}
