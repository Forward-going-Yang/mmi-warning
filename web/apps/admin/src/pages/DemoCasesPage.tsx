import { useState } from "react";
import type { Key } from "react";
import { Button, Table, Tag, Tooltip } from "antd";
import type { TableColumnsType } from "antd";
import { ReloadOutlined } from "@ant-design/icons";
import { useQuery } from "@tanstack/react-query";
import { formatTs } from "@wscf/shared";
import { PageHeader } from "../components/PageHeader";
import { ErrorAlert } from "../components/ErrorAlert";
import { emptyLocale } from "../components/EmptyState";
import { LevelBadge } from "../components/badges";
import type { DemoCaseItem, DemoContextRef } from "../lib/portal";
import { fetchDemoCases } from "../lib/portal";
import "../styles/insight.css";

/**
 * 演示案例页（P5，只读）。
 *
 * - 数据源：GET /api/demo/cases（core.clues.demo = 1，ts DESC）；
 * - 每条案例标「案例回放」+ 事件时间：事件时间是案例场景时间，判级使用事件自带时间，
 *   不做"时间穿越"（见 docs/grading-model.md §6.3）；
 * - 点击行或「展开详情」查看：判级依据 / context_refs 上下文 / 等级色块 / 复核状态；
 * - 纯只读，不提供复核、编辑、删除、音频入口。
 */

/** risk_dir -> 展示色（与后端 risk_label 文案配合）。 */
const RISK_TONE: Record<string, string> = {
  suicide: "#ff5d5d",
  self_harm: "#f5b83d",
  assault: "#ff7a45",
  escape: "#4da3ff",
  contraband: "#c9a6ff",
  meeting: "#3ddc97",
  lookout: "#8ea0b8",
  none: "#8ea0b8",
};

const GRADE_TONE: Record<string, string> = {
  待复核: "gold",
  已复核: "green",
  关闭: "default",
};

function riskTone(riskDir: string): string {
  return RISK_TONE[riskDir] ?? "#8ea0b8";
}

function gradeTone(status: string): string {
  if (status in GRADE_TONE) return GRADE_TONE[status];
  if (status.includes("关闭")) return "default";
  if (status.includes("已复核")) return "green";
  return "gold";
}

function asLevel(value: number | null): 1 | 2 | 3 | null {
  return value === 1 || value === 2 || value === 3 ? value : null;
}

const REF_ROLE_LABELS: Record<string, string> = {
  prev: "前文",
  current: "当前",
  next: "后文",
  event: "事件",
  clue: "线索",
};

/** context_refs 防御性渲染：优先展示 role/ts/text，未知结构回退 JSON。 */
function ContextRefList({ refs }: { refs: DemoContextRef[] }) {
  if (refs.length === 0) {
    return <span className="muted">无上下文引用（context_refs 为空）</span>;
  }
  return (
    <div className="demo-ref-list">
      {refs.map((ref, index) => {
        const role = typeof ref.role === "string" ? ref.role : "";
        const text = typeof ref.text === "string" ? ref.text : "";
        const ts = typeof ref.ts === "number" ? ref.ts : null;
        return (
          <div className="demo-ref" key={index}>
            <span className="demo-ref-index">{index + 1}</span>
            {role ? <Tag className="demo-ref-role">{REF_ROLE_LABELS[role] ?? role}</Tag> : null}
            {ts !== null ? <span className="demo-ref-ts mono">{formatTs(ts)}</span> : null}
            <span className={"demo-ref-text" + (text ? "" : " muted")}>
              {text || JSON.stringify(ref)}
            </span>
          </div>
        );
      })}
    </div>
  );
}

function DemoDetail({ record }: { record: DemoCaseItem }) {
  return (
    <div className="demo-detail">
      <div className="demo-detail-col">
        <div className="demo-detail-title">判级依据</div>
        {record.evidence.length > 0 ? (
          record.evidence.map((item, index) => {
            const percent = Math.max(0, Math.min(100, Math.round((item.weight ?? 0) * 100)));
            return (
              <div className="demo-evidence" key={item.factor + "-" + index}>
                <div className="demo-evidence-head">
                  <span className="demo-evidence-label">{item.label}</span>
                  <span className="demo-evidence-weight mono">
                    {item.weight === null ? "-" : item.weight.toFixed(2)}
                  </span>
                </div>
                <div className="demo-evidence-bar">
                  <span style={{ width: percent + "%" }} />
                </div>
                <div className="demo-evidence-detail">{item.detail}</div>
                <div className="demo-evidence-factor mono">{item.factor}</div>
              </div>
            );
          })
        ) : (
          <span className="muted">无依据摘要</span>
        )}
      </div>

      <div className="demo-detail-col">
        <div className="demo-detail-title">
          语境上下文 <span className="demo-detail-count">{record.context_refs.length}</span>
        </div>
        <ContextRefList refs={record.context_refs} />
      </div>

      <div className="demo-detail-col demo-detail-side">
        <div className="demo-detail-title">等级 / 状态</div>
        <div className="demo-detail-level">
          <LevelBadge level={asLevel(record.level)} />
          <Tag color={gradeTone(record.grade_status)} className="demo-grade-tag">
            {record.grade_status}
          </Tag>
          <span className="demo-risk" style={{ color: riskTone(record.risk_dir) }}>
            <span className="dot" style={{ background: riskTone(record.risk_dir) }} />
            {record.risk_label}
          </span>
        </div>
        <p className="demo-summary">{record.chair_summary || "（无判级摘要）"}</p>
        <div className="demo-meta-list">
          <div>
            <span className="demo-meta-label">线索编号</span>
            <span className="mono">{record.clue_id}</span>
          </div>
          <div>
            <span className="demo-meta-label">风险方向</span>
            <span style={{ color: riskTone(record.risk_dir) }}>{record.risk_label}</span>
          </div>
          <div>
            <span className="demo-meta-label">监室 / 犯人</span>
            <span>
              {record.room || "-"} · {record.inmate_name || "-"}
            </span>
          </div>
          <div>
            <span className="demo-meta-label">事件时间</span>
            <span className="mono">{formatTs(record.ts)}</span>
          </div>
        </div>
      </div>
    </div>
  );
}

