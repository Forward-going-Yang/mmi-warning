import type { ExplainV1 } from "@wscf/shared";
import { memo, useEffect, useMemo, useState } from "react";
import type { ClueItem, ScreenMessageItem } from "../lib/clues";
import {
  isSceneExcluded,
  sceneBarText,
  sceneOfExplain,
  scenePeriodLabel,
} from "../lib/scene";

interface Props {
  /** 当前判级范围（监室优先、其次监区；null = 全部监区 → 场景按「监室」）。 */
  scopeName: string | null;
  /** 已加载消息：仅用于「本屏」场景外计数，不改变消息流内容（不隐藏任何消息）。 */
  messages: readonly ScreenMessageItem[];
  /** 当前可见线索 + explain：仅用于「本屏」例外 / 未识别计数。 */
  clues: readonly ClueItem[];
  explainFor: (clueId: string) => ExplainV1 | null;
}

/** 每分钟检查一次时段（夜间/日间），避免场景条每秒重渲染。 */
function useScenePeriod(): string {
  const [period, setPeriod] = useState(() => scenePeriodLabel());
  useEffect(() => {
    const timer = window.setInterval(() => setPeriod(scenePeriodLabel()), 60_000);
    return () => window.clearInterval(timer);
  }, []);
  return period;
}

/**
 * 顶部场景条（P1-8）：`场景：监所 · 夜间监室`。
 *
 * - 场景文案由「机构 + 时段 + 当前判级范围」推导（不伪造 AI 结论，也不依赖后端新字段）；
 * - 右侧「本屏」计数只统计当前已加载的消息 / 线索，用于验收「场景外灰显但仍在」；
 * - 场景门控三态规则常显：场景内正常判级 / 例外需明确风险 / 场景外灰显不判级。
 */
function SceneBarImpl({ scopeName, messages, clues, explainFor }: Props) {
  const period = useScenePeriod();
  const text = useMemo(() => sceneBarText(period, scopeName), [period, scopeName]);

  const counts = useMemo(() => {
    let excluded = 0;
    for (const message of messages) {
      if (isSceneExcluded(message)) excluded += 1;
    }
    let exception = 0;
    let unknown = 0;
    for (const clue of clues) {
      const state = sceneOfExplain(explainFor(clue.clue_id))?.state;
      if (state === "exception") exception += 1;
      else if (state === "unknown") unknown += 1;
    }
    return { excluded, exception, unknown };
  }, [messages, clues, explainFor]);

  return (
    <div className="v2-scene-bar" aria-label={"当前场景：" + text}>
      <span className="v2-scene-dot" aria-hidden="true" />
      <span className="v2-scene-kicker">场景：</span>
      <span
        className="v2-scene-value"
        title="当前场景由机构 + 时段（21:00–06:00 夜间）+ 判级范围推导；单条消息/线索的场景判断见角标与解释抽屉"
      >
        {text}
      </span>
      <span className="v2-scene-gate" aria-label="场景门控规则">
        <span className="v2-scene-gate-item" data-state="in_scope">
          场景内 · 正常判级
        </span>
        <span className="v2-scene-gate-item" data-state="exception">
          例外 · 需明确风险
        </span>
        <span className="v2-scene-gate-item" data-state="excluded">
          场景外 · 灰显不判级
        </span>
      </span>
      <span className="v2-scene-counts">
        {counts.excluded > 0 ? (
          <span
            className="v2-scene-count"
            data-state="excluded"
            title={
              "当前已加载 " +
              messages.length +
              " 条消息中场景外 " +
              counts.excluded +
              " 条：灰显但不隐藏、不参与判级、不推送线索"
            }
          >
            本屏场景外 {counts.excluded}
          </span>
        ) : null}
        {counts.exception > 0 ? (
          <span
            className="v2-scene-count"
            data-state="exception"
            title={
              "当前已加载线索中例外 " +
              counts.exception +
              " 条：出现明确风险且有证据才判级，卡片标「·例外」"
            }
          >
            本屏例外 {counts.exception}
          </span>
        ) : null}
        {counts.unknown > 0 ? (
          <span
            className="v2-scene-count"
            data-state="unknown"
            title={
              "当前已加载线索中场景未识别 " +
              counts.unknown +
              " 条：按原规则判级，建议复核"
            }
          >
            本屏未识别 {counts.unknown}
          </span>
        ) : null}
      </span>
    </div>
  );
}

/**
 * R5 性能：App 每秒因 L1 倒计时重渲染，场景条只在消息/线索/范围变化时更新，
 * 这里 memo 化跳过每秒的无谓 reconciliation。
 */
export const SceneBar = memo(SceneBarImpl);
