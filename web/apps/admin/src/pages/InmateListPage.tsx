import { useState } from "react";
import { App as AntdApp, Button, Input, Popconfirm, Select, Table, Tag } from "antd";
import type { TableColumnsType } from "antd";
import { PlusOutlined, SearchOutlined, UserOutlined } from "@ant-design/icons";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useSearchParams } from "react-router-dom";
import { ApiError } from "@wscf/shared";
import type { DeviceBrief } from "@wscf/shared";
import { PageHeader } from "../components/PageHeader";
import { ErrorAlert } from "../components/ErrorAlert";
import { emptyLocale } from "../components/EmptyState";
import { InmateDrawer } from "../components/InmateDrawer";
import { InmateFormModal } from "../components/InmateFormModal";
import { LevelBadge, PersonCell, RiskBadge, UnreadCount } from "../components/badges";
import { useAreas } from "../hooks/useAreas";
import { getUser } from "../lib/auth";
import { joinRoom } from "../lib/labels";
import { fetchCells, fetchInmates } from "../lib/manageApi";
import type { InmateRecord } from "../lib/manageApi";
import { deleteInmate, errorMessage, isForbidden } from "../lib/portal";
import "../styles/crud.css";
import "../styles/manage.css";

interface EditorState {
  mode: "create" | "edit";
  inmate: InmateRecord | null;
}

