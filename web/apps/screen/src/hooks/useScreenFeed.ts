import { apiGetWithEtag } from "@wscf/shared";
import type { Level } from "@wscf/shared";
import { useCallback, useEffect, useRef, useState } from "react";
import { describeApiError } from "../lib/apiError";
import type { ScreenStateWithClues } from "../lib/clues";
import {
  createSseStream,
  SCREEN_CHANGE_EVENT,
  SCREEN_STREAM_PATH,
  type SseStream,
} from "../lib/sse";
import {
  mergeLatestDeviations,
  type LatestDeviationRecord,
} from "../lib/emotion";

/** SSE 不可用/断线时的兜底轮询间隔（接口带 ETag，304 不重渲染）。 */
const POLL_VISIBLE_MS = 1000;
/** 页面隐藏（切标签/最小化）时降频，避免后台疯狂请求；同时关闭 SSE。 */
const POLL_HIDDEN_MS = 5000;
/**
 * SSE 在线时的兜底轮询：普通消息由 portal 本地监听补发 screen.changed，
 * 正常 <1s 上屏；这里保留 1s 安全网，防止事件丢失/断线时漏刷新。
 */
const POLL_SSE_ACTIVE_MS = 1000;
/** 一簇变更事件合并成一次拉取，避免突发事件把请求打爆。 */
const SSE_EVENT_DEBOUNCE_MS = 120;

export interface ScreenFeed {
  state: ScreenStateWithClues | null;
  error: string | null;
  /** 最近一次请求是否成功（顶部在线状态点用）。 */
  online: boolean;
  /** 立即刷新；force=true 时忽略当前 ETag（清未读后强制拿到新内容）。 */
  refresh: (force?: boolean) => void;
  /** 点击犯人后乐观清零该犯人的未读（气泡立即消失），等接口结果再校正。 */
  clearUnreadLocally: (inmateId: string) => void;
  /**
   * 左栏犯人卡用的偏离缓存：各犯人最近一条已见消息的 emotion/emotion_score。
   * 选中犯人后接口只返回该犯人消息，其他犯人沿用上轮结果，避免徽标整片闪没。
   */
  latestDeviations: Record<string, LatestDeviationRecord>;
}

/** 大屏状态过滤：左树选中监区/监室/犯人时转成 query 参数（后端支持前也可安全忽略）。 */
export interface ScreenFeedQuery {
  areaId?: string | null;
  cellId?: string | null;
  inmateId?: string | null;
  /**
   * 等级多选（R2/R3）：/api/screen/state 仍取最新 60 条全量消息，
   * levels 只用于消息流合并前的实时过滤（历史页由 /api/screen/messages 后端过滤）。
   */
  levels?: readonly Level[];
  /**
   * 8502 聚焦线索：只由 useScreenMessages 消费（/api/screen/messages?clue_id=...）；
   * /api/screen/state 的 path 不含该参数，不触发 state 重取。
   */
  clueId?: string | null;
}

/** 拼 GET /api/screen/state 路径：只带非空筛选参数。 */
export function buildScreenStatePath(query: ScreenFeedQuery): string {
  const params = new URLSearchParams();
  if (query.areaId) params.set("area_id", query.areaId);
  if (query.cellId) params.set("cell_id", query.cellId);
  if (query.inmateId) params.set("inmate_id", query.inmateId);
  const search = params.toString();
  return search ? "/api/screen/state?" + search : "/api/screen/state";
}

/**
 * 大屏状态：SSE 变更通知 + GET /api/screen/state 拉数据（只有这一套数据源）。
 *
 * - 挂载/恢复可见时订阅 /api/screen/stream（portal 代理中心 /v1/stream）；
 *   收到 event 只触发一次 state 拉取，事件体不解析；
 * - SSE 在线时轮询降为 15s 安全网；SSE 失败/断线时回退 3s 轮询（R5 指标）；
 * - 页面隐藏时关闭 EventSource + 轮询降到 5s，恢复可见立即重连并刷新；
 * - 304 时不 setState，整栏不重渲染；筛选变化时重置 ETag 并立即重取；
 * - 失败保留上一份数据，只把错误交给顶部错误条。
 */