export function DemoCasesPage() {
  const [expandedKeys, setExpandedKeys] = useState<readonly Key[]>([]);

  const casesQuery = useQuery({
    queryKey: ["demo", "cases"],
    queryFn: ({ signal }) => fetchDemoCases(50, signal),
  });

  const items = casesQuery.data?.items ?? [];
  const total = casesQuery.data?.total ?? items.length;

  const toggleRow = (clueId: string) => {
    setExpandedKeys((previous) =>
      previous.includes(clueId)
        ? previous.filter((key) => key !== clueId)
        : [...previous, clueId],
    );
  };

  const columns: TableColumnsType<DemoCaseItem> = [
    {
      title: "事件时间（案例回放）",
      dataIndex: "ts",
      width: 232,
      render: (value: number) => (
        <span className="demo-time">
          <Tag color="gold" className="demo-replay-tag">
            案例回放
          </Tag>
          <span className="mono">{formatTs(value)}</span>
        </span>
      ),
    },
    {
      title: "等级",
      dataIndex: "level",
      width: 92,
      render: (value: number | null) => <LevelBadge level={asLevel(value)} />,
    },
    {
      title: "风险方向",
      dataIndex: "risk_label",
      width: 128,
      render: (value: string, record) => (
        <span className="demo-risk" style={{ color: riskTone(record.risk_dir) }}>
          <span className="dot" style={{ background: riskTone(record.risk_dir) }} />
          {value}
        </span>
      ),
    },
    {
      title: "监室",
      dataIndex: "room",
      width: 108,
      render: (value: string | null) => value || <span className="muted">-</span>,
    },
    {
      title: "犯人",
      dataIndex: "inmate_name",
      width: 110,
      render: (value: string | null) => value || <span className="muted">-</span>,
    },
    {
      title: "判级摘要",
      dataIndex: "chair_summary",
      ellipsis: true,
      render: (value: string) =>
        value ? (
          <Tooltip title={value} placement="topLeft">
            <span className="demo-summary-cell">{value}</span>
          </Tooltip>
        ) : (
          <span className="muted">-</span>
        ),
    },
    {
      title: "状态",
      dataIndex: "grade_status",
      width: 100,
      render: (value: string) => <Tag color={gradeTone(value)}>{value}</Tag>,
    },
  ];

  return (
    <div className="page-stack">
      <PageHeader
        title="演示案例"
        subtitle={
          <>
            <span>共 {total} 条案例（core.clues.demo = 1）</span>
            <span>事件时间为案例场景时间，判级使用事件自带时间，不做"时间穿越"</span>
            <span className="crud-readonly">只读页面，不提供复核 / 编辑入口</span>
          </>
        }
        extra={
          <Button
            icon={<ReloadOutlined />}
            loading={casesQuery.isFetching}
            onClick={() => {
              void casesQuery.refetch();
            }}
          >
            刷新案例
          </Button>
        }
      />

      {casesQuery.isError ? (
        <ErrorAlert
          error={casesQuery.error}
          title="演示案例加载失败"
          onRetry={() => {
            void casesQuery.refetch();
          }}
        />
      ) : null}

      <div className="panel">
        <div className="panel-head">
          <span className="panel-title">
            案例回放列表
            <span className="count">共 {total} 条</span>
          </span>
          <span className="panel-head-extra muted">点击行展开依据与上下文</span>
        </div>
        <Table<DemoCaseItem>
          rowKey="clue_id"
          columns={columns}
          dataSource={items}
          loading={casesQuery.isLoading}
          pagination={false}
          locale={emptyLocale("暂无演示案例（core.clues.demo = 1）")}
          scroll={{ x: 1180 }}
          rowClassName="clickable-row"
          expandable={{
            expandedRowKeys: expandedKeys,
            onExpandedRowsChange: (keys) => setExpandedKeys(keys),
            expandedRowRender: (record) => <DemoDetail record={record} />,
            expandedRowClassName: () => "demo-expanded-row",
            expandIcon: ({ expanded, onExpand, record }) => (
              <Button
                type="link"
                size="small"
                onClick={(event) => {
                  event.stopPropagation();
                  onExpand(record, event);
                }}
              >
                {expanded ? "收起" : "展开详情"}
              </Button>
            ),
          }}
          onRow={(record) => ({
            onClick: () => toggleRow(record.clue_id),
          })}
        />
        <div className="insight-footnote">
          <span>案例数据来自 core.clues；device / inmate 关联缺失时监室与犯人显示 "-"。</span>
          <span>刷新仅重新拉取列表，不改动任何数据。</span>
        </div>
      </div>
    </div>
  );
}
