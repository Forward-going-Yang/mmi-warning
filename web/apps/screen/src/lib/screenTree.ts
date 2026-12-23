import { apiGet } from "@wscf/shared";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { describeApiError } from "./apiError";

/**
 * 左树：监区 → 监室 → 犯人（GET /api/tree）。
 *
 * 后端（be-data）按契约 §A 提供：
 *   [{area_id, code, name, cells:[{cell_id,name,status,inmates:[{inmate_id,inmate_no,name,status,risk_level}]}]}]
 * 这里做防御性归一：缺字段/脏数据只降级，不让大屏崩溃；接口未就绪时 tree 为空、error 有值。
 */

export interface TreeInmate {
  inmate_id: string;
  inmate_no: string | null;
  name: string;
  status: string | null;
  risk_level: string | null;
}

export interface TreeCell {
  cell_id: string;
  name: string;
  status: string;
  inmates: TreeInmate[];
}

export interface TreeArea {
  area_id: string;
  code: string | null;
  name: string;
  cells: TreeCell[];
}

/** 左树/筛选共用的选中范围：null = 不限制该层级。 */
export interface TreeSelection {
  areaId: string | null;
  cellId: string | null;
  inmateId: string | null;
}

export const EMPTY_TREE_SELECTION: TreeSelection = {
  areaId: null,
  cellId: null,
  inmateId: null,
};

/** 树轮询间隔：结构变化慢，可见 30s / 隐藏 120s 足够。 */
const POLL_VISIBLE_MS = 30_000;
const POLL_HIDDEN_MS = 120_000;

export interface ScreenTreeFeed {
  tree: TreeArea[];
  loading: boolean;
  error: string | null;
  /** 最近一次成功刷新的时间（毫秒），null 表示还没成功过。 */
  updatedAt: number | null;
  refresh: () => void;
}

export interface TreeStats {
  areas: number;
  cells: number;
  inmates: number;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null;
}

function readText(value: unknown): string | null {
  if (typeof value === "number" && Number.isFinite(value)) return String(value);
  if (typeof value !== "string") return null;
  const text = value.trim();
  return text ? text : null;
}

function readArray(value: unknown): unknown[] {
  return Array.isArray(value) ? value : [];
}

function normalizeInmate(raw: unknown): TreeInmate | null {
  if (!isRecord(raw)) return null;
  const inmateId = readText(raw.inmate_id ?? raw.inmateId ?? raw.id);
  if (!inmateId) return null;
  return {
    inmate_id: inmateId,
    inmate_no: readText(raw.inmate_no ?? raw.inmateNo ?? raw.code),
    name: readText(raw.name) ?? readText(raw.inmate_name) ?? inmateId,
    status: readText(raw.status),
    risk_level: readText(raw.risk_level ?? raw.riskLevel),
  };
}

function normalizeCell(raw: unknown): TreeCell | null {
  if (!isRecord(raw)) return null;
  const cellId = readText(raw.cell_id ?? raw.cellId ?? raw.id);
  if (!cellId) return null;
  const inmates = readArray(raw.inmates ?? raw.inmate_list ?? raw.prisoners)
    .map(normalizeInmate)
    .filter((item): item is TreeInmate => item !== null);
  return {
    cell_id: cellId,
    name: readText(raw.name) ?? readText(raw.cell_name) ?? cellId,
    status: readText(raw.status) ?? "normal",
    inmates,
  };
}

function normalizeArea(raw: unknown): TreeArea | null {
  if (!isRecord(raw)) return null;
  const areaId = readText(raw.area_id ?? raw.areaId ?? raw.id);
  if (!areaId) return null;
  const cells = readArray(raw.cells ?? raw.cell_list)
    .map(normalizeCell)
    .filter((item): item is TreeCell => item !== null);
  return {
    area_id: areaId,
    code: readText(raw.code),
    name: readText(raw.name) ?? readText(raw.area_name) ?? areaId,
    cells,
  };
}

/** 数组 / {items} / {tree} / {data} / {areas} 包装都接受（后端格式漂移兜底）。 */
export function normalizeScreenTree(value: unknown): TreeArea[] {
  let list: unknown[] = [];
  if (Array.isArray(value)) {
    list = value;
  } else if (isRecord(value)) {
    list = readArray(value.tree).length
      ? readArray(value.tree)
      : readArray(value.items).length
        ? readArray(value.items)
        : readArray(value.areas).length
          ? readArray(value.areas)
          : readArray(value.data);
  }
  return list.map(normalizeArea).filter((item): item is TreeArea => item !== null);
}

export function treeStats(tree: readonly TreeArea[]): TreeStats {
  let cells = 0;
  let inmates = 0;
  for (const area of tree) {
    cells += area.cells.length;
    for (const cell of area.cells) inmates += cell.inmates.length;
  }
  return { areas: tree.length, cells, inmates };
}

export function findTreeArea(
  tree: readonly TreeArea[],
  areaId: string | null,
): TreeArea | null {
  if (!areaId) return null;
  return tree.find((area) => area.area_id === areaId) ?? null;
}

