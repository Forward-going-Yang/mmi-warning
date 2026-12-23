import { Fragment, useEffect, useMemo, useState } from "react";
import {
  Alert,
  App as AntdApp,
  Button,
  Form,
  Input,
  Modal,
  Popconfirm,
  Select,
  Space,
  Table,
  Tag,
} from "antd";
import type { TableColumnsType } from "antd";
import {
  CheckCircleFilled,
  ClockCircleOutlined,
  CloseOutlined,
  PlusOutlined,
  ReloadOutlined,
  SearchOutlined,
} from "@ant-design/icons";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import dayjs from "dayjs";
import { ApiError } from "@wscf/shared";
import { PageHeader } from "../components/PageHeader";
import { ErrorAlert } from "../components/ErrorAlert";
import { emptyLocale } from "../components/EmptyState";
import { getUser } from "../lib/auth";
import { errorMessage, isForbidden } from "../lib/portal";
import type { SlangConditions } from "../lib/portal";
import {
  createSlangTerm,
  deleteSlangTerm,
  fetchSlangTerms,
  isRouteMissing,
  updateSlangTerm,
} from "../lib/slangApi";
import type { SlangTermEntry, SlangTermInput } from "../lib/slangApi";
import "../styles/crud.css";
import "../styles/slang.css";

/**
 * 黑话注入页（8501 /slang）· 现场演示版。
 *
 * - 页头三层说明：① 词表命中（精确）② 语义命中（bge-m3 ≥ 0.82）③ 权重 0（只注释不定级）；
 * - 词库统计条 + 搜索 + 表格（词条 / 别名 / 含义 / 类别 / 条件 / 权重 / 状态 / 行尾操作）；
 * - 新增 / 编辑 / 删除：GET/POST/PUT/DELETE /api/rules/slang（契约 §C，仅 root 可写）；
 * - 保存后展示「约 15 秒后边缘生效」倒计时：弹窗成功态 + 页面提示条；
 * - 演示优先：无 CSS 动画、字号 11~13px，颜色复用 styles.css / tokens.css 的暗色变量。
 */

/** 词库分发到边缘的观测延迟（演示口径：约 15 秒）。 */
const EDGE_DISPATCH_SECONDS = 15;

const CATEGORY_LABELS: Record<string, string> = {
  escape: "逃跑",
  contraband: "违禁品",
  lookout: "望风",
  meeting: "串供/会面",
  violence: "暴力",
  suicide: "自伤自杀",
  other: "其他",
};

const CATEGORY_OPTIONS = Object.entries(CATEGORY_LABELS).map(([value, label]) => ({ value, label }));

const MONTH_OPTIONS = Array.from({ length: 12 }, (_, index) => ({
  value: index + 1,
  label: String(index + 1) + " 月",
}));

const FESTIVAL_NAME_ALIASES: Record<string, string> = {
  "春节": "spring_festival",
  "过年": "spring_festival",
  "spring_festival": "spring_festival",
  "中秋": "mid_autumn",
  "中秋节": "mid_autumn",
  "mid_autumn": "mid_autumn",
  "国庆": "national_day",
  "国庆节": "national_day",
  "national_day": "national_day",
};

const FESTIVAL_NAMES: Record<string, string> = {
  spring_festival: "春节",
  mid_autumn: "中秋",
  national_day: "国庆",
};

function splitSlangList(value: string | undefined): string[] {
  const items = (value ?? "")
    .split(/[，,、;；\n]+/)
    .map((item) => item.trim())
    .filter(Boolean);
  return Array.from(new Set(items));
}

function parseTimeWindowsText(value: string | undefined): string[] {
  const result: string[] = [];
  for (const item of splitSlangList(value)) {
    const match = item.match(/^(\d{1,2}):(\d{2})\s*[-~～]\s*(\d{1,2}):(\d{2})$/);
    if (!match) continue;
    const startHour = Number(match[1]);
    const startMinute = Number(match[2]);
    const endHour = Number(match[3]);
    const endMinute = Number(match[4]);
    if (startHour > 23 || endHour > 23 || startMinute > 59 || endMinute > 59) continue;
    const window =
      String(startHour).padStart(2, "0") + ":" + String(startMinute).padStart(2, "0") +
      "-" +
      String(endHour).padStart(2, "0") + ":" + String(endMinute).padStart(2, "0");
    if (!result.includes(window)) result.push(window);
  }
  return result;
}

