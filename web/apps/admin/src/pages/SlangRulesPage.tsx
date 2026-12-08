import { useMemo, useState } from "react";
import { Alert, Button, Input, Table, Tag, Tooltip } from "antd";
import type { TableColumnsType } from "antd";
import { ReloadOutlined, SearchOutlined } from "@ant-design/icons";
import { useQuery } from "@tanstack/react-query";
import dayjs from "dayjs";
import { PageHeader } from "../components/PageHeader";
import { ErrorAlert } from "../components/ErrorAlert";
import { emptyLocale } from "../components/EmptyState";
import type { SlangConditions, SlangTerm } from "../lib/portal";
import { fetchSlangRules } from "../lib/portal";
import "../styles/insight.css";

/**
 * 黑话规则页（P5，只读）。
 *
 * - 数据源：GET /api/rules/slang（读取 config/slang_terms.json，可用 WSCF_SLANG_PATH 覆盖）；
 * - 顶部展示语料路径、文件更新时间、节日日历与条目统计；
 * - 表格展示 term / 分类 / 严重度 / 权重 / 触发条件（月份/节日/时段/房间/同现/排除）/ 来源；
 * - 只读：语料文件不通过本页修改，修改需运维在中心机编辑 JSON 后刷新本页。
 */

const CATEGORY_LABELS: Record<string, string> = {
  escape: "逃跑",
  contraband: "违禁品",
  lookout: "望风",
  meeting: "串供/会面",
  violence: "暴力",
  suicide: "自伤自杀",
  other: "其他",
};

const SEVERITY_META: Record<string, { label: string; color: string }> = {
  low: { label: "低", color: "#3ddc97" },
  medium: { label: "中", color: "#f5b83d" },
  high: { label: "高", color: "#ff5d5d" },
};

const FESTIVAL_LABELS: Record<string, string> = {
  spring_festival: "春节",
  mid_autumn: "中秋",
  national_day: "国庆",
  new_year: "元旦",
  dragon_boat: "端午",
};

function categoryLabel(category: string): string {
  if (!category) return "-";
  return CATEGORY_LABELS[category] ?? category;
}

function severityMeta(severity: string): { label: string; color: string } {
  if (!severity) return { label: "-", color: "#8ea0b8" };
  return SEVERITY_META[severity] ?? { label: severity, color: "#8ea0b8" };
}

function festivalLabel(name: string): string {
  return FESTIVAL_LABELS[name] ?? name;
}

interface ConditionTag {
  key: string;
  text: string;
  color?: string;
}

/** 条件 -> 可读标签：月份 / 节日 / 时段 / 房间 / 同现 / 排除。 */
function conditionTags(conditions: SlangConditions): ConditionTag[] {
  const tags: ConditionTag[] = [];
  if (Array.isArray(conditions.months) && conditions.months.length > 0) {
    tags.push({ key: "months", text: "月份 " + conditions.months.join("/"), color: "blue" });
  }
  if (Array.isArray(conditions.festivals) && conditions.festivals.length > 0) {
    const labels = conditions.festivals.map((item) => {
      if (typeof item === "string") return festivalLabel(item);
      const offsets =
        Array.isArray(item.offset_days) && item.offset_days.length > 0
          ? "（" + item.offset_days.join("~") + " 天）"
          : "";
      return festivalLabel(item.name) + offsets;
    });
    tags.push({ key: "festivals", text: "节日 " + labels.join(" / "), color: "gold" });
  }
  if (Array.isArray(conditions.time_windows) && conditions.time_windows.length > 0) {
    tags.push({ key: "time_windows", text: "时段 " + conditions.time_windows.join(" / "), color: "geekblue" });
  }
  if (Array.isArray(conditions.rooms) && conditions.rooms.length > 0) {
    tags.push({ key: "rooms", text: "房间 " + conditions.rooms.join(" / "), color: "cyan" });
  }
  if (Array.isArray(conditions.required_context) && conditions.required_context.length > 0) {
    tags.push({ key: "required_context", text: "同现 " + conditions.required_context.join(" / "), color: "purple" });
  }
  if (Array.isArray(conditions.exclude_context) && conditions.exclude_context.length > 0) {
    tags.push({ key: "exclude_context", text: "排除 " + conditions.exclude_context.join(" / ") });
  }
  return tags;
}

function ConditionsCell({ conditions }: { conditions: SlangConditions }) {
  const tags = conditionTags(conditions);
  if (tags.length === 0) return <span className="muted">无条件（始终命中）</span>;
  return (
    <span className="rules-conditions">
      {tags.map((tag) => (
        <Tag key={tag.key} color={tag.color} className="rules-cond-tag">
          {tag.text}
        </Tag>
      ))}
    </span>
  );
}

