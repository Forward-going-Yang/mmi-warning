import { useState } from "react";
import { App as AntdApp, Button, Input, Popconfirm, Select, Table, Tooltip } from "antd";
import type { TableColumnsType } from "antd";
import {
  ApiOutlined,
  DeleteOutlined,
  EditOutlined,
  HddOutlined,
  LinkOutlined,
  PlusOutlined,
  ReloadOutlined,
  SearchOutlined,
  WifiOutlined,
} from "@ant-design/icons";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useSearchParams } from "react-router-dom";
import { PageHeader } from "../components/PageHeader";
import { ErrorAlert } from "../components/ErrorAlert";
import { emptyLocale } from "../components/EmptyState";
import { DeviceStatusBadge } from "../components/badges";
import { DeviceFormModal } from "../components/DeviceFormModal";
import { useAreas } from "../hooks/useAreas";
import { getUser } from "../lib/auth";
import { deleteDevice, errorMessage, fetchDevices, probeDevices } from "../lib/portal";
import type { DeviceWithInmate } from "@wscf/shared";
import "../styles/devices.css";

/**
 * 设备管理（v2）。
 * - 设备类型统一「拾音终端」，展示固定 IP；类型列固定文案，不再提供类型筛选。
 * - 支持新增 / 编辑 / 删除 / 绑定犯人（设备 ↔ 犯人 1:1，见 DeviceFormModal）。
 * - 仅 root / leader 可写；officer 只读（按钮隐藏 / 禁用）。
 * - 列表、筛选、URL 查询参数沿用 v1 习惯。
 */

type BindFilter = "all" | "bound" | "unbound";