export function findTreeCell(
  tree: readonly TreeArea[],
  cellId: string | null,
): { area: TreeArea; cell: TreeCell } | null {
  if (!cellId) return null;
  for (const area of tree) {
    const cell = area.cells.find((item) => item.cell_id === cellId);
    if (cell) return { area, cell };
  }
  return null;
}

export function isTreeSelectionEmpty(selection: TreeSelection): boolean {
  return !selection.areaId && !selection.cellId && !selection.inmateId;
}

/**
 * 选中范围 → 该范围内犯人集合；null 表示不限制（全部）。
 * 中间消息按集合做客户端兜底过滤：后端未支持 area_id/cell_id 时也不会串数据。
 *
 * 解析不出来时返回 null 而不是空集合：树里没有该监区/监室（数据滞后或历史 room 犯人）
 * 时不能把中间列清空，交给后端参数过滤。
 */
export function treeSelectionInmateIds(
  tree: readonly TreeArea[],
  selection: TreeSelection,
): Set<string> | null {
  if (isTreeSelectionEmpty(selection)) return null;
  if (selection.inmateId) return new Set([selection.inmateId]);
  const area = findTreeArea(tree, selection.areaId);
  if (selection.cellId) {
    const cell = area?.cells.find((item) => item.cell_id === selection.cellId);
    if (cell) {
      const ids = new Set(cell.inmates.map((inmate) => inmate.inmate_id));
      return ids.size > 0 ? ids : null;
    }
    const located = findTreeCell(tree, selection.cellId);
    if (!located) return null;
    const ids = new Set(located.cell.inmates.map((inmate) => inmate.inmate_id));
    return ids.size > 0 ? ids : null;
  }
  if (!area) return null;
  const ids = new Set<string>();
  for (const cell of area.cells) {
    for (const inmate of cell.inmates) ids.add(inmate.inmate_id);
  }
  return ids.size > 0 ? ids : null;
}

/** GET /api/screen/state 的过滤参数（只带非空项）。 */
export function treeSelectionParams(selection: TreeSelection): Record<string, string> {
  const params: Record<string, string> = {};
  if (selection.areaId) params.area_id = selection.areaId;
  if (selection.cellId) params.cell_id = selection.cellId;
  if (selection.inmateId) params.inmate_id = selection.inmateId;
  return params;
}

/** 选中范围的展示文案（面板副标题 / 中间列提示）。 */
export function treeSelectionLabel(
  tree: readonly TreeArea[],
  selection: TreeSelection,
): string {
  if (isTreeSelectionEmpty(selection)) return "全部监区";
  const area = findTreeArea(tree, selection.areaId);
  const cell = findTreeCell(tree, selection.cellId);
  const inmate = cell?.cell.inmates.find((item) => item.inmate_id === selection.inmateId);
  const parts: string[] = [];
  if (area) parts.push(area.name);
  if (cell) parts.push(cell.cell.name);
  if (selection.inmateId) parts.push(inmate?.name ?? selection.inmateId);
  return parts.length > 0 ? parts.join(" · ") : "全部监区";
}

/** 从 ClueFilters 的扁平字段得到树选中范围。 */
export function selectionFromFilters(filters: {
  areaId: string | null;
  cellId: string | null;
  inmateId: string | null;
}): TreeSelection {
  return {
    areaId: filters.areaId,
    cellId: filters.cellId,
    inmateId: filters.inmateId,
  };
}

/** 供筛选/选中计算用的稳定 key（避免对象字面量抖动触发轮询重建）。 */
export function treeSelectionKey(selection: TreeSelection): string {
  return [selection.areaId ?? "", selection.cellId ?? "", selection.inmateId ?? ""].join("|");
}

/**
 * 左树数据源：挂载即取，30s 轮询；页面隐藏降频。
 * 失败保留上一份数据（tree 不置空），只把 error 交给面板提示。
 */
export function useScreenTree(): ScreenTreeFeed {
  const [tree, setTree] = useState<TreeArea[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [updatedAt, setUpdatedAt] = useState<number | null>(null);
  const loadRef = useRef<((force: boolean) => Promise<void>) | null>(null);

  useEffect(() => {
    let disposed = false;
    let timer: number | undefined;
    let inFlight: AbortController | null = null;

    async function load(): Promise<void> {
      inFlight?.abort();
      const controller = new AbortController();
      inFlight = controller;
      try {
        const raw = await apiGet<unknown>("/api/tree", { signal: controller.signal });
        if (disposed) return;
        const next = normalizeScreenTree(raw);
        setTree(next);
        setUpdatedAt(Date.now());
        setError(null);
      } catch (err) {
        if (disposed) return;
        if (err instanceof DOMException && err.name === "AbortError") return;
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

    loadRef.current = () => load();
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
  }, []);

  const refresh = useCallback(() => {
    void loadRef.current?.(true);
  }, []);

  return useMemo(
    () => ({ tree, loading, error, updatedAt, refresh }),
    [tree, loading, error, updatedAt, refresh],
  );
}
