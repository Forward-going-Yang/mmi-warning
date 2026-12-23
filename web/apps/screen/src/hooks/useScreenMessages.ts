import { apiGet } from "@wscf/shared";
import type { Level } from "@wscf/shared";
import { useCallback, useEffect, useLayoutEffect, useMemo, useReducer, useRef, useState } from "react";
import { describeApiError } from "../lib/apiError";
import { filterMessagesByLevels, type ScreenMessageItem } from "../lib/clues";
import {
  EMPTY_MESSAGES_DATA,
  FIRST_PAGE_LIMIT,
  FOCUS_MESSAGES_LIMIT,
  MORE_PAGE_LIMIT,
  buildScreenMessagesPath,
  messagesScopeKey,
  parseScreenMessagesPage,
  screenMessagesReducer,
  type MessagesCursor,
} from "../lib/screenMessages";
import type { ScreenFeedQuery } from "./useScreenFeed";

/** 未选任何等级（全部）：保持引用稳定，避免 effect 反复触发。 */
const EMPTY_LEVELS: readonly Level[] = [];

export interface ScreenMessagesFeed {
  /** 倒序合并后的消息（ts DESC, message_id DESC），最新在最上面。 */
  items: ScreenMessageItem[];
  /** 当前筛选范围的总条数（服务端 count，不是已加载数）；聚焦态=相关消息条数。 */
  total: number;
  /** 是否还有更早的历史可加载（聚焦态恒 false）。 */
  hasMore: boolean;
  /** 首屏/切换范围/切换聚焦线索加载中。 */
  loading: boolean;
  /** 向下翻页加载中。 */
  loadingMore: boolean;
  error: string | null;
  /** 向下触底时调用：追加更早 30 条（聚焦态不翻页）。 */
  loadMore: () => void;
  /** 范围标识：变化时组件据此重置滚动并清空「有新消息」提示；聚焦态为 clue|<id>。 */
  scopeKey: string;
  /** 复核提交后重拉当前范围首屏（消息 review_kind/等级可能已变；不改变范围/聚焦）。 */
  refresh: () => void;
}

function isAbortError(err: unknown): boolean {
  return err instanceof Error && err.name === "AbortError";
}

/**
 * 大屏消息流数据源（R1–R7 + 8502 聚焦）：
 * - 普通首屏 GET /api/screen/messages?limit=60（带 area/cell/inmate/levels），向下翻页 30 条；
 * - 聚焦（query.clueId 非空）：GET /api/screen/messages?clue_id=<id>&limit=100，
 *   按合同 §2.3 只取相关消息（忽略 levels/before/area/cell/inmate），不合并实时消息、不翻页；
 * - 与 useScreenFeed 的实时最新 60 条按 message_id 去重合并（仅普通模式，新消息插到顶部）；
 * - 切换监区/监室/犯人/等级/聚焦线索（scopeKey 变化）时取消旧请求、清空列表、回到首屏。
 */