export function DeviceListPage() {
  const [searchParams, setSearchParams] = useSearchParams();
  const queryClient = useQueryClient();
  const { message } = AntdApp.useApp();
  const user = getUser();
  const canWrite = user?.role === "root" || user?.role === "leader";

  const initialAreaId = searchParams.get("area_id") ?? undefined;
  const initialKeyword = searchParams.get("q") ?? "";

  const [areaId, setAreaId] = useState<string | undefined>(initialAreaId);
  const [inputValue, setInputValue] = useState(initialKeyword);
  const [keyword, setKeyword] = useState(initialKeyword);
  const [bindFilter, setBindFilter] = useState<BindFilter>("all");
  const [formOpen, setFormOpen] = useState(false);
  const [editingDevice, setEditingDevice] = useState<DeviceWithInmate | null>(null);
  const [probing, setProbing] = useState(false);

  const areasQuery = useAreas();
  const devicesQuery = useQuery({
    queryKey: ["devices", "list", areaId ?? "", keyword],
    queryFn: ({ signal }) => fetchDevices({ q: keyword, area_id: areaId }, signal),
  });

  const allItems = devicesQuery.data?.items ?? [];
  const items = allItems.filter((device) => {
    if (bindFilter === "bound") return Boolean(device.inmate_id);
    if (bindFilter === "unbound") return !device.inmate_id;
    return true;
  });
  const total = devicesQuery.data?.total ?? allItems.length;
  const onlineCount = allItems.filter((device) => device.online).length;
  const boundCount = allItems.filter((device) => Boolean(device.inmate_id)).length;
  const unboundCount = Math.max(0, total - boundCount);

  const areaOptions = (areasQuery.data?.items ?? []).map((area) => ({ value: area.area_id, label: area.name }));

  const syncSearchParams = (nextAreaId: string | undefined, nextKeyword: string) => {
    const params = new URLSearchParams();
    if (nextAreaId) params.set("area_id", nextAreaId);
    if (nextKeyword) params.set("q", nextKeyword);
    setSearchParams(params, { replace: true });
  };

  const handleAreaChange = (value?: string) => {
    setAreaId(value);
    syncSearchParams(value, keyword);
  };

  const handleSearch = (value: string) => {
    const next = value.trim();
    setInputValue(next);
    setKeyword(next);
    syncSearchParams(areaId, next);
  };

  const handleReset = () => {
    setAreaId(undefined);
    setInputValue("");
    setKeyword("");
    setBindFilter("all");
    syncSearchParams(undefined, "");
  };

  const refreshRelated = () => {
    void queryClient.invalidateQueries({ queryKey: ["devices"] });
    void queryClient.invalidateQueries({ queryKey: ["inmates"] });
    void queryClient.invalidateQueries({ queryKey: ["inmate"] });
    void queryClient.invalidateQueries({ queryKey: ["areas"] });
    void queryClient.invalidateQueries({ queryKey: ["staff"] });
  };

  /** 主动 ping/TCP 探测设备真实在线状态；完成后刷新列表并用接口返回的在线数提示。 */
  const handleProbe = async () => {
    setProbing(true);
    try {
      const result = await probeDevices();
      refreshRelated();
      await devicesQuery.refetch();
      message.success("检测完成：在线 " + result.online_count + " / 共 " + result.total);
    } catch (error) {
      message.error(errorMessage(error));
    } finally {
      setProbing(false);
    }
  };

  const openCreate = () => {
    setEditingDevice(null);
    setFormOpen(true);
  };

  const openEdit = (device: DeviceWithInmate) => {
    setEditingDevice(device);
    setFormOpen(true);
  };

  const handleSaved = () => {
    setFormOpen(false);
    setEditingDevice(null);
    refreshRelated();
  };

  const handleDelete = async (device: DeviceWithInmate) => {
    try {
      await deleteDevice(device.device_id);
      message.success("设备「" + device.device_sn + "」已删除");
      refreshRelated();
    } catch (error) {
      message.error(errorMessage(error));
    }
  };

  const columns: TableColumnsType<DeviceWithInmate> = [
    {
      title: "设备号",
      dataIndex: "device_sn",
      width: 140,
      render: (value: string) => <span className="mono">{value}</span>,
    },
    {
      title: "名称",
      dataIndex: "name",
      width: 190,
      ellipsis: true,
      render: (value: string | null) => value || <span className="muted">-</span>,
    },
    {
      title: "类型",
      key: "type",
      width: 118,
      render: () => <span className="dev-type-tag">拾音终端</span>,
    },
    {
      title: "IP 地址",
      dataIndex: "ip_address",
      width: 158,
      render: (value: string | null) =>
        value ? (
          <Tooltip title="音频节点标识（node_id = IP）">
            <span className="mono dev-ip">{value}</span>
          </Tooltip>
        ) : (
          <span className="muted">-</span>
        ),
    },
    {
      title: "绑定犯人",
      key: "inmate",
      width: 168,
      render: (_, record) =>
        record.inmate_name ? (
          <span>
            {record.inmate_name}
            <span className="muted mono"> {record.inmate_no}</span>
          </span>
        ) : (
          <span className="muted">未绑定</span>
        ),
    },
    {
      title: "监区",
      dataIndex: "area_name",
      width: 112,
      render: (value: string | null | undefined) => value || <span className="muted">-</span>,
    },
    {
      title: "位置",
      dataIndex: "location",
      width: 158,
      ellipsis: true,
      render: (value: string | null) => value || <span className="muted">-</span>,
    },
    {
      title: "状态",
      key: "status",
      width: 100,
      render: (_, record) => <DeviceStatusBadge status={record.status} online={record.online} />,
    },
    {
      title: "操作",
      key: "action",
      width: 150,
      fixed: "right",
      render: (_, record) =>
        canWrite ? (
          <span className="dev-row-actions">
            <Button type="link" size="small" icon={<EditOutlined />} onClick={() => openEdit(record)}>
              编辑
            </Button>
            <Popconfirm
              title="删除设备"
              description={"确认删除「" + (record.name || record.device_sn) + "」？删除后列表不再展示。"}
              okText="删除"
              cancelText="取消"
              okButtonProps={{ danger: true }}
              onConfirm={() => handleDelete(record)}
            >
              <Button type="link" size="small" danger icon={<DeleteOutlined />}>
                删除
              </Button>
            </Popconfirm>
          </span>
        ) : (
          <span className="muted">仅查看</span>
        ),
    },
  ];

  const filterActive = Boolean(areaId || keyword || bindFilter !== "all");

  return (
    <div className="page-stack">
      <PageHeader
        title="设备管理"
        subtitle={
          <>
            <span>
              共 {total} 台 · 在线 {onlineCount} 台 · 已绑定 {boundCount} 台
            </span>
            <span>设备类型统一为拾音终端（固定 IP）</span>
            <span>设备 ↔ 犯人绑定关系 1:1</span>
            <span className={canWrite ? "muted" : "danger"}>
              {canWrite ? "当前角色可新增 / 编辑 / 删除 / 绑定" : "当前角色仅可查看（root / leader 可写）"}
            </span>
          </>
        }
        extra={
          <div className="dev-header-actions">
            <Button
              icon={<ReloadOutlined />}
              loading={devicesQuery.isFetching}
              onClick={() => {
                void devicesQuery.refetch();
              }}
            >
              刷新
            </Button>
            {canWrite ? (
              <Button type="primary" icon={<PlusOutlined />} onClick={openCreate}>
                新增设备
              </Button>
            ) : (
              <Tooltip title="仅系统管理员（root）或带班领导（leader）可新增设备">
                <Button type="primary" icon={<PlusOutlined />} disabled>
                  新增设备
                </Button>
              </Tooltip>
            )}
          </div>
        }
      />

      <div className="dev-stats">
        <div className="dev-stat">
          <span className="dev-stat-icon">
            <HddOutlined />
          </span>
          <span className="dev-stat-main">
            <span className="dev-stat-label">设备总数</span>
            <strong className="dev-stat-value">{total}</strong>
          </span>
          <span className="dev-stat-foot">全部为拾音终端</span>
        </div>
        <div className="dev-stat dev-stat-online">
          <span className="dev-stat-icon">
            <WifiOutlined />
          </span>
          <span className="dev-stat-main">
            <span className="dev-stat-label">在线</span>
            <strong className="dev-stat-value">{onlineCount}</strong>
          </span>
          <span className="dev-stat-foot">{total > 0 ? Math.round((onlineCount / total) * 100) : 0}% 在线（心跳/探测）</span>
        </div>
        <div className="dev-stat dev-stat-bound">
          <span className="dev-stat-icon">
            <LinkOutlined />
          </span>
          <span className="dev-stat-main">
            <span className="dev-stat-label">已绑定犯人</span>
            <strong className="dev-stat-value">{boundCount}</strong>
          </span>
          <span className="dev-stat-foot">未绑定 {unboundCount} 台</span>
        </div>
      </div>

      <div className="panel">
        <div className="panel-head">
          <span className="panel-title">
            <ApiOutlined /> 设备列表
            <span className="count">共 {items.length} 台</span>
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
            value={bindFilter}
            options={[
              { value: "all", label: "全部绑定状态" },
              { value: "bound", label: "已绑定" },
              { value: "unbound", label: "未绑定" },
            ]}
            onChange={(value: BindFilter) => setBindFilter(value)}
          />
          <Input
            className="filter-search"
            allowClear
            value={inputValue}
            prefix={<SearchOutlined className="muted" />}
            placeholder="搜索设备号 / 名称 / IP / 位置"
            onChange={(event) => setInputValue(event.target.value)}
            onPressEnter={() => handleSearch(inputValue)}
            onClear={() => handleSearch("")}
          />
          <Button type="primary" onClick={() => handleSearch(inputValue)}>
            查询
          </Button>
          {canWrite ? (
            <Button icon={<WifiOutlined />} loading={probing} onClick={() => void handleProbe()}>
              检测在线状态
            </Button>
          ) : (
            <Tooltip title="仅系统管理员（root）或带班领导（leader）可检测设备在线状态">
              <Button icon={<WifiOutlined />} disabled>
                检测在线状态
              </Button>
            </Tooltip>
          )}
          {filterActive ? (
            <Button type="link" onClick={handleReset}>
              清除筛选
            </Button>
          ) : null}
        </div>
        {devicesQuery.isError ? (
          <ErrorAlert error={devicesQuery.error} onRetry={() => devicesQuery.refetch()} title="设备列表加载失败" />
        ) : null}
        <Table<DeviceWithInmate>
          rowKey="device_id"
          size="middle"
          columns={columns}
          dataSource={items}
          loading={devicesQuery.isLoading}
          pagination={false}
          locale={emptyLocale(filterActive ? "没有匹配的设备" : "暂无设备数据")}
          scroll={{ x: 1290 }}
        />
      </div>

      <DeviceFormModal
        open={formOpen}
        device={editingDevice}
        onCancel={() => {
          setFormOpen(false);
          setEditingDevice(null);
        }}
        onSaved={handleSaved}
      />
    </div>
  );
}