function parseFestivalsText(
  value: string | undefined,
): Array<{ name: string; offset_days: [number, number] }> {
  const result: Array<{ name: string; offset_days: [number, number] }> = [];
  for (const item of splitSlangList(value)) {
    const [rawName, rawRange] = item.split(/[:：]/);
    const name = FESTIVAL_NAME_ALIASES[(rawName ?? "").trim()] ?? (rawName ?? "").trim();
    if (!name) continue;
    let offset: [number, number] = [0, 0];
    if (rawRange) {
      const rangeMatch = rawRange.match(/^\s*(-?\d+)\s*[~～]\s*(-?\d+)\s*$/);
      if (rangeMatch) {
        offset = [Number(rangeMatch[1]), Number(rangeMatch[2])];
      }
    }
    result.push({ name, offset_days: offset });
  }
  return result;
}

function festivalsToText(festivals: SlangConditions["festivals"]): string {
  return (festivals ?? [])
    .map((item) => {
      if (typeof item === "string") return item;
      const name = FESTIVAL_NAMES[item.name] ?? item.name;
      const offset = Array.isArray(item.offset_days) && item.offset_days.length === 2
        ? item.offset_days
        : null;
      return offset ? name + ":" + offset[0] + "~" + offset[1] : name;
    })
    .join("，");
}

/** 现场录入四步（静态呈现，四步与弹窗提示一一对应）。 */
const DEMO_STEPS = [
  "填词 / 别名 / 含义",
  "保存",
  "约 15 秒分发到边缘",
  "说一句含该词的话看注释",
] as const;
const DEMO_STEP_MARKS = ["①", "②", "③", "④"] as const;

/** 新增/编辑弹窗表单值：词条/别名/含义/类别 + 语境条件；其余字段保存时回传原值。 */
interface SlangFormValues {
  term: string;
  aliasesText?: string;
  meaning?: string;
  category?: string;
  roomsText?: string;
  months?: number[];
  timeWindowsText?: string;
  festivalsText?: string;
  requiredContextText?: string;
  excludeContextText?: string;
}

interface EditorState {
  mode: "create" | "edit";
  term: SlangTermEntry | null;
}

interface SlangSaveArgs {
  mode: "create" | "edit";
  id?: string;
  input: SlangTermInput;
}

/** 保存成功回执：驱动弹窗成功态与页面「边缘生效」倒计时条。 */
interface SaveReceipt {
  term: string;
  meaning: string;
  /** 边缘生效截止时间（epoch ms）。 */
  deadline: number;
}

interface ConditionBadge {
  key: string;
  label: string;
  detail: string;
  tone: "plain" | "context";
}

function categoryLabel(category: string): string {
  if (!category) return "未分类";
  return CATEGORY_LABELS[category] ?? category;
}

/** conditions -> 表格徽标：required_context 强调为「需语境」，其余条件收成中性小标签。 */
function conditionBadges(conditions: SlangConditions): ConditionBadge[] {
  const badges: ConditionBadge[] = [];
  const required = conditions.required_context ?? [];
  if (required.length > 0) {
    badges.push({
      key: "required_context",
      label: "需语境",
      detail: "同现语境：" + required.join(" / "),
      tone: "context",
    });
  }
  const windows = conditions.time_windows ?? [];
  if (windows.length > 0) {
    badges.push({ key: "time_windows", label: "时段", detail: windows.join(" / "), tone: "plain" });
  }
  const months = conditions.months ?? [];
  if (months.length > 0) {
    badges.push({ key: "months", label: "月份", detail: months.join(" / ") + " 月", tone: "plain" });
  }
  const festivals = conditions.festivals ?? [];
  if (festivals.length > 0) {
    const names = festivals.map((item) => (typeof item === "string" ? item : item.name));
    badges.push({ key: "festivals", label: "节日", detail: names.join(" / "), tone: "plain" });
  }
  const rooms = conditions.rooms ?? [];
  if (rooms.length > 0) {
    badges.push({ key: "rooms", label: "房间", detail: rooms.join(" / "), tone: "plain" });
  }
  const excluded = conditions.exclude_context ?? [];
  if (excluded.length > 0) {
    badges.push({
      key: "exclude_context",
      label: "排除语境",
      detail: excluded.join(" / "),
      tone: "plain",
    });
  }
  return badges;
}