export function useScreenMessages(
  query: ScreenFeedQuery,
  liveMessages: readonly ScreenMessageItem[],
): ScreenMessagesFeed {
  const areaId = query.areaId ?? null;
  const cellId = query.cellId ?? null;
  const inmateId = query.inmateId ?? null;
  const levels = query.levels ?? EMPTY_LEVELS;
  const levelsKey = levels.join(",");
  /** 8502 聚焦线索：非空时只拉该线索相关消息。 */
  const clueId = query.clueId ?? null;
  /** 范围标识含等级与聚焦线索：变化时消息流回到首屏/顶部（R2/R6）。 */
  const scopeKey = useMemo(
    () => messagesScopeKey({ areaId, cellId, inmateId, levels, clueId }),
    [areaId, cellId, inmateId, levelsKey, clueId],
  );

  const [data, dispatch] = useReducer(screenMessagesReducer, EMPTY_MESSAGES_DATA);
  const [loading, setLoading] = useState(true);
  const [loadingMore, setLoadingMore] = useState(false);
  const [error, setError] = useState<string | null>(null);
  /** 复核等外部变更后强制重拉首屏（2026-12-21）；scope 不变也重新请求。 */
  const [reloadSeq, setReloadSeq] = useState(0);

  /** 当前 scope 的翻页游标（上一页响应的 next_before_*）。 */
  const cursorRef = useRef<MessagesCursor | null>(null);
  /** 请求序号：scope 切换 / 卸载后自增，丢弃过期响应。 */
  const seqRef = useRef(0);
  /** 翻页去重：滚动事件在一次渲染内可能连发多次。 */
  const moreInFlightRef = useRef(false);
  /** 最近一次处理过的实时消息引用：304 轮询引用不变时不重复合并。 */
  const liveRef = useRef<readonly ScreenMessageItem[] | null>(null);
  /** 实时消息最新引用：scope 切换时把手上这份（可能还是旧范围的）标记为已处理，避免串范围。 */
  const latestLiveRef = useRef<readonly ScreenMessageItem[] | null>(null);
  latestLiveRef.current = liveMessages;

  // ---------- 首屏 / 切换范围 / 切换聚焦线索 ----------
  // 用 useLayoutEffect：进入/退出聚焦或切换范围时先同步 reset，再发请求，
  // 浏览器绘制前就清空上一范围的消息，避免聚焦瞬间闪现无关消息。
  useLayoutEffect(() => {
    const seq = ++seqRef.current;
    moreInFlightRef.current = false;
    cursorRef.current = null;
    // 当前 liveMessages 可能还是旧范围的数据：先标记为已处理，新范围以首屏接口为准；
    // 新范围实时数据到达（引用变化）时会再走下面的合并 effect。
    liveRef.current = latestLiveRef.current;
    dispatch({ type: "reset" });
    setLoading(true);
    setLoadingMore(false);
    setError(null);

    const focused = Boolean(clueId);
    const path = buildScreenMessagesPath(
      { areaId, cellId, inmateId, levels, clueId },
      focused ? FOCUS_MESSAGES_LIMIT : FIRST_PAGE_LIMIT,
      null,
    );
    void (async () => {
      try {
        const raw = await apiGet<unknown>(path);
        if (seq !== seqRef.current) return;
        const page = parseScreenMessagesPage(raw, { focused });
        cursorRef.current = page.next;
        dispatch({ type: "page", page, mode: "first" });
        setError(null);
        setLoading(false);
      } catch (err) {
        if (seq !== seqRef.current) return;
        if (isAbortError(err)) return;
        // 失败保留已加载数据，只把错误交给消息流底部提示。
        setError(describeApiError(err));
        setLoading(false);
      }
    })();

    return () => {
      // 卸载 / 切换范围：让在途响应失效，避免旧 scope 数据写回新列表。
      // 不主动 abort：旧请求自然结束后被 seq 丢弃（避免浏览器记为 failed request / ERR_ABORTED）。
      seqRef.current += 1;
      moreInFlightRef.current = false;
    };
  }, [scopeKey, areaId, cellId, inmateId, levels, clueId, reloadSeq]);

  // ---------- 实时消息合并（prepend + message_id 去重 + R3 等级联动；聚焦态跳过） ----------
  useEffect(() => {
    if (liveMessages === liveRef.current) return;
    liveRef.current = liveMessages;
    if (liveMessages.length === 0) return;
    // 实时快照仍是最新 60 条（不按等级取数），合入前按关联等级过滤：
    // 无等级筛选时原样合并；选中 L1 等时非命中消息不入列表。
    // 8502：聚焦态只显示 clue_id 查询结果，reducer 内 focused=true 直接忽略实时合并。
    dispatch({
      type: "live",
      messages: filterMessagesByLevels(liveMessages, levels),
      focused: Boolean(clueId),
    });
  }, [liveMessages, levels, clueId]);

  // ---------- 向下加载更早历史（聚焦态不翻页） ----------
  const loadMore = useCallback(() => {
    if (clueId || loading || loadingMore || !data.hasMore) return;
    if (moreInFlightRef.current) return;
    const cursor = cursorRef.current;
    if (!cursor) {
      // 没有游标就无法继续翻页，收敛为「已加载全部」避免反复触发。
      dispatch({ type: "exhausted" });
      return;
    }
    moreInFlightRef.current = true;
    const seq = seqRef.current;
    setLoadingMore(true);

    const path = buildScreenMessagesPath(
      { areaId, cellId, inmateId, levels },
      MORE_PAGE_LIMIT,
      cursor,
    );
    void (async () => {
      try {
        const raw = await apiGet<unknown>(path);
        if (seq !== seqRef.current) return;
        const page = parseScreenMessagesPage(raw);
        cursorRef.current = page.next;
        dispatch({ type: "page", page, mode: "more" });
        setError(null);
      } catch (err) {
        if (seq !== seqRef.current) return;
        if (isAbortError(err)) return;
        setError(describeApiError(err));
      } finally {
        moreInFlightRef.current = false;
        if (seq === seqRef.current) setLoadingMore(false);
      }
    })();
  }, [clueId, loading, loadingMore, data.hasMore, areaId, cellId, inmateId, levels]);

  const refresh = useCallback(() => {
    setReloadSeq((value) => value + 1);
  }, []);

  return useMemo(
    () => ({
      items: data.items,
      total: data.total,
      hasMore: data.hasMore,
      loading,
      loadingMore,
      error,
      loadMore,
      scopeKey,
      refresh,
    }),
    [data, loading, loadingMore, error, loadMore, scopeKey, refresh],
  );
}