export function useScreenFeed(query: ScreenFeedQuery): ScreenFeed {
  const [state, setState] = useState<ScreenStateWithClues | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [online, setOnline] = useState(false);
  const [latestDeviations, setLatestDeviations] = useState<
    Record<string, LatestDeviationRecord>
  >({});
  /** 偏离缓存本体：304/选中过滤时 state 不更新，仍要继续累积每个犯人的最新消息。 */
  const deviationsRef = useRef<Record<string, LatestDeviationRecord>>({});

  /** 当前查询路径对应的 ETag；切换犯人时重置。 */
  const etagRef = useRef<string | null>(null);
  /** 外部（点击犯人清未读后）触发刷新用。 */
  const loadRef = useRef<((force: boolean) => Promise<void>) | null>(null);
  /** 重新安排下一次轮询（SSE 状态变化时切换 1s/15s 间隔）。 */
  const rescheduleRef = useRef<(() => void) | null>(null);
  /** SSE 是否已连上：决定兜底轮询间隔（1s vs 15s）。 */
  const sseConnectedRef = useRef(false);

  const path = buildScreenStatePath(query);

  // ---------- 数据拉取 + 轮询兜底 ----------
  useEffect(() => {
    let disposed = false;
    let timer: number | undefined;
    /** 请求序号：切范围/轮询/SSE 触发并发时，只采纳最新一次响应（旧响应丢弃）。 */
    let loadSeq = 0;
    etagRef.current = null;

    async function load(force: boolean): Promise<void> {
      const mySeq = ++loadSeq;
      try {
        const result = await apiGetWithEtag<ScreenStateWithClues>(
          path,
          force ? null : etagRef.current,
        );
        if (disposed || mySeq !== loadSeq) return;
        if (result.notModified || !result.data) {
          // 内容未变：不 setState，避免整栏重渲染/闪动。
          setError(null);
          setOnline(true);
          return;
        }
        const mergedDeviations = mergeLatestDeviations(
          deviationsRef.current,
          result.data.messages,
        );
        if (mergedDeviations !== deviationsRef.current) {
          deviationsRef.current = mergedDeviations;
          setLatestDeviations(mergedDeviations);
        }
        etagRef.current = result.etag;
        setState(result.data);
        setError(null);
        setOnline(true);
      } catch (err) {
        if (disposed || mySeq !== loadSeq) return;
        if (err instanceof DOMException && err.name === "AbortError") return;
        setOnline(false);
        setError(describeApiError(err));
      }
    }

    /** 兜底轮询间隔：SSE 在线就低频安全网，否则 1s（隐藏 5s）。 */
    function pollInterval(): number {
      if (document.hidden) return POLL_HIDDEN_MS;
      return sseConnectedRef.current ? POLL_SSE_ACTIVE_MS : POLL_VISIBLE_MS;
    }

    function schedule(): void {
      if (disposed) return;
      if (timer !== undefined) window.clearTimeout(timer);
      timer = window.setTimeout(tick, pollInterval());
    }

    async function tick(): Promise<void> {
      await load(false);
      schedule();
    }

    function onVisibilityChange(): void {
      if (disposed) return;
      if (document.hidden) {
        schedule();
      } else {
        void load(false);
        schedule();
      }
    }

    loadRef.current = load;
    rescheduleRef.current = schedule;
    document.addEventListener("visibilitychange", onVisibilityChange);
    void load(false);
    schedule();

    return () => {
      disposed = true;
      document.removeEventListener("visibilitychange", onVisibilityChange);
      if (timer !== undefined) window.clearTimeout(timer);
      if (loadRef.current === load) loadRef.current = null;
      if (rescheduleRef.current === schedule) rescheduleRef.current = null;
    };
  }, [path]);

  // ---------- SSE 变更通知（断线/隐藏关闭，可见重连） ----------
  useEffect(() => {
    let disposed = false;
    let stream: SseStream | null = null;
    /** 首次连上不算重连，避免和挂载时的首次 load 重复。 */
    let firstOpen = true;
    let eventTimer: number | undefined;

    function clearEventTimer(): void {
      if (eventTimer !== undefined) {
        window.clearTimeout(eventTimer);
        eventTimer = undefined;
      }
    }

    /** 一簇事件合并成一次拉取；隐藏页面不拉（恢复可见时统一补）。 */
    function scheduleEventLoad(): void {
      if (document.hidden) return;
      clearEventTimer();
      eventTimer = window.setTimeout(() => {
        eventTimer = undefined;
        void loadRef.current?.(false);
        rescheduleRef.current?.();
      }, SSE_EVENT_DEBOUNCE_MS);
    }

    function handleSseOpen(): void {
      sseConnectedRef.current = true;
      if (firstOpen) {
        firstOpen = false;
      } else {
        // 断线重连成功：立刻补一次，避免断线窗口内漏掉变更。
        void loadRef.current?.(false);
      }
      rescheduleRef.current?.();
    }

    function handleSseError(): void {
      const wasConnected = sseConnectedRef.current;
      sseConnectedRef.current = false;
      // 回退 3s 轮询；SSE 封装内部会按退避自动重连。
      // 只在「已连接 → 断开」时重排轮询：重连退避期间每次 onerror 都重置定时器
      // 会把兜底轮询无限推迟（实测断线 3s 变成 ~6s），这里不做重复重置。
      if (wasConnected) rescheduleRef.current?.();
    }

    function connect(): void {
      if (disposed || document.hidden || stream) return;
      stream = createSseStream({
        url: SCREEN_STREAM_PATH,
        eventName: SCREEN_CHANGE_EVENT,
        onEvent: scheduleEventLoad,
        onOpen: handleSseOpen,
        onError: handleSseError,
      });
      stream.start();
    }

    function disconnect(): void {
      stream?.close();
      stream = null;
      sseConnectedRef.current = false;
      clearEventTimer();
    }

    function onVisibilityChange(): void {
      if (disposed) return;
      if (document.hidden) {
        // 隐藏即关闭 EventSource；恢复可见再重连并立即补一次数据。
        disconnect();
        rescheduleRef.current?.();
      } else {
        connect();
        void loadRef.current?.(false);
        rescheduleRef.current?.();
      }
    }

    document.addEventListener("visibilitychange", onVisibilityChange);
    connect();

    return () => {
      disposed = true;
      document.removeEventListener("visibilitychange", onVisibilityChange);
      disconnect();
    };
  }, []);

  const refresh = useCallback((force = true) => {
    void loadRef.current?.(force);
  }, []);

  const clearUnreadLocally = useCallback((inmateId: string) => {
    setState((previous) => {
      if (!previous) return previous;
      let changed = false;
      const inmates = previous.inmates.map((inmate) => {
        if (inmate.inmate_id !== inmateId || inmate.unread_count === 0) return inmate;
        changed = true;
        return { ...inmate, unread_count: 0, unread: { l1: 0, l2: 0, l3: 0 } };
      });
      if (!changed) return previous;
      const messages = previous.messages.map((message) =>
        message.inmate_id === inmateId && !message.is_read ? { ...message, is_read: true } : message,
      );
      return { ...previous, inmates, messages };
    });
  }, []);

  return { state, error, online, refresh, clearUnreadLocally, latestDeviations };
}
