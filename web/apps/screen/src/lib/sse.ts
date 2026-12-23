/**
 * 大屏 SSE 封装（变更通知，不带数据）。
 *
 * 背景：大屏从 1s 轮询改为「SSE 通知 + 按事件拉一次 state」；浏览器不能直连中心
 * .142:8080（CORS/网络），统一连 portal 同源的 /api/screen/stream。portal 把中心
 * /v1/stream 的命名事件改写成 {@link SCREEN_CHANGE_EVENT}，本模块只负责订阅与重连：
 *
 * - 单连接：任何时刻最多一个 EventSource，start/close 幂等；
 * - 断线自动重连：指数退避（默认 1s 起、上限 15s、±15% 抖动），onOpen 后重置；
 * - 隐藏页面由调用方 close()（见 useScreenFeed），恢复可见再 start() 立即重连；
 * - 浏览器重连时原生 EventSource 会带 Last-Event-ID 头；这里额外记录 lastEventId，
 *   手动重建连接时用 ?last_event_id= 带回（后端优先认请求头，其次 query）；
 * - EventSource 不可用（老旧浏览器/非浏览器环境）时只回调 onError，交给轮询兜底。
 */

/** portal 代理统一改写后的事件名；收到任意一条即触发一次 state 拉取。 */
export const SCREEN_CHANGE_EVENT = "screen.changed";

/** 同源 SSE 代理路径（portal GET /api/screen/stream）。 */
export const SCREEN_STREAM_PATH = "/api/screen/stream";

export interface SseStreamOptions {
  /** 订阅地址，默认 {@link SCREEN_STREAM_PATH}。 */
  url?: string;
  /** 服务端统一事件名，默认 {@link SCREEN_CHANGE_EVENT}。 */
  eventName?: string;
  /** 收到变更事件（同时监听 message 兜底，两者不会重复）。 */
  onEvent: (event: MessageEvent) => void;
  /** 连接建立（首次或重连成功）。 */
  onOpen?: () => void;
  /** 连接失败/断开（调用方据此回退轮询）。 */
  onError?: () => void;
  /** 安排重连时回调退避毫秒数，便于观测。 */
  onRetry?: (delayMs: number) => void;
  /** 首次重连延迟，默认 1000ms。 */
  initialRetryMs?: number;
  /** 重连延迟上限，默认 15000ms。 */
  maxRetryMs?: number;
}

export interface SseStream {
  /** 建立连接；已连接或正在退避等待时不会重复建连。 */
  start: () => void;
  /** 关闭连接并停止重连。 */
  close: () => void;
  /** 当前是否已连上（用于 UI/轮询降频判断）。 */
  readonly connected: boolean;
  /** 最近一次收到的事件 ID（无 id 时为 null）。 */
  readonly lastEventId: string | null;
}

/** 带 last_event_id 的订阅地址；没有事件 ID 时用原始路径。 */
function buildStreamUrl(base: string, lastEventId: string | null): string {
  if (!lastEventId) return base;
  const separator = base.includes("?") ? "&" : "?";
  return base + separator + "last_event_id=" + encodeURIComponent(lastEventId);
}

/**
 * 创建一条可手动启停的 SSE 订阅。
 *
 * 返回的控制器不依赖 React：由 useScreenFeed 在挂载/可见性变化时 start/close。
 */
export function createSseStream(options: SseStreamOptions): SseStream {
  const eventName = options.eventName ?? SCREEN_CHANGE_EVENT;
  const initialRetryMs = options.initialRetryMs ?? 1000;
  const maxRetryMs = options.maxRetryMs ?? 15000;

  let source: EventSource | null = null;
  let retryTimer: number | undefined;
  let retryAttempt = 0;
  let connected = false;
  let lastEventId: string | null = null;
  /** 调用方主动 close 后不再重连；start() 会重新打开。 */
  let closed = false;

  function disposeSource(): void {
    const current = source;
    source = null;
    if (!current) return;
    current.onopen = null;
    current.onerror = null;
    current.onmessage = null;
    current.removeEventListener(eventName, onChange);
    current.close();
  }

  function handleEvent(event: MessageEvent): void {
    const id = String(event.lastEventId || "");
    if (id) lastEventId = id;
    options.onEvent(event);
  }

  /** 具名事件的监听器（与 onmessage 不会重复触发：带 event: 的事件不会进 onmessage）。 */
  const onChange: EventListener = (event) => handleEvent(event as MessageEvent);

  function scheduleRetry(): void {
    if (closed || retryTimer !== undefined) return;
    const delay = Math.min(maxRetryMs, initialRetryMs * 2 ** retryAttempt);
    retryAttempt += 1;
    // ±15% 抖动，避免多块大屏同时重连打满 portal。
    const jittered = Math.round(delay * (0.85 + Math.random() * 0.3));
    options.onRetry?.(jittered);
    retryTimer = window.setTimeout(() => {
      retryTimer = undefined;
      connect();
    }, jittered);
  }

  function connect(): void {
    if (closed) return;
    retryTimer = undefined;
    disposeSource();
    if (typeof EventSource === "undefined") {
      // 环境不支持 SSE：只回调一次错误，由调用方保持轮询兜底，不再空转重试。
      options.onError?.();
      return;
    }
    let next: EventSource;
    try {
      next = new EventSource(buildStreamUrl(options.url ?? SCREEN_STREAM_PATH, lastEventId));
    } catch {
      options.onError?.();
      scheduleRetry();
      return;
    }
    source = next;
    next.onopen = () => {
      if (source !== next) return;
      retryAttempt = 0;
      connected = true;
      options.onOpen?.();
    };
    next.onerror = () => {
      if (source !== next) return;
      connected = false;
      // 主动关闭 + 自行退避重连：不同浏览器对“自动重连/直接 CLOSED”行为不一致，
      // 统一由这里控制，重连窗口内由调用方走 1s 轮询兜底。
      disposeSource();
      options.onError?.();
      scheduleRetry();
    };
    next.onmessage = handleEvent;
    next.addEventListener(eventName, onChange);
  }

  function start(): void {
    if (!closed && (source !== null || retryTimer !== undefined)) return;
    closed = false;
    retryAttempt = 0;
    connect();
  }

  function close(): void {
    closed = true;
    connected = false;
    if (retryTimer !== undefined) {
      window.clearTimeout(retryTimer);
      retryTimer = undefined;
    }
    disposeSource();
  }

  return {
    start,
    close,
    get connected() {
      return connected;
    },
    get lastEventId() {
      return lastEventId;
    },
  };
}
