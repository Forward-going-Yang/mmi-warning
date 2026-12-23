import { useEffect, useRef, useState } from "react";
import { ApiError } from "@wscf/shared";
import type { ControlAction, ControlGroupId, ModelControlJob } from "@wscf/shared";
import { isLiveControlEnabled, subscribeLiveControl } from "../lib/featureFlags";
import {
  errorMessage,
  fetchControlUnlock,
  fetchModelControlJob,
  startModelGroup,
  stopModelGroup,
} from "../lib/portal";

/**
 * 实时上线控制的页面状态机（ModelsPage 专用）。
 *
 * 职责：
 * - 解锁：运行期源码开关（featureFlags HMR）OR 后端 GET /api/models/control/unlock（2s 轮询兜底）。
 *   源码开关 false→true 时经 subscribeLiveControl 推入并走同一跳变逻辑；
 *   解锁动画只在 false→true 边沿播一次，sessionStorage 防刷新 / 重新挂载重播。
 * - 组 job：POST 启动后每 600ms 轮询（仅 running），终态回调 onJobSettled，
 *   由页面 force 刷新 /api/models/status；组内互斥由后端 409 E_BUSY 兜底，前端另有 pending 去抖。
 * - 一键上线：按 m7b → mcpu → medge 串行，任一失败即停（任务书 §6.5）。
 * - 一键全关：按 medge → mcpu → m7b 串行，best-effort（失败不阻塞后续，§6.7）。
 *   两个批量互斥；批量期间由页面禁用两个按钮。
 * - 失败自动重试由后端完成，job 带 attempt=1|2；前端只展示「第 2 次尝试」与最后 5 行输出。
 * - 命令终端：跟随 running job 的真实 output_tail；成功 5s 后自动收起，失败保留到下一次操作。
 *
 * 不在本 hook 里伪造任何状态：卡片状态永远来自 /api/models/status 的真实探测。
 */

/** 后端 flag 解锁轮询间隔（兜底路径；现场主路径是 Vite dev + 源码开关 HMR）。 */
const UNLOCK_POLL_MS = 2_000;
/** 组 job 状态轮询间隔（仅 state === "running" 时轮询）。 */
const JOB_POLL_MS = 600;
/** 页面隐藏时的轮询重试间隔：不打断链路，恢复可见后 1 秒内追上终态。 */
const HIDDEN_RETRY_MS = 1_500;
/** 成功 job 的命令终端延时自动收起（失败保持到下一次操作）。 */
const TERMINAL_AUTO_CLOSE_MS = 5_000;
/** job 状态连续查询失败上限（20 × 600ms ≈ 12s），超过后按任务失联处理，避免按钮永远转圈。 */
const MAX_JOB_POLL_FAILURES = 20;
/** 一键上线串行顺序（任务书 §3/§6.5：m7b → mcpu → medge）。 */
const BATCH_ORDER_UP: ControlGroupId[] = ["m7b", "mcpu", "medge"];
/** 一键全关串行顺序（§6.7：medge → mcpu → m7b）。 */
const BATCH_ORDER_DOWN: ControlGroupId[] = ["medge", "mcpu", "m7b"];
/** sessionStorage：解锁 HUD / 上膛动画本标签页只播一次，防刷新 / 重挂载重播。 */
const UNLOCK_FX_STORAGE_KEY = "wscf.liveControl.unlockFxPlayed";

/** 每组最近一次 job（running 时随 600ms 轮询更新）。 */
export type ControlJobMap = Partial<Record<ControlGroupId, ModelControlJob>>;

/** 请求在途的组（点击后立即可让同组三张卡一起 loading）。 */
export type ControlPendingMap = Partial<Record<ControlGroupId, ControlAction>>;

/** 批量里失败的一组（best-effort / 立即停止都记录，供状态条展示）。 */
export interface BatchFailure {
  group: ControlGroupId;
  reason: string;
}

/** 批量进度：真实串行任务状态，不是假进度条。 */
export interface BatchState {
  /** up = 一键上线；down = 一键全关。 */
  kind: ControlAction;
  running: boolean;
  /** 已执行完的组数（含失败组，0 ~ total）。 */
  done: number;
  total: number;
  /** 失败组与真实原因（一键全关 best-effort 时可能多组）。 */
  failures: BatchFailure[];
  /** 结束时间（毫秒）；running 时为 null。 */
  finishedAt: number | null;
}

