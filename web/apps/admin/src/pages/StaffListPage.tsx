import { useState } from "react";
import { App as AntdApp, Button, Input, Popconfirm, Table, Tag, Tooltip } from "antd";
import type { TableColumnsType } from "antd";
import { PlusOutlined, SearchOutlined, TeamOutlined } from "@ant-design/icons";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "react-router-dom";
import { PageHeader } from "../components/PageHeader";
import { ErrorAlert } from "../components/ErrorAlert";
import { emptyLocale } from "../components/EmptyState";
import { AreaChips, PersonCell } from "../components/badges";
import { StaffFormModal } from "../components/StaffFormModal";
import { useAreas } from "../hooks/useAreas";
import { getUser } from "../lib/auth";
import { genderLabel, maskPhone, staffRoleLabel } from "../lib/labels";
import {
  fetchStaffList,
  resolveStaffMasked,
} from "../lib/manageApi";
import type { StaffRecord } from "../lib/manageApi";
import { deleteStaff, errorMessage, isForbidden } from "../lib/portal";
import "../styles/crud.css";
import "../styles/manage.css";

interface EditorState {
  mode: "create" | "edit";
  staff: StaffRecord | null;
}

const MASKED_EDIT_HINT = "脱敏视图下不能编辑狱警身份信息，需 root 账号操作";

