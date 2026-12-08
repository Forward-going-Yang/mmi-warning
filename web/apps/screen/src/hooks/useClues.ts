import { apiGet, apiPost } from "@wscf/shared";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { describeApiError } from "../lib/apiError";
import {
  countClues,
  filterClues,
  normalizeClues,
  type ClueCounts,
  type ClueFilters,
  type ClueItem,
  type GradeStatus,
} from "../lib/clues";

/** 线索接口轮询：页面可见 4s；隐藏时降频，避免后台重复请求。 */
const POLL_VISIBLE_MS = 4000;
const POLL_HIDDEN_MS = 12000;
const FETCH_LIMIT = 50;

export type ClueSource = "api" | "state";

export interface ClueFeed {
  /** 已按筛选/复核状态处理过的线索（倒序由右栏负责）。 */
  clues: ClueItem[];
  /** 当前筛选下的服务端总数（快照兜底时为本地条数）。 */
  total: number;
  /** 不受状态筛选影响的全量计数（优先用 state.clues，快照兜底时用当前列表）。 */
  counts: ClueCounts;
  /** 数据里出现过的监室（累积，避免筛选后选项消失）。 */
  rooms: string[];
  source: ClueSource;
  /** 线索接口不可用时的错误；有 state.clues 兜底时不阻塞展示。 */
  error: string | null;
  loading: boolean;
  /** 标记已复核 / 关闭；成功后本地乐观更新并立即刷新。 */
  review: (clueId: string, status?: "reviewed" | "closed") => Promise<void>;
  refresh: () => void;
}

interface ParsedClueResponse {
  items: ClueItem[];
  total: number;
}

function parseClueResponse(value: unknown): ParsedClueResponse {
  if (Array.isArray(value)) {
    const items = normalizeClues(value);
    return { items, total: items.length };
  }
  if (typeof value === "object" && value !== null) {
    const record = value as Record<string, unknown>;
    const items = normalizeClues(record.items ?? record.clues ?? record.data);
    const rawTotal = record.total ?? record.count;
    const total =
      typeof rawTotal === "number" && Number.isFinite(rawTotal) ? rawTotal : items.length;
    return { items, total };
  }
  return { items: [], total: 0 };
}

function buildCluesPath(filters: ClueFilters): string {
  const params = new URLSearchParams();
  params.set("status", filters.status);
  if (filters.level !== "all") params.set("level", String(filters.level));
  if (filters.room) params.set("room", filters.room);
  if (filters.onlyNew) params.set("only_new", "1");
  params.set("limit", String(FETCH_LIMIT));
  return "/api/clues?" + params.toString();
}

/**
 * 线索卡数据源（判级 v3）。
 *
 * - 主路径：GET /api/clues?status=&level=&room=&limit=50，按顶部筛选请求，4s 轮询；
 * - 后端未就绪 / 请求失败：回退到 /api/screen/state 的 clues[]（fallbackClues）做本地筛选，
 *   两者都为空时右栏显示空态，不影响左栏消息；
 * - 复核：POST /api/clues/{id}/review，成功后本地状态立即生效（避免轮询回跳）再刷新。
 */
export function useClues(
  filters: ClueFilters,
  fallbackClues: readonly ClueItem[],
): ClueFeed {
  const { status, level, room, onlyNew } = filters;
  const [apiItems, setApiItems] = useState<ClueItem[]>([]);
  const [apiTotal, setApiTotal] = useState(0);
  const [source, setSource] = useState<ClueSource>("api");
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [overrides, setOverrides] = useState<Record<string, GradeStatus>>({});
  const [knownRooms, setKnownRooms] = useState<string[]>([]);
  const loadRef = useRef<(() => void) | null>(null);

  /** 累积监室选项：接口按监室筛选后仍保留其他监室可选。 */
  const registerRooms = useCallback((items: readonly ClueItem[]) => {
    setKnownRooms((previous) => {
      let next = previous;
      for (const item of items) {
        if (!item.room || next.includes(item.room)) continue;
        if (next === previous) next = [...previous];
        next.push(item.room);
      }
      if (next === previous) return previous;
      return [...next].sort((a, b) => a.localeCompare(b, "zh-CN"));
    });
  }, []);

  useEffect(() => {
    registerRooms(fallbackClues);
  }, [fallbackClues, registerRooms]);

  useEffect(() => {
    let disposed = false;
    let timer: number | undefined;
    let inFlight: AbortController | null = null;

    async function load(): Promise<void> {
      inFlight?.abort();
      const controller = new AbortController();
      inFlight = controller;
      try {
        const raw = await apiGet<unknown>(
          buildCluesPath({ status, level, room, onlyNew }),
          { signal: controller.signal },
        );
        if (disposed) return;
        const parsed = parseClueResponse(raw);
        setApiItems(parsed.items);
        setApiTotal(parsed.total);
        setSource("api");
        setError(null);
        registerRooms(parsed.items);
      } catch (err) {
        if (disposed) return;
        if (err instanceof DOMException && err.name === "AbortError") return;
        setSource("state");
        setError(describeApiError(err));
      } finally {
        if (!disposed) setLoading(false);
      }
    }

    function schedule(): void {
      if (disposed) return;
      if (timer !== undefined) window.clearTimeout(timer);
      timer = window.setTimeout(tick, document.hidden ? POLL_HIDDEN_MS : POLL_VISIBLE_MS);
    }

    async function tick(): Promise<void> {
      await load();
      schedule();
    }

    function onVisibilityChange(): void {
      if (disposed) return;
      if (!document.hidden) void load();
      schedule();
    }

    loadRef.current = () => {
      void load();
    };
    setLoading(true);
    document.addEventListener("visibilitychange", onVisibilityChange);
    void load();
    schedule();

    return () => {
      disposed = true;
      document.removeEventListener("visibilitychange", onVisibilityChange);
      if (timer !== undefined) window.clearTimeout(timer);
      inFlight?.abort();
      if (loadRef.current) loadRef.current = null;
    };
  }, [status, level, room, onlyNew, registerRooms]);

  const applyOverrides = useCallback(
    (items: readonly ClueItem[]): ClueItem[] => {
      if (Object.keys(overrides).length === 0) return [...items];
      return items.map((item) => {
        const next = overrides[item.clue_id];
        return next && next !== item.grade_status ? { ...item, grade_status: next } : item;
      });
    },
    [overrides],
  );

  const baseItems = source === "api" ? apiItems : fallbackClues;
  const clues = useMemo(
    () =>
      filterClues(applyOverrides(baseItems), { status, level, room, onlyNew }),
    [applyOverrides, baseItems, status, level, room, onlyNew],
  );

  const countItems = useMemo(
    () => applyOverrides(fallbackClues.length > 0 ? fallbackClues : apiItems),
    [applyOverrides, fallbackClues, apiItems],
  );
  const counts = useMemo(() => countClues(countItems), [countItems]);

  const review = useCallback(
    async (clueId: string, nextStatus: "reviewed" | "closed" = "reviewed"): Promise<void> => {
      await apiPost<unknown>("/api/clues/" + encodeURIComponent(clueId) + "/review", {
        status: nextStatus,
      });
      setOverrides((previous) => ({ ...previous, [clueId]: nextStatus }));
      loadRef.current?.();
    },
    [],
  );

  const refresh = useCallback(() => {
    loadRef.current?.();
  }, []);

  return {
    clues,
    total: source === "api" ? apiTotal : clues.length,
    counts,
    rooms: knownRooms,
    source,
    error,
    loading,
    review,
    refresh,
  };
}
