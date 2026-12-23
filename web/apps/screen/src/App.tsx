import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import "./styles/v2.css";
import "./styles/fineEmotion.css";
import { ErrorBar } from "./components/ErrorBar";
import { Header } from "./components/Header";
import { HistoryPanel } from "./components/HistoryPanel";
import { LeftTree } from "./components/LeftTree";
import { MessageStream } from "./components/MessageStream";
import { ReviewPanel } from "./components/ReviewPanel";
import { Toast, type ToastMessage } from "./components/Toast";
import { TriageBoard } from "./components/TriageBoard";
import { useClues } from "./hooks/useClues";
import { useScreenFeed } from "./hooks/useScreenFeed";
import { useScreenMessages } from "./hooks/useScreenMessages";
import { useServiceStatus } from "./hooks/useServiceStatus";
import {
  createDefaultClueFilters,
  deriveCluesFromVerdicts,
  withClueFilters,
  type ClueFilters,
  type ClueItem,
  type ScreenMessageItem,
} from "./lib/clues";
import { explainMapFromRaw, normalizeCluesWithExplain } from "./lib/explain";
import { focusLabelOf } from "./lib/focus";
import type { ReviewKind, ReviewSeed } from "./lib/review";
import {
  selectionFromFilters,
  treeSelectionLabel,
  useScreenTree,
  type TreeSelection,
} from "./lib/screenTree";
import {
  capabilitiesFromScreenState,
  mergeCapabilities,
} from "./lib/degradation";

/** 左树折叠状态记忆（P-002 §5.2：折叠到 48px，localStorage 记忆）。 */
const TREE_COLLAPSED_KEY = "wscf.screen.treeCollapsed";

/** 没有实时快照时的空消息数组：保持引用稳定，避免消息合并 effect 反复触发。 */
const EMPTY_LIVE_MESSAGES: readonly ScreenMessageItem[] = [];

function readTreeCollapsed(): boolean {
  try {
    return window.localStorage.getItem(TREE_COLLAPSED_KEY) === "1";
  } catch {
    return false;
  }
}

/**
 * 大屏 v2（8502 极简改造，合同 §3）：
 *   顶栏：品牌 / KPI（缩小）/ 在线时长 / 时钟 / 切后台；
 *   左区：监区→监室→犯人树（可折叠 48px，只做导航）+ 历史记录入口；
 *   中区：实时消息流（喇叭按需播放；聚焦时只显示该线索相关消息并占满右区）；
 *   右区：三堂研判（两行筛选 + SimpleClueCard；点卡进入聚焦时隐藏）；
 *   不再渲染场景条与 ExplainDrawer；线性聚焦由 ESC / 返回全部恢复。
 * 所有判级展示来自后端 explain；前端不写死等级/颜色/摘要案例。
 */