export function StaffListPage() {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const { message } = AntdApp.useApp();

  const [inputValue, setInputValue] = useState("");
  const [keyword, setKeyword] = useState("");
  const [editor, setEditor] = useState<EditorState | null>(null);

  const role = getUser()?.role;
  const canWrite = role === "root" || role === "leader";

  const areasQuery = useAreas();
  const areaOptions = (areasQuery.data?.items ?? []).map((area) => ({ value: area.area_id, label: area.name }));

  const staffQuery = useQuery({
    queryKey: ["staff", "list", keyword],
    queryFn: ({ signal }) => fetchStaffList(keyword, signal),
  });

  const removeMutation = useMutation({
    mutationFn: (staff: StaffRecord) => deleteStaff(staff.staff_id),
    onSuccess: (_result, staff) => {
      message.success("已删除狱警「" + staff.name + "」");
      void queryClient.invalidateQueries({ queryKey: ["staff"] });
      void queryClient.invalidateQueries({ queryKey: ["areas"] });
    },
    onError: (error) => {
      message.error(
        isForbidden(error)
          ? "当前账号为只读权限（officer 仅可查看），无法删除狱警"
          : errorMessage(error),
      );
    },
  });

  const items = staffQuery.data?.items ?? [];
  const total = staffQuery.data?.total ?? items.length;
  const areaCount = new Set(items.flatMap((staff) => staff.areas.map((area) => area.area_id))).size;
  /** 非 root 返回脱敏字段（item 级或顶层 masked 均兼容）。 */
  const masked = resolveStaffMasked(staffQuery.data, items);
  const canEdit = canWrite && !masked;

  const handleSearch = (value: string) => {
    const next = value.trim();
    setInputValue(next);
    setKeyword(next);
  };

  const handleReset = () => {
    setInputValue("");
    setKeyword("");
  };

  const columns: TableColumnsType<StaffRecord> = [
    {
      title: "警号",
      dataIndex: "police_no",
      width: 120,
      render: (value: string, record) => (
        <span className="mono">
          {value}
          {record.masked ? <Tag className="manage-mask-tag">脱敏</Tag> : null}
        </span>
      ),
    },
    {
      title: "姓名",
      dataIndex: "name",
      width: 150,
      render: (value: string, record) => (
        <PersonCell
          name={value}
          sub={record.gender ? genderLabel(record.gender) : undefined}
        />
      ),
    },
    { title: "警衔", dataIndex: "rank", width: 100, render: (value: string | null) => value || "-" },
    { title: "职务", dataIndex: "role", width: 130, render: (value: string | null) => staffRoleLabel(value) },
    {
      title: "手机",
      dataIndex: "phone",
      width: 140,
      render: (value: string | null) => (value ? <span className="mono">{maskPhone(value)}</span> : <span className="muted">-</span>),
    },
    {
      title: "管理监区",
      dataIndex: "areas",
      render: (value: StaffRecord["areas"]) => <AreaChips areas={value} />,
    },
    { title: "罪犯", dataIndex: "inmate_count", width: 80, align: "right" },
    {
      title: "设备",
      dataIndex: "device_count",
      width: 110,
      align: "right",
      render: (value: number, record) => (
        <span>
          {value}
          <span className="muted"> / 在线 {record.online_device_count}</span>
        </span>
      ),
    },
    {
      title: "操作",
      key: "action",
      width: canWrite ? 200 : 80,
      align: "right",
      render: (_, record) => (
        <span className="crud-actions" onClick={(event) => event.stopPropagation()}>
          {canWrite ? (
            canEdit ? (
              <Button type="link" size="small" onClick={() => setEditor({ mode: "edit", staff: record })}>
                编辑
              </Button>
            ) : (
              <Tooltip title={MASKED_EDIT_HINT}>
                <Button type="link" size="small" disabled>
                  编辑
                </Button>
              </Tooltip>
            )
          ) : null}
          <Button
            type="link"
            size="small"
            onClick={() => navigate("/manage/staff/" + encodeURIComponent(record.staff_id))}
          >
            详情
          </Button>
          {canWrite ? (
            <Popconfirm
              title={"删除狱警「" + record.name + "」"}
              description="删除后列表不再显示该狱警，确认继续？"
              okText="删除"
              cancelText="取消"
              okButtonProps={{ danger: true }}
              onConfirm={() => removeMutation.mutate(record)}
            >
              <Button
                type="link"
                size="small"
                danger
                loading={removeMutation.isPending && removeMutation.variables?.staff_id === record.staff_id}
              >
                删除
              </Button>
            </Popconfirm>
          ) : null}
        </span>
      ),
    },
  ];

  return (
    <div className="page-stack">
      <PageHeader
        title="狱警管理"
        subtitle={
          <>
            <span>共 {total} 名狱警</span>
            <span>覆盖 {areaCount} 个监区</span>
            <span>点击行进入「狱警 → 监区 → 罪犯 → 设备」逐级下钻</span>
            <span className={masked ? "warn-text" : canWrite ? "muted" : "crud-readonly"}>
              {masked
                ? "当前为脱敏视图：姓名 / 警号 / 手机已脱敏，编辑需 root"
                : canWrite
                  ? "演示环境 · 预置演示数据，可读可写"
                  : "当前账号为只读权限，仅可查看"}
            </span>
          </>
        }
        extra={
          canWrite ? (
            <Button type="primary" icon={<PlusOutlined />} onClick={() => setEditor({ mode: "create", staff: null })}>
              新增狱警
            </Button>
          ) : (
            <Tag>只读账号</Tag>
          )
        }
      />
      <div className="panel">
        <div className="panel-head">
          <span className="panel-title">
            <TeamOutlined /> 狱警列表
            <span className="count">共 {total} 人</span>
          </span>
          {masked ? (
            <Tag className="manage-mask-tag" color="blue">
              脱敏展示 · masked
            </Tag>
          ) : null}
        </div>
        <div className="filter-bar">
          <Input
            className="filter-search"
            size="middle"
            allowClear
            value={inputValue}
            prefix={<SearchOutlined className="muted" />}
            placeholder="搜索警号 / 姓名"
            onChange={(event) => setInputValue(event.target.value)}
            onPressEnter={() => handleSearch(inputValue)}
            onClear={() => handleSearch("")}
          />
          <Button type="primary" onClick={() => handleSearch(inputValue)}>
            查询
          </Button>
          {keyword ? (
            <Button type="link" onClick={handleReset}>
              清除筛选
            </Button>
          ) : null}
          {keyword ? <span className="filter-hint">关键词「{keyword}」</span> : null}
        </div>
        {staffQuery.isError ? (
          <ErrorAlert error={staffQuery.error} onRetry={() => staffQuery.refetch()} title="狱警列表加载失败" />
        ) : null}
        <Table<StaffRecord>
          rowKey="staff_id"
          columns={columns}
          dataSource={items}
          loading={staffQuery.isLoading}
          pagination={false}
          locale={emptyLocale(keyword ? "没有匹配的狱警" : "暂无狱警数据")}
          scroll={{ x: canWrite ? 1210 : 1090 }}
          rowClassName="clickable-row"
          onRow={(record) => ({ onClick: () => navigate("/manage/staff/" + encodeURIComponent(record.staff_id)) })}
        />
      </div>

      <StaffFormModal
        open={Boolean(editor)}
        mode={editor?.mode ?? "create"}
        staff={editor?.staff ?? null}
        areaOptions={areaOptions}
        areaLoading={areasQuery.isLoading}
        onClose={() => setEditor(null)}
        onSaved={() => {
          setEditor(null);
          void queryClient.invalidateQueries({ queryKey: ["staff"] });
          void queryClient.invalidateQueries({ queryKey: ["areas"] });
        }}
      />
    </div>
  );
}