/** 现场录入四步条：done = 已完成步数，active = 当前步下标。 */
function DemoFlowSteps({ done, active }: { done: number; active: number }) {
  return (
    <div className="slang-flow" aria-label="现场录入四步">
      {DEMO_STEPS.map((text, index) => (
        <Fragment key={text}>
          {index > 0 ? (
            <span className="slang-flow-arrow" aria-hidden="true">
              →
            </span>
          ) : null}
          <div
            className={[
              "slang-flow-step",
              index < done ? "is-done" : "",
              index === active ? "is-active" : "",
            ]
              .filter(Boolean)
              .join(" ")}
          >
            <span className="slang-flow-index" aria-hidden="true">
              {DEMO_STEP_MARKS[index]}
            </span>
            <span className="slang-flow-text">{text}</span>
          </div>
        </Fragment>
      ))}
    </div>
  );
}

function ConditionsCell({ conditions }: { conditions: SlangConditions }) {
  const badges = conditionBadges(conditions);
  if (badges.length === 0) return <span className="muted">无条件</span>;
  return (
    <span className="slang-conditions">
      {badges.map((badge) => (
        <Tag
          key={badge.key}
          title={badge.detail}
          className={badge.tone === "context" ? "slang-cond-tag slang-cond-tag-context" : "slang-cond-tag"}
        >
          {badge.label}
        </Tag>
      ))}
    </span>
  );
}

