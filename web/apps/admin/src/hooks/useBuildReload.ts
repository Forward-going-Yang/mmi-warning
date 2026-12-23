import { useCallback, useEffect, useRef } from "react";
import { fetchAppBuild } from "../lib/portal";

/** 构建指纹轮询间隔（任务书 §6.8：30 秒）。 */
const BUILD_POLL_MS = 30_000;

export interface UseBuildReloadOptions {
  /** 有 job / 批量在跑：先记下待刷新，结束后再 reload。 */
  blocked: boolean;
  /** URL 带 ?demo=1：只提示、不自动 reload（现场演示保护）。 */
  demo: boolean;
  /** demo 模式下检测到新构建时的提示回调（同一 token 只提示一次）。 */
  onUpdateAvailable?: () => void;
}

/**
 * 构建更新自动 reload（F-001 §6.8）：
 * - 页面加载时记下 GET /api/app/build 的 token；每 30s 轮询；
 * - token 变化：有任务在跑先挂起，任务结束再刷；
 * - `?demo=1` 只提示不自动刷；
 * - 旧后端 404 / 网络失败静默，不影响页面。
 */
export function useBuildReload({ blocked, demo, onUpdateAvailable }: UseBuildReloadOptions): void {
  const baselineRef = useRef<string | null>(null);
  const pendingRef = useRef<string | null>(null);
  const notifiedRef = useRef<string | null>(null);
  const blockedRef = useRef(blocked);
  const demoRef = useRef(demo);
  const notifyRef = useRef(onUpdateAvailable);

  useEffect(() => {
    blockedRef.current = blocked;
  }, [blocked]);

  useEffect(() => {
    demoRef.current = demo;
  }, [demo]);

  useEffect(() => {
    notifyRef.current = onUpdateAvailable;
  }, [onUpdateAvailable]);

  const reloadNow = useCallback((): void => {
    if (typeof window === "undefined") return;
    window.location.reload();
  }, []);

  useEffect(() => {
    let disposed = false;

    const check = async (): Promise<void> => {
      if (disposed) return;
      if (typeof document !== "undefined" && document.hidden) return;
      try {
        const info = await fetchAppBuild();
        if (disposed || !info || !info.token) return;
        if (baselineRef.current === null) {
          baselineRef.current = info.token;
          return;
        }
        if (info.token === baselineRef.current) return;
        if (demoRef.current) {
          if (notifiedRef.current !== info.token) {
            notifiedRef.current = info.token;
            notifyRef.current?.();
          }
          return;
        }
        if (blockedRef.current) {
          pendingRef.current = info.token;
          return;
        }
        reloadNow();
      } catch {
        // 旧后端没有 /api/app/build 或网络失败：静默跳过，不影响页面。
      }
    };

    void check();
    const timer = window.setInterval(() => {
      void check();
    }, BUILD_POLL_MS);
    const onVisibilityChange = (): void => {
      if (!document.hidden) void check();
    };
    document.addEventListener("visibilitychange", onVisibilityChange);
    return () => {
      disposed = true;
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", onVisibilityChange);
    };
  }, [reloadNow]);

  /** 任务结束：如果有挂起的构建更新，补一次 reload。 */
  useEffect(() => {
    if (blocked || demoRef.current) return;
    if (pendingRef.current) reloadNow();
  }, [blocked, reloadNow]);
}