export function InmateListPage() {
  const queryClient = useQueryClient();
  const { message } = AntdApp.useApp();
  const [searchParams, setSearchParams] = useSearchParams();
  const initialAreaId = searchParams.get("area_id") ?? undefined;
  const initialCellId = searchParams.get("cell_id") ?? undefined;
  const initialKeyword = searchParams.get("q") ?? "";

  const [areaId, setAreaId] = useState<string | undefined>(initialAreaId);
  const [cellId, setCellId] = useState<string | undefined>(initialCellId);
  const [inputValue, setInputValue] = useState(initialKeyword);
  const [keyword, setKeyword] = useState(initialKeyword);
  const [activeInmateId, setActiveInmateId] = useState<string | null>(null);
  const [editor, setEditor] = useState<EditorState | null>(null);

  const role = getUser()?.role;
  const canWrite = role === "root" || role === "leader";

  const areasQuery = useAreas();

  /** 监室下拉：选了监区就只看该监区，未选监区时拉全量（按监室名 + 监区名区分）。 */
  const cellsQuery = useQuery({
    queryKey: ["cells", "filter", areaId ?? ""],
    queryFn: ({ signal }) => fetchCells({ area_id: areaId ?? null }, signal),
  });

  const inmatesQuery = useQuery({
    queryKey: ["inmates", "list", areaId ?? "", cellId ?? "", keyword],
    queryFn: ({ signal }) => fetchInmates({ q: keyword, area_id: areaId, cell_id: cellId }, signal),
  });

  const removeMutation = useMutation({
    mutationFn: (inmate: InmateRecord) => deleteInmate(inmate.inmate_id),
    onSuccess: (_result, inmate) => {
      message.success("已删除罪犯「" + inmate.name + "」");
      void queryClient.invalidateQueries({ queryKey: ["inmates"] });
      void queryClient.invalidateQueries({ queryKey: ["inmate"] });
      void queryClient.invalidateQueries({ queryKey: ["areas"] });
      void queryClient.invalidateQueries({ queryKey: ["cells"] });
    },
    onError: (error) => {
      if (error instanceof ApiError && (error.code === "E_INMATE_HAS_DEVICE" || error.status === 409)) {
        message.error("该罪犯仍绑定设备，请先在设备管理解绑");
        return;
      }
      message.error(
        isForbidden(error)
          ? "当前账号为只读权限（officer 仅可查看），无法删除罪犯"
          : errorMessage(error),
      );
    },
  });

  const items = inmatesQuery.data?.items ?? [];
  const total = inmatesQuery.data?.total ?? items.length;
  const unreadTotal = items.reduce((sum, inmate) => sum + inmate.unread_count, 0);
  const highRiskCount = items.filter((inmate) => inmate.risk_level === "high").length;

  const areaOptions = (areasQuery.data?.items ?? []).map((area) => ({ value: area.area_id, label: area.name }));
  const cellOptions = (cellsQuery.data?.items ?? []).map((cell) => ({
    value: cell.cell_id,
    label: cell.area_name ? cell.name + " · " + cell.area_name : cell.name,
  }));

  const syncSearchParams = (
    nextAreaId: string | undefined,
    nextCellId: string | undefined,
    nextKeyword: string,
  ) => {
    const params = new URLSearchParams();
    if (nextAreaId) params.set("area_id", nextAreaId);
    if (nextCellId) params.set("cell_id", nextCellId);
    if (nextKeyword) params.set("q", nextKeyword);
    setSearchParams(params, { replace: true });
  };

  const handleAreaChange = (value?: string) => {
    setAreaId(value);
    // 换监区后原监室可能不属于新监区，清空监室过滤。
    setCellId(undefined);
    syncSearchParams(value, undefined, keyword);
  };

  const handleCellChange = (value?: string) => {
    setCellId(value);
    syncSearchParams(areaId, value, keyword);
  };

  const handleSearch = (value: string) => {
    const next = value.trim();
    setInputValue(next);
    setKeyword(next);
    syncSearchParams(areaId, cellId, next);
  };

  const handleReset = () => {
    setAreaId(undefined);
    setCellId(undefined);
    setInputValue("");
    setKeyword("");
    syncSearchParams(undefined, undefined, "");
  };

  const columns: TableColumnsType<InmateRecord> = [
    {
      title: "编号",
      dataIndex: "inmate_no",
      width: 110,
      render: (value: string) => <span className="mono">{value}</span>,
    },
    { title: "姓名", dataIndex: "name", width: 120, render: (value: string) => <PersonCell name={value} /> },
    {
      title: "监区",
      dataIndex: "area_name",
      width: 110,
      render: (value: string | null) => value || <span className="muted">-</span>,
    },
    {
      title: "监室",
      key: "cell",
      width: 140,
      render: (_, record) =>
        record.cell_name ? (
          <span className="cell-name">
            {record.cell_name}
            {record.bed ? <span className="muted"> · {record.bed}</span> : null}
          </span>
        ) : (
          joinRoom(record.room, record.bed)
        ),
    },
    {
      title: "罪名",
      dataIndex: "crime",
      ellipsis: true,
      render: (value: string | null) => value || <span className="muted">-</span>,
    },
    {
      title: "风险",
      dataIndex: "risk_level",
      width: 100,
      render: (value: string | null) => <RiskBadge level={value} />,
    },
    {
      title: "设备",
      dataIndex: "devices",
      width: 80,
      align: "right",
      render: (value: DeviceBrief[]) => value.length,
    },
    {
      title: "等级",
      dataIndex: "last_level",
      width: 90,
      render: (value: InmateRecord["last_level"]) => <LevelBadge level={value} compact />,
    },
    {
      title: "未读",
      dataIndex: "unread_count",
      width: 80,
      align: "right",
      render: (value: number) => <UnreadCount count={value} />,
    },
    {
      title: "操作",
      key: "action",
      width: canWrite ? 200 : 80,
      align: "right",
      render: (_, record) => (
        <span className="crud-actions" onClick={(event) => event.stopPropagation()}>
          {canWrite ? (
            <Button type="link" size="small" onClick={() => setEditor({ mode: "edit", inmate: record })}>
              编辑
            </Button>
          ) : null}
          <Button type="link" size="small" onClick={() => setActiveInmateId(record.inmate_id)}>
            详情
          </Button>
          {canWrite ? (
            <Popconfirm
              title={"删除罪犯「" + record.name + "」"}
              description="仍绑定设备的罪犯无法删除，确认继续？"
              okText="删除"
              cancelText="取消"
              okButtonProps={{ danger: true }}
              onConfirm={() => removeMutation.mutate(record)}
            >
              <Button
                type="link"
                size="small"
                danger
                loading={removeMutation.isPending && removeMutation.variables?.inmate_id === record.inmate_id}
              >
                删除
              </Button>
            </Popconfirm>
          ) : null}
        </span>
      ),
    },
  ];

  const filtering = Boolean(areaId || cellId || keyword);

  return (
    <div className="page-stack">
      <PageHeader
        title="罪犯管理"
        subtitle={
          <>
            <span>共 {total} 名罪犯</span>
            <span className={highRiskCount > 0 ? "danger" : ""}>高风险 {highRiskCount} 人</span>
            <span className={unreadTotal > 0 ? "warn-text" : ""}>未读消息 {unreadTotal} 条</span>
            <span>支持按监区 / 监室过滤，与 8502 大屏同源数据</span>
            <span className={canWrite ? "muted" : "crud-readonly"}>
              {canWrite ? "演示环境 · 预置演示数据，可读可写" : "当前账号为只读权限，仅可查看"}
            </span>
          </>
        }
        extra={
          canWrite ? (
            <Button type="primary" icon={<PlusOutlined />} onClick={() => setEditor({ mode: "create", inmate: null })}>
              新增罪犯
            </Button>
          ) : (
            <Tag>只读账号</Tag>
          )
        }
      />
      <div className="panel">
        <div className="panel-head">
          <span className="panel-title">
            <UserOutlined /> 罪犯列表
            <span className="count">共 {total} 人</span>
          </span>
        </div>
        <div className="filter-bar">
          <Select
            className="filter-select"
            allowClear
            showSearch
            optionFilterProp="label"
            placeholder="全部监区"
            value={areaId}
            options={areaOptions}
            loading={areasQuery.isLoading}
            onChange={handleAreaChange}
          />
          <Select
            className="filter-select"
            allowClear
            showSearch
            optionFilterProp="label"
            placeholder={areaId ? "全部监室" : "全部监室（跨监区）"}
            value={cellId}
            options={cellOptions}
            loading={cellsQuery.isLoading}
            onChange={handleCellChange}
          />
          <Input
            className="filter-search"
            allowClear
            value={inputValue}
            prefix={<SearchOutlined className="muted" />}
            placeholder="搜索编号 / 姓名 / 罪名"
            onChange={(event) => setInputValue(event.target.value)}
            onPressEnter={() => handleSearch(inputValue)}
            onClear={() => handleSearch("")}
          />
          <Button type="primary" onClick={() => handleSearch(inputValue)}>
            查询
          </Button>
          {filtering ? (
            <Button type="link" onClick={handleReset}>
              清除筛选
            </Button>
          ) : null}
        </div>
        {cellsQuery.isError ? (
          <div className="filter-hint">
            监室列表加载失败（GET /api/cells）：监室过滤暂不可用，监区过滤与 CRUD 不受影响。
          </div>
        ) : null}
        {inmatesQuery.isError ? (
          <ErrorAlert error={inmatesQuery.error} onRetry={() => inmatesQuery.refetch()} title="罪犯列表加载失败" />
        ) : null}
        <Table<InmateRecord>
          rowKey="inmate_id"
          columns={columns}
          dataSource={items}
          loading={inmatesQuery.isLoading}
          pagination={false}
          locale={emptyLocale(filtering ? "没有匹配的罪犯" : "暂无罪犯数据")}
          scroll={{ x: canWrite ? 1160 : 1040 }}
          rowClassName="clickable-row"
          onRow={(record) => ({ onClick: () => setActiveInmateId(record.inmate_id) })}
        />
      </div>

      <InmateDrawer inmateId={activeInmateId} open={Boolean(activeInmateId)} onClose={() => setActiveInmateId(null)} />

      <InmateFormModal
        open={Boolean(editor)}
        mode={editor?.mode ?? "create"}
        inmate={editor?.inmate ?? null}
        areaOptions={areaOptions}
        areaLoading={areasQuery.isLoading}
        onClose={() => setEditor(null)}
        onSaved={() => {
          setEditor(null);
          void queryClient.invalidateQueries({ queryKey: ["inmates"] });
          void queryClient.invalidateQueries({ queryKey: ["inmate"] });
          void queryClient.invalidateQueries({ queryKey: ["areas"] });
          void queryClient.invalidateQueries({ queryKey: ["cells"] });
        }}
      />
    </div>
  );
}
