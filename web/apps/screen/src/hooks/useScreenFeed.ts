import { ApiError, apiGetWithEtag, type ScreenState } from "@wscf/shared";
import { useCallback, useEffect, useRef, useState } from "react";
import {
  mergeLatestDeviations,
  type LatestDeviationRecord,
} from "../lib/emotion";

/** 页面可见时的轮询间隔（接口带 ETag，304 不重渲染）。 */
const POLL_VISIBLE_MS = 1000;
/** 页面隐藏（切标签/最小化）时降频，避免后台疯狂请求。 */
const POLL_HIDDEN_MS = 5000;

export interface ScreenFeed {
  state: ScreenState | null;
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

function describeError(err: unknown): string {
  if (err instanceof ApiError) {
    // 后端非 JSON 错误时 ApiError.message 就是 "请求失败 HTTP 500"，避免重复拼接状态码。
    if (!err.status || /HTTP\s*\d+/i.test(err.message)) return err.message;
    return err.message + "（HTTP " + err.status + "）";
  }
  if (err instanceof Error) return err.message || err.name;
  return String(err);
}

/**
 * 1s ETag 轮询大屏状态。
 * - 页面隐藏时 5s，恢复可见立即刷新并回到 1s；
 * - 304 时不 setState，整栏不重渲染；
 * - 失败保留上一份数据，只把错误交给顶部错误条。
 */
export function useScreenFeed(inmateId: string | null): ScreenFeed {
  const [state, setState] = useState<ScreenState | null>(null);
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

  const path = inmateId
    ? "/api/screen/state?inmate_id=" + encodeURIComponent(inmateId)
    : "/api/screen/state";

  useEffect(() => {
    let disposed = false;
    let timer: number | undefined;
    let inFlight: AbortController | null = null;
    etagRef.current = null;

    async function load(force: boolean): Promise<void> {
      inFlight?.abort();
      const controller = new AbortController();
      inFlight = controller;
      try {
        const result = await apiGetWithEtag<ScreenState>(
          path,
          force ? null : etagRef.current,
          { signal: controller.signal },
        );
        if (disposed) return;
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
        if (disposed) return;
        if (err instanceof DOMException && err.name === "AbortError") return;
        setOnline(false);
        setError(describeError(err));
      }
    }

    function schedule(): void {
      if (disposed) return;
      if (timer !== undefined) window.clearTimeout(timer);
      timer = window.setTimeout(tick, document.hidden ? POLL_HIDDEN_MS : POLL_VISIBLE_MS);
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
    document.addEventListener("visibilitychange", onVisibilityChange);
    void load(false);
    schedule();

    return () => {
      disposed = true;
      document.removeEventListener("visibilitychange", onVisibilityChange);
      if (timer !== undefined) window.clearTimeout(timer);
      inFlight?.abort();
      if (loadRef.current === load) loadRef.current = null;
    };
  }, [path]);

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