export default function App() {
  const [filters, setFilters] = useState<ClueFilters>(createDefaultClueFilters);
  /** 8502 聚焦线索：非空时右侧三堂研判隐藏、消息区占满、消息仅显示相关消息。 */
  const [focusedClueId, setFocusedClueId] = useState<string | null>(null);
  /** 聚焦标题缓存：线索从当前筛选掉出（如复核后）时仍保留“等级 · 监室 · 犯人”文案。 */
  const [focusedLabel, setFocusedLabel] = useState<string>("");
  const [treeCollapsed, setTreeCollapsed] = useState<boolean>(readTreeCollapsed);
  /** 历史记录全屏页（2026-12-15）：覆盖三区，值班复盘用。 */
  const [historyOpen, setHistoryOpen] = useState(false);
  /**
   * 复核全屏页（2026-12-21）：null=关闭；{seed:null}=打开列表（顶部总入口）；
   * {seed:{kind,id}}=打开并选中线索/情绪偏离（线索卡、消息行入口）。
   */
  const [review, setReview] = useState<{ seed: ReviewSeed | null } | null>(null);
  const reviewOpen = review !== null;
  const [toast, setToast] = useState<ToastMessage | null>(null);
  const toastTimer = useRef<number | undefined>(undefined);
  const [dismissedError, setDismissedError] = useState<string | null>(null);
  const [fullscreenPanel, setFullscreenPanel] = useState<"messages" | "triage" | null>(null);

  const treeFeed = useScreenTree();
  const selection = useMemo(() => selectionFromFilters(filters), [filters]);
  const feedQuery = useMemo(
    () => ({
      areaId: filters.areaId,
      cellId: filters.cellId,
      inmateId: filters.inmateId,
      levels: filters.levels,
      // 8502：聚焦线索只由 useScreenMessages 消费（/api/screen/messages?clue_id=...）。
      clueId: focusedClueId,
    }),
    [filters.areaId, filters.cellId, filters.inmateId, filters.levels, focusedClueId],
  );
  const { state, error, online, refresh: refreshState } = useScreenFeed(feedQuery);

  /**
   * AI-6 降级展示：轮询 /api/services 得到离线服务（顶部状态条），并与
   * AI-3 快照 capabilities 合并成当前能力；unknown（旧后端）时返回 null，
   * 卡片/消息/历史一律不隐藏、不标注（不伪造在线或离线）。
   */
  const serviceStatus = useServiceStatus();
  const capabilities = useMemo(
    () =>
      mergeCapabilities(
        serviceStatus.capabilities,
        capabilitiesFromScreenState(state),
      ),
    [serviceStatus.capabilities, state],
  );

  /**
   * 中间消息流（需求 R1–R7 + 8502 聚焦）：
   * 普通模式：/api/screen/messages 首屏 60 条 + 向下翻页 30 条，与实时最新 60 条合并；
   * 聚焦模式：GET /api/screen/messages?clue_id=...&limit=100，只显示该线索相关消息，不合并实时。
   */
  const screenMessages = useScreenMessages(
    feedQuery,
    state?.messages ?? EMPTY_LIVE_MESSAGES,
  );

  /** 快照兜底线索（旧接口无 clues 时退回 verdicts）；有 explain 时一并保留。 */
  const feedClues = useMemo<ClueItem[]>(() => {
    if (!state) return [];
    if (state.clues !== undefined) return normalizeCluesWithExplain(state.clues);
    return deriveCluesFromVerdicts(state.verdicts);
  }, [state]);

  /** 快照兜底路径的 explain 索引（接口路径由 useClues 提供）。 */
  const fallbackExplain = useMemo(
    () => (state?.clues !== undefined ? explainMapFromRaw(state.clues) : {}),
    [state?.clues],
  );

  const clueFeed = useClues(filters, feedClues, treeFeed.tree);
  const refreshClues = clueFeed.refresh;

  const explainFor = useCallback(
    (clueId: string) => clueFeed.explainById[clueId] ?? fallbackExplain[clueId] ?? null,
    [clueFeed.explainById, fallbackExplain],
  );

  /** 消息只有 inmate_name/room；用犯人卡 + 左树监室补齐「监室 · 犯人」。 */
  const roomByInmate = useMemo<Record<string, string | null>>(() => {
    const map: Record<string, string | null> = {};
    for (const area of treeFeed.tree) {
      for (const cell of area.cells) {
        for (const inmate of cell.inmates) map[inmate.inmate_id] = cell.name;
      }
    }
    for (const inmate of state?.inmates ?? []) {
      if (!map[inmate.inmate_id]) map[inmate.inmate_id] = inmate.room ?? null;
    }
    return map;
  }, [state?.inmates, treeFeed.tree]);

  /**
   * 线索 -> “等级 · 监室 · 犯人”聚焦标题：
   * 1) 当前线索列表 / 快照线索（点卡场景，含 explain 等级）；
   * 2) 消息列表里同 clue_id 的消息（点正文进入聚焦且该线索被筛选掉时，用 message 的等级/监室/犯人）；
   * 3) 都找不到时退回 clueId（不伪造等级/犯人）。
   */
  const focusLabelForId = useCallback(
    (clueId: string): string => {
      const clue =
        clueFeed.clues.find((item) => item.clue_id === clueId) ??
        feedClues.find((item) => item.clue_id === clueId) ??
        null;
      if (clue) return focusLabelOf(clue, explainFor(clue.clue_id), clueId);
      const message = screenMessages.items.find((item) => item.clue_id === clueId) ?? null;
      if (message) {
        const level = message.link_level ?? message.level ?? null;
        const room = message.inmate_id
          ? roomByInmate[message.inmate_id] ?? message.room ?? null
          : message.room ?? null;
        return focusLabelOf(
          { room, inmate_name: message.inmate_name, level },
          null,
          clueId,
        );
      }
      return clueId;
    },
    [clueFeed.clues, feedClues, explainFor, screenMessages.items, roomByInmate],
  );

  const exitFocus = useCallback(() => {
    setFocusedClueId(null);
    setFocusedLabel("");
  }, []);

  /** 点卡 / 点带线索消息正文：进入该线索聚焦；同时退出面板全屏，保证聚焦布局可见。 */
  const focusClue = useCallback(
    (clueId: string) => {
      setFocusedClueId(clueId);
      setFocusedLabel(focusLabelForId(clueId));
      setFullscreenPanel(null);
    },
    [focusLabelForId],
  );

  const focusedClue = useMemo(() => {
    if (!focusedClueId) return null;
    return {
      clueId: focusedClueId,
      label: focusedLabel || focusLabelForId(focusedClueId),
    };
  }, [focusedClueId, focusedLabel, focusLabelForId]);

  /** 当前监听范围文案（全部 / 监区 · 监室 · 犯人）。 */
  const scopeLabel = useMemo(
    () => treeSelectionLabel(treeFeed.tree, selection),
    [treeFeed.tree, selection],
  );

  /** ESC：复核页/历史页打开时交给各自面板关闭；否则先退全屏，再退聚焦。 */
  useEffect(() => {
    const onKey = (event: KeyboardEvent): void => {
      if (event.key !== "Escape") return;
      if (reviewOpen || historyOpen) return;
      if (fullscreenPanel) {
        setFullscreenPanel(null);
        return;
      }
      if (focusedClueId) exitFocus();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [fullscreenPanel, focusedClueId, exitFocus, historyOpen, reviewOpen]);

  useEffect(() => {
    try {
      window.localStorage.setItem(TREE_COLLAPSED_KEY, treeCollapsed ? "1" : "0");
    } catch {
      /* 隐私模式忽略 */
    }
  }, [treeCollapsed]);

  const showToast = useCallback((text: string, kind: "error" | "info" = "error") => {
    setToast({ kind, text });
    window.clearTimeout(toastTimer.current);
    toastTimer.current = window.setTimeout(() => setToast(null), 5000);
  }, []);

  const dismissToast = useCallback(() => {
    window.clearTimeout(toastTimer.current);
    setToast(null);
  }, []);

  useEffect(() => () => window.clearTimeout(toastTimer.current), []);

  useEffect(() => {
    if (!error) setDismissedError(null);
  }, [error]);

  const pollError = error && error !== dismissedError ? "数据加载失败：" + error : null;
  const dismissError = useCallback(() => {
    if (pollError) setDismissedError(pollError.slice("数据加载失败：".length));
  }, [pollError]);

  const handleFiltersChange = useCallback(
    (next: ClueFilters) => {
      if (
        next.areaId !== filters.areaId ||
        next.cellId !== filters.cellId ||
        next.inmateId !== filters.inmateId
      ) {
        exitFocus();
      }
      setFilters(next);
    },
    [filters.areaId, filters.cellId, filters.inmateId, exitFocus],
  );

  const handleTreeSelect = useCallback(
    (next: TreeSelection) => {
      const nextFilters = withClueFilters(filters, {
        areaId: next.areaId,
        cellId: next.cellId,
        inmateId: next.inmateId,
      });
      if (
        nextFilters.areaId !== filters.areaId ||
        nextFilters.cellId !== filters.cellId ||
        nextFilters.inmateId !== filters.inmateId
      ) {
        exitFocus();
      }
      setFilters(nextFilters);
    },
    [filters, exitFocus],
  );

  /* ---------------- 复核页（2026-12-21 合同 §5.1） ---------------- */
  const closeReview = useCallback(() => setReview(null), []);
  const openReviewList = useCallback(() => setReview({ seed: null }), []);
  const openClueReview = useCallback((clueId: string) => {
    setReview({ seed: { kind: "clue", id: clueId } });
  }, []);
  const openMessageReview = useCallback((kind: ReviewKind, id: string) => {
    setReview({ seed: { kind, id } });
  }, []);
  /** 复核提交成功：刷新线索（等级/状态）、消息（review_kind/等级）与快照（KPI/实时消息）。 */
  const handleReviewChanged = useCallback(() => {
    refreshClues();
    screenMessages.refresh();
    refreshState();
  }, [refreshClues, screenMessages.refresh, refreshState]);

  const focusClass = focusedClueId ? " is-clue-focus" : "";

  return (
    <div
      className={
        "v2-app" +
        focusClass +
        (fullscreenPanel ? " is-panel-fullscreen" : "") +
        (fullscreenPanel === "messages" ? " is-msg-full" : "") +
        (fullscreenPanel === "triage" ? " is-triage-full" : "")
      }
    >
      <div className="v2-topbar">
        <Header
          stats={state?.stats ?? null}
          online={online}
          hasData={!!state}
          inmateCount={state ? state.inmates.length : null}
          serviceStatus={serviceStatus}
        />
      </div>

      {pollError ? (
        <ErrorBar message={pollError} stale={!!state} onDismiss={dismissError} />
      ) : null}

      <main
        className={
          "v2-main" +
          (treeCollapsed ? " is-tree-collapsed" : "") +
          focusClass
        }
      >
        <aside className="v2-tree">
          <div className="v2-tree-bar">
          <button
            type="button"
            className="v2-tree-toggle"
            aria-label={treeCollapsed ? "展开监区树" : "折叠监区树"}
            title={treeCollapsed ? "展开监区树" : "折叠监区树"}
            onClick={() => setTreeCollapsed((value) => !value)}
          >
            {treeCollapsed ? "»" : "«"}
          </button>
          </div>
          {treeCollapsed ? (
            <div className="v2-tree-rail">监区树</div>
          ) : (
            <LeftTree
              tree={treeFeed.tree}
              loading={treeFeed.loading}
              error={treeFeed.error}
              selection={selection}
              onSelect={handleTreeSelect}
              onRefresh={treeFeed.refresh}
            />
          )}
          <button
            type="button"
            className={"v2-history-entry" + (treeCollapsed ? " is-rail" : "")}
            title="历史记录（线索 / 消息 / 规则命中）"
            onClick={() => setHistoryOpen(true)}
          >
            {treeCollapsed ? "史" : "历史记录"}
          </button>
        </aside>

        <MessageStream
          messages={screenMessages.items}
          cellId={filters.cellId}
          inmateId={filters.inmateId}
          capabilities={capabilities}
          roomByInmate={roomByInmate}
          selectedClueId={focusedClueId}
          focusedClue={focusedClue}
          onExitFocus={exitFocus}
          onMessageClick={focusClue}
          scopeLabel={scopeLabel}
          levels={filters.levels}
          total={screenMessages.total}
          hasMore={screenMessages.hasMore}
          loading={screenMessages.loading}
          loadingMore={screenMessages.loadingMore}
          error={screenMessages.error}
          onLoadMore={screenMessages.loadMore}
          scopeKey={screenMessages.scopeKey}
          fullscreen={fullscreenPanel === "messages"}
          onToggleFullscreen={() =>
            setFullscreenPanel((value) => (value === "messages" ? null : "messages"))
          }
          onMessageReview={openMessageReview}
          onOpenReview={openReviewList}
        />

        {/* 8502 聚焦：右侧三堂研判隐藏，中间消息区占满剩余宽度（见 .is-clue-focus）。 */}
        {focusedClueId ? null : (
          <TriageBoard
            clues={clueFeed.clues}
            explainFor={explainFor}
            filters={filters}
            total={clueFeed.total}
            onFiltersChange={handleFiltersChange}
            selectedClueId={focusedClueId}
            loading={clueFeed.loading}
            error={clueFeed.error}
            onSelect={focusClue}
            onReview={openClueReview}
            fullscreen={fullscreenPanel === "triage"}
            onToggleFullscreen={() =>
              setFullscreenPanel((value) => (value === "triage" ? null : "triage"))
            }
          />
        )}
      </main>

      {/* 8502：主屏不再渲染 ExplainDrawer（历史页保留完整解释）。 */}
      {historyOpen ? (
        <HistoryPanel
          tree={treeFeed.tree}
          capabilities={capabilities}
          onClose={() => setHistoryOpen(false)}
        />
      ) : null}

      {/* 2026-12-21 复核页：全屏覆盖层（情绪偏离 + 风险线索），打开时主屏状态不变；ESC/返回关闭。 */}
      {review ? (
        <ReviewPanel
          seed={review.seed}
          tree={treeFeed.tree}
          onClose={closeReview}
          onChanged={handleReviewChanged}
        />
      ) : null}

      <Toast toast={toast} onClose={dismissToast} />
    </div>
  );
}