export function SlangInjectPage() {
  const { message } = AntdApp.useApp();
  const queryClient = useQueryClient();
  const [form] = Form.useForm<SlangFormValues>();

  const role = getUser()?.role;
  const canWrite = role === "root";

  const [keyword, setKeyword] = useState("");
  const [editor, setEditor] = useState<EditorState | null>(null);
  const [modalView, setModalView] = useState<"form" | "saved">("form");
  const [receipt, setReceipt] = useState<SaveReceipt | null>(null);
  const [remaining, setRemaining] = useState(0);

  const rulesQuery = useQuery({
    queryKey: ["rules", "slang"],
    queryFn: ({ signal }) => fetchSlangTerms(signal),
  });

  const data = rulesQuery.data;
  const allTerms = useMemo(() => data?.terms ?? [], [data]);
  const warnings = data?.warnings ?? [];
  const enabledCount = useMemo(() => allTerms.filter((term) => term.enabled).length, [allTerms]);

  /*
   * 统计条口径：GET /api/rules/slang 未返回条目创建 / 更新时间，无法可靠统计「今日新增」，
   * 因此按需求只展示前两项（总条数 / 启用数）；语料文件更新时间放在右侧元信息里。
   */

  const keywordText = keyword.trim().toLowerCase();
  const terms = useMemo(() => {
    if (!keywordText) return allTerms;
    return allTerms.filter((term) =>
      [term.term, term.meaning, ...term.aliases]
        .join(" ")
        .toLowerCase()
        .includes(keywordText),
    );
  }, [allTerms, keywordText]);

  const updatedText = data?.updated_at
    ? dayjs(data.updated_at).isValid()
      ? dayjs(data.updated_at).format("YYYY-MM-DD HH:mm:ss")
      : data.updated_at
    : rulesQuery.isLoading
      ? "读取中…"
      : "未知（文件不可读）";

  // 保存回执倒计时：1s 一跳、状态驱动，无 CSS 动画。
  useEffect(() => {
    if (!receipt) return;
    let timer: number | null = null;
    const tick = () => {
      const left = Math.max(0, Math.ceil((receipt.deadline - Date.now()) / 1000));
      setRemaining(left);
      if (left <= 0 && timer !== null) {
        window.clearInterval(timer);
        timer = null;
      }
    };
    tick();
    timer = window.setInterval(tick, 1000);
    return () => {
      if (timer !== null) window.clearInterval(timer);
    };
  }, [receipt]);

  const progressPercent = receipt
    ? Math.min(
        100,
        Math.max(
          0,
          Math.round(((EDGE_DISPATCH_SECONDS - remaining) / EDGE_DISPATCH_SECONDS) * 100),
        ),
      )
    : 0;

  // 打开弹窗时回填（新增用默认类别，编辑回填现有字段；其余字段保存时回传原值避免被清空）。
  useEffect(() => {
    if (!editor) return;
    form.resetFields();
    if (editor.mode === "edit" && editor.term) {
      form.setFieldsValue({
        term: editor.term.term,
        aliasesText: (editor.term.aliases ?? []).join("，"),
        meaning: editor.term.meaning,
        category: editor.term.category || undefined,
        roomsText: (editor.term.conditions?.rooms ?? []).join("，"),
        months: editor.term.conditions?.months ?? [],
        timeWindowsText: (editor.term.conditions?.time_windows ?? []).join("，"),
        festivalsText: festivalsToText(editor.term.conditions?.festivals),
        requiredContextText: (editor.term.conditions?.required_context ?? []).join("，"),
        excludeContextText: (editor.term.conditions?.exclude_context ?? []).join("，"),
      });
      return;
    }
    form.setFieldsValue({
      category: "other",
      roomsText: "",
      months: [],
      timeWindowsText: "",
      festivalsText: "",
      requiredContextText: "",
      excludeContextText: "",
    });
  }, [editor, form]);

  const slangFailText = (error: unknown): string => {
    if (isForbidden(error)) return "无权限：黑话语料仅系统管理员（root）可写入";
    if (error instanceof ApiError && (error.code === "E_DUPLICATE_TERM" || error.status === 409)) {
      return "该黑话词条已存在（term 重复），请直接编辑原条目";
    }
    if (isRouteMissing(error)) {
      return "后端接口未就绪（等待 be-content 提供 POST/PUT/DELETE /api/rules/slang）";
    }
    return errorMessage(error);
  };

  const saveMutation = useMutation({
    mutationFn: async (args: SlangSaveArgs) => {
      if (args.mode === "edit" && args.id) return updateSlangTerm(args.id, args.input);
      return createSlangTerm(args.input);
    },
    onSuccess: (_result, args) => {
      setReceipt({
        term: args.input.term,
        meaning: (args.input.meaning ?? "").trim(),
        deadline: Date.now() + EDGE_DISPATCH_SECONDS * 1000,
      });
      setRemaining(EDGE_DISPATCH_SECONDS);
      setModalView("saved");
      void queryClient.invalidateQueries({ queryKey: ["rules", "slang"] });
    },
    onError: (error) => {
      message.error(slangFailText(error));
    },
  });

  const removeMutation = useMutation({
    mutationFn: (term: SlangTermEntry) => deleteSlangTerm(term.id),
    onSuccess: (_result, term) => {
      message.success("已删除黑话「" + term.term + "」");
      void queryClient.invalidateQueries({ queryKey: ["rules", "slang"] });
    },
    onError: (error) => {
      message.error(slangFailText(error));
    },
  });

  const openCreate = () => {
    if (!canWrite) return;
    setModalView("form");
    setEditor({ mode: "create", term: null });
  };

  const openEdit = (term: SlangTermEntry) => {
    if (!canWrite) return;
    setModalView("form");
    setEditor({ mode: "edit", term });
  };

  const closeEditor = () => {
    if (saveMutation.isPending) return;
    setEditor(null);
    setModalView("form");
  };

  const handleSubmit = async () => {
    if (!editor) return;
    let values: SlangFormValues;
    try {
      values = await form.validateFields();
    } catch {
      return;
    }
    const base = editor.mode === "edit" ? editor.term : null;
    const aliases = Array.from(
      new Set(
        (values.aliasesText ?? "")
          .split(/[，,、\s]+/)
          .map((item) => item.trim())
          .filter(Boolean),
      ),
    );
    // 语境条件：按当前部署现场填写；留空则删除该条件（无条件的词 = 出现词/别名即注释）。
    // 保留后端已有但本页未暴露的扩展条件键，避免编辑时丢失。
    const conditions: Record<string, unknown> = { ...(base?.conditions ?? {}) };
    for (const key of [
      "rooms",
      "months",
      "time_windows",
      "festivals",
      "required_context",
      "exclude_context",
    ]) {
      delete conditions[key];
    }
    const rooms = splitSlangList(values.roomsText);
    if (rooms.length > 0) conditions.rooms = rooms;
    const months = Array.from(new Set(values.months ?? []))
      .filter((month) => Number.isInteger(month) && month >= 1 && month <= 12)
      .sort((a, b) => a - b);
    if (months.length > 0) conditions.months = months;
    const timeWindows = parseTimeWindowsText(values.timeWindowsText);
    if (timeWindows.length > 0) conditions.time_windows = timeWindows;
    const festivals = parseFestivalsText(values.festivalsText);
    if (festivals.length > 0) conditions.festivals = festivals;
    const requiredContext = splitSlangList(values.requiredContextText);
    if (requiredContext.length > 0) conditions.required_context = requiredContext;
    const excludeContext = splitSlangList(values.excludeContextText);
    if (excludeContext.length > 0) conditions.exclude_context = excludeContext;
    const input: SlangTermInput = {
      term: values.term.trim(),
      aliases,
      conditions,
      meaning: (values.meaning ?? "").trim(),
      category: (values.category ?? "").trim(),
      // 本页不编辑这些字段：编辑时回传原值，避免 PUT 把这些字段清空。
      severity: base?.severity ?? "",
      weight: base ? base.weight : null,
      source: base?.source ?? "",
    };
    saveMutation.mutate({ mode: editor.mode, id: editor.term?.id, input });
  };

  const savedView = modalView === "saved" && receipt !== null;
  const modalTitle = savedView
    ? remaining > 0
      ? "已保存 · 等待边缘生效"
      : "已保存 · 边缘已生效"
    : editor?.mode === "edit"
      ? "编辑黑话"
      : "新增黑话";

  const columns: TableColumnsType<SlangTermEntry> = [
    {
      title: "词条",
      dataIndex: "term",
      width: 180,
      render: (value: string, record) => (
        <span className="slang-term-cell">
          <span className="slang-term-name">{value}</span>
          <span className="slang-term-id mono">{record.id}</span>
        </span>
      ),
    },
    {
      title: "别名",
      dataIndex: "aliases",
      width: 140,
      render: (value: string[]) =>
        value.length > 0 ? (
          <span className="slang-alias" title={value.join(" / ")}>
            {value.join(" / ")}
          </span>
        ) : (
          <span className="muted">—</span>
        ),
    },
    {
      title: "含义",
      dataIndex: "meaning",
      width: 240,
      render: (value: string) =>
        value ? (
          <span className="slang-meaning-text" title={value}>
            {value}
          </span>
        ) : (
          <span className="muted">未填写</span>
        ),
    },
    {
      title: "类别",
      dataIndex: "category",
      width: 100,
      render: (value: string) =>
        value ? (
          <Tag className="slang-category-tag">{categoryLabel(value)}</Tag>
        ) : (
          <span className="muted">未分类</span>
        ),
    },
    {
      title: "条件",
      key: "conditions",
      width: 200,
      render: (_value, record) => <ConditionsCell conditions={record.conditions} />,
    },
    {
      title: "权重",
      dataIndex: "weight",
      width: 130,
      render: (value: number | null) =>
        <span
          className="slang-weight-off"
          title={value ? "历史权重 " + value + "；黑话已不参与判级，仅作注释" : "黑话不参与判级，仅作注释"}
        >
          0<span className="slang-weight-note"> · 仅注释</span>
        </span>,
    },
    {
      title: "状态",
      dataIndex: "enabled",
      width: 86,
      render: (value: boolean) =>
        value ? (
          <Tag className="slang-status-on">启用</Tag>
        ) : (
          <Tag className="slang-status-off">停用</Tag>
        ),
    },
    {
      title: "操作",
      key: "action",
      width: canWrite ? 118 : 76,
      align: "right",
      render: (_value, record) => (
        <span className="crud-actions">
          {canWrite ? (
            <Button type="link" size="small" onClick={() => openEdit(record)}>
              编辑
            </Button>
          ) : null}
          {canWrite ? (
            <Popconfirm
              title={"删除黑话「" + record.term + "」"}
              description="删除后写入词库（PG + JSON 备份、audit_log），流水线下一句即生效，确认删除？"
              okText="删除"
              cancelText="取消"
              okButtonProps={{ danger: true }}
              onConfirm={() => removeMutation.mutate(record)}
            >
              <Button
                type="link"
                size="small"
                danger
                loading={removeMutation.isPending && removeMutation.variables?.id === record.id}
              >
                删除
              </Button>
            </Popconfirm>
          ) : null}
          {canWrite ? null : <span className="muted slang-readonly-inline">只读</span>}
        </span>
      ),
    },
  ];

  return (
    <div className="page-stack slang-page">
      <PageHeader
        title="黑话注入"
        subtitle={
          <>
            <span>
              词表 {allTerms.length} 条 · 启用 {enabledCount} 条
            </span>
            <span>保存后约 15 秒分发到边缘（mtime 热加载）</span>
            <span className={canWrite ? "muted" : "slang-readonly"}>
              {canWrite ? "可维护（root）" : "当前账号只读：仅 root 可写入词库"}
            </span>
          </>
        }
        extra={
          <Space>
            <Button
              icon={<ReloadOutlined />}
              loading={rulesQuery.isFetching}
              onClick={() => {
                void rulesQuery.refetch();
              }}
            >
              刷新
            </Button>
            {canWrite ? (
              <Button type="primary" icon={<PlusOutlined />} onClick={openCreate}>
                新增黑话
              </Button>
            ) : (
              <Tag>只读账号</Tag>
            )}
          </Space>
        }
      />

      <section className="slang-layers" aria-label="黑话识别三层说明">
        <article className="slang-layer slang-layer-exact">
          <h2 className="slang-layer-title">
            <span className="slang-layer-index" aria-hidden="true">
              ①
            </span>
            <span>词表命中</span>
            <span className="slang-layer-sep" aria-hidden="true">
              ·
            </span>
            <span className="slang-layer-chip">精确</span>
          </h2>
          <p className="slang-layer-desc">
            term / 别名逐字匹配消息文本，命中即在大屏标注「黑话：词（含义）」。
          </p>
        </article>
        <article className="slang-layer slang-layer-semantic">
          <h2 className="slang-layer-title">
            <span className="slang-layer-index" aria-hidden="true">
              ②
            </span>
            <span>语义命中</span>
            <span className="slang-layer-sep" aria-hidden="true">
              ·
            </span>
            <span className="slang-layer-chip">bge-m3 0.82</span>
          </h2>
          <p className="slang-layer-desc">
            原词未出现时，bge-m3 句向量相似度 ≥ 0.82 视为语义命中，仅作注释候选。
          </p>
        </article>
        <article className="slang-layer slang-layer-weight">
          <h2 className="slang-layer-title">
            <span className="slang-layer-index" aria-hidden="true">
              ③
            </span>
            <span>权重 0</span>
            <span className="slang-layer-sep" aria-hidden="true">
              ·
            </span>
            <span className="slang-layer-chip">只注释不定级</span>
          </h2>
          <p className="slang-layer-desc">
            判级时黑话因子权重恒为 0，命中只追加注释，不参与打分与等级裁决。
          </p>
        </article>
      </section>

      {rulesQuery.isError ? (
        <ErrorAlert
          error={rulesQuery.error}
          title="黑话语料加载失败"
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
            <ul className="slang-warning-list">
              {warnings.map((warning, index) => (
                <li key={index}>{warning}</li>
              ))}
            </ul>
          }
        />
      ) : null}

      {receipt ? (
        <div className={"slang-edge" + (remaining > 0 ? "" : " is-ready")}>
          <span className="slang-edge-icon" aria-hidden="true">
            {remaining > 0 ? <ClockCircleOutlined /> : <CheckCircleFilled />}
          </span>
          <div className="slang-edge-body" aria-live="polite">
            <span className="slang-edge-title">已保存「{receipt.term}」</span>
            <span className="slang-edge-text">
              {remaining > 0
                ? "约 15 秒后边缘生效 · 正在分发词库（保存已写入审计日志）"
                : "词库已分发到边缘，现在说一句含该词的话即可在大屏看到注释"}
            </span>
          </div>
          <span className="slang-edge-count">
            {remaining > 0 ? (
              <>
                <b>{remaining}</b>s
              </>
            ) : (
              "已生效"
            )}
          </span>
          <Button
            type="text"
            size="small"
            className="slang-edge-close"
            icon={<CloseOutlined />}
            aria-label="关闭生效提示"
            onClick={() => setReceipt(null)}
          />
          <span className="slang-edge-bar" aria-hidden="true">
            <span style={{ width: progressPercent + "%" }} />
          </span>
        </div>
      ) : null}

      <section className="panel slang-stats" aria-label="词库统计">
        <div className="slang-stat">
          <span className="slang-stat-label">总条数</span>
          <span className="slang-stat-value">
            {rulesQuery.isLoading ? "—" : allTerms.length}
            <em>条</em>
          </span>
        </div>
        <div className="slang-stat">
          <span className="slang-stat-label">启用数</span>
          <span className="slang-stat-value slang-stat-ok">
            {rulesQuery.isLoading ? "—" : enabledCount}
            <em>条</em>
          </span>
        </div>
        <div className="slang-stats-meta">
          <span>
            语料更新 <span className="mono">{updatedText}</span>
          </span>
          <span>写入后约 15 秒分发到边缘 · 词库热加载</span>
        </div>
      </section>

      <div className="panel slang-library">
        <div className="panel-head">
          <span className="panel-title">
            黑话词库
            <span className="count">
              {keywordText
                ? "命中 " + terms.length + " / " + allTerms.length
                : "共 " + allTerms.length + " 条"}
            </span>
          </span>
          <span className="panel-head-extra">
            <Input
              className="filter-search slang-search"
              allowClear
              value={keyword}
              prefix={<SearchOutlined className="muted" />}
              placeholder="搜索词条 / 别名 / 含义"
              onChange={(event) => setKeyword(event.target.value)}
            />
          </span>
        </div>
        <Table<SlangTermEntry>
          rowKey="id"
          className="slang-table"
          size="middle"
          columns={columns}
          dataSource={terms}
          loading={rulesQuery.isLoading}
          locale={emptyLocale(keywordText ? "没有匹配的黑话规则" : "语料暂无规则条目")}
          scroll={{ x: 1194 }}
          pagination={{ pageSize: 20, showSizeChanger: false, hideOnSinglePage: true }}
        />
        <div className="slang-footnote">
          <span>
            语料来源：PG public.slang_terms（JSON 备份 config/slang_terms.json，可用 WSCF_SLANG_PATH 覆盖）。
          </span>
          <span>term 重复返回 409 E_DUPLICATE_TERM；保存后列表立即刷新，边缘约 15 秒生效。</span>
        </div>
      </div>

      <Modal
        open={Boolean(editor)}
        width={760}
        className="crud-modal slang-editor"
        title={modalTitle}
        okText="保存"
        cancelText="取消"
        confirmLoading={saveMutation.isPending}
        maskClosable={!saveMutation.isPending}
        footer={
          savedView ? (
            <Button type="primary" onClick={closeEditor}>
              完成
            </Button>
          ) : undefined
        }
        onOk={() => {
          void handleSubmit();
        }}
        onCancel={closeEditor}
      >
        {savedView && receipt ? (
          <div className={"slang-saved" + (remaining > 0 ? "" : " is-ready")}>
            <div className="slang-saved-hero">
              <span className="slang-saved-icon" aria-hidden="true">
                {remaining > 0 ? <ClockCircleOutlined /> : <CheckCircleFilled />}
              </span>
              <div className="slang-saved-main">
                <div className="slang-saved-title">已保存「{receipt.term}」</div>
                <div className="slang-saved-sub">
                  {remaining > 0
                    ? "约 15 秒后边缘生效，请稍候再验证"
                    : "词库已分发到边缘，可以开始现场验证"}
                </div>
              </div>
              <div className="slang-saved-timer">
                {remaining > 0 ? (
                  <>
                    <span className="slang-saved-timer-num">{remaining}</span>
                    <span className="slang-saved-timer-unit">秒</span>
                  </>
                ) : (
                  <span className="slang-saved-timer-done">已生效</span>
                )}
              </div>
            </div>
            <div className="slang-saved-bar" aria-hidden="true">
              <span style={{ width: progressPercent + "%" }} />
            </div>
            <DemoFlowSteps done={remaining > 0 ? 2 : 3} active={remaining > 0 ? 2 : 3} />
            <div className="slang-saved-next">
              下一步：对着对讲说一句含「{receipt.term}」的话，观察大屏消息卡片是否出现
              <span className="slang-saved-quote">
                黑话：{receipt.term}
                {receipt.meaning ? "（" + receipt.meaning + "）" : ""}
              </span>
              注释。
            </div>
          </div>
        ) : (
          <>
            <section className="slang-tip" aria-label="现场录入提示">
              <div className="slang-tip-head">
                <span className="slang-tip-title">现场录入提示</span>
                <span className="slang-tip-sub">保存后约 15 秒分发到边缘，按下面四步即可现场投屏验证</span>
              </div>
              <DemoFlowSteps done={0} active={0} />
            </section>
            <Form form={form} layout="vertical" className="slang-form">
              <div className="slang-form-row">
                <Form.Item
                  name="term"
                  label="词条"
                  rules={[{ required: true, whitespace: true, message: "请输入词条（不能为空）" }]}
                >
                  <Input autoFocus maxLength={32} placeholder="如：上路 / 月饼 / 老地方" />
                </Form.Item>
                <Form.Item name="category" label="类别（可选）">
                  <Select allowClear options={CATEGORY_OPTIONS} placeholder="选择类别" />
                </Form.Item>
              </div>
              <Form.Item name="meaning" label="含义">
                <Input.TextArea
                  rows={3}
                  maxLength={120}
                  showCount
                  placeholder="该词在监所语境下的含义，如：指自杀或寻短见"
                />
              </Form.Item>
              <Form.Item
                name="aliasesText"
                label="别名（可选，逗号分隔）"
                extra="现场说的别名、简称都可以填；命中后注释仍显示规范词条。"
              >
                <Input maxLength={200} placeholder="如：老地点，老位子" />
              </Form.Item>
              <div className="slang-form-section-title">
                语境条件（可选；都留空 = 出现词/别名就注释）
              </div>
              <div className="slang-form-hint">
                按本监狱实际填写：不同监所的房间名、作息时段、节日窗口、前后句习惯不同；
                这些条件只影响“是否显示注释”，不影响判级/分值（黑话仍是 0 分注释）。
              </div>
              <Form.Item
                name="roomsText"
                label="房间条件"
                extra="当前设备所在监室/场域包含任一名称才命中；如：监室，放风场。"
              >
                <Input maxLength={200} placeholder="如：监室，放风场" />
              </Form.Item>
              <Form.Item
                name="months"
                label="月份条件"
                extra="不选 = 不限月份；仅在指定月份内才命中。"
              >
                <Select
                  mode="multiple"
                  allowClear
                  options={MONTH_OPTIONS}
                  placeholder="如：12 月、1 月、2 月"
                />
              </Form.Item>
              <Form.Item
                name="timeWindowsText"
                label="时段条件"
                extra="格式 HH:MM-HH:MM，多个用逗号分隔；支持跨午夜，如 21:00-06:00。"
              >
                <Input maxLength={200} placeholder="如：21:00-06:00，00:00-05:00" />
              </Form.Item>
              <Form.Item
                name="festivalsText"
                label="节日条件"
                extra="格式 节日名:前~后天数；支持 春节/中秋/国庆 或 spring_festival 等；如 春节:-10~20；不填=不限节日。"
              >
                <Input maxLength={200} placeholder="如：春节:-10~20，中秋:-7~7" />
              </Form.Item>
              <Form.Item
                name="requiredContextText"
                label="必须出现的语境词"
                extra="当前句或最近 5 句至少出现一个才命中；多个用逗号分隔。"
              >
                <Input maxLength={200} placeholder="如：老地方，东西，晚上" />
              </Form.Item>
              <Form.Item
                name="excludeContextText"
                label="不能出现的语境词"
                extra="当前句或最近 5 句出现任一，即不显示注释（用于排除正常用法）。"
              >
                <Input maxLength={200} placeholder="如：食堂，午饭，红烧肉" />
              </Form.Item>
            </Form>
            <div className="crud-form-hint">
              黑话只做展示注释（命中时显示「黑话：词（含义）」），不参与判级打分；保存后写入词库并审计，边缘按 mtime 热加载。
            </div>
          </>
        )}
      </Modal>
    </div>
  );
}

export default SlangInjectPage;