export interface UseLiveControlOptions {
  /** 解锁边沿 false → true 时调用一次（播放一次 HUD 解锁动画；sessionStorage 已防重播）。 */
  onUnlocked?: () => void;
  /** 组 job 结束（成功或失败）后调用；页面应在此 force 刷新 /api/models/status。 */
  onJobSettled?: (job: ModelControlJob) => void | Promise<void>;
  /** 启动 / 停止 / job 轮询失败时调用；409 E_BUSY 也走这里（由页面降级为 warning）。 */
  onControlError?: (error: unknown, group: ControlGroupId) => void;
}

export interface LiveControl {
  /** 实时控制是否解锁（运行期源码开关 OR 后端 flag 文件）。 */
  unlocked: boolean;
  /** 每组最近一次 job。 */
  jobs: ControlJobMap;
  /** 已在请求中、尚未拿到 job 的组动作（立即让按钮进入 loading）。 */
  pending: ControlPendingMap;
  /** 命令终端当前展示的 job；null 表示收起。 */
  terminal: ModelControlJob | null;
  /** 批量进度；null 表示本次会话还没点过。 */
  batch: BatchState | null;
  /** 任一组有 job running 或请求在途。 */
  anyRunning: boolean;
  isGroupRunning: (group: ControlGroupId) => boolean;
  /** 该组最近一次 job 失败时返回 output_tail 最后 5 行；其余情况返回空数组。 */
  failureLines: (group: ControlGroupId) => string[];
  startGroup: (group: ControlGroupId) => void;
  stopGroup: (group: ControlGroupId) => void;
  /** 一键上线（up，失败即停）/ 一键全关（down，best-effort）互斥。 */
  startBatch: (action: ControlAction) => void;
  dismissTerminal: () => void;
}

interface GroupRun {
  job: ModelControlJob;
  /** 下一次轮询的 setTimeout 句柄（隐藏 / 结束时清空）。 */
  timer: number | null;
  /** 在途查询控制器（隐藏 / 结束 / 卸载时 abort）。 */
  controller: AbortController | null;
  /** 连续查询失败次数。 */
  failures: number;
  /** 等待终态的调用方（单组按钮 / 批量串行）。 */
  waiters: Array<(job: ModelControlJob | null) => void>;
}

/** 取输出尾部若干非空行（后端 output_tail 是字符串，可能含空行）。 */
function tailLines(text: string, count: number): string[] {
  const lines = String(text ?? "")
    .replace(/\r\n/g, "\n")
    .split("\n")
    .map((line) => line.replace(/\s+$/g, ""))
    .filter((line) => line.length > 0);
  return lines.slice(-count);
}

/** 从失败 job 提取一条可读原因（优先输出尾行，其次 exit_code）。 */
function failureReasonFromJob(job: ModelControlJob): string {
  const tail = tailLines(job.output_tail, 1)[0];
  if (tail) return tail.length > 160 ? tail.slice(0, 157) + "…" : tail;
  if (job.exit_code !== null) return "exit_code=" + job.exit_code;
  return "任务执行失败";
}

/** 本标签页是否已经播过解锁动画（sessionStorage 防刷新 / 重挂载重播）。 */
function hasPlayedUnlockFx(): boolean {
  try {
    if (typeof window === "undefined") return false;
    return window.sessionStorage.getItem(UNLOCK_FX_STORAGE_KEY) === "1";
  } catch {
    // SSR / 隐私模式下 sessionStorage 不可用：按未播放处理（仅当前内存会话生效）。
    return false;
  }
}

function markUnlockFxPlayed(): void {
  try {
    if (typeof window === "undefined") return;
    window.sessionStorage.setItem(UNLOCK_FX_STORAGE_KEY, "1");
  } catch {
    // sessionStorage 不可用时忽略：退化为当前内存会话内只播一次。
  }
}

