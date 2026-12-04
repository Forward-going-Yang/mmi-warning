import type { ReactNode, RefObject } from "react";

interface PanelProps {
  title: ReactNode;
  subtitle?: ReactNode;
  actions?: ReactNode;
  /** 全屏目标元素引用（由 usePanelWindow 提供）。 */
  rootRef?: RefObject<HTMLElement>;
  className?: string;
  children: ReactNode;
}

/** 通用面板：标题 + 副标题 + 右上角操作 + 内容区。 */
export function Panel({ title, subtitle, actions, rootRef, className = "", children }: PanelProps) {
  return (
    <section className={"panel " + className} ref={rootRef}>
      <header className="panel-head">
        <div className="panel-head-main">
          <div className="panel-title">
            <span className="panel-title-dot" aria-hidden="true" />
            {title}
          </div>
          {subtitle ? <div className="panel-sub">{subtitle}</div> : null}
        </div>
        {actions ? <div className="panel-actions">{actions}</div> : null}
      </header>
      <div className="panel-body">{children}</div>
    </section>
  );
}
