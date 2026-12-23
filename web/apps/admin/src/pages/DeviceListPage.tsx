import { useEffect, useMemo, useRef, useState } from "react";
import { App as AntdApp, Button, Input, Popconfirm, Select, Switch, Table, Tag, Tooltip } from "antd";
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
import { BaselineModal, baselineQualityMeta, formatBaselineTime } from "../components/BaselineModal";
import { RecordingControl } from "../components/RecordingControl";
import type { BaselineModalMode } from "../components/BaselineModal";
import { useAreas } from "../hooks/useAreas";
import { getUser } from "../lib/auth";
import { fetchCells } from "../lib/manageApi";
import type { CellItem } from "../lib/manageApi";
import {
  deleteDevice,
  deleteDeviceBaseline,
  errorMessage,
  fetchDevices,
  isForbidden,
  probeDevices,
} from "../lib/portal";
import type { DeviceWithBaseline } from "../lib/portal";
import "../styles/devices.css";

/**
 * 设备管理（v2）。
 * - 设备类型统一「拾音终端」，展示固定 IP；类型列固定文案，不再提供类型筛选。
 * - 支持新增 / 编辑 / 删除 / 绑定罪犯（设备 ↔ 罪犯 1:1，见 DeviceFormModal）。
 * - 每台设备最多一份「基准线」：列表列展示状态 / 段数 / quality / 更新时间，
 *   弹窗内可查看 dims、从 Demo 档案导入或上传 WAV 校准、Popconfirm 删除（见 BaselineModal）。
 * - 仅 root / leader 可写；officer 只读（按钮隐藏 / 禁用）。
 * - 列表、筛选、URL 查询参数沿用 v1 习惯。
 */

type BindFilter = "all" | "bound" | "unbound";

function firstDigits(value: string | null | undefined): string | null {
  const match = /(\d+)/.exec(value ?? "");
  return match ? match[1] : null;
}

function cellNumberOf(cell: CellItem): string | null {
  const number = firstDigits(cell.name) ?? firstDigits(cell.cell_id);
  return number ? String(Number(number)) : null;
}

/**
 * 设备所在监室名：cell_id 优先；旧设备（cell_id 为空）按 location / node_id 兜底，
 * 与后端绑定校验的解析顺序一致（location 是当前监室，node_id 是物理安装标识）。
 */