export function SlangRulesPage() {
  const [keyword, setKeyword] = useState("");

  const rulesQuery = useQuery({
    queryKey: ["rules", "slang"],
    queryFn: ({ signal }) => fetchSlangRules(signal),
  });

  const data = rulesQuery.data;
  const allTerms = data?.terms ?? [];
  const keywordText = keyword.trim().toLowerCase();
  const terms = useMemo(() => {
    if (!keywordText) return allTerms;
    return allTerms.filter((term) =>
      [term.id, term.term, term.category, term.source, term.season_note, ...term.aliases]
        .join(" ")
        .toLowerCase()
        .includes(keywordText),
    );
  }, [allTerms, keywordText]);

  const enabledCount = allTerms.filter((term) => term.enabled).length;
  const updatedText = data?.updated_at
    ? dayjs(data.updated_at).isValid()
      ? dayjs(data.updated_at).format("YYYY-MM-DD HH:mm:ss")
      : data.updated_at
    : "未知（文件不可读）";
  const festivalSummary = Object.entries(data?.festivals ?? {})
    .map(([name, dates]) => festivalLabel(name) + "（" + dates.length + "）")
    .join(" · ");
  const warnings = data?.warnings ?? [];

  const columns: TableColumnsType<SlangTerm> = [
    {
      title: "词条",
      dataIndex: "term",
      width: 190,
      render: (value: string, record) => (
        <span className="rules-term">
          <span className="rules-term-main">{value}</span>
          <span className="rules-term-id mono">{record.id}</span>
          {record.aliases.length > 0 ? (
            <span className="rules-term-aliases">
              {record.aliases.map((alias) => (
                <Tag key={alias} className="rules-alias-tag">
                  {alias}
                </Tag>
              ))}
            </span>
          ) : null}
        </span>
      ),
    },
    {
      title: "分类",
      dataIndex: "category",
      width: 110,
      render: (value: string) => <Tag className="rules-category-tag">{categoryLabel(value)}</Tag>,
    },
    {
      title: "严重度",
      dataIndex: "severity",
      width: 92,
      render: (value: string) => {
        const meta = severityMeta(value);
        return (
          <span className="rules-severity" style={{ color: meta.color }}>
            <span className="dot" style={{ background: meta.color }} />
            {meta.label}
          </span>
        );
      },
    },
    {
      title: "权重",
      dataIndex: "weight",
      width: 78,
      align: "right",
      render: (value: number | null) => <span className="mono">{value === null ? "-" : value}</span>,
    },
    {
      title: "触发条件（月份 / 节日 / 时段 / 房间 / 同现 / 排除）",
      dataIndex: "conditions",
      width: 430,
      render: (value: SlangConditions) => <ConditionsCell conditions={value ?? {}} />,
    },
    {
      title: "来源",
      dataIndex: "source",
      width: 120,
      render: (value: string) => value || <span className="muted">-</span>,
    },
    {
      title: "季节提示",
      dataIndex: "season_note",
      width: 180,
      ellipsis: true,
      render: (value: string) =>
        value ? (
          <Tooltip title={value} placement="topLeft">
            <span className="rules-note">{value}</span>
          </Tooltip>
        ) : (
          <span className="muted">-</span>
        ),
    },
    {
      title: "启用",
      dataIndex: "enabled",
      width: 86,
      render: (value: boolean) =>
        value ? (
          <Tag color="green">启用</Tag>
        ) : (
          <Tag className="rules-disabled-tag">停用</Tag>
        ),
    },
  ];

  return (
    <div className="page-stack">
      <PageHeader
        title="黑话规则"
        subtitle={
          <>
            <span>只读语料 · 共 {allTerms.length} 条术语（启用 {enabledCount} 条）</span>
            <span>条件不满足不命中；季节线索只作语境，不直接改等级</span>
            <span className="crud-readonly">只读页面，不可编辑语料</span>
          </>
        }
        extra={
          <Button
            icon={<ReloadOutlined />}
            loading={rulesQuery.isFetching}
            onClick={() => {
              void rulesQuery.refetch();
            }}
          >
            重新读取语料
          </Button>
        }
      />

      {rulesQuery.isError ? (
        <ErrorAlert
          error={rulesQuery.error}
          title="黑话规则加载失败"
          onRetry={() => {
            void rulesQuery.refetch();
          }}
        />
      ) : null}

      {warnings.length > 0 ? (
        <Alert
          type={allTerms.length > 0 ? "warning" : "error"}
          showIcon
          message="语料文件告警"
          description={
            <ul className="rules-warning-list">
              {warnings.map((warning, index) => (
                <li key={index}>{warning}</li>
              ))}
            </ul>
          }
        />
      ) : null}

      <div className="panel rules-meta">
        <div className="rules-meta-grid">
          <div className="rules-meta-item rules-meta-path">
            <span className="rules-meta-label">语料路径</span>
            <span className="rules-meta-value mono">{data?.path ?? "读取中…"}</span>
          </div>
          <div className="rules-meta-item">
            <span className="rules-meta-label">文件更新时间</span>
            <span className="rules-meta-value">{updatedText}</span>
          </div>
          <div className="rules-meta-item">
            <span className="rules-meta-label">节日日历</span>
            <span className="rules-meta-value">{festivalSummary || "-"}</span>
          </div>
          <div className="rules-meta-item">
            <span className="rules-meta-label">条目统计</span>
            <span className="rules-meta-value">
              {allTerms.length} 条 · 启用 {enabledCount} 条
            </span>
          </div>
        </div>
        <Tag className="rules-readonly-tag">只读</Tag>
      </div>

      <div className="panel">
        <div className="panel-head">
          <span className="panel-title">
            黑话语料
            <span className="count">共 {terms.length} 条</span>
          </span>
          <span className="panel-head-extra">
            <Input
              className="filter-search rules-search"
              allowClear
              value={keyword}
              prefix={<SearchOutlined className="muted" />}
              placeholder="搜索词条 / 别名 / 分类 / 来源"
              onChange={(event) => setKeyword(event.target.value)}
            />
          </span>
        </div>
        <Table<SlangTerm>
          rowKey="id"
          columns={columns}
          dataSource={terms}
          loading={rulesQuery.isLoading}
          locale={emptyLocale(keywordText ? "没有匹配的黑话规则" : "语料暂无规则条目")}
          scroll={{ x: 1290 }}
          pagination={{ pageSize: 20, showSizeChanger: false, hideOnSinglePage: true }}
        />
        <div className="insight-footnote">
          <span>语料来源：config/slang_terms.json（可用 WSCF_SLANG_PATH 覆盖）。</span>
          <span>修改语料需在中心机编辑 JSON 文件；刷新本页即重新读取，无需重启 portal。</span>
        </div>
      </div>
    </div>
  );
}
