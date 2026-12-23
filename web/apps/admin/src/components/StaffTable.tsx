import { Table, Tag } from "antd";
import type { TableColumnsType } from "antd";
import { genderLabel, maskPhone, staffRoleLabel } from "../lib/labels";
import type { StaffRecord } from "../lib/manageApi";
import { AreaChips, PersonCell } from "./badges";
import { emptyLocale } from "./EmptyState";

export interface StaffTableProps {
  staff: StaffRecord[];
  loading?: boolean;
  size?: "small" | "middle";
  emptyText?: string;
  showAction?: boolean;
  onRowClick?: (staff: StaffRecord) => void;
}

/** 管理页狱警表：非 root 的脱敏视图用后端返回的 masked 值直接展示，不做二次脱敏。 */
export function StaffTable({ staff, loading = false, size = "middle", emptyText, showAction = false, onRowClick }: StaffTableProps) {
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
      width: 140,
      render: (value: string, record) => (
        <PersonCell name={value} sub={record.gender ? genderLabel(record.gender) : undefined} />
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
    <Table<StaffRecord>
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