function resolveDeviceCellName(
  device: DeviceWithBaseline,
  cells: CellItem[],
): string | null {
  if (device.cell_id) {
    const hit = cells.find((cell) => cell.cell_id === device.cell_id);
    if (hit) return hit.name;
  }
  const location = (device.location ?? "").trim();
  if (location) {
    const prefix = cells.find((cell) => (cell.name ?? "").trim() && location.startsWith((cell.name ?? "").trim()));
    if (prefix) return prefix.name;
    const locationMatch = /(\d+)\s*监室/.exec(location);
    if (locationMatch) {
      const target = String(Number(locationMatch[1]));
      const hit = cells.find((cell) => cellNumberOf(cell) === target);
      if (hit) return hit.name;
    }
  }
  const nodeMatch = /cell[-_]?(\d+)/i.exec(device.node_id ?? "");
  if (nodeMatch) {
    const target = String(Number(nodeMatch[1]));
    const hit = cells.find((cell) => cellNumberOf(cell) === target);
    if (hit) return hit.name;
  }
  return null;
}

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
  const [editingDevice, setEditingDevice] = useState<DeviceWithBaseline | null>(null);
  const [probing, setProbing] = useState(false);
  // 自动检测：默认开（30 秒一轮），关掉后只手动点「检测在线状态」。选择记忆在 localStorage。
  const [autoDetect, setAutoDetect] = useState<boolean>(() => {
    if (typeof window === "undefined") return true;
    return window.localStorage.getItem("wscf.deviceAutoProbe") !== "0";
  });
  const [lastProbeAt, setLastProbeAt] = useState<number | null>(null);
  const probeBusy = useRef(false);
  const [baselineOpen, setBaselineOpen] = useState(false);
  const [baselineMode, setBaselineMode] = useState<BaselineModalMode>("view");
  const [baselineDevice, setBaselineDevice] = useState<DeviceWithBaseline | null>(null);

  const areasQuery = useAreas();
  // 监室名映射：设备行只带 cell_id（v6 床位级设备），列表补充「监室」列展示。
  const cellsQuery = useQuery({
    queryKey: ["cells", "device-list"],
    queryFn: ({ signal }) => fetchCells({}, signal),
    staleTime: 60_000,
  });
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
  const cellNameById = useMemo(() => {
    const map = new Map<string, string>();
    (cellsQuery.data?.items ?? []).forEach((cell) => map.set(cell.cell_id, cell.name));
    return map;
  }, [cellsQuery.data]);
  const cellItems = cellsQuery.data?.items ?? [];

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
      setLastProbeAt(Date.now());
      message.success("检测完成：在线 " + result.online_count + " / 共 " + result.total);
    } catch (error) {
      message.error(errorMessage(error));
    } finally {
      setProbing(false);
    }
  };

  /** 静默自动检测：不弹成功提示、不阻塞页面；与手动检测共用探测接口。 */
  const silentProbe = async () => {
    if (probeBusy.current) return;
    if (typeof document !== "undefined" && document.hidden) return;
    probeBusy.current = true;
    try {
      await probeDevices();
      await devicesQuery.refetch();
      setLastProbeAt(Date.now());
    } catch {
      // 自动检测失败保持静默，避免每 30 秒弹一次错误；手动检测仍会提示。
    } finally {
      probeBusy.current = false;
    }
  };

  // 进入页面先自动检测一次（解决“点开都是离线”），随后按开关每 30 秒轮询。
  useEffect(() => {
    if (!canWrite || !autoDetect) return;
    void silentProbe();
    const timer = window.setInterval(() => void silentProbe(), 30_000);
    return () => window.clearInterval(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [autoDetect, canWrite]);

  // 只读账号不能探测：至少每 30 秒刷新列表，让 ingest 心跳写入的 status 自动更新。
  useEffect(() => {
    if (canWrite) return;
    const timer = window.setInterval(() => void devicesQuery.refetch(), 30_000);
    return () => window.clearInterval(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [canWrite]);

  const openCreate = () => {
    setEditingDevice(null);
    setFormOpen(true);
  };

  const openEdit = (device: DeviceWithBaseline) => {
    setEditingDevice(device);
    setFormOpen(true);
  };

  const handleSaved = () => {
    setFormOpen(false);
    setEditingDevice(null);
    refreshRelated();
  };

  const handleDelete = async (device: DeviceWithBaseline) => {
    try {
      await deleteDevice(device.device_id);
      message.success("设备「" + device.device_sn + "」已删除");
      refreshRelated();
    } catch (error) {
      message.error(errorMessage(error));
    }
  };

  /* ---------------- 基准线 ---------------- */

  const openBaseline = (device: DeviceWithBaseline, mode: BaselineModalMode) => {
    setBaselineDevice(device);
    setBaselineMode(mode);
    setBaselineOpen(true);
  };

  /** 校准 / 删除成功后刷新设备列表（baseline 摘要随 GET /api/devices 一起返回）。 */
  const handleBaselineChanged = () => {
    void queryClient.invalidateQueries({ queryKey: ["devices"] });
    void devicesQuery.refetch();
  };

  const handleDeleteBaseline = async (device: DeviceWithBaseline) => {
    try {
      await deleteDeviceBaseline(device.device_id);
      message.success("已删除设备「" + device.device_sn + "」的基准线");
      handleBaselineChanged();
    } catch (error) {
      message.error(
        isForbidden(error)
          ? "无权限：仅系统管理员（root）或带班领导（leader）可删除基准线"
          : errorMessage(error),
      );
    }
  };

  const columns: TableColumnsType<DeviceWithBaseline> = [
    {
      title: "设备号",
      dataIndex: "device_sn",
      width: 136,
      render: (value: string) => <span className="mono">{value}</span>,
    },
    {
      title: "名称",
      dataIndex: "name",
      width: 230,
      responsive: ["xxl"],
      ellipsis: true,
      render: (value: string | null) => value || <span className="muted">-</span>,
    },
    {
      title: "类型",
      key: "type",
      width: 104,
      responsive: ["xxl"],
      render: () => <span className="dev-type-tag">拾音终端</span>,
    },
    {
      title: "IP 地址",
      dataIndex: "ip_address",
      width: 130,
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
      title: "绑定罪犯",
      key: "inmate",
      width: 156,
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
      width: 84,
      render: (value: string | null | undefined) => value || <span className="muted">-</span>,
    },
    {
      title: "监室",
      key: "cell",
      width: 84,
      render: (_, record) => {
        const name = (record.cell_id ? cellNameById.get(record.cell_id) : null) ?? resolveDeviceCellName(record, cellItems);
        return name ? name : <span className="muted">-</span>;
      },
    },
    {
      title: "位置",
      dataIndex: "location",
      width: 190,
      responsive: ["xxl"],
      ellipsis: true,
      render: (value: string | null) => value || <span className="muted">-</span>,
    },
    {
      title: "状态",
      key: "status",
      width: 84,
      render: (_, record) => <DeviceStatusBadge status={record.status} online={record.online} />,
    },
    {
      title: "基准线",
      key: "baseline",
      width: 210,
      render: (_, record) => {
        const baseline = record.baseline;
        const quality = baselineQualityMeta(baseline?.quality);
        return (
          <div style={{ display: "flex", flexDirection: "column", gap: 2 }}>
            <div style={{ display: "flex", alignItems: "center", gap: 6, flexWrap: "wrap" }}>
              {baseline ? (
                <Tag color="success" style={{ marginInlineEnd: 0 }}>
                  已建立
                </Tag>
              ) : (
                <Tag style={{ marginInlineEnd: 0 }}>未建立</Tag>
              )}
              {baseline ? (
                <span className="muted" style={{ fontSize: 11.5 }}>
                  {baseline.sample_count} 段 · <span style={{ color: quality.color }}>{quality.text}</span> ·{" "}
                  {formatBaselineTime(baseline.updated_at ?? baseline.created_at)}
                </span>
              ) : null}
            </div>
            <span className="dev-row-actions">
              <Button type="link" size="small" onClick={() => openBaseline(record, "view")}>
                查看
              </Button>
              {canWrite ? (
                <Button type="link" size="small" onClick={() => openBaseline(record, "calibrate")}>
                  校准
                </Button>
              ) : null}
              {canWrite ? (
                <Popconfirm
                  title="删除基准线"
                  description={
                    "确认删除「" + (record.name || record.device_sn) + "」的基准线？删除后该设备不再产生偏离证据。"
                  }
                  okText="删除"
                  cancelText="取消"
                  okButtonProps={{ danger: true }}
                  disabled={!baseline}
                  onConfirm={() => {
                    void handleDeleteBaseline(record);
                  }}
                >
                  <Button type="link" size="small" danger icon={<DeleteOutlined />} disabled={!baseline}>
                    删除
                  </Button>
                </Popconfirm>
              ) : null}
            </span>
          </div>
        );
      },
    },
    {
      title: "操作",
      key: "action",
      width: 140,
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
    <div className="page-stack dev-page">
      <PageHeader
        title="设备管理"
        subtitle={
          <>
            <span>
              共 {total} 台 · 在线 {onlineCount} 台 · 已绑定 {boundCount} 台
            </span>
            <span>设备类型统一为拾音终端（固定 IP）</span>
            <span>设备 ↔ 罪犯绑定关系 1:1</span>
            <span className={canWrite ? "muted" : "danger"}>
              {canWrite ? "演示环境 · 可新增 / 编辑 / 删除 / 绑定" : "当前账号为只读权限，仅可查看"}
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
            <span className="dev-stat-label">已绑定罪犯</span>
            <strong className="dev-stat-value">{boundCount}</strong>
          </span>
          <span className="dev-stat-foot">未绑定 {unboundCount} 台</span>
        </div>
      </div>

      <RecordingControl canWrite={canWrite} />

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
            <>
              <Button icon={<WifiOutlined />} loading={probing} onClick={() => void handleProbe()}>
                检测在线状态
              </Button>
              <Tooltip title="开启后进入页面自动检测一次，并每 30 秒自动刷新在线状态">
                <span className="auto-probe">
                  <Switch
                    size="small"
                    checked={autoDetect}
                    onChange={(checked) => {
                      setAutoDetect(checked);
                      if (typeof window !== "undefined") {
                        window.localStorage.setItem("wscf.deviceAutoProbe", checked ? "1" : "0");
                      }
                    }}
                  />
                  <span className="auto-probe-label">自动检测 30s</span>
                  {lastProbeAt ? (
                    <span className="auto-probe-time">
                      上次 {new Date(lastProbeAt).toLocaleTimeString("zh-CN", { hour12: false })}
                    </span>
                  ) : null}
                </span>
              </Tooltip>
            </>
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
        <Table<DeviceWithBaseline>
          rowKey="device_id"
          size="small"
          className="dev-table"
          tableLayout="fixed"
          columns={columns}
          dataSource={items}
          loading={devicesQuery.isLoading}
          pagination={false}
          locale={emptyLocale(filterActive ? "没有匹配的设备" : "暂无设备数据")}
        />
      </div>

      <BaselineModal
        open={baselineOpen}
        initialMode={baselineMode}
        device={baselineDevice}
        canWrite={canWrite}
        onClose={() => {
          setBaselineOpen(false);
          setBaselineDevice(null);
        }}
        onChanged={handleBaselineChanged}
      />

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
