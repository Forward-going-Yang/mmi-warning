import { apiGet, apiPost } from "@wscf/shared";
import type { ExplainV1 } from "@wscf/shared";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { describeApiError } from "../lib/apiError";
import { explainMapFromRaw, parseAiReview } from "../lib/explain";
import {
  countClues,
  emptyRiskDirCounts,
  filterClues,
  normalizeClues,
  tallyRiskDirCounts,
  type ClueCounts,
  type ClueFilters,
  type ClueItem,
  type GradeStatus,
  type RiskDirCounts,
} from "../lib/clues";
import {
  selectionFromFilters,
  treeSelectionInmateIds,
  type TreeArea,
} from "../lib/screenTree";

/** 线索接口轮询：页面可见 4s；隐藏时降频，避免后台重复请求。 */
const POLL_VISIBLE_MS = 4000;
const POLL_HIDDEN_MS = 12000;
/** R5：存在 AI 复核 pending 时短轮询，保证复核完成 ≤3s 内上卡（后端写入后）。 */
const POLL_AI_PENDING_MS = 1500;
const FETCH_LIMIT = 50;
/** S3 类型 chips 计数：一次最多取 200 条（后端 limit 上限）统计分布，不参与列表渲染。 */
const RISK_COUNT_LIMIT = 200;

export type ClueSource = "api" | "state";

export interface ClueFeed {
  /** 已按筛选/复核状态处理过的线索（倒序由右栏负责）。 */
  clues: ClueItem[];
  /** clue_id -> ExplainV1（后端 explain 原样透传；旧线索无该字段时为空 map）。 */
  explainById: Record<string, ExplainV1>;
  /** 当前范围/筛选下的服务端总数（响应无 total 或快照兜底时用本地条数）。 */
  total: number;
  /** 不受状态筛选影响的全量计数（接口正常用接口列表 + 服务端 total，失败时用快照列表）。 */
  counts: ClueCounts;
  /** S3：风险方向七类计数（类型 chips 用）；不受风险方向筛选影响，按其余筛选统计。 */
  riskCounts: RiskDirCounts | null;
  /** 「全部」chip 计数：当前范围（不含风险方向筛选）的线索总数。 */
  riskCountsTotal: number | null;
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
  /** 服务端总数；响应没有 total/count 时为 null（改用本地条数兜底）。 */
  total: number | null;
  /** clue_id -> ExplainV1（F-002）。 */
  explainById: Record<string, ExplainV1>;
}

function parseClueResponse(value: unknown): ParsedClueResponse {
  if (Array.isArray(value)) {
    return { items: normalizeClues(value), total: null, explainById: explainMapFromRaw(value) };
  }
  if (typeof value === "object" && value !== null) {
    const record = value as Record<string, unknown>;
    const rawItems = record.items ?? record.clues ?? record.data;
    const items = normalizeClues(rawItems);
    const rawTotal = record.total ?? record.count;
    const total =
      typeof rawTotal === "number" && Number.isFinite(rawTotal) ? rawTotal : null;
    return { items, total, explainById: explainMapFromRaw(rawItems) };
  }
  return { items: [], total: null, explainById: {} };
}

function buildCluesPath(filters: ClueFilters, limit: number = FETCH_LIMIT): string {
  const params = new URLSearchParams();
  params.set("status", filters.status);
  // 等级多选（R2）：levels=1,2；未选任何等级 = 全部（不传参数）。
  if (filters.levels.length > 0) params.set("levels", filters.levels.join(","));
  // P2-9 风险方向：单选；不传 = 全部（与 levels/status 服务端取交集，total 同 WHERE）。
  if (filters.riskDir) params.set("risk_dir", filters.riskDir);
  if (filters.room) params.set("room", filters.room);
  if (filters.onlyNew) params.set("only_new", "1");
  // 左树范围：交给服务端按 area_id/cell_id/inmate_id 过滤（旧后端忽略未知参数，客户端仍兜底）。
  if (filters.areaId) params.set("area_id", filters.areaId);
  if (filters.cellId) params.set("cell_id", filters.cellId);
  if (filters.inmateId) params.set("inmate_id", filters.inmateId);
  params.set("limit", String(limit));
  return "/api/clues?" + params.toString();
}

/**
 * 线索卡数据源（判级 v3）。
 *
 * - 主路径：GET /api/clues?status=&level=&room=&area_id=&cell_id=&inmate_id=&limit=50，
 *   按顶部筛选 + 左树范围请求，4s 轮询；total/counts 优先用服务端返回的 total；
 * - 后端未就绪 / 请求失败：回退到 /api/screen/state 的 clues[]（fallbackClues）做本地筛选，
 *   两者都为空时右栏显示空态，不影响左栏消息；
 * - 监区/监室/犯人（左树选中）已交给服务端过滤；客户端再按犯人集合兜底（旧后端 / 树未加载），
 *   demo 筛选仍只在客户端过滤；
 * - 复核：POST /api/clues/{id}/review，成功后本地状态立即生效（避免轮询回跳）再刷新。
 */
