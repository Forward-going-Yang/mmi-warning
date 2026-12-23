import { Button, Tooltip } from "antd";
import { DesktopOutlined } from "@ant-design/icons";
import { buildScreenSwitchUrl } from "../lib/portal";

export interface PortalSwitchProps {
  /** 附加 class（默认沿用顶栏内联布局，不加新样式）。 */
  className?: string;
}

/**
 * 顶栏「切换大屏 →」按钮（8501 → 8502）。
 *
 * 契约（.deploy/REDESIGN_CONTRACT.md「通用」）：同标签页跳转
 * http://<当前 host>:8502/?from=8501。这里用 antd Button 的 href 形态渲染 <a>：
 * - 不加 target，保持同标签页（契约要求）；
 * - 地址由 lib/portal.ts 的 buildScreenSwitchUrl 统一生成，组件不自己拼 URL；
 * - 依赖浏览器默认导航，避免 window.open 被拦截策略影响。
 */
export function PortalSwitch({ className }: PortalSwitchProps) {
  const href = buildScreenSwitchUrl();
  return (
    <Tooltip title={"同一标签页打开 8502 大屏：" + href}>
      <Button href={href} icon={<DesktopOutlined />} className={className}>
        切换大屏 →
      </Button>
    </Tooltip>
  );
}
