import { LEVEL_META, type Level } from "@wscf/shared";

interface Props {
  level: Level | null;
  size?: "sm" | "md";
}

/**
 * 三档等级徽标：颜色/底色/描边取共享包 LEVEL_META。
 * level 为 null（正常消息 / 未分级）时不渲染：正常消息白字、不能用「—」占位，
 * 避免大屏出现空徽标或被误读成等级。
 */
export function LevelBadge({ level, size = "md" }: Props) {
  if (!level) return null;
  const meta = LEVEL_META[level];
  return (
    <span
      className={"lv-badge lv-badge--" + size}
      style={{ color: meta.color, background: meta.bg, borderColor: meta.border }}
    >
      {meta.label}
    </span>
  );
}
