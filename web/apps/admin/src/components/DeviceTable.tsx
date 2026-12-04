import { Table } from "antd";
import type { TableColumnsType } from "antd";
import { formatTs } from "@wscf/shared";
import type { DeviceBrief, DeviceWithInmate } from "@wscf/shared";
import { deviceTypeLabel } from "../lib/labels";
import { DeviceStatusBadge } from "./badges";
import { emptyLocale } from "./EmptyState";

export type DeviceRow = DeviceBrief & Partial<Pick<DeviceWithInmate, "inmate_no" | "inmate_name" | "area_name">>;

export interface DeviceTableProps {
  devices: DeviceRow[];
  loading?: boolean;
  size?: "small" | "middle";
  showInmate?: boolean;
  compact?: boolean;
  emptyText?: string;
  onRowClick?: (device: DeviceRow) => void;
}

export function DeviceTable({
  devices,
  loading = false,
  size = "middle",
  showInmate = false,
  compact = false,
  emptyText,
  onRowClick,
}: DeviceTableProps) {
  const columns: TableColumnsType<DeviceRow> = [
    {
      title: "设备号",
      dataIndex: "device_sn",
      width: 132,
      render: (value: string) => <span className="mono">{value}</span>,
    },
    {
      title: "名称",
      dataIndex: "name",
      width: 172,
      ellipsis: true,
      render: (value: string | null) => value || <span className="muted">-</span>,
    },
    {
      title: "类型",
      dataIndex: "type",
      width: 100,
      render: (value: string | null) => <span className="mini-chip">{deviceTypeLabel(value)}</span>,
    },
  ];

  if (showInmate) {
    columns.push(
      {
        title: "绑定犯人",
        key: "inmate",
        width: 150,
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
        width: 110,
        render: (value: string | null | undefined) => value || <span className="muted">-</span>,
      },
    );
  }

  if (!compact) {
    columns.push({
      title: "位置",
      dataIndex: "location",
      width: 160,
      ellipsis: true,
      render: (value: string | null) => value || <span className="muted">-</span>,
    });
  }

  columns.push(
    {
      title: "状态",
      key: "status",
      width: 96,
      render: (_, record) => <DeviceStatusBadge status={record.status} online={record.online} />,
    },
    {
      title: "最后心跳",
      dataIndex: "last_seen_at",
      width: compact ? 150 : 170,
      render: (value: number | null) => <span className="mono muted">{formatTs(value)}</span>,
    },
  );

  return (
    <Table<DeviceRow>
      rowKey="device_id"
      size={size}
      columns={columns}
      dataSource={devices}
      loading={loading}
      pagination={false}
      locale={emptyLocale(emptyText)}
      scroll={{ x: compact ? 620 : 820 }}
      onRow={onRowClick ? (record) => ({ onClick: () => onRowClick(record) }) : undefined}
      rowClassName={onRowClick ? "clickable-row" : undefined}
    />
  );
}
