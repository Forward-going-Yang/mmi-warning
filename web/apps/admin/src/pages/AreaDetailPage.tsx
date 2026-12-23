import { useEffect, useState } from "react";
import {
  App as AntdApp,
  Breadcrumb,
  Button,
  Descriptions,
  Form,
  Input,
  InputNumber,
  Modal,
  Popconfirm,
  Select,
  Skeleton,
  Table,
  Tabs,
  Tag,
} from "antd";
import type { DescriptionsProps, TableColumnsType, TabsProps } from "antd";
import {
  ApartmentOutlined,
  AppstoreOutlined,
  ArrowLeftOutlined,
  HddOutlined,
  PlusOutlined,
  TeamOutlined,
  UserOutlined,
} from "@ant-design/icons";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useNavigate, useParams } from "react-router-dom";
import { ApiError } from "@wscf/shared";
import { PageHeader } from "../components/PageHeader";
import { ErrorAlert } from "../components/ErrorAlert";
import { EmptyState } from "../components/EmptyState";
import { InmateTable } from "../components/InmateTable";
import { DeviceTable } from "../components/DeviceTable";
import { StaffTable } from "../components/StaffTable";
import { getUser } from "../lib/auth";
import { fetchAreaDetail, errorMessage, isForbidden } from "../lib/portal";
import {
  CELL_STATUS_OPTIONS,
  cellStatusLabel,
  createCell,
  deleteCell,
  fetchCells,
  updateCell,
} from "../lib/manageApi";
import type { CellItem } from "../lib/manageApi";
import "../styles/manage.css";

/* ---------------- 监室新增 / 编辑弹窗（监区详情内联，避免额外组件文件） ---------------- */

interface CellEditorState {
  mode: "create" | "edit";
  cell: CellItem | null;
}

interface CellFormValues {
  name: string;
  capacity?: number | null;
  status: string;
}

interface CellFormModalProps {
  open: boolean;
  mode: "create" | "edit";
  cell: CellItem | null;
  areaId: string;
  onClose: () => void;
  onSaved: () => void;
}

function CellFormModal({ open, mode, cell, areaId, onClose, onSaved }: CellFormModalProps) {
  const { message } = AntdApp.useApp();
  const [form] = Form.useForm<CellFormValues>();
  const [submitError, setSubmitError] = useState<string | null>(null);

  const mutation = useMutation({
    mutationFn: (values: CellFormValues) => {
      const name = values.name.trim();
      const capacity = values.capacity ?? null;
      const status = values.status || "normal";
      if (mode === "edit" && cell) {
        return updateCell(cell.cell_id, { name, capacity, status });
      }
      return createCell({ area_id: areaId, name, capacity, status });
    },
    onSuccess: () => {
      message.success(mode === "edit" ? "监室已保存" : "监室已新增");
      onSaved();
    },
    onError: (error) => {
      setSubmitError(
        isForbidden(error)
          ? "当前账号为只读权限（officer 仅可查看），无法维护监室。"
          : errorMessage(error),
      );
    },
  });

  useEffect(() => {
    if (!open) return;
    setSubmitError(null);
    form.resetFields();
    if (mode === "edit" && cell) {
      form.setFieldsValue({
        name: cell.name,
        capacity: cell.capacity ?? undefined,
        status: cell.status || "normal",
      });
    }
  }, [open, mode, cell, form]);

  const handleFinish = (values: CellFormValues) => {
    setSubmitError(null);
    mutation.mutate(values);
  };

  const handleClose = () => {
    if (mutation.isPending) return;
    setSubmitError(null);
    onClose();
  };

  return (
    <Modal
      className="crud-modal"
      title={mode === "edit" ? "编辑监室" : "新增监室"}
      open={open}
      onOk={() => form.submit()}
      onCancel={handleClose}
      okText="保存"
      cancelText="取消"
      confirmLoading={mutation.isPending}
      maskClosable={!mutation.isPending}
      width={520}
    >
      <Form
        form={form}
        layout="vertical"
        initialValues={{ status: "normal" }}
        onFinish={handleFinish}
        disabled={mutation.isPending}
      >
        {submitError ? (
          <div className="crud-alert">
            <ErrorAlert error={submitError} title="保存失败" />
          </div>
        ) : null}
        <Form.Item
          name="name"
          label="监室名称"
          rules={[
            { required: true, whitespace: true, message: "请输入监室名称" },
            { max: 30, message: "名称最长 30 个字符" },
          ]}
        >
          <Input placeholder="如 07监室" allowClear maxLength={30} />
        </Form.Item>
        <Form.Item
          name="capacity"
          label="容量（人）"
          rules={[{ type: "number", min: 0, message: "容量不能为负数" }]}
        >
          <InputNumber min={0} max={1000} precision={0} placeholder="如 12" style={{ width: "100%" }} />
        </Form.Item>
        <Form.Item name="status" label="状态">
          <Select options={CELL_STATUS_OPTIONS} />
        </Form.Item>
        <div className="crud-form-hint">监室仍有关联犯人时不能删除（后端返回 409 E_CELL_NOT_EMPTY）。</div>
      </Form>
    </Modal>
  );
}

