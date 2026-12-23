import { FINE_EMOTION_META, type FineEmotionLabel } from "../lib/fineEmotion";

interface Props {
  label: FineEmotionLabel;
  size?: "sm" | "md" | "xs";
}

/**
 * 情绪细标签：只显示一个标签，不显示置信度/百分比/分数/排名。
 * 证据不足/冲突按产品口径落“平静”；颜色仅帮助扫读，不表意强弱。
 */
export function FineEmotionTag({ label, size = "sm" }: Props) {
  const meta = FINE_EMOTION_META[label] ?? FINE_EMOTION_META["平静"];
  return (
    <span
      className={"fine-emo-tag fine-emo-tag--" + size}
      style={{ color: meta.color, background: meta.bg, borderColor: meta.border }}
      data-fine-emotion={label}
    >
      <span className="fine-emo-dot" aria-hidden="true" />
      {label}
    </span>
  );
}