export function useClues(
  filters: ClueFilters,
  fallbackClues: readonly ClueItem[],
  tree: readonly TreeArea[] = [],
): ClueFeed {
  const { status, levels, riskDir, room, onlyNew, areaId, cellId, inmateId } = filters;
  /** levels 数组引用随勾选变化；用字符串做 effect 依赖，避免无谓重取。 */
  const levelsKey = levels.join(",");
  /** 左树选中范围 → 犯人集合（null = 不限）；用于线索卡客户端过滤。 */
  const inmateScope = useMemo(
    () => treeSelectionInmateIds(tree, selectionFromFilters(filters)),
    [tree, filters.areaId, filters.cellId, filters.inmateId],
  );
  const [apiItems, setApiItems] = useState<ClueItem[]>([]);
  /** 接口返回的 explain 索引（F-002）；快照兜底路径由页面另行提供。 */
  const [apiExplainById, setApiExplainById] = useState<Record<string, ExplainV1>>({});
  /** 有任意线索的 AI 复核在 pending：轮询提到 1.5s，复核完成后恢复 4s。 */
  const hasPendingAiReview = useMemo(
    () => Object.values(apiExplainById).some((item) => parseAiReview(item)?.status === "pending"),
    [apiExplainById],
  );
  const pendingAiRef = useRef(false);
  pendingAiRef.current = hasPendingAiReview;
  /** 服务端返回的总数；null = 响应未带 total，用本地条数兜底。 */
  const [apiTotal, setApiTotal] = useState<number | null>(null);
  const [source, setSource] = useState<ClueSource>("api");
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [overrides, setOverrides] = useState<Record<string, GradeStatus>>({});
  const [knownRooms, setKnownRooms] = useState<string[]>([]);
  /** S3：类型 chips 计数（风险方向七类 + 全部）。 */
  const [apiRiskCounts, setApiRiskCounts] = useState<RiskDirCounts | null>(null);
  const [apiRiskCountsTotal, setApiRiskCountsTotal] = useState<number | null>(null);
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
    /** 请求序号：筛选快速切换/4s 轮询重叠时只采纳最新响应，旧响应丢弃（不 abort，避免 failed request）。 */
    let loadSeq = 0;

    async function load(): Promise<void> {
      const mySeq = ++loadSeq;
      try {
        const raw = await apiGet<unknown>(
          buildCluesPath(filters),
        );
        if (disposed || mySeq !== loadSeq) return;
        const parsed = parseClueResponse(raw);
        setApiItems(parsed.items);
        setApiExplainById(parsed.explainById);
        setApiTotal(parsed.total);
        setSource("api");
        setError(null);
        registerRooms(parsed.items);
        // S3 类型 chips 计数：
        // - 未选风险方向：直接用本页列表统计；
        // - 已选风险方向：主请求只回该方向，另发一次「同一筛选去掉 risk_dir」的轻量请求
        //   统计七类分布，保证切到某方向时其他方向计数不归零；失败保留上一次，不影响列表。
        if (riskDir) {
          void apiGet<unknown>(
            buildCluesPath({ ...filters, riskDir: null }, RISK_COUNT_LIMIT),
          )
            .then((countRaw) => {
              if (disposed || mySeq !== loadSeq) return;
              const countParsed = parseClueResponse(countRaw);
              setApiRiskCounts(tallyRiskDirCounts(countParsed.items));
              setApiRiskCountsTotal(countParsed.total ?? countParsed.items.length);
            })
            .catch(() => {
              /* 计数是辅助信息：取消/失败时保留上一次，不影响卡片与 total。 */
            });
        } else {
          setApiRiskCounts(tallyRiskDirCounts(parsed.items));
          setApiRiskCountsTotal(parsed.total ?? parsed.items.length);
        }
      } catch (err) {
        if (disposed || mySeq !== loadSeq) return;
        if (err instanceof DOMException && err.name === "AbortError") return;
        setSource("state");
        setError(describeApiError(err));
      } finally {
        if (!disposed && mySeq === loadSeq) setLoading(false);
      }
    }

    function pollDelay(): number {
      if (document.hidden) return POLL_HIDDEN_MS;
      return pendingAiRef.current ? POLL_AI_PENDING_MS : POLL_VISIBLE_MS;
    }

    function schedule(): void {
      if (disposed) return;
      if (timer !== undefined) window.clearTimeout(timer);
      timer = window.setTimeout(tick, pollDelay());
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
      if (loadRef.current) loadRef.current = null;
    };
  }, [status, levelsKey, riskDir, room, onlyNew, areaId, cellId, inmateId, registerRooms]);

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
    () => filterClues(applyOverrides(baseItems), filters, inmateScope),
    [applyOverrides, baseItems, filters, inmateScope],
  );

  /** 计数取当前数据源（接口正常用接口列表，失败才用快照），避免快照的待复核子集覆盖真实分布。 */
  const countItems = useMemo(
    () => applyOverrides(source === "api" ? apiItems : fallbackClues),
    [applyOverrides, source, apiItems, fallbackClues],
  );
  const counts = useMemo(() => {
    const local = countClues(countItems);
    // 「共」优先用服务端 total：接口已按范围过滤时它才是准确的全量条数。
    return source === "api" && apiTotal !== null ? { ...local, all: apiTotal } : local;
  }, [countItems, source, apiTotal]);

  /** S3：接口失败回退 state 快照时，按「去掉风险方向筛选」的同筛选在本地统计计数。 */
  const riskCountsFallback = useMemo(() => {
    if (source === "api") return null;
    const items = filterClues(
      applyOverrides(fallbackClues),
      { ...filters, riskDir: null },
      inmateScope,
    );
    return { counts: tallyRiskDirCounts(items), total: items.length };
  }, [source, applyOverrides, fallbackClues, filters, inmateScope]);

  const riskCounts =
    source === "api" ? apiRiskCounts : (riskCountsFallback?.counts ?? emptyRiskDirCounts());
  const riskCountsTotal =
    source === "api" ? apiRiskCountsTotal : (riskCountsFallback?.total ?? null);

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
    explainById: source === "api" ? apiExplainById : {},
    total: source === "api" && apiTotal !== null ? apiTotal : clues.length,
    counts,
    riskCounts,
    riskCountsTotal,
    rooms: knownRooms,
    source,
    error,
    loading,
    review,
    refresh,
  };
}
