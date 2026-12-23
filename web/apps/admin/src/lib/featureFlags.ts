/**
 * 模型上线实时控制（LIVE CONTROL）源码开关 + 运行期订阅。
 *
 * 现场解锁主路径（用户 2026-12-14 21:00 定，A 方案）：
 *   演示机跑 `pnpm -C web/apps/admin dev`（Vite dev，/api 代理到 .156:8501），
 *   现场把下面 `LIVE_CONTROL_ENABLED` 改成 true 并保存 → HMR 1 秒内按钮出现，**不刷新页面**；
 *   改回 false → 1 秒内按钮消失。本模块通过 `import.meta.hot.accept` 自接受更新边界，
 *   新值经 isLiveControlEnabled() / subscribeLiveControl() 推给页面，不会整页刷新。
 *
 * 后端 flag 文件（config/live_control.on，2s 轮询）保留为兜底，现场不用；
 * 两者是「或」的关系：任一为 true 即解锁。
 * 构建产物（8501 生产）改这里必须重新 build，构建后为 true 时页面刷新即解锁（不播动画）。
 */
export const LIVE_CONTROL_ENABLED = false;

interface LiveControlRuntime {
  /** 当前运行期开关值（HMR 更新后即时生效）。 */
  enabled: boolean;
  /** 订阅者集合；放 globalThis 上以保证 HMR 替换模块实例后仍能通知既有订阅者。 */
  listeners: Set<(enabled: boolean) => void>;
}

type RuntimeHost = typeof globalThis & {
  __wscfLiveControlRuntime?: LiveControlRuntime;
};

const runtimeHost = globalThis as RuntimeHost;
const runtime: LiveControlRuntime =
  runtimeHost.__wscfLiveControlRuntime ?? {
    enabled: LIVE_CONTROL_ENABLED,
    listeners: new Set<(enabled: boolean) => void>(),
  };
runtimeHost.__wscfLiveControlRuntime = runtime;

/** 运行期是否解锁（源码常量经 HMR 更新后的值）。 */
export function isLiveControlEnabled(): boolean {
  return runtime.enabled;
}

/** 订阅运行期开关变化；返回退订函数。 */
export function subscribeLiveControl(listener: (enabled: boolean) => void): () => void {
  runtime.listeners.add(listener);
  return () => {
    runtime.listeners.delete(listener);
  };
}

function setRuntimeEnabled(enabled: boolean): void {
  if (runtime.enabled === enabled) return;
  runtime.enabled = enabled;
  runtime.listeners.forEach((listener) => {
    try {
      listener(enabled);
    } catch {
      // 单个订阅者异常不影响其他订阅者 / HMR 更新
    }
  });
}

/** HMR 自接受：只替换本模块，把源码常量新值推给运行期订阅者，不触发整页刷新。 */
if (import.meta.hot) {
  import.meta.hot.accept((updatedModule) => {
    if (!updatedModule) return;
    // HMR 运行时给到的是模块命名空间；先收窄为 unknown 再比较，避免类型扩散。
    const enabled: unknown = updatedModule["LIVE_CONTROL_ENABLED"];
    setRuntimeEnabled(enabled === true);
  });
}
