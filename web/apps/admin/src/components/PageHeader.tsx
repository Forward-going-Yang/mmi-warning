import type { ReactNode } from "react";

export interface PageHeaderProps {
  title: ReactNode;
  subtitle?: ReactNode;
  extra?: ReactNode;
  accent?: boolean;
}

export function PageHeader({ title, subtitle, extra, accent = true }: PageHeaderProps) {
  return (
    <div className="page-header">
      <div className="page-header-main">
        <h1 className="page-title">
          {accent ? <span className="page-title-accent" /> : null}
          <span>{title}</span>
        </h1>
        {subtitle ? <div className="page-subtitle">{subtitle}</div> : null}
      </div>
      {extra ? <div className="page-extra">{extra}</div> : null}
    </div>
  );
}
