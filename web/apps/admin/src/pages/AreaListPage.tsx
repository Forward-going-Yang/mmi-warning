import { useState } from "react";
import { App as AntdApp, Button, Input, Popconfirm, Table, Tag } from "antd";
import type { TableColumnsType } from "antd";
import { ApartmentOutlined, PlusOutlined, SearchOutlined } from "@ant-design/icons";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "react-router-dom";
import { ApiError } from "@wscf/shared";
import type { AreaBrief } from "@wscf/shared";
import { PageHeader } from "../components/PageHeader";
import { ErrorAlert } from "../components/ErrorAlert";
import { emptyLocale } from "../components/EmptyState";
import { AreaFormModal } from "../components/AreaFormModal";
import { useAreas } from "../hooks/useAreas";
import { getUser } from "../lib/auth";
import { deleteArea, errorMessage, isForbidden } from "../lib/portal";
import "../styles/crud.css";

interface EditorState {
  mode: "create" | "edit";
  area: AreaBrief | null;
}

export function AreaListPage() {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const { message } = AntdApp.useApp();

  const areasQuery = useAreas();
  const [keyword, setKeyword] = useState("");
  const [inputValue, setInputValue] = useState("");
  const [editor, setEditor] = useState<EditorState | null>(null);

  const role = getUser()?.role;
  const canWrite = role === "root" || role === "leader";

  const removeMutation = useMutation({
    mutationFn: (area: AreaBrief) => deleteArea(area.area_id),
    onSuccess: (_result, area) => {
      message.success("已删除监区「" + area.name + "」");
      void queryClient.invalidateQueries({ queryKey: ["areas"] });
      void queryClient.invalidateQueries({ queryKey: ["staff"] });
      void queryClient.invalidateQueries({ queryKey: ["inmates"] });
      void queryClient.invalidateQueries({ queryKey: ["devices"] });
    },
    onError: (error) => {
      if (error instanceof ApiError && (error.code === "E_AREA_IN_USE" || error.status === 409)) {
        message.error("该监区仍有罪犯 / 设备 / 民警，不能删除");
        return;
      }
      message.error(
        isForbidden(error)
          ? "当前账号为只读权限（officer 仅可查看），无法删除监区"
          : errorMessage(error),
      );
    },
  });

  const allAreas = areasQuery.data?.items ?? [];
  const items = keyword
    ? allAreas.filter((area) => {
        const text = area.name + " " + area.code + " " + (area.building ?? "") + " " + (area.floor ?? "");
        return text.includes(keyword);
      })
    : allAreas;

  const totalInmates = allAreas.reduce((sum, area) => sum + area.inmate_count, 0);
  const totalDevices = allAreas.reduce((sum, area) => sum + area.device_count, 0);
  const onlineDevices = allAreas.reduce((sum, area) => sum + area.online_device_count, 0);
  const unreadCount = allAreas.reduce((sum, area) => sum + area.unread_count, 0);

  const columns: TableColumnsType<AreaBrief> = [
    {
      title: "监区",
      dataIndex: "name",
      width: 170,
      render: (value: string, record) => (
        <span className="person">
          <span className="person-avatar area-avatar">{value.slice(0, 1)}</span>
          <span className="person-name">
            <span>{value}</span>
            <span className="person-sub mono">{record.code}</span>
          </span>
        </span>
      ),
    },
    {
      title: "楼栋 / 楼层",
      key: "building",
      width: 140,
      render: (_, record) => [record.building, record.floor].filter(Boolean).join(" · ") || <span className="muted">-</span>,
    },
    {
      title: "容量",
      dataIndex: "capacity",
      width: 90,
      align: "right",
      render: (value: number | null) => (value === null ? <span className="muted">-</span> : value),
    },
    { title: "罪犯", dataIndex: "inmate_count", width: 90, align: "right" },
    {
      title: "设备",
      dataIndex: "device_count",
      width: 120,
      align: "right",
      render: (value: number, record) => (
        <span>
          {value}
          <span className="muted"> / 在线 {record.online_device_count}</span>
        </span>
      ),
    },
    { title: "民警", dataIndex: "staff_count", width: 80, align: "right" },
    {
      title: "未读",
      dataIndex: "unread_count",
      width: 90,
      align: "right",
      render: (value: number) => (value > 0 ? <span className="unread-count">{value}</span> : <span className="muted">0</span>),
    },
    {
      title: "L1 线索",
      dataIndex: "l1_count",
      width: 100,
      align: "center",
      render: (value: number) =>
        value > 0 ? (
          <span className="l1-count">
            <span className="dot" />
            {value}
          </span>
        ) : (
          <span className="muted">0</span>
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
            <Button type="link" size="small" onClick={() => setEditor({ mode: "edit", area: record })}>
              编辑
            </Button>
          ) : null}
          <Button
            type="link"
            size="small"
            onClick={() => navigate("/manage/areas/" + encodeURIComponent(record.area_id))}
          >
            详情
          </Button>
          {canWrite ? (
            <Popconfirm
              title={"删除监区「" + record.name + "」"}
              description="仍有罪犯 / 设备 / 民警的监区无法删除，确认继续？"
              okText="删除"
              cancelText="取消"
              okButtonProps={{ danger: true }}
              onConfirm={() => removeMutation.mutate(record)}
            >
              <Button
                type="link"
                size="small"
                danger
                loading={removeMutation.isPending && removeMutation.variables?.area_id === record.area_id}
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
        title="监区管理"
        subtitle={
          <>
            <span>共 {allAreas.length} 个监区</span>
            <span>在押 {totalInmates} 人</span>
            <span>设备在线 {onlineDevices} / {totalDevices}</span>
            <span className={unreadCount > 0 ? "warn-text" : ""}>未读消息 {unreadCount}</span>
            <span className={canWrite ? "muted" : "crud-readonly"}>
              {canWrite ? "演示环境 · 预置演示数据，可读可写" : "当前账号为只读权限，仅可查看"}
            </span>
          </>
        }
        extra={
          canWrite ? (
            <Button type="primary" icon={<PlusOutlined />} onClick={() => setEditor({ mode: "create", area: null })}>
              新增监区
            </Button>
          ) : (
            <Tag>只读账号</Tag>
          )
        }
      />
      <div className="panel">
        <div className="panel-head">
          <span className="panel-title">
            <ApartmentOutlined /> 监区列表
            <span className="count">共 {allAreas.length} 个</span>
          </span>
          <div className="filter-bar filter-bar-inline">
            <Input
              className="filter-search"
              allowClear
              value={inputValue}
              prefix={<SearchOutlined className="muted" />}
              placeholder="搜索监区名称 / 编号 / 楼栋"
              onChange={(event) => setInputValue(event.target.value)}
              onPressEnter={() => setKeyword(inputValue.trim())}
              onClear={() => setKeyword("")}
            />
            <Button type="primary" onClick={() => setKeyword(inputValue.trim())}>
              查询
            </Button>
          </div>
        </div>
        {areasQuery.isError ? (
          <ErrorAlert error={areasQuery.error} onRetry={() => areasQuery.refetch()} title="监区列表加载失败" />
        ) : null}
        <Table<AreaBrief>
          rowKey="area_id"
          columns={columns}
          dataSource={items}
          loading={areasQuery.isLoading}
          pagination={false}
          locale={emptyLocale(keyword ? "没有匹配的监区" : "暂无监区数据")}
          scroll={{ x: canWrite ? 1170 : 1050 }}
          rowClassName="clickable-row"
          onRow={(record) => ({ onClick: () => navigate("/manage/areas/" + encodeURIComponent(record.area_id)) })}
        />
      </div>

      <AreaFormModal
        open={Boolean(editor)}
        mode={editor?.mode ?? "create"}
        area={editor?.area ?? null}
        onClose={() => setEditor(null)}
        onSaved={() => {
          setEditor(null);
          void queryClient.invalidateQueries({ queryKey: ["areas"] });
          void queryClient.invalidateQueries({ queryKey: ["staff"] });
          void queryClient.invalidateQueries({ queryKey: ["inmates"] });
          void queryClient.invalidateQueries({ queryKey: ["devices"] });
        }}
      />
    </div>
  );
}
