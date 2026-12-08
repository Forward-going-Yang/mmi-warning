import { Table } from "antd";
import type { TableColumnsType } from "antd";
import type { StaffBrief } from "@wscf/shared";
import { genderLabel, maskPhone, staffRoleLabel } from "../lib/labels";
import { AreaChips, PersonCell } from "./badges";
import { emptyLocale } from "./EmptyState";

export interface StaffTableProps {
  staff: StaffBrief[];
  loading?: boolean;
  size?: "small" | "middle";
  emptyText?: string;
  showAction?: boolean;
  onRowClick?: (staff: StaffBrief) => void;
}

export function StaffTable({ staff, loading = false, size = "middle", emptyText, showAction = false, onRowClick }: StaffTableProps) {
  const columns: TableColumnsType<StaffBrief> = [
    {
      title: "警号",
      dataIndex: "police_no",
      width: 110,
      render: (value: string) => <span className="mono">{value}</span>,
    },
    {
      title: "姓名",
      dataIndex: "name",
      width: 140,
      render: (value: string, record) => (
        <PersonCell name={value} sub={record.gender ? genderLabel(record.gender) : undefined} />
      ),
    },
    { title: "警衔", dataIndex: "rank", width: 100, render: (value: string | null) => value || "-" },
    { title: "职务", dataIndex: "role", width: 130, render: (value: string | null) => staffRoleLabel(value) },
    {
      title: "电话",
      dataIndex: "phone",
      width: 140,
      render: (value: string | null) => (value ? <span className="mono">{maskPhone(value)}</span> : <span className="muted">-</span>),
    },
    {
      title: "管理监区",
      dataIndex: "areas",
      render: (value: StaffBrief["areas"]) => <AreaChips areas={value} />,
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
  ];

  if (showAction) {
    columns.push({
      title: "操作",
      key: "action",
      width: 90,
      align: "right",
      render: () => <span className="row-action">详情 →</span>,
    });
  }

  return (
    <Table<StaffBrief>
      rowKey="staff_id"
      size={size}
      columns={columns}
      dataSource={staff}
      loading={loading}
      pagination={false}
      locale={emptyLocale(emptyText)}
      scroll={{ x: 1000 }}
      onRow={onRowClick ? (record) => ({ onClick: () => onRowClick(record) }) : undefined}
      rowClassName={onRowClick ? "clickable-row" : undefined}
    />
  );
}
