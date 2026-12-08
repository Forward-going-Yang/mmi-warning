import { Table } from "antd";
import type { TableColumnsType } from "antd";
import type { DeviceBrief, InmateWithDevices } from "@wscf/shared";
import { joinRoom, sentenceText } from "../lib/labels";
import { LevelBadge, PersonCell, RiskBadge, UnreadCount } from "./badges";
import { emptyLocale } from "./EmptyState";
import { DeviceTable } from "./DeviceTable";

export interface InmateTableProps {
  inmates: InmateWithDevices[];
  loading?: boolean;
  size?: "small" | "middle";
  emptyText?: string;
  showArea?: boolean;
  showSentence?: boolean;
  showLevel?: boolean;
  expandDevices?: boolean;
  onRowClick?: (inmate: InmateWithDevices) => void;
}

export function InmateTable({
  inmates,
  loading = false,
  size = "middle",
  emptyText,
  showArea = false,
  showSentence = false,
  showLevel = false,
  expandDevices = false,
  onRowClick,
}: InmateTableProps) {
  const columns: TableColumnsType<InmateWithDevices> = [
    {
      title: "编号",
      dataIndex: "inmate_no",
      width: 110,
      render: (value: string) => <span className="mono">{value}</span>,
    },
    { title: "姓名", dataIndex: "name", width: 120, render: (value: string) => <PersonCell name={value} /> },
  ];

  if (showArea) {
    columns.push({
      title: "监区",
      dataIndex: "area_name",
      width: 110,
      render: (value: string | null) => value || <span className="muted">-</span>,
    });
  }

  columns.push(
    {
      title: "监室",
      key: "room",
      width: 130,
      render: (_, record) => joinRoom(record.room, record.bed),
    },
    { title: "罪名", dataIndex: "crime", ellipsis: true, render: (value: string | null) => value || <span className="muted">-</span> },
  );

  if (showSentence) {
    columns.push({
      title: "刑期",
      key: "sentence",
      width: 200,
      render: (_, record) => <span className="mono muted">{sentenceText(record.sentence_start, record.sentence_end)}</span>,
    });
  }

  columns.push(
    { title: "风险", dataIndex: "risk_level", width: 100, render: (value: string | null) => <RiskBadge level={value} /> },
    {
      title: "设备",
      dataIndex: "devices",
      width: 80,
      align: "right",
      render: (value: DeviceBrief[]) => value.length,
    },
  );

  if (showLevel) {
    columns.push({ title: "等级", dataIndex: "last_level", width: 90, render: (value: InmateWithDevices["last_level"]) => <LevelBadge level={value} compact /> });
  }

  columns.push({
    title: "未读",
    dataIndex: "unread_count",
    width: 80,
    align: "right",
    render: (value: number) => <UnreadCount count={value} />,
  });

  return (
    <Table<InmateWithDevices>
      rowKey="inmate_id"
      size={size}
      columns={columns}
      dataSource={inmates}
      loading={loading}
      pagination={false}
      locale={emptyLocale(emptyText)}
      scroll={{ x: 900 }}
      onRow={onRowClick ? (record) => ({ onClick: () => onRowClick(record) }) : undefined}
      rowClassName={onRowClick ? "clickable-row" : undefined}
      expandable={
        expandDevices
          ? {
              expandedRowRender: (record) => (
                <div className="expand-devices">
                  <div className="expand-title">绑定设备 · {record.name}</div>
                  <DeviceTable devices={record.devices} size="small" emptyText="该罪犯未绑定设备" />
                </div>
              ),
              rowExpandable: (record) => record.devices.length > 0,
            }
          : undefined
      }
    />
  );
}