/* ---------------- 监区详情 ---------------- */

export function AreaDetailPage() {
  const { id = "" } = useParams<{ id: string }>();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const { message } = AntdApp.useApp();
  const [cellEditor, setCellEditor] = useState<CellEditorState | null>(null);

  const role = getUser()?.role;
  const canWrite = role === "root" || role === "leader";

  const areaQuery = useQuery({
    queryKey: ["areas", "detail", id],
    queryFn: ({ signal }) => fetchAreaDetail(id, signal),
    enabled: Boolean(id),
  });

  const cellsQuery = useQuery({
    queryKey: ["areas", "cells", id],
    queryFn: ({ signal }) => fetchCells({ area_id: id }, signal),
    enabled: Boolean(id),
  });

  const removeCellMutation = useMutation({
    mutationFn: (cell: CellItem) => deleteCell(cell.cell_id),
    onSuccess: (_result, cell) => {
      message.success("已删除监室「" + cell.name + "」");
      void queryClient.invalidateQueries({ queryKey: ["areas", "cells", id] });
      void queryClient.invalidateQueries({ queryKey: ["areas"] });
      void queryClient.invalidateQueries({ queryKey: ["inmates"] });
    },
    onError: (error) => {
      if (error instanceof ApiError && (error.code === "E_CELL_NOT_EMPTY" || error.status === 409)) {
        message.error("该监室仍有犯人，不能删除");
        return;
      }
      message.error(
        isForbidden(error)
          ? "当前账号为只读权限（officer 仅可查看），无法删除监室"
          : errorMessage(error),
      );
    },
  });

  const detail = areaQuery.data;
  const cells = cellsQuery.data?.items ?? [];

  const refreshAfterCellChange = () => {
    setCellEditor(null);
    void queryClient.invalidateQueries({ queryKey: ["areas", "cells", id] });
    void queryClient.invalidateQueries({ queryKey: ["areas"] });
    void queryClient.invalidateQueries({ queryKey: ["inmates"] });
  };

  const breadcrumb = (
    <Breadcrumb
      className="page-breadcrumb"
      items={[
        { title: <Link to="/manage/areas">监区管理</Link> },
        { title: detail ? detail.area.name : id || "详情" },
      ]}
    />
  );

  if (areaQuery.isError) {
    return (
      <div className="page-stack">
        {breadcrumb}
        <ErrorAlert error={areaQuery.error} onRetry={() => areaQuery.refetch()} title="监区详情加载失败" />
      </div>
    );
  }

  if (areaQuery.isLoading || !detail) {
    return (
      <div className="page-stack">
        {breadcrumb}
        <div className="panel">
          <Skeleton active paragraph={{ rows: 6 }} />
        </div>
      </div>
    );
  }

  const area = detail.area;
  const items: DescriptionsProps["items"] = [
    { key: "code", label: "监区编号", children: <span className="mono">{area.code}</span> },
    { key: "name", label: "监区名称", children: area.name },
    { key: "building", label: "楼栋", children: area.building || "-" },
    { key: "floor", label: "楼层", children: area.floor || "-" },
    { key: "capacity", label: "容量", children: area.capacity === null ? "-" : area.capacity + " 人" },
    { key: "inmates", label: "在押人员", children: area.inmate_count + " 人" },
    {
      key: "cells",
      label: "监室",
      children: cellsQuery.isError ? "-" : cells.length + " 间",
    },
    {
      key: "devices",
      label: "设备",
      children: area.device_count + " 台 · 在线 " + area.online_device_count + " 台",
    },
    { key: "staff", label: "狱警", children: area.staff_count + " 人" },
    {
      key: "unread",
      label: "未读消息",
      children: area.unread_count > 0 ? <span className="unread-count">{area.unread_count}</span> : <span className="muted">0</span>,
    },
    {
      key: "l1",
      label: "L1 线索",
      children: area.l1_count > 0 ? <Tag color="red">L1 · {area.l1_count}</Tag> : <span className="muted">0</span>,
    },
    { key: "description", label: "描述", children: area.description || "-" },
  ];

  const cellColumns: TableColumnsType<CellItem> = [
    {
      title: "监室",
      dataIndex: "name",
      width: 180,
      render: (value: string, record) => (
        <span className="cell-name">
          {value}
          <span className="muted mono cell-id"> {record.cell_id}</span>
        </span>
      ),
    },
    {
      title: "容量",
      dataIndex: "capacity",
      width: 100,
      align: "right",
      render: (value: number | null) => (value === null ? <span className="muted">-</span> : value + " 人"),
    },
    {
      title: "在押人数",
      dataIndex: "inmate_count",
      width: 110,
      align: "right",
      render: (value: number) => <span className="cell-inmate-count">{value} 人</span>,
    },
    {
      title: "状态",
      dataIndex: "status",
      width: 110,
      render: (value: string) => (
        <Tag color={value === "normal" || !value ? "green" : value === "maintenance" ? "orange" : undefined}>
          {cellStatusLabel(value)}
        </Tag>
      ),
    },
    {
      title: "操作",
      key: "action",
      width: canWrite ? 160 : 80,
      align: "right",
      render: (_, record) => (
        <span className="crud-actions">
          {canWrite ? (
            <Button type="link" size="small" onClick={() => setCellEditor({ mode: "edit", cell: record })}>
              编辑
            </Button>
          ) : null}
          {canWrite ? (
            <Popconfirm
              title={"删除监室「" + record.name + "」"}
              description="仍有关联犯人的监室不能删除，确认继续？"
              okText="删除"
              cancelText="取消"
              okButtonProps={{ danger: true }}
              onConfirm={() => removeCellMutation.mutate(record)}
            >
              <Button
                type="link"
                size="small"
                danger
                loading={removeCellMutation.isPending && removeCellMutation.variables?.cell_id === record.cell_id}
              >
                删除
              </Button>
            </Popconfirm>
          ) : null}
        </span>
      ),
    },
  ];

  const cellsPanel = (
    <div className="cells-tab">
      <div className="cells-toolbar">
        <span className="muted">
          共 {cells.length} 间监室 · 在押合计 {cells.reduce((sum, cell) => sum + cell.inmate_count, 0)} 人
        </span>
        {canWrite ? (
          <Button type="primary" size="small" icon={<PlusOutlined />} onClick={() => setCellEditor({ mode: "create", cell: null })}>
            新增监室
          </Button>
        ) : (
          <Tag>只读账号</Tag>
        )}
      </div>
      {cellsQuery.isError ? (
        <ErrorAlert error={cellsQuery.error} onRetry={() => cellsQuery.refetch()} title="监室列表加载失败（GET /api/cells）" />
      ) : null}
      <Table<CellItem>
        rowKey="cell_id"
        size="small"
        columns={cellColumns}
        dataSource={cells}
        loading={cellsQuery.isLoading}
        pagination={false}
        locale={{ emptyText: "该监区暂无监室，可点击「新增监室」创建" }}
        scroll={{ x: 660 }}
      />
    </div>
  );

  const tabItems: TabsProps["items"] = [
    {
      key: "cells",
      label: (
        <span>
          <AppstoreOutlined /> 监室 <span className="muted">({cellsQuery.isError ? "-" : cells.length})</span>
        </span>
      ),
      children: cellsPanel,
    },
    {
      key: "inmates",
      label: (
        <span>
          <UserOutlined /> 罪犯 <span className="muted">({detail.inmates.length})</span>
        </span>
      ),
      children: (
        <InmateTable
          inmates={detail.inmates}
          size="small"
          showSentence
          expandDevices
          emptyText="该监区暂无在押人员"
        />
      ),
    },
    {
      key: "devices",
      label: (
        <span>
          <HddOutlined /> 设备 <span className="muted">({detail.devices.length})</span>
        </span>
      ),
      children: (
        <DeviceTable
          devices={detail.devices}
          size="small"
          showInmate
          emptyText="该监区暂无设备"
          onRowClick={(device) => navigate("/manage/devices?q=" + encodeURIComponent(device.device_sn))}
        />
      ),
    },
    {
      key: "staff",
      label: (
        <span>
          <TeamOutlined /> 狱警 <span className="muted">({detail.staff.length})</span>
        </span>
      ),
      children: (
        <StaffTable
          staff={detail.staff}
          size="small"
          showAction
          emptyText="该监区暂无狱警"
          onRowClick={(staff) => navigate("/manage/staff/" + encodeURIComponent(staff.staff_id))}
        />
      ),
    },
  ];

  const hasRelatedData =
    detail.inmates.length > 0 || detail.staff.length > 0 || detail.devices.length > 0 || cells.length > 0;

  return (
    <div className="page-stack">
      {breadcrumb}
      <PageHeader
        title={
          <span className="detail-title">
            <ApartmentOutlined className="detail-title-icon" />
            {area.name}
            <span className="muted mono detail-title-sub">{area.code}</span>
          </span>
        }
        subtitle={
          <>
            <span>{[area.building, area.floor].filter(Boolean).join(" · ") || "位置未录入"}</span>
            <span>在押 {area.inmate_count} / 容量 {area.capacity ?? "-"}</span>
            <span>监室 {cellsQuery.isError ? "-" : cells.length} 间</span>
            <span>设备 {area.device_count} 台（在线 {area.online_device_count}）</span>
            <span>狱警 {area.staff_count} 人</span>
          </>
        }
        extra={
          <Button icon={<ArrowLeftOutlined />} onClick={() => navigate("/manage/areas")}>
            返回列表
          </Button>
        }
      />

      <div className="panel">
        <div className="panel-head">
          <span className="panel-title">
            <ApartmentOutlined /> 监区概况
          </span>
          {detail.devices.length > 0 ? (
            <span className="panel-head-extra muted">设备在线率 {Math.round((area.online_device_count / Math.max(area.device_count, 1)) * 100)}%</span>
          ) : null}
        </div>
        <Descriptions bordered size="middle" column={{ xs: 1, sm: 2, lg: 3 }} items={items} />
      </div>

      <div className="panel tabs-panel">
        {hasRelatedData || canWrite ? (
          <Tabs items={tabItems} defaultActiveKey="cells" />
        ) : (
          <EmptyState text="该监区暂无关联数据" />
        )}
      </div>

      <CellFormModal
        open={Boolean(cellEditor)}
        mode={cellEditor?.mode ?? "create"}
        cell={cellEditor?.cell ?? null}
        areaId={id}
        onClose={() => setCellEditor(null)}
        onSaved={refreshAfterCellChange}
      />
    </div>
  );
}