/**
 * 后端 POST 202 只返回 {job_id, group, action, state, started_at}（见任务书 §4），
 * 不含 exit_code / output_tail / ended_at / attempt；这里补齐，避免 undefined 传播到 UI。
 */
function normalizeJob(job: ModelControlJob): ModelControlJob {
  return {
    job_id: String(job.job_id ?? ""),
    group: job.group,
    action: job.action,
    state: job.state,
    attempt: job.attempt === 2 ? 2 : 1,
    exit_code: job.exit_code ?? null,
    output_tail: typeof job.output_tail === "string" ? job.output_tail : "",
    started_at: Number(job.started_at) || 0,
    ended_at: job.ended_at ?? null,
  };
}

export function useLiveControl(options: UseLiveControlOptions): LiveControl {
  const [unlocked, setUnlocked] = useState<boolean>(() => isLiveControlEnabled());
  const [jobs, setJobs] = useState<ControlJobMap>({});
  const [pending, setPending] = useState<ControlPendingMap>({});
  const [terminal, setTerminal] = useState<ModelControlJob | null>(null);
  const [batch, setBatch] = useState<BatchState | null>(null);

  const optionsRef = useRef<UseLiveControlOptions>(options);
  const jobsRef = useRef<ControlJobMap>({});
  const pendingRef = useRef<ControlPendingMap>({});
  const runsRef = useRef<Map<ControlGroupId, GroupRun>>(new Map());
  /** 运行期源码开关（HMR 订阅）与后端兜底 flag 分开记录，OR 后得到 unlocked。 */
  const sourceUnlockedRef = useRef<boolean>(isLiveControlEnabled());
  const backendUnlockedRef = useRef<boolean>(false);
  const unlockedRef = useRef<boolean>(isLiveControlEnabled());
  const mountedRef = useRef<boolean>(true);
  const unlockAbortRef = useRef<AbortController | null>(null);
  const terminalCloseRef = useRef<number | null>(null);
  const batchRef = useRef<boolean>(false);

  // 回调放 ref：定时器 / 轮询闭包始终拿到页面最新回调，而无需重建定时器。
  useEffect(() => {
    optionsRef.current = options;
  });

  const commitJob = (job: ModelControlJob): void => {
    jobsRef.current = { ...jobsRef.current, [job.group]: job };
    if (!mountedRef.current) return;
    setJobs(jobsRef.current);
    setTerminal((prev) => (prev && prev.job_id === job.job_id ? job : prev));
  };

  const clearTerminalTimer = (): void => {
    if (terminalCloseRef.current !== null) {
      window.clearTimeout(terminalCloseRef.current);
      terminalCloseRef.current = null;
    }
  };

  const openTerminal = (job: ModelControlJob): void => {
    clearTerminalTimer();
    if (!mountedRef.current) return;
    setTerminal(job);
  };

  const scheduleTerminalClose = (jobId: string): void => {
    clearTerminalTimer();
    terminalCloseRef.current = window.setTimeout(() => {
      terminalCloseRef.current = null;
      if (!mountedRef.current) return;
      setTerminal((prev) => (prev && prev.job_id === jobId ? null : prev));
    }, TERMINAL_AUTO_CLOSE_MS);
  };

  const settleJob = (job: ModelControlJob): void => {
    const settledJob = normalizeJob(job);
    commitJob(settledJob);
    if (settledJob.state === "succeeded") scheduleTerminalClose(settledJob.job_id);
    const run = runsRef.current.get(settledJob.group);
    if (run) {
      if (run.timer !== null) {
        window.clearTimeout(run.timer);
        run.timer = null;
      }
      run.controller?.abort();
      run.controller = null;
      runsRef.current.delete(settledJob.group);
    }
    let notified: Promise<void>;
    try {
      notified = Promise.resolve(optionsRef.current.onJobSettled?.(settledJob)).then(
        () => undefined,
        () => undefined,
      );
    } catch {
      notified = Promise.resolve();
    }
    void notified.then(() => {
      run?.waiters.forEach((resolve) => resolve(settledJob));
    });
  };

  /** 任务状态彻底失联时按失败收尾（不伪造成功），让按钮 / 批量退出等待。 */
  const abandonRun = (group: ControlGroupId, reason: string): void => {
    const run = runsRef.current.get(group);
    if (!run) return;
    const abandoned: ModelControlJob = {
      ...run.job,
      state: "failed",
      ended_at: Date.now(),
      output_tail:
        (run.job.output_tail ? run.job.output_tail.replace(/\n$/, "") + "\n" : "") + "[前端] " + reason,
    };
    optionsRef.current.onControlError?.(new Error(reason), group);
    settleJob(abandoned);
  };

  function schedulePoll(group: ControlGroupId): void {
    const run = runsRef.current.get(group);
    if (!run || run.timer !== null) return;
    const hidden = typeof document !== "undefined" && document.hidden;
    // P0：页面隐藏时不直接 return，改成 1.5s 重试，保证轮询链路不断；
    // 恢复可见时 visibilitychange 会立即 pollJob，1 秒内追上终态。
    run.timer = window.setTimeout(() => {
      run.timer = null;
      void pollJob(group);
    }, hidden ? HIDDEN_RETRY_MS : JOB_POLL_MS);
  }

  async function pollJob(group: ControlGroupId): Promise<void> {
    const run = runsRef.current.get(group);
    if (!run || !mountedRef.current) return;
    // P0：隐藏 / 上一次请求仍在途时不能直接 return（链路会断），排一次重试再退出。
    if (typeof document !== "undefined" && document.hidden) {
      schedulePoll(group);
      return;
    }
    if (run.controller !== null) {
      schedulePoll(group);
      return;
    }
    const controller = new AbortController();
    run.controller = controller;
    try {
      const job = normalizeJob(await fetchModelControlJob(run.job.job_id, controller.signal));
      if (controller.signal.aborted || !mountedRef.current) return;
      if (!runsRef.current.has(group)) return;
      run.failures = 0;
      if (job.state === "running") {
        commitJob(job);
        schedulePoll(group);
        return;
      }
      settleJob(job);
    } catch (error) {
      if (controller.signal.aborted || !mountedRef.current) return;
      if (!runsRef.current.has(group)) return;
      if (error instanceof ApiError && error.status === 404) {
        abandonRun(group, "任务状态已丢失（portal 可能已重启），请刷新页面确认");
        return;
      }
      run.failures += 1;
      if (run.failures >= MAX_JOB_POLL_FAILURES) {
        abandonRun(group, "任务状态连续查询失败，已停止轮询：" + errorMessage(error));
        return;
      }
      schedulePoll(group);
    } finally {
      if (run.controller === controller) run.controller = null;
    }
  }

  const markPending = (group: ControlGroupId, action: ControlAction): void => {
    pendingRef.current = { ...pendingRef.current, [group]: action };
    if (mountedRef.current) setPending(pendingRef.current);
  };

  const clearPending = (group: ControlGroupId): void => {
    const next: ControlPendingMap = { ...pendingRef.current };
    delete next[group];
    pendingRef.current = next;
    if (mountedRef.current) setPending(next);
  };

  /** 执行一组 up/down；返回终态 job（请求失败 / 失联返回 null）。 */
  async function executeGroup(
    group: ControlGroupId,
    action: ControlAction,
  ): Promise<ModelControlJob | null> {
    if (runsRef.current.has(group) || pendingRef.current[group] !== undefined) {
      optionsRef.current.onControlError?.(
        new ApiError("该组正在执行，请等待当前任务结束", 409, "E_BUSY"),
        group,
      );
      return null;
    }
    markPending(group, action);
    let started: ModelControlJob;
    try {
      started = normalizeJob(
        action === "up" ? await startModelGroup(group) : await stopModelGroup(group),
      );
    } catch (error) {
      clearPending(group);
      optionsRef.current.onControlError?.(error, group);
      return null;
    }
    clearPending(group);
    if (!mountedRef.current) return null;
    if (started.state !== "running") {
      // 兼容后端直接返回终态（如 mock）：不做二次等待，但仍走统一的结束回调。
      settleJob(started);
      return started;
    }
    commitJob(started);
    openTerminal(started);
    const run: GroupRun = { job: started, timer: null, controller: null, failures: 0, waiters: [] };
    runsRef.current.set(group, run);
    schedulePoll(group);
    return await new Promise<ModelControlJob | null>((resolve) => {
      const current = runsRef.current.get(group);
      if (!current) {
        resolve(started);
        return;
      }
      current.waiters.push(resolve);
    });
  }

  /**
   * 串行批量：一键上线（m7b → mcpu → medge，失败即停）
   * 与一键全关（medge → mcpu → m7b，best-effort，失败不阻塞后续）。
   */
  async function startBatchInternal(action: ControlAction): Promise<void> {
    if (batchRef.current) return;
    if (runsRef.current.size > 0 || Object.keys(pendingRef.current).length > 0) {
      optionsRef.current.onControlError?.(
        new ApiError("有任务正在执行，请等待当前任务结束", 409, "E_BUSY"),
        action === "up" ? BATCH_ORDER_UP[0] : BATCH_ORDER_DOWN[0],
      );
      return;
    }
    const order = action === "up" ? BATCH_ORDER_UP : BATCH_ORDER_DOWN;
    /** 一键上线沿用「任一失败即停」；一键全关按 §6.7 best-effort 继续后续组。 */
    const stopOnFailure = action === "up";
    batchRef.current = true;
    if (mountedRef.current) {
      setBatch({
        kind: action,
        running: true,
        done: 0,
        total: order.length,
        failures: [],
        finishedAt: null,
      });
    }
    const failures: BatchFailure[] = [];
    let completed = 0;
    for (let index = 0; index < order.length; index += 1) {
      if (!mountedRef.current) break;
      const group = order[index];
      setBatch((prev) =>
        prev ? { ...prev, running: true, done: completed, failures: [...failures] } : prev,
      );
      const job = await executeGroup(group, action);
      if (!mountedRef.current) break;
      completed += 1;
      if (!job || job.state !== "succeeded") {
        failures.push({
          group,
          reason: job
            ? failureReasonFromJob(job)
            : action === "up"
              ? "上线请求失败"
              : "关闭请求失败",
        });
        setBatch((prev) =>
          prev ? { ...prev, done: completed, failures: [...failures] } : prev,
        );
        if (stopOnFailure) break;
      } else {
        setBatch((prev) =>
          prev ? { ...prev, done: completed, failures: [...failures] } : prev,
        );
      }
    }
    batchRef.current = false;
    if (!mountedRef.current) return;
    setBatch((prev) =>
      prev
        ? { ...prev, running: false, done: completed, failures: [...failures], finishedAt: Date.now() }
        : prev,
    );
  }

  /** 解锁状态汇总：源码开关 OR 后端 flag；只在 false→true 边沿播一次动画（sessionStorage 防重播）。 */
  const syncUnlocked = (): void => {
    const next = sourceUnlockedRef.current || backendUnlockedRef.current;
    if (next === unlockedRef.current) return;
    const previous = unlockedRef.current;
    unlockedRef.current = next;
    if (!mountedRef.current) return;
    setUnlocked(next);
    if (previous || !next) return;
    const onUnlocked = optionsRef.current.onUnlocked;
    if (!onUnlocked || hasPlayedUnlockFx()) return;
    markUnlockFxPlayed();
    onUnlocked();
  };

  /* 运行期源码开关订阅：改 featureFlags.ts 触发 HMR 后，1 秒内把新值推给页面。 */
  useEffect(() => {
    const unsubscribe = subscribeLiveControl((enabled: boolean) => {
      sourceUnlockedRef.current = enabled === true;
      syncUnlocked();
    });
    return unsubscribe;
    // 仅挂载一次：syncUnlocked 只读写 ref 与 setState，订阅长期有效。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  /* 后端 flag 兜底轮询：2s 一次；隐藏暂停；恢复立即拉一次；卸载 abort。 */
  useEffect(() => {
    if (typeof document === "undefined") return;
    let disposed = false;
    let timer: number | null = null;

    const stopTimer = (): void => {
      if (timer !== null) {
        window.clearInterval(timer);
        timer = null;
      }
    };
    const startTimer = (): void => {
      if (disposed || timer !== null) return;
      timer = window.setInterval(() => {
        void pollUnlock();
      }, UNLOCK_POLL_MS);
    };
    async function pollUnlock(): Promise<void> {
      if (document.hidden) return;
      if (unlockAbortRef.current !== null) return;
      const controller = new AbortController();
      unlockAbortRef.current = controller;
      try {
        const result = await fetchControlUnlock(controller.signal);
        if (controller.signal.aborted || disposed) return;
        backendUnlockedRef.current = result.enabled === true;
        syncUnlocked();
      } catch {
        // 解锁探测失败静默：保持当前状态，2s 后重试（401 由 lib/portal 统一跳登录）。
      } finally {
        if (unlockAbortRef.current === controller) unlockAbortRef.current = null;
      }
    }
    const handleVisibility = (): void => {
      if (document.hidden) {
        stopTimer();
        unlockAbortRef.current?.abort();
        unlockAbortRef.current = null;
        return;
      }
      void pollUnlock();
      startTimer();
    };

    if (!document.hidden) {
      void pollUnlock();
      startTimer();
    }
    document.addEventListener("visibilitychange", handleVisibility);
    return () => {
      disposed = true;
      stopTimer();
      unlockAbortRef.current?.abort();
      unlockAbortRef.current = null;
      document.removeEventListener("visibilitychange", handleVisibility);
    };
    // 仅挂载一次：pollUnlock / syncUnlocked 只读写 ref 与 setState。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  /*
   * job 轮询的可见性（P0）：
   * - 可见：遍历所有在跑的组，立即 pollJob + schedulePoll，切回窗口 1 秒内追上终态；
   * - 隐藏：abort 在途请求，但保留 1.5s 重试链路（浏览器会节流，但不会断）；
   * - settleJob 负责清 run.timer，避免定时器泄漏/二次轮询。
   */
  useEffect(() => {
    if (typeof document === "undefined") return;
    const clearRunTimer = (run: GroupRun): void => {
      if (run.timer !== null) {
        window.clearTimeout(run.timer);
        run.timer = null;
      }
    };
    const handleVisibility = (): void => {
      const visible = document.visibilityState !== "hidden";
      runsRef.current.forEach((run, group) => {
        if (visible) {
          // 立即查一次，同时补一条定时器兜底（pollJob 内部也会按运行态续排）。
          clearRunTimer(run);
          run.controller?.abort();
          run.controller = null;
          void pollJob(group);
          schedulePoll(group);
          return;
        }
        // 隐藏：abort 在途请求，但保留重试链路（schedulePoll 在 hidden 下用 1.5s）。
        run.controller?.abort();
        run.controller = null;
        clearRunTimer(run);
        schedulePoll(group);
      });
    };
    document.addEventListener("visibilitychange", handleVisibility);
    return () => document.removeEventListener("visibilitychange", handleVisibility);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  /* 卸载：清全部定时器、abort 在途请求，避免泄漏。 */
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      unlockAbortRef.current?.abort();
      unlockAbortRef.current = null;
      clearTerminalTimer();
      runsRef.current.forEach((run) => {
        if (run.timer !== null) window.clearTimeout(run.timer);
        run.controller?.abort();
      });
      runsRef.current.clear();
      batchRef.current = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const anyRunning =
    BATCH_ORDER_UP.some((group) => jobs[group]?.state === "running") ||
    Object.keys(pending).length > 0;

  return {
    unlocked,
    jobs,
    pending,
    terminal,
    batch,
    anyRunning,
    isGroupRunning: (group: ControlGroupId): boolean =>
      jobs[group]?.state === "running" || pending[group] !== undefined,
    failureLines: (group: ControlGroupId): string[] => {
      const job = jobs[group];
      if (!job || job.state !== "failed") return [];
      return tailLines(job.output_tail, 5);
    },
    startGroup: (group: ControlGroupId): void => {
      void executeGroup(group, "up");
    },
    stopGroup: (group: ControlGroupId): void => {
      void executeGroup(group, "down");
    },
    startBatch: (action: ControlAction): void => {
      void startBatchInternal(action);
    },
    dismissTerminal: (): void => {
      clearTerminalTimer();
      setTerminal(null);
    },
  };
}
