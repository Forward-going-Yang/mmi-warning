import { ApiError, apiGet } from "@wscf/shared";
import { useEffect, useState } from "react";
import { describeApiError } from "../lib/apiError";
import {
  emptyServiceStatus,
  parseServiceSnapshot,
  type ServiceSnapshot,
  type ServiceStatusState,
} from "../lib/degradation";

/** GET /api/services（接口合同 §5）：AI-1 拆服务后的服务清单。 */
const SERVICES_PATH = "/api/services";
/** 页面可见时的轮询间隔：服务启停是低频事件，10s 足够。 */
const POLL_VISIBLE_MS = 10_000;
/** 页面隐藏（切标签 / 最小化）时降频，避免后台重复请求。 */
const POLL_HIDDEN_MS = 30_000;
/** 旧后端（404，未实现 /api/services）低频重试：升级后最迟 60s 自动恢复。 */
const LEGACY_RETRY_MS = 60_000;

function isAbortError(err: unknown): boolean {
  return err instanceof Error && err.name === "AbortError";
}

/** 404 = 旧后端（AI-1 未上线），不当作错误。 */
function isLegacyBackendError(err: unknown): boolean {
  return err instanceof ApiError && err.status === 404;
}

/**
 * 服务快照指纹：离线服务字段 + 按 key 排序后的能力。
 * 服务顺序 / 能力字段顺序变化不算更新；轮询结果一致时保持对象引用不变（不重渲染）。
 */
function snapshotFingerprint(snapshot: ServiceSnapshot): string {
  const capabilities = Object.entries(snapshot.capabilities).sort(([left], [right]) =>
    left < right ? -1 : left > right ? 1 : 0,
  );
  return JSON.stringify([
    snapshot.offline.map((service) => [service.id, service.label, service.state, service.hint]),
    capabilities,
  ]);
}

/**
 * AI-6：顶部服务离线状态条的数据源（轮询 GET /api/services，合同 §5/§8）。
 *
 * - 可见 10s / 隐藏 30s 轮询；恢复可见立即补一次；
 * - 404（旧后端）或 200 但不是服务列表：known=false、不报错、60s 低频重试；
 * - 其他错误保留上一份数据，只置 error，不影响大屏主链路；
 * - 数据没变（JSON 指纹一致）时不 setState：返回对象引用稳定，调用方不重渲染；
 * - 卸载时 abort 在途请求。
 */
export function useServiceStatus(): ServiceStatusState {
  const [status, setStatus] = useState<ServiceStatusState>(emptyServiceStatus);

  useEffect(() => {
    let disposed = false;
    let timer: number | undefined;
    let inFlight: AbortController | null = null;
    /** 上一轮成功解析的指纹；null = 还没成功拿到服务列表。 */
    let lastFingerprint: string | null = null;
    /** 上一轮的错误文案：相同错误不重复 setState。 */
    let lastError: string | null = null;
    /** 上一次请求判定为旧后端：决定降频 60s 重试。 */
    let legacyBackend = false;

    /** 旧后端：回到 unknown（不渲染状态条），不报错。 */
    function markLegacyBackend(): void {
      legacyBackend = true;
      lastFingerprint = null;
      lastError = null;
      setStatus((previous) =>
        previous.known || previous.error !== null || previous.offline.length > 0
          ? { ...emptyServiceStatus(), checkedAt: previous.checkedAt }
          : previous,
      );
    }

    async function load(): Promise<void> {
      inFlight?.abort();
      const controller = new AbortController();
      inFlight = controller;
      try {
        const payload = await apiGet<unknown>(SERVICES_PATH, { signal: controller.signal });
        if (disposed) return;
        const snapshot = parseServiceSnapshot(payload);
        if (!snapshot) {
          // 200 但不是服务列表：与 404 同等对待（旧后端，不猜在线/离线）。
          markLegacyBackend();
          return;
        }
        legacyBackend = false;
        const fingerprint = snapshotFingerprint(snapshot);
        if (fingerprint === lastFingerprint) {
          // 数据没变：只清掉上一次的错误，不更新 checkedAt，不重渲染。
          if (lastError !== null) {
            lastError = null;
            setStatus((previous) => ({ ...previous, error: null }));
          }
          return;
        }
        lastFingerprint = fingerprint;
        lastError = null;
        setStatus({
          known: true,
          offline: snapshot.offline,
          capabilities: snapshot.capabilities,
          checkedAt: Date.now(),
          error: null,
        });
      } catch (err) {
        if (disposed || isAbortError(err)) return;
        if (isLegacyBackendError(err)) {
          markLegacyBackend();
          return;
        }
        const message = describeApiError(err);
        if (message === lastError) return;
        lastError = message;
        // 保留上一份离线数据：网络抖动时状态条不闪没。
        setStatus((previous) => ({ ...previous, error: message }));
      }
    }

    function pollDelay(): number {
      if (legacyBackend) return LEGACY_RETRY_MS;
      return document.hidden ? POLL_HIDDEN_MS : POLL_VISIBLE_MS;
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
      // 恢复可见立即刷新一次，再按新间隔重排；隐藏时只重排（不请求）。
      if (!document.hidden) void load();
      schedule();
    }

    document.addEventListener("visibilitychange", onVisibilityChange);
    void tick();

    return () => {
      disposed = true;
      document.removeEventListener("visibilitychange", onVisibilityChange);
      if (timer !== undefined) window.clearTimeout(timer);
      inFlight?.abort();
    };
  }, []);

  return status;
}
